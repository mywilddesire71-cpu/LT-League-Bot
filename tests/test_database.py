"""Тесты SQLite: схема, репозитории шаблонов и попыток публикации."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from database.db import Database
from database.repositories import (
    PublicationRepository,
    TemplateDataError,
    TemplateRepository,
)
from services.entities import FormattedMessage
from services.extraction import entities_from_aiogram
from tests.fakes import ADMIN_ID, BOLD_ID, MIXED_TEXT, mixed_entities


def make_message() -> FormattedMessage:
    return FormattedMessage(
        text=MIXED_TEXT,
        entities=entities_from_aiogram(mixed_entities(), strict=True),
    )


async def test_template_save_get_list_and_count(database: Database) -> None:
    repo = TemplateRepository(database)
    first = await repo.save(name="Первый", message=make_message(), created_by=ADMIN_ID)
    second = await repo.save(name="Второй", message=make_message(), created_by=ADMIN_ID)

    assert first.id == 1
    assert second.id == 2
    assert await repo.count() == 2

    loaded = await repo.get(first.id)
    assert loaded is not None
    assert loaded.name == "Первый"
    assert loaded.created_by == ADMIN_ID
    assert loaded.message == first.message
    assert loaded.message.custom_emoji_ids == (BOLD_ID,)
    assert loaded.created_at.tzinfo is not None

    recent = await repo.list_recent(10)
    assert [record.id for record in recent] == [2, 1]
    assert [record.name for record in recent] == ["Второй", "Первый"]
    assert len(await repo.list_recent(1)) == 1

    assert await repo.get(999) is None
    assert await TemplateRepository(database).count() == 2


async def test_templates_persist_after_reconnect(tmp_path: Path) -> None:
    db_path = tmp_path / "persist.db"
    first_db = Database(db_path)
    await first_db.connect()
    try:
        saved = await TemplateRepository(first_db).save(
            name="Постоянный",
            message=make_message(),
            created_by=ADMIN_ID,
        )
    finally:
        await first_db.close()

    second_db = Database(db_path)
    await second_db.connect()
    try:
        loaded = await TemplateRepository(second_db).get(saved.id)
        assert loaded is not None
        assert loaded.message.text == MIXED_TEXT
        assert loaded.message.entities == saved.message.entities
        assert loaded.created_at == saved.created_at
    finally:
        await second_db.close()


async def test_corrupted_template_is_reported_and_skipped_in_list(database: Database) -> None:
    repo = TemplateRepository(database)
    good = await repo.save(name="Целый", message=make_message(), created_by=ADMIN_ID)
    bad = await repo.save(name="Повреждённый", message=make_message(), created_by=ADMIN_ID)

    # Имитируем повреждение JSON в SQLite (например, ручное вмешательство).
    await database.execute(
        "UPDATE templates SET entities_json = ? WHERE id = ?",
        ("{broken json", bad.id),
    )

    with pytest.raises(TemplateDataError, match=f"Шаблон #{bad.id} повреждён"):
        await repo.get(bad.id)

    recent = await repo.list_recent(10)
    assert [record.id for record in recent] == [good.id]
    assert await repo.count() == 2


async def test_publication_save_columns_and_stats(database: Database) -> None:
    templates = TemplateRepository(database)
    publications = PublicationRepository(database)
    template = await templates.save(name="Тест", message=make_message(), created_by=ADMIN_ID)

    assert (await publications.stats()).total == 0
    assert (await publications.stats()).verified == 0

    failed = await publications.save(
        template_id=template.id,
        method="bot_api",
        channel_id="-1001234567890",
        sent=False,
        verified=False,
        message_id=None,
        expected_custom_emoji_ids=(BOLD_ID,),
        actual_custom_emoji_ids=(),
        expected_formatting_count=5,
        actual_formatting_count=0,
        error="Тестовый канал не найден",
        details=None,
    )
    succeeded = await publications.save(
        template_id=template.id,
        method="telethon",
        channel_id="-1001234567890",
        sent=True,
        verified=True,
        message_id=555,
        expected_custom_emoji_ids=(BOLD_ID,),
        actual_custom_emoji_ids=(BOLD_ID,),
        expected_formatting_count=5,
        actual_formatting_count=5,
        error=None,
        details="Проверка пройдена",
    )
    assert (failed.id, succeeded.id) == (1, 2)

    row = await database.fetchone("SELECT * FROM publication_attempts WHERE id = ?", (2,))
    assert row is not None
    assert row["template_id"] == template.id
    assert row["method"] == "telethon"
    assert row["channel_id"] == "-1001234567890"
    assert row["sent"] == 1
    assert row["verified"] == 1
    assert row["message_id"] == 555
    assert row["expected_custom_emoji_ids"] == f'["{BOLD_ID}"]'
    assert row["actual_custom_emoji_ids"] == f'["{BOLD_ID}"]'
    assert row["expected_formatting_count"] == 5
    assert row["actual_formatting_count"] == 5
    assert row["error"] is None
    assert row["details"] == "Проверка пройдена"
    assert row["created_at"]

    failed_row = await database.fetchone(
        "SELECT sent, verified, error, details FROM publication_attempts WHERE id = ?", (1,)
    )
    assert failed_row is not None
    assert failed_row["sent"] == 0
    assert failed_row["verified"] == 0
    assert failed_row["error"] == "Тестовый канал не найден"
    assert failed_row["details"] is None

    stats = await publications.stats()
    assert (stats.total, stats.verified) == (2, 1)


async def test_publication_rejects_unknown_template_and_method(database: Database) -> None:
    publications = PublicationRepository(database)

    with pytest.raises(sqlite3.IntegrityError):
        await publications.save(
            template_id=987,
            method="bot_api",
            channel_id="-1001",
            sent=False,
            verified=False,
            message_id=None,
            expected_custom_emoji_ids=(),
            actual_custom_emoji_ids=(),
            expected_formatting_count=0,
            actual_formatting_count=0,
            error=None,
            details=None,
        )

    with pytest.raises(sqlite3.IntegrityError):
        await publications.save(
            template_id=None,
            method="unknown",
            channel_id="-1001",
            sent=False,
            verified=False,
            message_id=None,
            expected_custom_emoji_ids=(),
            actual_custom_emoji_ids=(),
            expected_formatting_count=0,
            actual_formatting_count=0,
            error=None,
            details=None,
        )


async def test_database_requires_connection_and_connect_is_idempotent(tmp_path: Path) -> None:
    db = Database(tmp_path / "lazy.db")
    with pytest.raises(RuntimeError, match="не подключена"):
        await db.fetchone("SELECT 1")

    await db.connect()
    try:
        assert db.connected is True
        await db.connect()
        row = await db.fetchone("SELECT 1 AS value")
        assert row is not None and row["value"] == 1
        # Внешние ключи включены.
        fk = await db.fetchone("PRAGMA foreign_keys")
        assert fk is not None and fk[0] == 1
    finally:
        await db.close()
        await db.close()
    assert db.connected is False


async def test_deleting_template_sets_publication_template_id_null(database: Database) -> None:
    templates = TemplateRepository(database)
    publications = PublicationRepository(database)
    template = await templates.save(name="Удаляемый", message=make_message(), created_by=ADMIN_ID)
    record = await publications.save(
        template_id=template.id,
        method="bot_api",
        channel_id="-1001",
        sent=True,
        verified=True,
        message_id=1,
        expected_custom_emoji_ids=(BOLD_ID,),
        actual_custom_emoji_ids=(BOLD_ID,),
        expected_formatting_count=5,
        actual_formatting_count=5,
        error=None,
        details=None,
    )
    await database.execute("DELETE FROM templates WHERE id = ?", (template.id,))
    row = await database.fetchone(
        "SELECT template_id FROM publication_attempts WHERE id = ?", (record.id,)
    )
    assert row is not None
    assert row["template_id"] is None
