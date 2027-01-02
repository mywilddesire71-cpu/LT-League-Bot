"""Private Telegram delivery for public season cards."""

import asyncio
from io import BytesIO

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import BufferedInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.public_navigation import button
from services.player_cards import CardUnavailable, card_text


class _EmblemBuffer(BytesIO):
    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > 256 * 1024:
            raise ValueError("Oversize Telegram emblem")
        return super().write(data)


async def _emblem(bot, emoji_id: str) -> bytes | None:
    try:
        async with asyncio.timeout(6):
            stickers = await bot.get_custom_emoji_stickers([emoji_id])
            if not stickers:
                return None
            sticker = stickers[0]
            filename = sticker.file_id if not (sticker.is_animated or sticker.is_video) else (
                sticker.thumbnail.file_id if sticker.thumbnail else None
            )
            if filename:
                with _EmblemBuffer() as output:
                    await bot.download(filename, destination=output, timeout=5)
                    return output.getvalue()
    except (OSError, ValueError, TimeoutError, TelegramAPIError):
        return None
    return None


async def deliver_card(app, bot, actor: int, key) -> None:
    if key.action == "card_png":
        original = app.cards.original(key.item)
        if original:
            player, season, png = original
            if await app.public.card_statistics(player, season):
                keyboard = InlineKeyboardBuilder()
                button(keyboard, "‹ К сезонам", "card_seasons", player)
                await bot.send_document(actor, BufferedInputFile(png, filename=f"ltl-player-{player}-season-{season}.png"),
                                        reply_markup=keyboard.as_markup())
                return
        await bot.send_message(actor, "Оригинал недоступен. Откройте свежий предпросмотр карточки.")
        return
    account = await app.public.account_for(key.item)
    canonical = account["player_id"] if account else key.item
    row = await app.public.card_statistics(canonical, key.page)
    if row is None:
        await bot.send_message(actor, "Карточка за этот сезон недоступна.")
        return

    async def avatar():
        return await app.roblox.full_body_png(account["roblox_id"])

    try:
        png = await app.cards.create(
            card_text(row), avatar if account else None, row["season_club_id"],
            emoji_id=row["premium_emoji_id"], emblem_source=lambda identifier: _emblem(bot, identifier),
        )
    except CardUnavailable as error:
        await bot.send_message(actor, str(error))
        return
    if not await app.public.season(key.page):
        return
    filename = f"ltl-player-{canonical}-season-{key.page}.png"
    keyboard = InlineKeyboardBuilder()
    token = app.cards.remember_original(canonical, key.page, png)
    button(keyboard, "Оригинал PNG", "card_png", token)
    button(keyboard, "‹ К сезонам", "card_seasons", canonical)
    markup = keyboard.adjust(1).as_markup()
    try:
        await bot.send_photo(actor, BufferedInputFile(png, filename=filename), reply_markup=markup)
    except TelegramBadRequest:
        await bot.send_document(actor, BufferedInputFile(png, filename=filename), reply_markup=markup)
