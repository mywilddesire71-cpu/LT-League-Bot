"""Make a checked SQLite snapshot in a new file, after stopping the local bot."""

import argparse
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
            if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("SQLite не прошла integrity_check.")
            if not target.execute("SELECT 1 FROM schema_migrations LIMIT 1").fetchone():
                raise ValueError("В исходной базе нет схемы LT League Bot.")
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    snapshot(args.source, args.destination)
    print("Снимок сохранён. PRAGMA integrity_check: ok.")

