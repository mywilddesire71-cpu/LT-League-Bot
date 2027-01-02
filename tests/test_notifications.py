from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage

from bot.context import AppContext
from bot.notifications_runtime import NotificationRuntime
from bot.public_navigation import PublicCB
from database.league_repositories import LeagueDataError
from database.notifications import NotificationRepository
from database.public_statistics import PublicStatistics
from services.awards import round_awards
from services.entities import FormattedMessage
from services.result_models import PlayerDraft, new_draft_payload
from tests.fakes import ADMIN_ID, STRANGER_ID, TEST_CHANNEL_ID
from tests.test_public_statistics import seed
from tests.test_schedule_handlers import button_callbacks, edit_markup

PRODUCTION = -1009876000002


async def link(h, player, user=ADMIN_ID):
    code = await h.app.public.request_link(user, player)
    request = await h.app.public.own_request(user)
    await h.app.public.decide(request["id"], ADMIN_ID, approve=True, code=code)


async def finish_match(h, match):
    payload = new_draft_payload(match.match_id, home_label=match.home_label, away_label=match.away_label,
                                home_score=3, away_score=0)
    payload.players = [PlayerDraft("player", "КАПИТАН", "home", "НАП", goals=3)]
    result, _ = await h.app.results.confirm_result(match_id=match.match_id, payload=payload, actor_id=ADMIN_ID)
    return result, payload


async def update_time(db, match_id, kickoff, status="scheduled"):
    local = kickoff.astimezone(ZoneInfo("Europe/Moscow"))
    await db.execute("UPDATE schedule_matches SET kickoff_at=?,match_date=?,start_time=?,status=? WHERE id=?",
                     (kickoff.isoformat(), local.date().isoformat(), local.strftime("%H:%M"), status, match_id))


async def sent_checkin(h, match, kickoff, now):
    job = await h.app.automation.ensure_manual_checkin(match, kickoff, now, ADMIN_ID)
    assert await h.app.automation.claim(job["id"], job["revision"], now, FormattedMessage("Отпись"), manual=True)
    await h.app.automation.finish(job["id"], "sent", message_id=77, channel_id=str(TEST_CHANNEL_ID))
    return await h.app.automation.get(job["id"])


def opt_time():
    return datetime.now(UTC) - timedelta(seconds=1)


async def test_preferences_and_favorites_controls(settings_factory, database):
    h, _, player = await seed(settings_factory, database)
    await h.send_text(ADMIN_ID, "/start")
    buttons = button_callbacks(h.last_send(ADMIN_ID).reply_markup)
    await h.click(ADMIN_ID, buttons["🔔 Уведомления"])
    assert await h.app.notifications.preferences(ADMIN_ID) == set()
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["○ Мой результат"])
    assert await h.app.notifications.preferences(ADMIN_ID) == {"result"}
    await h.click(ADMIN_ID, PublicCB(action="profile", item=player).pack())
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["Подписаться"])
    assert "выключена" in h.last_edit().text
    assert await h.app.notifications.favorite(ADMIN_ID, "player", player)
    await h.click(ADMIN_ID, next(value for label, value in button_callbacks(edit_markup(h)).items()
                                 if label.startswith("Удалить")))
    assert not await h.app.notifications.favorite(ADMIN_ID, "player", player)
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["‹ К настройкам"])
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["Отключить все уведомления"])
    assert not await h.app.notifications.preferences(ADMIN_ID)
    await h.click(STRANGER_ID, PublicCB(action="n_option", item=0, page=1).pack())
    assert not await h.app.notifications.preferences(STRANGER_ID)


async def test_result_mvp_combined_durable_and_corrected_result_is_not_resent(settings_factory, database):
    h, season, player = await seed(settings_factory, database)
    await link(h, player)
    runtime = NotificationRuntime(h.app, h.bot)
    match = (await h.app.results.season_facts(season))[2]
    await runtime.tick(datetime.now(UTC))
    await h.app.notifications.discover(datetime.now(UTC))
    assert not await database.fetchall("SELECT * FROM notification_queue")
    await database.execute("UPDATE notification_events SET happened='2000-01-01T00:00:00Z'")
    for kind in ("result", "mvp", "following"):
        await h.app.notifications.set_option(ADMIN_ID, kind, True, opt_time())
    await h.app.notifications.set_favorite(ADMIN_ID, "club", match.home_club_id, True, opt_time())
    result, payload = await finish_match(h, match)
    await h.app.notifications.discover(datetime.now(UTC))
    await database.close()
    await database.connect()
    app = AppContext.create(h.app.settings, database)
    await app.notifications.recover()
    restarted = NotificationRuntime(app, h.bot)
    await restarted.tick(datetime.now(UTC))
    sent = h.last_send(ADMIN_ID)
    assert "MVP матча" in sent.text and "3 гол." in sent.text and "Оценка " in sent.text
    assert PublicCB.unpack(button_callbacks(sent.reply_markup)["Центр матча"]).item == match.match_id
    rows = await database.fetchall("SELECT state FROM notification_queue")
    assert [row["state"] for row in rows] == ["sent"]
    await h.app.results.update_result(result.id, payload, actor_id=ADMIN_ID)
    await restarted.tick(datetime.now(UTC))
    assert sum(isinstance(call, SendMessage) for call in h.session.calls) == 1


async def test_following_production_scope_and_hidden_season_before_delivery(settings_factory, database):
    h, season, player = await seed(settings_factory, database)
    official = PublicStatistics(database, PRODUCTION, TEST_CHANNEL_ID)
    repo = NotificationRepository(official, (), TEST_CHANNEL_ID)
    with pytest.raises(LeagueDataError):
        await h.app.notifications.set_option(STRANGER_ID, "following", True, opt_time())
    await repo.set_option(STRANGER_ID, "following", True, opt_time())
    match = (await h.app.results.season_facts(season))[2]
    with pytest.raises(LeagueDataError):
        await repo.set_favorite(STRANGER_ID, "club", match.home_club_id, True, opt_time())
    await finish_match(h, match)
    await repo.discover(datetime.now(UTC))
    assert not await database.fetchall("SELECT * FROM notification_queue")
    async with database.transaction() as tx:
        await tx.execute("INSERT INTO production_seasons VALUES (?,?,?,?)", (season, PRODUCTION, ADMIN_ID,
                                                                             opt_time().isoformat()))
        await tx.execute("INSERT INTO active_publication_mode VALUES (1,?,?)", (season, PRODUCTION))
    new_settings = settings_factory(PRODUCTION_CHANNEL_ID=str(PRODUCTION))
    app = AppContext.create(new_settings, database)
    await app.routing.restore()
    await app.notifications.set_favorite(STRANGER_ID, "player", player, True, opt_time())
    next_match = (await app.results.season_facts(season))[3]
    payload = new_draft_payload(next_match.match_id, home_label=next_match.home_label, away_label=next_match.away_label,
                                home_score=1, away_score=0)
    payload.players = [PlayerDraft("p", "Капитан", "home", goals=1)]
    await app.results.confirm_result(match_id=next_match.match_id, payload=payload, actor_id=ADMIN_ID)
    await app.notifications.discover(datetime.now(UTC))
    await NotificationRuntime(app, h.bot).tick(datetime.now(UTC))
    assert "Результат по подписке" in h.last_send(STRANGER_ID).text
    assert "гол." not in h.last_send(STRANGER_ID).text
    last_match = (await app.results.season_facts(season))[4]
    payload.match_id = last_match.match_id
    payload.home_label, payload.away_label = last_match.home_label, last_match.away_label
    await app.results.confirm_result(match_id=last_match.match_id, payload=payload, actor_id=ADMIN_ID)
    await app.notifications.discover(datetime.now(UTC))
    await database.execute("UPDATE seasons SET is_public=0 WHERE id=?", (season,))
    await NotificationRuntime(app, h.bot).tick(datetime.now(UTC))
    assert sum(isinstance(call, SendMessage) for call in h.session.calls) == 1
    assert (await database.fetchone("SELECT state FROM notification_queue ORDER BY id DESC LIMIT 1"))["state"] == "cancelled"


async def test_reminder_and_moves_require_confirmed_lineup(settings_factory, database):
    h, season, player = await seed(settings_factory, database)
    await link(h, player)
    repo = h.app.notifications
    for kind in ("checkin", "reminder", "move"):
        await repo.set_option(ADMIN_ID, kind, True, opt_time())
    upcoming = (await h.app.results.season_facts(season))[2]
    start = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(days=1, hours=2)
    await update_time(database, upcoming.match_id, start)
    now = datetime.now(UTC)
    job = await sent_checkin(h, upcoming, start, now)
    runtime = NotificationRuntime(h.app, h.bot)
    await runtime.tick(now)
    assert not h.session.sent_messages
    lineup = await h.app.automation.record_lineup(job, -10012345, 99, ADMIN_ID, "", "home",
                                                  [{"nickname": "КАПИТАН"}], "На проверку")
    await runtime.tick(now)
    assert not h.session.sent_messages
    assert await h.app.automation.decide_lineup(lineup["id"], "home", [{"nickname": "КАПИТАН"}])
    await runtime.tick(datetime.now(UTC))
    assert "Опубликована отпись" in h.last_send(ADMIN_ID).text
    await runtime.tick(start - timedelta(minutes=31))
    assert len(h.session.sent_messages) == 1
    await runtime.tick(start - timedelta(minutes=30))
    assert "До матча" in h.last_send(ADMIN_ID).text
    shifted = start + timedelta(days=1)
    await update_time(database, upcoming.match_id, shifted, "postponed")
    await runtime.tick(start - timedelta(minutes=29))
    assert "Матч перенесён" in h.last_send(ADMIN_ID).text
    await runtime.tick(shifted - timedelta(minutes=30))
    await runtime.tick(shifted - timedelta(minutes=29))
    assert len(h.session.sent_messages) == 4


async def test_awards_require_final_publication_and_retries_handle_flood_forbidden_and_restart(settings_factory, database):
    h, season, player = await seed(settings_factory, database)
    await link(h, player)
    repo = h.app.notifications
    for kind in ("award", "team"):
        await repo.set_option(ADMIN_ID, kind, True, opt_time())
    played = (await h.app.public.history(player))[-1]["match_id"]
    match = await h.app.results.match_facts(played)
    entries = await h.app.results.rated_players(season, match.round_id)
    selected, _ = round_awards(entries, {})
    assert selected["mvp"].nickname.casefold() == "капитан"
    unfinished = (await h.app.results.season_facts(season))[2]
    await database.execute("UPDATE schedule_matches SET round_id=? WHERE id=?", (match.round_id, unfinished.match_id))
    await repo.stage_awards(season, match.round_id, selected, transport="manual", channel=str(TEST_CHANNEL_ID),
                            delivery="preliminary", scope="")
    assert not await database.fetchall("SELECT * FROM notification_award_snapshots")
    await database.execute("UPDATE schedule_matches SET status='cancelled' WHERE round_id=? AND id<>?",
                           (match.round_id, played))
    await repo.stage_awards(season, match.round_id, selected, transport="manual", channel=str(TEST_CHANNEL_ID),
                            delivery="final", scope="")
    await repo.discover(datetime.now(UTC))
    assert not await database.fetchall("SELECT * FROM notification_queue")
    await database.execute("INSERT INTO publication_delivery VALUES (?,?,'sending',NULL)", (str(TEST_CHANNEL_ID), "final"))
    await database.execute("UPDATE publication_delivery SET state='sent',message_id=88 WHERE delivery_key='final'")
    runtime = NotificationRuntime(h.app, h.bot)
    call = SendMessage(chat_id=ADMIN_ID, text="test")
    h.session.request_error = TelegramRetryAfter(method=call, message="rate", retry_after=60)
    now = datetime.now(UTC)
    await runtime.tick(now)
    pending = await database.fetchone("SELECT id,state,attempts FROM notification_queue")
    assert (pending["state"], pending["attempts"]) == ("queued", 1)
    await repo.recover()
    await runtime.tick(now + timedelta(seconds=59))
    assert len(h.session.calls) == 1
    h.session.request_error = TelegramForbiddenError(method=call, message="blocked")
    await runtime.tick(now + timedelta(seconds=61))
    assert not await repo.preferences(ADMIN_ID)
    assert (await database.fetchone("SELECT state FROM notification_queue"))["state"] == "failed"
    await database.execute("UPDATE notification_queue SET state='sending'")
    await repo.recover()
    assert (await database.fetchone("SELECT state FROM notification_queue"))["state"] == "uncertain"


async def test_second_lineup_confirmed_inside_reminder_window(settings_factory, database):
    def both_admins(**overrides):
        return settings_factory(ADMIN_IDS=f"{ADMIN_ID},{STRANGER_ID}", **overrides)

    h, season, first_player = await seed(both_admins, database)
    await link(h, first_player)
    upcoming, other = (await h.app.results.season_facts(season))[2:4]
    payload = new_draft_payload(other.match_id, home_label=other.home_label, away_label=other.away_label,
                                home_score=0, away_score=0)
    payload.players = [PlayerDraft("other", "OtherPlayer", "away", "ГК")]
    await h.app.results.confirm_result(match_id=other.match_id, payload=payload, actor_id=ADMIN_ID)
    second_player = (await h.app.public.search("OtherPlayer"))[0]["player_id"]
    await link(h, second_player, STRANGER_ID)
    repo = h.app.notifications
    for user in (ADMIN_ID, STRANGER_ID):
        await repo.set_option(user, "reminder", True, opt_time())
    start = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(days=1, hours=2)
    await update_time(database, upcoming.match_id, start)
    job = await sent_checkin(h, upcoming, start, datetime.now(UTC))
    await h.app.automation.record_lineup(job, -10012345, 99, ADMIN_ID, "", "home",
                                         [{"nickname": "КАПИТАН"}], None)
    runtime = NotificationRuntime(h.app, h.bot)
    await runtime.tick(start - timedelta(minutes=30))
    assert [message.chat.id for message in h.session.sent_messages] == [ADMIN_ID]
    await h.app.automation.record_lineup(job, -10012345, 100, STRANGER_ID, "", "away",
                                         [{"nickname": "OtherPlayer"}], None)
    await runtime.tick(start - timedelta(minutes=20))
    await runtime.tick(start - timedelta(minutes=19))
    assert [message.chat.id for message in h.session.sent_messages] == [ADMIN_ID, STRANGER_ID]
