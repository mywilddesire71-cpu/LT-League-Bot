"""Общие фикстуры тестов."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from config.settings import Settings, load_settings
from database.db import Database
from tests.fakes import ADMIN_ID, API_HASH, BOT_TOKEN, TEST_CHANNEL_ID


@pytest.fixture
def settings_factory(tmp_path: Path) -> Callable[..., Settings]:
    """Создаёт Settings из временного .env с валидными значениями по умолчанию."""

    def factory(*, with_telethon: bool = False, **overrides: str) -> Settings:
        values: dict[str, str] = {
            "BOT_TOKEN": BOT_TOKEN,
            "ADMIN_IDS": str(ADMIN_ID),
            "TEST_CHANNEL_ID": str(TEST_CHANNEL_ID),
            "TIMEZONE": "Europe/Moscow",
        }
        if with_telethon:
            values["API_ID"] = "12345"
            values["API_HASH"] = API_HASH
        values.update(overrides)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(f"{key}={value}" for key, value in values.items()) + "\n",
            encoding="utf-8",
        )
        return load_settings(env_file, project_root=tmp_path)

    return factory


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    db = Database(tmp_path / "test_lt_league.db")
    await db.connect()
    try:
        yield db
    finally:
        await db.close()
