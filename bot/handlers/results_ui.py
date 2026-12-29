"""Inline-интерфейс Phase 04: результаты, OCR, редактор, техрезультаты, посты."""

from __future__ import annotations

import io
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import (
    MenuCB,
    ResultCB,
    ResultEditCB,
    ResultMatchCB,
    ResultPublishCB,
)
from bot.context import AppContext
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from bot.handlers.results_common import (
    back_keyboard,
    formatting_count,
    pages_count,
    premium_count,
    safe_callback,
    show,
    slice_page,
)
from bot.preview import resolve_emoji_fallbacks, send_native_preview
from bot.results_keyboards import (
    cancel_result_keyboard,
    confirm_result_keyboard,
    draft_discard_keyboard,
    draft_editor_keyboard,
    match_card_keyboard,
    match_list_keyboard,
    merge_picker_keyboard,
    operation_back_keyboard,
    player_card_keyboard,
    player_delete_keyboard,
    players_keyboard,
    posts_after_publish_keyboard,
    posts_keyboard,
    prompt_input_keyboard,
    publish_result_confirm_keyboard,
    rate_upload_keyboard,
    result_card_keyboard,
    result_history_keyboard,
    results_seasons_keyboard,
    rounds_keyboard,
    season_overview_keyboard,
    side_choice_keyboard,
    tech_confirm_keyboard,
    tech_keyboard,
    upload_keyboard,
)
from bot.results_texts import (
    esc,
    format_cancel_result_confirm,
    format_channel_confirm,
    format_confirm_screen,
    format_delete_player_confirm,
    format_discard_confirm,
    format_discard_done,
    format_draft_preview,
    format_history_list,
    format_match_card,
    format_match_list,
    format_merge_picker,
    format_operation_error,
    format_operation_result,
    format_player_card,
    format_players_list,
    format_posts_panel,
    format_publish_report,
    format_result_card,
    format_results_seasons,
    format_rounds_screen,
    format_season_overview,
    format_side_choice,
    format_tech_confirm,
    format_tech_screen,
    format_transfermarkt_panel,
    format_upload_screen,
    format_waiting_input,
)
from database.league_repositories import LeagueDataError, NotFoundError
from database.results_records import DraftOcrRecord, DraftRecord, MatchFacts, ResultBundle
from ocr.base import OcrError, OcrTimeoutError, OcrUnavailableError
from ocr.service import apply_page_side
from publishers.base import METHOD_BOT_API, METHOD_TELETHON
from services.entities import FormattedMessage
from services.publishing import UnsupportedPublishMethodError
from services.rating_emojis import parse_rating_key, rating_label
from services.result_models import (
    HALF_LABELS,
    KIND_CANCELLED,
    KIND_LABELS,
    KIND_NORMAL,
    MAX_SCREENSHOT_BYTES,
    SIDE_HOME,
    SIDES,
    SOURCE_MANUAL,
    SOURCE_OCR,
    DraftPayload,
    new_draft_payload,
)
from services.result_posts import (
    PostBuildError,
    build_channel_post,
    build_transfermarkt_text,
)
from services.results_logic import (
    ResultDraftError,
    add_player_from_text,
    apply_lineups_text,
    apply_parsed_half,
    apply_scores,
    apply_touch_football_players,
    delete_player,
    edit_player_field,
    merge_players,
    parse_manual_result_text,
    parse_team_stats_text,
    payload_from_bundle,
    swap_sides,
    validate_draft,
)

logger = logging.getLogger(__name__)

SEASONS_PER_PAGE = 8
MATCHES_PER_PAGE = 8
ROUNDS_PER_PAGE = 8
PLAYERS_PER_PAGE = 8
HISTORY_LIMIT = 10
DOWNLOAD_TIMEOUT_SECONDS = 30

PLAYER_FIELDS: dict[str, str] = {
    "rating": "Оценка",
    "nickname": "Никнейм",
    "position": "Позиция",
    "goals": "Голы",
    "assists": "Ассисты",
    "saves": "Сейвы",
}

FIELD_HINTS: dict[str, tuple[str, str]] = {
    "rating": ("Оценка", "Введите оценку от 3.0 до 10.0 или «сброс» для автоматического значения."),
    "nickname": ("Никнейм игрока", "Отправьте новый никнейм игрока одним сообщением."),
    "position": ("Позиция игрока", "Например: ГК, ЦП, НАП."),
    "goals": ("Голы игрока", "Целое число от 0 до 99."),
    "assists": ("Ассисты игрока", "Целое число от 0 до 99."),
    "saves": ("Сейвы игрока", "Целое число от 0 до 99."),
}

INPUT_HINTS: dict[str, tuple[str, str]] = {
    "scores": (
        "Счёт таймов",
        "Формат: 1т: 5:2, 2т: 0:1 (или просто 5:2, 0:1 — значения хозяева:гости).",
    ),
    "team_stats": (
        "Командная статистика",
        "По таймам: 1т: владение 55:45, удары 10:7, в створ 5:3.\n"
        "За матч: Итог: Удары: 292:112 (отдельная строка для каждого показателя).\n"
        "Чтобы очистить показатель, отправьте, например, «Итог: Владение: —».",
    ),
    "lineups": (
        "Составы и замены",
        "Формат:\nКоманда:\nНикнейм | Позиция\nЗамена: Старый -> Новый (2-й тайм)\n"
        "Для удаления или замены списка отправьте «Очистить замены» отдельной строкой.",
    ),
    "add_player": (
        "Добавить игрока",
        "Формат: Команда | Никнейм | Позиция | голы | ассисты | сейвы. "
        "Последние три поля можно не указывать.",
    ),
}


class ResultsStates(StatesGroup):
    upload = State()
    input = State()


# --- Общие помощники -----------------------------------------------------------


async def _load_facts(app: AppContext, match_id: int) -> MatchFacts:
    facts = await app.results.match_facts(match_id)
    if facts is None:
        raise NotFoundError(f"Матч #{match_id} не найден в текущей версии расписания.")
    return facts


async def _seasons_page(
    app: AppContext, page: int, per_page: int = SEASONS_PER_PAGE
) -> tuple[list[Any], int, int, int]:
    total = int(await app.seasons.count())
    pages = pages_count(total, per_page)
    current = max(1, min(int(page or 1), pages))
    seasons, total = await app.seasons.list_page(current, per_page)
    return list(seasons), current, pages, int(total)


def _merge_notes(payload: DraftPayload, messages: Sequence[str]) -> None:
    for item in messages:
        text = str(item).strip()
        if text and text not in payload.notes:
            payload.notes.append(text)


def _draft_ocr_halves(records: Sequence[DraftOcrRecord]) -> set[int]:
    result: set[int] = set()
    for record in records:
        parsed = record.parsed if isinstance(record.parsed, Mapping) else {}
        if parsed.get("left_side") in SIDES:
            result.add(record.half)
    return result


def _ocr_meta(record: DraftOcrRecord) -> dict[str, Any]:
    return {
        "half": int(record.half),
        "source_kind": record.source_kind,
        "file_id": record.file_id,
        "file_unique_id": record.file_unique_id,
        "file_name": record.file_name,
        "mime_type": record.mime_type,
        "file_size": int(record.file_size or 0),
        "engine": record.engine,
        "duration_ms": int(record.duration_ms or 0),
        "raw": dict(record.raw or {}),
        "parsed": dict(record.parsed or {}),
    }


def _clean_side_warnings(warnings: Sequence[Any]) -> list[str]:
    result: list[str] = []
    for raw in warnings or []:
        text = str(raw)
        if "однозначно определить" in text or "кто слева" in text:
            continue
        result.append(text)
    return result


def _page_for_side(record: DraftOcrRecord) -> dict[str, Any]:
    raw = record.raw if isinstance(record.raw, Mapping) else {}
    page = raw.get("page")
    if not isinstance(page, Mapping) or "left_score" not in page:
        page = record.parsed if isinstance(record.parsed, Mapping) else {}
    result = dict(page)
    result["warnings"] = _clean_side_warnings(result.get("warnings") or [])
    return result


def _has_warnings(payload: DraftPayload, report: Any) -> bool:
    return bool(report.warnings) or any(str(item).strip() for item in payload.notes)


def _payload_from_draft(draft: DraftRecord, match_id: int) -> DraftPayload:
    return DraftPayload.from_dict(dict(draft.payload or {}), match_id=match_id)


async def _render(callback: CallbackQuery, bot: Bot, text: str, markup: Any) -> None:
    await _edit_or_send(callback, bot, text, markup)


async def _match_view_parts(
    app: AppContext, facts: MatchFacts, *, origin: str = "awaiting", page: int = 1,
) -> tuple[str, InlineKeyboardMarkup]:
    result = await app.results.get_result_by_match(facts.match_id)
    draft = await app.results.get_draft(facts.match_id)
    revision = draft.revision if draft is not None else None
    text = format_match_card(
        facts,
        result=result,
        draft_revision=revision,
        draft_source=draft.source if draft is not None else None,
    )
    markup = match_card_keyboard(facts, result=result, draft_revision=revision, origin=origin, page=page)
    return text, markup


async def _render_match_view(
    callback: CallbackQuery, bot: Bot, app: AppContext, facts: MatchFacts
) -> None:
    text, markup = await _match_view_parts(app, facts)
    await _render(callback, bot, text, markup)


async def _show_match_view(
    callback: CallbackQuery, bot: Bot, app: AppContext, facts: MatchFacts
) -> None:
    text, markup = await _match_view_parts(app, facts)
    await show(callback, bot, text, markup)


async def _show_seasons(
    callback: CallbackQuery, bot: Bot, app: AppContext, page: int
) -> None:
    seasons, current, pages, total = await _seasons_page(app, page)
    await show(
        callback,
        bot,
        format_results_seasons(seasons, current, pages, total),
        results_seasons_keyboard(seasons, current, pages),
    )


async def _show_editor(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    facts: MatchFacts,
    draft: DraftRecord,
    *,
    toast: str | None = None,
) -> None:
    payload = _payload_from_draft(draft, facts.match_id)
    report = validate_draft(payload)
    records = await app.results.draft_ocr(draft.id)
    text = format_draft_preview(
        facts,
        payload,
        report,
        source=draft.source,
        revision=draft.revision,
        edit_result_id=draft.edit_result_id,
        draft_ocr=records,
    )
    markup = draft_editor_keyboard(
        facts.match_id,
        has_errors=bool(report.errors),
        draft_ocr_halves=_draft_ocr_halves(records),
    )
    await show(callback, bot, text, markup, toast=toast)


async def _save_and_show_editor(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    facts: MatchFacts,
    draft: DraftRecord,
    payload: DraftPayload,
    *,
    source: str | None = None,
    toast: str | None = None,
) -> DraftRecord:
    saved = await app.results.save_draft(
        match_id=facts.match_id,
        season_id=facts.season_id,
        source=source or draft.source,
        payload=payload,
        created_by=callback.from_user.id,
        edit_result_id=draft.edit_result_id,
    )
    await _show_editor(callback, bot, app, facts, saved, toast=toast)
    return saved


async def _show_players_page(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    facts: MatchFacts,
    draft: DraftRecord,
    page: int,
    *,
    toast: str | None = None,
) -> None:
    payload = _payload_from_draft(draft, facts.match_id)
    players = list(payload.players)
    items, current, pages = slice_page(players, page, PLAYERS_PER_PAGE)
    text = format_players_list(
        payload, current, pages, len(players), players=items
    )
    markup = players_keyboard(
        facts.match_id, items, page=current, pages=pages
    )
    await show(callback, bot, text, markup, toast=toast)


async def _show_player_card(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    facts: MatchFacts,
    draft: DraftRecord,
    key: str,
    page: int,
    *,
    toast: str | None = None,
) -> None:
    payload = _payload_from_draft(draft, facts.match_id)
    player = payload.player(key)
    if player is None:
        raise ResultDraftError("Игрок не найден в черновике (возможно, он уже удалён).")
    text = format_player_card(payload, player)
    markup = player_card_keyboard(facts.match_id, player, page=page)
    await show(callback, bot, text, markup, toast=toast)


def _team_picker_keyboard(
    facts: MatchFacts, player_key: str, current_side: str, page: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for side, label in ((SIDE_HOME, facts.home_label), ("away", facts.away_label)):
        mark = "✅ " if side == current_side else ""
        builder.row(
            InlineKeyboardButton(
                text=f"{mark}«{label}» ({'хозяева' if side == SIDE_HOME else 'гости'})",
                callback_data=ResultEditCB(
                    action="player_team_set",
                    match_id=facts.match_id,
                    value=f"{player_key}~{side}",
                    page=page,
                ).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад к игроку",
            callback_data=ResultEditCB(
                action="player", match_id=facts.match_id, value=player_key, page=page
            ).pack(),
        )
    )
    return builder.as_markup()


def _transfer_pre(text: str) -> str:
    return f"<pre>{esc(text)}</pre>"


async def _build_result_post(
    app: AppContext, bot: Bot, facts: MatchFacts, bundle: ResultBundle,
) -> FormattedMessage:
    library = await app.emojis.list_all()
    settings = await app.emojis.publication_emojis()
    league = settings.get(("league", ""))
    stadium = settings.get(("stadium", ""))
    flag = settings.get(("flag", facts.stadium_country_code))
    tournament_id = league.custom_emoji_id if league else None
    stadium_id = stadium.custom_emoji_id if stadium else None
    flag_id = flag.custom_emoji_id if flag else None
    values = {row["value"] for row in bundle.ratings.get("players", {}).values()}
    rating_emojis = {key: item.custom_emoji_id for key, item in (await app.emojis.rating_emojis()).items()
                     if key in values} if values else {}
    mvp_icon = settings.get(("mvp", "")) if bundle.ratings.get("mvp") else None
    used_ids = {
        item for item in (tournament_id, stadium_id, flag_id, mvp_icon.custom_emoji_id if mvp_icon else None,
                          *rating_emojis.values(),
                          facts.home_premium_emoji_id, facts.away_premium_emoji_id)
        if item
    }
    fallbacks = {item.custom_emoji_id: item.fallback_char for item in library if item.fallback_char}
    fallbacks = await resolve_emoji_fallbacks(bot, used_ids, fallbacks)
    return build_channel_post(
        bundle, facts, tournament_emoji_id=tournament_id, stadium_emoji_id=stadium_id,
        stadium_flag_emoji_id=flag_id, emoji_fallbacks=fallbacks, rating_emojis=rating_emojis,
        mvp_emoji_id=mvp_icon.custom_emoji_id if mvp_icon else None,
    )


async def _show_posts_panel(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    facts: MatchFacts,
    bundle: ResultBundle,
) -> None:
    message = await _build_result_post(app, bot, facts, bundle)
    preview_warning: str | None = None
    try:
        outcome = await send_native_preview(
            bot, callback.from_user.id, message, app.settings.secret_values()
        )
        preview_warning = outcome.warning
    except Exception:  # noqa: BLE001 - превью не должно мешать панели постов
        logger.exception("Не удалось показать нативное превью поста результата")
        preview_warning = "Нативное превью недоступно."
    publication = await app.results.get_result_publication(bundle.result.id)
    text = format_posts_panel(
        facts,
        bundle,
        message.text,
        premium_count=premium_count(message),
        formatting_count=formatting_count(message),
        channel_id=str(app.routing.current.channel),
        publication=publication,
        preview_warning=preview_warning,
    )
    markup = posts_keyboard(facts.match_id, bundle.result.id)
    await show(callback, bot, text, markup)


async def _start_upload(
    callback: CallbackQuery,
    bot: Bot,
    state: FSMContext,
    app: AppContext,
    facts: MatchFacts,
    draft: DraftRecord | None,
    half: int,
    *,
    cancel_callback: str,
) -> None:
    await state.clear()
    records = await app.results.draft_ocr(draft.id) if draft is not None else []
    text = format_upload_screen(
        facts,
        records,
        has_draft=draft is not None,
        notice=(
            f"Жду скриншот: {HALF_LABELS[half].lower()} — отправьте фото или файл "
            f"одним сообщением (до {MAX_SCREENSHOT_BYTES // (1024 * 1024)} МБ)."
        ),
    )
    markup = upload_keyboard(
        facts.match_id,
        selected_half=half,
        recognized_halves=_draft_ocr_halves(records),
        has_draft=draft is not None,
    )
    await state.set_state(ResultsStates.upload)
    await state.set_data(
        {
            "match_id": facts.match_id,
            "half": half,
            "cancel_callback": cancel_callback,
        }
    )
    await show(callback, bot, text, markup)


async def _upload_fail(
    message: Message,
    state: FSMContext,
    app: AppContext,
    facts: MatchFacts,
    notice: str,
) -> None:
    await state.clear()
    draft = await app.results.get_draft(facts.match_id)
    records = await app.results.draft_ocr(draft.id) if draft is not None else []
    text = f"⚠️ <b>Скриншот не обработан</b>\n\n{esc(notice)}"
    await message.answer(
        text,
        reply_markup=rate_upload_keyboard(
            facts.match_id,
            error=True,
            ocr_halves=_draft_ocr_halves(records),
        ),
        parse_mode="HTML",
    )


# --- Регистрация обработчиков ---------------------------------------------------


def register_results_handlers(router: Router) -> None:
    # --- Вход в раздел «Результаты» ------------------------------------------

    @router.callback_query(MenuCB.filter(F.action == "results"))
    async def on_results_menu(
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
            back_markup=back_keyboard(MenuCB(action="menu").pack()),
        ):
            await state.clear()
            if season := await app.seasons.active():
                await on_results_list(callback, ResultCB(action="list", season_id=season.id, value="awaiting"),
                                      state, app, bot)
            else:
                await _show_seasons(callback, bot, app, 1)

    @router.callback_query(ResultCB.filter(F.action == "menu"))
    async def on_results_seasons(
        callback: CallbackQuery,
        callback_data: ResultCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=back_keyboard(MenuCB(action="menu").pack()),
        ):
            await state.clear()
            await _show_seasons(callback, bot, app, callback_data.page)

    @router.callback_query(ResultCB.filter(F.action == "season"))
    async def on_results_season(
        callback: CallbackQuery,
        callback_data: ResultCB,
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
                MenuCB(action="results").pack(), label="⬅️ К результатам"
            ),
        ):
            await state.clear()
            season = await app.seasons.get(callback_data.season_id)
            if season is None:
                await _answer(callback, "Сезон не найден в базе данных.", show_alert=True)
                await _show_seasons(callback, bot, app, 1)
                return
            facts = await app.results.season_facts(season.id)
            results_list = await app.results.list_results(season.id)
            results = {item.match_id: item for item in results_list}
            revisions = await app.results.draft_revisions(season.id)
            awaiting = sum(
                1
                for item in facts
                if item.match_id not in results
                and item.status == "awaiting_result"
            )
            confirmed = sum(
                1
                for item in facts
                if item.match_id in results or item.status in ("finished", "cancelled")
            )
            rounds_count = len({(item.stage, item.round_id) for item in facts})
            text = format_season_overview(season, facts, results, set(revisions))
            markup = season_overview_keyboard(
                season.id,
                all_count=len(facts),
                awaiting_count=awaiting,
                confirmed_count=confirmed,
                rounds_count=rounds_count,
            )
            await show(callback, bot, text, markup)

    @router.callback_query(ResultCB.filter(F.action == "list"))
    async def on_results_list(
        callback: CallbackQuery,
        callback_data: ResultCB,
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
                MenuCB(action="results").pack(), label="⬅️ К результатам"
            ),
        ):
            await state.clear()
            season = await app.seasons.get(callback_data.season_id)
            if season is None:
                await _answer(callback, "Сезон не найден в базе данных.", show_alert=True)
                await _show_seasons(callback, bot, app, 1)
                return
            facts = await app.results.season_facts(season.id)
            results = {
                item.match_id: item for item in await app.results.list_results(season.id)
            }
            revisions = await app.results.draft_revisions(season.id)
            filter_key = (callback_data.value or "all").strip() or "all"
            if filter_key == "awaiting":
                now = datetime.now(UTC)
                zone = ZoneInfo(season.settings.timezone)
                selected = [
                    item for item in facts if item.match_id not in results and (
                        item.status == "awaiting_result" or (
                            item.status in {"scheduled", "postponed"}
                            and datetime.combine(item.match_date, item.start_time, zone) <= now
                        )
                    ) and item.home_participant_id is not None and item.away_participant_id is not None
                ]
            elif filter_key == "finished":
                selected = [item for item in facts if item.match_id in results]
            elif filter_key.startswith("r~"):
                try:
                    round_number = int(filter_key[2:])
                except ValueError:
                    round_number = -1
                selected = [
                    item for item in facts if item.round_number == round_number
                ]
            else:
                filter_key = "all"
                selected = list(facts)
            page_items, current, pages = slice_page(
                selected, callback_data.page, MATCHES_PER_PAGE
            )
            text = format_match_list(
                season,
                page_items,
                results,
                revisions,
                filter_key,
                current,
                pages,
                len(selected),
            )
            markup = match_list_keyboard(
                season.id,
                page_items,
                results_by_match=results,
                drafts=revisions,
                filter_key=filter_key,
                page=current,
                pages=pages,
            )
            await show(callback, bot, text, markup)

    @router.callback_query(ResultCB.filter(F.action == "rounds"))
    async def on_results_rounds(
        callback: CallbackQuery,
        callback_data: ResultCB,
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
                MenuCB(action="results").pack(), label="⬅️ К результатам"
            ),
        ):
            await state.clear()
            season = await app.seasons.get(callback_data.season_id)
            if season is None:
                await _answer(callback, "Сезон не найден в базе данных.", show_alert=True)
                await _show_seasons(callback, bot, app, 1)
                return
            facts = await app.results.season_facts(season.id)
            counts: dict[int, int] = {}
            for item in facts:
                counts[item.round_number] = counts.get(item.round_number, 0) + 1
            rounds = sorted(counts.items())
            page_items, current, pages = slice_page(
                rounds, callback_data.page, ROUNDS_PER_PAGE
            )
            text = format_rounds_screen(season, page_items, current, pages)
            markup = rounds_keyboard(season.id, page_items, page=current, pages=pages)
            await show(callback, bot, text, markup)

    # --- Текстовые подсказки --------------------------------------------------

    async def _prompt_input(
        callback: CallbackQuery,
        bot: Bot,
        state: FSMContext,
        *,
        data: dict[str, Any],
        cancel_callback: str,
        title: str,
        hint: str,
    ) -> None:
        await state.clear()
        await state.set_state(ResultsStates.input)
        await state.set_data({**data, "cancel_callback": cancel_callback})
        await show(
            callback,
            bot,
            format_waiting_input(title, hint),
            prompt_input_keyboard(cancel_callback),
        )

    # --- Карточка матча и результата -----------------------------------------

    @router.callback_query(ResultMatchCB.filter(F.action == "more"))
    async def on_result_more(
        callback: CallbackQuery, callback_data: ResultMatchCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        async with safe_callback(callback, bot, app):
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            bundle = await app.results.get_result_by_match(facts.match_id)
            await show(callback, bot, "<b>Дополнительно</b>", match_card_keyboard(
                facts, result=bundle, draft_revision=draft.revision if draft else None, advanced=True,
                origin=callback_data.value, page=callback_data.page,
            ))

    @router.callback_query(ResultMatchCB.filter(F.action == "view"))
    async def on_match_view(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            text, markup = await _match_view_parts(
                app, facts, origin=callback_data.value or "awaiting", page=callback_data.page,
            )
            await show(callback, bot, text, markup)

    @router.callback_query(ResultMatchCB.filter(F.action == "result"))
    async def on_match_result(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            bundle = await app.results.get_bundle_by_match(facts.match_id)
            if bundle is None:
                await _answer(callback, "Результат ещё не подтверждён.", show_alert=True)
                await _render_match_view(callback, bot, app, facts)
                return
            publication = await app.results.get_result_publication(bundle.result.id)
            text = format_result_card(facts, bundle, publication=publication)
            markup = result_card_keyboard(
                facts, bundle.result, publication=publication
            )
            await show(callback, bot, text, markup)

    @router.callback_query(ResultMatchCB.filter(F.action == "history"))
    async def on_match_history(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            records = await app.results.history_by_match(
                facts.match_id, limit=HISTORY_LIMIT
            )
            text = format_history_list(facts, records, limit=HISTORY_LIMIT)
            await show(
                callback,
                bot,
                text,
                result_history_keyboard(facts.match_id),
            )

    @router.callback_query(ResultMatchCB.filter(F.action == "cancel_prompt"))
    async def on_cancel_prompt(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            result = await app.results.get_result_by_match(facts.match_id)
            if result is None:
                await _answer(callback, "Результат уже отменён или не найден.", show_alert=True)
                await _render_match_view(callback, bot, app, facts)
                return
            text = format_cancel_result_confirm(facts, result)
            await show(
                callback,
                bot,
                text,
                cancel_result_keyboard(facts.match_id),
            )

    @router.callback_query(ResultMatchCB.filter(F.action == "cancel_do"))
    async def on_cancel_do(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            result = await app.results.get_result_by_match(facts.match_id)
            if result is None:
                await _answer(callback, "Результат уже отменён или не найден.", show_alert=True)
                await _render_match_view(callback, bot, app, facts)
                return
            warnings = await app.results.cancel_result(
                result.id,
                actor_id=callback.from_user.id,
                reason="Отмена через интерфейс администратора",
            )
            text = format_operation_result(
                "🗑 Результат отменён",
                [
                    f"Матч #{facts.match_id}: результат удалён, матч возвращён в ожидание "
                    "результата. Связанные пары плей-офф автоматически не менялись."
                ],
                warnings,
            )
            await show(
                callback,
                bot,
                text,
                operation_back_keyboard(facts.match_id),
                toast="Результат отменён.",
            )

    # --- Технические результаты ------------------------------------------------

    @router.callback_query(ResultMatchCB.filter(F.action == "tech"))
    async def on_tech_screen(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            text = format_tech_screen(facts, has_draft=draft is not None)
            await show(callback, bot, text, tech_keyboard(facts.match_id))

    @router.callback_query(ResultMatchCB.filter(F.action == "tech_do"))
    async def on_tech_do(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            kind = callback_data.value or ""
            if kind not in ("technical_home_loss", "technical_away_loss", KIND_CANCELLED):
                raise ResultDraftError("Неизвестный тип технического результата.")
            facts = await _load_facts(app, callback_data.match_id)
            text = format_tech_confirm(facts, kind)
            await show(
                callback,
                bot,
                text,
                tech_confirm_keyboard(facts.match_id, kind),
            )

    @router.callback_query(ResultMatchCB.filter(F.action == "tech_confirm"))
    async def on_tech_confirm(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            kind = callback_data.value or ""
            facts = await _load_facts(app, callback_data.match_id)
            record, warnings = await app.results.set_technical_result(
                facts.match_id, kind, actor_id=callback.from_user.id
            )
            if record.kind == KIND_CANCELLED:
                messages = [
                    f"Матч #{facts.match_id} отменён: счёт не начисляется, очки в таблицу "
                    "не попадают, индивидуальная статистика не создаётся."
                ]
            else:
                messages = [
                    f"Матч #{facts.match_id}: {KIND_LABELS.get(record.kind, record.kind)} — "
                    f"итог {record.home_score}:{record.away_score}. Индивидуальная статистика "
                    "не создаётся."
                ]
            text = format_operation_result(
                "🛠 Технический результат сохранён", messages, warnings
            )
            await show(
                callback,
                bot,
                text,
                operation_back_keyboard(facts.match_id),
                toast="Технический результат сохранён.",
            )

    # --- Ручной ввод и новый черновик -----------------------------------------

    @router.callback_query(ResultMatchCB.filter(F.action.in_({"manual_text", "quick_import"})))
    async def on_manual_text(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            facts = await _load_facts(app, callback_data.match_id)
            cancel = ResultMatchCB(
                action="view", match_id=facts.match_id
            ).pack()
            hint = (
                "Формат (каждая строка отдельно):\n"
                "1т: 5:2\n2т: 0:1\n"
                f"{facts.home_label}:\n"
                "Никнейм | Позиция | голы | ассисты | сейвы\n"
                f"{facts.away_label}:\n"
                "Никнейм | Позиция | голы | ассисты | сейвы"
            )
            quick_import = callback_data.action == "quick_import"
            if quick_import:
                hint = (
                    "Пришлите готовую статистику одним сообщением. Если есть черновик, "
                    "импорт заменит его содержимое и сверит игроков с введённым составом.\n\n"
                    f"{facts.home_label} — {facts.away_label}\n"
                    "Счёт: 8:0\nТаймы: 6:0, 2:0\n"
                    "Удары: 292:112\nВ створ: 29:3\nВладение: 71,5:27,5\n\n"
                    f"{facts.home_label}:\nНикнейм | ЦП | 1+0+1\n\n"
                    f"{facts.away_label}:\nНикнейм | ГК | 0+0+0\n\n"
                    "Командная статистика необязательна. Для замены под заголовком клуба "
                    "укажите «Замена: Старый → Новый (2-й тайм)»."
                )
            await _prompt_input(
                callback,
                bot,
                state,
                data={"kind": callback_data.action, "match_id": facts.match_id},
                cancel_callback=cancel,
                title="Импорт результата" if quick_import else "Ручной ввод результата",
                hint=hint,
            )

    @router.callback_query(ResultMatchCB.filter(F.action == "editor_new"))
    async def on_editor_new(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                payload = new_draft_payload(
                    facts.match_id, home_label=facts.home_label, away_label=facts.away_label,
                )
                for item in payload.halves:
                    item.home_score = item.away_score = None
                draft = await app.results.save_draft(
                    match_id=facts.match_id, season_id=facts.season_id, source=SOURCE_MANUAL,
                    payload=payload, created_by=callback.from_user.id,
                )
            if callback_data.value == "lineups":
                title, hint = INPUT_HINTS["lineups"]
                await _prompt_input(
                    callback, bot, state, data={"kind": "lineups", "match_id": facts.match_id, "page": 1},
                    cancel_callback=f"match:lineups:{facts.match_id}:1:", title=title, hint=hint,
                )
                return
            await _show_editor(
                callback,
                bot,
                app,
                facts,
                draft,
                toast="Создан пустой черновик.",
            )

    @router.callback_query(ResultMatchCB.filter(F.action == "edit_start"))
    async def on_edit_start(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            result = await app.results.get_result_by_match(facts.match_id)
            if result is None:
                await _answer(callback, "Результат ещё не подтверждён.", show_alert=True)
                await _render_match_view(callback, bot, app, facts)
                return
            if result.kind != KIND_NORMAL:
                await _answer(
                    callback,
                    "Исправлять можно только обычный подтверждённый результат. "
                    "Технический результат отмените и оформите заново.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            draft = await app.results.get_draft(facts.match_id)
            if draft is not None and draft.edit_result_id == result.id:
                await _show_editor(
                    callback,
                    bot,
                    app,
                    facts,
                    draft,
                    toast="Продолжение исправления черновика.",
                )
                return
            bundle = await app.results.get_bundle(result.id)
            if bundle is None:
                raise NotFoundError("Подтверждённый результат не найден.")
            payload = payload_from_bundle(bundle, facts)
            source = SOURCE_OCR if result.source == SOURCE_OCR else SOURCE_MANUAL
            draft = await app.results.save_draft(
                match_id=facts.match_id,
                season_id=facts.season_id,
                source=source,
                payload=payload,
                created_by=callback.from_user.id,
                edit_result_id=result.id,
            )
            await _show_editor(
                callback,
                bot,
                app,
                facts,
                draft,
                toast="Черновик исправления создан из подтверждённого результата.",
            )

    # --- Загрузка скриншотов (OCR) -------------------------------------------

    @router.callback_query(ResultMatchCB.filter(F.action == "upload"))
    async def on_match_upload(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            raw_value = (callback_data.value or "").strip()
            if raw_value in ("1", "2"):
                await _start_upload(
                    callback,
                    bot,
                    state,
                    app,
                    facts,
                    draft,
                    int(raw_value),
                    cancel_callback=ResultMatchCB(
                        action="upload", match_id=facts.match_id, value=""
                    ).pack(),
                )
                return
            records = await app.results.draft_ocr(draft.id) if draft is not None else []
            text = format_upload_screen(
                facts, records, has_draft=draft is not None
            )
            markup = upload_keyboard(
                facts.match_id,
                selected_half=1,
                recognized_halves=_draft_ocr_halves(records),
                has_draft=draft is not None,
            )
            await show(callback, bot, text, markup)

    @router.callback_query(ResultEditCB.filter(F.action == "upload"))
    async def on_editor_upload(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            half = int(callback_data.value) if callback_data.value in ("1", "2") else 1
            await _start_upload(
                callback,
                bot,
                state,
                app,
                facts,
                draft,
                half,
                cancel_callback=ResultEditCB(
                    action="open", match_id=facts.match_id
                ).pack(),
            )

    @router.callback_query(ResultMatchCB.filter(F.action == "choose_side"))
    async def on_choose_side(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            parts = (callback_data.value or "").split("~", 1)
            if len(parts) != 2 or parts[0] not in ("1", "2") or parts[1] not in SIDES:
                raise ResultDraftError("Некорректный выбор стороны — откройте загрузку заново.")
            half = int(parts[0])
            side = parts[1]
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — загрузите скриншот заново.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            records = await app.results.draft_ocr(draft.id)
            record = next((item for item in records if item.half == half), None)
            if record is None:
                await _answer(
                    callback,
                    f"Скриншот {HALF_LABELS[half].lower()} не найден — загрузите его заново.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            page = _page_for_side(record)
            chosen = apply_page_side(page, left_side=side, half=half)
            payload = _payload_from_draft(draft, facts.match_id)
            half_warnings = apply_parsed_half(payload, half, chosen)
            _merge_notes(payload, half_warnings)
            saved = await app.results.save_draft(
                match_id=facts.match_id,
                season_id=facts.season_id,
                source=SOURCE_OCR,
                payload=payload,
                created_by=callback.from_user.id,
                edit_result_id=draft.edit_result_id,
            )
            await app.results.save_draft_ocr(
                saved.id,
                half,
                source_kind=record.source_kind,
                file_id=record.file_id,
                file_unique_id=record.file_unique_id,
                file_name=record.file_name,
                mime_type=record.mime_type,
                file_size=record.file_size,
                engine=record.engine,
                duration_ms=record.duration_ms,
                raw=record.raw,
                parsed=chosen,
            )
            team = facts.home_label if side == SIDE_HOME else facts.away_label
            await _show_editor(
                callback,
                bot,
                app,
                facts,
                saved,
                toast=f"Слева «{team}» — данные тайма применены.",
            )

    @router.message(ResultsStates.upload)
    async def on_upload_message(
        message: Message,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(message.from_user.id if message.from_user else None, app)
        data = await state.get_data()
        match_id = data.get("match_id")
        half = data.get("half")
        cancel_callback = (
            data.get("cancel_callback")
            or ResultMatchCB(action="view", match_id=match_id or 0).pack()
        )
        if not isinstance(match_id, int) or half not in (1, 2):
            await state.clear()
            await message.answer(
                "Сессия устарела. Откройте раздел «⚽ Результаты» заново."
            )
            return
        facts = await app.results.match_facts(match_id)
        if facts is None:
            await state.clear()
            await message.answer("Матч не найден в текущей версии расписания.")
            return
        half = int(half)
        file_id: str | None = None
        source_kind = ""
        file_meta: dict[str, Any] = {}
        if message.photo:
            photo = message.photo[-1]
            file_id = photo.file_id
            source_kind = "photo"
            file_meta = {
                "file_id": photo.file_id,
                "file_unique_id": photo.file_unique_id,
                "file_name": "",
                "mime_type": "image/jpeg",
                "file_size": int(photo.file_size or 0),
            }
        elif message.document is not None:
            document = message.document
            mime = (document.mime_type or "").lower()
            if mime and not mime.startswith("image/"):
                await message.answer(
                    "Это не изображение. Отправьте скриншот фото или файлом "
                    "(PNG/JPG/WEBP/BMP).",
                    reply_markup=prompt_input_keyboard(cancel_callback),
                    parse_mode="HTML",
                )
                return
            file_id = document.file_id
            source_kind = "document"
            file_meta = {
                "file_id": document.file_id,
                "file_unique_id": document.file_unique_id,
                "file_name": document.file_name or "",
                "mime_type": document.mime_type or "",
                "file_size": int(document.file_size or 0),
            }
        else:
            await message.answer(
                "Нужен скриншот: отправьте изображение как фото или файл "
                "(PNG/JPG/WEBP/BMP) до 10 МБ.",
                reply_markup=prompt_input_keyboard(cancel_callback),
                parse_mode="HTML",
            )
            return
        assert file_id is not None
        if int(file_meta.get("file_size", 0) or 0) > MAX_SCREENSHOT_BYTES:
            await _upload_fail(
                message,
                state,
                app,
                facts,
                f"Файл больше {MAX_SCREENSHOT_BYTES // (1024 * 1024)} МБ — уменьшите "
                "изображение или введите результат вручную.",
            )
            return
        buffer = io.BytesIO()
        try:
            await bot.download(file_id, destination=buffer, timeout=DOWNLOAD_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - сеть/Telegram могут не отдать файл
            logger.exception("Не удалось скачать скриншот матча #%s", match_id)
            await _upload_fail(
                message,
                state,
                app,
                facts,
                "Не удалось скачать файл из Telegram. Попробуйте ещё раз или введите "
                "результат вручную.",
            )
            return
        image_bytes = buffer.getvalue()
        if len(image_bytes) > MAX_SCREENSHOT_BYTES:
            await _upload_fail(
                message,
                state,
                app,
                facts,
                f"Файл больше {MAX_SCREENSHOT_BYTES // (1024 * 1024)} МБ — уменьшите "
                "изображение или введите результат вручную.",
            )
            return
        if not image_bytes:
            await _upload_fail(
                message,
                state,
                app,
                facts,
                "Файл пустой — загрузите скриншот заново.",
            )
            return
        try:
            rec = await app.ocr.recognize(image_bytes, half=half, facts=facts)
        except OcrUnavailableError as exc:
            await _upload_fail(
                message,
                state,
                app,
                facts,
                f"OCR недоступен: {exc} Введите результат вручную или настройте движок.",
            )
            return
        except OcrTimeoutError as exc:
            await _upload_fail(message, state, app, facts, str(exc))
            return
        except (OcrError, ValueError) as exc:
            await _upload_fail(message, state, app, facts, str(exc))
            return
        except Exception:  # noqa: BLE001 - сбой OCR не должен ронять бота
            logger.exception("Неожиданная ошибка OCR матча #%s", match_id)
            await _upload_fail(
                message,
                state,
                app,
                facts,
                "Не удалось распознать скриншот. Попробуйте ещё раз или введите "
                "результат вручную.",
            )
            return
        try:
            draft = await app.results.get_draft(match_id)
            payload = (
                _payload_from_draft(draft, match_id)
                if draft is not None
                else new_draft_payload(
                    match_id,
                    home_label=facts.home_label,
                    away_label=facts.away_label,
                )
            )
            recognized_side = (
                rec.left_side
                if rec.left_side in SIDES
                else rec.parsed.get("left_side")
            )
            if rec.parsed.get("touch_football"):
                if draft is None:
                    for item in payload.halves:
                        item.home_score = item.away_score = None
                if recognized_side not in SIDES:
                    pending = payload.half(half)
                    pending.left_side = pending.home_score = pending.away_score = None
            if recognized_side in SIDES and rec.parsed.get("left_side") in SIDES:
                half_warnings = apply_parsed_half(payload, half, rec.parsed)
                _merge_notes(payload, half_warnings)
            saved = await app.results.save_draft(
                match_id=match_id,
                season_id=facts.season_id,
                source=SOURCE_OCR,
                payload=payload,
                created_by=message.from_user.id if message.from_user else 0,
                edit_result_id=draft.edit_result_id if draft is not None else None,
            )
            meta = rec.to_ocr_meta(source_kind=source_kind, file_meta=file_meta)
            raw_meta: dict[str, Any] = dict(meta.get("raw") or {})
            raw_meta["page"] = rec.page
            await app.results.save_draft_ocr(
                saved.id,
                half,
                source_kind=source_kind,
                file_id=file_meta.get("file_id", ""),
                file_unique_id=file_meta.get("file_unique_id", ""),
                file_name=file_meta.get("file_name", ""),
                mime_type=file_meta.get("mime_type", ""),
                file_size=int(file_meta.get("file_size", 0) or 0) or len(image_bytes),
                engine=rec.engine,
                duration_ms=rec.duration_ms,
                raw=raw_meta,
                parsed=dict(rec.parsed or {}),
            )
            await state.clear()
            if recognized_side not in SIDES:
                await message.answer(
                    format_side_choice(
                        facts, half, rec.parsed, side_message=rec.side_message
                    ),
                    reply_markup=side_choice_keyboard(facts, half),
                    parse_mode="HTML",
                )
                return
            records = await app.results.draft_ocr(saved.id)
            report = validate_draft(payload)
            text = format_draft_preview(
                facts,
                payload,
                report,
                source=SOURCE_OCR,
                revision=saved.revision,
                edit_result_id=saved.edit_result_id,
                draft_ocr=records,
            )
            markup = draft_editor_keyboard(
                match_id,
                has_errors=bool(report.errors),
                draft_ocr_halves=_draft_ocr_halves(records),
            )
            await message.answer(text, reply_markup=markup, parse_mode="HTML")
        except LeagueDataError as exc:
            await state.clear()
            await message.answer(
                format_operation_error(str(exc)), parse_mode="HTML"
            )
        except Exception:  # noqa: BLE001 - интерфейс не должен падать
            logger.exception("Ошибка сохранения OCR-черновика матча #%s", match_id)
            await state.clear()
            await message.answer(
                format_operation_error(
                    "Не удалось сохранить распознанный черновик. Попробуйте ещё раз."
                ),
                parse_mode="HTML",
            )

    # --- Текстовый ввод черновика ---------------------------------------------

    @router.message(ResultsStates.input)
    async def on_draft_input(
        message: Message,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(message.from_user.id if message.from_user else None, app)
        data = await state.get_data()
        kind = data.get("kind")
        match_id = data.get("match_id")
        cancel_callback = data.get("cancel_callback") or MenuCB(
            action="results"
        ).pack()
        if not isinstance(kind, str) or not isinstance(match_id, int):
            await state.clear()
            await message.answer(
                "Сессия устарела. Откройте раздел «⚽ Результаты» заново."
            )
            return
        raw = (message.text or "").strip()
        if not raw:
            await message.answer(
                "Отправьте текстовое значение одним сообщением или нажмите «❌ Отмена».",
                reply_markup=prompt_input_keyboard(cancel_callback),
                parse_mode="HTML",
            )
            return
        facts = await app.results.match_facts(match_id)
        if facts is None:
            await state.clear()
            await message.answer("Матч не найден в текущей версии расписания.")
            return
        draft = await app.results.get_draft(match_id)
        quick_import = kind == "quick_import"
        is_manual_text = kind in ("manual_text", "quick_import")
        if draft is None and not is_manual_text:
            await state.clear()
            await message.answer(
                "Черновик не найден — возможно, он уже подтверждён или удалён. "
                "Откройте матч заново.",
                reply_markup=operation_back_keyboard(match_id),
                parse_mode="HTML",
            )
            return
        payload = (
            _payload_from_draft(draft, match_id)
            if draft is not None
            else new_draft_payload(
                match_id,
                home_label=facts.home_label,
                away_label=facts.away_label,
            )
        )
        try:
            if is_manual_text:
                if quick_import:
                    result = await app.results.get_result_by_match(match_id)
                    if result is not None and (draft is None or draft.edit_result_id != result.id):
                        raise ResultDraftError("Результат уже подтверждён. Сначала откройте его исправление.")
                payload, notes = parse_manual_result_text(
                    raw,
                    match_id=match_id,
                    home_label=facts.home_label,
                    away_label=facts.away_label,
                    home_full=facts.home_full_name,
                    away_full=facts.away_full_name,
                    home_aliases=facts.home_tokens,
                    away_aliases=facts.away_tokens,
                    quick_import=quick_import,
                    previous=payload if quick_import and draft is not None else None,
                )
                _merge_notes(payload, notes)
            elif kind == "scores":
                apply_scores(payload, raw)
            elif kind == "team_stats":
                parse_team_stats_text(payload, raw)
            elif kind == "lineups":
                notes = apply_lineups_text(
                    payload,
                    raw,
                    home_full=facts.home_full_name,
                    away_full=facts.away_full_name,
                )
                if draft is not None:
                    for record in await app.results.draft_ocr(draft.id):
                        if record.parsed.get("touch_football") and payload.half(record.half).left_side in SIDES:
                            notes.extend(apply_touch_football_players(payload, record.half, record.parsed))
                _merge_notes(payload, notes)
            elif kind == "add_player":
                add_player_from_text(
                    payload,
                    raw,
                    home_full=facts.home_full_name,
                    away_full=facts.away_full_name,
                )
            elif kind == "player_field":
                prop = data.get("prop")
                key = data.get("key")
                if not isinstance(prop, str) or not isinstance(key, str):
                    raise ResultDraftError(
                        "Сессия устарела — откройте игрока заново."
                    )
                if prop == "rating":
                    if payload.player(key) is None:
                        raise ResultDraftError("Игрок не найден.")
                    if raw.casefold() == "сброс":
                        payload.rating_overrides.pop(key, None)
                    else:
                        payload.rating_overrides[key] = parse_rating_key(raw)
                else:
                    edit_player_field(payload, key, prop, raw)
            else:
                raise ResultDraftError("Неизвестное действие ввода.")
        except (ResultDraftError, ValueError) as exc:
            await message.answer(
                f"⚠️ {esc(str(exc))}\n\nОтправьте значение ещё раз или нажмите «❌ Отмена».",
                reply_markup=prompt_input_keyboard(cancel_callback),
                parse_mode="HTML",
            )
            return
        await state.clear()
        try:
            saved = await app.results.save_draft(
                match_id=match_id,
                season_id=facts.season_id,
                source=SOURCE_MANUAL if is_manual_text or draft is None else draft.source,
                payload=payload,
                created_by=message.from_user.id if message.from_user else 0,
                edit_result_id=draft.edit_result_id if draft is not None else None,
            )
            if is_manual_text and draft is not None:
                await app.results.delete_draft_ocr(saved.id)
            records = await app.results.draft_ocr(saved.id)
            report = validate_draft(payload)
            text = format_draft_preview(
                facts,
                payload,
                report,
                source=saved.source,
                revision=saved.revision,
                edit_result_id=saved.edit_result_id,
                draft_ocr=records,
            )
            markup = draft_editor_keyboard(
                match_id,
                has_errors=bool(report.errors),
                draft_ocr_halves=_draft_ocr_halves(records),
            )
            await message.answer(text, reply_markup=markup, parse_mode="HTML")
        except LeagueDataError as exc:
            await message.answer(format_operation_error(str(exc)), parse_mode="HTML")
        except Exception:  # noqa: BLE001
            logger.exception("Ошибка сохранения черновика матча #%s", match_id)
            await message.answer(
                format_operation_error(
                    "Не удалось сохранить черновик. Попробуйте ещё раз."
                ),
                parse_mode="HTML",
            )

    # --- Редактор черновика ----------------------------------------------------

    @router.callback_query(ResultEditCB.filter(F.action.in_({"mvp_menu", "mvp_set", "rating_refresh"})))
    async def on_draft_ratings(
        callback: CallbackQuery, callback_data: ResultEditCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(callback, bot, app, back_markup=operation_back_keyboard(callback_data.match_id)):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                raise NotFoundError("Черновик не найден.")
            payload = _payload_from_draft(draft, facts.match_id)
            if callback_data.action == "mvp_menu":
                builder = InlineKeyboardBuilder()
                ties = payload.ratings.get("ties", [])
                for player in sorted(payload.players, key=lambda row: row.key not in ties):
                    score = payload.ratings.get("players", {}).get(player.key)
                    mark = "👑 " if payload.ratings.get("mvp") == player.key else ""
                    label = f"{mark}{player.nickname} · {payload.home_label if player.team_side == 'home' else payload.away_label}"
                    if score:
                        label += f" · {rating_label(score['value'])}"
                    builder.button(text=label[:64], callback_data=ResultEditCB(
                        action="mvp_set", match_id=facts.match_id, value=player.key,
                    ))
                builder.button(text="Автоматический выбор", callback_data=ResultEditCB(
                    action="mvp_set", match_id=facts.match_id, value="auto",
                ))
                builder.button(text="⬅️ К черновику", callback_data=ResultEditCB(action="open", match_id=facts.match_id))
                text = "Выберите MVP матча."
                if ties and not payload.mvp_override:
                    text += " Неокруглённые оценки лидеров совпали."
                await show(callback, bot, text, builder.adjust(1).as_markup())
                return
            if callback_data.action == "mvp_set":
                key = callback_data.value
                if key != "auto" and payload.player(key) is None:
                    raise ResultDraftError("Игрок не найден.")
                payload.mvp_override = None if key == "auto" else key
            await _save_and_show_editor(callback, bot, app, facts, draft, payload, toast="Оценки обновлены.")

    @router.callback_query(ResultEditCB.filter(F.action == "open"))
    async def on_editor_open(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            await app.results.refresh_checkin_draft(facts.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            await _show_editor(callback, bot, app, facts, draft)

    @router.callback_query(ResultEditCB.filter(F.action == "players"))
    async def on_editor_players(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            await _show_players_page(
                callback, bot, app, facts, draft, callback_data.page
            )

    @router.callback_query(ResultEditCB.filter(F.action == "player"))
    async def on_editor_player(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            await _show_player_card(
                callback,
                bot,
                app,
                facts,
                draft,
                callback_data.value,
                callback_data.page,
            )

    @router.callback_query(ResultEditCB.filter(F.action == "input"))
    async def on_editor_input(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            value = callback_data.value or ""
            if value in INPUT_HINTS:
                title, hint = INPUT_HINTS[value]
                await _prompt_input(
                    callback,
                    bot,
                    state,
                    data={
                        "kind": value,
                        "match_id": facts.match_id,
                        "page": callback_data.page,
                    },
                    cancel_callback=ResultEditCB(
                        action="open", match_id=facts.match_id
                    ).pack(),
                    title=title,
                    hint=hint,
                )
                return
            prop, separator, key = value.partition("~")
            if not separator or prop not in PLAYER_FIELDS or not key:
                raise ResultDraftError("Неизвестное действие редактора.")
            payload = _payload_from_draft(draft, facts.match_id)
            if payload.player(key) is None:
                raise ResultDraftError(
                    "Игрок не найден в черновике (возможно, он уже удалён)."
                )
            title, hint = FIELD_HINTS[prop]
            await _prompt_input(
                callback,
                bot,
                state,
                data={
                    "kind": "player_field",
                    "match_id": facts.match_id,
                    "prop": prop,
                    "key": key,
                    "page": callback_data.page,
                },
                cancel_callback=ResultEditCB(
                    action="player",
                    match_id=facts.match_id,
                    value=key,
                    page=callback_data.page,
                ).pack(),
                title=f"{title}: {payload.player(key).nickname}",
                hint=hint,
            )

    @router.callback_query(ResultEditCB.filter(F.action == "swap_sides"))
    async def on_editor_swap(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            payload = swap_sides(_payload_from_draft(draft, facts.match_id))
            await _save_and_show_editor(
                callback,
                bot,
                app,
                facts,
                draft,
                payload,
                toast="Стороны хозяев и гостей поменяны местами.",
            )

    @router.callback_query(ResultEditCB.filter(F.action == "player_team"))
    async def on_editor_player_team(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            payload = _payload_from_draft(draft, facts.match_id)
            player = payload.player(callback_data.value)
            if player is None:
                raise ResultDraftError(
                    "Игрок не найден в черновике (возможно, он уже удалён)."
                )
            team = facts.home_label if player.team_side == SIDE_HOME else facts.away_label
            text = (
                f"🔁 <b>Сменить команду игрока «{esc(player.nickname)}»</b>\n\n"
                f"Текущая команда: «{esc(team)}».\n\nВыберите новую команду:"
            )
            markup = _team_picker_keyboard(
                facts, player.key, player.team_side, callback_data.page
            )
            await show(callback, bot, text, markup)

    @router.callback_query(ResultEditCB.filter(F.action == "player_team_set"))
    async def on_editor_player_team_set(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            key, separator, side = (callback_data.value or "").partition("~")
            if not separator or side not in SIDES:
                raise ResultDraftError("Некорректный выбор команды.")
            payload = _payload_from_draft(draft, facts.match_id)
            if payload.player(key) is None:
                raise ResultDraftError(
                    "Игрок не найден в черновике (возможно, он уже удалён)."
                )
            edit_player_field(
                payload, key, "team_side", "хозяева" if side == SIDE_HOME else "гости"
            )
            saved = await app.results.save_draft(
                match_id=facts.match_id,
                season_id=facts.season_id,
                source=draft.source,
                payload=payload,
                created_by=callback.from_user.id,
                edit_result_id=draft.edit_result_id,
            )
            team = facts.home_label if side == SIDE_HOME else facts.away_label
            await _show_player_card(
                callback,
                bot,
                app,
                facts,
                saved,
                key,
                callback_data.page,
                toast=f"Игрок перенесён в команду «{team}».",
            )

    @router.callback_query(ResultEditCB.filter(F.action == "merge_pick"))
    async def on_editor_merge_pick(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            payload = _payload_from_draft(draft, facts.match_id)
            player = payload.player(callback_data.value)
            if player is None:
                raise ResultDraftError(
                    "Игрок не найден в черновике (возможно, он уже удалён)."
                )
            candidates = [
                item
                for item in payload.players_for(player.team_side)
                if item.key != player.key
            ]
            text = format_merge_picker(payload, player, candidates)
            markup = merge_picker_keyboard(
                facts.match_id, player.key, candidates, page=callback_data.page
            )
            await show(callback, bot, text, markup)

    @router.callback_query(ResultEditCB.filter(F.action == "merge_do"))
    async def on_editor_merge_do(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            key_a, separator, key_b = (callback_data.value or "").partition("~")
            if not separator or not key_a or not key_b:
                raise ResultDraftError("Выберите две разные записи игрока.")
            payload = _payload_from_draft(draft, facts.match_id)
            merged = merge_players(payload, key_a, key_b)
            saved = await app.results.save_draft(
                match_id=facts.match_id,
                season_id=facts.season_id,
                source=draft.source,
                payload=payload,
                created_by=callback.from_user.id,
                edit_result_id=draft.edit_result_id,
            )
            await _show_player_card(
                callback,
                bot,
                app,
                facts,
                saved,
                merged.key,
                callback_data.page,
                toast="Записи игрока объединены.",
            )

    @router.callback_query(ResultEditCB.filter(F.action == "player_delete_prompt"))
    async def on_editor_delete_prompt(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            payload = _payload_from_draft(draft, facts.match_id)
            player = payload.player(callback_data.value)
            if player is None:
                raise ResultDraftError(
                    "Игрок не найден в черновике (возможно, он уже удалён)."
                )
            text = format_delete_player_confirm(payload, player)
            markup = player_delete_keyboard(
                facts.match_id, player.key, page=callback_data.page
            )
            await show(callback, bot, text, markup)

    @router.callback_query(ResultEditCB.filter(F.action == "player_delete"))
    async def on_editor_player_delete(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            payload = _payload_from_draft(draft, facts.match_id)
            delete_player(payload, callback_data.value)
            saved = await app.results.save_draft(
                match_id=facts.match_id,
                season_id=facts.season_id,
                source=draft.source,
                payload=payload,
                created_by=callback.from_user.id,
                edit_result_id=draft.edit_result_id,
            )
            await _show_players_page(
                callback,
                bot,
                app,
                facts,
                saved,
                callback_data.page,
                toast="Игрок удалён из черновика.",
            )

    @router.callback_query(ResultEditCB.filter(F.action == "discard_prompt"))
    async def on_editor_discard_prompt(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            text = format_discard_confirm(facts, draft.revision)
            markup = draft_discard_keyboard(facts.match_id, can_confirm=True)
            await show(callback, bot, text, markup)

    @router.callback_query(ResultEditCB.filter(F.action == "discard_confirm"))
    async def on_editor_discard_confirm(
        callback: CallbackQuery,
        callback_data: ResultEditCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            deleted = await app.results.delete_draft(facts.match_id)
            if not deleted:
                await _answer(callback, "Черновик уже удалён.", show_alert=True)
                await _render_match_view(callback, bot, app, facts)
                return
            text = format_discard_done(facts)
            await show(
                callback,
                bot,
                text,
                operation_back_keyboard(facts.match_id),
                toast="Черновик удалён.",
            )

    # --- Подтверждение результата ---------------------------------------------

    @router.callback_query(ResultMatchCB.filter(F.action == "confirm"))
    async def on_confirm_screen(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Черновик не найден — возможно, он уже подтверждён или удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            payload = _payload_from_draft(draft, facts.match_id)
            report = validate_draft(payload)
            records = await app.results.draft_ocr(draft.id)
            text = format_confirm_screen(
                facts,
                payload,
                report,
                source=draft.source,
                revision=draft.revision,
                edit_result_id=draft.edit_result_id,
                draft_ocr=records,
            )
            markup = confirm_result_keyboard(
                facts.match_id,
                can_confirm=report.ok,
                has_warnings=_has_warnings(payload, report),
            )
            await show(callback, bot, text, markup)

    @router.callback_query(ResultMatchCB.filter(F.action == "confirm_do"))
    async def on_confirm_do(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            draft = await app.results.get_draft(facts.match_id)
            if draft is None:
                await _answer(
                    callback,
                    "Результат уже подтверждён или черновик удалён.",
                    show_alert=True,
                )
                await _render_match_view(callback, bot, app, facts)
                return
            payload = _payload_from_draft(draft, facts.match_id)
            report = validate_draft(payload)
            records = await app.results.draft_ocr(draft.id)
            has_warnings = _has_warnings(payload, report)
            if report.errors:
                await _answer(
                    callback,
                    "В черновике есть ошибки — исправьте их перед подтверждением.",
                    show_alert=True,
                )
                text = format_confirm_screen(
                    facts,
                    payload,
                    report,
                    source=draft.source,
                    revision=draft.revision,
                    edit_result_id=draft.edit_result_id,
                    draft_ocr=records,
                )
                markup = confirm_result_keyboard(
                    facts.match_id, can_confirm=False, has_warnings=has_warnings
                )
                await _render(callback, bot, text, markup)
                return
            if has_warnings and callback_data.value != "accept_warnings":
                await _answer(
                    callback,
                    "Есть предупреждения — подтвердите их кнопкой "
                    "«Подтвердить с предупреждениями».",
                    show_alert=True,
                )
                text = format_confirm_screen(
                    facts,
                    payload,
                    report,
                    source=draft.source,
                    revision=draft.revision,
                    edit_result_id=draft.edit_result_id,
                    draft_ocr=records,
                )
                markup = confirm_result_keyboard(
                    facts.match_id, can_confirm=True, has_warnings=True
                )
                await _render(callback, bot, text, markup)
                return
            ocr_meta = [
                _ocr_meta(item)
                for item in records
                if isinstance(item.parsed, Mapping)
                and item.parsed.get("left_side") in SIDES
            ]
            source = SOURCE_OCR if draft.source == SOURCE_OCR else SOURCE_MANUAL
            if draft.edit_result_id is not None:
                result, warnings = await app.results.update_result(
                    draft.edit_result_id,
                    payload,
                    actor_id=callback.from_user.id,
                    source=source,
                    ocr_meta=ocr_meta,
                )
                title = "✅ Результат исправлен"
                toast = "Результат исправлен."
            else:
                result, warnings = await app.results.confirm_result(
                    match_id=facts.match_id,
                    payload=payload,
                    kind=KIND_NORMAL,
                    source=source,
                    actor_id=callback.from_user.id,
                    ocr_meta=ocr_meta or None,
                )
                title = "✅ Результат подтверждён"
                toast = "Результат подтверждён."
            bundle = await app.results.get_bundle(result.id)
            if bundle is None:
                raise NotFoundError("Сохранённый результат не найден.")
            text = format_result_card(facts, bundle, title=title, warnings=warnings)
            markup = result_card_keyboard(facts, result)
            await show(callback, bot, text, markup, toast=toast)

    # --- Посты результата ------------------------------------------------------

    @router.callback_query(ResultMatchCB.filter(F.action == "posts"))
    async def on_result_posts(
        callback: CallbackQuery,
        callback_data: ResultMatchCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(callback_data.match_id),
        ):
            await state.clear()
            facts = await _load_facts(app, callback_data.match_id)
            bundle = await app.results.get_bundle_by_match(facts.match_id)
            if bundle is None:
                await _answer(callback, "Результат ещё не подтверждён.", show_alert=True)
                await _render_match_view(callback, bot, app, facts)
                return
            if bundle.result.kind == KIND_CANCELLED:
                raise PostBuildError("Матч отменён — пост результата не формируется.")
            await _show_posts_panel(callback, bot, app, facts, bundle)

    @router.callback_query(ResultPublishCB.filter(F.action == "method"))
    async def on_publish_method(
        callback: CallbackQuery,
        callback_data: ResultPublishCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(0),
        ):
            await state.clear()
            method = callback_data.method
            if method not in (METHOD_BOT_API, METHOD_TELETHON):
                raise UnsupportedPublishMethodError(
                    f"Неизвестный способ публикации: {method!r}."
                )
            result = await app.results.get_result(callback_data.result_id)
            if result is None:
                raise NotFoundError("Результат не найден — возможно, он отменён.")
            facts = await _load_facts(app, result.match_id)
            bundle = await app.results.get_bundle(result.id)
            if bundle is None:
                raise NotFoundError("Подтверждённый результат не найден.")
            destination = app.routing.current
            await app.routing.authorize(destination.token, facts.season_id)
            message = await _build_result_post(app, bot, facts, bundle)
            preview = await send_native_preview(
                bot, callback.from_user.id, message, app.settings.secret_values(),
            )
            await state.set_data({
                "result_post": {
                    "id": result.id, "updated_at": result.updated_at.isoformat(), "method": method,
                    "destination": destination.token,
                    "text": message.text, "entities": message.entities_json(),
                },
            })
            text = format_channel_confirm(
                facts,
                message.text,
                method=method,
                channel_id=str(app.routing.current.channel),
                premium_count=premium_count(message),
                formatting_count=formatting_count(message),
            )
            if preview.warning:
                text += f"\n\n⚠️ {esc(preview.warning)}"
            markup = publish_result_confirm_keyboard(
                result.id, facts.match_id, method
            )
            await show(callback, bot, text, markup)

    @router.callback_query(ResultPublishCB.filter(F.action == "confirm"))
    async def on_publish_confirm(
        callback: CallbackQuery,
        callback_data: ResultPublishCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(0),
        ):
            pending = (await state.get_data()).get("result_post")
            await state.clear()
            method = callback_data.method
            result = await app.results.get_result(callback_data.result_id)
            if result is None:
                raise NotFoundError("Результат не найден — возможно, он отменён.")
            facts = await _load_facts(app, result.match_id)
            bundle = await app.results.get_bundle(result.id)
            if bundle is None:
                raise NotFoundError("Подтверждённый результат не найден.")
            if method not in (METHOD_BOT_API, METHOD_TELETHON):
                raise UnsupportedPublishMethodError(
                    f"Неизвестный способ публикации: {method!r}."
                )
            if (
                not isinstance(pending, dict) or pending.get("id") != result.id
                or pending.get("method") != method or pending.get("updated_at") != result.updated_at.isoformat()
            ):
                raise LeagueDataError("Предпросмотр устарел. Откройте меню постов и выберите способ публикации.")
            message = FormattedMessage.from_storage(pending["text"], pending["entities"])
            previous = await app.results.get_result_publication(result.id)
            if previous and previous.status in {"sent", "verified"} and previous.updated_at >= result.updated_at:
                raise LeagueDataError("Результат уже опубликован в этом канале.")
            report = await app.publishing.publish_formatted(
                message, method, bot, expected=pending["destination"], season_id=facts.season_id,
                delivery_key=f"result:{result.id}:{result.updated_at.isoformat()}",
            )
            outcome = report.outcome
            status = "sent" if outcome.sent else "failed"
            error = None if outcome.sent else (outcome.error or "Публикация не выполнена")
            channel_id = outcome.channel_id or str(app.routing.current.channel)
            await app.results.save_result_publication(
                result.id,
                channel_id=channel_id,
                method=method,
                status=status,
                message_id=outcome.message_id,
                publication_attempt_id=report.record_id,
                error=error,
                actor_id=callback.from_user.id,
            )
            text = format_publish_report(report, title="Публикация поста результата")
            markup = posts_after_publish_keyboard(facts.match_id, result.id)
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

    @router.callback_query(ResultPublishCB.filter(F.action == "transfer"))
    async def on_publish_transfer(
        callback: CallbackQuery,
        callback_data: ResultPublishCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        async with safe_callback(
            callback,
            bot,
            app,
            back_markup=operation_back_keyboard(0),
        ):
            await state.clear()
            result = await app.results.get_result(callback_data.result_id)
            if result is None:
                raise NotFoundError("Результат не найден — возможно, он отменён.")
            facts = await _load_facts(app, result.match_id)
            bundle = await app.results.get_bundle(result.id)
            if bundle is None:
                raise NotFoundError("Подтверждённый результат не найден.")
            text_for_market = build_transfermarkt_text(bundle, facts)
            await bot.send_message(
                chat_id=callback.from_user.id,
                text=_transfer_pre(text_for_market),
                parse_mode="HTML",
            )
            text = format_transfermarkt_panel(facts, text_for_market)
            markup = posts_keyboard(facts.match_id, result.id)
            await show(
                callback,
                bot,
                text,
                markup,
                toast="Текст отправлен отдельным сообщением.",
            )


__all__ = ["ResultsStates", "register_results_handlers"]
