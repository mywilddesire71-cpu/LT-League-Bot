from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace

import pytest
from aiogram.types import Chat, Document, Message, MessageOriginChannel, PhotoSize, Update
from PIL import Image
from telethon.tl.types import InputMediaUploadedPhoto

from bot.automation_runtime import AutomationRuntime
from bot.callbacks import SchedulePublishCB
from bot.handlers.automation_ui import build_discussion_router
from bot.handlers.publication_media_ui import PublicationMediaCB
from database.db import Database
from services.entities import utf16_len
from services.publication_media import CAPTION_LIMIT, PublicationMedia
from services.schedule_publication import ScheduleStyle, build_schedule_parts
from tests.fakes import ADMIN_ID, STRANGER_ID, TEST_CHANNEL_ID, make_user
from tests.test_automation import _fixture
from tests.test_results_handlers import setup_season_with_match
from tests.test_schedule_handlers import button_callbacks, edit_markup


def png(color="red") -> bytes:
    with BytesIO() as data:
        Image.new("RGB", (240, 80), color).save(data, format="PNG")
        return data.getvalue()


async def test_banner_upload_replace_delete_and_reopen(settings_factory, database, monkeypatch) -> None:
    h, _, _ = await setup_season_with_match(database, settings_factory)

    async def upload(doc, content):
        async def download(asset, destination):
            assert asset.file_id == "banner"
            destination.write(content)

        monkeypatch.setattr(h.bot, "download", download)
        await h.click(ADMIN_ID, PublicationMediaCB(action="upload", kind="MATCHES").pack())
        await h.feed(Update(update_id=h.update_id(), message=Message(
            message_id=23, date=datetime.now(UTC), chat=Chat(id=ADMIN_ID, type="private"),
            from_user=make_user(ADMIN_ID), document=doc if isinstance(doc, Document) else None,
            photo=[doc] if isinstance(doc, PhotoSize) else None,
        )))

    await upload(Document(file_id="banner", file_unique_id="d"), png())
    first = await h.app.media.get("MATCHES")
    assert first.content == png()
    await upload(Document(file_id="banner", file_unique_id="d"), b"broken")
    assert await h.app.media.get("MATCHES") == first
    await upload(PhotoSize(file_id="banner", file_unique_id="p", width=240, height=80), png("green"))
    assert not (h.app.media.directory / first.name).exists()
    await h.app.media.set_signature("@newleague")
    reopened = Database(database.path)
    await reopened.connect()
    try:
        media = PublicationMedia(reopened, h.app.media.directory)
        assert (await media.get("MATCHES")).content == png("green")
        assert await media.signature() == "@newleague"
        await media.delete("MATCHES")
    finally:
        await reopened.close()
    assert await h.app.media.get("MATCHES") is None
    assert list(h.app.media.directory.iterdir()) == []


async def test_media_checkin_keeps_id_and_accepts_comments_without_duplicate(
    settings_factory, database, monkeypatch,
) -> None:
    h, season_id, match_id = await setup_season_with_match(database, settings_factory, with_telethon=True)
    h.dp.sub_routers.insert(0, build_discussion_router())
    h.dp.sub_routers[0].parent_router = h.dp
    start = await _fixture(h, database, match_id)
    await h.app.media.replace("MATCHCALL", png())
    await h.app.automation.enable(season_id, "checkin", ADMIN_ID, True)
    due = start - timedelta(minutes=20)
    await AutomationRuntime(h.app, h.bot).tick(due)
    await AutomationRuntime(h.app, h.bot).tick(due + timedelta(seconds=1))
    sent, = h.telethon_client.send_calls
    assert isinstance(sent["media"], InputMediaUploadedPhoto)
    assert h.telethon_client.uploaded_banner == png()
    assert sent["entity"].channel_id == TEST_CHANNEL_ID
    assert {type(item).__name__ for item in sent["formatting_entities"]} >= {
        "MessageEntityBold", "MessageEntityBlockquote",
    }
    group = Chat(id=-1004100200300, type="supergroup")

    async def linked(channel):
        assert channel == TEST_CHANNEL_ID
        return SimpleNamespace(id=channel, linked_chat_id=group.id)

    monkeypatch.setattr(h.bot, "get_chat", linked)
    now = datetime.now(UTC)
    await h.feed(Update(update_id=h.update_id(), message=Message(
        message_id=500, date=now, chat=group, is_automatic_forward=True, caption=sent["text"],
        photo=[PhotoSize(file_id="banner", file_unique_id="p", width=240, height=80)],
        forward_origin=MessageOriginChannel(
            type="channel", date=now, chat=Chat(id=TEST_CHANNEL_ID, type="channel"), message_id=777,
        ),
    )))
    assert await h.app.automation.discussion_job(group.id, 500)
    facts = await h.app.results.match_facts(match_id)
    await h.feed(Update(update_id=h.update_id(), message=Message(
        message_id=501, date=now, chat=group, from_user=make_user(STRANGER_ID), message_thread_id=500,
        text=f"{facts.home_label}\nKeeper | ГК\nCentre | ЦП\nRunner | НАП",
    )))
    assert await database.fetchone("SELECT id FROM automation_lineups WHERE match_id=?", (match_id,))


async def test_schedule_playoff_legs_timezones_and_caption_splitting(settings_factory, database) -> None:
    h, season_id, _ = await setup_season_with_match(database, settings_factory)
    round_record = await h.app.schedule.get_round(season_id, 1)
    original, *_ = await h.app.schedule.matches_for_round(season_id, 1)
    winter = datetime(2027, 1, 15, 16, tzinfo=UTC)
    summer = datetime(2027, 7, 15, 16, tzinfo=UTC)
    fixtures = [
        replace(original, id=i, home_label=f"Клуб {i}", kickoff_at=instant, match_date=instant.date(), leg_number=leg,
                home_premium_emoji_id="99902")
        for i, instant, leg in [(1, winter, 1), (2, winter, 1), (3, summer, 2)]
    ]
    quarterfinal = replace(round_record, stage="playoff", stage_code="quarterfinal")
    style = ScheduleStyle(
        {("league", ""): "99901", ("time", ""): "99903", ("flag", "RU"): "99904"},
        {"99901": "🏆", "99904": "🇷🇺"}, signature="@newleague",
    )
    single = build_schedule_parts(quarterfinal, fixtures[:1], style, limit=CAPTION_LIMIT, legs=2)[0]
    parts = build_schedule_parts(quarterfinal, fixtures, style, limit=utf16_len(single.text) + 10, legs=2)
    assert len(parts) == 3
    assert "1/4, ПЕРВЫЕ МАТЧИ" in parts[0].text
    assert "1/4, ОТВЕТНЫЕ МАТЧИ" in parts[2].text
    assert "🇷🇺 19:00 | 🇺🇦 18:00 | 🇰🇿 21:00" in parts[0].text
    assert "🇷🇺 19:00 | 🇺🇦 19:00 | 🇰🇿 21:00" in parts[2].text
    for part in parts:
        assert part.text.endswith("@newleague") and utf16_len(part.text) <= CAPTION_LIMIT
        spans = {entity.type: entity for entity in part.entities}
        assert part.entity_text(spans["blockquote"]).startswith("⚽ «Клуб")
        details = next(item for item in part.entities if item.type == "bold" and item.offset > 0)
        assert part.entity_text(details) == part.entity_text(spans["blockquote"])
        assert part.entity_text(next(e for e in part.entities if e.type == "bold" and e.offset == 0)).startswith("🏆 // — 1/4,")
        assert part.entity_text(part.custom_emoji_entities[0]) == "🏆"
    with pytest.raises(ValueError, match="Один матч"):
        build_schedule_parts(quarterfinal, fixtures, style, limit=20, legs=2)


async def test_schedule_media_preview_matches_telethon_and_confirmation_is_one_use(settings_factory, database) -> None:
    h, season_id, _ = await setup_season_with_match(database, settings_factory, with_telethon=True)
    await h.app.media.replace("MATCHES", png())
    emoji = await h.app.emojis.create(custom_emoji_id="99901", name="Кубок", fallback_char="🏆", actor_id=ADMIN_ID)
    await h.app.emojis.set_publication_emoji("league", emoji_id=emoji.id, actor_id=ADMIN_ID)
    await h.click(ADMIN_ID, SchedulePublishCB(action="preview", season_id=season_id, round_number=1).pack())
    previews = [item for item in h.session.calls if type(item).__name__ == "SendPhoto"]
    assert previews
    callbacks = button_callbacks(edit_markup(h))
    assert "🤖 Опубликовать через Bot API" not in callbacks
    await h.click(ADMIN_ID, callbacks["💎 Опубликовать через Telethon"])
    confirm = button_callbacks(edit_markup(h))["✅ Опубликовать"]
    await h.click(ADMIN_ID, confirm)
    await h.click(ADMIN_ID, confirm)
    assert [item["text"] for item in h.telethon_client.send_calls] == [item.caption for item in previews]
    assert all(item["entity"].channel_id == TEST_CHANNEL_ID for item in h.telethon_client.send_calls)
    assert all(isinstance(item["media"], InputMediaUploadedPhoto) for item in h.telethon_client.send_calls)
    rows = await h.publication_rows()
    assert len(rows) == len(previews) and all(row["verified"] for row in rows)

