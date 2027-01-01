import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

import database.schedule_actions as actions
from bot.automation_runtime import AutomationRuntime
from bot.callbacks import MenuCB
from database.league_repositories import InvalidStateError
from services.league_models import default_season_settings
from services.schedule_models import ScheduleError
from tests.fakes import ADMIN_ID, TEST_CHANNEL_ID
from tests.test_handlers import build_harness
from tests.test_schedule_handlers import button_callbacks, edit_markup
from tests.test_schedule_repositories import make_standard_season


def params(first, second):
    return {"op": "swap_times", "first_id": first.id, "second_id": second.id}


def slot(match):
    return match.match_date, match.start_time, match.kickoff_at, match.lineup_deadline_at


async def future_season(database):
    settings = replace(default_season_settings(), max_matches_per_day=3)
    season, _, _, schedule, _ = await make_standard_season(
        database, settings=settings, start=datetime.now(UTC).date() + timedelta(days=14),
    )
    return season, schedule, await schedule.matches_for_round(season.id, 1)


async def test_swap_moves_two_slots_atomically_and_can_undo(database):
    season, schedule, matches = await future_season(database)
    first, second = matches[0], matches[-1]
    assert first.match_date != second.match_date
    preview = await schedule.preview_operation(season.id, params(first, second))
    assert preview.can_apply
    pending = preview.extra["params"]
    assert slot(await schedule.get_match(first.id)) == slot(first)

    await database.execute(f"""
        CREATE TRIGGER reject_second_swap BEFORE UPDATE OF match_date ON schedule_matches
        WHEN OLD.id = {second.id} BEGIN SELECT RAISE(ABORT, 'fixture failure'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
        await schedule.apply_operation(season.id, pending, actor_id=ADMIN_ID)
    assert slot(await schedule.get_match(first.id)) == slot(first)
    assert slot(await schedule.get_match(second.id)) == slot(second)
    await database.execute("DROP TRIGGER reject_second_swap")

    entry = await schedule.apply_operation(season.id, pending, actor_id=ADMIN_ID)
    assert entry.action == "match_times_swapped" and entry.matches_count == 2
    for original, other in ((first, second), (second, first)):
        actual = await schedule.get_match(original.id)
        assert slot(actual) == slot(other)
        assert replace(
            actual, match_date=original.match_date, start_time=original.start_time,
            kickoff_at=original.kickoff_at, lineup_deadline_at=original.lineup_deadline_at,
            updated_at=original.updated_at,
        ) == original
    with pytest.raises(InvalidStateError, match="предпросмотр"):
        await schedule.apply_operation(season.id, pending, actor_id=ADMIN_ID)
    await schedule.undo_last(season.id, actor_id=ADMIN_ID, history_id=entry.id)
    assert slot(await schedule.get_match(first.id)) == slot(first)
    assert slot(await schedule.get_match(second.id)) == slot(second)


async def test_rejects_cross_round_finished_and_started_matches(database, monkeypatch):
    season, schedule, matches = await future_season(database)
    first, second = matches[:2]
    another = (await schedule.matches_for_round(season.id, 2))[0]
    with pytest.raises(ScheduleError, match="одного тура"):
        await schedule.preview_operation(season.id, params(first, another))
    preview = await schedule.preview_operation(season.id, params(first, second))
    await database.execute("UPDATE schedule_matches SET status='finished' WHERE id=?", (second.id,))
    with pytest.raises(ScheduleError, match="ещё не начаться"):
        await schedule.apply_operation(season.id, preview.extra["params"], actor_id=ADMIN_ID)
    await database.execute("UPDATE schedule_matches SET status='scheduled' WHERE id=?", (second.id,))
    monkeypatch.setattr(actions, "utc_now", lambda: first.kickoff_at)
    with pytest.raises(ScheduleError, match="ещё не начаться"):
        await schedule.apply_operation(season.id, preview.extra["params"], actor_id=ADMIN_ID)
    assert slot(await schedule.get_match(second.id)) == slot(second)


async def test_swap_dispatcher_cancel_confirm_publish_and_replan(settings_factory, database):
    season, schedule, matches = await future_season(database)
    first, second = matches[:2]
    h = await build_harness(settings_factory, database, with_telethon=True)
    runtime = AutomationRuntime(h.app, h.bot)
    await h.app.automation.enable(season.id, "checkin", ADMIN_ID, True)
    await runtime.reconcile(datetime.now(UTC))
    before = await h.app.automation.checkin_occurrence(first.id, first.kickoff_at)
    await database.execute(
        "INSERT INTO publication_delivery VALUES (?, ?, 'sent', ?)",
        (str(TEST_CHANNEL_ID), f"schedule:{season.id}:1:0:old-content", 765),
    )

    async def press(label):
        await h.click(ADMIN_ID, button_callbacks(edit_markup(h))[label])

    async def preview():
        await h.click(ADMIN_ID, MenuCB(action="schedule").pack())
        await press("Поменять матчи местами")
        await press("Тур 1")
        for match in (first, second):
            await press(f"{match.match_date:%d.%m} {match.start_time:%H:%M} · {match.home_label} — {match.away_label}")
        assert "Было → станет" in h.last_edit().text

    await preview()
    await press("❌ Отмена")
    assert slot(await schedule.get_match(first.id)) == slot(first)
    await preview()
    await press("✅ Подтвердить")
    buttons = button_callbacks(edit_markup(h))
    update_post = buttons["Опубликовать обновлённое расписание"]
    undo = buttons["Отменить обмен"]
    await h.click(ADMIN_ID, update_post)
    assert "Предпросмотр публикации тура" in h.last_edit().text
    assert not h.telethon_client.send_calls
    assert h.app.automation.wake.is_set()
    due = first.kickoff_at - timedelta(minutes=20)
    await runtime.tick(due)
    await runtime.tick(due + timedelta(seconds=1))
    assert (await h.app.automation.get(before["id"]))["state"] == "inactive"
    swapped = await h.app.automation.checkin_occurrence(second.id, first.kickoff_at)
    assert swapped["state"] == "sent" and swapped["due_at"] == due.isoformat()
    sends = [item for item in h.telethon_client.send_calls if second.home_label in item["text"]]
    assert len(sends) == 1
    await h.click(ADMIN_ID, undo)
    await press("✅ Отменить изменение")
    assert slot(await schedule.get_match(first.id)) == slot(first)
