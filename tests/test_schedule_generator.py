"""Тесты генератора расписания Phase 03: Round Robin, даты, плей-офф."""

from __future__ import annotations

from collections import Counter
from datetime import date, time, timedelta

import pytest

from services.league_models import (
    PlayoffStage,
    SeasonSettings,
    default_season_settings,
)
from services.schedule_generator import (
    build_playoff_bracket,
    compute_kickoff_utc,
    default_stage_dates,
    generate_playoff_schedule,
    generate_regular_schedule,
    is_date_blocked,
    iter_game_days,
    round_robin,
)
from services.schedule_models import (
    PlayoffBracket,
    RegularSchedulePlan,
    ScheduleConflictError,
    ScheduleError,
    ScheduleParticipant,
)


def make_participants(count: int) -> list[ScheduleParticipant]:
    return [
        ScheduleParticipant(
            id=index,
            club_id=100 + index,
            short_name=f"К{index}",
            full_name=f"Клуб {index}",
            premium_emoji_id=None,
            stadium_id=200 + index,
            stadium_name=f"Стадион {index}",
        )
        for index in range(1, count + 1)
    ]


def flat_matches(plan: RegularSchedulePlan):
    return [match for round_ in plan.rounds for match in round_.matches]


# --- Round Robin -------------------------------------------------------------


def test_round_robin_standard_ten_clubs_two_circles() -> None:
    rounds = round_robin(list(range(1, 11)), 2)
    assert len(rounds) == 18
    assert [item.number for item in rounds] == list(range(1, 19))
    pair_counter: Counter[tuple[int, int]] = Counter()
    for item in rounds:
        assert len(item.pairings) == 5
        assert item.bye_participant_id is None
        seen: set[int] = set()
        for pair in item.pairings:
            assert pair.home_participant_id != pair.away_participant_id
            assert pair.home_participant_id not in seen
            assert pair.away_participant_id not in seen
            seen.add(pair.home_participant_id)
            seen.add(pair.away_participant_id)
            pair_counter[(pair.home_participant_id, pair.away_participant_id)] += 1
    assert len(pair_counter) == 90
    assert set(pair_counter.values()) == {1}
    # В двух кругах каждая пара играет по разу дома и в гостях.
    for home in range(1, 11):
        for away in range(1, 11):
            if home == away:
                continue
            assert pair_counter[(home, away)] == 1
            assert pair_counter[(away, home)] == 1
    home_games = Counter(pair.home_participant_id for item in rounds for pair in item.pairings)
    assert set(home_games.values()) == {9}


def test_round_robin_odd_clubs_bye_and_single_circle() -> None:
    rounds = round_robin(list(range(1, 10)), 2)
    assert len(rounds) == 18
    pair_counter: Counter[tuple[int, int]] = Counter()
    byes: Counter[int] = Counter()
    for item in rounds:
        assert len(item.pairings) == 4
        assert item.bye_participant_id is not None
        byes[item.bye_participant_id] += 1
        seen: set[int] = set()
        for pair in item.pairings:
            assert pair.home_participant_id not in seen
            assert pair.away_participant_id not in seen
            seen.add(pair.home_participant_id)
            seen.add(pair.away_participant_id)
            pair_counter[(pair.home_participant_id, pair.away_participant_id)] += 1
    assert len(pair_counter) == 72
    assert set(pair_counter.values()) == {1}
    assert set(byes) == set(range(1, 10))
    assert sum(byes.values()) == 18

    single = round_robin(list(range(1, 7)), 1)
    assert len(single) == 5
    assert sum(len(item.pairings) for item in single) == 15
    pairs = {
        tuple(sorted((pair.home_participant_id, pair.away_participant_id)))
        for item in single
        for pair in item.pairings
    }
    assert len(pairs) == 15
    assert all(item.bye_participant_id is None for item in single)


def test_round_robin_three_circles_and_variable_club_counts() -> None:
    for clubs, circles in ((4, 1), (5, 1), (8, 2), (10, 3), (12, 2)):
        rounds = round_robin(list(range(1, clubs + 1)), circles)
        expected_rounds = (
            clubs * circles if clubs % 2
            else (clubs - 1) * circles
        )
        assert len(rounds) == expected_rounds, (clubs, circles)
        matches_per_round = clubs // 2
        total = sum(len(item.pairings) for item in rounds)
        assert total == clubs * (clubs - 1) // 2 * circles
        assert all(len(item.pairings) == matches_per_round for item in rounds)


def test_round_robin_rejects_bad_input() -> None:
    with pytest.raises(ScheduleError):
        round_robin([1], 1)
    with pytest.raises(ScheduleError):
        round_robin([1, 2], 0)
    with pytest.raises(ScheduleError):
        round_robin([1, 1], 1)


# --- Регулярный этап ---------------------------------------------------------


def test_generate_regular_standard_season() -> None:
    settings = default_season_settings()
    participants = make_participants(10)
    start = date(2027, 1, 2)
    plan = generate_regular_schedule(participants, settings, start)
    assert len(plan.rounds) == 18
    assert plan.match_count == 90
    assert plan.first_date >= start
    assert plan.last_date >= plan.first_date
    matches = flat_matches(plan)
    assert len(matches) == 90
    # Каждый клуб играет 18 матчей, каждый с каждым — дважды.
    per_participant = Counter()
    pairs = Counter()
    for match in matches:
        per_participant[match.home_participant_id] += 1
        per_participant[match.away_participant_id] += 1
        pairs[tuple(sorted((match.home_participant_id, match.away_participant_id)))] += 1
    assert set(per_participant.values()) == {18}
    assert len(pairs) == 45
    assert set(pairs.values()) == {2}
    # В одном туре клуб играет один раз; матчи тура не пересекаются по времени.
    for round_ in plan.rounds:
        assert round_.stage == "regular"
        assert round_.title == f"Тур {round_.round_number}"
        assert len(round_.matches) == 5
        seen: set[int] = set()
        day_times: list[tuple[date, time]] = []
        for match in round_.matches:
            assert match.home_participant_id not in seen
            assert match.away_participant_id not in seen
            seen.add(match.home_participant_id)
            seen.add(match.away_participant_id)
            assert match.home_club_id == 100 + match.home_participant_id
            assert match.home_label == f"Клуб {match.home_participant_id}"
            assert match.home_premium_emoji_id is None
            assert match.stadium_name is not None
            day_times.append((match.match_date, match.start_time))
        assert len(set(day_times)) == len(day_times)
    # Даты туров не убывают; матчи одного дня не выходят за лимит.
    dates = [match.match_date for match in matches]
    assert dates == sorted(dates)
    per_day = Counter(match.match_date for match in matches)
    assert max(per_day.values()) <= settings.max_matches_per_day
    # Дни матчей — только игровые дни недели (сб/вс для настроек по умолчанию).
    for day in per_day:
        assert day.isoweekday() in settings.game_weekdays


def test_generate_regular_odd_clubs_with_bye_round() -> None:
    settings = SeasonSettings(clubs_count=9, regular_rounds=2, game_weekdays=(6, 7))
    participants = make_participants(9)
    plan = generate_regular_schedule(participants, settings, date(2027, 1, 2))
    assert len(plan.rounds) == 18
    assert plan.match_count == 72
    for round_ in plan.rounds:
        assert len(round_.matches) == 4
        seen: set[int] = set()
        for match in round_.matches:
            assert match.home_participant_id not in seen
            assert match.away_participant_id not in seen
            seen.add(match.home_participant_id)
            seen.add(match.away_participant_id)
        # Ровно один клуб пропускает тур.
        assert len(seen) == 8
        assert len({item.id for item in participants} - seen) == 1


def test_generate_regular_single_circle() -> None:
    settings = SeasonSettings(
        clubs_count=6,
        regular_rounds=1,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1),),
    )
    plan = generate_regular_schedule(make_participants(6), settings, date(2027, 3, 6))
    assert len(plan.rounds) == 5
    assert plan.match_count == 15
    pairs = Counter(
        tuple(sorted((match.home_participant_id, match.away_participant_id)))
        for match in flat_matches(plan)
    )
    assert len(pairs) == 15
    assert set(pairs.values()) == {1}


def test_generate_regular_requires_exact_participants_count() -> None:
    settings = default_season_settings()
    with pytest.raises(ScheduleError, match="Участников"):
        generate_regular_schedule(make_participants(9), settings, date(2027, 1, 2))


def test_generate_regular_leap_and_common_years() -> None:
    settings = SeasonSettings(
        clubs_count=4,
        regular_rounds=1,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1),),
        game_weekdays=(1, 2, 3, 4, 5, 6, 7),
        max_matches_per_day=5,
    )
    leap = generate_regular_schedule(make_participants(4), settings, date(2028, 2, 28))
    leap_dates = sorted({match.match_date for match in flat_matches(leap)})
    assert leap_dates[0] == date(2028, 2, 28)
    assert date(2028, 2, 29) in leap_dates
    assert leap_dates == [
        date(2028, 2, 28),
        date(2028, 2, 29),
        date(2028, 3, 1),
    ]

    common = generate_regular_schedule(make_participants(4), settings, date(2027, 2, 28))
    common_dates = sorted({match.match_date for match in flat_matches(common)})
    assert common_dates == [
        date(2027, 2, 28),
        date(2027, 3, 1),
        date(2027, 3, 2),
    ]


def test_generate_regular_skips_off_and_reserve_dates_and_respects_day_limit() -> None:
    off = date(2027, 1, 9)
    reserve = date(2027, 1, 10)
    settings = SeasonSettings(
        clubs_count=4,
        regular_rounds=1,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1),),
        game_weekdays=(6, 7),
        game_day_start=time(18, 0),
        match_interval_minutes=45,
        max_matches_per_day=2,
        off_dates=(off,),
        reserve_dates=(reserve,),
    )
    plan = generate_regular_schedule(make_participants(4), settings, date(2027, 1, 2))
    matches = flat_matches(plan)
    assert len(matches) == 6
    per_day = Counter(match.match_date for match in matches)
    assert off not in per_day
    assert reserve not in per_day
    assert max(per_day.values()) <= 2
    # При лимите 2 матча в день 3 тура займут минимум 3 различных игровых дня.
    assert len(per_day) >= 3
    # Время слотов начинается с 18:00 с шагом 45 минут и не выходит за сутки.
    for day in per_day:
        day_matches = sorted(
            (match for match in matches if match.match_date == day),
            key=lambda item: item.start_time,
        )
        times = [match.start_time for match in day_matches]
        assert times[0] == time(18, 0)
        for index in range(1, len(times)):
            delta = (
                times[index].hour * 60 + times[index].minute
                - times[index - 1].hour * 60 - times[index - 1].minute
            )
            assert delta == 45


def test_generate_regular_split_round_across_days_when_daily_limit_small() -> None:
    settings = SeasonSettings(
        clubs_count=6,
        regular_rounds=1,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1),),
        game_weekdays=(6,),
        max_matches_per_day=1,
    )
    plan = generate_regular_schedule(make_participants(6), settings, date(2027, 1, 2))
    assert len(plan.rounds) == 5
    days = [match.match_date for item in plan.rounds for match in item.matches]
    # В каждом туре 3 матча, лимит 1 в день → каждому туру нужно 3 субботы.
    assert len(set(days)) == 15
    assert all(day.isoweekday() == 6 for day in days)
    # Тур не смешивается с другим туром в один день.
    day_to_rounds: dict[date, set[int]] = {}
    for item in plan.rounds:
        for match in item.matches:
            day_to_rounds.setdefault(match.match_date, set()).add(item.round_number)
    assert all(len(values) == 1 for values in day_to_rounds.values())


def test_iter_game_days_and_blocking_checks() -> None:
    settings = SeasonSettings(
        clubs_count=4,
        regular_rounds=1,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1),),
        game_weekdays=(6, 7),
        off_dates=(date(2027, 1, 9),),
        reserve_dates=(date(2027, 1, 10),),
    )
    days = list(iter_game_days(date(2027, 1, 2), settings))
    assert days[:4] == [
        date(2027, 1, 2),
        date(2027, 1, 3),
        date(2027, 1, 16),
        date(2027, 1, 17),
    ]
    assert date(2027, 1, 9) not in days
    assert date(2027, 1, 10) not in days

    assert is_date_blocked(date(2027, 1, 6), settings) is not None  # среда
    assert is_date_blocked(date(2027, 1, 9), settings) is not None  # выходная
    assert is_date_blocked(date(2027, 1, 10), settings) is not None  # резервная
    assert is_date_blocked(date(2027, 1, 2), settings) is None


def test_utc_conversion_and_lineup_deadline() -> None:
    settings = default_season_settings()
    kickoff = compute_kickoff_utc(date(2027, 1, 2), time(19, 0), settings.timezone)
    assert kickoff.isoformat() == "2027-01-02T16:00:00+00:00"
    from services.schedule_generator import compute_lineup_deadline_utc

    deadline = compute_lineup_deadline_utc(kickoff, settings.lineup_deadline_minutes)
    assert deadline.isoformat() == "2027-01-02T15:40:00+00:00"


# --- Плей-офф -----------------------------------------------------------------


def test_playoff_bracket_standard_format() -> None:
    settings = default_season_settings()
    bracket = build_playoff_bracket(settings, first_round_number=19)
    assert isinstance(bracket, PlayoffBracket)
    assert len(bracket.stages) == 3
    assert [stage.pairings_count for stage in bracket.stages] == [2, 2, 1]
    assert [stage.legs for stage in bracket.stages] == [2, 2, 1]
    assert [stage.round_number for stage in bracket.stages] == [19, 20, 21]
    assert len(bracket.matches) == 9
    titles = {(tie.stage_index, tie.tie_index): tie for tie in bracket.ties}
    qf1, qf2 = titles[(0, 0)], titles[(0, 1)]
    assert (qf1.home_label, qf1.away_label) == ("3-е место", "6-е место")
    assert (qf2.home_label, qf2.away_label) == ("4-е место", "5-е место")
    sf1, sf2 = titles[(1, 0)], titles[(1, 1)]
    assert sf1.home_label == "1-е место"
    assert "четвертьфинала (пара 2)" in sf1.away_label
    assert sf2.home_label == "2-е место"
    assert "четвертьфинала (пара 1)" in sf2.away_label
    final = titles[(2, 0)]
    assert final.home_label == "Победитель полуфинала (пара 1)"
    assert final.away_label == "Победитель полуфинала (пара 2)"
    # В парах по 2 матча хозяева меняются во втором матче.
    for tie_key in ((0, 0), (0, 1), (1, 0), (1, 1)):
        legs = sorted(
            (
                match
                for match in bracket.matches
                if (match.stage_index, match.tie_index) == tie_key
            ),
            key=lambda item: item.leg_number,
        )
        assert [match.leg_number for match in legs] == [1, 2]
        assert legs[0].home_label == legs[1].away_label
        assert legs[0].away_label == legs[1].home_label


def test_playoff_custom_format_and_validation() -> None:
    custom = SeasonSettings(
        clubs_count=8,
        regular_rounds=1,
        playoff_teams=8,
        playoff_stages=(
            PlayoffStage(code="quarterfinal", title="Четвертьфинал", matches=4),
            PlayoffStage(code="semifinal", title="Полуфинал", matches=2),
            PlayoffStage(code="final", title="Финал", matches=1),
        ),
    )
    assert custom.total_playoff_matches == 13
    bracket = build_playoff_bracket(custom, first_round_number=8)
    assert len(bracket.matches) == 13
    assert [stage.pairings_count for stage in bracket.stages] == [4, 2, 1]

    with pytest.raises(Exception):
        SeasonSettings(
            playoff_teams=5,
            playoff_stages=(
                PlayoffStage(code="quarterfinal", title="Четвертьфинал", matches=2),
                PlayoffStage(code="semifinal", title="Полуфинал", matches=2),
                PlayoffStage(code="final", title="Финал", matches=1),
            ),
        )
    with pytest.raises(Exception):
        SeasonSettings(
            playoff_teams=6,
            playoff_stages=(
                PlayoffStage(code="quarterfinal", title="Четвертьфинал", matches=2, byes=1),
                PlayoffStage(code="semifinal", title="Полуфинал", matches=2, byes=2),
                PlayoffStage(code="final", title="Финал", matches=1),
            ),
        )


def test_default_stage_dates_and_playoff_schedule() -> None:
    settings = default_season_settings()
    bracket = build_playoff_bracket(settings, first_round_number=19)
    after = date(2027, 2, 28)
    stage_dates = default_stage_dates(settings, bracket, after=after)
    assert set(stage_dates) == {"quarterfinal", "semifinal", "final"}
    assert stage_dates["quarterfinal"] > after
    assert stage_dates["semifinal"] > stage_dates["quarterfinal"]
    assert stage_dates["final"] > stage_dates["semifinal"]
    for day in stage_dates.values():
        assert day.isoweekday() in settings.game_weekdays
    plan = generate_playoff_schedule(bracket, settings, stage_dates)
    assert plan.match_count == 9
    assert [round_.round_number for round_ in plan.rounds] == [19, 20, 21]
    assert len(plan.rounds[0].matches) == 4
    assert len(plan.rounds[1].matches) == 4
    assert len(plan.rounds[2].matches) == 1
    # Никаких выдуманных результатов и команд: только плейсхолдеры.
    for round_ in plan.rounds:
        for match in round_.matches:
            assert match.home_participant_id is None
            assert match.away_participant_id is None
            assert match.home_club_id is None
            assert match.away_club_id is None
            assert match.home_label and match.away_label
            assert match.tie_key is not None
    final_match = plan.rounds[2].matches[0]
    assert final_match.match_date == stage_dates["final"]
    assert day_of(plan, "quarterfinal") == stage_dates["quarterfinal"]


def day_of(plan, stage_code: str) -> date:
    return min(
        match.match_date
        for round_ in plan.rounds
        if round_.stage_code == stage_code
        for match in round_.matches
    )


def test_playoff_schedule_rejects_blocked_dates_and_wrong_order() -> None:
    settings = default_season_settings()
    bracket = build_playoff_bracket(settings, first_round_number=19)
    dates = default_stage_dates(settings, bracket, after=date(2027, 2, 28))
    blocked = dict(dates)
    blocked["quarterfinal"] = date(2027, 3, 3)  # среда, не игровой день
    with pytest.raises(ScheduleConflictError):
        generate_playoff_schedule(bracket, settings, blocked)

    wrong_order = dict(dates)
    wrong_order["semifinal"] = wrong_order["quarterfinal"]
    with pytest.raises(ScheduleConflictError):
        generate_playoff_schedule(bracket, settings, wrong_order)

    reserve = dict(dates)
    reserve["final"] = date(2027, 3, 6)
    with pytest.raises(ScheduleConflictError):
        generate_playoff_schedule(bracket, settings, reserve)


def test_next_game_day_skips_blocked_dates() -> None:
    from services.schedule_generator import next_game_day

    settings = SeasonSettings(
        off_dates=(date(2027, 1, 2),),
        reserve_dates=(date(2027, 1, 3),),
    )
    assert next_game_day(date(2027, 1, 1), settings) == date(2027, 1, 9)
    assert date(2027, 1, 2) - date(2027, 1, 1) == timedelta(days=1)
