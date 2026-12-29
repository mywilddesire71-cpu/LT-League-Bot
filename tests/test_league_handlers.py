"""Интеграционные тесты Phase 02 через настоящий Dispatcher и SQLite."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from aiogram.fsm.storage.base import StorageKey
from aiogram.types import MessageEntity

from bot.callbacks import (
    CalendarCB,
    ClubCB,
    ClubWizardCB,
    EmojiCB,
    MenuCB,
    ReplaceCB,
    SeasonCB,
    SeasonWizardCB,
    StadiumCB,
)
from bot.handlers.season_ui import ParticipantPickerStates, SeasonWizardStates
from bot.texts import DENIED_CALLBACK, WAITING_PROMPT_TEXT
from database.league_repositories import SeasonRepository
from services.league_models import PlayoffStage, SeasonSettings, default_season_settings
from tests.fakes import ADMIN_ID, BOLD_ID, STRANGER_ID
from tests.test_handlers import Harness, build_harness, button_callbacks, button_texts


def edit_text(h: Harness) -> str:
    return h.last_edit().text or ""


def edit_markup(h: Harness):
    return h.last_edit().reply_markup


def send_text(h: Harness, chat_id: int = ADMIN_ID) -> str:
    return h.last_text(chat_id)


def two_club_settings() -> SeasonSettings:
    return SeasonSettings(
        clubs_count=2,
        regular_rounds=1,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1),),
    )


async def create_season(
    h: Harness,
    *,
    name: str = "Сезон",
    number: int = 1,
    settings: SeasonSettings | None = None,
) -> int:
    season = await h.app.seasons.create(
        name=name,
        number=number,
        start_date=date(2027, 1, 2),
        settings=settings or default_season_settings(),
        created_by=ADMIN_ID,
    )
    return season.id


# --- Меню и доступ ----------------------------------------------------------


async def test_main_menu_opens_all_six_sections_and_diagnostics_keeps_phase_01(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await h.send_text(ADMIN_ID, "/start")
    assert button_texts(h.last_send(ADMIN_ID).reply_markup) == [
        "⚽ Результаты", "📅 Расписание", "📊 Таблица", "🏆 Награды", "🏟 Управление лигой", "⚙️ Настройки",
    ]


    checks = [
        ("seasons", "🏆 <b>Сезоны</b>"),
        ("schedule", "📅 <b>Расписание</b>"),
        ("results", "⚽ <b>Результаты</b>"),
        ("standings", "📊 <b>Таблица</b>"),
        ("clubs", "🛡 <b>Клубы</b>"),
        ("stadiums", "🏟 <b>Стадионы</b>"),
        ("emojis", "🎨 <b>Библиотека Premium-эмодзи</b>"),
        ("settings", "<b>⚙️ Настройки</b>"),
        ("diagnostics", "🔧 <b>Диагностика</b>"),
    ]
    for action, fragment in checks:
        await h.click(ADMIN_ID, MenuCB(action=action).pack(), message_id=50)
        assert fragment in edit_text(h), action

    assert "Phase 03" in edit_text(h)
    assert button_texts(edit_markup(h)) == [
        "💎 Тест Premium",
        "🎨 Тест шаблона",
        "⚙️ Статус системы",
        "⬅️ В главное меню",
    ]
    assert button_callbacks(edit_markup(h))["💎 Тест Premium"] == MenuCB(action="premium").pack()

    # Старый сценарий Phase 01 запускается из раздела «Диагностика».
    await h.click(ADMIN_ID, MenuCB(action="premium").pack(), message_id=60)
    assert edit_text(h) == WAITING_PROMPT_TEXT
    assert await h.fsm_state() == "PremiumTestStates:waiting_for_message"

    # Настройки не раскрывают секреты.
    await h.click(ADMIN_ID, MenuCB(action="settings").pack(), message_id=61)
    text = edit_text(h)
    assert "версия схемы" not in text
    assert "🖼 Баннеры публикаций" in button_texts(edit_markup(h))
    assert "Секреты" not in text
    assert settings_factory(with_telethon=True).bot_token not in text


async def test_stranger_is_denied_everywhere_and_cannot_touch_state(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    payloads = [
        MenuCB(action="seasons").pack(),
        MenuCB(action="clubs").pack(),
        MenuCB(action="stadiums").pack(),
        MenuCB(action="emojis").pack(),
        MenuCB(action="settings").pack(),
        MenuCB(action="diagnostics").pack(),
        SeasonCB(action="new").pack(),
        SeasonCB(action="list").pack(),
        ClubCB(action="new").pack(),
        ClubCB(action="list").pack(),
        StadiumCB(action="new").pack(),
        EmojiCB(action="new").pack(),
        SeasonWizardCB(action="confirm").pack(),
        ClubWizardCB(action="confirm").pack(),
        CalendarCB(target="start_date", action="day", year=2027, month=1, day=2).pack(),
        ReplaceCB(action="confirm", participant_id=1, club_id=1).pack(),
    ]
    for index, payload in enumerate(payloads):
        await h.click(STRANGER_ID, payload, message_id=100 + index)
    assert len(h.answers()) == len(payloads)
    for answer in h.answers():
        assert answer.text == DENIED_CALLBACK
        assert answer.show_alert is True
    assert h.sends() == []
    assert h.edits() == []
    assert await h.app.seasons.count() == 0
    assert await h.app.clubs.count() == 27
    assert await h.app.stadiums.count() == 26
    assert await h.app.emojis.count() == 0


async def test_stranger_message_does_not_mutate_admin_wizard(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await h.click(ADMIN_ID, MenuCB(action="seasons").pack(), message_id=10)
    await h.click(ADMIN_ID, SeasonCB(action="new_blank").pack(), message_id=10)
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_name").pack(), message_id=10)
    assert await h.fsm_state() == SeasonWizardStates.entering.state
    calls_before = len(h.session.calls)

    await h.send_text(STRANGER_ID, "Взлом", message_id=20)

    assert len(h.session.calls) == calls_before
    data = await h.dp.storage.get_data(
        key=StorageKey(bot_id=h.bot.id, chat_id=ADMIN_ID, user_id=ADMIN_ID)
    )
    assert data["draft"]["name"] == "Сезон 1"
    assert await h.fsm_state() == SeasonWizardStates.entering.state


# --- Мастер сезона и календарь ---------------------------------------------


async def test_season_wizard_calendar_manual_date_create_and_cancel(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await h.click(ADMIN_ID, MenuCB(action="seasons").pack(), message_id=10)
    assert "Сезонов пока нет" in edit_text(h)

    await h.click(ADMIN_ID, SeasonCB(action="new").pack(), message_id=10)
    assert "Создание сезона" in edit_text(h)
    assert "📋" not in "".join(button_texts(edit_markup(h)))
    await h.click(ADMIN_ID, SeasonCB(action="new_blank").pack(), message_id=10)
    summary = edit_text(h)
    assert "Мастер сезона — сводка настроек" in summary
    assert "Клубов: <b>10</b>" in summary
    assert "туров: <b>18</b>" in summary
    assert "матчей регулярки: <b>90</b>" in summary
    assert f"Дата начала: <b>{datetime.now(ZoneInfo(h.settings.timezone)):%d.%m.%Y}</b>" in summary
    assert await h.app.seasons.count() == 0
    assert await h.fsm_state() == SeasonWizardStates.active.state

    # Отмена незавершённого мастера: сезон не создан, состояние очищено.
    await h.click(ADMIN_ID, SeasonWizardCB(action="cancel").pack(), message_id=10)
    assert "🏆 <b>Сезоны</b>" in edit_text(h)
    assert await h.fsm_state() is None
    assert await h.app.seasons.count() == 0

    # Начинаем заново и редактируем параметры.
    await h.click(ADMIN_ID, SeasonCB(action="new_blank").pack(), message_id=10)
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_name").pack(), message_id=10)
    assert "название сезона" in edit_text(h)
    await h.send_text(ADMIN_ID, "  Лига   2027  ", message_id=20)
    assert "Лига 2027" in send_text(h)
    assert await h.fsm_state() == SeasonWizardStates.active.state

    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_number").pack(), message_id=21)
    await h.send_text(ADMIN_ID, "7", message_id=22)
    assert "Номер сезона: <b>7</b>" in send_text(h)

    # Календарь: переключение месяцев, годов и выбор дня.
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_start_date").pack(), message_id=23)
    assert "Календарь: выбор даты начала сезона" in edit_text(h)
    assert f"{datetime.now(ZoneInfo(h.settings.timezone)):%m.%Y}" in button_texts(edit_markup(h))
    await h.click(
        ADMIN_ID,
        CalendarCB(target="start_date", action="month_next", year=2027, month=1).pack(),
        message_id=23,
    )
    assert "02.2027" in edit_text(h)
    await h.click(
        ADMIN_ID,
        CalendarCB(target="start_date", action="year_next", year=2027, month=2).pack(),
        message_id=23,
    )
    assert "02.2028" in edit_text(h)
    assert "29" in button_texts(edit_markup(h))  # 2028 — високосный год
    await h.click(
        ADMIN_ID,
        CalendarCB(target="start_date", action="month_prev", year=2028, month=2).pack(),
        message_id=23,
    )
    assert "01.2028" in edit_text(h)
    await h.click(
        ADMIN_ID,
        CalendarCB(target="start_date", action="day", year=2028, month=1, day=15).pack(),
        message_id=23,
    )
    assert "Дата начала: <b>15.01.2028</b>" in edit_text(h)

    # Ручной ввод даты: ошибка не сбрасывает ввод, корректная дата принимается.
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_start_date").pack(), message_id=24)
    await h.click(
        ADMIN_ID,
        CalendarCB(target="start_date", action="manual", year=2028, month=1).pack(),
        message_id=24,
    )
    assert "ДД.ММ.ГГГГ" in edit_text(h)
    await h.send_text(ADMIN_ID, "31.02.2028", message_id=25)
    assert "не существует" in send_text(h)
    assert await h.fsm_state() == SeasonWizardStates.entering.state
    await h.send_text(ADMIN_ID, "05.02.2028", message_id=26)
    assert "05.02.2028" in send_text(h)
    assert "Мастер сезона" in send_text(h)
    assert await h.fsm_state() == SeasonWizardStates.active.state

    # Игровые дни.
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_weekdays").pack(), message_id=27)
    assert "Игровые дни недели" in edit_text(h)
    await h.click(
        ADMIN_ID, SeasonWizardCB(action="toggle_weekday", value="1").pack(), message_id=27
    )
    await h.click(ADMIN_ID, SeasonWizardCB(action="summary").pack(), message_id=27)
    assert "Пн, Сб, Вс" in edit_text(h)

    # Числовые поля с проверкой ошибок.
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_clubs").pack(), message_id=28)
    await h.send_text(ADMIN_ID, "abc", message_id=29)
    assert "целое число" in send_text(h)
    assert await h.fsm_state() == SeasonWizardStates.entering.state
    await h.send_text(ADMIN_ID, "8", message_id=30)
    summary = send_text(h)
    assert "Клубов: <b>8</b>" in summary
    assert "туров: <b>14</b>" in summary
    assert "матчей регулярки: <b>56</b>" in summary

    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_points").pack(), message_id=31)
    await h.send_text(ADMIN_ID, "3, 1, 0", message_id=32)
    assert "победа <b>3</b>, ничья <b>1</b>, поражение <b>0</b>" in send_text(h)

    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_start_time").pack(), message_id=33)
    await h.send_text(ADMIN_ID, "18:30", message_id=34)
    assert "18:30" in send_text(h)

    # Плей-офф: у добавляемой стадии проверяем расчёт.
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_playoff").pack(), message_id=35)
    assert "Формат плей-офф" in edit_text(h)
    await h.click(ADMIN_ID, SeasonWizardCB(action="summary").pack(), message_id=35)

    await h.click(ADMIN_ID, SeasonWizardCB(action="confirm").pack(), message_id=36)
    assert await h.fsm_state() is None
    assert await h.app.seasons.count() == 1
    seasons, _ = await h.app.seasons.list_page(1, 10)
    season = seasons[0]
    assert season.name == "Лига 2027"
    assert season.number == 7
    assert season.start_date == date(2028, 2, 5)
    assert season.status == "draft"
    assert season.settings.clubs_count == 8
    assert season.settings.regular_rounds == 2
    assert season.settings.total_regular_rounds == 14
    assert season.settings.game_weekdays == (1, 6, 7)
    assert season.settings.game_day_start.strftime("%H:%M") == "18:30"
    assert season.settings.points_win == 3
    assert season.settings.playoff_teams == 6
    assert "Сезон №7 «Лига 2027»" in edit_text(h)

    # Копирование настроек предыдущего сезона и независимость сезонов.
    await h.click(ADMIN_ID, SeasonCB(action="new").pack(), message_id=37)
    buttons = button_texts(edit_markup(h))
    assert any(text.startswith("📋 Копировать настройки: №7") for text in buttons)
    await h.click(ADMIN_ID, SeasonCB(action="new_copy").pack(), message_id=37)
    assert "Клубов: <b>8</b>" in edit_text(h)
    await h.click(ADMIN_ID, SeasonWizardCB(action="confirm").pack(), message_id=37)
    seasons, total = await h.app.seasons.list_page(1, 10)
    assert total == 2
    copied = next(item for item in seasons if item.id != season.id)
    assert copied.number == 8
    assert copied.copied_from_season_id == season.id
    assert copied.settings.clubs_count == 8
    assert copied.start_date == datetime.now(ZoneInfo(copied.settings.timezone)).date()

    # Меняем настройки нового сезона — предыдущий не изменяется.
    await h.click(ADMIN_ID, SeasonCB(action="edit", season_id=copied.id).pack(), message_id=38)
    assert "Мастер сезона" in edit_text(h)
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_clubs").pack(), message_id=38)
    await h.send_text(ADMIN_ID, "10", message_id=39)
    await h.click(ADMIN_ID, SeasonWizardCB(action="confirm").pack(), message_id=40)
    first = await h.app.seasons.get(season.id)
    second = await h.app.seasons.get(copied.id)
    assert first is not None and first.settings.clubs_count == 8
    assert second is not None and second.settings.clubs_count == 10


async def test_wizard_invalid_confirm_and_playoff_editing(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await h.click(ADMIN_ID, MenuCB(action="seasons").pack(), message_id=10)
    await h.click(ADMIN_ID, SeasonCB(action="new_blank").pack(), message_id=10)
    # Ломаем игровые дни: снимаем оба дня — подтверждение невозможно.
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_weekdays").pack(), message_id=10)
    for day in ("6", "7"):
        await h.click(
            ADMIN_ID,
            SeasonWizardCB(action="toggle_weekday", value=day).pack(),
            message_id=10,
        )
    await h.click(ADMIN_ID, SeasonWizardCB(action="summary").pack(), message_id=10)
    assert "Проверьте настройки" in edit_text(h)
    await h.click(ADMIN_ID, SeasonWizardCB(action="confirm").pack(), message_id=10)
    assert "Проверьте настройки" in (h.last_answer().text or "")
    assert h.last_answer().show_alert is True
    assert await h.app.seasons.count() == 0

    # Плей-офф: изменение матчей стадии и попытка добавить стадию к финалу.
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_playoff").pack(), message_id=10)
    await h.click(
        ADMIN_ID,
        SeasonWizardCB(action="stage_byes", value="1,-1").pack(),
        message_id=10,
    )
    assert "Прямых путёвок: 1" in button_texts(edit_markup(h))
    await h.click(
        ADMIN_ID,
        SeasonWizardCB(action="stage_matches", value="0,1").pack(),
        message_id=10,
    )
    assert "Четвертьфинал: матчей 3" in button_texts(edit_markup(h))
    await h.click(ADMIN_ID, SeasonWizardCB(action="stage_add").pack(), message_id=10)
    assert "Нельзя добавить стадию" in (h.last_answer().text or "")
    await h.click(ADMIN_ID, SeasonWizardCB(action="summary").pack(), message_id=10)
    assert "Проверьте настройки" in edit_text(h)

    await h.click(ADMIN_ID, SeasonWizardCB(action="cancel").pack(), message_id=10)
    assert await h.app.seasons.count() == 0


async def test_dates_off_and_reserve_via_calendar(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await h.click(ADMIN_ID, MenuCB(action="seasons").pack(), message_id=10)
    await h.click(ADMIN_ID, SeasonCB(action="new_blank").pack(), message_id=10)
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_off").pack(), message_id=10)
    assert "Выходные дни" in edit_text(h)
    await h.click(ADMIN_ID, CalendarCB(target="off", action="open").pack(), message_id=10)
    assert "Календарь: выбор выходного дня" in edit_text(h)
    await h.click(
        ADMIN_ID,
        CalendarCB(target="off", action="day", year=2027, month=1, day=6).pack(),
        message_id=10,
    )
    assert "06.01.2027" in edit_text(h)
    await h.click(ADMIN_ID, SeasonWizardCB(action="edit_reserve").pack(), message_id=10)
    await h.click(ADMIN_ID, CalendarCB(target="reserve", action="open").pack(), message_id=10)
    assert "Календарь: выбор резервной даты" in edit_text(h)
    await h.click(
        ADMIN_ID,
        CalendarCB(target="reserve", action="day", year=2027, month=1, day=6).pack(),
        message_id=10,
    )
    assert h.last_answer().show_alert is True
    assert "уже выбрана" in (h.last_answer().text or "")
    await h.click(
        ADMIN_ID,
        CalendarCB(target="reserve", action="day", year=2027, month=1, day=7).pack(),
        message_id=10,
    )
    assert "07.01.2027" in edit_text(h)
    await h.click(
        ADMIN_ID,
        SeasonWizardCB(action="date_remove", value="off,0").pack(),
        message_id=10,
    )
    await h.click(ADMIN_ID, SeasonWizardCB(action="summary").pack(), message_id=10)
    assert "Выходные: нет" in edit_text(h)
    assert "Резервные даты: 07.01.2027" in edit_text(h)
    await h.click(ADMIN_ID, SeasonWizardCB(action="confirm").pack(), message_id=10)
    seasons, _ = await h.app.seasons.list_page(1, 10)
    assert seasons[0].settings.off_dates == ()
    assert seasons[0].settings.reserve_dates == (date(2027, 1, 7),)


# --- Клубы через интерфейс --------------------------------------------------


async def _fill_club_field(h: Harness, field: str, value: str) -> None:
    await h.click(
        ADMIN_ID,
        ClubWizardCB(action="edit", field=field).pack(),
        message_id=10,
    )
    await h.send_text(ADMIN_ID, value, message_id=20)


async def test_club_ui_create_validate_edit_rename_history_and_cancel(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await h.click(ADMIN_ID, MenuCB(action="clubs").pack(), message_id=10)
    assert "🛡 <b>Клубы</b>" in edit_text(h)
    assert "Страница 1 из 6 · всего: 27" in edit_text(h)
    assert "Арсенал" in edit_text(h)
    await h.click(ADMIN_ID, ClubCB(action="new").pack(), message_id=10)
    assert "Новый клуб" in edit_text(h)
    await h.click(ADMIN_ID, ClubWizardCB(action="cancel").pack(), message_id=10)
    assert "🛡 <b>Клубы</b>" in edit_text(h)
    assert await h.app.clubs.count() == 27
    assert await h.fsm_state() is None

    await h.click(ADMIN_ID, ClubCB(action="new").pack(), message_id=10)
    assert "🔠 Код страны" in button_texts(edit_markup(h))
    await _fill_club_field(h, "full_name", "ФК Динамо")
    assert "ФК Динамо" in send_text(h)
    await _fill_club_field(h, "short_name", "ДИН")
    await _fill_club_field(h, "aliases", "Динамо, ДИН-2")
    await _fill_club_field(h, "country", "Россия")
    assert "🔠 Код страны: <b>RU</b>" in send_text(h)
    await _fill_club_field(h, "emoji", "⚽")
    await h.click(ADMIN_ID, ClubWizardCB(action="confirm").pack(), message_id=10)
    created = await h.app.clubs.search_all(query="ФК Динамо")
    assert len(created) == 1
    club = created[0]
    assert club.id == 28
    assert f"🛡 <b>Клуб #{club.id}</b>" in edit_text(h)
    card = edit_text(h)
    assert "ФК Динамо" in card and "ДИН-2" in card and "Россия" in card and "⚽" in card
    assert "код <code>RU</code>" in card
    assert "резервное оформление: ⚽" in card
    assert "Альтернативные обозначения (OCR)" in card
    assert club.aliases == ("Динамо", "ДИН-2")
    assert club.country_code == "RU"
    assert club.badge == "⚽"
    assert await h.fsm_state() is None

    # Дубликат названия: клуб не создаётся, показывается ошибка.
    await h.click(ADMIN_ID, ClubCB(action="new").pack(), message_id=10)
    await _fill_club_field(h, "full_name", "фк динамо")
    await _fill_club_field(h, "short_name", "Д2")
    await h.click(ADMIN_ID, ClubWizardCB(action="confirm").pack(), message_id=10)
    assert h.last_answer().show_alert is True
    assert "уже используется" in (h.last_answer().text or "")
    assert "⚠️" in edit_text(h)
    assert await h.app.clubs.count() == 28
    await h.click(ADMIN_ID, ClubWizardCB(action="cancel").pack(), message_id=10)

    # Редактирование: смена страны автоматически обновляет код страны,
    # ручной ввод кода сохраняется.
    await h.click(ADMIN_ID, ClubCB(action="edit", club_id=club.id).pack(), message_id=10)
    await _fill_club_field(h, "country", "Беларусь")
    assert "🔠 Код страны: <b>BY</b>" in send_text(h)
    await _fill_club_field(h, "country_code", "kz")
    assert "🔠 Код страны: <b>KZ</b>" in send_text(h)
    await _fill_club_field(h, "country_code", "BY")
    await _fill_club_field(h, "manager", "123456789")
    await h.click(ADMIN_ID, ClubWizardCB(action="confirm").pack(), message_id=10)
    assert "Беларусь" in edit_text(h)
    assert "код <code>BY</code>" in edit_text(h)
    assert "<code>123456789</code>" in edit_text(h)

    # Переименование — отдельная операция, ID клуба сохраняется.
    await h.click(ADMIN_ID, ClubCB(action="rename", club_id=club.id).pack(), message_id=10)
    assert "Переименование клуба" in edit_text(h)
    assert "Страна" not in edit_text(h)
    rename_buttons = button_texts(edit_markup(h))
    assert "🌍 Страна" not in rename_buttons
    assert "🔠 Код страны" not in rename_buttons
    await _fill_club_field(h, "full_name", "ФК Динамо Минск")
    await h.click(ADMIN_ID, ClubWizardCB(action="confirm").pack(), message_id=10)
    club = await h.app.clubs.get(club.id)
    assert club is not None and club.full_name == "ФК Динамо Минск"
    assert club.country == "Беларусь"
    assert club.country_code == "BY"
    assert "ФК Динамо Минск" in edit_text(h)

    # История изменений.
    await h.click(ADMIN_ID, ClubCB(action="history", club_id=club.id, page=1).pack(), message_id=10)
    history = edit_text(h)
    assert "История клуба" in history
    assert "Клуб переименован" in history
    assert "Изменены данные клуба" in history
    assert "Добавлен клуб" in history


async def test_club_ui_pagination(database, settings_factory) -> None:
    h = await build_harness(settings_factory, database)
    for index in range(7):
        await h.app.clubs.create(
            full_name=f"Клуб номер {index}",
            short_name=f"К{index}",
            actor_id=ADMIN_ID,
        )

    def page_club_ids(markup) -> list[int]:
        ids: list[int] = []
        for row in markup.inline_keyboard:
            for button in row:
                data = button.callback_data or ""
                if data.startswith("club:view:"):
                    ids.append(ClubCB.unpack(data).club_id)
        return ids

    await h.click(ADMIN_ID, MenuCB(action="clubs").pack(), message_id=10)
    assert "Страница 1 из 7 · всего: 34" in edit_text(h)
    seen: list[int] = []
    for page in range(1, 8):
        await h.click(ADMIN_ID, ClubCB(action="list", page=page).pack(), message_id=10)
        assert f"Страница {page} из 7" in edit_text(h)
        ids = page_club_ids(edit_markup(h))
        assert len(ids) == (5 if page < 7 else 4)
        seen.extend(ids)
    assert len(seen) == len(set(seen)) == 34
    assert "⬅️ Назад" in button_callbacks(edit_markup(h))


# --- Замена, снятие и участники сезона -------------------------------------


async def test_club_replace_withdraw_via_ui_and_cancel(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    season_id = await create_season(h, settings=two_club_settings())
    old_club = await h.app.clubs.create(
        full_name="Старый клуб", short_name="СТ", actor_id=ADMIN_ID
    )
    new_club = await h.app.clubs.create(
        full_name="Новый клуб", short_name="НОВ", actor_id=ADMIN_ID
    )
    participant = await h.app.seasons.add_participant(
        season_id, old_club.id, actor_id=ADMIN_ID
    )

    await h.click(ADMIN_ID, ClubCB(action="replace", club_id=old_club.id).pack(), message_id=10)
    assert "Замена клуба в сезоне" in edit_text(h)
    await h.click(
        ADMIN_ID,
        ReplaceCB(
            action="replace_slot", participant_id=participant.id, club_id=old_club.id
        ).pack(),
        message_id=10,
    )
    assert "Замена клуба: выбор нового клуба" in edit_text(h)
    all_clubs = await h.app.clubs.search_all()
    picker_per_page = 6

    def picker_page_for(name: str, *, taken_name: str) -> int:
        available = [club for club in all_clubs if club.full_name != taken_name]
        index = next(i for i, club in enumerate(available) if club.full_name == name)
        return index // picker_per_page + 1

    await h.click(
        ADMIN_ID,
        ReplaceCB(
            action="club_page",
            participant_id=participant.id,
            club_id=old_club.id,
            page=picker_page_for("Новый клуб", taken_name="Старый клуб"),
        ).pack(),
        message_id=10,
    )
    assert "Замена клуба: выбор нового клуба" in edit_text(h)
    picker_buttons = button_texts(edit_markup(h))
    assert any("Новый клуб" in text for text in picker_buttons)
    assert not any("Старый клуб" in text for text in picker_buttons)
    await h.click(
        ADMIN_ID,
        ReplaceCB(action="pick", participant_id=participant.id, club_id=new_club.id).pack(),
        message_id=10,
    )
    rules_text = edit_text(h)
    assert "Правила наследования" in rules_text
    assert "✅ наследуются" in rules_text
    await h.click(
        ADMIN_ID,
        ReplaceCB(
            action="toggle_points", participant_id=participant.id, club_id=new_club.id
        ).pack(),
        message_id=10,
    )
    assert "❌ не наследуются" in edit_text(h)
    await h.click(
        ADMIN_ID,
        ReplaceCB(
            action="toggle_results", participant_id=participant.id, club_id=new_club.id
        ).pack(),
        message_id=10,
    )
    assert edit_text(h).count("❌ не наследуются") == 2
    await h.click(
        ADMIN_ID,
        ReplaceCB(action="confirm", participant_id=participant.id, club_id=new_club.id).pack(),
        message_id=10,
    )
    result = edit_text(h)
    assert "Замена клуба выполнена" in result
    assert "Слот участника <b>#" in result
    assert "Старый клуб: <b>Старый клуб</b>" in result
    after = await h.app.seasons.get_participant(participant.id)
    assert after is not None
    assert after.id == participant.id
    assert after.club_id == new_club.id
    history, total = await h.app.seasons.replacement_history(participant_id=participant.id)
    assert total == 1
    assert history[0].inherit_points is False
    assert history[0].inherit_results is False
    assert history[0].preserve_old_club_history is True
    assert history[0].preserve_player_stats is True
    assert await h.app.clubs.get(old_club.id) is not None
    assert await h.fsm_state() is None

    # Отмена замены: выбираем старый клуб обратно, но не подтверждаем.
    await h.click(ADMIN_ID, ClubCB(action="replace", club_id=new_club.id).pack(), message_id=10)
    await h.click(
        ADMIN_ID,
        ReplaceCB(
            action="replace_slot", participant_id=participant.id, club_id=new_club.id
        ).pack(),
        message_id=10,
    )
    await h.click(
        ADMIN_ID,
        ReplaceCB(
            action="club_page",
            participant_id=participant.id,
            club_id=new_club.id,
            page=picker_page_for("Старый клуб", taken_name="Новый клуб"),
        ).pack(),
        message_id=10,
    )
    await h.click(
        ADMIN_ID,
        ReplaceCB(action="pick", participant_id=participant.id, club_id=old_club.id).pack(),
        message_id=10,
    )
    assert "Новый клуб: <b>Старый клуб</b>" in edit_text(h)
    await h.click(
        ADMIN_ID,
        ReplaceCB(action="cancel", participant_id=participant.id, club_id=new_club.id).pack(),
        message_id=10,
    )
    assert "🛡 <b>Клуб #" in edit_text(h)
    assert (await h.app.seasons.replacement_history(participant_id=participant.id))[1] == 1
    current = await h.app.seasons.get_participant(participant.id)
    assert current is not None and current.club_id == new_club.id

    # Устаревшее подтверждение после сброса состояния не меняет данные.
    await h.click(
        ADMIN_ID,
        ReplaceCB(action="confirm", participant_id=participant.id, club_id=old_club.id).pack(),
        message_id=10,
    )
    assert h.last_answer().show_alert is True
    assert "устарела" in (h.last_answer().text or "").lower()
    assert (await h.app.seasons.replacement_history(participant_id=participant.id))[1] == 1

    # Снятие клуба с турнира — с подтверждением.
    await h.click(ADMIN_ID, ClubCB(action="withdraw", club_id=new_club.id).pack(), message_id=10)
    assert "Снять клуб с турнира?" in edit_text(h)
    await h.click(
        ADMIN_ID,
        ReplaceCB(action="withdraw_do", participant_id=participant.id, club_id=new_club.id).pack(),
        message_id=10,
    )
    withdrawn = await h.app.seasons.get_participant(participant.id)
    assert withdrawn is not None and withdrawn.status == "withdrawn"
    assert withdrawn.withdrawn_at is not None
    assert withdrawn.id == participant.id
    assert "🛡 <b>Клуб #" in edit_text(h)

    # Повторное снятие уже снятого участника не проходит.
    await h.click(ADMIN_ID, ClubCB(action="withdraw", club_id=new_club.id).pack(), message_id=10)
    assert "не участвует" in (h.last_answer().text or "")


async def test_season_card_participants_activation_history_and_statuses(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    season_id = await create_season(h, settings=two_club_settings())
    clubs = []
    for index in range(2):
        clubs.append(
            await h.app.clubs.create(
                full_name=f"Клуб {index}", short_name=f"К{index}", actor_id=ADMIN_ID
            )
        )
    await h.click(ADMIN_ID, MenuCB(action="seasons").pack(), message_id=10)
    assert "№1 «Сезон»" in edit_text(h)
    await h.click(ADMIN_ID, SeasonCB(action="view", season_id=season_id).pack(), message_id=10)
    assert "Сезон №1 «Сезон»" in edit_text(h)
    await h.click(ADMIN_ID, SeasonCB(action="participants", season_id=season_id).pack(), message_id=10)
    assert "Участников пока нет" in edit_text(h)

    # Массовый выбор: поиск по названию, отметки нескольких клубов и подтверждение.
    await h.click(
        ADMIN_ID, SeasonCB(action="add_participant", season_id=season_id).pack(), message_id=10
    )
    assert "Добавить клубы в сезон" in edit_text(h)
    assert "свободных слотов: <b>2</b>" in edit_text(h)
    assert "Выбрано: <b>0</b> из <b>2</b> доступных слотов" in edit_text(h)
    await h.click(
        ADMIN_ID, SeasonCB(action="participant_search", season_id=season_id).pack(), message_id=10
    )
    assert "Поиск клуба для добавления" in edit_text(h)
    assert await h.fsm_state() == ParticipantPickerStates.searching.state
    await h.send_text(ADMIN_ID, "Клуб", message_id=20)
    picker_text = send_text(h)
    assert "🔎 Фильтры: <b>поиск «Клуб»</b>" in picker_text
    assert "свободных слотов: <b>2</b>" in picker_text
    assert await h.fsm_state() == ParticipantPickerStates.active.state

    await h.click(
        ADMIN_ID,
        SeasonCB(
            action="participant_toggle", season_id=season_id, page=1, value=str(clubs[0].id)
        ).pack(),
        message_id=10,
    )
    assert "Выбрано: <b>1</b> из <b>2</b> доступных слотов" in edit_text(h)
    assert any(
        text.startswith("✅") and "Клуб 0" in text for text in button_texts(edit_markup(h))
    )
    await h.click(
        ADMIN_ID,
        SeasonCB(
            action="participant_toggle", season_id=season_id, page=1, value=str(clubs[1].id)
        ).pack(),
        message_id=10,
    )
    assert "Выбрано: <b>2</b> из <b>2</b> доступных слотов" in edit_text(h)
    assert any(
        text.startswith("✅") and "Клуб 1" in text for text in button_texts(edit_markup(h))
    )

    # Превышение лимита: третий клуб отметить нельзя.
    await h.click(
        ADMIN_ID,
        SeasonCB(
            action="participant_toggle", season_id=season_id, page=1, value="1"
        ).pack(),
        message_id=10,
    )
    assert h.last_answer().show_alert is True
    assert "Достигнут лимит сезона: выбрано клубов 2 из 2" in (h.last_answer().text or "")
    assert "Выбрано: <b>2</b> из <b>2</b>" in edit_text(h)

    # Подтверждение состава одной кнопкой без отдельного подтверждения клубов.
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_confirm", season_id=season_id, page=1).pack(),
        message_id=10,
    )
    assert "Добавлено клубов в сезон: 2" in (h.last_answer().text or "")
    assert await h.fsm_state() is None
    participants_text = edit_text(h)
    assert "Клуб 0" in participants_text and "Клуб 1" in participants_text
    assert "🟢 активен" in participants_text
    assert await h.app.seasons.get(season_id) is not None

    # Активация — только после подтверждения.
    await h.click(ADMIN_ID, SeasonCB(action="view", season_id=season_id).pack(), message_id=10)
    await h.click(ADMIN_ID, SeasonCB(action="activate", season_id=season_id).pack(), message_id=10)
    assert "Активировать сезон?" in edit_text(h)
    season = await h.app.seasons.get(season_id)
    assert season is not None and season.status == "draft"
    await h.click(
        ADMIN_ID, SeasonCB(action="activate_confirm", season_id=season_id).pack(), message_id=10
    )
    season = await h.app.seasons.get(season_id)
    assert season is not None and season.status == "active"
    assert "Статус: <b>активный</b>" in edit_text(h)

    # Изменение настроек активного сезона запрещено.
    await h.click(ADMIN_ID, SeasonCB(action="edit", season_id=season_id).pack(), message_id=10)
    assert h.last_answer().show_alert is True

    # Завершение и архив — с подтверждениями.
    await h.click(ADMIN_ID, SeasonCB(action="finish", season_id=season_id).pack(), message_id=10)
    assert "Завершить сезон?" in edit_text(h)
    await h.click(
        ADMIN_ID, SeasonCB(action="finish_confirm", season_id=season_id).pack(), message_id=10
    )
    season = await h.app.seasons.get(season_id)
    assert season is not None and season.status == "finished"
    await h.click(ADMIN_ID, SeasonCB(action="archive", season_id=season_id).pack(), message_id=10)
    assert "Перенести сезон в архив?" in edit_text(h)
    await h.click(
        ADMIN_ID, SeasonCB(action="archive_confirm", season_id=season_id).pack(), message_id=10
    )
    season = await h.app.seasons.get(season_id)
    assert season is not None and season.status == "archived"

    await h.click(ADMIN_ID, SeasonCB(action="history", season_id=season_id, page=1).pack(), message_id=10)
    history = edit_text(h)
    assert "История сезона" in history
    assert "Сезон №1 «Сезон»" in history
    assert "архив" in history.lower()


async def test_season_activation_requires_full_roster(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    season_id = await create_season(h, settings=two_club_settings())
    club = await h.app.clubs.create(full_name="Один клуб", short_name="ОДИН", actor_id=ADMIN_ID)
    await h.app.seasons.add_participant(season_id, club.id, actor_id=ADMIN_ID)
    await h.click(ADMIN_ID, MenuCB(action="seasons").pack(), message_id=10)
    await h.click(ADMIN_ID, SeasonCB(action="activate", season_id=season_id).pack(), message_id=10)
    await h.click(
        ADMIN_ID, SeasonCB(action="activate_confirm", season_id=season_id).pack(), message_id=10
    )
    assert h.last_answer().show_alert is True
    assert "активных участников 1" in (h.last_answer().text or "")
    season = await h.app.seasons.get(season_id)
    assert season is not None and season.status == "draft"


# --- Стадионы через интерфейс ----------------------------------------------


async def test_stadium_ui_crud_duplicates_and_delete_protection(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await h.click(ADMIN_ID, MenuCB(action="stadiums").pack(), message_id=10)
    assert "🏟 <b>Стадионы</b>" in edit_text(h)
    assert "Страница 1 из 6 · всего: 26" in edit_text(h)
    assert "Альянц Арена" in edit_text(h)
    assert "Вместимость" not in edit_text(h)
    await h.click(ADMIN_ID, StadiumCB(action="new").pack(), message_id=10)
    assert "Новый стадион" in edit_text(h)
    assert "Вместимость" not in edit_text(h)
    await h.click(ADMIN_ID, StadiumCB(action="cancel").pack(), message_id=10)
    assert "🏟 <b>Стадионы</b>" in edit_text(h)
    assert await h.app.stadiums.count() == 26

    await h.click(ADMIN_ID, StadiumCB(action="new").pack(), message_id=10)
    for field, value in (("name", "LT Арена"), ("city", "Москва")):
        await h.click(ADMIN_ID, StadiumCB(action="field", value=field).pack(), message_id=10)
        await h.send_text(ADMIN_ID, value, message_id=20)
    assert "Вместимость" not in send_text(h)
    await h.click(ADMIN_ID, StadiumCB(action="confirm", value="create").pack(), message_id=10)
    assert "LT Арена" in edit_text(h)
    assert "Москва" in edit_text(h)
    assert "Вместимость" not in edit_text(h)
    arena = next(
        item for item in await h.app.stadiums.list_all() if item.name == "LT Арена"
    )
    assert arena.id == 27
    assert arena.capacity is None

    # Дубликат названия (регистр кириллицы не важен).
    await h.click(ADMIN_ID, StadiumCB(action="new").pack(), message_id=10)
    await h.click(ADMIN_ID, StadiumCB(action="field", value="name").pack(), message_id=10)
    await h.send_text(ADMIN_ID, "lt арена", message_id=20)
    await h.click(ADMIN_ID, StadiumCB(action="confirm", value="create").pack(), message_id=10)
    assert h.last_answer().show_alert is True
    assert "уже существует" in (h.last_answer().text or "")
    assert "⚠️" in edit_text(h)
    assert await h.app.stadiums.count() == 27
    await h.click(ADMIN_ID, StadiumCB(action="cancel").pack(), message_id=10)

    # Редактирование.
    await h.click(ADMIN_ID, StadiumCB(action="edit", stadium_id=arena.id).pack(), message_id=10)
    assert "Вместимость" not in edit_text(h)
    await h.click(ADMIN_ID, StadiumCB(action="field", value="city").pack(), message_id=10)
    await h.send_text(ADMIN_ID, "Санкт-Петербург", message_id=20)
    await h.click(ADMIN_ID, StadiumCB(action="confirm", value="edit").pack(), message_id=10)
    stadium = await h.app.stadiums.get(arena.id)
    assert stadium is not None and stadium.city == "Санкт-Петербург"
    assert stadium.capacity is None

    # Удаление стадиона, занятого клубом, запрещено.
    club = await h.app.clubs.create(
        full_name="Клуб стадиона", short_name="КС", stadium_id=arena.id, actor_id=ADMIN_ID
    )
    await h.click(ADMIN_ID, StadiumCB(action="delete", stadium_id=arena.id).pack(), message_id=10)
    assert "Удалить стадион?" in edit_text(h)
    await h.click(ADMIN_ID, StadiumCB(action="delete_confirm", stadium_id=arena.id).pack(), message_id=10)
    assert h.last_answer().show_alert is True
    assert "используют клубов: 1" in (h.last_answer().text or "")
    assert await h.app.stadiums.get(arena.id) is not None
    assert club.stadium_id == arena.id

    # Второй стадион без клубов удаляется; в списке он на 2-й странице.
    second = await h.app.stadiums.create(name="Запасной", actor_id=ADMIN_ID)
    await h.click(ADMIN_ID, StadiumCB(action="list").pack(), message_id=10)
    assert "Запасной" not in edit_text(h)
    await h.click(ADMIN_ID, StadiumCB(action="list", page=2).pack(), message_id=10)
    assert "Запасной" in edit_text(h)
    await h.click(ADMIN_ID, StadiumCB(action="delete", stadium_id=second.id).pack(), message_id=10)
    await h.click(
        ADMIN_ID, StadiumCB(action="delete_confirm", stadium_id=second.id).pack(), message_id=10
    )
    assert await h.app.stadiums.get(second.id) is None
    await h.click(ADMIN_ID, StadiumCB(action="list", page=2).pack(), message_id=10)
    assert "Запасной" not in edit_text(h)


# --- Библиотека Premium-эмодзи ---------------------------------------------


def custom_emoji_message(text: str, emoji_id: str) -> tuple[str, list[MessageEntity]]:
    text_part = text.replace("ЭМОДЗИ", "🏆")
    index = text_part.index("🏆")
    offset = len(text_part[:index].encode("utf-16-le")) // 2
    return text_part, [
        MessageEntity(type="custom_emoji", offset=offset, length=2, custom_emoji_id=emoji_id)
    ]


async def test_emoji_library_ui_add_edit_delete_and_keep_in_club(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await h.click(ADMIN_ID, MenuCB(action="emojis").pack(), message_id=10)
    assert "Библиотека пуста" in edit_text(h)
    await h.click(ADMIN_ID, EmojiCB(action="new").pack(), message_id=10)
    assert "Шаг 1" in edit_text(h)
    assert await h.fsm_state() == "EmojiFormStates:waiting_emoji"

    # Сообщение без Premium-эмодзи отклоняется, состояние ожидания сохраняется.
    await h.send_text(ADMIN_ID, "просто текст", message_id=20)
    assert "не найдено Premium-эмодзи" in send_text(h)
    assert await h.fsm_state() == "EmojiFormStates:waiting_emoji"

    text, entities = custom_emoji_message("Награда ЭМОДЗИ", BOLD_ID)
    await h.send_text(ADMIN_ID, text, entities=entities, message_id=21)
    assert f"<code>{BOLD_ID}</code>" in send_text(h)
    assert "Введите <b>название</b>" in send_text(h)
    assert await h.fsm_state() == "EmojiFormStates:entering"

    await h.send_text(ADMIN_ID, "Золотой мяч", message_id=22)
    assert "Введите <b>роль" in send_text(h)
    await h.send_text(ADMIN_ID, "награда", message_id=23)
    assert "Premium-эмодзи сохранён в библиотеке" in send_text(h)
    assert await h.fsm_state() is None
    emoji = await h.app.emojis.get(1)
    assert emoji is not None
    assert emoji.custom_emoji_id == BOLD_ID
    assert emoji.name == "Золотой мяч"
    assert emoji.role == "награда"
    assert emoji.fallback_char == "🏆"

    # Дубликат названия: сообщение об ошибке и повторный ввод названия.
    await h.click(ADMIN_ID, EmojiCB(action="new").pack(), message_id=10)
    text, entities = custom_emoji_message("ЭМОДЗИ", "1234567890123456789")
    await h.send_text(ADMIN_ID, text, entities=entities, message_id=24)
    await h.send_text(ADMIN_ID, "золотой мяч", message_id=25)
    await h.send_text(ADMIN_ID, "дубль", message_id=26)
    assert "уже существует" in send_text(h)
    assert await h.app.emojis.count() == 1
    assert await h.fsm_state() == "EmojiFormStates:entering"
    await h.send_text(ADMIN_ID, "Кубок лиги", message_id=27)
    await h.send_text(ADMIN_ID, "-", message_id=28)
    assert await h.app.emojis.count() == 2
    second = (await h.app.emojis.list_page(1, 10))[0]
    cup = next(item for item in second if item.name == "Кубок лиги")
    assert cup.role == ""
    assert cup.custom_emoji_id == "1234567890123456789"

    # Редактирование названия и роли.
    await h.click(ADMIN_ID, EmojiCB(action="edit", emoji_id=1).pack(), message_id=10)
    assert "Введите <b>название</b>" in edit_text(h)
    await h.send_text(ADMIN_ID, "Мяч лиги", message_id=29)
    assert "Введите <b>роль" in send_text(h)
    await h.send_text(ADMIN_ID, "эмблема", message_id=30)
    assert "Мяч лиги" in send_text(h)
    emoji = await h.app.emojis.get(1)
    assert emoji is not None and emoji.name == "Мяч лиги" and emoji.role == "эмблема"

    # Эмодзи используется клубом; удаление из библиотеки не стирает ID у клуба.
    club = await h.app.clubs.create(
        full_name="Клуб с эмблемой",
        short_name="КЭ",
        emoji_library_id=1,
        actor_id=ADMIN_ID,
    )
    assert club.premium_emoji_id == BOLD_ID
    await h.click(ADMIN_ID, EmojiCB(action="delete", emoji_id=1).pack(), message_id=10)
    delete_text = edit_text(h)
    assert "Удалить Premium-эмодзи из библиотеки?" in delete_text
    assert "Используется клубами: <b>1</b>" in delete_text
    await h.click(ADMIN_ID, EmojiCB(action="delete_confirm", emoji_id=1).pack(), message_id=10)
    assert "В клубах он ещё указан: 1" in (h.last_answer().text or "")
    assert await h.app.emojis.get(1) is None
    club_after = await h.app.clubs.get(club.id)
    assert club_after is not None
    assert club_after.premium_emoji_id == BOLD_ID
    assert club_after.emoji_library_id is None

    # Отмена добавления очищает состояние и ничего не сохраняет.
    await h.click(ADMIN_ID, EmojiCB(action="new").pack(), message_id=10)
    await h.click(ADMIN_ID, EmojiCB(action="list").pack(), message_id=10)
    assert await h.fsm_state() is None


async def test_club_form_uses_emoji_library_and_stadium_picker(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    emoji = await h.app.emojis.create(
        custom_emoji_id=BOLD_ID, name="Эмблема лиги", actor_id=ADMIN_ID
    )
    stadium = await h.app.stadiums.create(name="Главная арена", actor_id=ADMIN_ID)
    await h.click(ADMIN_ID, MenuCB(action="clubs").pack(), message_id=10)
    await h.click(ADMIN_ID, ClubCB(action="new").pack(), message_id=10)
    await _fill_club_field(h, "full_name", "ФК Тест")
    await _fill_club_field(h, "short_name", "ТЕСТ")
    await h.click(ADMIN_ID, ClubWizardCB(action="emoji_picker").pack(), message_id=10)
    assert "Выбор Premium-эмблемы" in edit_text(h)
    assert any("Эмблема лиги" in text for text in button_texts(edit_markup(h)))
    await h.click(
        ADMIN_ID, ClubWizardCB(action="emoji_pick", value=str(emoji.id)).pack(), message_id=10
    )
    assert f"<code>{BOLD_ID}</code>" in edit_text(h)
    await h.click(ADMIN_ID, ClubWizardCB(action="stadium_picker").pack(), message_id=10)
    assert any("Главная арена" in text for text in button_texts(edit_markup(h)))
    await h.click(
        ADMIN_ID,
        ClubWizardCB(action="stadium_pick", value=str(stadium.id)).pack(),
        message_id=10,
    )
    assert "Главная арена" in edit_text(h)
    # Возврат из пикера без выбора не ломает форму.
    await h.click(ADMIN_ID, ClubWizardCB(action="emoji_picker").pack(), message_id=10)
    await h.click(ADMIN_ID, ClubWizardCB(action="back_to_form").pack(), message_id=10)
    assert "Новый клуб" in edit_text(h)
    await h.click(ADMIN_ID, ClubWizardCB(action="confirm").pack(), message_id=10)
    created = await h.app.clubs.search_all(query="ФК Тест")
    assert len(created) == 1
    club = created[0]
    assert club.premium_emoji_id == BOLD_ID
    assert club.emoji_library_id == emoji.id
    assert club.emoji_name == "Эмблема лиги"
    assert club.stadium_id == stadium.id
    assert club.stadium_name == "Главная арена"
    assert f"Клуб #{club.id}" in edit_text(h)
    assert "Главная арена" in edit_text(h)
    assert f"<code>{BOLD_ID}</code>" in edit_text(h)
    reloaded_emoji = await h.app.emojis.get(emoji.id)
    assert reloaded_emoji is not None and reloaded_emoji.clubs_count == 1


async def test_seasons_and_emojis_pagination(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    repo = SeasonRepository(database)
    for number in range(1, 7):
        await h.app.seasons.create(
            name=f"Сезон {number}",
            number=number,
            start_date=date(2027, 1, 2),
            settings=default_season_settings(),
            created_by=ADMIN_ID,
        )
    assert (await repo.count()) == 6
    await h.click(ADMIN_ID, MenuCB(action="seasons").pack(), message_id=10)
    assert "Страница 1 из 2" in edit_text(h)
    assert sum(1 for text in button_texts(edit_markup(h)) if text.startswith("📝")) == 5
    await h.click(ADMIN_ID, SeasonCB(action="list", page=2).pack(), message_id=10)
    assert "Страница 2 из 2" in edit_text(h)
    assert sum(1 for text in button_texts(edit_markup(h)) if text.startswith("📝")) == 1

    for index in range(6):
        await h.app.emojis.create(
            custom_emoji_id=str(100000 + index), name=f"Эмодзи {index}", actor_id=ADMIN_ID
        )
    await h.click(ADMIN_ID, MenuCB(action="emojis").pack(), message_id=10)
    assert "Страница 1 из 2" in edit_text(h)
    assert sum(1 for text in button_texts(edit_markup(h)) if text.startswith("🎨 Эмодзи")) == 5
    await h.click(ADMIN_ID, EmojiCB(action="list", page=2).pack(), message_id=10)
    assert "Страница 2 из 2" in edit_text(h)
