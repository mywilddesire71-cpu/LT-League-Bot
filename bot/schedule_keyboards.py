"""Inline-клавиатуры Phase 03: расписание, матчи, переносы, плей-офф, публикация."""

from __future__ import annotations

import calendar
from collections.abc import Iterable
from datetime import date

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import (
    CalendarCB,
    MatchCB,
    MenuCB,
    MoveCB,
    PlayoffCB,
    ResultMatchCB,
    ScheduleCB,
    SchedulePublishCB,
)
from database.league_repositories import (
    ParticipantRecord,
    SeasonRecord,
    StadiumRecord,
)
from database.schedule_records import (
    ScheduleMatchRecord,
    ScheduleOverview,
    ScheduleRoundRecord,
)
from services.league_models import WEEKDAY_SHORT, format_date
from services.schedule_models import MATCH_STATUS_ICONS


# Компактные цели календаря (не длиннее лимита callback_data в 64 байта):
# v<season> — просмотр, e<match> — ручная дата матча, m<match> — перенос матча,
# r<season>x<round> — перенос тура, s<season>x<delta> — дата начала сдвига,
# p<season>x<stage_index> — дата старта стадии плей-офф.
def cal_target_view(season_id: int) -> str:
    return f"v{season_id}"


def cal_target_edit(match_id: int) -> str:
    return f"e{match_id}"


def cal_target_move(match_id: int) -> str:
    return f"m{match_id}"


def cal_target_round(season_id: int, round_number: int) -> str:
    return f"r{season_id}x{round_number}"


def cal_target_shift(season_id: int, delta: int) -> str:
    return f"s{season_id}x{delta}"


def cal_target_playoff(season_id: int, stage_index: int) -> str:
    return f"p{season_id}x{stage_index}"


def prompt_cancel_keyboard(callback_data: str, *, label: str = "❌ Отмена") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text=label, callback_data=callback_data)
    return builder.as_markup()


def back_row(builder: InlineKeyboardBuilder, text: str, callback_data: str) -> None:
    builder.row(InlineKeyboardButton(text=text, callback_data=callback_data))


def schedule_seasons_keyboard(seasons: list[SeasonRecord]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for season in seasons:
        builder.button(
            text=f"№{season.number} «{season.name}»",
            callback_data=ScheduleCB(action="open", season_id=season.id),
        )
    builder.button(text="⬅️ В главное меню", callback_data=MenuCB(action="menu"))
    builder.adjust(1)
    return builder.as_markup()


def schedule_overview_keyboard(
    season: SeasonRecord,
    overview: ScheduleOverview,
    *,
    can_undo: bool,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    open_status = season.status in ("draft", "active")
    if overview.version is None:
        if open_status:
            builder.button(
                text="▶️ Сгенерировать расписание",
                callback_data=ScheduleCB(action="gen_preview", season_id=season.id),
            )
        builder.button(text="⬅️ К сезонам", callback_data=ScheduleCB(action="menu"))
        builder.button(text="🏠 В главное меню", callback_data=MenuCB(action="menu"))
        builder.adjust(1)
        return builder.as_markup()

    builder.row(
        InlineKeyboardButton(
            text="📆 Календарь",
            callback_data=ScheduleCB(action="calendar", season_id=season.id).pack(),
        ),
        InlineKeyboardButton(
            text="📋 Туры",
            callback_data=ScheduleCB(action="rounds", season_id=season.id).pack(),
        ),
        InlineKeyboardButton(
            text="🗓 По датам",
            callback_data=ScheduleCB(action="dates", season_id=season.id).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="📜 Весь сезон",
            callback_data=ScheduleCB(action="all", season_id=season.id).pack(),
        ),
        InlineKeyboardButton(
            text="🛡 Матчи клуба",
            callback_data=ScheduleCB(action="clubs", season_id=season.id).pack(),
        ),
        InlineKeyboardButton(
            text="⏭ Ближайшие",
            callback_data=ScheduleCB(action="upcoming", season_id=season.id).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="🏆 Плей-офф",
            callback_data=ScheduleCB(action="playoff", season_id=season.id).pack(),
        ),
        InlineKeyboardButton(
            text="🛠 Операции",
            callback_data=ScheduleCB(action="ops", season_id=season.id).pack(),
        ),
        InlineKeyboardButton(
            text="📤 Опубликовать тур",
            callback_data=ScheduleCB(action="publish_rounds", season_id=season.id).pack(),
        ),
    )
    if open_status:
        builder.row(InlineKeyboardButton(
            text="Поменять матчи местами",
            callback_data=ScheduleCB(action="swap_rounds", season_id=season.id).pack(),
        ))
        builder.row(
            InlineKeyboardButton(
                text="🔄 Перегенерировать",
                callback_data=ScheduleCB(action="gen_preview", season_id=season.id).pack(),
            ),
        )
    if can_undo:
        builder.row(
            InlineKeyboardButton(
                text="↩️ Отменить последнее изменение",
                callback_data=ScheduleCB(action="undo_preview", season_id=season.id).pack(),
            ),
            InlineKeyboardButton(
                text="🕘 История",
                callback_data=ScheduleCB(action="history", season_id=season.id).pack(),
            ),
        )
    else:
        builder.row(
            InlineKeyboardButton(
                text="🕘 История",
                callback_data=ScheduleCB(action="history", season_id=season.id).pack(),
            ),
        )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К сезонам", callback_data=ScheduleCB(action="menu").pack()
        ),
        InlineKeyboardButton(
            text="🏠 В главное меню", callback_data=MenuCB(action="menu").pack()
        ),
    )
    return builder.as_markup()


def season_back_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        ),
        InlineKeyboardButton(
            text="🏠 В главное меню", callback_data=MenuCB(action="menu").pack()
        ),
    )
    return builder.as_markup()


def gen_preview_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✅ Сгенерировать",
            callback_data=ScheduleCB(action="gen_confirm", season_id=season_id).pack(),
        ),
        InlineKeyboardButton(
            text="❌ Отмена",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        ),
    )
    return builder.as_markup()


def _nav_pages(builder: InlineKeyboardBuilder, pack, page: int, pages: int) -> None:
    if pages <= 1:
        return
    row: list[InlineKeyboardButton] = []
    if page > 1:
        row.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=pack(page - 1)))
    if page < pages:
        row.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=pack(page + 1)))
    if row:
        builder.row(*row)


def rounds_keyboard(
    season_id: int,
    rounds: list[ScheduleRoundRecord],
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in rounds:
        marker = "🏆" if item.is_playoff else "📋"
        builder.button(
            text=f"{marker} {item.title} · {item.date_range_text}",
            callback_data=ScheduleCB(
                action="round", season_id=season_id, value=str(item.round_number)
            ),
        )
    builder.adjust(1)
    _nav_pages(
        builder,
        lambda value: ScheduleCB(action="rounds", season_id=season_id, page=value).pack(),
        page,
        pages,
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def round_card_keyboard(
    season_id: int,
    round_number: int,
    matches: list[ScheduleMatchRecord],
    *,
    can_move: bool,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in matches:
        builder.button(
            text=(
                f"{MATCH_STATUS_ICONS.get(item.status, '•')} #{item.id} "
                f"{item.home_label} — {item.away_label} · {item.start_time.strftime('%H:%M')}"
            ),
            callback_data=MatchCB(action="view", match_id=item.id),
        )
    builder.adjust(1)
    if can_move:
        builder.row(
            InlineKeyboardButton(
                text="📅 Перенести тур",
                callback_data=ScheduleCB(
                    action="round_move", season_id=season_id, value=str(round_number)
                ).pack(),
            ),
            InlineKeyboardButton(
                text="📌 На резервный день",
                callback_data=ScheduleCB(
                    action="round_reserve", season_id=season_id, value=str(round_number)
                ).pack(),
            ),
        )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К турам",
            callback_data=ScheduleCB(action="rounds", season_id=season_id).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        ),
    )
    return builder.as_markup()


def schedule_calendar_keyboard(
    target: str,
    year: int,
    month: int,
    *,
    back_callback: str,
    counts: dict[date, int] | None = None,
    title: str | None = None,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⏪ Год",
            callback_data=CalendarCB(target=target, action="year_prev", year=year, month=month).pack(),
        ),
        InlineKeyboardButton(
            text="◀️ Мес.",
            callback_data=CalendarCB(target=target, action="month_prev", year=year, month=month).pack(),
        ),
        InlineKeyboardButton(
            text=f"{month:02d}.{year}",
            callback_data=CalendarCB(target=target, action="noop", year=year, month=month).pack(),
        ),
        InlineKeyboardButton(
            text="Мес. ▶️",
            callback_data=CalendarCB(target=target, action="month_next", year=year, month=month).pack(),
        ),
        InlineKeyboardButton(
            text="Год ⏩",
            callback_data=CalendarCB(target=target, action="year_next", year=year, month=month).pack(),
        ),
    )
    builder.row(
        *[
            InlineKeyboardButton(
                text=WEEKDAY_SHORT[day],
                callback_data=CalendarCB(target=target, action="noop", year=year, month=month).pack(),
            )
            for day in range(1, 8)
        ]
    )
    first_weekday, days_in_month = calendar.monthrange(year, month)
    cells: list[InlineKeyboardButton | None] = [None] * first_weekday
    for day in range(1, days_in_month + 1):
        text = str(day)
        if counts:
            count = counts.get(date(year, month, day), 0)
            if count:
                text = f"{day}·{count}"
        cells.append(
            InlineKeyboardButton(
                text=text,
                callback_data=CalendarCB(
                    target=target, action="day", year=year, month=month, day=day
                ).pack(),
            )
        )
    while len(cells) % 7:
        cells.append(None)
    for index in range(0, len(cells), 7):
        buttons: list[InlineKeyboardButton] = []
        for cell in cells[index : index + 7]:
            if cell is None:
                buttons.append(
                    InlineKeyboardButton(
                        text=" ",
                        callback_data=CalendarCB(
                            target=target, action="noop", year=year, month=month
                        ).pack(),
                    )
                )
            else:
                buttons.append(cell)
        builder.row(*buttons)
    if title:
        builder.row(InlineKeyboardButton(text=title, callback_data=back_callback))
    builder.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=back_callback))
    return builder.as_markup()


def day_matches_keyboard(
    season_id: int,
    day: date,
    matches: list[ScheduleMatchRecord],
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in matches:
        builder.button(
            text=(
                f"{MATCH_STATUS_ICONS.get(item.status, '•')} #{item.id} "
                f"{item.start_time.strftime('%H:%M')} {item.home_label} — {item.away_label}"
            ),
            callback_data=MatchCB(action="view", match_id=item.id),
        )
    builder.adjust(1)
    builder.row(
        InlineKeyboardButton(
            text="📆 К календарю",
            callback_data=ScheduleCB(
                action="calendar", season_id=season_id, value=day.strftime("%Y-%m")
            ).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        ),
    )
    return builder.as_markup()


def dates_keyboard(
    season_id: int,
    dates: list[date],
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="📆 Открыть календарь",
        callback_data=ScheduleCB(action="calendar", season_id=season_id).pack(),
    )
    for day in dates:
        builder.button(
            text=f"🗓 {format_date(day)}",
            callback_data=ScheduleCB(
                action="day", season_id=season_id, value=day.isoformat()
            ),
        )
    builder.adjust(1)
    _nav_pages(
        builder,
        lambda value: ScheduleCB(action="dates", season_id=season_id, page=value).pack(),
        page,
        pages,
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def all_matches_keyboard(
    season_id: int,
    matches: list[ScheduleMatchRecord],
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in matches:
        builder.button(
            text=(
                f"{MATCH_STATUS_ICONS.get(item.status, '•')} "
                f"{format_date(item.match_date)} {item.start_time.strftime('%H:%M')} "
                f"{item.home_label} — {item.away_label}"
            ),
            callback_data=MatchCB(action="view", match_id=item.id),
        )
    builder.adjust(1)
    _nav_pages(
        builder,
        lambda value: ScheduleCB(action="all", season_id=season_id, page=value).pack(),
        page,
        pages,
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def club_picker_keyboard(
    season_id: int,
    participants: list[ParticipantRecord],
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in participants:
        builder.button(
            text=f"🛡 {item.club_full_name}",
            callback_data=ScheduleCB(
                action="club_matches", season_id=season_id, value=str(item.id)
            ),
        )
    builder.adjust(1)
    _nav_pages(
        builder,
        lambda value: ScheduleCB(action="clubs", season_id=season_id, page=value).pack(),
        page,
        pages,
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def participant_matches_keyboard(
    season_id: int,
    participant_id: int,
    matches: list[ScheduleMatchRecord],
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in matches:
        builder.button(
            text=(
                f"{MATCH_STATUS_ICONS.get(item.status, '•')} "
                f"{format_date(item.match_date)} {item.start_time.strftime('%H:%M')} "
                f"{item.home_label} — {item.away_label}"
            ),
            callback_data=MatchCB(action="view", match_id=item.id),
        )
    builder.adjust(1)
    _nav_pages(
        builder,
        lambda value: ScheduleCB(
            action="club_matches",
            season_id=season_id,
            page=value,
            value=str(participant_id),
        ).pack(),
        page,
        pages,
    )
    builder.row(
        InlineKeyboardButton(
            text="🛡 Другой клуб",
            callback_data=ScheduleCB(action="clubs", season_id=season_id).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        ),
    )
    return builder.as_markup()


def upcoming_keyboard(
    season_id: int, matches: list[ScheduleMatchRecord]
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in matches:
        builder.button(
            text=(
                f"{MATCH_STATUS_ICONS.get(item.status, '•')} "
                f"{format_date(item.match_date)} {item.start_time.strftime('%H:%M')} "
                f"{item.home_label} — {item.away_label}"
            ),
            callback_data=MatchCB(action="view", match_id=item.id),
        )
    builder.adjust(1)
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def match_card_keyboard(
    match: ScheduleMatchRecord, season_id: int, *, checkin_url: str | None = None, can_checkin: bool = True,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if checkin_url:
        builder.button(text="📢 Открыть отпись", url=checkin_url)
    elif can_checkin:
        builder.button(text="📢 Опубликовать отпись", callback_data=MatchCB(action="checkin", match_id=match.id))
    builder.button(text="👥 Составы команд", callback_data=MatchCB(action="lineups", match_id=match.id))
    builder.button(
        text="⚽ Внести результат" if match.status != "finished" else "⚽ Результат",
        callback_data=ResultMatchCB(action="view", match_id=match.id, value="schedule"),
    )
    if match.is_editable:
        builder.button(text="📅 Перенести матч", callback_data=MatchCB(action="postpone", match_id=match.id))
        builder.button(text="Дополнительно", callback_data=MatchCB(action="more", match_id=match.id))
    builder.button(text="⬅️ Назад", callback_data=ScheduleCB(
        action="round", season_id=season_id, value=str(match.round_number),
    ))
    return builder.adjust(1).as_markup()


def match_edit_keyboard(match: ScheduleMatchRecord) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="📅 Изменить дату",
            callback_data=MatchCB(action="edit_date", match_id=match.id).pack(),
        ),
        InlineKeyboardButton(
            text="🕖 Изменить время",
            callback_data=MatchCB(action="edit_time", match_id=match.id).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="🏟 Изменить стадион",
            callback_data=MatchCB(action="edit_stadium", match_id=match.id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=MatchCB(action="view", match_id=match.id).pack(),
        )
    )
    return builder.as_markup()


def stadium_picker_keyboard(
    match_id: int,
    stadiums: list[StadiumRecord],
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in stadiums:
        label = item.name + (f" · {item.city}" if item.city else "")
        builder.button(
            text=f"🏟 {label}",
            callback_data=MatchCB(
                action="edit_stadium_pick", match_id=match_id, value=str(item.id)
            ),
        )
    builder.button(
        text="🚫 Без стадиона",
        callback_data=MatchCB(action="edit_stadium_pick", match_id=match_id, value="0"),
    )
    builder.adjust(1)
    _nav_pages(
        builder,
        lambda value: MatchCB(
            action="edit_stadium", match_id=match_id, page=value
        ).pack(),
        page,
        pages,
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К матчу",
            callback_data=MatchCB(action="view", match_id=match_id).pack(),
        )
    )
    return builder.as_markup()


def preview_keyboard(
    *,
    back_callback: str,
    can_apply: bool,
    confirm_callback: str | None = None,
    extra_rows: list[tuple[str, str]] | None = None,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if extra_rows:
        for text, callback in extra_rows:
            builder.row(InlineKeyboardButton(text=text, callback_data=callback))
    if can_apply and confirm_callback:
        builder.row(
            InlineKeyboardButton(text="✅ Применить", callback_data=confirm_callback),
            InlineKeyboardButton(text="❌ Отмена", callback_data=back_callback),
        )
    else:
        builder.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=back_callback))
    return builder.as_markup()


def ops_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⏩ Сдвиг сезона",
            callback_data=ScheduleCB(action="shift", season_id=season_id, value="7,").pack(),
        ),
        InlineKeyboardButton(
            text="⏱ Интервал матчей",
            callback_data=ScheduleCB(action="interval", season_id=season_id).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="🕖 Время начала дня",
            callback_data=ScheduleCB(action="start_time", season_id=season_id).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def _shift_value(delta: int, from_date: date | None) -> str:
    return f"{delta},{from_date.isoformat() if from_date else ''}"


def shift_keyboard(
    season_id: int,
    delta: int,
    from_date: date | None,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="−7",
            callback_data=ScheduleCB(
                action="shift", season_id=season_id, value=_shift_value(delta - 7, from_date)
            ).pack(),
        ),
        InlineKeyboardButton(
            text="−1",
            callback_data=ScheduleCB(
                action="shift", season_id=season_id, value=_shift_value(delta - 1, from_date)
            ).pack(),
        ),
        InlineKeyboardButton(
            text="+1",
            callback_data=ScheduleCB(
                action="shift", season_id=season_id, value=_shift_value(delta + 1, from_date)
            ).pack(),
        ),
        InlineKeyboardButton(
            text="+7",
            callback_data=ScheduleCB(
                action="shift", season_id=season_id, value=_shift_value(delta + 7, from_date)
            ).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="📅 С даты",
            callback_data=ScheduleCB(
                action="shift_from",
                season_id=season_id,
                value=f"{delta},{from_date.isoformat() if from_date else ''}",
            ).pack(),
        ),
        InlineKeyboardButton(
            text="👁 Предпросмотр",
            callback_data=ScheduleCB(
                action="shift_preview",
                season_id=season_id,
                value=_shift_value(delta, from_date),
            ).pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="✍️ Своё значение",
            callback_data=ScheduleCB(
                action="shift_input",
                season_id=season_id,
                value=from_date.isoformat() if from_date else "",
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def interval_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for value in (15, 20, 30, 45, 60):
        builder.button(
            text=f"{value} мин",
            callback_data=ScheduleCB(
                action="interval_preview", season_id=season_id, value=str(value)
            ),
        )
    builder.adjust(5)
    builder.row(
        InlineKeyboardButton(
            text="✍️ Своё значение",
            callback_data=ScheduleCB(action="interval_input", season_id=season_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def start_time_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for encoded, label in (
        ("1000", "10:00"),
        ("1200", "12:00"),
        ("1500", "15:00"),
        ("1800", "18:00"),
        ("1900", "19:00"),
        ("2000", "20:00"),
    ):
        builder.button(
            text=label,
            callback_data=ScheduleCB(
                action="start_time_preview", season_id=season_id, value=encoded
            ),
        )
    builder.adjust(3)
    builder.row(
        InlineKeyboardButton(
            text="✍️ Своё значение",
            callback_data=ScheduleCB(action="start_time_input", season_id=season_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def reserve_dates_keyboard(
    season_id: int,
    *,
    target_id: int,
    reserve_dates: tuple[date, ...],
    back_callback: str,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in reserve_dates:
        builder.button(
            text=f"📌 {format_date(item)}",
            callback_data=MoveCB(
                action="reserve_preview",
                season_id=season_id,
                target_id=target_id,
                value=item.isoformat(),
            ),
        )
    builder.adjust(1)
    builder.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=back_callback))
    return builder.as_markup()


def history_keyboard(
    season_id: int, page: int, pages: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    _nav_pages(
        builder,
        lambda value: ScheduleCB(action="history", season_id=season_id, page=value).pack(),
        page,
        pages,
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def undo_keyboard(
    season_id: int, history_id: int, *, available: bool
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if available:
        builder.row(
            InlineKeyboardButton(
                text="✅ Отменить изменение",
                callback_data=ScheduleCB(
                    action="undo_confirm", season_id=season_id, value=str(history_id)
                ).pack(),
            ),
            InlineKeyboardButton(
                text="❌ Назад",
                callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
            ),
        )
    else:
        builder.row(
            InlineKeyboardButton(
                text="⬅️ К расписанию",
                callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
            )
        )
    return builder.as_markup()


def result_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="📅 К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        ),
        InlineKeyboardButton(
            text="🏠 В главное меню", callback_data=MenuCB(action="menu").pack()
        ),
    )
    return builder.as_markup()


def playoff_keyboard(
    season_id: int,
    stages: Iterable[object],
    stage_dates: dict[str, date],
    *,
    has_existing: bool,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for stage in stages:
        chosen = stage_dates.get(stage.code)  # type: ignore[attr-defined]
        builder.button(
            text=f"📅 {stage.title}: {format_date(chosen) if chosen else 'не выбрана'}",  # type: ignore[attr-defined]
            callback_data=PlayoffCB(
                action="pick_date",
                season_id=season_id,
                value=str(stage.index),  # type: ignore[attr-defined]
            ),
        )
    builder.adjust(1)
    builder.row(
        InlineKeyboardButton(
            text="♻️ Перегенерировать плей-офф" if has_existing else "✅ Сгенерировать плей-офф",
            callback_data=PlayoffCB(action="confirm", season_id=season_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def playoff_done_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🏆 К сетке плей-офф",
            callback_data=ScheduleCB(action="playoff", season_id=season_id).pack(),
        ),
        InlineKeyboardButton(
            text="📅 К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        ),
    )
    return builder.as_markup()


def publish_rounds_keyboard(
    season_id: int,
    rounds: list[ScheduleRoundRecord],
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in rounds:
        builder.button(
            text=f"📤 {item.title} · {item.date_range_text}",
            callback_data=SchedulePublishCB(
                action="preview", season_id=season_id, round_number=item.round_number
            ),
        )
    builder.adjust(1)
    _nav_pages(
        builder,
        lambda value: ScheduleCB(
            action="publish_rounds", season_id=season_id, page=value
        ).pack(),
        page,
        pages,
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def publish_method_keyboard(
    season_id: int, round_number: int, *, media: bool = False
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if not media:
        builder.row(
            InlineKeyboardButton(
                text="🤖 Опубликовать через Bot API",
                callback_data=SchedulePublishCB(
                    action="method",
                    season_id=season_id,
                    round_number=round_number,
                    method="bot_api",
                ).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="💎 Опубликовать через Telethon",
            callback_data=SchedulePublishCB(
                action="method",
                season_id=season_id,
                round_number=round_number,
                method="telethon",
            ).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К выбору тура",
            callback_data=ScheduleCB(action="publish_rounds", season_id=season_id).pack(),
        ),
        InlineKeyboardButton(
            text="📅 К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        ),
    )
    return builder.as_markup()


def publish_confirm_keyboard(
    season_id: int, round_number: int, method: str
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✅ Опубликовать",
            callback_data=SchedulePublishCB(
                action="confirm",
                season_id=season_id,
                round_number=round_number,
                method=method,
            ).pack(),
        ),
        InlineKeyboardButton(
            text="❌ Отмена",
            callback_data=SchedulePublishCB(
                action="preview", season_id=season_id, round_number=round_number
            ).pack(),
        ),
    )
    return builder.as_markup()


def publish_result_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="📤 К выбору тура",
            callback_data=ScheduleCB(action="publish_rounds", season_id=season_id).pack(),
        ),
        InlineKeyboardButton(
            text="📅 К расписанию",
            callback_data=ScheduleCB(action="open", season_id=season_id).pack(),
        ),
    )
    return builder.as_markup()
