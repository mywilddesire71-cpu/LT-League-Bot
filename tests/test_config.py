"""Тесты конфигурации."""

from __future__ import annotations

from pathlib import Path

import pytest

from config.settings import ConfigError, load_settings, load_telethon_credentials
from tests.fakes import ADMIN_ID, API_HASH, BOT_TOKEN, TEST_CHANNEL_ID


def test_load_settings_valid_integer_channel(settings_factory) -> None:
    settings = settings_factory(with_telethon=True)

    assert settings.bot_token == BOT_TOKEN
    assert settings.api_id == 12345
    assert settings.api_hash == API_HASH
    assert settings.admin_ids == frozenset({ADMIN_ID})
    assert settings.test_channel_id == TEST_CHANNEL_ID
    assert settings.test_channel_label == str(TEST_CHANNEL_ID)
    assert settings.timezone == "Europe/Moscow"
    assert settings.telethon_configured is True
    assert settings.database_path == settings.data_dir / "lt_league.db"
    assert settings.session_path == settings.data_dir / "premium_account.session"
    assert BOT_TOKEN in settings.secret_values()
    assert API_HASH in settings.secret_values()


def test_load_settings_admin_list_and_username_channel(settings_factory) -> None:
    settings = settings_factory(
        ADMIN_IDS="111, 222,111 , 333",
        TEST_CHANNEL_ID="@lt_league_test_channel",
        TIMEZONE="Asia/Yekaterinburg",
    )

    assert settings.admin_ids == frozenset({111, 222, 333})
    assert settings.test_channel_id == "@lt_league_test_channel"
    assert settings.timezone == "Asia/Yekaterinburg"
    assert settings.telethon_configured is False
    assert settings.api_id is None and settings.api_hash is None
    assert settings.secret_values() == (BOT_TOKEN,)


def test_timezone_defaults_to_moscow(settings_factory) -> None:
    settings = settings_factory(TIMEZONE="")
    assert settings.timezone == "Europe/Moscow"


@pytest.mark.parametrize(
    ("override", "expected_fragment"),
    [
        ({"BOT_TOKEN": ""}, "BOT_TOKEN не задан"),
        ({"BOT_TOKEN": "not-a-token"}, "BOT_TOKEN имеет неверный формат"),
        ({"ADMIN_IDS": ""}, "ADMIN_IDS не задан"),
        ({"ADMIN_IDS": "111,abc"}, "не является целым числом"),
        ({"ADMIN_IDS": "0"}, "положительными"),
        ({"TEST_CHANNEL_ID": ""}, "TEST_CHANNEL_ID не задан"),
        ({"TEST_CHANNEL_ID": "12345"}, "отрицательным"),
        ({"TEST_CHANNEL_ID": "channel"}, "числовым ID"),
        ({"TEST_CHANNEL_ID": "@ab"}, "некорректный @username"),
        ({"TIMEZONE": "Mars/Olympus"}, "не найден"),
        ({"API_ID": "12345"}, "должны быть заданы вместе"),
        ({"API_HASH": API_HASH}, "должны быть заданы вместе"),
        ({"API_ID": "abc", "API_HASH": API_HASH}, "API_ID должен быть целым"),
        ({"API_ID": "0", "API_HASH": API_HASH}, "API_ID должен быть положительным"),
        ({"API_ID": "123", "API_HASH": "short"}, "API_HASH должен состоять"),
    ],
)
def test_load_settings_rejects_invalid_values(settings_factory, override, expected_fragment) -> None:
    with pytest.raises(ConfigError) as exc_info:
        settings_factory(**override)
    assert expected_fragment in str(exc_info.value)


def test_errors_do_not_leak_bot_token(settings_factory) -> None:
    secret_token = "123456789:AAVerySecretTokenValue_should_never_leak"
    with pytest.raises(ConfigError) as exc_info:
        settings_factory(BOT_TOKEN=secret_token, ADMIN_IDS="bad")
    assert secret_token not in str(exc_info.value)


def test_missing_env_file_reports_missing_bot_token(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="BOT_TOKEN не задан"):
        load_settings(tmp_path / "missing.env", project_root=tmp_path)


def test_load_telethon_credentials(settings_factory, tmp_path: Path) -> None:
    settings_factory(with_telethon=True)
    credentials = load_telethon_credentials(project_root=tmp_path)

    assert credentials.api_id == 12345
    assert credentials.api_hash == API_HASH
    assert credentials.session_path == tmp_path / "data" / "premium_account.session"
    assert credentials.data_dir == tmp_path / "data"


def test_load_telethon_credentials_requires_pair(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("BOT_TOKEN=whatever\nAPI_ID=123\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="API_ID и API_HASH"):
        load_telethon_credentials(project_root=tmp_path)
