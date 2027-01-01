"""Validated SQLite snapshot with exclusive creation."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path


def snapshot(source: Path, destination: Path) -> None:
    source = source.resolve(strict=True)
    if source.stat().st_size == 0:
        raise ValueError("Исходная база пуста.")
    destination = destination.resolve()
    if destination == source:
        raise ValueError("Назначение должно отличаться от исходной базы.")
    descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        with (
            closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original,
            closing(sqlite3.connect(destination)) as target,
        ):
            original.backup(target)
            target.execute("PRAGMA journal_mode=DELETE").close()
            if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("SQLite не прошла integrity_check.")
            if not target.execute("SELECT 1 FROM schema_migrations LIMIT 1").fetchone():
                raise ValueError("В исходной базе нет схемы LT League Bot.")
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
