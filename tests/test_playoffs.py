"""Тесты логики плей-офф Phase 04: чистая логика и интеграция с репозиторием."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from database.db import Database
from database.league_repositories import InvalidStateError, LeagueDataError, NotFoundError
from database.results_repositories import ResultsRepository
from database.schedule_records import PlayoffTieRecord
from services.league_models import PlayoffStage, SeasonSettings
from services.playoff_logic import (
    METHOD_ADMIN_DECISION,
    METHOD_AGGREGATE,
    METHOD_SHOOTOUT,
    TIE_METHOD_LABELS,
    TIE_METHODS,
    MatchScore,
    TieOutcome,
    evaluate_tie,
    next_tie_targets,
    preview_seed_assignments,
)
from services.result_models import (
    KIND_CANCELLED,
    KIND_TECH_AWAY_LOSS,
    KIND_TECH_HOME_LOSS,
    new_draft_payload,
)
from services.standings import StandingRow
from tests.fakes import ADMIN_ID
from tests.test_schedule_repositories import make_standard_season

ACTOR = ADMIN_ID
T0 = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)

SIX_CLUB_SETTINGS = SeasonSettings(
    clubs_count=6,
    regular_rounds=1,
    playoff_teams=4,
    playoff_stages=(
        PlayoffStage(code="semifinal", title="Полуфинал", matches=2, byes=0),
        PlayoffStage(code="final", title="Финал", matches=1, byes=0),
    ),
)


def make_tie(
    tie_id: int,
    *,
    stage_id: int = 10,
    tie_index: int = 0,
    title: str = "Пара",
    home_seed: int | None = None,
    away_seed: int | None = None,
    home_source_tie_id: int | None = None,
    away_source_tie_id: int | None = None,
    home_participant_id: int | None = None,
    away_participant_id: int | None = None,
) -> PlayoffTieRecord:
    return PlayoffTieRecord(
        id=tie_id,
        season_id=1,
        version_id=1,
        stage_id=stage_id,
        tie_index=tie_index,
        title=title,
        home_label="Хозяева",
        away_label="Гости",
        home_seed=home_seed,
        away_seed=away_seed,
        home_source_tie_id=home_source_tie_id,
        away_source_tie_id=away_source_tie_id,
        home_participant_id=home_participant_id,
        away_participant_id=away_participant_id,
        created_at=T0,
    )


def make_leg(
    match_id: int,
    *,
    leg_number: int | None,
    home_participant_id: int | None,
    away_participant_id: int | None,
):
    return SimpleNamespace(
        id=match_id,
        leg_number=leg_number,
        home_participant_id=home_participant_id,
        away_participant_id=away_participant_id,
    )


def make_rows(count: int = 10) -> list[StandingRow]:
    return [
        StandingRow(
            position=position,
            participant_id=100 + position,
            club_id=200 + position,
            label=f"Клуб {position}",
            short_label=f"К{position}",
            flag="",
            premium_emoji_id=None,
            played=3,
            wins=2,
            draws=1,
            losses=0,
            goals_for=6,
            goals_against=2,
            points=7,
        )
        for position in range(1, count + 1)
    ]


def standard_six_team_ties() -> list[PlayoffTieRecord]:
    """Сетка 6 команд: 3–6, 4–5, затем победитель 4–5 против 1-го, 3–6 против 2-го."""
    return [
        make_tie(1, stage_id=10, tie_index=0, title="1/4, пара 1", home_seed=3, away_seed=6),
        make_tie(2, stage_id=10, tie_index=1, title="1/4, пара 2", home_seed=4, away_seed=5),
        make_tie(
            3,
            stage_id=20,
            tie_index=0,
            title="1/2, пара 1",
            home_seed=1,
            away_source_tie_id=2,
        ),
        make_tie(
            4,
            stage_id=20,
            tie_index=1,
            title="1/2, пара 2",
            home_seed=2,
            away_source_tie_id=1,
        ),
        make_tie(
            5,
            stage_id=30,
            tie_index=0,
            title="Финал",
            home_source_tie_id=3,
            away_source_tie_id=4,
        ),
    ]


# --- Чистая логика: предпросмотр сетки ------------------------------------------


def test_preview_seed_assignments_standard_six_team_format() -> None:
    rows = make_rows(10)
    preview = preview_seed_assignments(rows, standard_six_team_ties(), unconfirmed_regular=0)
    assert preview.warnings == []
    assert preview.unconfirmed_regular == 0
    assert preview.ready is True
    assert [
        (item.tie_id, item.side, item.seed, item.participant_id, item.label)
        for item in preview.assignments
    ] == [
        (1, "home", 3, 103, "Клуб 3"),
        (1, "away", 6, 106, "Клуб 6"),
        (2, "home", 4, 104, "Клуб 4"),
        (2, "away", 5, 105, "Клуб 5"),
        (3, "home", 1, 101, "Клуб 1"),
        (4, "home", 2, 102, "Клуб 2"),
    ]


def test_preview_seed_assignments_orders_ties_fills_only_empty_slots() -> None:
    rows = make_rows(6)
    ties = list(reversed(standard_six_team_ties()))
    ties[4] = make_tie(1, stage_id=10, tie_index=0, title="1/4, пара 1", home_seed=3, away_seed=6)
    # Заполненные слоты не попадают в список назначений.
    ties[3] = make_tie(
        2,
        stage_id=10,
        tie_index=1,
        title="1/4, пара 2",
        home_seed=4,
        away_seed=5,
        home_participant_id=104,
        away_participant_id=105,
    )
    ties[1] = make_tie(
        4,
        stage_id=20,
        tie_index=1,
        title="1/2, пара 2",
        home_seed=2,
        away_source_tie_id=1,
        home_participant_id=102,
    )
    preview = preview_seed_assignments(rows, ties, unconfirmed_regular=0)
    assert [(item.tie_id, item.side, item.seed) for item in preview.assignments] == [
        (1, "home", 3),
        (1, "away", 6),
        (3, "home", 1),
    ]
    assert preview.warnings == []
    assert preview.ready is True

    # Все сеяные слоты заполнены — заполнять нечего.
    filled = [
        replace(
            tie,
            home_participant_id=999 if tie.home_seed is not None else None,
            away_participant_id=998 if tie.away_seed is not None else None,
        )
        for tie in standard_six_team_ties()
    ]
    empty_preview = preview_seed_assignments(rows, filled, unconfirmed_regular=0)
    assert empty_preview.assignments == []
    assert empty_preview.warnings == [
        "Заполнять нечего: все сеяные слоты уже заполнены или сетка не создана."
    ]
    assert empty_preview.ready is False


def test_preview_seed_assignments_warnings_unconfirmed_and_missing_seed() -> None:
    rows = make_rows(4)
    preview = preview_seed_assignments(rows, standard_six_team_ties(), unconfirmed_regular=3)
    assert preview.unconfirmed_regular == 3
    assert preview.ready is False
    assert any("не подтверждено матчей: 3" in item for item in preview.warnings)
    assert any("Итоговые места не окончательные" in item for item in preview.warnings)
    # Предупреждение о местах 5–6, которых нет в таблице из 4 строк.
    assert any("Пара «1/4, пара 1»: для места №6 нет участника в таблице." in item for item in preview.warnings)
    assert any("Пара «1/4, пара 2»: для места №5 нет участника в таблице." in item for item in preview.warnings)
    seeds = {item.seed for item in preview.assignments}
    assert seeds == {1, 2, 3, 4}

    # Без сетки: нечего заполнять.
    none = preview_seed_assignments(rows, [], unconfirmed_regular=0)
    assert none.assignments == []
    assert none.ready is False
    assert any("Заполнять нечего" in item for item in none.warnings)
    # Отрицательное число неподтверждённых матчей нормализуется к нулю.
    clamped = preview_seed_assignments([], [], unconfirmed_regular=-5)
    assert clamped.unconfirmed_regular == 0


# --- Чистая логика: оценка пары -----------------------------------------------------


def test_evaluate_tie_two_legs_aggregate_with_swapped_sides() -> None:
    tie = make_tie(1, home_participant_id=11, away_participant_id=22)
    leg1 = make_leg(101, leg_number=1, home_participant_id=11, away_participant_id=22)
    leg2 = make_leg(102, leg_number=2, home_participant_id=22, away_participant_id=11)
    scores = {
        101: MatchScore(101, 2, 0),
        102: MatchScore(102, 0, 1),  # во 2-м матче хозяева — 22, гости — 11
    }
    evaluation = evaluate_tie(tie, [leg1, leg2], scores)
    assert evaluation.tie_id == 1
    assert (evaluation.home_participant_id, evaluation.away_participant_id) == (11, 22)
    assert (evaluation.home_total, evaluation.away_total) == (3, 0)
    assert (evaluation.legs_total, evaluation.legs_finished) == (2, 2)
    assert evaluation.decided is True
    assert evaluation.winner_participant_id == 11
    assert evaluation.loser_participant_id == 22
    assert evaluation.method == METHOD_AGGREGATE
    assert evaluation.needs_decision is False
    assert evaluation.pending_reason == ""
    assert evaluation.leg_lines == ("Матч 1: 2:0", "Матч 2: 1:0")

    # Гости по паре выигрывают по сумме (во 2-м матче они хозяева).
    away_scores = {101: MatchScore(101, 0, 1), 102: MatchScore(102, 3, 1)}
    evaluation = evaluate_tie(tie, [leg1, leg2], away_scores)
    assert (evaluation.home_total, evaluation.away_total) == (1, 4)
    assert evaluation.decided is True
    assert evaluation.winner_participant_id == 22
    assert evaluation.loser_participant_id == 11
    assert evaluation.leg_lines == ("Матч 1: 0:1", "Матч 2: 1:3")


def test_evaluate_tie_single_final_and_equal_aggregate_needs_decision() -> None:
    tie = make_tie(7, home_participant_id=11, away_participant_id=22)
    final_leg = make_leg(201, leg_number=1, home_participant_id=11, away_participant_id=22)
    decided = evaluate_tie(tie, [final_leg], {201: MatchScore(201, 3, 2)})
    assert decided.decided is True
    assert decided.winner_participant_id == 11
    assert decided.method == METHOD_AGGREGATE
    assert (decided.home_total, decided.away_total) == (3, 2)

    equal = evaluate_tie(tie, [final_leg], {201: MatchScore(201, 1, 1)})
    assert equal.decided is False
    assert equal.needs_decision is True
    assert equal.winner_participant_id is None
    assert equal.method is None
    assert (equal.home_total, equal.away_total) == (1, 1)
    assert "Равенство по сумме матчей" in equal.pending_reason
    assert "Выездной гол не применяется" in equal.pending_reason
    assert equal.leg_lines == ("Матч 1: 1:1",)

    # Равенство по сумме двух матчей.
    leg1 = make_leg(101, leg_number=1, home_participant_id=11, away_participant_id=22)
    leg2 = make_leg(102, leg_number=2, home_participant_id=22, away_participant_id=11)
    two_legs_equal = evaluate_tie(
        tie,
        [leg2, leg1],
        {101: MatchScore(101, 1, 0), 102: MatchScore(102, 1, 0)},
    )
    assert two_legs_equal.needs_decision is True
    assert (two_legs_equal.home_total, two_legs_equal.away_total) == (1, 1)
    # Во 2-м матче хозяева — 22: их гол забит в ворота 11, поэтому 0:1.
    assert two_legs_equal.leg_lines == ("Матч 1: 1:0", "Матч 2: 0:1")


def test_evaluate_tie_pending_states_and_bad_legs() -> None:
    # Участники ещё не определены.
    empty_tie = make_tie(1)
    evaluation = evaluate_tie(empty_tie, [], {})
    assert evaluation.decided is False
    assert evaluation.pending_reason == "Участники пары ещё не определены."
    assert evaluation.legs_total == 0

    tie = make_tie(1, home_participant_id=11, away_participant_id=22)

    # В паре нет матчей.
    no_matches = evaluate_tie(tie, [], {})
    assert no_matches.decided is False
    assert no_matches.pending_reason == "В паре нет матчей — проверьте сетку плей-офф."
    assert no_matches.leg_lines == ()

    leg1 = make_leg(101, leg_number=1, home_participant_id=11, away_participant_id=22)
    leg2 = make_leg(102, leg_number=2, home_participant_id=22, away_participant_id=11)

    # Нет результата на один матч.
    pending = evaluate_tie(tie, [leg1, leg2], {101: MatchScore(101, 2, 0)})
    assert pending.decided is False
    assert pending.pending_reason == "Ожидаются результаты всех матчей пары."
    assert (pending.legs_total, pending.legs_finished) == (2, 1)
    assert pending.home_total == 2 and pending.away_total == 0
    assert pending.leg_lines == (
        "Матч 1: 2:0",
        "Матч 2: результат не подтверждён",
    )

    # Отменённый матч и None-счёт считаются неподтверждёнными.
    cancelled = evaluate_tie(
        tie,
        [leg1, leg2],
        {
            101: MatchScore(101, 2, 0, kind=KIND_CANCELLED),
            102: MatchScore(102, None, None),
        },
    )
    assert cancelled.decided is False
    assert cancelled.legs_finished == 0
    assert cancelled.pending_reason == "Ожидаются результаты всех матчей пары."

    # Матч с другими участниками пропускается с предупреждением в строках.
    foreign = make_leg(103, leg_number=2, home_participant_id=33, away_participant_id=44)
    mismatched = evaluate_tie(
        tie,
        [leg1, foreign],
        {101: MatchScore(101, 2, 0), 103: MatchScore(103, 5, 0)},
    )
    assert mismatched.decided is False
    assert (mismatched.home_total, mismatched.away_total) == (2, 0)
    assert mismatched.leg_lines == (
        "Матч 1: 2:0",
        "Матч 2: участники не совпадают с парой — результат пропущен",
    )
    assert mismatched.pending_reason == "Ожидаются результаты всех матчей пары."

    # Если номер матча не задан, используется порядковый номер.
    no_legs = make_leg(104, leg_number=None, home_participant_id=11, away_participant_id=22)
    fallback = evaluate_tie(tie, [no_legs], {104: MatchScore(104, 1, 0)})
    assert fallback.decided is True
    assert fallback.leg_lines == ("Матч 1: 1:0",)


def test_evaluate_tie_saved_outcome_overrides_aggregate() -> None:
    tie = make_tie(1, home_participant_id=11, away_participant_id=22)
    leg1 = make_leg(101, leg_number=1, home_participant_id=11, away_participant_id=22)
    leg2 = make_leg(102, leg_number=2, home_participant_id=22, away_participant_id=11)
    # Первый матч 1:0 в пользу 11, второй (дома 22) — 1:0 в пользу 22: сумма 1:1.
    scores = {101: MatchScore(101, 1, 0), 102: MatchScore(102, 1, 0)}

    # Решение серией пенальти при равенстве.
    shootout = evaluate_tie(
        tie,
        [leg1, leg2],
        scores,
        TieOutcome(tie_id=1, winner_participant_id=22, method=METHOD_SHOOTOUT),
    )
    assert shootout.decided is True
    assert shootout.winner_participant_id == 22
    assert shootout.loser_participant_id == 11
    assert shootout.method == METHOD_SHOOTOUT
    assert shootout.needs_decision is False
    assert (shootout.home_total, shootout.away_total) == (1, 1)

    # Решение администратора может переопределить победителя по сумме.
    admin = evaluate_tie(
        tie,
        [leg1, leg2],
        {101: MatchScore(101, 2, 0), 102: MatchScore(102, 0, 1)},
        TieOutcome(tie_id=1, winner_participant_id=22, method=METHOD_ADMIN_DECISION),
    )
    assert admin.decided is True
    assert admin.winner_participant_id == 22
    assert admin.method == METHOD_ADMIN_DECISION
    assert (admin.home_total, admin.away_total) == (3, 0)

    # Исход с чужим участником игнорируется.
    invalid = evaluate_tie(
        tie,
        [leg1, leg2],
        scores,
        TieOutcome(tie_id=1, winner_participant_id=999, method=METHOD_SHOOTOUT),
    )
    assert invalid.needs_decision is True
    assert invalid.decided is False

    assert TIE_METHODS == (METHOD_AGGREGATE, METHOD_SHOOTOUT, METHOD_ADMIN_DECISION)
    assert TIE_METHOD_LABELS[METHOD_AGGREGATE] == "по сумме двух матчей"
    assert TIE_METHOD_LABELS[METHOD_SHOOTOUT] == "серия пенальти"
    assert TIE_METHOD_LABELS[METHOD_ADMIN_DECISION] == "решение администратора"


def test_next_tie_targets() -> None:
    ties = standard_six_team_ties()
    targets = next_tie_targets(ties)
    assert targets == {
        2: [(3, "away")],
        1: [(4, "away")],
        3: [(5, "home")],
        4: [(5, "away")],
    }
    assert next_tie_targets([]) == {}


# --- Интеграция с репозиторием -------------------------------------------------------


def stage_one_ties(state) -> list[PlayoffTieRecord]:
    """Пары первой стадии (без ссылок на предыдущие пары), в порядке сетки."""
    return sorted(
        (
            tie
            for tie in state.ties
            if tie.home_source_tie_id is None and tie.away_source_tie_id is None
        ),
        key=lambda tie: (tie.stage_id, tie.tie_index, tie.id),
    )


def final_tie(state) -> PlayoffTieRecord:
    return next(
        tie
        for tie in state.ties
        if tie.home_source_tie_id is not None or tie.away_source_tie_id is not None
    )


async def setup_playoff(
    database: Database, *, confirm_regular: bool
) -> tuple:
    season, participants, clubs, schedule, _version = await make_standard_season(
        database, settings=SIX_CLUB_SETTINGS, clubs=6
    )
    plan = await schedule.playoff_plan(season.id)
    await schedule.generate_playoff(season.id, plan.stage_dates, actor_id=ACTOR)
    repo = ResultsRepository(database, schedule)
    if confirm_regular:
        regular = [
            facts for facts in await repo.season_facts(season.id) if not facts.is_playoff
        ]
        assert len(regular) == 15
        for index, facts in enumerate(regular):
            kind = KIND_TECH_HOME_LOSS if index % 2 == 0 else KIND_TECH_AWAY_LOSS
            await repo.set_technical_result(facts.match_id, kind, actor_id=ACTOR)
    return season, participants, clubs, schedule, repo


def simple_payload(facts, home_score: int, away_score: int):
    payload = new_draft_payload(
        facts.match_id,
        home_label=facts.home_label,
        away_label=facts.away_label,
    )
    payload.half(1).home_score = 0
    payload.half(1).away_score = 0
    payload.half(2).home_score = home_score
    payload.half(2).away_score = away_score
    return payload


async def confirm_score(repo: ResultsRepository, match_id: int, home_score: int, away_score: int):
    facts = await repo.match_facts(match_id)
    assert facts is not None
    record, _warnings = await repo.confirm_result(
        match_id=match_id,
        payload=simple_payload(facts, home_score, away_score),
        actor_id=ACTOR,
    )
    return record


async def confirm_tie_leg(
    repo: ResultsRepository,
    match,
    winner_participant_id: int,
    winner_goals: int,
    loser_goals: int,
):
    """Подтверждает счёт матча так, чтобы указанная сторона пары забила winner_goals."""
    if match.home_participant_id == winner_participant_id:
        home_score, away_score = winner_goals, loser_goals
    else:
        home_score, away_score = loser_goals, winner_goals
    return await confirm_score(repo, match.id, home_score, away_score)


async def test_playoff_seed_preview_requires_all_regular_results_and_assigns_slots(
    database: Database,
) -> None:
    season, participants, _clubs, schedule, repo = await setup_playoff(
        database, confirm_regular=False
    )
    preview, state, standings = await repo.playoff_seed_preview(season.id)
    assert state.version_id is not None
    assert len(state.ties) == 3  # два полуфинала и финал
    assert preview.unconfirmed_regular == 15
    assert preview.ready is False
    assert len(preview.assignments) == 4
    assert any("не подтверждено матчей: 15" in item for item in preview.warnings)
    assert [row.position for row in standings] == [1, 2, 3, 4, 5, 6]

    # Пока не подтверждена регулярка, сетка не заполняется.
    applied, warnings = await repo.confirm_playoff_participants(season.id, actor_id=ACTOR)
    assert applied == []
    assert any("не подтверждено матчей: 15" in item for item in warnings)
    state = await repo.playoff_state(season.id)
    assert all(
        tie.home_participant_id is None and tie.away_participant_id is None
        for tie in state.ties
    )

    # Подтверждаем всю регулярку техническими результатами.
    regular = [facts for facts in await repo.season_facts(season.id) if not facts.is_playoff]
    assert len(regular) == 15
    for index, facts in enumerate(regular):
        if index % 2 == 0:
            await repo.set_technical_result(facts.match_id, KIND_TECH_HOME_LOSS, actor_id=ACTOR)
        else:
            await repo.set_technical_result(facts.match_id, KIND_TECH_AWAY_LOSS, actor_id=ACTOR)

    preview, state, standings = await repo.playoff_seed_preview(season.id)
    assert preview.unconfirmed_regular == 0
    assert preview.warnings == []
    assert preview.ready is True
    assert len(preview.assignments) == 4
    by_seed = {row.position: row for row in standings}
    assert sorted(row.participant_id for row in standings) == sorted(p.id for p in participants)
    assert {item.seed for item in preview.assignments} == {1, 2, 3, 4}
    for item in preview.assignments:
        assert item.participant_id == by_seed[item.seed].participant_id
        assert item.label == by_seed[item.seed].label
    seeded_ties = [tie for tie in state.ties if tie.home_seed is not None]
    assert {(tie.home_seed, tie.away_seed) for tie in seeded_ties} == {(1, 4), (2, 3)}

    applied, warnings = await repo.confirm_playoff_participants(season.id, actor_id=ACTOR)
    assert warnings == []
    assert len(applied) == 4
    assert all("место №" in line and "→" in line for line in applied)

    state = await repo.playoff_state(season.id)
    semis = stage_one_ties(state)
    assert sorted(tie.home_participant_id for tie in semis) == sorted(
        by_seed[seed].participant_id for seed in (1, 2)
    )
    assert sorted(tie.away_participant_id for tie in semis) == sorted(
        by_seed[seed].participant_id for seed in (3, 4)
    )
    for tie in semis:
        assert tie.home_participant_id == by_seed[1 if tie.tie_index == 0 else 2].participant_id
        assert tie.away_participant_id == by_seed[4 if tie.tie_index == 0 else 3].participant_id
        assert len(state.matches_by_tie[tie.id]) == 2
        for match in state.matches_by_tie[tie.id]:
            assert {match.home_participant_id, match.away_participant_id} == {
                tie.home_participant_id,
                tie.away_participant_id,
            }
            facts = await repo.match_facts(match.id)
            assert facts is not None
            assert facts.home_participant_id in {
                tie.home_participant_id,
                tie.away_participant_id,
            }
    final = final_tie(state)
    assert final.home_participant_id is None and final.away_participant_id is None
    assert all(
        match.home_participant_id is None and match.away_participant_id is None
        for match in state.matches_by_tie[final.id]
    )

    # Повторное заполнение ничего не меняет.
    applied_again, warnings_again = await repo.confirm_playoff_participants(
        season.id, actor_id=ACTOR
    )
    assert applied_again == []
    assert any("Заполнять нечего" in item for item in warnings_again)
    state_again = await repo.playoff_state(season.id)
    assert [
        (tie.id, tie.home_participant_id, tie.away_participant_id) for tie in state_again.ties
    ] == [
        (tie.id, tie.home_participant_id, tie.away_participant_id) for tie in state.ties
    ]


async def test_tie_outcome_validation_advance_and_edit_warnings(database: Database) -> None:
    season, participants, _clubs, schedule, repo = await setup_playoff(
        database, confirm_regular=True
    )
    applied, warnings = await repo.confirm_playoff_participants(season.id, actor_id=ACTOR)
    assert warnings == [] and len(applied) == 4
    state = await repo.playoff_state(season.id)
    semis = stage_one_ties(state)
    assert len(semis) == 2
    tie1, tie2 = semis
    final = final_tie(state)
    assert tie1.home_participant_id is not None and tie1.away_participant_id is not None
    assert tie2.home_participant_id is not None and tie2.away_participant_id is not None

    # До результатов пара ожидает.
    _tie, evaluation, _state = await repo.evaluate_tie(season.id, tie1.id)
    assert evaluation.decided is False
    assert evaluation.legs_total == 2
    assert evaluation.legs_finished == 0
    assert evaluation.pending_reason == "Ожидаются результаты всех матчей пары."

    tie1_leg1, tie1_leg2 = sorted(
        state.matches_by_tie[tie1.id], key=lambda m: (m.leg_number or 0, m.id)
    )
    await confirm_tie_leg(repo, tie1_leg1, tie1.home_participant_id, 2, 0)
    _tie, evaluation, _state = await repo.evaluate_tie(season.id, tie1.id)
    assert evaluation.decided is False
    assert evaluation.legs_finished == 1
    assert (evaluation.home_total, evaluation.away_total) == (2, 0)
    assert evaluation.leg_lines == ("Матч 1: 2:0", "Матч 2: результат не подтверждён")

    await confirm_tie_leg(repo, tie1_leg2, tie1.home_participant_id, 1, 0)
    _tie, evaluation, _state = await repo.evaluate_tie(season.id, tie1.id)
    assert evaluation.decided is True
    assert evaluation.winner_participant_id == tie1.home_participant_id
    assert evaluation.method == METHOD_AGGREGATE
    assert (evaluation.home_total, evaluation.away_total) == (3, 0)
    assert evaluation.leg_lines == ("Матч 1: 2:0", "Матч 2: 1:0")

    # Валидации сохранения исхода.
    with pytest.raises(LeagueDataError, match="Неизвестный способ"):
        await repo.save_tie_outcome(
            tie1.id, winner_participant_id=tie1.home_participant_id, method="coins", actor_id=ACTOR
        )
    with pytest.raises(NotFoundError, match="не найдена"):
        await repo.save_tie_outcome(
            999999, winner_participant_id=tie1.home_participant_id, method=METHOD_AGGREGATE, actor_id=ACTOR
        )
    with pytest.raises(InvalidStateError, match="не совпадает с введённым"):
        await repo.save_tie_outcome(
            tie1.id, winner_participant_id=tie1.away_participant_id, method=METHOD_AGGREGATE, actor_id=ACTOR
        )
    with pytest.raises(InvalidStateError, match="должен быть участником этой пары"):
        await repo.save_tie_outcome(
            tie1.id, winner_participant_id=999999, method=METHOD_SHOOTOUT, actor_id=ACTOR
        )
    with pytest.raises(InvalidStateError, match="не определены оба участника"):
        await repo.save_tie_outcome(
            final.id, winner_participant_id=tie1.home_participant_id, method=METHOD_SHOOTOUT, actor_id=ACTOR
        )

    # Ручной способ может переопределить победителя, затем возвращаем победителя по сумме.
    manual = await repo.save_tie_outcome(
        tie1.id,
        winner_participant_id=tie1.away_participant_id,
        method=METHOD_SHOOTOUT,
        note="  серия пенальти 4:3  ",
        actor_id=ACTOR,
    )
    assert manual.winner_participant_id == tie1.away_participant_id
    assert manual.method == METHOD_SHOOTOUT
    assert manual.note == "серия пенальти 4:3"
    assert (manual.home_total, manual.away_total) == (3, 0)
    assert manual.confirmed_by == ACTOR
    _tie, manual_eval, state = await repo.evaluate_tie(season.id, tie1.id)
    assert manual_eval.decided is True
    assert manual_eval.winner_participant_id == tie1.away_participant_id
    assert manual_eval.method == METHOD_SHOOTOUT
    assert tie1.id in state.outcomes

    confirmed = await repo.save_tie_outcome(
        tie1.id,
        winner_participant_id=tie1.home_participant_id,
        method=METHOD_AGGREGATE,
        actor_id=ACTOR,
    )
    assert confirmed.id == manual.id  # upsert, а не дублирование
    assert confirmed.winner_participant_id == tie1.home_participant_id
    assert confirmed.method == METHOD_AGGREGATE
    _tie, evaluation, _state = await repo.evaluate_tie(season.id, tie1.id)
    assert evaluation.winner_participant_id == tie1.home_participant_id
    assert evaluation.method == METHOD_AGGREGATE

    # В истории и аудите есть запись об исходе.
    history = await repo.history(season.id, limit=50)
    assert any(
        entry.action == "playoff_outcome" and "победитель" in entry.summary for entry in history
    )
    audit = await database.fetchone(
        "SELECT * FROM audit_log WHERE action = 'playoff_outcome_saved' AND entity_id = ? "
        "ORDER BY id DESC",
        (tie1.id,),
    )
    assert audit is not None and audit["season_id"] == season.id

    # Продвижение: только определённый победитель tie1 попадает в нужный слот финала.
    targets = next_tie_targets(state.ties)
    assert len(targets[tie1.id]) == 1
    final_tie_id, final_side = targets[tie1.id][0]
    assert final_tie_id == final.id
    messages = await repo.advance_playoff_winners(season.id, actor_id=ACTOR)
    assert len(messages) == 1
    assert "Победитель пары" in messages[0]
    assert "переведён" in messages[0]
    assert f"(слот {final_side})" in messages[0]
    state = await repo.playoff_state(season.id)
    final_after = next(tie for tie in state.ties if tie.id == final.id)
    placed = final_after.home_participant_id if final_side == "home" else final_after.away_participant_id
    other_slot = final_after.away_participant_id if final_side == "home" else final_after.home_participant_id
    assert placed == tie1.home_participant_id
    assert other_slot is None
    for match in state.matches_by_tie[final.id]:
        match_sides = {match.home_participant_id, match.away_participant_id}
        assert tie1.home_participant_id in match_sides
        assert None in match_sides

    # Повторное продвижение не дублирует сообщения и не меняет слот.
    assert await repo.advance_playoff_winners(season.id, actor_id=ACTOR) == []

    # tie2: равенство по сумме — нужен ручной выбор победителя.
    tie2_leg1, tie2_leg2 = sorted(
        state.matches_by_tie[tie2.id], key=lambda m: (m.leg_number or 0, m.id)
    )
    await confirm_tie_leg(repo, tie2_leg1, tie2.home_participant_id, 1, 0)
    await confirm_tie_leg(repo, tie2_leg2, tie2.home_participant_id, 0, 1)
    _tie, equal_eval, _state = await repo.evaluate_tie(season.id, tie2.id)
    assert equal_eval.decided is False
    assert equal_eval.needs_decision is True
    assert (equal_eval.home_total, equal_eval.away_total) == (1, 1)
    assert "Равенство по сумме матчей" in equal_eval.pending_reason
    with pytest.raises(InvalidStateError, match="По сумме матчей победитель не определён"):
        await repo.save_tie_outcome(
            tie2.id, winner_participant_id=tie2.away_participant_id, method=METHOD_AGGREGATE, actor_id=ACTOR
        )
    outcome = await repo.save_tie_outcome(
        tie2.id,
        winner_participant_id=tie2.away_participant_id,
        method=METHOD_SHOOTOUT,
        actor_id=ACTOR,
    )
    assert outcome.method == METHOD_SHOOTOUT
    _tie, tie2_eval, _state = await repo.evaluate_tie(season.id, tie2.id)
    assert tie2_eval.decided is True
    assert tie2_eval.winner_participant_id == tie2.away_participant_id
    assert tie2_eval.method == METHOD_SHOOTOUT

    messages = await repo.advance_playoff_winners(season.id, actor_id=ACTOR)
    assert len(messages) == 1
    assert "переведён" in messages[0]
    state = await repo.playoff_state(season.id)
    final_filled = next(tie for tie in state.ties if tie.id == final.id)
    assert {final_filled.home_participant_id, final_filled.away_participant_id} == {
        tie1.home_participant_id,
        tie2.away_participant_id,
    }
    final_matches = state.matches_by_tie[final.id]
    assert len(final_matches) == 1
    assert {final_matches[0].home_participant_id, final_matches[0].away_participant_id} == {
        tie1.home_participant_id,
        tie2.away_participant_id,
    }

    # Исправление результата сыгранного полуфинала предупреждает и не меняет сетку.
    result1 = await repo.get_result_by_match(tie1_leg1.id)
    assert result1 is not None
    facts1 = await repo.match_facts(tie1_leg1.id)
    assert facts1 is not None
    # Меняем счёт так, чтобы по сумме теперь выигрывал соперник tie1.
    if tie1_leg1.home_participant_id == tie1.home_participant_id:
        reversed_payload = simple_payload(facts1, 0, 5)
    else:
        reversed_payload = simple_payload(facts1, 5, 0)
    updated, edit_warnings = await repo.update_result(
        result1.id, reversed_payload, actor_id=ACTOR
    )
    assert updated.id == result1.id
    joined = " ".join(edit_warnings)
    assert "исход которой уже подтверждён" in joined
    assert "уже продвинут по сетке" in joined
    assert "автоматически не изменяются" in joined
    # Сохранённый исход и участник следующей пары не пересчитались сами.
    _tie, after_edit_eval, state = await repo.evaluate_tie(season.id, tie1.id)
    assert (after_edit_eval.home_total, after_edit_eval.away_total) == (1, 5)
    assert after_edit_eval.winner_participant_id == tie1.home_participant_id
    assert after_edit_eval.method == METHOD_AGGREGATE
    final_still = next(tie for tie in state.ties if tie.id == final.id)
    assert final_still.home_participant_id == final_filled.home_participant_id
    assert final_still.away_participant_id == final_filled.away_participant_id
    assert (await repo.history_by_match(tie1_leg1.id))[0].action == "edited"

    # Архивная версия расписания: менять исходы нельзя.
    await database.execute(
        "UPDATE schedule_versions SET status = 'archived' WHERE id = ?", (state.version_id,)
    )
    with pytest.raises(InvalidStateError, match="только в текущей версии"):
        await repo.save_tie_outcome(
            tie1.id,
            winner_participant_id=tie1.home_participant_id,
            method=METHOD_AGGREGATE,
            actor_id=ACTOR,
        )


async def test_advance_does_not_overwrite_occupied_slot(database: Database) -> None:
    season, participants, _clubs, schedule, repo = await setup_playoff(
        database, confirm_regular=True
    )
    await repo.confirm_playoff_participants(season.id, actor_id=ACTOR)
    state = await repo.playoff_state(season.id)
    tie1 = stage_one_ties(state)[0]
    final = final_tie(state)
    assert tie1.home_participant_id is not None and tie1.away_participant_id is not None

    leg1, leg2 = sorted(state.matches_by_tie[tie1.id], key=lambda m: (m.leg_number or 0, m.id))
    await confirm_tie_leg(repo, leg1, tie1.home_participant_id, 2, 0)
    await confirm_tie_leg(repo, leg2, tie1.home_participant_id, 0, 1)
    _tie, evaluation, _state = await repo.evaluate_tie(season.id, tie1.id)
    assert evaluation.decided is True
    assert evaluation.winner_participant_id == tie1.home_participant_id

    _final_tie_id, final_side = next_tie_targets(state.ties)[tie1.id][0]
    busy = {tie1.home_participant_id, tie1.away_participant_id}
    filler = next(participant.id for participant in participants if participant.id not in busy)
    await schedule.assign_playoff_participant(
        final.id, side=final_side, participant_id=filler, actor_id=ACTOR
    )

    messages = await repo.advance_playoff_winners(season.id, actor_id=ACTOR)
    assert len(messages) == 1
    assert "уже занят другим участником" in messages[0]
    assert "автоматически не заменяет" in messages[0]
    assert "переведён" not in messages[0]
    state_after = await repo.playoff_state(season.id)
    final_after = next(tie for tie in state_after.ties if tie.id == final.id)
    occupant = (
        final_after.home_participant_id if final_side == "home" else final_after.away_participant_id
    )
    assert occupant == filler


async def test_playoff_repository_without_bracket_or_schedule(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_standard_season(
        database, settings=SIX_CLUB_SETTINGS, clubs=6
    )
    repo = ResultsRepository(database)
    # Сетка ещё не сгенерирована — исходов нет, предпросмотр пуст.
    preview, state, standings = await repo.playoff_seed_preview(season.id)
    assert state.ties == ()
    assert preview.assignments == []
    assert preview.ready is False
    assert any("не подтверждено матчей: 15" in item for item in preview.warnings)
    assert len(standings) == 6
    with pytest.raises(RuntimeError, match="Репозиторий расписания не подключён"):
        await repo.advance_playoff_winners(season.id, actor_id=ACTOR)
    with pytest.raises(RuntimeError, match="Репозиторий расписания не подключён"):
        await repo.confirm_playoff_participants(season.id, actor_id=ACTOR)
    connected = ResultsRepository(database, _schedule)
    assert await connected.advance_playoff_winners(season.id, actor_id=ACTOR) == []
    applied, warnings = await connected.confirm_playoff_participants(
        season.id, actor_id=ACTOR
    )
    assert applied == []
    assert any("не подтверждено матчей: 15" in item for item in warnings)
