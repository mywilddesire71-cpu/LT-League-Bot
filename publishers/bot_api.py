"""Публикация через Telegram Bot API (aiogram)."""

from __future__ import annotations

import logging
from collections.abc import Iterable

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import Message, MessageEntity

from config.logging import redact_secrets
from config.settings import Settings
from publishers.base import METHOD_BOT_API, PublicationOutcome
from services.entities import Entity, FormattedMessage
from services.extraction import entities_from_aiogram
from services.verification import verify_message

logger = logging.getLogger(__name__)

BOT_API_CUSTOM_EMOJI_NOTE = (
    "По документации Telegram Bot API custom emoji доступны только ботам, купившим "
    "дополнительные username на Fragment, либо в сообщениях, которые бот отправляет "
    "напрямую в личные, групповые и супергрупповые чаты, если у владельца бота есть "
    "Telegram Premium. Для каналов Bot API обычно не сохраняет custom emoji. "
    "Для публикации в канал используйте способ Telethon с Premium-аккаунтом."
)


def to_aiogram_entities(entities: Iterable[Entity]) -> list[MessageEntity]:
    result: list[MessageEntity] = []
    for entity in entities:
        kwargs: dict[str, object] = {
            "type": entity.type,
            "offset": entity.offset,
            "length": entity.length,
        }
        if entity.type == "custom_emoji":
            kwargs["custom_emoji_id"] = entity.custom_emoji_id
        elif entity.type == "text_link":
            kwargs["url"] = entity.url
        elif entity.type == "pre":
            kwargs["language"] = entity.language or ""
        result.append(MessageEntity(**kwargs))  # type: ignore[arg-type]
    return result


def explain_bot_api_error(
    exc: Exception,
    secrets: Iterable[str] = (),
) -> str:
    """Превращает ошибку Bot API в понятное описание без секретов."""
    fallback = str(exc) or type(exc).__name__
    description = str(getattr(exc, "message", None) or fallback).strip()
    lowered = description.lower()

    if isinstance(exc, TelegramRetryAfter):
        base = (
            "Telegram ограничил частоту запросов (Flood Control). "
            f"Повторите попытку через {exc.retry_after} с. Автоматический повтор не выполняется."
        )
    elif isinstance(exc, TelegramMigrateToChat):
        base = (
            "Чат мигрировал в супергруппу/канал с другим ID: "
            f"{exc.migrate_to_chat_id}. Обновите TEST_CHANNEL_ID."
        )
    elif isinstance(exc, TelegramUnauthorizedError):
        base = "Telegram отклонил BOT_TOKEN (Unauthorized). Проверьте токен в .env."
    elif isinstance(exc, TelegramNetworkError):
        base = "Сетевая ошибка при обращении к Telegram Bot API. Проверьте подключение."
    elif "chat not found" in lowered or "peer_id_invalid" in lowered:
        base = (
            "Тестовый канал не найден или бот не добавлен в него. "
            "Проверьте TEST_CHANNEL_ID и права бота."
        )
    elif (
        "not enough rights" in lowered
        or "chat_write_forbidden" in lowered
        or "chat_admin_required" in lowered
    ):
        base = (
            "У бота нет прав на публикацию сообщений в тестовом канале. "
            "Назначьте бота администратором канала с правом публикации."
        )
    elif "custom_emoji" in lowered or "custom emoji" in lowered:
        base = "Telegram отклонил Premium-эмодзи (custom_emoji)."
    elif "message is too long" in lowered or "too long" in lowered:
        base = "Сообщение превышает лимит длины Telegram (4096 символов)."
    else:
        base = "Telegram Bot API отклонил запрос."

    parts = [base]
    if description and not isinstance(exc, TelegramUnauthorizedError):
        parts.append(f"Ответ Telegram: {description}.")
    if "custom_emoji" in lowered or "custom emoji" in lowered:
        parts.append(BOT_API_CUSTOM_EMOJI_NOTE)
    return redact_secrets(" ".join(parts), secrets)


class BotApiPublisher:
    """Отправляет сообщение от имени бота и сверяет фактический ответ Telegram."""

    method = METHOD_BOT_API

    def __init__(self, settings: Settings) -> None:
        self._secrets = settings.secret_values()

    async def publish(
        self,
        bot: Bot,
        channel_id: int | str,
        message: FormattedMessage,
    ) -> PublicationOutcome:
        channel_label = str(channel_id)
        try:
            sent = await bot.send_message(
                chat_id=channel_id,
                text=message.text,
                entities=to_aiogram_entities(message.entities),
            )
        except TelegramAPIError as exc:
            return PublicationOutcome(
                method=self.method,
                sent=False,
                channel_id=channel_label,
                error=explain_bot_api_error(exc, self._secrets),
                delivery_unknown=isinstance(exc, (TelegramNetworkError, TelegramServerError)),
            )
        except Exception as exc:  # noqa: BLE001 - ошибка не должна ронять обработчик
            logger.error("Неожиданная ошибка Bot API: %s", type(exc).__name__)
            detail = redact_secrets(f"{type(exc).__name__}: {exc}", self._secrets)
            return PublicationOutcome(
                method=self.method,
                sent=False,
                channel_id=channel_label,
                error=f"Непредвиденная ошибка при публикации через Bot API: {detail}",
                delivery_unknown=True,
            )

        actual_text = sent.text if isinstance(sent, Message) else None
        actual_entities = (
            entities_from_aiogram(sent.entities, strict=False)
            if isinstance(sent, Message)
            else ()
        )
        verification = verify_message(message, actual_text, actual_entities)
        return PublicationOutcome(
            method=self.method,
            sent=True,
            channel_id=channel_label,
            message_id=sent.message_id if isinstance(sent, Message) else None,
            verification=verification,
        )
