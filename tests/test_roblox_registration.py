from dataclasses import replace

import pytest

from bot.handlers.public import build_public_router
from bot.public_navigation import PublicCB
from database.public_roblox import AccountConflict
from database.public_statistics import PublicStatistics, RankingFilters
from services.result_models import PlayerDraft, new_draft_payload
from services.roblox_accounts import RobloxAccount, RobloxAccounts, RobloxUnavailable, avatar_url
from tests.fakes import ADMIN_ID, STRANGER_ID, TEST_CHANNEL_ID
from tests.test_results_handlers import setup_season_with_match
from tests.test_schedule_handlers import button_callbacks

AVATAR = "https://tr.rbxcdn.com/fixture/150/150/AvatarHeadshot/Png"
ACCOUNT = RobloxAccount(7811, "Alpha_123", "Captain", AVATAR)


async def fixture(settings_factory, database):
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)
    public = build_public_router()
    public.parent_router = h.dp
    h.dp.sub_routers.remove(public)
    h.dp.sub_routers.insert(0, public)
    facts = await h.app.results.match_facts(match_id)
    payload = new_draft_payload(match_id, home_label=facts.home_label, away_label=facts.away_label,
                                home_score=2, away_score=1)
    payload.players = [PlayerDraft("p1", ACCOUNT.username, "home", "НАП", goals=2),
                       PlayerDraft("p2", ACCOUNT.display_name, "away", "НАП", goals=1)]
    await h.app.results.confirm_result(match_id=match_id, payload=payload, actor_id=ADMIN_ID)
    return h, season_id


async def test_public_client_uses_exact_username_and_caches(monkeypatch):
    client = RobloxAccounts()
    calls = []

    async def transport(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if "/avatar-headshot" in url:
            return {"data": [{"targetId": ACCOUNT.user_id, "state": "Completed", "imageUrl": AVATAR}]}
        return {"data": [{"id": ACCOUNT.user_id, "name": ACCOUNT.username, "displayName": ACCOUNT.display_name}]}

    monkeypatch.setattr(client, "_json", transport)
    assert await client.by_username("ALPHA_123") == ACCOUNT
    assert await client.by_username("alpha_123") == ACCOUNT
    assert len(calls) == 2 and calls[0][2]["json"]["excludeBannedUsers"]
    assert await client.by_username("Captain") is None
    with pytest.raises(ValueError, match="Username"):
        await client.by_username("https://example.test/a")
    assert not avatar_url("https://evil.test/image")
    assert not avatar_url("https://tr.rbxcdn.com@evil.test/image")


async def test_dispatcher_registration_avatar_admin_review_and_notifications(settings_factory, database, monkeypatch):
    h, _ = await fixture(settings_factory, database)

    async def lookup(value):
        assert value == ACCOUNT.username
        return ACCOUNT

    monkeypatch.setattr(h.app.roblox, "by_username", lookup)

    async def lookup_id(identifier):
        assert identifier == ACCOUNT.user_id
        return ACCOUNT

    monkeypatch.setattr(h.app.roblox, "by_id", lookup_id)
    await h.click(STRANGER_ID, PublicCB(action="own").pack())
    assert "Введите Username Roblox" in h.last_edit().text
    await h.send_text(STRANGER_ID, ACCOUNT.username)
    preview = next(call for call in reversed(h.session.calls)
                   if type(call).__name__ == "SendPhoto" and call.chat_id == STRANGER_ID)
    assert preview.photo == AVATAR
    assert {button.text for row in preview.reply_markup.inline_keyboard for button in row} >= {
        "Да, это я", "Нет, другой аккаунт",
    }
    assert not await h.app.public.own_request(STRANGER_ID)
    await h.click(STRANGER_ID, button_callbacks(preview.reply_markup)["Да, это я"])
    notice = next(call for call in reversed(h.session.calls)
                  if type(call).__name__ == "SendPhoto" and call.chat_id == ADMIN_ID)
    assert "Alpha_123 · матчи 1 · голы 2" in notice.caption
    assert "Display Name · Captain" in notice.caption and "Telegram" in notice.caption
    approve = button_callbacks(notice.reply_markup)["Одобрить"]
    await h.click(STRANGER_ID, approve)
    assert h.last_answer().show_alert and not await h.app.public.own_profile(STRANGER_ID)

    await h.click(ADMIN_ID, approve)
    player_id = await h.app.public.own_profile(STRANGER_ID)
    assert (await h.app.public.account_for(player_id))["roblox_id"] == ACCOUNT.user_id
    assert "одобрена" in h.last_text(STRANGER_ID)
    assert len(await h.app.public.registrations(history=True)) == 1
    await h.click(STRANGER_ID, PublicCB(action="own").pack())
    card = next(call for call in reversed(h.session.calls)
                if type(call).__name__ == "SendPhoto" and call.chat_id == STRANGER_ID)
    assert "Профиль подтверждён LTL" in card.caption
    assert str(STRANGER_ID) not in card.caption and "tg://user" not in card.caption
    assert card.photo == AVATAR


async def test_request_duplicates_rejection_reapply_and_revoke(settings_factory, database):
    h, _ = await fixture(settings_factory, database)
    repo = h.app.public
    request = await repo.submit_registration(STRANGER_ID, "@fixture", ACCOUNT)
    with pytest.raises(AccountConflict, match="уже есть заявка"):
        await repo.submit_registration(STRANGER_ID + 1, "Other", ACCOUNT)
    with pytest.raises(AccountConflict, match="уже есть заявка"):
        await repo.submit_registration(STRANGER_ID, "Other", replace(ACCOUNT, user_id=999))
    await h.click(ADMIN_ID, PublicCB(action="rb_reject", item=request).pack())
    assert "отклонена" in h.last_text(STRANGER_ID)
    second = await repo.submit_registration(STRANGER_ID, "@fixture", ACCOUNT)
    assert second != request
    await repo.decide_registration(second, ADMIN_ID, approve=True)
    with pytest.raises(AccountConflict, match="уже привязан"):
        await repo.submit_registration(STRANGER_ID + 1, "Other", ACCOUNT)
    with pytest.raises(AccountConflict, match="уже привязан"):
        await repo.submit_registration(STRANGER_ID, "Other", replace(ACCOUNT, user_id=1000))
    assert await repo.revoke_roblox(ACCOUNT.user_id) == STRANGER_ID
    assert await repo.own_profile(STRANGER_ID) is None
    assert (await repo.search(ACCOUNT.username))[0]["nickname"] == ACCOUNT.username


async def test_rename_keeps_original_results_and_isolates_statistics(settings_factory, database):
    h, season = await fixture(settings_factory, database)
    repo = h.app.public
    request_id = await repo.submit_registration(STRANGER_ID, "Applicant", ACCOUNT)
    await repo.decide_registration(request_id, ADMIN_ID, approve=True)
    canonical = await repo.own_profile(STRANGER_ID)
    changed = replace(ACCOUNT, username="Alpha_New")
    assert await repo.sync_roblox_account(changed)
    facts = (await h.app.results.season_facts(season))[1]
    result = new_draft_payload(facts.match_id, home_label=facts.home_label, away_label=facts.away_label,
                               home_score=3, away_score=0)
    result.players = [PlayerDraft("p1", changed.username, "home", "НАП", goals=3)]
    await h.app.results.confirm_result(match_id=facts.match_id, payload=result, actor_id=ADMIN_ID)
    assert (await repo.profile(canonical))["goals"] == 5
    assert (await repo.search(changed.username))[0]["player_id"] == canonical
    assert (await repo.search(ACCOUNT.username))[0]["player_id"] == canonical
    assert (await repo.ranking(RankingFilters(metric="goals")))[0]["matches"] == 2
    assert {row["nickname"] for row in await database.fetchall("SELECT nickname FROM match_player_stats")} >= {
        "Alpha_123", "Alpha_New",
    }
    assert len(await database.fetchall("SELECT * FROM public_roblox_names")) == 2
    official = PublicStatistics(database, -1009876000002, TEST_CHANNEL_ID)
    assert not await official.account_for(canonical) and not await official.search(changed.username)
    assert await official.own_profile(STRANGER_ID) is None


async def test_conflict_requires_manual_profile_and_legacy_link_can_upgrade(settings_factory, database):
    h, _ = await fixture(settings_factory, database)
    repo = h.app.public
    profile = (await repo.search(ACCOUNT.username))[0]["player_id"]
    legacy = await repo.request_link(STRANGER_ID, profile)
    row = await repo.own_request(STRANGER_ID)
    await repo.decide(row["id"], ADMIN_ID, approve=True, code=legacy)
    upgrade = await repo.submit_registration(STRANGER_ID, "Legacy", ACCOUNT)
    await repo.decide_registration(upgrade, ADMIN_ID, approve=True)
    assert await repo.own_profile(STRANGER_ID) == profile

    other = replace(ACCOUNT, user_id=8321)
    pending = await repo.submit_registration(STRANGER_ID + 1, "Second", other)
    with pytest.raises(AccountConflict, match="вручную"):
        await repo.decide_registration(pending, ADMIN_ID, approve=True)
    await repo.decide_registration(pending, ADMIN_ID, approve=True, selected_name="Captain")
    player = await repo.own_profile(STRANGER_ID + 1)
    assert (await repo.registration(pending))["player_id"] == player
    assert (await repo.profile(player))["goals"] == 1
    assert (await repo.profile(profile))["goals"] == 2


async def test_roblox_outage_keeps_registration_retryable(settings_factory, database, monkeypatch):
    h, _ = await fixture(settings_factory, database)
    seen = []

    async def unavailable(_):
        seen.append(1)
        if len(seen) == 1:
            raise RobloxUnavailable("Roblox временно недоступен.")
        return ACCOUNT

    monkeypatch.setattr(h.app.roblox, "by_username", unavailable)
    await h.click(STRANGER_ID, PublicCB(action="own").pack())
    await h.send_text(STRANGER_ID, ACCOUNT.username)
    assert "Roblox временно недоступен" in h.last_text(STRANGER_ID)
    await h.send_text(STRANGER_ID, ACCOUNT.username)
    assert len(seen) == 2 and not await h.app.public.own_request(STRANGER_ID)


async def test_avatar_unavailable_does_not_break_account_lookup(monkeypatch):
    client = RobloxAccounts()

    async def transport(method, url, **kwargs):
        if method == "POST":
            return {"data": [{"id": ACCOUNT.user_id, "name": ACCOUNT.username, "displayName": ACCOUNT.display_name}]}
        raise RobloxUnavailable("thumbnail outage")

    monkeypatch.setattr(client, "_json", transport)
    assert await client.by_username(ACCOUNT.username) == replace(ACCOUNT, avatar="")
