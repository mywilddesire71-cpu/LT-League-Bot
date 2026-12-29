"""Ядро репозитория расписания: чтение, генерация регулярки и плей-офф."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from database.db import Database, Transaction
from database.league_repositories import (
    _SEASON_SELECT,
    InvalidStateError,
    LeagueDataError,
    NotFoundError,
    SeasonRecord,
    _audit_insert,
    _season_from_row,
    utc_now,
)
from database.schedule_records import (
    PlayoffStageRecord,
    PlayoffTieRecord,
    ScheduleHistoryRecord,
    ScheduleMatchRecord,
    ScheduleOverview,
    ScheduleRoundRecord,
    ScheduleVersionRecord,
    match_from_row,
    parse_iso_date,
)
from services.league_models import (
    SEASON_STATUS_ACTIVE,
    SEASON_STATUS_DRAFT,
    SeasonSettings,
    format_date,
)
from services.schedule_generator import (
    build_playoff_bracket,
    compute_kickoff_utc,
    compute_lineup_deadline_utc,
    default_stage_dates,
    generate_playoff_schedule,
    generate_regular_schedule,
)
from services.schedule_models import (
    EDITABLE_MATCH_STATUSES,
    MATCH_STATUS_SCHEDULED,
    STAGE_PLAYOFF,
    STAGE_REGULAR,
    PlayoffBracket,
    RegularSchedulePlan,
    ScheduleError,
    ScheduleParticipant,
)

OPEN_SEASON_STATUSES = (SEASON_STATUS_DRAFT, SEASON_STATUS_ACTIVE)


@dataclass(frozen=True, slots=True)
class PlayoffPlan:
    """Предпросмотр будущей сетки плей-офф с предложенными датами стадий."""

    season_id: int
    version_id: int
    bracket: PlayoffBracket
    stage_dates: dict[str, date]
    reserve_dates: tuple[date, ...]
    settings: SeasonSettings
    has_existing: bool


class ScheduleCoreMixin:
    _db: Database

    # --- Загрузка и преобразование ------------------------------------------

    @staticmethod
    async def _load_season(executor: Database | Transaction, season_id: int) -> SeasonRecord:
        row = await executor.fetchone(_SEASON_SELECT + " WHERE s.id = ?", (season_id,))
        if row is None:
            raise NotFoundError(f"Сезон #{season_id} не найден.")
        return _season_from_row(row)

    @staticmethod
    async def _fetch_current_version(
        executor: Database | Transaction, season_id: int
    ) -> Any | None:
        return await executor.fetchone(
            "SELECT * FROM schedule_versions WHERE season_id = ? AND status = 'current'",
            (season_id,),
        )

    @staticmethod
    async def _resolve_version_id(
        executor: Database | Transaction,
        season_id: int,
        version_id: int | None = None,
    ) -> int | None:
        if version_id is not None:
            row = await executor.fetchone(
                "SELECT id FROM schedule_versions WHERE id = ? AND season_id = ?",
                (version_id, season_id),
            )
            return int(row["id"]) if row else None
        row = await executor.fetchone(
            "SELECT id FROM schedule_versions WHERE season_id = ? AND status = 'current'",
            (season_id,),
        )
        return int(row["id"]) if row else None

    @staticmethod
    def _version_record(row: Any) -> ScheduleVersionRecord:
        try:
            raw_dates = json.loads(row["reserve_dates_json"] or "[]")
        except json.JSONDecodeError as exc:
            raise LeagueDataError(
                f"Версия расписания #{row['id']}: повреждены резервные даты."
            ) from exc
        reserve_dates: list[date] = []
        if isinstance(raw_dates, list):
            for item in raw_dates:
                if not isinstance(item, str):
                    raise LeagueDataError(
                        f"Версия расписания #{row['id']}: некорректная резервная дата."
                    )
                parsed = parse_iso_date(item, field="резервная дата")
                if parsed is not None:
                    reserve_dates.append(parsed)
        created = datetime.fromisoformat(row["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return ScheduleVersionRecord(
            id=row["id"],
            season_id=row["season_id"],
            version=row["version"],
            status=row["status"],
            note=row["note"] or "",
            reserve_dates=tuple(sorted(set(reserve_dates))),
            created_by=row["created_by"],
            created_at=created,
        )

    @staticmethod
    async def _load_matches(
        executor: Database | Transaction, version_id: int
    ) -> list[ScheduleMatchRecord]:
        rows = await executor.fetchall(
            "SELECT * FROM schedule_matches WHERE version_id = ? "
            "ORDER BY match_date, start_time, id",
            (version_id,),
        )
        return [match_from_row(row) for row in rows]

    @staticmethod
    async def _load_match(
        executor: Database | Transaction, match_id: int
    ) -> ScheduleMatchRecord | None:
        row = await executor.fetchone("SELECT * FROM schedule_matches WHERE id = ?", (match_id,))
        return match_from_row(row) if row else None

    @staticmethod
    async def _load_participants(
        executor: Database | Transaction, season_id: int
    ) -> list[ScheduleParticipant]:
        rows = await executor.fetchall(
            """
            SELECT p.id, p.club_id, c.short_name, c.full_name, c.premium_emoji_id,
                   c.stadium_id, COALESCE(st.name, '') AS stadium_name
            FROM season_participants p
            JOIN clubs c ON c.id = p.club_id
            LEFT JOIN stadiums st ON st.id = c.stadium_id
            WHERE p.season_id = ? AND p.status = 'active'
            ORDER BY p.id
            """,
            (season_id,),
        )
        return [
            ScheduleParticipant(
                id=row["id"],
                club_id=row["club_id"],
                short_name=row["short_name"],
                full_name=row["full_name"],
                premium_emoji_id=row["premium_emoji_id"],
                stadium_id=row["stadium_id"],
                stadium_name=row["stadium_name"],
            )
            for row in rows
        ]

    @staticmethod
    def _merge_reserve_settings(
        settings: SeasonSettings, *reserve_sets: Any
    ) -> SeasonSettings:
        """Объединяет резервные даты сезона и версии, проверяя их допустимость."""
        merged: set[date] = set(settings.reserve_dates)
        for values in reserve_sets:
            for item in values or ():
                if isinstance(item, datetime) or not isinstance(item, date):
                    raise ScheduleError("Резервная дата должна быть корректной датой.")
                merged.add(item)
        overlap = sorted(merged & set(settings.off_dates))
        if overlap:
            listed = ", ".join(format_date(item) for item in overlap)
            raise ScheduleError(
                f"Резервная дата не может совпадать с выходной: {listed}."
            )
        return replace(settings, reserve_dates=tuple(sorted(merged)))

    # --- Версии и чтение ----------------------------------------------------

    async def get_version(self, version_id: int) -> ScheduleVersionRecord | None:
        row = await self._db.fetchone("SELECT * FROM schedule_versions WHERE id = ?", (version_id,))
        return self._version_record(row) if row else None

    async def get_current_version(self, season_id: int) -> ScheduleVersionRecord | None:
        row = await self._fetch_current_version(self._db, season_id)
        return self._version_record(row) if row else None

    async def list_versions(self, season_id: int) -> list[ScheduleVersionRecord]:
        rows = await self._db.fetchall(
            "SELECT * FROM schedule_versions WHERE season_id = ? ORDER BY version DESC",
            (season_id,),
        )
        return [self._version_record(row) for row in rows]

    async def get_match(self, match_id: int) -> ScheduleMatchRecord | None:
        return await self._load_match(self._db, match_id)

    async def get_match_context(
        self, match_id: int
    ) -> tuple[ScheduleMatchRecord, SeasonRecord] | None:
        match = await self._load_match(self._db, match_id)
        if match is None:
            return None
        try:
            season = await self._load_season(self._db, match.season_id)
        except LeagueDataError:
            return None
        return match, season

    async def rounds(
        self, season_id: int, *, version_id: int | None = None
    ) -> list[ScheduleRoundRecord]:
        resolved = await self._resolve_version_id(self._db, season_id, version_id)
        if resolved is None:
            return []
        rows = await self._db.fetchall(
            """
            SELECT r.*, COUNT(m.id) AS matches_count,
                   MIN(m.match_date) AS first_date, MAX(m.match_date) AS last_date
            FROM schedule_rounds r
            LEFT JOIN schedule_matches m ON m.round_id = r.id
            WHERE r.version_id = ?
            GROUP BY r.id
            ORDER BY r.round_number
            """,
            (resolved,),
        )
        result: list[ScheduleRoundRecord] = []
        for row in rows:
            created = datetime.fromisoformat(row["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            result.append(
                ScheduleRoundRecord(
                    id=row["id"],
                    season_id=row["season_id"],
                    version_id=row["version_id"],
                    round_number=row["round_number"],
                    stage=row["stage"],
                    stage_code=row["stage_code"],
                    title=row["title"],
                    created_at=created,
                    matches_count=int(row["matches_count"] or 0),
                    first_date=parse_iso_date(row["first_date"], field="дата тура"),
                    last_date=parse_iso_date(row["last_date"], field="дата тура"),
                )
            )
        return result

    async def get_round(
        self, season_id: int, round_number: int, *, version_id: int | None = None
    ) -> ScheduleRoundRecord | None:
        for item in await self.rounds(season_id, version_id=version_id):
            if item.round_number == round_number:
                return item
        return None

    @staticmethod
    def _match_filters(
        season_id: int,
        version_id: int,
        *,
        round_number: int | None = None,
        on_date: date | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        participant_id: int | None = None,
        club_id: int | None = None,
        status: str | tuple[str, ...] | list[str] | None = None,
        stage: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses = ["season_id = ?", "version_id = ?"]
        params: list[Any] = [season_id, version_id]
        if round_number is not None:
            clauses.append("round_number = ?")
            params.append(round_number)
        if on_date is not None:
            clauses.append("match_date = ?")
            params.append(on_date.isoformat())
        if date_from is not None:
            clauses.append("match_date >= ?")
            params.append(date_from.isoformat())
        if date_to is not None:
            clauses.append("match_date <= ?")
            params.append(date_to.isoformat())
        if participant_id is not None:
            clauses.append("(home_participant_id = ? OR away_participant_id = ?)")
            params.extend([participant_id, participant_id])
        if club_id is not None:
            clauses.append("(home_club_id = ? OR away_club_id = ?)")
            params.extend([club_id, club_id])
        if status is not None:
            statuses = (status,) if isinstance(status, str) else tuple(status)
            if statuses:
                placeholders = ", ".join("?" for _ in statuses)
                clauses.append(f"status IN ({placeholders})")
                params.extend(statuses)
        if stage is not None:
            clauses.append("stage = ?")
            params.append(stage)
        return " WHERE " + " AND ".join(clauses), params

    async def list_matches(
        self,
        season_id: int,
        *,
        version_id: int | None = None,
        round_number: int | None = None,
        on_date: date | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        participant_id: int | None = None,
        club_id: int | None = None,
        status: str | tuple[str, ...] | list[str] | None = None,
        stage: str | None = None,
        order: str = "asc",
        limit: int | None = None,
        offset: int = 0,
    ) -> list[ScheduleMatchRecord]:
        resolved = await self._resolve_version_id(self._db, season_id, version_id)
        if resolved is None:
            return []
        where, params = self._match_filters(
            season_id,
            resolved,
            round_number=round_number,
            on_date=on_date,
            date_from=date_from,
            date_to=date_to,
            participant_id=participant_id,
            club_id=club_id,
            status=status,
            stage=stage,
        )
        direction = "DESC" if order.lower() == "desc" else "ASC"
        sql = (
            f"SELECT * FROM schedule_matches{where} "
            f"ORDER BY match_date {direction}, start_time {direction}, id {direction}"
        )
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = [*params, max(0, int(limit)), max(0, int(offset))]
        rows = await self._db.fetchall(sql, tuple(params))
        return [match_from_row(row) for row in rows]

    async def count_matches(
        self,
        season_id: int,
        *,
        version_id: int | None = None,
        round_number: int | None = None,
        on_date: date | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        participant_id: int | None = None,
        club_id: int | None = None,
        status: str | tuple[str, ...] | list[str] | None = None,
        stage: str | None = None,
    ) -> int:
        resolved = await self._resolve_version_id(self._db, season_id, version_id)
        if resolved is None:
            return 0
        where, params = self._match_filters(
            season_id,
            resolved,
            round_number=round_number,
            on_date=on_date,
            date_from=date_from,
            date_to=date_to,
            participant_id=participant_id,
            club_id=club_id,
            status=status,
            stage=stage,
        )
        row = await self._db.fetchone(
            f"SELECT COUNT(*) AS total FROM schedule_matches{where}", tuple(params)
        )
        return int(row["total"]) if row else 0

    async def matches_for_round(
        self, season_id: int, round_number: int, *, version_id: int | None = None
    ) -> list[ScheduleMatchRecord]:
        return await self.list_matches(season_id, version_id=version_id, round_number=round_number)

    async def matches_for_date(
        self, season_id: int, match_date: date, *, version_id: int | None = None
    ) -> list[ScheduleMatchRecord]:
        return await self.list_matches(season_id, version_id=version_id, on_date=match_date)

    async def upcoming_matches(
        self,
        season_id: int,
        *,
        after: date | None = None,
        limit: int = 10,
        version_id: int | None = None,
    ) -> list[ScheduleMatchRecord]:
        start = after or await self._today(
            await self.get_current_version(season_id), season_id
        )
        resolved = await self._resolve_version_id(self._db, season_id, version_id)
        if resolved is None:
            return []
        where, params = self._match_filters(season_id, resolved, date_from=start)
        rows = await self._db.fetchall(
            f"SELECT * FROM schedule_matches{where} AND status != 'cancelled' "
            "ORDER BY match_date, start_time, id LIMIT ?",
            (*params, max(1, int(limit))),
        )
        return [match_from_row(row) for row in rows]

    async def _today(self, version: ScheduleVersionRecord | None, season_id: int) -> date:
        try:
            season = await self._load_season(self._db, season_id)
            tz = ZoneInfo(season.settings.timezone)
        except Exception:  # noqa: BLE001 - защита от повреждённых данных сезона
            tz = UTC
        return datetime.now(tz).date()

    async def matches_for_participant(
        self,
        season_id: int,
        participant_id: int,
        *,
        version_id: int | None = None,
        order: str = "asc",
    ) -> list[ScheduleMatchRecord]:
        return await self.list_matches(
            season_id, version_id=version_id, participant_id=participant_id, order=order
        )

    async def matches_for_club(
        self,
        season_id: int,
        club_id: int,
        *,
        version_id: int | None = None,
        order: str = "asc",
    ) -> list[ScheduleMatchRecord]:
        return await self.list_matches(
            season_id, version_id=version_id, club_id=club_id, order=order
        )

    async def calendar_counts(
        self, season_id: int, *, version_id: int | None = None
    ) -> dict[date, int]:
        resolved = await self._resolve_version_id(self._db, season_id, version_id)
        if resolved is None:
            return {}
        rows = await self._db.fetchall(
            "SELECT match_date, COUNT(*) AS total FROM schedule_matches "
            "WHERE season_id = ? AND version_id = ? AND status != 'cancelled' "
            "GROUP BY match_date",
            (season_id, resolved),
        )
        counts: dict[date, int] = {}
        for row in rows:
            parsed = parse_iso_date(row["match_date"], field="дата матча")
            if parsed is not None:
                counts[parsed] = int(row["total"])
        return counts

    async def overview(self, season_id: int) -> ScheduleOverview:
        version = await self.get_current_version(season_id)
        if version is None:
            return ScheduleOverview(
                version=None,
                rounds_count=0,
                regular_rounds=0,
                playoff_rounds=0,
                matches_count=0,
                regular_matches=0,
                playoff_matches=0,
                first_date=None,
                last_date=None,
                status_counts={},
                next_match=None,
                playoff_stages_count=0,
            )
        matches = await self._load_matches(self._db, version.id)
        round_items = await self.rounds(season_id, version_id=version.id)
        status_counts = dict(Counter(item.status for item in matches))
        now = datetime.now(UTC)
        upcoming = sorted(
            (
                item
                for item in matches
                if item.status in EDITABLE_MATCH_STATUSES and item.kickoff_at >= now
            ),
            key=lambda item: (item.kickoff_at, item.id),
        )
        stages_row = await self._db.fetchone(
            "SELECT COUNT(*) AS total FROM playoff_stages WHERE version_id = ?", (version.id,)
        )
        return ScheduleOverview(
            version=version,
            rounds_count=len(round_items),
            regular_rounds=sum(1 for item in round_items if item.stage == STAGE_REGULAR),
            playoff_rounds=sum(1 for item in round_items if item.stage == STAGE_PLAYOFF),
            matches_count=len(matches),
            regular_matches=sum(1 for item in matches if item.stage == STAGE_REGULAR),
            playoff_matches=sum(1 for item in matches if item.stage == STAGE_PLAYOFF),
            first_date=min((item.match_date for item in matches), default=None),
            last_date=max((item.match_date for item in matches), default=None),
            status_counts=status_counts,
            next_match=upcoming[0] if upcoming else None,
            playoff_stages_count=int(stages_row["total"]) if stages_row else 0,
        )

    async def future_matches_for_participant(
        self, participant_id: int, *, editable_only: bool = True
    ) -> list[ScheduleMatchRecord]:
        """Будущие матчи слота во всех текущих версиях (для снятия/замены клуба)."""
        rows = await self._db.fetchall(
            """
            SELECT m.* FROM schedule_matches m
            JOIN schedule_versions v ON v.id = m.version_id AND v.status = 'current'
            WHERE (m.home_participant_id = ? OR m.away_participant_id = ?)
            ORDER BY m.match_date, m.start_time, m.id
            """,
            (participant_id, participant_id),
        )
        matches = [match_from_row(row) for row in rows]
        if editable_only:
            return [item for item in matches if item.is_editable]
        return matches

    # --- Плей-офф: чтение ---------------------------------------------------

    async def playoff_stages(self, version_id: int) -> list[PlayoffStageRecord]:
        rows = await self._db.fetchall(
            "SELECT * FROM playoff_stages WHERE version_id = ? ORDER BY stage_index",
            (version_id,),
        )
        result: list[PlayoffStageRecord] = []
        for row in rows:
            created = datetime.fromisoformat(row["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            result.append(
                PlayoffStageRecord(
                    id=row["id"],
                    season_id=row["season_id"],
                    version_id=row["version_id"],
                    stage_index=row["stage_index"],
                    code=row["code"],
                    title=row["title"],
                    pairings_count=row["pairings_count"],
                    legs=row["legs"],
                    created_at=created,
                )
            )
        return result

    async def playoff_ties(self, version_id: int) -> list[PlayoffTieRecord]:
        rows = await self._db.fetchall(
            """
            SELECT t.* FROM playoff_ties t
            JOIN playoff_stages s ON s.id = t.stage_id
            WHERE t.version_id = ?
            ORDER BY s.stage_index, t.tie_index
            """,
            (version_id,),
        )
        result: list[PlayoffTieRecord] = []
        for row in rows:
            created = datetime.fromisoformat(row["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            result.append(
                PlayoffTieRecord(
                    id=row["id"],
                    season_id=row["season_id"],
                    version_id=row["version_id"],
                    stage_id=row["stage_id"],
                    tie_index=row["tie_index"],
                    title=row["title"],
                    home_label=row["home_label"],
                    away_label=row["away_label"],
                    home_seed=row["home_seed"],
                    away_seed=row["away_seed"],
                    home_source_tie_id=row["home_source_tie_id"],
                    away_source_tie_id=row["away_source_tie_id"],
                    home_participant_id=row["home_participant_id"],
                    away_participant_id=row["away_participant_id"],
                    created_at=created,
                )
            )
        return result

    async def playoff_stage_dates(self, version_id: int) -> dict[str, date]:
        rows = await self._db.fetchall(
            "SELECT stage_code, MIN(match_date) AS first_date FROM schedule_matches "
            "WHERE version_id = ? AND stage = 'playoff' GROUP BY stage_code",
            (version_id,),
        )
        result: dict[str, date] = {}
        for row in rows:
            parsed = parse_iso_date(row["first_date"], field="дата стадии")
            if parsed is not None:
                result[row["stage_code"]] = parsed
        return result

    # --- История: чтение ----------------------------------------------------

    async def _history_from_row(self, row: Any) -> ScheduleHistoryRecord:
        def _json(raw: str, context: str) -> Any:
            try:
                return json.loads(raw)
            except json.JSONDecodeError as exc:
                raise LeagueDataError(f"История расписания #{row['id']}: повреждён {context}.") from exc

        changes_raw = _json(row["changes_json"], "changes_json")
        before = _json(row["before_json"], "before_json")
        after = _json(row["after_json"], "after_json")
        changes = tuple(item for item in changes_raw if isinstance(item, dict)) if isinstance(changes_raw, list) else ()
        created = datetime.fromisoformat(row["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        undone_raw = row["undone_at"]
        undone_at = None
        if undone_raw:
            undone_at = datetime.fromisoformat(undone_raw)
            if undone_at.tzinfo is None:
                undone_at = undone_at.replace(tzinfo=UTC)
        return ScheduleHistoryRecord(
            id=row["id"],
            season_id=row["season_id"],
            version_id=row["version_id"],
            action=row["action"],
            summary=row["summary"],
            matches_count=row["matches_count"],
            changes=changes,
            before=before if isinstance(before, dict) else {},
            after=after if isinstance(after, dict) else {},
            undoable=bool(row["undoable"]),
            undone_at=undone_at,
            undone_by=row["undone_by"],
            actor_id=row["actor_id"],
            created_at=created,
        )

    async def history_entry(self, history_id: int) -> ScheduleHistoryRecord | None:
        row = await self._db.fetchone(
            "SELECT * FROM schedule_change_history WHERE id = ?", (history_id,)
        )
        return await self._history_from_row(row) if row else None

    async def history(
        self, season_id: int, *, page: int = 1, per_page: int = 5
    ) -> tuple[list[ScheduleHistoryRecord], int]:
        page = max(1, int(page))
        per_page = max(1, min(int(per_page), 50))
        count_row = await self._db.fetchone(
            "SELECT COUNT(*) AS total FROM schedule_change_history WHERE season_id = ?",
            (season_id,),
        )
        total = int(count_row["total"]) if count_row else 0
        rows = await self._db.fetchall(
            "SELECT * FROM schedule_change_history WHERE season_id = ? "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            (season_id, per_page, (page - 1) * per_page),
        )
        entries: list[ScheduleHistoryRecord] = []
        for row in rows:
            entries.append(await self._history_from_row(row))
        return entries, total

    async def last_undoable(
        self, season_id: int, *, version_id: int | None = None
    ) -> ScheduleHistoryRecord | None:
        resolved = await self._resolve_version_id(self._db, season_id, version_id)
        if resolved is None:
            return None
        row = await self._db.fetchone(
            "SELECT * FROM schedule_change_history "
            "WHERE season_id = ? AND version_id = ? AND undoable = 1 AND undone_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (season_id, resolved),
        )
        return await self._history_from_row(row) if row else None

    @staticmethod
    async def _insert_history(
        tx: Transaction,
        *,
        season_id: int,
        version_id: int | None,
        action: str,
        summary: str,
        changes: list[dict[str, Any]],
        before: dict[str, Any],
        after: dict[str, Any],
        undoable: bool,
        actor_id: int | None,
        matches_count: int | None = None,
    ) -> int:
        return await tx.execute(
            """
            INSERT INTO schedule_change_history (
                season_id, version_id, action, summary, matches_count,
                changes_json, before_json, after_json, undoable, actor_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                season_id,
                version_id,
                action,
                summary,
                len(changes) if matches_count is None else int(matches_count),
                json.dumps(changes, ensure_ascii=False, separators=(",", ":")),
                json.dumps(before, ensure_ascii=False, separators=(",", ":")),
                json.dumps(after, ensure_ascii=False, separators=(",", ":")),
                int(undoable),
                actor_id,
                utc_now().isoformat(),
            ),
        )

    # --- Генерация регулярного этапа ---------------------------------------

    async def _ensure_regeneratable(
        self, executor: Database | Transaction, version_row: Any
    ) -> None:
        matches = await self._load_matches(executor, version_row["id"])
        if any(item.is_protected for item in matches):
            raise InvalidStateError(
                "Повторная генерация запрещена: в расписании уже есть завершённые, "
                "ожидающие результата или отменённые матчи."
            )
        now = datetime.now(UTC)
        if any(item.kickoff_at <= now for item in matches):
            raise InvalidStateError(
                "Повторная генерация возможна только до начала первого матча сезона."
            )

    async def _prepare_regular_plan(
        self,
        executor: Database | Transaction,
        season: SeasonRecord,
        current_row: Any | None,
        start_date: date | None,
    ) -> tuple[RegularSchedulePlan, SeasonSettings, date]:
        if season.status not in OPEN_SEASON_STATUSES:
            raise InvalidStateError(
                "Генерировать или перегенерировать расписание можно только "
                "в черновике или активном сезоне."
            )
        if current_row is not None:
            await self._ensure_regeneratable(executor, current_row)
        start = start_date or season.start_date
        if isinstance(start, datetime) or not isinstance(start, date):
            raise ScheduleError("Некорректная дата старта расписания.")
        participants = await self._load_participants(executor, season.id)
        plan = generate_regular_schedule(participants, season.settings, start)
        return plan, season.settings, start

    async def preview_regular(
        self, season_id: int, *, start_date: date | None = None
    ) -> RegularSchedulePlan:
        season = await self._load_season(self._db, season_id)
        current = await self._fetch_current_version(self._db, season_id)
        plan, _settings, _start = await self._prepare_regular_plan(
            self._db, season, current, start_date
        )
        return plan

    async def generate_regular(
        self,
        season_id: int,
        *,
        actor_id: int,
        start_date: date | None = None,
        note: str = "",
    ) -> ScheduleVersionRecord:
        async with self._db.transaction() as tx:
            season = await self._load_season(tx, season_id)
            current = await self._fetch_current_version(tx, season_id)
            plan, settings, start = await self._prepare_regular_plan(
                tx, season, current, start_date
            )
            if current is not None:
                await tx.execute(
                    "UPDATE schedule_versions SET status = 'archived' WHERE id = ?",
                    (current["id"],),
                )
            max_row = await tx.fetchone(
                "SELECT COALESCE(MAX(version), 0) AS value FROM schedule_versions "
                "WHERE season_id = ?",
                (season_id,),
            )
            next_version = int(max_row["value"]) + 1 if max_row else 1
            now = utc_now().isoformat()
            reserve_json = json.dumps(
                [item.isoformat() for item in settings.reserve_dates], ensure_ascii=False
            )
            version_id = await tx.execute(
                """
                INSERT INTO schedule_versions (
                    season_id, version, status, note, reserve_dates_json, created_by, created_at
                ) VALUES (?, ?, 'current', ?, ?, ?, ?)
                """,
                (season_id, next_version, note.strip(), reserve_json, actor_id, now),
            )
            for generated_round in plan.rounds:
                round_id = await tx.execute(
                    """
                    INSERT INTO schedule_rounds (
                        season_id, version_id, round_number, stage, stage_code, title, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        season_id,
                        version_id,
                        generated_round.round_number,
                        generated_round.stage,
                        generated_round.stage_code,
                        generated_round.title,
                        now,
                    ),
                )
                for item in generated_round.matches:
                    kickoff = compute_kickoff_utc(
                        item.match_date, item.start_time, settings.timezone
                    )
                    deadline = compute_lineup_deadline_utc(
                        kickoff, settings.lineup_deadline_minutes
                    )
                    await tx.execute(
                        """
                        INSERT INTO schedule_matches (
                            season_id, version_id, round_id, round_number, stage, stage_code,
                            match_date, start_time, timezone, kickoff_at, lineup_deadline_at,
                            home_participant_id, away_participant_id,
                            home_club_id, away_club_id, home_label, away_label,
                            home_premium_emoji_id, away_premium_emoji_id,
                            stadium_id, stadium_name, status, tie_id, leg_number,
                            original_date, original_time, created_at, updated_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, NULL, ?, NULL, NULL, ?, ?
                        )
                        """,
                        (
                            season_id,
                            version_id,
                            round_id,
                            item.round_number,
                            item.stage,
                            item.stage_code,
                            item.match_date.isoformat(),
                            item.start_time.strftime("%H:%M"),
                            settings.timezone,
                            kickoff.isoformat(),
                            deadline.isoformat(),
                            item.home_participant_id,
                            item.away_participant_id,
                            item.home_club_id,
                            item.away_club_id,
                            item.home_label,
                            item.away_label,
                            item.home_premium_emoji_id,
                            item.away_premium_emoji_id,
                            item.stadium_id,
                            item.stadium_name,
                            MATCH_STATUS_SCHEDULED,
                            item.leg_number,
                            now,
                            now,
                        ),
                    )
            action = "schedule_regenerated" if current is not None else "schedule_generated"
            verb = "Повторно сгенерирован" if current is not None else "Сгенерирован"
            summary = (
                f"{verb} регулярный этап (версия {next_version}): "
                f"туров {len(plan.rounds)}, матчей {plan.match_count}, "
                f"{format_date(plan.first_date)} — {format_date(plan.last_date)}"
            )
            before: dict[str, Any] = {}
            if current is not None:
                before = {"version_id": current["id"], "version": current["version"]}
            after = {
                "version_id": version_id,
                "version": next_version,
                "rounds": len(plan.rounds),
                "matches": plan.match_count,
                "first_date": plan.first_date.isoformat(),
                "last_date": plan.last_date.isoformat(),
                "start_date": start.isoformat(),
                "reserve_dates": [item.isoformat() for item in settings.reserve_dates],
            }
            await self._insert_history(
                tx,
                season_id=season_id,
                version_id=version_id,
                action=action,
                summary=summary,
                changes=[],
                before=before,
                after=after,
                undoable=False,
                actor_id=actor_id,
                matches_count=plan.match_count,
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action=action,
                entity_type="schedule",
                entity_id=version_id,
                season_id=season_id,
                summary=summary,
                details=after,
            )
        record = await self.get_version(version_id)
        assert record is not None
        return record

    # --- Плей-офф: предпросмотр и генерация ----------------------------------

    async def playoff_plan(
        self,
        season_id: int,
        *,
        reserve_dates: tuple[date, ...] | list[date] = (),
        stage_dates: dict[str, date] | None = None,
    ) -> PlayoffPlan:
        season = await self._load_season(self._db, season_id)
        if season.status not in OPEN_SEASON_STATUSES:
            raise InvalidStateError(
                "Планировать плей-офф можно только в черновике или активном сезоне."
            )
        current = await self._fetch_current_version(self._db, season_id)
        if current is None:
            raise InvalidStateError("Сначала сгенерируйте регулярный этап сезона.")
        version = self._version_record(current)
        regular_rounds = await self.rounds(season_id, version_id=version.id)
        regular_only = [item for item in regular_rounds if item.stage == STAGE_REGULAR]
        if not regular_only:
            raise ScheduleError("В расписании нет регулярного этапа.")
        first_round = max(item.round_number for item in regular_only) + 1
        settings = self._merge_reserve_settings(
            season.settings, version.reserve_dates, reserve_dates
        )
        bracket = build_playoff_bracket(settings, first_round_number=first_round)
        regular_matches = await self.list_matches(
            season_id, version_id=version.id, stage=STAGE_REGULAR
        )
        after = max((item.match_date for item in regular_matches), default=None)
        computed_dates = default_stage_dates(settings, bracket, after=after)
        if stage_dates:
            for stage in bracket.stages:
                candidate = stage_dates.get(stage.code)
                if isinstance(candidate, date) and not isinstance(candidate, datetime):
                    computed_dates[stage.code] = candidate
        stage_dates = computed_dates
        existing = await self.list_matches(season_id, version_id=version.id, stage=STAGE_PLAYOFF)
        return PlayoffPlan(
            season_id=season_id,
            version_id=version.id,
            bracket=bracket,
            stage_dates=stage_dates,
            reserve_dates=settings.reserve_dates,
            settings=settings,
            has_existing=bool(existing),
        )

    async def generate_playoff(
        self,
        season_id: int,
        stage_dates: dict[str, date],
        *,
        actor_id: int,
        reserve_dates: tuple[date, ...] | list[date] = (),
        note: str = "",
    ) -> ScheduleVersionRecord:
        async with self._db.transaction() as tx:
            season = await self._load_season(tx, season_id)
            if season.status not in OPEN_SEASON_STATUSES:
                raise InvalidStateError(
                    "Генерировать плей-офф можно только в черновике или активном сезоне."
                )
            current = await self._fetch_current_version(tx, season_id)
            if current is None:
                raise InvalidStateError("Сначала сгенерируйте регулярный этап сезона.")
            version_id = int(current["id"])
            version = self._version_record(current)
            existing_playoff = [
                item
                for item in await self._load_matches(tx, version_id)
                if item.stage == STAGE_PLAYOFF
            ]
            if any(item.is_protected for item in existing_playoff):
                raise InvalidStateError(
                    "Нельзя перегенерировать плей-офф: есть завершённые, "
                    "ожидающие результата или отменённые матчи."
                )
            if existing_playoff:
                await tx.execute(
                    "DELETE FROM schedule_matches WHERE version_id = ? AND stage = 'playoff'",
                    (version_id,),
                )
                await tx.execute(
                    "DELETE FROM playoff_tie_links WHERE version_id = ?", (version_id,)
                )
                await tx.execute("DELETE FROM playoff_ties WHERE version_id = ?", (version_id,))
                await tx.execute("DELETE FROM playoff_stages WHERE version_id = ?", (version_id,))
                await tx.execute(
                    "DELETE FROM schedule_rounds WHERE version_id = ? AND stage = 'playoff'",
                    (version_id,),
                )
            regular_round_rows = await tx.fetchall(
                "SELECT MAX(round_number) AS max_round FROM schedule_rounds "
                "WHERE version_id = ? AND stage = 'regular'",
                (version_id,),
            )
            max_regular = regular_round_rows[0]["max_round"] if regular_round_rows else None
            if max_regular is None:
                raise ScheduleError("В расписании нет регулярного этапа.")
            first_round = int(max_regular) + 1
            settings = self._merge_reserve_settings(
                season.settings, version.reserve_dates, reserve_dates
            )
            bracket = build_playoff_bracket(settings, first_round_number=first_round)
            plan = generate_playoff_schedule(bracket, settings, stage_dates)
            now = utc_now().isoformat()
            round_ids: dict[int, int] = {}
            for generated_round in plan.rounds:
                round_ids[generated_round.round_number] = await tx.execute(
                    """
                    INSERT INTO schedule_rounds (
                        season_id, version_id, round_number, stage, stage_code, title, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        season_id,
                        version_id,
                        generated_round.round_number,
                        STAGE_PLAYOFF,
                        generated_round.stage_code,
                        generated_round.title,
                        now,
                    ),
                )
            stage_ids: dict[int, int] = {}
            for stage in bracket.stages:
                stage_ids[stage.index] = await tx.execute(
                    """
                    INSERT INTO playoff_stages (
                        season_id, version_id, stage_index, code, title,
                        pairings_count, legs, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        season_id,
                        version_id,
                        stage.index,
                        stage.code,
                        stage.title,
                        stage.pairings_count,
                        stage.legs,
                        now,
                    ),
                )
            tie_ids: dict[tuple[int, int], int] = {}
            for tie in bracket.ties:
                home_source = tie_ids.get(tie.home_source) if tie.home_source else None
                away_source = tie_ids.get(tie.away_source) if tie.away_source else None
                tie_id = await tx.execute(
                    """
                    INSERT INTO playoff_ties (
                        season_id, version_id, stage_id, tie_index, title,
                        home_label, away_label, home_seed, away_seed,
                        home_source_tie_id, away_source_tie_id,
                        home_participant_id, away_participant_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                    """,
                    (
                        season_id,
                        version_id,
                        stage_ids[tie.stage_index],
                        tie.tie_index,
                        tie.title,
                        tie.home_label,
                        tie.away_label,
                        tie.home_seed,
                        tie.away_seed,
                        home_source,
                        away_source,
                        now,
                    ),
                )
                tie_ids[(tie.stage_index, tie.tie_index)] = tie_id
                for side, source in (("home", home_source), ("away", away_source)):
                    if source is not None:
                        await tx.execute(
                            """
                            INSERT INTO playoff_tie_links (
                                season_id, version_id, source_tie_id, target_tie_id,
                                target_side, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (season_id, version_id, source, tie_id, side, now),
                        )
            for generated_round in plan.rounds:
                round_id = round_ids[generated_round.round_number]
                for item in generated_round.matches:
                    kickoff = compute_kickoff_utc(
                        item.match_date, item.start_time, settings.timezone
                    )
                    deadline = compute_lineup_deadline_utc(
                        kickoff, settings.lineup_deadline_minutes
                    )
                    tie_id = tie_ids.get(item.tie_key) if item.tie_key else None
                    await tx.execute(
                        """
                        INSERT INTO schedule_matches (
                            season_id, version_id, round_id, round_number, stage, stage_code,
                            match_date, start_time, timezone, kickoff_at, lineup_deadline_at,
                            home_participant_id, away_participant_id,
                            home_club_id, away_club_id, home_label, away_label,
                            home_premium_emoji_id, away_premium_emoji_id,
                            stadium_id, stadium_name, status, tie_id, leg_number,
                            original_date, original_time, created_at, updated_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL,
                            ?, ?, NULL, NULL, NULL, '', ?, ?, ?, NULL, NULL, ?, ?
                        )
                        """,
                        (
                            season_id,
                            version_id,
                            round_id,
                            item.round_number,
                            item.stage,
                            item.stage_code,
                            item.match_date.isoformat(),
                            item.start_time.strftime("%H:%M"),
                            settings.timezone,
                            kickoff.isoformat(),
                            deadline.isoformat(),
                            item.home_label,
                            item.away_label,
                            MATCH_STATUS_SCHEDULED,
                            tie_id,
                            item.leg_number,
                            now,
                            now,
                        ),
                    )
            reserve_json = json.dumps(
                [item.isoformat() for item in settings.reserve_dates], ensure_ascii=False
            )
            await tx.execute(
                "UPDATE schedule_versions SET reserve_dates_json = ?, note = ? WHERE id = ?",
                (reserve_json, note.strip() or version.note, version_id),
            )
            stage_dates_json = {
                stage.code: stage_dates.get(stage.code, date.today()).isoformat()
                for stage in bracket.stages
            }
            summary = (
                f"Сгенерирован плей-офф (версия {version.version}): "
                f"стадий {len(bracket.stages)}, матчей {plan.match_count}; "
                + ", ".join(
                    f"{stage.title} — {format_date(stage_dates[stage.code])}"
                    for stage in bracket.stages
                    if stage.code in stage_dates
                )
            )
            after = {
                "version_id": version_id,
                "matches": plan.match_count,
                "stages": stage_dates_json,
                "reserve_dates": [item.isoformat() for item in settings.reserve_dates],
            }
            await self._insert_history(
                tx,
                season_id=season_id,
                version_id=version_id,
                action="playoff_generated",
                summary=summary,
                changes=[],
                before={"had_playoff": bool(existing_playoff)},
                after=after,
                undoable=False,
                actor_id=actor_id,
                matches_count=plan.match_count,
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="playoff_generated",
                entity_type="schedule",
                entity_id=version_id,
                season_id=season_id,
                summary=summary,
                details=after,
            )
        record = await self.get_version(version_id)
        assert record is not None
        return record
