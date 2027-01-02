import json
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

import services.player_cards as cards
from bot.public_navigation import PublicCB
from services.player_card_avatar import avatar_silhouette, fit_avatar, light_avatar_background
from services.player_cards import SIZE, SLOTS
from services.result_models import PlayerDraft, new_draft_payload
from services.roblox_accounts import RobloxAccounts, RobloxUnavailable
from tests.fakes import ADMIN_ID, STRANGER_ID
from tests.test_public_statistics import seed
from tests.test_schedule_handlers import button_callbacks, edit_markup


def sample_png() -> bytes:
    output = BytesIO()
    with Image.new("RGBA", (100, 100)) as source:
        ImageDraw.Draw(source).rectangle((10, 25, 29, 64), fill=(15, 20, 25, 255))
        source.save(output, "PNG")
    return output.getvalue()


def test_avatar_fits_visible_character_preserving_alpha_and_aspect():
    with fit_avatar(sample_png(), (120, 100)) as result:
        assert result.size == (50, 100)
        assert result.mode == "RGBA"
        assert result.getpixel((0, 0)) == (15, 20, 25, 255)
    assert fit_avatar(None, (120, 100)) is None
    assert fit_avatar(b"bad PNG", (120, 100)) is None


async def test_full_body_avatar_uses_id_and_keeps_stale_png_during_errors(monkeypatch):
    client = RobloxAccounts()
    calls = []

    async def lookup(method, url, *, params):
        calls.append((method, url, params))
        if len(calls) > 1:
            raise RobloxUnavailable("offline")
        return {"data": [
            {"targetId": 2, "state": "Completed", "imageUrl": "https://bad.example/x"},
            {"targetId": 1, "state": "Completed", "imageUrl": "https://tr.rbxcdn.com/avatar.png"},
        ]}

    async def fetch(url):
        assert url == "https://tr.rbxcdn.com/avatar.png"
        return sample_png()

    monkeypatch.setattr(client, "_json", lookup)
    monkeypatch.setattr(client, "_fetch_avatar_png", fetch)
    assert await client.full_body_png(1) == await client.full_body_png(1) == sample_png()
    assert await client.full_body_png(0) is None
    method, url, params = calls[0]
    assert (method, url) == ("GET", "https://thumbnails.roblox.com/v1/users/avatar")
    assert params == {"userIds": 1, "size": "420x420", "format": "Png", "isCircular": "false"}
    client._full_body[1] = (0, sample_png())
    assert await client.full_body_png(1) == sample_png()
    assert len(calls) == 2


async def test_card_source_season_totals_and_visibility(settings_factory, database):
    h, season_id, player = await seed(settings_factory, database)
    repository = h.app.public
    row = await repository.card_statistics(player, season_id)
    assert row["matches"] == 2 and row["goals"] == 3 and row["mvp"] == 2
    assert row["position_group"] == "ST"
    assert row["season_club"] is None  # The appearances are for distinct clubs.
    assert (await repository.seasonal(player))[0]["season_id"] == season_id
    await database.execute("UPDATE seasons SET is_public=0 WHERE id=?", (season_id,))
    assert await repository.card_statistics(player, season_id) is None


async def test_card_source_uses_confirmed_keeper_participation_and_published_awards(settings_factory, database):
    h, season_id, _ = await seed(settings_factory, database)
    repository = h.app.public
    match = (await h.app.results.season_facts(season_id))[2]
    payload = new_draft_payload(match.match_id, home_label=match.home_label, away_label=match.away_label,
                                home_score=1, away_score=0)
    payload.players = [PlayerDraft("gk", "CardKeeper", "home", "ГК", saves=8, confirmed_halves=(1, 2))]
    result, _ = await h.app.results.confirm_result(match_id=match.match_id, payload=payload, actor_id=ADMIN_ID)
    player = (await repository.search("CardKeeper"))[0]["player_id"]
    row = await repository.card_statistics(player, season_id)
    assert row["clean_sheets"] == 1 and row["saves"] == 8 and row["goals_conceded"] == 0
    assert row["recorded_round_awards"] is None
    await database.execute(
        "INSERT INTO notification_events(season_id,kind,ref,stamp,extras) VALUES (?,'awards',?,'',?)",
        (season_id, match.round_id, json.dumps({"award": [[result.id, "gk", "cardkeeper"]]})),
    )
    assert (await repository.card_statistics(player, season_id))["recorded_round_awards"] == 1
    second_match = (await h.app.results.season_facts(season_id))[3]
    second = new_draft_payload(second_match.match_id, home_label=second_match.home_label,
                               away_label=second_match.away_label, home_score=1, away_score=3)
    second.players = [PlayerDraft("gk", "CardKeeper", "home", "ГК", saves=2, confirmed_halves=(1, 2))]
    await h.app.results.confirm_result(match_id=second_match.match_id, payload=second, actor_id=ADMIN_ID)
    row = await repository.card_statistics(player, season_id)
    assert row["goals_conceded"] == 3 and row["clean_sheets"] == 1
    assert cards.card_text(row)["points"] == "3"
    assert cards.card_text(row)["points_label"] == "Пропущенные голы"
    await database.execute("DELETE FROM match_lineups WHERE result_id=?", (result.id,))
    row = await repository.card_statistics(player, season_id)
    assert row["clean_sheets"] is None and row["goals_conceded"] is None
    assert cards.card_text(row)["points"] == "—"


async def test_profile_card_photo_and_original_with_configured_test_template(settings_factory, database, monkeypatch):
    h, season_id, player = await seed(settings_factory, database)
    resource_dir = h.app.cards.resources
    (resource_dir / "fonts").mkdir(parents=True)
    (resource_dir / "fonts" / "test.ttf").write_bytes(b"test font")
    (resource_dir / "styles.json").write_text(json.dumps({
        "styles": {"test": {"font": "test.ttf", "color": "#ffffff", "size": 28, "line_height": 34, "tracking": 0}},
        "slots": dict.fromkeys(SLOTS, "test"),
    }), encoding="utf-8")
    truetype = ImageFont.truetype

    def test_font(font, size, *args, **kwargs):
        if isinstance(font, BytesIO) and font.getvalue() == b"test font":
            return ImageFont.load_default(size=size)
        return truetype(font, size, *args, **kwargs)

    monkeypatch.setattr(ImageFont, "truetype", test_font)
    await h.click(STRANGER_ID, PublicCB(action="profile", item=player).pack())
    season_select = button_callbacks(edit_markup(h))["Карточка игрока"]
    await h.click(STRANGER_ID, season_select)
    card = next(value for value in button_callbacks(edit_markup(h)).values()
                if PublicCB.unpack(value).action == "card_photo")
    assert PublicCB.unpack(card).page == season_id
    await h.click(STRANGER_ID, card)
    photo = next(call for call in reversed(h.session.calls) if type(call).__name__ == "SendPhoto")
    original = button_callbacks(photo.reply_markup)["Оригинал PNG"]
    await h.click(STRANGER_ID, original)
    document = next(call for call in reversed(h.session.calls) if type(call).__name__ == "SendDocument")
    assert photo.photo.data == document.document.data
    with Image.open(BytesIO(photo.photo.data)) as rendered, Image.open(h.app.cards.base) as source:
        assert rendered.size == SIZE
        assert rendered.getpixel((0, 0)) == source.convert("RGBA").getpixel((0, 0))
    assert len(h.app.cards._cache) == 1
    await database.execute("UPDATE seasons SET is_public=0 WHERE id=?", (season_id,))
    await h.click(STRANGER_ID, original)
    assert sum(type(call).__name__ == "SendDocument" for call in h.session.calls) == 1


def test_oversize_identity_stays_left_of_avatar_and_two_club_lines_stay_above_position(monkeypatch):
    styles = cards._figma_styles()
    fonts = dict.fromkeys((style.font for style in styles.values()), b"fixture")
    monkeypatch.setattr(cards, "_font", lambda _, size: ImageFont.load_default(size=size))
    calls = []
    monkeypatch.setattr(cards, "_text", lambda _draw, value, rect, _style, _data, *, size: calls.append(
        (value, rect, size),
    ))
    with Image.new("L", (400, 842), 255) as alpha:
        cards._identity_text(None, {
            "nickname": "AVeryLong_PlayerNickname_ThatWillWrap",
            "club": "A Very Long Football Club Name",
        }, styles, fonts, alpha, (745, 146))
    nick_rows = [entry for entry in calls if entry[1][1] < cards.SLOTS["club"][1]]
    assert len(nick_rows) == 2 and all(entry[2] >= 74 for entry in nick_rows)
    club_rows = calls[len(nick_rows):]
    assert len(club_rows) == 2
    assert all(x + width <= 745 - 22 and y + height <= cards.SLOTS["position"][1]
               for _, (x, y, width, height), _ in club_rows)
    assert all(x + width <= 745 - 22 for _, (x, y, width, height), _ in nick_rows)


def test_large_statistics_use_one_size_and_keep_original_baseline(monkeypatch):
    styles = cards._figma_styles()
    fonts = dict.fromkeys((style.font for style in styles.values()), b"fixture")
    monkeypatch.setattr(cards, "_font", lambda _, size: ImageFont.load_default(size=size))
    painted = {}
    monkeypatch.setattr(cards, "_text", lambda _draw, value, rect, style, _data, *, size=None:
                        painted.update({rect: (size, style.baseline)}))
    fields = dict.fromkeys(SLOTS, "1")
    fields["secondary"] = "9999999"
    for image_name in ("base", "static"):
        assert (cards.ASSETS / f"{image_name}.png").is_file()
    cards.PlayerCards._compose(cards.BASE.read_bytes(), cards.STATIC.read_bytes(), fields, styles, fonts, None, b"")
    number_styles = {painted[SLOTS[name]] for name in cards._STAT_NUMBERS}
    assert len(number_styles) == 1
    size, baseline = number_styles.pop()
    assert 0 < size < 120 and baseline == 131


def test_subtle_light_is_conditional_and_silhouette_has_transparent_edges():
    with (
        Image.new("RGBA", (260, 340), (9, 9, 9, 255)) as card,
        Image.new("RGBA", (90, 150), (13, 13, 13, 255)) as dark,
        Image.new("RGBA", (90, 150), (188, 188, 188, 255)) as light,
        avatar_silhouette() as fallback,
    ):
        origin, bounds = (90, 90), (50, 40, 220, 290)
        assert not light_avatar_background(card, light, origin, bounds)
        assert card.getpixel((135, 165)) == (9, 9, 9, 255)
        assert light_avatar_background(card, dark, origin, bounds)
        assert card.getpixel((0, 0)) == (9, 9, 9, 255)
        channels = card.getpixel((135, 165))
        assert channels[0] == channels[1] == channels[2] and 9 < channels[0] < 40
        assert fallback.getpixel((0, 0))[3] == 0
        assert fallback.getpixel((100, 30))[3] == 255
