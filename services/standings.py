"""Турнирная таблица Phase 04: чистый расчёт по подтверждённым результатам.

Модуль не зависит от SQLite и Telegram: репозиторий передаёт сюда участников,
матчи регулярного этапа с подтверждёнными результатами и события замен клубов.
Очки начисляются по настройкам сезона (победа/ничья/поражение), учитываются
только регулярный этап и подтверждённые результаты; плей-офф в таблицу не входит.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from services.league_models import SeasonSettings
from services.result_models import KIND_CANCELLED

STAGE_REGULAR = "regular"

DEFAULT_CRITERIA: tuple[str, ...] = ("points", "goal_diff", "goals_for")
CRITERIA_LABELS: dict[str, str] = {
    "points": "очки",
    "goal_diff": "разница мячей",
    "goals_for": "забитые мячи",
    "goals_against": "пропущенные мячи",
    "wins": "победы",
    "club": "название клуба",
}
# Порядок перебора кнопкой «Сортировка»: основной критерий всегда очки.
CRITERIA_OPTIONS: tuple[tuple[str, ...], ...] = (
    ("points", "goal_diff", "goals_for"),
    ("points", "goal_diff", "wins"),
    ("points", "goals_for", "goal_diff"),
    ("points", "wins", "goal_diff", "goals_for"),
    ("points", "goals_against", "goals_for"),
    ("points", "club"),
)
ALLOWED_CRITERIA: frozenset[str] = frozenset(CRITERIA_LABELS)


class StandingsError(ValueError):
    """Некорректные параметры расчёта таблицы."""


@dataclass(frozen=True, slots=True)
class StandingParticipant:
    participant_id: int
    club_id: int
    label: str
    short_label: str = ""
    flag: str = ""
    premium_emoji_id: str | None = None


@dataclass(frozen=True, slots=True)
class StandingMatch:
    """Матч регулярного этапа с подтверждённым результатом (или None, если его нет)."""

    match_id: int
    round_number: int
    stage: str
    home_participant_id: int | None
    away_participant_id: int | None
    home_score: int | None
    away_score: int | None
    kind: str = "normal"
    confirmed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ReplacementEvent:
    """Замена клуба в слоте участника (наследование результатов/очков)."""

    participant_id: int
    old_club_id: int
    new_club_id: int
    inherit_points: bool
    inherit_results: bool
    created_at: datetime


@dataclass(slots=True)
class StandingRow:
    position: int
    participant_id: int
    club_id: int
    label: str
    short_label: str
    flag: str
    premium_emoji_id: str | None
    played: int = 0
    wins: int = 0
    draws: int = 0
    losses: int = 0
    goals_for: int = 0
    goals_against: int = 0
    points: int = 0

    @property
    def goal_diff(self) -> int:
        return self.goals_for - self.goals_against


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def normalize_criteria(raw: Iterable[str] | str) -> tuple[str, ...]:
    """Проверяет критерии сортировки; пустой список заменяется значениями по умолчанию."""
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",")]
    else:
        items = [str(part).strip() for part in raw]
    cleaned = [item for item in items if item]
    if not cleaned:
        return DEFAULT_CRITERIA
    unknown = [item for item in cleaned if item not in ALLOWED_CRITERIA]
    if unknown:
        raise StandingsError(
            f"Неизвестный критерий сортировки: {', '.join(unknown)}. "
            f"Допустимо: {', '.join(CRITERIA_LABELS)}."
        )
    if len(set(cleaned)) != len(cleaned):
        raise StandingsError("Критерии сортировки не должны повторяться.")
    return tuple(cleaned)


def next_criteria(current: Sequence[str]) -> tuple[str, ...]:
    """Следующий набор критериев по кругу (для кнопки «Сортировка»)."""
    normalized = normalize_criteria(current)
    try:
        index = CRITERIA_OPTIONS.index(normalized)
    except ValueError:
        return CRITERIA_OPTIONS[0]
    return CRITERIA_OPTIONS[(index + 1) % len(CRITERIA_OPTIONS)]


def criteria_title(criteria: Sequence[str]) -> str:
    items = normalize_criteria(criteria)
    return " → ".join(CRITERIA_LABELS[item] for item in items)


def _side_points(
    *, scored: int, conceded: int, settings: SeasonSettings
) -> tuple[int, int]:
    """Возвращает (очки, исход 1/0/-1) для команды по счёту матча."""
    if scored > conceded:
        return settings.points_win, 1
    if scored == conceded:
        return settings.points_draw, 0
    return settings.points_loss, -1


def _replacement_effects(
    replacements_by_participant: Mapping[int, Sequence[ReplacementEvent]],
    participant_id: int,
    confirmed_at: datetime | None,
) -> tuple[bool, bool]:
    """Учитывается ли результат и его очки после последующих замен клуба.

    Результат, подтверждённый до замены клуба в слоте:
    - не учитывается новым клубом, если хотя бы одна последующая замена имеет
      `inherit_results=False`;
    - учитывается в статистике, но без очков, если результаты наследуются, а
      `inherit_points=False`.
    """
    events = replacements_by_participant.get(participant_id) or ()
    if not events or confirmed_at is None:
        return True, True
    moment = _aware(confirmed_at)
    counts = True
    points_counted = True
    for event in events:
        if _aware(event.created_at) <= moment:
            continue
        if not event.inherit_results:
            counts = False
            points_counted = False
            break
        if not event.inherit_points:
            points_counted = False
    return counts, points_counted


def compute_standings(
    participants: Sequence[StandingParticipant],
    matches: Sequence[StandingMatch],
    *,
    settings: SeasonSettings,
    through_round: int | None = None,
    criteria: Sequence[str] = DEFAULT_CRITERIA,
    replacements: Sequence[ReplacementEvent] = (),
) -> list[StandingRow]:
    """Считает турнирную таблицу по подтверждённым результатам регулярки.

    `through_round=None` — все подтверждённые результаты (текущая таблица);
    иначе учитываются только туры с номером <= `through_round`.
    Отменённые матчи и матчи плей-офф не входят в таблицу. Одинаковое начисление
    очков невозможно: каждый подтверждённый результат учитывается один раз.
    """
    order = normalize_criteria(criteria)
    if through_round is not None and through_round < 0:
        raise StandingsError("Номер тура не может быть отрицательным.")

    by_participant: dict[int, StandingParticipant] = {}
    rows: dict[int, StandingRow] = {}
    for participant in participants:
        if participant.participant_id in by_participant:
            continue
        by_participant[participant.participant_id] = participant
        rows[participant.participant_id] = StandingRow(
            position=0,
            participant_id=participant.participant_id,
            club_id=participant.club_id,
            label=participant.label,
            short_label=participant.short_label or participant.label,
            flag=participant.flag,
            premium_emoji_id=participant.premium_emoji_id,
        )

    replacements_by_participant: dict[int, list[ReplacementEvent]] = {}
    for event in sorted(replacements, key=lambda item: _aware(item.created_at)):
        replacements_by_participant.setdefault(event.participant_id, []).append(event)

    for match in matches:
        if match.stage and match.stage != STAGE_REGULAR:
            continue
        if through_round is not None and match.round_number > through_round:
            continue
        if match.kind == KIND_CANCELLED:
            continue
        if match.home_score is None or match.away_score is None:
            continue  # результат ещё не подтверждён
        home_id, away_id = match.home_participant_id, match.away_participant_id
        if home_id is None or away_id is None:
            continue
        if home_id not in rows or away_id not in rows or home_id == away_id:
            continue
        for side_id, _other_id, scored, conceded in (
            (home_id, away_id, match.home_score, match.away_score),
            (away_id, home_id, match.away_score, match.home_score),
        ):
            counts, points_counted = _replacement_effects(
                replacements_by_participant, side_id, match.confirmed_at
            )
            if not counts:
                continue
            row = rows[side_id]
            row.played += 1
            row.goals_for += scored
            row.goals_against += conceded
            points, outcome = _side_points(scored=scored, conceded=conceded, settings=settings)
            if outcome > 0:
                row.wins += 1
            elif outcome == 0:
                row.draws += 1
            else:
                row.losses += 1
            if points_counted:
                row.points += points

    def sort_key(row: StandingRow) -> tuple[Any, ...]:
        parts: list[Any] = []
        for name in order:
            if name == "points":
                parts.append(-row.points)
            elif name == "goal_diff":
                parts.append(-row.goal_diff)
            elif name == "goals_for":
                parts.append(-row.goals_for)
            elif name == "goals_against":
                parts.append(row.goals_against)
            elif name == "wins":
                parts.append(-row.wins)
            elif name == "club":
                parts.append(row.label.casefold())
        parts.append(row.label.casefold())
        parts.append(row.participant_id)
        return tuple(parts)

    ordered = sorted(rows.values(), key=sort_key)
    for index, row in enumerate(ordered, start=1):
        row.position = index
    return ordered


def format_goal_diff(value: int) -> str:
    if value > 0:
        return f"+{value}"
    return str(value)


STANDINGS_ZONE_EMOJI = {"green": "🟩", "yellow": "🟨", "red": "🟥", "blue": "🟦", "purple": "🟪"}


@dataclass(frozen=True, slots=True)
class StandingsZone:
    color: str
    through_position: int
    label: str


def standings_zones(settings: SeasonSettings) -> tuple[StandingsZone, ...]:
    """Direct seeds enter the latest stage first. The remaining seeds enter stage one."""
    titles = {"qualifying": "квалификация", "quarterfinal": "четвертьфиналы",
              "semifinal": "полуфиналы", "final": "финал"}
    stages = settings.playoff_stages
    direct = [stage for stage in reversed(stages[1:]) if stage.byes]
    zones = []
    boundary = 0
    for color, stage in zip(("green", "blue", "purple"), direct, strict=False):
        boundary += stage.byes
        zones.append(StandingsZone(color, boundary, f"Плей-офф, {titles.get(stage.code, stage.title.lower())}"))
    opening = stages[0]
    zones.append(StandingsZone("yellow", settings.playoff_teams,
                                f"Плей-офф, {titles.get(opening.code, opening.title.lower())}"))
    if settings.playoff_teams < settings.clubs_count:
        zones.append(StandingsZone("red", settings.clubs_count, "Вылет"))
    return tuple(zones)


def zone_for_position(position: int, settings: SeasonSettings) -> str:
    """Цветовая зона таблицы: green (прямой выход), yellow (плей-офф), red (вылет)."""
    stages = settings.playoff_stages
    direct = sum(stage.byes for stage in stages[1:]) if len(stages) > 1 else 0
    # Если прямых путёвок нет, зелёными считаем всех участников плей-офф.
    if direct == 0:
        return "yellow" if position <= settings.playoff_teams else "red"
    if position <= direct:
        return "green"
    if position <= settings.playoff_teams:
        return "yellow"
    return "red"


__all__ = [
    "ALLOWED_CRITERIA",
    "CRITERIA_LABELS",
    "CRITERIA_OPTIONS",
    "DEFAULT_CRITERIA",
    "ReplacementEvent",
    "StandingMatch",
    "StandingParticipant",
    "StandingRow",
    "StandingsError",
    "compute_standings",
    "criteria_title",
    "format_goal_diff",
    "next_criteria",
    "normalize_criteria",
    "zone_for_position",
]
