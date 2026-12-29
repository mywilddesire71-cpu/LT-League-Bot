"""Генераторы расписания Phase 03: Round Robin, игровые дни, плей-офф.

Модуль не зависит от SQLite и Telegram: принимает настройки сезона и
участников, возвращает детерминированные планы.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from services.league_models import SeasonSettings, format_date
from services.schedule_models import (
    STAGE_PLAYOFF,
    STAGE_REGULAR,
    GeneratedMatch,
    GeneratedRound,
    PlannedPlayoffMatch,
    PlannedPlayoffStage,
    PlannedTie,
    PlayoffBracket,
    PlayoffSchedulePlan,
    RegularSchedulePlan,
    RoundRobinPairing,
    RoundRobinRound,
    ScheduleConflictError,
    ScheduleError,
    ScheduleParticipant,
)

MAX_DAY_SEARCH = 366 * 20


# --- Время и даты ------------------------------------------------------------


def compute_kickoff_utc(match_date: date, start_time: time, timezone: str) -> datetime:
    """Местные дата/время матча → UTC (с учётом правил часового пояса)."""
    local = datetime.combine(match_date, start_time, tzinfo=ZoneInfo(timezone))
    return local.astimezone(UTC).replace(microsecond=0)


def compute_lineup_deadline_utc(kickoff_utc: datetime, minutes: int) -> datetime:
    """Время отписи = начало матча минус настроенный дедлайн."""
    if kickoff_utc.tzinfo is None:
        kickoff_utc = kickoff_utc.replace(tzinfo=UTC)
    return (kickoff_utc - timedelta(minutes=int(minutes))).replace(microsecond=0)


def match_time_bounds(settings: SeasonSettings, count: int) -> list[time]:
    """Времена слотов игрового дня: начало + i × интервал (в пределах суток)."""
    if count < 0:
        raise ScheduleError("Количество матчей в день не может быть отрицательным.")
    base = datetime(
        2000, 1, 1, settings.game_day_start.hour, settings.game_day_start.minute
    )
    slots: list[time] = []
    for index in range(count):
        value = base + timedelta(minutes=index * settings.match_interval_minutes)
        if value.date() != base.date():
            raise ScheduleConflictError(
                f"В день не помещается матчей: {count} (интервал "
                f"{settings.match_interval_minutes} мин, начало "
                f"{settings.game_day_start.strftime('%H:%M')}). "
                "Уменьшите максимум матчей в день или интервал."
            )
        slots.append(value.time())
    return slots


def is_game_weekday(value: date, settings: SeasonSettings) -> bool:
    return value.isoweekday() in set(settings.game_weekdays)


def is_date_blocked(
    value: date, settings: SeasonSettings, *, use_reserve_dates: bool = True
) -> str | None:
    """Возвращает причину, по которой дата не игровая, или None."""
    if not is_game_weekday(value, settings):
        return "дата не входит в выбранные игровые дни недели"
    if value in set(settings.off_dates):
        return "дата отмечена как выходная"
    if use_reserve_dates and value in set(settings.reserve_dates):
        return "дата зарезервирована под переносы"
    return None


def next_game_day(
    start: date,
    settings: SeasonSettings,
    *,
    use_reserve_dates: bool = True,
) -> date:
    """Ближайший игровой день не раньше start (выходные и резерв пропускаются)."""
    off_dates = set(settings.off_dates)
    reserve_dates = set(settings.reserve_dates) if use_reserve_dates else set()
    weekdays = set(settings.game_weekdays)
    cursor = start
    for _ in range(MAX_DAY_SEARCH):
        if cursor.isoweekday() in weekdays and cursor not in off_dates and cursor not in reserve_dates:
            return cursor
        cursor += timedelta(days=1)
    raise ScheduleError(
        "Не удалось найти игровой день: проверьте игровые дни недели и выходные даты."
    )


def iter_game_days(
    start: date,
    settings: SeasonSettings,
    *,
    use_reserve_dates: bool = True,
) -> Iterable[date]:
    """Поток игровых дней начиная с start (выходные и резерв пропускаются)."""
    cursor = next_game_day(start, settings, use_reserve_dates=use_reserve_dates)
    for _ in range(MAX_DAY_SEARCH):
        yield cursor
        cursor = next_game_day(
            cursor + timedelta(days=1), settings, use_reserve_dates=use_reserve_dates
        )


def seed_label(seed: int) -> str:
    """Обозначение места в регулярном этапе: «1-е место», «3-е место»."""
    return f"{seed}-е место"


def stage_genitive(title: str) -> str:
    """Название стадии в родительном падеже для «Победитель …»."""
    lowered = title.strip().lower()
    overrides = {
        "четвертьфинал": "четвертьфинала",
        "полуфинал": "полуфинала",
        "финал": "финала",
        "квалификация": "квалификации",
        "плей-офф": "плей-офф",
    }
    if lowered in overrides:
        return overrides[lowered]
    if lowered.endswith("финал"):
        return f"{lowered}а"
    if lowered.endswith("ия"):
        return f"{lowered[:-2]}ии"
    return lowered


# --- Round Robin -------------------------------------------------------------


def round_robin(
    participant_ids: Sequence[int], circles: int
) -> list[RoundRobinRound]:
    """Круговая система (метод круга) для чётного или нечётного числа слотов.

    - для чётного N в одном круге N−1 туров по N/2 матчей;
    - для нечётного N в одном круге N туров по (N−1)/2 матчей и один пропуск;
    - во 2-м, 4-м… круге хозяева и гости меняются местами;
    - пары внутри круга не повторяются, каждый слот играет с каждым один раз.
    """
    ids = [int(value) for value in participant_ids]
    if len(ids) < 2 or len(set(ids)) != len(ids):
        raise ScheduleError("Для генерации расписания нужно минимум 2 разных участника.")
    if not isinstance(circles, int) or isinstance(circles, bool) or circles < 1:
        raise ScheduleError("Количество кругов должно быть положительным целым числом.")

    count = len(ids)
    even = count % 2 == 0
    size = count if even else count + 1
    # Последний индекс в нечётном случае — фиктивный участник (пропуск тура).
    dummy = None if even else size - 1
    base = list(range(size))
    result: list[RoundRobinRound] = []
    round_number = 1
    for circle in range(circles):
        rotation = list(base)
        for local_round in range(size - 1):
            pairings: list[RoundRobinPairing] = []
            bye: int | None = None
            for index in range(size // 2):
                first = rotation[index]
                second = rotation[size - 1 - index]
                if (index + local_round) % 2 == 0:
                    home, away = first, second
                else:
                    home, away = second, first
                if circle % 2 == 1:
                    home, away = away, home
                if home == dummy or away == dummy:
                    real = away if home == dummy else home
                    bye = ids[real]
                    continue
                pairings.append(
                    RoundRobinPairing(
                        home_participant_id=ids[home],
                        away_participant_id=ids[away],
                    )
                )
            result.append(
                RoundRobinRound(
                    number=round_number,
                    pairings=tuple(pairings),
                    bye_participant_id=bye,
                )
            )
            round_number += 1
            rotation = [rotation[0], rotation[-1], *rotation[1:-1]]
    return result


def _round_title(number: int) -> str:
    return f"Тур {number}"


def generate_regular_schedule(
    participants: Sequence[ScheduleParticipant],
    settings: SeasonSettings,
    start_date: date,
) -> RegularSchedulePlan:
    """Строит регулярный этап: туры, даты, время, стадионы."""
    if len(participants) != settings.clubs_count:
        raise ScheduleError(
            f"Участников для генерации: {len(participants)}, а по настройкам сезона "
            f"требуется {settings.clubs_count}. Добавьте или уберите клубы в составе сезона."
        )
    by_id = {item.id: item for item in participants}
    rr_rounds = round_robin([item.id for item in participants], settings.regular_rounds)
    if len(rr_rounds) != settings.total_regular_rounds:
        raise ScheduleError("Внутренняя ошибка: число туров не совпало с настройками.")

    day_iter = iter_game_days(start_date, settings)
    current_day = next(day_iter)
    generated_rounds: list[GeneratedRound] = []
    all_dates: list[date] = []
    for rr_round in rr_rounds:
        pairings = list(rr_round.pairings)
        chunks: list[list[RoundRobinPairing]] = [
            pairings[index : index + settings.max_matches_per_day]
            for index in range(0, len(pairings), settings.max_matches_per_day)
        ] or [[]]
        round_matches: list[GeneratedMatch] = []
        for chunk in chunks:
            if not chunk:
                current_day = next(day_iter)
                continue
            slots = match_time_bounds(settings, len(chunk))
            # Ротация порядка матчей в дне: клубы равномернее получают ранние и поздние слоты.
            shift = (rr_round.number - 1) % len(chunk)
            ordered = chunk[shift:] + chunk[:shift]
            for slot_index, pairing in enumerate(ordered):
                home = by_id[pairing.home_participant_id]
                away = by_id[pairing.away_participant_id]
                round_matches.append(
                    GeneratedMatch(
                        round_number=rr_round.number,
                        stage=STAGE_REGULAR,
                        stage_code=STAGE_REGULAR,
                        match_date=current_day,
                        start_time=slots[slot_index],
                        home_participant_id=home.id,
                        away_participant_id=away.id,
                        home_club_id=home.club_id,
                        away_club_id=away.club_id,
                        home_label=home.full_name,
                        away_label=away.full_name,
                        home_premium_emoji_id=home.premium_emoji_id,
                        away_premium_emoji_id=away.premium_emoji_id,
                        stadium_id=home.stadium_id,
                        stadium_name=home.stadium_name,
                    )
                )
                all_dates.append(current_day)
            current_day = next(day_iter)
        round_matches.sort(key=lambda item: (item.match_date, item.start_time))
        generated_rounds.append(
            GeneratedRound(
                round_number=rr_round.number,
                stage=STAGE_REGULAR,
                stage_code=STAGE_REGULAR,
                title=_round_title(rr_round.number),
                matches=tuple(round_matches),
            )
        )

    matches = [match for item in generated_rounds for match in item.matches]
    return RegularSchedulePlan(
        rounds=tuple(generated_rounds),
        match_count=len(matches),
        first_date=min(all_dates),
        last_date=max(all_dates),
    )


# --- Плей-офф ----------------------------------------------------------------


def stage_legs(settings: SeasonSettings, stage_index: int) -> int:
    """Не финальные стадии играются дома и в гостях (2 матча на пару), финал — 1 матч."""
    return 2 if stage_index < len(settings.playoff_stages) - 1 else 1


def winner_label(stage_title: str, tie_index: int, tie_count: int) -> str:
    """«Победитель четвертьфинала» / «Победитель четвертьфинала (пара 1)»."""
    base = f"Победитель {stage_genitive(stage_title)}"
    if tie_count <= 1:
        return base
    return f"{base} (пара {tie_index + 1})"


@dataclass(frozen=True, slots=True)
class _Entrant:
    kind: str  # "seed" | "winner"
    seed: int | None
    source: tuple[int, int] | None
    label: str


def build_playoff_bracket(
    settings: SeasonSettings, *, first_round_number: int = 1
) -> PlayoffBracket:
    """Сетка плей-офф по настройкам сезона (без результатов и жёстких форматов).

    Как устроены пары:
    - прямые путёвки (byes) получают сильнейшие места (с 1-го);
    - первая стадия: сильнейшие против слабейших из оставшихся мест;
    - следующие стадии: участники упорядочены по силе (сначала прямые путёвки
      по возрастанию номера, затем победители пар предыдущей стадии в порядке
      сетки) и пары составляются «сильнейший — слабейший»;
    - для стандарта 6 команд это даёт: 1-е место против победителя пары 4–5,
      2-е место против победителя пары 3–6;
    - нефинальные стадии — два матча (дома и в гостях), финальная — один.
    """
    stages = list(settings.playoff_stages)
    stage_count = len(stages)
    if stage_count == 0:
        raise ScheduleError("В настройках сезона не заданы стадии плей-офф.")

    # Прямые путёвки получают лучшие места; распределяем от последней стадии назад.
    bye_seeds: list[list[int]] = [[] for _ in stages]
    next_seed = 1
    for index in range(stage_count - 1, 0, -1):
        count = stages[index].byes
        bye_seeds[index] = list(range(next_seed, next_seed + count))
        next_seed += count
    first_entrants = stages[0].matches * 2
    if next_seed + first_entrants - 1 != settings.playoff_teams or settings.playoff_teams < 2:
        raise ScheduleError(
            "Структура плей-офф не сходится с количеством команд: проверьте стадии и путёвки."
        )

    planned_stages: list[PlannedPlayoffStage] = []
    for index, stage in enumerate(stages):
        planned_stages.append(
            PlannedPlayoffStage(
                index=index,
                code=stage.code,
                title=stage.title,
                pairings_count=stage.matches,
                legs=stage_legs(settings, index),
                round_number=first_round_number + index,
            )
        )

    ties: list[PlannedTie] = []
    ties_by_stage: dict[int, list[PlannedTie]] = {}

    def add_tie(
        stage_index: int,
        tie_index: int,
        home: _Entrant,
        away: _Entrant,
    ) -> None:
        stage_info = planned_stages[stage_index]
        title = (
            stage_info.title
            if stage_info.pairings_count == 1
            else f"{stage_info.title} · пара {tie_index + 1}"
        )
        tie = PlannedTie(
            stage_index=stage_index,
            tie_index=tie_index,
            title=title,
            home_label=home.label,
            away_label=away.label,
            home_seed=home.seed,
            away_seed=away.seed,
            home_source=home.source,
            away_source=away.source,
        )
        ties.append(tie)
        ties_by_stage.setdefault(stage_index, []).append(tie)

    # Первая стадия: сильнейшие против слабейших из числа её участников.
    pool = list(range(next_seed, next_seed + first_entrants))
    for tie_index in range(stages[0].matches):
        home_seed = pool[tie_index]
        away_seed = pool[first_entrants - 1 - tie_index]
        add_tie(
            0,
            tie_index,
            _Entrant("seed", home_seed, None, seed_label(home_seed)),
            _Entrant("seed", away_seed, None, seed_label(away_seed)),
        )

    # Последующие стадии: прямые путёвки и победители пар предыдущей стадии.
    for stage_index in range(1, stage_count):
        stage = stages[stage_index]
        previous = planned_stages[stage_index - 1]
        previous_ties = ties_by_stage[stage_index - 1]
        entries: list[_Entrant] = [
            _Entrant("seed", seed, None, seed_label(seed))
            for seed in bye_seeds[stage_index]
        ]
        entries.extend(
            _Entrant(
                "winner",
                None,
                (stage_index - 1, tie.tie_index),
                winner_label(previous.title, tie.tie_index, previous.pairings_count),
            )
            for tie in previous_ties
        )
        if len(entries) != stage.matches * 2:
            raise ScheduleError(
                f"Стадия «{stage.title}»: участников {len(entries)}, ожидалось {stage.matches * 2}."
            )
        for tie_index in range(stage.matches):
            home = entries[tie_index]
            away = entries[len(entries) - 1 - tie_index]
            add_tie(stage_index, tie_index, home, away)

    matches: list[PlannedPlayoffMatch] = []
    for tie in ties:
        legs = planned_stages[tie.stage_index].legs
        stage_code = planned_stages[tie.stage_index].code
        matches.append(
            PlannedPlayoffMatch(
                stage_index=tie.stage_index,
                stage_code=stage_code,
                tie_index=tie.tie_index,
                leg_number=1,
                home_label=tie.home_label,
                away_label=tie.away_label,
                home_seed=tie.home_seed,
                away_seed=tie.away_seed,
                home_source=tie.home_source,
                away_source=tie.away_source,
            )
        )
        if legs == 2:
            matches.append(
                PlannedPlayoffMatch(
                    stage_index=tie.stage_index,
                    stage_code=stage_code,
                    tie_index=tie.tie_index,
                    leg_number=2,
                    home_label=tie.away_label,
                    away_label=tie.home_label,
                    home_seed=tie.away_seed,
                    away_seed=tie.home_seed,
                    home_source=tie.away_source,
                    away_source=tie.home_source,
                )
            )
    return PlayoffBracket(
        stages=tuple(planned_stages), ties=tuple(ties), matches=tuple(matches)
    )


def _stage_day_plan(
    bracket: PlayoffBracket,
    stage: PlannedPlayoffStage,
    settings: SeasonSettings,
    start: date,
) -> list[tuple[date, list[PlannedPlayoffMatch]]]:
    """Раскладывает матчи стадии по дням: сначала первые матчи пар, затем ответные.

    Матчи одной пары (две ноги) никогда не попадают в один день; лимит матчей
    в день соблюдается. Дата start — первый игровой день стадии.
    """
    stage_matches = [match for match in bracket.matches if match.stage_index == stage.index]
    if not stage_matches:
        return []
    max_leg = max(match.leg_number for match in stage_matches)
    days: list[tuple[date, list[PlannedPlayoffMatch]]] = []
    day = start
    first_chunk = True
    for leg in range(1, max_leg + 1):
        leg_matches = sorted(
            (match for match in stage_matches if match.leg_number == leg),
            key=lambda item: (item.tie_index, item.leg_number),
        )
        chunks = [
            leg_matches[index : index + settings.max_matches_per_day]
            for index in range(0, len(leg_matches), settings.max_matches_per_day)
        ]
        for chunk in chunks:
            if not first_chunk:
                day = next_game_day(day + timedelta(days=1), settings)
            first_chunk = False
            days.append((day, chunk))
    return days


def default_stage_dates(
    settings: SeasonSettings, bracket: PlayoffBracket, *, after: date | None = None
) -> dict[str, date]:
    """Предлагает даты стадий: последовательно, начиная строго после `after`.

    Если `after` не передан, берётся сегодняшняя дата (первый игровой день —
    не раньше сегодняшнего). Каждая следующая стадия начинается на игровой
    день после окончания предыдущей; резервные и выходные дни пропускаются.
    """
    result: dict[str, date] = {}
    cursor = (after + timedelta(days=1)) if after is not None else date.today()
    for stage in bracket.stages:
        start = next_game_day(cursor, settings)
        result[stage.code] = start
        days = _stage_day_plan(bracket, stage, settings, start)
        last_day = days[-1][0] if days else start
        cursor = last_day + timedelta(days=1)
    return result


def generate_playoff_schedule(
    bracket: PlayoffBracket,
    settings: SeasonSettings,
    stage_dates: Mapping[str, date],
) -> PlayoffSchedulePlan:
    """Раскладывает матчи плей-офф по датам стадий и игровым слотам."""
    if not bracket.stages:
        raise ScheduleError("Сетка плей-офф пуста.")
    rounds: list[GeneratedRound] = []
    all_dates: list[date] = []
    previous_last_day: date | None = None
    for stage in bracket.stages:
        raw_start = stage_dates.get(stage.code)
        if isinstance(raw_start, datetime) or not isinstance(raw_start, date):
            raise ScheduleError(f"Не выбрана дата старта стадии «{stage.title}».")
        start = raw_start
        reason = is_date_blocked(start, settings)
        if reason:
            raise ScheduleConflictError(
                f"Дата {format_date(start)} не подходит для старта стадии "
                f"«{stage.title}»: {reason}."
            )
        if previous_last_day is not None and start <= previous_last_day:
            raise ScheduleConflictError(
                f"Стадия «{stage.title}» должна начинаться позже окончания предыдущей "
                f"стадии (после {format_date(previous_last_day)})."
            )
        day_plan = _stage_day_plan(bracket, stage, settings, start)
        generated_matches: list[GeneratedMatch] = []
        for day, chunk in day_plan:
            slots = match_time_bounds(settings, len(chunk))
            for slot_index, planned in enumerate(chunk):
                generated_matches.append(
                    GeneratedMatch(
                        round_number=stage.round_number,
                        stage=STAGE_PLAYOFF,
                        stage_code=stage.code,
                        match_date=day,
                        start_time=slots[slot_index],
                        home_participant_id=None,
                        away_participant_id=None,
                        home_club_id=None,
                        away_club_id=None,
                        home_label=planned.home_label,
                        away_label=planned.away_label,
                        home_premium_emoji_id=None,
                        away_premium_emoji_id=None,
                        stadium_id=None,
                        stadium_name="",
                        tie_key=(planned.stage_index, planned.tie_index),
                        leg_number=planned.leg_number,
                    )
                )
                all_dates.append(day)
        if not generated_matches:
            continue
        generated_matches.sort(
            key=lambda item: (item.match_date, item.start_time, item.leg_number, item.tie_key or (0, 0))
        )
        rounds.append(
            GeneratedRound(
                round_number=stage.round_number,
                stage=STAGE_PLAYOFF,
                stage_code=stage.code,
                title=stage.title,
                matches=tuple(generated_matches),
            )
        )
        previous_last_day = max(item.match_date for item in generated_matches)

    matches = [match for item in rounds for match in item.matches]
    if not matches:
        raise ScheduleError("Не удалось построить матчи плей-офф: проверьте стадии.")
    return PlayoffSchedulePlan(
        rounds=tuple(rounds),
        match_count=len(matches),
        first_date=min(all_dates),
        last_date=max(all_dates),
    )


__all__ = [
    "build_playoff_bracket",
    "compute_kickoff_utc",
    "compute_lineup_deadline_utc",
    "default_stage_dates",
    "generate_playoff_schedule",
    "generate_regular_schedule",
    "is_date_blocked",
    "is_game_weekday",
    "iter_game_days",
    "match_time_bounds",
    "next_game_day",
    "round_robin",
    "seed_label",
    "stage_genitive",
    "stage_legs",
    "winner_label",
]
