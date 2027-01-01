import pytest

from bot.callbacks import MenuCB
from bot.handlers.public import build_public_router
from bot.public_navigation import PublicCB
from database.league_repositories import LeagueDataError
from database.public_statistics import PublicStatistics, RankingFilters
from services.result_models import PlayerDraft, new_draft_payload
from tests.fakes import ADMIN_ID, STRANGER_ID, TEST_CHANNEL_ID
from tests.test_results_handlers import setup_season_with_match
from tests.test_schedule_handlers import button_callbacks, edit_markup


async def seed(settings_factory, database):
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)
    public = build_public_router()
    public.parent_router = h.dp
    h.dp.sub_routers.remove(public)
    h.dp.sub_routers.insert(0, public)
    matches = await h.app.results.season_facts(season_id)
    first, second = matches[:2]
    assert first.match_id == match_id
    for facts, nickname, goals in ((first, "Капитан", 2), (second, "КАПИТАН", 1)):
        payload = new_draft_payload(facts.match_id, home_label=facts.home_label, away_label=facts.away_label,
                                    home_score=goals, away_score=0)
        payload.players.append(PlayerDraft("p1", nickname, "home", "НАП", goals=goals))
        await h.app.results.confirm_result(match_id=facts.match_id, payload=payload, actor_id=ADMIN_ID)
    profile = (await h.app.public.search("капитан"))[0]
    return h, season_id, profile["player_id"]


async def test_public_dispatcher_search_links_and_admin_boundary(settings_factory, database):
    h, _, player = await seed(settings_factory, database)
    await h.send_text(STRANGER_ID, "/start")
    buttons = button_callbacks(h.last_send(STRANGER_ID).reply_markup)
    assert "🔎 Поиск игрока" in buttons and "Панель управления" not in buttons
    await h.click(STRANGER_ID, buttons["🔎 Поиск игрока"])
    await h.send_text(STRANGER_ID, "КаП")
    search = h.last_send(STRANGER_ID)
    match = next(value for label, value in button_callbacks(search.reply_markup).items() if "КАПИТАН" in label)
    await h.click(STRANGER_ID, match)
    profile = h.last_edit()
    assert "Матчи 2" in profile.text and "Последние 10" in profile.text
    assert "Черновик" not in profile.text and str(STRANGER_ID) not in profile.text
    await h.click(STRANGER_ID, PublicCB(action="requests").pack())
    assert h.last_answer().show_alert
    await h.click(STRANGER_ID, MenuCB(action="settings").pack())
    assert h.last_answer().show_alert

    await h.click(STRANGER_ID, PublicCB(action="link_send", item=player).pack())
    pending = await h.app.public.own_request(STRANGER_ID)
    assert await h.app.public.own_profile(STRANGER_ID) is None
    await h.click(ADMIN_ID, PublicCB(action="requests").pack())
    assert pending["code"] not in h.last_edit().text
    await h.click(ADMIN_ID, PublicCB(action="verify_link", item=pending["id"]).pack())
    await h.send_text(ADMIN_ID, "WRONG")
    assert "не совпал" in h.last_text(ADMIN_ID)
    await h.send_text(ADMIN_ID, pending["code"])
    assert await h.app.public.own_profile(STRANGER_ID) == player
    with pytest.raises(LeagueDataError, match="уже есть привязка"):
        await h.app.public.request_link(STRANGER_ID + 1, player)
    await h.click(STRANGER_ID, PublicCB(action="own").pack())
    assert "КАПИТАН" in h.last_edit().text
    await h.send_text(ADMIN_ID, "/start")
    panel = button_callbacks(h.last_send(ADMIN_ID).reply_markup)
    await h.click(ADMIN_ID, panel["Панель управления"])
    assert "⚙️ Настройки" in button_callbacks(edit_markup(h))
    await h.click(ADMIN_ID, PublicCB(action="minimum").pack())
    await h.send_text(ADMIN_ID, "3")
    assert await h.app.public.minimum() == 3


async def test_statistics_filters_scope_and_missing_ratings(settings_factory, database):
    h, season, player = await seed(settings_factory, database)
    repo = h.app.public
    assert not await repo.search("ка%'_")
    history = await repo.history(player)
    assert [row["goals"] for row in history] == [1, 2]
    assert all(row["rating"] for row in history)
    assert sum(row["mvp"] for row in history) == 2
    first = await repo.profile(player)
    assert first["matches"] == 2 and first["points"] == 3 and first["mvp"] == 2
    assert (await repo.seasonal(player))[0]["goals"] == 3
    await database.execute("DELETE FROM match_ratings WHERE result_id=?", (history[0]["result_id"],))
    profile = await repo.profile(player)
    assert profile["rating"] == history[1]["rating"] and profile["mvp"] == 1
    assert (await repo.history(player))[0]["rating"] is None
    assert not await repo.ranking(RankingFilters(position="GK"))
    assert not await repo.ranking(RankingFilters(stage="playoff"))
    club = history[0]["club_id"]
    filtered = await repo.ranking(RankingFilters(metric="goals", season=season, club=club, position="ST"))
    assert filtered[0]["player_id"] == player
    assert await repo.minimum() == 1
    await repo.set_minimum(3)
    assert not await repo.ranking(RankingFilters(metric="rating"))
    assert (await repo.ranking(RankingFilters(metric="form")))[0]["player_id"] == player
    assert (await repo.ranking(RankingFilters(metric="goals")))[0]["goals"] == 3
    assert len(await repo.results(season)) == 2

    production = -1009988776655
    official = PublicStatistics(database, production, TEST_CHANNEL_ID)
    assert not await official.search("КАПИТАН")
    assert not await official.profile(player)
    assert not await official.results(season)
    assert not await official.seasons()
    await database.execute(
        "INSERT INTO production_seasons VALUES (?,?,?,?)", (season, production, ADMIN_ID, "2027-01-02T00:00:00+00:00"),
    )
    assert (await official.profile(player))["matches"] == 2
    assert not await repo.profile(player)


async def test_public_sections_and_player_search_pagination(settings_factory, database):
    h, _, _ = await seed(settings_factory, database)
    facts = (await h.app.results.season_facts((await h.app.seasons.active()).id))[2]
    payload = new_draft_payload(facts.match_id, home_label=facts.home_label, away_label=facts.away_label,
                                home_score=0, away_score=0)
    payload.players = [PlayerDraft(f"p{index}", f"Pager{index:02}", "home" if index % 2 else "away", "ГК")
                       for index in range(10)]
    await h.app.results.confirm_result(match_id=facts.match_id, payload=payload, actor_id=ADMIN_ID)
    first = await h.app.public.search("PAGER")
    second = await h.app.public.search("pager", 8)
    assert len(first) == 9 and len(second) == 2
    assert first[8]["player_id"] == second[0]["player_id"]

    for route, label in (("schedule", "Расписание"), ("table", "Турнирная таблица"), ("results", "Результаты"),
                         ("teams", "Команды"), ("awards", "Награды"), ("rank", "Топ игроков")):
        await h.click(STRANGER_ID, PublicCB(action=route).pack())
        assert label in h.last_edit().text
    await h.click(STRANGER_ID, PublicCB(action="award", item=facts.round_id).pack())
    assert "Награды" in h.last_edit().text


def test_public_rate_limit_and_expiry(monkeypatch):
    from bot import public_navigation

    now = [0.0]
    monkeypatch.setattr(public_navigation, "monotonic", lambda: now[0])
    sessions = public_navigation.PublicSessions()
    assert all(sessions.admit(1) for _ in range(16))
    assert sessions.admit(1) is None
    assert sessions.admit(2) is not None
    now[0] = 900
    assert sessions.get(1) is None and sessions.admit(1) is not None



async def test_v14_backfills_confirmed_unicode_nicknames(tmp_path, monkeypatch):
    import database.migrations as migrations
    from database.db import Database
    from tests.test_results_repositories import make_four_club_season

    full = migrations.MIGRATIONS
    monkeypatch.setattr(migrations, "MIGRATIONS", tuple(item for item in full if item.version < 14))
    db = Database(tmp_path / "legacy.db")
    await db.connect()
    try:
        season, _, _, schedule, _ = await make_four_club_season(db, activate=False)
        await db.execute("UPDATE seasons SET status='active' WHERE id=?", (season.id,))
        season_id = season.id
        match_id = (await schedule.matches_for_round(season_id, 1))[0].id
        result = await db.execute(
            "INSERT INTO match_results(season_id,match_id,home_score,away_score,confirmed_by,"
            "confirmed_at,created_at,updated_at) VALUES (?,?,1,0,?,?,?,?)",
            (season_id, match_id, ADMIN_ID, *("2027-01-03T00:00:00+00:00",) * 3),
        )
        await db.execute(
            "INSERT INTO match_player_stats(result_id,player_key,nickname,team_side,position,goals) "
            "VALUES (?,'p1','Старый Игрок','home','ГК',1)", (result,),
        )
    finally:
        await db.close()
    monkeypatch.setattr(migrations, "MIGRATIONS", full)
    await db.connect()
    try:
        row, = await PublicStatistics(db, None, TEST_CHANNEL_ID).search("СТАРЫЙ")
        assert row["nickname"] == "Старый Игрок"
        saved = await db.fetchone("SELECT nickname_key, position_group FROM match_player_stats")
        assert (saved["nickname_key"], saved["position_group"]) == ("старый игрок", "GK")
    finally:
        await db.close()


async def test_ambiguous_names_cannot_be_claimed(settings_factory, database):
    h, _, player = await seed(settings_factory, database)
    history = await h.app.public.history(player)
    await database.execute(
        "INSERT INTO match_player_stats(result_id,player_key,nickname,team_side,nickname_key) "
        "VALUES (?,'opponent','Капитан','away','капитан')", (history[0]["result_id"],),
    )
    assert (await h.app.public.profile(player))["matches"] == 1
    with pytest.raises(LeagueDataError, match="разные игроки"):
        await h.app.public.request_link(STRANGER_ID, player)
