"""Тесты публикатора Telegram Bot API (через фейковую HTTP-сессию aiogram)."""

from __future__ import annotations

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.methods import SendMessage

from publishers.base import METHOD_BOT_API
from publishers.bot_api import (
    BOT_API_CUSTOM_EMOJI_NOTE,
    BotApiPublisher,
    explain_bot_api_error,
    to_aiogram_entities,
)
from services.entities import Entity, FormattedMessage
from services.extraction import entities_from_aiogram
from tests.fakes import (
    ADMIN_ID,
    BOLD_ID,
    BOT_TOKEN,
    MIXED_TEXT,
    TEST_CHANNEL_ID,
    FakeSession,
    make_bot,
    mixed_entities,
)


def make_message() -> FormattedMessage:
    return FormattedMessage(
        text=MIXED_TEXT,
        entities=entities_from_aiogram(mixed_entities(), strict=True),
    )


def send_method() -> SendMessage:
    return SendMessage(chat_id=TEST_CHANNEL_ID, text="x")


def test_to_aiogram_entities_roundtrip_all_types() -> None:
    entities = (
        Entity("custom_emoji", 0, 2, custom_emoji_id=BOLD_ID),
        Entity("bold", 3, 2),
        Entity("italic", 3, 2),
        Entity("underline", 3, 2),
        Entity("strikethrough", 3, 2),
        Entity("spoiler", 3, 2),
        Entity("blockquote", 0, 5),
        Entity("expandable_blockquote", 0, 5),
        Entity("code", 3, 2),
        Entity("pre", 3, 2, language="python"),
        Entity("text_link", 3, 2, url="https://example.com/lt"),
    )
    raw = to_aiogram_entities(entities)

    assert [entity.type for entity in raw] == [entity.type for entity in entities]
    custom = next(entity for entity in raw if entity.type == "custom_emoji")
    assert custom.custom_emoji_id == BOLD_ID
    link = next(entity for entity in raw if entity.type == "text_link")
    assert link.url == "https://example.com/lt"
    pre = next(entity for entity in raw if entity.type == "pre")
    assert pre.language == "python"

    restored = entities_from_aiogram(raw, strict=True)
    sort_key = lambda item: (item.offset, item.length, item.type)  # noqa: E731
    assert sorted(restored, key=sort_key) == sorted(entities, key=sort_key)


async def test_publish_success_verifies_custom_emoji_and_formatting(settings_factory) -> None:
    settings = settings_factory()
    session = FakeSession()
    bot = make_bot(session)
    publisher = BotApiPublisher(settings)
    message = make_message()

    outcome = await publisher.publish(bot, TEST_CHANNEL_ID, message)

    assert outcome.method == METHOD_BOT_API
    assert outcome.sent is True
    assert outcome.verified is True
    assert outcome.error is None
    assert outcome.channel_id == str(TEST_CHANNEL_ID)
    assert outcome.message_id is not None
    assert outcome.verification is not None
    assert outcome.verification.ok is True
    assert outcome.verification.actual_custom_emoji_ids == (BOLD_ID,)
    assert len(outcome.verification.actual_formatting) == 5

    calls = session.send_message_calls(TEST_CHANNEL_ID)
    assert len(calls) == 1
    call = calls[0]
    assert call.text == MIXED_TEXT
    entities = list(call.entities or [])
    custom = [entity for entity in entities if entity.type == "custom_emoji"]
    assert len(custom) == 1
    assert custom[0].custom_emoji_id == BOLD_ID
    assert {entity.type for entity in entities} == {
        "bold",
        "underline",
        "italic",
        "blockquote",
        "text_link",
        "custom_emoji",
    }


async def test_publish_detects_custom_emoji_lost_in_channel(settings_factory) -> None:
    settings = settings_factory()
    session = FakeSession(strip_custom_emoji_in_channels=True)
    bot = make_bot(session)
    publisher = BotApiPublisher(settings)

    outcome = await publisher.publish(bot, TEST_CHANNEL_ID, make_message())

    assert outcome.sent is True
    assert outcome.verified is False
    assert outcome.error is None
    verification = outcome.verification
    assert verification is not None
    assert verification.text_ok is True
    assert verification.custom_emoji_ok is False
    assert verification.formatting_ok is True
    assert verification.expected_custom_emoji_ids == (BOLD_ID,)
    assert verification.actual_custom_emoji_ids == ()
    assert verification.missing_custom_emoji_ids == (BOLD_ID,)
    assert "Premium-эмодзи не сохранились" in verification.details
    assert "заменены обычными" in verification.details

    # Отправлялись именно сущности custom_emoji: публикатор не подменял их заранее.
    sent_entities = list(session.send_message_calls(TEST_CHANNEL_ID)[0].entities or [])
    assert any(entity.type == "custom_emoji" for entity in sent_entities)


async def test_publish_reports_formatting_loss(settings_factory) -> None:
    class DropBoldSession(FakeSession):
        def _handle_send_message(self, method: SendMessage):  # type: ignore[override]
            method.entities = [
                entity for entity in (method.entities or []) if entity.type != "bold"
            ] or None
            return super()._handle_send_message(method)

    settings = settings_factory()
    session = DropBoldSession()
    bot = make_bot(session)

    outcome = await BotApiPublisher(settings).publish(bot, TEST_CHANNEL_ID, make_message())

    assert outcome.sent is True
    assert outcome.verified is False
    assert outcome.verification is not None
    assert outcome.verification.custom_emoji_ok is True
    assert outcome.verification.formatting_ok is False
    assert [entity.type for entity in outcome.verification.missing_formatting] == ["bold"]
    assert "Форматирование сохранено не полностью" in outcome.verification.details


async def test_publish_chat_not_found_returns_clear_error(settings_factory) -> None:
    settings = settings_factory()
    session = FakeSession(
        channel_error=TelegramBadRequest(send_method(), "Bad Request: chat not found")
    )
    bot = make_bot(session)

    outcome = await BotApiPublisher(settings).publish(bot, TEST_CHANNEL_ID, make_message())

    assert outcome.sent is False
    assert outcome.verified is False
    assert outcome.verification is None
    assert outcome.message_id is None
    assert outcome.error is not None
    assert "Тестовый канал не найден" in outcome.error
    assert "TEST_CHANNEL_ID" in outcome.error
    assert "chat not found" in outcome.error


async def test_publish_redacts_bot_token_in_errors(settings_factory) -> None:
    settings = settings_factory()
    session = FakeSession(
        channel_error=TelegramBadRequest(
            send_method(),
            f"Bad Request: something failed for https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        )
    )
    bot = make_bot(session)

    outcome = await BotApiPublisher(settings).publish(bot, TEST_CHANNEL_ID, make_message())

    assert outcome.sent is False
    assert outcome.error is not None
    assert BOT_TOKEN not in outcome.error
    assert "***" in outcome.error


async def test_publish_unexpected_exception_is_reported_without_crash(settings_factory) -> None:
    settings = settings_factory()
    session = FakeSession(request_error=RuntimeError(f"boom {BOT_TOKEN}"))
    bot = make_bot(session)

    outcome = await BotApiPublisher(settings).publish(bot, TEST_CHANNEL_ID, make_message())

    assert outcome.sent is False
    assert outcome.verified is False
    assert outcome.error is not None
    assert outcome.error.startswith("Непредвиденная ошибка при публикации через Bot API")
    assert BOT_TOKEN not in outcome.error
    assert "boom" in outcome.error


@pytest.mark.parametrize(
    ("error", "expected_fragments"),
    [
        (
            TelegramRetryAfter(send_method(), "Too Many Requests: retry after 7", retry_after=7),
            ["Flood Control", "7 с", "Автоматический повтор не выполняется"],
        ),
        (
            TelegramMigrateToChat(send_method(), "Bad Request: migrated", migrate_to_chat_id=-100999),
            ["-100999", "TEST_CHANNEL_ID"],
        ),
        (
            TelegramUnauthorizedError(
                send_method(), "Unauthorized: token 123456789:AAFakeSecretTokenForTests_abcdefghijklmnop"
            ),
            ["BOT_TOKEN", "Unauthorized"],
        ),
        (
            TelegramNetworkError(send_method(), "Connection reset by peer"),
            ["Сетевая ошибка", "Connection reset by peer"],
        ),
        (
            TelegramForbiddenError(
                send_method(), "Forbidden: not enough rights to send text messages to the chat"
            ),
            ["нет прав на публикацию", "администратором канала"],
        ),
        (
            TelegramBadRequest(send_method(), "Bad Request: PEER_ID_INVALID"),
            ["Тестовый канал не найден"],
        ),
        (
            TelegramBadRequest(
                send_method(), "Bad Request: CUSTOM_EMOJI_INVALID: custom emoji is not allowed"
            ),
            ["custom_emoji", "Fragment"],
        ),
        (
            TelegramBadRequest(send_method(), "Bad Request: message is too long"),
            ["4096"],
        ),
        (
            TelegramBadRequest(send_method(), "Bad Request: something else happened"),
            ["Telegram Bot API отклонил запрос", "something else happened"],
        ),
    ],
)
def test_explain_bot_api_error(error: Exception, expected_fragments: list[str]) -> None:
    text = explain_bot_api_error(error)

    for fragment in expected_fragments:
        assert fragment in text
    # Токен из ответа никогда не попадает в текст ошибки.
    assert "AAFakeSecretTokenForTests" not in text


def test_explain_bot_api_error_masks_explicit_secrets() -> None:
    secret = "super-secret-api-hash-value"
    error = TelegramBadRequest(send_method(), f"Bad Request: debug info {secret}")
    text = explain_bot_api_error(error, secrets=[secret])
    assert secret not in text
    assert "***" in text


def test_custom_emoji_note_mentions_channels_and_fragment() -> None:
    assert "Fragment" in BOT_API_CUSTOM_EMOJI_NOTE
    assert "каналов" in BOT_API_CUSTOM_EMOJI_NOTE
    assert "Telethon" in BOT_API_CUSTOM_EMOJI_NOTE


async def test_publish_uses_exact_channel_id_and_does_not_send_to_admin(settings_factory) -> None:
    settings = settings_factory()
    session = FakeSession()
    bot = make_bot(session)

    await BotApiPublisher(settings).publish(bot, TEST_CHANNEL_ID, make_message())

    assert len(session.send_message_calls(TEST_CHANNEL_ID)) == 1
    assert session.send_message_calls(ADMIN_ID) == []
