"""Сбор реального состояния системы для раздела «Статус системы»."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from config.settings import Settings
from database.repositories import PublicationRepository, TemplateRepository
from publishers.base import TelethonStatus
from publishers.bot_api import explain_bot_api_error
from publishers.telethon_mtproto import TelethonPublisher

_ADMIN_STATUSES = {"administrator", "creator"}


@dataclass(frozen=True, slots=True)
class SystemStatus:
    timezone: str
    local_time: str
    bot_id: int | None
    bot_username: str | None
    bot_error: str | None
    channel_id: str
    channel_title: str | None
    channel_ok: bool
    channel_note: str
    telethon: TelethonStatus
    templates_count: int
    publications_total: int
    publications_verified: int


def _status_value(status: object) -> str:
    value = getattr(status, "value", status)
    return str(value)


async def collect_system_status(
    *,
    bot: Bot,
    settings: Settings,
    telethon: TelethonPublisher,
    templates: TemplateRepository,
    publications: PublicationRepository,
    destination: int | str | None = None,
) -> SystemStatus:
    secrets = settings.secret_values()
    local_time = datetime.now(ZoneInfo(settings.timezone)).strftime("%d.%m.%Y %H:%M:%S %Z")

    bot_id: int | None = None
    bot_username: str | None = None
    bot_error: str | None = None
    try:
        me = await bot.me()
        bot_id = me.id
        bot_username = me.username
    except TelegramAPIError as exc:
        bot_error = explain_bot_api_error(exc, secrets)
        bot_id = getattr(bot, "id", None)
    except Exception as exc:  # noqa: BLE001 - статус не должен падать
        bot_error = f"Не удалось получить данные бота: {type(exc).__name__}."
        bot_id = getattr(bot, "id", None)

    target = destination if destination is not None else settings.test_channel_id
    channel_id = str(target)
    channel_title: str | None = None
    channel_ok = False
    channel_note = ""

    check_bot_id = bot_id or getattr(bot, "id", None)
    try:
        chat = await bot.get_chat(target)
        channel_title = getattr(chat, "title", None) or getattr(chat, "full_name", None)
        if check_bot_id is None:
            channel_note = "не удалось определить ID бота для проверки прав"
        else:
            member = await bot.get_chat_member(target, check_bot_id)
            status = _status_value(member.status)
            can_post = getattr(member, "can_post_messages", None)
            if status in _ADMIN_STATUSES and can_post is not False:
                channel_ok = True
                channel_note = (
                    "доступен, бот — создатель канала"
                    if status == "creator"
                    else "доступен, бот — администратор канала"
                )
            elif status in _ADMIN_STATUSES:
                channel_note = "бот — администратор канала, но без права публикации сообщений"
            else:
                channel_note = (
                    f"бот не является администратором канала (статус: {status}) — "
                    "публикация в канал невозможна"
                )
    except TelegramAPIError as exc:
        channel_note = explain_bot_api_error(exc, secrets)
    except Exception as exc:  # noqa: BLE001
        channel_note = f"Не удалось проверить канал: {type(exc).__name__}."

    telethon_status = await telethon.get_status()
    stats = await publications.stats(channel_id)
    return SystemStatus(
        timezone=settings.timezone,
        local_time=local_time,
        bot_id=bot_id,
        bot_username=bot_username,
        bot_error=bot_error,
        channel_id=channel_id,
        channel_title=channel_title,
        channel_ok=channel_ok,
        channel_note=channel_note,
        telethon=telethon_status,
        templates_count=await templates.count(),
        publications_total=stats.total,
        publications_verified=stats.verified,
    )
