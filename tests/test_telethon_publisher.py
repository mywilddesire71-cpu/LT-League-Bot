"""Тесты Telethon-публикатора и конвертации сущностей (без сети)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from telethon import errors
from telethon.tl import types as tl

from config.settings import Settings
from publishers.base import METHOD_TELETHON
from publishers.session_security import secure_session_file, session_permissions_ok
from publishers.telethon_mtproto import (
    TelethonPublisher,
    canonical_from_telethon,
    explain_telethon_error,
    telethon_entity_to_entity,
    to_telethon_entities,
)
from services.entities import Entity, FormattedMessage
from services.extraction import entities_from_aiogram
from services.result_models import SIDE_AWAY, SIDE_HOME
from services.result_posts import build_channel_post
from services.verification import verify_message
from tests.fakes import (
    API_HASH,
    BOLD_ID,
    MIXED_TEXT,
    TEST_CHANNEL_ID,
    FakeTelethonClient,
    mixed_entities,
)
from tests.test_result_posts import AWAY_PREMIUM_ID, make_bundle, make_facts, player

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def make_message() -> FormattedMessage:
    return FormattedMessage(
        text=MIXED_TEXT,
        entities=entities_from_aiogram(mixed_entities(), strict=True),
    )


def prepare_session(settings: Settings) -> None:
    settings.session_path.parent.mkdir(parents=True, exist_ok=True)
    settings.session_path.write_bytes(b"fake-telethon-session")


def make_publisher(settings: Settings, client: FakeTelethonClient) -> TelethonPublisher:
    return TelethonPublisher(settings, client_factory=lambda: client)


# --- Конвертация сущностей -------------------------------------------------


ALL_ENTITIES = (
    Entity("custom_emoji", 0, 2, custom_emoji_id=BOLD_ID),
    Entity("bold", 2, 3),
    Entity("italic", 2, 3),
    Entity("underline", 2, 3),
    Entity("strikethrough", 2, 3),
    Entity("spoiler", 2, 3),
    Entity("blockquote", 0, 5),
    Entity("expandable_blockquote", 0, 5),
    Entity("code", 2, 3),
    Entity("pre", 2, 3, language="python"),
    Entity("text_link", 2, 3, url="https://example.com/lt"),
)


def test_to_telethon_entities_and_back_roundtrip() -> None:
    raw = to_telethon_entities(ALL_ENTITIES)

    assert isinstance(raw[0], tl.MessageEntityCustomEmoji)
    assert raw[0].document_id == int(BOLD_ID)
    assert raw[0].offset == 0 and raw[0].length == 2
    assert isinstance(raw[1], tl.MessageEntityBold)
    assert isinstance(raw[2], tl.MessageEntityItalic)
    assert isinstance(raw[3], tl.MessageEntityUnderline)
    assert isinstance(raw[4], tl.MessageEntityStrike)
    assert isinstance(raw[5], tl.MessageEntitySpoiler)
    blockquote, expandable = raw[6], raw[7]
    assert isinstance(blockquote, tl.MessageEntityBlockquote)
    assert blockquote.collapsed is False
    assert isinstance(expandable, tl.MessageEntityBlockquote)
    assert expandable.collapsed is True
    assert isinstance(raw[8], tl.MessageEntityCode)
    assert isinstance(raw[9], tl.MessageEntityPre) and raw[9].language == "python"
    assert isinstance(raw[10], tl.MessageEntityTextUrl)
    assert raw[10].url == "https://example.com/lt"

    restored = canonical_from_telethon(raw)
    assert restored == ALL_ENTITIES


def test_canonical_from_telethon_handles_none_and_ignores_unsupported() -> None:
    raw = [
        tl.MessageEntityBlockquote(0, 5, collapsed=None),
        tl.MessageEntityCustomEmoji(0, 2, document_id=0),
        tl.MessageEntityUrl(0, 10),
        tl.MessageEntityMention(0, 5),
        tl.MessageEntityHashtag(0, 5),
        tl.MessageEntityBold(0, 5),
    ]
    result = canonical_from_telethon(raw)
    assert result == (Entity("blockquote", 0, 5), Entity("bold", 0, 5))
    assert canonical_from_telethon(None) == ()

    assert telethon_entity_to_entity(tl.MessageEntityCustomEmoji(0, 2, 0)) is None
    assert telethon_entity_to_entity(tl.MessageEntityMentionName(0, 2, user_id=1)) is None
    # Некорректный url не должен ронять конвертацию.
    assert telethon_entity_to_entity(tl.MessageEntityTextUrl(0, 2, url="")) is None


def test_telethon_import_is_lazy() -> None:
    code = (
        "import sys; import bot.main, publishers, scripts.authorize_telethon; "
        "print('telethon' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


# --- Публикация -----------------------------------------------------------


async def test_publish_success_reads_message_back_and_verifies(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient()
    publisher = make_publisher(settings, client)
    message = make_message()

    outcome = await publisher.publish(TEST_CHANNEL_ID, message)

    assert outcome.method == METHOD_TELETHON
    assert outcome.sent is True
    assert outcome.verified is True
    assert outcome.error is None
    assert outcome.channel_id == str(TEST_CHANNEL_ID)
    assert outcome.message_id == 777
    assert outcome.verification is not None
    assert outcome.verification.ok is True
    assert outcome.verification.actual_custom_emoji_ids == (BOLD_ID,)

    assert len(client.send_calls) == 1
    call = client.send_calls[0]
    assert call["entity"].channel_id == TEST_CHANNEL_ID
    assert call["text"] == MIXED_TEXT
    assert call["parse_mode"] is None
    assert call["link_preview"] is False
    sent_types = {type(entity) for entity in call["formatting_entities"]}
    assert tl.MessageEntityCustomEmoji in sent_types
    assert tl.MessageEntityBold in sent_types
    assert tl.MessageEntityBlockquote in sent_types
    assert tl.MessageEntityTextUrl in sent_types

    # Сообщение перечитано из канала по ID, а не взято из ответа send_message.
    assert len(client.get_messages_calls) == 1
    entity, ids = client.get_messages_calls[0]
    assert entity.channel_id == TEST_CHANNEL_ID
    assert ids == 777

    assert client.connected is False
    assert client.disconnect_count == 1


async def test_publish_result_preserves_nested_entities_on_readback(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient()
    facts = make_facts(home_premium_emoji_id=BOLD_ID, away_premium_emoji_id=AWAY_PREMIUM_ID)
    bundle = make_bundle(players=(player(1, "zero🧤", SIDE_HOME), player(2, "away", SIDE_AWAY, saves=4)))
    message = build_channel_post(
        bundle, facts, tournament_emoji_id="1234", stadium_emoji_id="5678",
        emoji_fallbacks={BOLD_ID: "🦅", AWAY_PREMIUM_ID: "🦁"},
    )
    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, message)
    assert outcome.verified
    assert len(client.get_messages_calls) == 1
    sent = client.send_calls[0]
    assert sent["text"] == message.text
    entities = sent["formatting_entities"]
    quote, = (entity for entity in entities if isinstance(entity, tl.MessageEntityBlockquote))
    assert quote.collapsed is False
    nested_emojis = [
        entity for entity in entities if isinstance(entity, tl.MessageEntityCustomEmoji)
        and quote.offset <= entity.offset and entity.offset + entity.length <= quote.offset + quote.length
    ]
    assert [entity.document_id for entity in nested_emojis] == [int(BOLD_ID), int(AWAY_PREMIUM_ID)]
    assert canonical_from_telethon(entities) == message.entities

    # Read-back with unchanged emoji IDs but one shifted span is a failure.
    actual = [
        Entity(entity.type, entity.offset + 2, entity.length, custom_emoji_id=entity.custom_emoji_id)
        if entity.type == "custom_emoji" and entity.offset == quote.offset else entity
        for entity in message.entities
    ]
    shifted = verify_message(message, message.text, actual)
    assert shifted.expected_custom_emoji_ids == shifted.actual_custom_emoji_ids
    assert not shifted.custom_emoji_ok and shifted.formatting_ok


async def test_publish_detects_lost_custom_emoji_on_readback(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(strip_custom_emoji_on_send=True)
    publisher = make_publisher(settings, client)

    outcome = await publisher.publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is True
    assert outcome.verified is False
    assert outcome.message_id == 777
    verification = outcome.verification
    assert verification is not None
    assert verification.text_ok is True
    assert verification.custom_emoji_ok is False
    assert verification.formatting_ok is True
    assert verification.actual_custom_emoji_ids == ()
    assert "Premium-эмодзи не сохранились" in verification.details
    # Отправлялись именно TL-сущности custom_emoji: подмены не было.
    assert any(
        isinstance(entity, tl.MessageEntityCustomEmoji)
        for entity in client.send_calls[0]["formatting_entities"]
    )


async def test_publish_ignores_extra_unsupported_entities_on_readback(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(add_extra_readback=True)

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is True
    assert outcome.verified is True
    assert outcome.verification is not None
    assert len(outcome.verification.actual_formatting) == 5


async def test_publish_detects_text_mismatch_on_readback(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(readback_text="Другой текст")

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is True
    assert outcome.verified is False
    assert outcome.verification is not None
    assert outcome.verification.text_ok is False
    assert "Текст опубликованного сообщения отличается" in outcome.verification.details


async def test_publish_without_credentials_fails_before_creating_client(settings_factory) -> None:
    settings = settings_factory()  # без API_ID/API_HASH
    called = False

    def factory() -> FakeTelethonClient:
        nonlocal called
        called = True
        return FakeTelethonClient()

    outcome = await TelethonPublisher(settings, client_factory=factory).publish(
        TEST_CHANNEL_ID, make_message()
    )

    assert outcome.sent is False
    assert outcome.verified is False
    assert outcome.error is not None
    assert "Telethon не настроен" in outcome.error
    assert "API_ID и API_HASH" in outcome.error
    assert called is False


async def test_publish_without_session_file_fails_before_creating_client(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    assert not settings.session_path.exists()
    called = False

    def factory() -> FakeTelethonClient:
        nonlocal called
        called = True
        return FakeTelethonClient()

    outcome = await TelethonPublisher(settings, client_factory=factory).publish(
        TEST_CHANNEL_ID, make_message()
    )

    assert outcome.sent is False
    assert outcome.error is not None
    assert "Файл сессии Telethon не найден" in outcome.error
    assert "authorize_telethon" in outcome.error
    assert called is False
    # Проверка не должна создавать файл сессии.
    assert not settings.session_path.exists()


async def test_publish_stops_when_account_not_authorized(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(authorized=False)

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is False
    assert outcome.error is not None
    assert "не авторизована" in outcome.error
    assert "authorize_telethon" in outcome.error
    assert client.send_calls == []
    assert client.connected is False
    assert client.disconnect_count == 1


async def test_publish_stops_when_account_has_no_premium(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(premium=False)

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is False
    assert outcome.verified is False
    assert outcome.error is not None
    assert "Telegram Premium" in outcome.error
    assert "публикация не выполнялась" in outcome.error
    assert client.send_calls == []
    assert client.connected is False
    assert client.disconnect_count == 1


async def test_publish_resolves_numeric_channel_after_dialog_cache_load(
    settings_factory,
) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(resolve_channel_after_dialogs=True)

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is True
    assert outcome.verified is True
    assert client.get_dialogs_calls == 1
    assert client.get_input_entity_calls == [TEST_CHANNEL_ID, TEST_CHANNEL_ID]
    assert client.send_calls[0]["entity"].channel_id == TEST_CHANNEL_ID


async def test_publish_unresolved_channel_returns_clear_error(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(
        resolve_channel_error=ValueError("Cannot find any entity corresponding to channel")
    )

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is False
    assert outcome.error is not None
    assert "Не удалось найти тестовый канал" in outcome.error
    assert str(TEST_CHANNEL_ID) in outcome.error
    assert client.send_calls == []


@pytest.mark.parametrize(
    ("error", "expected_fragments"),
    [
        (errors.FloodWaitError(request=None, capture=5), ["5 с", "Автоматический повтор"]),
        (
            errors.SlowModeWaitError(request=None, capture=9),
            ["медленный режим", "9 с"],
        ),
        (
            errors.ChatWriteForbiddenError(request=None),
            ["не имеет прав на публикацию", "администратором канала"],
        ),
        (
            errors.ChatAdminRequiredError(request=None),
            ["права администратора"],
        ),
        (errors.ChannelPrivateError(request=None), ["приватный"]),
        (errors.UsernameNotOccupiedError(request=None), ["@username не найден"]),
        (errors.PeerIdInvalidError(request=None), ["Не удалось найти тестовый канал по ID"]),
        (
            errors.AuthKeyUnregisteredError(request=None),
            ["Сессия Telethon недействительна", "authorize_telethon"],
        ),
        (errors.SessionRevokedError(request=None), ["Сессия Telethon недействительна"]),
        (ConnectionError("connection reset"), ["Сетевая ошибка"]),
        (TimeoutError(), ["Превышено время ожидания"]),
        (ValueError("cannot find entity"), ["Не удалось определить тестовый канал"]),
    ],
)
async def test_publish_maps_telethon_errors_to_readable_messages(
    settings_factory, error: Exception, expected_fragments: list[str]
) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(send_error=error)

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is False
    assert outcome.verified is False
    assert outcome.error is not None
    for fragment in expected_fragments:
        assert fragment in outcome.error
    # Ошибка не приводит к автоматическому повтору отправки.
    assert len(client.send_calls) == 1
    assert client.connected is False
    assert client.disconnect_count == 1


async def test_publish_connect_error_is_mapped_and_client_disconnected(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(connect_error=ConnectionError("network down"))

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is False
    assert outcome.error is not None
    assert "Сетевая ошибка" in outcome.error
    assert client.disconnect_count == 1
    assert client.send_calls == []


async def test_publish_unexpected_error_redacts_api_hash(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(connect_error=RuntimeError(f"unexpected failure {API_HASH}"))

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is False
    assert outcome.error is not None
    assert "Непредвиденная ошибка Telethon" in outcome.error
    assert API_HASH not in outcome.error
    assert "***" in outcome.error


async def test_publish_without_message_id_reports_unverified(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(sent_id=None)

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is True
    assert outcome.verified is False
    assert outcome.message_id is None
    assert outcome.error is not None
    assert "не вернул ID сообщения" in outcome.error
    assert client.get_messages_calls == []


@pytest.mark.parametrize("mode", ["none", "list_none"])
async def test_publish_when_readback_missing_reports_error(
    settings_factory, mode: str
) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(get_messages_mode=mode)

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is True
    assert outcome.verified is False
    assert outcome.message_id == 777
    assert outcome.error is not None
    assert "перечитать его из канала" in outcome.error
    assert outcome.verification is not None
    assert outcome.verification.ok is False


async def test_publish_when_readback_raises_is_mapped(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(
        get_messages_mode="error",
        get_messages_error=errors.FloodWaitError(request=None, capture=4),
    )

    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())

    assert outcome.sent is True
    assert outcome.verified is False
    assert outcome.message_id == 777
    assert outcome.error is not None
    assert "перечитать его для проверки не удалось" in outcome.error
    assert "4 с" in outcome.error
    assert outcome.verification is not None and outcome.verification.ok is False
    assert client.disconnect_count == 1


def test_explain_telethon_error_redacts_secrets() -> None:
    secret = "0123456789abcdef0123456789abcdef"
    text = explain_telethon_error(RuntimeError(f"oops {secret}"), secrets=[secret])
    assert secret not in text
    assert "***" in text


# --- Статус и безопасность сессии -----------------------------------------


async def test_status_not_configured(settings_factory) -> None:
    settings = settings_factory()
    status = await TelethonPublisher(
        settings, client_factory=lambda: (_ for _ in ()).throw(AssertionError("no client"))
    ).get_status()

    assert status.configured is False
    assert status.session_exists is False
    assert "не настроен" in status.summary


async def test_status_missing_session_does_not_create_file(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    called = False

    def factory() -> FakeTelethonClient:
        nonlocal called
        called = True
        return FakeTelethonClient()

    status = await TelethonPublisher(settings, client_factory=factory).get_status()

    assert status.configured is True
    assert status.session_exists is False
    assert status.authorized is None
    assert "сессия не найдена" in status.summary
    assert "authorize_telethon" in status.summary
    assert called is False
    assert not settings.session_path.exists()


async def test_status_authorized_premium_account(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(premium=True, username="lt_admin", user_id=555)

    status = await make_publisher(settings, client).get_status()

    assert status.configured is True
    assert status.session_exists is True
    assert status.authorized is True
    assert status.premium is True
    assert status.username == "lt_admin"
    assert status.user_id == 555
    assert status.error is None
    assert status.summary == "авторизован (@lt_admin); Telegram Premium: да"
    assert client.connected is False
    assert client.disconnect_count == 1


async def test_status_authorized_without_premium(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(premium=False, username=None)

    status = await make_publisher(settings, client).get_status()

    assert status.authorized is True
    assert status.premium is False
    assert status.summary == "авторизован; Telegram Premium: нет — отправка custom emoji недоступна"


async def test_status_not_authorized(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(authorized=False)

    status = await make_publisher(settings, client).get_status()

    assert status.authorized is False
    assert "не авторизована" in status.summary
    assert client.disconnect_count == 1


async def test_status_client_error_is_reported(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    client = FakeTelethonClient(connect_error=ConnectionError("down"))

    status = await make_publisher(settings, client).get_status()

    assert status.authorized is None
    assert status.error is not None
    assert "Сетевая ошибка" in status.error
    assert "ошибка проверки" in status.summary


def test_secure_session_file_sets_owner_only_permissions(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    session_path = data_dir / "premium_account.session"
    session_path.write_bytes(b"data")

    secure_session_file(session_path)

    assert session_path.exists()
    if os.name == "posix":
        assert (session_path.stat().st_mode & 0o777) == 0o600
        assert (data_dir.stat().st_mode & 0o777) == 0o700
        assert session_permissions_ok(session_path) is True

        os.chmod(session_path, 0o644)
        assert session_permissions_ok(session_path) is False

        secure_session_file(session_path)
        assert session_permissions_ok(session_path) is True


@pytest.mark.skipif(os.name != "posix", reason="Права POSIX проверяются только на Linux/macOS")
async def test_publish_refuses_session_with_broad_permissions(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    os.chmod(settings.data_dir, 0o700)
    os.chmod(settings.session_path, 0o644)
    # secure_session_file() вызывается публикатором и сам исправляет права,
    # поэтому проверяем, что после вызова права становятся 0600.
    client = FakeTelethonClient()
    outcome = await make_publisher(settings, client).publish(TEST_CHANNEL_ID, make_message())
    assert outcome.sent is True
    assert (settings.session_path.stat().st_mode & 0o777) == 0o600


async def test_publish_refuses_unfixable_session_permissions_on_posix(
    settings_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "posix":
        pytest.skip("Права POSIX проверяются только на Linux/macOS")
    settings = settings_factory(with_telethon=True)
    prepare_session(settings)
    monkeypatch.setattr(
        "publishers.telethon_mtproto.session_permissions_ok", lambda path: False
    )

    outcome = await make_publisher(settings, FakeTelethonClient()).publish(
        TEST_CHANNEL_ID, make_message()
    )

    assert outcome.sent is False
    assert outcome.error is not None
    assert "Права файла сессии" in outcome.error
    assert "chmod 600" in outcome.error
