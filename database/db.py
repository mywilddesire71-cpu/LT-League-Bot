"""Асинхронное подключение к SQLite и инициализация схемы через миграции."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from config.settings import DEFAULT_DATABASE_NAME
from database.migrations import (
    LATEST_VERSION,
    PHASE_01_SCHEMA,
    apply_migrations,
    current_schema_version,
)

# Историческое имя схемы Phase 01 сохранено для совместимости импортов.
SCHEMA = PHASE_01_SCHEMA


class Transaction:
    """Операции внутри одной транзакции BEGIN IMMEDIATE ... COMMIT/ROLLBACK."""

    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        cursor = await self._connection.execute(sql, params)
        return int(cursor.lastrowid or 0)

    async def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> aiosqlite.Row | None:
        cursor = await self._connection.execute(sql, params)
        try:
            return await cursor.fetchone()
        finally:
            await cursor.close()

    async def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
        cursor = await self._connection.execute(sql, params)
        try:
            return list(await cursor.fetchall())
        finally:
            await cursor.close()


class Database:
    """Одно ленивое подключение aiosqlite с блокировкой на операции.

    Одно соединение минимизирует потребление памяти и подходит для
    небольших нагрузок Telegram-бота на бесплатном хостинге.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._connection: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._connection is not None

    async def connect(self) -> None:
        async with self._lock:
            if self._connection is not None:
                return
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            connection = await aiosqlite.connect(self.path)
            connection.row_factory = aiosqlite.Row
            await connection.execute("PRAGMA foreign_keys = ON")
            await connection.execute("PRAGMA busy_timeout = 5000")
            await connection.execute("PRAGMA journal_mode = WAL")
            try:
                await apply_migrations(connection)
                await connection.commit()
            except BaseException:
                await connection.close()
                raise
            self._connection = connection

    async def close(self) -> None:
        async with self._lock:
            if self._connection is None:
                return
            await self._connection.close()
            self._connection = None

    def _require_connection(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("База данных не подключена. Вызовите connect().")
        return self._connection

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """Выполняет INSERT/UPDATE/DELETE и возвращает lastrowid."""
        async with self._lock:
            connection = self._require_connection()
            cursor = await connection.execute(sql, params)
            await connection.commit()
            return int(cursor.lastrowid or 0)

    async def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> aiosqlite.Row | None:
        async with self._lock:
            connection = self._require_connection()
            cursor = await connection.execute(sql, params)
            try:
                return await cursor.fetchone()
            finally:
                await cursor.close()

    async def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
        async with self._lock:
            connection = self._require_connection()
            cursor = await connection.execute(sql, params)
            try:
                return list(await cursor.fetchall())
            finally:
                await cursor.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Transaction]:
        """Транзакция для связанных изменений в нескольких таблицах."""
        async with self._lock:
            connection = self._require_connection()
            await connection.execute("BEGIN IMMEDIATE")
            try:
                yield Transaction(connection)
            except BaseException:
                await connection.rollback()
                raise
            else:
                await connection.commit()

    async def backup_publication_data(self, staging: Path, media: Path, *, max_bytes: int) -> None:
        """Take a SQLite snapshot and copy only banner files referenced by it."""
        async with self._lock:
            connection = self._require_connection()
            transaction = Transaction(connection)
            pages = (await transaction.fetchone("PRAGMA page_count"))[0]
            page_size = (await transaction.fetchone("PRAGMA page_size"))[0]
            paths = []
            size = pages * page_size
            rows = await transaction.fetchall("SELECT filename FROM publication_banners")
            for row in rows:
                name = row["filename"]
                path = Path(name)
                if path.name != name or path.suffix not in {".png", ".jpg"}:
                    raise ValueError("Некорректное имя файла баннера.")
                source = media / name
                if source.is_symlink() or source.resolve().parent != media.resolve():
                    raise ValueError("Некорректный путь к баннеру.")
                size += source.stat().st_size
                paths.append(source)
            if size > max_bytes:
                raise ValueError("Исходные файлы превышают лимит резервной копии в Telegram.")
            async with aiosqlite.connect(staging / DEFAULT_DATABASE_NAME) as target:
                await connection.backup(target)
            if paths:
                (staging / "media").mkdir()
            for source in paths:
                await asyncio.to_thread(shutil.copyfile, source, staging / "media" / source.name)

    async def schema_version(self) -> int:
        async with self._lock:
            connection = self._require_connection()
            return await current_schema_version(connection)

    @staticmethod
    def latest_schema_version() -> int:
        return LATEST_VERSION
