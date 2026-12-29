from __future__ import annotations

import pytest
from aiogram.types import MessageEntity

from bot.callbacks import PublicationEmojiCB, RatingEmojiCB
from database.league_repositories import EmojiRepository, LeagueDataError
from services.entities import Entity, FormattedMessage, utf16_len
from services.rating_emojis import RATING_KEYS, RatingEmoji, parse_rating_emojis
from tests.fakes import ADMIN_ID
from tests.test_handlers import build_harness


def _pack(parts: list[tuple[str, str]]) -> FormattedMessage:
    text = ""
    entities: list[Entity] = []
    for prefix, emoji_id in parts:
        text += prefix
        entities.append(Entity("custom_emoji", utf16_len(text), 2, custom_emoji_id=emoji_id))
        text += "🟩"
    return FormattedMessage(text, tuple(reversed(entities)))


def test_rating_import_order_explicit_labels_and_skipped_values() -> None:
    assert parse_rating_emojis(_pack([("", "22"), (" — ", "21")]), start=53) == (
        RatingEmoji(53, "22", "🟩"), RatingEmoji(55, "21", "🟩"),
    )
    assert parse_rating_emojis(_pack([("10.0 ", "12"), ("\n5,3: ", "30")])) == (
        RatingEmoji(100, "12", "🟩"), RatingEmoji(53, "30", "🟩"),
    )
    assert len(parse_rating_emojis(_pack([("", str(1000 + key)) for key in RATING_KEYS]), start=30)) == 71
    with pytest.raises(ValueError, match="границы"):
        parse_rating_emojis(_pack([("", "5"), ("", "6")]), start=100)
    with pytest.raises(ValueError, match="оценка указана несколько"):
        parse_rating_emojis(_pack([("5.3 ", "12"), ("\n5,3: ", "30")]))
    with pytest.raises(ValueError, match="эмодзи указан для нескольких"):
        parse_rating_emojis(_pack([("", "5"), ("", "5")]), start=30)


async def test_rating_import_preview_persistence_and_reset(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await h.click(ADMIN_ID, PublicationEmojiCB(action="menu").pack())
    assert any("Оценки игроков" in button.text
               for row in h.last_edit().reply_markup.inline_keyboard for button in row)

    await h.click(ADMIN_ID, RatingEmojiCB(action="sequential").pack())
    await h.send_text(ADMIN_ID, "5,3")
    await h.send_text(ADMIN_ID, "🟩 — 🟨", entities=[
        MessageEntity(type="custom_emoji", offset=5, length=2, custom_emoji_id="2002"),
        MessageEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id="2001"),
    ])
    assert await h.app.emojis.rating_emojis() == {}
    preview = h.session.send_message_calls(ADMIN_ID)[-2]
    assert "5.3" in preview.text and "5.5" in preview.text and "5.4" not in preview.text
    confirm = h.last_send(ADMIN_ID).reply_markup.inline_keyboard[0][0].callback_data
    await h.click(ADMIN_ID, confirm)
    fresh_repo = EmojiRepository(database)
    assert {key: item.custom_emoji_id for key, item in (await fresh_repo.rating_emojis()).items()} == {
        53: "2001", 55: "2002",
    }
    assert "Заполнено: 2/71" in h.last_edit().text and "5.4" in h.last_edit().text
    await h.click(ADMIN_ID, RatingEmojiCB(action="scale").pack())
    scale = h.last_send(ADMIN_ID)
    assert "3.0  —" in scale.text and "10.0  —" in scale.text
    assert [entity.custom_emoji_id for entity in scale.entities] == ["2001", "2002"]
    await h.click(ADMIN_ID, RatingEmojiCB(action="reset", rating=53).pack())
    assert set(await fresh_repo.rating_emojis()) == {55}
    assert await fresh_repo.get_by_custom_id("2001") is not None


async def test_atomic_rating_replacement_checks_stale_previews_and_conflicts(database) -> None:
    repo = EmojiRepository(database)
    await repo.save_rating_emojis(
        [RatingEmoji(30, "1000", "🟩")], expected={30: None}, actor_id=ADMIN_ID,
    )
    with pytest.raises(LeagueDataError, match="изменились после предпросмотра"):
        await repo.save_rating_emojis(
            [RatingEmoji(30, "1001", "🟩")], expected={30: None}, actor_id=ADMIN_ID,
        )
    with pytest.raises(LeagueDataError, match="вне этого импорта"):
        await repo.save_rating_emojis(
            [RatingEmoji(31, "1000", "🟩"), RatingEmoji(32, "1002", "🟩")],
            expected={31: None, 32: None}, actor_id=ADMIN_ID,
        )
    assert await repo.get_by_custom_id("1002") is None
    await repo.save_rating_emojis(
        [RatingEmoji(30, "1001", "🟨"), RatingEmoji(31, "1000", "🟩")],
        expected={30: "1000", 31: None}, actor_id=ADMIN_ID,
    )
    assert {key: item.custom_emoji_id for key, item in (await repo.rating_emojis()).items()} == {
        30: "1001", 31: "1000",
    }
