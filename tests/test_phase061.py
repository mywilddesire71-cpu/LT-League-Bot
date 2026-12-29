from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from bot.callbacks import PublicationEmojiCB, ScheduleCB, SeasonCB, SeasonWizardCB, StandingsPublishCB
from bot.standings_publication import standings_round
from database.league_repositories import InvalidStateError
from services.league_models import PlayoffStage, default_season_settings
from services.result_models import new_draft_payload
from services.result_posts import build_standings_post
from services.standings import StandingMatch, standings_zones
from tests.fakes import ADMIN_ID
from tests.test_handlers import build_harness
from tests.test_result_posts import make_facts, make_row
from tests.test_results_handlers import setup_season_with_match


async def test_quick_test_season_starts_today_and_knows_its_first_kickoff(settings_factory, database, monkeypatch) -> None:
    from bot.handlers import season_ui

    class FrozenTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2031, 5, 6, 9, 15, 0, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(season_ui, "datetime", FrozenTime)
    h = await build_harness(settings_factory, database)
    await h.click(ADMIN_ID, SeasonCB(action="new_blank").pack())
    await h.click(ADMIN_ID, SeasonWizardCB(action="test_today").pack())
    await h.click(ADMIN_ID, SeasonWizardCB(action="confirm").pack())
    season = await h.app.seasons.latest()
    local = FrozenTime.now(ZoneInfo(season.settings.timezone))
    assert season.start_date == local.date() == date(2031, 5, 6)
    assert season.start_date.isoweekday() in season.settings.game_weekdays
    for club in (await h.app.clubs.list_all())[:season.settings.clubs_count]:
        await h.app.seasons.add_participant(season.id, club.id, actor_id=ADMIN_ID)
    plan = await h.app.schedule.preview_regular(season.id)
    assert plan.first_date == season.start_date
    await h.app.schedule.generate_regular(season.id, actor_id=ADMIN_ID)
    first = (await h.app.results.season_facts(season.id))[0]
    kickoff = datetime.combine(first.match_date, first.start_time, ZoneInfo(season.settings.timezone))
    assert kickoff - local == timedelta(minutes=5)


async def test_confirmed_start_shift_keeps_protected_matches_and_result_history(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)
    season = await h.app.seasons.get(season_id)
    original = await h.app.results.match_facts(match_id)
    result_payload = new_draft_payload(match_id, home_label=original.home_label,
                                       away_label=original.away_label, home_score=1)
    result, _ = await h.app.results.confirm_result(match_id=match_id, payload=result_payload, actor_id=ADMIN_ID)
    new_start = season.start_date + timedelta(days=14)
    await h.click(ADMIN_ID, ScheduleCB(action="season_start_input", season_id=season_id).pack())
    await h.send_text(ADMIN_ID, new_start.strftime("%d.%m.%Y"))
    assert "сдвиг расписания" in h.last_send(ADMIN_ID).text
    assert (await h.app.seasons.get(season_id)).start_date == season.start_date
    confirm = next(button.callback_data for row in h.last_send(ADMIN_ID).reply_markup.inline_keyboard
                   for button in row if "Применить" in button.text)
    await h.click(ADMIN_ID, confirm)
    assert (await h.app.seasons.get(season_id)).start_date == new_start
    finished = await h.app.results.match_facts(match_id)
    assert (finished.match_date, finished.start_time, finished.status) == (
        original.match_date, original.start_time, "finished",
    )
    assert (await h.app.results.get_result(result.id)).home_score == 1
    assert min(match.match_date for match in await h.app.results.season_facts(season_id)
               if match.status in ("scheduled", "postponed")) >= new_start
    await h.app.schedule.undo_last(season_id, actor_id=ADMIN_ID)
    assert (await h.app.seasons.get(season_id)).start_date == season.start_date


def test_standings_round_only_labels_a_complete_slice() -> None:
    done = make_facts(round_number=1)
    unfinished = make_facts(match_id=2, round_number=2, status="postponed")
    cancelled = make_facts(match_id=3, round_number=1, status="cancelled")
    entry = StandingMatch(1, 1, "regular", 1, 2, 1, 0, confirmed_at=datetime.now(UTC))
    assert standings_round([done, unfinished, cancelled], [entry], None) == (1, False)
    assert standings_round([done, unfinished, cancelled], [entry], 2) == (2, True)
    partial = replace(entry, match_id=4, round_number=2)
    assert standings_round(
        [done, unfinished, cancelled, make_facts(match_id=4, round_number=2)], [entry, partial], None,
    ) == (2, True)


def test_additional_playoff_entry_band_and_premium_offsets() -> None:
    settings = replace(default_season_settings(), clubs_count=14, playoff_teams=11, playoff_stages=(
        PlayoffStage("round16", "1/8 финала", 4), PlayoffStage("quarterfinal", "Четвертьфинал", 3, 2),
        PlayoffStage("semifinal", "Полуфинал", 2, 1), PlayoffStage("final", "Финал", 1),
    ))
    assert [(zone.color, zone.through_position) for zone in standings_zones(settings)] == [
        ("green", 1), ("blue", 3), ("yellow", 11), ("red", 14),
    ]
    rows = [make_row(number, label=f"Клуб 🏆 {number}", points=3, goals_for=0, goals_against=1)
            for number in (1, 2, 4, 12)]
    post = build_standings_post(
        rows, settings, round_number=1, provisional=True, league_emoji_id="50",
        zone_emoji_ids={"green": "51", "blue": "52"}, emoji_fallbacks={"50": "🏆", "51": "🟩", "52": "🟦"},
    )
    header, = post.formatting_entities
    assert header.type == "bold" and "Промежуточная" in post.entity_text(header)
    assert "после" not in post.entity_text(header)
    assert post.custom_emoji_ids == ("50", "51", "52", "51", "52")
    assert [post.entity_text(entity) for entity in post.custom_emoji_entities] == ["🏆", "🟩", "🟦", "🟩", "🟦"]
    assert " | −1\n" in post.text


async def test_standings_uses_same_premium_preview_for_telethon_and_scheduler(settings_factory, database) -> None:
    from bot.automation_runtime import AutomationRuntime

    h, season_id, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    facts = await h.app.results.match_facts(match_id)
    payload = new_draft_payload(match_id, home_label=facts.home_label, away_label=facts.away_label, home_score=2)
    await h.app.results.confirm_result(match_id=match_id, payload=payload, actor_id=ADMIN_ID)
    emoji = await h.app.emojis.create(custom_emoji_id="1122", name="Квадрат", fallback_char="🟩", actor_id=ADMIN_ID)
    await h.click(ADMIN_ID, PublicationEmojiCB(action="table").pack())
    assert "турнирной таблицы" in h.last_edit().text
    await h.click(ADMIN_ID, PublicationEmojiCB(action="pick", slot="zone_yellow", emoji_id=emoji.id).pack())
    await h.app.emojis.set_publication_emoji("league", emoji_id=emoji.id, actor_id=ADMIN_ID)
    assert (await h.app.emojis.publication_emojis())[("zone_yellow", "")].id == emoji.id
    await h.click(ADMIN_ID, StandingsPublishCB(action="method", season_id=season_id, method="telethon").pack())
    sent_preview = h.last_send(ADMIN_ID)
    season = await h.app.seasons.get(season_id)
    automatic, _ = await AutomationRuntime(h.app, h.bot).build_preview({"kind": "standings"}, season)
    assert sent_preview.text == automatic.text and automatic.custom_emoji_ids.count("1122") == 6
    await h.click(ADMIN_ID, StandingsPublishCB(action="confirm", season_id=season_id, method="telethon").pack())
    assert h.telethon_client.send_calls[0]["text"] == automatic.text
    await h.click(ADMIN_ID, PublicationEmojiCB(action="reset", slot="zone_yellow").pack())
    assert ("zone_yellow", "") not in await h.app.emojis.publication_emojis()


async def test_start_date_preview_rejects_stale_schedule(database) -> None:
    from database.schedule_repositories import ScheduleRepository
    from tests.test_results_repositories import make_four_club_season

    season, _, _, schedule, _ = await make_four_club_season(database)
    assert isinstance(schedule, ScheduleRepository)
    preview = await schedule.preview_operation(
        season.id, {"op": "season_start", "new_date": (season.start_date + timedelta(days=7)).isoformat()},
    )
    assert preview.can_apply
    await schedule.shift_season(season.id, 1, actor_id=ADMIN_ID)
    with pytest.raises(InvalidStateError, match="изменилось"):
        await schedule.apply_operation(season.id, preview.extra["params"], actor_id=ADMIN_ID)


async def test_season_without_schedule_accepts_manual_date_through_confirmation(settings_factory, database) -> None:
    from tests.test_results_repositories import make_four_club_season

    season, _, _, schedule, _ = await make_four_club_season(database, generate=False)
    h = await build_harness(settings_factory, database)
    await h.click(ADMIN_ID, ScheduleCB(action="season_start_input", season_id=season.id).pack())
    await h.send_text(ADMIN_ID, "19.04.2033")
    assert (await h.app.seasons.get(season.id)).start_date == season.start_date
    button = next(button.callback_data for row in h.last_send(ADMIN_ID).reply_markup.inline_keyboard
                  for button in row if "Применить" in button.text)
    await h.click(ADMIN_ID, button)
    assert (await h.app.seasons.get(season.id)).start_date == date(2033, 4, 19)
    plan = await schedule.preview_regular(season.id)
    assert plan.first_date >= date(2033, 4, 19)
