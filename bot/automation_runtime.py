"""Scheduler dispatch and approval workflow for the test channel."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import AutomationCB, RatingsCB, StandingsCB
from bot.notifications_runtime import NotificationRuntime
from bot.preview import resolve_emoji_fallbacks, send_native_preview
from bot.standings_publication import styled_standings_post
from config.logging import redact_secrets
from database.league_repositories import LeagueDataError, SeasonRecord
from database.results_records import MatchFacts
from publishers.base import METHOD_TELETHON
from services.automation import COMPLETE, KINDS, UPCOMING, plan_jobs
from services.awards import round_awards
from services.entities import FormattedMessage
from services.publication_media import Banner
from services.result_posts import _Builder, build_awards_post, round_caption
from services.standings import compute_standings

if TYPE_CHECKING:
    from bot.context import AppContext

logger = logging.getLogger(__name__)
_CHECK_INTERVAL = 30
_MAX_ATTEMPTS = 5


def build_checkin(facts: MatchFacts, league_id: str | None, fallbacks: dict[str, str]) -> FormattedMessage:
    builder = _Builder(fallbacks)
    with builder.span("bold"):
        if league_id:
            builder.add_premium("🌟", league_id)
        else:
            builder.add("🌟")
        builder.add(" // — ОТПИСЬ МАТЧА")
    builder.add("\n\n")
    with builder.span("bold"):
        if builder.add_emblem(premium_emoji_id=facts.home_premium_emoji_id, flag=facts.home_flag):
            builder.add(" ")
        builder.add(f"{facts.home_full_name or facts.home_label} — {facts.away_full_name or facts.away_label}")
        if facts.away_premium_emoji_id or facts.away_flag:
            builder.add(" ")
            builder.add_emblem(premium_emoji_id=facts.away_premium_emoji_id, flag=facts.away_flag)
    builder.add("\n\n🤖 Отпись под пост:\n")
    with builder.span("blockquote"):
        builder.add("1. 🏆 — Название клуба\n2. 👥 — Состав команды\n    (Display Nickname в Roblox)")
    return builder.build()


def approval_keyboard(row: Any):
    builder = InlineKeyboardBuilder()
    common = {"item": row["id"], "season": row["season_id"], "rev": row["revision"]}
    builder.button(text="✅ Опубликовать", callback_data=AutomationCB(action="approve", **common))
    if row["kind"] == "awards":
        builder.button(text="✏️ Редактировать", callback_data=RatingsCB(
            action="awards", season_id=row["season_id"], round_id=row["round_id"], automation_id=row["id"],
        ))
    elif row["kind"] == "standings":
        builder.button(text="⚙️ Настройки таблицы", callback_data=StandingsCB(
            action="open", season_id=row["season_id"],
        ))
    for action, label in (("refresh", "🔄 Пересчитать"), ("snooze", "⏳ Отложить на 15 мин"), ("cancel", "❌ Отменить")):
        builder.button(text=label, callback_data=AutomationCB(action=action, **common))
    return builder.adjust(1).as_markup()


class AutomationRuntime:
    def __init__(self, app: AppContext, bot: Bot) -> None:
        self.app = app
        self.bot = bot
        self.repo = app.automation
        self.notifications = NotificationRuntime(app, bot)

    async def run(self) -> None:
        await self.repo.recover()
        await self.app.notifications.recover()
        while True:
            self.repo.wake.clear()
            interval = _CHECK_INTERVAL
            try:
                await self.tick(datetime.now(UTC))
                if due := await self.repo.next_due():
                    interval = min(interval, max(1, (due - datetime.now(UTC)).total_seconds()))
            except Exception:
                logger.exception("Сбой цикла автоматизации")
            try:
                now = datetime.now(UTC)
                if await self.app.notifications.next_due(now):
                    interval = min(interval, 2)
            except Exception:
                logger.exception("Сбой проверки очереди личных уведомлений")
            with suppress(TimeoutError):
                await asyncio.wait_for(self.repo.wake.wait(), timeout=interval)

    async def reconcile(self, now: datetime) -> None:
        async with self.repo.dispatch_lock:
            await self._reconcile(now)

    async def _reconcile(self, now: datetime) -> None:
        options = await self.repo.options()
        for season_id in set(options) | await self.repo.active_seasons():
            season = await self.app.seasons.get(season_id)
            if season is None:
                continue
            allowed = await self.app.routing.permits(season_id)
            enabled = options.get(season_id, {}) if season.status == "active" and allowed else {}
            facts = await self.app.results.season_facts(season_id)
            zone = ZoneInfo(season.settings.timezone)
            valid = {
                f"checkin:{item.match_id}:{datetime.combine(item.match_date, item.start_time, zone).astimezone(UTC).isoformat()}"
                for item in facts if item.status != "cancelled"
                and item.home_participant_id is not None and item.away_participant_id is not None
            }
            round_days = {(item.round_id, item.match_date.isoformat()) for item in facts
                          if item.status != "cancelled"}
            plan = plan_jobs(season_id, season.settings, facts, now, set(enabled))
            await self.repo.reconcile(season_id, plan, enabled, valid, round_days, now)

    async def tick(self, now: datetime) -> None:
        started = monotonic()
        async with self.repo.dispatch_lock:
            await self._reconcile(now)
            for row in await self.repo.due(now):
                current = now + timedelta(seconds=monotonic() - started)
                if not await self.app.routing.permits(row["season_id"]):
                    continue
                if row["state"] == "stale":
                    await self._mark_stale(row, current)
                elif row["kind"] == "checkin":
                    await self._dispatch_checkin(row, current)
                else:
                    await self._prepare_due(row, current)
            for row in await self.repo.ready():
                if await self.app.routing.permits(row["season_id"]):
                    await self._prepare_due(row, now)
        try:
            await self.notifications.tick(now + timedelta(seconds=monotonic() - started))
        except Exception:
            logger.exception("Сбой цикла личных уведомлений")

    async def _fallbacks(self, ids: set[str]) -> dict[str, str]:
        known = {entry.custom_emoji_id: entry.fallback_char for entry in await self.app.emojis.list_all()
                 if entry.custom_emoji_id in ids and entry.fallback_char}
        return await resolve_emoji_fallbacks(self.bot, ids, known)

    async def _checkin_message(self, facts: MatchFacts) -> FormattedMessage:
        icon = (await self.app.emojis.publication_emojis()).get(("league", ""))
        league = icon.custom_emoji_id if icon else None
        ids = {item for item in (league, facts.home_premium_emoji_id, facts.away_premium_emoji_id) if item}
        return build_checkin(facts, league, await self._fallbacks(ids))

    async def manual_checkin(
        self, match_id: int, actor_id: int, expected: tuple[str, str, str, str, str | None],
    ) -> str:
        async with self.repo.dispatch_lock:
            facts = await self.app.results.match_facts(match_id)
            if facts is None or facts.status not in UPCOMING or not facts.home_participant_id or not facts.away_participant_id:
                return "Матч недоступен для отписи."
            season = await self.app.seasons.get(facts.season_id)
            if season is None or season.status != "active":
                return "Отпись доступна только в активном сезоне."
            if not await self.app.routing.permits(season.id):
                return "Сезон недоступен для текущего канала."
            kickoff = datetime.combine(facts.match_date, facts.start_time,
                                       ZoneInfo(season.settings.timezone)).astimezone(UTC)
            if kickoff <= datetime.now(UTC):
                return "Матч уже начался."
            message = await self._checkin_message(facts)
            banner = await self.app.media.get("MATCHCALL")
            if expected != (
                self.app.routing.current.token, kickoff.isoformat(), message.text, message.entities_json(),
                banner.name if banner else None,
            ):
                return "Расписание или оформление изменилось. Откройте свежий предпросмотр."
            live = await self.app.results.match_facts(match_id)
            live_match = await self.app.schedule.get_match_context(match_id)
            if live != facts or live_match is None or live_match[1].status != "active" or kickoff <= datetime.now(UTC):
                return "Расписание изменилось или матч уже начался."
            now = datetime.now(UTC)
            row = await self.repo.ensure_manual_checkin(facts, kickoff, now, actor_id)
            return await self._send(row, message, now, approval=False, banner=banner, manual=True)

    async def _dispatch_checkin(self, row: Any, now: datetime) -> None:
        started = monotonic()
        try:
            facts = await self.app.results.match_facts(row["match_id"])
            season = await self.app.seasons.get(row["season_id"])
            if facts is None or season is None or facts.status not in UPCOMING:
                await self.repo.defer_preview(row["id"], "inactive", "Матч не ожидает отпись")
                return
            message = await self._checkin_message(facts)
            # Fetch the live date again after any remote emoji lookup.
            live = await self.app.results.match_facts(row["match_id"])
            zone = ZoneInfo(season.settings.timezone)
            start = datetime.combine(facts.match_date, facts.start_time, zone).astimezone(UTC)
            if live is None or live != facts or row["deadline"] != start.isoformat():
                return
            banner = await self.app.media.get("MATCHCALL")
            await self._send(
                row, message, now + timedelta(seconds=monotonic() - started), approval=False, banner=banner,
            )
        except (LeagueDataError, TelegramAPIError, ValueError, OSError) as exc:
            await self.repo.defer_preview(
                row["id"], "retry", self._error(exc), now + timedelta(seconds=_CHECK_INTERVAL),
            )

    def _error(self, exc: BaseException) -> str:
        return redact_secrets(f"{type(exc).__name__}: {exc}", self.app.settings.secret_values())[:500]

    async def _send(
        self, row: Any, message: FormattedMessage, now: datetime, *, approval: bool, banner: Banner | None = None,
        manual: bool = False,
    ) -> str:
        if not await self.app.routing.permits(row["season_id"]):
            return "Сезон недоступен для текущего канала."
        if not await self.repo.claim(row["id"], row["revision"], now, message, approval=approval, manual=manual):
            return "Задача уже обработана, отключена или устарела."
        try:
            report = await self.app.publishing.publish_formatted(
                message, METHOD_TELETHON, self.bot,
                not_after=datetime.fromisoformat(row["deadline"]) if row["deadline"] else None,
                expected=self.app.routing.current.token, season_id=row["season_id"],
                **({"banner": banner} if banner else {}),
            )
        except Exception as exc:
            await self.repo.finish(row["id"], "uncertain", error=self._error(exc))
            return "Отправка не подтверждена. Проверьте историю канала перед повтором."
        outcome = report.outcome
        if outcome.sent:
            channel = outcome.channel_id
            error = outcome.error
            if not outcome.verified and outcome.verification is not None:
                error = error or outcome.verification.details
            await self.repo.finish(row["id"], "sent", error=error, channel_id=channel, message_id=outcome.message_id)
            return "Опубликовано." if outcome.verified else "Отправлено. Проверьте форматирование в канале."
        if outcome.delivery_unknown:
            await self.repo.finish(row["id"], "uncertain", error=outcome.error)
            return "Отправка не подтверждена. Автоматический повтор остановлен."
        if not manual and outcome.retry_after and row["attempts"] + 1 < _MAX_ATTEMPTS:
            retry = now + timedelta(seconds=max(outcome.retry_after, min(300, 10 * 2 ** row["attempts"])))
            if not row["deadline"] or retry < datetime.fromisoformat(row["deadline"]):
                await self.repo.finish(row["id"], "retry", error=outcome.error, retry_at=retry)
                return "Telegram попросил подождать. Задача отложена."
        await self.repo.finish(row["id"], "failed", error=outcome.error)
        return "Публикация не выполнена. Причина сохранена в истории."

    async def _mark_stale(self, row: Any, now: datetime) -> None:
        from telethon.errors import FloodWaitError

        if not row["message_id"] or not row["text"] or row["channel_id"] != str(self.app.routing.current.channel):
            await self.repo.resolve_stale(row["id"], error="Нельзя изменить сообщение в текущем тестовом канале", retry=None)
            return
        try:
            message = FormattedMessage.from_storage(row["text"], row["entities"])
            message = FormattedMessage(message.text + "\n\n⚠️ Отпись неактуальна. Матч перенесён или отменён.",
                                       message.entities)
            await self.app.publishing.mark_checkin_stale(row["message_id"], message)
        except FloodWaitError as exc:
            await self.repo.resolve_stale(row["id"], error=self._error(exc),
                                          retry=now + timedelta(seconds=max(1, exc.seconds)))
        except (OSError, TimeoutError) as exc:
            await self.repo.resolve_stale(row["id"], error=self._error(exc), retry=now + timedelta(minutes=5))
        except Exception as exc:
            await self.repo.resolve_stale(row["id"], error=self._error(exc), retry=None)
        else:
            await self.repo.resolve_stale(row["id"], error=None, retry=None)

    async def _stamp(self, row: Any, season: SeasonRecord) -> str:
        history = await self.app.db.fetchone(
            "SELECT MAX(id) AS revision FROM match_result_history WHERE season_id=?", (season.id,),
        )
        facts = await self.app.results.season_facts(season.id)
        choices = await self.app.results.award_choices(row["round_id"]) if row["round_id"] else {}
        criteria = await self.app.results.get_standings_criteria(season.id) if row["kind"] == "standings" else ()
        return json.dumps([
            season.settings.to_dict(),
            history["revision"] if history else None,
            [(item.match_id, item.status, item.match_date.isoformat(), item.start_time.isoformat())
             for item in facts if row["kind"] == "standings" or item.round_id == row["round_id"]],
            choices, criteria,
        ], sort_keys=True)

    async def _selected_awards(self, season_id: int, round_id: int):
        entries = await self.app.results.rated_players(season_id, round_id)
        choices = await self.app.results.award_choices(round_id)
        return round_awards(entries, choices)

    async def build_preview(self, row: Any, season: SeasonRecord, *, awards=None) -> tuple[FormattedMessage, str]:
        if row["kind"] == "standings":
            data = await self.app.results.standings_data(season.id)
            criteria = await self.app.results.get_standings_criteria(season.id)
            rows = compute_standings(data.participants, data.matches, settings=season.settings,
                                     criteria=criteria, replacements=data.replacements)
            return await styled_standings_post(self.app, self.bot, season, data, rows), ""
        facts = [match for match in await self.app.results.season_facts(season.id)
                 if match.round_id == row["round_id"]]
        if not facts:
            raise LeagueDataError("Тур отсутствует в текущем расписании.")
        fixtures = [item for item in facts if item.status not in COMPLETE]
        warnings = ["Незавершённые матчи:",
                    *(f"{item.match_date:%d.%m} {item.start_time:%H:%M} · {item.home_label} — {item.away_label}"
                      for item in fixtures)] if fixtures else []
        selected, issues = awards if awards is not None else await self._selected_awards(season.id, row["round_id"])
        warnings.extend(issues)
        played = next(iter(facts))
        title = round_caption(played.round_number, played.round_title, stage=played.stage)
        if not selected:
            return FormattedMessage(f"Награды · {title}\nНет подтверждённых индивидуальных оценок."), "\n".join(warnings)
        values = {item.rating for item in selected.values()}
        icons = {key: item.custom_emoji_id for key, item in (await self.app.emojis.rating_emojis()).items()
                 if key in values}
        crown = (await self.app.emojis.publication_emojis()).get(("mvp", ""))
        ids = {item.emoji_id for item in selected.values() if item.emoji_id} | set(icons.values())
        if crown:
            ids.add(crown.custom_emoji_id)
        heading = f"{title} · предварительно" if fixtures else title
        message = build_awards_post(
            heading, selected, rating_emojis=icons, emoji_fallbacks=await self._fallbacks(ids),
            mvp_emoji_id=crown.custom_emoji_id if crown else None, include_stats=True,
        )
        if fixtures:
            message = FormattedMessage(message.text + "\n\n⚠️ " + "\n".join(warnings), message.entities)
        return message, "\n".join(warnings)

    async def _prepare_due(self, row: Any, now: datetime) -> None:
        season = await self.app.seasons.get(row["season_id"])
        if season is None:
            return
        try:
            stamp = await self._stamp(row, season)
            if row["state"] != "ready" or row["source_stamp"] != stamp:
                message, warning = await self.build_preview(row, season)
                await self.repo.save_preview(row, message, warning, stamp)
                row = await self.repo.get(row["id"])
            if row["state"] == "ready" and row["notified_revision"] != row["revision"]:
                await self.notify(row)
        except (ValueError, LeagueDataError) as exc:
            await self.repo.defer_preview(row["id"], "failed", self._error(exc))
        except (TelegramAPIError, OSError) as exc:
            seconds = exc.retry_after if isinstance(exc, TelegramRetryAfter) else _CHECK_INTERVAL
            await self.repo.defer_preview(row["id"], "retry", self._error(exc), now + timedelta(seconds=seconds))

    async def notify(self, row: Any, *, chat_id: int | None = None, record: bool = True) -> None:
        chat = chat_id or row["owner_id"]
        message = FormattedMessage.from_storage(row["text"], row["entities"])
        preview = await send_native_preview(self.bot, chat, message, self.app.settings.secret_values())
        selected = self.app.routing.current
        body = f"{KINDS[row['kind']]} · {selected.mode} ({selected.channel}) · задача #{row['id']}"
        if row["warning"]:
            body += "\n\n⚠️ " + row["warning"]
        if preview.warning:
            body += f"\n\n{preview.warning}"
            if not preview.native_sent:
                body += f"\n\n{message.text}"
        markup = approval_keyboard(row)
        if row["kind"] == "awards" and "Нет подтверждённых индивидуальных оценок." in message.text:
            markup.inline_keyboard = markup.inline_keyboard[1:]
        await self.bot.send_message(chat, body, reply_markup=markup, parse_mode=None)
        if record:
            await self.repo.notify_result(row["id"], row["revision"])

    async def approve(self, job_id: int, revision: int, now: datetime) -> str:
        async with self.repo.dispatch_lock:
            await self._reconcile(now)
            row = await self.repo.get(job_id)
            if not row or row["kind"] == "checkin" or row["state"] != "ready" or row["revision"] != revision:
                return "Предпросмотр уже обработан или устарел."
            season = await self.app.seasons.get(row["season_id"])
            if season is None:
                return "Сезон недоступен."
            awards = await self._selected_awards(season.id, row["round_id"]) if row["kind"] == "awards" else None
            message, warning = await self.build_preview(row, season, awards=awards)
            stamp = await self._stamp(row, season)
            if (message.text, message.entities_json(), warning, stamp) != (
                row["text"], row["entities"], row["warning"], row["source_stamp"],
            ):
                await self.repo.save_preview(row, message, warning, stamp)
                self.repo.wake.set()
                return "Данные изменились. Подтвердите новый предпросмотр."
            if row["kind"] == "awards" and "Нет подтверждённых индивидуальных оценок." in message.text:
                return "Нет оценок для публикации наград."
            if awards is not None:
                destination = self.app.routing.current
                await self.app.notifications.stage_awards(
                    season.id, row["round_id"], awards[0], transport="auto", channel=str(destination.channel),
                    delivery=str(row["id"]), scope=destination.scope,
                )
            return await self._send(row, message, now, approval=True)

    async def refresh(self, row: Any, revision: int, chat_id: int) -> str:
        async with self.repo.dispatch_lock:
            await self._reconcile(datetime.now(UTC))
            fresh = await self.repo.get(row["id"])
            if not fresh or fresh["state"] != "ready" or fresh["revision"] != revision:
                return "Предпросмотр уже обработан или устарел."
            season = await self.app.seasons.get(fresh["season_id"])
            if season is None:
                return "Сезон недоступен."
            message, warning = await self.build_preview(fresh, season)
            await self.repo.save_preview(fresh, message, warning, await self._stamp(fresh, season))
            fresh = await self.repo.get(fresh["id"])
            await self.notify(fresh, chat_id=chat_id, record=fresh["owner_id"] == chat_id)
            return "Предпросмотр обновлён."

    async def test_preview(self, season: SeasonRecord, kind: str) -> tuple[FormattedMessage, str]:
        if kind == "standings":
            return await self.build_preview({"kind": kind}, season)
        facts = await self.app.results.season_facts(season.id)
        if not facts:
            raise LeagueDataError("В сезоне пока нет матчей.")
        if kind == "checkin":
            fixture = next((match for match in facts if match.status in UPCOMING
                            and match.home_participant_id and match.away_participant_id), None)
            if fixture is None:
                raise LeagueDataError("Нет запланированных матчей с известными командами.")
            return await self._checkin_message(fixture), ""
        return await self.build_preview({"kind": kind, "round_id": facts[-1].round_id}, season)
