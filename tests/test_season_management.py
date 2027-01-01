from contextlib import closing
from datetime import UTC, datetime, timedelta
from sqlite3 import IntegrityError, connect

import pytest

from bot.callbacks import SeasonCB
from bot.public_navigation import PublicCB
from database.league_repositories import InvalidStateError, LeagueDataError
from database.public_statistics import PublicStatistics, RankingFilters
from services.result_models import PlayerDraft, new_draft_payload
from tests.fakes import ADMIN_ID, STRANGER_ID, TEST_CHANNEL_ID
from tests.test_public_statistics import seed
from tests.test_schedule_handlers import button_callbacks, edit_markup


async def another_season(h, source_id, *, activate=True):
    source = await h.app.seasons.get(source_id)
    season = await h.app.seasons.create(
        name="Следующий", number=2, start_date=source.start_date + timedelta(days=180),
        settings=source.settings, created_by=ADMIN_ID, copied_from_season_id=source_id,
    )
    roster, _ = await h.app.seasons.list_participants(source_id)
    await h.app.seasons.add_participants(season.id, [entry.club_id for entry in roster], actor_id=ADMIN_ID)
    if activate:
        await h.app.seasons.activate(season.id, actor_id=ADMIN_ID)
    await h.app.schedule.generate_regular(season.id, actor_id=ADMIN_ID)
    if activate:
        facts = (await h.app.results.season_facts(season.id))[0]
        payload = new_draft_payload(facts.match_id, home_label=facts.home_label, away_label=facts.away_label,
                                    home_score=4, away_score=0)
        payload.players.append(PlayerDraft("p1", "Капитан", "home", "НАП", goals=4))
        await h.app.results.confirm_result(match_id=facts.match_id, payload=payload, actor_id=ADMIN_ID)
    return season.id


async def test_visibility_rename_archive_and_official_scope(settings_factory, database):
    h, old, player = await seed(settings_factory, database)
    new = await another_season(h, old)

    async def card(season):
        await h.click(ADMIN_ID, SeasonCB(action="view", season_id=season).pack())

    async def press(label):
        await h.click(ADMIN_ID, button_callbacks(edit_markup(h))[label])

    await card(old)
    await press("Переименовать")
    await h.send_text(ADMIN_ID, "  Новое   название ")
    assert (await h.app.seasons.get(old)).name == "Новое название"

    await h.click(STRANGER_ID, PublicCB(action="table").pack())
    await h.click(STRANGER_ID, PublicCB(action="view_select", item=old).pack())
    assert "Новое название" in h.last_edit().text
    await card(old)
    await press("Скрыть из статистики")
    repo = h.app.public
    assert (await repo.profile(player))["goals"] == 4
    assert (await repo.ranking(RankingFilters(metric="form")))[0]["matches"] == 1
    assert not await repo.results(old) and not await repo.award_rounds(old)
    assert [item["name"] for item in await repo.seasonal(player)] == ["Следующий"]
    restore = button_callbacks(edit_markup(h))["Восстановить видимость"]
    await h.click(STRANGER_ID, PublicCB(action="table").pack())
    assert "Следующий" in h.last_edit().text and "Новое название" not in h.last_edit().text
    await h.click(ADMIN_ID, restore)
    assert (await repo.profile(player))["goals"] == 7
    await h.app.seasons.finish(old, actor_id=ADMIN_ID)
    await card(old)
    await press("🗄 В архив")
    await press("✅ Подтвердить архив")
    assert (await h.app.seasons.get(old)).status == "archived"
    assert (await repo.profile(player))["matches"] == 3

    main = -1009000012211
    await database.execute("INSERT INTO production_seasons VALUES (?,?,?,?)",
                           (old, main, ADMIN_ID, datetime.now(UTC).isoformat()))
    official = PublicStatistics(database, main, TEST_CHANNEL_ID)
    assert (await official.profile(player))["goals"] == 3
    assert (await repo.profile(player))["goals"] == 4
    assert await repo.season(new) and not await official.season(new)
    await h.app.seasons.set_visibility(old, False, actor_id=ADMIN_ID)
    assert not await official.search("КаП") and not await official.ranking(RankingFilters())
    assert (await repo.profile(player))["goals"] == 4


async def test_delete_admin_confirmation_snapshot_tasks_and_link_isolation(settings_factory, database):
    h, old, player = await seed(settings_factory, database)
    repo = h.app.public
    code = await repo.request_link(STRANGER_ID, player)
    request = await repo.own_request(STRANGER_ID)
    await repo.decide(request["id"], ADMIN_ID, approve=True, code=code)

    for action in ("rename", "hide", "restore_visibility", "archive", "delete"):
        await h.click(STRANGER_ID, SeasonCB(action=action, season_id=old).pack())
        assert h.last_answer().show_alert
    await h.click(ADMIN_ID, SeasonCB(action="delete", season_id=old).pack())
    assert "Активируйте другой" in h.last_answer().text
    await h.app.seasons.finish(old, actor_id=ADMIN_ID)
    with pytest.raises(InvalidStateError, match="активируйте другой"):
        await h.app.seasons.delete_with_backup(await h.app.seasons.deletion_summary(old),
                                               h.app.settings.data_dir / "backups")

    new = await another_season(h, old)
    due = (datetime.now(UTC) + timedelta(days=4)).isoformat()
    for season in (old, new):
        await database.execute(
            "INSERT INTO automation_jobs(task_key,season_id,kind,owner_id,due_at) VALUES (?,?,'standings',?,?)",
            (f"fixture:{season}", season, ADMIN_ID, due),
        )
        await h.app.automation.enable(season, "standings", ADMIN_ID, True)
    facts = (await h.app.results.season_facts(old))[0]
    await database.execute("INSERT INTO round_award_choices VALUES (?,?)", (facts.round_id, '{"mvp":"1/p1"}'))
    for season in (old, new):
        await database.execute("INSERT INTO publication_delivery VALUES (?,?,'sent',NULL)",
                               (str(TEST_CHANNEL_ID), f"schedule:{season}:1:0:post"))
    old_result = await h.app.results.get_result_by_match(facts.match_id)
    await database.execute("INSERT INTO publication_delivery VALUES (?,?,'sent',NULL)",
                           (str(TEST_CHANNEL_ID), f"result:{old_result.id}:revision:post"))
    roster, _ = await h.app.seasons.list_participants(old)
    await database.execute(
        """INSERT INTO club_replacement_history
           (season_id,participant_id,old_club_id,new_club_id,inherit_points,inherit_results,created_by,created_at)
           VALUES (?,?,?,?,1,1,?,?)""",
        (old, roster[0].id, roster[0].club_id, roster[1].club_id, ADMIN_ID, due),
    )

    async def open_delete():
        await h.click(ADMIN_ID, SeasonCB(action="delete", season_id=old).pack())
        assert "Оценки игроков · 2" in h.last_edit().text
        assert "Сохранённые назначения наград · 1" in h.last_edit().text
        assert "Задачи к отмене · 1" in h.last_edit().text

    await h.click(ADMIN_ID, SeasonCB(action="delete_final", season_id=old, value="forged").pack())
    assert await h.app.seasons.get(old)
    await open_delete()
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["Продолжить"])
    stale = button_callbacks(edit_markup(h))["Удалить окончательно"]
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["Отмена"])
    await h.click(ADMIN_ID, stale)
    assert await h.app.seasons.get(old)
    assert not (h.app.settings.data_dir / "backups").exists()

    await open_delete()
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["Продолжить"])
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["Удалить окончательно"])
    assert "удалён" in h.last_edit().text
    assert await h.app.seasons.get(old) is None
    assert await h.app.seasons.get(new)
    assert not await h.app.automation.jobs(old)
    assert len(await h.app.automation.jobs(new)) == 1
    assert old not in await h.app.automation.options()
    assert await h.app.automation.options()
    assert (await repo.ranking(RankingFilters(metric="goals")))[0]["goals"] == 4
    assert await repo.own_profile(STRANGER_ID) == player
    assert await h.app.clubs.get(roster[0].club_id)
    assert len(await database.fetchall("SELECT * FROM publication_delivery")) == 1
    assert not await database.fetchall("PRAGMA foreign_key_check")
    assert all(type(call).__name__ != "DeleteMessage" for call in h.session.calls)

    backup, = (h.app.settings.data_dir / "backups").glob("*.sqlite3")
    with closing(connect(backup)) as conn:
        assert conn.execute("SELECT id FROM seasons WHERE id=?", (old,)).fetchone() == (old,)
        assert conn.execute("SELECT COUNT(*) FROM automation_jobs WHERE season_id=?", (old,)).fetchone() == (1,)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


async def test_delete_rolls_back_with_backup_or_delete_failure(settings_factory, database, tmp_path):
    h, season_id, player = await seed(settings_factory, database)
    await h.app.seasons.finish(season_id, actor_id=ADMIN_ID)
    await another_season(h, season_id)
    summary = await h.app.seasons.deletion_summary(season_id)
    invalid = tmp_path / "not-a-directory"
    invalid.write_text("test", encoding="utf-8")
    with pytest.raises(LeagueDataError, match="Резервная копия"):
        await h.app.seasons.delete_with_backup(summary, invalid)
    due = datetime.now(UTC).isoformat()
    await database.execute(
        "INSERT INTO automation_jobs(task_key,season_id,kind,owner_id,due_at) VALUES ('rollback',?,'standings',?,?)",
        (season_id, ADMIN_ID, due),
    )
    await database.execute("CREATE TRIGGER fail_delete BEFORE DELETE ON seasons "
                           "BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
    backup_dir = tmp_path / "recovery"
    with pytest.raises(IntegrityError, match="fixture failure"):
        await h.app.seasons.delete_with_backup(await h.app.seasons.deletion_summary(season_id), backup_dir)
    assert await h.app.seasons.get(season_id)
    assert (await h.app.public.profile(player))["goals"] == 7
    assert len(await h.app.automation.jobs(season_id)) == 1
    assert len(list(backup_dir.glob("*.sqlite3"))) == 1
