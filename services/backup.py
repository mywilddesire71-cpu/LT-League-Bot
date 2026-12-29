"""Archive a consistent SQLite snapshot and the associated banner files."""

import asyncio
import shutil
from pathlib import Path

from database.db import Database


async def create_backup(db: Database, media: Path, directory: Path) -> Path:
    staging = directory / "data"
    staging.mkdir()
    await db.backup_publication_data(staging, media, max_bytes=49_000_000)
    return Path(await asyncio.to_thread(
        shutil.make_archive, str(directory / "lt-league-backup"), "zip", directory, "data",
    ))

