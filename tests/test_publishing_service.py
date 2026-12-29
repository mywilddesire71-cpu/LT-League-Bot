"""Тесты сервиса публикации: выбор способа, канал из конфигурации, запись в SQLite."""

from __future__ import annotations

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

from bot.context import AppContext
from config.settings import Settings
from database.db import Database
from services.entities import FormattedMessage
from services.extraction import entities_from_aiogram
from services.publishing import (
    PublishingService,
    TemplateNotFoundError,
    UnsupportedPublishMethodError,
)
from tests.fakes import (
    ADMIN_ID,
    BOLD_ID,
    BOT_TOKEN,
    MIXED_TEXT,
    TEST_CHANNEL_ID,
    FakeSession,
    FakeTelethonClient,
    make_bot,
    mixed_entities,
)


def make_message() -> FormattedMessage:
    return FormattedMessage(
        text=MIXED_TEXT,
        entities=entities_from_aiogram(mixed_entities(), strict=True),
    )


def make_context(
    settings: Settings,
    database: Database,
    *,
    client: FakeTelethonClient | None = None,
) -> AppContext:
    telethon = None
    if client is not None:
        from publishers.telethon_mtproto import TelethonPublisher

        telethon = TelethonPublisher(settings, client_factory=lambda: client)
    return AppContext.create(settings, database, telethon_publisher=telethon)


def prepare_session(settings: Settings) -> None:
    settings.session_path.parent.mkdir(parents=True, exist_ok=True)
    settings.session_path.write_bytes(b"fake-telethon-session")


async def test_publish_template_bot_api_success_is_recorded(settings_factory, database) -> None:
    settings = settings_factory()
    app = make_context(settings, database)
    template = await app.templates.save(name="Тест", message=make_message(), created_by=ADMIN_ID)
    session = FakeSession()
    bot = make_bot(session)

    report = await app.publishing.publish_template(template.id, "bot_api", bot)

    assert report.template.id == template.id
    assert report.record_id == 1
    assert report.outcome.sent is True
    assert report.outcome.verified is True
    assert report.outcome.channel_id == str(TEST_CHANNEL_ID)

    calls = session.send_message_calls(TEST_CHANNEL_ID)
    assert len(calls) == 1
    assert calls[0].text == MIXED_TEXT
    channel_message = session.sent_messages_to(TEST_CHANNEL_ID)
    assert len(channel_message) == 1

    row = await database.fetchone("SELECT * FROM publication_attempts WHERE id = 1")
    assert row is not None
    assert row["template_id"] == template.id
    assert row["method"] == "bot_api"
    assert row["channel_id"] == str(TEST_CHANNEL_ID)
    assert row["sent"] == 1
    assert row["verified"] == 1
    assert row["message_id"] == channel_message[0].message_id
    assert row["expected_custom_emoji_ids"] == f'["{BOLD_ID}"]'
    assert row["actual_custom_emoji_ids"] == f'["{BOLD_ID}"]'
    assert row["expected_formatting_count"] == 5
    assert row["actual_formatting_count"] == 5
    assert row["error"] is None
    assert "Проверка пройдена" in (row["details"] or "")


async def test_publish_template_records_degraded_custom_emoji(settings_factory, database) -> None:
    settings = settings_factory()
    app = make_context(settings, database)
    template = await app.templates.save(name="Тест", message=make_message(), created_by=ADMIN_ID)
    session = FakeSession(strip_custom_emoji_in_channels=True)

    report = await app.publishing.publish_template(template.id, "bot_api", make_bot(session))

    assert report.outcome.sent is True
    assert report.outcome.verified is False
    row = await database.fetchone("SELECT * FROM publication_attempts WHERE id = 1")
    assert row is not None
    assert row["sent"] == 1
    assert row["verified"] == 0
    assert row["actual_custom_emoji_ids"] == "[]"
    assert row["expected_custom_emoji_ids"] == f'["{BOLD_ID}"]'
    assert row["actual_formatting_count"] == 5
    assert "Premium-эмодзи не сохранились" in (row["details"] or "")
    stats = await app.publications.stats()
    assert (stats.total, stats.verified) == (1, 0)


async def test_publish_template_records_api_error(settings_factory, database) -> None:
    settings = settings_factory()
    app = make_context(settings, database)
    template = await app.templates.save(name="Тест", message=make_message(), created_by=ADMIN_ID)
    session = FakeSession(
        channel_error=TelegramBadRequest(
            SendMessage(chat_id=TEST_CHANNEL_ID, text="x"),
            "Bad Request: chat not found",
        )
    )

    report = await app.publishing.publish_template(template.id, "bot_api", make_bot(session))

    assert report.outcome.sent is False
    assert report.outcome.verified is False
    assert report.outcome.error is not None
    assert "Тестовый канал не найден" in report.outcome.error
    row = await database.fetchone("SELECT * FROM publication_attempts WHERE id = 1")
    assert row is not None
    assert row["sent"] == 0
    assert row["verified"] == 0
    assert row["message_id"] is None
    assert row["actual_custom_emoji_ids"] == "[]"
    assert row["actual_formatting_count"] == 0
    assert "Тестовый канал не найден" in (row["error"] or "")
    assert row["details"] is None


async def test_publish_template_telethon_success_is_recorded(settings_factory, database) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient()
    app = make_context(settings, database, client=client)
    template = await app.templates.save(name="Тест", message=make_message(), created_by=ADMIN_ID)
    session = FakeSession()

    report = await app.publishing.publish_template(template.id, "telethon", make_bot(session))

    assert report.outcome.method == "telethon"
    assert report.outcome.sent is True
    assert report.outcome.verified is True
    assert report.outcome.message_id == 777
    # Bot API-канал не использовался.
    assert session.send_message_calls(TEST_CHANNEL_ID) == []
    assert len(client.send_calls) == 1
    assert client.send_calls[0]["entity"].channel_id == TEST_CHANNEL_ID
    row = await database.fetchone("SELECT * FROM publication_attempts WHERE id = 1")
    assert row is not None
    assert row["method"] == "telethon"
    assert row["channel_id"] == str(TEST_CHANNEL_ID)
    assert row["sent"] == 1
    assert row["verified"] == 1
    assert row["message_id"] == 777
    assert row["actual_custom_emoji_ids"] == f'["{BOLD_ID}"]'


async def test_publish_template_telethon_without_session_reports_error(
    settings_factory, database
) -> None:
    settings = settings_factory(with_telethon=True)
    app = make_context(settings, database, client=FakeTelethonClient())
    template = await app.templates.save(name="Тест", message=make_message(), created_by=ADMIN_ID)

    report = await app.publishing.publish_template(template.id, "telethon", make_bot(FakeSession()))

    assert report.outcome.sent is False
    assert report.outcome.error is not None
    assert "Файл сессии Telethon не найден" in report.outcome.error
    row = await database.fetchone("SELECT sent, verified, error FROM publication_attempts WHERE id = 1")
    assert row is not None
    assert (row["sent"], row["verified"]) == (0, 0)
    assert "Файл сессии Telethon не найден" in (row["error"] or "")


async def test_publish_template_unknown_template_or_method(settings_factory, database) -> None:
    settings = settings_factory()
    app = make_context(settings, database)
    session = FakeSession()
    bot = make_bot(session)
    template = await app.templates.save(name="Тест", message=make_message(), created_by=ADMIN_ID)

    with pytest.raises(TemplateNotFoundError, match="Шаблон #999 не найден"):
        await app.publishing.publish_template(999, "bot_api", bot)

    with pytest.raises(UnsupportedPublishMethodError, match="Неизвестный способ"):
        await app.publishing.publish_template(template.id, "carrier_pigeon", bot)

    assert session.calls == []
    stats = await app.publications.stats()
    assert stats.total == 0


async def test_publish_template_unexpected_publisher_error_is_recorded_and_redacted(
    settings_factory, database, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    app = make_context(settings, database)
    template = await app.templates.save(name="Тест", message=make_message(), created_by=ADMIN_ID)
    session = FakeSession()

    async def broken_publish(*args, **kwargs):
        raise RuntimeError(f"publisher exploded with {BOT_TOKEN}")

    monkeypatch.setattr(app.bot_publisher, "publish", broken_publish)
    service = PublishingService(
        settings=settings,
        templates=app.templates,
        publications=app.publications,
        bot_publisher=app.bot_publisher,
        telethon_publisher=app.telethon_publisher,
    )

    report = await service.publish_template(template.id, "bot_api", make_bot(session))

    assert isinstance(service, PublishingService)
    assert report.outcome.sent is False
    assert report.outcome.verified is False
    assert report.outcome.error is not None
    assert report.outcome.error.startswith("Внутренняя ошибка публикации")
    assert BOT_TOKEN not in report.outcome.error
    assert "***" in report.outcome.error
    assert report.record_id == 1
    row = await database.fetchone("SELECT sent, verified, error FROM publication_attempts WHERE id = 1")
    assert row is not None
    assert (row["sent"], row["verified"]) == (0, 0)
    assert "Внутренняя ошибка публикации" in (row["error"] or "")


async def test_publish_template_survives_database_write_failure(
    settings_factory, database, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = settings_factory()
    app = make_context(settings, database)
    template = await app.templates.save(name="Тест", message=make_message(), created_by=ADMIN_ID)
    session = FakeSession()

    async def failing_save(**kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(app.publications, "save", failing_save)

    report = await app.publishing.publish_template(template.id, "bot_api", make_bot(session))

    # Сообщение реально ушло в канал, поэтому результат отправки сохраняется,
    # а на отсутствие записи в SQLite указывает record_id=None.
    assert report.outcome.sent is True
    assert report.outcome.verified is True
    assert report.record_id is None
    assert len(session.send_message_calls(TEST_CHANNEL_ID)) == 1
