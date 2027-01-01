from dataclasses import replace
from datetime import UTC, datetime, timedelta
from sqlite3 import connect
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from bot.automation_runtime import AutomationRuntime
from bot.callbacks import MenuCB
from bot.context import AppContext
from config.runtime import instance
from config.settings import ConfigError
from database.db import Database
from database.league_repositories import InvalidStateError
from scripts.snapshot_sqlite import snapshot
from services.channel_routing import ChannelRoutingError
from services.entities import FormattedMessage
from services.result_models import new_draft_payload
from tests.fakes import ADMIN_ID, TEST_CHANNEL_ID
from tests.test_results_handlers import setup_season_with_match
from tests.test_schedule_handlers import button_callbacks, edit_markup

PRODUCTION = -1009876543210
GROUP = -1008765432109


async def test_production_requires_confirmation_and_preserves_channel_isolation(settings_factory, database, monkeypatch):
    def config(**kwargs):
        return settings_factory(**kwargs, PRODUCTION_CHANNEL_ID=str(PRODUCTION))

    h, season_id, match_id = await setup_season_with_match(database, config, with_telethon=True)
    test = h.app.routing.current
    assert test.channel == TEST_CHANNEL_ID
    verified = []

    async def get_chat(channel):
        if channel == GROUP:
            return SimpleNamespace(id=GROUP, type="supergroup", linked_chat_id=PRODUCTION)
        return SimpleNamespace(id=channel, type="channel", linked_chat_id=GROUP if channel == PRODUCTION else None)

    async def member(channel, user):
        return SimpleNamespace(status="administrator", can_post_messages=channel == PRODUCTION)

    async def telethon_check(channel, group):
        verified.append((channel, group))

    monkeypatch.setattr(h.bot, "get_chat", get_chat)
    monkeypatch.setattr(h.bot, "get_chat_member", member)
    monkeypatch.setattr(h.app.telethon_publisher, "verify_channel_access", telethon_check)
    await h.click(ADMIN_ID, MenuCB(action="settings").pack())
    assert "TEST" in h.last_edit().text
    await h.click(ADMIN_ID, MenuCB(action="readiness").pack())
    assert "Premium-эмблемы" in h.last_edit().text
    await h.click(ADMIN_ID, MenuCB(action="channel_prod").pack())
    confirm = button_callbacks(edit_markup(h))["Подтвердить PRODUCTION"]
    assert verified == [(PRODUCTION, GROUP)]
    assert h.app.routing.current == test and not h.telethon_client.send_calls
    await h.click(ADMIN_ID, confirm)
    assert h.app.routing.current.mode == "PRODUCTION"
    assert verified == [(PRODUCTION, GROUP), (PRODUCTION, GROUP)]
    assert not h.telethon_client.send_calls

    with pytest.raises(ChannelRoutingError, match="изменился"):
        await h.app.publishing.publish_formatted(
            FormattedMessage("Старое подтверждение"), "telethon", h.bot, expected=test.token, season_id=season_id,
        )
    official = h.app.routing.current
    post = FormattedMessage("Тест на изоляцию")
    await h.app.publishing.publish_formatted(post, "telethon", h.bot, expected=official.token, season_id=season_id,
                                             delivery_key="probe")
    with pytest.raises(ChannelRoutingError, match="уже отправлена"):
        await h.app.publishing.publish_formatted(post, "telethon", h.bot, expected=official.token,
                                                 season_id=season_id, delivery_key="probe")
    reopened = Database(database.path)
    await reopened.connect()
    try:
        reloaded = AppContext.create(h.app.settings, reopened)
        await reloaded.routing.restore()
        assert reloaded.routing.current.channel == PRODUCTION
        assert reloaded.routing.current.token != official.token
    finally:
        await reopened.close()
    await h.click(ADMIN_ID, MenuCB(action="channel_test").pack())
    await h.app.publishing.publish_formatted(post, "telethon", h.bot, expected=h.app.routing.current.token,
                                             delivery_key="probe")
    assert [item["entity"].channel_id for item in h.telethon_client.send_calls] == [PRODUCTION, TEST_CHANNEL_ID]
    facts = await h.app.results.match_facts(match_id)
    with pytest.raises(InvalidStateError, match="PRODUCTION"):
        await h.app.results.save_draft(
            match_id=match_id, source="manual", created_by=ADMIN_ID,
            payload=new_draft_payload(match_id, home_label=facts.home_label, away_label=facts.away_label),
        )


async def test_scheduler_uses_production_namespace_and_main_channel(settings_factory, database):
    def config(**kwargs):
        return settings_factory(**kwargs, PRODUCTION_CHANNEL_ID=str(PRODUCTION))

    h, season_id, match_id = await setup_season_with_match(database, config, with_telethon=True)
    now = datetime.now(UTC)
    kickoff = (now + timedelta(hours=1)).replace(second=0, microsecond=0)
    local = kickoff.astimezone(ZoneInfo("Europe/Moscow"))
    await database.execute(
        "UPDATE schedule_matches SET match_date=?, start_time=?, kickoff_at=?, status='scheduled' WHERE id=?",
        (local.date().isoformat(), local.strftime("%H:%M"), kickoff.isoformat(), match_id),
    )
    await h.app.automation.enable(season_id, "checkin", ADMIN_ID, True)
    runtime = AutomationRuntime(h.app, h.bot)
    await runtime.reconcile(now)
    old = await h.app.automation.checkin_occurrence(match_id, kickoff)
    await h.app.routing.activate(season_id, PRODUCTION, ADMIN_ID)
    h.app.automation.scope = h.app.routing.current.scope
    due = kickoff - timedelta(minutes=20)
    await runtime.tick(due)
    await runtime.tick(due + timedelta(seconds=1))
    row = await h.app.automation.checkin_occurrence(match_id, kickoff)
    assert row["id"] != old["id"] and row["channel_id"] == str(PRODUCTION)
    assert await h.app.automation.get(old["id"]) is None
    sent, = h.telethon_client.send_calls
    assert sent["entity"].channel_id == PRODUCTION
    await h.app.routing.test_mode()
    h.app.automation.scope = h.app.routing.current.scope
    await runtime.tick(due + timedelta(seconds=2))
    assert len(h.telethon_client.send_calls) == 1
    assert (await h.app.automation.get(old["id"]))["state"] == "inactive"


async def test_test_result_blocks_production_binding(settings_factory, database):
    def config(**kwargs):
        return settings_factory(**kwargs, PRODUCTION_CHANNEL_ID=str(PRODUCTION))

    h, season_id, match_id = await setup_season_with_match(database, config)
    facts = await h.app.results.match_facts(match_id)
    await h.app.results.save_draft(
        match_id=match_id, source="manual", created_by=ADMIN_ID,
        payload=new_draft_payload(match_id, home_label=facts.home_label, away_label=facts.away_label),
    )
    with pytest.raises(ChannelRoutingError, match="тестов"):
        await h.app.routing.activate(season_id, PRODUCTION, ADMIN_ID)
    assert h.app.routing.current.mode == "TEST"


def test_relocation_and_missing_database_guard(settings_factory, tmp_path):
    settings = settings_factory(LTL_DATA_DIR=str(tmp_path / "persistent"), LTL_REQUIRE_EXISTING_DB="1")
    assert settings.database_path.parent == settings.session_path.parent == tmp_path / "persistent"
    with pytest.raises(ConfigError, match="отсутствует"), instance(settings):
        pytest.fail("start must not create an empty target")
    assert not settings.data_dir.exists()
    with instance(replace(settings, require_existing_db=False)):
        assert settings.data_dir.is_dir()
    with pytest.raises(ConfigError, match="разные каналы"):
        settings_factory(PRODUCTION_CHANNEL_ID=str(TEST_CHANNEL_ID))


def test_snapshot_includes_uncheckpointed_wal_and_never_overwrites(tmp_path):
    source = tmp_path / "source.db"
    copy = tmp_path / "snapshot.db"
    connection = connect(source)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE schema_migrations(version INTEGER)")
        connection.execute("INSERT INTO schema_migrations VALUES(13)")
        connection.commit()
        snapshot(source, copy)
        with pytest.raises(FileExistsError):
            snapshot(source, copy)
        duplicate = connect(copy)
        try:
            assert duplicate.execute("SELECT version FROM schema_migrations").fetchone() == (13,)
        finally:
            duplicate.close()
    finally:
        connection.close()


async def test_bot_shutdown_releases_sqlite_and_bot_session(settings_factory, monkeypatch):
    from aiogram import Bot, Dispatcher
    from aiogram.client.session.aiohttp import AiohttpSession

    from bot.main import run_bot

    settings = settings_factory()
    events = []

    async def commands(bot, values):
        events.append("commands")

    async def polling(dispatcher, bot, **kwargs):
        assert dispatcher["app"].db.connected
        assert kwargs["tasks_concurrency_limit"] == 6
        events.append("polling")

    async def close(session):
        events.append("http closed")

    monkeypatch.setattr(Bot, "set_my_commands", commands)
    monkeypatch.setattr(Dispatcher, "start_polling", polling)
    monkeypatch.setattr(AiohttpSession, "close", close)
    await run_bot(settings)
    assert events == ["commands", "polling", "http closed"]
    reopened = Database(settings.database_path)
    await reopened.connect()
    try:
        assert await reopened.schema_version() == 15
    finally:
        await reopened.close()
