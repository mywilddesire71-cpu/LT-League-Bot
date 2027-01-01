"""Репозитории Phase 02: стадионы, эмодзи, клубы, сезоны, участники, аудит."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite

from database.catalog import (
    country_code_for_name,
    country_name_for_code,
    flag_for_country_code,
    normalize_country_code,
)
from database.db import Database, Transaction
from database.schedule_integration import (
    sync_future_matches_for_club,
    sync_future_matches_for_participant,
)
from database.sqlite_snapshot import snapshot
from services.league_models import (
    SEASON_STATUS_ACTIVE,
    SEASON_STATUS_ARCHIVED,
    SEASON_STATUS_DRAFT,
    SEASON_STATUS_FINISHED,
    SEASON_STATUS_LABELS,
    SEASON_STATUSES,
    SeasonSettings,
    SeasonSettingsError,
)
from services.rating_emojis import RATING_KEYS, RatingEmoji, rating_label
from services.standings import STANDINGS_ZONE_EMOJI

logger = logging.getLogger(__name__)

DEFAULT_PAGE_SIZE = 5
MAX_ALIASES = 12
MAX_ALIAS_LENGTH = 60
MAX_FULL_NAME_LENGTH = 100
MAX_SHORT_NAME_LENGTH = 40
MAX_COUNTRY_LENGTH = 60
MAX_COUNTRY_CODE_LENGTH = 10
MAX_STADIUM_NAME_LENGTH = 100
MAX_CITY_LENGTH = 100
MAX_EMOJI_TEXT_LENGTH = 32
MAX_EMOJI_NAME_LENGTH = 60
MAX_ROLE_LENGTH = 60


class LeagueDataError(RuntimeError):
    """Ошибка данных лиги (некорректные поля, повреждённые записи)."""


class DuplicateError(LeagueDataError):
    """Нарушение уникальности названий или идентификаторов."""


class NotFoundError(LeagueDataError):
    """Запись не найдена."""


class InvalidStateError(LeagueDataError):
    """Операция недопустима в текущем состоянии сезона/участника."""


class SeasonDataError(LeagueDataError):
    """Повреждённые настройки сезона в SQLite."""


def utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _parse_dt(raw: str) -> datetime:
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value


def _json_loads(raw: str, *, context: str) -> Any:
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise LeagueDataError(f"Повреждён JSON ({context}).") from exc


def normalize_name(value: str) -> str:
    return " ".join(value.split()).casefold()


def normalize_aliases(values: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    """Очищает альтернативные обозначения, убирает пустые и повторы."""
    result: list[str] = []
    seen: set[str] = set()
    for raw in values or ():
        if not isinstance(raw, str):
            raise LeagueDataError("Альтернативные обозначения должны быть строками.")
        value = " ".join(raw.split())
        if not value:
            continue
        if len(value) > MAX_ALIAS_LENGTH:
            raise LeagueDataError(
                f"Альтернативное обозначение {value!r} длиннее {MAX_ALIAS_LENGTH} символов."
            )
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            result.append(value)
    if len(result) > MAX_ALIASES:
        raise LeagueDataError(f"Слишком много альтернативных обозначений (максимум {MAX_ALIASES}).")
    return tuple(result)


def split_aliases_text(text: str | None) -> list[str]:
    """Разбирает ввод администратора: обозначения через запятую/точку с запятой/перенос."""
    if not text:
        return []
    normalized = text.replace(";", ",").replace("\n", ",")
    return [part.strip() for part in normalized.split(",") if part.strip()]


def _clamp_page(page: int) -> int:
    return page if isinstance(page, int) and page >= 1 else 1


def _clamp_per_page(per_page: int) -> int:
    return max(1, min(per_page, 50))


def _require_text(value: Any, *, title: str, max_length: int, required: bool = True) -> str:
    if not isinstance(value, str):
        raise LeagueDataError(f"{title}: ожидалась строка.")
    cleaned = " ".join(value.split()) if required else value.strip()
    if required and not cleaned:
        raise LeagueDataError(f"{title} не может быть пустым.")
    if len(cleaned) > max_length:
        raise LeagueDataError(f"{title}: не более {max_length} символов.")
    return cleaned


def _require_optional_positive_int(value: Any, *, title: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise LeagueDataError(f"{title} должен быть положительным целым числом.")
    return value


async def _audit_insert(
    tx: Transaction,
    *,
    actor_id: int | None,
    action: str,
    entity_type: str,
    entity_id: int | None,
    season_id: int | None,
    summary: str,
    details: dict[str, Any] | None = None,
) -> int:
    return await tx.execute(
        """
        INSERT INTO audit_log (
            actor_id, action, entity_type, entity_id, season_id, summary, details_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            actor_id,
            action,
            entity_type,
            entity_id,
            season_id,
            summary,
            json.dumps(details or {}, ensure_ascii=False, separators=(",", ":")),
            utc_now().isoformat(),
        ),
    )


# --- Записи -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StadiumRecord:
    id: int
    name: str
    city: str
    capacity: int | None
    created_at: datetime
    updated_at: datetime
    clubs_count: int = 0
    country_code: str = ""


@dataclass(frozen=True, slots=True)
class EmojiRecord:
    id: int
    custom_emoji_id: str
    name: str
    role: str
    fallback_char: str
    created_by: int
    created_at: datetime
    updated_at: datetime
    clubs_count: int = 0


@dataclass(frozen=True, slots=True)
class ClubRecord:
    id: int
    full_name: str
    short_name: str
    aliases: tuple[str, ...]
    country: str
    emoji: str
    premium_emoji_id: str | None
    emoji_library_id: int | None
    stadium_id: int | None
    stadium_name: str | None
    manager_telegram_id: int | None
    is_archived: bool
    created_at: datetime
    updated_at: datetime
    country_code: str = ""
    emoji_name: str | None = None

    @property
    def badge(self) -> str:
        """Обычное обозначение клуба: эмодзи или резервный флаг страны."""
        return (
            self.emoji
            or flag_for_country_code(self.country_code)
            or flag_for_country_code(country_code_for_name(self.country))
            or "🛡"
        )


@dataclass(frozen=True, slots=True)
class SeasonRecord:
    id: int
    name: str
    number: int
    status: str
    start_date: date
    copied_from_season_id: int | None
    created_by: int
    created_at: datetime
    updated_at: datetime
    settings: SeasonSettings
    participants_count: int = 0
    active_participants_count: int = 0
    is_public: bool = True


@dataclass(frozen=True, slots=True)
class ParticipantRecord:
    id: int
    season_id: int
    club_id: int
    status: str
    joined_at: datetime
    withdrawn_at: datetime | None
    replaced_at: datetime | None
    updated_at: datetime
    club_full_name: str
    club_short_name: str
    club_emoji: str = ""
    club_premium_emoji_id: str | None = None
    season_name: str = ""
    season_number: int = 0
    club_country_code: str = ""
    club_country: str = ""

    @property
    def badge(self) -> str:
        return (
            self.club_emoji
            or flag_for_country_code(self.club_country_code)
            or flag_for_country_code(country_code_for_name(self.club_country))
            or "🛡"
        )


@dataclass(frozen=True, slots=True)
class ReplacementRecord:
    id: int
    season_id: int
    participant_id: int
    old_club_id: int
    old_club_name: str
    new_club_id: int
    new_club_name: str
    inherit_points: bool
    inherit_results: bool
    preserve_old_club_history: bool
    preserve_player_stats: bool
    reason: str
    created_by: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class AuditRecord:
    id: int
    actor_id: int | None
    action: str
    entity_type: str
    entity_id: int | None
    season_id: int | None
    summary: str
    details: dict[str, Any]
    created_at: datetime


def _stadium_from_row(row: aiosqlite.Row) -> StadiumRecord:
    keys = row.keys()
    return StadiumRecord(
        id=row["id"],
        name=row["name"],
        city=row["city"],
        capacity=row["capacity"],
        created_at=_parse_dt(row["created_at"]),
        updated_at=_parse_dt(row["updated_at"]),
        clubs_count=int(row["clubs_count"]) if "clubs_count" in keys else 0,
        country_code=row["country_code"],
    )


_STADIUM_SELECT = """
SELECT s.id, s.name, s.city, s.capacity, s.created_at, s.updated_at, s.country_code,
       (SELECT COUNT(*) FROM clubs c WHERE c.stadium_id = s.id) AS clubs_count
FROM stadiums s
"""


class StadiumRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def count(self) -> int:
        row = await self._db.fetchone("SELECT COUNT(*) AS total FROM stadiums")
        return int(row["total"]) if row else 0

    async def get(self, stadium_id: int) -> StadiumRecord | None:
        row = await self._db.fetchone(_STADIUM_SELECT + " WHERE s.id = ?", (stadium_id,))
        return _stadium_from_row(row) if row else None

    async def list_page(
        self, page: int = 1, per_page: int = DEFAULT_PAGE_SIZE
    ) -> tuple[list[StadiumRecord], int]:
        page = _clamp_page(page)
        per_page = _clamp_per_page(per_page)
        total = await self.count()
        rows = await self._db.fetchall(
            _STADIUM_SELECT + " ORDER BY s.name COLLATE NOCASE, s.id LIMIT ? OFFSET ?",
            (per_page, (page - 1) * per_page),
        )
        return [_stadium_from_row(row) for row in rows], total

    async def list_all(self) -> list[StadiumRecord]:
        rows = await self._db.fetchall(_STADIUM_SELECT + " ORDER BY s.name COLLATE NOCASE, s.id")
        return [_stadium_from_row(row) for row in rows]

    @staticmethod
    async def _ensure_unique(
        tx: Transaction, name: str, *, exclude_id: int | None
    ) -> None:
        rows = await tx.fetchall("SELECT id, name FROM stadiums")
        key = normalize_name(name)
        for row in rows:
            if exclude_id is not None and row["id"] == exclude_id:
                continue
            if normalize_name(row["name"]) == key:
                raise DuplicateError(f"Стадион «{name}» уже существует.")

    async def _validate_fields(self, name: Any, city: Any) -> tuple[str, str]:
        clean_name = _require_text(name, title="Название стадиона", max_length=MAX_STADIUM_NAME_LENGTH)
        clean_city = _require_text(
            city or "", title="Город", max_length=MAX_CITY_LENGTH, required=False
        )
        return clean_name, clean_city

    async def create(
        self, *, name: str, city: str = "", capacity: int | None = None, country_code: str = "",
        actor_id: int | None,
    ) -> StadiumRecord:
        # Вместимость больше не используется и не валидируется; параметр оставлен
        # для совместимости вызовов, колонка в SQLite хранится как NULL.
        del capacity
        clean_name, clean_city = await self._validate_fields(name, city)
        code = _normalize_country_code_field(country_code)
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            await self._ensure_unique(tx, clean_name, exclude_id=None)
            stadium_id = await tx.execute(
                "INSERT INTO stadiums (name, city, capacity, country_code, created_at, updated_at) "
                "VALUES (?, ?, NULL, ?, ?, ?)",
                (clean_name, clean_city, code, now, now),
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="stadium_created",
                entity_type="stadium",
                entity_id=stadium_id,
                season_id=None,
                summary=f"Добавлен стадион «{clean_name}»",
                details={"name": clean_name, "city": clean_city, "country_code": code},
            )
        record = await self.get(stadium_id)
        assert record is not None
        return record

    async def update(
        self,
        stadium_id: int,
        *,
        name: str,
        city: str = "",
        capacity: int | None = None,
        country_code: str | None = None,
        actor_id: int | None,
    ) -> StadiumRecord:
        del capacity
        clean_name, clean_city = await self._validate_fields(name, city)
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            existing = await tx.fetchone("SELECT * FROM stadiums WHERE id = ?", (stadium_id,))
            if existing is None:
                raise NotFoundError(f"Стадион #{stadium_id} не найден.")
            code = existing["country_code"] if country_code is None else _normalize_country_code_field(country_code)
            await self._ensure_unique(tx, clean_name, exclude_id=stadium_id)
            await tx.execute(
                "UPDATE stadiums SET name = ?, city = ?, country_code = ?, updated_at = ? WHERE id = ?",
                (clean_name, clean_city, code, now, stadium_id),
            )
            changes: dict[str, Any] = {}
            if existing["name"] != clean_name:
                changes["name"] = {"old": existing["name"], "new": clean_name}
            if existing["city"] != clean_city:
                changes["city"] = {"old": existing["city"], "new": clean_city}
            if existing["country_code"] != code:
                changes["country_code"] = {"old": existing["country_code"], "new": code}
            if changes:
                await _audit_insert(
                    tx,
                    actor_id=actor_id,
                    action="stadium_updated",
                    entity_type="stadium",
                    entity_id=stadium_id,
                    season_id=None,
                    summary=f"Изменён стадион «{clean_name}»",
                    details={"changes": changes},
                )
        record = await self.get(stadium_id)
        assert record is not None
        return record

    async def delete(self, stadium_id: int, *, actor_id: int | None) -> None:
        async with self._db.transaction() as tx:
            existing = await tx.fetchone("SELECT * FROM stadiums WHERE id = ?", (stadium_id,))
            if existing is None:
                raise NotFoundError(f"Стадион #{stadium_id} не найден.")
            used = await tx.fetchone(
                "SELECT COUNT(*) AS total FROM clubs WHERE stadium_id = ?", (stadium_id,)
            )
            used_count = int(used["total"]) if used else 0
            if used_count > 0:
                raise InvalidStateError(
                    f"Стадион «{existing['name']}» используют клубов: {used_count}. "
                    "Сначала назначьте им другой стадион."
                )
            await tx.execute("DELETE FROM stadiums WHERE id = ?", (stadium_id,))
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="stadium_deleted",
                entity_type="stadium",
                entity_id=stadium_id,
                season_id=None,
                summary=f"Удалён стадион «{existing['name']}»",
                details={"name": existing["name"], "city": existing["city"]},
            )


def _emoji_from_row(row: aiosqlite.Row) -> EmojiRecord:
    keys = row.keys()
    return EmojiRecord(
        id=row["id"],
        custom_emoji_id=row["custom_emoji_id"],
        name=row["name"],
        role=row["role"],
        fallback_char=row["fallback_char"],
        created_by=row["created_by"],
        created_at=_parse_dt(row["created_at"]),
        updated_at=_parse_dt(row["updated_at"]),
        clubs_count=int(row["clubs_count"]) if "clubs_count" in keys else 0,
    )


_EMOJI_SELECT = """
SELECT e.id, e.custom_emoji_id, e.name, e.role, e.fallback_char, e.created_by,
       e.created_at, e.updated_at,
       (SELECT COUNT(*) FROM clubs c
         WHERE c.emoji_library_id = e.id OR c.premium_emoji_id = e.custom_emoji_id) AS clubs_count
FROM emoji_library e
"""


def _validate_custom_emoji_id(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        raise LeagueDataError("Не указан custom_emoji_id.")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or not value.isdigit() or int(value) <= 0:
        raise LeagueDataError("custom_emoji_id должен быть положительным целым числом.")
    return str(int(value))


class EmojiRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def count(self) -> int:
        row = await self._db.fetchone("SELECT COUNT(*) AS total FROM emoji_library")
        return int(row["total"]) if row else 0

    async def get(self, emoji_id: int) -> EmojiRecord | None:
        row = await self._db.fetchone(_EMOJI_SELECT + " WHERE e.id = ?", (emoji_id,))
        return _emoji_from_row(row) if row else None

    async def get_by_custom_id(self, custom_emoji_id: str) -> EmojiRecord | None:
        row = await self._db.fetchone(
            _EMOJI_SELECT + " WHERE e.custom_emoji_id = ?", (custom_emoji_id,)
        )
        return _emoji_from_row(row) if row else None

    async def list_page(
        self, page: int = 1, per_page: int = DEFAULT_PAGE_SIZE
    ) -> tuple[list[EmojiRecord], int]:
        page = _clamp_page(page)
        per_page = _clamp_per_page(per_page)
        total = await self.count()
        rows = await self._db.fetchall(
            _EMOJI_SELECT + " ORDER BY e.name COLLATE NOCASE, e.id LIMIT ? OFFSET ?",
            (per_page, (page - 1) * per_page),
        )
        return [_emoji_from_row(row) for row in rows], total

    async def list_all(self) -> list[EmojiRecord]:
        rows = await self._db.fetchall(_EMOJI_SELECT + " ORDER BY e.name COLLATE NOCASE, e.id")
        return [_emoji_from_row(row) for row in rows]

    async def rating_emojis(self) -> dict[int, EmojiRecord]:
        rows = await self._db.fetchall(
            "SELECT r.rating, e.*, 0 AS clubs_count"
            " FROM rating_emoji_settings r JOIN emoji_library e ON e.id = r.emoji_id ORDER BY r.rating"
        )
        return {row["rating"]: _emoji_from_row(row) for row in rows}

    async def save_rating_emojis(
        self, assignments: Sequence[RatingEmoji], *, expected: Mapping[int, str | None], actor_id: int,
    ) -> None:
        keys = {item.rating for item in assignments}
        ids = {_validate_custom_emoji_id(item.custom_emoji_id) for item in assignments}
        if not assignments or len(keys) != len(assignments) or keys != expected.keys():
            raise LeagueDataError("Некорректный список оценок. Подготовьте предпросмотр заново.")
        if len(ids) != len(assignments) or any(key not in RATING_KEYS for key in keys):
            raise LeagueDataError("Проверьте диапазон оценок и уникальность эмодзи.")
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            rows = await tx.fetchall(
                "SELECT r.rating, e.custom_emoji_id FROM rating_emoji_settings r"
                " JOIN emoji_library e ON e.id = r.emoji_id"
            )
            current = {row["rating"]: row["custom_emoji_id"] for row in rows}
            if any(current.get(key) != value for key, value in expected.items()):
                raise InvalidStateError("Привязки изменились после предпросмотра. Подготовьте импорт заново.")
            if conflict := next((key for key, value in current.items() if key not in keys and value in ids), None):
                raise DuplicateError(f"Эмодзи уже назначен оценке {rating_label(conflict)} вне этого импорта.")
            for key in keys:
                await tx.execute("DELETE FROM rating_emoji_settings WHERE rating = ?", (key,))
            for item in assignments:
                custom_id = _validate_custom_emoji_id(item.custom_emoji_id)
                existing = await tx.fetchone("SELECT id FROM emoji_library WHERE custom_emoji_id = ?", (custom_id,))
                if existing is None:
                    name = f"Оценка · {custom_id}"
                    await self._ensure_unique_name(tx, name, exclude_id=None)
                    emoji_id = await tx.execute(
                        "INSERT INTO emoji_library "
                        "(custom_emoji_id, name, role, fallback_char, created_by, created_at, updated_at)"
                        " VALUES (?, ?, '', ?, ?, ?, ?)",
                        (custom_id, name, item.fallback[:16], actor_id, now, now),
                    )
                else:
                    emoji_id = existing["id"]
                await tx.execute(
                    "INSERT INTO rating_emoji_settings (rating, emoji_id) VALUES (?, ?)", (item.rating, emoji_id),
                )
            await _audit_insert(
                tx, actor_id=actor_id, action="rating_emojis_assigned", entity_type="emoji",
                entity_id=None, season_id=None, summary="Обновлены эмодзи оценок",
                details={str(item.rating): item.custom_emoji_id for item in assignments},
            )

    async def reset_rating_emoji(self, rating: int, *, actor_id: int) -> None:
        if rating not in RATING_KEYS:
            raise LeagueDataError("Оценка должна быть от 3.0 до 10.0.")
        async with self._db.transaction() as tx:
            await tx.execute("DELETE FROM rating_emoji_settings WHERE rating = ?", (rating,))
            await _audit_insert(
                tx, actor_id=actor_id, action="rating_emoji_reset", entity_type="emoji",
                entity_id=None, season_id=None, summary="Удалена привязка эмодзи оценки", details={"rating": rating},
            )

    async def publication_emojis(self) -> dict[tuple[str, str], EmojiRecord]:
        rows = await self._db.fetchall(
            "SELECT p.slot, p.country_code, e.*, 0 AS clubs_count"
            " FROM publication_emoji_settings p JOIN emoji_library e ON e.id = p.emoji_id"
        )
        return {(row["slot"], row["country_code"]): _emoji_from_row(row) for row in rows}

    async def publication_countries(self) -> list[str]:
        rows = await self._db.fetchall(
            "SELECT country_code, country FROM clubs UNION SELECT country_code, '' FROM stadiums"
        )
        codes = {
            normalize_country_code(row["country_code"]) or country_code_for_name(row["country"])
            for row in rows
        }
        return sorted({code for code in codes if flag_for_country_code(code)} | {"RU", "UA", "KZ"})

    async def set_publication_emoji(
        self, slot: str, country_code: str = "", *, emoji_id: int | None, actor_id: int | None,
    ) -> None:
        code = _normalize_country_code_field(country_code)
        zone_slots = {f"zone_{color}" for color in STANDINGS_ZONE_EMOJI}
        if (slot not in {"league", "stadium", "mvp", "flag", "time"} | zone_slots) or (slot == "flag") != bool(code):
            raise LeagueDataError("Некорректная настройка оформления публикации.")
        if code and not flag_for_country_code(code):
            raise LeagueDataError("Укажите поддерживаемый код страны.")
        async with self._db.transaction() as tx:
            if emoji_id is None:
                await tx.execute(
                    "DELETE FROM publication_emoji_settings WHERE slot = ? AND country_code = ?", (slot, code),
                )
            else:
                if await tx.fetchone("SELECT id FROM emoji_library WHERE id = ?", (emoji_id,)) is None:
                    raise NotFoundError("Эмодзи не найден в библиотеке.")
                await tx.execute(
                    "INSERT INTO publication_emoji_settings (slot, country_code, emoji_id) VALUES (?, ?, ?)"
                    " ON CONFLICT (slot, country_code) DO UPDATE SET emoji_id = excluded.emoji_id",
                    (slot, code, emoji_id),
                )
            await _audit_insert(
                tx, actor_id=actor_id, action="publication_emoji_updated", entity_type="emoji",
                entity_id=emoji_id, season_id=None, summary="Обновлено оформление публикаций",
                details={"slot": slot, "country_code": code, "emoji_id": emoji_id},
            )

    @staticmethod
    def _validate_name_role(name: Any, role: Any) -> tuple[str, str]:
        clean_name = _require_text(name, title="Название эмодзи", max_length=MAX_EMOJI_NAME_LENGTH)
        clean_role = _require_text(
            role or "", title="Роль эмодзи", max_length=MAX_ROLE_LENGTH, required=False
        )
        return clean_name, clean_role

    @staticmethod
    async def _ensure_unique_name(
        tx: Transaction, name: str, *, exclude_id: int | None
    ) -> None:
        rows = await tx.fetchall("SELECT id, name FROM emoji_library")
        key = normalize_name(name)
        for row in rows:
            if exclude_id is not None and row["id"] == exclude_id:
                continue
            if normalize_name(row["name"]) == key:
                raise DuplicateError(f"Эмодзи с названием «{name}» уже существует.")

    async def create(
        self,
        *,
        custom_emoji_id: str,
        name: str,
        role: str = "",
        fallback_char: str = "",
        actor_id: int | None,
    ) -> EmojiRecord:
        clean_id = _validate_custom_emoji_id(custom_emoji_id)
        clean_name, clean_role = self._validate_name_role(name, role)
        clean_fallback = (fallback_char or "").strip()[:16]
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            duplicate_id = await tx.fetchone(
                "SELECT id, name FROM emoji_library WHERE custom_emoji_id = ?", (clean_id,)
            )
            if duplicate_id is not None:
                raise DuplicateError(
                    f"Premium-эмодзи с ID {clean_id} уже есть в библиотеке: «{duplicate_id['name']}»."
                )
            await self._ensure_unique_name(tx, clean_name, exclude_id=None)
            emoji_id = await tx.execute(
                """
                INSERT INTO emoji_library (
                    custom_emoji_id, name, role, fallback_char, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (clean_id, clean_name, clean_role, clean_fallback, actor_id or 0, now, now),
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="emoji_created",
                entity_type="emoji",
                entity_id=emoji_id,
                season_id=None,
                summary=f"В библиотеку добавлен Premium-эмодзи «{clean_name}» (ID {clean_id})",
                details={
                    "custom_emoji_id": clean_id,
                    "name": clean_name,
                    "role": clean_role,
                },
            )
        record = await self.get(emoji_id)
        assert record is not None
        return record

    async def update(
        self, emoji_id: int, *, name: str, role: str = "", actor_id: int | None
    ) -> EmojiRecord:
        clean_name, clean_role = self._validate_name_role(name, role)
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            existing = await tx.fetchone("SELECT * FROM emoji_library WHERE id = ?", (emoji_id,))
            if existing is None:
                raise NotFoundError(f"Эмодзи #{emoji_id} не найден.")
            await self._ensure_unique_name(tx, clean_name, exclude_id=emoji_id)
            await tx.execute(
                "UPDATE emoji_library SET name = ?, role = ?, updated_at = ? WHERE id = ?",
                (clean_name, clean_role, now, emoji_id),
            )
            changes: dict[str, Any] = {}
            if existing["name"] != clean_name:
                changes["name"] = {"old": existing["name"], "new": clean_name}
            if existing["role"] != clean_role:
                changes["role"] = {"old": existing["role"], "new": clean_role}
            if changes:
                await _audit_insert(
                    tx,
                    actor_id=actor_id,
                    action="emoji_updated",
                    entity_type="emoji",
                    entity_id=emoji_id,
                    season_id=None,
                    summary=f"Изменён Premium-эмодзи «{clean_name}»",
                    details={"changes": changes},
                )
        record = await self.get(emoji_id)
        assert record is not None
        return record

    async def delete(self, emoji_id: int, *, actor_id: int | None) -> int:
        """Удаляет запись из библиотеки. Эмблемы клубов (строки ID) сохраняются."""
        async with self._db.transaction() as tx:
            existing = await tx.fetchone("SELECT * FROM emoji_library WHERE id = ?", (emoji_id,))
            if existing is None:
                raise NotFoundError(f"Эмодзи #{emoji_id} не найден.")
            used = await tx.fetchone(
                "SELECT COUNT(*) AS total FROM clubs "
                "WHERE emoji_library_id = ? OR premium_emoji_id = ?",
                (emoji_id, existing["custom_emoji_id"]),
            )
            used_count = int(used["total"]) if used else 0
            await tx.execute("DELETE FROM emoji_library WHERE id = ?", (emoji_id,))
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="emoji_deleted",
                entity_type="emoji",
                entity_id=emoji_id,
                season_id=None,
                summary=(
                    f"Удалён из библиотеки Premium-эмодзи «{existing['name']}» "
                    f"(использовался в клубах: {used_count})"
                ),
                details={
                    "custom_emoji_id": existing["custom_emoji_id"],
                    "name": existing["name"],
                    "clubs_count": used_count,
                },
            )
            return used_count


def _club_from_row(row: aiosqlite.Row) -> ClubRecord:
    aliases_raw = _json_loads(row["aliases_json"], context=f"клуб #{row['id']}")
    if not isinstance(aliases_raw, list) or not all(isinstance(item, str) for item in aliases_raw):
        raise LeagueDataError(f"Повреждены альтернативные обозначения клуба #{row['id']}.")
    keys = row.keys()
    return ClubRecord(
        id=row["id"],
        full_name=row["full_name"],
        short_name=row["short_name"],
        aliases=tuple(aliases_raw),
        country=row["country"],
        emoji=row["emoji"],
        premium_emoji_id=row["premium_emoji_id"],
        emoji_library_id=row["emoji_library_id"],
        stadium_id=row["stadium_id"],
        stadium_name=row["stadium_name"] if "stadium_name" in keys else None,
        manager_telegram_id=row["manager_telegram_id"],
        is_archived=bool(row["is_archived"]),
        created_at=_parse_dt(row["created_at"]),
        updated_at=_parse_dt(row["updated_at"]),
        country_code=row["country_code"] if "country_code" in keys else "",
        emoji_name=row["emoji_name"] if "emoji_name" in keys else None,
    )


_CLUB_SELECT = """
SELECT c.*, s.name AS stadium_name, e.name AS emoji_name
FROM clubs c
LEFT JOIN stadiums s ON s.id = c.stadium_id
LEFT JOIN emoji_library e
    ON e.id = c.emoji_library_id
    OR (c.emoji_library_id IS NULL AND c.premium_emoji_id IS NOT NULL
        AND e.custom_emoji_id = c.premium_emoji_id)
"""


def _normalize_country_code_field(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise LeagueDataError("Код страны должен быть строкой.")
    code = normalize_country_code(value)
    if not code:
        return ""
    if len(code) > MAX_COUNTRY_CODE_LENGTH or not all(
        ch.isascii() and (ch.isalnum() or ch == "-") for ch in code
    ):
        raise LeagueDataError(
            "Код страны: укажите латинский код из букв/цифр и дефиса, например DE или GB-ENG."
        )
    return code


def _club_country_key(club: ClubRecord) -> str:
    if club.country_code:
        return normalize_country_code(club.country_code)
    return country_code_for_name(club.country) or normalize_name(club.country)


def _country_groups(clubs: list[ClubRecord]) -> list[tuple[str, str, int]]:
    """Группирует клубы по стране: (ключ фильтра, подпись с флагом, количество)."""
    groups: dict[str, tuple[str, int]] = {}
    for club in clubs:
        key = _club_country_key(club)
        if key in groups:
            label, count = groups[key]
            groups[key] = (label, count + 1)
            continue
        code = club.country_code or country_code_for_name(club.country)
        name = club.country or country_name_for_code(code)
        flag = flag_for_country_code(code)
        label = " ".join(part for part in (flag, name) if part).strip()
        if not label:
            key = "__none__"
            label = "🌐 Без страны"
        groups[key] = (label, 1)
    return sorted(
        ((key, label, count) for key, (label, count) in groups.items()),
        key=lambda item: (normalize_name(item[1]), item[0]),
    )


def group_clubs_by_country(clubs: list[ClubRecord]) -> list[tuple[str, str, int]]:
    """Публичная группировка клубов по странам для экранов выбора."""
    return _country_groups(clubs)


def _club_matches_country(club: ClubRecord, country: str) -> bool:
    value = (country or "").strip()
    if not value:
        return True
    key = _club_country_key(club)
    if value == "__none__":
        return not key
    if key and key == normalize_name(value):
        return True
    code = normalize_country_code(value)
    if code and key and key == code:
        return True
    if code and key and key == (country_code_for_name(value) or ""):
        return True
    return bool(key and normalize_name(club.country) == normalize_name(value) == key)


def _club_matches_query(club: ClubRecord, query: str) -> bool:
    q = normalize_name(query)
    if not q:
        return True
    names = [club.full_name, club.short_name, *club.aliases]
    return any(q in normalize_name(name) for name in names)


def _club_sort_key(club: ClubRecord) -> tuple[str, str, int]:
    return (normalize_name(club.full_name), club.full_name.casefold(), club.id)


@dataclass(frozen=True, slots=True)
class _ClubFields:
    full_name: str
    short_name: str
    aliases: tuple[str, ...]
    country: str
    country_code: str
    emoji: str
    premium_emoji_id: str | None
    emoji_library_id: int | None
    stadium_id: int | None
    manager_telegram_id: int | None


class ClubRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def count(self) -> int:
        row = await self._db.fetchone("SELECT COUNT(*) AS total FROM clubs")
        return int(row["total"]) if row else 0

    async def get(self, club_id: int) -> ClubRecord | None:
        row = await self._db.fetchone(_CLUB_SELECT + " WHERE c.id = ?", (club_id,))
        return _club_from_row(row) if row else None

    async def list_page(
        self, page: int = 1, per_page: int = DEFAULT_PAGE_SIZE
    ) -> tuple[list[ClubRecord], int]:
        page = _clamp_page(page)
        per_page = _clamp_per_page(per_page)
        clubs = await self.list_all()
        total = len(clubs)
        start = (page - 1) * per_page
        return clubs[start : start + per_page], total

    async def list_all(self) -> list[ClubRecord]:
        rows = await self._db.fetchall(_CLUB_SELECT)
        clubs = [_club_from_row(row) for row in rows]
        clubs.sort(key=_club_sort_key)
        return clubs

    async def search_all(
        self,
        *,
        query: str = "",
        country: str = "",
        without_emoji: bool = False,
    ) -> list[ClubRecord]:
        """Поиск по названию/сокращениям/OCR-алиасам с фильтрами и алфавитной сортировкой."""
        clubs = await self.list_all()
        return [
            club
            for club in clubs
            if _club_matches_query(club, query)
            and _club_matches_country(club, country)
            and (not without_emoji or not club.premium_emoji_id)
        ]

    async def search_page(
        self,
        *,
        query: str = "",
        country: str = "",
        without_emoji: bool = False,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[list[ClubRecord], int]:
        page = _clamp_page(page)
        per_page = _clamp_per_page(per_page)
        clubs = await self.search_all(
            query=query, country=country, without_emoji=without_emoji
        )
        total = len(clubs)
        start = (page - 1) * per_page
        return clubs[start : start + per_page], total

    async def countries(self) -> list[tuple[str, str, int]]:
        return _country_groups(await self.list_all())

    async def without_premium_emoji_count(self) -> int:
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS total FROM clubs WHERE premium_emoji_id IS NULL OR premium_emoji_id = ''"
        )
        return int(row["total"]) if row else 0

    @staticmethod
    def _prepare_fields(
        *,
        full_name: str,
        short_name: str,
        aliases: list[str] | tuple[str, ...] | None,
        country: str = "",
        country_code: str = "",
        emoji: str = "",
        premium_emoji_id: str | None = None,
        emoji_library_id: int | None = None,
        stadium_id: int | None = None,
        manager_telegram_id: int | None = None,
    ) -> _ClubFields:
        clean_full = " ".join(_require_text(
            full_name, title="Полное название клуба", max_length=MAX_FULL_NAME_LENGTH
        ).split())
        clean_short = " ".join(_require_text(
            short_name, title="Краткое название клуба", max_length=MAX_SHORT_NAME_LENGTH
        ).split())
        clean_aliases = normalize_aliases(aliases)
        clean_country = _require_text(
            country or "", title="Страна", max_length=MAX_COUNTRY_LENGTH, required=False
        )
        clean_code = _normalize_country_code_field(country_code)
        if not clean_code and clean_country:
            clean_code = country_code_for_name(clean_country)
        if not clean_country and clean_code:
            clean_country = country_name_for_code(clean_code)
        clean_emoji = (emoji or "").strip()
        if len(clean_emoji) > MAX_EMOJI_TEXT_LENGTH:
            raise LeagueDataError(f"Обычный эмодзи слишком длинный (максимум {MAX_EMOJI_TEXT_LENGTH}).")

        clean_premium: str | None = None
        if premium_emoji_id not in (None, ""):
            clean_premium = _validate_custom_emoji_id(premium_emoji_id)

        library_id = _require_optional_positive_int(emoji_library_id, title="ID эмодзи из библиотеки")
        stadium = _require_optional_positive_int(stadium_id, title="ID стадиона")
        manager = _require_optional_positive_int(manager_telegram_id, title="Telegram ID менеджера")
        return _ClubFields(
            full_name=clean_full,
            short_name=clean_short,
            aliases=clean_aliases,
            country=clean_country,
            country_code=clean_code,
            emoji=clean_emoji,
            premium_emoji_id=clean_premium,
            emoji_library_id=library_id,
            stadium_id=stadium,
            manager_telegram_id=manager,
        )

    async def _resolve_references(
        self, tx: Transaction, fields: _ClubFields
    ) -> _ClubFields:
        if fields.emoji_library_id is not None:
            library = await tx.fetchone(
                "SELECT id, custom_emoji_id FROM emoji_library WHERE id = ?",
                (fields.emoji_library_id,),
            )
            if library is None:
                raise NotFoundError(f"Premium-эмодзи #{fields.emoji_library_id} не найден в библиотеке.")
            fields = replace(fields, premium_emoji_id=library["custom_emoji_id"])
        elif fields.premium_emoji_id:
            library = await tx.fetchone(
                "SELECT id FROM emoji_library WHERE custom_emoji_id = ?",
                (fields.premium_emoji_id,),
            )
            if library is not None:
                fields = replace(fields, emoji_library_id=library["id"])
        if fields.stadium_id is not None:
            stadium = await tx.fetchone("SELECT id FROM stadiums WHERE id = ?", (fields.stadium_id,))
            if stadium is None:
                raise NotFoundError(f"Стадион #{fields.stadium_id} не найден.")
        return fields

    async def _ensure_unique_names(
        self, tx: Transaction, fields: _ClubFields, *, exclude_id: int | None
    ) -> None:
        full_key = normalize_name(fields.full_name)
        short_key = normalize_name(fields.short_name)
        if full_key == short_key:
            raise DuplicateError("Полное и краткое названия клуба не должны совпадать.")
        alias_keys: set[str] = set()
        for alias in fields.aliases:
            key = normalize_name(alias)
            if key in (full_key, short_key):
                raise DuplicateError(
                    f"Альтернативное обозначение «{alias}» совпадает с названием этого же клуба."
                )
            if key in alias_keys:
                raise DuplicateError(f"Альтернативное обозначение «{alias}» указано дважды.")
            alias_keys.add(key)

        rows = await tx.fetchall("SELECT id, full_name, short_name, aliases_json FROM clubs")
        for row in rows:
            if exclude_id is not None and row["id"] == exclude_id:
                continue
            existing_full = row["full_name"]
            existing_aliases = _json_loads(
                row["aliases_json"], context=f"клуб #{row['id']}"
            )
            candidates: list[tuple[str, str]] = [
                (normalize_name(row["full_name"]), "полное название"),
                (normalize_name(row["short_name"]), "краткое название"),
            ]
            if isinstance(existing_aliases, list):
                for alias in existing_aliases:
                    if isinstance(alias, str):
                        candidates.append((normalize_name(alias), "альтернативное обозначение"))
            existing_map = {key: kind for key, kind in candidates if key}
            for value, kind in [(fields.full_name, "полное название"),
                                (fields.short_name, "краткое название")] + [
                (alias, "альтернативное обозначение") for alias in fields.aliases
            ]:
                key = normalize_name(value)
                if key in existing_map:
                    raise DuplicateError(
                        f"Название «{value}» ({kind}) уже используется клубом "
                        f"«{existing_full}» ({existing_map[key]})."
                    )

    async def create(
        self,
        *,
        full_name: str,
        short_name: str,
        aliases: list[str] | tuple[str, ...] | None = None,
        country: str = "",
        country_code: str = "",
        emoji: str = "",
        premium_emoji_id: str | None = None,
        emoji_library_id: int | None = None,
        stadium_id: int | None = None,
        manager_telegram_id: int | None = None,
        actor_id: int | None,
    ) -> ClubRecord:
        fields = self._prepare_fields(
            full_name=full_name,
            short_name=short_name,
            aliases=aliases,
            country=country,
            country_code=country_code,
            emoji=emoji,
            premium_emoji_id=premium_emoji_id,
            emoji_library_id=emoji_library_id,
            stadium_id=stadium_id,
            manager_telegram_id=manager_telegram_id,
        )
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            fields = await self._resolve_references(tx, fields)
            await self._ensure_unique_names(tx, fields, exclude_id=None)
            club_id = await tx.execute(
                """
                INSERT INTO clubs (
                    full_name, short_name, aliases_json, country, country_code, emoji,
                    premium_emoji_id, emoji_library_id, stadium_id, manager_telegram_id,
                    is_archived, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    fields.full_name,
                    fields.short_name,
                    json.dumps(list(fields.aliases), ensure_ascii=False),
                    fields.country,
                    fields.country_code,
                    fields.emoji,
                    fields.premium_emoji_id,
                    fields.emoji_library_id,
                    fields.stadium_id,
                    fields.manager_telegram_id,
                    now,
                    now,
                ),
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="club_created",
                entity_type="club",
                entity_id=club_id,
                season_id=None,
                summary=f"Добавлен клуб «{fields.full_name}» ({fields.short_name})",
                details={
                    "full_name": fields.full_name,
                    "short_name": fields.short_name,
                    "aliases": list(fields.aliases),
                    "country": fields.country,
                    "country_code": fields.country_code,
                },
            )
        record = await self.get(club_id)
        assert record is not None
        return record

    async def update(
        self,
        club_id: int,
        *,
        full_name: str,
        short_name: str,
        aliases: list[str] | tuple[str, ...] | None = None,
        country: str = "",
        country_code: str = "",
        emoji: str = "",
        premium_emoji_id: str | None = None,
        emoji_library_id: int | None = None,
        stadium_id: int | None = None,
        manager_telegram_id: int | None = None,
        actor_id: int | None,
    ) -> ClubRecord:
        fields = self._prepare_fields(
            full_name=full_name,
            short_name=short_name,
            aliases=aliases,
            country=country,
            country_code=country_code,
            emoji=emoji,
            premium_emoji_id=premium_emoji_id,
            emoji_library_id=emoji_library_id,
            stadium_id=stadium_id,
            manager_telegram_id=manager_telegram_id,
        )
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            existing = await tx.fetchone("SELECT * FROM clubs WHERE id = ?", (club_id,))
            if existing is None:
                raise NotFoundError(f"Клуб #{club_id} не найден.")
            fields = await self._resolve_references(tx, fields)
            await self._ensure_unique_names(tx, fields, exclude_id=club_id)
            await tx.execute(
                """
                UPDATE clubs SET
                    full_name = ?, short_name = ?, aliases_json = ?, country = ?,
                    country_code = ?, emoji = ?, premium_emoji_id = ?, emoji_library_id = ?,
                    stadium_id = ?, manager_telegram_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    fields.full_name,
                    fields.short_name,
                    json.dumps(list(fields.aliases), ensure_ascii=False),
                    fields.country,
                    fields.country_code,
                    fields.emoji,
                    fields.premium_emoji_id,
                    fields.emoji_library_id,
                    fields.stadium_id,
                    fields.manager_telegram_id,
                    now,
                    club_id,
                ),
            )
            old_aliases = _json_loads(existing["aliases_json"], context=f"клуб #{club_id}")
            stadium_name = ""
            if fields.stadium_id is not None:
                stadium_row = await tx.fetchone(
                    "SELECT name FROM stadiums WHERE id = ?", (fields.stadium_id,)
                )
                stadium_name = stadium_row["name"] if stadium_row else ""
            updated_matches = await sync_future_matches_for_club(
                tx,
                club_id,
                short_name=fields.full_name,
                premium_emoji_id=fields.premium_emoji_id,
                stadium_id=fields.stadium_id,
                stadium_name=stadium_name,
                update_labels=True,
                update_emoji=True,
                update_stadium=True,
            )
            changes: dict[str, Any] = {}
            comparisons = {
                "full_name": (existing["full_name"], fields.full_name),
                "short_name": (existing["short_name"], fields.short_name),
                "aliases": (list(old_aliases) if isinstance(old_aliases, list) else [],
                            list(fields.aliases)),
                "country": (existing["country"], fields.country),
                "country_code": (existing["country_code"], fields.country_code),
                "emoji": (existing["emoji"], fields.emoji),
                "premium_emoji_id": (existing["premium_emoji_id"], fields.premium_emoji_id),
                "emoji_library_id": (existing["emoji_library_id"], fields.emoji_library_id),
                "stadium_id": (existing["stadium_id"], fields.stadium_id),
                "manager_telegram_id": (
                    existing["manager_telegram_id"], fields.manager_telegram_id
                ),
            }
            for key, (old_value, new_value) in comparisons.items():
                if old_value != new_value:
                    changes[key] = {"old": old_value, "new": new_value}
            if changes:
                await _audit_insert(
                    tx,
                    actor_id=actor_id,
                    action="club_updated",
                    entity_type="club",
                    entity_id=club_id,
                    season_id=None,
                    summary=f"Изменены данные клуба «{fields.full_name}»",
                    details={
                        "changes": changes,
                        "schedule_matches_updated": updated_matches,
                    },
                )
        record = await self.get(club_id)
        assert record is not None
        return record

    async def rename(
        self,
        club_id: int,
        *,
        full_name: str,
        short_name: str,
        aliases: list[str] | tuple[str, ...] | None = None,
        actor_id: int | None,
    ) -> ClubRecord:
        """Переименование клуба: меняет названия у того же клуба (ID не меняется)."""
        fields = self._prepare_fields(
            full_name=full_name,
            short_name=short_name,
            aliases=aliases,
            country="",
            emoji="",
            premium_emoji_id=None,
            emoji_library_id=None,
            stadium_id=None,
            manager_telegram_id=None,
        )
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            existing = await tx.fetchone("SELECT * FROM clubs WHERE id = ?", (club_id,))
            if existing is None:
                raise NotFoundError(f"Клуб #{club_id} не найден.")
            await self._ensure_unique_names(tx, fields, exclude_id=club_id)
            current_aliases_raw = _json_loads(existing["aliases_json"], context=f"клуб #{club_id}")
            current_aliases = tuple(current_aliases_raw) if isinstance(current_aliases_raw, list) else ()
            if (
                existing["full_name"] == fields.full_name
                and existing["short_name"] == fields.short_name
                and current_aliases == fields.aliases
            ):
                raise InvalidStateError("Названия клуба не изменились.")
            await tx.execute(
                "UPDATE clubs SET full_name = ?, short_name = ?, aliases_json = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    fields.full_name,
                    fields.short_name,
                    json.dumps(list(fields.aliases), ensure_ascii=False),
                    now,
                    club_id,
                ),
            )
            updated_matches = await sync_future_matches_for_club(
                tx,
                club_id,
                short_name=fields.full_name,
                premium_emoji_id=existing["premium_emoji_id"],
                stadium_id=existing["stadium_id"],
                stadium_name="",
                update_labels=True,
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="club_renamed",
                entity_type="club",
                entity_id=club_id,
                season_id=None,
                summary=(
                    f"Клуб переименован: «{existing['full_name']}» ({existing['short_name']}) → "
                    f"«{fields.full_name}» ({fields.short_name})"
                ),
                details={
                    "old": {
                        "full_name": existing["full_name"],
                        "short_name": existing["short_name"],
                        "aliases": list(current_aliases),
                    },
                    "new": {
                        "full_name": fields.full_name,
                        "short_name": fields.short_name,
                        "aliases": list(fields.aliases),
                    },
                    "schedule_matches_updated": updated_matches,
                },
            )
        record = await self.get(club_id)
        assert record is not None
        return record

    async def assign_premium_emoji(
        self, club_id: int, custom_emoji_id: str, *, actor_id: int | None
    ) -> ClubRecord:
        """Назначает Premium-эмблему клубу; при наличии в библиотеке связывает запись."""
        clean_id = _validate_custom_emoji_id(custom_emoji_id)
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            existing = await tx.fetchone("SELECT * FROM clubs WHERE id = ?", (club_id,))
            if existing is None:
                raise NotFoundError(f"Клуб #{club_id} не найден.")
            library = await tx.fetchone(
                "SELECT id, name FROM emoji_library WHERE custom_emoji_id = ?", (clean_id,)
            )
            library_id = int(library["id"]) if library is not None else None
            if existing["premium_emoji_id"] == clean_id and existing["emoji_library_id"] == library_id:
                raise InvalidStateError("Эта Premium-эмблема уже назначена клубу.")
            await tx.execute(
                "UPDATE clubs SET premium_emoji_id = ?, emoji_library_id = ?, updated_at = ? "
                "WHERE id = ?",
                (clean_id, library_id, now, club_id),
            )
            updated_matches = await sync_future_matches_for_club(
                tx,
                club_id,
                short_name=existing["short_name"],
                premium_emoji_id=clean_id,
                stadium_id=existing["stadium_id"],
                stadium_name="",
                update_labels=False,
                update_emoji=True,
            )
            source = (
                f"из библиотеки «{library['name']}»"
                if library is not None
                else "вне библиотеки (будет связано при добавлении в библиотеку)"
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="club_emoji_assigned",
                entity_type="club",
                entity_id=club_id,
                season_id=None,
                summary=(
                    f"Клубу «{existing['full_name']}» назначена Premium-эмблема "
                    f"(ID {clean_id}, {source})"
                ),
                details={
                    "old_premium_emoji_id": existing["premium_emoji_id"],
                    "premium_emoji_id": clean_id,
                    "emoji_library_id": library_id,
                    "emoji_name": library["name"] if library is not None else None,
                    "schedule_matches_updated": updated_matches,
                },
            )
        record = await self.get(club_id)
        assert record is not None
        return record

    async def clear_premium_emoji(
        self, club_id: int, *, actor_id: int | None
    ) -> ClubRecord:
        """Снимает Premium-эмблему клуба; до назначения используется флаг страны."""
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            existing = await tx.fetchone("SELECT * FROM clubs WHERE id = ?", (club_id,))
            if existing is None:
                raise NotFoundError(f"Клуб #{club_id} не найден.")
            if existing["premium_emoji_id"] is None and existing["emoji_library_id"] is None:
                raise InvalidStateError("У клуба нет Premium-эмблемы.")
            await tx.execute(
                "UPDATE clubs SET premium_emoji_id = NULL, emoji_library_id = NULL, "
                "updated_at = ? WHERE id = ?",
                (now, club_id),
            )
            updated_matches = await sync_future_matches_for_club(
                tx,
                club_id,
                short_name=existing["short_name"],
                premium_emoji_id=None,
                stadium_id=existing["stadium_id"],
                stadium_name="",
                update_labels=False,
                update_emoji=True,
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="club_emoji_removed",
                entity_type="club",
                entity_id=club_id,
                season_id=None,
                summary=f"У клуба «{existing['full_name']}» снята Premium-эмблема",
                details={
                    "old_premium_emoji_id": existing["premium_emoji_id"],
                    "old_emoji_library_id": existing["emoji_library_id"],
                    "schedule_matches_updated": updated_matches,
                },
            )
        record = await self.get(club_id)
        assert record is not None
        return record


def _settings_to_db(settings: SeasonSettings, now: str) -> tuple[Any, ...]:
    return (
        settings.clubs_count,
        settings.regular_rounds,
        settings.points_win,
        settings.points_draw,
        settings.points_loss,
        settings.playoff_teams,
        json.dumps([stage.to_dict() for stage in settings.playoff_stages], ensure_ascii=False),
        json.dumps(list(settings.game_weekdays)),
        settings.game_day_start.strftime("%H:%M"),
        settings.match_interval_minutes,
        settings.max_matches_per_day,
        settings.lineup_deadline_minutes,
        settings.round_awards_time.strftime("%H:%M"),
        settings.standings_time.strftime("%H:%M"),
        json.dumps([item.isoformat() for item in settings.off_dates]),
        json.dumps([item.isoformat() for item in settings.reserve_dates]),
        settings.timezone,
        now,
    )


def _settings_from_row(row: aiosqlite.Row, *, season_id: int) -> SeasonSettings:
    try:
        stages = _json_loads(row["playoff_stages_json"], context=f"стадии сезона #{season_id}")
        weekdays = _json_loads(row["game_weekdays_json"], context=f"дни недели сезона #{season_id}")
        off_dates = _json_loads(row["off_dates_json"], context=f"выходные сезона #{season_id}")
        reserve_dates = _json_loads(
            row["reserve_dates_json"], context=f"резервные даты сезона #{season_id}"
        )
    except LeagueDataError as exc:
        raise SeasonDataError(f"Настройки сезона #{season_id} повреждены: {exc}") from exc
    if not isinstance(stages, list) or not isinstance(weekdays, list):
        raise SeasonDataError(f"Настройки сезона #{season_id} повреждены: неверный формат JSON.")
    data = {
        "clubs_count": row["clubs_count"],
        "regular_rounds": row["regular_rounds"],
        "points_win": row["points_win"],
        "points_draw": row["points_draw"],
        "points_loss": row["points_loss"],
        "playoff_teams": row["playoff_teams"],
        "playoff_stages": stages,
        "game_weekdays": weekdays,
        "game_day_start": row["game_day_start"],
        "match_interval_minutes": row["match_interval_minutes"],
        "max_matches_per_day": row["max_matches_per_day"],
        "lineup_deadline_minutes": row["lineup_deadline_minutes"],
        "round_awards_time": row["round_awards_time"],
        "standings_time": row["standings_time"],
        "off_dates": off_dates,
        "reserve_dates": reserve_dates,
        "timezone": row["timezone"],
    }
    try:
        return SeasonSettings.from_dict(data)
    except SeasonSettingsError as exc:
        raise SeasonDataError(f"Настройки сезона #{season_id} повреждены: {exc}") from exc


_SEASON_SELECT = """
SELECT s.*,
       ss.clubs_count, ss.regular_rounds, ss.points_win, ss.points_draw, ss.points_loss,
       ss.playoff_teams, ss.playoff_stages_json, ss.game_weekdays_json, ss.game_day_start,
       ss.match_interval_minutes, ss.max_matches_per_day, ss.lineup_deadline_minutes,
       ss.round_awards_time, ss.standings_time, ss.off_dates_json, ss.reserve_dates_json,
       ss.timezone,
       (SELECT COUNT(*) FROM season_participants p WHERE p.season_id = s.id) AS participants_count,
       (SELECT COUNT(*) FROM season_participants p WHERE p.season_id = s.id
           AND p.status = 'active') AS active_participants_count
FROM seasons s
JOIN season_settings ss ON ss.season_id = s.id
"""


def _season_from_row(row: aiosqlite.Row) -> SeasonRecord:
    settings = _settings_from_row(row, season_id=row["id"])
    try:
        start_date = date.fromisoformat(row["start_date"])
    except ValueError as exc:
        raise SeasonDataError(f"Сезон #{row['id']}: повреждена дата начала.") from exc
    return SeasonRecord(
        id=row["id"],
        name=row["name"],
        number=row["number"],
        status=row["status"],
        start_date=start_date,
        copied_from_season_id=row["copied_from_season_id"],
        created_by=row["created_by"],
        created_at=_parse_dt(row["created_at"]),
        updated_at=_parse_dt(row["updated_at"]),
        settings=settings,
        participants_count=int(row["participants_count"]),
        active_participants_count=int(row["active_participants_count"]),
        is_public=bool(dict(row).get("is_public", True)),
    )


_SETTINGS_COLUMNS = (
    "clubs_count, regular_rounds, points_win, points_draw, points_loss, playoff_teams, "
    "playoff_stages_json, game_weekdays_json, game_day_start, match_interval_minutes, "
    "max_matches_per_day, lineup_deadline_minutes, round_awards_time, standings_time, "
    "off_dates_json, reserve_dates_json, timezone, updated_at"
)


def _settings_changes(old: SeasonRecord, new_name: str, new_number: int, new_start: date,
                      new_settings: SeasonSettings) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    if old.name != new_name:
        changes["name"] = {"old": old.name, "new": new_name}
    if old.number != new_number:
        changes["number"] = {"old": old.number, "new": new_number}
    if old.start_date != new_start:
        changes["start_date"] = {
            "old": old.start_date.isoformat(),
            "new": new_start.isoformat(),
        }
    old_dict = old.settings.to_dict()
    new_dict = new_settings.to_dict()
    for key, new_value in new_dict.items():
        old_value = old_dict.get(key)
        if old_value != new_value:
            changes[key] = {"old": old_value, "new": new_value}
    return changes


@dataclass(frozen=True, slots=True)
class SeasonDeletion:
    id: int
    name: str
    status: str
    matches: int
    results: int
    ratings: int
    awards: int
    jobs: int
    awaiting_switch: int


class SeasonRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    async def _ensure_unique_name(
        tx: Transaction, name: str, *, exclude_id: int | None
    ) -> None:
        rows = await tx.fetchall("SELECT id, name FROM seasons")
        key = normalize_name(name)
        for row in rows:
            if exclude_id is not None and row["id"] == exclude_id:
                continue
            if normalize_name(row["name"]) == key:
                raise DuplicateError(f"Сезон с названием «{name}» уже существует.")

    async def count(self) -> int:
        row = await self._db.fetchone("SELECT COUNT(*) AS total FROM seasons")
        return int(row["total"]) if row else 0

    async def max_number(self) -> int:
        row = await self._db.fetchone("SELECT COALESCE(MAX(number), 0) AS value FROM seasons")
        return int(row["value"]) if row else 0

    async def get(self, season_id: int) -> SeasonRecord | None:
        row = await self._db.fetchone(_SEASON_SELECT + " WHERE s.id = ?", (season_id,))
        return _season_from_row(row) if row else None

    async def active(self) -> SeasonRecord | None:
        row = await self._db.fetchone(
            _SEASON_SELECT + " WHERE s.status = 'active' ORDER BY s.number DESC, s.id DESC LIMIT 1"
        )
        return _season_from_row(row) if row else None

    async def latest(self) -> SeasonRecord | None:
        row = await self._db.fetchone(_SEASON_SELECT + " ORDER BY s.number DESC, s.id DESC LIMIT 1")
        return _season_from_row(row) if row else None

    async def list_page(
        self, page: int = 1, per_page: int = DEFAULT_PAGE_SIZE
    ) -> tuple[list[SeasonRecord], int]:
        page = _clamp_page(page)
        per_page = _clamp_per_page(per_page)
        total = await self.count()
        rows = await self._db.fetchall(
            _SEASON_SELECT + " ORDER BY s.number DESC, s.id DESC LIMIT ? OFFSET ?",
            (per_page, (page - 1) * per_page),
        )
        records: list[SeasonRecord] = []
        for row in rows:
            try:
                records.append(_season_from_row(row))
            except SeasonDataError as exc:
                logger.warning("Сезон #%s пропущен в списке: %s", row["id"], exc)
        return records, total

    async def create(
        self,
        *,
        name: str,
        number: int,
        start_date: date,
        settings: SeasonSettings,
        created_by: int,
        copied_from_season_id: int | None = None,
    ) -> SeasonRecord:
        if not isinstance(settings, SeasonSettings):
            raise LeagueDataError("settings должен быть SeasonSettings.")
        if not isinstance(start_date, date):
            raise LeagueDataError("Некорректная дата начала сезона.")
        clean_name = " ".join(_require_text(
            name, title="Название сезона", max_length=80
        ).split())
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            raise LeagueDataError("Номер сезона должен быть положительным целым числом.")
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            duplicate_number = await tx.fetchone(
                "SELECT id, name FROM seasons WHERE number = ?", (number,)
            )
            if duplicate_number is not None:
                raise DuplicateError(
                    f"Сезон с номером {number} уже существует («{duplicate_number['name']}»)."
                )
            await self._ensure_unique_name(tx, clean_name, exclude_id=None)
            if copied_from_season_id is not None:
                source = await tx.fetchone(
                    "SELECT id FROM seasons WHERE id = ?", (copied_from_season_id,)
                )
                if source is None:
                    raise NotFoundError(f"Сезон-источник #{copied_from_season_id} не найден.")
            season_id = await tx.execute(
                """
                INSERT INTO seasons (
                    name, number, status, start_date, copied_from_season_id,
                    created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_name,
                    number,
                    SEASON_STATUS_DRAFT,
                    start_date.isoformat(),
                    copied_from_season_id,
                    created_by,
                    now,
                    now,
                ),
            )
            await tx.execute(
                f"INSERT INTO season_settings (season_id, {_SETTINGS_COLUMNS}) "
                f"VALUES (?, {', '.join('?' for _ in range(18))})",
                (season_id, *_settings_to_db(settings, now)),
            )
            await _audit_insert(
                tx,
                actor_id=created_by,
                action="season_created",
                entity_type="season",
                entity_id=season_id,
                season_id=season_id,
                summary=f"Создан сезон №{number} «{clean_name}» (черновик)",
                details={
                    "number": number,
                    "name": clean_name,
                    "start_date": start_date.isoformat(),
                    "copied_from_season_id": copied_from_season_id,
                    "settings": settings.to_dict(),
                },
            )
        record = await self.get(season_id)
        assert record is not None
        return record

    async def update(
        self,
        season_id: int,
        *,
        name: str,
        number: int,
        start_date: date,
        settings: SeasonSettings,
        actor_id: int,
    ) -> SeasonRecord:
        if not isinstance(settings, SeasonSettings):
            raise LeagueDataError("settings должен быть SeasonSettings.")
        if not isinstance(start_date, date):
            raise LeagueDataError("Некорректная дата начала сезона.")
        clean_name = " ".join(_require_text(
            name, title="Название сезона", max_length=80
        ).split())
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            raise LeagueDataError("Номер сезона должен быть положительным целым числом.")
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            existing_row = await tx.fetchone(
                _SEASON_SELECT + " WHERE s.id = ?", (season_id,)
            )
            if existing_row is None:
                raise NotFoundError(f"Сезон #{season_id} не найден.")
            existing = _season_from_row(existing_row)
            if existing.status != SEASON_STATUS_DRAFT:
                raise InvalidStateError(
                    "Изменять настройки можно только у сезона в статусе «черновик»."
                )
            if start_date != existing.start_date and await tx.fetchone(
                "SELECT 1 FROM schedule_versions WHERE season_id=? AND status='current'", (season_id,),
            ):
                raise InvalidStateError("Измените дату начала через карточку сезона с предпросмотром сдвига.")
            duplicate_number = await tx.fetchone(
                "SELECT id FROM seasons WHERE number = ? AND id != ?", (number, season_id)
            )
            if duplicate_number is not None:
                raise DuplicateError(f"Сезон с номером {number} уже существует.")
            await self._ensure_unique_name(tx, clean_name, exclude_id=season_id)
            await tx.execute(
                "UPDATE seasons SET name = ?, number = ?, start_date = ?, updated_at = ? WHERE id = ?",
                (clean_name, number, start_date.isoformat(), now, season_id),
            )
            await tx.execute(
                "UPDATE season_settings SET "
                + ", ".join(f"{column.strip()} = ?" for column in _SETTINGS_COLUMNS.split(","))
                + " WHERE season_id = ?",
                (*_settings_to_db(settings, now), season_id),
            )
            changes = _settings_changes(existing, clean_name, number, start_date, settings)
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="season_updated",
                entity_type="season",
                entity_id=season_id,
                season_id=season_id,
                summary=(
                    f"Изменены настройки сезона №{number} «{clean_name}»: "
                    + (", ".join(changes) if changes else "без изменений")
                ),
                details={"changes": changes},
            )
        record = await self.get(season_id)
        assert record is not None
        return record

    async def _change_status(
        self,
        season_id: int,
        *,
        from_status: str | tuple[str, ...],
        to_status: str,
        action: str,
        summary_verb: str,
        actor_id: int,
        require_full_roster: bool = False,
    ) -> SeasonRecord:
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            row = await tx.fetchone(_SEASON_SELECT + " WHERE s.id = ?", (season_id,))
            if row is None:
                raise NotFoundError(f"Сезон #{season_id} не найден.")
            season = _season_from_row(row)
            allowed = (from_status,) if isinstance(from_status, str) else from_status
            if season.status not in allowed:
                raise InvalidStateError(
                    f"Недопустимое действие для статуса «"
                    f"{SEASON_STATUS_LABELS.get(season.status, season.status)}»."
                )
            if to_status not in SEASON_STATUSES:
                raise LeagueDataError("Недопустимый статус сезона.")
            if require_full_roster:
                active = await tx.fetchone(
                    "SELECT COUNT(*) AS total FROM season_participants "
                    "WHERE season_id = ? AND status = 'active'",
                    (season_id,),
                )
                active_count = int(active["total"]) if active else 0
                required = season.settings.clubs_count
                if active_count != required:
                    raise InvalidStateError(
                        f"Нельзя активировать сезон: активных участников {active_count}, "
                        f"а по настройкам требуется {required}."
                    )
            await tx.execute(
                "UPDATE seasons SET status = ?, updated_at = ?, is_public = ? WHERE id = ?",
                (to_status, now, int(season.is_public and not (
                    to_status == SEASON_STATUS_ARCHIVED and season.status == SEASON_STATUS_DRAFT
                )), season_id),
            )
            if to_status == SEASON_STATUS_FINISHED:
                await tx.execute(
                    "UPDATE seasons SET awaiting_switch=NOT EXISTS(SELECT 1 FROM seasons WHERE status='active') WHERE id=?",
                    (season_id,),
                )
            elif to_status == SEASON_STATUS_ACTIVE:
                await tx.execute("UPDATE seasons SET awaiting_switch=0 WHERE awaiting_switch=1")
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action=action,
                entity_type="season",
                entity_id=season_id,
                season_id=season_id,
                summary=(
                    f"Сезон №{season.number} «{season.name}»: "
                    f"{SEASON_STATUS_LABELS.get(season.status, season.status)} → "
                    f"{SEASON_STATUS_LABELS.get(to_status, to_status)} ({summary_verb})"
                ),
                details={"from": season.status, "to": to_status},
            )
        record = await self.get(season_id)
        assert record is not None
        return record

    async def activate(self, season_id: int, *, actor_id: int) -> SeasonRecord:
        return await self._change_status(
            season_id,
            from_status=SEASON_STATUS_DRAFT,
            to_status=SEASON_STATUS_ACTIVE,
            action="season_activated",
            summary_verb="сезон активирован",
            actor_id=actor_id,
            require_full_roster=True,
        )

    async def finish(self, season_id: int, *, actor_id: int) -> SeasonRecord:
        return await self._change_status(
            season_id,
            from_status=SEASON_STATUS_ACTIVE,
            to_status=SEASON_STATUS_FINISHED,
            action="season_finished",
            summary_verb="сезон завершён",
            actor_id=actor_id,
        )

    async def archive(self, season_id: int, *, actor_id: int) -> SeasonRecord:
        return await self._change_status(
            season_id,
            from_status=(SEASON_STATUS_DRAFT, SEASON_STATUS_FINISHED),
            to_status=SEASON_STATUS_ARCHIVED,
            action="season_archived",
            summary_verb="сезон перенесён в архив",
            actor_id=actor_id,
        )

    async def rename(self, season_id: int, name: str, *, actor_id: int) -> None:
        clean_name = " ".join(_require_text(name, title="Название сезона", max_length=80).split())
        async with self._db.transaction() as tx:
            row = await tx.fetchone("SELECT name FROM seasons WHERE id=?", (season_id,))
            if row is None:
                raise NotFoundError("Сезон больше недоступен.")
            await tx.execute("UPDATE seasons SET name=?, updated_at=? WHERE id=?",
                             (clean_name, utc_now().isoformat(), season_id))
            await _audit_insert(
                tx, actor_id=actor_id, action="season_renamed", entity_type="season", entity_id=season_id,
                season_id=season_id, summary="Переименован сезон", details={"old": row["name"], "new": clean_name},
            )

    async def set_visibility(self, season_id: int, public: bool, *, actor_id: int) -> None:
        async with self._db.transaction() as tx:
            row = await tx.fetchone("SELECT is_public FROM seasons WHERE id=?", (season_id,))
            if row is None:
                raise NotFoundError("Сезон больше недоступен.")
            if bool(row["is_public"]) == public:
                return
            await tx.execute("UPDATE seasons SET is_public=?, updated_at=? WHERE id=?",
                             (int(public), utc_now().isoformat(), season_id))
            await _audit_insert(
                tx, actor_id=actor_id, action="season_visibility_changed", entity_type="season", entity_id=season_id,
                season_id=season_id, summary="Изменена публичная видимость сезона", details={"is_public": public},
            )

    @staticmethod
    async def _deletion_summary(db: Database | Transaction, season_id: int) -> SeasonDeletion:
        row = await db.fetchone(
            """SELECT s.id,s.name,s.status,s.awaiting_switch,
                 (SELECT COUNT(*) FROM schedule_matches m WHERE m.season_id=s.id) AS matches,
                 (SELECT COUNT(*) FROM match_results r WHERE r.season_id=s.id) AS results,
                 (SELECT COUNT(*) FROM match_results r JOIN match_ratings mr ON mr.result_id=r.id,
                    json_each(CASE WHEN json_valid(mr.snapshot_json) THEN mr.snapshot_json ELSE '{}' END,'$.players') WHERE r.season_id=s.id) AS ratings,
                 (SELECT COUNT(*) FROM schedule_rounds q JOIN round_award_choices a ON a.round_id=q.id,
                    json_each(CASE WHEN json_valid(a.choices_json) THEN a.choices_json ELSE '{}' END) WHERE q.season_id=s.id) AS awards,
                 (SELECT COUNT(*) FROM automation_jobs j WHERE j.season_id=s.id
                    AND j.state IN ('queued','retry','ready','sending')) AS jobs
               FROM seasons s WHERE s.id=?""", (season_id,),
        )
        if row is None:
            raise NotFoundError("Сезон больше недоступен.")
        return SeasonDeletion(**dict(row))

    async def deletion_summary(self, season_id: int) -> SeasonDeletion:
        return await self._deletion_summary(self._db, season_id)

    async def delete_with_backup(self, expected: SeasonDeletion, backup_dir: Path) -> Path:
        async with self._db.transaction() as tx:
            current = await self._deletion_summary(tx, expected.id)
            if current.status == SEASON_STATUS_ACTIVE:
                raise InvalidStateError("Активируйте другой сезон и завершите этот перед удалением.")
            if current.awaiting_switch:
                raise InvalidStateError("Прежде чем удалять этот сезон, активируйте другой.")
            if current != expected:
                raise InvalidStateError("Данные сезона изменились. Откройте подтверждение заново.")

            season_id = current.id
            filename = f"season-{season_id}-{utc_now():%Y%m%dT%H%M%SZ}-{uuid4().hex}.sqlite3"
            backup = backup_dir / filename
            pending = backup.with_suffix(".tmp")
            try:
                backup_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
                if os.name == "posix":
                    backup_dir.chmod(0o700)
                # The writer holds BEGIN IMMEDIATE. Use an independent reader to copy the committed state.
                await asyncio.to_thread(snapshot, Path(self._db.path), pending)
                pending.replace(backup)
            except (OSError, sqlite3.Error, ValueError) as exc:
                with suppress(OSError):
                    pending.unlink(missing_ok=True)
                raise LeagueDataError("Резервная копия SQLite не создана. Сезон сохранён.") from exc

            await tx.execute(
                """DELETE FROM publication_attempts WHERE id IN (
                     SELECT p.publication_attempt_id FROM result_publication_status p
                     JOIN match_results r ON r.id=p.result_id WHERE r.season_id=?
                     UNION SELECT publication_attempt_id FROM standings_publications WHERE season_id=?
                   ) OR EXISTS (
                     SELECT 1 FROM automation_jobs j WHERE j.season_id=? AND j.channel_id=publication_attempts.channel_id
                     AND j.message_id=publication_attempts.message_id
                   ) OR EXISTS (
                     SELECT 1 FROM publication_delivery d WHERE d.channel_id=publication_attempts.channel_id
                     AND d.message_id=publication_attempts.message_id
                     AND (d.delivery_key GLOB ? OR d.delivery_key GLOB ? OR d.delivery_key GLOB ?)
                   )""",
                (season_id, season_id, season_id, f"schedule:{season_id}:*",
                 f"awards:{season_id}:*", f"standings:{season_id}:*"),
            )
            await tx.execute(
                """DELETE FROM publication_delivery WHERE delivery_key GLOB ? OR delivery_key GLOB ?
                   OR delivery_key GLOB ? OR EXISTS (
                       SELECT 1 FROM match_results r WHERE r.season_id=? AND delivery_key GLOB 'result:'||r.id||':*'
                   )""",
                (f"schedule:{season_id}:*", f"awards:{season_id}:*", f"standings:{season_id}:*", season_id),
            )
            # RESTRICT relationships to participants need to be removed before the season cascade.
            await tx.execute("DELETE FROM club_replacement_history WHERE season_id=?", (season_id,))
            await tx.execute("DELETE FROM playoff_tie_outcomes WHERE season_id=?", (season_id,))
            await tx.execute("DELETE FROM audit_log WHERE season_id=?", (season_id,))
            await tx.execute("DELETE FROM seasons WHERE id=?", (season_id,))
        return backup

    # --- Участники сезона ---------------------------------------------------

    async def add_participant(
        self, season_id: int, club_id: int, *, actor_id: int | None
    ) -> ParticipantRecord:
        records = await self.add_participants(season_id, [club_id], actor_id=actor_id)
        return records[0]

    async def add_participants(
        self, season_id: int, club_ids: list[int] | tuple[int, ...], *, actor_id: int | None
    ) -> list[ParticipantRecord]:
        """Массово добавляет клубы в черновик сезона одной транзакцией."""
        ordered: list[int] = []
        seen_ids: set[int] = set()
        for raw in club_ids:
            if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
                raise LeagueDataError("Некорректный ID клуба.")
            if raw not in seen_ids:
                seen_ids.add(raw)
                ordered.append(raw)
        if not ordered:
            raise LeagueDataError("Не выбрано ни одного клуба для добавления.")
        now = utc_now().isoformat()
        created_ids: list[int] = []
        async with self._db.transaction() as tx:
            season_row = await tx.fetchone(_SEASON_SELECT + " WHERE s.id = ?", (season_id,))
            if season_row is None:
                raise NotFoundError(f"Сезон #{season_id} не найден.")
            season = _season_from_row(season_row)
            if season.status != SEASON_STATUS_DRAFT:
                raise InvalidStateError(
                    "Добавлять клубы в сезон можно только в статусе «черновик»."
                )
            clubs_by_id: dict[int, aiosqlite.Row] = {}
            for club_id in ordered:
                club = await tx.fetchone("SELECT * FROM clubs WHERE id = ?", (club_id,))
                if club is None:
                    raise NotFoundError(f"Клуб #{club_id} не найден.")
                if club["is_archived"]:
                    raise InvalidStateError(f"Клуб «{club['full_name']}» находится в архиве.")
                clubs_by_id[club_id] = club
            existing_rows = await tx.fetchall(
                "SELECT id, club_id FROM season_participants WHERE season_id = ?", (season_id,)
            )
            existing_by_club = {int(row["club_id"]): int(row["id"]) for row in existing_rows}
            for club_id in ordered:
                if club_id in existing_by_club:
                    raise DuplicateError(
                        f"Клуб «{clubs_by_id[club_id]['full_name']}» уже участвует в этом сезоне "
                        f"(слот #{existing_by_club[club_id]})."
                    )
            active_row = await tx.fetchone(
                "SELECT COUNT(*) AS total FROM season_participants "
                "WHERE season_id = ? AND status = 'active'",
                (season_id,),
            )
            active_count = int(active_row["total"]) if active_row else 0
            limit = season.settings.clubs_count
            if active_count + len(ordered) > limit:
                free_slots = max(limit - active_count, 0)
                raise InvalidStateError(
                    f"Недостаточно мест в сезоне: выбрано клубов {len(ordered)}, "
                    f"свободных слотов {free_slots}. "
                    f"В сезоне уже {active_count} участников — по настройкам "
                    f"предусмотрено {limit}. "
                    "Увеличьте количество клубов в настройках черновика."
                )
            for club_id in ordered:
                club = clubs_by_id[club_id]
                participant_id = await tx.execute(
                    """
                    INSERT INTO season_participants (
                        season_id, club_id, status, joined_at, updated_at
                    ) VALUES (?, ?, 'active', ?, ?)
                    """,
                    (season_id, club_id, now, now),
                )
                created_ids.append(participant_id)
                await _audit_insert(
                    tx,
                    actor_id=actor_id,
                    action="participant_added",
                    entity_type="participant",
                    entity_id=participant_id,
                    season_id=season_id,
                    summary=(
                        f"В сезон №{season.number} «{season.name}» добавлен клуб "
                        f"«{club['full_name']}» (слот #{participant_id})"
                    ),
                    details={
                        "club_id": club_id,
                        "participant_id": participant_id,
                        "batch_size": len(ordered),
                    },
                )
        records: list[ParticipantRecord] = []
        for participant_id in created_ids:
            record = await self.get_participant(participant_id)
            assert record is not None
            records.append(record)
        return records

    async def get_participant(self, participant_id: int) -> ParticipantRecord | None:
        row = await self._db.fetchone(
            """
            SELECT p.*, c.full_name AS club_full_name, c.short_name AS club_short_name,
                   c.emoji AS club_emoji, c.premium_emoji_id AS club_premium_emoji_id,
                   c.country_code AS club_country_code, c.country AS club_country,
                   s.name AS season_name, s.number AS season_number
            FROM season_participants p
            JOIN clubs c ON c.id = p.club_id
            JOIN seasons s ON s.id = p.season_id
            WHERE p.id = ?
            """,
            (participant_id,),
        )
        return _participant_from_row(row) if row else None

    async def set_publication_time(self, season_id: int, kind: str, raw: str, *, actor_id: int) -> None:
        fields = {"checkin": "lineup_deadline_minutes", "awards": "round_awards_time", "standings": "standings_time"}
        if kind not in fields:
            raise LeagueDataError("Неизвестный тип задачи.")
        field = fields[kind]
        async with self._db.transaction() as tx:
            row = await tx.fetchone(_SEASON_SELECT + " WHERE s.id = ?", (season_id,))
            if row is None:
                raise NotFoundError("Сезон не найден.")
            season = _season_from_row(row)
            settings = season.settings.to_dict()
            try:
                settings[field] = int(raw) if kind == "checkin" else raw
                validated = SeasonSettings.from_dict(settings).to_dict()
            except ValueError as exc:
                raise LeagueDataError(str(exc)) from exc
            now = utc_now().isoformat()
            await tx.execute(
                f"UPDATE season_settings SET {field}=?, updated_at=? WHERE season_id=?",
                (validated[field], now, season_id),
            )
            await tx.execute("UPDATE seasons SET updated_at=? WHERE id=?", (now, season_id))
            await _audit_insert(
                tx, actor_id=actor_id, action="automation_time_updated", entity_type="season",
                entity_id=season_id, season_id=season_id, summary="Обновлено время автоматизации",
                details={field: validated[field]},
            )

    async def list_participants(
        self,
        season_id: int,
        *,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
        active_only: bool = False,
    ) -> tuple[list[ParticipantRecord], int]:
        page = _clamp_page(page)
        per_page = _clamp_per_page(per_page)
        where = "WHERE p.season_id = ?" + (" AND p.status = 'active'" if active_only else "")
        count_row = await self._db.fetchone(
            f"SELECT COUNT(*) AS total FROM season_participants p {where}", (season_id,)
        )
        total = int(count_row["total"]) if count_row else 0
        rows = await self._db.fetchall(
            f"""
            SELECT p.*, c.full_name AS club_full_name, c.short_name AS club_short_name,
                   c.emoji AS club_emoji, c.premium_emoji_id AS club_premium_emoji_id,
                   c.country_code AS club_country_code, c.country AS club_country,
                   s.name AS season_name, s.number AS season_number
            FROM season_participants p
            JOIN clubs c ON c.id = p.club_id
            JOIN seasons s ON s.id = p.season_id
            {where}
            ORDER BY p.id LIMIT ? OFFSET ?
            """,
            (season_id, per_page, (page - 1) * per_page),
        )
        return [_participant_from_row(row) for row in rows], total

    async def participants_for_club(self, club_id: int) -> list[ParticipantRecord]:
        rows = await self._db.fetchall(
            """
            SELECT p.*, c.full_name AS club_full_name, c.short_name AS club_short_name,
                   c.emoji AS club_emoji, c.premium_emoji_id AS club_premium_emoji_id,
                   c.country_code AS club_country_code, c.country AS club_country,
                   s.name AS season_name, s.number AS season_number
            FROM season_participants p
            JOIN clubs c ON c.id = p.club_id
            JOIN seasons s ON s.id = p.season_id
            WHERE p.club_id = ?
            ORDER BY s.number DESC, p.id DESC
            """,
            (club_id,),
        )
        return [_participant_from_row(row) for row in rows]

    async def withdraw_participant(
        self, participant_id: int, *, actor_id: int, reason: str = ""
    ) -> ParticipantRecord:
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            participant = await tx.fetchone(
                """
                SELECT p.*, c.full_name AS club_full_name, s.status AS season_status,
                       s.number AS season_number, s.name AS season_name
                FROM season_participants p
                JOIN clubs c ON c.id = p.club_id
                JOIN seasons s ON s.id = p.season_id
                WHERE p.id = ?
                """,
                (participant_id,),
            )
            if participant is None:
                raise NotFoundError(f"Участник #{participant_id} не найден.")
            if participant["status"] != "active":
                raise InvalidStateError("Клуб уже снят с турнира в этом сезоне.")
            if participant["season_status"] not in (SEASON_STATUS_DRAFT, SEASON_STATUS_ACTIVE):
                raise InvalidStateError(
                    "Снимать клуб с турнира можно только в черновике или активном сезоне."
                )
            await tx.execute(
                "UPDATE season_participants SET status = 'withdrawn', withdrawn_at = ?, "
                "updated_at = ? WHERE id = ?",
                (now, now, participant_id),
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="participant_withdrawn",
                entity_type="participant",
                entity_id=participant_id,
                season_id=participant["season_id"],
                summary=(
                    f"Клуб «{participant['club_full_name']}» снят с турнира "
                    f"(сезон №{participant['season_number']} «{participant['season_name']}», "
                    f"слот #{participant_id})"
                ),
                details={
                    "club_id": participant["club_id"],
                    "reason": reason,
                    "participant_id": participant_id,
                },
            )
        record = await self.get_participant(participant_id)
        assert record is not None
        return record

    async def replace_club(
        self,
        participant_id: int,
        new_club_id: int,
        *,
        inherit_points: bool,
        inherit_results: bool,
        preserve_old_club_history: bool = True,
        preserve_player_stats: bool = True,
        reason: str = "",
        actor_id: int,
    ) -> ReplacementRecord:
        """Замена клуба в слоте участника: ID слота сохраняется, история — в БД."""
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            participant = await tx.fetchone(
                """
                SELECT p.*, c.full_name AS old_club_name, s.status AS season_status,
                       s.number AS season_number, s.name AS season_name
                FROM season_participants p
                JOIN clubs c ON c.id = p.club_id
                JOIN seasons s ON s.id = p.season_id
                WHERE p.id = ?
                """,
                (participant_id,),
            )
            if participant is None:
                raise NotFoundError(f"Участник #{participant_id} не найден.")
            if participant["status"] != "active":
                raise InvalidStateError("Заменять клуб можно только у активного участника сезона.")
            if participant["season_status"] not in (SEASON_STATUS_DRAFT, SEASON_STATUS_ACTIVE):
                raise InvalidStateError(
                    "Заменять клуб можно только в черновике или активном сезоне."
                )
            old_club_id = int(participant["club_id"])
            if new_club_id == old_club_id:
                raise InvalidStateError("Новый клуб совпадает с текущим клубом участника.")
            new_club = await tx.fetchone("SELECT * FROM clubs WHERE id = ?", (new_club_id,))
            if new_club is None:
                raise NotFoundError(f"Клуб #{new_club_id} не найден.")
            if new_club["is_archived"]:
                raise InvalidStateError(f"Клуб «{new_club['full_name']}» находится в архиве.")
            taken = await tx.fetchone(
                "SELECT id FROM season_participants WHERE season_id = ? AND club_id = ?",
                (participant["season_id"], new_club_id),
            )
            if taken is not None:
                raise DuplicateError(
                    f"Клуб «{new_club['full_name']}» уже участвует в этом сезоне "
                    f"(слот #{taken['id']})."
                )
            await tx.execute(
                "UPDATE season_participants SET club_id = ?, replaced_at = ?, updated_at = ? "
                "WHERE id = ?",
                (new_club_id, now, now, participant_id),
            )
            stadium_name = ""
            if new_club["stadium_id"] is not None:
                stadium_row = await tx.fetchone(
                    "SELECT name FROM stadiums WHERE id = ?", (new_club["stadium_id"],)
                )
                stadium_name = stadium_row["name"] if stadium_row else ""
            updated_matches = await sync_future_matches_for_participant(
                tx,
                participant_id,
                new_club_id=new_club_id,
                short_name=new_club["full_name"],
                premium_emoji_id=new_club["premium_emoji_id"],
                stadium_id=new_club["stadium_id"],
                stadium_name=stadium_name,
            )
            history_id = await tx.execute(
                """
                INSERT INTO club_replacement_history (
                    season_id, participant_id, old_club_id, new_club_id,
                    inherit_points, inherit_results, preserve_old_club_history,
                    preserve_player_stats, reason, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    participant["season_id"],
                    participant_id,
                    old_club_id,
                    new_club_id,
                    int(inherit_points),
                    int(inherit_results),
                    int(preserve_old_club_history),
                    int(preserve_player_stats),
                    reason.strip(),
                    actor_id,
                    now,
                ),
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="club_replaced",
                entity_type="participant",
                entity_id=participant_id,
                season_id=participant["season_id"],
                summary=(
                    f"Замена клуба в сезоне №{participant['season_number']} "
                    f"«{participant['season_name']}» (слот #{participant_id}): "
                    f"«{participant['old_club_name']}» → «{new_club['full_name']}»"
                ),
                details={
                    "history_id": history_id,
                    "old_club_id": old_club_id,
                    "old_club_name": participant["old_club_name"],
                    "new_club_id": new_club_id,
                    "new_club_name": new_club["full_name"],
                    "inherit_points": bool(inherit_points),
                    "inherit_results": bool(inherit_results),
                    "preserve_old_club_history": bool(preserve_old_club_history),
                    "preserve_player_stats": bool(preserve_player_stats),
                    "schedule_matches_updated": updated_matches,
                },
            )
        record = await self.get_replacement(history_id)
        assert record is not None
        return record

    async def get_replacement(self, history_id: int) -> ReplacementRecord | None:
        row = await self._db.fetchone(
            """
            SELECT h.*, oc.full_name AS old_club_name, nc.full_name AS new_club_name
            FROM club_replacement_history h
            JOIN clubs oc ON oc.id = h.old_club_id
            JOIN clubs nc ON nc.id = h.new_club_id
            WHERE h.id = ?
            """,
            (history_id,),
        )
        return _replacement_from_row(row) if row else None

    async def replacement_history(
        self,
        *,
        season_id: int | None = None,
        club_id: int | None = None,
        participant_id: int | None = None,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[list[ReplacementRecord], int]:
        page = _clamp_page(page)
        per_page = _clamp_per_page(per_page)
        clauses: list[str] = []
        params: list[Any] = []
        if season_id is not None:
            clauses.append("h.season_id = ?")
            params.append(season_id)
        if club_id is not None:
            clauses.append("(h.old_club_id = ? OR h.new_club_id = ?)")
            params.extend([club_id, club_id])
        if participant_id is not None:
            clauses.append("h.participant_id = ?")
            params.append(participant_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        count_row = await self._db.fetchone(
            f"SELECT COUNT(*) AS total FROM club_replacement_history h {where}", tuple(params)
        )
        total = int(count_row["total"]) if count_row else 0
        rows = await self._db.fetchall(
            f"""
            SELECT h.*, oc.full_name AS old_club_name, nc.full_name AS new_club_name
            FROM club_replacement_history h
            JOIN clubs oc ON oc.id = h.old_club_id
            JOIN clubs nc ON nc.id = h.new_club_id
            {where}
            ORDER BY h.id DESC LIMIT ? OFFSET ?
            """,
            (*params, per_page, (page - 1) * per_page),
        )
        return [_replacement_from_row(row) for row in rows], total


def _participant_from_row(row: aiosqlite.Row) -> ParticipantRecord:
    keys = row.keys()
    return ParticipantRecord(
        id=row["id"],
        season_id=row["season_id"],
        club_id=row["club_id"],
        status=row["status"],
        joined_at=_parse_dt(row["joined_at"]),
        withdrawn_at=_parse_dt(row["withdrawn_at"]) if row["withdrawn_at"] else None,
        replaced_at=_parse_dt(row["replaced_at"]) if row["replaced_at"] else None,
        updated_at=_parse_dt(row["updated_at"]),
        club_full_name=row["club_full_name"],
        club_short_name=row["club_short_name"],
        club_emoji=row["club_emoji"] if "club_emoji" in keys else "",
        club_premium_emoji_id=(
            row["club_premium_emoji_id"] if "club_premium_emoji_id" in keys else None
        ),
        season_name=row["season_name"] if "season_name" in keys else "",
        season_number=int(row["season_number"]) if "season_number" in keys else 0,
        club_country_code=row["club_country_code"] if "club_country_code" in keys else "",
        club_country=row["club_country"] if "club_country" in keys else "",
    )


def _replacement_from_row(row: aiosqlite.Row) -> ReplacementRecord:
    return ReplacementRecord(
        id=row["id"],
        season_id=row["season_id"],
        participant_id=row["participant_id"],
        old_club_id=row["old_club_id"],
        old_club_name=row["old_club_name"],
        new_club_id=row["new_club_id"],
        new_club_name=row["new_club_name"],
        inherit_points=bool(row["inherit_points"]),
        inherit_results=bool(row["inherit_results"]),
        preserve_old_club_history=bool(row["preserve_old_club_history"]),
        preserve_player_stats=bool(row["preserve_player_stats"]),
        reason=row["reason"],
        created_by=row["created_by"],
        created_at=_parse_dt(row["created_at"]),
    )


def _audit_from_row(row: aiosqlite.Row) -> AuditRecord:
    details = _json_loads(row["details_json"], context=f"аудит #{row['id']}")
    return AuditRecord(
        id=row["id"],
        actor_id=row["actor_id"],
        action=row["action"],
        entity_type=row["entity_type"],
        entity_id=row["entity_id"],
        season_id=row["season_id"],
        summary=row["summary"],
        details=details if isinstance(details, dict) else {},
        created_at=_parse_dt(row["created_at"]),
    )


class AuditRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def log(
        self,
        *,
        actor_id: int | None,
        action: str,
        entity_type: str,
        entity_id: int | None,
        summary: str,
        season_id: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> int:
        async with self._db.transaction() as tx:
            return await _audit_insert(
                tx,
                actor_id=actor_id,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                season_id=season_id,
                summary=summary,
                details=details,
            )

    async def list_for_entity(
        self,
        entity_type: str,
        entity_id: int,
        *,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[list[AuditRecord], int]:
        return await self._list_page(
            "WHERE entity_type = ? AND entity_id = ?", (entity_type, entity_id), page, per_page
        )

    async def list_for_season(
        self, season_id: int, *, page: int = 1, per_page: int = DEFAULT_PAGE_SIZE
    ) -> tuple[list[AuditRecord], int]:
        return await self._list_page("WHERE season_id = ?", (season_id,), page, per_page)

    async def list_recent(
        self, *, page: int = 1, per_page: int = DEFAULT_PAGE_SIZE
    ) -> tuple[list[AuditRecord], int]:
        return await self._list_page("", (), page, per_page)

    async def _list_page(
        self,
        where: str,
        params: tuple[Any, ...],
        page: int,
        per_page: int,
    ) -> tuple[list[AuditRecord], int]:
        page = _clamp_page(page)
        per_page = _clamp_per_page(per_page)
        count_row = await self._db.fetchone(
            f"SELECT COUNT(*) AS total FROM audit_log {where}", params
        )
        total = int(count_row["total"]) if count_row else 0
        rows = await self._db.fetchall(
            f"SELECT * FROM audit_log {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, per_page, (page - 1) * per_page),
        )
        return [_audit_from_row(row) for row in rows], total
