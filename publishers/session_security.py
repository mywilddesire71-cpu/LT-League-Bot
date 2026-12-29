"""Ограничение доступа к файлу сессии Telethon."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

logger = logging.getLogger(__name__)

SESSION_FILE_MODE = 0o600
SESSION_DIR_MODE = 0o700


def secure_session_file(session_path: str | Path) -> None:
    """Выставляет права 0600 на файл сессии и 0700 на каталог data.

    На POSIX это реально ограничивает доступ других пользователей.
    На Windows os.chmod меняет только атрибут read-only; там защита
    обеспечивается правами профиля пользователя (см. README).
    """
    path = Path(session_path)
    directory = path.parent
    try:
        if directory.exists():
            os.chmod(directory, SESSION_DIR_MODE)
    except OSError:
        logger.warning("Не удалось изменить права каталога сессии")
    candidates = [path]
    for suffix in ("-journal", "-wal", "-shm"):
        candidates.append(path.with_name(path.name + suffix))
    for candidate in candidates:
        if candidate.exists():
            try:
                os.chmod(candidate, SESSION_FILE_MODE)
            except OSError:
                logger.warning("Не удалось изменить права файла сессии")


def session_permissions_ok(session_path: str | Path) -> bool:
    """Проверяет, что на POSIX у файла сессии нет прав для group/other."""
    path = Path(session_path)
    if os.name != "posix":
        return True
    if not path.exists():
        return False
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return False
    return (mode & 0o077) == 0
