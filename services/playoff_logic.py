"""Логика плей-офф Phase 04 поверх существующей сетки Schedule Engine.

Чистые функции: предпросмотр заполнения сетки по итоговым местам регулярки,
подсчёт общего счёта двухматчевых пар и определение победителя. Выездной гол
не применяется: при равенстве по сумме матчей победителя и способ выбирает
администратор. Модуль не меняет БД и не двигает участников сам — продвижение
победителей выполняет репозиторий отдельным подтверждённым действием.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from database.schedule_records import PlayoffTieRecord, ScheduleMatchRecord
from services.result_models import KIND_CANCELLED
from services.standings import StandingRow

METHOD_AGGREGATE = "aggregate"
METHOD_SHOOTOUT = "shootout"
METHOD_ADMIN_DECISION = "admin_decision"
TIE_METHODS: tuple[str, ...] = (METHOD_AGGREGATE, METHOD_SHOOTOUT, METHOD_ADMIN_DECISION)
TIE_METHOD_LABELS: dict[str, str] = {
    METHOD_AGGREGATE: "по сумме двух матчей",
    METHOD_SHOOTOUT: "серия пенальти",
    METHOD_ADMIN_DECISION: "решение администратора",
}


@dataclass(frozen=True, slots=True)
class MatchScore:
    """Подтверждённый результат матча для расчёта пары плей-офф."""

    match_id: int
    home_score: int | None
    away_score: int | None
    kind: str = "normal"


@dataclass(frozen=True, slots=True)
class TieOutcome:
    tie_id: int
    winner_participant_id: int
    method: str
    home_total: int | None = None
    away_total: int | None = None
    note: str = ""


@dataclass(slots=True)
class TieEvaluation:
    tie_id: int
    home_participant_id: int | None
    away_participant_id: int | None
    home_total: int = 0
    away_total: int = 0
    legs_total: int = 0
    legs_finished: int = 0
    decided: bool = False
    winner_participant_id: int | None = None
    loser_participant_id: int | None = None
    method: str | None = None
    needs_decision: bool = False
    pending_reason: str = ""
    leg_lines: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SeedAssignment:
    tie_id: int
    side: str
    seed: int
    participant_id: int
    label: str


@dataclass(slots=True)
class PlayoffPreview:
    assignments: list[SeedAssignment] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unconfirmed_regular: int = 0

    @property
    def ready(self) -> bool:
        return bool(self.assignments) and self.unconfirmed_regular == 0 and not self.warnings


def evaluate_tie(
    tie: PlayoffTieRecord,
    matches: Sequence[ScheduleMatchRecord],
    scores: Mapping[int, MatchScore],
    outcome: TieOutcome | None = None,
) -> TieEvaluation:
    """Считает общий счёт пары и определяет победителя (если он уже известен)."""
    home_pid = tie.home_participant_id
    away_pid = tie.away_participant_id
    evaluation = TieEvaluation(
        tie_id=tie.id,
        home_participant_id=home_pid,
        away_participant_id=away_pid,
        legs_total=len(matches),
    )
    if home_pid is None or away_pid is None:
        evaluation.pending_reason = "Участники пары ещё не определены."
        return evaluation

    lines: list[str] = []
    finished = 0
    for match in sorted(matches, key=lambda item: (item.leg_number, item.id)):
        score = scores.get(match.id)
        leg = match.leg_number or (finished + 1)
        if score is None or score.kind == KIND_CANCELLED or (
            score.home_score is None or score.away_score is None
        ):
            lines.append(f"Матч {leg}: результат не подтверждён")
            continue
        # Голы сопоставляются участникам пары, а не сторонам конкретного матча:
        # во втором матче команды могут поменяться сторонами.
        if match.home_participant_id == home_pid:
            home_goals, away_goals = score.home_score, score.away_score
        elif match.away_participant_id == home_pid:
            home_goals, away_goals = score.away_score, score.home_score
        else:
            lines.append(f"Матч {leg}: участники не совпадают с парой — результат пропущен")
            continue
        finished += 1
        evaluation.home_total += home_goals
        evaluation.away_total += away_goals
        lines.append(f"Матч {leg}: {home_goals}:{away_goals}")
    evaluation.legs_finished = finished
    evaluation.leg_lines = tuple(lines)

    if outcome is not None and outcome.winner_participant_id in (home_pid, away_pid):
        evaluation.decided = True
        evaluation.winner_participant_id = outcome.winner_participant_id
        evaluation.loser_participant_id = (
            away_pid if outcome.winner_participant_id == home_pid else home_pid
        )
        evaluation.method = outcome.method
        return evaluation

    if not matches:
        evaluation.pending_reason = "В паре нет матчей — проверьте сетку плей-офф."
        return evaluation
    if finished < len(matches):
        evaluation.pending_reason = "Ожидаются результаты всех матчей пары."
        return evaluation
    if evaluation.home_total != evaluation.away_total:
        evaluation.decided = True
        evaluation.winner_participant_id = (
            home_pid if evaluation.home_total > evaluation.away_total else away_pid
        )
        evaluation.loser_participant_id = (
            away_pid if evaluation.winner_participant_id == home_pid else home_pid
        )
        evaluation.method = METHOD_AGGREGATE
        return evaluation
    evaluation.needs_decision = True
    evaluation.pending_reason = (
        "Равенство по сумме матчей. Выездной гол не применяется — "
        "выберите победителя и способ вручную."
    )
    return evaluation


def preview_seed_assignments(
    standings: Sequence[StandingRow],
    ties: Sequence[PlayoffTieRecord],
    *,
    unconfirmed_regular: int,
) -> PlayoffPreview:
    """Какие участники будут расставлены по сеяным слотам сетки по итогам регулярки."""
    preview = PlayoffPreview(unconfirmed_regular=max(0, int(unconfirmed_regular)))
    if preview.unconfirmed_regular:
        preview.warnings.append(
            f"В регулярном этапе ещё не подтверждено матчей: {preview.unconfirmed_regular}. "
            "Итоговые места не окончательные — сначала подтвердите все результаты регулярки."
        )
    ordered = sorted(ties, key=lambda item: (item.stage_id, item.tie_index, item.id))
    by_seed = {row.position: row for row in standings}
    for tie in ordered:
        for side in ("home", "away"):
            seed = tie.home_seed if side == "home" else tie.away_seed
            if seed is None:
                continue
            already = tie.home_participant_id if side == "home" else tie.away_participant_id
            if already is not None:
                continue
            row = by_seed.get(seed)
            if row is None:
                preview.warnings.append(
                    f"Пара «{tie.title}»: для места №{seed} нет участника в таблице."
                )
                continue
            preview.assignments.append(
                SeedAssignment(
                    tie_id=tie.id,
                    side=side,
                    seed=seed,
                    participant_id=row.participant_id,
                    label=row.label,
                )
            )
    if not preview.assignments and not preview.unconfirmed_regular:
        preview.warnings.append(
            "Заполнять нечего: все сеяные слоты уже заполнены или сетка не создана."
        )
    return preview


def next_tie_targets(
    ties: Sequence[PlayoffTieRecord],
) -> dict[int, list[tuple[int, str]]]:
    """Куда продвигается победитель пары: {source_tie_id: [(tie_id, side), ...]}."""
    targets: dict[int, list[tuple[int, str]]] = {}
    for tie in ties:
        if tie.home_source_tie_id is not None:
            targets.setdefault(tie.home_source_tie_id, []).append((tie.id, "home"))
        if tie.away_source_tie_id is not None:
            targets.setdefault(tie.away_source_tie_id, []).append((tie.id, "away"))
    return targets


__all__ = [
    "METHOD_ADMIN_DECISION",
    "METHOD_AGGREGATE",
    "METHOD_SHOOTOUT",
    "TIE_METHODS",
    "TIE_METHOD_LABELS",
    "MatchScore",
    "PlayoffPreview",
    "SeedAssignment",
    "TieEvaluation",
    "TieOutcome",
    "evaluate_tie",
    "next_tie_targets",
    "preview_seed_assignments",
]
