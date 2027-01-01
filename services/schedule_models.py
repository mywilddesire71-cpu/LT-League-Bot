"""Доменные модели Phase 03: расписание, матчи, плей-офф, изменения.

Чистые структуры данных без SQLite и aiogram: репозитории и интерфейс
используют их как общий язык.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time

MATCH_STATUS_SCHEDULED = "scheduled"
MATCH_STATUS_POSTPONED = "postponed"
MATCH_STATUS_AWAITING_RESULT = "awaiting_result"
MATCH_STATUS_FINISHED = "finished"
MATCH_STATUS_CANCELLED = "cancelled"

MATCH_STATUSES: tuple[str, ...] = (
    MATCH_STATUS_SCHEDULED,
    MATCH_STATUS_POSTPONED,
    MATCH_STATUS_AWAITING_RESULT,
    MATCH_STATUS_FINISHED,
    MATCH_STATUS_CANCELLED,
)

MATCH_STATUS_LABELS: dict[str, str] = {
    MATCH_STATUS_SCHEDULED: "Запланирован",
    MATCH_STATUS_POSTPONED: "Перенесён",
    MATCH_STATUS_AWAITING_RESULT: "Ожидает результата",
    MATCH_STATUS_FINISHED: "Завершён",
    MATCH_STATUS_CANCELLED: "Отменён",
}

MATCH_STATUS_ICONS: dict[str, str] = {
    MATCH_STATUS_SCHEDULED: "🕒",
    MATCH_STATUS_POSTPONED: "↪️",
    MATCH_STATUS_AWAITING_RESULT: "⏳",
    MATCH_STATUS_FINISHED: "✅",
    MATCH_STATUS_CANCELLED: "🚫",
}

# Статусы, которые массовые операции и переносы не имеют права менять.
PROTECTED_MATCH_STATUSES: frozenset[str] = frozenset(
    {
        MATCH_STATUS_FINISHED,
        MATCH_STATUS_AWAITING_RESULT,
        MATCH_STATUS_CANCELLED,
    }
)

# Статусы, которые считаются «будущими» для обновления клубов/расписания.
EDITABLE_MATCH_STATUSES: frozenset[str] = frozenset(
    {MATCH_STATUS_SCHEDULED, MATCH_STATUS_POSTPONED}
)

STAGE_REGULAR = "regular"
STAGE_PLAYOFF = "playoff"

SCHEDULE_CHANGE_ACTIONS: dict[str, str] = {
    "match_times_swapped": "Обмен временем двух матчей",
    "match_edited": "Ручное изменение матча",
    "match_postponed": "Перенос матча",
    "round_postponed": "Перенос тура",
    "season_shifted": "Сдвиг сезона",
    "season_start_changed": "Изменение даты начала сезона",
    "match_reserve": "Перенос на резервный день",
    "interval_changed": "Изменение интервала матчей",
    "start_time_changed": "Изменение времени начала игрового дня",
    "match_cancelled": "Отмена матча",
    "playoff_participant_assigned": "Заполнение слота плей-офф",
    "participant_withdrawn": "Снятие клуба и отмена матчей",
    "schedule_generated": "Генерация расписания",
    "schedule_regenerated": "Повторная генерация расписания",
    "playoff_generated": "Генерация плей-офф",
    "undo": "Отмена изменения расписания",
}


class ScheduleError(ValueError):
    """Ошибка доменной логики расписания."""


class ScheduleConflictError(ScheduleError):
    """Конфликт расписания (клуб занят, лимит дня, выходной и т.п.)."""


@dataclass(frozen=True, slots=True)
class ScheduleParticipant:
    """Слот участника сезона, участвующий в генерации расписания."""

    id: int
    club_id: int
    short_name: str
    full_name: str
    premium_emoji_id: str | None = None
    stadium_id: int | None = None
    stadium_name: str = ""


@dataclass(frozen=True, slots=True)
class RoundRobinPairing:
    home_participant_id: int
    away_participant_id: int


@dataclass(frozen=True, slots=True)
class RoundRobinRound:
    number: int
    pairings: tuple[RoundRobinPairing, ...]
    bye_participant_id: int | None = None


@dataclass(frozen=True, slots=True)
class GeneratedMatch:
    round_number: int
    stage: str
    stage_code: str
    match_date: date
    start_time: time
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
    tie_key: tuple[int, int] | None = None
    leg_number: int = 0


@dataclass(frozen=True, slots=True)
class GeneratedRound:
    round_number: int
    stage: str
    stage_code: str
    title: str
    matches: tuple[GeneratedMatch, ...]


@dataclass(frozen=True, slots=True)
class RegularSchedulePlan:
    rounds: tuple[GeneratedRound, ...]
    match_count: int
    first_date: date
    last_date: date


@dataclass(frozen=True, slots=True)
class PlannedPlayoffStage:
    index: int
    code: str
    title: str
    pairings_count: int
    legs: int
    round_number: int


@dataclass(frozen=True, slots=True)
class PlannedTie:
    stage_index: int
    tie_index: int
    title: str
    home_label: str
    away_label: str
    home_seed: int | None = None
    away_seed: int | None = None
    home_source: tuple[int, int] | None = None
    away_source: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class PlannedPlayoffMatch:
    stage_index: int
    stage_code: str
    tie_index: int
    leg_number: int
    home_label: str
    away_label: str
    home_seed: int | None
    away_seed: int | None
    home_source: tuple[int, int] | None
    away_source: tuple[int, int] | None


@dataclass(frozen=True, slots=True)
class PlayoffBracket:
    stages: tuple[PlannedPlayoffStage, ...]
    ties: tuple[PlannedTie, ...]
    matches: tuple[PlannedPlayoffMatch, ...]

    @property
    def match_count(self) -> int:
        return len(self.matches)


@dataclass(frozen=True, slots=True)
class PlayoffSchedulePlan:
    rounds: tuple[GeneratedRound, ...]
    match_count: int
    first_date: date
    last_date: date


@dataclass(frozen=True, slots=True)
class MatchChange:
    """Изменение одного матча в предпросмотре операции."""

    match_id: int
    round_number: int
    old_date: date
    old_time: time
    new_date: date
    new_time: time
    home_label: str
    away_label: str
    old_status: str
    new_status: str
    note: str = ""


@dataclass(frozen=True, slots=True)
class ChangePreview:
    """Предпросмотр массового изменения расписания перед подтверждением."""

    action: str
    title: str
    summary: str
    changes: tuple[MatchChange, ...]
    conflicts: tuple[str, ...] = ()
    blocked: tuple[str, ...] = ()
    protected_count: int = 0
    extra: dict[str, object] | None = None

    @property
    def affected_count(self) -> int:
        return len(self.changes)

    @property
    def can_apply(self) -> bool:
        return bool(self.changes or (self.extra or {}).get("season_start_changed")) and not self.conflicts and not self.blocked


def format_match_change(change: MatchChange) -> str:
    """Короткая строка «было → стало» для предпросмотра."""
    old = f"{change.old_date.strftime('%d.%m.%Y')} {change.old_time.strftime('%H:%M')}"
    new = f"{change.new_date.strftime('%d.%m.%Y')} {change.new_time.strftime('%H:%M')}"
    return f"{old} → {new}"


def local_datetime_text(value: datetime, timezone: str) -> str:
    from zoneinfo import ZoneInfo

    return value.astimezone(ZoneInfo(timezone)).strftime("%d.%m.%Y %H:%M")
