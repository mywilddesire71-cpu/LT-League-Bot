"""Тесты расчёта турнирной таблицы Phase 04 (чистые функции)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from services.league_models import PlayoffStage, default_season_settings
from services.result_models import KIND_CANCELLED, KIND_TECH_HOME_LOSS
from services.standings import (
    CRITERIA_OPTIONS,
    DEFAULT_CRITERIA,
    ReplacementEvent,
    StandingMatch,
    StandingParticipant,
    StandingsError,
    compute_standings,
    criteria_title,
    format_goal_diff,
    next_criteria,
    normalize_criteria,
    zone_for_position,
)

T0 = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)


def make_participants(count: int = 4) -> list[StandingParticipant]:
    return [
        StandingParticipant(
            participant_id=index,
            club_id=100 + index,
            label=f"Клуб {index}",
            short_label=f"К{index}",
            flag="🇮🇹" if index == 1 else "",
            premium_emoji_id="5368324170671202286" if index == 2 else None,
        )
        for index in range(1, count + 1)
    ]


def match(
    match_id: int,
    home: int | None,
    away: int | None,
    home_score: int | None,
    away_score: int | None,
    *,
    round_number: int = 1,
    stage: str = "regular",
    kind: str = "normal",
    confirmed_at: datetime | None = T0,
) -> StandingMatch:
    return StandingMatch(
        match_id=match_id,
        round_number=round_number,
        stage=stage,
        home_participant_id=home,
        away_participant_id=away,
        home_score=home_score,
        away_score=away_score,
        kind=kind,
        confirmed_at=confirmed_at,
    )


def row_by_id(rows, participant_id: int):
    return next(row for row in rows if row.participant_id == participant_id)


# --- Основной расчёт -----------------------------------------------------------


def test_compute_standings_win_draw_loss_and_positions() -> None:
    settings = default_season_settings()
    rows = compute_standings(
        make_participants(4),
        [
            match(1, 1, 2, 3, 1),
            match(2, 3, 4, 0, 0),
            match(3, 2, 3, 2, 2, round_number=2),
            match(4, 4, 1, 1, 4, round_number=2),
        ],
        settings=settings,
    )
    assert [row.participant_id for row in rows] == [1, 3, 2, 4]
    assert [row.position for row in rows] == [1, 2, 3, 4]
    first = rows[0]
    assert (first.label, first.short_label, first.flag, first.premium_emoji_id) == (
        "Клуб 1",
        "К1",
        "🇮🇹",
        None,
    )
    assert (first.played, first.wins, first.draws, first.losses) == (2, 2, 0, 0)
    assert (first.goals_for, first.goals_against, first.goal_diff, first.points) == (7, 2, 5, 6)
    second = row_by_id(rows, 3)
    assert (second.played, second.wins, second.draws, second.losses) == (2, 0, 2, 0)
    assert (second.goals_for, second.goals_against, second.goal_diff, second.points) == (2, 2, 0, 2)
    third = row_by_id(rows, 2)
    assert (third.played, third.wins, third.draws, third.losses) == (2, 0, 1, 1)
    assert (third.goals_for, third.goals_against, third.points) == (3, 5, 1)
    last = row_by_id(rows, 4)
    assert (last.played, last.wins, last.draws, last.losses) == (2, 0, 1, 1)
    assert (last.goals_for, last.goals_against, last.points) == (1, 4, 1)
    # Клуб 2 и Клуб 4 имеют по 1 очку: выше Клуб 2 (разница -2 против -3).
    assert third.position == 3 and last.position == 4


def test_points_come_from_season_settings() -> None:
    settings = replace(
        default_season_settings(), points_win=2, points_draw=1, points_loss=0
    )
    rows = compute_standings(
        make_participants(3),
        [
            match(1, 1, 2, 2, 0),
            match(2, 2, 3, 1, 1, round_number=2),
            match(3, 3, 1, 0, 1, round_number=3),
        ],
        settings=settings,
    )
    assert row_by_id(rows, 1).points == 4
    assert row_by_id(rows, 2).points == 1
    assert row_by_id(rows, 3).points == 1
    # При равенстве очков выше Клуб 3: разница 0 против -2.
    assert [row.participant_id for row in rows] == [1, 3, 2]


def test_technical_result_counts_as_normal_but_cancelled_is_ignored() -> None:
    settings = default_season_settings()
    rows = compute_standings(
        make_participants(3),
        [
            match(1, 1, 2, 0, 3, kind=KIND_TECH_HOME_LOSS),
            match(2, 1, 3, 5, 0, kind=KIND_CANCELLED),
            match(3, 3, 2, None, None, kind=KIND_CANCELLED),
        ],
        settings=settings,
    )
    first = row_by_id(rows, 2)
    assert (first.played, first.wins, first.goals_for, first.goals_against) == (1, 1, 3, 0)
    assert first.points == 3
    host = row_by_id(rows, 1)
    assert (host.played, host.losses, host.goals_against, host.points) == (1, 1, 3, 0)
    assert row_by_id(rows, 3).played == 0
    # У Клуба 3 разница 0 против −3 у Клуба 1 — при равных очках он выше.
    assert [row.participant_id for row in rows] == [2, 3, 1]


def test_only_regular_confirmed_matches_between_known_participants_count() -> None:
    settings = default_season_settings()
    rows = compute_standings(
        make_participants(3),
        [
            match(1, 1, 2, None, None),  # результат не подтверждён
            match(2, 1, 2, 1, 1, stage="playoff"),  # плей-офф не входит в таблицу
            match(3, 1, 2, 1, 1, round_number=2),  # сыграно
            match(4, 1, 1, 5, 0),  # хозяева и гости — одна команда
            match(5, 1, 99, 4, 0),  # неизвестный участник
            match(6, 1, 3, None, 0),  # неполный счёт
            match(7, 2, 3, 2, 0, round_number=3, stage=""),  # пустая стадия = регулярка
        ],
        settings=settings,
    )
    first = row_by_id(rows, 1)
    assert (first.played, first.draws, first.goals_for, first.goals_against, first.points) == (
        1,
        1,
        1,
        1,
        1,
    )
    second = row_by_id(rows, 2)
    assert (second.played, second.wins, second.goals_for, second.goals_against, second.points) == (
        2,
        1,
        3,
        1,
        4,
    )
    third = row_by_id(rows, 3)
    assert (third.played, third.losses, third.goals_against, third.points) == (1, 1, 2, 0)
    assert [row.participant_id for row in rows] == [2, 1, 3]


def test_duplicate_participants_are_ignored_and_standings_are_not_mutated() -> None:
    settings = default_season_settings()
    participants = make_participants(2)
    duplicates = [*participants, participants[0]]
    matches = [match(1, 1, 2, 3, 0)]
    first = compute_standings(duplicates, matches, settings=settings)
    second = compute_standings(duplicates, matches, settings=settings)
    assert len(first) == 2
    assert [row.points for row in first] == [3, 0]
    assert [row.points for row in second] == [3, 0]
    # Повторный пересчёт на тех же объектах не удваивает очки.
    third = compute_standings(participants, matches, settings=settings)
    assert [row.points for row in third] == [3, 0]


def test_through_round_slices_table_and_validates_negative() -> None:
    settings = default_season_settings()
    matches = [
        match(1, 1, 2, 3, 0, round_number=1),
        match(2, 3, 4, 1, 0, round_number=1),
        match(3, 1, 3, 0, 2, round_number=2),
        match(4, 2, 4, 2, 2, round_number=2),
        match(5, 1, 4, 4, 1, round_number=3),
    ]
    participants = make_participants(4)
    after_first = compute_standings(
        participants, matches, settings=settings, through_round=1
    )
    assert row_by_id(after_first, 1).points == 3
    assert row_by_id(after_first, 3).points == 3
    # Выше Клуб 1: разница +3 против +1; Клуб 4 выше Клуба 2 (-1 против -3).
    assert [row.participant_id for row in after_first] == [1, 3, 4, 2]
    assert row_by_id(after_first, 2).played == 1
    assert row_by_id(after_first, 2).losses == 1
    after_second = compute_standings(
        participants, matches, settings=settings, through_round=2
    )
    assert row_by_id(after_second, 3).points == 6
    assert row_by_id(after_second, 3).position == 1
    assert row_by_id(after_second, 1).points == 3
    assert row_by_id(after_second, 2).points == 1
    assert row_by_id(after_second, 4).points == 1
    # Срез «до тура 0» — пустая таблица с детерминированным порядком.
    empty = compute_standings(participants, matches, settings=settings, through_round=0)
    assert all(row.played == 0 and row.points == 0 for row in empty)
    assert [row.participant_id for row in empty] == [1, 2, 3, 4]
    full = compute_standings(participants, matches, settings=settings, through_round=None)
    assert row_by_id(full, 1).points == 6
    with pytest.raises(StandingsError, match="не может быть отрицательным"):
        compute_standings(participants, matches, settings=settings, through_round=-1)


# --- Критерии сортировки --------------------------------------------------------


def test_criteria_sorting_variants() -> None:
    settings = default_season_settings()
    participants = make_participants(4)
    # У клубов 1 и 2 по 3 очка. Клуб 1: 3:2 (+1, забил 3). Клуб 2: 4:3 (+1, забил 4).
    # Клуб 3: 1:0 (+1, забил 1). Клуб 4: 0:3.
    matches = [
        match(1, 1, 4, 3, 2),
        match(2, 2, 3, 4, 3),
    ]
    # На деле у всех по 3 очка, кроме клуба 4 (0). Разница: +1 у 1,2,3; забитые: 4,3,1.
    default_rows = compute_standings(participants, matches, settings=settings)
    assert [row.participant_id for row in default_rows] == [2, 1, 3, 4]
    by_goals = compute_standings(
        participants,
        matches,
        settings=settings,
        criteria=("points", "goals_for", "goal_diff"),
    )
    assert [row.participant_id for row in by_goals] == [2, 1, 3, 4]
    # Добавим клубу 3 победу: у него станет 6 очков, у 1 и 2 — по 3, у 4 — 0.
    matches.append(match(3, 3, 4, 2, 0, round_number=2))
    by_default = compute_standings(participants, matches, settings=settings)
    assert [row.participant_id for row in by_default] == [3, 2, 1, 4]
    # Критерий «пропущенные» (меньше — лучше): у 1 пропущено 2, у 2 — 3, у 3 — 4.
    by_against = compute_standings(
        participants,
        matches,
        settings=settings,
        criteria=("points", "goals_against", "goals_for"),
    )
    assert [row.participant_id for row in by_against] == [1, 2, 3, 4]
    assert row_by_id(by_against, 2).goals_against == 3
    assert row_by_id(by_against, 1).goals_against == 2
    # Если пропущенные равны или критерий не различает — решает следующий критерий/название.
    by_club = compute_standings(
        participants,
        [match(1, 1, 2, 1, 1), match(2, 3, 4, 1, 1)],
        settings=settings,
        criteria=("points", "club"),
    )
    assert [row.participant_id for row in by_club] == [1, 2, 3, 4]
    by_wins = compute_standings(
        participants,
        matches,
        settings=settings,
        criteria=("points", "wins", "goal_diff", "goals_for"),
    )
    assert [row.participant_id for row in by_wins] == [3, 2, 1, 4]


def test_normalize_criteria_next_and_title() -> None:
    assert normalize_criteria([]) == DEFAULT_CRITERIA
    assert normalize_criteria("  ") == DEFAULT_CRITERIA
    assert normalize_criteria("points, goal_diff ,goals_for") == DEFAULT_CRITERIA
    assert normalize_criteria(["points", "", "wins"]) == ("points", "wins")
    with pytest.raises(StandingsError, match="Неизвестный критерий"):
        normalize_criteria(["points", "bogus"])
    with pytest.raises(StandingsError, match="не должны повторяться"):
        normalize_criteria(["points", "points"])

    assert criteria_title(DEFAULT_CRITERIA) == "очки → разница мячей → забитые мячи"
    assert criteria_title(["points", "wins"]) == "очки → победы"

    # Перебор по кругу обходит все варианты и возвращается к первому.
    seen: list[tuple[str, ...]] = []
    current = DEFAULT_CRITERIA
    for _ in range(len(CRITERIA_OPTIONS)):
        assert current not in seen
        seen.append(current)
        current = next_criteria(current)
    assert current == DEFAULT_CRITERIA
    assert set(seen) == set(CRITERIA_OPTIONS)
    assert next_criteria(("points", "wins", "goal_diff", "goals_for")) == CRITERIA_OPTIONS[4]
    assert next_criteria(CRITERIA_OPTIONS[-1]) == CRITERIA_OPTIONS[0]


# --- Замены клубов ---------------------------------------------------------------


def test_replacement_events_control_inheritance_of_results_and_points() -> None:
    settings = default_season_settings()
    participants = make_participants(2)

    def event(
        *, inherit_points: bool, inherit_results: bool, created_at: datetime
    ) -> ReplacementEvent:
        return ReplacementEvent(
            participant_id=1,
            old_club_id=101,
            new_club_id=201,
            inherit_points=inherit_points,
            inherit_results=inherit_results,
            created_at=created_at,
        )

    # Результат подтверждён ПОСЛЕ замены — замена на него не влияет.
    late_event = event(
        inherit_points=False, inherit_results=False, created_at=T0 - timedelta(hours=1)
    )
    rows = compute_standings(
        participants,
        [match(1, 1, 2, 3, 0, confirmed_at=T0)],
        settings=settings,
        replacements=[late_event],
    )
    assert (row_by_id(rows, 1).played, row_by_id(rows, 1).points) == (1, 3)

    # inherit_results=False: сыгранный до замены матч не учитывается новым клубом вообще.
    no_results = event(
        inherit_points=True, inherit_results=False, created_at=T0 + timedelta(hours=1)
    )
    rows = compute_standings(
        participants,
        [match(1, 1, 2, 3, 0, confirmed_at=T0)],
        settings=settings,
        replacements=[no_results],
    )
    assert (row_by_id(rows, 1).played, row_by_id(rows, 1).points) == (0, 0)
    assert (row_by_id(rows, 2).played, row_by_id(rows, 2).losses) == (1, 1)

    # inherit_results=True, inherit_points=False: матч в статистике, но без очков.
    no_points = event(
        inherit_points=False, inherit_results=True, created_at=T0 + timedelta(hours=1)
    )
    rows = compute_standings(
        participants,
        [match(1, 1, 2, 3, 0, confirmed_at=T0)],
        settings=settings,
        replacements=[no_points],
    )
    holder = row_by_id(rows, 1)
    assert (holder.played, holder.wins, holder.goals_for, holder.goals_against) == (1, 1, 3, 0)
    assert holder.points == 0

    # Полное наследование сохраняет и матч, и очки.
    full = event(
        inherit_points=True, inherit_results=True, created_at=T0 + timedelta(hours=1)
    )
    rows = compute_standings(
        participants,
        [match(1, 1, 2, 3, 0, confirmed_at=T0)],
        settings=settings,
        replacements=[full],
    )
    assert (row_by_id(rows, 1).played, row_by_id(rows, 1).points) == (1, 3)

    # Цепочка замен: первая не наследует очки, вторая наследует всё —
    # старые очки не восстанавливаются, матч остаётся в статистике.
    chain = [
        event(inherit_points=False, inherit_results=True, created_at=T0 + timedelta(hours=1)),
        event(
            inherit_points=True,
            inherit_results=True,
            created_at=T0 + timedelta(hours=2),
        ),
    ]
    rows = compute_standings(
        participants,
        [match(1, 1, 2, 3, 0, confirmed_at=T0)],
        settings=settings,
        replacements=chain,
    )
    holder = row_by_id(rows, 1)
    assert (holder.played, holder.wins, holder.points) == (1, 1, 0)

    # Наивное время confirmed_at трактуется как UTC.
    naive_confirmed = datetime(2027, 3, 1, 12, 0)
    rows = compute_standings(
        participants,
        [match(1, 1, 2, 3, 0, confirmed_at=naive_confirmed)],
        settings=settings,
        replacements=[no_results],
    )
    assert row_by_id(rows, 1).played == 0

    # Замена влияет только на свой слот.
    rows = compute_standings(
        participants,
        [match(1, 1, 2, 3, 0, confirmed_at=T0)],
        settings=settings,
        replacements=[no_results],
    )
    assert row_by_id(rows, 2).played == 1


def test_missing_confirmed_at_keeps_result_after_replacements() -> None:
    settings = default_season_settings()
    rows = compute_standings(
        make_participants(2),
        [match(1, 1, 2, 1, 0, confirmed_at=None)],
        settings=settings,
        replacements=[
            ReplacementEvent(
                participant_id=1,
                old_club_id=101,
                new_club_id=201,
                inherit_points=False,
                inherit_results=False,
                created_at=T0 - timedelta(days=1),
            )
        ],
    )
    assert (row_by_id(rows, 1).played, row_by_id(rows, 1).points) == (1, 3)


# --- Зоны и формат разницы ------------------------------------------------------------


def test_zones_for_default_and_custom_formats() -> None:
    default = default_season_settings()
    # Стандарт 1–2 напрямую, 3–6 через плей-офф, 7+ вылет.
    assert [zone_for_position(position, default) for position in range(1, 11)] == [
        "green",
        "green",
        "yellow",
        "yellow",
        "yellow",
        "yellow",
        "red",
        "red",
        "red",
        "red",
    ]

    no_byes = replace(
        default,
        clubs_count=4,
        playoff_teams=4,
        playoff_stages=(
            PlayoffStage(code="semifinal", title="Полуфинал", matches=2, byes=0),
            PlayoffStage(code="final", title="Финал", matches=1, byes=0),
        ),
    )
    # Без прямых путёвок зелёной зоны нет.
    assert [zone_for_position(position, no_byes) for position in range(1, 6)] == [
        "yellow",
        "yellow",
        "yellow",
        "yellow",
        "red",
    ]

    single_stage = replace(
        default,
        clubs_count=3,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1, byes=0),),
    )
    assert zone_for_position(1, single_stage) == "yellow"
    assert zone_for_position(2, single_stage) == "yellow"
    assert zone_for_position(3, single_stage) == "red"

    custom = replace(
        default,
        playoff_teams=6,
        playoff_stages=(
            PlayoffStage(code="q", title="Уайлд-кард", matches=1, byes=0),
            PlayoffStage(code="s", title="Полуфинал", matches=1, byes=1),
            PlayoffStage(code="f", title="Финал", matches=2, byes=3),
        ),
    )
    # 4 прямые путёвки (1 + 3): 1–4 зелёные, 5–6 жёлтые, 7+ красные.
    assert [zone_for_position(position, custom) for position in range(1, 8)] == [
        "green",
        "green",
        "green",
        "green",
        "yellow",
        "yellow",
        "red",
    ]


def test_format_goal_diff() -> None:
    assert format_goal_diff(5) == "+5"
    assert format_goal_diff(0) == "0"
    assert format_goal_diff(-3) == "-3"


def test_standings_error_is_value_error() -> None:
    assert issubclass(StandingsError, ValueError)
    with pytest.raises(StandingsError, match="Неизвестный критерий"):
        compute_standings([], [], settings=default_season_settings(), criteria=("nope",))
