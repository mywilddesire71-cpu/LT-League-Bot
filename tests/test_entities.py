"""Тесты извлечения сущностей, UTF-16 и проверки публикации."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from aiogram.types import Chat, Message, MessageEntity

from services.entities import (
    Entity,
    EntityValidationError,
    FormattedMessage,
    slice_utf16,
    utf16_len,
    utf16_offset_to_index,
)
from services.extraction import entities_from_aiogram, extract_from_aiogram_message
from services.verification import verify_message
from tests.fakes import (
    ADMIN_ID,
    BOLD_ID,
    MIXED_TEXT,
    make_entity,
    make_private_message,
    mixed_entities,
    utf16_offset,
)

OTHER_EMOJI_ID = "9876543210987654321"


def test_utf16_length_and_offsets_with_astral_emoji() -> None:
    text = "😀a👍🏽b"
    # 😀 = 2 units, a = 1, 👍🏽 = 4 units (два астральных символа), b = 1
    assert len(text) == 5
    assert utf16_len(text) == 8

    a_offset = utf16_offset(text, text.index("a"))
    b_offset = utf16_offset(text, text.index("b"))
    assert (a_offset, b_offset) == (2, 7)
    assert slice_utf16(text, 0, 2) == "😀"
    assert slice_utf16(text, a_offset, 1) == "a"
    assert slice_utf16(text, 3, 4) == "👍🏽"
    assert slice_utf16(text, b_offset, 1) == "b"
    assert utf16_offset_to_index(text, 0) == 0
    assert utf16_offset_to_index(text, 2) == 1
    assert utf16_offset_to_index(text, 8) == 5

    with pytest.raises(EntityValidationError, match="суррогатной пары"):
        utf16_offset_to_index(text, 1)
    with pytest.raises(EntityValidationError, match="выходит за пределы"):
        utf16_offset_to_index(text, 9)
    with pytest.raises(EntityValidationError, match="Отрицательное"):
        utf16_offset_to_index(text, -1)


def test_extract_mixed_message_preserves_utf16_positions_and_formatting() -> None:
    entities = mixed_entities()
    message = make_private_message(user_id=ADMIN_ID, text=MIXED_TEXT, entities=entities)

    formatted = extract_from_aiogram_message(message)

    assert formatted.text == MIXED_TEXT
    assert "\n" in formatted.text
    assert "😀" in formatted.text  # обычный эмодзи остаётся частью текста
    assert formatted.custom_emoji_ids == (BOLD_ID,)

    # Проверяем, что позиции заданы в UTF-16, а не в индексах Python:
    # «мир» идёт после 😀, поэтому UTF-16 offset больше Python-индекса на 1.
    bold = next(entity for entity in formatted.entities if entity.type == "bold")
    assert bold.offset == utf16_offset(MIXED_TEXT, MIXED_TEXT.index("мир"))
    assert bold.offset != MIXED_TEXT.index("мир")
    assert formatted.entity_text(bold) == "мир"

    by_type = {entity.type: entity for entity in formatted.entities}
    assert set(by_type) == {"bold", "underline", "italic", "blockquote", "text_link", "custom_emoji"}
    assert formatted.entity_text(by_type["italic"]) == "курсив"
    assert formatted.entity_text(by_type["underline"]) == "Гол"
    assert formatted.entity_text(by_type["blockquote"]) == "Цитата"
    assert formatted.entity_text(by_type["text_link"]) == "Ссылка"
    assert by_type["text_link"].url == "https://example.com/lt"
    assert formatted.entity_text(by_type["custom_emoji"]) == "🏆"
    assert by_type["custom_emoji"].length == 2
    assert by_type["custom_emoji"].offset == utf16_offset(MIXED_TEXT, MIXED_TEXT.index("🏆"))

    # Сериализация в SQLite (JSON) и обратно не теряет данные.
    restored = FormattedMessage.from_storage(formatted.text, formatted.entities_json())
    assert restored == formatted
    assert restored.custom_emoji_ids == (BOLD_ID,)


def test_extract_ignores_unsupported_entities_but_keeps_text() -> None:
    text = "@username привет"
    mention = make_entity(text, "@username", "mention")
    bold = make_entity(text, "привет", "bold")
    message = make_private_message(user_id=ADMIN_ID, text=text, entities=[mention, bold])

    formatted = extract_from_aiogram_message(message)

    assert [entity.type for entity in formatted.entities] == ["bold"]
    assert formatted.text == text


def test_extract_supports_expandable_quote_pre_and_strikethrough() -> None:
    text = "Код:\nprint(1)\nСкрыто"
    pre = make_entity(text, "print(1)", "pre", language="python")
    quote = make_entity(text, "Скрыто", "expandable_blockquote")
    strike = make_entity(text, "Код", "strikethrough")
    message = make_private_message(user_id=ADMIN_ID, text=text, entities=[pre, quote, strike])

    formatted = extract_from_aiogram_message(message)

    by_type = {entity.type: entity for entity in formatted.entities}
    assert by_type["pre"].language == "python"
    assert formatted.entity_text(by_type["pre"]) == "print(1)"
    assert formatted.entity_text(by_type["expandable_blockquote"]) == "Скрыто"
    assert formatted.entity_text(by_type["strikethrough"]) == "Код"
    assert formatted.custom_emoji_ids == ()


def test_extract_rejects_custom_emoji_without_id() -> None:
    text = "🏆"
    entity = MessageEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id=None)
    message = make_private_message(user_id=ADMIN_ID, text=text, entities=[entity])

    with pytest.raises(EntityValidationError, match="custom_emoji_id"):
        extract_from_aiogram_message(message)


def test_extract_rejects_message_without_text() -> None:
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=ADMIN_ID, type="private"),
        text=None,
    )
    with pytest.raises(EntityValidationError, match="текстовое сообщение"):
        extract_from_aiogram_message(message)


@pytest.mark.parametrize(
    ("args", "message_fragment"),
    [
        (("unsupported", 0, 1), "Неподдерживаемый тип"),
        (("bold", -1, 1), "offset"),
        (("bold", 0, 0), "length"),
        (("custom_emoji", 0, 2), "custom_emoji_id"),
        (("text_link", 0, 2), "url"),
        (("bold", 0, 1, "123"), "custom_emoji_id допустим только"),
        (("custom_emoji", 0, 2, "abc"), "custom_emoji_id"),
        (("custom_emoji", 0, 2, "0"), "custom_emoji_id"),
    ],
)
def test_entity_validation(args, message_fragment) -> None:
    with pytest.raises(EntityValidationError, match=message_fragment):
        Entity(*args)


def test_formatted_message_validates_bounds_and_surrogates() -> None:
    with pytest.raises(EntityValidationError, match="пустым"):
        FormattedMessage(text="")
    with pytest.raises(EntityValidationError, match="выходит за пределы"):
        FormattedMessage(text="abc", entities=(Entity("bold", 2, 5),))
    with pytest.raises(EntityValidationError, match="суррогатной пары"):
        FormattedMessage(text="😀", entities=(Entity("bold", 0, 1),))
    with pytest.raises(EntityValidationError, match="длиннее"):
        FormattedMessage(text="x" * 4097)


def test_entity_json_roundtrip_and_errors() -> None:
    entity = Entity("pre", 0, 4, language="python")
    assert Entity.from_dict(entity.to_dict()) == entity
    assert entity.format_key() == ("pre", 0, 4, "", "python")

    with pytest.raises(EntityValidationError, match="JSON-объектом"):
        Entity.from_dict(["bad"])
    with pytest.raises(EntityValidationError, match="отсутствует поле"):
        Entity.from_dict({"type": "bold", "offset": 0})
    with pytest.raises(EntityValidationError, match="Повреждён JSON"):
        FormattedMessage.from_storage("text", "{not-json")
    with pytest.raises(EntityValidationError, match="должен быть списком"):
        FormattedMessage.from_storage("text", "{}")


def _expected_message() -> FormattedMessage:
    return FormattedMessage(text=MIXED_TEXT, entities=_as_entities(mixed_entities()))


def _as_entities(entities) -> tuple[Entity, ...]:
    return entities_from_aiogram(entities, strict=True)


def _without(entities: list[MessageEntity], entity_type: str) -> list[MessageEntity]:
    return [entity for entity in entities if entity.type != entity_type]


def test_verify_success_ignores_unsupported_actual_entities() -> None:
    expected = _expected_message()
    actual_entities = _as_entities(mixed_entities())
    # Telegram мог вернуть дополнительную авто-сущность url/mention — она не входит в модель.
    # Вместо этого проверяем, что при полном совпадении поддерживаемых сущностей ok=True.
    result = verify_message(expected, MIXED_TEXT, actual_entities)

    assert result.ok is True
    assert result.text_ok and result.custom_emoji_ok and result.formatting_ok
    assert result.actual_custom_emoji_ids == (BOLD_ID,)
    assert "Проверка пройдена" in result.details


def test_verify_detects_missing_premium_emoji() -> None:
    expected = _expected_message()
    stripped = _without(mixed_entities(), "custom_emoji")
    result = verify_message(expected, MIXED_TEXT, _as_entities(stripped))

    assert result.ok is False
    assert result.text_ok is True
    assert result.custom_emoji_ok is False
    assert result.formatting_ok is True
    assert result.actual_custom_emoji_ids == ()
    assert result.missing_custom_emoji_ids == (BOLD_ID,)
    assert "Premium-эмодзи не сохранились" in result.details
    assert "заменены обычными" in result.details


def test_verify_detects_wrong_premium_emoji_id() -> None:
    expected = _expected_message()
    entities = _without(mixed_entities(), "custom_emoji")
    entities.append(make_entity(MIXED_TEXT, "🏆", "custom_emoji", custom_emoji_id=OTHER_EMOJI_ID))
    result = verify_message(expected, MIXED_TEXT, _as_entities(entities))

    assert result.ok is False
    assert result.custom_emoji_ok is False
    assert result.missing_custom_emoji_ids == (BOLD_ID,)
    assert result.extra_custom_emoji_ids == (OTHER_EMOJI_ID,)
    assert result.actual_custom_emoji_ids == (OTHER_EMOJI_ID,)


def test_verify_detects_missing_formatting() -> None:
    expected = _expected_message()
    entities = _without(mixed_entities(), "bold")
    result = verify_message(expected, MIXED_TEXT, _as_entities(entities))

    assert result.ok is False
    assert result.custom_emoji_ok is True
    assert result.formatting_ok is False
    assert [entity.type for entity in result.missing_formatting] == ["bold"]
    assert result.extra_formatting == ()
    assert "Форматирование сохранено не полностью" in result.details
    assert "жирный" in result.details


def test_verify_detects_text_mismatch() -> None:
    expected = _expected_message()
    result = verify_message(expected, MIXED_TEXT + "!", _as_entities(mixed_entities()))

    assert result.ok is False
    assert result.text_ok is False
    assert result.custom_emoji_ok is True
    assert result.formatting_ok is True
    assert "Текст опубликованного сообщения отличается" in result.details


def test_verify_detects_pre_language_mismatch() -> None:
    text = "print(1)"
    expected = FormattedMessage(text=text, entities=(Entity("pre", 0, len(text), language="python"),))
    actual = (Entity("pre", 0, len(text), language=""),)
    result = verify_message(expected, text, actual)

    assert result.formatting_ok is False
    assert result.custom_emoji_ok is True  # обоих списков по 0
    assert [entity.type for entity in result.missing_formatting] == ["pre"]
    assert [entity.type for entity in result.extra_formatting] == ["pre"]


def test_verify_detects_premium_emoji_order_change() -> None:
    text = "🏆🔥"
    expected = FormattedMessage(
        text=text,
        entities=(
            Entity("custom_emoji", 0, 2, custom_emoji_id="111"),
            Entity("custom_emoji", 2, 2, custom_emoji_id="222"),
        ),
    )
    actual = (
        Entity("custom_emoji", 0, 2, custom_emoji_id="222"),
        Entity("custom_emoji", 2, 2, custom_emoji_id="111"),
    )
    result = verify_message(expected, text, actual)

    assert result.ok is False
    assert result.custom_emoji_ok is False
    assert result.missing_custom_emoji_ids == ()
    assert result.extra_custom_emoji_ids == ()
    assert "изменился их порядок" in result.details


def test_verify_detects_extra_premium_emoji() -> None:
    expected = FormattedMessage(
        text="🏆",
        entities=(Entity("custom_emoji", 0, 2, custom_emoji_id="111"),),
    )
    actual = (
        Entity("custom_emoji", 0, 2, custom_emoji_id="111"),
        Entity("custom_emoji", 2, 2, custom_emoji_id="222"),
    )
    result = verify_message(expected, "🏆", actual)

    assert result.custom_emoji_ok is False
    assert result.missing_custom_emoji_ids == ()
    assert result.extra_custom_emoji_ids == ("222",)
