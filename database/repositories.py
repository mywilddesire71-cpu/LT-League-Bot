"""Репозитории шаблонов и попыток публикации."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from database.db import Database
from services.entities import EntityValidationError, FormattedMessage

logger = logging.getLogger(__name__)


class TemplateDataError(RuntimeError):
    """Сохранённый шаблон повреждён и не может быть прочитан."""


def utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _parse_created_at(raw: str) -> datetime:
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value


@dataclass(frozen=True, slots=True)
class TemplateRecord:
    id: int
    name: str
    message: FormattedMessage
    created_by: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PublicationRecord:
    id: int
    template_id: int | None
    method: str
    channel_id: str
    sent: bool
    verified: bool
    message_id: int | None
    expected_custom_emoji_ids: tuple[str, ...]
    actual_custom_emoji_ids: tuple[str, ...]
    expected_formatting_count: int
    actual_formatting_count: int
    error: str | None
    details: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PublicationStats:
    total: int
    verified: int


class TemplateRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def save(
        self,
        *,
        name: str,
        message: FormattedMessage,
        created_by: int,
    ) -> TemplateRecord:
        created_at = utc_now()
        template_id = await self._db.execute(
            """
            INSERT INTO templates (name, text, entities_json, created_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, message.text, message.entities_json(), created_by, created_at.isoformat()),
        )
        return TemplateRecord(
            id=template_id,
            name=name,
            message=message,
            created_by=created_by,
            created_at=created_at,
        )

    async def get(self, template_id: int) -> TemplateRecord | None:
        row = await self._db.fetchone(
            "SELECT id, name, text, entities_json, created_by, created_at "
            "FROM templates WHERE id = ?",
            (template_id,),
        )
        if row is None:
            return None
        try:
            message = FormattedMessage.from_storage(row["text"], row["entities_json"])
        except EntityValidationError as exc:
            raise TemplateDataError(f"Шаблон #{template_id} повреждён: {exc}") from exc
        return TemplateRecord(
            id=row["id"],
            name=row["name"],
            message=message,
            created_by=row["created_by"],
            created_at=_parse_created_at(row["created_at"]),
        )

    async def list_recent(self, limit: int = 10) -> list[TemplateRecord]:
        safe_limit = max(1, min(limit, 50))
        rows = await self._db.fetchall(
            "SELECT id, name, text, entities_json, created_by, created_at "
            "FROM templates ORDER BY id DESC LIMIT ?",
            (safe_limit,),
        )
        records: list[TemplateRecord] = []
        for row in rows:
            try:
                message = FormattedMessage.from_storage(row["text"], row["entities_json"])
            except EntityValidationError:
                logger.warning("Шаблон #%s повреждён и пропущен при построении списка", row["id"])
                continue
            records.append(
                TemplateRecord(
                    id=row["id"],
                    name=row["name"],
                    message=message,
                    created_by=row["created_by"],
                    created_at=_parse_created_at(row["created_at"]),
                )
            )
        return records

    async def count(self) -> int:
        row = await self._db.fetchone("SELECT COUNT(*) AS total FROM templates")
        return int(row["total"]) if row is not None else 0


class PublicationRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def save(
        self,
        *,
        template_id: int | None,
        method: str,
        channel_id: str,
        sent: bool,
        verified: bool,
        message_id: int | None,
        expected_custom_emoji_ids: tuple[str, ...],
        actual_custom_emoji_ids: tuple[str, ...],
        expected_formatting_count: int,
        actual_formatting_count: int,
        error: str | None,
        details: str | None,
    ) -> PublicationRecord:
        created_at = utc_now()
        expected_json = json.dumps(list(expected_custom_emoji_ids), ensure_ascii=False)
        actual_json = json.dumps(list(actual_custom_emoji_ids), ensure_ascii=False)
        record_id = await self._db.execute(
            """
            INSERT INTO publication_attempts (
                template_id, method, channel_id, sent, verified, message_id,
                expected_custom_emoji_ids, actual_custom_emoji_ids,
                expected_formatting_count, actual_formatting_count,
                error, details, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                template_id,
                method,
                channel_id,
                int(sent),
                int(verified),
                message_id,
                expected_json,
                actual_json,
                expected_formatting_count,
                actual_formatting_count,
                error,
                details,
                created_at.isoformat(),
            ),
        )
        return PublicationRecord(
            id=record_id,
            template_id=template_id,
            method=method,
            channel_id=channel_id,
            sent=sent,
            verified=verified,
            message_id=message_id,
            expected_custom_emoji_ids=tuple(expected_custom_emoji_ids),
            actual_custom_emoji_ids=tuple(actual_custom_emoji_ids),
            expected_formatting_count=expected_formatting_count,
            actual_formatting_count=actual_formatting_count,
            error=error,
            details=details,
            created_at=created_at,
        )

    async def stats(self, channel_id: str | None = None) -> PublicationStats:
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS total, COALESCE(SUM(verified), 0) AS verified "
            "FROM publication_attempts WHERE ? IS NULL OR channel_id = ?", (channel_id, channel_id),
        )
        if row is None:
            return PublicationStats(total=0, verified=0)
        return PublicationStats(total=int(row["total"]), verified=int(row["verified"]))
