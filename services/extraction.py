"""Извлечение сущностей из входящих сообщений Telegram (aiogram)."""

from __future__ import annotations

from collections.abc import Iterable

from aiogram.types import Message, MessageEntity

from services.entities import (
    CUSTOM_EMOJI,
    SUPPORTED_ENTITY_TYPES,
    Entity,
    EntityValidationError,
    FormattedMessage,
)


def _entity_from_aiogram(entity: MessageEntity, *, strict: bool) -> Entity | None:
    entity_type = entity.type
    if entity_type not in SUPPORTED_ENTITY_TYPES:
        return None
    try:
        if entity_type == CUSTOM_EMOJI:
            if not entity.custom_emoji_id:
                raise EntityValidationError(
                    "В сущности custom_emoji отсутствует custom_emoji_id."
                )
            return Entity(
                type=entity_type,
                offset=entity.offset,
                length=entity.length,
                custom_emoji_id=entity.custom_emoji_id,
            )
        if entity_type == "text_link":
            if not entity.url:
                raise EntityValidationError("В сущности text_link отсутствует url.")
            return Entity(
                type=entity_type,
                offset=entity.offset,
                length=entity.length,
                url=entity.url,
            )
        if entity_type == "pre":
            return Entity(
                type=entity_type,
                offset=entity.offset,
                length=entity.length,
                language=entity.language or "",
            )
        return Entity(type=entity_type, offset=entity.offset, length=entity.length)
    except EntityValidationError:
        if strict:
            raise
        return None


def entities_from_aiogram(
    entities: Iterable[MessageEntity] | None,
    *,
    strict: bool,
) -> tuple[Entity, ...]:
    """Конвертирует сущности aiogram в канонические Entity.

    strict=True используется для входящих сообщений администратора (ошибка
    не маскируется), strict=False — для ответа Telegram при проверке.
    Неподдерживаемые типы (url, mention, hashtag и т.п.) игнорируются:
    Telegram восстанавливает их по тексту автоматически.
    """
    result: list[Entity] = []
    for item in entities or ():
        converted = _entity_from_aiogram(item, strict=strict)
        if converted is not None:
            result.append(converted)
    return tuple(result)


def extract_from_aiogram_message(message: Message) -> FormattedMessage:
    """Извлекает текст, custom_emoji, позиции и форматирование из сообщения."""
    if not message.text:
        raise EntityValidationError(
            "Нужно текстовое сообщение с Premium-эмодзи (вложения не поддерживаются)."
        )
    entities = entities_from_aiogram(message.entities, strict=True)
    return FormattedMessage(text=message.text, entities=entities)
