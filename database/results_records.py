"""Записи Phase 04: результаты матчей, черновики, OCR, публикации, плей-офф.

Отдельный модуль без SQL-запросов, чтобы сервисы (посты, таблица, плей-офф)
могли использовать типы без циклических импортов.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any

from database.schedule_records import PlayoffTieRecord, ScheduleMatchRecord
from services.playoff_logic import MatchScore
from services.standings import (
    ReplacementEvent,
    StandingMatch,
    StandingParticipant,
    StandingRow,
)


def _dt(raw: Any) -> datetime:
    value = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(str(raw))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        value = json.loads(str(raw))
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return value if isinstance(value, list) else []


@dataclass(frozen=True, slots=True)
class MatchFacts:
    """Всё, что нужно OCR (команды/алиасы), постам и таблице по одному матчу."""

    match_id: int
    season_id: int
    version_id: int
    round_id: int
    round_number: int
    round_title: str
    stage: str
    stage_code: str
    match_date: date
    start_time: time
    status: str
    stadium_name: str
    stadium_city: str
    home_participant_id: int | None
    away_participant_id: int | None
    home_club_id: int | None
    away_club_id: int | None
    home_label: str
    away_label: str
    home_full_name: str
    away_full_name: str
    home_flag: str
    away_flag: str
    home_premium_emoji_id: str | None
    away_premium_emoji_id: str | None
    home_tokens: tuple[str, ...] = ()
    away_tokens: tuple[str, ...] = ()
    stadium_country_code: str = ""

    @property
    def is_playoff(self) -> bool:
        return self.stage == "playoff"


@dataclass(frozen=True, slots=True)
class MatchResultRecord:
    id: int
    season_id: int
    match_id: int
    kind: str
    source: str
    home_score: int | None
    away_score: int | None
    home_participant_id: int | None
    away_participant_id: int | None
    home_club_id: int | None
    away_club_id: int | None
    has_ocr: bool
    confirmed_by: int
    confirmed_at: datetime
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ResultHalfRecord:
    half: int
    home_score: int
    away_score: int
    left_side: str | None
    left_abbreviation: str = ""
    right_abbreviation: str = ""


@dataclass(frozen=True, slots=True)
class TeamStatsRecord:
    half: int
    side: str
    possession: float | None = None
    shots: int | None = None
    shots_on_target: int | None = None
    mvp_name: str = ""


@dataclass(frozen=True, slots=True)
class PlayerStatsRecord:
    id: int
    player_key: str
    nickname: str
    team_side: str
    position: str
    goals: int
    assists: int
    saves: int
    sort_order: int


@dataclass(frozen=True, slots=True)
class PlayerHalfStatsRecord:
    player_key: str
    half: int
    nickname: str
    team_side: str | None
    source_side: str
    goals: int | None
    assists: int | None
    saves: int | None
    confidence: float | None


@dataclass(frozen=True, slots=True)
class LineupRecord:
    team_side: str
    player_key: str
    nickname: str
    position: str
    half_from: int
    half_to: int
    starting: bool
    sort_order: int


@dataclass(frozen=True, slots=True)
class SubstitutionRecord:
    team_side: str
    half: int
    player_out: str
    player_in: str
    position: str = ""
    note: str = ""


@dataclass(frozen=True, slots=True)
class ResultOcrRecord:
    half: int
    source_kind: str
    file_id: str
    file_unique_id: str
    file_name: str
    mime_type: str
    file_size: int
    engine: str
    duration_ms: int
    raw: dict[str, Any] = field(default_factory=dict)
    parsed: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ResultBundle:
    result: MatchResultRecord
    halves: tuple[ResultHalfRecord, ...] = ()
    team_stats: tuple[TeamStatsRecord, ...] = ()
    players: tuple[PlayerStatsRecord, ...] = ()
    player_halves: tuple[PlayerHalfStatsRecord, ...] = ()
    lineups: tuple[LineupRecord, ...] = ()
    substitutions: tuple[SubstitutionRecord, ...] = ()
    ocr: tuple[ResultOcrRecord, ...] = ()
    ratings: dict[str, Any] = field(default_factory=dict)

    def team_stat(self, half: int, side: str) -> TeamStatsRecord | None:
        for item in self.team_stats:
            if item.half == half and item.side == side:
                return item
        return None

    def players_for(self, side: str) -> list[PlayerStatsRecord]:
        return [item for item in self.players if item.team_side == side]


@dataclass(frozen=True, slots=True)
class DraftRecord:
    id: int
    season_id: int
    match_id: int
    source: str
    edit_result_id: int | None
    payload: dict[str, Any]
    revision: int
    created_by: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class DraftOcrRecord:
    half: int
    source_kind: str
    file_id: str
    file_unique_id: str
    file_name: str
    mime_type: str
    file_size: int
    engine: str
    duration_ms: int
    raw: dict[str, Any] = field(default_factory=dict)
    parsed: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ResultHistoryRecord:
    id: int
    result_id: int | None
    season_id: int
    match_id: int
    action: str
    summary: str
    before: dict[str, Any] = field(default_factory=dict)
    after: dict[str, Any] = field(default_factory=dict)
    actor_id: int | None = None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ResultPublicationRecord:
    result_id: int
    publication_type: str
    channel_id: str
    method: str
    status: str
    message_id: int | None = None
    publication_attempt_id: int | None = None
    error: str | None = None
    updated_by: int | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PlayoffTieOutcomeRecord:
    id: int
    season_id: int
    version_id: int
    tie_id: int
    winner_participant_id: int
    loser_participant_id: int | None
    method: str
    home_total: int | None
    away_total: int | None
    note: str
    confirmed_by: int
    confirmed_at: datetime


@dataclass(frozen=True, slots=True)
class PlayoffState:
    """Снимок пар плей-офф текущей версии: матчи, результаты, исходы, таблица."""

    season_id: int
    version_id: int | None = None
    ties: tuple[PlayoffTieRecord, ...] = ()
    matches_by_tie: dict[int, tuple[ScheduleMatchRecord, ...]] = field(default_factory=dict)
    scores_by_match: dict[int, MatchScore] = field(default_factory=dict)
    outcomes: dict[int, PlayoffTieOutcomeRecord] = field(default_factory=dict)
    standings: tuple[StandingRow, ...] = ()
    unconfirmed_regular: int = 0


@dataclass(frozen=True, slots=True)
class SeasonStandingsData:
    season_id: int
    participants: tuple[StandingParticipant, ...] = ()
    matches: tuple[StandingMatch, ...] = ()
    replacements: tuple[ReplacementEvent, ...] = ()
    total_regular_matches: int = 0
    unconfirmed_regular: int = 0
    last_regular_round: int = 0
    version_id: int | None = None


__all__ = [
    "DraftOcrRecord",
    "DraftRecord",
    "LineupRecord",
    "MatchFacts",
    "MatchResultRecord",
    "PlayoffTieOutcomeRecord",
    "PlayerHalfStatsRecord",
    "PlayerStatsRecord",
    "PlayoffState",
    "ResultBundle",
    "ResultHalfRecord",
    "ResultHistoryRecord",
    "ResultOcrRecord",
    "ResultPublicationRecord",
    "SeasonStandingsData",
    "SubstitutionRecord",
    "TeamStatsRecord",
    "_dt",
    "_json_dict",
    "_json_list",
]
