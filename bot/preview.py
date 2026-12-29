"""Нативное превью сообщения в личном чате администратора."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile

from config.logging import redact_secrets
from publishers.bot_api import to_aiogram_entities
from services.entities import FormattedMessage
from services.extraction import entities_from_aiogram
from services.publication_media import Banner
from services.verification import verify_message

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PreviewOutcome:
    native_sent: bool
    warning: str | None


async def resolve_emoji_fallbacks(bot: Bot, used_ids: set[str], known: dict[str, str]) -> dict[str, str]:
    """Запрашивает обычный символ Telegram для эмодзи без него в библиотеке."""
    missing = used_ids - known.keys()
    if not missing:
        return known
    try:
        stickers = await bot.get_custom_emoji_stickers(custom_emoji_ids=sorted(missing))
    except TelegramAPIError as exc:
        logger.warning("Не удалось получить символы Premium-эмодзи: %s", type(exc).__name__)
        return known
    return {
        **known,
        **{sticker.custom_emoji_id: sticker.emoji
           for sticker in stickers if sticker.custom_emoji_id in missing and sticker.emoji},
    }


async def send_native_preview(
    bot: Bot,
    chat_id: int,
    message: FormattedMessage,
    secrets: Iterable[str] = (),
    *,
    banner: Banner | None = None,
) -> PreviewOutcome:
    """Пытается показать сообщение с форматированием в чате администратора.

    Если Telegram в личном чате не сохранил Premium-эмодзи или отклонил запрос,
    возвращается предупреждение. Шаблон в базе при этом не меняется.
    """
    try:
        entities = to_aiogram_entities(message.entities)
        if banner:
            sent = await bot.send_photo(
                chat_id=chat_id, photo=BufferedInputFile(banner.content, banner.name),
                caption=message.text, caption_entities=entities, parse_mode=None,
            )
        else:
            sent = await bot.send_message(chat_id=chat_id, text=message.text, entities=entities)
    except TelegramAPIError as exc:
        description = str(getattr(exc, "message", None) or exc)
        detail = truncate(redact_secrets(description, secrets), 240)
        return PreviewOutcome(
            native_sent=False,
            warning=f"Нативное превью недоступно: {detail}",
        )
    except Exception as exc:  # noqa: BLE001 - превью не должно мешать основному сценарию
        logger.warning("Не удалось отправить нативное превью: %s", type(exc).__name__)
        return PreviewOutcome(
            native_sent=False,
            warning=f"Нативное превью недоступно: {type(exc).__name__}.",
        )

    verification = verify_message(
        message,
        sent.caption if banner else sent.text,
        entities_from_aiogram(sent.caption_entities if banner else sent.entities, strict=False),
    )
    if verification.ok:
        return PreviewOutcome(native_sent=True, warning=None)
    if not verification.custom_emoji_ok:
        warning = (
            "Нативное превью в этом чате пришло без Premium-эмодзи: Telegram ограничил "
            "отправку custom_emoji. Сохранённый шаблон не изменён, результат публикации "
            "будет проверен отдельно."
        )
    else:
        warning = (
            "Нативное превью пришло с изменённым форматированием. Сохранённый шаблон "
            "не изменён, результат публикации будет проверен отдельно."
        )
    return PreviewOutcome(native_sent=True, warning=warning)


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"
