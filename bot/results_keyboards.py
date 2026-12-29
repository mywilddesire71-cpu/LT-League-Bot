"""Inline-клавиатуры Phase 04: результаты, OCR, редактор, таблица, плей-офф, посты."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import (
    MatchCB,
    MenuCB,
    ResultCB,
    ResultEditCB,
    ResultMatchCB,
    ResultPlayoffCB,
    ResultPublishCB,
    StandingsCB,
    StandingsPublishCB,
)
from database.league_repositories import SeasonRecord
from database.results_records import MatchResultRecord, PlayoffTieOutcomeRecord
from database.schedule_records import PlayoffTieRecord
from publishers.base import METHOD_BOT_API, METHOD_TELETHON
from services.league_models import SEASON_STATUS_LABELS
from services.playoff_logic import (
    METHOD_ADMIN_DECISION,
    METHOD_AGGREGATE,
    METHOD_SHOOTOUT,
    TieEvaluation,
)
from services.result_models import (
    HALF_LABELS,
    KIND_CANCELLED,
    KIND_NORMAL,
    KIND_TECH_AWAY_LOSS,
    KIND_TECH_HOME_LOSS,
    SIDE_AWAY,
    SIDE_HOME,
    PlayerDraft,
)
from services.standings import criteria_title, next_criteria


def slice_value(round_number: int | None) -> str:
    """Кодирует срез таблицы для callback: пусто — текущая, «r~N» — после тура."""
    if round_number is None or round_number <= 0:
        return ""
    return f"r~{round_number}"


def parse_slice_value(value: str) -> int | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.startswith("r~"):
        raw = raw[2:]
    try:
        number = int(raw)
    except ValueError:
        return None
    return number if number > 0 else None


def _result_state(
    result: MatchResultRecord | None, status: str, draft_revision: int | None
) -> str:
    if result is not None:
        if result.kind == KIND_CANCELLED:
            return "🚫 отменён"
        score = f"{result.home_score}:{result.away_score}"
        return f"✅ {score}" + ("" if result.kind == KIND_NORMAL else " тех.")
    if draft_revision is not None:
        return "📝 черновик"
    if status == "awaiting_result":
        return "⏳ ожидает результата"
    return "🕒"


# --- Результаты: сезоны, обзор, список матчей ---------------------------------


def results_seasons_keyboard(
    seasons: Sequence[SeasonRecord], page: int, pages: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for season in seasons:
        status = SEASON_STATUS_LABELS.get(season.status, season.status)
        builder.row(
            InlineKeyboardButton(
                text=f"№{season.number} «{season.name}» · {status}",
                callback_data=ResultCB(action="season", season_id=season.id, page=page).pack(),
            )
        )
    if pages > 1:
        buttons: list[InlineKeyboardButton] = []
        if page > 1:
            buttons.append(
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=ResultCB(action="menu", page=page - 1).pack(),
                )
            )
        buttons.append(
            InlineKeyboardButton(
                text=f"Стр. {page}/{pages}",
                callback_data=ResultCB(action="menu", page=page).pack(),
            )
        )
        if page < pages:
            buttons.append(
                InlineKeyboardButton(
                    text="Вперёд ➡️",
                    callback_data=ResultCB(action="menu", page=page + 1).pack(),
                )
            )
        builder.row(*buttons)
    builder.row(
        InlineKeyboardButton(
            text="⬅️ В главное меню", callback_data=MenuCB(action="menu").pack()
        )
    )
    return builder.as_markup()


def season_overview_keyboard(
    season_id: int,
    *,
    all_count: int,
    awaiting_count: int,
    confirmed_count: int,
    rounds_count: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=f"⏳ Ожидают результата · {awaiting_count}",
            callback_data=ResultCB(
                action="list", season_id=season_id, value="awaiting", page=1
            ).pack(),
        ),
        InlineKeyboardButton(
            text=f"✅ Подтверждённые · {confirmed_count}",
            callback_data=ResultCB(
                action="list", season_id=season_id, value="finished", page=1
            ).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text=f"📋 Все матчи · {all_count}",
            callback_data=ResultCB(action="list", season_id=season_id, value="all", page=1).pack(),
        ),
        InlineKeyboardButton(
            text=f"🗂 По турам · {rounds_count}",
            callback_data=ResultCB(action="rounds", season_id=season_id, page=1).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="📊 Таблица",
            callback_data=StandingsCB(action="open", season_id=season_id, value="").pack(),
        ),
        InlineKeyboardButton(
            text="🏆 Плей-офф",
            callback_data=ResultPlayoffCB(action="open", season_id=season_id).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К сезонам",
            callback_data=ResultCB(action="menu", page=1).pack(),
        )
    )
    return builder.as_markup()


def match_list_keyboard(
    season_id: int,
    matches: Sequence[Any],
    *,
    results_by_match: Mapping[int, MatchResultRecord],
    drafts: Mapping[int, int],
    filter_key: str,
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for facts in matches:
        state = _result_state(
            results_by_match.get(facts.match_id), facts.status, drafts.get(facts.match_id)
        )
        title = f"{facts.home_label} — {facts.away_label} · {state}"
        builder.row(
            InlineKeyboardButton(
                text=title,
                callback_data=ResultMatchCB(
                    action="view",
                    match_id=facts.match_id,
                    value=filter_key,
                    page=page,
                ).pack(),
            )
        )
    if pages > 1:
        buttons: list[InlineKeyboardButton] = []
        if page > 1:
            buttons.append(
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=ResultCB(
                        action="list", season_id=season_id, value=filter_key, page=page - 1
                    ).pack(),
                )
            )
        buttons.append(
            InlineKeyboardButton(
                text=f"Стр. {page}/{pages}",
                callback_data=ResultCB(
                    action="list", season_id=season_id, value=filter_key, page=page
                ).pack(),
            )
        )
        if page < pages:
            buttons.append(
                InlineKeyboardButton(
                    text="Вперёд ➡️",
                    callback_data=ResultCB(
                        action="list", season_id=season_id, value=filter_key, page=page + 1
                    ).pack(),
                )
            )
        builder.row(*buttons)
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К обзору сезона",
            callback_data=ResultCB(action="season", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def rounds_keyboard(
    season_id: int,
    rounds: Sequence[tuple[int, int]],
    *,
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for round_number, count in rounds:
        builder.row(
            InlineKeyboardButton(
                text=f"Тур {round_number} · матчей: {count}",
                callback_data=ResultCB(
                    action="list",
                    season_id=season_id,
                    value=f"r~{round_number}",
                    page=1,
                ).pack(),
            )
        )
    if pages > 1:
        buttons: list[InlineKeyboardButton] = []
        if page > 1:
            buttons.append(
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=ResultCB(action="rounds", season_id=season_id, page=page - 1).pack(),
                )
            )
        buttons.append(
            InlineKeyboardButton(
                text=f"Стр. {page}/{pages}",
                callback_data=ResultCB(action="rounds", season_id=season_id, page=page).pack(),
            )
        )
        if page < pages:
            buttons.append(
                InlineKeyboardButton(
                    text="Вперёд ➡️",
                    callback_data=ResultCB(action="rounds", season_id=season_id, page=page + 1).pack(),
                )
            )
        builder.row(*buttons)
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К обзору сезона",
            callback_data=ResultCB(action="season", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


# --- Карточка матча и результата ----------------------------------------------


def match_card_keyboard(
    facts: Any,
    *,
    result: MatchResultRecord | None,
    draft_revision: int | None,
    advanced: bool = False,
    origin: str = "awaiting",
    page: int = 1,
) -> InlineKeyboardMarkup:
    match_id = facts.match_id
    builder = InlineKeyboardBuilder()
    if not advanced:
        if result is None or (result.kind == KIND_NORMAL and draft_revision is not None):
            builder.button(text="📋 Импорт результата", callback_data=ResultMatchCB(action="quick_import", match_id=match_id))
        if draft_revision is not None:
            builder.button(text="Продолжить черновик", callback_data=ResultEditCB(action="open", match_id=match_id))
        if result is not None:
            builder.button(text="Открыть результат", callback_data=ResultMatchCB(action="result", match_id=match_id))
            if result.kind != KIND_CANCELLED:
                builder.button(text="Публикации", callback_data=ResultMatchCB(action="posts", match_id=match_id))
        builder.button(text="Дополнительно", callback_data=ResultMatchCB(
            action="more", match_id=match_id, value=origin, page=page,
        ))
        back = (MatchCB(action="view", match_id=match_id) if origin == "schedule" else
                ResultCB(action="list", season_id=facts.season_id, value=origin or "awaiting", page=page))
        builder.button(text="⬅️ Назад", callback_data=back)
        return builder.adjust(1).as_markup()
    if result is None or (result.kind == KIND_NORMAL and draft_revision is not None):
        builder.row(
            InlineKeyboardButton(
                text="📋 Импорт результата",
                callback_data=ResultMatchCB(action="quick_import", match_id=match_id).pack(),
            )
        )
    if result is not None:
        builder.row(
            InlineKeyboardButton(
                text="👁 Открыть результат",
                callback_data=ResultMatchCB(action="result", match_id=match_id).pack(),
            )
        )
        if result.kind == KIND_NORMAL:
            builder.row(
                InlineKeyboardButton(
                    text="✏️ Исправить результат",
                    callback_data=ResultMatchCB(action="edit_start", match_id=match_id).pack(),
                )
            )
        builder.row(
            InlineKeyboardButton(
                text="🕘 История изменений",
                callback_data=ResultMatchCB(action="history", match_id=match_id).pack(),
            )
        )
        if result.kind != KIND_CANCELLED:
            builder.row(
                InlineKeyboardButton(
                    text="📤 Посты (канал / трансфермаркет)",
                    callback_data=ResultMatchCB(action="posts", match_id=match_id).pack(),
                )
            )
        builder.row(
            InlineKeyboardButton(
                text="🗑 Отменить результат",
                callback_data=ResultMatchCB(action="cancel_prompt", match_id=match_id).pack(),
            )
        )
        if draft_revision is not None:
            builder.row(
                InlineKeyboardButton(
                    text=f"📝 Черновик (рев. {draft_revision})",
                    callback_data=ResultEditCB(action="open", match_id=match_id).pack(),
                )
            )
    else:
        if draft_revision is not None:
            builder.row(
                InlineKeyboardButton(
                    text=f"📝 Продолжить черновик (рев. {draft_revision})",
                    callback_data=ResultEditCB(action="open", match_id=match_id).pack(),
                )
            )
            builder.row(
                InlineKeyboardButton(
                    text="📷 Скриншоты (экспериментальный OCR)",
                    callback_data=ResultMatchCB(action="upload", match_id=match_id, value="").pack(),
                )
            )
        else:
            builder.row(
                InlineKeyboardButton(
                    text="📷 Скриншоты (экспериментальный OCR)",
                    callback_data=ResultMatchCB(action="upload", match_id=match_id, value="").pack(),
                )
            )
            builder.row(
                InlineKeyboardButton(
                    text="⌨️ Ввести результат текстом",
                    callback_data=ResultMatchCB(action="manual_text", match_id=match_id).pack(),
                ),
                InlineKeyboardButton(
                    text="🎛 Открыть пустой редактор",
                    callback_data=ResultMatchCB(action="editor_new", match_id=match_id).pack(),
                ),
            )
        builder.row(
            InlineKeyboardButton(
                text="🛠 Технический результат / отмена матча",
                callback_data=ResultMatchCB(action="tech", match_id=match_id).pack(),
            )
        )
        if draft_revision is not None:
            builder.row(
                InlineKeyboardButton(
                    text="🗑 Удалить черновик",
                    callback_data=ResultEditCB(action="discard_prompt", match_id=match_id).pack(),
                )
            )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=ResultMatchCB(action="view", match_id=match_id, value=origin, page=page).pack(),
        )
    )
    return builder.as_markup()


def result_card_keyboard(
    facts: Any, result: MatchResultRecord, *, publication: Any | None = None
) -> InlineKeyboardMarkup:
    match_id = facts.match_id
    builder = InlineKeyboardBuilder()
    if result.kind == KIND_NORMAL:
        builder.row(
            InlineKeyboardButton(
                text="✏️ Исправить результат",
                callback_data=ResultMatchCB(action="edit_start", match_id=match_id).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="🕘 История изменений",
            callback_data=ResultMatchCB(action="history", match_id=match_id).pack(),
        )
    )
    if result.kind != KIND_CANCELLED:
        builder.row(
            InlineKeyboardButton(
                text="📤 Посты (канал / трансфермаркет)",
                callback_data=ResultMatchCB(action="posts", match_id=match_id).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="🗑 Отменить результат",
            callback_data=ResultMatchCB(action="cancel_prompt", match_id=match_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        )
    )
    return builder.as_markup()


def result_history_keyboard(match_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К результату",
            callback_data=ResultMatchCB(action="result", match_id=match_id).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        ),
    )
    return builder.as_markup()


def cancel_result_keyboard(match_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🗑 Отменить результат",
            callback_data=ResultMatchCB(action="cancel_do", match_id=match_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад к результату",
            callback_data=ResultMatchCB(action="result", match_id=match_id).pack(),
        )
    )
    return builder.as_markup()


def operation_back_keyboard(match_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        )
    )
    return builder.as_markup()


# --- Загрузка скриншотов и выбор стороны ---------------------------------------


def upload_keyboard(
    match_id: int,
    *,
    selected_half: int,
    recognized_halves: set[int],
    has_draft: bool,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    buttons: list[InlineKeyboardButton] = []
    for half in (1, 2):
        mark = "✅ " if half in recognized_halves else "📷 "
        current = "· выбран" if half == selected_half else ""
        buttons.append(
            InlineKeyboardButton(
                text=f"{mark}{HALF_LABELS[half]}{current}",
                callback_data=ResultMatchCB(action="upload", match_id=match_id, value=str(half)).pack(),
            )
        )
    builder.row(*buttons)
    if has_draft:
        builder.row(
            InlineKeyboardButton(
                text="📝 Открыть редактор черновика",
                callback_data=ResultEditCB(action="open", match_id=match_id).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="⌨️ Ввести результат вручную",
            callback_data=ResultMatchCB(action="manual_text", match_id=match_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        )
    )
    return builder.as_markup()


def rate_upload_keyboard(
    match_id: int, *, error: bool, ocr_halves: set[int] | None = None
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    halves = ocr_halves or set()
    for half in (1, 2):
        mark = "✅ " if half in halves else "📷 "
        builder.row(
            InlineKeyboardButton(
                text=f"{mark}{HALF_LABELS[half]}",
                callback_data=ResultMatchCB(action="upload", match_id=match_id, value=str(half)).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="⌨️ Ввести результат вручную",
            callback_data=ResultMatchCB(action="manual_text", match_id=match_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        )
    )
    return builder.as_markup()


def side_choice_keyboard(facts: Any, half: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=f"⬅️ Слева «{facts.home_label}» (хозяева)",
            callback_data=ResultMatchCB(
                action="choose_side",
                match_id=facts.match_id,
                value=f"{half}~{SIDE_HOME}",
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=f"➡️ Слева «{facts.away_label}» (гости)",
            callback_data=ResultMatchCB(
                action="choose_side",
                match_id=facts.match_id,
                value=f"{half}~{SIDE_AWAY}",
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="📷 Заменить скриншот",
            callback_data=ResultMatchCB(
                action="upload", match_id=facts.match_id, value=str(half)
            ).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=facts.match_id).pack(),
        ),
    )
    return builder.as_markup()


# --- Редактор черновика --------------------------------------------------------


def prompt_input_keyboard(cancel_callback: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_callback)
    )
    return builder.as_markup()


def draft_editor_keyboard(
    match_id: int,
    *,
    has_errors: bool,
    draft_ocr_halves: set[int] | None = None,
) -> InlineKeyboardMarkup:
    halves = draft_ocr_halves or set()
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📊 Пересчитать оценки", callback_data=ResultEditCB(
            action="rating_refresh", match_id=match_id,
        ).pack()),
        InlineKeyboardButton(text="👑 Выбрать MVP", callback_data=ResultEditCB(
            action="mvp_menu", match_id=match_id,
        ).pack()),
    )
    builder.row(
        InlineKeyboardButton(
            text="✏️ Изменить счёт таймов",
            callback_data=ResultEditCB(action="input", match_id=match_id, value="scores").pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🧑 Игроки (никнейм, позиция, голы, ассисты, сейвы)",
            callback_data=ResultEditCB(action="players", match_id=match_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="➕ Добавить игрока",
            callback_data=ResultEditCB(action="input", match_id=match_id, value="add_player").pack(),
        ),
        InlineKeyboardButton(
            text="🏟 Командная статистика",
            callback_data=ResultEditCB(action="input", match_id=match_id, value="team_stats").pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="👥 Составы и замены текстом",
            callback_data=ResultEditCB(action="input", match_id=match_id, value="lineups").pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🔁 Поменять стороны home/away",
            callback_data=ResultEditCB(action="swap_sides", match_id=match_id).pack(),
        )
    )
    for half in (1, 2):
        mark = "✅ " if half in halves else "📷 "
        builder.row(
            InlineKeyboardButton(
                text=f"{mark}Заменить скриншот {HALF_LABELS[half].lower()}",
                callback_data=ResultEditCB(
                    action="upload", match_id=match_id, value=str(half)
                ).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text=(
                "⚠️ Проверить и подтвердить (есть ошибки)"
                if has_errors
                else "✅ Проверить и подтвердить результат"
            ),
            callback_data=ResultMatchCB(action="confirm", match_id=match_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🗑 Удалить черновик",
            callback_data=ResultEditCB(action="discard_prompt", match_id=match_id).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К матчу (черновик сохранится)",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        ),
    )
    return builder.as_markup()


def draft_discard_keyboard(match_id: int, *, can_confirm: bool = True) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if can_confirm:
        builder.row(
            InlineKeyboardButton(
                text="🗑 Удалить черновик",
                callback_data=ResultEditCB(action="discard_confirm", match_id=match_id).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Оставить черновик",
            callback_data=ResultEditCB(action="open", match_id=match_id).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        ),
    )
    return builder.as_markup()


def confirm_result_keyboard(
    match_id: int,
    *,
    can_confirm: bool,
    has_warnings: bool,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if can_confirm:
        if has_warnings:
            builder.row(
                InlineKeyboardButton(
                    text="⚠️ Подтвердить с предупреждениями",
                    callback_data=ResultMatchCB(
                        action="confirm_do", match_id=match_id, value="accept_warnings"
                    ).pack(),
                )
            )
        else:
            builder.row(
                InlineKeyboardButton(
                    text="✅ Подтвердить результат",
                    callback_data=ResultMatchCB(action="confirm_do", match_id=match_id).pack(),
                )
            )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ В редактор",
            callback_data=ResultEditCB(action="open", match_id=match_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        )
    )
    return builder.as_markup()


def players_keyboard(
    match_id: int,
    players: Sequence[PlayerDraft],
    *,
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for player in players:
        icon = "🏠" if player.team_side == SIDE_HOME else "✈️"
        position = player.position.strip() or "—"
        builder.row(
            InlineKeyboardButton(
                text=(
                    f"{icon} {player.nickname} · {position} · "
                    f"{player.goals}+{player.assists}+{player.saves}"
                )[:60],
                callback_data=ResultEditCB(
                    action="player", match_id=match_id, value=player.key, page=page
                ).pack(),
            )
        )
    if pages > 1:
        buttons: list[InlineKeyboardButton] = []
        if page > 1:
            buttons.append(
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=ResultEditCB(
                        action="players", match_id=match_id, page=page - 1
                    ).pack(),
                )
            )
        buttons.append(
            InlineKeyboardButton(
                text=f"Стр. {page}/{pages}",
                callback_data=ResultEditCB(
                    action="players", match_id=match_id, page=page
                ).pack(),
            )
        )
        if page < pages:
            buttons.append(
                InlineKeyboardButton(
                    text="Вперёд ➡️",
                    callback_data=ResultEditCB(
                        action="players", match_id=match_id, page=page + 1
                    ).pack(),
                )
            )
        builder.row(*buttons)
    builder.row(
        InlineKeyboardButton(
            text="➕ Добавить игрока",
            callback_data=ResultEditCB(
                action="input", match_id=match_id, value="add_player"
            ).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К редактору",
            callback_data=ResultEditCB(action="open", match_id=match_id).pack(),
        ),
    )
    return builder.as_markup()


def player_card_keyboard(
    match_id: int, player: PlayerDraft, *, page: int
) -> InlineKeyboardMarkup:
    key = player.key
    builder = InlineKeyboardBuilder()

    def edit_button(label: str, prop: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=label,
            callback_data=ResultEditCB(
                action="input",
                match_id=match_id,
                value=f"{prop}~{key}",
                page=page,
            ).pack(),
        )

    builder.row(edit_button("✏️ Никнейм", "nickname"), edit_button("🎯 Позиция", "position"))
    builder.row(edit_button("⚽ Голы", "goals"), edit_button("🅰 Ассисты", "assists"))
    builder.row(edit_button("🧤 Сейвы", "saves"))
    builder.row(edit_button("📊 Оценка / сброс", "rating"))
    builder.row(
        InlineKeyboardButton(
            text="🔁 Сменить команду",
            callback_data=ResultEditCB(
                action="player_team", match_id=match_id, value=key, page=page
            ).pack(),
        ),
        InlineKeyboardButton(
            text="🔗 Объединить запись",
            callback_data=ResultEditCB(
                action="merge_pick", match_id=match_id, value=key, page=page
            ).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="🗑 Удалить игрока",
            callback_data=ResultEditCB(
                action="player_delete_prompt", match_id=match_id, value=key, page=page
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К игрокам",
            callback_data=ResultEditCB(action="players", match_id=match_id, page=page).pack(),
        )
    )
    return builder.as_markup()


def merge_picker_keyboard(
    match_id: int,
    key: str,
    candidates: Sequence[PlayerDraft],
    *,
    page: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for other in candidates:
        position = other.position.strip() or "—"
        builder.row(
            InlineKeyboardButton(
                text=(
                    f"{other.nickname} · {position} · "
                    f"{other.goals}+{other.assists}+{other.saves}"
                )[:60],
                callback_data=ResultEditCB(
                    action="merge_do",
                    match_id=match_id,
                    value=f"{key}~{other.key}",
                    page=page,
                ).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад к игроку",
            callback_data=ResultEditCB(
                action="player", match_id=match_id, value=key, page=page
            ).pack(),
        )
    )
    return builder.as_markup()


def player_delete_keyboard(match_id: int, key: str, *, page: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🗑 Удалить игрока",
            callback_data=ResultEditCB(
                action="player_delete", match_id=match_id, value=key, page=page
            ).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=ResultEditCB(
                action="player", match_id=match_id, value=key, page=page
            ).pack(),
        ),
    )
    return builder.as_markup()


# --- Техрезультаты -------------------------------------------------------------


def tech_keyboard(match_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🛠 Техпоражение хозяев (0:3)",
            callback_data=ResultMatchCB(
                action="tech_do", match_id=match_id, value=KIND_TECH_HOME_LOSS
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🛠 Техпоражение гостей (3:0)",
            callback_data=ResultMatchCB(
                action="tech_do", match_id=match_id, value=KIND_TECH_AWAY_LOSS
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🚫 Отмена матча (без счёта)",
            callback_data=ResultMatchCB(
                action="tech_do", match_id=match_id, value=KIND_CANCELLED
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        )
    )
    return builder.as_markup()


def tech_confirm_keyboard(match_id: int, kind: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⚠️ Подтвердить технический результат",
            callback_data=ResultMatchCB(
                action="tech_confirm", match_id=match_id, value=kind
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=ResultMatchCB(action="tech", match_id=match_id).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        ),
    )
    return builder.as_markup()


# --- Посты результата ----------------------------------------------------------


def posts_keyboard(match_id: int, result_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🤖 Опубликовать пост в канал через Bot API",
            callback_data=ResultPublishCB(
                action="method", result_id=result_id, method=METHOD_BOT_API
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="💎 Опубликовать пост в канал через Telethon",
            callback_data=ResultPublishCB(
                action="method", result_id=result_id, method=METHOD_TELETHON
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="📋 Текст для трансфермаркета (скопировать)",
            callback_data=ResultPublishCB(action="transfer", result_id=result_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К результату",
            callback_data=ResultMatchCB(action="result", match_id=match_id).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=ResultMatchCB(action="view", match_id=match_id).pack(),
        ),
    )
    return builder.as_markup()


def publish_result_confirm_keyboard(
    result_id: int, match_id: int, method: str
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✅ Опубликовать в выбранный канал",
            callback_data=ResultPublishCB(
                action="confirm", result_id=result_id, method=method
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К постам",
            callback_data=ResultMatchCB(action="posts", match_id=match_id).pack(),
        )
    )
    return builder.as_markup()


def posts_after_publish_keyboard(match_id: int, result_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К постам",
            callback_data=ResultMatchCB(action="posts", match_id=match_id).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К результату",
            callback_data=ResultMatchCB(action="result", match_id=match_id).pack(),
        ),
    )
    return builder.as_markup()


# --- Турнирная таблица ---------------------------------------------------------


def standings_seasons_keyboard(
    seasons: Sequence[SeasonRecord], page: int, pages: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for season in seasons:
        status = SEASON_STATUS_LABELS.get(season.status, season.status)
        builder.row(
            InlineKeyboardButton(
                text=f"№{season.number} «{season.name}» · {status}",
                callback_data=StandingsCB(action="open", season_id=season.id, page=page).pack(),
            )
        )
    if pages > 1:
        buttons: list[InlineKeyboardButton] = []
        if page > 1:
            buttons.append(
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=StandingsCB(action="menu", page=page - 1).pack(),
                )
            )
        buttons.append(
            InlineKeyboardButton(
                text=f"Стр. {page}/{pages}",
                callback_data=StandingsCB(action="menu", page=page).pack(),
            )
        )
        if page < pages:
            buttons.append(
                InlineKeyboardButton(
                    text="Вперёд ➡️",
                    callback_data=StandingsCB(action="menu", page=page + 1).pack(),
                )
            )
        builder.row(*buttons)
    builder.row(
        InlineKeyboardButton(
            text="⬅️ В главное меню", callback_data=MenuCB(action="menu").pack()
        )
    )
    return builder.as_markup()


def standings_keyboard(
    season_id: int,
    *,
    criteria: Sequence[str],
    through_round: int | None,
    can_publish: bool,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    next_set = next_criteria(criteria)
    builder.row(
        InlineKeyboardButton(
            text=f"🔄 Сортировка: {criteria_title(next_set)}",
            callback_data=StandingsCB(
                action="sort",
                season_id=season_id,
                value=slice_value(through_round),
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="📅 Срез по турам",
            callback_data=StandingsCB(action="rounds", season_id=season_id).pack(),
        )
    )
    if through_round is not None:
        builder.row(
            InlineKeyboardButton(
                text="📊 Текущая таблица",
                callback_data=StandingsCB(action="open", season_id=season_id, value="").pack(),
            )
        )
    if can_publish:
        builder.row(
            InlineKeyboardButton(
                text="👁 Предпросмотр и публикация таблицы",
                callback_data=StandingsCB(
                    action="publish",
                    season_id=season_id,
                    value=slice_value(through_round),
                ).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="🏆 Плей-офф",
            callback_data=ResultPlayoffCB(action="open", season_id=season_id).pack(),
        ),
        InlineKeyboardButton(
            text="⚽ Результаты",
            callback_data=ResultCB(action="season", season_id=season_id).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К сезонам",
            callback_data=StandingsCB(action="menu", page=1).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ В главное меню",
            callback_data=MenuCB(action="menu").pack(),
        ),
    )
    return builder.as_markup()


def standings_rounds_keyboard(
    season_id: int,
    *,
    last_round: int,
    current_value: str,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="📊 Текущая таблица (все подтверждённые матчи)",
            callback_data=StandingsCB(action="open", season_id=season_id, value="").pack(),
        )
    )
    for round_number in range(1, max(0, last_round) + 1):
        label = (
            f"После {round_number}-го тура"
            + (" (выбрано)" if current_value == slice_value(round_number) else "")
        )
        builder.row(
            InlineKeyboardButton(
                text=label,
                callback_data=StandingsCB(
                    action="open",
                    season_id=season_id,
                    value=slice_value(round_number),
                ).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад к таблице",
            callback_data=StandingsCB(
                action="open", season_id=season_id, value=current_value
            ).pack(),
        )
    )
    return builder.as_markup()


def standings_post_preview_keyboard(
    season_id: int, round_number: int | None
) -> InlineKeyboardMarkup:
    round_value = int(round_number or 0)
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🤖 Опубликовать через Bot API",
            callback_data=StandingsPublishCB(
                action="method",
                season_id=season_id,
                round_number=round_value,
                method=METHOD_BOT_API,
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="💎 Опубликовать через Telethon",
            callback_data=StandingsPublishCB(
                action="method",
                season_id=season_id,
                round_number=round_value,
                method=METHOD_TELETHON,
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К таблице",
            callback_data=StandingsCB(
                action="open",
                season_id=season_id,
                value=slice_value(round_number),
            ).pack(),
        )
    )
    return builder.as_markup()


def standings_post_confirm_keyboard(
    season_id: int, round_number: int | None, method: str
) -> InlineKeyboardMarkup:
    round_value = int(round_number or 0)
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✅ Опубликовать в выбранный канал",
            callback_data=StandingsPublishCB(
                action="confirm",
                season_id=season_id,
                round_number=round_value,
                method=method,
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад к предпросмотру",
            callback_data=StandingsCB(
                action="publish",
                season_id=season_id,
                value=slice_value(round_number),
            ).pack(),
        )
    )
    return builder.as_markup()


def standings_post_done_keyboard(
    season_id: int, round_number: int | None
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К таблице",
            callback_data=StandingsCB(
                action="open",
                season_id=season_id,
                value=slice_value(round_number),
            ).pack(),
        ),
        InlineKeyboardButton(
            text="👁 К предпросмотру",
            callback_data=StandingsCB(
                action="publish",
                season_id=season_id,
                value=slice_value(round_number),
            ).pack(),
        ),
    )
    return builder.as_markup()


# --- Плей-офф ------------------------------------------------------------------


def playoff_keyboard(
    season_id: int,
    ties: Sequence[PlayoffTieRecord],
    *,
    can_seed: bool,
    can_advance: bool,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if can_seed:
        builder.row(
            InlineKeyboardButton(
                text="🌱 Заполнить сетку по итогам регулярки",
                callback_data=ResultPlayoffCB(action="seed_preview", season_id=season_id).pack(),
            )
        )
    for tie in ties:
        builder.row(
            InlineKeyboardButton(
                text=f"🏆 Пара «{tie.title}»",
                callback_data=ResultPlayoffCB(
                    action="tie", season_id=season_id, value=str(tie.id)
                ).pack(),
            )
        )
    if can_advance:
        builder.row(
            InlineKeyboardButton(
                text="⬆️ Продвинуть победителей",
                callback_data=ResultPlayoffCB(action="advance_preview", season_id=season_id).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="📊 Таблица",
            callback_data=StandingsCB(action="open", season_id=season_id, value="").pack(),
        ),
        InlineKeyboardButton(
            text="⚽ Результаты сезона",
            callback_data=ResultCB(action="season", season_id=season_id).pack(),
        ),
    )
    return builder.as_markup()


def playoff_seed_keyboard(
    season_id: int, *, can_apply: bool
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if can_apply:
        builder.row(
            InlineKeyboardButton(
                text="🌱 Заполнить сеяные слоты",
                callback_data=ResultPlayoffCB(action="seed_confirm", season_id=season_id).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К плей-офф",
            callback_data=ResultPlayoffCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def playoff_back_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К плей-офф",
            callback_data=ResultPlayoffCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def tie_keyboard(
    season_id: int,
    tie: PlayoffTieRecord,
    evaluation: TieEvaluation,
    names: Mapping[int, str],
    *,
    outcome: PlayoffTieOutcomeRecord | None,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if evaluation.needs_decision:
        home_name = names.get(evaluation.home_participant_id or 0, "хозяева пары")
        away_name = names.get(evaluation.away_participant_id or 0, "гости пары")
        builder.row(
            InlineKeyboardButton(
                text=f"🏆 Победитель: {home_name}"[:60],
                callback_data=ResultPlayoffCB(
                    action="winner",
                    season_id=season_id,
                    value=f"{tie.id}~home",
                ).pack(),
            )
        )
        builder.row(
            InlineKeyboardButton(
                text=f"🏆 Победитель: {away_name}"[:60],
                callback_data=ResultPlayoffCB(
                    action="winner",
                    season_id=season_id,
                    value=f"{tie.id}~away",
                ).pack(),
            )
        )
    elif (
        evaluation.decided
        and outcome is None
        and evaluation.method == METHOD_AGGREGATE
        and evaluation.legs_total > 1
    ):
        builder.row(
            InlineKeyboardButton(
                text="✅ Зафиксировать итог по сумме матчей",
                callback_data=ResultPlayoffCB(
                    action="aggregate_preview",
                    season_id=season_id,
                    value=str(tie.id),
                ).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="🔄 Обновить пару",
            callback_data=ResultPlayoffCB(
                action="tie", season_id=season_id, value=str(tie.id)
            ).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К плей-офф",
            callback_data=ResultPlayoffCB(action="open", season_id=season_id).pack(),
        ),
    )
    return builder.as_markup()


def tie_method_keyboard(
    season_id: int, tie_id: int, winner_participant_id: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🥅 Серия пенальти",
            callback_data=ResultPlayoffCB(
                action="outcome_method",
                season_id=season_id,
                value=f"{tie_id}~{winner_participant_id}~{METHOD_SHOOTOUT}",
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🛡 Решение администратора",
            callback_data=ResultPlayoffCB(
                action="outcome_method",
                season_id=season_id,
                value=f"{tie_id}~{winner_participant_id}~{METHOD_ADMIN_DECISION}",
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад к паре",
            callback_data=ResultPlayoffCB(
                action="tie", season_id=season_id, value=str(tie_id)
            ).pack(),
        )
    )
    return builder.as_markup()


def outcome_confirm_keyboard(
    season_id: int,
    tie_id: int,
    winner_participant_id: int,
    method: str,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✅ Подтвердить победителя пары",
            callback_data=ResultPlayoffCB(
                action="outcome_confirm",
                season_id=season_id,
                value=f"{tie_id}~{winner_participant_id}~{method}",
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад к паре",
            callback_data=ResultPlayoffCB(
                action="tie", season_id=season_id, value=str(tie_id)
            ).pack(),
        )
    )
    return builder.as_markup()


def aggregate_confirm_keyboard(season_id: int, tie_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✅ Зафиксировать победителя по сумме",
            callback_data=ResultPlayoffCB(
                action="aggregate_confirm",
                season_id=season_id,
                value=str(tie_id),
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад к паре",
            callback_data=ResultPlayoffCB(
                action="tie", season_id=season_id, value=str(tie_id)
            ).pack(),
        )
    )
    return builder.as_markup()


def advance_confirm_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⬆️ Продвинуть победителей",
            callback_data=ResultPlayoffCB(
                action="advance_confirm", season_id=season_id
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К плей-офф",
            callback_data=ResultPlayoffCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


__all__ = [
    "advance_confirm_keyboard",
    "aggregate_confirm_keyboard",
    "cancel_result_keyboard",
    "confirm_result_keyboard",
    "draft_discard_keyboard",
    "draft_editor_keyboard",
    "match_card_keyboard",
    "match_list_keyboard",
    "merge_picker_keyboard",
    "operation_back_keyboard",
    "outcome_confirm_keyboard",
    "parse_slice_value",
    "player_card_keyboard",
    "player_delete_keyboard",
    "players_keyboard",
    "playoff_back_keyboard",
    "playoff_keyboard",
    "playoff_seed_keyboard",
    "posts_after_publish_keyboard",
    "posts_keyboard",
    "prompt_input_keyboard",
    "publish_result_confirm_keyboard",
    "rate_upload_keyboard",
    "result_card_keyboard",
    "result_history_keyboard",
    "results_seasons_keyboard",
    "rounds_keyboard",
    "season_overview_keyboard",
    "side_choice_keyboard",
    "slice_value",
    "standings_keyboard",
    "standings_post_confirm_keyboard",
    "standings_post_done_keyboard",
    "standings_post_preview_keyboard",
    "standings_rounds_keyboard",
    "standings_seasons_keyboard",
    "tech_confirm_keyboard",
    "tech_keyboard",
    "tie_keyboard",
    "tie_method_keyboard",
    "upload_keyboard",
]
