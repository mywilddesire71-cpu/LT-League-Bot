from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import connect
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest

import database.migrations as migrations
from bot.automation_runtime import AutomationRuntime
from bot.callbacks import MatchCB, MenuCB
from database.db import Database
from database.league_repositories import ClubRepository
from services.backup import create_backup
from tests.fakes import ADMIN_ID, TEST_CHANNEL_ID
from tests.test_phase062 import png
from tests.test_results_handlers import setup_season_with_match
from tests.test_schedule_handlers import button_callbacks, edit_markup


@pytest.mark.parametrize("from_dashboard", [True, False])
async def test_manual_checkin_via_dispatcher_then_scheduler(settings_factory, database, from_dashboard) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    season = await h.app.seasons.get(season_id)
    ctx = await h.app.schedule.get_match_context(match_id)
    match = ctx[0]
    kickoff = datetime.now(ZoneInfo(season.settings.timezone)).replace(second=0, microsecond=0) + timedelta(minutes=45)
    kickoff_utc = kickoff.astimezone(UTC)
    await database.execute(
        "UPDATE schedule_matches SET match_date=?, start_time=?, kickoff_at=?, status='scheduled' WHERE id=?",
        (kickoff.date().isoformat(), kickoff.strftime("%H:%M"), kickoff_utc.isoformat(), match_id),
    )
    await h.app.media.replace("MATCHCALL", png())
    await h.click(ADMIN_ID, MenuCB(action="menu").pack())
    assert season.name in h.last_edit().text
    menu = button_callbacks(edit_markup(h))
    if from_dashboard:
        await h.click(ADMIN_ID, menu["📢 Опубликовать отпись"])
    else:
        await h.click(ADMIN_ID, menu["📅 Расписание"])
        assert "Опубликовать расписание" in button_callbacks(edit_markup(h))
        card = next(value for value in button_callbacks(edit_markup(h)).values()
                    if value == MatchCB(action="view", match_id=match_id).pack())
        await h.click(ADMIN_ID, card)
        await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["📢 Опубликовать отпись"])
    preview = next(item for item in reversed(h.session.calls) if type(item).__name__ == "SendPhoto")
    confirm = button_callbacks(edit_markup(h))["✅ Опубликовать"]
    assert not h.telethon_client.send_calls
    await h.click(ADMIN_ID, confirm)
    await h.click(ADMIN_ID, confirm)
    await h.app.automation.enable(season_id, "checkin", ADMIN_ID, True)
    await AutomationRuntime(h.app, h.bot).tick(kickoff_utc - timedelta(minutes=20))
    sent, = h.telethon_client.send_calls
    assert sent["entity"].channel_id == TEST_CHANNEL_ID
    assert sent["text"] == preview.caption
    assert match.home_label in sent["text"] and "media" in sent
    await h.click(ADMIN_ID, MatchCB(action="view", match_id=match_id).pack())
    assert "Отпись опубликована" in h.last_edit().text
    assert any(button.url and button.url.endswith("/777") for row in edit_markup(h).inline_keyboard for button in row)
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["⬅️ Назад"])
    assert "Опубликовать расписание" in button_callbacks(edit_markup(h))
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["⬅️ Главное меню"])
    assert season.name in h.last_edit().text


async def test_backup_copies_only_sqlite_and_referenced_media(settings_factory, database, tmp_path) -> None:
    h, _, _ = await setup_season_with_match(database, settings_factory)
    await h.app.media.replace("MATCHES", png())
    banner = await h.app.media.get("MATCHES")
    (h.app.media.directory / "extra.session").write_text("excluded", encoding="utf-8")
    (h.app.media.directory.parent / ".env").write_text("excluded", encoding="utf-8")
    directory = tmp_path / "backup"
    directory.mkdir()
    path = await create_backup(database, h.app.media.directory, directory)
    with ZipFile(path) as archive:
        assert {name for name in archive.namelist() if not name.endswith("/")} == {
            "data/lt_league.db", f"data/media/{banner.name}",
        }
        assert archive.read(f"data/media/{banner.name}") == png()
        extracted = Path(archive.extract("data/lt_league.db", directory / "restore"))
    with connect(extracted) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT filename FROM publication_banners").fetchone()[0] == banner.name


async def test_catalog_migration_preserves_ids_and_import_aliases(tmp_path, monkeypatch) -> None:
    all_migrations = migrations.MIGRATIONS
    monkeypatch.setattr(migrations, "MIGRATIONS", tuple(item for item in all_migrations if item.version < 12))
    db = Database(tmp_path / "catalog.sqlite3")
    await db.connect()
    repo = ClubRepository(db)
    before = {club.full_name: club for club in await repo.list_all()}
    await db.close()
    monkeypatch.setattr(migrations, "MIGRATIONS", all_migrations)
    await db.connect()
    try:
        after = {club.full_name: club for club in await repo.list_all()}
        for old, new in (("Боруссия Дортмунд", "Боруссия"), ("Айнтрахт Франкфурт", "Айнтрахт")):
            assert after[new].id == before[old].id
            record = after[new]
            assert {old, before[old].short_name} <= {record.full_name, record.short_name, *record.aliases}
            await repo.update(record.id, full_name=record.full_name, short_name=record.short_name,
                              aliases=record.aliases, actor_id=ADMIN_ID)
        assert len(after) == len(before)
    finally:
        await db.close()



async def test_main_menu_result_import_awards_table_and_schedule(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    facts = await h.app.results.match_facts(match_id)
    await h.click(ADMIN_ID, MenuCB(action="results").pack())
    assert "Ожидают результата" in h.last_edit().text
    buttons = button_callbacks(edit_markup(h))
    await h.click(ADMIN_ID, next(value for value in buttons.values() if value.startswith(f"rmat:view:{match_id}:")))
    card = button_callbacks(edit_markup(h))
    assert "Дополнительно" in card and all("OCR" not in label for label in card)
    await h.click(ADMIN_ID, card["📋 Импорт результата"])
    await h.send_text(
        ADMIN_ID, f"{facts.home_label} — {facts.away_label}\nСчёт: 2:0\nТаймы: 1:0, 1:0\n"
        f"{facts.home_label}:\nForward | НАП | 2+0+0\n{facts.away_label}:\nKeeper | ГК | 0+0+2",
    )
    preview = h.last_send(ADMIN_ID)
    assert "Forward" in preview.text and "MVP" in preview.text
    pending = button_callbacks(preview.reply_markup)
    await h.click(ADMIN_ID, next(value for value in pending.values() if value.startswith("rmat:confirm:")))
    confirmation = button_callbacks(edit_markup(h))
    await h.click(ADMIN_ID, next(value for value in confirmation.values() if value.startswith("rmat:confirm_do:")))
    assert (await h.app.results.get_result_by_match(match_id)).home_score == 2

    await h.click(ADMIN_ID, MenuCB(action="standings").pack())
    assert "Турнирная таблица" in h.last_edit().text and facts.home_label in h.last_edit().text
    await h.click(ADMIN_ID, MenuCB(action="awards").pack())
    round_button = next(value for value in button_callbacks(edit_markup(h)).values()
                        if value.startswith(f"ratings:awards:{season_id}:{facts.round_id}:"))
    await h.click(ADMIN_ID, round_button)
    buttons = button_callbacks(edit_markup(h))
    await h.click(ADMIN_ID, next(value for value in buttons.values() if value.startswith("ratings:award_preview:")))
    award_preview = h.last_send(ADMIN_ID)
    assert "Forward" in award_preview.text
    buttons = button_callbacks(edit_markup(h))
    await h.click(ADMIN_ID, next(value for value in buttons.values() if value.startswith("ratings:award_send:")))
    assert h.telethon_client.send_calls[-1]["text"] == award_preview.text

    await h.app.media.replace("MATCHES", png())
    await h.click(ADMIN_ID, MenuCB(action="schedule").pack())
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["Опубликовать расписание"])
    preview = next(item for item in reversed(h.session.calls) if type(item).__name__ == "SendPhoto")
    assert "🌟 ТУР " in preview.caption
    assert "Клуб" in preview.caption
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["💎 Опубликовать через Telethon"])
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["✅ Опубликовать"])
    assert h.telethon_client.send_calls[-1]["text"] == preview.caption
