"""Тесты безопасности: редактирование секретов, логи, .gitignore, запуск без секретов."""

from __future__ import annotations

import logging
from pathlib import Path

from config.logging import MASK, SecretRedactionFilter, redact_secrets, setup_logging
from tests.fakes import API_HASH, BOT_TOKEN

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_redact_secrets_masks_explicit_values_and_tokens() -> None:
    text = f"token={BOT_TOKEN}; hash={API_HASH}; raw=987654321:AAAnotherTokenValue_1234567890"
    masked = redact_secrets(text, [BOT_TOKEN, API_HASH])
    assert BOT_TOKEN not in masked
    assert API_HASH not in masked
    assert "AAAnotherTokenValue" not in masked
    assert masked.count(MASK) == 3
    # Обычный текст не искажается.
    assert redact_secrets("Обычное сообщение 42") == "Обычное сообщение 42"
    # Пустые секреты игнорируются.
    assert redact_secrets("текст", ["", ""]) == "текст"


def test_secret_redaction_filter_masks_message_and_clears_args() -> None:
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Токен: %s, хеш: %s",
        args=(BOT_TOKEN, API_HASH),
        exc_info=None,
    )
    result = SecretRedactionFilter([BOT_TOKEN, API_HASH]).filter(record)

    assert result is True
    assert BOT_TOKEN not in record.getMessage()
    assert API_HASH not in record.getMessage()
    assert record.getMessage().count(MASK) == 2
    assert record.args is None


def test_setup_logging_is_idempotent_and_masks_secrets() -> None:
    root = logging.getLogger()
    handlers_before = list(root.handlers)
    level_before = root.level
    aiohttp_level = logging.getLogger("aiohttp").level
    telethon_level = logging.getLogger("telethon").level
    try:
        setup_logging(logging.INFO, [BOT_TOKEN, API_HASH])
        handlers_after_first = list(root.handlers)
        setup_logging(logging.INFO, [BOT_TOKEN, API_HASH])
        handlers_after_second = list(root.handlers)

        assert len(handlers_after_second) == len(handlers_after_first)
        added = [h for h in handlers_after_first if h not in handlers_before]
        assert len(added) == 1

        filter_ = next(
            f for f in added[0].filters if isinstance(f, SecretRedactionFilter)
        )
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg=f"Секрет: {BOT_TOKEN}",
            args=(),
            exc_info=None,
        )
        filter_.filter(record)
        assert BOT_TOKEN not in record.getMessage()
        assert API_HASH not in record.getMessage()

        # Сетевые библиотеки не пишут URL с токеном на уровне DEBUG.
        assert logging.getLogger("aiohttp").level >= logging.WARNING
        assert logging.getLogger("telethon").level >= logging.WARNING
    finally:
        for handler in list(root.handlers):
            if handler not in handlers_before:
                root.removeHandler(handler)
        for handler in handlers_before:
            handler.filters = [
                f for f in handler.filters if not isinstance(f, SecretRedactionFilter)
            ]
        root.setLevel(level_before)
        logging.getLogger("aiohttp").setLevel(aiohttp_level)
        logging.getLogger("telethon").setLevel(telethon_level)


def test_env_example_contains_no_real_secrets() -> None:
    content = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, _, value = stripped.partition("=")
        if key in {"BOT_TOKEN", "API_ID", "API_HASH", "ADMIN_IDS", "TEST_CHANNEL_ID", "PRODUCTION_CHANNEL_ID", "LTL_DATA_DIR"}:
            assert value == "", f"В .env.example значение {key} должно быть пустым"
        elif key == "TIMEZONE":
            assert value == "Europe/Moscow"
        elif key == "LTL_REQUIRE_EXISTING_DB":
            assert value == "0"
        else:
            raise AssertionError(f"Неожиданный ключ в .env.example: {key}")


def test_gitignore_excludes_secrets_sessions_and_data() -> None:
    lines = {
        line.strip()
        for line in (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    required = {
        ".env",
        ".venv/",
        "data/*",
        "!data/.gitkeep",
        "*.session",
        "*.session-journal",
        "*.db",
        "*.db-wal",
        "*.db-shm",
        "__pycache__/",
    }
    assert required <= lines
    # .gitkeep — единственный файл в data, который попадает в Git.
    assert (PROJECT_ROOT / "data" / ".gitkeep").is_file()


def test_requirements_pin_versions_and_include_tzdata() -> None:
    requirements = {
        line.strip()
        for line in (PROJECT_ROOT / "requirements.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.startswith("#")
    }
    names = {item.split("==")[0].strip().lower(): item for item in requirements}
    assert set(names) == {"aiogram", "telethon", "aiosqlite", "python-dotenv", "pillow", "tzdata"}
    for line in names.values():
        assert "==" in line, f"Зависимость {line} должна быть закреплена точной версией"
