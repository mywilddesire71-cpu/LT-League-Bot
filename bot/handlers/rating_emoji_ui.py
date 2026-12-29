"""Administrative catalog and confirmation flow for rating emojis."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from html import escape
from math import ceil
from secrets import token_hex

from aiogram import Bot, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import PublicationEmojiCB, RatingEmojiCB
from bot.context import AppContext
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from bot.preview import resolve_emoji_fallbacks, send_native_preview
from database.league_repositories import EmojiRecord, LeagueDataError
from services.entities import Entity, FormattedMessage, utf16_len
from services.extraction import extract_from_aiogram_message
from services.rating_emojis import (
    RATING_KEYS,
    RatingEmoji,
    parse_rating_emojis,
    parse_rating_key,
    rating_label,
)

_GRID_SIZE = 24
_LIBRARY_SIZE = 8


class RatingEmojiStates(StatesGroup):
    start = State()
    waiting = State()


def _button(builder: InlineKeyboardBuilder, label: str, action: str, **fields: int | str) -> None:
    builder.button(text=label, callback_data=RatingEmojiCB(action=action, **fields))


def _preview_message(
    title: str, rows: Sequence[tuple[int, str | None, str]], replacements: set[int] | None = None,
) -> FormattedMessage:
    lines = [title]
    units = utf16_len(title)
    entities: list[Entity] = []
    for key, emoji_id, fallback in rows:
        prefix = f"{rating_label(key)}  "
        glyph = fallback or ("🔢" if emoji_id else "—")
        if emoji_id:
            entities.append(Entity("custom_emoji", units + 1 + utf16_len(prefix), utf16_len(glyph),
                                   custom_emoji_id=emoji_id))
        line = prefix + glyph
        if replacements and key in replacements:
            line += "  ↺ замена"
        lines.append(line)
        units += 1 + utf16_len(line)
    return FormattedMessage("\n".join(lines), tuple(entities))


async def _show_native(app: AppContext, bot: Bot, chat_id: int, preview: FormattedMessage) -> None:
    outcome = await send_native_preview(bot, chat_id, preview, app.settings.secret_values())
    if outcome.warning:
        await bot.send_message(chat_id, outcome.warning, parse_mode=None)


async def _prepare(
    state: FSMContext, app: AppContext, bot: Bot, chat_id: int, assignments: Sequence[RatingEmoji],
    current: Mapping[int, EmojiRecord],
) -> None:
    keys = {item.rating for item in assignments}
    ids = {item.custom_emoji_id for item in assignments}
    for key, emoji in current.items():
        if key not in keys and emoji.custom_emoji_id in ids:
            raise LeagueDataError(f"Этот эмодзи уже назначен оценке {rating_label(key)} вне текущего импорта.")
    previous = {str(key): current[key].custom_emoji_id if key in current else None for key in keys}
    replacements = {item.rating for item in assignments
                    if previous[str(item.rating)] not in (None, item.custom_emoji_id)}
    preview = _preview_message(
        "Предпросмотр привязок",
        [(item.rating, item.custom_emoji_id, item.fallback) for item in sorted(assignments, key=lambda row: row.rating)],
        replacements,
    )
    await _show_native(app, bot, chat_id, preview)
    token = token_hex(4)
    await state.clear()
    await state.set_data({"token": token, "assignments": [asdict(item) for item in assignments], "previous": previous})
    builder = InlineKeyboardBuilder()
    _button(builder, "✅ Сохранить привязки", "confirm", token=token)
    _button(builder, "❌ Отмена", "menu")
    await bot.send_message(
        chat_id, f"Привязок к сохранению: {len(assignments)}. Замен: {len(replacements)}.",
        reply_markup=builder.as_markup(), parse_mode=None,
    )


def register_rating_emoji_handlers(router: Router) -> None:
    @router.callback_query(RatingEmojiCB.filter())
    async def on_catalog(
        callback: CallbackQuery, callback_data: RatingEmojiCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        actor_id = callback.from_user.id
        _require_admin(actor_id, app)
        target = callback_data
        if target.action in ("view", "send", "library", "pick", "reset") and target.rating not in RATING_KEYS:
            await _answer(callback, "Некорректная оценка.", show_alert=True)
            return
        current = await app.emojis.rating_emojis()
        builder = InlineKeyboardBuilder()
        try:
            action = target.action
            if action == "confirm":
                data = await state.get_data()
                if not target.token or data.get("token") != target.token:
                    raise LeagueDataError("Предпросмотр устарел. Подготовьте привязки заново.")
                await state.clear()
                await app.emojis.save_rating_emojis(
                    [RatingEmoji(**item) for item in data["assignments"]],
                    expected={int(key): value for key, value in data["previous"].items()}, actor_id=actor_id,
                )
                current = await app.emojis.rating_emojis()
                action = "menu"
            else:
                await state.clear()
            if action == "reset":
                await app.emojis.reset_rating_emoji(target.rating, actor_id=actor_id)
                current.pop(target.rating, None)
                action = "view"
            if action == "menu":
                page_count = ceil(len(RATING_KEYS) / _GRID_SIZE)
                page = max(1, min(target.page, page_count))
                for key in list(RATING_KEYS)[(page - 1) * _GRID_SIZE:page * _GRID_SIZE]:
                    _button(builder, f"{rating_label(key)} {'✓' if key in current else '·'}", "view", rating=key, page=page)
                builder.adjust(4)
                controls = InlineKeyboardBuilder()
                if page > 1:
                    _button(controls, "⬅️ Предыдущие", "menu", page=page - 1)
                if page < page_count:
                    _button(controls, "Следующие ➡️", "menu", page=page + 1)
                _button(controls, "👁 Предпросмотр всей шкалы", "scale")
                _button(controls, "Последовательный импорт", "sequential")
                _button(controls, "Импорт с подписями", "explicit")
                controls.button(text="⬅️ К оформлению", callback_data=PublicationEmojiCB(action="menu"))
                builder.attach(controls.adjust(1))
                missing = ", ".join(rating_label(key) for key in RATING_KEYS if key not in current)
                text = f"<b>Оценки игроков</b>\n\nЗаполнено: {len(current)}/{len(RATING_KEYS)}.\n"
                text += f"Отсутствуют: {missing or 'нет'}."
            elif action == "view":
                entry = current.get(target.rating)
                label = escape(entry.name) if entry else "стандартное число"
                text = f"<b>Оценка {rating_label(target.rating)}</b>\n\nТекущее оформление: {label}."
                _button(builder, "✉️ Отправить Premium-эмодзи", "send", rating=target.rating)
                _button(builder, "🎨 Выбрать из библиотеки", "library", rating=target.rating)
                if entry:
                    _button(builder, "🗑 Удалить привязку", "reset", rating=target.rating)
                _button(builder, "⬅️ К оценкам", "menu", page=target.page)
            elif action == "library":
                last = max(1, ceil(await app.emojis.count() / _LIBRARY_SIZE))
                page = max(1, min(target.page, last))
                emojis, _ = await app.emojis.list_page(page, _LIBRARY_SIZE)
                for emoji in emojis:
                    _button(builder, emoji.name, "pick", rating=target.rating, emoji_id=emoji.id)
                if page > 1:
                    _button(builder, "⬅️ Предыдущие", "library", rating=target.rating, page=page - 1)
                if page < last:
                    _button(builder, "Следующие ➡️", "library", rating=target.rating, page=page + 1)
                _button(builder, "⬅️ К оценке", "view", rating=target.rating)
                text = "<b>Выберите Premium-эмодзи из библиотеки</b>"
            elif action == "pick":
                emoji = await app.emojis.get(target.emoji_id)
                if emoji is None:
                    raise LeagueDataError("Эмодзи не найден в библиотеке.")
                known = {emoji.custom_emoji_id: emoji.fallback_char} if emoji.fallback_char else {}
                fallbacks = await resolve_emoji_fallbacks(bot, {emoji.custom_emoji_id}, known)
                await _answer(callback)
                await _prepare(state, app, bot, actor_id, [
                    RatingEmoji(target.rating, emoji.custom_emoji_id, fallbacks.get(emoji.custom_emoji_id, "")),
                ], current)
                return
            elif action == "scale":
                fallback = {item.custom_emoji_id: item.fallback_char for item in current.values() if item.fallback_char}
                fallback = await resolve_emoji_fallbacks(bot, {item.custom_emoji_id for item in current.values()}, fallback)
                rows = [(key, current[key].custom_emoji_id, fallback.get(current[key].custom_emoji_id, ""))
                        if key in current else (key, None, "") for key in RATING_KEYS]
                await _answer(callback)
                await _show_native(app, bot, actor_id, _preview_message("Шкала оценок", rows))
                return
            elif action == "sequential":
                await state.set_state(RatingEmojiStates.start)
                _button(builder, "❌ Отмена", "menu")
                text = "Введите начальную оценку, например <b>3.0</b>."
            elif action in ("explicit", "send"):
                await state.set_data({"mode": action, "start": target.rating if action == "send" else None})
                await state.set_state(RatingEmojiStates.waiting)
                _button(builder, "❌ Отмена", "menu")
                text = (
                    "Отправьте пары «оценка и Premium-эмодзи», например <b>8,7: 🟩</b>."
                    if action == "explicit" else "Отправьте один Premium-эмодзи."
                )
            else:
                raise LeagueDataError("Неизвестное действие.")
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        if action != "menu":
            builder.adjust(1)
        await _answer(callback)
        await _edit_or_send(callback, bot, text, builder.as_markup())

    @router.message(RatingEmojiStates.start)
    async def on_start(message: Message, state: FSMContext, app: AppContext) -> None:
        _require_admin(message.from_user.id, app)
        try:
            start = parse_rating_key(message.text or "")
        except ValueError as exc:
            await message.answer(str(exc), parse_mode=None)
            return
        await state.set_data({"mode": "sequential", "start": start})
        await state.set_state(RatingEmojiStates.waiting)
        builder = InlineKeyboardBuilder()
        _button(builder, "❌ Отмена", "menu")
        await message.answer(
            f"Отправьте Premium-эмодзи с {rating_label(start)} по возрастанию. "
            "Вставьте «—» в каждом пропускаемом месте.",
            reply_markup=builder.as_markup(), parse_mode=None,
        )

    @router.message(RatingEmojiStates.waiting)
    async def on_emojis(message: Message, state: FSMContext, app: AppContext, bot: Bot) -> None:
        _require_admin(message.from_user.id, app)
        data = await state.get_data()
        try:
            assignments = parse_rating_emojis(extract_from_aiogram_message(message), start=data.get("start"))
            if data.get("mode") == "send" and len(assignments) != 1:
                raise ValueError("Для отдельной оценки отправьте ровно один Premium-эмодзи.")
            if data.get("mode") == "send" and assignments[0].rating != data.get("start"):
                raise ValueError("Пропуски доступны в последовательном импорте.")
            await _prepare(state, app, bot, message.chat.id, assignments, await app.emojis.rating_emojis())
        except (ValueError, LeagueDataError) as exc:
            await message.answer(str(exc), parse_mode=None)
