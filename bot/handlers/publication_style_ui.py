"""Emoji library settings used by result publications."""

from __future__ import annotations

from html import escape
from math import ceil

from aiogram import Bot, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import EmojiCB, PublicationEmojiCB, RatingEmojiCB
from bot.context import AppContext
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from bot.preview import resolve_emoji_fallbacks, send_native_preview
from database.catalog import country_name_for_code, flag_for_country_code
from database.league_repositories import DuplicateError, EmojiRecord, LeagueDataError
from services.entities import Entity, EntityValidationError, FormattedMessage, utf16_len
from services.extraction import extract_from_aiogram_message
from services.standings import STANDINGS_ZONE_EMOJI

_ZONES = {
    "zone_green": "Прямой выход в полуфинал",
    "zone_yellow": "Четвертьфиналы",
    "zone_red": "Вылет",
    "zone_blue": "Дополнительная зона 1",
    "zone_purple": "Дополнительная зона 2",
}
_LABELS = {"league": "Эмодзи лиги", "stadium": "Эмодзи стадиона", "mvp": "Эмодзи MVP", "time": "Эмодзи времени", **_ZONES}
_DEFAULTS = {"league": "🌟", "stadium": "🏟", "mvp": "👑", "time": "🕒",
             **{f"zone_{key}": char for key, char in STANDINGS_ZONE_EMOJI.items()}}
_PAGE_SIZE = 8


class PublicationEmojiStates(StatesGroup):
    waiting = State()


def _card(target: PublicationEmojiCB, current: EmojiRecord | None) -> tuple[str, InlineKeyboardMarkup]:
    country = target.country
    title = (country_name_for_code(country) or country) if country else _LABELS[target.slot]
    standard = flag_for_country_code(country) if country else _DEFAULTS[target.slot]
    current_text = f"{current.fallback_char or standard} {current.name}" if current else f"{standard} Стандартный"
    text = f"<b>{escape(title)}</b>\n\nТекущий эмодзи: {escape(current_text)}"
    if target.slot == "mvp":
        text += "\nЭта настройка предназначена для будущего оформления MVP."
    buttons = InlineKeyboardBuilder()
    for action, label in (
        ("send", "✉️ Отправить замену" if current else "✉️ Отправить Premium-эмодзи"),
        ("library", "🎨 Выбрать из библиотеки"),
        ("preview", "👁 Предпросмотр"),
    ):
        buttons.button(text=label, callback_data=target.model_copy(update={"action": action, "page": 1, "emoji_id": 0}))
    if current:
        buttons.button(text="↩️ Сбросить до стандартного", callback_data=target.model_copy(update={"action": "reset"}))
    buttons.button(
        text="⬅️ Назад",
        callback_data=PublicationEmojiCB(action="countries" if country else "table" if target.slot in _ZONES else "menu"),
    )
    buttons.adjust(1)
    return text, buttons.as_markup()


def _pagination(builder: InlineKeyboardBuilder, target: PublicationEmojiCB, page: int, last: int) -> None:
    if page > 1:
        builder.button(text="⬅️", callback_data=target.model_copy(update={"page": page - 1}))
    if page < last:
        builder.button(text="➡️", callback_data=target.model_copy(update={"page": page + 1}))


async def _show_preview(bot: Bot, chat_id: int, app: AppContext, target: PublicationEmojiCB, emoji: EmojiRecord | None) -> None:
    if target.slot == "flag":
        standard = flag_for_country_code(target.country)
        suffix = country_name_for_code(target.country) or target.country
    else:
        standard = _DEFAULTS[target.slot]
        suffix = {"league": "1-й тур", "stadium": "Стадион, город", "mvp": "MVP", "time": "// — 19:00",
                  **{slot: f"— {label}" for slot, label in _ZONES.items()}}[target.slot]
    prefix = standard
    entities: tuple[Entity, ...] = ()
    if emoji is not None:
        fallbacks = {emoji.custom_emoji_id: emoji.fallback_char} if emoji.fallback_char else {}
        resolved = await resolve_emoji_fallbacks(bot, {emoji.custom_emoji_id}, fallbacks)
        prefix = resolved.get(emoji.custom_emoji_id, standard)
        entities = (Entity("custom_emoji", 0, utf16_len(prefix), custom_emoji_id=emoji.custom_emoji_id),)
    text = f"{prefix} {suffix}"
    if target.slot != "mvp" and target.slot not in _ZONES:
        entities += (Entity("bold", 0, utf16_len(text)),)
    outcome = await send_native_preview(bot, chat_id, FormattedMessage(text, entities), app.settings.secret_values())
    if outcome.warning:
        await bot.send_message(chat_id, outcome.warning, parse_mode=None)


def register_publication_style_handlers(router: Router) -> None:
    @router.callback_query(PublicationEmojiCB.filter())
    async def on_style(
        callback: CallbackQuery, callback_data: PublicationEmojiCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        actor_id = callback.from_user.id
        _require_admin(actor_id, app)
        await state.clear()
        target = callback_data
        actions = ("view", "library", "pick", "send", "reset", "preview")
        allowed = target.slot in _LABELS and not target.country
        if target.action in actions and target.slot == "flag":
            allowed = target.country in await app.emojis.publication_countries()
        if target.action not in ("menu", "countries", "table") and (target.action not in actions or not allowed):
            await _answer(callback, "Настройка недоступна.", show_alert=True)
            return
        builder = InlineKeyboardBuilder()
        if target.action == "menu":
            for slot, label in _LABELS.items():
                if slot not in _ZONES:
                    builder.button(text=label, callback_data=PublicationEmojiCB(action="view", slot=slot).pack())
            builder.button(text="Подпись канала", callback_data="pubmedia:signature:")
            builder.button(text="📊 Турнирная таблица", callback_data=PublicationEmojiCB(action="table"))
            builder.button(text="🌐 Флаги стран", callback_data=PublicationEmojiCB(action="countries").pack())
            builder.button(text="🎚 Оценки игроков", callback_data=RatingEmojiCB(action="menu").pack())
            builder.button(text="⬅️ К эмодзи", callback_data=EmojiCB(action="list").pack())
            text = "<b>Оформление публикаций</b>"
        elif target.action == "table":
            for slot, label in _ZONES.items():
                builder.button(text=f"{_DEFAULTS[slot]} {label}", callback_data=PublicationEmojiCB(action="view", slot=slot))
            builder.button(text="⬅️ К оформлению", callback_data=PublicationEmojiCB(action="menu"))
            text = "<b>Эмодзи турнирной таблицы</b>"
        elif target.action == "countries":
            countries = await app.emojis.publication_countries()
            last = max(1, ceil(len(countries) / _PAGE_SIZE))
            page = min(last, max(1, target.page))
            for code in countries[(page - 1) * _PAGE_SIZE:page * _PAGE_SIZE]:
                name = country_name_for_code(code) or code
                builder.button(
                    text=f"{flag_for_country_code(code)} {name} · {code}",
                    callback_data=PublicationEmojiCB(action="view", slot="flag", country=code).pack(),
                )
            _pagination(builder, target, page, last)
            builder.button(text="⬅️ К оформлению", callback_data=PublicationEmojiCB(action="menu").pack())
            text = "<b>Флаги стран для публикаций</b>"
        elif target.action == "library":
            total = await app.emojis.count()
            last = max(1, ceil(total / _PAGE_SIZE))
            page = min(last, max(1, target.page))
            emojis, _ = await app.emojis.list_page(page, _PAGE_SIZE)
            for emoji in emojis:
                builder.button(
                    text=emoji.name, callback_data=target.model_copy(update={"action": "pick", "emoji_id": emoji.id}),
                )
            _pagination(builder, target, page, last)
            builder.button(text="⬅️ Назад", callback_data=target.model_copy(update={"action": "view"}))
            text = "<b>Выберите Premium-эмодзи из библиотеки</b>"
        elif target.action == "send":
            await state.set_data({"target": target.pack()})
            await state.set_state(PublicationEmojiStates.waiting)
            builder.button(text="❌ Отмена", callback_data=target.model_copy(update={"action": "view"}))
            text = "Отправьте один Premium-эмодзи в сообщении."
        else:
            if target.action in ("pick", "reset"):
                try:
                    await app.emojis.set_publication_emoji(
                        target.slot, target.country, emoji_id=target.emoji_id if target.action == "pick" else None,
                        actor_id=actor_id,
                    )
                except LeagueDataError as exc:
                    await _answer(callback, str(exc), show_alert=True)
                    return
            current = (await app.emojis.publication_emojis()).get((target.slot, target.country))
            text, markup = _card(target, current)
            await _answer(callback)
            if target.action == "preview":
                await _show_preview(bot, actor_id, app, target, current)
                return
            await _edit_or_send(callback, bot, text, markup)
            return
        await _answer(callback)
        await _edit_or_send(callback, bot, text, builder.adjust(1).as_markup())

    @router.message(PublicationEmojiStates.waiting)
    async def on_style_emoji(message: Message, state: FSMContext, app: AppContext) -> None:
        actor_id = message.from_user.id
        _require_admin(actor_id, app)
        data = await state.get_data()
        if not isinstance(data.get("target"), str):
            await state.clear()
            await message.answer("Откройте настройки оформления заново.")
            return
        target = PublicationEmojiCB.unpack(data["target"])
        try:
            formatted = extract_from_aiogram_message(message)
            entities = formatted.custom_emoji_entities
            if len(entities) != 1:
                raise EntityValidationError("Отправьте ровно один Premium-эмодзи.")
            entity = entities[0]
            emoji_id = entity.custom_emoji_id
            assert emoji_id is not None
            emoji = await app.emojis.get_by_custom_id(emoji_id)
            if emoji is None:
                try:
                    emoji = await app.emojis.create(
                        custom_emoji_id=emoji_id, name=f"Premium {emoji_id}",
                        fallback_char=formatted.entity_text(entity), actor_id=actor_id,
                    )
                except DuplicateError:
                    emoji = await app.emojis.get_by_custom_id(emoji_id)
                    if emoji is None:
                        raise
            await app.emojis.set_publication_emoji(
                target.slot, target.country, emoji_id=emoji.id, actor_id=actor_id,
            )
        except (EntityValidationError, LeagueDataError) as exc:
            builder = InlineKeyboardBuilder()
            builder.button(text="❌ Отмена", callback_data=target.model_copy(update={"action": "view"}))
            await message.answer(str(exc), reply_markup=builder.as_markup(), parse_mode=None)
            return
        await state.clear()
        text, markup = _card(target, emoji)
        await message.answer(text, reply_markup=markup, parse_mode="HTML")
