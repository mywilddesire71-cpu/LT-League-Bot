"""Настройка логирования с редактированием секретов."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

TOKEN_PATTERN = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b")
MASK = "***"


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Заменяет известные секреты и токены вида 123456:ABC... на маску."""
    result = text
    for secret in secrets:
        if secret:
            result = result.replace(secret, MASK)
    return TOKEN_PATTERN.sub(MASK, result)


class SecretRedactionFilter(logging.Filter):
    """Фильтр записей логов: вырезает секреты из сообщения и аргументов."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(secret for secret in secrets if secret)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - логирование не должно падать из-за форматирования
            message = str(record.msg)
        record.msg = redact_secrets(message, self._secrets)
        record.args = None
        return True


class RedactedFormatter(logging.Formatter):
    def __init__(self, *, secrets: Iterable[str], **kwargs) -> None:
        super().__init__(**kwargs)
        self._secrets = tuple(secrets)

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record), self._secrets)


def setup_logging(level: int = logging.INFO, secrets: Iterable[str] = ()) -> None:
    """Настраивает корневой логгер. Повторный вызов не дублирует обработчики."""
    root = logging.getLogger()
    root.setLevel(level)
    if not any(getattr(handler, "_lt_league_handler", False) for handler in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(
            RedactedFormatter(
                secrets=secrets,
                fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        handler._lt_league_handler = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    redaction = SecretRedactionFilter(secrets)
    for handler in root.handlers:
        if not any(isinstance(item, SecretRedactionFilter) for item in handler.filters):
            handler.addFilter(redaction)

    # Сетевые библиотеки не должны писать URL запросов с токеном на уровне DEBUG.
    logging.getLogger("aiogram").setLevel(max(level, logging.INFO))
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)
