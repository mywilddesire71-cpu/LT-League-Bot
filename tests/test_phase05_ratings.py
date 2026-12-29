from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

import pytest

from bot.callbacks import MenuCB, RatingsCB, ResultEditCB, ResultMatchCB
from services.awards import RatedAppearance, round_awards, season_form
from services.entities import utf16_len
from services.rating_emojis import RatingEmoji
from services.ratings import DEFAULT_FORMULA, RatingFormula, calculate_rating, match_ratings, rating_key
from services.result_models import SIDE_HOME, PlayerDraft, SubstitutionDraft, new_draft_payload
from services.result_posts import build_channel_post
from tests.fakes import ADMIN_ID
from tests.test_result_posts import make_bundle, make_facts, player
from tests.test_results_handlers import setup_season_with_match

FORMULA = RatingFormula(1, DEFAULT_FORMULA)


@pytest.mark.parametrize(("role", "stats", "score", "expected"), [
    ("GK", (0, 0, 10), (2, 0), ("8.860", 89)),
    ("CM", (1, 2, 2), (3, 3), ("8.15", 82)),
    ("ST", (3, 1, 0), (4, 2), ("8.79", 88)),
    ("GK", (20, 20, 20), (20, 0), ("28.46", 100)),
])
def test_approved_formula(role, stats, score, expected) -> None:
    raw, displayed = calculate_rating(
        FORMULA, role, goals=stats[0], assists=stats[1], saves=stats[2],
        team_score=score[0], opponent_score=score[1], conceded=score[1], clean_sheet=True,
    )
    assert displayed == expected[1]
    assert raw == Decimal(expected[0])
    assert rating_key(Decimal("8.15")) == 82
    settings = deepcopy(DEFAULT_FORMULA)
    settings["GK"]["conceded"] = "10"
    assert calculate_rating(RatingFormula(2, settings), "GK", goals=0, assists=0, saves=0,
                            team_score=0, opponent_score=20, conceded=20)[1] == 30


def test_unknown_participation_substitutions_raw_mvp_and_manual_override() -> None:
    draft = new_draft_payload(1, home_label="H", away_label="A", home_score=1, away_score=2)
    draft.half(2).away_score = 3
    goalkeeper = PlayerDraft("p1", "Keeper", SIDE_HOME, "ГК", saves=10)
    draft.players = [goalkeeper]
    unknown = match_ratings(draft, FORMULA)
    assert Decimal(unknown["players"]["p1"]["raw"]) == Decimal("7.91")
    goalkeeper.confirmed_halves = (1, 2)
    known = match_ratings(draft, FORMULA)
    assert Decimal(known["players"]["p1"]["raw"]) == Decimal("7.31")
    draft.substitutions = [SubstitutionDraft(SIDE_HOME, 2, "Keeper", "Other")]
    assert Decimal(match_ratings(draft, FORMULA)["players"]["p1"]["raw"]) == Decimal("7.31")
    goalkeeper.confirmed_halves = (1,)
    assert Decimal(match_ratings(draft, FORMULA)["players"]["p1"]["raw"]) == Decimal("7.67")

    draft.players = [PlayerDraft("p1", "One", SIDE_HOME, "НАП", goals=10),
                     PlayerDraft("p2", "Two", SIDE_HOME, "НАП", goals=11)]
    scored = match_ratings(draft, FORMULA)
    assert scored["players"]["p1"]["value"] == scored["players"]["p2"]["value"] == 100
    assert scored["mvp"] == "p2"
    draft.rating_overrides["p2"] = 80
    assert match_ratings(draft, FORMULA)["mvp"] == "p2"
    draft.players[0].goals = 11
    tied = match_ratings(draft, FORMULA)
    assert tied["mvp"] is None and tied["ties"] == ["p1", "p2"]
    draft.mvp_override = "p1"
    draft.rating_overrides["p1"] = 87
    manual = match_ratings(draft, FORMULA)
    assert manual["mvp"] == "p1" and manual["players"]["p1"]["value"] == 87


def test_premium_mvp_line_is_bold_inside_single_quote() -> None:
    from dataclasses import replace

    bundle = replace(
        make_bundle(players=(player(1, "MVP🦅", SIDE_HOME, goals=1, assists=2, saves=1),
                             player(2, "Second", "away"))),
        ratings={"mvp": "p1", "players": {"p1": {"value": 87}, "p2": {"value": 60}}},
    )
    message = build_channel_post(
        bundle, make_facts(home_premium_emoji_id="56"),
        rating_emojis={87: "57"}, mvp_emoji_id="58",
        emoji_fallbacks={"56": "🦅", "57": "🟩", "58": "👑"},
    )
    quote, = (entity for entity in message.entities if entity.type == "blockquote")
    mvp, = (entity for entity in message.entities if entity.type == "bold" and entity.offset == quote.offset)
    line = "🦅 MVP🦅 | 1+2+1 | 🟩 (👑 MVP)"
    assert message.entity_text(mvp) == line and mvp.length == utf16_len(line)
    assert message.entity_text(quote).endswith("\n\n🇪🇸 Second | 0+0+0 | 6.0")
    assert tuple(entity.custom_emoji_id for entity in message.custom_emoji_entities
                 if mvp.offset <= entity.offset < mvp.offset + mvp.length) == ("56", "57", "58")


def test_round_award_manual_replacement_and_unique_lineup() -> None:
    rows = [
        RatedAppearance(index, "p1", 1, name, position, rating, Decimal(rating) / 10,
                        f"2027-01-0{index}T18:00", None, "")
        for index, (name, position, rating) in enumerate(
            (("Same", "ГК", 90), ("Same", "НАП", 95), ("Mid", "ЦП", 80),
             ("First", "НАП", 85), ("Second", "НАП", 81), ("Reserve", "ЦП", 70)), 1,
        )
    ]
    selected, warnings = round_awards(rows, {"cm": rows[-1].key})
    assert not warnings and selected["cm"].nickname == "Reserve"
    assert selected["mvp"].nickname == "Same"
    assert len({selected[slot].identity for slot in ("gk", "cm", "st1", "st2")}) == 4
    assert selected["gk"].nickname == "Same"
    assert next(item for item in season_form(rows) if item.nickname == "Same").form == (95, 90)


async def test_rating_version_and_correction_are_preserved_on_confirmation(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory)
    result_repo = h.app.results
    payload = new_draft_payload(match_id, home_label="H", away_label="A")
    payload.players.append(PlayerDraft("p1", "Rated", SIDE_HOME, "ЦП", saves=1))
    result, _ = await result_repo.confirm_result(match_id=match_id, payload=payload, actor_id=ADMIN_ID)
    first = await result_repo.get_bundle(result.id)
    assert first.ratings["version"] == 1 and first.ratings["players"]["p1"]["value"] == 62
    changed = deepcopy(DEFAULT_FORMULA)
    changed["base"] = "7.0"
    await result_repo.save_rating_formula(changed, expected_version=1, actor_id=ADMIN_ID)
    assert (await result_repo.get_bundle(result.id)).ratings == first.ratings
    payload.players[0].saves = 2
    await result_repo.update_result(result.id, payload, actor_id=ADMIN_ID)
    corrected = await result_repo.get_bundle(result.id)
    assert corrected.ratings["version"] == 1 and corrected.ratings["players"]["p1"]["value"] == 63
    assert len(await result_repo.rated_players(season_id)) == 1
    await result_repo.cancel_result(result.id, actor_id=ADMIN_ID)
    assert await result_repo.rated_players(season_id) == []


async def test_ratings_editor_controls_and_awards_preview(settings_factory, database) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    await h.click(ADMIN_ID, MenuCB(action="ratings").pack())
    assert "Рейтинги и награды" in h.last_edit().text
    await h.click(ADMIN_ID, RatingsCB(action="edit").pack())
    await h.send_text(ADMIN_ID, "base=6.1")
    assert (await h.app.results.rating_formula()).version == 2
    await h.click(ADMIN_ID, ResultMatchCB(action="manual_text", match_id=match_id).pack())
    await h.send_text(ADMIN_ID, "1т: 2:0\n2т: 0:0\nХозяева:\nRated | НАП | 2+0+0")
    assert "7.8" in h.last_send(ADMIN_ID).text
    await h.click(ADMIN_ID, ResultEditCB(action="input", match_id=match_id, value="rating~p1").pack())
    await h.send_text(ADMIN_ID, "8,7")
    assert "8.7" in h.last_send(ADMIN_ID).text and "вручную" in h.last_send(ADMIN_ID).text
    await h.click(ADMIN_ID, ResultEditCB(action="mvp_set", match_id=match_id, value="p1").pack())
    await h.click(ADMIN_ID, ResultMatchCB(action="confirm_do", match_id=match_id, value="accept_warnings").pack())
    bundle = await h.app.results.get_bundle_by_match(match_id)
    assert bundle.ratings["mvp_override"] == "p1" and bundle.ratings["players"]["p1"]["value"] == 87
    await h.app.emojis.save_rating_emojis([RatingEmoji(87, "90001", "🟩")], expected={87: None}, actor_id=ADMIN_ID)
    facts = await h.app.results.match_facts(match_id)
    action = RatingsCB(action="award_preview", season_id=season_id, round_id=facts.round_id)
    await h.click(ADMIN_ID, action.pack())
    preview = h.session.send_message_calls(ADMIN_ID)[-1]
    assert "Лучший игрок тура" in preview.text and "Символическая сборная" in preview.text
    assert "Rated | 🟩" in preview.text
    confirm = next(button.callback_data for row in h.last_edit().reply_markup.inline_keyboard
                   for button in row if "Опубликовать" in button.text)
    await h.click(ADMIN_ID, confirm)
    assert h.telethon_client.send_calls[0]["text"] == preview.text
