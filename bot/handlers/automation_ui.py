"""Admin controls and isolated discussion-group listener."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, MessageOriginChannel
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.automation_runtime import AutomationRuntime
from bot.callbacks import AutomationCB, MenuCB
from bot.context import AppContext
from bot.handlers.admin import _require_admin
from bot.handlers.results_common import safe_callback, show
from bot.preview import send_native_preview
from database.automation import LineupConflict
from database.league_repositories import LeagueDataError
from services.automation import KINDS, parse_lineup

logger = logging.getLogger(__name__)
_PAGE = 8
_STATUSES = {
    "queued": "Запланирована", "retry": "Ожидает повтора", "ready": "Ждёт подтверждения",
    "sending": "Отправляется", "sent": "Отправлена", "failed": "Ошибка", "cancelled": "Отменена",
    "inactive": "Снята с расписания", "expired": "Просрочена", "stale": "Неактуальна",
    "uncertain": "Отправка не подтверждена",
}


class AutomationStates(StatesGroup):
    time = State()
    lineup = State()


def _button(builder: InlineKeyboardBuilder, label: str, action: str, **fields: int | str) -> None:
    builder.button(text=label[:64], callback_data=AutomationCB(action=action, **fields))


def _lineup_markup(entry: int, side: str | None):
    builder = InlineKeyboardBuilder()
    if side:
        _button(builder, "✅ Принять / заменить", "lineup_accept", item=entry)
    _button(builder, "✏️ Исправить", "lineup_edit", item=entry)
    _button(builder, "❌ Отклонить", "lineup_reject", item=entry)
    return builder.adjust(1).as_markup()


def _job_label(row: Any, timezone: str) -> str:
    date = datetime.fromisoformat(row["due_at"]).astimezone(ZoneInfo(timezone))
    scope = f" · матч #{row['match_id']}" if row["match_id"] else f" · тур #{row['round_id']}" if row["round_id"] else ""
    return f"{date:%d.%m %H:%M} · {KINDS[row['kind']]}{scope}"


async def _apply_lineup(app: AppContext, entry: int, side: str | None, players: list[dict]) -> None:
    row = await app.automation.lineup(entry)
    facts = await app.results.match_facts(row["match_id"]) if row else None
    season = await app.seasons.get(row["season_id"]) if row else None
    if not row or not facts or not season or facts.status in ("finished", "cancelled"):
        raise LeagueDataError("Состав уже рассмотрен или отпись неактуальна.")
    start = datetime.combine(facts.match_date, facts.start_time, ZoneInfo(season.settings.timezone)).astimezone(UTC)
    if row["deadline"] != start.isoformat():
        raise LeagueDataError("Матч перенесён. Состав относится к старой отписи.")
    try:
        applied = await app.automation.decide_lineup(entry, side, players)
    except LineupConflict as exc:
        raise LeagueDataError(str(exc)) from exc
    if not applied:
        raise LeagueDataError("Состав уже рассмотрен или отпись неактуальна.")
    if side:
        await app.results.refresh_checkin_draft(row["match_id"])


def register_automation_handlers(router: Router) -> None:
    @router.callback_query(MenuCB.filter(F.action == "automation"))
    @router.callback_query(AutomationCB.filter())
    async def on_automation(
        callback: CallbackQuery, callback_data: MenuCB | AutomationCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        admin = callback.from_user.id
        _require_admin(admin, app)
        target = callback_data if isinstance(callback_data, AutomationCB) else AutomationCB(action="seasons")
        await state.clear()
        builder = InlineKeyboardBuilder()
        runtime = AutomationRuntime(app, bot)
        async with safe_callback(callback, bot, app):
            if target.action == "seasons":
                seasons, total = await app.seasons.list_page(target.page, _PAGE)
                for season in seasons:
                    _button(builder, season.name, "menu", season=season.id)
                if target.page > 1:
                    _button(builder, "⬅️ Предыдущие", "seasons", page=target.page - 1)
                if target.page * _PAGE < total:
                    _button(builder, "Следующие ➡️", "seasons", page=target.page + 1)
                builder.button(text="⬅️ Главное меню", callback_data=MenuCB(action="menu"))
                text = "<b>⏰ Автоматизация · выберите сезон</b>"
            elif target.action.startswith("lineup_"):
                row = await app.automation.lineup(target.item)
                if not row or row["state"] != "review" or row["job_state"] != "sent":
                    raise LeagueDataError("Состав уже рассмотрен или отпись неактуальна.")
                if target.action == "lineup_view":
                    text = f"<b>Состав · матч #{row['match_id']}</b>\n{escape(row['problem'] or '')}"
                    text += f"\n\n{escape(row['original'][:2200])}"
                    await show(callback, bot, text, _lineup_markup(row["id"], row["side"]))
                    return
                if target.action == "lineup_edit":
                    await state.set_data({"entry": target.item})
                    await state.set_state(AutomationStates.lineup)
                    text = ("Отправьте исправленный состав. Первая строка — клуб. Далее по одному "
                            "игроку на строку, например <code>Ник | ГК</code>. Позиция необязательна.")
                elif target.action == "lineup_accept":
                    if not row["side"] or not (players := json.loads(row["players"])):
                        raise LeagueDataError("Сначала исправьте клуб и состав.")
                    await _apply_lineup(app, target.item, row["side"], players)
                    text = "Состав принят."
                elif target.action == "lineup_reject":
                    await _apply_lineup(app, target.item, None, [])
                    text = "Состав отклонён."
                else:
                    raise LeagueDataError("Неизвестное действие.")
                _button(builder, "⬅️ К автоматизации", "menu", season=row["season_id"])
            else:
                season = await app.seasons.get(target.season)
                if season is None:
                    raise LeagueDataError("Сезон не найден.")
                common = {"season": season.id}
                if target.action in ("menu", "toggle"):
                    active = (await app.automation.options()).get(season.id, {})
                    if target.action == "toggle":
                        if target.kind not in KINDS:
                            raise LeagueDataError("Неизвестный тип задачи.")
                        enabled = target.kind not in active
                        await app.automation.enable(season.id, target.kind, admin, enabled)
                        app.automation.wake.set()
                        active = (await app.automation.options()).get(season.id, {})
                    due = (f"Отпись за {season.settings.lineup_deadline_minutes} мин · "
                           f"награды в {season.settings.round_awards_time:%H:%M} · "
                           f"таблица в {season.settings.standings_time:%H:%M}")
                    mode = "" if season.status == "active" else "\nЗадачи выполняются после активации сезона."
                    text = f"<b>⏰ {escape(season.name)}</b> · {escape(season.settings.timezone)}\n{due}{mode}"
                    for kind, label in KINDS.items():
                        _button(builder, f"{'✅' if kind in active else '⏸'} {label}", "toggle", **common, kind=kind)
                        _button(builder, f"🕒 Время · {label.lower()}", "time", **common, kind=kind)
                    _button(builder, "Ближайшие задачи", "jobs", **common)
                    _button(builder, "История и ошибки", "history", **common)
                    _button(builder, "Составы на проверке", "review", **common)
                    _button(builder, "Тестовый запуск", "test_menu", **common)
                    _button(builder, "⬅️ К сезонам", "seasons")
                elif target.action == "time":
                    if target.kind not in KINDS:
                        raise LeagueDataError("Неизвестный тип задачи.")
                    await state.set_data({"season": season.id, "kind": target.kind})
                    await state.set_state(AutomationStates.time)
                    text = ("Введите число минут до начала матча." if target.kind == "checkin"
                            else "Введите время в часовом поясе сезона, например <code>23:30</code>.")
                    _button(builder, "❌ Отмена", "menu", **common)
                elif target.action == "review":
                    rows = await app.automation.review_lineups(season.id)
                    for row in rows:
                        _button(builder, f"Матч #{row['match_id']} · заявка #{row['id']}", "lineup_view", item=row["id"])
                    text = "<b>Составы на проверке</b>" if rows else "Составов на проверке пока нет."
                    _button(builder, "⬅️ К автоматизации", "menu", **common)
                elif target.action in ("jobs", "history"):
                    if target.action == "jobs":
                        await runtime.reconcile(datetime.now(UTC))
                    items = await app.automation.jobs(season.id, history=target.action == "history")
                    text = "<b>История и ошибки</b>" if target.action == "history" else "<b>Ближайшие задачи</b>"
                    if not items:
                        text += "\nЗадач пока нет."
                    for row in items:
                        _button(builder, f"{_job_label(row, season.settings.timezone)} · {_STATUSES[row['state']]}",
                                "job", **common, item=row["id"])
                    _button(builder, "⬅️ К автоматизации", "menu", **common)
                elif target.action in ("test_menu", "test"):
                    if target.action == "test_menu":
                        text = "Тестовый запуск формирует только личный предпросмотр."
                        for kind, label in KINDS.items():
                            _button(builder, label, "test", **common, kind=kind)
                    else:
                        if target.kind not in KINDS:
                            raise LeagueDataError("Неизвестный тип задачи.")
                        message, warning = await runtime.test_preview(season, target.kind)
                        preview = await send_native_preview(bot, admin, message, app.settings.secret_values())
                        text = "Предпросмотр тестового запуска."
                        for note in (warning, preview.warning):
                            if note:
                                text += "\n" + escape(note)
                        if not preview.native_sent:
                            text += "\n\n" + escape(message.text)
                    _button(builder, "⬅️ К автоматизации", "menu", **common)
                else:
                    row = await app.automation.get(target.item)
                    if row is None or row["season_id"] != season.id:
                        raise LeagueDataError("Задача не найдена в этом сезоне.")
                    if target.action == "approve":
                        text = escape(await runtime.approve(row["id"], target.rev, datetime.now(UTC)))
                    elif target.action == "refresh":
                        text = escape(await runtime.refresh(row, target.rev, admin))
                    elif target.action in ("cancel", "snooze", "retry"):
                        if not await app.automation.control(row["id"], target.action, datetime.now(UTC), revision=target.rev):
                            raise LeagueDataError("Действие недоступно для этого статуса.")
                        app.automation.wake.set()
                        text = {"cancel": "Задача отменена.", "snooze": "Предпросмотр отложен на 15 минут.",
                                "retry": "Задача возвращена в очередь."}[target.action]
                    elif target.action == "job":
                        text = f"<b>{escape(_job_label(row, season.settings.timezone))}</b>\n{_STATUSES[row['state']]}"
                        if row["error"]:
                            text += "\n" + escape(row["error"])
                        if row["message_id"]:
                            text += f"\nСообщение #{row['message_id']}"
                        if row["state"] in ("queued", "retry", "ready", "failed"):
                            _button(builder, "❌ Отменить", "cancel", **common, item=row["id"], rev=row["revision"])
                        if row["state"] == "failed":
                            _button(builder, "🔁 Повторить", "retry", **common, item=row["id"], rev=row["revision"])
                        if row["state"] == "ready":
                            _button(builder, "👁 Предпросмотр", "refresh", **common, item=row["id"], rev=row["revision"])
                    else:
                        raise LeagueDataError("Неизвестное действие.")
                    _button(builder, "⬅️ К автоматизации", "menu", **common)
            await show(callback, bot, text, builder.adjust(1).as_markup())

    @router.message(AutomationStates.time)
    async def on_time(message: Message, state: FSMContext, app: AppContext) -> None:
        _require_admin(message.from_user.id, app)
        data = await state.get_data()
        try:
            await app.seasons.set_publication_time(
                data["season"], data["kind"], (message.text or "").strip(), actor_id=message.from_user.id,
            )
        except LeagueDataError as exc:
            await message.answer(str(exc), parse_mode=None)
            return
        await state.clear()
        app.automation.wake.set()
        builder = InlineKeyboardBuilder()
        _button(builder, "⬅️ К автоматизации", "menu", season=data["season"])
        await message.answer("Время сезона сохранено.", reply_markup=builder.as_markup())

    @router.message(AutomationStates.lineup)
    async def on_lineup_correction(message: Message, state: FSMContext, app: AppContext) -> None:
        _require_admin(message.from_user.id, app)
        data = await state.get_data()
        row = await app.automation.lineup(data["entry"])
        facts = await app.results.match_facts(row["match_id"]) if row else None
        try:
            if facts is None:
                raise LeagueDataError("Матч не найден.")
            side, players = parse_lineup(message.text or "", facts)
            await _apply_lineup(app, data["entry"], side, players)
        except (ValueError, LeagueDataError) as exc:
            await message.answer(str(exc), parse_mode=None)
            return
        await state.clear()
        await message.answer("Исправленный состав принят.")


def build_discussion_router() -> Router:
    router = Router(name="automation_discussion")
    linked: dict[str, tuple[datetime, int, int | None]] = {}

    @router.message(F.chat.type.in_({"group", "supergroup"}), F.text | F.is_automatic_forward)
    async def on_comment(message: Message, app: AppContext, bot: Bot) -> Any:
        repo = app.automation
        parent = message.reply_to_message
        root = message if message.is_automatic_forward else parent
        origin = root.forward_origin if root is not None and root.is_automatic_forward else None
        root_id = parent.message_id if parent else message.message_thread_id
        job = await repo.discussion_job(message.chat.id, root_id) if root_id else None
        if not job and not isinstance(origin, MessageOriginChannel):
            return UNHANDLED
        now = datetime.now(UTC)
        selected = app.routing.current
        channel = str(selected.channel)
        cached = linked.get(channel)
        if cached is None or cached[0] <= now:
            try:
                chat = await bot.get_chat(selected.channel)
            except TelegramAPIError:
                return UNHANDLED
            cached = (now + timedelta(minutes=5), chat.id, getattr(chat, "linked_chat_id", None))
            linked[channel] = cached
        _, channel_id, group_id = cached
        if message.chat.id != group_id:
            return UNHANDLED
        if isinstance(origin, MessageOriginChannel) and origin.chat.id == channel_id and root is not None:
            job = await repo.post_job(selected.channel, origin.message_id)
            if job:
                await repo.bind_discussion(message.chat.id, root.message_id, job["id"])
        if not job or selected != app.routing.current or not await app.routing.permits(job["season_id"], selected):
            return UNHANDLED
        if message.is_automatic_forward or (message.from_user and message.from_user.is_bot):
            return
        await repo.bind_discussion(message.chat.id, message.message_id, job["id"])
        if not message.text or len(message.text.splitlines()) < 2:
            return
        facts = await app.results.match_facts(job["match_id"])
        season = await app.seasons.get(job["season_id"])
        if facts is None or season is None or facts.status in ("cancelled", "finished"):
            return
        start = datetime.combine(facts.match_date, facts.start_time,
                                 ZoneInfo(season.settings.timezone)).astimezone(UTC)
        if job["deadline"] != start.isoformat():
            return
        author = message.from_user.id if message.from_user and not message.sender_chat else None
        side, players, problem = None, [], None
        try:
            side, players = parse_lineup(message.text, facts)
            club_id = facts.home_club_id if side == "home" else facts.away_club_id
            club = await app.clubs.get(club_id) if club_id else None
            if author is None or (club and club.manager_telegram_id and club.manager_telegram_id != author):
                problem = "Автор не подтверждён как менеджер клуба."
        except ValueError as exc:
            problem = str(exc)
        row = await repo.record_lineup(job, message.chat.id, message.message_id, author, message.text, side, players, problem)
        if row and row["state"] == "accepted":
            await app.results.refresh_checkin_draft(job["match_id"])
        elif row:
            try:
                await bot.send_message(
                    job["owner_id"], f"Состав на проверку · матч #{job['match_id']}\n{row['problem']}\n\n{message.text[:2200]}",
                    reply_markup=_lineup_markup(row["id"], row["side"] if players else None), parse_mode=None,
                )
            except TelegramAPIError:
                logger.warning("Не удалось уведомить администратора о составе #%d", row["id"])

    return router
