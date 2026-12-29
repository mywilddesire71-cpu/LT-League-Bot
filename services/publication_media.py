"""Persistent publication banners and schedule signature."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import suppress
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from database.db import Database

BANNER_TYPES = ("MATCHCALL", "MATCHES")
MAX_BANNER_BYTES = 10 * 1024 * 1024
CAPTION_LIMIT = 1024
DEFAULT_SIGNATURE = "@ltleague"
logger = logging.getLogger(__name__)


class BannerUpload(BytesIO):
    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > MAX_BANNER_BYTES:
            raise ValueError("Размер баннера превышает 10 МБ.")
        return super().write(data)


@dataclass(frozen=True, slots=True)
class Banner:
    name: str
    content: bytes


def _validate(content: bytes) -> tuple[str, int, int]:
    from PIL import Image

    if len(content) > MAX_BANNER_BYTES:
        raise ValueError("Размер баннера превышает 10 МБ.")
    try:
        with Image.open(BytesIO(content)) as image:
            width, height = image.size
            kind = image.format
            if kind not in {"JPEG", "PNG"} or getattr(image, "n_frames", 1) != 1:
                raise ValueError("Ожидается статичное изображение JPEG или PNG.")
            if width + height > 10000 or max(width, height) > 20 * min(width, height):
                raise ValueError("Сумма сторон не должна превышать 10000 px, пропорции — 20:1.")
            image.verify()
        with Image.open(BytesIO(content)) as image:
            image.load()
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("Файл не является корректным изображением JPEG или PNG.") from exc
    return ("jpg" if kind == "JPEG" else "png"), width, height


class PublicationMedia:
    def __init__(self, db: Database, directory: Path) -> None:
        self.db = db
        self.directory = directory

    async def configured(self, kind: str) -> bool:
        row = await self.db.fetchone("SELECT 1 FROM publication_banners WHERE kind = ?", (kind,))
        return row is not None

    async def get(self, kind: str) -> Banner | None:
        async with self.db.transaction() as tx:
            row = await tx.fetchone("SELECT filename FROM publication_banners WHERE kind = ?", (kind,))
            if row:
                return Banner(row["filename"], await asyncio.to_thread((self.directory / row["filename"]).read_bytes))
        return None

    async def replace(self, kind: str, content: bytes) -> None:
        if kind not in BANNER_TYPES:
            raise ValueError("Неизвестный тип баннера.")
        extension, width, height = await asyncio.to_thread(_validate, content)
        self.directory.mkdir(parents=True, exist_ok=True)
        name = f"{uuid4().hex}.{extension}"
        path = self.directory / name
        try:
            async with self.db.transaction() as tx:
                old = await tx.fetchone("SELECT filename FROM publication_banners WHERE kind = ?", (kind,))
                path.write_bytes(content)
                await tx.execute(
                    "INSERT INTO publication_banners VALUES (?, ?, ?, ?, ?)"
                    " ON CONFLICT(kind) DO UPDATE SET filename=excluded.filename, width=excluded.width,"
                    " height=excluded.height, size_bytes=excluded.size_bytes",
                    (kind, name, width, height, len(content)),
                )
        except Exception:
            with suppress(FileNotFoundError):
                path.unlink()
            raise
        if old:
            self._cleanup(old["filename"])

    async def delete(self, kind: str) -> None:
        async with self.db.transaction() as tx:
            old = await tx.fetchone("SELECT filename FROM publication_banners WHERE kind = ?", (kind,))
            await tx.execute("DELETE FROM publication_banners WHERE kind = ?", (kind,))
        if old:
            self._cleanup(old["filename"])

    def _cleanup(self, name: str) -> None:
        try:
            (self.directory / name).unlink(missing_ok=True)
        except OSError:
            logger.warning("Не удалось удалить прежний файл баннера %s", name)

    async def signature(self) -> str:
        row = await self.db.fetchone("SELECT signature FROM schedule_publication_settings WHERE id = 1")
        return row["signature"] if row else DEFAULT_SIGNATURE

    async def set_signature(self, text: str) -> None:
        if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", text):
            raise ValueError("Укажите подпись канала в формате @username (5–32 символа после @).")
        await self.db.execute(
            "INSERT INTO schedule_publication_settings VALUES (1, ?)"
            " ON CONFLICT(id) DO UPDATE SET signature=excluded.signature", (text,),
        )

