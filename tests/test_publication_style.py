from __future__ import annotations

from pathlib import Path

import pytest
from aiogram.types import MessageEntity

import database.migrations as migrations
from bot.callbacks import MenuCB, PublicationEmojiCB
from database.db import Database
from database.league_repositories import EmojiRepository, StadiumRepository
from tests.fakes import ADMIN_ID
from tests.test_handlers import build_harness


async def test_publication_settings_assignment_replacement_reset_and_preview(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await h.app.stadiums.create(name="Стадион", city="Токио", country_code="JP", actor_id=ADMIN_ID)

    async def click(action: str, slot: str = "", country: str = "", emoji_id: int = 0) -> None:
        await h.click(ADMIN_ID, PublicationEmojiCB(action=action, slot=slot, country=country, emoji_id=emoji_id).pack())

    await h.click(ADMIN_ID, MenuCB(action="emojis").pack())
    assert any("Оформление публикаций" in button.text
               for row in h.last_edit().reply_markup.inline_keyboard for button in row)
    await click("menu")
    assert "Оформление публикаций" in h.last_edit().text
    countries = await h.app.emojis.publication_countries()
    assert {"IT", "JP"} <= set(countries)
    await h.click(ADMIN_ID, PublicationEmojiCB(action="countries", page=countries.index("JP") // 8 + 1).pack())
    assert any("🇯🇵" in button.text for row in h.last_edit().reply_markup.inline_keyboard for button in row)
    await click("send", "league")
    await h.send_text(ADMIN_ID, "🏆", entities=[
        MessageEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id="99901"),
    ])
    settings = await h.app.emojis.publication_emojis()
    league = settings[("league", "")]
    assert league.custom_emoji_id == "99901" and league.fallback_char == "🏆"

    await click("library", "flag", "JP")
    assert league.name in [button.text for row in h.last_edit().reply_markup.inline_keyboard for button in row]
    await click("pick", "flag", "JP", league.id)
    await click("preview", "flag", "JP")
    preview = h.session.send_message_calls(ADMIN_ID)[-1]
    assert preview.text == "🏆 JP"
    assert {(entity.type, entity.offset) for entity in preview.entities} == {("bold", 0), ("custom_emoji", 0)}

    replacement = await h.app.emojis.create(
        custom_emoji_id="99902", name="Новый значок", fallback_char="🥇", actor_id=ADMIN_ID,
    )
    await click("pick", "league", emoji_id=replacement.id)
    await click("pick", "mvp", emoji_id=league.id)
    reopened = Database(database.path)
    await reopened.connect()
    try:
        settings = await EmojiRepository(reopened).publication_emojis()
        assert settings[("league", "")].id == replacement.id
        assert settings[("flag", "JP")].id == settings[("mvp", "")].id == league.id
    finally:
        await reopened.close()

    await click("reset", "league")
    assert ("league", "") not in await h.app.emojis.publication_emojis()
    assert await h.app.emojis.get(replacement.id) is not None
    await click("preview", "league")
    assert h.session.send_message_calls(ADMIN_ID)[-1].text == "🌟 1-й тур"


async def test_upgrade_v5_copies_legacy_roles_and_sets_catalog_stadium_country(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    all_migrations = migrations.MIGRATIONS
    monkeypatch.setattr(migrations, "MIGRATIONS", tuple(item for item in all_migrations if item.version <= 5))
    db = Database(tmp_path / "v5.db")
    await db.connect()
    try:
        legacy = await EmojiRepository(db).create(
            custom_emoji_id="12345", name="Кубок лиги", role="турнир", fallback_char="🏆", actor_id=ADMIN_ID,
        )
    finally:
        await db.close()
    monkeypatch.setattr(migrations, "MIGRATIONS", all_migrations)
    await db.connect()
    try:
        assert await db.schema_version() == 13
        repo = EmojiRepository(db)
        assert (await repo.publication_emojis())[("league", "")].id == legacy.id
        stadiums = await StadiumRepository(db).list_all()
        assert next(stadium for stadium in stadiums if stadium.name == "Альянц Стадиум").country_code == "IT"
        await repo.set_publication_emoji("league", emoji_id=None, actor_id=ADMIN_ID)
    finally:
        await db.close()
    await db.connect()
    try:
        assert await EmojiRepository(db).publication_emojis() == {}
    finally:
        await db.close()
