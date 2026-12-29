from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiogram.types import Chat, Message, MessageOriginChannel, Update
from telethon.errors import FloodWaitError

from bot.automation_runtime import AutomationRuntime
from bot.callbacks import AutomationCB
from bot.handlers.automation_ui import build_discussion_router
from database.automation import AutomationRepository
from services.automation import parse_lineup, plan_jobs
from services.result_models import PlayerDraft, new_draft_payload
from tests.fakes import ADMIN_ID, STRANGER_ID, TEST_CHANNEL_ID, make_user
from tests.test_results_handlers import setup_season_with_match

MOSCOW = ZoneInfo("Europe/Moscow")


async def _fixture(h, db, match_id: int) -> datetime:
    start = datetime.now(MOSCOW).replace(hour=19, minute=0, second=0, microsecond=0) + timedelta(days=2)
    await db.execute("UPDATE schedule_matches SET match_date=?, start_time=?, status='scheduled' WHERE id=?",
                     (start.date().isoformat(), start.strftime("%H:%M"), match_id))
    return start.astimezone(UTC)


async def test_checkin_deadline_recovery_duplicate_and_reschedule(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    start = await _fixture(h, database, match_id)
    due = start - timedelta(minutes=20)
    runtime = AutomationRuntime(h.app, h.bot)
    await runtime.tick(due)
    assert not h.telethon_client.send_calls
    await h.app.automation.enable(season_id, "checkin", ADMIN_ID, True)
    await runtime.tick(due - timedelta(seconds=1))
    pending = await database.fetchone("SELECT * FROM automation_jobs WHERE match_id=?", (match_id,))
    assert pending["due_at"] == due.isoformat() and pending["state"] == "queued"

    restarted = AutomationRepository(database)
    await restarted.recover()
    runtime = AutomationRuntime(h.app, h.bot)
    await runtime.tick(due)
    await runtime.tick(due + timedelta(seconds=30))
    first, = h.telethon_client.send_calls
    assert first["entity"].channel_id == TEST_CHANNEL_ID
    assert "ОТПИСЬ МАТЧА" in first["text"]
    assert {type(entity).__name__ for entity in first["formatting_entities"]} >= {
        "MessageEntityBold", "MessageEntityBlockquote",
    }
    assert (await restarted.get(pending["id"]))["message_id"] == 777

    edits = []

    async def record_edit(entity, message_id, text, **kwargs):
        edits.append((entity.channel_id, message_id, text))

    h.telethon_client.edit_message = record_edit
    moved = start + timedelta(days=1)
    await database.execute("UPDATE schedule_matches SET match_date=?, status='postponed' WHERE id=?",
                           (moved.astimezone(MOSCOW).date().isoformat(), match_id))
    await runtime.tick(due + timedelta(minutes=1))
    assert len(edits) == 1 and edits[0][0:2] == (TEST_CHANNEL_ID, 777)
    assert "неактуальна" in edits[0][2]
    assert (await restarted.get(pending["id"]))["state"] == "stale"
    await runtime.tick(moved)
    assert len(h.telethon_client.send_calls) == 1
    latest = await database.fetchone("SELECT state FROM automation_jobs WHERE match_id=? ORDER BY id DESC", (match_id,))
    assert latest["state"] == "expired"


async def test_real_round_postponement_replans_every_occurrence(settings_factory, database) -> None:
    h, season_id, _ = await setup_season_with_match(database, settings_factory)
    facts = await h.app.results.season_facts(season_id)
    round_facts = [item for item in facts if item.round_number == 2]
    season = await h.app.seasons.get(season_id)
    start = datetime.combine(round_facts[0].match_date, round_facts[0].start_time, MOSCOW).astimezone(UTC)
    assert round_facts
    await h.app.automation.enable(season_id, "checkin", ADMIN_ID, True)
    runtime = AutomationRuntime(h.app, h.bot)
    await runtime.reconcile(start - timedelta(days=1))
    ids = {item.match_id for item in round_facts}
    old = {row["id"] for row in await h.app.automation.jobs(season_id) if row["match_id"] in ids}
    for delta in range(1, 29):
        new_day = round_facts[0].match_date + timedelta(days=delta)
        preview = await h.app.schedule.preview_postpone_round(season_id, 2, new_day)
        if preview.can_apply:
            break
    else:
        pytest.fail("No valid reschedule date in the test season")
    await h.app.schedule.postpone_round(season_id, 2, new_day, actor_id=ADMIN_ID)
    await runtime.reconcile(start - timedelta(days=1))
    for item in old:
        assert (await h.app.automation.get(item))["state"] == "inactive"
    next_rows = await database.fetchall("SELECT * FROM automation_jobs WHERE season_id=? AND state='queued'", (season_id,))
    assert {row["match_id"] for row in next_rows if row["match_id"] in ids} == ids
    assert season.settings.lineup_deadline_minutes == 20


async def test_flood_wait_and_uncertain_send_are_handled_differently(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    start = await _fixture(h, database, match_id)
    due = start - timedelta(minutes=20)
    await h.app.automation.enable(season_id, "checkin", ADMIN_ID, True)
    runtime = AutomationRuntime(h.app, h.bot)
    h.telethon_client.send_error = FloodWaitError(None, capture=65)
    await runtime.tick(due)
    row = await database.fetchone("SELECT * FROM automation_jobs WHERE match_id=? AND state='retry'", (match_id,))
    assert datetime.fromisoformat(row["retry_at"]) >= due + timedelta(seconds=65)
    await runtime.tick(due + timedelta(seconds=61))
    assert len(h.telethon_client.send_calls) == 1
    h.telethon_client.send_error = OSError("read timed out")
    await runtime.tick(due + timedelta(seconds=67))
    assert (await h.app.automation.get(row["id"]))["state"] == "uncertain"
    await h.app.automation.recover()
    await runtime.tick(due + timedelta(minutes=2))
    assert len(h.telethon_client.send_calls) == 2
    assert not await h.app.automation.control(row["id"], "retry", due, revision=0)


async def test_daily_preview_refresh_requires_explicit_approval(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    start = await _fixture(h, database, match_id)
    facts = await h.app.results.match_facts(match_id)
    payload = new_draft_payload(match_id, home_label=facts.home_label, away_label=facts.away_label, home_score=1)
    payload.players.append(PlayerDraft("p1", "Keeper", "home", "ГК", goals=1, saves=4))
    result, _ = await h.app.results.confirm_result(match_id=match_id, payload=payload, actor_id=ADMIN_ID)
    await database.execute(
        "UPDATE schedule_matches SET match_date=?, status='scheduled' WHERE round_id=? AND id<>?",
        (start.astimezone(MOSCOW).date().isoformat(), facts.round_id, match_id),
    )
    for kind in ("awards", "standings"):
        await h.app.automation.enable(season_id, kind, ADMIN_ID, True)
    runtime = AutomationRuntime(h.app, h.bot)
    now = start.astimezone(MOSCOW).replace(hour=23, minute=40).astimezone(UTC)
    await runtime.tick(now)
    ready = {row["kind"]: row for row in await h.app.automation.ready()}
    award = ready["awards"]
    assert "Незавершённые матчи" in award["warning"] and " — " in award["warning"]
    assert "предварительно" in award["text"] and "1+0+4" in award["text"]
    assert not h.telethon_client.send_calls

    payload.half(1).away_score = 3
    await h.app.results.update_result(result.id, payload, actor_id=ADMIN_ID)
    old = ready["standings"]
    await runtime.tick(now + timedelta(minutes=1))
    table = await h.app.automation.get(old["id"])
    assert table["revision"] > old["revision"] and table["text"] != old["text"]
    assert "устарел" in await runtime.approve(table["id"], old["revision"], now)
    assert not h.telethon_client.send_calls
    latest_award = await h.app.automation.get(award["id"])
    assert await h.app.automation.control(award["id"], "snooze", now, revision=latest_award["revision"])
    await AutomationRuntime(h.app, h.bot).tick(now + timedelta(minutes=14))
    assert (await h.app.automation.get(award["id"]))["state"] == "queued"
    await runtime.tick(now + timedelta(minutes=15))
    assert (await h.app.automation.get(award["id"]))["state"] == "ready"
    for key in ("awards", "standings"):
        row = await h.app.automation.get(ready[key]["id"])
        await runtime.approve(row["id"], row["revision"], now + timedelta(minutes=15))
    assert len(h.telethon_client.send_calls) == 2
    assert all(call["entity"].channel_id == TEST_CHANNEL_ID for call in h.telethon_client.send_calls)


async def test_discussion_lineup_manager_review_and_manual_acceptance(settings_factory, database, monkeypatch) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    h.dp.sub_routers.insert(0, build_discussion_router())
    h.dp.sub_routers[0].parent_router = h.dp
    start = await _fixture(h, database, match_id)
    await h.app.automation.enable(season_id, "checkin", ADMIN_ID, True)
    facts = await h.app.results.match_facts(match_id)
    await database.execute("UPDATE clubs SET manager_telegram_id=? WHERE id=?", (ADMIN_ID, facts.home_club_id))
    await AutomationRuntime(h.app, h.bot).tick(start - timedelta(minutes=20))
    group = Chat(id=-1004100200300, type="supergroup")

    async def linked_chat(channel):
        assert channel == TEST_CHANNEL_ID
        return SimpleNamespace(id=TEST_CHANNEL_ID, linked_chat_id=group.id)

    monkeypatch.setattr(h.bot, "get_chat", linked_chat)
    root = Message(message_id=500, date=datetime.now(UTC), chat=group, is_automatic_forward=True,
                   forward_origin=MessageOriginChannel(type="channel", date=datetime.now(UTC),
                                                      chat=Chat(id=TEST_CHANNEL_ID, type="channel"), message_id=777))
    text = f"1. 🏆 — {facts.home_label}\n2. 👥 — Состав команды\nГК: Keeper\nNick Two\nRunner | НАП"
    side, players = parse_lineup(text, facts)
    assert side == "home" and players[1]["position"] == ""
    with pytest.raises(ValueError, match="повторяющиеся"):
        parse_lineup(text.replace("Runner | НАП", "Keeper"), facts)
    await h.feed(Update(update_id=h.update_id(), message=Message(
        message_id=501, date=datetime.now(UTC), chat=group, from_user=make_user(STRANGER_ID),
        reply_to_message=root, text=text,
    )))
    lineup = await database.fetchone("SELECT * FROM automation_lineups WHERE match_id=?", (match_id,))
    assert lineup["state"] == "review" and "менеджер" in lineup["problem"]
    await h.click(ADMIN_ID, AutomationCB(action="lineup_accept", item=lineup["id"]).pack())
    payload = new_draft_payload(match_id, home_label=facts.home_label, away_label=facts.away_label)
    await h.app.results.save_draft(match_id=match_id, payload=payload, created_by=ADMIN_ID)
    assert [(item.nickname, item.position, item.halves) for item in payload.players] == [
        ("Keeper", "ГК", ()), ("Nick Two", "", ()), ("Runner", "НАП", ()),
    ]


def test_default_timezone_and_sparse_planning() -> None:
    from services.league_models import default_season_settings
    from tests.test_result_posts import make_facts

    now = datetime(2027, 2, 1, 10, tzinfo=UTC)
    facts = make_facts(match_date=date(2027, 2, 1), status="scheduled")
    jobs = plan_jobs(1, default_season_settings(), [facts], now, {"checkin", "standings", "awards"})
    assert {job.kind: job.due.strftime("%H:%M") for job in jobs} == {
        "checkin": "15:40", "awards": "20:30", "standings": "20:40",
    }


async def test_time_settings_and_season_isolation(settings_factory, database) -> None:
    h, first_id, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    first = await h.app.seasons.get(first_id)
    another = await h.app.seasons.create(
        name="Второй сезон", number=2, start_date=first.start_date, settings=first.settings, created_by=ADMIN_ID,
    )
    participants, _ = await h.app.seasons.list_participants(first_id)
    for participant in participants:
        await h.app.seasons.add_participant(another.id, participant.club_id, actor_id=ADMIN_ID)
    await h.app.seasons.activate(another.id, actor_id=ADMIN_ID)
    await h.app.schedule.generate_regular(another.id, actor_id=ADMIN_ID)
    other_match = (await h.app.results.season_facts(another.id))[0]
    start = await _fixture(h, database, match_id)
    await _fixture(h, database, other_match.match_id)
    await h.app.seasons.set_publication_time(first_id, "checkin", "25", actor_id=ADMIN_ID)
    await h.app.seasons.set_publication_time(first_id, "standings", "22:47", actor_id=ADMIN_ID)
    assert (await h.app.seasons.get(first_id)).settings.standings_time.strftime("%H:%M") == "22:47"
    assert (await h.app.seasons.get(another.id)).settings.lineup_deadline_minutes == 20
    await h.app.automation.enable(first_id, "checkin", ADMIN_ID, True)
    await AutomationRuntime(h.app, h.bot).tick(start - timedelta(minutes=25))
    assert not await database.fetchone("SELECT 1 FROM automation_jobs WHERE season_id=?", (another.id,))
    assert len(h.telethon_client.send_calls) == 1
    assert h.telethon_client.send_calls[0]["entity"].channel_id == TEST_CHANNEL_ID
