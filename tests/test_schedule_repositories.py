"""Интеграционные тесты репозитория расписания Phase 03 на настоящем SQLite."""

from __future__ import annotations

from collections import Counter
from datetime import date, time, timedelta
from itertools import islice
from zoneinfo import ZoneInfo

import pytest

from database.db import Database
from database.league_repositories import (
    ClubRepository,
    InvalidStateError,
    NotFoundError,
    SeasonRepository,
    StadiumRepository,
)
from database.schedule_records import ScheduleMatchRecord
from database.schedule_repositories import ScheduleRepository
from services.league_models import (
    PlayoffStage,
    SeasonSettings,
    default_season_settings,
)
from services.schedule_generator import iter_game_days
from services.schedule_models import (
    MATCH_STATUS_CANCELLED,
    MATCH_STATUS_FINISHED,
    ScheduleConflictError,
    ScheduleError,
)
from tests.fakes import ADMIN_ID

ACTOR = ADMIN_ID


async def make_standard_season(
    db: Database,
    *,
    settings: SeasonSettings | None = None,
    start: date = date(2027, 1, 2),
    clubs: int = 10,
    activate: bool = True,
    generate: bool = True,
):
    seasons = SeasonRepository(db)
    clubs_repo = ClubRepository(db)
    season = await seasons.create(
        name="Сезон 2027",
        number=1,
        start_date=start,
        settings=settings or default_season_settings(),
        created_by=ACTOR,
    )
    clubs_records = []
    participants = []
    for index in range(1, clubs + 1):
        club = await clubs_repo.create(
            full_name=f"Клуб {index}",
            short_name=f"К{index}",
            actor_id=ACTOR,
        )
        clubs_records.append(club)
        participants.append(
            await seasons.add_participant(season.id, club.id, actor_id=ACTOR)
        )
    if activate:
        await seasons.activate(season.id, actor_id=ACTOR)
    schedule = ScheduleRepository(db)
    version = None
    if generate:
        version = await schedule.generate_regular(season.id, actor_id=ACTOR)
    return season, participants, clubs_records, schedule, version


async def set_match_status(
    db: Database,
    match_id: int,
    status: str,
    *,
    match_date: date | None = None,
    kickoff_at: str | None = None,
) -> None:
    if match_date is not None and kickoff_at is None:
        kickoff_at = f"{match_date.isoformat()}T16:00:00+00:00"
    await db.execute(
        "UPDATE schedule_matches SET status = ?, match_date = COALESCE(?, match_date), "
        "kickoff_at = COALESCE(?, kickoff_at) WHERE id = ?",
        (status, match_date.isoformat() if match_date else None, kickoff_at, match_id),
    )


async def get_match(db: Database, schedule: ScheduleRepository, match_id: int) -> ScheduleMatchRecord:
    ctx = await schedule.get_match_context(match_id)
    assert ctx is not None
    return ctx[0]


# --- Генерация и просмотр -----------------------------------------------------


async def test_generate_regular_standard_season_and_views(database: Database) -> None:
    season, participants, clubs, schedule, version = await make_standard_season(database)
    assert version is not None
    assert version.version == 1
    assert version.status == "current"

    overview = await schedule.overview(season.id)
    assert overview.version is not None
    assert overview.rounds_count == 18
    assert overview.regular_rounds == 18
    assert overview.playoff_rounds == 0
    assert overview.matches_count == 90
    assert overview.regular_matches == 90
    assert overview.playoff_matches == 0
    assert overview.status_counts == {"scheduled": 90}
    assert overview.first_date == date(2027, 1, 2)
    assert overview.last_date is not None and overview.last_date >= overview.first_date

    rounds = await schedule.rounds(season.id)
    assert len(rounds) == 18
    assert [item.round_number for item in rounds] == list(range(1, 19))
    assert all(item.stage == "regular" and item.title == f"Тур {item.round_number}" for item in rounds)
    assert all(item.matches_count == 5 for item in rounds)

    matches = await schedule.list_matches(season.id)
    assert len(matches) == 90
    assert len({item.id for item in matches}) == 90
    per_participant = Counter()
    pairs = Counter()
    for item in matches:
        assert item.status == "scheduled"
        assert item.stage == "regular"
        assert item.stage_code == "regular"
        assert item.original_date is None
        assert item.round_number in range(1, 19)
        assert item.lineup_deadline_at == item.kickoff_at - timedelta(minutes=20)
        # 19:00 Europe/Moscow = 16:00 UTC; проверяем обратное преобразование.
        local_kickoff = item.kickoff_at.astimezone(ZoneInfo("Europe/Moscow"))
        assert local_kickoff.date() == item.match_date
        assert local_kickoff.time() == item.start_time
        assert item.kickoff_at.utcoffset() == timedelta(0)
        per_participant[item.home_participant_id] += 1
        per_participant[item.away_participant_id] += 1
        pairs[tuple(sorted((item.home_participant_id, item.away_participant_id)))] += 1
    assert set(per_participant.values()) == {18}
    assert len(pairs) == 45 and set(pairs.values()) == {2}
    per_day = Counter(item.match_date for item in matches)
    assert max(per_day.values()) <= 5

    first_round = await schedule.matches_for_round(season.id, 1)
    assert len(first_round) == 5
    assert first_round[0].match_date == date(2027, 1, 2)
    record = await schedule.get_round(season.id, 1)
    assert record is not None and record.first_date == date(2027, 1, 2)
    assert record.last_date == record.first_date

    day_matches = await schedule.matches_for_date(season.id, date(2027, 1, 2))
    assert [item.id for item in day_matches] == [item.id for item in first_round]
    assert await schedule.matches_for_date(season.id, date(2027, 4, 21)) == []

    participant = participants[0]
    club_matches = await schedule.matches_for_club(season.id, clubs[0].id)
    participant_matches = await schedule.matches_for_participant(season.id, participant.id)
    assert len(club_matches) == 18
    assert len(participant_matches) == 18
    assert [item.id for item in club_matches] == [item.id for item in participant_matches]
    assert all(
        participant.id in (item.home_participant_id, item.away_participant_id)
        for item in participant_matches
    )

    upcoming = await schedule.upcoming_matches(season.id, after=date(2027, 1, 2), limit=4)
    assert len(upcoming) == 4
    assert all(item.match_date >= date(2027, 1, 2) for item in upcoming)
    assert [item.id for item in upcoming] == [item.id for item in matches[:4]]
    later = await schedule.upcoming_matches(season.id, after=date(2027, 1, 3), limit=4)
    assert len(later) == 4
    assert all(item.match_date >= date(2027, 1, 3) for item in later)
    assert later[0].match_date > date(2027, 1, 2)
    assert overview.next_match is not None
    assert overview.next_match.match_date == date(2027, 1, 2)

    counts = await schedule.calendar_counts(season.id)
    assert sum(counts.values()) == 90
    assert counts[date(2027, 1, 2)] == 5

    history_rows, total = await schedule.history(season.id, page=1, per_page=5)
    assert total == 1
    assert [item.action for item in history_rows] == ["schedule_generated"]
    audit = await database.fetchall(
        "SELECT action, entity_type FROM audit_log WHERE season_id = ? ORDER BY id",
        (season.id,),
    )
    assert any(row["action"] == "schedule_generated" for row in audit)


async def test_preview_regular_and_regenerate_rules(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(
        database, generate=False
    )
    preview = await schedule.preview_regular(season.id)
    assert preview.match_count == 90
    assert len(preview.rounds) == 18
    assert preview.first_date == date(2027, 1, 2)

    v1 = await schedule.generate_regular(season.id, actor_id=ACTOR)
    assert v1.version == 1
    assert v1.status == "current"
    v2 = await schedule.generate_regular(season.id, actor_id=ACTOR, note="повтор")
    assert v2.version == 2
    assert v2.note == "повтор"
    versions = await schedule.list_versions(season.id)
    assert [(item.version, item.status) for item in versions] == [
        (2, "current"),
        (1, "archived"),
    ]
    assert (await schedule.list_matches(season.id, version_id=v1.id)) and len(
        await schedule.list_matches(season.id, version_id=v1.id)
    ) == 90
    assert len(await schedule.list_matches(season.id)) == 90
    assert (await schedule.get_current_version(season.id)).id == v2.id  # type: ignore[union-attr]

    # Защищённый матч запрещает повторную генерацию.
    first = (await schedule.list_matches(season.id))[0]
    await set_match_status(database, first.id, MATCH_STATUS_FINISHED)
    with pytest.raises(InvalidStateError, match="Повторная генерация запрещена"):
        await schedule.generate_regular(season.id, actor_id=ACTOR)
    with pytest.raises(InvalidStateError, match="Повторная генерация запрещена"):
        await schedule.preview_regular(season.id)

    # Начавшийся матч (kickoff в прошлом) тоже запрещает перегенерацию.
    await set_match_status(database, first.id, "scheduled")
    await database.execute(
        "UPDATE schedule_matches SET kickoff_at = ? WHERE id = ?",
        ("2020-01-01T00:00:00+00:00", first.id),
    )
    with pytest.raises(InvalidStateError, match="до начала первого матча"):
        await schedule.generate_regular(season.id, actor_id=ACTOR)


async def test_regular_requires_open_season_and_participants(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(
        database, generate=False
    )
    await database.execute("UPDATE seasons SET status = 'finished' WHERE id = ?", (season.id,))
    with pytest.raises(InvalidStateError):
        await schedule.generate_regular(season.id, actor_id=ACTOR)
    with pytest.raises(InvalidStateError):
        await schedule.preview_regular(season.id)


# --- Ручное изменение и переносы ----------------------------------------------


async def test_edit_match_date_time_stadium_and_restore_status(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    stadiums = StadiumRepository(database)
    stadium = await stadiums.create(name="Тест-Арена", city="Москва", actor_id=ACTOR)
    matches = await schedule.list_matches(season.id)
    target = matches[0]
    original_date = target.match_date
    original_time = target.start_time

    new_date = date(2027, 6, 5)  # свободная суббота после регулярного этапа
    preview = await schedule.preview_edit_match(
        season.id, target.id, match_date=new_date, start_time=time(20, 0)
    )
    assert preview.action == "match_edited"
    assert preview.can_apply is True
    assert len(preview.changes) == 1
    change = preview.changes[0]
    assert change.match_id == target.id
    assert change.old_date == original_date
    assert change.new_date == new_date
    assert change.old_time == original_time
    assert change.new_time == time(20, 0)
    assert change.old_status == "scheduled"
    assert change.new_status == "postponed"
    assert preview.extra["params"]["op"] == "edit"
    assert preview.extra["params"]["match_date"] == new_date
    assert preview.extra["params"]["start_time"] == time(20, 0)

    entry = await schedule.apply_operation(
        season.id, preview.extra["params"], actor_id=ACTOR
    )
    assert entry.action == "match_edited"
    assert entry.matches_count == 1
    assert entry.undoable is True
    assert entry.version_id is not None

    updated = await get_match(database, schedule, target.id)
    assert updated.id == target.id
    assert updated.match_date == new_date
    assert updated.start_time == time(20, 0)
    assert updated.status == "postponed"
    assert updated.original_date == original_date
    assert updated.original_time == original_time
    assert updated.kickoff_at.isoformat() == "2027-06-05T17:00:00+00:00"
    assert updated.lineup_deadline_at.isoformat() == "2027-06-05T16:40:00+00:00"
    assert [item.id for item in await schedule.matches_for_date(season.id, new_date)] == [target.id]
    assert all(item.id != target.id for item in await schedule.matches_for_date(season.id, original_date))

    # Изменение времени без смены даты не трогает original_date.
    preview2 = await schedule.preview_edit_match(
        season.id, target.id, start_time=time(21, 15)
    )
    assert preview2.can_apply is True
    await schedule.apply_operation(season.id, preview2.extra["params"], actor_id=ACTOR)
    updated = await get_match(database, schedule, target.id)
    assert updated.start_time == time(21, 15)
    assert updated.match_date == new_date
    assert updated.status == "postponed"
    assert updated.kickoff_at.isoformat() == "2027-06-05T18:15:00+00:00"
    assert updated.lineup_deadline_at.isoformat() == "2027-06-05T17:55:00+00:00"

    # Возврат к исходным дате и времени возвращает статус «Запланирован».
    preview3 = await schedule.preview_edit_match(
        season.id, target.id, match_date=original_date, start_time=original_time
    )
    await schedule.apply_operation(season.id, preview3.extra["params"], actor_id=ACTOR)
    restored = await get_match(database, schedule, target.id)
    assert restored.match_date == original_date
    assert restored.start_time == original_time
    assert restored.status == "scheduled"

    # Стадион: назначение и сброс.
    preview4 = await schedule.preview_edit_match(
        season.id, target.id, stadium_id=stadium.id, stadium_name=stadium.name
    )
    assert preview4.can_apply is True
    await schedule.apply_operation(season.id, preview4.extra["params"], actor_id=ACTOR)
    updated = await get_match(database, schedule, target.id)
    assert updated.stadium_id == stadium.id
    assert updated.stadium_name == "Тест-Арена"
    assert updated.match_date == original_date
    assert updated.start_time == original_time
    assert updated.status == "scheduled"

    preview5 = await schedule.preview_edit_match(
        season.id, target.id, stadium_id=None, stadium_name=""
    )
    await schedule.apply_operation(season.id, preview5.extra["params"], actor_id=ACTOR)
    updated = await get_match(database, schedule, target.id)
    assert updated.stadium_id is None
    assert updated.stadium_name == ""

    # Без выбранных изменений операция блокируется.
    empty = await schedule.preview_edit_match(season.id, target.id)
    assert empty.can_apply is False
    assert empty.blocked
    with pytest.raises(ScheduleError):
        await schedule.apply_operation(season.id, empty.extra["params"], actor_id=ACTOR)

    with pytest.raises(NotFoundError):
        await schedule.preview_edit_match(season.id, 999999, match_date=new_date)


async def test_edit_protected_match_is_blocked_and_finished_is_untouched(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    matches = await schedule.list_matches(season.id)
    target = matches[0]
    await set_match_status(database, target.id, MATCH_STATUS_FINISHED)
    for status in ("finished", "awaiting_result", "cancelled"):
        await set_match_status(database, target.id, status)
        preview = await schedule.preview_edit_match(
            season.id, target.id, match_date=date(2027, 6, 5)
        )
        assert preview.can_apply is False
        assert preview.blocked
        assert preview.protected_count == 1
        with pytest.raises((ScheduleError, ScheduleConflictError)):
            await schedule.apply_operation(
                season.id, preview.extra["params"], actor_id=ACTOR
            )
    after = await get_match(database, schedule, target.id)
    assert after.match_date == target.match_date
    assert after.status == "cancelled"


async def test_postpone_match_conflict_and_apply(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    matches = await schedule.list_matches(season.id)
    target = matches[0]
    participant_id = target.home_participant_id
    same_player_matches = await schedule.matches_for_participant(season.id, participant_id)
    other = same_player_matches[1]
    assert other.match_date != target.match_date

    # Перенос на дату, когда участник уже играет, — конфликт.
    conflict = await schedule.preview_postpone_match(season.id, target.id, other.match_date)
    assert conflict.can_apply is False
    assert any("два матча" in text or "одновременно" in text for text in conflict.conflicts)
    with pytest.raises(ScheduleConflictError):
        await schedule.postpone_match(
            season.id, target.id, other.match_date, actor_id=ACTOR
        )
    assert (await get_match(database, schedule, target.id)).match_date == target.match_date

    # Перенос на свободную дату с другим (допустимым) временем.
    new_date = date(2027, 6, 5)
    preview = await schedule.preview_postpone_match(
        season.id, target.id, new_date, new_time=time(20, 0)
    )
    assert preview.action == "match_postponed"
    assert preview.can_apply is True
    assert preview.changes[0].new_status == "postponed"
    entry = await schedule.postpone_match(
        season.id, target.id, new_date, new_time=time(20, 0), actor_id=ACTOR
    )
    assert entry.action == "match_postponed"
    assert entry.matches_count == 1
    updated = await get_match(database, schedule, target.id)
    assert updated.match_date == new_date
    assert updated.start_time == time(20, 0)
    assert updated.status == "postponed"
    assert updated.original_date == target.match_date
    assert updated.original_time == target.start_time
    assert updated.kickoff_at.isoformat() == "2027-06-05T17:00:00+00:00"
    assert updated.lineup_deadline_at.isoformat() == "2027-06-05T16:40:00+00:00"

    # Время раньше начала игрового дня запрещено.
    early = await schedule.preview_postpone_match(
        season.id, target.id, date(2027, 6, 6), new_time=time(18, 0)
    )
    assert early.can_apply is False
    assert early.blocked or early.conflicts

    # Выходной/неигровой день для переноса тура запрещён.
    bad_day = await schedule.preview_postpone_round(season.id, 2, date(2027, 6, 9))
    assert bad_day.can_apply is False
    assert bad_day.conflicts


async def test_postpone_round_moves_all_matches_and_keeps_history(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    old_round_matches = await schedule.matches_for_round(season.id, 2)
    assert len(old_round_matches) == 5
    old_dates = {item.id: item.match_date for item in old_round_matches}

    new_date = date(2027, 6, 5)
    preview = await schedule.preview_postpone_round(season.id, 2, new_date)
    assert preview.action == "round_postponed"
    assert preview.can_apply is True
    assert len(preview.changes) == 5
    assert preview.extra["params"]["round_number"] == 2

    entry = await schedule.postpone_round(season.id, 2, new_date, actor_id=ACTOR)
    assert entry.action == "round_postponed"
    assert entry.matches_count == 5
    for item in old_round_matches:
        updated = await get_match(database, schedule, item.id)
        assert updated.match_date == new_date
        assert updated.status == "postponed"
        assert updated.original_date == old_dates[item.id]
        assert updated.start_time == item.start_time
        assert updated.id == item.id
    round_record = await schedule.get_round(season.id, 2)
    assert round_record is not None
    assert round_record.first_date == new_date
    assert round_record.last_date == new_date
    # Другие туры не изменились.
    untouched = await schedule.matches_for_round(season.id, 1)
    assert all(item.status == "scheduled" for item in untouched)


async def test_shift_season_and_undo(database: Database) -> None:
    settings = default_season_settings()
    season, participants, clubs, schedule, _version = await make_standard_season(
        database, settings=settings
    )
    before = await schedule.list_matches(season.id)
    delta = 7
    preview = await schedule.preview_shift_season(
        season.id, delta, from_date=date(2027, 1, 2)
    )
    assert preview.action == "season_shifted"
    assert preview.can_apply is True
    assert len(preview.changes) == 90
    assert preview.extra["params"] == {
        "op": "shift_season",
        "delta_days": 7,
        "from_date": date(2027, 1, 2),
    }
    expected_days = list(islice(iter_game_days(date(2027, 1, 2), settings), 30))
    day_index = {day: index for index, day in enumerate(expected_days)}
    after = await schedule.shift_season(
        season.id, delta, from_date=date(2027, 1, 2), actor_id=ACTOR
    )
    assert after.action == "season_shifted"
    assert after.matches_count == 90
    shifted = await schedule.list_matches(season.id)
    for old, new in zip(before, shifted, strict=True):
        assert new.id == old.id
        assert new.match_date == expected_days[day_index[old.match_date] + 7]
        assert new.status == "postponed"
        assert new.original_date == old.match_date
        assert new.start_time == old.start_time
        assert new.lineup_deadline_at == new.kickoff_at - timedelta(minutes=20)
        assert new.match_date.isoweekday() in (6, 7)

    # Отмена последнего изменения возвращает исходные даты и статусы.
    undone = await schedule.undo_last(season.id, actor_id=ACTOR)
    assert undone.action == "undo"
    assert undone.undoable is False
    restored = await schedule.list_matches(season.id)
    for old, new in zip(before, restored, strict=True):
        assert new.id == old.id
        assert new.match_date == old.match_date
        assert new.start_time == old.start_time
        assert new.status == old.status
        assert new.original_date == old.original_date
        assert new.original_time == old.original_time
    original_entry = await schedule.history_entry(after.id)
    assert original_entry is not None
    assert original_entry.undone_at is not None
    assert original_entry.undone_by == ACTOR
    with pytest.raises(InvalidStateError):
        await schedule.undo_last(season.id, actor_id=ACTOR)


async def test_shift_season_protects_finished_matches(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    matches = await schedule.list_matches(season.id)
    finished = matches[0]
    await set_match_status(database, finished.id, MATCH_STATUS_FINISHED)
    preview = await schedule.preview_shift_season(
        season.id, 7, from_date=finished.match_date
    )
    assert preview.protected_count == 1
    assert all(change.match_id != finished.id for change in preview.changes)
    await schedule.shift_season(season.id, 7, from_date=finished.match_date, actor_id=ACTOR)
    after = await get_match(database, schedule, finished.id)
    assert after.match_date == finished.match_date
    assert after.status == MATCH_STATUS_FINISHED
    other_after = await get_match(database, schedule, matches[1].id)
    assert other_after.match_date > matches[1].match_date


async def test_undo_only_latest_change_and_protection(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    matches = await schedule.list_matches(season.id)
    first, second = matches[0], matches[1]

    entry_a = await schedule.edit_match(
        season.id, first.id, match_date=date(2027, 6, 5), actor_id=ACTOR
    )
    entry_b = await schedule.edit_match(
        season.id, second.id, match_date=date(2027, 6, 6), actor_id=ACTOR
    )
    assert entry_a.id < entry_b.id

    # Нельзя отменить не последнее изменение.
    with pytest.raises(InvalidStateError, match="последнее изменение"):
        await schedule.undo_last(season.id, actor_id=ACTOR, history_id=entry_a.id)

    last, problem = await schedule.undo_preview(season.id)
    assert last is not None and last.id == entry_b.id
    assert problem == ""
    undone = await schedule.undo_last(season.id, actor_id=ACTOR)
    assert undone.before["matches"][0]["id"] == second.id  # type: ignore[index]
    assert (await get_match(database, schedule, second.id)).match_date == second.match_date
    assert (await get_match(database, schedule, first.id)).match_date == date(2027, 6, 5)

    # Защищённый матч нельзя откатить.
    await set_match_status(database, first.id, MATCH_STATUS_FINISHED)
    blocked, problem = await schedule.undo_preview(season.id)
    assert blocked is not None and blocked.id == entry_a.id
    assert "защищ" in problem.lower() or "нельзя" in problem.lower()
    with pytest.raises((ScheduleError, ScheduleConflictError, InvalidStateError)):
        await schedule.undo_last(season.id, actor_id=ACTOR)

    # Применение операции на защищённый матч не проходит.
    preview = await schedule.preview_edit_match(
        season.id, first.id, match_date=date(2027, 6, 12)
    )
    assert preview.can_apply is False
    with pytest.raises((ScheduleError, ScheduleConflictError)):
        await schedule.apply_operation(season.id, preview.extra["params"], actor_id=ACTOR)


# --- Резерв, интервал, время начала дня --------------------------------------


async def test_reserve_match_round_and_validation(database: Database) -> None:
    reserve = date(2027, 6, 5)
    reserve_round = date(2027, 6, 6)
    settings = SeasonSettings(reserve_dates=(reserve, reserve_round))
    season, participants, clubs, schedule, version = await make_standard_season(
        database, settings=settings
    )
    assert version is not None
    assert version.reserve_dates == (reserve, reserve_round)
    matches = await schedule.list_matches(season.id)
    target = matches[0]

    # Не резервная дата блокируется.
    bad = await schedule.preview_reserve(season.id, date(2027, 6, 12), match_id=target.id)
    assert bad.can_apply is False
    assert any("не входит в резервные" in text for text in bad.blocked)

    preview = await schedule.preview_reserve(season.id, reserve, match_id=target.id)
    assert preview.action == "match_reserve"
    assert preview.can_apply is True
    assert preview.extra["params"] == {
        "op": "reserve",
        "reserve_date": reserve,
        "match_id": target.id,
    }
    entry = await schedule.move_to_reserve(
        season.id, reserve, match_id=target.id, actor_id=ACTOR
    )
    assert entry.action == "match_reserve"
    updated = await get_match(database, schedule, target.id)
    assert updated.match_date == reserve
    assert updated.status == "postponed"
    assert updated.original_date == target.match_date
    assert updated.original_time == target.start_time

    # Целый тур на резервный день.
    round2 = await schedule.matches_for_round(season.id, 2)
    preview_round = await schedule.preview_reserve(
        season.id, reserve_round, round_number=2
    )
    assert preview_round.can_apply is True
    assert len(preview_round.changes) == len(round2)
    await schedule.move_to_reserve(
        season.id, reserve_round, round_number=2, actor_id=ACTOR
    )
    for item in round2:
        moved = await get_match(database, schedule, item.id)
        assert moved.match_date == reserve_round
        assert moved.status == "postponed"
        assert moved.original_date == item.match_date


async def test_change_interval_preview_apply_and_undo(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    before = await schedule.matches_for_round(season.id, 1)
    preview = await schedule.preview_change_interval(season.id, 45)
    assert preview.action == "interval_changed"
    assert preview.can_apply is True
    # Первый матч каждого игрового дня остаётся в 19:00, остальные сдвигаются.
    assert len(preview.changes) == 72
    assert preview.extra["params"] == {"op": "interval", "new_interval_minutes": 45}
    entry = await schedule.change_interval(season.id, 45, actor_id=ACTOR)
    assert entry.action == "interval_changed"
    after = await schedule.matches_for_round(season.id, 1)
    assert [item.start_time.strftime("%H:%M") for item in after] == [
        "19:00",
        "19:45",
        "20:30",
        "21:15",
        "22:00",
    ]
    assert [item.id for item in after] == [item.id for item in before]
    assert after[0].status == "scheduled"
    assert after[0].original_time is None
    assert all(item.status == "postponed" for item in after[1:])
    assert all(item.original_date == item.match_date for item in after[1:])
    assert after[1].original_time == before[1].start_time
    for item in after:
        assert item.lineup_deadline_at == item.kickoff_at - timedelta(minutes=20)

    await schedule.undo_last(season.id, actor_id=ACTOR)
    restored = await schedule.matches_for_round(season.id, 1)
    assert [item.start_time for item in restored] == [item.start_time for item in before]
    assert all(item.status == "scheduled" for item in restored)
    assert all(item.original_time is None for item in restored)

    bad = await schedule.preview_change_interval(season.id, 800)
    assert bad.can_apply is False
    assert bad.blocked
    with pytest.raises(ScheduleError):
        await schedule.change_interval(season.id, 800, actor_id=ACTOR)


async def test_change_day_start_preview_apply_conflict_and_undo(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    before = await schedule.list_matches(season.id)
    preview = await schedule.preview_change_day_start(season.id, time(12, 0))
    assert preview.action == "start_time_changed"
    assert preview.can_apply is True
    assert len(preview.changes) == 90
    assert preview.extra["params"] == {"op": "start_time", "new_start_time": time(12, 0)}
    entry = await schedule.change_day_start(season.id, time(12, 0), actor_id=ACTOR)
    assert entry.action == "start_time_changed"
    after = await schedule.matches_for_round(season.id, 1)
    assert [item.start_time.strftime("%H:%M") for item in after] == [
        "12:00",
        "12:30",
        "13:00",
        "13:30",
        "14:00",
    ]
    assert all(item.status == "postponed" for item in after)
    assert after[0].kickoff_at.isoformat() == "2027-01-02T09:00:00+00:00"
    assert after[0].lineup_deadline_at.isoformat() == "2027-01-02T08:40:00+00:00"

    # Поздний старт выводит последний матч за полночь — конфликт.
    late = await schedule.preview_change_day_start(season.id, time(23, 0))
    assert late.can_apply is False
    assert late.conflicts
    with pytest.raises((ScheduleConflictError, ScheduleError)):
        await schedule.change_day_start(season.id, time(23, 0), actor_id=ACTOR)
    assert (
        await schedule.matches_for_round(season.id, 1)
    )[0].start_time == time(12, 0)

    await schedule.undo_last(season.id, actor_id=ACTOR)
    restored = await schedule.list_matches(season.id)
    assert [item.start_time for item in restored] == [item.start_time for item in before]
    assert all(item.status == "scheduled" for item in restored)


# --- Клубы: переименование, замена, снятие -----------------------------------


async def test_rename_and_replace_update_only_future_matches(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    clubs_repo = ClubRepository(database)
    seasons = SeasonRepository(database)
    participant = participants[0]
    club = clubs[0]
    matches = await schedule.matches_for_participant(season.id, participant.id)
    assert len(matches) == 18
    first_match = matches[0]
    await set_match_status(database, first_match.id, MATCH_STATUS_FINISHED)

    # Переименование клуба обновляет ярлыки будущих матчей, но не сыгранных.
    renamed = await clubs_repo.rename(
        club.id, full_name="Клуб 1 (новый)", short_name="Н1", actor_id=ACTOR
    )
    assert renamed.short_name == "Н1"
    finished = await get_match(database, schedule, first_match.id)
    assert finished.status == MATCH_STATUS_FINISHED
    assert "Клуб 1" in (finished.home_label, finished.away_label)
    for item in matches[1:]:
        actual = await get_match(database, schedule, item.id)
        assert "Клуб 1 (новый)" in (actual.home_label, actual.away_label), actual.id
        assert "Клуб 1" not in (actual.home_label, actual.away_label)
        assert actual.id == item.id
        assert actual.home_participant_id == item.home_participant_id
        assert actual.away_participant_id == item.away_participant_id
    # Переименование не меняет даты и статусы.
    for item in matches[1:]:
        actual = await get_match(database, schedule, item.id)
        assert actual.match_date == item.match_date
        assert actual.start_time == item.start_time
        assert actual.status == "scheduled"

    # Замена клуба в слоте сохраняет participant_id, обновляет будущие матчи.
    new_stadium = await StadiumRepository(database).create(
        name="Новая арена", city="Санкт-Петербург", actor_id=ACTOR
    )
    new_club = await clubs_repo.create(
        full_name="Новый клуб",
        short_name="НОВ",
        premium_emoji_id=None,
        stadium_id=new_stadium.id,
        actor_id=ACTOR,
    )
    replacement = await seasons.replace_club(
        participant.id,
        new_club.id,
        inherit_points=True,
        inherit_results=True,
        actor_id=ACTOR,
    )
    assert replacement.participant_id == participant.id
    after_participant = await seasons.get_participant(participant.id)
    assert after_participant is not None
    assert after_participant.id == participant.id
    assert after_participant.club_id == new_club.id
    assert after_participant.status == "active"

    still_finished = await get_match(database, schedule, first_match.id)
    assert still_finished.status == MATCH_STATUS_FINISHED
    # Сыгранный матч хранит прежние данные и не переписывается ни переименованием,
    # ни заменой клуба.
    assert "Клуб 1" in (still_finished.home_label, still_finished.away_label)
    assert new_club.id not in (still_finished.home_club_id, still_finished.away_club_id)

    for item in matches[1:]:
        actual = await get_match(database, schedule, item.id)
        assert "Новый клуб" in (actual.home_label, actual.away_label), actual.id
        assert new_club.id in (actual.home_club_id, actual.away_club_id)
        assert actual.id == item.id
        assert actual.home_participant_id == item.home_participant_id
        assert actual.away_participant_id == item.away_participant_id
        if actual.home_participant_id == participant.id:
            assert actual.stadium_id == new_stadium.id
            assert actual.stadium_name == "Новая арена"
    # История замен сохранена, ID матчей не изменились.
    history, total = await seasons.replacement_history(participant_id=participant.id)
    assert total == 1
    assert history[0].new_club_id == new_club.id
    all_after = await schedule.list_matches(season.id)
    assert [item.id for item in all_after] == [item.id for item in await schedule.list_matches(season.id)]
    assert len(all_after) == 90


async def test_cancel_future_matches_for_withdrawn_participant(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    participant = participants[0]
    matches = await schedule.matches_for_participant(season.id, participant.id)
    assert len(matches) == 18
    finished = matches[0]
    await set_match_status(database, finished.id, MATCH_STATUS_FINISHED)
    scheduled_before = await schedule.matches_for_participant(season.id, participant.id)
    assert len(scheduled_before) == 18

    future = await schedule.future_matches_for_participant(participant.id)
    assert len(future) == 17
    assert all(item.id != finished.id for item in future)

    cancelled = await schedule.cancel_future_matches_for_participant(
        participant.id, actor_id=ACTOR, reason="тест снятия"
    )
    assert len(cancelled) == 17
    assert {item.id for item in cancelled} == {item.id for item in future}
    for item in cancelled:
        actual = await get_match(database, schedule, item.id)
        assert actual.status == MATCH_STATUS_CANCELLED
        assert actual.match_date == item.match_date
    finished_after = await get_match(database, schedule, finished.id)
    assert finished_after.status == MATCH_STATUS_FINISHED

    # Повторная отмена идемпотентна.
    assert await schedule.cancel_future_matches_for_participant(participant.id, actor_id=ACTOR) == []
    assert await schedule.future_matches_for_participant(participant.id) == []

    # Отменённый матч защищён от изменений и отмены.
    preview = await schedule.preview_edit_match(
        season.id, future[0].id, match_date=date(2027, 6, 5)
    )
    assert preview.can_apply is False
    assert preview.protected_count == 1
    with pytest.raises((ScheduleError, ScheduleConflictError)):
        await schedule.edit_match(
            season.id, future[0].id, match_date=date(2027, 6, 5), actor_id=ACTOR
        )

    history, total = await schedule.history(season.id, page=1, per_page=20)
    withdrawn = [item for item in history if item.action == "participant_withdrawn"]
    assert len(withdrawn) == 1
    assert withdrawn[0].undoable is False
    assert withdrawn[0].matches_count == 17

    seasons = SeasonRepository(database)
    withdrawn_participant = await seasons.withdraw_participant(
        participant.id, actor_id=ACTOR
    )
    assert withdrawn_participant.status == "withdrawn"
    assert withdrawn_participant.id == participant.id


# --- Плей-офф -----------------------------------------------------------------


async def test_playoff_plan_generate_regenerate_and_placeholders(database: Database) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    plan = await schedule.playoff_plan(season.id)
    assert plan.has_existing is False
    assert len(plan.bracket.stages) == 3
    assert plan.bracket.match_count == 9
    assert plan.stage_dates == {
        "quarterfinal": date(2027, 3, 6),
        "semifinal": date(2027, 3, 13),
        "final": date(2027, 3, 20),
    }
    assert plan.reserve_dates == ()

    version = await schedule.generate_playoff(
        season.id, plan.stage_dates, actor_id=ACTOR
    )
    assert version.version == 1  # плей-офф дописывается в текущую версию
    overview = await schedule.overview(season.id)
    assert overview.rounds_count == 21
    assert overview.regular_rounds == 18
    assert overview.playoff_rounds == 3
    assert overview.matches_count == 99
    assert overview.regular_matches == 90
    assert overview.playoff_matches == 9
    assert overview.status_counts == {"scheduled": 99}

    rounds = await schedule.rounds(season.id)
    assert [item.round_number for item in rounds[-3:]] == [19, 20, 21]
    assert [item.stage for item in rounds[-3:]] == ["playoff", "playoff", "playoff"]
    assert [item.matches_count for item in rounds[-3:]] == [4, 4, 1]

    stages = await schedule.playoff_stages(version.id)
    assert [(item.stage_index, item.code, item.pairings_count, item.legs) for item in stages] == [
        (0, "quarterfinal", 2, 2),
        (1, "semifinal", 2, 2),
        (2, "final", 1, 1),
    ]
    ties = await schedule.playoff_ties(version.id)
    assert len(ties) == 5
    assert all(item.home_participant_id is None and item.away_participant_id is None for item in ties)
    qf_ties = [item for item in ties if item.home_seed in (3, 4)]
    assert {(item.home_seed, item.away_seed) for item in qf_ties} == {(3, 6), (4, 5)}
    sf_ties = [item for item in ties if item.home_seed in (1, 2)]
    assert {(item.home_seed, item.away_seed) for item in sf_ties} == {(1, None), (2, None)}
    assert all(item.home_source_tie_id is not None for item in ties if item.home_seed is None)

    playoff_matches = await schedule.list_matches(season.id, stage="playoff")
    assert len(playoff_matches) == 9
    assert round(Counter(item.round_number for item in playoff_matches)[19]) == 4
    assert Counter(item.round_number for item in playoff_matches)[20] == 4
    assert Counter(item.round_number for item in playoff_matches)[21] == 1
    for item in playoff_matches:
        assert item.home_participant_id is None
        assert item.away_participant_id is None
        assert item.home_club_id is None
        assert item.away_club_id is None
        assert item.home_label and item.away_label
        assert item.tie_id is not None
        assert item.status == "scheduled"
        assert item.lineup_deadline_at == item.kickoff_at - timedelta(minutes=20)
        assert item.match_date.isoweekday() in (6, 7)
    assert min(item.match_date for item in playoff_matches if item.stage_code == "quarterfinal") == date(2027, 3, 6)
    assert min(item.match_date for item in playoff_matches if item.stage_code == "semifinal") == date(2027, 3, 13)
    assert min(item.match_date for item in playoff_matches if item.stage_code == "final") == date(2027, 3, 20)

    plan2 = await schedule.playoff_plan(season.id)
    assert plan2.has_existing is True
    with pytest.raises(ScheduleConflictError):
        await schedule.generate_playoff(
            season.id,
            {"quarterfinal": date(2027, 3, 3), "semifinal": date(2027, 3, 13), "final": date(2027, 3, 20)},
            actor_id=ACTOR,
        )
    # После неудачной перегенерации прежний плей-офф сохранён.
    assert len(await schedule.list_matches(season.id, stage="playoff")) == 9
    assert len(await schedule.list_matches(season.id)) == 99

    # Успешная перегенерация с другими датами стадий.
    custom_dates = {
        "quarterfinal": date(2027, 3, 6),
        "semifinal": date(2027, 3, 14),
        "final": date(2027, 3, 21),
    }
    await schedule.generate_playoff(season.id, custom_dates, actor_id=ACTOR)
    new_playoff = await schedule.list_matches(season.id, stage="playoff")
    assert len(new_playoff) == 9
    assert min(item.match_date for item in new_playoff if item.stage_code == "semifinal") == date(2027, 3, 14)
    assert min(item.match_date for item in new_playoff if item.stage_code == "final") == date(2027, 3, 21)
    assert len(await schedule.list_matches(season.id)) == 99

    # Завершённый матч плей-офф блокирует перегенерацию.
    finished = new_playoff[0]
    await set_match_status(database, finished.id, MATCH_STATUS_FINISHED)
    with pytest.raises(InvalidStateError, match="Нельзя перегенерировать плей-офф"):
        await schedule.generate_playoff(season.id, custom_dates, actor_id=ACTOR)
    assert len(await schedule.list_matches(season.id, stage="playoff")) == 9

    history, _total = await schedule.history(season.id, page=1, per_page=20)
    assert any(item.action == "playoff_generated" for item in history)


async def test_assign_playoff_participant_updates_future_placeholder_matches(
    database: Database,
) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    plan = await schedule.playoff_plan(season.id)
    await schedule.generate_playoff(season.id, plan.stage_dates, actor_id=ACTOR)
    version = await schedule.get_current_version(season.id)
    assert version is not None
    ties = await schedule.playoff_ties(version.id)
    qf_ties = [item for item in ties if item.home_seed in (3, 4)]
    tie = next(item for item in qf_ties if item.home_seed == 3)
    other_tie = next(item for item in qf_ties if item.home_seed == 4)
    neutral = participants[5]  # К6
    matches_before = await schedule.list_matches(season.id, stage="playoff")
    affected = [item for item in matches_before if item.tie_id == tie.id]
    assert len(affected) == 2
    assert all("3-е место" in (item.home_label, item.away_label) for item in affected)

    await schedule.assign_playoff_participant(
        tie.id, side="home", participant_id=neutral.id, actor_id=ACTOR
    )
    loaded_tie = next(item for item in await schedule.playoff_ties(version.id) if item.id == tie.id)
    assert loaded_tie.home_participant_id == neutral.id
    for match in affected:
        actual = await get_match(database, schedule, match.id)
        if actual.home_participant_id == neutral.id:
            assert actual.home_label == "Клуб 6"
            assert actual.home_club_id == clubs[5].id
        elif actual.away_participant_id == neutral.id:
            assert actual.away_label == "Клуб 6"
            assert actual.away_club_id == clubs[5].id
        else:
            raise AssertionError("Назначенный участник не попал в матч пары")
    # Вторая пара четвертьфинала не затронута.
    for match in matches_before:
        if match.tie_id == other_tie.id:
            actual = await get_match(database, schedule, match.id)
            assert actual.home_label == match.home_label
            assert actual.away_label == match.away_label
            assert actual.home_participant_id is None
            assert actual.away_participant_id is None

    history, _total = await schedule.history(season.id, page=1, per_page=20)
    assert history[0].action == "playoff_participant_assigned"


async def test_schedule_persists_across_reconnect(database: Database, tmp_path) -> None:
    season, participants, clubs, schedule, _version = await make_standard_season(database)
    path = database.path if hasattr(database, "path") else None
    if path is None:
        pytest.skip("Database не предоставляет путь")
    await database.close()
    reopened = Database(path)
    await reopened.connect()
    try:
        repo = ScheduleRepository(reopened)
        overview = await repo.overview(season.id)
        assert overview.matches_count == 90
        assert len(await repo.rounds(season.id)) == 18
    finally:
        await reopened.close()


async def test_playoff_custom_two_stage_format(database: Database) -> None:
    settings = SeasonSettings(
        clubs_count=6,
        regular_rounds=1,
        playoff_teams=4,
        playoff_stages=(
            PlayoffStage(code="semifinal", title="Полуфинал", matches=2),
            PlayoffStage(code="final", title="Финал", matches=1),
        ),
    )
    season, participants, clubs, schedule, _version = await make_standard_season(
        database, settings=settings, clubs=6
    )
    plan = await schedule.playoff_plan(season.id)
    assert len(plan.bracket.stages) == 2
    assert plan.bracket.match_count == 5
    plan_dates = plan.stage_dates
    assert len(plan_dates) == 2
    await schedule.generate_playoff(season.id, plan_dates, actor_id=ACTOR)
    matches = await schedule.list_matches(season.id, stage="playoff")
    assert len(matches) == 5
    overview = await schedule.overview(season.id)
    assert overview.regular_matches == 15
    assert overview.playoff_matches == 5
    assert overview.matches_count == 20
