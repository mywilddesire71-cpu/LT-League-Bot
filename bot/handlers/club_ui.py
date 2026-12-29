"""Inline-интерфейс клубов Phase 02: CRUD, переименование, замена, снятие, история."""

from __future__ import annotations

import html
import logging
from typing import Any

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from bot.callbacks import ClubCB, ClubWizardCB, MenuCB, ReplaceCB
from bot.context import AppContext
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from bot.keyboards import (
    club_card_keyboard,
    club_emoji_clear_keyboard,
    club_emoji_picker_keyboard,
    club_emoji_wait_keyboard,
    club_form_cancel_keyboard,
    club_form_keyboard,
    club_search_cancel_keyboard,
    club_stadium_picker_keyboard,
    clubs_list_keyboard,
    history_keyboard,
    replace_club_picker_keyboard,
    replace_rules_keyboard,
    replace_slot_keyboard,
)
from bot.schedule_texts import format_withdraw_confirmation, format_withdraw_done
from database.catalog import country_code_for_name, normalize_country_code
from database.league_repositories import (
    LeagueDataError,
    normalize_name,
    split_aliases_text,
)
from services.entities import CUSTOM_EMOJI, EntityValidationError
from services.extraction import extract_from_aiogram_message

logger = logging.getLogger(__name__)

CLUBS_PER_PAGE = 5
PICKER_PER_PAGE = 6
HISTORY_PER_PAGE = 6


class ClubFormStates(StatesGroup):
    form = State()
    entering = State()


class ClubListStates(StatesGroup):
    searching = State()


class ClubEmojiStates(StatesGroup):
    waiting_emoji = State()


class ReplaceStates(StatesGroup):
    rules = State()


FIELD_PROMPTS: dict[str, str] = {
    "full_name": "📛 Введите <b>полное название клуба</b> (до 100 символов):",
    "short_name": "🏷 Введите <b>краткое название клуба</b> (до 40 символов):",
    "aliases": (
        "🔎 Введите <b>альтернативные обозначения для OCR</b> через запятую "
        "(до 12 штук). Отправьте «-», чтобы очистить список:"
    ),
    "country": "🌍 Введите <b>страну</b> клуба (или «-», чтобы очистить):",
    "country_code": (
        "🔠 Введите <b>код страны</b> (например, DE, ES, IT, FR, GB-ENG) "
        "или «-», чтобы очистить:"
    ),
    "emoji": "😀 Отправьте один <b>обычный эмодзи</b> (или «-», чтобы очистить):",
    "manager": (
        "👤 Введите <b>Telegram ID менеджера</b> числом (или «-», чтобы очистить):"
    ),
}


def _club_draft_from_record(club: Any) -> dict[str, Any]:
    return {
        "full_name": club.full_name,
        "short_name": club.short_name,
        "aliases": list(club.aliases),
        "country": club.country,
        "country_code": club.country_code,
        "emoji": club.emoji,
        "premium_emoji_id": club.premium_emoji_id,
        "premium_emoji_name": club.emoji_name or "",
        "emoji_library_id": club.emoji_library_id,
        "stadium_id": club.stadium_id,
        "stadium_name": club.stadium_name or "",
        "manager_telegram_id": club.manager_telegram_id,
    }


def _empty_club_draft() -> dict[str, Any]:
    return {
        "full_name": "",
        "short_name": "",
        "aliases": [],
        "country": "",
        "country_code": "",
        "emoji": "",
        "premium_emoji_id": None,
        "premium_emoji_name": "",
        "emoji_library_id": None,
        "stadium_id": None,
        "stadium_name": "",
        "manager_telegram_id": None,
    }


def apply_club_field(draft: dict[str, Any], field: str, raw: str) -> None:
    text = " ".join(raw.split())
    if field == "full_name":
        draft["full_name"] = text
    elif field == "short_name":
        draft["short_name"] = text
    elif field == "aliases":
        if text == "-":
            draft["aliases"] = []
        else:
            draft["aliases"] = [item for item in split_aliases_text(raw) if item][:20]
    elif field == "country":
        new_country = "" if text == "-" else text
        old_country = str(draft.get("country") or "")
        old_code = str(draft.get("country_code") or "")
        auto_code = country_code_for_name(old_country) if old_country else ""
        if not old_code or old_code == auto_code:
            draft["country_code"] = country_code_for_name(new_country) if new_country else ""
        draft["country"] = new_country
    elif field == "country_code":
        if text in ("-", ""):
            draft["country_code"] = ""
        else:
            code = normalize_country_code(text)
            if (
                not code
                or len(code) > 10
                or not all(ch.isascii() and (ch.isalnum() or ch == "-") for ch in code)
            ):
                raise ValueError(
                    "Код страны: укажите латинский код из букв/цифр и дефиса, "
                    "например DE или GB-ENG."
                )
            draft["country_code"] = code
    elif field == "emoji":
        if text == "-":
            draft["emoji"] = ""
        else:
            if len(text) > 16:
                raise ValueError("Эмодзи слишком длинный — отправьте один символ.")
            draft["emoji"] = text
    elif field == "manager":
        if text == "-" or not text:
            draft["manager_telegram_id"] = None
        else:
            try:
                value = int(text)
            except ValueError as exc:
                raise ValueError("Telegram ID менеджера должен быть целым числом.") from exc
            if value <= 0:
                raise ValueError("Telegram ID менеджера должен быть положительным числом.")
            draft["manager_telegram_id"] = value
    else:
        raise ValueError("Неизвестное поле.")


DEFAULT_CLUB_FILTERS: dict[str, Any] = {
    "query": "",
    "country": "",
    "without_emoji": False,
}


def _normalize_filters(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return dict(DEFAULT_CLUB_FILTERS)
    return {
        "query": str(raw.get("query") or ""),
        "country": str(raw.get("country") or ""),
        "without_emoji": bool(raw.get("without_emoji")),
    }


async def _read_filters(state: FSMContext) -> dict[str, Any]:
    data = await state.get_data()
    return _normalize_filters(data.get("club_filters"))


async def _write_filters(state: FSMContext, filters: dict[str, Any]) -> None:
    data = await state.get_data()
    data["club_filters"] = _normalize_filters(filters)
    await state.set_data(data)


async def _clear_keep_filters(state: FSMContext) -> dict[str, Any]:
    """Очищает FSM, сохраняя активные фильтры списка клубов."""
    filters = await _read_filters(state)
    await state.clear()
    if filters != DEFAULT_CLUB_FILTERS:
        await _write_filters(state, filters)
    return filters


async def _clubs_view(
    app: AppContext, page: int, filters: dict[str, Any]
) -> tuple[str, Any]:
    from bot.league_texts import format_clubs_list

    query = str(filters.get("query") or "")
    country = str(filters.get("country") or "")
    without_emoji = bool(filters.get("without_emoji"))
    clubs, total = await app.clubs.search_page(
        query=query,
        country=country,
        without_emoji=without_emoji,
        page=page,
        per_page=CLUBS_PER_PAGE,
    )
    pages = max(1, (total + CLUBS_PER_PAGE - 1) // CLUBS_PER_PAGE)
    page = max(1, min(page, pages))
    countries = await app.clubs.countries()
    without_count = await app.clubs.without_premium_emoji_count()
    country_label = ""
    if country:
        country_label = next(
            (label for key, label, _count in countries if key == country),
            "Без страны" if country == "__none__" else country,
        )
    filters_active = bool(query or country or without_emoji)
    text = format_clubs_list(
        clubs,
        total,
        page,
        CLUBS_PER_PAGE,
        query=query,
        country_label=country_label,
        without_emoji=without_emoji,
        without_count=without_count,
        filters_active=filters_active,
    )
    markup = clubs_list_keyboard(
        clubs,
        page,
        total,
        CLUBS_PER_PAGE,
        countries=countries,
        query=query,
        country=country,
        without_emoji=without_emoji,
        without_count=without_count,
        filters_active=filters_active,
    )
    return text, markup


async def _show_clubs(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    page: int = 1,
    *,
    filters: dict[str, Any] | None = None,
) -> None:
    text, markup = await _clubs_view(app, page, _normalize_filters(filters))
    await _edit_or_send(callback, bot, text, markup)


async def _show_club(
    callback: CallbackQuery, bot: Bot, app: AppContext, club_id: int
) -> None:
    from bot.league_texts import format_club_card

    club = await app.clubs.get(club_id)
    if club is None:
        await _answer(callback, "Клуб не найден в базе данных.", show_alert=True)
        return
    await _edit_or_send(callback, bot, format_club_card(club), club_card_keyboard(club))


async def _render_form(
    callback: CallbackQuery,
    bot: Bot,
    state: FSMContext,
    *,
    errors: list[str] | None = None,
) -> None:
    from bot.league_texts import format_club_form

    data = await state.get_data()
    mode = data.get("mode", "create")
    draft = data.get("draft", {})
    club_id = data.get("club_id")
    await state.set_state(ClubFormStates.form)
    await _edit_or_send(
        callback,
        bot,
        format_club_form(draft, mode=mode, errors=errors),
        club_form_keyboard(mode=mode, value=int(club_id or 0)),
    )


def _participant_in_open_season_applies(participant: Any, season_status: str) -> bool:
    return participant.status == "active" and season_status in ("draft", "active")


def register_club_handlers(router: Router) -> None:
    # --- Список, карточка, создание ----------------------------------------

    @router.callback_query(MenuCB.filter(F.action == "clubs"))
    async def on_clubs_menu(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_clubs(callback, bot, app, 1)

    @router.callback_query(ClubCB.filter(F.action == "list"))
    async def on_clubs_list(
        callback: CallbackQuery,
        callback_data: ClubCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        filters = await _read_filters(state)
        await state.set_state(None)
        await _answer(callback)
        await _show_clubs(callback, bot, app, callback_data.page, filters=filters)

    @router.callback_query(ClubCB.filter(F.action == "search"))
    async def on_clubs_search(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        await state.set_state(ClubListStates.searching)
        await _edit_or_send(
            callback,
            bot,
            "🔎 <b>Поиск клуба</b>\n\n"
            "Введите часть полного или краткого названия, а также OCR-обозначения. "
            "Отправьте «-», чтобы очистить поиск.",
            club_search_cancel_keyboard(),
        )

    @router.message(ClubListStates.searching)
    async def on_clubs_search_text(
        message: Message, state: FSMContext, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(message.from_user.id, app)
        filters = await _read_filters(state)
        raw = " ".join((message.text or "").split())
        filters["query"] = "" if raw == "-" else raw[:80]
        await _write_filters(state, filters)
        await state.set_state(None)
        text, markup = await _clubs_view(app, 1, filters)
        await bot.send_message(
            chat_id=message.chat.id,
            text=text,
            reply_markup=markup,
            parse_mode="HTML",
        )

    @router.callback_query(ClubCB.filter(F.action == "country"))
    async def on_clubs_country_filter(
        callback: CallbackQuery,
        callback_data: ClubCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        filters = await _read_filters(state)
        filters["country"] = "" if callback_data.value == "all" else callback_data.value
        await _write_filters(state, filters)
        await state.set_state(None)
        await _answer(callback)
        await _show_clubs(callback, bot, app, 1, filters=filters)

    @router.callback_query(ClubCB.filter(F.action == "no_emoji"))
    async def on_clubs_without_emoji_filter(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        filters = await _read_filters(state)
        filters["without_emoji"] = not bool(filters.get("without_emoji"))
        await _write_filters(state, filters)
        await state.set_state(None)
        await _answer(callback)
        await _show_clubs(callback, bot, app, 1, filters=filters)

    @router.callback_query(ClubCB.filter(F.action == "reset"))
    async def on_clubs_reset_filters(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        filters = dict(DEFAULT_CLUB_FILTERS)
        await _write_filters(state, filters)
        await state.set_state(None)
        await _answer(callback, "Фильтры сброшены")
        await _show_clubs(callback, bot, app, 1, filters=filters)

    @router.callback_query(ClubCB.filter(F.action == "view"))
    async def on_club_view(
        callback: CallbackQuery,
        callback_data: ClubCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _clear_keep_filters(state)
        await _answer(callback)
        await _show_club(callback, bot, app, callback_data.club_id)

    @router.callback_query(ClubCB.filter(F.action == "new"))
    async def on_club_new(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        filters = await _read_filters(state)
        await _answer(callback)
        await state.set_data(
            {
                "mode": "create",
                "draft": _empty_club_draft(),
                "club_id": None,
                "club_filters": filters,
            }
        )
        await _render_form(callback, bot, state)

    @router.callback_query(ClubCB.filter(F.action == "edit"))
    async def on_club_edit(
        callback: CallbackQuery,
        callback_data: ClubCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        club = await app.clubs.get(callback_data.club_id)
        if club is None:
            await _answer(callback, "Клуб не найден.", show_alert=True)
            return
        filters = await _read_filters(state)
        await _answer(callback)
        await state.set_data(
            {
                "mode": "edit",
                "draft": _club_draft_from_record(club),
                "club_id": club.id,
                "club_filters": filters,
            }
        )
        await _render_form(callback, bot, state)

    @router.callback_query(ClubCB.filter(F.action == "rename"))
    async def on_club_rename(
        callback: CallbackQuery,
        callback_data: ClubCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        club = await app.clubs.get(callback_data.club_id)
        if club is None:
            await _answer(callback, "Клуб не найден.", show_alert=True)
            return
        filters = await _read_filters(state)
        await _answer(callback)
        draft = _empty_club_draft()
        draft.update(
            full_name=club.full_name,
            short_name=club.short_name,
            aliases=list(club.aliases),
        )
        await state.set_data(
            {
                "mode": "rename",
                "draft": draft,
                "club_id": club.id,
                "club_filters": filters,
            }
        )
        await _render_form(callback, bot, state)

    # --- Premium-эмблема из карточки клуба ----------------------------------

    @router.callback_query(ClubCB.filter(F.action == "assign_emoji"))
    async def on_club_emoji_assign(
        callback: CallbackQuery,
        callback_data: ClubCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        club = await app.clubs.get(callback_data.club_id)
        if club is None:
            await _answer(callback, "Клуб не найден.", show_alert=True)
            return
        filters = await _read_filters(state)
        await _answer(callback)
        await state.set_state(ClubEmojiStates.waiting_emoji)
        await state.set_data({"club_id": club.id, "club_filters": filters})
        await _edit_or_send(
            callback,
            bot,
            "🎨 <b>Назначение Premium-эмблемы из карточки клуба</b>\n\n"
            f"Клуб: <b>{html.escape(club.full_name)}</b>\n\n"
            "Отправьте сюда сообщение, содержащее Premium-эмодзи "
            "(сущность <code>custom_emoji</code>). Я возьму его "
            "<code>custom_emoji_id</code> и назначу клубу. Если такой эмодзи уже есть "
            "в библиотеке «🎨 Эмодзи», связь с библиотекой установится автоматически. "
            "Эмблема сохраняется между сезонами.",
            club_emoji_wait_keyboard(club.id),
        )

    @router.message(ClubEmojiStates.waiting_emoji)
    async def on_club_emoji_message(
        message: Message, state: FSMContext, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(message.from_user.id, app)
        data = await state.get_data()
        club_id = data.get("club_id")
        if not isinstance(club_id, int):
            await state.clear()
            await message.answer("Сессия устарела. Откройте карточку клуба заново.")
            return
        try:
            formatted = extract_from_aiogram_message(message)
        except EntityValidationError as exc:
            await message.answer(
                f"⚠️ {html.escape(str(exc))}\n\n"
                "Отправьте сообщение с Premium-эмодзи ещё раз или нажмите «❌ Отмена».",
                reply_markup=club_emoji_wait_keyboard(club_id),
                parse_mode="HTML",
            )
            return
        ids = formatted.custom_emoji_ids
        if not ids:
            await message.answer(
                "⚠️ В сообщении не найдено Premium-эмодзи (сущностей "
                "<code>custom_emoji</code>). Отправьте другое сообщение или нажмите "
                "«❌ Отмена».",
                reply_markup=club_emoji_wait_keyboard(club_id),
                parse_mode="HTML",
            )
            return
        # Берём первый custom_emoji; текст-подпись сохраняем только в ответе.
        custom_entity = next(
            entity for entity in formatted.entities if entity.type == CUSTOM_EMOJI
        )
        fallback = formatted.entity_text(custom_entity)
        try:
            club = await app.clubs.assign_premium_emoji(
                club_id, ids[0], actor_id=message.from_user.id
            )
        except LeagueDataError as exc:
            await message.answer(
                f"⚠️ {html.escape(str(exc))}\n\n"
                "Отправьте другое Premium-эмодзи или нажмите «❌ Отмена».",
                reply_markup=club_emoji_wait_keyboard(club_id),
                parse_mode="HTML",
            )
            return
        await _clear_keep_filters(state)
        linked = (
            "есть в библиотеке — связь установлена"
            if club.emoji_library_id is not None
            else "в библиотеке не найден — сохранён только ID эмблемы"
        )
        from bot.league_texts import format_club_card

        await message.answer(
            "✅ <b>Premium-эмблема назначена</b>\n"
            f"Клуб: <b>{html.escape(club.full_name)}</b>\n"
            f"ID: <code>{html.escape(ids[0])}</code> (символ: {html.escape(fallback)})\n"
            f"Библиотека: {linked}.",
            parse_mode="HTML",
        )
        await message.answer(
            format_club_card(club),
            reply_markup=club_card_keyboard(club),
            parse_mode="HTML",
        )

    @router.callback_query(ClubCB.filter(F.action == "clear_emoji"))
    async def on_club_emoji_clear_ask(
        callback: CallbackQuery,
        callback_data: ClubCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        club = await app.clubs.get(callback_data.club_id)
        if club is None:
            await _answer(callback, "Клуб не найден.", show_alert=True)
            return
        if not club.premium_emoji_id:
            await _answer(callback, "У клуба нет Premium-эмблемы.", show_alert=True)
            return
        await _answer(callback)
        await _edit_or_send(
            callback,
            bot,
            "🧹 <b>Снять Premium-эмблему?</b>\n\n"
            f"Клуб: <b>{html.escape(club.full_name)}</b>\n"
            f"Эмблема: <code>{html.escape(club.premium_emoji_id)}</code>\n\n"
            "После снятия до назначения новой эмблемы будет использоваться "
            "резервный флаг страны. Сама запись в библиотеке эмодзи не удаляется.",
            club_emoji_clear_keyboard(club.id),
        )

    @router.callback_query(ClubCB.filter(F.action == "clear_emoji_confirm"))
    async def on_club_emoji_clear_confirm(
        callback: CallbackQuery,
        callback_data: ClubCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        try:
            await app.clubs.clear_premium_emoji(
                callback_data.club_id, actor_id=callback.from_user.id
            )
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _clear_keep_filters(state)
        await _answer(callback, "Premium-эмблема снята")
        await _show_club(callback, bot, app, callback_data.club_id)

    # --- Поля формы клуба ---------------------------------------------------

    @router.callback_query(ClubWizardCB.filter(F.action == "edit"))
    async def on_club_field_edit(
        callback: CallbackQuery,
        callback_data: ClubWizardCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        if not isinstance(data.get("draft"), dict):
            await _answer(callback, "Сессия формы устарела. Откройте клуб заново.", show_alert=True)
            return
        field = callback_data.field
        if field not in FIELD_PROMPTS:
            await _answer(callback, "Поле недоступно.", show_alert=True)
            return
        if data.get("mode") == "rename" and field not in ("full_name", "short_name", "aliases"):
            await _answer(callback, "В режиме переименования доступны только названия.", show_alert=True)
            return
        data["field"] = field
        await state.set_data(data)
        await state.set_state(ClubFormStates.entering)
        await _answer(callback)
        await _edit_or_send(
            callback, bot, FIELD_PROMPTS[field], club_form_cancel_keyboard()
        )

    @router.message(ClubFormStates.entering)
    async def on_club_field_text(
        message: Message, state: FSMContext, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(message.from_user.id, app)
        data = await state.get_data()
        draft = data.get("draft")
        field = data.get("field")
        if not isinstance(draft, dict) or not isinstance(field, str):
            await state.clear()
            await message.answer("Сессия формы устарела. Откройте клуб заново.")
            return
        try:
            apply_club_field(draft, field, message.text or "")
        except ValueError as exc:
            await message.answer(
                f"⚠️ {html.escape(str(exc))}\n\nПопробуйте ещё раз или вернитесь к форме.",
                reply_markup=club_form_cancel_keyboard(),
                parse_mode="HTML",
            )
            return
        data["draft"] = draft
        await state.set_data(data)
        from bot.league_texts import format_club_form

        mode = data.get("mode", "create")
        club_id = int(data.get("club_id") or 0)
        await state.set_state(ClubFormStates.form)
        await bot.send_message(
            chat_id=message.chat.id,
            text=format_club_form(draft, mode=mode),
            reply_markup=club_form_keyboard(mode=mode, value=club_id),
            parse_mode="HTML",
        )

    @router.callback_query(ClubWizardCB.filter(F.action == "emoji_picker"))
    async def on_club_emoji_picker(
        callback: CallbackQuery,
        callback_data: ClubWizardCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        emojis, total = await app.emojis.list_page(callback_data.page, PICKER_PER_PAGE)
        await _answer(callback)
        await _edit_or_send(
            callback,
            bot,
            "🎨 <b>Выбор Premium-эмблемы из библиотеки</b>\n\n"
            + ("Выберите эмодзи:" if emojis else "Библиотека пуста. Добавьте эмодзи в разделе «🎨 Эмодзи»."),
            club_emoji_picker_keyboard(emojis, callback_data.page, total, PICKER_PER_PAGE),
        )

    @router.callback_query(ClubWizardCB.filter(F.action == "emoji_pick"))
    async def on_club_emoji_pick(
        callback: CallbackQuery,
        callback_data: ClubWizardCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        draft = data.get("draft")
        if not isinstance(draft, dict):
            await _answer(callback, "Сессия формы устарела.", show_alert=True)
            return
        try:
            emoji_id = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректный эмодзи.", show_alert=True)
            return
        emoji = await app.emojis.get(emoji_id)
        if emoji is None:
            await _answer(callback, "Эмодзи не найден в библиотеке.", show_alert=True)
            return
        draft["premium_emoji_id"] = emoji.custom_emoji_id
        draft["premium_emoji_name"] = emoji.name
        draft["emoji_library_id"] = emoji.id
        data["draft"] = draft
        await state.set_data(data)
        await _answer(callback, f"Выбран эмодзи «{emoji.name}»")
        await _render_form(callback, bot, state)

    @router.callback_query(ClubWizardCB.filter(F.action == "emoji_clear"))
    async def on_club_emoji_clear(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        draft = data.get("draft")
        if not isinstance(draft, dict):
            await _answer(callback, "Сессия формы устарела.", show_alert=True)
            return
        draft["premium_emoji_id"] = None
        draft["premium_emoji_name"] = ""
        draft["emoji_library_id"] = None
        data["draft"] = draft
        await state.set_data(data)
        await _answer(callback)
        await _render_form(callback, bot, state)

    @router.callback_query(ClubWizardCB.filter(F.action == "stadium_picker"))
    async def on_club_stadium_picker(
        callback: CallbackQuery,
        callback_data: ClubWizardCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        stadiums, total = await app.stadiums.list_page(callback_data.page, PICKER_PER_PAGE)
        await _answer(callback)
        await _edit_or_send(
            callback,
            bot,
            "🏟 <b>Выбор стадиона клуба</b>\n\n"
            + ("Выберите стадион:" if stadiums else "Стадионов пока нет. Добавьте их в разделе «🏟 Стадионы»."),
            club_stadium_picker_keyboard(stadiums, callback_data.page, total, PICKER_PER_PAGE),
        )

    @router.callback_query(ClubWizardCB.filter(F.action == "stadium_pick"))
    async def on_club_stadium_pick(
        callback: CallbackQuery,
        callback_data: ClubWizardCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        draft = data.get("draft")
        if not isinstance(draft, dict):
            await _answer(callback, "Сессия формы устарела.", show_alert=True)
            return
        try:
            stadium_id = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректный стадион.", show_alert=True)
            return
        stadium = await app.stadiums.get(stadium_id)
        if stadium is None:
            await _answer(callback, "Стадион не найден.", show_alert=True)
            return
        draft["stadium_id"] = stadium.id
        draft["stadium_name"] = stadium.name
        data["draft"] = draft
        await state.set_data(data)
        await _answer(callback, f"Выбран стадион «{stadium.name}»")
        await _render_form(callback, bot, state)

    @router.callback_query(ClubWizardCB.filter(F.action == "stadium_clear"))
    async def on_club_stadium_clear(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        draft = data.get("draft")
        if not isinstance(draft, dict):
            await _answer(callback, "Сессия формы устарела.", show_alert=True)
            return
        draft["stadium_id"] = None
        draft["stadium_name"] = ""
        data["draft"] = draft
        await state.set_data(data)
        await _answer(callback)
        await _render_form(callback, bot, state)

    @router.callback_query(ClubWizardCB.filter(F.action == "back_to_form"))
    async def on_club_back_to_form(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        if not isinstance(data.get("draft"), dict):
            await _answer(callback, "Сессия формы устарела. Откройте клуб заново.", show_alert=True)
            return
        await _answer(callback)
        await _render_form(callback, bot, state)

    @router.callback_query(ClubWizardCB.filter(F.action == "cancel"))
    async def on_club_form_cancel(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        club_id = data.get("club_id")
        filters = await _clear_keep_filters(state)
        await _answer(callback, "Действие отменено")
        if isinstance(club_id, int) and club_id > 0:
            await _show_club(callback, bot, app, club_id)
        else:
            await _show_clubs(callback, bot, app, 1, filters=filters)

    @router.callback_query(ClubWizardCB.filter(F.action == "confirm"))
    async def on_club_form_confirm(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        draft = data.get("draft")
        mode = data.get("mode", "create")
        club_id = data.get("club_id")
        if not isinstance(draft, dict):
            await _answer(callback, "Сессия формы устарела. Откройте клуб заново.", show_alert=True)
            return
        if not str(draft.get("full_name") or "").strip() or not str(
            draft.get("short_name") or ""
        ).strip():
            await _answer(callback, "Укажите полное и краткое названия клуба.", show_alert=True)
            await _render_form(callback, bot, state, errors=["Заполните названия клуба."])
            return
        if normalize_name(str(draft["full_name"])) == normalize_name(str(draft["short_name"])):
            await _answer(
                callback,
                "Полное и краткое названия клуба не должны совпадать.",
                show_alert=True,
            )
            await _render_form(
                callback,
                bot,
                state,
                errors=["Полное и краткое названия клуба не должны совпадать."],
            )
            return
        actor_id = callback.from_user.id
        try:
            if mode == "create":
                club = await app.clubs.create(
                    full_name=str(draft["full_name"]),
                    short_name=str(draft["short_name"]),
                    aliases=list(draft.get("aliases") or []),
                    country=str(draft.get("country") or ""),
                    country_code=str(draft.get("country_code") or ""),
                    emoji=str(draft.get("emoji") or ""),
                    premium_emoji_id=draft.get("premium_emoji_id"),
                    emoji_library_id=draft.get("emoji_library_id"),
                    stadium_id=draft.get("stadium_id"),
                    manager_telegram_id=draft.get("manager_telegram_id"),
                    actor_id=actor_id,
                )
            elif mode == "edit":
                if not isinstance(club_id, int):
                    raise LeagueDataError("Клуб не выбран.")
                club = await app.clubs.update(
                    club_id,
                    full_name=str(draft["full_name"]),
                    short_name=str(draft["short_name"]),
                    aliases=list(draft.get("aliases") or []),
                    country=str(draft.get("country") or ""),
                    country_code=str(draft.get("country_code") or ""),
                    emoji=str(draft.get("emoji") or ""),
                    premium_emoji_id=draft.get("premium_emoji_id"),
                    emoji_library_id=draft.get("emoji_library_id"),
                    stadium_id=draft.get("stadium_id"),
                    manager_telegram_id=draft.get("manager_telegram_id"),
                    actor_id=actor_id,
                )
            else:
                if not isinstance(club_id, int):
                    raise LeagueDataError("Клуб не выбран.")
                club = await app.clubs.rename(
                    club_id,
                    full_name=str(draft["full_name"]),
                    short_name=str(draft["short_name"]),
                    aliases=list(draft.get("aliases") or []),
                    actor_id=actor_id,
                )
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            await _render_form(callback, bot, state, errors=[str(exc)])
            return
        await _clear_keep_filters(state)
        await _answer(
            callback,
            "Клуб создан" if mode == "create" else "Изменения сохранены",
        )
        await _show_club(callback, bot, app, club.id)

    # --- История клуба ------------------------------------------------------

    @router.callback_query(ClubCB.filter(F.action == "history"))
    async def on_club_history(
        callback: CallbackQuery,
        callback_data: ClubCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _clear_keep_filters(state)
        await _answer(callback)
        club = await app.clubs.get(callback_data.club_id)
        if club is None:
            await _answer(callback, "Клуб не найден.", show_alert=True)
            return
        page = max(1, callback_data.page)
        replacements, total_replacements = await app.seasons.replacement_history(
            club_id=club.id, page=page, per_page=HISTORY_PER_PAGE
        )
        audit, total_audit = await app.audit.list_for_entity(
            "club", club.id, page=page, per_page=HISTORY_PER_PAGE * 2
        )
        from bot.league_texts import format_club_history

        pages = max(
            1,
            (total_replacements + HISTORY_PER_PAGE - 1) // HISTORY_PER_PAGE,
            (total_audit + HISTORY_PER_PAGE - 1) // HISTORY_PER_PAGE,
        )
        await _edit_or_send(
            callback,
            bot,
            format_club_history(
                replacements, audit, total_replacements, total_audit, page, HISTORY_PER_PAGE
            ),
            history_keyboard(entity="club", entity_id=club.id, page=page, pages=pages),
        )

    # --- Снятие клуба с турнира --------------------------------------------

    async def _open_participations(
        callback: CallbackQuery,
        bot: Bot,
        app: AppContext,
        club_id: int,
        *,
        action: str,
        text_intro: str,
    ) -> None:
        club = await app.clubs.get(club_id)
        if club is None:
            await _answer(callback, "Клуб не найден.", show_alert=True)
            return
        all_participations = await app.seasons.participants_for_club(club_id)
        open_participations = []
        for item in all_participations:
            if item.status != "active":
                continue
            season = await app.seasons.get(item.season_id)
            if season is not None and _participant_in_open_season_applies(item, season.status):
                open_participations.append(item)
        if not open_participations:
            await _answer(
                callback,
                "Клуб не участвует в черновике или активном сезоне.",
                show_alert=True,
            )
            return
        if len(open_participations) == 1 and action == "withdraw_slot":
            await _show_withdraw_confirm(
                callback, bot, app, open_participations[0].id, club_id
            )
            return
        await _edit_or_send(
            callback,
            bot,
            text_intro,
            replace_slot_keyboard(club_id, open_participations, action=action),
        )

    def _withdraw_done_keyboard(club_id: int):
        from aiogram.types import InlineKeyboardButton
        from aiogram.utils.keyboard import InlineKeyboardBuilder

        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(
                text="⬅️ К клубу",
                callback_data=ClubCB(action="view", club_id=club_id).pack(),
            ),
            InlineKeyboardButton(
                text="🏠 В главное меню", callback_data=MenuCB(action="menu").pack()
            ),
        )
        return builder.as_markup()

    async def _show_withdraw_confirm(
        callback: CallbackQuery,
        bot: Bot,
        app: AppContext,
        participant_id: int,
        club_id: int,
    ) -> None:
        participant = await app.seasons.get_participant(participant_id)
        if participant is None:
            await _answer(callback, "Участник не найден.", show_alert=True)
            return
        future = await app.schedule.future_matches_for_participant(participant.id)
        from aiogram.utils.keyboard import InlineKeyboardBuilder

        builder = InlineKeyboardBuilder()
        if future:
            builder.button(
                text="🚫 Снять и отменить матчи",
                callback_data=ReplaceCB(
                    action="withdraw_cancel_matches",
                    participant_id=participant.id,
                    club_id=club_id,
                ),
            )
            builder.button(
                text="🚫 Снять без отмены матчей",
                callback_data=ReplaceCB(
                    action="withdraw_do", participant_id=participant.id, club_id=club_id
                ),
            )
            builder.adjust(1)
        else:
            builder.button(
                text="🚫 Да, снять клуб",
                callback_data=ReplaceCB(
                    action="withdraw_do", participant_id=participant.id, club_id=club_id
                ),
            )
        builder.button(
            text="❌ Отмена", callback_data=ClubCB(action="view", club_id=club_id).pack()
        )
        if not future:
            builder.adjust(2)
        await _edit_or_send(
            callback,
            bot,
            format_withdraw_confirmation(participant, future),
            builder.as_markup(),
        )

    @router.callback_query(ClubCB.filter(F.action == "withdraw"))
    async def on_club_withdraw(
        callback: CallbackQuery,
        callback_data: ClubCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _clear_keep_filters(state)
        await _answer(callback)
        await _open_participations(
            callback,
            bot,
            app,
            callback_data.club_id,
            action="withdraw_slot",
            text_intro="🚫 <b>Снятие клуба с турнира</b>\n\nВыберите сезон/слот для снятия:",
        )

    @router.callback_query(ReplaceCB.filter(F.action == "withdraw_slot"))
    async def on_withdraw_slot(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        await _show_withdraw_confirm(
            callback, bot, app, callback_data.participant_id, callback_data.club_id
        )

    @router.callback_query(ReplaceCB.filter(F.action == "withdraw_do"))
    async def on_withdraw_do(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        future = await app.schedule.future_matches_for_participant(
            callback_data.participant_id
        )
        try:
            participant = await app.seasons.withdraw_participant(
                callback_data.participant_id, actor_id=callback.from_user.id
            )
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(callback, "Клуб снят с турнира")
        if future:
            await _edit_or_send(
                callback,
                bot,
                format_withdraw_done(participant, 0),
                _withdraw_done_keyboard(participant.club_id),
            )
            return
        await _show_club(callback, bot, app, participant.club_id)

    @router.callback_query(ReplaceCB.filter(F.action == "withdraw_cancel_matches"))
    async def on_withdraw_cancel_matches(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        future = await app.schedule.future_matches_for_participant(
            callback_data.participant_id
        )
        try:
            participant = await app.seasons.withdraw_participant(
                callback_data.participant_id, actor_id=callback.from_user.id
            )
            cancelled = await app.schedule.cancel_future_matches_for_participant(
                callback_data.participant_id,
                actor_id=callback.from_user.id,
                reason="снятие клуба с турнира",
            )
        except (LeagueDataError, ValueError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(
            callback,
            f"Клуб снят, отменено матчей: {len(cancelled) or len(future)}",
        )
        await _edit_or_send(
            callback,
            bot,
            format_withdraw_done(participant, len(cancelled) or len(future)),
            _withdraw_done_keyboard(participant.club_id),
        )

    # --- Замена клуба в сезоне ---------------------------------------------

    @router.callback_query(ClubCB.filter(F.action == "replace"))
    async def on_club_replace(
        callback: CallbackQuery,
        callback_data: ClubCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _clear_keep_filters(state)
        await _answer(callback)
        await _open_participations(
            callback,
            bot,
            app,
            callback_data.club_id,
            action="replace_slot",
            text_intro=(
                "🔄 <b>Замена клуба в сезоне</b>\n\n"
                "Выберите слот участника (сезон и текущий клуб). ID слота сохранится, "
                "история замены будет записана в БД:"
            ),
        )

    async def _show_replacement_club_picker(
        callback: CallbackQuery,
        bot: Bot,
        app: AppContext,
        participant_id: int,
        page: int = 1,
    ) -> None:
        participant = await app.seasons.get_participant(participant_id)
        if participant is None:
            await _answer(callback, "Участник не найден.", show_alert=True)
            return
        season = await app.seasons.get(participant.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        existing, _ = await app.seasons.list_participants(season.id, page=1, per_page=100)
        taken = {item.club_id for item in existing}
        all_clubs = await app.clubs.list_all()
        available = [
            club
            for club in all_clubs
            if not club.is_archived and club.id not in taken
        ]
        per_page = PICKER_PER_PAGE
        total = len(available)
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(1, min(page, pages))
        chunk = available[(page - 1) * per_page : page * per_page]
        old_club_id = participant.club_id
        text = (
            "🔄 <b>Замена клуба: выбор нового клуба</b>\n\n"
            f"Сезон №{season.number} «{html.escape(season.name)}» · "
            f"слот #{participant.id} · текущий клуб: "
            f"<b>{html.escape(participant.club_full_name)}</b>.\n"
            f"Страница {page} из {pages} · доступно клубов: {total}.\n\n"
            + ("Выберите новый клуб:" if available else "Нет свободных клубов для замены.")
        )
        await _edit_or_send(
            callback,
            bot,
            text,
            replace_club_picker_keyboard(
                participant.id, old_club_id, chunk, page, total, per_page
            ),
        )

    @router.callback_query(ReplaceCB.filter(F.action == "replace_slot"))
    async def on_replace_slot(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        await _show_replacement_club_picker(
            callback, bot, app, callback_data.participant_id, 1
        )

    @router.callback_query(ReplaceCB.filter(F.action == "club_page"))
    async def on_replace_club_page(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        await _show_replacement_club_picker(
            callback, bot, app, callback_data.participant_id, callback_data.page
        )

    @router.callback_query(ReplaceCB.filter(F.action == "slot_back"))
    async def on_replace_slot_back(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        await _open_participations(
            callback,
            bot,
            app,
            callback_data.club_id,
            action="replace_slot",
            text_intro="🔄 <b>Замена клуба в сезоне</b>\n\nВыберите слот участника:",
        )

    async def _render_rules(
        callback: CallbackQuery,
        bot: Bot,
        app: AppContext,
        state: FSMContext,
        *,
        edit: bool = True,
    ) -> None:
        from bot.league_texts import format_replacement_rules, season_title

        data = await state.get_data()
        replace = data.get("replace")
        if not isinstance(replace, dict):
            await _answer(callback, "Сессия замены устарела.", show_alert=True)
            return
        participant = await app.seasons.get_participant(replace["participant_id"])
        new_club = await app.clubs.get(replace["new_club_id"])
        season = await app.seasons.get(replace["season_id"]) if participant else None
        if participant is None or new_club is None or season is None:
            await _answer(callback, "Данные замены устарели.", show_alert=True)
            return
        text = format_replacement_rules(
            old_club_name=participant.club_full_name,
            new_club_name=new_club.full_name,
            season_title_text=season_title(season),
            participant_id=participant.id,
            inherit_points=bool(replace["inherit_points"]),
            inherit_results=bool(replace["inherit_results"]),
        )
        markup = replace_rules_keyboard(
            participant.id,
            new_club.id,
            participant.club_id,
            inherit_points=bool(replace["inherit_points"]),
            inherit_results=bool(replace["inherit_results"]),
        )
        if edit:
            await _edit_or_send(callback, bot, text, markup)

    @router.callback_query(ReplaceCB.filter(F.action == "pick"))
    async def on_replace_pick(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        participant = await app.seasons.get_participant(callback_data.participant_id)
        new_club = await app.clubs.get(callback_data.club_id)
        if participant is None or new_club is None:
            await _answer(callback, "Клуб или участник не найдены.", show_alert=True)
            return
        if new_club.id == participant.club_id:
            await _answer(callback, "Этот клуб уже занимает слот.", show_alert=True)
            return
        filters = await _read_filters(state)
        await state.set_data(
            {
                "replace": {
                    "participant_id": participant.id,
                    "new_club_id": new_club.id,
                    "season_id": participant.season_id,
                    "inherit_points": True,
                    "inherit_results": True,
                },
                "club_filters": filters,
            }
        )
        await state.set_state(ReplaceStates.rules)
        await _answer(callback)
        await _render_rules(callback, bot, app, state)

    async def _toggle_rule(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
        *,
        key: str,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        replace = data.get("replace")
        if (
            not isinstance(replace, dict)
            or replace.get("participant_id") != callback_data.participant_id
            or replace.get("new_club_id") != callback_data.club_id
        ):
            await _answer(callback, "Сессия замены устарела. Начните заново.", show_alert=True)
            return
        replace[key] = not bool(replace[key])
        await state.set_data(data)
        await _answer(callback)
        await _render_rules(callback, bot, app, state)

    @router.callback_query(ReplaceCB.filter(F.action == "toggle_points"))
    async def on_replace_toggle_points(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        await _toggle_rule(
            callback, callback_data, state, app, bot, key="inherit_points"
        )

    @router.callback_query(ReplaceCB.filter(F.action == "toggle_results"))
    async def on_replace_toggle_results(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        await _toggle_rule(
            callback, callback_data, state, app, bot, key="inherit_results"
        )

    @router.callback_query(ReplaceCB.filter(F.action == "cancel"))
    async def on_replace_cancel(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _clear_keep_filters(state)
        await _answer(callback, "Замена отменена")
        await _show_club(callback, bot, app, callback_data.club_id)

    @router.callback_query(ReplaceCB.filter(F.action == "confirm"))
    async def on_replace_confirm(
        callback: CallbackQuery,
        callback_data: ReplaceCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        replace = data.get("replace")
        if (
            not isinstance(replace, dict)
            or replace.get("participant_id") != callback_data.participant_id
            or replace.get("new_club_id") != callback_data.club_id
        ):
            await _answer(callback, "Сессия замены устарела. Начните заново.", show_alert=True)
            return
        try:
            current_participant = await app.seasons.get_participant(
                callback_data.participant_id
            )
            old_club = (
                await app.clubs.get(current_participant.club_id)
                if current_participant is not None
                else None
            )
            history = await app.seasons.replace_club(
                replace["participant_id"],
                replace["new_club_id"],
                inherit_points=bool(replace["inherit_points"]),
                inherit_results=bool(replace["inherit_results"]),
                preserve_old_club_history=True,
                preserve_player_stats=True,
                actor_id=callback.from_user.id,
            )
            participant = await app.seasons.get_participant(replace["participant_id"])
            new_club = await app.clubs.get(replace["new_club_id"])
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _clear_keep_filters(state)
        await _answer(callback, "Клуб заменён")
        from aiogram.utils.keyboard import InlineKeyboardBuilder

        builder = InlineKeyboardBuilder()
        builder.button(
            text="🛡 Новый клуб",
            callback_data=ClubCB(action="view", club_id=replace["new_club_id"]),
        )
        builder.button(
            text="📜 История нового клуба",
            callback_data=ClubCB(action="history", club_id=replace["new_club_id"]),
        )
        builder.button(
            text=("⬅️ Старый клуб «" + old_club.full_name + "»") if old_club else "⬅️ К клубам",
            callback_data=(
                ClubCB(action="view", club_id=old_club.id)
                if old_club
                else ClubCB(action="list")
            ),
        )
        builder.adjust(1)
        text = (
            "✅ <b>Замена клуба выполнена</b>\n\n"
            f"Слот участника <b>#{history.participant_id}</b> сохранён без изменений.\n"
            f"Старый клуб: <b>{html.escape(history.old_club_name)}</b>\n"
            f"Новый клуб: <b>{html.escape(history.new_club_name)}</b>\n"
            f"Наследование очков: <b>{'да' if history.inherit_points else 'нет'}</b> · "
            f"результатов: <b>{'да' if history.inherit_results else 'нет'}</b>\n"
            "История старого клуба и статистика игроков сохранены; запись замены "
            f"<b>#{history.id}</b> добавлена в БД."
            + (
                f"\nТекущий клуб слота: «{html.escape(participant.club_full_name)}»."
                if participant is not None
                else ""
            )
            + (f"\nНовый клуб: «{html.escape(new_club.full_name)}»." if new_club else "")
        )
        await _edit_or_send(callback, bot, text, builder.as_markup())
