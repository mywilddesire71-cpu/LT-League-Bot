"""Explicit, fail-closed routing for Telegram publications."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from aiogram import Bot
from aiogram.enums import ChatMemberStatus, ChatType

from config.settings import Settings
from database.db import Database


class ChannelRoutingError(ValueError):
    """Publication destination or authorization changed."""


@dataclass(frozen=True, slots=True)
class Destination:
    channel: str | int
    token: str
    season_id: int | None = None
    test_scope: str = ""

    @property
    def scope(self) -> str:
        return str(self.channel) if self.season_id is not None else self.test_scope

    @property
    def mode(self) -> str:
        return "PRODUCTION" if self.season_id is not None else "TEST"


class ChannelRouting:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.lock = asyncio.Lock()
        self._test_scope = ""
        self.current = Destination(settings.test_channel_id, uuid4().hex)

    async def verify(self, bot: Bot, telethon) -> int:
        target = self.settings.production_channel_id
        if target is None:
            raise ChannelRoutingError("Укажите PRODUCTION_CHANNEL_ID в окружении.")
        production = await bot.get_chat(target)
        testing = await bot.get_chat(self.settings.test_channel_id)
        if production.id == testing.id or production.type != ChatType.CHANNEL or production.id != target:
            raise ChannelRoutingError("Основной канал должен отличаться от тестового.")
        group_id = production.linked_chat_id
        if not group_id:
            raise ChannelRoutingError("У основного канала нет связанной группы обсуждений.")
        group = await bot.get_chat(group_id)
        if group.type != ChatType.SUPERGROUP or group.linked_chat_id != target:
            raise ChannelRoutingError("Bot API не подтвердил связь группы с основным каналом.")
        member = await bot.get_chat_member(target, bot.id)
        if member.status != ChatMemberStatus.CREATOR and (
            member.status != ChatMemberStatus.ADMINISTRATOR or not getattr(member, "can_post_messages", False)
        ):
            raise ChannelRoutingError("Боту нужно право публиковать сообщения в основном канале.")
        member = await bot.get_chat_member(group_id, bot.id)
        if member.status not in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}:
            raise ChannelRoutingError("Назначьте бота администратором группы, чтобы он получал комментарии.")
        await telethon.verify_channel_access(target, group_id)
        return target

    async def activate(self, season_id: int, target: int, actor: int) -> None:
        if target != self.settings.production_channel_id:
            raise ChannelRoutingError("Настройка основного канала изменилась.")
        async with self.db.transaction() as tx:
            season = await tx.fetchone("SELECT status FROM seasons WHERE id=?", (season_id,))
            if not season or season["status"] != "active":
                raise ChannelRoutingError("Для PRODUCTION нужен активный сезон.")
            binding = await tx.fetchone("SELECT channel_id FROM production_seasons WHERE season_id=?", (season_id,))
            if binding and binding["channel_id"] != target:
                raise ChannelRoutingError("Сезон закреплён за другим основным каналом.")
            if not binding:
                test_use = await tx.fetchone(
                    "SELECT 1 FROM match_results WHERE season_id=? UNION ALL "
                    "SELECT 1 FROM result_drafts WHERE season_id=? UNION ALL "
                    "SELECT 1 FROM match_result_history WHERE season_id=? UNION ALL "
                    "SELECT 1 FROM automation_jobs WHERE season_id=? AND (scope='' OR scope LIKE 'test:%') "
                    "AND state IN ('sending','sent','uncertain','stale') UNION ALL "
                    "SELECT 1 FROM standings_publications WHERE season_id=? AND status='sent' LIMIT 1",
                    (season_id,) * 5,
                )
                if test_use:
                    raise ChannelRoutingError("Сезон уже использовался для тестов. Активируйте новый чистый сезон.")
                await tx.execute(
                    "UPDATE automation_jobs SET state='inactive', error='Сезон закреплён за PRODUCTION' "
                    "WHERE season_id=? AND (scope='' OR scope LIKE 'test:%') AND state IN ('queued','retry','ready')", (season_id,),
                )
                await tx.execute(
                    "INSERT INTO production_seasons VALUES (?,?,?,?)",
                    (season_id, target, actor, datetime.now(UTC).isoformat()),
                )
            await tx.execute(
                "INSERT INTO active_publication_mode VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET "
                "season_id=excluded.season_id, channel_id=excluded.channel_id", (season_id, target),
            )
        self.current = Destination(target, uuid4().hex, season_id)

    async def restore(self) -> None:
        test_channel = str(self.settings.test_channel_id).casefold()
        await self.db.execute("INSERT OR IGNORE INTO legacy_test_destination VALUES (1,?)", (test_channel,))
        legacy = await self.db.fetchone("SELECT channel_id FROM legacy_test_destination WHERE id=1")
        self._test_scope = "" if legacy["channel_id"] == test_channel else f"test:{test_channel}"
        row = await self.db.fetchone(
            "SELECT p.season_id, p.channel_id FROM active_publication_mode p JOIN seasons s ON s.id=p.season_id "
            "JOIN production_seasons b ON b.season_id=p.season_id AND b.channel_id=p.channel_id "
            "WHERE s.status='active'"
        )
        if row and row["channel_id"] == self.settings.production_channel_id:
            self.current = Destination(row["channel_id"], uuid4().hex, row["season_id"])
        else:
            await self.test_mode()

    async def test_mode(self) -> None:
        await self.db.execute("DELETE FROM active_publication_mode")
        self.current = Destination(self.settings.test_channel_id, uuid4().hex, test_scope=self._test_scope)

    async def permits(self, season_id: int, destination: Destination | None = None) -> bool:
        selected = destination or self.current
        binding = await self.db.fetchone("SELECT channel_id FROM production_seasons WHERE season_id=?", (season_id,))
        if selected.season_id is None:
            return binding is None
        return selected.season_id == season_id and binding is not None and binding["channel_id"] == selected.channel

    async def authorize(self, expected: str | None, season_id: int | None) -> Destination:
        selected = self.current
        if expected != selected.token and (expected is not None or selected.mode == "PRODUCTION"):
            raise ChannelRoutingError("Канал назначения изменился. Откройте свежий предпросмотр.")
        if season_id is not None and not await self.permits(season_id, selected):
            raise ChannelRoutingError("Этот сезон не разрешён для выбранного канала.")
        return selected

