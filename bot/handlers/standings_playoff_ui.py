"""Inline-интерфейс Phase 04: турнирная таблица, её публикация и плей-офф."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from bot.callbacks import (
    MenuCB,
    ResultPlayoffCB,
    StandingsCB,
    StandingsPublishCB,
)
from bot.context import AppContext
from bot.handlers.admin import _answer, _require_admin
from bot.handlers.results_common import (
    back_keyboard,
    formatting_count,
    pages_count,
    premium_count,
    safe_callback,
    show,
)
from bot.preview import send_native_preview
from bot.results_keyboards import (
    advance_confirm_keyboard,
    aggregate_confirm_keyboard,
    outcome_confirm_keyboard,
    parse_slice_value,
    playoff_back_keyboard,
    playoff_keyboard,
    playoff_seed_keyboard,
    slice_value,
    standings_keyboard,
    standings_post_confirm_keyboard,
    standings_post_done_keyboard,
    standings_post_preview_keyboard,
    standings_rounds_keyboard,
    standings_seasons_keyboard,
    tie_keyboard,
    tie_method_keyboard,
)
from bot.results_texts import (
    esc,
    format_advance_confirm,
    format_aggregate_confirm,
    format_method_choice,
    format_operation_result,
    format_outcome_confirm,
    format_playoff_overview,
    format_publish_report,
    format_seed_confirm,
    format_standings_post_confirm,
    format_standings_post_preview,
    format_standings_screen,
    format_standings_seasons,
    format_tie_card,
)
from bot.standings_publication import styled_standings_post
from database.league_repositories import InvalidStateError, NotFoundError
from database.results_records import PlayoffState, SeasonStandingsData
from publishers.base import METHOD_BOT_API, METHOD_TELETHON
from services.entities import FormattedMessage
from services.playoff_logic import (
    METHOD_ADMIN_DECISION,
    METHOD_AGGREGATE,
    METHOD_SHOOTOUT,
    TieEvaluation,
    evaluate_tie,
)
from services.publishing import UnsupportedPublishMethodError
from services.standings import (
    StandingRow,
    StandingsError,
    compute_standings,
    criteria_title,
    next_criteria,
)

logger = logging.getLogger(__name__)

SEASONS_PER_PAGE = 8


# --- Общие помощники -----------------------------------------------------------


async def _require_season(app: AppContext, season_id: int) -> Any:
    season = await app.seasons.get(season_id)
    if season is None:
        raise NotFoundError(f"Сезон #{season_id} не найден в базе данных.")
    return season


async def _standings_rows(
    app: AppContext,
    season_id: int,
    through_round: int | None,
    *,
    criteria: Sequence[str] | None = None,
) -> tuple[Any, SeasonStandingsData, tuple[str, ...], list[StandingRow]]:
    season = await _require_season(app, season_id)
    data = await app.results.standings_data(season.id)
    current = (
        tuple(criteria)
        if criteria is not None
        else await app.results.get_standings_criteria(season.id)
    )
    rows = compute_standings(
        data.participants,
        data.matches,
        settings=season.settings,
        through_round=through_round,
        criteria=current,
        replacements=data.replacements,
    )
    return season, data, current, rows


async def _build_standings_message(
    app: AppContext, bot: Bot, season_id: int, through_round: int | None
) -> tuple[Any, list[StandingRow], FormattedMessage]:
    season, data, _criteria, rows = await _standings_rows(
        app, season_id, through_round
    )
    if not rows:
        raise StandingsError(
            "В таблице пока нет участников — публиковать нечего."
        )
    message = await styled_standings_post(app, bot, season, data, rows, through_round)
    return season, rows, message


async def _preview_warning(
    bot: Bot, chat_id: int, message: FormattedMessage, app: AppContext
) -> str | None:
    try:
        outcome = await send_native_preview(
            bot, chat_id, message, app.settings.secret_values()
        )
        return outcome.warning
    except Exception:  # noqa: BLE001 - превью не должно мешать экрану
        logger.exception("Не удалось показать нативное превью поста таблицы")
        return "Нативное превью недоступно."


def _playoff_names(state: PlayoffState) -> dict[int, str]:
    return {row.participant_id: row.label for row in state.standings}


def _evaluate_all(state: PlayoffState) -> dict[int, TieEvaluation]:
    return {
        tie.id: evaluate_tie(
            tie,
            state.matches_by_tie.get(tie.id, ()),
            state.scores_by_match,
            state.outcomes.get(tie.id),
        )
        for tie in state.ties
    }


def _parse_tie_id(value: str) -> int:
    raw = (value or "").strip()
    try:
        number = int(raw)
    except ValueError as exc:
        raise ValueError("Некорректный номер пары плей-офф.") from exc
    if number <= 0:
        raise ValueError("Некорректный номер пары плей-офф.")
    return number


# --- Показ экранов --------------------------------------------------------------


async def _show_seasons(
    callback: CallbackQuery, bot: Bot, app: AppContext, page: int
) -> None:
    total = int(await app.seasons.count())
    pages = pages_count(total, SEASONS_PER_PAGE)
    current = max(1, min(int(page or 1), pages))
    seasons, total = await app.seasons.list_page(
        page=current, per_page=SEASONS_PER_PAGE
    )
    text = format_standings_seasons(list(seasons), current, pages, int(total))
    markup = standings_seasons_keyboard(list(seasons), current, pages)
    await show(callback, bot, text, markup)


async def _show_standings(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    season_id: int,
    through_round: int | None,
    *,
    toast: str | None = None,
    compact: bool = False,
) -> None:
    season, data, criteria, rows = await _standings_rows(
        app, season_id, through_round
    )
    if compact:
        from html import escape

        from aiogram.utils.keyboard import InlineKeyboardBuilder

        lines = ["<b>📊 Турнирная таблица</b>", escape(season.name), ""]
        lines.extend(f"{row.position}. {escape(row.label)} · <b>{row.points} очк.</b>" for row in rows)
        if not rows:
            lines.append("Пока нет участников.")
        elif data.unconfirmed_regular:
            lines.append("\nПредварительная таблица")
        buttons = InlineKeyboardBuilder()
        if rows:
            buttons.button(text="Опубликовать таблицу", callback_data=StandingsCB(action="publish", season_id=season.id))
        buttons.button(text="Дополнительно", callback_data=StandingsCB(action="open", season_id=season.id))
        buttons.button(text="⬅️ Главное меню", callback_data=MenuCB(action="menu"))
        await show(callback, bot, "\n".join(lines), buttons.adjust(1).as_markup())
        return
    text = format_standings_screen(
        season, data, rows, criteria=criteria, through_round=through_round
    )
    markup = standings_keyboard(
        season.id,
        criteria=criteria,
        through_round=through_round,
        can_publish=bool(rows),
    )
    await show(callback, bot, text, markup, toast=toast)


async def _show_playoff(
    callback: CallbackQuery, bot: Bot, app: AppContext, season_id: int
) -> None:
    season = await _require_season(app, season_id)
    preview, state, standings = await app.results.playoff_seed_preview(season.id)
    names = {row.participant_id: row.label for row in standings}
    evaluations = _evaluate_all(state)
    text = format_playoff_overview(season, state, preview, evaluations, names)
    can_advance = any(
        item.decided and item.winner_participant_id is not None
        for item in evaluations.values()
    )
    markup = playoff_keyboard(
        season.id,
        state.ties,
        can_seed=preview.ready,
        can_advance=can_advance,
    )
    await show(callback, bot, text, markup)


async def _show_tie(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    season_id: int,
    tie_id: int,
    *,
    toast: str | None = None,
) -> None:
    tie, evaluation, state = await app.results.evaluate_tie(season_id, tie_id)
    names = _playoff_names(state)
    outcome = state.outcomes.get(tie.id)
    text = format_tie_card(
        tie, evaluation, names, outcome_exists=outcome is not None
    )
    markup = tie_keyboard(
        season_id, tie, evaluation, names, outcome=outcome
    )
    await show(callback, bot, text, markup, toast=toast)


# --- Регистрация обработчиков ---------------------------------------------------


def register_standings_playoff_handlers(router: Router) -> None:
    # --- Турнирная таблица ----------------------------------------------------

    @router.callback_query(MenuCB.filter(F.action == "standings"))
    async def on_standings_menu(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                MenuCB(action="menu").pack(), label="⬅️ В главное меню"
            ),
        ):
            await state.clear()
            if season := await app.seasons.active():
                await _show_standings(callback, bot, app, season.id, None, compact=True)
            else:
                await _show_seasons(callback, bot, app, 1)

    @router.callback_query(StandingsCB.filter(F.action == "menu"))
    async def on_standings_seasons(
        callback: CallbackQuery,
        callback_data: StandingsCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                MenuCB(action="menu").pack(), label="⬅️ В главное меню"
            ),
        ):
            await state.clear()
            await _show_seasons(callback, bot, app, callback_data.page)

    @router.callback_query(StandingsCB.filter(F.action == "open"))
    async def on_standings_open(
        callback: CallbackQuery,
        callback_data: StandingsCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                StandingsCB(action="menu", page=1).pack(), label="⬅️ К сезонам"
            ),
        ):
            await state.clear()
            through_round = parse_slice_value(callback_data.value)
            await _show_standings(
                callback, bot, app, callback_data.season_id, through_round
            )

    @router.callback_query(StandingsCB.filter(F.action == "sort"))
    async def on_standings_sort(
        callback: CallbackQuery,
        callback_data: StandingsCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                StandingsCB(action="menu", page=1).pack(), label="⬅️ К сезонам"
            ),
        ):
            await state.clear()
            season = await _require_season(app, callback_data.season_id)
            current = await app.results.get_standings_criteria(season.id)
            requested = next_criteria(current)
            saved = await app.results.save_standings_criteria(
                season.id, requested, actor_id=callback.from_user.id
            )
            through_round = parse_slice_value(callback_data.value)
            await _show_standings(
                callback,
                bot,
                app,
                season.id,
                through_round,
                toast=f"Сортировка: {criteria_title(saved)}",
            )

    @router.callback_query(StandingsCB.filter(F.action == "rounds"))
    async def on_standings_rounds(
        callback: CallbackQuery,
        callback_data: StandingsCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                StandingsCB(action="menu", page=1).pack(), label="⬅️ К сезонам"
            ),
        ):
            await state.clear()
            season = await _require_season(app, callback_data.season_id)
            data = await app.results.standings_data(season.id)
            lines = [
                f"📊 <b>Турнирная таблица</b> · сезон №{season.number} "
                f"«{esc(season.name)}»",
                "",
                "Выберите срез: текущая таблица (все подтверждённые результаты "
                "регулярки) или таблица после выбранного тура.",
            ]
            if data.last_regular_round:
                lines.append(
                    f"Туров в регулярном этапе: {data.last_regular_round}."
                )
            else:
                lines.append(
                    "В расписании пока нет туров регулярного этапа — доступна "
                    "только текущая таблица."
                )
            current_value = callback_data.value or slice_value(None)
            markup = standings_rounds_keyboard(
                season.id,
                last_round=data.last_regular_round,
                current_value=current_value,
            )
            await show(callback, bot, "\n".join(lines), markup)

    @router.callback_query(StandingsCB.filter(F.action == "publish"))
    async def on_standings_publish_preview(
        callback: CallbackQuery,
        callback_data: StandingsCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                StandingsCB(action="menu", page=1).pack(), label="⬅️ К сезонам"
            ),
        ):
            await state.clear()
            through_round = parse_slice_value(callback_data.value)
            season, _rows, message = await _build_standings_message(
                app, bot, callback_data.season_id, through_round
            )
            preview_warning = await _preview_warning(
                bot, callback.from_user.id, message, app
            )
            text = format_standings_post_preview(
                message.text,
                round_number=through_round,
                premium_count=premium_count(message),
                formatting_count=formatting_count(message),
                preview_warning=preview_warning,
            )
            markup = standings_post_preview_keyboard(season.id, through_round)
            await show(callback, bot, text, markup)

    # --- Публикация таблицы ---------------------------------------------------

    @router.callback_query(StandingsPublishCB.filter(F.action == "method"))
    async def on_standings_publish_method(
        callback: CallbackQuery,
        callback_data: StandingsPublishCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                StandingsCB(action="menu", page=1).pack(), label="⬅️ К сезонам"
            ),
        ):
            await state.clear()
            method = callback_data.method
            if method not in (METHOD_BOT_API, METHOD_TELETHON):
                raise UnsupportedPublishMethodError(
                    f"Неизвестный способ публикации: {method!r}."
                )
            through_round = int(callback_data.round_number or 0) or None
            season, _rows, message = await _build_standings_message(
                app, bot, callback_data.season_id, through_round
            )
            destination = app.routing.current
            await app.routing.authorize(destination.token, season.id)
            preview_warning = await _preview_warning(bot, callback.from_user.id, message, app)
            await state.set_data({"standings_confirmation": {
                "destination": destination.token,
                "season_id": season.id, "round": through_round, "method": method,
                "text": message.text, "entities": message.entities_json(),
            }})
            text = format_standings_post_confirm(
                message.text,
                round_number=through_round,
                method=method,
                channel_id=str(app.routing.current.channel),
                premium_count=premium_count(message),
                formatting_count=formatting_count(message),
            )
            markup = standings_post_confirm_keyboard(
                season.id, through_round, method
            )
            if preview_warning:
                text += "\n\n⚠️ " + esc(preview_warning)
            await show(callback, bot, text, markup)

    @router.callback_query(StandingsPublishCB.filter(F.action == "confirm"))
    async def on_standings_publish_confirm(
        callback: CallbackQuery,
        callback_data: StandingsPublishCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                StandingsCB(action="menu", page=1).pack(), label="⬅️ К сезонам"
            ),
        ):
            pending = (await state.get_data()).get("standings_confirmation")
            await state.clear()
            method = callback_data.method
            if method not in (METHOD_BOT_API, METHOD_TELETHON):
                raise UnsupportedPublishMethodError(
                    f"Неизвестный способ публикации: {method!r}."
                )
            through_round = int(callback_data.round_number or 0) or None
            season, _rows, message = await _build_standings_message(
                app, bot, callback_data.season_id, through_round
            )
            if pending != {
                "destination": app.routing.current.token,
                "season_id": season.id, "round": through_round, "method": method,
                "text": message.text, "entities": message.entities_json(),
            }:
                await show(callback, bot, "Таблица изменилась или предпросмотр устарел. Откройте публикацию заново.",
                           standings_post_preview_keyboard(season.id, through_round))
                return
            report = await app.publishing.publish_formatted(
                message, method, bot, expected=pending["destination"], season_id=season.id,
                delivery_key=f"standings:{season.id}:{through_round}",
            )
            outcome = report.outcome
            status = "sent" if outcome.sent else "failed"
            error = (
                None
                if outcome.sent
                else (outcome.error or "Публикация не выполнена")
            )
            channel_id = outcome.channel_id or str(app.routing.current.channel)
            await app.results.save_standings_publication(
                season.id,
                through_round,
                channel_id=channel_id,
                method=method,
                status=status,
                message_id=outcome.message_id,
                publication_attempt_id=report.record_id,
                error=error,
                actor_id=callback.from_user.id,
            )
            text = format_publish_report(
                report, title="Публикация турнирной таблицы"
            )
            markup = standings_post_done_keyboard(season.id, through_round)
            await show(
                callback,
                bot,
                text,
                markup,
                toast=(
                    "Опубликовано в выбранный канал."
                    if outcome.sent
                    else "Публикация не выполнена."
                ),
            )

    # --- Плей-офф: обзор и заполнение сетки -----------------------------------

    @router.callback_query(ResultPlayoffCB.filter(F.action == "open"))
    async def on_playoff_open(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                MenuCB(action="menu").pack(), label="⬅️ В главное меню"
            ),
        ):
            await state.clear()
            await _show_playoff(callback, bot, app, callback_data.season_id)

    @router.callback_query(ResultPlayoffCB.filter(F.action == "seed_preview"))
    async def on_playoff_seed_preview(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                ResultPlayoffCB(
                    action="open", season_id=callback_data.season_id
                ).pack(),
                label="⬅️ К плей-офф",
            ),
        ):
            await state.clear()
            season = await _require_season(app, callback_data.season_id)
            preview, _state, _standings = (
                await app.results.playoff_seed_preview(season.id)
            )
            text = format_seed_confirm(preview)
            markup = playoff_seed_keyboard(season.id, can_apply=preview.ready)
            await show(callback, bot, text, markup)

    @router.callback_query(ResultPlayoffCB.filter(F.action == "seed_confirm"))
    async def on_playoff_seed_confirm(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                ResultPlayoffCB(
                    action="open", season_id=callback_data.season_id
                ).pack(),
                label="⬅️ К плей-офф",
            ),
        ):
            await state.clear()
            season = await _require_season(app, callback_data.season_id)
            applied, warnings = await app.results.confirm_playoff_participants(
                season.id, actor_id=callback.from_user.id
            )
            messages = applied or [
                "Новых сеяных слотов для заполнения нет."
            ]
            text = format_operation_result(
                "🌱 Сетка плей-офф заполнена", messages, warnings
            )
            markup = playoff_back_keyboard(season.id)
            await show(
                callback,
                bot,
                text,
                markup,
                toast=(
                    "Сетка плей-офф заполнена."
                    if applied
                    else "Изменений нет."
                ),
            )

    # --- Плей-офф: пары и победители ------------------------------------------

    @router.callback_query(ResultPlayoffCB.filter(F.action == "tie"))
    async def on_playoff_tie(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                ResultPlayoffCB(
                    action="open", season_id=callback_data.season_id
                ).pack(),
                label="⬅️ К плей-офф",
            ),
        ):
            await state.clear()
            tie_id = _parse_tie_id(callback_data.value)
            await _show_tie(
                callback, bot, app, callback_data.season_id, tie_id
            )

    @router.callback_query(ResultPlayoffCB.filter(F.action == "winner"))
    async def on_playoff_winner(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                ResultPlayoffCB(
                    action="open", season_id=callback_data.season_id
                ).pack(),
                label="⬅️ К плей-офф",
            ),
        ):
            await state.clear()
            raw_tie, separator, side = (callback_data.value or "").partition(
                "~"
            )
            if not separator or side not in ("home", "away"):
                raise ValueError(
                    "Некорректный выбор победителя пары — откройте пару заново."
                )
            tie_id = _parse_tie_id(raw_tie)
            tie, evaluation, state_data = await app.results.evaluate_tie(
                callback_data.season_id, tie_id
            )
            winner_id = (
                tie.home_participant_id
                if side == "home"
                else tie.away_participant_id
            )
            if winner_id is None:
                await _answer(
                    callback,
                    "В паре ещё не определены оба участника — сначала заполните сетку.",
                    show_alert=True,
                )
                await _show_tie(
                    callback, bot, app, callback_data.season_id, tie_id
                )
                return
            names = _playoff_names(state_data)
            text = format_method_choice(
                tie,
                evaluation,
                names,
                winner_participant_id=winner_id,
            )
            markup = tie_method_keyboard(
                callback_data.season_id, tie.id, winner_id
            )
            await show(callback, bot, text, markup)

    @router.callback_query(
        ResultPlayoffCB.filter(F.action == "outcome_method")
    )
    async def on_playoff_outcome_method(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                ResultPlayoffCB(
                    action="open", season_id=callback_data.season_id
                ).pack(),
                label="⬅️ К плей-офф",
            ),
        ):
            await state.clear()
            parts = (callback_data.value or "").split("~")
            if len(parts) != 3:
                raise ValueError(
                    "Некорректные данные решения по паре — откройте пару заново."
                )
            tie_id = _parse_tie_id(parts[0])
            try:
                winner_id = int(parts[1])
            except ValueError as exc:
                raise ValueError(
                    "Некорректный победитель пары — откройте пару заново."
                ) from exc
            method = parts[2]
            if method not in (METHOD_SHOOTOUT, METHOD_ADMIN_DECISION):
                raise ValueError(
                    "Для пары доступны только серия пенальти или решение администратора."
                )
            tie, evaluation, state_data = await app.results.evaluate_tie(
                callback_data.season_id, tie_id
            )
            if winner_id not in (
                tie.home_participant_id,
                tie.away_participant_id,
            ):
                raise ValueError(
                    "Выбранный победитель не участвует в этой паре — откройте пару заново."
                )
            names = _playoff_names(state_data)
            text = format_outcome_confirm(
                tie,
                evaluation,
                names,
                winner_participant_id=winner_id,
                method=method,
            )
            markup = outcome_confirm_keyboard(
                callback_data.season_id, tie.id, winner_id, method
            )
            await show(callback, bot, text, markup)

    @router.callback_query(
        ResultPlayoffCB.filter(F.action == "outcome_confirm")
    )
    async def on_playoff_outcome_confirm(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                ResultPlayoffCB(
                    action="open", season_id=callback_data.season_id
                ).pack(),
                label="⬅️ К плей-офф",
            ),
        ):
            await state.clear()
            parts = (callback_data.value or "").split("~")
            if len(parts) != 3:
                raise ValueError(
                    "Некорректные данные решения по паре — откройте пару заново."
                )
            tie_id = _parse_tie_id(parts[0])
            try:
                winner_id = int(parts[1])
            except ValueError as exc:
                raise ValueError(
                    "Некорректный победитель пары — откройте пару заново."
                ) from exc
            method = parts[2]
            if method not in (METHOD_SHOOTOUT, METHOD_ADMIN_DECISION):
                raise ValueError(
                    "Для пары доступны только серия пенальти или решение администратора."
                )
            outcome = await app.results.save_tie_outcome(
                tie_id,
                winner_participant_id=winner_id,
                method=method,
                actor_id=callback.from_user.id,
            )
            await _show_tie(
                callback,
                bot,
                app,
                callback_data.season_id,
                outcome.tie_id,
                toast="Победитель пары зафиксирован.",
            )

    @router.callback_query(
        ResultPlayoffCB.filter(F.action == "aggregate_preview")
    )
    async def on_playoff_aggregate_preview(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                ResultPlayoffCB(
                    action="open", season_id=callback_data.season_id
                ).pack(),
                label="⬅️ К плей-офф",
            ),
        ):
            await state.clear()
            tie_id = _parse_tie_id(callback_data.value)
            tie, evaluation, state_data = await app.results.evaluate_tie(
                callback_data.season_id, tie_id
            )
            if not (
                evaluation.decided
                and evaluation.winner_participant_id is not None
                and evaluation.method == METHOD_AGGREGATE
            ):
                await _answer(
                    callback,
                    "Победитель по сумме матчей ещё не определён — дождитесь всех результатов.",
                    show_alert=True,
                )
                await _show_tie(
                    callback, bot, app, callback_data.season_id, tie_id
                )
                return
            names = _playoff_names(state_data)
            text = format_aggregate_confirm(tie, evaluation, names)
            markup = aggregate_confirm_keyboard(
                callback_data.season_id, tie.id
            )
            await show(callback, bot, text, markup)

    @router.callback_query(
        ResultPlayoffCB.filter(F.action == "aggregate_confirm")
    )
    async def on_playoff_aggregate_confirm(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                ResultPlayoffCB(
                    action="open", season_id=callback_data.season_id
                ).pack(),
                label="⬅️ К плей-офф",
            ),
        ):
            await state.clear()
            tie_id = _parse_tie_id(callback_data.value)
            tie, evaluation, _state = await app.results.evaluate_tie(
                callback_data.season_id, tie_id
            )
            winner_id = evaluation.winner_participant_id
            if not (
                evaluation.decided
                and winner_id is not None
                and evaluation.method == METHOD_AGGREGATE
            ):
                raise InvalidStateError(
                    "Победитель по сумме матчей изменился — откройте пару заново."
                )
            await app.results.save_tie_outcome(
                tie.id,
                winner_participant_id=winner_id,
                method=METHOD_AGGREGATE,
                actor_id=callback.from_user.id,
            )
            await _show_tie(
                callback,
                bot,
                app,
                callback_data.season_id,
                tie.id,
                toast="Победитель пары зафиксирован по сумме матчей.",
            )

    @router.callback_query(
        ResultPlayoffCB.filter(F.action == "advance_preview")
    )
    async def on_playoff_advance_preview(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                ResultPlayoffCB(
                    action="open", season_id=callback_data.season_id
                ).pack(),
                label="⬅️ К плей-офф",
            ),
        ):
            await state.clear()
            season = await _require_season(app, callback_data.season_id)
            state_data = await app.results.playoff_state(season.id)
            if state_data.version_id is None:
                raise InvalidStateError(
                    "У сезона нет текущей версии расписания — сначала сгенерируйте расписание."
                )
            names = _playoff_names(state_data)
            evaluations = _evaluate_all(state_data)
            text = format_advance_confirm(
                evaluations, state_data.ties, names
            )
            markup = advance_confirm_keyboard(season.id)
            await show(callback, bot, text, markup)

    @router.callback_query(
        ResultPlayoffCB.filter(F.action == "advance_confirm")
    )
    async def on_playoff_advance_confirm(
        callback: CallbackQuery,
        callback_data: ResultPlayoffCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(
                ResultPlayoffCB(
                    action="open", season_id=callback_data.season_id
                ).pack(),
                label="⬅️ К плей-офф",
            ),
        ):
            await state.clear()
            season = await _require_season(app, callback_data.season_id)
            messages = await app.results.advance_playoff_winners(
                season.id, actor_id=callback.from_user.id
            )
            body = messages or [
                "Новых переходов победителей нет: пары ещё не решены или следующие слоты уже заняты."
            ]
            text = format_operation_result(
                "⬆️ Продвижение победителей", body, []
            )
            markup = playoff_back_keyboard(season.id)
            await show(
                callback,
                bot,
                text,
                markup,
                toast=(
                    "Победители продвинуты." if messages else "Изменений нет."
                ),
            )


__all__ = ["register_standings_playoff_handlers"]
