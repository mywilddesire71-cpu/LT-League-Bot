"""Private delivery on the existing scheduler heartbeat."""

import asyncio
import json
import logging
from datetime import datetime, timedelta
from html import escape
from time import monotonic

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.public_center import fixture_label
from bot.public_navigation import button
from services.rating_emojis import rating_label

logger = logging.getLogger(__name__)
_BATCH_SEND = 8
_MAX_ATTEMPTS = 5


class NotificationRuntime:
    def __init__(self, app, bot) -> None:
        self.app = app
        self.bot = bot
        self.repo = app.notifications

    async def tick(self, now: datetime) -> None:
        started = monotonic()
        await self.repo.discover(now)
        for index in range(_BATCH_SEND):
            elapsed = monotonic() - started
            if index and elapsed >= 3:
                return
            current = now + timedelta(seconds=elapsed)
            row = await self.repo.next_due(current)
            if row is None:
                return
            if await self._deliver(row, current):
                return

    async def _deliver(self, row, now: datetime) -> bool:
        identifier = row["id"]
        user = row["telegram_id"]
        matches = (await self.repo.recipients(row, 0, user=user)
                   if await self.repo.event_valid(row, now) else [])
        text, markup = await self._message(row, matches) if matches else (None, None)
        if not await self.repo.claim(identifier):
            return False
        if not text:
            await self.repo.finish(identifier, "cancelled")
            return False
        try:
            async with asyncio.timeout(8):
                await self.bot.send_message(user, text, parse_mode="HTML", reply_markup=markup)
        except TelegramRetryAfter as exc:
            resume = now + timedelta(seconds=max(1, exc.retry_after))
            await self.repo.finish(identifier, "queued" if row["attempts"] + 1 < _MAX_ATTEMPTS else "failed",
                                   resume=resume)
            return True
        except TelegramForbiddenError:
            await self.repo.disable(user)
            await self.repo.finish(identifier, "failed")
        except TelegramBadRequest:
            await self.repo.finish(identifier, "failed")
        except (TelegramAPIError, OSError, TimeoutError) as exc:
            # Bot API may have accepted the send before the connection failed.
            logger.warning("Статус личного уведомления неизвестен (%s)", type(exc).__name__)
            await self.repo.finish(identifier, "uncertain", resume=now + timedelta(seconds=30))
            return True
        else:
            await self.repo.finish(identifier, "sent")
        return False

    async def _message(self, event, matches):
        kinds = {row["kind"] for row in matches}
        personal = next((row for row in matches if row["kind"] != "following"), None)
        builder = InlineKeyboardBuilder()
        if personal and personal["target"]:
            button(builder, "Профиль игрока", "profile", personal["target"])
        match_id = event["match_id"]
        if event["kind"] == "awards":
            round_row = await self.app.db.fetchone("SELECT title FROM schedule_rounds WHERE id=?", (event["ref"],))
            if not round_row:
                return None, None
            titles = []
            if "team" in kinds:
                titles.append("Вы в символической сборной тура")
            if "award" in kinds:
                titles.append("Вы — игрок тура")
            snippets = [f"<b>{escape(round_row['title'])}</b>", *titles]
        else:
            match = await self.app.public.match_card(match_id)
            if not match:
                return None, None
            snippets = [f"<b>{escape(fixture_label(match))}</b>"]
            if event["kind"] == "result":
                if personal:
                    stats = await self.app.db.fetchone(
                        """SELECT p.nickname,p.goals,p.assists,p.saves,
                                  json_extract(mr.snapshot_json,'$.players.' || json_quote(p.player_key) || '.value') AS rating
                           FROM match_player_stats p
                           LEFT JOIN match_ratings mr ON mr.result_id=p.result_id AND json_valid(mr.snapshot_json)
                           WHERE p.result_id=? AND p.player_key=?""",
                        (match["result_id"], personal["player_key"]),
                    )
                    if stats:
                        snippets.append(f"{escape(stats['nickname'])} · {stats['goals']} гол. · "
                                        f"{stats['assists']} асс. · {stats['saves']} сейв.")
                        if stats["rating"] is not None:
                            snippets.append(f"Оценка {rating_label(stats['rating'])}")
                    if "mvp" in kinds:
                        snippets.append("MVP матча")
                else:
                    snippets.append("Результат по подписке")
            else:
                headings = {
                    "move": "Матч перенесён", "checkin": "Опубликована отпись",
                    "reminder": "До матча ≤ 30 минут",
                }
                snippets.append(headings[event["kind"]])
                if event["kind"] == "move":
                    old = datetime.fromisoformat(json.loads(event["extras"])["from"])
                    snippets.append(f"Было · {old:%d.%m %H:%M} (UTC{old:%z})")
                snippets.append(f"{match['match_date']} · {match['start_time'][:5]} {escape(match['timezone'])}")
            button(builder, "Центр матча", "match", match_id)
        button(builder, "Уведомления", "notifications")
        return "\n".join(snippets), builder.adjust(1).as_markup()
