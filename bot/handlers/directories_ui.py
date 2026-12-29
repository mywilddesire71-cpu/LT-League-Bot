"""Inline-разделы Phase 02: стадионы, библиотека Premium-эмодзи, настройки, диагностика."""

from __future__ import annotations

import html
import logging
from typing import Any

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import EmojiCB, MenuCB, StadiumCB
from bot.context import AppContext
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from bot.keyboards import (
    diagnostics_keyboard,
    emoji_card_keyboard,
    emoji_delete_confirm_keyboard,
    emojis_menu_keyboard,
    settings_keyboard,
    stadium_card_keyboard,
    stadium_delete_confirm_keyboard,
    stadium_form_keyboard,
    stadiums_menu_keyboard,
)
from database.catalog import country_code_for_name, flag_for_country_code, normalize_country_code
from database.league_repositories import LeagueDataError
from services.entities import CUSTOM_EMOJI, EntityValidationError
from services.extraction import extract_from_aiogram_message

logger = logging.getLogger(__name__)

STADIUMS_PER_PAGE = 5
EMOJIS_PER_PAGE = 5


class StadiumFormStates(StatesGroup):
    form = State()
    entering = State()


class EmojiFormStates(StatesGroup):
    waiting_emoji = State()
    entering = State()


STADIUM_PROMPTS: dict[str, str] = {
    "name": "🏟 Введите <b>название стадиона</b> (до 100 символов):",
    "city": "🌍 Введите <b>город</b> стадиона (или «-», чтобы очистить):",
    "country_code": "🌐 Введите <b>страну или её код</b> (например, Италия, IT или GB-ENG). «-» очищает поле.",
}


def _emoji_cancel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="❌ Отмена", callback_data=EmojiCB(action="list").pack())
    return builder.as_markup()


def _emoji_list_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🎨 К эмодзи", callback_data=EmojiCB(action="list").pack())
    return builder.as_markup()


def _stadium_cancel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="❌ Отмена", callback_data=StadiumCB(action="cancel").pack())
    return builder.as_markup()


def _apply_stadium_field(draft: dict[str, Any], field: str, raw: str) -> None:
    text = " ".join(raw.split())
    if field == "name":
        if not text:
            raise ValueError("Название стадиона не может быть пустым.")
        draft["name"] = text
    elif field == "city":
        draft["city"] = "" if text == "-" else text
    elif field == "country_code":
        code = "" if text == "-" else country_code_for_name(text) or normalize_country_code(text)
        if code and not flag_for_country_code(code):
            raise ValueError("Укажите известное название страны или код, например IT.")
        draft["country_code"] = code
    else:
        raise ValueError("Неизвестное поле стадиона.")


def register_directory_handlers(router: Router) -> None:
    # --- Главное меню: разделы ---------------------------------------------

    @router.callback_query(MenuCB.filter(F.action == "stadiums"))
    async def on_stadiums_menu(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_stadiums(callback, bot, app, 1)

    @router.callback_query(MenuCB.filter(F.action == "emojis"))
    async def on_emojis_menu(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_emojis(callback, bot, app, 1)

    @router.callback_query(MenuCB.filter(F.action == "diagnostics"))
    async def on_diagnostics(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        from bot.league_texts import format_diagnostics_menu

        await _edit_or_send(callback, bot, format_diagnostics_menu(), diagnostics_keyboard())

    @router.callback_query(MenuCB.filter(F.action == "settings"))
    async def on_settings(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        selected = app.routing.current
        await _edit_or_send(
            callback, bot,
            f"<b>⚙️ Настройки</b>\n\nРежим: <b>{selected.mode}</b> · <code>{selected.channel}</code>",
            settings_keyboard(),
        )

    # --- Стадионы -----------------------------------------------------------

    async def _show_stadiums(
        callback: CallbackQuery, bot: Bot, app: AppContext, page: int = 1
    ) -> None:
        from bot.league_texts import format_stadiums_list

        stadiums, total = await app.stadiums.list_page(page, STADIUMS_PER_PAGE)
        await _edit_or_send(
            callback,
            bot,
            format_stadiums_list(stadiums, total, page, STADIUMS_PER_PAGE),
            stadiums_menu_keyboard(stadiums, page, total, STADIUMS_PER_PAGE),
        )

    async def _show_stadium(
        callback: CallbackQuery, bot: Bot, app: AppContext, stadium_id: int
    ) -> None:
        from bot.league_texts import format_stadium_form

        stadium = await app.stadiums.get(stadium_id)
        if stadium is None:
            await _answer(callback, "Стадион не найден.", show_alert=True)
            return
        text = format_stadium_form(
            {"name": stadium.name, "city": stadium.city, "country_code": stadium.country_code},
            mode="stadium_view",
        ) + f"\n\nКлубов на стадионе: <b>{stadium.clubs_count}</b>"
        await _edit_or_send(callback, bot, text, stadium_card_keyboard(stadium))

    async def _render_stadium_form(
        callback: CallbackQuery,
        bot: Bot,
        state: FSMContext,
        *,
        errors: list[str] | None = None,
    ) -> None:
        from bot.league_texts import format_stadium_form

        data = await state.get_data()
        draft = data.get("draft", {})
        mode = data.get("mode", "create")
        await state.set_state(StadiumFormStates.form)
        await _edit_or_send(
            callback,
            bot,
            format_stadium_form(draft, mode=mode, errors=errors),
            stadium_form_keyboard(mode=mode),
        )

    @router.callback_query(StadiumCB.filter(F.action == "list"))
    async def on_stadiums_list(
        callback: CallbackQuery,
        callback_data: StadiumCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_stadiums(callback, bot, app, callback_data.page)

    @router.callback_query(StadiumCB.filter(F.action == "view"))
    async def on_stadium_view(
        callback: CallbackQuery,
        callback_data: StadiumCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_stadium(callback, bot, app, callback_data.stadium_id)

    @router.callback_query(StadiumCB.filter(F.action == "new"))
    async def on_stadium_new(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        await state.set_data(
            {"mode": "create", "stadium_id": None, "draft": {"name": "", "city": ""}}
        )
        await _render_stadium_form(callback, bot, state)

    @router.callback_query(StadiumCB.filter(F.action == "edit"))
    async def on_stadium_edit(
        callback: CallbackQuery,
        callback_data: StadiumCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        stadium = await app.stadiums.get(callback_data.stadium_id)
        if stadium is None:
            await _answer(callback, "Стадион не найден.", show_alert=True)
            return
        await _answer(callback)
        await state.set_data(
            {
                "mode": "edit",
                "stadium_id": stadium.id,
                "draft": {"name": stadium.name, "city": stadium.city, "country_code": stadium.country_code},
            }
        )
        await _render_stadium_form(callback, bot, state)

    @router.callback_query(StadiumCB.filter(F.action == "field"))
    async def on_stadium_field(
        callback: CallbackQuery,
        callback_data: StadiumCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        if not isinstance(data.get("draft"), dict) or callback_data.value not in STADIUM_PROMPTS:
            await _answer(callback, "Сессия формы устарела. Откройте стадионы заново.", show_alert=True)
            return
        data["field"] = callback_data.value
        await state.set_data(data)
        await state.set_state(StadiumFormStates.entering)
        await _answer(callback)
        await _edit_or_send(
            callback, bot, STADIUM_PROMPTS[callback_data.value], _stadium_cancel_keyboard()
        )

    @router.message(StadiumFormStates.entering)
    async def on_stadium_field_text(
        message: Message, state: FSMContext, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(message.from_user.id, app)
        data = await state.get_data()
        draft = data.get("draft")
        field = data.get("field")
        if not isinstance(draft, dict) or not isinstance(field, str):
            await state.clear()
            await message.answer("Сессия формы устарела. Откройте раздел «🏟 Стадионы» заново.")
            return
        try:
            _apply_stadium_field(draft, field, message.text or "")
        except ValueError as exc:
            await message.answer(
                f"⚠️ {html.escape(str(exc))}\n\nПопробуйте ещё раз.",
                reply_markup=_stadium_cancel_keyboard(),
                parse_mode="HTML",
            )
            return
        data["draft"] = draft
        await state.set_data(data)
        from bot.league_texts import format_stadium_form

        await state.set_state(StadiumFormStates.form)
        await bot.send_message(
            chat_id=message.chat.id,
            text=format_stadium_form(draft, mode=data.get("mode", "create")),
            reply_markup=stadium_form_keyboard(mode=data.get("mode", "create")),
            parse_mode="HTML",
        )

    @router.callback_query(StadiumCB.filter(F.action == "cancel"))
    async def on_stadium_cancel(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        stadium_id = data.get("stadium_id")
        await state.clear()
        await _answer(callback, "Действие отменено")
        if isinstance(stadium_id, int) and stadium_id > 0 and data.get("mode") == "edit":
            await _show_stadium(callback, bot, app, stadium_id)
        else:
            await _show_stadiums(callback, bot, app, 1)

    @router.callback_query(StadiumCB.filter(F.action == "confirm"))
    async def on_stadium_confirm(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        draft = data.get("draft")
        mode = data.get("mode", "create")
        stadium_id = data.get("stadium_id")
        if not isinstance(draft, dict):
            await _answer(callback, "Сессия формы устарела.", show_alert=True)
            return
        try:
            if mode == "create":
                stadium = await app.stadiums.create(
                    name=str(draft.get("name") or ""),
                    city=str(draft.get("city") or ""),
                    country_code=str(draft.get("country_code") or ""),
                    actor_id=callback.from_user.id,
                )
            else:
                if not isinstance(stadium_id, int):
                    raise LeagueDataError("Стадион не выбран.")
                stadium = await app.stadiums.update(
                    stadium_id,
                    name=str(draft.get("name") or ""),
                    city=str(draft.get("city") or ""),
                    country_code=str(draft.get("country_code") or ""),
                    actor_id=callback.from_user.id,
                )
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            await _render_stadium_form(callback, bot, state, errors=[str(exc)])
            return
        await state.clear()
        await _answer(callback, "Стадион создан" if mode == "create" else "Стадион сохранён")
        await _show_stadium(callback, bot, app, stadium.id)

    @router.callback_query(StadiumCB.filter(F.action == "delete"))
    async def on_stadium_delete(
        callback: CallbackQuery,
        callback_data: StadiumCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        stadium = await app.stadiums.get(callback_data.stadium_id)
        if stadium is None:
            await _answer(callback, "Стадион не найден.", show_alert=True)
            return
        await _answer(callback)
        text = (
            "⚠️ <b>Удалить стадион?</b>\n\n"
            f"Стадион: <b>{html.escape(stadium.name)}</b>\n"
            f"Клубов на стадионе: <b>{stadium.clubs_count}</b>.\n\n"
            "Удалить можно только стадион, не назначенный клубам."
        )
        await _edit_or_send(
            callback, bot, text, stadium_delete_confirm_keyboard(stadium.id)
        )

    @router.callback_query(StadiumCB.filter(F.action == "delete_confirm"))
    async def on_stadium_delete_confirm(
        callback: CallbackQuery,
        callback_data: StadiumCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        try:
            await app.stadiums.delete(
                callback_data.stadium_id, actor_id=callback.from_user.id
            )
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(callback, "Стадион удалён")
        await _show_stadiums(callback, bot, app, 1)

    # --- Библиотека Premium-эмодзи -----------------------------------------

    async def _show_emojis(
        callback: CallbackQuery, bot: Bot, app: AppContext, page: int = 1
    ) -> None:
        from bot.league_texts import format_emoji_list

        emojis, total = await app.emojis.list_page(page, EMOJIS_PER_PAGE)
        await _edit_or_send(
            callback,
            bot,
            format_emoji_list(emojis, total, page, EMOJIS_PER_PAGE),
            emojis_menu_keyboard(emojis, page, total, EMOJIS_PER_PAGE),
        )

    async def _show_emoji(
        callback: CallbackQuery, bot: Bot, app: AppContext, emoji_id: int
    ) -> None:
        from bot.league_texts import format_emoji_card

        emoji = await app.emojis.get(emoji_id)
        if emoji is None:
            await _answer(callback, "Эмодзи не найден в библиотеке.", show_alert=True)
            return
        await _edit_or_send(callback, bot, format_emoji_card(emoji), emoji_card_keyboard(emoji))

    async def _prompt_emoji_field(
        bot: Bot,
        chat_id: int,
        state: FSMContext,
        *,
        edit_message: bool = False,
        callback: CallbackQuery | None = None,
    ) -> None:
        data = await state.get_data()
        field = data.get("field")
        if field == "role":
            prompt = (
                "🎭 Введите <b>роль Premium-эмодзи</b> (например: «эмблема клуба», "
                "«мяч тура», «награда»). Отправьте «-», чтобы оставить роль пустой:"
            )
        else:
            prompt = "🏷 Введите <b>название</b> для Premium-эмодзи (до 60 символов):"
        markup = _emoji_cancel_keyboard()
        if edit_message and callback is not None:
            await _edit_or_send(callback, bot, prompt, markup)
        else:
            await bot.send_message(
                chat_id=chat_id, text=prompt, reply_markup=markup, parse_mode="HTML"
            )

    @router.callback_query(EmojiCB.filter(F.action == "list"))
    async def on_emojis_list(
        callback: CallbackQuery,
        callback_data: EmojiCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_emojis(callback, bot, app, callback_data.page)

    @router.callback_query(EmojiCB.filter(F.action == "view"))
    async def on_emoji_view(
        callback: CallbackQuery,
        callback_data: EmojiCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_emoji(callback, bot, app, callback_data.emoji_id)

    @router.callback_query(EmojiCB.filter(F.action == "new"))
    async def on_emoji_new(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        await state.set_data({"mode": "create", "emoji_id": None, "draft": {}})
        await state.set_state(EmojiFormStates.waiting_emoji)
        await _edit_or_send(
            callback,
            bot,
            "💎 <b>Добавление Premium-эмодзи</b>\n\n"
            "Шаг 1. Отправьте сюда сообщение, в котором есть Premium-эмодзи "
            "(сущность <code>custom_emoji</code>). Я извлеку его <code>custom_emoji_id</code> "
            "и сохраню в библиотеку. После этого вы зададите название и роль.",
            _emoji_cancel_keyboard(),
        )

    @router.message(EmojiFormStates.waiting_emoji)
    async def on_emoji_message(
        message: Message, state: FSMContext, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(message.from_user.id, app)
        data = await state.get_data()
        if data.get("mode") != "create" or not isinstance(data.get("draft"), dict):
            await state.clear()
            await message.answer("Сессия устарела. Откройте раздел «🎨 Эмодзи» заново.")
            return
        try:
            formatted = extract_from_aiogram_message(message)
        except EntityValidationError as exc:
            await message.answer(
                f"⚠️ {html.escape(str(exc))}\n\n"
                "Отправьте сообщение с Premium-эмодзи ещё раз или нажмите «❌ Отмена».",
                reply_markup=_emoji_cancel_keyboard(),
                parse_mode="HTML",
            )
            return
        ids = formatted.custom_emoji_ids
        if not ids:
            await message.answer(
                "⚠️ В сообщении не найдено Premium-эмодзи (сущностей <code>custom_emoji</code>). "
                "Отправьте другое сообщение с Premium-эмодзи или нажмите «❌ Отмена».",
                reply_markup=_emoji_cancel_keyboard(),
                parse_mode="HTML",
            )
            return
        custom_entity = next(
            entity for entity in formatted.entities if entity.type == CUSTOM_EMOJI
        )
        fallback = formatted.entity_text(custom_entity)
        draft = data.get("draft") or {}
        draft["custom_emoji_id"] = ids[0]
        draft["fallback_char"] = fallback
        draft["name"] = ""
        draft["role"] = ""
        data["draft"] = draft
        data["field"] = "name"
        await state.set_data(data)
        await state.set_state(EmojiFormStates.entering)
        await message.answer(
            "✅ Premium-эмодзи извлечён: "
            f"<code>{html.escape(ids[0])}</code> (символ: {html.escape(fallback)}).\n\n"
            "Шаг 2. Введите <b>название</b> для эмодзи (до 60 символов):",
            reply_markup=_emoji_cancel_keyboard(),
            parse_mode="HTML",
        )

    @router.callback_query(EmojiCB.filter(F.action == "edit"))
    async def on_emoji_edit(
        callback: CallbackQuery,
        callback_data: EmojiCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        emoji = await app.emojis.get(callback_data.emoji_id)
        if emoji is None:
            await _answer(callback, "Эмодзи не найден.", show_alert=True)
            return
        await _answer(callback)
        await state.set_data(
            {
                "mode": "edit",
                "emoji_id": emoji.id,
                "field": "name",
                "draft": {
                    "custom_emoji_id": emoji.custom_emoji_id,
                    "fallback_char": emoji.fallback_char,
                    "name": emoji.name,
                    "role": emoji.role,
                },
            }
        )
        await state.set_state(EmojiFormStates.entering)
        await _prompt_emoji_field(bot, callback.from_user.id, state, edit_message=True, callback=callback)

    @router.message(EmojiFormStates.entering)
    async def on_emoji_field_text(
        message: Message, state: FSMContext, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(message.from_user.id, app)
        data = await state.get_data()
        draft = data.get("draft")
        field = data.get("field")
        mode = data.get("mode")
        if not isinstance(draft, dict) or field not in ("name", "role"):
            await state.clear()
            await message.answer("Сессия устарела. Откройте раздел «🎨 Эмодзи» заново.")
            return
        raw = (message.text or "").strip()
        if field == "name":
            name = " ".join(raw.split())
            if not name:
                await message.answer(
                    "⚠️ Название не может быть пустым. Введите название эмодзи:",
                    reply_markup=_emoji_cancel_keyboard(),
                )
                return
            if len(name) > 60:
                await message.answer(
                    "⚠️ Название слишком длинное (максимум 60 символов). Введите короче:",
                    reply_markup=_emoji_cancel_keyboard(),
                )
                return
            draft["name"] = name
            data["draft"] = draft
            data["field"] = "role"
            await state.set_data(data)
            await _prompt_emoji_field(bot, message.chat.id, state)
            return

        role = "" if raw == "-" else " ".join(raw.split())
        if len(role) > 60:
            await message.answer(
                "⚠️ Роль слишком длинная (максимум 60 символов). Введите короче или «-»:",
                reply_markup=_emoji_cancel_keyboard(),
            )
            return
        draft["role"] = role
        data["draft"] = draft
        await state.set_data(data)
        try:
            if mode == "create":
                emoji = await app.emojis.create(
                    custom_emoji_id=str(draft["custom_emoji_id"]),
                    name=str(draft["name"]),
                    role=role,
                    fallback_char=str(draft.get("fallback_char") or ""),
                    actor_id=message.from_user.id,
                )
            else:
                emoji_id = data.get("emoji_id")
                if not isinstance(emoji_id, int):
                    raise LeagueDataError("Эмодзи не выбран.")
                emoji = await app.emojis.update(
                    emoji_id,
                    name=str(draft["name"]),
                    role=role,
                    actor_id=message.from_user.id,
                )
        except LeagueDataError as exc:
            if "с названием" in str(exc):
                draft["name"] = ""
                data["draft"] = draft
                data["field"] = "name"
                await state.set_data(data)
                await message.answer(
                    f"⚠️ {html.escape(str(exc))}\n\nВведите другое название:",
                    reply_markup=_emoji_cancel_keyboard(),
                    parse_mode="HTML",
                )
            elif mode == "create":
                await state.clear()
                await message.answer(
                    f"⚠️ {html.escape(str(exc))}\n\n"
                    "Этот Premium-эмодзи уже есть в библиотеке. Открыть список:",
                    reply_markup=_emoji_list_keyboard(),
                    parse_mode="HTML",
                )
            else:
                await message.answer(
                    f"⚠️ {html.escape(str(exc))}\n\nВведите роль ещё раз или «-»:",
                    reply_markup=_emoji_cancel_keyboard(),
                    parse_mode="HTML",
                )
            return
        await state.clear()
        from bot.league_texts import format_emoji_card

        await bot.send_message(
            chat_id=message.chat.id,
            text=(
                "✅ <b>Premium-эмодзи сохранён в библиотеке</b>\n\n"
                + format_emoji_card(emoji)
            ),
            reply_markup=emoji_card_keyboard(emoji),
            parse_mode="HTML",
        )

    @router.callback_query(EmojiCB.filter(F.action == "delete"))
    async def on_emoji_delete(
        callback: CallbackQuery,
        callback_data: EmojiCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        emoji = await app.emojis.get(callback_data.emoji_id)
        if emoji is None:
            await _answer(callback, "Эмодзи не найден.", show_alert=True)
            return
        await _answer(callback)
        text = (
            "⚠️ <b>Удалить Premium-эмодзи из библиотеки?</b>\n\n"
            f"Эмодзи: <b>{html.escape(emoji.name)}</b> · "
            f"ID <code>{html.escape(emoji.custom_emoji_id)}</code>\n"
            f"Используется клубами: <b>{emoji.clubs_count}</b>.\n\n"
            "У клубов сохранённый <code>custom_emoji_id</code> эмблемы не удаляется; "
            "эмодзи просто перестанет быть доступен для нового выбора в библиотеке."
        )
        await _edit_or_send(callback, bot, text, emoji_delete_confirm_keyboard(emoji.id))

    @router.callback_query(EmojiCB.filter(F.action == "delete_confirm"))
    async def on_emoji_delete_confirm(
        callback: CallbackQuery,
        callback_data: EmojiCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        try:
            used = await app.emojis.delete(
                callback_data.emoji_id, actor_id=callback.from_user.id
            )
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(
            callback,
            "Эмодзи удалён из библиотеки."
            + (f" В клубах он ещё указан: {used} (ID сохранены)." if used else ""),
        )
        await _show_emojis(callback, bot, app, 1)
