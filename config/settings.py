"""Загрузка и валидация конфигурации из окружения и .env.

Секреты (BOT_TOKEN, API_HASH) не логируются и не попадают в сообщения
об ошибках: в тексте ошибок указывается только имя параметра.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TIMEZONE = "Europe/Moscow"
DEFAULT_DATABASE_NAME = "lt_league.db"
DEFAULT_SESSION_NAME = "premium_account.session"

BOT_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")
API_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")
CHANNEL_USERNAME_RE = re.compile(r"^@[A-Za-z0-9_]{4,32}$")


class ConfigError(ValueError):
    """Понятная ошибка конфигурации без раскрытия секретов."""


@dataclass(frozen=True, slots=True)
class Settings:
    """Настройки приложения. Создаются через load_settings()."""

    bot_token: str
    api_id: int | None
    api_hash: str | None
    admin_ids: frozenset[int]
    test_channel_id: int | str
    timezone: str
    database_path: Path
    session_path: Path
    data_dir: Path
    production_channel_id: int | None = None
    require_existing_db: bool = False

    @property
    def telethon_configured(self) -> bool:
        return self.api_id is not None and self.api_hash is not None

    @property
    def test_channel_label(self) -> str:
        return str(self.test_channel_id)

    def secret_values(self) -> tuple[str, ...]:
        """Значения, которые нельзя выводить в логах и сообщениях об ошибках."""
        values: list[str] = [self.bot_token]
        if self.api_hash:
            values.append(self.api_hash)
        return tuple(value for value in values if value)


@dataclass(frozen=True, slots=True)
class TelethonCredentials:
    """Данные, необходимые локальному скрипту авторизации Telethon."""

    api_id: int
    api_hash: str
    session_path: Path
    data_dir: Path


def _read_env(env_file: Path) -> dict[str, str]:
    """Читает .env, не изменяя os.environ. Переменные окружения имеют приоритет."""
    values: dict[str, str] = {}
    if env_file.is_file():
        for key, value in dotenv_values(env_file).items():
            if value is not None:
                values[key] = value
    for key in (
        "BOT_TOKEN",
        "API_ID",
        "API_HASH",
        "ADMIN_IDS",
        "TEST_CHANNEL_ID",
        "PRODUCTION_CHANNEL_ID",
        "LTL_DATA_DIR",
        "LTL_REQUIRE_EXISTING_DB",
        "TIMEZONE",
    ):
        env_value = os.environ.get(key)
        if env_value is not None and env_value.strip() != "":
            values[key] = env_value
    return values


def _get(values: dict[str, str], key: str) -> str:
    return (values.get(key) or "").strip()


def _parse_admin_ids(raw: str) -> frozenset[int]:
    if not raw:
        raise ConfigError("ADMIN_IDS не задан. Укажите ID администраторов через запятую.")
    items = [part.strip() for part in raw.split(",") if part.strip()]
    if not items:
        raise ConfigError("ADMIN_IDS не содержит ни одного идентификатора.")
    admin_ids: set[int] = set()
    for item in items:
        try:
            value = int(item)
        except ValueError as exc:
            raise ConfigError("ADMIN_IDS содержит значение, которое не является целым числом.") from exc
        if value <= 0:
            raise ConfigError("ADMIN_IDS: идентификаторы пользователей должны быть положительными.")
        admin_ids.add(value)
    return frozenset(admin_ids)


def _parse_test_channel_id(raw: str) -> int | str:
    if not raw:
        raise ConfigError("TEST_CHANNEL_ID не задан. Укажите ID тестового канала или @username.")
    if raw.startswith("@"):
        if not CHANNEL_USERNAME_RE.match(raw):
            raise ConfigError("TEST_CHANNEL_ID: некорректный @username канала.")
        return raw
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(
            "TEST_CHANNEL_ID должен быть числовым ID канала (например, -1001234567890) или @username."
        ) from exc
    if value >= 0:
        raise ConfigError(
            "TEST_CHANNEL_ID: числовой ID канала должен быть отрицательным (начинается с -100...)."
        )
    return value


def _production_channel(values: dict[str, str], test: int | str) -> int | None:
    raw = _get(values, "PRODUCTION_CHANNEL_ID")
    if not raw:
        return None
    if not re.fullmatch(r"-100[0-9]+", raw):
        raise ConfigError("PRODUCTION_CHANNEL_ID должен быть числовым ID канала формата -100…")
    channel = int(raw)
    if channel == test:
        raise ConfigError("PRODUCTION_CHANNEL_ID и TEST_CHANNEL_ID должны указывать разные каналы.")
    return channel


def _data_dir(root: Path, values: dict[str, str]) -> Path:
    return root / (_get(values, "LTL_DATA_DIR") or "data")


def _parse_api_id(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError("API_ID должен быть целым числом.") from exc
    if value <= 0:
        raise ConfigError("API_ID должен быть положительным числом.")
    return value


def _parse_api_hash(raw: str) -> str:
    if not API_HASH_RE.match(raw):
        raise ConfigError("API_HASH должен состоять из 32 шестнадцатеричных символов.")
    return raw


def _parse_timezone(raw: str) -> str:
    tz_name = raw or DEFAULT_TIMEZONE
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(
            "TIMEZONE: часовой пояс не найден. Пример: Europe/Moscow."
        ) from exc
    return tz_name


def _parse_api_pair(values: dict[str, str]) -> tuple[int | None, str | None]:
    raw_id = _get(values, "API_ID")
    raw_hash = _get(values, "API_HASH")
    if not raw_id and not raw_hash:
        return None, None
    if not raw_id or not raw_hash:
        raise ConfigError(
            "API_ID и API_HASH должны быть заданы вместе (оба параметра или ни одного)."
        )
    return _parse_api_id(raw_id), _parse_api_hash(raw_hash)


def load_settings(
    env_file: str | Path | None = None,
    *,
    project_root: str | Path | None = None,
) -> Settings:
    """Загружает настройки бота и проверяет их корректность.

    Если API_ID/API_HASH не заданы, бот запускается в режиме только Bot API:
    публикация через Telethon будет недоступна с понятным сообщением.
    """
    root = Path(project_root) if project_root is not None else PROJECT_ROOT
    env_path = Path(env_file) if env_file is not None else root / ".env"
    values = _read_env(env_path)

    bot_token = _get(values, "BOT_TOKEN")
    if not bot_token:
        raise ConfigError("BOT_TOKEN не задан. Скопируйте .env.example в .env и заполните его.")
    if not BOT_TOKEN_RE.match(bot_token):
        raise ConfigError(
            "BOT_TOKEN имеет неверный формат. Проверьте значение, выданное @BotFather."
        )

    api_id, api_hash = _parse_api_pair(values)
    admin_ids = _parse_admin_ids(_get(values, "ADMIN_IDS"))
    test_channel_id = _parse_test_channel_id(_get(values, "TEST_CHANNEL_ID"))
    tz_name = _parse_timezone(_get(values, "TIMEZONE"))

    data_dir = _data_dir(root, values)
    return Settings(
        bot_token=bot_token,
        api_id=api_id,
        api_hash=api_hash,
        admin_ids=admin_ids,
        test_channel_id=test_channel_id,
        production_channel_id=_production_channel(values, test_channel_id),
        require_existing_db=_get(values, "LTL_REQUIRE_EXISTING_DB").lower() in {"1", "true", "yes"},
        timezone=tz_name,
        database_path=data_dir / DEFAULT_DATABASE_NAME,
        session_path=data_dir / DEFAULT_SESSION_NAME,
        data_dir=data_dir,
    )


def load_telethon_credentials(
    env_file: str | Path | None = None,
    *,
    project_root: str | Path | None = None,
) -> TelethonCredentials:
    """Загружает только API_ID/API_HASH для локальной авторизации Telethon."""
    root = Path(project_root) if project_root is not None else PROJECT_ROOT
    env_path = Path(env_file) if env_file is not None else root / ".env"
    values = _read_env(env_path)

    raw_id = _get(values, "API_ID")
    raw_hash = _get(values, "API_HASH")
    if not raw_id or not raw_hash:
        raise ConfigError(
            "Для авторизации Telethon задайте API_ID и API_HASH в .env "
            "(получить: https://my.telegram.org/apps)."
        )
    api_id = _parse_api_id(raw_id)
    api_hash = _parse_api_hash(raw_hash)
    data_dir = _data_dir(root, values)
    return TelethonCredentials(
        api_id=api_id,
        api_hash=api_hash,
        session_path=data_dir / DEFAULT_SESSION_NAME,
        data_dir=data_dir,
    )
