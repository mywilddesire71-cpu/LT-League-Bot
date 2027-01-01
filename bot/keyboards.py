"""Inline-клавиатуры администратора."""

from __future__ import annotations

import calendar
from datetime import date, datetime
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import (
    CalendarCB,
    ClubCB,
    ClubWizardCB,
    EmojiCB,
    MatchCB,
    MenuCB,
    PublicationEmojiCB,
    PublishCB,
    RatingsCB,
    ReplaceCB,
    ScheduleCB,
    SeasonCB,
    SeasonWizardCB,
    StadiumCB,
    TemplateCB,
)
from bot.public_navigation import PublicCB
from database.league_repositories import (
    ClubRecord,
    EmojiRecord,
    ParticipantRecord,
    SeasonRecord,
    StadiumRecord,
)
from database.repositories import TemplateRecord
from publishers.base import METHOD_BOT_API, METHOD_TELETHON
from services.league_models import (
    SEASON_STATUS_ACTIVE,
    SEASON_STATUS_DRAFT,
    SEASON_STATUS_FINISHED,
    WEEKDAY_SHORT,
    PlayoffStage,
    format_date,
)


def main_menu_keyboard(checkin_match_id: int | None = None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if checkin_match_id:
        builder.row(InlineKeyboardButton(
            text="📢 Опубликовать отпись", callback_data=MatchCB(action="checkin", match_id=checkin_match_id).pack(),
        ))
    for group in (
        (("⚽ Результаты", "results"), ("📅 Расписание", "schedule")),
        (("📊 Таблица", "standings"), ("🏆 Награды", "awards")),
        (("🏟 Управление лигой", "league"), ("⚙️ Настройки", "settings")),
    ):
        builder.row(*(InlineKeyboardButton(text=text, callback_data=MenuCB(action=action).pack())
                      for text, action in group))
    return builder.as_markup()


def diagnostics_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="💎 Тест Premium", callback_data=MenuCB(action="premium"))
    builder.button(text="🎨 Тест шаблона", callback_data=MenuCB(action="templates"))
    builder.button(text="⚙️ Статус системы", callback_data=MenuCB(action="status"))
    builder.button(text="⬅️ В главное меню", callback_data=MenuCB(action="menu"))
    builder.adjust(1)
    return builder.as_markup()


def back_to_menu_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="⬅️ В главное меню", callback_data=MenuCB(action="menu"))
    builder.adjust(1)
    return builder.as_markup()


def cancel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="❌ Отмена", callback_data=PublishCB(action="cancel"))
    builder.adjust(1)
    return builder.as_markup()


def templates_keyboard(
    templates: list[TemplateRecord],
    timezone: str,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    tz = ZoneInfo(timezone)
    for template in templates:
        local_dt: datetime = template.created_at.astimezone(tz)
        emoji_count = len(template.message.custom_emoji_ids)
        builder.button(
            text=f"#{template.id} · {local_dt:%d.%m.%Y %H:%M} · 💎 {emoji_count}",
            callback_data=TemplateCB(action="view", template_id=template.id),
        )
    builder.button(text="⬅️ В главное меню", callback_data=MenuCB(action="menu"))
    builder.adjust(1)
    return builder.as_markup()


def method_keyboard(template_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🤖 Опубликовать через Bot API",
        callback_data=PublishCB(action="method", method=METHOD_BOT_API, template_id=template_id),
    )
    builder.button(
        text="💎 Опубликовать через Telethon",
        callback_data=PublishCB(action="method", method=METHOD_TELETHON, template_id=template_id),
    )
    builder.button(text="⬅️ В главное меню", callback_data=MenuCB(action="menu"))
    builder.adjust(1)
    return builder.as_markup()


def confirm_keyboard(template_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="✅ Опубликовать",
        callback_data=PublishCB(action="confirm", template_id=template_id),
    )
    builder.button(
        text="❌ Отмена",
        callback_data=PublishCB(action="cancel", template_id=template_id),
    )
    builder.adjust(2)
    return builder.as_markup()


def status_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🔄 Обновить", callback_data=MenuCB(action="status_refresh"))
    builder.button(text="⬅️ В главное меню", callback_data=MenuCB(action="menu"))
    builder.adjust(1)
    return builder.as_markup()


def result_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🎨 К шаблонам", callback_data=MenuCB(action="templates"))
    builder.button(text="⬅️ В главное меню", callback_data=MenuCB(action="menu"))
    builder.adjust(1)
    return builder.as_markup()

# --- Phase 02: разделы лиги -------------------------------------------------


def _nav_row(builder: InlineKeyboardBuilder, page: int, total: int, per_page: int, pack) -> None:
    if total <= per_page:
        return
    pages = max(1, (total + per_page - 1) // per_page)
    row: list[InlineKeyboardButton] = []
    if page > 1:
        row.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=pack(page - 1)))
    if page < pages:
        row.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=pack(page + 1)))
    if row:
        builder.row(*row)


def settings_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for label, route in (
        ("⏰ Автоматизация", MenuCB(action="automation").pack()),
        ("🎨 Эмодзи и оформление", MenuCB(action="emojis").pack()),
        ("🖼 Баннеры публикаций", "pubmedia:menu:"),
        ("Формула рейтингов", RatingsCB(action="formula").pack()),
        ("Резервные копии", MenuCB(action="backup").pack()),
        ("Канал публикаций", MenuCB(action="channel").pack()),
        ("Публичная статистика и привязки", PublicCB(action="requests").pack()),
        ("Готовность сезона", MenuCB(action="readiness").pack()),
        ("🔧 Диагностика", MenuCB(action="diagnostics").pack()),
        ("⬅️ Главное меню", MenuCB(action="menu").pack()),
    ):
        builder.button(text=label, callback_data=route)
    return builder.adjust(1).as_markup()


def seasons_menu_keyboard(
    seasons: list[SeasonRecord], page: int, total: int, per_page: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ Создать сезон", callback_data=SeasonCB(action="new"))
    for season in seasons:
        icon = {
            "draft": "📝",
            "active": "🟢",
            "finished": "🏁",
            "archived": "🗄",
        }.get(season.status, "•")
        builder.button(
            text=f"{icon} №{season.number} «{season.name}»",
            callback_data=SeasonCB(action="view", season_id=season.id),
        )
    builder.adjust(1)
    _nav_row(
        builder,
        page,
        total,
        per_page,
        lambda p: SeasonCB(action="list", page=p).pack(),
    )
    builder.button(text="⬅️ В главное меню", callback_data=MenuCB(action="menu"))
    builder.adjust(1)
    return builder.as_markup()


def season_new_keyboard(has_previous: bool, previous_label: str = "") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🆕 Создать с нуля", callback_data=SeasonCB(action="new_blank"))
    if has_previous:
        builder.button(
            text=f"📋 Копировать настройки: {previous_label}",
            callback_data=SeasonCB(action="new_copy"),
        )
    builder.button(text="❌ Отмена", callback_data=MenuCB(action="seasons"))
    builder.adjust(1)
    return builder.as_markup()


def season_card_keyboard(season: SeasonRecord) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="👥 Участники",
        callback_data=SeasonCB(action="participants", season_id=season.id),
    )
    builder.button(
        text="📜 История",
        callback_data=SeasonCB(action="history", season_id=season.id),
    )
    builder.button(text="Переименовать", callback_data=SeasonCB(action="rename", season_id=season.id))
    builder.button(
        text="Скрыть из статистики" if season.is_public else "Восстановить видимость",
        callback_data=SeasonCB(action="hide" if season.is_public else "restore_visibility", season_id=season.id),
    )
    if season.status in (SEASON_STATUS_DRAFT, SEASON_STATUS_ACTIVE):
        builder.button(text="📅 Изменить дату начала", callback_data=ScheduleCB(
            action="season_start_input", season_id=season.id,
        ))
    if season.status == SEASON_STATUS_DRAFT:
        builder.button(
            text="✏️ Изменить настройки",
            callback_data=SeasonCB(action="edit", season_id=season.id),
        )
        builder.button(
            text="🚀 Активировать сезон",
            callback_data=SeasonCB(action="activate", season_id=season.id),
        )
    elif season.status == SEASON_STATUS_ACTIVE:
        builder.button(
            text="🏁 Завершить сезон",
            callback_data=SeasonCB(action="finish", season_id=season.id),
        )
    if season.status in (SEASON_STATUS_DRAFT, SEASON_STATUS_FINISHED):
        builder.button(
            text="🗄 В архив",
            callback_data=SeasonCB(action="archive", season_id=season.id),
        )
    builder.button(text="Удалить сезон", callback_data=SeasonCB(action="delete", season_id=season.id))
    builder.button(text="⬅️ К сезонам", callback_data=SeasonCB(action="list"))
    builder.adjust(1)
    return builder.as_markup()


def season_confirm_keyboard(season_id: int, action: str, label: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=label, callback_data=SeasonCB(action=action, season_id=season_id).pack()
    )
    builder.button(
        text="❌ Отмена",
        callback_data=SeasonCB(action="view", season_id=season_id).pack(),
    )
    builder.adjust(2)
    return builder.as_markup()


def season_participants_keyboard(
    season: SeasonRecord, participants: list[ParticipantRecord]
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if season.status == SEASON_STATUS_DRAFT:
        builder.button(
            text="➕ Добавить клуб",
            callback_data=SeasonCB(action="add_participant", season_id=season.id),
        )
    for participant in participants:
        if participant.status == "active":
            mark = "🟢"
        elif participant.status == "withdrawn":
            mark = "🚫"
        else:
            mark = "🔄"
        builder.button(
            text=f"{mark} #{participant.id} {participant.badge} {participant.club_full_name}",
            callback_data=SeasonCB(
                action="participant", season_id=season.id, value=str(participant.id)
            ),
        )
    builder.button(
        text="⬅️ К сезону", callback_data=SeasonCB(action="view", season_id=season.id)
    )
    builder.adjust(1)
    return builder.as_markup()


def participant_search_cancel_keyboard(season_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button(
            "⬅️ К выбору клубов",
            SeasonCB(action="participant_page", season_id=season_id, page=1).pack(),
        )
    )
    return builder.as_markup()


def participant_picker_keyboard(
    season_id: int,
    clubs: list[ClubRecord],
    *,
    page: int,
    total: int,
    per_page: int,
    selected: set[int] | list[int] | tuple[int, ...],
    countries: list[tuple[str, str, int]],
    country: str = "",
    query: str = "",
    free_slots: int = 0,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    selected_ids = set(selected)
    for club in clubs:
        mark = "✅" if club.id in selected_ids else "⬜"
        premium = "💎 " if club.premium_emoji_id else ""
        builder.row(
            _button(
                f"{mark} {premium}{club.badge} {club.full_name}".strip(),
                SeasonCB(
                    action="participant_toggle",
                    season_id=season_id,
                    page=page,
                    value=str(club.id),
                ).pack(),
            )
        )
    if clubs:
        builder.row(
            _button(
                "☑️ Выбрать всех на странице",
                SeasonCB(
                    action="participant_select_page", season_id=season_id, page=page
                ).pack(),
            )
        )
    if selected_ids:
        builder.row(
            _button(
                "🧹 Очистить выбор",
                SeasonCB(
                    action="participant_clear", season_id=season_id, page=page
                ).pack(),
            )
        )
    _nav_row(
        builder,
        page,
        total,
        per_page,
        lambda p: SeasonCB(
            action="participant_page", season_id=season_id, page=p
        ).pack(),
    )
    country_buttons = [
        _button(
            "✅ 🌍 Все страны" if not country else "🌍 Все страны",
            SeasonCB(
                action="participant_country", season_id=season_id, page=1, value="all"
            ).pack(),
        )
    ]
    for key, label, count in countries:
        if len(key.encode("utf-8")) > 40:
            continue
        mark = "✅ " if country == key else ""
        country_buttons.append(
            _button(
                f"{mark}{label} ({count})",
                SeasonCB(
                    action="participant_country",
                    season_id=season_id,
                    page=1,
                    value=key,
                ).pack(),
            )
        )
    for index in range(0, len(country_buttons), 2):
        builder.row(*country_buttons[index : index + 2])
    search_row = [
        _button(
            "🔎 Изменить поиск" if query else "🔎 Поиск",
            SeasonCB(
                action="participant_search", season_id=season_id, page=page
            ).pack(),
        )
    ]
    if query:
        search_row.append(
            _button(
                "❌ Сбросить поиск",
                SeasonCB(
                    action="participant_search_reset", season_id=season_id, page=1
                ).pack(),
            )
        )
    builder.row(*search_row)
    builder.row(
        _button(
            "✅ Подтвердить состав"
            + (f" ({len(selected_ids)})" if selected_ids else ""),
            SeasonCB(
                action="participant_confirm", season_id=season_id, page=page
            ).pack(),
        )
    )
    builder.row(
        _button(
            "❌ Отмена",
            SeasonCB(action="participants", season_id=season_id).pack(),
        )
    )
    return builder.as_markup()


def participant_action_keyboard(
    season_id: int, participant_id: int, *, active: bool, can_withdraw: bool
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if active and can_withdraw:
        builder.button(
            text="🚫 Снять с турнира",
            callback_data=SeasonCB(
                action="participant_withdraw_confirm",
                season_id=season_id,
                value=f"{participant_id}",
            ),
        )
    builder.button(
        text="⬅️ К участникам",
        callback_data=SeasonCB(action="participants", season_id=season_id),
    )
    builder.adjust(1)
    return builder.as_markup()


def season_wizard_keyboard(*, editing: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="📛 Название", callback_data=SeasonWizardCB(action="edit_name"))
    builder.button(text="🔢 Номер", callback_data=SeasonWizardCB(action="edit_number"))
    builder.button(
        text="📅 Дата начала", callback_data=SeasonWizardCB(action="edit_start_date")
    )
    builder.button(text="⚡ Матчи сегодня · тест", callback_data=SeasonWizardCB(action="test_today"))
    builder.button(text="🛡 Количество клубов", callback_data=SeasonWizardCB(action="edit_clubs"))
    builder.button(text="🔁 Круги", callback_data=SeasonWizardCB(action="edit_rounds"))
    builder.button(text="🗓 Игровые дни", callback_data=SeasonWizardCB(action="edit_weekdays"))
    builder.button(text="🕖 Время начала", callback_data=SeasonWizardCB(action="edit_start_time"))
    builder.button(text="⏱ Интервал", callback_data=SeasonWizardCB(action="edit_interval"))
    builder.button(text="📊 Макс. матчей в день", callback_data=SeasonWizardCB(action="edit_max_matches"))
    builder.button(text="⏳ Дедлайн отписи", callback_data=SeasonWizardCB(action="edit_deadline"))
    builder.button(text="🏅 Очки", callback_data=SeasonWizardCB(action="edit_points"))
    builder.button(text="🏆 Плей-офф", callback_data=SeasonWizardCB(action="edit_playoff"))
    builder.button(text="📅 Выходные", callback_data=SeasonWizardCB(action="edit_off"))
    builder.button(text="📅 Резервные даты", callback_data=SeasonWizardCB(action="edit_reserve"))
    builder.button(text="🕦 Время наград", callback_data=SeasonWizardCB(action="edit_awards_time"))
    builder.button(text="🕦 Время таблицы", callback_data=SeasonWizardCB(action="edit_standings_time"))
    builder.adjust(2)
    builder.row(
        InlineKeyboardButton(
            text="💾 Сохранить изменения" if editing else "✅ Создать сезон",
            callback_data=SeasonWizardCB(action="confirm").pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="❌ Отмена",
            callback_data=SeasonWizardCB(action="cancel").pack(),
        )
    )
    return builder.as_markup()


def calendar_keyboard(target: str, year: int, month: int) -> InlineKeyboardMarkup:
    """Inline-календарь: переключение месяцев/годов и выбор дня."""
    builder = InlineKeyboardBuilder()
    if target == "start_date":
        builder.row(InlineKeyboardButton(text="📅 Сегодня", callback_data=CalendarCB(
            target=target, action="today",
        ).pack()))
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
    cells.extend(
        InlineKeyboardButton(
            text=str(day),
            callback_data=CalendarCB(
                target=target, action="day", year=year, month=month, day=day
            ).pack(),
        )
        for day in range(1, days_in_month + 1)
    )
    while len(cells) % 7:
        cells.append(None)
    for index in range(0, len(cells), 7):
        week = cells[index : index + 7]
        buttons: list[InlineKeyboardButton] = []
        for cell in week:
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
    builder.row(
        InlineKeyboardButton(
            text="✍️ Ввести дату текстом",
            callback_data=CalendarCB(target=target, action="manual", year=year, month=month).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=CalendarCB(target=target, action="back", year=year, month=month).pack(),
        )
    )
    return builder.as_markup()


def weekdays_keyboard(selected: tuple[int, ...] | list[int]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    chosen = set(selected)
    for day in range(1, 8):
        builder.button(
            text=("✅ " if day in chosen else "⬜ ") + WEEKDAY_SHORT[day],
            callback_data=SeasonWizardCB(action="toggle_weekday", value=str(day)),
        )
    builder.adjust(4, 3)
    builder.row(
        InlineKeyboardButton(
            text="✅ Готово", callback_data=SeasonWizardCB(action="summary").pack()
        )
    )
    return builder.as_markup()


def playoff_keyboard(stages: tuple[PlayoffStage, ...] | list[PlayoffStage]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for index, stage in enumerate(stages):
        builder.row(
            InlineKeyboardButton(
                text="➖",
                callback_data=SeasonWizardCB(
                    action="stage_matches", value=f"{index},-1"
                ).pack(),
            ),
            InlineKeyboardButton(
                text=f"{stage.title}: матчей {stage.matches}",
                callback_data=SeasonWizardCB(action="noop").pack(),
            ),
            InlineKeyboardButton(
                text="➕",
                callback_data=SeasonWizardCB(
                    action="stage_matches", value=f"{index},1"
                ).pack(),
            ),
        )
        if index > 0:
            builder.row(
                InlineKeyboardButton(
                    text="➖",
                    callback_data=SeasonWizardCB(
                        action="stage_byes", value=f"{index},-1"
                    ).pack(),
                ),
                InlineKeyboardButton(
                    text=f"Прямых путёвок: {stage.byes}",
                    callback_data=SeasonWizardCB(action="noop").pack(),
                ),
                InlineKeyboardButton(
                    text="➕",
                    callback_data=SeasonWizardCB(
                        action="stage_byes", value=f"{index},1"
                    ).pack(),
                ),
            )
    builder.row(
        InlineKeyboardButton(
            text="➕ Добавить стадию",
            callback_data=SeasonWizardCB(action="stage_add").pack(),
        ),
        InlineKeyboardButton(
            text="➖ Удалить последнюю",
            callback_data=SeasonWizardCB(action="stage_remove").pack(),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="⬅️ К сводке", callback_data=SeasonWizardCB(action="summary").pack()
        )
    )
    return builder.as_markup()


def club_form_cancel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="⬅️ К форме клуба",
        callback_data=ClubWizardCB(action="back_to_form").pack(),
    )
    return builder.as_markup()


def wizard_cancel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="⬅️ К сводке настроек",
        callback_data=SeasonWizardCB(action="summary").pack(),
    )
    return builder.as_markup()


def calendar_manual_keyboard(target: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="⬅️ К календарю",
        callback_data=CalendarCB(target=target, action="open", year=0, month=0),
    )
    return builder.as_markup()


def date_list_keyboard(target: str, dates: tuple[date, ...] | list[date]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for index, item in enumerate(dates):
        builder.button(
            text=f"❌ {format_date(item)}",
            callback_data=SeasonWizardCB(action="date_remove", value=f"{target},{index}"),
        )
    builder.button(
        text="➕ Добавить дату",
        callback_data=CalendarCB(target=target, action="open"),
    )
    builder.button(text="⬅️ К сводке", callback_data=SeasonWizardCB(action="summary"))
    builder.adjust(3)
    return builder.as_markup()


def _button(text: str, callback_data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def clubs_list_keyboard(
    clubs: list[ClubRecord],
    page: int,
    total: int,
    per_page: int,
    *,
    countries: list[tuple[str, str, int]] | None = None,
    query: str = "",
    country: str = "",
    without_emoji: bool = False,
    without_count: int = 0,
    filters_active: bool = False,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("➕ Добавить клуб", ClubCB(action="new").pack()),
        _button(
            "🔎 Изменить поиск" if query else "🔎 Поиск",
            ClubCB(action="search").pack(),
        ),
    )
    builder.row(
        _button(
            f"{'✅' if without_emoji else '💎'} Без эмблемы ({without_count})",
            ClubCB(action="no_emoji", page=1).pack(),
        )
    )
    if filters_active:
        builder.row(
            _button("♻️ Сбросить фильтры", ClubCB(action="reset", page=1).pack())
        )
    if countries:
        country_buttons = [
            _button(
                "✅ 🌍 Все страны" if not country else "🌍 Все страны",
                ClubCB(action="country", value="all", page=1).pack(),
            )
        ]
        for key, label, count in countries:
            if len(key.encode("utf-8")) > 50:
                continue
            mark = "✅ " if country == key else ""
            country_buttons.append(
                _button(
                    f"{mark}{label} ({count})",
                    ClubCB(action="country", value=key, page=1).pack(),
                )
            )
        for index in range(0, len(country_buttons), 2):
            builder.row(*country_buttons[index : index + 2])
    for club in clubs:
        premium = "💎 " if club.premium_emoji_id else ""
        builder.row(
            _button(
                f"{premium}{club.badge} {club.full_name}".strip(),
                ClubCB(action="view", club_id=club.id).pack(),
            )
        )
    _nav_row(
        builder, page, total, per_page, lambda p: ClubCB(action="list", page=p).pack()
    )
    builder.row(_button("⬅️ В главное меню", MenuCB(action="menu").pack()))
    return builder.as_markup()


def club_search_cancel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("⬅️ К списку клубов", ClubCB(action="list").pack()))
    return builder.as_markup()


def club_emoji_wait_keyboard(club_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("❌ Отмена", ClubCB(action="view", club_id=club_id).pack())
    )
    return builder.as_markup()


def club_emoji_clear_keyboard(club_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button(
            "🧹 Да, снять эмблему",
            ClubCB(action="clear_emoji_confirm", club_id=club_id).pack(),
        ),
        _button("❌ Отмена", ClubCB(action="view", club_id=club_id).pack()),
    )
    return builder.as_markup()


def club_card_keyboard(club: ClubRecord) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("✏️ Редактировать", ClubCB(action="edit", club_id=club.id).pack()),
        _button("🏷 Переименовать", ClubCB(action="rename", club_id=club.id).pack()),
    )
    if club.premium_emoji_id:
        builder.row(
            _button(
                "🎨 Заменить эмблему",
                ClubCB(action="assign_emoji", club_id=club.id).pack(),
            ),
            _button(
                "🧹 Снять эмблему",
                ClubCB(action="clear_emoji", club_id=club.id).pack(),
            ),
        )
    else:
        builder.row(
            _button(
                "🎨 Назначить эмблему",
                ClubCB(action="assign_emoji", club_id=club.id).pack(),
            )
        )
    builder.row(
        _button(
            "🔄 Заменить в сезоне",
            ClubCB(action="replace", club_id=club.id).pack(),
        ),
        _button(
            "🚫 Снять с турнира",
            ClubCB(action="withdraw", club_id=club.id).pack(),
        ),
    )
    builder.row(
        _button(
            "📜 История изменений",
            ClubCB(action="history", club_id=club.id, page=1).pack(),
        )
    )
    builder.row(_button("⬅️ К клубам", ClubCB(action="list").pack()))
    return builder.as_markup()


def club_form_keyboard(*, mode: str, value: int = 0, page: int = 1) -> InlineKeyboardMarkup:
    prefix = ClubWizardCB(action="edit", value=str(value), page=page)
    builder = InlineKeyboardBuilder()
    builder.button(text="📛 Полное название", callback_data=prefix.model_copy(update={"field": "full_name"}))
    builder.button(text="🏷 Краткое название", callback_data=prefix.model_copy(update={"field": "short_name"}))
    builder.button(text="🔎 Альтернативные обозначения", callback_data=prefix.model_copy(update={"field": "aliases"}))
    if mode != "rename":
        builder.button(text="🌍 Страна", callback_data=prefix.model_copy(update={"field": "country"}))
        builder.button(
            text="🔠 Код страны",
            callback_data=prefix.model_copy(update={"field": "country_code"}),
        )
        builder.button(text="😀 Обычный эмодзи", callback_data=prefix.model_copy(update={"field": "emoji"}))
        builder.button(
            text="🎨 Premium-эмодзи из библиотеки",
            callback_data=ClubWizardCB(action="emoji_picker", value=str(value), page=1),
        )
        builder.button(
            text="🏟 Стадион",
            callback_data=ClubWizardCB(action="stadium_picker", value=str(value), page=1),
        )
        builder.button(
            text="👤 Telegram ID менеджера",
            callback_data=ClubWizardCB(action="edit", field="manager", value=str(value)),
        )
    builder.adjust(2 if mode != "rename" else 1)
    confirm_text = {
        "create": "✅ Создать клуб",
        "edit": "💾 Сохранить",
        "rename": "🏷 Переименовать",
    }.get(mode, "💾 Сохранить")
    builder.row(
        InlineKeyboardButton(
            text=confirm_text,
            callback_data=ClubWizardCB(action="confirm", value=str(value)).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="❌ Отмена",
            callback_data=ClubWizardCB(action="cancel", value=str(value)).pack(),
        )
    )
    return builder.as_markup()


def club_emoji_picker_keyboard(
    emojis: list[EmojiRecord], page: int, total: int, per_page: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for emoji in emojis:
        builder.button(
            text=f"💎 {emoji.name}",
            callback_data=ClubWizardCB(action="emoji_pick", value=str(emoji.id)),
        )
    builder.adjust(1)
    builder.button(
        text="🧹 Без Premium-эмодзи",
        callback_data=ClubWizardCB(action="emoji_clear").pack(),
    )
    _nav_row(
        builder,
        page,
        total,
        per_page,
        lambda p: ClubWizardCB(action="emoji_picker", page=p).pack(),
    )
    builder.button(
        text="⬅️ К форме клуба",
        callback_data=ClubWizardCB(action="back_to_form").pack(),
    )
    builder.adjust(1)
    return builder.as_markup()


def club_stadium_picker_keyboard(
    stadiums: list[StadiumRecord], page: int, total: int, per_page: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for stadium in stadiums:
        builder.button(
            text=f"🏟 {stadium.name}",
            callback_data=ClubWizardCB(action="stadium_pick", value=str(stadium.id)),
        )
    builder.adjust(1)
    builder.button(
        text="🧹 Без стадиона", callback_data=ClubWizardCB(action="stadium_clear")
    )
    _nav_row(
        builder,
        page,
        total,
        per_page,
        lambda p: ClubWizardCB(action="stadium_picker", page=p).pack(),
    )
    builder.button(
        text="⬅️ К форме клуба",
        callback_data=ClubWizardCB(action="back_to_form").pack(),
    )
    builder.adjust(1)
    return builder.as_markup()


def replace_slot_keyboard(
    club_id: int, participants: list[ParticipantRecord], *, action: str
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in participants:
        builder.button(
            text=(
                f"Сезон «{item.season_name}» · слот #{item.id} · "
                f"{item.club_full_name}"
            ),
            callback_data=ReplaceCB(action=action, participant_id=item.id, club_id=club_id),
        )
    builder.button(text="⬅️ К клубу", callback_data=ClubCB(action="view", club_id=club_id))
    builder.adjust(1)
    return builder.as_markup()


def replace_club_picker_keyboard(
    participant_id: int,
    old_club_id: int,
    clubs: list[ClubRecord],
    page: int,
    total: int,
    per_page: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for club in clubs:
        builder.button(
            text=f"{club.badge} {club.full_name}".strip(),
            callback_data=ReplaceCB(
                action="pick", participant_id=participant_id, club_id=club.id
            ),
        )
    builder.adjust(1)
    _nav_row(
        builder,
        page,
        total,
        per_page,
        lambda p: ReplaceCB(
            action="club_page", participant_id=participant_id, club_id=old_club_id, page=p
        ).pack(),
    )
    builder.button(
        text="⬅️ Назад",
        callback_data=ReplaceCB(action="slot_back", participant_id=participant_id, club_id=old_club_id),
    )
    builder.adjust(1)
    return builder.as_markup()


def replace_rules_keyboard(
    participant_id: int,
    new_club_id: int,
    old_club_id: int,
    *,
    inherit_points: bool,
    inherit_results: bool,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=f"{'✅' if inherit_points else '❌'} Очки клуба",
        callback_data=ReplaceCB(
            action="toggle_points", participant_id=participant_id, club_id=new_club_id
        ),
    )
    builder.button(
        text=f"{'✅' if inherit_results else '❌'} Результаты матчей",
        callback_data=ReplaceCB(
            action="toggle_results", participant_id=participant_id, club_id=new_club_id
        ),
    )
    builder.button(
        text="✅ Подтвердить замену",
        callback_data=ReplaceCB(
            action="confirm", participant_id=participant_id, club_id=new_club_id
        ),
    )
    builder.button(
        text="❌ Отмена",
        callback_data=ReplaceCB(
            action="cancel", participant_id=participant_id, club_id=old_club_id
        ),
    )
    builder.adjust(1)
    return builder.as_markup()


def history_keyboard(
    *, entity: str, entity_id: int, page: int, pages: int
) -> InlineKeyboardMarkup:
    def pack(target: int) -> str:
        if entity == "club":
            return ClubCB(action="history", club_id=entity_id, page=target).pack()
        return SeasonCB(action="history", season_id=entity_id, page=target).pack()

    builder = InlineKeyboardBuilder()
    row: list[InlineKeyboardButton] = []
    if page > 1:
        row.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=pack(page - 1)))
    if page < pages:
        row.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=pack(page + 1)))
    if row:
        builder.row(*row)
    if entity == "club":
        builder.row(
            InlineKeyboardButton(
                text="⬅️ К клубу", callback_data=ClubCB(action="view", club_id=entity_id).pack()
            )
        )
    else:
        builder.row(
            InlineKeyboardButton(
                text="⬅️ К сезону",
                callback_data=SeasonCB(action="view", season_id=entity_id).pack(),
            )
        )
    return builder.as_markup()


def stadiums_menu_keyboard(
    stadiums: list[StadiumRecord], page: int, total: int, per_page: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ Добавить стадион", callback_data=StadiumCB(action="new"))
    for stadium in stadiums:
        builder.button(
            text=f"🏟 {stadium.name}",
            callback_data=StadiumCB(action="view", stadium_id=stadium.id),
        )
    builder.adjust(1)
    _nav_row(
        builder, page, total, per_page, lambda p: StadiumCB(action="list", page=p).pack()
    )
    builder.button(text="⬅️ В главное меню", callback_data=MenuCB(action="menu"))
    builder.adjust(1)
    return builder.as_markup()


def stadium_card_keyboard(stadium: StadiumRecord) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="✏️ Редактировать",
        callback_data=StadiumCB(action="edit", stadium_id=stadium.id),
    )
    builder.button(
        text="🗑 Удалить",
        callback_data=StadiumCB(action="delete", stadium_id=stadium.id),
    )
    builder.button(text="⬅️ К стадионам", callback_data=StadiumCB(action="list"))
    builder.adjust(1)
    return builder.as_markup()


def stadium_form_keyboard(*, mode: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="📛 Название", callback_data=StadiumCB(action="field", value="name")
    )
    builder.button(
        text="🌍 Город", callback_data=StadiumCB(action="field", value="city")
    )
    builder.button(
        text="🌐 Страна", callback_data=StadiumCB(action="field", value="country_code")
    )
    confirm_text = "✅ Создать стадион" if mode == "create" else "💾 Сохранить"
    builder.button(
        text=confirm_text, callback_data=StadiumCB(action="confirm", value=mode)
    )
    builder.button(text="❌ Отмена", callback_data=StadiumCB(action="cancel"))
    builder.adjust(1)
    return builder.as_markup()


def stadium_delete_confirm_keyboard(stadium_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🗑 Да, удалить",
        callback_data=StadiumCB(action="delete_confirm", stadium_id=stadium_id),
    )
    builder.button(
        text="❌ Отмена",
        callback_data=StadiumCB(action="view", stadium_id=stadium_id),
    )
    builder.adjust(2)
    return builder.as_markup()


def emojis_menu_keyboard(
    emojis: list[EmojiRecord], page: int, total: int, per_page: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🎨 Оформление публикаций", callback_data=PublicationEmojiCB(action="menu"))
    builder.button(text="➕ Добавить эмодзи", callback_data=EmojiCB(action="new"))
    for emoji in emojis:
        builder.button(
            text=f"🎨 {emoji.name}",
            callback_data=EmojiCB(action="view", emoji_id=emoji.id),
        )
    builder.adjust(1)
    _nav_row(
        builder, page, total, per_page, lambda p: EmojiCB(action="list", page=p).pack()
    )
    builder.button(text="⬅️ В главное меню", callback_data=MenuCB(action="menu"))
    builder.adjust(1)
    return builder.as_markup()


def emoji_card_keyboard(emoji: EmojiRecord) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="✏️ Изменить название/роль",
        callback_data=EmojiCB(action="edit", emoji_id=emoji.id),
    )
    builder.button(
        text="🗑 Удалить из библиотеки",
        callback_data=EmojiCB(action="delete", emoji_id=emoji.id),
    )
    builder.button(text="⬅️ К эмодзи", callback_data=EmojiCB(action="list"))
    builder.adjust(1)
    return builder.as_markup()


def emoji_delete_confirm_keyboard(emoji_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🗑 Да, удалить",
        callback_data=EmojiCB(action="delete_confirm", emoji_id=emoji_id),
    )
    builder.button(
        text="❌ Отмена", callback_data=EmojiCB(action="view", emoji_id=emoji_id)
    )
    builder.adjust(2)
    return builder.as_markup()
