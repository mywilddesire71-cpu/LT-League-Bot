"""Inline-интерфейс Phase 03: расписание, переносы, плей-офф, публикация тура."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from datetime import UTC, date, datetime, time
from secrets import token_hex
from typing import Any

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import (
    CalendarCB,
    MatchCB,
    MenuCB,
    MoveCB,
    PlayoffCB,
    ScheduleCB,
    SchedulePublishCB,
    SeasonCB,
)
from bot.context import AppContext
from bot.dashboard import checkin_link, checkin_status, current_fixtures
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from bot.preview import send_native_preview
from bot.schedule_keyboards import (
    all_matches_keyboard,
    cal_target_edit,
    cal_target_move,
    cal_target_playoff,
    cal_target_round,
    cal_target_shift,
    cal_target_view,
    club_picker_keyboard,
    dates_keyboard,
    day_matches_keyboard,
    gen_preview_keyboard,
    history_keyboard,
    interval_keyboard,
    match_card_keyboard,
    match_edit_keyboard,
    ops_keyboard,
    participant_matches_keyboard,
    playoff_done_keyboard,
    playoff_keyboard,
    preview_keyboard,
    prompt_cancel_keyboard,
    publish_confirm_keyboard,
    publish_method_keyboard,
    publish_result_keyboard,
    publish_rounds_keyboard,
    reserve_dates_keyboard,
    result_keyboard,
    rounds_keyboard,
    schedule_calendar_keyboard,
    schedule_overview_keyboard,
    schedule_seasons_keyboard,
    shift_keyboard,
    stadium_picker_keyboard,
    start_time_keyboard,
    undo_keyboard,
    upcoming_keyboard,
)
from bot.schedule_publication import styled_schedule
from bot.schedule_texts import (
    esc,
    format_all_matches_screen,
    format_calendar_pick,
    format_calendar_screen,
    format_change_preview,
    format_club_picker,
    format_dates_list,
    format_day_matches,
    format_history_list,
    format_interval_screen,
    format_match_card,
    format_operation_result,
    format_overview,
    format_participant_matches,
    format_playoff_done,
    format_playoff_preview,
    format_publish_confirm,
    format_publish_panel,
    format_publish_result,
    format_publish_rounds,
    format_regular_preview,
    format_reserve_picker,
    format_rounds_list,
    format_schedule_menu,
    format_shift_screen,
    format_start_time_screen,
    format_undo_result,
    format_undo_screen,
    format_upcoming,
    format_waiting_prompt,
)
from config.logging import redact_secrets
from database.league_repositories import LeagueDataError
from publishers.base import METHOD_BOT_API, METHOD_TELETHON
from services.entities import EntityValidationError
from services.league_models import SeasonDraftError, format_date, parse_ru_date
from services.publishing import UnsupportedPublishMethodError
from services.schedule_generator import is_date_blocked
from services.schedule_models import ScheduleError

logger = logging.getLogger(__name__)

SEASONS_PER_PAGE = 8
ROUNDS_PER_PAGE = 7
MATCHES_PER_PAGE = 8
DATES_PER_PAGE = 8
PARTICIPANTS_PER_PAGE = 8
STADIUMS_PER_PAGE = 6
HISTORY_PER_PAGE = 5
PUBLISH_ROUNDS_PER_PAGE = 8

_CALENDAR_PREFIXES = frozenset("vemrsp")


class ScheduleStates(StatesGroup):
    entering = State()
    confirm = State()


def _chat_id(callback: CallbackQuery) -> int:
    if isinstance(callback.message, Message):
        return callback.message.chat.id
    return callback.from_user.id


def _parse_time_input(raw: str) -> time:
    text = raw.strip().replace(".", ":").replace(" ", "")
    parts = text.split(":")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError("Время нужно указать в формате ЧЧ:ММ, например 19:00.")
    hours, minutes = int(parts[0]), int(parts[1])
    try:
        return time(hours, minutes)
    except ValueError as exc:
        raise ValueError("Некорректное время: часы 0–23, минуты 0–59.") from exc


def _pages(total: int, per_page: int) -> int:
    return max(1, (max(0, total) + per_page - 1) // per_page)


def _page_slice(items: list[Any], page: int, per_page: int) -> tuple[list[Any], int]:
    pages = _pages(len(items), per_page)
    page = max(1, min(int(page), pages))
    start = (page - 1) * per_page
    return items[start : start + per_page], page


def _parse_shift_value(value: str) -> tuple[int, date | None]:
    raw = (value or "0").split(",", 1)
    delta = int(raw[0] or "0")
    from_date: date | None = None
    if len(raw) > 1 and raw[1]:
        try:
            from_date = date.fromisoformat(raw[1])
        except ValueError:
            from_date = None
    return delta, from_date


def _parse_calendar_target(target: str) -> tuple[str, list[str]]:
    if not target or target[0] not in _CALENDAR_PREFIXES:
        raise ValueError("Неизвестная цель календаря.")
    return target[0], target[1:].split("x")


async def _store_pending(
    state: FSMContext,
    season_id: int,
    params: dict[str, Any],
    back_callback: str,
) -> str:
    token = token_hex(4) if params.get("op") in ("season_start", "season_start_without_schedule", "swap_times") else ""
    await state.set_state(ScheduleStates.confirm)
    await state.set_data(
        {
            "pending_season_id": season_id,
            "pending_params": params,
            "pending_back": back_callback,
            "pending_token": token,
        }
    )
    return token


async def _show_preview(
    callback: CallbackQuery,
    bot: Bot,
    state: FSMContext,
    preview: Any,
    season_id: int,
    back_callback: str,
) -> None:
    params = preview.extra.get("params") if preview.extra else None
    token = await _store_pending(state, season_id, params, back_callback) if isinstance(params, dict) else ""
    await _edit_or_send(
        callback,
        bot,
        format_change_preview(preview),
        preview_keyboard(
            back_callback=back_callback,
            can_apply=preview.can_apply,
            confirm_callback=ScheduleCB(action="confirm_op", season_id=season_id, value=token).pack(),
        ),
    )


async def _send_preview_message(
    message: Message,
    state: FSMContext,
    preview: Any,
    season_id: int,
    back_callback: str,
) -> None:
    params = preview.extra.get("params") if preview.extra else None
    token = await _store_pending(state, season_id, params, back_callback) if isinstance(params, dict) else ""
    await message.answer(
        format_change_preview(preview),
        reply_markup=preview_keyboard(
            back_callback=back_callback,
            can_apply=preview.can_apply,
            confirm_callback=ScheduleCB(action="confirm_op", season_id=season_id, value=token).pack(),
        ),
        parse_mode="HTML",
    )


# --- Экраны расписания -------------------------------------------------------


async def _show_seasons_menu(
    callback: CallbackQuery, bot: Bot, app: AppContext, page: int = 1
) -> None:
    seasons, _total = await app.seasons.list_page(max(1, page), SEASONS_PER_PAGE)
    await _edit_or_send(
        callback,
        bot,
        format_schedule_menu(seasons),
        schedule_seasons_keyboard(seasons),
    )


async def _show_overview(
    callback: CallbackQuery, bot: Bot, app: AppContext, season_id: int
) -> None:
    season = await app.seasons.get(season_id)
    if season is None:
        await _answer(callback, "Сезон не найден в базе данных.", show_alert=True)
        return
    overview = await app.schedule.overview(season_id)
    undo_entry = await app.schedule.last_undoable(season_id)
    await _edit_or_send(
        callback,
        bot,
        format_overview(season, overview),
        schedule_overview_keyboard(season, overview, can_undo=undo_entry is not None),
    )


async def _show_match(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    match_id: int,
    *,
    edit_menu: bool = False,
) -> None:
    ctx = await app.schedule.get_match_context(match_id)
    if ctx is None:
        await _answer(callback, "Матч не найден в текущем расписании.", show_alert=True)
        return
    match, season = ctx
    title = f"<b>{esc(match.home_label)} — {esc(match.away_label)}</b>"
    where = f" · {esc(match.stadium_name)}" if match.stadium_name else ""
    text = f"{title}\n{match.match_date:%d.%m.%Y} · {match.start_time:%H:%M}{where}\n{esc(match.status_label)}"
    row = await checkin_status(app, match)
    url = None
    blocked = row is not None and row["state"] in {"sent", "sending", "uncertain"}
    if blocked:
        text += "\nОтпись опубликована." if row["state"] == "sent" else "\nОтправка отписи требует проверки."
        if row["message_id"]:
            url = checkin_link(row["channel_id"], row["message_id"])
    markup = match_card_keyboard(
        match, season.id, checkin_url=url,
        can_checkin=not blocked and match.status in {"scheduled", "postponed"}
        and match.kickoff_at > datetime.now(UTC) and season.status == "active"
        and bool(match.home_participant_id and match.away_participant_id),
    )
    if edit_menu:
        if not match.is_editable:
            await _answer(
                callback,
                "Матч защищён: завершённые, ожидающие результата и отменённые матчи "
                "изменять нельзя.",
                show_alert=True,
            )
            await _edit_or_send(
                callback, bot, text, markup
            )
            return
        await _edit_or_send(callback, bot, text, match_edit_keyboard(match))
        return
    await _edit_or_send(callback, bot, text, markup)


async def _show_round(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    season_id: int,
    round_number: int,
) -> None:
    season = await app.seasons.get(season_id)
    if season is None:
        await _answer(callback, "Сезон не найден.", show_alert=True)
        return
    round_record = await app.schedule.get_round(season_id, round_number)
    if round_record is None:
        await _answer(callback, "Тур не найден в текущем расписании.", show_alert=True)
        return
    matches = await app.schedule.matches_for_round(season_id, round_number)
    builder = InlineKeyboardBuilder()
    multiple_dates = len({item.match_date for item in matches}) > 1
    for item in matches:
        day = f"{item.match_date:%d.%m} " if multiple_dates else ""
        builder.button(text=f"{day}{item.start_time:%H:%M} · {item.home_label} — {item.away_label}",
                       callback_data=MatchCB(action="view", match_id=item.id))
    builder.adjust(1)
    rounds = await app.schedule.rounds(season_id)
    numbers = sorted({item.round_number for item in rounds})
    index = numbers.index(round_number)
    nav = []
    for next_index, label in ((index - 1, "◀ Предыдущий"), (index + 1, "Следующий ▶")):
        if 0 <= next_index < len(numbers):
            nav.append(InlineKeyboardButton(text=label, callback_data=ScheduleCB(
                action="round", season_id=season_id, value=str(numbers[next_index]),
            ).pack()))
    if nav:
        builder.row(*nav)
    builder.row(InlineKeyboardButton(text="Опубликовать расписание", callback_data=SchedulePublishCB(
        action="preview", season_id=season_id, round_number=round_number,
    ).pack()))
    builder.row(InlineKeyboardButton(text="Поменять матчи местами", callback_data=ScheduleCB(
        action="swap_rounds", season_id=season_id,
    ).pack()))
    builder.row(InlineKeyboardButton(text="Дополнительно", callback_data=ScheduleCB(
        action="round_more", season_id=season_id, value=str(round_number),
    ).pack()))
    builder.row(InlineKeyboardButton(text="⬅️ Главное меню", callback_data=MenuCB(action="menu").pack()))
    await _edit_or_send(callback, bot, f"<b>{esc(round_record.title)}</b>\n{esc(round_record.date_range_text)}",
                        builder.as_markup())


async def _show_shift_screen(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    season_id: int,
    delta: int,
    from_date: date | None,
) -> None:
    season = await app.seasons.get(season_id)
    if season is None:
        await _answer(callback, "Сезон не найден.", show_alert=True)
        return
    await _edit_or_send(
        callback,
        bot,
        format_shift_screen(season, delta, from_date),
        shift_keyboard(season_id, delta, from_date),
    )


async def _show_schedule_calendar(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    season: Any,
    year: int,
    month: int,
) -> None:
    counts = await app.schedule.calendar_counts(season.id)
    await _edit_or_send(
        callback,
        bot,
        format_calendar_screen(season, year, month, counts),
        schedule_calendar_keyboard(
            cal_target_view(season.id),
            year,
            month,
            back_callback=ScheduleCB(action="open", season_id=season.id).pack(),
            counts=counts,
        ),
    )


async def _resolve_calendar_target(
    app: AppContext, target: str
) -> dict[str, Any]:
    kind, parts = _parse_calendar_target(target)
    if kind == "v":
        season_id = int(parts[0])
        season = await app.seasons.get(season_id)
        if season is None:
            raise LeagueDataError("Сезон не найден.")
        return {"kind": "v", "season": season, "season_id": season_id}
    if kind in ("e", "m"):
        match_id = int(parts[0])
        ctx = await app.schedule.get_match_context(match_id)
        if ctx is None:
            raise LeagueDataError("Матч не найден.")
        match, season = ctx
        is_edit = kind == "e"
        return {
            "kind": kind,
            "match": match,
            "season": season,
            "season_id": match.season_id,
            "title": (
                "Ручное изменение: новая дата матча"
                if is_edit
                else "Перенос матча: новая дата"
            ),
            "current": match.match_date,
            "back_callback": (
                MatchCB(action="edit", match_id=match_id).pack()
                if is_edit
                else MatchCB(action="view", match_id=match_id).pack()
            ),
        }
    if kind == "r":
        season_id, round_number = int(parts[0]), int(parts[1])
        season = await app.seasons.get(season_id)
        round_record = await app.schedule.get_round(season_id, round_number)
        if season is None or round_record is None:
            raise LeagueDataError("Тур не найден.")
        return {
            "kind": "r",
            "season": season,
            "season_id": season_id,
            "round_number": round_number,
            "title": f"Перенос тура «{round_record.title}»: дата старта",
            "current": round_record.first_date,
            "back_callback": ScheduleCB(
                action="round", season_id=season_id, value=str(round_number)
            ).pack(),
        }
    if kind == "s":
        season_id, delta = int(parts[0]), int(parts[1])
        season = await app.seasons.get(season_id)
        if season is None:
            raise LeagueDataError("Сезон не найден.")
        return {
            "kind": "s",
            "season": season,
            "season_id": season_id,
            "delta": delta,
            "title": "Сдвиг сезона: дата начала",
            "current": None,
            "back_callback": ScheduleCB(
                action="shift", season_id=season_id, value=f"{delta},"
            ).pack(),
        }
    if kind == "p":
        season_id, stage_index = int(parts[0]), int(parts[1])
        season = await app.seasons.get(season_id)
        if season is None:
            raise LeagueDataError("Сезон не найден.")
        plan = await app.schedule.playoff_plan(season_id)
        if not (0 <= stage_index < len(plan.bracket.stages)):
            raise LeagueDataError("Стадия плей-офф не найдена.")
        stage = plan.bracket.stages[stage_index]
        return {
            "kind": "p",
            "season": season,
            "season_id": season_id,
            "stage_index": stage_index,
            "stage": stage,
            "title": f"Дата старта стадии «{stage.title}»",
            "current": plan.stage_dates.get(stage.code),
            "back_callback": ScheduleCB(
                action="playoff", season_id=season_id, value="keep"
            ).pack(),
        }
    raise ValueError("Неизвестная цель календаря.")


async def _show_pick_calendar(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    target: str,
    year: int,
    month: int,
) -> None:
    info = await _resolve_calendar_target(app, target)
    await _edit_or_send(
        callback,
        bot,
        format_calendar_pick(
            info.get("title", "Выбор даты"),
            year=year,
            month=month,
            current=info.get("current"),
        ),
        schedule_calendar_keyboard(
            target,
            year,
            month,
            back_callback=info["back_callback"],
        ),
    )


async def _open_pick_calendar(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    target: str,
    *,
    initial: date | None = None,
) -> None:
    try:
        info = await _resolve_calendar_target(app, target)
    except (LeagueDataError, ValueError) as exc:
        await _answer(callback, str(exc), show_alert=True)
        return
    base = initial or info.get("current") or info["season"].start_date or date.today()
    await _show_pick_calendar(callback, bot, app, target, base.year, base.month)


async def _show_playoff(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    state: FSMContext,
    season_id: int,
    *,
    keep_overrides: bool,
) -> None:
    if not keep_overrides:
        await state.clear()
        stored: dict[str, str] = {}
    else:
        data = await state.get_data()
        raw = data.get("poff_dates")
        stored = dict(raw) if isinstance(raw, dict) else {}
    overrides: dict[str, date] = {}
    for code, value in stored.items():
        try:
            overrides[str(code)] = date.fromisoformat(str(value))
        except ValueError:
            continue
    season = await app.seasons.get(season_id)
    if season is None:
        await _answer(callback, "Сезон не найден.", show_alert=True)
        return
    try:
        plan = await app.schedule.playoff_plan(
            season_id, stage_dates=overrides or None
        )
    except (ScheduleError, LeagueDataError) as exc:
        await _answer(callback, str(exc), show_alert=True)
        return
    if keep_overrides:
        valid_codes = {stage.code for stage in plan.bracket.stages}
        data = await state.get_data()
        data["poff_dates"] = {
            code: day.isoformat()
            for code, day in plan.stage_dates.items()
            if code in valid_codes and code in overrides
        }
        await state.set_data(data)
    await _edit_or_send(
        callback,
        bot,
        format_playoff_preview(season, plan, plan.stage_dates),
        playoff_keyboard(
            season_id,
            plan.bracket.stages,
            plan.stage_dates,
            has_existing=plan.has_existing,
        ),
    )


# --- Текстовые подсказки -----------------------------------------------------


async def _prompt_input(
    callback: CallbackQuery,
    bot: Bot,
    state: FSMContext,
    *,
    field: str,
    title: str,
    data: dict[str, Any],
    cancel_callback: str,
) -> None:
    await state.set_state(ScheduleStates.entering)
    await state.set_data({**data, "field": field, "cancel_callback": cancel_callback})
    await _edit_or_send(
        callback,
        bot,
        format_waiting_prompt(field, title),
        prompt_cancel_keyboard(cancel_callback),
    )


def _prompt_cancel_default(data: dict[str, Any]) -> str:
    season_id = data.get("season_id")
    if isinstance(season_id, int):
        return ScheduleCB(action="open", season_id=season_id).pack()
    return MenuCB(action="schedule").pack()


# --- Регистрация обработчиков ------------------------------------------------


async def _swap_result_keyboard(app: AppContext, season_id: int, round_number: int, *, undo_id: int | None = None):
    builder = InlineKeyboardBuilder()
    channel = str(app.routing.current.channel)
    prefix = f"schedule:{season_id}:{round_number}:"
    published = await app.db.fetchone(
        "SELECT 1 FROM publication_delivery WHERE channel_id=? AND state='sent' AND delivery_key GLOB ? LIMIT 1",
        (channel, prefix + "*"),
    )
    if published:
        builder.button(text="Опубликовать обновлённое расписание", callback_data=SchedulePublishCB(
            action="preview", season_id=season_id, round_number=round_number,
        ))
    if undo_id is not None:
        builder.button(text="Отменить обмен", callback_data=ScheduleCB(
            action="undo_preview", season_id=season_id, value=str(undo_id),
        ))
    builder.button(text="⬅️ К туру", callback_data=ScheduleCB(
        action="round", season_id=season_id, value=str(round_number),
    ))
    return builder.adjust(1).as_markup()


def register_schedule_handlers(router: Router) -> None:
    @router.callback_query(ScheduleCB.filter(F.action.in_({"swap_rounds", "swap_pick", "swap_second", "swap_preview"})))
    async def on_swap(
        callback: CallbackQuery, callback_data: ScheduleCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        key = callback_data
        builder = InlineKeyboardBuilder()
        if key.action == "swap_rounds":
            rounds = await app.schedule.rounds(key.season_id)
            items, page = _page_slice(rounds, key.page, 8)
            for item in items:
                builder.button(text=item.title, callback_data=key.model_copy(update={
                    "action": "swap_pick", "value": str(item.round_number),
                }))
            builder.adjust(1)
            for target, label in ((page - 1, "◀ Назад"), (page + 1, "Далее ▶")):
                if 1 <= target <= _pages(len(rounds), 8):
                    builder.button(text=label, callback_data=key.model_copy(update={"page": target}))
            builder.button(text="⬅️ К расписанию", callback_data=MenuCB(action="schedule"))
            title = "Выберите тур" if rounds else "Сначала создайте расписание."
        else:
            values = key.value.split("~")
            count = {"swap_pick": 1, "swap_second": 2, "swap_preview": 3}[key.action]
            if len(values) != count or not all(item.isdecimal() for item in values):
                await _answer(callback, "Выберите тур и матчи заново.", show_alert=True)
                return
            round_number = int(values[0])
            first_id = int(values[1]) if count > 1 else None
            matches = await app.schedule.matches_for_round(key.season_id, round_number)
            now = datetime.now(UTC)
            choices = [item for item in matches if item.is_editable and item.kickoff_at > now]
            ids = {item.id for item in choices}
            if len(ids) < 2 or (first_id is not None and first_id not in ids):
                await _answer(callback, "Нужны два ещё не начавшихся матча одного тура.", show_alert=True)
                return
            if key.action == "swap_preview":
                second_id = int(values[2])
                if second_id not in ids or second_id == first_id:
                    await _answer(callback, "Выберите другой матч этого тура.", show_alert=True)
                    return
                try:
                    preview = await app.schedule.preview_operation(
                        key.season_id, {"op": "swap_times", "first_id": first_id, "second_id": second_id},
                    )
                except (ScheduleError, LeagueDataError, ValueError) as exc:
                    await _answer(callback, str(exc)[:180], show_alert=True)
                    return
                back = ScheduleCB(action="round", season_id=key.season_id, value=str(round_number))
                if preview.can_apply:
                    token = await _store_pending(state, key.season_id, preview.extra["params"], back.pack())
                    builder.button(text="✅ Подтвердить", callback_data=ScheduleCB(
                        action="confirm_op", season_id=key.season_id, value=token,
                    ))
                builder.button(text="❌ Отмена", callback_data=back)
                await _answer(callback)
                await _edit_or_send(callback, bot, format_change_preview(preview), builder.adjust(1).as_markup())
                return
            for match in choices:
                if match.id == first_id:
                    continue
                builder.button(
                    text=f"{match.match_date:%d.%m} {match.start_time:%H:%M} · {match.home_label} — {match.away_label}",
                    callback_data=key.model_copy(update={
                        "action": "swap_preview" if first_id else "swap_second",
                        "value": f"{key.value}~{match.id}",
                    }),
                )
            builder.button(text="⬅️ Назад", callback_data=ScheduleCB(
                action="swap_pick" if first_id else "swap_rounds", season_id=key.season_id,
                page=key.page, value=str(round_number) if first_id else "",
            ))
            title = "Выберите второй матч" if first_id else "Выберите первый матч"
        await _answer(callback)
        await _edit_or_send(callback, bot, f"<b>{title}</b>", builder.adjust(1).as_markup())


    # --- Вход в раздел -------------------------------------------------------

    @router.callback_query(MenuCB.filter(F.action == "schedule"))
    async def on_schedule_menu(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        season = await app.seasons.active()
        if season is None:
            await _show_seasons_menu(callback, bot, app, 1)
        elif (number := (await current_fixtures(app, season.id))[0]) is not None:
            await _show_round(callback, bot, app, season.id, number)
        else:
            await _show_overview(callback, bot, app, season.id)

    @router.callback_query(ScheduleCB.filter(F.action == "menu"))
    async def on_schedule_seasons(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_seasons_menu(callback, bot, app, callback_data.page)

    @router.callback_query(ScheduleCB.filter(F.action == "open"))
    async def on_schedule_open(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_overview(callback, bot, app, callback_data.season_id)

    # --- Генерация регулярного этапа ----------------------------------------

    @router.callback_query(ScheduleCB.filter(F.action == "gen_preview"))
    async def on_gen_preview(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        current = await app.schedule.get_current_version(season.id)
        try:
            plan = await app.schedule.preview_regular(season.id)
        except (ScheduleError, LeagueDataError, ValueError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            await _show_overview(callback, bot, app, season.id)
            return
        await _answer(callback)
        await _edit_or_send(
            callback,
            bot,
            format_regular_preview(season, plan, current),
            gen_preview_keyboard(season.id),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "gen_confirm"))
    async def on_gen_confirm(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        try:
            version = await app.schedule.generate_regular(
                callback_data.season_id, actor_id=callback.from_user.id
            )
        except (ScheduleError, LeagueDataError, ValueError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            await _show_overview(callback, bot, app, callback_data.season_id)
            return
        await _answer(callback, f"Расписание сгенерировано: v{version.version}")
        await _show_overview(callback, bot, app, callback_data.season_id)

    # --- Просмотр расписания ------------------------------------------------

    @router.callback_query(ScheduleCB.filter(F.action == "rounds"))
    async def on_rounds(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        rounds = await app.schedule.rounds(season.id)
        page_rounds, page = _page_slice(rounds, callback_data.page, ROUNDS_PER_PAGE)
        pages = _pages(len(rounds), ROUNDS_PER_PAGE)
        await _edit_or_send(
            callback,
            bot,
            format_rounds_list(page_rounds, page, ROUNDS_PER_PAGE, len(rounds)),
            rounds_keyboard(season.id, page_rounds, page, pages),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "round_more"))
    async def on_round_more(
        callback: CallbackQuery, callback_data: ScheduleCB, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        if not callback_data.value.isdecimal():
            await _answer(callback, "Некорректный тур.", show_alert=True)
            return
        season, number = callback_data.season_id, int(callback_data.value)
        matches = await app.schedule.matches_for_round(season, number)
        builder = InlineKeyboardBuilder()
        if any(match.is_editable for match in matches):
            for label, action in (("Перенести тур", "round_move"), ("На резервный день", "round_reserve")):
                builder.button(text=label, callback_data=ScheduleCB(action=action, season_id=season, value=str(number)))
        builder.button(text="Календарь и управление расписанием", callback_data=ScheduleCB(action="open", season_id=season))
        builder.button(text="⬅️ Назад", callback_data=ScheduleCB(action="round", season_id=season, value=str(number)))
        await _answer(callback)
        await _edit_or_send(callback, bot, "<b>Дополнительно</b>", builder.adjust(1).as_markup())

    @router.callback_query(ScheduleCB.filter(F.action == "round"))
    async def on_round(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        try:
            round_number = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректный номер тура.", show_alert=True)
            return
        await _show_round(
            callback, bot, app, callback_data.season_id, round_number
        )

    @router.callback_query(ScheduleCB.filter(F.action == "all"))
    async def on_all_matches(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        matches = await app.schedule.list_matches(season.id)
        page_matches, page = _page_slice(matches, callback_data.page, MATCHES_PER_PAGE)
        pages = _pages(len(matches), MATCHES_PER_PAGE)
        await _edit_or_send(
            callback,
            bot,
            format_all_matches_screen(
                season, page_matches, page, MATCHES_PER_PAGE, len(matches)
            ),
            all_matches_keyboard(season.id, page_matches, page, pages),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "dates"))
    async def on_dates(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        counts = await app.schedule.calendar_counts(season.id)
        dates = sorted(counts)
        page_dates, page = _page_slice(dates, callback_data.page, DATES_PER_PAGE)
        pages = _pages(len(dates), DATES_PER_PAGE)
        await _edit_or_send(
            callback,
            bot,
            format_dates_list(season, counts, page_dates, page, pages, len(dates)),
            dates_keyboard(season.id, page_dates, page, pages),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "day"))
    async def on_day(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        try:
            day = date.fromisoformat(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректная дата.", show_alert=True)
            return
        matches = await app.schedule.matches_for_date(callback_data.season_id, day)
        await _answer(callback)
        await _edit_or_send(
            callback,
            bot,
            format_day_matches(day, matches),
            day_matches_keyboard(callback_data.season_id, day, matches),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "calendar"))
    async def on_schedule_calendar(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        base = season.start_date or date.today()
        if len(callback_data.value) == 7 and callback_data.value[4] == "-":
            with contextlib.suppress(ValueError):
                base = date.fromisoformat(callback_data.value + "-01")
        await _answer(callback)
        await _show_schedule_calendar(
            callback, bot, app, season, base.year, base.month
        )

    @router.callback_query(ScheduleCB.filter(F.action == "clubs"))
    async def on_clubs(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        participants, total = await app.seasons.list_participants(
            callback_data.season_id,
            page=callback_data.page,
            per_page=PARTICIPANTS_PER_PAGE,
        )
        pages = _pages(total, PARTICIPANTS_PER_PAGE)
        page = max(1, min(callback_data.page, pages))
        await _edit_or_send(
            callback,
            bot,
            format_club_picker(participants, page, total),
            club_picker_keyboard(callback_data.season_id, participants, page, pages),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "club_matches"))
    async def on_club_matches(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        try:
            participant_id = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректный участник.", show_alert=True)
            return
        participant = await app.seasons.get_participant(participant_id)
        if participant is None:
            await _answer(callback, "Участник не найден.", show_alert=True)
            return
        matches = await app.schedule.matches_for_participant(
            callback_data.season_id, participant_id
        )
        page_matches, page = _page_slice(matches, callback_data.page, MATCHES_PER_PAGE)
        pages = _pages(len(matches), MATCHES_PER_PAGE)
        await _edit_or_send(
            callback,
            bot,
            format_participant_matches(
                participant, page_matches, page, MATCHES_PER_PAGE, len(matches)
            ),
            participant_matches_keyboard(
                callback_data.season_id, participant_id, page_matches, page, pages
            ),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "upcoming"))
    async def on_upcoming(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        matches = await app.schedule.upcoming_matches(
            callback_data.season_id, limit=15
        )
        await _edit_or_send(
            callback,
            bot,
            format_upcoming(matches),
            upcoming_keyboard(callback_data.season_id, matches),
        )

    # --- История и отмена ----------------------------------------------------

    @router.callback_query(ScheduleCB.filter(F.action == "history"))
    async def on_history(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        entries, total = await app.schedule.history(
            season.id, page=callback_data.page, per_page=HISTORY_PER_PAGE
        )
        pages = _pages(total, HISTORY_PER_PAGE)
        page = max(1, min(callback_data.page, pages))
        await _edit_or_send(
            callback,
            bot,
            format_history_list(entries, page, total, HISTORY_PER_PAGE, season),
            history_keyboard(season.id, page, pages),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "undo_preview"))
    async def on_undo_preview(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        try:
            entry, problem = await app.schedule.undo_preview(callback_data.season_id)
        except (ScheduleError, LeagueDataError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        if callback_data.value and (entry is None or callback_data.value != str(entry.id)):
            await _answer(callback, "После обмена появились другие изменения. Откройте историю.", show_alert=True)
            return
        if entry is None:
            await _edit_or_send(
                callback,
                bot,
                "↩️ <b>Отмена последнего изменения расписания</b>\n\n"
                + esc(problem or "Нет доступного изменения для отмены."),
                result_keyboard(callback_data.season_id),
            )
            return
        await _edit_or_send(
            callback,
            bot,
            format_undo_screen(entry, problem),
            undo_keyboard(
                callback_data.season_id,
                entry.id,
                available=not problem and entry.undoable and not entry.is_undone,
            ),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "undo_confirm"))
    async def on_undo_confirm(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        try:
            history_id = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректная запись истории.", show_alert=True)
            return
        try:
            async with app.automation.dispatch_lock:
                entry = await app.schedule.undo_last(
                    callback_data.season_id, actor_id=callback.from_user.id, history_id=history_id,
                )
            app.automation.wake.set()
        except (ScheduleError, LeagueDataError, ValueError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            await _show_overview(callback, bot, app, callback_data.season_id)
            return
        await _answer(callback, "Изменение расписания отменено")
        original = await app.schedule.history_entry(history_id)
        if original and original.action == "match_times_swapped":
            markup = await _swap_result_keyboard(app, original.season_id, original.changes[0]["round_number"])
            await _edit_or_send(callback, bot, format_undo_result(entry), markup)
            return
        await _edit_or_send(
            callback,
            bot,
            format_undo_result(entry),
            result_keyboard(callback_data.season_id),
        )

    # --- Операции со всем сезоном -------------------------------------------

    @router.callback_query(ScheduleCB.filter(F.action == "ops"))
    async def on_ops(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        await _edit_or_send(
            callback,
            bot,
            "🛠 <b>Операции с расписанием</b>\n\n"
            "Перенос матча или тура — из карточки матча или тура. Здесь доступны "
            "массовые операции: сдвиг оставшейся части сезона, изменение интервала "
            "между матчами и времени начала игрового дня. Перед применением "
            "показываются старые и новые даты, число матчей и конфликты.",
            ops_keyboard(season.id),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "shift"))
    async def on_shift(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        try:
            delta, from_date = _parse_shift_value(callback_data.value)
        except ValueError:
            delta, from_date = 0, None
        await _show_shift_screen(
            callback, bot, app, callback_data.season_id, delta, from_date
        )

    @router.callback_query(ScheduleCB.filter(F.action == "shift_from"))
    async def on_shift_from(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        try:
            delta, initial = _parse_shift_value(callback_data.value)
        except ValueError:
            delta, initial = 0, None
        target = cal_target_shift(callback_data.season_id, delta)
        await _open_pick_calendar(callback, bot, app, target, initial=initial)

    @router.callback_query(ScheduleCB.filter(F.action == "shift_preview"))
    async def on_shift_preview(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        try:
            delta, from_date = _parse_shift_value(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректный сдвиг.", show_alert=True)
            return
        back = ScheduleCB(
            action="shift",
            season_id=callback_data.season_id,
            value=f"{delta},{from_date.isoformat() if from_date else ''}",
        ).pack()
        try:
            preview = await app.schedule.preview_shift_season(
                callback_data.season_id, delta, from_date=from_date
            )
        except (ScheduleError, LeagueDataError, ValueError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(callback)
        await _show_preview(callback, bot, state, preview, callback_data.season_id, back)

    @router.callback_query(ScheduleCB.filter(F.action == "shift_input"))
    async def on_shift_input(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        from_date = callback_data.value or None
        await _answer(callback)
        await _prompt_input(
            callback,
            bot,
            state,
            field="shift_delta",
            title="Сдвиг сезона: введите число игровых дней (например, 7 или -3)",
            data={"season_id": callback_data.season_id, "from_date": from_date},
            cancel_callback=ScheduleCB(
                action="ops", season_id=callback_data.season_id
            ).pack(),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "season_start_input"))
    async def on_season_start_input(
        callback: CallbackQuery, callback_data: ScheduleCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        season = await app.seasons.get(callback_data.season_id)
        if season is None or season.status not in ("draft", "active"):
            await _answer(callback, "Изменить дату этого сезона нельзя.", show_alert=True)
            return
        await _answer(callback)
        await _prompt_input(
            callback, bot, state, field="season_start_date",
            title=f"Текущая дата — {format_date(season.start_date)}. Введите новую дату в формате ДД.ММ.ГГГГ.",
            data={"season_id": season.id},
            cancel_callback=SeasonCB(action="view", season_id=season.id).pack(),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "interval"))
    async def on_interval(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        await _edit_or_send(
            callback,
            bot,
            format_interval_screen(season),
            interval_keyboard(season.id),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "interval_preview"))
    async def on_interval_preview(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        try:
            value = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректный интервал.", show_alert=True)
            return
        back = ScheduleCB(
            action="interval", season_id=callback_data.season_id
        ).pack()
        try:
            preview = await app.schedule.preview_change_interval(
                callback_data.season_id, value
            )
        except (ScheduleError, LeagueDataError, ValueError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(callback)
        await _show_preview(callback, bot, state, preview, callback_data.season_id, back)

    @router.callback_query(ScheduleCB.filter(F.action == "interval_input"))
    async def on_interval_input(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        await _prompt_input(
            callback,
            bot,
            state,
            field="interval",
            title="Интервал между матчами в минутах (от 5 до 720)",
            data={"season_id": callback_data.season_id},
            cancel_callback=ScheduleCB(
                action="interval", season_id=callback_data.season_id
            ).pack(),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "start_time"))
    async def on_start_time(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        season = await app.seasons.get(callback_data.season_id)
        if season is None:
            await _answer(callback, "Сезон не найден.", show_alert=True)
            return
        await _edit_or_send(
            callback,
            bot,
            format_start_time_screen(season),
            start_time_keyboard(season.id),
        )

    @router.callback_query(ScheduleCB.filter(F.action == "start_time_preview"))
    async def on_start_time_preview(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        raw = callback_data.value
        try:
            if len(raw) == 4 and raw.isdigit():
                parsed = time(int(raw[:2]), int(raw[2:]))
            else:
                parsed = _parse_time_input(raw)
        except ValueError:
            await _answer(callback, "Некорректное время.", show_alert=True)
            return
        back = ScheduleCB(
            action="start_time", season_id=callback_data.season_id
        ).pack()
        try:
            preview = await app.schedule.preview_change_day_start(
                callback_data.season_id, parsed
            )
        except (ScheduleError, LeagueDataError, ValueError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(callback)
        await _show_preview(callback, state=state, bot=bot, preview=preview, season_id=callback_data.season_id, back_callback=back)

    @router.callback_query(ScheduleCB.filter(F.action == "start_time_input"))
    async def on_start_time_input(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        await _prompt_input(
            callback,
            bot,
            state,
            field="start_time",
            title="Время начала игрового дня в формате ЧЧ:ММ (например, 19:00)",
            data={"season_id": callback_data.season_id},
            cancel_callback=ScheduleCB(
                action="start_time", season_id=callback_data.season_id
            ).pack(),
        )

    # --- Переносы тура -------------------------------------------------------

    @router.callback_query(ScheduleCB.filter(F.action == "round_move"))
    async def on_round_move(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        try:
            round_number = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректный тур.", show_alert=True)
            return
        target = cal_target_round(callback_data.season_id, round_number)
        await _open_pick_calendar(callback, bot, app, target)

    @router.callback_query(ScheduleCB.filter(F.action == "round_reserve"))
    async def on_round_reserve(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        try:
            round_number = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректный тур.", show_alert=True)
            return
        version = await app.schedule.get_current_version(callback_data.season_id)
        if version is None:
            await _answer(callback, "У сезона нет расписания.", show_alert=True)
            return
        await _edit_or_send(
            callback,
            bot,
            format_reserve_picker(
                f"тур #{round_number}", version.reserve_dates
            ),
            reserve_dates_keyboard(
                callback_data.season_id,
                target_id=-round_number,
                reserve_dates=version.reserve_dates,
                back_callback=ScheduleCB(
                    action="round",
                    season_id=callback_data.season_id,
                    value=str(round_number),
                ).pack(),
            ),
        )

    # --- Резервные дни (матч и тур) -----------------------------------------

    @router.callback_query(MoveCB.filter(F.action == "reserve_preview"))
    async def on_reserve_preview(
        callback: CallbackQuery,
        callback_data: MoveCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        try:
            reserve_date = date.fromisoformat(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректная резервная дата.", show_alert=True)
            return
        params: dict[str, Any] = {
            "op": "reserve",
            "reserve_date": reserve_date.isoformat(),
        }
        if callback_data.target_id > 0:
            params["match_id"] = callback_data.target_id
            back = MatchCB(action="view", match_id=callback_data.target_id).pack()
        else:
            round_number = -callback_data.target_id
            params["round_number"] = round_number
            back = ScheduleCB(
                action="round",
                season_id=callback_data.season_id,
                value=str(round_number),
            ).pack()
        try:
            preview = await app.schedule.preview_operation(
                callback_data.season_id, params
            )
        except (ScheduleError, LeagueDataError, ValueError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(callback)
        await _show_preview(callback, bot, state, preview, callback_data.season_id, back)

    # --- Календарь -----------------------------------------------------------

    @router.callback_query(CalendarCB.filter())
    async def on_schedule_calendar_action(
        callback: CallbackQuery,
        callback_data: CalendarCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        target = callback_data.target
        if not target or target[0] not in _CALENDAR_PREFIXES:
            await _answer(callback)
            return
        action = callback_data.action
        min_year, max_year = 2000, 2100
        year = int(callback_data.year or date.today().year)
        month = int(callback_data.month or date.today().month)
        year = max(min_year, min(max_year, year))
        month = max(1, min(12, month))

        def shift(delta_months: int) -> tuple[int, int]:
            index = year * 12 + (month - 1) + delta_months
            return index // 12, index % 12 + 1

        if action in ("year_prev", "year_next", "month_prev", "month_next"):
            delta = {
                "year_prev": -12,
                "year_next": 12,
                "month_prev": -1,
                "month_next": 1,
            }[action]
            year, month = shift(delta)
            if year < min_year or year > max_year:
                await _answer(callback)
                return
            await _answer(callback)
            try:
                if target[0] == "v":
                    info = await _resolve_calendar_target(app, target)
                    await _show_schedule_calendar(
                        callback, bot, app, info["season"], year, month
                    )
                else:
                    await _show_pick_calendar(callback, bot, app, target, year, month)
            except (LeagueDataError, ValueError) as exc:
                await _answer(callback, str(exc), show_alert=True)
            return

        if action == "noop":
            await _answer(callback)
            return

        if action == "back":
            await _answer(callback)
            await _calendar_back(callback, bot, app, state, target)
            return

        if action != "day":
            await _answer(callback)
            return

        try:
            chosen = date(year, month, callback_data.day)
        except ValueError:
            await _answer(callback, "Некорректная дата.", show_alert=True)
            return

        try:
            kind, parts = _parse_calendar_target(target)
        except ValueError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return

        if kind == "v":
            season_id = int(parts[0])
            matches = await app.schedule.matches_for_date(season_id, chosen)
            await _answer(callback)
            await _edit_or_send(
                callback,
                bot,
                format_day_matches(chosen, matches),
                day_matches_keyboard(season_id, chosen, matches),
            )
            return

        if kind == "e":
            match_id = int(parts[0])
            ctx = await app.schedule.get_match_context(match_id)
            if ctx is None:
                await _answer(callback, "Матч не найден.", show_alert=True)
                return
            match, _season = ctx
            back = MatchCB(action="edit", match_id=match_id).pack()
            try:
                preview = await app.schedule.preview_edit_match(
                    match.season_id, match_id, match_date=chosen
                )
            except (ScheduleError, LeagueDataError, ValueError) as exc:
                await _answer(callback, str(exc), show_alert=True)
                return
            await _answer(callback)
            await _show_preview(callback, bot, state, preview, match.season_id, back)
            return

        if kind == "m":
            match_id = int(parts[0])
            ctx = await app.schedule.get_match_context(match_id)
            if ctx is None:
                await _answer(callback, "Матч не найден.", show_alert=True)
                return
            match, _season = ctx
            back = MatchCB(action="view", match_id=match_id).pack()
            params = {
                "op": "postpone_match",
                "match_id": match_id,
                "new_date": chosen.isoformat(),
            }
            try:
                preview = await app.schedule.preview_operation(match.season_id, params)
            except (ScheduleError, LeagueDataError, ValueError) as exc:
                await _answer(callback, str(exc), show_alert=True)
                return
            await _answer(callback)
            await _show_preview(callback, bot, state, preview, match.season_id, back)
            return

        if kind == "r":
            season_id, round_number = int(parts[0]), int(parts[1])
            back = ScheduleCB(
                action="round", season_id=season_id, value=str(round_number)
            ).pack()
            try:
                preview = await app.schedule.preview_postpone_round(
                    season_id, round_number, chosen
                )
            except (ScheduleError, LeagueDataError, ValueError) as exc:
                await _answer(callback, str(exc), show_alert=True)
                return
            await _answer(callback)
            await _show_preview(callback, bot, state, preview, season_id, back)
            return

        if kind == "s":
            season_id, delta = int(parts[0]), int(parts[1])
            await state.clear()
            await _answer(callback)
            await _show_shift_screen(callback, bot, app, season_id, delta, chosen)
            return

        if kind == "p":
            season_id, stage_index = int(parts[0]), int(parts[1])
            season = await app.seasons.get(season_id)
            if season is None:
                await _answer(callback, "Сезон не найден.", show_alert=True)
                return
            try:
                plan = await app.schedule.playoff_plan(season_id)
            except (ScheduleError, LeagueDataError) as exc:
                await _answer(callback, str(exc), show_alert=True)
                return
            if not (0 <= stage_index < len(plan.bracket.stages)):
                await _answer(callback, "Стадия не найдена.", show_alert=True)
                return
            stage = plan.bracket.stages[stage_index]
            blocked_reason = is_date_blocked(chosen, plan.settings)
            if blocked_reason:
                await _answer(
                    callback,
                    f"Дата {format_date(chosen)} не подходит: {blocked_reason}.",
                    show_alert=True,
                )
                await _show_pick_calendar(
                    callback, bot, app, target, chosen.year, chosen.month
                )
                return
            data = await state.get_data()
            stored = data.get("poff_dates")
            poff_dates = dict(stored) if isinstance(stored, dict) else {}
            poff_dates[stage.code] = chosen.isoformat()
            data["poff_dates"] = poff_dates
            await state.set_state(None)
            await state.set_data(data)
            await _answer(callback, f"{stage.title}: {format_date(chosen)}")
            await _show_playoff(
                callback, bot, app, state, season_id, keep_overrides=True
            )
            return

    # --- Карточка матча ------------------------------------------------------

    @router.callback_query(MatchCB.filter(F.action == "view"))
    async def on_match_view(
        callback: CallbackQuery,
        callback_data: MatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_match(callback, bot, app, callback_data.match_id)

    @router.callback_query(MatchCB.filter(F.action == "more"))
    async def on_match_more(
        callback: CallbackQuery, callback_data: MatchCB, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        builder = InlineKeyboardBuilder()
        for label, action in (("Изменить матч", "edit"), ("На резервный день", "reserve"), ("⬅️ Назад", "view")):
            builder.button(text=label, callback_data=MatchCB(action=action, match_id=callback_data.match_id))
        await _answer(callback)
        await _edit_or_send(callback, bot, "<b>Дополнительно</b>", builder.adjust(1).as_markup())

    @router.callback_query(MatchCB.filter(F.action == "edit"))
    async def on_match_edit(
        callback: CallbackQuery,
        callback_data: MatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _show_match(callback, bot, app, callback_data.match_id, edit_menu=True)

    @router.callback_query(MatchCB.filter(F.action == "edit_date"))
    async def on_match_edit_date(
        callback: CallbackQuery,
        callback_data: MatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await _answer(callback)
        await _open_pick_calendar(
            callback, bot, app, cal_target_edit(callback_data.match_id)
        )

    @router.callback_query(MatchCB.filter(F.action == "edit_time"))
    async def on_match_edit_time(
        callback: CallbackQuery,
        callback_data: MatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        ctx = await app.schedule.get_match_context(callback_data.match_id)
        if ctx is None:
            await _answer(callback, "Матч не найден.", show_alert=True)
            return
        match, _season = ctx
        if not match.is_editable:
            await _answer(
                callback,
                "Матч защищён: изменять завершённые, ожидающие результата и отменённые "
                "матчи нельзя.",
                show_alert=True,
            )
            return
        await _answer(callback)
        await _prompt_input(
            callback,
            bot,
            state,
            field="match_time",
            title="Новое время матча в формате ЧЧ:ММ (например, 19:30)",
            data={"season_id": match.season_id, "match_id": match.id},
            cancel_callback=MatchCB(action="edit", match_id=match.id).pack(),
        )

    @router.callback_query(MatchCB.filter(F.action == "edit_stadium"))
    async def on_match_edit_stadium(
        callback: CallbackQuery,
        callback_data: MatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        ctx = await app.schedule.get_match_context(callback_data.match_id)
        if ctx is None:
            await _answer(callback, "Матч не найден.", show_alert=True)
            return
        match, season = ctx
        if not match.is_editable:
            await _answer(
                callback,
                "Матч защищён: изменять его нельзя.",
                show_alert=True,
            )
            return
        stadiums, total = await app.stadiums.list_page(
            callback_data.page, STADIUMS_PER_PAGE
        )
        pages = _pages(total, STADIUMS_PER_PAGE)
        page = max(1, min(callback_data.page, pages))
        await _answer(callback)
        await _edit_or_send(
            callback,
            bot,
            format_match_card(match, season)
            + "\n\n🏟 <b>Выберите новый стадион</b> (или «Без стадиона»):",
            stadium_picker_keyboard(match.id, stadiums, page, pages),
        )

    @router.callback_query(MatchCB.filter(F.action == "edit_stadium_pick"))
    async def on_match_edit_stadium_pick(
        callback: CallbackQuery,
        callback_data: MatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        ctx = await app.schedule.get_match_context(callback_data.match_id)
        if ctx is None:
            await _answer(callback, "Матч не найден.", show_alert=True)
            return
        match, _season = ctx
        if callback_data.value == "0":
            stadium_id: int | None = None
            stadium_name = ""
        else:
            try:
                stadium_id = int(callback_data.value)
            except ValueError:
                await _answer(callback, "Некорректный стадион.", show_alert=True)
                return
            stadium = await app.stadiums.get(stadium_id)
            if stadium is None:
                await _answer(callback, "Стадион не найден.", show_alert=True)
                return
            stadium_name = stadium.name
        params = {
            "op": "edit",
            "match_id": match.id,
            "stadium_id": stadium_id,
            "stadium_name": stadium_name,
        }
        try:
            preview = await app.schedule.preview_operation(match.season_id, params)
        except (ScheduleError, LeagueDataError, ValueError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await _answer(callback)
        await _show_preview(
            callback,
            bot,
            state,
            preview,
            match.season_id,
            MatchCB(action="view", match_id=match.id).pack(),
        )

    @router.callback_query(MatchCB.filter(F.action == "postpone"))
    async def on_match_postpone(
        callback: CallbackQuery,
        callback_data: MatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        ctx = await app.schedule.get_match_context(callback_data.match_id)
        if ctx is None:
            await _answer(callback, "Матч не найден.", show_alert=True)
            return
        match, _season = ctx
        if not match.is_editable:
            await _answer(
                callback,
                "Матч защищён: переносить завершённые, ожидающие результата и "
                "отменённые матчи нельзя.",
                show_alert=True,
            )
            return
        await _answer(callback)
        await _open_pick_calendar(
            callback, bot, app, cal_target_move(match.id)
        )

    @router.callback_query(MatchCB.filter(F.action == "reserve"))
    async def on_match_reserve(
        callback: CallbackQuery,
        callback_data: MatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        ctx = await app.schedule.get_match_context(callback_data.match_id)
        if ctx is None:
            await _answer(callback, "Матч не найден.", show_alert=True)
            return
        match, _season = ctx
        if not match.is_editable:
            await _answer(callback, "Матч защищён: переносить его нельзя.", show_alert=True)
            return
        version = await app.schedule.get_current_version(match.season_id)
        if version is None:
            await _answer(callback, "У сезона нет расписания.", show_alert=True)
            return
        await _answer(callback)
        await _edit_or_send(
            callback,
            bot,
            format_reserve_picker(
                f"матч #{match.id} ({match.home_label} — {match.away_label})",
                version.reserve_dates,
            ),
            reserve_dates_keyboard(
                match.season_id,
                target_id=match.id,
                reserve_dates=version.reserve_dates,
                back_callback=MatchCB(action="view", match_id=match.id).pack(),
            ),
        )

    # --- Плей-офф ------------------------------------------------------------

    @router.callback_query(ScheduleCB.filter(F.action == "playoff"))
    async def on_playoff(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        keep = callback_data.value == "keep"
        await _answer(callback)
        await _show_playoff(
            callback, bot, app, state, callback_data.season_id, keep_overrides=keep
        )

    @router.callback_query(PlayoffCB.filter(F.action == "pick_date"))
    async def on_playoff_pick_date(
        callback: CallbackQuery,
        callback_data: PlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        try:
            stage_index = int(callback_data.value)
        except ValueError:
            await _answer(callback, "Некорректная стадия.", show_alert=True)
            return
        await _answer(callback)
        target = cal_target_playoff(callback_data.season_id, stage_index)
        await _open_pick_calendar(callback, bot, app, target)

    @router.callback_query(PlayoffCB.filter(F.action == "confirm"))
    async def on_playoff_confirm(
        callback: CallbackQuery,
        callback_data: PlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        stored = data.get("poff_dates")
        overrides: dict[str, date] = {}
        if isinstance(stored, dict):
            for code, raw in stored.items():
                try:
                    overrides[str(code)] = date.fromisoformat(str(raw))
                except ValueError:
                    continue
        try:
            plan = await app.schedule.playoff_plan(
                callback_data.season_id, stage_dates=overrides or None
            )
            await app.schedule.generate_playoff(
                callback_data.season_id,
                plan.stage_dates,
                actor_id=callback.from_user.id,
            )
        except (ScheduleError, LeagueDataError, ValueError) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await state.clear()
        await _answer(callback, "Плей-офф сгенерирован")
        overview = await app.schedule.overview(callback_data.season_id)
        await _edit_or_send(
            callback,
            bot,
            format_playoff_done(overview),
            playoff_done_keyboard(callback_data.season_id),
        )

    # --- Публикация расписания тура -----------------------------------------

    @router.callback_query(ScheduleCB.filter(F.action == "publish_rounds"))
    async def on_publish_rounds(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        rounds = await app.schedule.rounds(callback_data.season_id)
        page_rounds, page = _page_slice(rounds, callback_data.page, PUBLISH_ROUNDS_PER_PAGE)
        pages = _pages(len(rounds), PUBLISH_ROUNDS_PER_PAGE)
        await _edit_or_send(
            callback,
            bot,
            format_publish_rounds(page_rounds, page, len(rounds), PUBLISH_ROUNDS_PER_PAGE),
            publish_rounds_keyboard(
                callback_data.season_id, page_rounds, page, pages
            ),
        )

    publish_lock = asyncio.Lock()

    async def _build_round_message(app: AppContext, bot: Bot, key: SchedulePublishCB):
        season = await app.seasons.get(key.season_id)
        round_record = await app.schedule.get_round(key.season_id, key.round_number)
        if season is None or round_record is None:
            raise ValueError("Тур или стадия не найдены.")
        matches = await app.schedule.matches_for_round(key.season_id, key.round_number)
        if not matches:
            raise ValueError("В туре нет матчей для публикации.")
        parts, banner = await styled_schedule(app, bot, season, round_record, matches)
        return season, round_record, matches, parts, banner

    def snapshot(key: SchedulePublishCB, parts, banner) -> list:
        image_hash = hashlib.sha256(banner.content).hexdigest() if banner else None
        return [key.season_id, key.round_number, [[item.text, item.entities_json()] for item in parts], image_hash]

    @router.callback_query(SchedulePublishCB.filter(F.action.in_({"preview", "method", "confirm"})))
    async def on_schedule_publication(
        callback: CallbackQuery, callback_data: SchedulePublishCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        key = callback_data
        destination = app.routing.current
        try:
            await app.routing.authorize(destination.token, key.season_id)
            season, round_record, matches, parts, banner = await _build_round_message(app, bot, key)
        except (ScheduleError, LeagueDataError, OSError, ValueError) as exc:
            detail = redact_secrets(str(exc), app.settings.secret_values())
            await _answer(callback, detail[:180], show_alert=True)
            return
        current = [destination.token, *snapshot(key, parts, banner)]
        if key.action == "preview":
            await state.clear()
            await _answer(callback)
            warnings: list[str] = []
            for part in parts:
                outcome = await send_native_preview(
                    bot, _chat_id(callback), part, app.settings.secret_values(), banner=banner,
                )
                if outcome.warning and outcome.warning not in warnings:
                    warnings.append(outcome.warning)
                if not outcome.native_sent:
                    await bot.send_message(_chat_id(callback), outcome.warning or "Предпросмотр недоступен.")
                    return
            await state.set_data({"schedule_preview": current})
            note = " ".join(warnings) or None
            panel = format_publish_panel(
                season, round_record, matches,
                premium_count=sum(len(item.custom_emoji_ids) for item in parts),
                formatting_count=sum(len(item.formatting_entities) for item in parts),
                preview_note=note,
            )
            if len(parts) > 1:
                panel += f"\n\nРасписание будет опубликовано частями. Публикаций: <b>{len(parts)}</b>."
            await _edit_or_send(
                callback, bot, panel,
                publish_method_keyboard(season.id, round_record.round_number, media=bool(banner)),
            )
            return

        methods = (METHOD_TELETHON,) if banner else (METHOD_BOT_API, METHOD_TELETHON)
        if key.method not in methods:
            await _answer(callback, "Выберите доступный способ публикации.", show_alert=True)
            return
        async with publish_lock:
            data = await state.get_data()
            if data.get("schedule_preview") != current or (
                key.action == "confirm" and data.get("schedule_method") != key.method
            ):
                await _answer(callback, "Откройте свежий предпросмотр расписания.", show_alert=True)
                return
            if key.action == "method":
                await state.update_data(schedule_method=key.method)
            else:
                await state.clear()
        await _answer(callback)
        if key.action == "method":
            confirmation = format_publish_confirm(
                season, round_record, method=key.method, channel_id=str(app.routing.current.channel),
                premium_count=sum(len(item.custom_emoji_ids) for item in parts),
                formatting_count=sum(len(item.formatting_entities) for item in parts),
                matches_count=len(matches),
            )
            if len(parts) > 1:
                confirmation += f"\nПубликаций: <b>{len(parts)}</b>."
            await _edit_or_send(
                callback, bot, confirmation, publish_confirm_keyboard(season.id, round_record.round_number, key.method),
            )
            return
        reports = []
        for index, part in enumerate(parts):
            try:
                report = await app.publishing.publish_formatted(
                    part, key.method, bot, expected=destination.token, season_id=season.id,
                    delivery_key=f"schedule:{season.id}:{round_record.round_number}:{index}",
                    **({"banner": banner} if banner else {}),
                )
            except (UnsupportedPublishMethodError, EntityValidationError, ValueError) as exc:
                await _edit_or_send(
                    callback, bot, f"Отправлено частей: {len(reports)}. " + esc(str(exc)),
                    publish_result_keyboard(season.id),
                )
                return
            reports.append(report)
            if not report.outcome.sent:
                break
        result = "\n\n".join(format_publish_result(report) for report in reports)
        if len(parts) > 1:
            sent = sum(report.outcome.sent for report in reports)
            result += f"\n\nОтправлено частей: <b>{sent} из {len(parts)}</b>."
            if sent < len(parts):
                result += "\nПеред повторной публикацией проверьте сообщения в тестовом канале."
        await _edit_or_send(callback, bot, result, publish_result_keyboard(season.id))

    # --- Подтверждение операции ---------------------------------------------

    @router.callback_query(ScheduleCB.filter(F.action == "confirm_op"))
    async def on_confirm_operation(
        callback: CallbackQuery,
        callback_data: ScheduleCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        data = await state.get_data()
        params = data.get("pending_params")
        pending_season = data.get("pending_season_id")
        if (
            not isinstance(params, dict)
            or pending_season != callback_data.season_id
            or (data.get("pending_token") and data["pending_token"] != callback_data.value)
            or await state.get_state() != ScheduleStates.confirm.state
        ):
            await _answer(
                callback,
                "Предпросмотр устарел. Откройте операцию заново.",
                show_alert=True,
            )
            return
        await state.clear()
        await _answer(callback)
        try:
            if params.get("op") == "season_start_without_schedule":
                await app.schedule.change_start_without_schedule(
                    callback_data.season_id, date.fromisoformat(params["new_date"]),
                    date.fromisoformat(params["old_date"]), actor_id=callback.from_user.id,
                )
                text = "✅ Дата начала сохранена. Она будет использована при генерации расписания."
            else:
                if params.get("op") == "swap_times":
                    async with app.automation.dispatch_lock:
                        entry = await app.schedule.apply_operation(
                            callback_data.season_id, params, actor_id=callback.from_user.id,
                        )
                else:
                    entry = await app.schedule.apply_operation(
                        callback_data.season_id, params, actor_id=callback.from_user.id,
                    )
                text = format_operation_result(entry)
            app.automation.wake.set()
        except (ScheduleError, LeagueDataError, ValueError) as exc:
            await _edit_or_send(
                callback,
                bot,
                "⚠️ <b>Изменение не применено</b>\n\n" + esc(str(exc)),
                result_keyboard(callback_data.season_id),
            )
            return
        if params.get("op") == "swap_times":
            markup = await _swap_result_keyboard(app, entry.season_id, entry.changes[0]["round_number"], undo_id=entry.id)
            await _edit_or_send(callback, bot, text, markup)
            return
        await _edit_or_send(
            callback,
            bot,
            text,
            prompt_cancel_keyboard(data["pending_back"], label="⬅️ Назад") if params.get("op") in {
                "postpone_match", "move_match", "match_time", "match_stadium",
            } and data.get("pending_back") else result_keyboard(callback_data.season_id),
        )

    # --- Ввод текстовых значений --------------------------------------------

    @router.message(ScheduleStates.entering)
    async def on_schedule_text(
        message: Message,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(message.from_user.id if message.from_user else None, app)
        data = await state.get_data()
        field = data.get("field")
        raw = (message.text or "").strip()
        cancel_callback = data.get("cancel_callback") or _prompt_cancel_default(data)

        async def fail(text: str) -> None:
            await message.answer(
                f"⚠️ {esc(text)}\n\nОтправьте значение ещё раз или нажмите «❌ Отмена».",
                reply_markup=prompt_cancel_keyboard(cancel_callback),
                parse_mode="HTML",
            )

        if field == "season_start_date":
            season_id = data["season_id"]
            try:
                new_start = parse_ru_date(raw)
                season = await app.seasons.get(season_id)
                if season is None or season.status not in ("draft", "active"):
                    raise ScheduleError("Изменить дату этого сезона нельзя.")
                if season.start_date == new_start:
                    raise ScheduleError("Выбранная дата уже сохранена.")
                params = {"op": "season_start", "new_date": new_start.isoformat()}
                if await app.schedule.get_current_version(season_id) is not None:
                    preview = await app.schedule.preview_operation(season_id, params)
                    await _send_preview_message(message, state, preview, season_id, cancel_callback)
                else:
                    params["op"] = "season_start_without_schedule"
                    params["old_date"] = season.start_date.isoformat()
                    token = await _store_pending(state, season_id, params, cancel_callback)
                    await message.answer(
                        f"Дата начала сезона: <b>{format_date(season.start_date)} → {format_date(new_start)}</b>.",
                        reply_markup=preview_keyboard(
                            back_callback=cancel_callback, can_apply=True,
                            confirm_callback=ScheduleCB(action="confirm_op", season_id=season_id, value=token).pack(),
                        ),
                        parse_mode="HTML",
                    )
            except (SeasonDraftError, ScheduleError, LeagueDataError) as exc:
                await fail(str(exc))
            return

        if field == "shift_delta":
            season_id = data.get("season_id")
            if not isinstance(season_id, int):
                await state.clear()
                await message.answer("Сессия устарела. Откройте расписание заново.")
                return
            try:
                delta = int(raw)
            except ValueError:
                await fail("Введите целое число игровых дней, например 7 или -3.")
                return
            if delta == 0:
                await fail("Сдвиг на 0 дней не меняет расписание. Укажите другое число.")
                return
            from_date: date | None = None
            raw_from = data.get("from_date")
            if isinstance(raw_from, str) and raw_from:
                try:
                    from_date = date.fromisoformat(raw_from)
                except ValueError:
                    from_date = None
            await state.clear()
            season = await app.seasons.get(season_id)
            if season is None:
                await message.answer("Сезон не найден.")
                return
            await message.answer(
                format_shift_screen(season, delta, from_date),
                reply_markup=shift_keyboard(season_id, delta, from_date),
                parse_mode="HTML",
            )
            return

        if field == "match_time":
            season_id = data.get("season_id")
            match_id = data.get("match_id")
            if not isinstance(season_id, int) or not isinstance(match_id, int):
                await state.clear()
                await message.answer("Сессия устарела. Откройте матч заново.")
                return
            try:
                parsed_time = _parse_time_input(raw)
            except ValueError as exc:
                await fail(str(exc))
                return
            try:
                preview = await app.schedule.preview_edit_match(
                    season_id, match_id, start_time=parsed_time
                )
            except (ScheduleError, LeagueDataError, ValueError) as exc:
                await fail(str(exc))
                return
            await _send_preview_message(
                message,
                state,
                preview,
                season_id,
                MatchCB(action="edit", match_id=match_id).pack(),
            )
            return

        if field == "interval":
            season_id = data.get("season_id")
            if not isinstance(season_id, int):
                await state.clear()
                await message.answer("Сессия устарела. Откройте расписание заново.")
                return
            try:
                value = int(raw)
            except ValueError:
                await fail("Интервал должен быть целым числом минут (от 5 до 720).")
                return
            if value < 5 or value > 720:
                await fail("Интервал должен быть от 5 до 720 минут.")
                return
            try:
                preview = await app.schedule.preview_change_interval(season_id, value)
            except (ScheduleError, LeagueDataError, ValueError) as exc:
                await fail(str(exc))
                return
            await _send_preview_message(
                message,
                state,
                preview,
                season_id,
                ScheduleCB(action="interval", season_id=season_id).pack(),
            )
            return

        if field == "start_time":
            season_id = data.get("season_id")
            if not isinstance(season_id, int):
                await state.clear()
                await message.answer("Сессия устарела. Откройте расписание заново.")
                return
            try:
                parsed_time = _parse_time_input(raw)
            except ValueError as exc:
                await fail(str(exc))
                return
            try:
                preview = await app.schedule.preview_change_day_start(
                    season_id, parsed_time
                )
            except (ScheduleError, LeagueDataError, ValueError) as exc:
                await fail(str(exc))
                return
            await _send_preview_message(
                message,
                state,
                preview,
                season_id,
                ScheduleCB(action="start_time", season_id=season_id).pack(),
            )
            return

        await state.clear()
        await message.answer("Сессия устарела. Откройте расписание заново.")

    # --- Возврат из календаря -----------------------------------------------

    async def _calendar_back(
        callback: CallbackQuery,
        bot: Bot,
        app: AppContext,
        state: FSMContext,
        target: str,
    ) -> None:
        try:
            kind, parts = _parse_calendar_target(target)
        except ValueError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        if kind == "v":
            await state.clear()
            await _show_overview(callback, bot, app, int(parts[0]))
            return
        if kind == "e":
            await state.clear()
            await _show_match(
                callback, bot, app, int(parts[0]), edit_menu=True
            )
            return
        if kind == "m":
            await state.clear()
            await _show_match(callback, bot, app, int(parts[0]))
            return
        if kind == "r":
            await state.clear()
            await _show_round(callback, bot, app, int(parts[0]), int(parts[1]))
            return
        if kind == "s":
            await state.clear()
            await _show_shift_screen(
                callback, bot, app, int(parts[0]), int(parts[1]), None
            )
            return
        if kind == "p":
            season_id = int(parts[0])
            season = await app.seasons.get(season_id)
            if season is None:
                await _answer(callback, "Сезон не найден.", show_alert=True)
                return
            await _show_pick_calendar(
                callback, bot, app, target, season.start_date.year, season.start_date.month
            )
            return


__all__ = ["ScheduleStates", "register_schedule_handlers"]
