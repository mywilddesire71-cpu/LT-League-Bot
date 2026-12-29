"""Parsing explicit and sequential Telegram rating-emoji assignments."""

from __future__ import annotations

import re
from dataclasses import dataclass

from services.entities import FormattedMessage, slice_utf16, utf16_len

RATING_KEYS = range(30, 101)
_SCORE = r"(?:[3-9]|10)(?:[.,][0-9])?"
_LABEL = re.compile(rf"[\s;,]*({_SCORE})\s*[:=]?\s*")


@dataclass(frozen=True, slots=True)
class RatingEmoji:
    rating: int
    custom_emoji_id: str
    fallback: str


def rating_label(rating: int) -> str:
    return f"{rating // 10}.{rating % 10}"


def parse_rating_key(text: str) -> int:
    text = text.strip().replace(",", ".")
    if re.fullmatch(_SCORE, text) is None:
        raise ValueError("Укажите оценку от 3.0 до 10.0 с точностью до десятых.")
    units, _, tenths = text.partition(".")
    key = 10 * int(units) + int(tenths or 0)
    if key not in RATING_KEYS:
        raise ValueError("Оценка должна быть от 3.0 до 10.0.")
    return key


def parse_rating_emojis(message: FormattedMessage, *, start: int | None = None) -> tuple[RatingEmoji, ...]:
    """Without a start key, every custom emoji must have an explicit label."""
    entities = message.custom_emoji_entities
    if not entities or len(entities) > len(RATING_KEYS):
        raise ValueError("Отправьте от 1 до 71 Premium-эмодзи.")
    assignments: list[RatingEmoji] = []
    cursor = 0
    key = start
    for entity in entities:
        if entity.offset < cursor:
            raise ValueError("Premium-эмодзи в сообщении перекрываются.")
        gap = slice_utf16(message.text, cursor, entity.offset - cursor)
        if start is None:
            if (label := _LABEL.fullmatch(gap)) is None:
                raise ValueError("Перед каждым Premium-эмодзи укажите оценку, например «8,7: 🟩».")
            key = parse_rating_key(label[1])
        else:
            if re.fullmatch(r"[\s;,—]*", gap) is None:
                raise ValueError("В последовательности допустимы только Premium-эмодзи и «—» для пропуска.")
            assert key is not None
            key += gap.count("—")
        if key not in RATING_KEYS:
            raise ValueError("Импорт выходит за границы 3.0–10.0.")
        assert entity.custom_emoji_id is not None
        assignments.append(RatingEmoji(key, entity.custom_emoji_id, message.entity_text(entity)))
        if start is not None:
            key += 1
        cursor = entity.offset + entity.length
    tail = slice_utf16(message.text, cursor, utf16_len(message.text) - cursor)
    if re.fullmatch(r"[\s;,]*", tail) is None:
        raise ValueError("После последнего эмодзи допустимы только пробелы или разделители.")
    if len({item.rating for item in assignments}) != len(assignments):
        raise ValueError("Одна и та же оценка указана несколько раз.")
    if len({item.custom_emoji_id for item in assignments}) != len(assignments):
        raise ValueError("Один Premium-эмодзи указан для нескольких оценок.")
    return tuple(assignments)
