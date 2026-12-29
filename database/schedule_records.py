"""Записи и вспомогательные структуры Phase 03 (без SQLite-запросов).

Отдельный модуль, чтобы репозитории расписания и интеграции с клубами
использовали одни и те же типы без циклических импортов.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

from services.schedule_models import (
    EDITABLE_MATCH_STATUSES,
    MATCH_STATUS_ICONS,
    MATCH_STATUS_LABELS,
    PROTECTED_MATCH_STATUSES,
    STAGE_PLAYOFF,
)


def parse_iso_date(raw: str | None, *, field: str = "дата") -> date | None:
    if raw is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"Повреждена {field}: {raw!r}.") from exc


def parse_hhmm(raw: str | None, *, field: str = "время") -> time | None:
    if raw is None:
        return None
    try:
        hours, minutes = raw.split(":")
        return time(int(hours), int(minutes))
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"Повреждено {field}: {raw!r}.") from exc


@dataclass(frozen=True, slots=True)
class ScheduleVersionRecord:
    id: int
    season_id: int
    version: int
    status: str
    note: str
    reserve_dates: tuple[date, ...]
    created_by: int
    created_at: datetime

    @property
    def is_current(self) -> bool:
        return self.status == "current"


@dataclass(frozen=True, slots=True)
class ScheduleRoundRecord:
    id: int
    season_id: int
    version_id: int
    round_number: int
    stage: str
    stage_code: str
    title: str
    created_at: datetime
    matches_count: int = 0
    first_date: date | None = None
    last_date: date | None = None

    @property
    def is_playoff(self) -> bool:
        return self.stage == STAGE_PLAYOFF

    @property
    def date_range_text(self) -> str:
        if self.first_date is None:
            return "даты не назначены"
        if self.last_date is None or self.last_date == self.first_date:
            return self.first_date.strftime("%d.%m.%Y")
        return f"{self.first_date.strftime('%d.%m.%Y')} — {self.last_date.strftime('%d.%m.%Y')}"


@dataclass(frozen=True, slots=True)
class ScheduleMatchRecord:
    id: int
    season_id: int
    version_id: int
    round_id: int
    round_number: int
    stage: str
    stage_code: str
    match_date: date
    start_time: time
    timezone: str
    kickoff_at: datetime
    lineup_deadline_at: datetime
    home_participant_id: int | None
    away_participant_id: int | None
    home_club_id: int | None
    away_club_id: int | None
    home_label: str
    away_label: str
    home_premium_emoji_id: str | None
    away_premium_emoji_id: str | None
    stadium_id: int | None
    stadium_name: str
    status: str
    tie_id: int | None
    leg_number: int
    original_date: date | None
    original_time: time | None
    created_at: datetime
    updated_at: datetime

    @property
    def status_label(self) -> str:
        return MATCH_STATUS_LABELS.get(self.status, self.status)

    @property
    def status_icon(self) -> str:
        return MATCH_STATUS_ICONS.get(self.status, "•")

    @property
    def is_protected(self) -> bool:
        return self.status in PROTECTED_MATCH_STATUSES

    @property
    def is_editable(self) -> bool:
        return self.status in EDITABLE_MATCH_STATUSES

    @property
    def is_playoff(self) -> bool:
        return self.stage == STAGE_PLAYOFF

    def involves_participant(self, participant_id: int) -> bool:
        return participant_id in (self.home_participant_id, self.away_participant_id)

    def involves_club(self, club_id: int) -> bool:
        return club_id in (self.home_club_id, self.away_club_id)


@dataclass(frozen=True, slots=True)
class PlayoffStageRecord:
    id: int
    season_id: int
    version_id: int
    stage_index: int
    code: str
    title: str
    pairings_count: int
    legs: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PlayoffTieRecord:
    id: int
    season_id: int
    version_id: int
    stage_id: int
    tie_index: int
    title: str
    home_label: str
    away_label: str
    home_seed: int | None
    away_seed: int | None
    home_source_tie_id: int | None
    away_source_tie_id: int | None
    home_participant_id: int | None
    away_participant_id: int | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ScheduleHistoryRecord:
    id: int
    season_id: int
    version_id: int | None
    action: str
    summary: str
    matches_count: int
    changes: tuple[dict[str, Any], ...]
    before: dict[str, Any]
    after: dict[str, Any]
    undoable: bool
    undone_at: datetime | None
    undone_by: int | None
    actor_id: int | None
    created_at: datetime

    @property
    def is_undone(self) -> bool:
        return self.undone_at is not None


@dataclass(frozen=True, slots=True)
class ScheduleOverview:
    version: ScheduleVersionRecord | None
    rounds_count: int
    regular_rounds: int
    playoff_rounds: int
    matches_count: int
    regular_matches: int
    playoff_matches: int
    first_date: date | None
    last_date: date | None
    status_counts: dict[str, int]
    next_match: ScheduleMatchRecord | None
    playoff_stages_count: int


def match_from_row(row: Any) -> ScheduleMatchRecord:
    """Собирает ScheduleMatchRecord из строки schedule_matches."""
    match_date = parse_iso_date(row["match_date"], field="дата матча")
    start_time = parse_hhmm(row["start_time"], field="время матча")
    assert match_date is not None and start_time is not None
    return ScheduleMatchRecord(
        id=row["id"],
        season_id=row["season_id"],
        version_id=row["version_id"],
        round_id=row["round_id"],
        round_number=row["round_number"],
        stage=row["stage"],
        stage_code=row["stage_code"],
        match_date=match_date,
        start_time=start_time,
        timezone=row["timezone"],
        kickoff_at=_dt(row["kickoff_at"]),
        lineup_deadline_at=_dt(row["lineup_deadline_at"]),
        home_participant_id=row["home_participant_id"],
        away_participant_id=row["away_participant_id"],
        home_club_id=row["home_club_id"],
        away_club_id=row["away_club_id"],
        home_label=row["home_label"],
        away_label=row["away_label"],
        home_premium_emoji_id=row["home_premium_emoji_id"],
        away_premium_emoji_id=row["away_premium_emoji_id"],
        stadium_id=row["stadium_id"],
        stadium_name=row["stadium_name"],
        status=row["status"],
        tie_id=row["tie_id"],
        leg_number=row["leg_number"],
        original_date=parse_iso_date(row["original_date"], field="исходная дата матча"),
        original_time=parse_hhmm(row["original_time"], field="исходное время матча"),
        created_at=_dt(row["created_at"]),
        updated_at=_dt(row["updated_at"]),
    )


def _dt(raw: str) -> datetime:
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        from datetime import UTC

        value = value.replace(tzinfo=UTC)
    return value


def snapshot_match(match: ScheduleMatchRecord) -> dict[str, Any]:
    """Снимок изменяемых полей матча для истории и отмены."""
    return {
        "id": match.id,
        "match_date": match.match_date.isoformat(),
        "start_time": match.start_time.strftime("%H:%M"),
        "timezone": match.timezone,
        "kickoff_at": match.kickoff_at.isoformat(),
        "lineup_deadline_at": match.lineup_deadline_at.isoformat(),
        "home_participant_id": match.home_participant_id,
        "away_participant_id": match.away_participant_id,
        "home_club_id": match.home_club_id,
        "away_club_id": match.away_club_id,
        "home_label": match.home_label,
        "away_label": match.away_label,
        "home_premium_emoji_id": match.home_premium_emoji_id,
        "away_premium_emoji_id": match.away_premium_emoji_id,
        "stadium_id": match.stadium_id,
        "stadium_name": match.stadium_name,
        "status": match.status,
        "original_date": match.original_date.isoformat() if match.original_date else None,
        "original_time": (
            match.original_time.strftime("%H:%M") if match.original_time else None
        ),
    }
