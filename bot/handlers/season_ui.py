"""Inline-интерфейс сезонов Phase 02: список, карточка, мастер, календарь, участники."""

from __future__ import annotations

import html
import logging
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from bot.callbacks import CalendarCB, MenuCB, SeasonCB, SeasonWizardCB
from bot.context import AppContext
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from bot.keyboards import (
    calendar_keyboard,
    calendar_manual_keyboard,
    date_list_keyboard,
    wizard_cancel_keyboard,
)
from bot.schedule_texts import format_withdraw_confirmation, format_withdraw_done

logger = logging.getLogger(__name__)

SEASONS_PER_PAGE = 5
PARTICIPANT_CLUBS_PER_PAGE = 6


class SeasonWizardStates(StatesGroup):
    active = State()
    entering = State()


class ParticipantPickerStates(StatesGroup):
    active = State()
    searching = State()


PROMPTS: dict[str, str] = {
    "name": "📛 Введите <b>название сезона</b> (до 80 символов):",
    "number": "🔢 Введите <b>номер сезона</b> (целое число от 1 до 9999):",
    "clubs": "🛡 Введите <b>количество клубов</b> в сезоне (от 2 до 64):",
    "rounds": "🔁 Введите <b>количество кругов</b> регулярного этапа (от 1 до 10):",
    "start_time": "🕖 Введите <b>время начала игрового дня</b> в формате ЧЧ:ММ (например, 19:00):",
    "interval": "⏱ Введите <b>интервал между матчами</b> в минутах (от 5 до 720):",
    "max_matches": "📊 Введите <b>максимум матчей в день</b> (от 1 до 50):",
    "deadline": "⏳ Введите, <b>за сколько минут до матча</b> публиковать отпись (от 0 до 1440):",
    "points": (
        "🏅 Введите очки в формате «победа ничья поражение», например: <code>3 1 0</code>. "
        "Условие: победа > ничья > поражение ≥ 0."
    ),
    "awards_time": (
        "🕦 Введите <b>время публикации наград тура</b> (сборная тура и лучший игрок), "
        "формат ЧЧ:ММ:"
    ),
    "standings_time": "🕦 Введите <b>время публикации турнирной таблицы</b>, формат ЧЧ:ММ:",
}


class DraftError(ValueError):
    pass


def _int_value(raw: str, title: str) -> int:
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise DraftError(f"{title}: введите целое число.") from exc


def _time_value(raw: str, title: str) -> str:
    from services.league_models import SeasonDraftError, parse_time_str

    try:
        value = parse_time_str(raw.strip(), title)
    except SeasonDraftError as exc:
        raise DraftError(str(exc)) from exc
    return value.strftime("%H:%M")


def apply_field(draft: dict[str, Any], field: str, raw: str) -> None:
    """Обновляет черновик по введённому тексту; ошибки — DraftError."""
    text = " ".join(raw.split())
    if field == "name":
        draft["name"] = text
    elif field == "number":
        draft["number"] = _int_value(text, "Номер сезона")
    elif field == "clubs":
        draft["clubs_count"] = _int_value(text, "Количество клубов")
    elif field == "rounds":
        draft["regular_rounds"] = _int_value(text, "Количество кругов")
    elif field == "start_time":
        draft["game_day_start"] = _time_value(text, "Время начала игрового дня")
    elif field == "interval":
        draft["match_interval_minutes"] = _int_value(text, "Интервал между матчами")
    elif field == "max_matches":
        draft["max_matches_per_day"] = _int_value(text, "Максимум матчей в день")
    elif field == "deadline":
        draft["lineup_deadline_minutes"] = _int_value(text, "Дедлайн отписи")
    elif field == "points":
        parts = text.replace(",", " ").split()
        if len(parts) != 3:
            raise DraftError("Введите три числа: победа, ничья, поражение. Например: 3 1 0.")
        draft["points_win"] = _int_value(parts[0], "Очки за победу")
        draft["points_draw"] = _int_value(parts[1], "Очки за ничью")
        draft["points_loss"] = _int_value(parts[2], "Очки за поражение")
    elif field == "awards_time":
        draft["round_awards_time"] = _time_value(text, "Время публикации наград")
    elif field == "standings_time":
        draft["standings_time"] = _time_value(text, "Время публикации таблицы")
    else:
        raise DraftError("Неизвестное поле.")


def _computed_teams(stages: list[dict[str, Any]]) -> int:
    if not stages:
        return 0
    first = stages[0].get("matches", 0)
    return int(first) * 2 + sum(int(stage.get("byes", 0)) for stage in stages[1:])


def sync_playoff_teams(draft: dict[str, Any]) -> None:
    stages = draft.get("playoff_stages")
    if isinstance(stages, list):
        draft["playoff_teams"] = _computed_teams(stages)


def next_season_number(latest_number: int) -> int:
    return latest_number + 1


def _calendar_bounds() -> tuple[int, int]:
    return 2000, 2100


def _calendar_base_month(draft: dict[str, Any], target: str) -> tuple[int, int]:
    today = date.today()
    if target == "start_date":
        raw = draft.get("start_date")
        if isinstance(raw, str):
            try:
                current = date.fromisoformat(raw)
                return current.year, current.month
            except ValueError:
                pass
    return today.year, today.month


async def render_summary(
    callback: CallbackQuery,
    bot: Bot,
    state: FSMContext,
    draft: dict[str, Any],
    editing_id: int | None,
) -> None:
    from bot.league_texts import format_draft_summary

    await state.set_state(SeasonWizardStates.active)
    await _edit_or_send(
        callback,
        bot,
        format_draft_summary(draft),
        season_wizard_markup(editing_id),
    )


def season_wizard_markup(editing_id: int | None) -> InlineKeyboardMarkup:
    from bot.keyboards import season_wizard_keyboard

    return season_wizard_keyboard(editing=editing_id is not None)


async def send_summary(
    bot: Bot,
    chat_id: int,
    state: FSMContext,
    draft: dict[str, Any],
    editing_id: int | None,
) -> None:
    from bot.league_texts import format_draft_summary

    await state.set_state(SeasonWizardStates.active)
    await bot.send_message(
        chat_id=chat_id,
        text=format_draft_summary(draft),
        reply_markup=season_wizard_markup(editing_id),
        parse_mode="HTML",
    )


PARTICIPANT_PICKER_KEY = "participant_picker"
PARTICIPANT_PICKER_SEASON_KEY = "participant_picker_season_id"


def _picker_from_data(data: dict[str, Any]) -> dict[str, Any]:
    raw = data.get(PARTICIPANT_PICKER_KEY)
    if not isinstance(raw, dict):
        raw = {}
    selected: list[int] = []
    seen: set[int] = set()
    for item in raw.get("selected") or []:
        try:
            club_id = int(item)
        except (TypeError, ValueError):
            continue
        if club_id > 0 and club_id not in seen:
            seen.add(club_id)
            selected.append(club_id)
    try:
        page = max(1, int(raw.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    return {
        "selected": selected,
        "country": str(raw.get("country") or ""),
        "query": str(raw.get("query") or ""),
        "page": page,
    }


async def _read_picker(state: FSMContext) -> dict[str, Any]:
    return _picker_from_data(await state.get_data())


async def _write_picker(
    state: FSMContext, picker: dict[str, Any], *, season_id: int | None = None
) -> None:
    data = await state.get_data()
    data[PARTICIPANT_PICKER_KEY] = {
        "selected": list(picker.get("selected") or []),
        "country": str(picker.get("country") or ""),
        "query": str(picker.get("query") or ""),
        "page": max(1, int(picker.get("page") or 1)),
    }
    if season_id is not None:
        data[PARTICIPANT_PICKER_SEASON_KEY] = season_id
    await state.set_data(data)


def _date_list_markup(target: str, draft: dict[str, Any]) -> InlineKeyboardMarkup:
    key = "off_dates" if target == "off" else "reserve_dates"
    raw = draft.get(key) or []
    dates = []
    for item in raw:
        try:
            dates.append(date.fromisoformat(item))
        except (TypeError, ValueError):
            continue
    return date_list_keyboard(target, dates)


def _date_list_text(target: str, draft: dict[str, Any]) -> str:
    from services.league_models import format_date

    key = "off_dates" if target == "off" else "reserve_dates"
    title = "Выходные дни" if target == "off" else "Резервные даты"
    raw = draft.get(key) or []
    lines = [f"📅 <b>{title}</b>", ""]
    if raw:
        dates = []
        for item in raw:
            try:
                dates.append(format_date(date.fromisoformat(item)))
            except (TypeError, ValueError):
                continue
        lines.append("Выбранные даты: <b>" + html.escape(", ".join(dates)) + "</b>")
    else:
        lines.append("Даты пока не выбраны.")
    lines.extend(
        [
            "",
            "Нажмите «➕ Добавить дату», чтобы открыть календарь, "
            "или удалите дату кнопкой с ❌.",
        ]
    )
    return "\n".join(lines)


async def _open_calendar(
    callback: CallbackQuery,
    bot: Bot,
    state: FSMContext,
    target: str,
    draft: dict[str, Any],
    *,
    year: int | None = None,
    month: int | None = None,
) -> None:
    from bot.league_texts import calendar_prompt

    base_year, base_month = _calendar_base_month(draft, target)
    year = base_year if year is None else year
    month = base_month if month is None else month
    data = await state.get_data()
    data["cal_target"] = target
    data["cal_year"] = year
    data["cal_month"] = month
    data["draft"] = draft
    await state.set_data(data)
    await _edit_or_send(
        callback,
        bot,
        calendar_prompt(target, year=year, month=month),
        calendar_keyboard(target, year, month),
    )


async def _render_dates(
    callback: CallbackQuery, bot: Bot, state: FSMContext, target: str, draft: dict[str, Any]
) -> None:
    data = await state.get_data()
    data["draft"] = draft
    await state.set_data(data)
    await _edit_or_send(
        callback,
        bot,
        _date_list_text(target, draft),
        _date_list_markup(target, draft),
    )


async def _show_seasons(
    callback: CallbackQuery, bot: Bot, app: AppContext, page: int = 1
) -> None:
    from bot.keyboards import seasons_menu_keyboard
    from bot.league_texts import format_seasons_menu

    seasons, total = await app.seasons.list_page(page, SEASONS_PER_PAGE)
    await _edit_or_send(
        callback,
        bot,
        format_seasons_menu(seasons, total, page, SEASONS_PER_PAGE, app.settings.timezone),
        seasons_menu_keyboard(seasons, page, total, SEASONS_PER_PAGE),
    )


async def _show_season(
    callback: CallbackQuery, bot: Bot, app: AppContext, season_id: int
) -> None:
    from bot.keyboards import season_card_keyboard
    from bot.league_texts import format_season_card

    season = await app.seasons.get(season_id)
    if season is None:
        await _answer(callback, "Сезон не найден в базе данных.", show_alert=True)
        return
    await _edit_or_send(
        callback, bot, format_season_card(season), season_card_keyboard(season)
    )


def register_season_handlers(router: Router) -> None:
    """Регистрирует обработчики сезонов в общем роутере лиги."""

    # --- Список и карточка сезона -------------------------------------------

    @router.callback_query(MenuCB.filter(F.action == "seasons"))
    async def on_seasons_menu(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_seasons(callback, bot, app, 1)

    @router.callback_query(SeasonCB.filter(F.action == "list"))
    async def on_seasons_list(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_seasons(callback, bot, app, callback_data.page)

    @router.callback_query(SeasonCB.filter(F.action == "view"))
    async def on_season_view(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_season(callback, bot, app, callback_data.season_id)

    @router.callback_query(SeasonCB.filter(F.action == "new"))
    async def on_season_new(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        from bot.keyboards import season_new_keyboard

        latest = await app.seasons.latest()
        label = f"№{latest.number} «{latest.name}»" if latest else ""
        text = (
            "➕ <b>Создание сезона</b>\n\n"
            "Создайте сезон с настройками по умолчанию или скопируйте настройки "
            "предыдущего сезона. Настройки нового сезона хранятся отдельно и не "
            "изменяют предыдущие сезоны."
        )
        await _edit_or_send(
            callback, bot, text, season_new_keyboard(latest is not None, label)
        )

    @router.callback_query(SeasonCB.filter(F.action == "new_blank"))
    async def on_season_new_blank(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        from services.league_models import new_season_draft

        latest = await app.seasons.latest()
        number = next_season_number(latest.number if latest else 0)
        today = datetime.now(ZoneInfo(app.settings.timezone)).date()
        draft = new_season_draft(number, timezone=app.settings.timezone, start_date=today)
        await state.set_state(SeasonWizardStates.active)
        await state.set_data(
            {"draft": draft, "editing_season_id": None, "copied_from": None}
        )
        await render_summary(callback, bot, state, draft, None)

    @router.callback_query(SeasonCB.filter(F.action == "new_copy"))
    async def on_season_new_copy(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        from services.league_models import copied_season_draft

        latest = await app.seasons.latest()
        if latest is None:
            await _answer(callback, "Предыдущих сезонов нет.", show_alert=True)
            return
        draft = copied_season_draft(
            latest.settings,
            number=next_season_number(latest.number),
            start_date=datetime.now(ZoneInfo(latest.settings.timezone)).date(),
        )
        await state.set_state(SeasonWizardStates.active)
        await state.set_data(
            {
                "draft": draft,
                "editing_season_id": None,
                "copied_from": latest.id,
            }
        )
        await render_summary(callback, bot, state, draft, None)

    @router.callback_query(SeasonCB.filter(F.action == "edit"))
    async def on_season_edit(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        if season.status != "draft":
            await _answer(
                callback, "Изменять настройки можно только у черновика.", show_alert=True
            )
            return
        from services.league_models import season_to_draft

        draft = season_to_draft(
            name=season.name,
            number=season.number,
            start_date=season.start_date,
            settings=season.settings,
        )
        await _answer(callback)
        await state.set_state(SeasonWizardStates.active)
        await state.set_data(
            {"draft": draft, "editing_season_id": season.id, "copied_from": None}
        )
        await render_summary(callback, bot, state, draft, season.id)

    # --- Переходы статусов с подтверждением ---------------------------------

    async def _confirm_status(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        app: AppContext,
        bot: Bot,
        *,
        action: str,
    ) -> None:
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        from bot.keyboards import season_confirm_keyboard
        from bot.league_texts import season_title

        texts = {
            "activate": (
                "🚀 <b>Активировать сезон?</b>\n\n"
                f"Сезон {html.escape(season_title(season))} станет активным. "
                f"Для активации нужно ровно {season.settings.clubs_count} активных "
                f"участников (сейчас {season.active_participants_count})."
            ),
            "finish": (
                "🏁 <b>Завершить сезон?</b>\n\n"
                f"Сезон {html.escape(season_title(season))} будет переведён в статус "
                "«завершён». Изменения сохранятся в истории."
            ),
            "archive": (
                "🗄 <b>Перенести сезон в архив?</b>\n\n"
                f"Сезон {html.escape(season_title(season))} станет архивным."
            ),
        }
        labels = {
            "activate": "✅ Подтвердить активацию",
            "finish": "✅ Подтвердить завершение",
            "archive": "✅ Подтвердить архив",
        }
        await _answer(callback)
        await _edit_or_send(
            callback,
            bot,
            texts[action],
            season_confirm_keyboard(season.id, f"{action}_confirm", labels[action]),
        )

    @router.callback_query(SeasonCB.filter(F.action == "activate"))
    async def on_season_activate(
        callback: CallbackQuery, callback_data: SeasonCB, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _confirm_status(callback, callback_data, app, bot, action="activate")

    @router.callback_query(SeasonCB.filter(F.action == "finish"))
    async def on_season_finish(
        callback: CallbackQuery, callback_data: SeasonCB, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _confirm_status(callback, callback_data, app, bot, action="finish")

    @router.callback_query(SeasonCB.filter(F.action == "archive"))
    async def on_season_archive(
        callback: CallbackQuery, callback_data: SeasonCB, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _confirm_status(callback, callback_data, app, bot, action="archive")

    async def _do_status(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        app: AppContext,
        bot: Bot,
        *,
        action: str,
    ) -> None:
        from database.league_repositories import LeagueDataError

        try:
            if action == "activate":
                await app.seasons.activate(callback_data.season_id, actor_id=callback.from_user.id)
            elif action == "finish":
                await app.seasons.finish(callback_data.season_id, actor_id=callback.from_user.id)
            else:
                await app.seasons.archive(callback_data.season_id, actor_id=callback.from_user.id)
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(callback, "Готово")
        await _show_season(callback, bot, app, callback_data.season_id)

    @router.callback_query(SeasonCB.filter(F.action == "activate_confirm"))
    async def on_season_activate_confirm(
        callback: CallbackQuery, callback_data: SeasonCB, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _do_status(callback, callback_data, app, bot, action="activate")

    @router.callback_query(SeasonCB.filter(F.action == "finish_confirm"))
    async def on_season_finish_confirm(
        callback: CallbackQuery, callback_data: SeasonCB, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _do_status(callback, callback_data, app, bot, action="finish")

    @router.callback_query(SeasonCB.filter(F.action == "archive_confirm"))
    async def on_season_archive_confirm(
        callback: CallbackQuery, callback_data: SeasonCB, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _do_status(callback, callback_data, app, bot, action="archive")

    # --- История сезона ------------------------------------------------------

    @router.callback_query(SeasonCB.filter(F.action == "history"))
    async def on_season_history(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        page = max(1, callback_data.page)
        per_page = 6
        records, total = await app.audit.list_for_season(
            season.id, page=page, per_page=per_page
        )
        pages = max(1, (total + per_page - 1) // per_page)
        from bot.keyboards import history_keyboard
        from bot.league_texts import season_title

        lines = [
            f"📜 <b>История сезона {html.escape(season_title(season))}</b>",
            f"Страница {page} из {pages} · записей: {total}",
            "",
        ]
        if not records:
            lines.append("Записей пока нет.")
        for item in records:
            lines.append(
                f"• {item.created_at.strftime('%d.%m.%Y %H:%M')} UTC · {html.escape(item.summary)}"
            )
        await _edit_or_send(
            callback,
            bot,
            "\n".join(lines),
            history_keyboard(entity="season", entity_id=season.id, page=page, pages=pages),
        )

    # --- Участники сезона ---------------------------------------------------

    async def _list_all_participants(app: AppContext, season_id: int) -> list[Any]:
        items: list[Any] = []
        page = 1
        while True:
            chunk, total = await app.seasons.list_participants(
                season_id, page=page, per_page=50
            )
            items.extend(chunk)
            if not chunk or len(items) >= total:
                break
            page += 1
        return items

    async def _render_participants(
        callback: CallbackQuery, bot: Bot, app: AppContext, season_id: int
    ) -> None:
        from bot.keyboards import season_participants_keyboard
        from bot.league_texts import format_participants

        season = await app.seasons.get(season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        participants = await _list_all_participants(app, season_id)
        await _edit_or_send(
            callback,
            bot,
            format_participants(participants, season),
            season_participants_keyboard(season, participants),
        )

    async def _picker_view(
        app: AppContext, season: Any, picker: dict[str, Any]
    ) -> tuple[str, InlineKeyboardMarkup, list[int]]:
        from bot.keyboards import participant_picker_keyboard
        from bot.league_texts import format_participant_picker
        from database.league_repositories import group_clubs_by_country

        participants = await _list_all_participants(app, season.id)
        taken = {item.club_id for item in participants}
        all_clubs = await app.clubs.list_all()
        available_ids = {
            club.id for club in all_clubs if not club.is_archived and club.id not in taken
        }
        query = str(picker.get("query") or "")
        country = str(picker.get("country") or "")
        matched = await app.clubs.search_all(query=query)
        base = [
            club for club in matched if not club.is_archived and club.id not in taken
        ]
        # Отметки сохраняются при смене поиска, фильтра страны и страницы;
        # убираем только клубы, ставшие недоступными (архив или уже в сезоне).
        selected = [
            cid for cid in picker.get("selected") or [] if cid in available_ids
        ]
        picker["selected"] = selected
        if country:
            filtered = await app.clubs.search_all(query=query, country=country)
            clubs = [
                club
                for club in filtered
                if not club.is_archived and club.id not in taken
            ]
        else:
            clubs = base
        countries = group_clubs_by_country(base)
        country_label = ""
        if country:
            country_label = next(
                (label for key, label, _count in countries if key == country),
                "🌐 Без страны" if country == "__none__" else country,
            )
        per_page = PARTICIPANT_CLUBS_PER_PAGE
        total = len(clubs)
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(1, min(int(picker.get("page") or 1), pages))
        picker["page"] = page
        chunk = clubs[(page - 1) * per_page : page * per_page]
        free_slots = max(
            0, season.settings.clubs_count - season.active_participants_count
        )
        text = format_participant_picker(
            season,
            chunk,
            total=total,
            page=page,
            per_page=per_page,
            selected_count=len(selected),
            free_slots=free_slots,
            query=query,
            country_label=country_label,
        )
        markup = participant_picker_keyboard(
            season.id,
            chunk,
            page=page,
            total=total,
            per_page=per_page,
            selected=selected,
            countries=countries,
            country=country,
            query=query,
            free_slots=free_slots,
        )
        return text, markup, [club.id for club in chunk]

    async def _render_picker(
        callback: CallbackQuery,
        bot: Bot,
        app: AppContext,
        state: FSMContext,
        season_id: int,
        picker: dict[str, Any],
    ) -> None:
        season = await app.seasons.get(season_id)
        if season is None:
            await state.clear()
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        text, markup, _page_ids = await _picker_view(app, season, picker)
        await _write_picker(state, picker, season_id=season.id)
        await state.set_state(ParticipantPickerStates.active)
        await _edit_or_send(callback, bot, text, markup)

    @router.callback_query(SeasonCB.filter(F.action == "participants"))
    async def on_participants(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _render_participants(callback, bot, app, callback_data.season_id)

    @router.callback_query(SeasonCB.filter(F.action == "participant"))
    async def on_participant_card(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        try:
            participant_id = int(callback_data.value)
        except ValueError:
            return
        participant = await app.seasons.get_participant(participant_id)
        if participant is None or participant.season_id != callback_data.season_id:
            await _answer(callback, "Участник не найден.", show_alert=True)
            return
        from bot.keyboards import participant_action_keyboard

        season = await app.seasons.get(participant.season_id)
        status = {
            "active": "🟢 активен",
            "replaced": "🔄 заменён",
            "withdrawn": "🚫 снят с турнира",
        }.get(participant.status, participant.status)
        lines = [
            f"👥 <b>Участник — слот #{participant.id}</b>",
            "",
            f"Сезон: <b>№{participant.season_number} «{html.escape(participant.season_name)}»</b>",
            f"Клуб: <b>{html.escape(participant.badge)} "
            f"{html.escape(participant.club_full_name)}</b> "
            "",
            f"Статус: <b>{status}</b>",
            f"Присоединился: {participant.joined_at.strftime('%d.%m.%Y %H:%M')} UTC",
        ]
        if participant.withdrawn_at is not None:
            lines.append(
                f"Снят: {participant.withdrawn_at.strftime('%d.%m.%Y %H:%M')} UTC"
            )
        if participant.replaced_at is not None:
            lines.append(
                f"Заменён: {participant.replaced_at.strftime('%d.%m.%Y %H:%M')} UTC"
            )
        await _edit_or_send(
            callback,
            bot,
            "\n".join(lines),
            participant_action_keyboard(
                participant.season_id,
                participant.id,
                active=participant.status == "active",
                can_withdraw=season is not None and season.status in ("draft", "active"),
            ),
        )

    @router.callback_query(SeasonCB.filter(F.action == "add_participant"))
    async def on_add_participant(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        if season.status != "draft":
            await _answer(
                callback, "Добавлять клубы можно только в черновик сезона.", show_alert=True
            )
            return
        await _answer(callback)
        picker = {
            "selected": [],
            "country": "",
            "query": "",
            "page": max(1, callback_data.page),
        }
        text, markup, _page_ids = await _picker_view(app, season, picker)
        await _write_picker(state, picker, season_id=season.id)
        await state.set_state(ParticipantPickerStates.active)
        await _edit_or_send(callback, bot, text, markup)

    @router.callback_query(SeasonCB.filter(F.action == "participant_page"))
    async def on_participant_page(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        picker = await _read_picker(state)
        picker["page"] = max(1, callback_data.page)
        await _answer(callback)
        await _render_picker(
            callback, bot, app, state, callback_data.season_id, picker
        )

    @router.callback_query(SeasonCB.filter(F.action == "participant_toggle"))
    async def on_participant_toggle(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        try:
            club_id = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректный клуб.", show_alert=True)
            return
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        if season.status != "draft":
            await _answer(
                callback, "Добавлять клубы можно только в черновик сезона.", show_alert=True
            )
            return
        picker = await _read_picker(state)
        picker["page"] = max(1, callback_data.page)
        selected = list(picker["selected"])
        if club_id in selected:
            selected.remove(club_id)
        else:
            free_slots = max(
                0, season.settings.clubs_count - season.active_participants_count
            )
            if len(selected) >= free_slots:
                await _answer(
                    callback,
                    f"Достигнут лимит сезона: выбрано клубов {len(selected)} из {free_slots} "
                    "доступных слотов. Снимите отметку с другого клуба или увеличьте "
                    "лимит клубов в настройках черновика.",
                    show_alert=True,
                )
                return
            club = await app.clubs.get(club_id)
            if club is None or club.is_archived:
                await _answer(callback, "Клуб недоступен для добавления.", show_alert=True)
                return
            selected.append(club_id)
        picker["selected"] = selected
        await _answer(callback)
        await _render_picker(
            callback, bot, app, state, callback_data.season_id, picker
        )

    @router.callback_query(SeasonCB.filter(F.action == "participant_select_page"))
    async def on_participant_select_page(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        if season.status != "draft":
            await _answer(
                callback, "Добавлять клубы можно только в черновик сезона.", show_alert=True
            )
            return
        picker = await _read_picker(state)
        picker["page"] = max(1, callback_data.page)
        _text, _markup, page_ids = await _picker_view(app, season, picker)
        free_slots = max(
            0, season.settings.clubs_count - season.active_participants_count
        )
        selected = list(picker["selected"])
        added = 0
        skipped = 0
        for club_id in page_ids:
            if club_id in selected:
                continue
            if len(selected) >= free_slots:
                skipped += 1
                continue
            selected.append(club_id)
            added += 1
        picker["selected"] = selected
        if skipped:
            await _answer(
                callback,
                f"Выбрано клубов: {added}. Не хватило свободных слотов: {skipped} "
                f"(всего свободно {free_slots}).",
                show_alert=True,
            )
        elif added:
            await _answer(callback, f"Выбрано клубов на странице: {added}")
        else:
            await _answer(callback, "Все клубы на странице уже выбраны")
        await _render_picker(
            callback, bot, app, state, callback_data.season_id, picker
        )

    @router.callback_query(SeasonCB.filter(F.action == "participant_clear"))
    async def on_participant_clear(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        picker = await _read_picker(state)
        picker["selected"] = []
        picker["page"] = max(1, callback_data.page)
        await _answer(callback, "Выбор очищен")
        await _render_picker(
            callback, bot, app, state, callback_data.season_id, picker
        )

    @router.callback_query(SeasonCB.filter(F.action == "participant_country"))
    async def on_participant_country(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        picker = await _read_picker(state)
        picker["country"] = "" if callback_data.value in ("", "all") else callback_data.value
        picker["page"] = 1
        await _answer(callback)
        await _render_picker(
            callback, bot, app, state, callback_data.season_id, picker
        )

    @router.callback_query(SeasonCB.filter(F.action == "participant_search"))
    async def on_participant_search(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        picker = await _read_picker(state)
        picker["page"] = max(1, callback_data.page)
        await _write_picker(state, picker, season_id=season.id)
        await state.set_state(ParticipantPickerStates.searching)
        await _answer(callback)
        from bot.keyboards import participant_search_cancel_keyboard

        await _edit_or_send(
            callback,
            bot,
            "🔎 <b>Поиск клуба для добавления</b>\n\n"
            "Введите часть полного или краткого названия либо OCR-обозначение "
            "(например, «Арсенал» или «АРС»). Отправьте «-», чтобы очистить поиск. "
            "Отмеченные клубы сохранятся.",
            participant_search_cancel_keyboard(season.id),
        )

    @router.message(ParticipantPickerStates.searching)
    async def on_participant_search_text(
        message: Message, state: FSMContext, app: AppContext, bot: Bot
    ) -> None:
        _require_admin(message.from_user.id, app)
        data = await state.get_data()
        season_id = data.get(PARTICIPANT_PICKER_SEASON_KEY)
        season = (
            await app.seasons.get(int(season_id))
            if isinstance(season_id, int)
            else None
        )
        if season is None:
            await state.clear()
            await message.answer("Сессия устарела. Откройте сезон заново.")
            return
        if season.status != "draft":
            await state.clear()
            await message.answer("Добавлять клубы можно только в черновик сезона.")
            return
        picker = _picker_from_data(data)
        raw = " ".join((message.text or "").split())
        picker["query"] = "" if raw == "-" else raw[:80]
        picker["page"] = 1
        text, markup, _page_ids = await _picker_view(app, season, picker)
        await _write_picker(state, picker, season_id=season.id)
        await state.set_state(ParticipantPickerStates.active)
        await bot.send_message(
            chat_id=message.chat.id,
            text=text,
            reply_markup=markup,
            parse_mode="HTML",
        )

    @router.callback_query(SeasonCB.filter(F.action == "participant_search_reset"))
    async def on_participant_search_reset(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        picker = await _read_picker(state)
        picker["query"] = ""
        picker["page"] = 1
        await _answer(callback, "Поиск сброшен")
        await _render_picker(
            callback, bot, app, state, callback_data.season_id, picker
        )

    @router.callback_query(SeasonCB.filter(F.action == "participant_confirm"))
    async def on_participant_confirm(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        from database.league_repositories import LeagueDataError

        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await state.clear()
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        if season.status != "draft":
            await _answer(
                callback, "Добавлять клубы можно только в черновик сезона.", show_alert=True
            )
            return
        picker = await _read_picker(state)
        selected = list(picker["selected"])
        if not selected:
            await _answer(
                callback, "Выберите хотя бы один клуб для добавления.", show_alert=True
            )
            return
        try:
            added = await app.seasons.add_participants(
                season.id, selected, actor_id=callback.from_user.id
            )
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            await _render_picker(
                callback, bot, app, state, callback_data.season_id, picker
            )
            return
        await state.clear()
        await _answer(callback, f"Добавлено клубов в сезон: {len(added)}")
        await _render_participants(callback, bot, app, season.id)

    @router.callback_query(SeasonCB.filter(F.action == "participant_withdraw_confirm"))
    async def on_withdraw_confirm(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        try:
            participant_id = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректный участник.", show_alert=True)
            return
        participant = await app.seasons.get_participant(participant_id)
        if participant is None:
            await _answer(callback, "Участник не найден.", show_alert=True)
            return
        await _answer(callback)
        future = await app.schedule.future_matches_for_participant(participant.id)
        from aiogram.utils.keyboard import InlineKeyboardBuilder

        builder = InlineKeyboardBuilder()
        if future:
            builder.button(
                text="🚫 Снять и отменить матчи",
                callback_data=SeasonCB(
                    action="participant_withdraw_cancel_matches",
                    season_id=participant.season_id,
                    value=str(participant.id),
                ),
            )
            builder.button(
                text="🚫 Снять без отмены матчей",
                callback_data=SeasonCB(
                    action="participant_withdraw_do",
                    season_id=participant.season_id,
                    value=str(participant.id),
                ),
            )
            builder.adjust(1)
        else:
            builder.button(
                text="🚫 Да, снять клуб",
                callback_data=SeasonCB(
                    action="participant_withdraw_do",
                    season_id=participant.season_id,
                    value=str(participant.id),
                ),
            )
        builder.button(
            text="❌ Отмена",
            callback_data=SeasonCB(
                action="participant",
                season_id=participant.season_id,
                value=str(participant.id),
            ),
        )
        if not future:
            builder.adjust(2)
        await _edit_or_send(
            callback,
            bot,
            format_withdraw_confirmation(participant, future),
            builder.as_markup(),
        )

    def _withdraw_done_keyboard(season_id: int):
        from aiogram.types import InlineKeyboardButton
        from aiogram.utils.keyboard import InlineKeyboardBuilder

        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(
                text="⬅️ К участникам",
                callback_data=SeasonCB(
                    action="participants", season_id=season_id
                ).pack(),
            ),
            InlineKeyboardButton(
                text="🏠 В главное меню", callback_data=MenuCB(action="menu").pack()
            ),
        )
        return builder.as_markup()

    @router.callback_query(SeasonCB.filter(F.action == "participant_withdraw_do"))
    async def on_withdraw_do(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        from database.league_repositories import LeagueDataError

        try:
            participant_id = int(callback_data.value)
            future = await app.schedule.future_matches_for_participant(participant_id)
            participant = await app.seasons.withdraw_participant(
                participant_id, actor_id=callback.from_user.id
            )
        except (ValueError, LeagueDataError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(callback, "Клуб снят с турнира")
        if future:
            await _edit_or_send(
                callback,
                bot,
                format_withdraw_done(participant, 0),
                _withdraw_done_keyboard(participant.season_id),
            )
            return
        await _render_participants(callback, bot, app, participant.season_id)

    @router.callback_query(
        SeasonCB.filter(F.action == "participant_withdraw_cancel_matches")
    )
    async def on_withdraw_cancel_matches(
        callback: CallbackQuery,
        callback_data: SeasonCB,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        from database.league_repositories import LeagueDataError

        try:
            participant_id = int(callback_data.value)
            future = await app.schedule.future_matches_for_participant(participant_id)
            participant = await app.seasons.withdraw_participant(
                participant_id, actor_id=callback.from_user.id
            )
            cancelled = await app.schedule.cancel_future_matches_for_participant(
                participant_id,
                actor_id=callback.from_user.id,
                reason="снятие клуба с турнира",
            )
        except (ValueError, LeagueDataError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        count = len(cancelled) or len(future)
        await _answer(callback, f"Клуб снят, отменено матчей: {count}")
        await _edit_or_send(
            callback,
            bot,
            format_withdraw_done(participant, count),
            _withdraw_done_keyboard(participant.season_id),
        )

    # --- Мастер сезона -------------------------------------------------------

    async def _load_draft(state: FSMContext) -> tuple[dict[str, Any], int | None, dict[str, Any]] | None:
        data = await state.get_data()
        draft = data.get("draft")
        if not isinstance(draft, dict):
            return None
        return draft, data.get("editing_season_id"), data

    @router.callback_query(SeasonWizardCB.filter())
    async def on_wizard(
        callback: CallbackQuery,
        callback_data: SeasonWizardCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        loaded = await _load_draft(state)
        if loaded is None:
            await _answer(callback, "Сессия мастера устарела. Откройте «Сезоны» заново.", show_alert=True)
            return
        draft, editing_id, data = loaded
        action = callback_data.action

        if action == "cancel":
            await state.clear()
            await _answer(callback, "Создание сезона отменено")
            if editing_id is not None:
                await _show_season(callback, bot, app, editing_id)
            else:
                await _show_seasons(callback, bot, app)
            return

        # Текстовые поля.
        text_field_map = {
            "edit_name": "name",
            "edit_number": "number",
            "edit_clubs": "clubs",
            "edit_rounds": "rounds",
            "edit_start_time": "start_time",
            "edit_interval": "interval",
            "edit_max_matches": "max_matches",
            "edit_deadline": "deadline",
            "edit_points": "points",
            "edit_awards_time": "awards_time",
            "edit_standings_time": "standings_time",
        }
        field = text_field_map.get(action)
        if field is not None:
            data["field"] = field
            data["return_to"] = "summary"
            await state.set_data(data)
            await state.set_state(SeasonWizardStates.entering)
            await _answer(callback)
            await _edit_or_send(
                callback,
                bot,
                PROMPTS[field],
                wizard_cancel_keyboard(),
            )
            return

        if action == "edit_start_date":
            if editing_id is not None and await app.schedule.get_current_version(editing_id) is not None:
                await _answer(callback, "Измените дату в карточке сезона через предпросмотр сдвига.", show_alert=True)
                return
            await _answer(callback)
            await _open_calendar(callback, bot, state, "start_date", draft)
            return

        if action == "test_today":
            if editing_id is not None and await app.schedule.get_current_version(editing_id) is not None:
                await _answer(callback, "Эта настройка предназначена для сезона без расписания.", show_alert=True)
                return
            now = datetime.now(ZoneInfo(draft["timezone"]))
            kickoff = now.replace(second=0, microsecond=0) + timedelta(minutes=5)
            if kickoff.date() != now.date():
                await _answer(callback, "Сейчас до конца дня осталось меньше пяти минут.", show_alert=True)
                return
            today = now.date().isoformat()
            interval = max(1, int(draft["match_interval_minutes"]))
            slots = (23 * 60 + 59 - kickoff.hour * 60 - kickoff.minute) // interval + 1
            draft.update(
                start_date=today, game_day_start=kickoff.strftime("%H:%M"),
                game_weekdays=sorted(set(draft["game_weekdays"]) | {now.isoweekday()}),
                max_matches_per_day=min(int(draft["max_matches_per_day"]), slots),
                off_dates=[value for value in draft["off_dates"] if value != today],
                reserve_dates=[value for value in draft["reserve_dates"] if value != today],
            )
            data["draft"] = draft
            await state.set_data(data)
            await _answer(callback, "Сегодня добавлен игровой день. Проверьте время перед сохранением.")
            await render_summary(callback, bot, state, draft, editing_id)
            return

        if action in ("edit_off", "edit_reserve"):
            target = "off" if action == "edit_off" else "reserve"
            await _answer(callback)
            await _render_dates(callback, bot, state, target, draft)
            return

        if action == "edit_weekdays":
            await _answer(callback)
            from bot.keyboards import weekdays_keyboard

            data["draft"] = draft
            await state.set_data(data)
            selected = draft.get("game_weekdays", [])
            await _edit_or_send(
                callback,
                bot,
                "🗓 <b>Игровые дни недели</b>\n\n"
                "Нажмите на день, чтобы включить или выключить его. "
                "Нужен хотя бы один игровой день.",
                weekdays_keyboard(selected),
            )
            return

        if action == "toggle_weekday":
            days = [int(item) for item in draft.get("game_weekdays", [])]
            day = int(callback_data.value)
            if day in days:
                days.remove(day)
            else:
                days.append(day)
            draft["game_weekdays"] = sorted(days)
            data["draft"] = draft
            await state.set_data(data)
            await _answer(callback)
            from bot.keyboards import weekdays_keyboard

            await _edit_or_send(
                callback,
                bot,
                "🗓 <b>Игровые дни недели</b>\n\n"
                "Нажмите на день, чтобы включить или выключить его. "
                "Нужен хотя бы один игровой день.",
                weekdays_keyboard(draft["game_weekdays"]),
            )
            return

        if action == "edit_playoff":
            await _answer(callback)
            from bot.keyboards import playoff_keyboard
            from services.league_models import PlayoffStage

            stages = [PlayoffStage.from_dict(item) for item in draft.get("playoff_stages", [])]
            data["draft"] = draft
            await state.set_data(data)
            text = (
                "🏆 <b>Формат плей-офф</b>\n\n"
                f"Команд в плей-офф (расчёт из стадий): <b>{_computed_teams(draft.get('playoff_stages', []))}</b>\n\n"
                "Кнопками «➖/➕» меняйте количество матчей стадии и прямых путёвок. "
                "Для каждой следующей стадии число участников (победители прошлой стадии "
                "+ прямые путёвки) должно быть чётным и равным 2 × матчи. "
                "Сводка покажет предупреждение, пока формат не сойдётся."
            )
            await _edit_or_send(callback, bot, text, playoff_keyboard(stages))
            return

        if action in ("stage_matches", "stage_byes", "stage_add", "stage_remove"):
            from bot.keyboards import playoff_keyboard
            from services.league_models import (
                MAX_PLAYOFF_STAGES,
                PlayoffStage,
            )

            stages = [dict(item) for item in draft.get("playoff_stages", [])]
            if action == "stage_add":
                if len(stages) >= MAX_PLAYOFF_STAGES:
                    await _answer(callback, f"Максимум {MAX_PLAYOFF_STAGES} стадии.", show_alert=True)
                    return
                last_matches = int(stages[-1]["matches"]) if stages else 4
                if last_matches < 2 or last_matches % 2:
                    await _answer(
                        callback,
                        "Нельзя добавить стадию: у последней стадии должно быть чётное число матчей ≥ 2.",
                        show_alert=True,
                    )
                    return
                number = len(stages) + 1
                stages.append(
                    {
                        "code": f"stage_{number}",
                        "title": f"Стадия {number}",
                        "matches": last_matches // 2,
                        "byes": 0,
                    }
                )
            elif action == "stage_remove":
                if len(stages) <= 1:
                    await _answer(callback, "В плей-офф должна остаться хотя бы одна стадия.", show_alert=True)
                    return
                stages.pop()
            else:
                try:
                    index_raw, delta_raw = callback_data.value.split(",")
                    index = int(index_raw)
                    delta = int(delta_raw)
                    if not (0 <= index < len(stages)):
                        raise IndexError
                except (ValueError, IndexError):
                    await _answer(callback, "Некорректная стадия.", show_alert=True)
                    return
                key = "matches" if action == "stage_matches" else "byes"
                if action == "stage_byes" and index == 0:
                    await _answer(callback, "У первой стадии не может быть прямых путёвок.", show_alert=True)
                    return
                new_value = max(1 if key == "matches" else 0, int(stages[index][key]) + delta)
                stages[index][key] = new_value
            draft["playoff_stages"] = stages
            sync_playoff_teams(draft)
            data["draft"] = draft
            await state.set_data(data)
            await _answer(callback)
            parsed = [PlayoffStage.from_dict(item) for item in stages]
            await _edit_or_send(
                callback,
                bot,
                "🏆 <b>Формат плей-офф</b>\n\n"
                f"Команд в плей-офф (расчёт из стадий): <b>{draft['playoff_teams']}</b>\n\n"
                "Изменения сохранены в черновике. Итоговая проверка — на сводке и при подтверждении.",
                playoff_keyboard(parsed),
            )
            return

        if action == "date_remove":
            try:
                target, index_raw = callback_data.value.split(",")
                key = "off_dates" if target == "off" else "reserve_dates"
                items = list(draft.get(key, []))
                items.pop(int(index_raw))
                draft[key] = items
            except (ValueError, IndexError):
                await _answer(callback, "Не удалось удалить дату.", show_alert=True)
                return
            await _answer(callback)
            await _render_dates(callback, bot, state, target, draft)
            return

        if action == "summary":
            await _answer(callback)
            data["draft"] = draft
            await state.set_data(data)
            await render_summary(callback, bot, state, draft, editing_id)
            return

        if action == "confirm":
            from bot.league_texts import format_draft_summary
            from services.league_models import SeasonDraftError, parse_draft

            try:
                name, number, start_date, settings = parse_draft(draft)
            except SeasonDraftError as exc:
                await _answer(callback, f"Проверьте настройки: {exc}", show_alert=True)
                await _edit_or_send(
                    callback,
                    bot,
                    format_draft_summary(draft),
                    season_wizard_markup(editing_id),
                )
                return
            from database.league_repositories import LeagueDataError

            try:
                if editing_id is None:
                    season = await app.seasons.create(
                        name=name,
                        number=number,
                        start_date=start_date,
                        settings=settings,
                        created_by=callback.from_user.id,
                        copied_from_season_id=data.get("copied_from"),
                    )
                else:
                    season = await app.seasons.update(
                        editing_id,
                        name=name,
                        number=number,
                        start_date=start_date,
                        settings=settings,
                        actor_id=callback.from_user.id,
                    )
            except LeagueDataError as exc:
                await _answer(callback, str(exc), show_alert=True)
                await _edit_or_send(
                    callback,
                    bot,
                    format_draft_summary(draft),
                    season_wizard_markup(editing_id),
                )
                return
            await state.clear()
            await _answer(
                callback,
                "Изменения сохранены" if editing_id is not None else "Сезон создан",
            )
            await _show_season(callback, bot, app, season.id)
            return

        await _answer(callback)

    # --- Календарь -----------------------------------------------------------

    @router.callback_query(
        CalendarCB.filter(F.target.in_({"start_date", "off", "reserve"}))
    )
    async def on_calendar(
        callback: CallbackQuery,
        callback_data: CalendarCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        loaded = await _load_draft(state)
        if loaded is None:
            await _answer(callback, "Сессия мастера устарела. Откройте мастер заново.", show_alert=True)
            return
        draft, editing_id, data = loaded
        target = callback_data.target
        if target not in ("start_date", "off", "reserve"):
            await _answer(callback)
            return
        min_year, max_year = _calendar_bounds()
        year = callback_data.year or data.get("cal_year") or _calendar_base_month(draft, target)[0]
        month = callback_data.month or data.get("cal_month") or _calendar_base_month(draft, target)[1]
        year = max(min_year, min(max_year, int(year)))
        month = max(1, min(12, int(month)))
        action = callback_data.action
        if action == "today" and target == "start_date":
            today = datetime.now(ZoneInfo(draft["timezone"])).date()
            draft["start_date"] = today.isoformat()
            data["draft"] = draft
            await state.set_data(data)
            await _answer(callback, f"Дата начала: {today:%d.%m.%Y}")
            await render_summary(callback, bot, state, draft, editing_id)
            return

        def shift(delta_months: int) -> tuple[int, int]:
            index = year * 12 + (month - 1) + delta_months
            return index // 12, index % 12 + 1

        if action == "year_prev":
            year, month = shift(-12)
        elif action == "year_next":
            year, month = shift(12)
        elif action == "month_prev":
            year, month = shift(-1)
        elif action == "month_next":
            year, month = shift(1)
        year = max(min_year, min(max_year, year))
        if action in ("year_prev", "year_next", "month_prev", "month_next"):
            await _answer(callback)
            await _open_calendar(callback, bot, state, target, draft, year=year, month=month)
            return

        if action == "day":
            try:
                chosen = date(year, month, callback_data.day)
            except ValueError:
                await _answer(callback, "Некорректная дата.", show_alert=True)
                return
            if target == "start_date":
                draft["start_date"] = chosen.isoformat()
                data["draft"] = draft
                await state.set_data(data)
                await _answer(callback, f"Дата начала: {chosen.strftime('%d.%m.%Y')}")
                await render_summary(callback, bot, state, draft, editing_id)
                return
            key = "off_dates" if target == "off" else "reserve_dates"
            other = "reserve_dates" if target == "off" else "off_dates"
            items = list(draft.get(key, []))
            if chosen.isoformat() in draft.get(other, []):
                await _answer(
                    callback,
                    "Эта дата уже выбрана как выходная/резервная в другой категории.",
                    show_alert=True,
                )
                return
            if chosen.isoformat() not in items:
                items.append(chosen.isoformat())
                items.sort()
            draft[key] = items
            await _answer(callback, f"Дата добавлена: {chosen.strftime('%d.%m.%Y')}")
            await _render_dates(callback, bot, state, target, draft)
            return

        if action == "manual":
            data["cal_target"] = target
            data["return_to"] = "calendar"
            data["field"] = "calendar_manual"
            data["cal_year"] = year
            data["cal_month"] = month
            await state.set_data(data)
            await state.set_state(SeasonWizardStates.entering)
            await _answer(callback)
            title = "начала сезона" if target == "start_date" else (
                "выходного дня" if target == "off" else "резервной даты"
            )
            await _edit_or_send(
                callback,
                bot,
                f"✍️ Введите дату {title} текстом в формате <code>ДД.ММ.ГГГГ</code>.\n"
                "Например: <code>02.01.2027</code>.",
                calendar_manual_keyboard(target),
            )
            return

        if action == "back":
            await _answer(callback)
            if target == "start_date":
                await render_summary(callback, bot, state, draft, editing_id)
            else:
                await _render_dates(callback, bot, state, target, draft)
            return

        if action == "open":
            await _answer(callback)
            await _open_calendar(callback, bot, state, target, draft)
            return

        await _answer(callback)

    # --- Ввод текстовых значений мастера ------------------------------------

    @router.message(SeasonWizardStates.entering)
    async def on_wizard_text(message: Message, state: FSMContext, app: AppContext, bot: Bot) -> None:
        _require_admin(message.from_user.id, app)
        loaded = await _load_draft(state)
        if loaded is None:
            await state.clear()
            await message.answer("Сессия мастера устарела. Откройте «Сезоны» заново.")
            return
        draft, editing_id, data = loaded
        raw = message.text or ""
        field = data.get("field")
        chat_id = message.chat.id

        if field == "calendar_manual":
            from services.league_models import SeasonDraftError, format_date, parse_ru_date

            target = data.get("cal_target", "start_date")
            try:
                chosen = parse_ru_date(raw)
            except SeasonDraftError as exc:
                await message.answer(
                    f"⚠️ {html.escape(str(exc))}\n\nОтправьте дату в формате ДД.ММ.ГГГГ "
                    "или нажмите «⬅️ К календарю».",
                    reply_markup=calendar_manual_keyboard(target),
                    parse_mode="HTML",
                )
                return
            if target == "start_date":
                draft["start_date"] = chosen.isoformat()
                data["draft"] = draft
                await state.set_data(data)
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"✅ Дата начала сезона: <b>{format_date(chosen)}</b>",
                    parse_mode="HTML",
                )
                await send_summary(bot, chat_id, state, draft, editing_id)
                return
            key = "off_dates" if target == "off" else "reserve_dates"
            other = "reserve_dates" if target == "off" else "off_dates"
            if chosen.isoformat() in draft.get(other, []):
                await message.answer(
                    "⚠️ Эта дата уже выбрана в другой категории (выходные/резервные). "
                    "Введите другую дату или нажмите «⬅️ К календарю».",
                    reply_markup=calendar_manual_keyboard(target),
                )
                return
            items = list(draft.get(key, []))
            if chosen.isoformat() not in items:
                items.append(chosen.isoformat())
                items.sort()
            draft[key] = items
            data["draft"] = draft
            await state.set_data(data)
            await state.set_state(SeasonWizardStates.active)
            await bot.send_message(
                chat_id=chat_id,
                text=f"✅ Дата добавлена: <b>{format_date(chosen)}</b>",
                parse_mode="HTML",
            )
            await bot.send_message(
                chat_id=chat_id,
                text=_date_list_text(target, draft),
                reply_markup=_date_list_markup(target, draft),
                parse_mode="HTML",
            )
            return

        if not isinstance(field, str):
            await state.set_state(SeasonWizardStates.active)
            return
        try:
            apply_field(draft, field, raw)
        except DraftError as exc:
            await message.answer(
                f"⚠️ {html.escape(str(exc))}\n\nПопробуйте ещё раз или вернитесь к сводке.",
                reply_markup=wizard_cancel_keyboard(),
                parse_mode="HTML",
            )
            return
        data["draft"] = draft
        await state.set_data(data)
        await send_summary(bot, chat_id, state, draft, editing_id)
