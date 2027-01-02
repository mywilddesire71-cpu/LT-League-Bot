import json

from bot.public_navigation import PublicCB
from database.public_center import club_form
from database.public_statistics import PublicStatistics
from services.result_models import HalfDraft, PlayerDraft, TeamHalfDraft, new_draft_payload
from tests.fakes import ADMIN_ID, STRANGER_ID, TEST_CHANNEL_ID
from tests.test_public_statistics import seed
from tests.test_schedule_handlers import button_callbacks, edit_markup


async def test_club_stats_form_and_historical_appearances(settings_factory, database):
    h, season, player_id = await seed(settings_factory, database)
    repo = h.app.public
    first = (await repo.history(player_id))[-1]
    club_id = first["club_id"]
    assert (await repo.club_seasons(club_id))[0]["id"] == season
    players = await repo.club_players(club_id, season)
    assert players[0]["player_id"] == player_id
    assert players[0]["goals"] == 2 and players[0]["matches"] == 1
    form = await repo.club_fixtures(club_id, season, mode="form")
    assert len(form) == 1 and club_form(form, club_id) == ["В"]
    assert club_form(form, (await repo.match_card(first["match_id"]))["away_club_id"]) == ["П"]

    await h.click(STRANGER_ID, PublicCB(action="table").pack())
    club_buttons = [cb for cb in button_callbacks(edit_markup(h)).values()
                    if PublicCB.unpack(cb).action == "club"]
    selected = next(cb for cb in club_buttons if PublicCB.unpack(cb).item == club_id)
    await h.click(STRANGER_ID, selected)
    assert "Место" in h.last_edit().text and "Последние 10 · В" in h.last_edit().text
    buttons = button_callbacks(edit_markup(h))
    await h.click(STRANGER_ID, buttons["Игроки клуба"])
    assert "выступавшие" in h.last_edit().text and "2+0+0" in h.last_edit().text
    await h.click(STRANGER_ID, button_callbacks(edit_markup(h))["‹ Предыдущий экран"])
    assert "Место" in h.last_edit().text
    await h.click(STRANGER_ID, button_callbacks(edit_markup(h))["История сезонов"])
    season_key = next(cb for cb in button_callbacks(edit_markup(h)).values()
                      if PublicCB.unpack(cb).action == "club_year")
    await h.click(STRANGER_ID, season_key)
    assert "Календарь и результаты" in button_callbacks(edit_markup(h))


async def test_match_card_saved_data_formation_and_navigation(settings_factory, database):
    h, season, player_id = await seed(settings_factory, database)
    repo = h.app.public
    first = (await repo.history(player_id))[-1]
    match_id = first["match_id"]
    existing = await repo.match_card(match_id)
    assert json.loads(existing["stats"]) == []
    facts = (await h.app.results.season_facts(season))[2]
    await database.execute("UPDATE clubs SET premium_emoji_id='123456' WHERE id=?",
                           ((await repo.match_card(facts.match_id))["home_club_id"],))
    payload = new_draft_payload(facts.match_id, home_label=facts.home_label, away_label=facts.away_label,
                                home_score=2, away_score=1)
    payload.halves = [HalfDraft(1, 1, 1), HalfDraft(2, 1, 0)]
    payload.team_stats = [TeamHalfDraft(0, "home", possession=51.5, shots=9),
                          TeamHalfDraft(0, "away", shots=0)]
    payload.players = [
        PlayerDraft(str(i), name, "home", position, goals=goals, saves=saves, confirmed_halves=(1, 2))
        for i, (name, position, goals, saves) in enumerate((
            ("Keeper", "ГК", 0, 3), ("Middle", "ЦП", 0, 0), ("Striker1", "НАП", 2, 0),
            ("Striker2", "НАП", 0, 0),
        ))
    ]
    await h.app.results.confirm_result(match_id=facts.match_id, payload=payload, actor_id=ADMIN_ID)

    for section in ("schedule", "results"):
        await h.click(STRANGER_ID, PublicCB(action=section).pack())
        assert any(PublicCB.unpack(cb).action == "match" for cb in button_callbacks(edit_markup(h)).values())
    await h.click(STRANGER_ID, PublicCB(action="match", item=facts.match_id).pack())
    text = h.last_edit().text
    assert all(value in text for value in ("123456", "Таймы · 1-й 1:1", "51.5% : —", "Удары 9 : 0",
                                           "1–1–2", "НАП · Striker1 / Striker2", "Сейвы игроков · 3 : —"))
    assert "В створ" not in text
    await h.click(STRANGER_ID, button_callbacks(edit_markup(h))["Составы и оценки"])
    assert "Striker1" in h.last_edit().text and "MVP" in h.last_edit().text
    await h.click(STRANGER_ID, button_callbacks(edit_markup(h))["Striker1"])
    assert "История матчей" in button_callbacks(edit_markup(h))
    await h.click(STRANGER_ID, button_callbacks(edit_markup(h))["История матчей"])
    match_link = next(cb for cb in button_callbacks(edit_markup(h)).values()
                      if PublicCB.unpack(cb).action == "match")
    assert PublicCB.unpack(match_link).item == facts.match_id


async def test_public_center_blocks_hidden_and_other_channel_and_unconfirmed_data(settings_factory, database):
    h, season, player = await seed(settings_factory, database)
    repo = h.app.public
    completed = (await repo.history(player))[0]
    match_id, club_id = completed["match_id"], completed["club_id"]
    facts = (await h.app.results.season_facts(season))[2]
    draft = new_draft_payload(facts.match_id, home_label=facts.home_label, away_label=facts.away_label,
                              home_score=91, away_score=12)
    draft.players = [PlayerDraft("draft", "PrivateDraft", "home", "ГК", goals=91)]
    await h.app.results.save_draft(match_id=facts.match_id, payload=draft, created_by=ADMIN_ID)
    scheduled = await repo.match_card(facts.match_id)
    assert scheduled["home_score"] is None and not await repo.match_players(facts.match_id)
    assert not await repo.match_formation(facts.match_id)
    await database.execute("UPDATE schedule_versions SET status='archived' WHERE season_id=?", (season,))
    assert not await repo.match_card(facts.match_id)
    assert await repo.match_card(match_id)
    await database.execute("UPDATE schedule_versions SET status='current' WHERE season_id=?", (season,))
    official = PublicStatistics(database, -1009876000002, TEST_CHANNEL_ID)
    assert await repo.match_card(match_id) and not await official.match_card(match_id)
    await database.execute("UPDATE seasons SET is_public=0 WHERE id=?", (season,))
    assert not await repo.match_card(match_id)
    assert not await repo.club_seasons(club_id)
    assert not await repo.club_fixtures(club_id, season)
    assert not await repo.club_players(club_id, season)
    assert not await repo.match_players(match_id)
    await h.click(STRANGER_ID, PublicCB(action="match", item=match_id).pack())
    assert h.last_answer().show_alert and "Матч недоступен" in h.last_answer().text

    await database.execute("UPDATE seasons SET is_public=1, status='archived' WHERE id=?", (season,))
    assert await repo.match_card(match_id)
    await database.execute("INSERT INTO production_seasons VALUES (?,?,?,?)",
                           (season, official.production, ADMIN_ID, "2027-01-02T00:00:00+00:00"))
    assert await official.match_card(match_id) and await official.club_players(club_id, season)
    assert not await repo.match_card(match_id) and not await repo.club_players(club_id, season)
    await database.execute("DELETE FROM seasons WHERE id=?", (season,))
    assert not await official.match_card(match_id) and not await official.club_seasons(club_id)



async def test_public_match_players_pagination_without_inferred_formation(settings_factory, database):
    h, season, _ = await seed(settings_factory, database)
    repo = h.app.public
    facts = (await h.app.results.season_facts(season))[2]
    payload = new_draft_payload(facts.match_id, home_label=facts.home_label, away_label=facts.away_label,
                                home_score=0, away_score=0)
    payload.players = [PlayerDraft(str(i), f"Player{i}", "home", position)
                       for i, position in enumerate(["ГК", "ЦП", "НАП", "НАП"])]
    payload.players.extend(PlayerDraft(f"a{i}", f"Away{i}", "away", "") for i in range(7))
    await h.app.results.confirm_result(match_id=facts.match_id, payload=payload, actor_id=ADMIN_ID)
    assert not await repo.match_formation(facts.match_id)
    await h.click(STRANGER_ID, PublicCB(action="match_players", item=facts.match_id).pack())
    first_page = button_callbacks(edit_markup(h))
    assert "Далее ›" in first_page and "Player0" in first_page and "Away6" not in first_page
    await h.click(STRANGER_ID, first_page["Далее ›"])
    second_page = button_callbacks(edit_markup(h))
    assert "‹ Назад" in second_page and "Away6" in second_page and "Player0" not in second_page
