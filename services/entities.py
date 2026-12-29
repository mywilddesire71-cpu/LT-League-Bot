"""Модель форматированного сообщения и работа с UTF-16 смещениями Telegram.

Telegram (и Bot API, и MTProto/Telethon) задаёт offset/length сущностей
в UTF-16 code units. В Python строки хранятся в кодовых точках Unicode,
поэтому для эмодзи вне BMP (например, 😀) один символ Python занимает
два UTF-16 code units. Все преобразования выполняются в этом модуле.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

MAX_MESSAGE_UTF16_UNITS = 4096

CUSTOM_EMOJI = "custom_emoji"

FORMATTING_ENTITY_TYPES: frozenset[str] = frozenset(
    {
        "bold",
        "italic",
        "underline",
        "strikethrough",
        "spoiler",
        "blockquote",
        "expandable_blockquote",
        "code",
        "pre",
        "text_link",
    }
)
SUPPORTED_ENTITY_TYPES: frozenset[str] = FORMATTING_ENTITY_TYPES | {CUSTOM_EMOJI}

ENTITY_TYPE_LABELS: dict[str, str] = {
    "bold": "жирный",
    "italic": "курсив",
    "underline": "подчёркнутый",
    "strikethrough": "зачёркнутый",
    "spoiler": "спойлер",
    "blockquote": "цитата",
    "expandable_blockquote": "раскрываемая цитата",
    "code": "моноширинный код",
    "pre": "блок кода",
    "text_link": "ссылка",
    "custom_emoji": "Premium-эмодзи",
}


class EntityValidationError(ValueError):
    """Некорректная сущность сообщения или смещение UTF-16."""


def utf16_len(text: str) -> int:
    """Длина строки в UTF-16 code units (как считает Telegram)."""
    return len(text.encode("utf-16-le")) // 2


def utf16_offset_to_index(text: str, offset: int) -> int:
    """Переводит UTF-16 смещение в индекс символа Python.

    Смещение, попадающее внутрь суррогатной пары, считается некорректным.
    """
    if offset < 0:
        raise EntityValidationError(f"Отрицательное UTF-16 смещение: {offset}.")
    if offset == 0:
        return 0
    units = 0
    for index, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if units == offset:
            return index
        if units + width > offset:
            raise EntityValidationError(
                f"UTF-16 смещение {offset} попадает внутрь суррогатной пары."
            )
        units += width
    if units == offset:
        return len(text)
    raise EntityValidationError(
        f"UTF-16 смещение {offset} выходит за пределы текста (длина {units})."
    )


def slice_utf16(text: str, offset: int, length: int) -> str:
    """Возвращает фрагмент текста по UTF-16 смещению и длине."""
    if length < 0:
        raise EntityValidationError(f"Отрицательная длина сущности: {length}.")
    start = utf16_offset_to_index(text, offset)
    end = utf16_offset_to_index(text, offset + length)
    return text[start:end]


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EntityValidationError(f"Поле {name} должно быть целым числом.")
    return value


@dataclass(frozen=True, slots=True)
class Entity:
    """Сущность Telegram в каноническом виде (offset/length — в UTF-16)."""

    type: str
    offset: int
    length: int
    custom_emoji_id: str | None = None
    url: str | None = None
    language: str | None = None

    def __post_init__(self) -> None:
        if self.type not in SUPPORTED_ENTITY_TYPES:
            raise EntityValidationError(f"Неподдерживаемый тип сущности: {self.type!r}.")
        offset = _require_int(self.offset, "offset")
        length = _require_int(self.length, "length")
        if offset < 0:
            raise EntityValidationError("offset сущности не может быть отрицательным.")
        if length <= 0:
            raise EntityValidationError("length сущности должен быть положительным.")

        if self.type == CUSTOM_EMOJI:
            raw_id = self.custom_emoji_id
            if isinstance(raw_id, bool) or raw_id is None:
                raise EntityValidationError("Для custom_emoji не указан custom_emoji_id.")
            if isinstance(raw_id, int):
                raw_id = str(raw_id)
            if not isinstance(raw_id, str) or not raw_id.isdigit() or int(raw_id) <= 0:
                raise EntityValidationError(
                    "custom_emoji_id должен быть положительным целым числом в виде строки."
                )
            object.__setattr__(self, "custom_emoji_id", str(int(raw_id)))
            object.__setattr__(self, "url", None)
            object.__setattr__(self, "language", None)
        else:
            if self.custom_emoji_id is not None:
                raise EntityValidationError(
                    "custom_emoji_id допустим только для сущности custom_emoji."
                )
            if self.type == "text_link":
                if not isinstance(self.url, str) or not self.url.strip():
                    raise EntityValidationError("Для text_link не указан url.")
                object.__setattr__(self, "language", None)
            elif self.type == "pre":
                language = self.language or ""
                if not isinstance(language, str):
                    raise EntityValidationError("Поле language должно быть строкой.")
                object.__setattr__(self, "language", language)
                object.__setattr__(self, "url", None)
            else:
                object.__setattr__(self, "url", None)
                object.__setattr__(self, "language", None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "offset": self.offset,
            "length": self.length,
            "custom_emoji_id": self.custom_emoji_id,
            "url": self.url,
            "language": self.language,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Entity:
        if not isinstance(data, dict):
            raise EntityValidationError("Сущность должна быть JSON-объектом.")
        try:
            entity_type = data["type"]
            offset = data["offset"]
            length = data["length"]
        except KeyError as exc:
            raise EntityValidationError(f"В сущности отсутствует поле {exc.args[0]!r}.") from exc
        return cls(
            type=entity_type,
            offset=offset,
            length=length,
            custom_emoji_id=data.get("custom_emoji_id"),
            url=data.get("url"),
            language=data.get("language"),
        )

    def format_key(self) -> tuple[str, int, int, str, str]:
        """Ключ для сравнения форматирования (без custom_emoji)."""
        return (self.type, self.offset, self.length, self.url or "", self.language or "")


def describe_entity(entity: Entity) -> str:
    """Короткое человекочитаемое описание сущности для отчётов."""
    label = ENTITY_TYPE_LABELS.get(entity.type, entity.type)
    base = f"{label} [{entity.offset}:{entity.offset + entity.length}]"
    if entity.type == CUSTOM_EMOJI:
        return f"{base} · ID {entity.custom_emoji_id}"
    if entity.type == "text_link":
        return f"{base} · {entity.url}"
    if entity.type == "pre" and entity.language:
        return f"{base} · {entity.language}"
    return base


@dataclass(frozen=True, slots=True)
class FormattedMessage:
    """Текст сообщения и его сущности. Сериализуется в SQLite как JSON."""

    text: str
    entities: tuple[Entity, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text:
            raise EntityValidationError("Текст сообщения не может быть пустым.")
        total_units = utf16_len(self.text)
        if total_units > MAX_MESSAGE_UTF16_UNITS:
            raise EntityValidationError(
                f"Сообщение длиннее {MAX_MESSAGE_UTF16_UNITS} UTF-16 символов "
                f"({total_units}) и не может быть отправлено Telegram."
            )
        normalized: list[Entity] = []
        for entity in self.entities:
            if not isinstance(entity, Entity):
                raise EntityValidationError("entities должен содержать объекты Entity.")
            end = entity.offset + entity.length
            if end > total_units:
                raise EntityValidationError(
                    f"Сущность {entity.type} выходит за пределы текста "
                    f"({entity.offset}+{entity.length} > {total_units})."
                )
            # Проверяет, что границы не разрывают суррогатную пару.
            utf16_offset_to_index(self.text, entity.offset)
            utf16_offset_to_index(self.text, end)
            normalized.append(entity)
        normalized.sort(key=lambda item: (item.offset, item.length, item.type))
        object.__setattr__(self, "entities", tuple(normalized))

    @property
    def custom_emoji_entities(self) -> tuple[Entity, ...]:
        return tuple(entity for entity in self.entities if entity.type == CUSTOM_EMOJI)

    @property
    def custom_emoji_ids(self) -> tuple[str, ...]:
        return tuple(
            entity.custom_emoji_id
            for entity in self.custom_emoji_entities
            if entity.custom_emoji_id is not None
        )

    @property
    def formatting_entities(self) -> tuple[Entity, ...]:
        return tuple(entity for entity in self.entities if entity.type != CUSTOM_EMOJI)

    def entity_text(self, entity: Entity) -> str:
        """Текст, покрытый сущностью (с корректным учётом UTF-16)."""
        return slice_utf16(self.text, entity.offset, entity.length)

    def entities_json(self) -> str:
        return json.dumps(
            [entity.to_dict() for entity in self.entities],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @classmethod
    def from_storage(cls, text: str, entities_json: str) -> FormattedMessage:
        try:
            raw = json.loads(entities_json)
        except (TypeError, json.JSONDecodeError) as exc:
            raise EntityValidationError("Повреждён JSON сущностей шаблона.") from exc
        if not isinstance(raw, list):
            raise EntityValidationError("JSON сущностей шаблона должен быть списком.")
        return cls(text=text, entities=tuple(Entity.from_dict(item) for item in raw))
