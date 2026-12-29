"""Runtime directory protection and one process per persistent volume."""

import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from config.settings import ConfigError, Settings


@contextmanager
def instance(settings: Settings) -> Iterator[None]:
    directory = settings.data_dir
    if settings.require_existing_db and (
        not settings.database_path.is_file() or settings.database_path.stat().st_size == 0
    ):
        raise ConfigError("База для переноса отсутствует или пуста. Проверьте LTL_DATA_DIR.")
    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "posix":
        yield
        return

    import fcntl

    directory.chmod(0o700)
    path = directory / ".lt-league.lock"
    with path.open("a+b") as lock:
        os.fchmod(lock.fileno(), 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConfigError("С этой директорией data уже работает экземпляр бота.") from exc
        for base in (settings.database_path, settings.session_path):
            for suffix in ("", "-journal", "-wal", "-shm"):
                with suppress(FileNotFoundError):
                    Path(str(base) + suffix).chmod(0o600)
        yield

