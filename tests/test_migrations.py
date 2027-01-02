"""Тесты версионируемых миграций SQLite и совместимости с существующей БД Phase 01."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import aiosqlite
import pytest

import database.migrations as migrations_module
from database.catalog import (
    CATALOG_CLUBS,
    CATALOG_STADIUMS,
    COUNTRY_FLAGS,
    catalog_migration_sql,
)
from database.db import Database
from database.migrations import LATEST_VERSION, Migration, apply_migrations, current_schema_version

PHASE_02_TABLES = {
    "seasons",
    "season_settings",
    "clubs",
    "season_participants",
    "club_replacement_history",
    "stadiums",
    "audit_log",
    "emoji_library",
    "schema_migrations",
}

PHASE_03_TABLES = {
    "schedule_versions",
    "schedule_rounds",
    "playoff_stages",
    "playoff_ties",
    "playoff_tie_links",
    "schedule_matches",
    "schedule_change_history",
}

PHASE_04_TABLES = {
    "match_results",
    "match_result_halves",
    "match_team_stats",
    "match_player_stats",
    "match_player_half_stats",
    "match_lineups",
    "match_substitutions",
    "match_result_ocr",
    "match_result_history",
    "result_drafts",
    "result_draft_ocr",
    "result_publication_status",
    "playoff_tie_outcomes",
    "standings_preferences",
    "standings_publications",
}


def _create_phase_01_database(path: Path) -> None:
    """Создаёт БД ровно в том виде, в каком её оставляла Phase 01 (без schema_migrations)."""
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                text TEXT NOT NULL,
                entities_json TEXT NOT NULL,
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE publication_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                template_id INTEGER REFERENCES templates(id) ON DELETE SET NULL,
                method TEXT NOT NULL CHECK (method IN ('bot_api', 'telethon')),
                channel_id TEXT NOT NULL,
                sent INTEGER NOT NULL CHECK (sent IN (0, 1)),
                verified INTEGER NOT NULL CHECK (verified IN (0, 1)),
                message_id INTEGER,
                expected_custom_emoji_ids TEXT NOT NULL,
                actual_custom_emoji_ids TEXT NOT NULL,
                expected_formatting_count INTEGER NOT NULL,
                actual_formatting_count INTEGER NOT NULL,
                error TEXT,
                details TEXT,
                created_at TEXT NOT NULL
            );
            INSERT INTO templates (name, text, entities_json, created_by, created_at)
            VALUES ('Старый шаблон', 'Привет 🏆', '[{"type":"custom_emoji"}]', 111111,
                    '2026-01-01T10:00:00+00:00');
            INSERT INTO publication_attempts (
                template_id, method, channel_id, sent, verified, message_id,
                expected_custom_emoji_ids, actual_custom_emoji_ids,
                expected_formatting_count, actual_formatting_count, error, details, created_at
            ) VALUES (1, 'bot_api', '-1001234567890', 1, 1, 555, '["5368324170671202286"]',
                      '["5368324170671202286"]', 5, 5, NULL, 'Проверка пройдена',
                      '2026-01-01T10:05:00+00:00');
            """
        )
        connection.commit()
    finally:
        connection.close()


async def test_existing_phase_01_database_is_migrated_and_data_preserved(tmp_path: Path) -> None:
    path = tmp_path / "existing_phase01.db"
    _create_phase_01_database(path)

    db = Database(path)
    await db.connect()
    try:
        assert await db.schema_version() == LATEST_VERSION == 17

        tables = {
            row["name"]
            for row in await db.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert tables >= PHASE_02_TABLES | PHASE_03_TABLES | PHASE_04_TABLES
        assert {"templates", "publication_attempts"} <= tables

        template = await db.fetchone("SELECT * FROM templates WHERE id = 1")
        assert template is not None
        assert template["name"] == "Старый шаблон"
        assert template["text"] == "Привет 🏆"
        attempt = await db.fetchone("SELECT * FROM publication_attempts WHERE id = 1")
        assert attempt is not None
        assert attempt["template_id"] == 1
        assert attempt["message_id"] == 555
        assert attempt["verified"] == 1

        migrations = await db.fetchall("SELECT version, name FROM schema_migrations ORDER BY version")
        assert [(row["version"], row["name"]) for row in migrations] == [
            (1, "phase_01_foundation"),
            (2, "phase_02_league_core"),
            (3, "phase_03_schedule_engine"),
            (4, "phase_03_1_club_database"),
            (5, "phase_04_ocr_results"),
            (6, "phase_04_4_publication_style"),
            (7, "phase_05_rating_emojis"),
            (8, "phase_05_ratings_awards"),
            (9, "phase_06_automation"),
            (10, "phase_06_1_standings_zones"),
            (11, "phase_06_2_publication_media"),
            (12, "phase_07_club_display_names"),
            (13, "phase_08_channel_isolation"),
            (14, "phase_09_public_statistics"),
            (15, "phase_09_1_1_season_visibility"),
            (16, "phase_09_1_2_roblox_accounts"),
        (17, "phase_09_3_personal_notifications"),
        ]
        clubs_count = await db.fetchone("SELECT COUNT(*) AS total FROM clubs")
        stadiums_count = await db.fetchone("SELECT COUNT(*) AS total FROM stadiums")
        assert clubs_count is not None and clubs_count["total"] == 27
        assert stadiums_count is not None and stadiums_count["total"] == 26
        fk = await db.fetchone("PRAGMA foreign_keys")
        assert fk is not None and fk[0] == 1
    finally:
        await db.close()


async def test_migrations_are_idempotent_on_reopen(tmp_path: Path) -> None:
    path = tmp_path / "idempotent.db"
    db = Database(path)
    await db.connect()
    await db.close()

    connection = await aiosqlite.connect(path)
    try:
        assert await current_schema_version(connection) == LATEST_VERSION
        applied = await apply_migrations(connection)
        assert applied == []
        await connection.execute("INSERT INTO seasons (name, number, start_date, created_at, updated_at, created_by) VALUES ('Сезон', 1, '2027-01-02', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 1)")
        await connection.commit()
    finally:
        await connection.close()

    db2 = Database(path)
    await db2.connect()
    try:
        assert await db2.schema_version() == LATEST_VERSION
        row = await db2.fetchone("SELECT COUNT(*) AS total FROM seasons")
        assert row is not None and row["total"] == 1
    finally:
        await db2.close()


async def test_failed_migration_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    connection = await aiosqlite.connect(tmp_path / "rollback.db")
    try:
        bad = Migration(version=99, name="broken", sql="CREATE TABLE ok_table (id INTEGER); SELECT * FROM missing_table;")
        monkeypatch.setattr("database.migrations.MIGRATIONS", (bad,))
        monkeypatch.setattr("database.migrations.LATEST_VERSION", 99)
        with pytest.raises(sqlite3.OperationalError):
            await apply_migrations(connection)
        rows = await connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'ok_table'"
        )
        assert await rows.fetchall() == []
        cursor = await connection.execute("SELECT version FROM schema_migrations")
        assert await cursor.fetchall() == []
    finally:
        await connection.close()


async def test_transaction_rolls_back_all_changes(database: Database) -> None:
    before = await database.fetchone("SELECT COUNT(*) AS total FROM stadiums")
    assert before is not None
    with pytest.raises(RuntimeError):
        async with database.transaction() as tx:
            await tx.execute(
                "INSERT INTO stadiums (name, city, capacity, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                ("Стадион", "Город", 1000, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
            )
            raise RuntimeError("сбой")

    row = await database.fetchone("SELECT COUNT(*) AS total FROM stadiums")
    assert row is not None and row["total"] == before["total"] == 26
    inserted = await database.fetchone("SELECT id FROM stadiums WHERE name = 'Стадион'")
    assert inserted is None


async def test_catalog_v4_imports_27_clubs_and_26_stadiums(tmp_path: Path) -> None:
    db = Database(tmp_path / "catalog.db")
    await db.connect()
    try:
        assert await db.schema_version() == LATEST_VERSION == 17
        clubs_count = await db.fetchone("SELECT COUNT(*) AS total FROM clubs")
        stadiums_count = await db.fetchone("SELECT COUNT(*) AS total FROM stadiums")
        assert clubs_count is not None and clubs_count["total"] == 27
        assert stadiums_count is not None and stadiums_count["total"] == 26

        club_rows = await db.fetchall("SELECT * FROM clubs ORDER BY id")
        stadium_rows = await db.fetchall("SELECT * FROM stadiums ORDER BY id")
        renamed = {"Боруссия Дортмунд": "Боруссия", "Айнтрахт Франкфурт": "Айнтрахт"}
        assert {row["full_name"] for row in club_rows} == {
            renamed.get(club.full_name, club.full_name) for club in CATALOG_CLUBS
        }
        assert {row["name"] for row in stadium_rows} == {
            stadium.name for stadium in CATALOG_STADIUMS
        }
        stadium_by_id = {row["id"]: row for row in stadium_rows}
        by_name = {row["full_name"]: row for row in club_rows}
        for club in CATALOG_CLUBS:
            row = by_name[renamed.get(club.full_name, club.full_name)]
            expected_short = club.full_name if club.full_name == "Айнтрахт Франкфурт" else club.short_name
            assert row["short_name"] == expected_short
            assert row["country"] == club.country
            assert row["country_code"] == club.country_code
            expected_aliases = list(club.aliases)
            if club.full_name in renamed:
                expected_aliases = [item for item in [*club.aliases, club.full_name]
                                    if item not in {row["full_name"], expected_short}]
            assert json.loads(row["aliases_json"]) == expected_aliases
            assert row["emoji"] == COUNTRY_FLAGS[club.country_code]
            assert row["premium_emoji_id"] is None
            assert row["emoji_library_id"] is None
            assert row["manager_telegram_id"] is None
            assert row["is_archived"] == 0
            stadium = stadium_by_id[row["stadium_id"]]
            assert stadium["name"] == club.stadium_name
            assert stadium["city"] == club.stadium_city
            assert stadium["capacity"] is None

        # Все клубы привязаны к существующим стадионам; Интер и Милан делят один стадион.
        assert all(row["stadium_id"] is not None for row in club_rows)
        assert len({row["stadium_id"] for row in club_rows}) == 26
        inter = by_name["Интер"]
        milan = by_name["Милан"]
        assert inter["stadium_id"] == milan["stadium_id"]
        assert stadium_by_id[inter["stadium_id"]]["name"] == "Джузеппе Меацца"

        # Коды стран и флаги.
        codes = {row["full_name"]: row["country_code"] for row in club_rows}
        assert codes["Бавария"] == "DE"
        assert codes["Арсенал"] == "GB-ENG"
        assert codes["ПСЖ"] == "FR"
        assert codes["Монако"] == "MC"
        assert codes["Реал Мадрид"] == "ES"
        assert codes["Ювентус"] == "IT"
        assert len({row["short_name"].casefold() for row in club_rows}) == 27
        assert all(row["short_name"].casefold() != row["full_name"].casefold() for row in club_rows)
        aliases = [
            alias.casefold()
            for row in club_rows
            for alias in json.loads(row["aliases_json"])
        ]
        assert len(aliases) == len(set(aliases))

        # Встроенный каталог не добавляет участников в сезоны и не создаёт сезонов.
        participants = await db.fetchone("SELECT COUNT(*) AS total FROM season_participants")
        assert participants is not None and participants["total"] == 0
        seasons = await db.fetchone("SELECT COUNT(*) AS total FROM seasons")
        assert seasons is not None and seasons["total"] == 0
        migrations = await db.fetchall(
            "SELECT version, name FROM schema_migrations ORDER BY version"
        )
        assert [(row["version"], row["name"]) for row in migrations] == [
            (1, "phase_01_foundation"),
            (2, "phase_02_league_core"),
            (3, "phase_03_schedule_engine"),
            (4, "phase_03_1_club_database"),
            (5, "phase_04_ocr_results"),
            (6, "phase_04_4_publication_style"),
            (7, "phase_05_rating_emojis"),
            (8, "phase_05_ratings_awards"),
            (9, "phase_06_automation"),
            (10, "phase_06_1_standings_zones"),
            (11, "phase_06_2_publication_media"),
            (12, "phase_07_club_display_names"),
            (13, "phase_08_channel_isolation"),
            (14, "phase_09_public_statistics"),
            (15, "phase_09_1_1_season_visibility"),
            (16, "phase_09_1_2_roblox_accounts"),
        (17, "phase_09_3_personal_notifications"),
        ]
    finally:
        await db.close()


async def test_v4_preserves_user_clubs_and_stadiums_and_skips_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "upgrade_v3.db"
    full_migrations = migrations_module.MIGRATIONS
    monkeypatch.setattr(migrations_module, "MIGRATIONS", full_migrations[:3])
    db = Database(path)
    await db.connect()
    try:
        assert await db.schema_version() == 3
        # Пользовательский клуб с именем из каталога и своими данными.
        await db.execute(
            "INSERT INTO clubs (full_name, short_name, aliases_json, country, emoji, "
            "premium_emoji_id, manager_telegram_id, is_archived, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                "Арсенал",
                "МОЙ АРС",
                '["Мой Арсенал"]',
                "Англия",
                "🎯",
                "5368324170671202286",
                777,
                "2026-05-01T00:00:00+00:00",
                "2026-05-01T00:00:00+00:00",
            ),
        )
        # Пользовательский стадион с именем из каталога.
        await db.execute(
            "INSERT INTO stadiums (name, city, capacity, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "Энфилд",
                "Свой город",
                12345,
                "2026-05-01T00:00:00+00:00",
                "2026-05-01T00:00:00+00:00",
            ),
        )
        # Клуб, не связанный с каталогом.
        await db.execute(
            "INSERT INTO clubs (full_name, short_name, aliases_json, country, emoji, "
            "is_archived, created_at, updated_at) VALUES (?, ?, '[]', '', '', 0, ?, ?)",
            ("Мой клуб", "МК", "2026-05-01T00:00:00+00:00", "2026-05-01T00:00:00+00:00"),
        )
    finally:
        await db.close()

    monkeypatch.setattr(migrations_module, "MIGRATIONS", full_migrations)
    db = Database(path)
    await db.connect()
    try:
        assert await db.schema_version() == 17
        clubs_total = await db.fetchone("SELECT COUNT(*) AS total FROM clubs")
        # 26 новых клубов каталога (Арсенал пропущен) + 2 пользовательских.
        assert clubs_total is not None and clubs_total["total"] == 28
        stadiums_total = await db.fetchone("SELECT COUNT(*) AS total FROM stadiums")
        # 25 новых стадионов + существующий «Энфилд».
        assert stadiums_total is not None and stadiums_total["total"] == 26

        arsenal = await db.fetchone("SELECT * FROM clubs WHERE full_name = 'Арсенал'")
        assert arsenal is not None
        assert arsenal["short_name"] == "МОЙ АРС"
        assert arsenal["aliases_json"] == '["Мой Арсенал"]'
        assert arsenal["emoji"] == "🎯"
        assert arsenal["premium_emoji_id"] == "5368324170671202286"
        assert arsenal["manager_telegram_id"] == 777
        assert arsenal["country_code"] == ""
        assert arsenal["stadium_id"] is None

        enfield_rows = await db.fetchall("SELECT * FROM stadiums WHERE name = 'Энфилд'")
        assert len(enfield_rows) == 1
        assert enfield_rows[0]["city"] == "Свой город"
        assert enfield_rows[0]["capacity"] == 12345
        # Новый клуб каталога привязался к существующему стадиону.
        liverpool = await db.fetchone("SELECT * FROM clubs WHERE full_name = 'Ливерпуль'")
        assert liverpool is not None
        assert liverpool["stadium_id"] == enfield_rows[0]["id"]

        manual = await db.fetchone("SELECT * FROM clubs WHERE full_name = 'Мой клуб'")
        assert manual is not None and manual["short_name"] == "МК"
        inserted_catalog = await db.fetchall(
            "SELECT * FROM clubs WHERE full_name NOT IN ('Арсенал', 'Мой клуб')"
        )
        assert len(inserted_catalog) == 26
        for row in inserted_catalog:
            assert row["country_code"] != ""
            assert row["stadium_id"] is not None
    finally:
        await db.close()


async def test_catalog_clubs_are_not_restored_after_deletion_and_reopen(
    tmp_path: Path,
) -> None:
    path = tmp_path / "deleted.db"
    db = Database(path)
    await db.connect()
    try:
        await db.execute("DELETE FROM clubs WHERE full_name = 'Арсенал'")
        await db.execute(
            "INSERT INTO clubs (full_name, short_name, aliases_json, country, country_code, "
            "emoji, is_archived, created_at, updated_at) VALUES (?, ?, '[]', 'Россия', 'RU', "
            "'⚽', 0, ?, ?)",
            ("Ручной клуб", "РУЧ", "2026-12-26T00:00:00+00:00", "2026-12-26T00:00:00+00:00"),
        )
        total = await db.fetchone("SELECT COUNT(*) AS total FROM clubs")
        assert total is not None and total["total"] == 27
    finally:
        await db.close()

    db2 = Database(path)
    await db2.connect()
    try:
        assert await db2.schema_version() == 17
        total = await db2.fetchone("SELECT COUNT(*) AS total FROM clubs")
        assert total is not None and total["total"] == 27
        arsenal = await db2.fetchone("SELECT id FROM clubs WHERE full_name = 'Арсенал'")
        assert arsenal is None
        manual = await db2.fetchone("SELECT * FROM clubs WHERE full_name = 'Ручной клуб'")
        assert manual is not None
        assert manual["country_code"] == "RU"
        stadiums_total = await db2.fetchone("SELECT COUNT(*) AS total FROM stadiums")
        assert stadiums_total is not None and stadiums_total["total"] == 26
    finally:
        await db2.close()


async def test_v4_failure_rolls_back_alter_and_catalog_inserts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    full_migrations = migrations_module.MIGRATIONS
    broken_v4 = Migration(
        version=4,
        name="phase_03_1_club_database",
        sql=catalog_migration_sql() + "\nSELECT * FROM missing_table;",
    )
    monkeypatch.setattr(
        migrations_module, "MIGRATIONS", (*full_migrations[:3], broken_v4)
    )
    connection = await aiosqlite.connect(tmp_path / "rollback_v4.db")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await apply_migrations(connection)
        clubs = await (await connection.execute("SELECT COUNT(*) FROM clubs")).fetchone()
        stadiums = await (await connection.execute("SELECT COUNT(*) FROM stadiums")).fetchone()
        assert clubs is not None and clubs[0] == 0
        assert stadiums is not None and stadiums[0] == 0
        columns = [
            row[1]
            for row in await (await connection.execute("PRAGMA table_info(clubs)")).fetchall()
        ]
        assert "country_code" not in columns
        versions = await (
            await connection.execute("SELECT version FROM schema_migrations ORDER BY version")
        ).fetchall()
        assert [row[0] for row in versions] == [1, 2, 3]
    finally:
        await connection.close()


async def test_v16_preserves_legacy_links_and_cancels_pending_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "legacy-links.db"
    async with aiosqlite.connect(path) as connection:
        with monkeypatch.context() as legacy:
            legacy.setattr(migrations_module, "MIGRATIONS", tuple(m for m in migrations_module.MIGRATIONS if m.version < 16))
            await apply_migrations(connection)
        await connection.execute("INSERT INTO public_players VALUES (1, 'fixture')")
        await connection.execute("INSERT INTO public_profile_links VALUES ('test', 1, 123)")
        await connection.execute("""
            INSERT INTO public_link_requests (scope, player_id, telegram_id, code, state, created_at)
            VALUES ('test', 1, 123, 'legacy', 'approved', '2026-01-01'),
                   ('test', 1, 456, 'legacy', 'pending', '2026-01-01')
        """)
        await connection.commit()

        assert await apply_migrations(connection) == [16, 17]
        async with connection.execute("SELECT player_id, telegram_id, roblox_id FROM public_profile_links") as cursor:
            assert await cursor.fetchall() == [(1, 123, None)]
        async with connection.execute("SELECT state FROM public_link_requests ORDER BY id") as cursor:
            assert await cursor.fetchall() == [("approved",), ("cancelled",)]
