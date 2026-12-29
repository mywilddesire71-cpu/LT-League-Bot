"""UI-тесты раздела «Расписание» Phase 03 через настоящий Dispatcher и SQLite."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

from bot.callbacks import (
    CalendarCB,
    ClubCB,
    MatchCB,
    MenuCB,
    MoveCB,
    PlayoffCB,
    ScheduleCB,
    SchedulePublishCB,
    SeasonCB,
)
from bot.handlers.schedule_ui import ScheduleStates
from bot.schedule_texts import esc
from database.league_repositories import SeasonRepository
from services.league_models import default_season_settings
from services.schedule_models import (
    MATCH_STATUS_CANCELLED,
    MATCH_STATUS_POSTPONED,
    MATCH_STATUS_SCHEDULED,
)
from tests.fakes import ADMIN_ID, BOLD_ID, STRANGER_ID, TEST_CHANNEL_ID
from tests.test_handlers import Harness, build_harness, button_callbacks, button_texts
from tests.test_schedule_repositories import make_standard_season, set_match_status

START = date(2027, 1, 2)


def edit_text(h: Harness) -> str:
    return h.last_edit().text or ""


def edit_markup(h: Harness):
    return h.last_edit().reply_markup


def send_text(h: Harness, chat_id: int = ADMIN_ID) -> str:
    return h.last_text(chat_id)


async def make_ui_season(
    h: Harness,
    *,
    settings=None,
    clubs: int = 10,
    generate: bool = True,
    premium_clubs: int = 0,
):
    base_settings = settings or default_season_settings()
    if base_settings.clubs_count != clubs:
        base_settings = replace(base_settings, clubs_count=clubs)
    season, participants, clubs_records, schedule, _version = await make_standard_season(
        h.db,
        settings=base_settings,
        clubs=clubs,
        activate=True,
        generate=generate,
    )
    # make_standard_season создаёт клубы без Premium-эмодзи; при необходимости
    # обновляем первые клубы и заставляем расписание перечитаться.
    if premium_clubs and generate:
        from database.league_repositories import ClubRepository

        repo = ClubRepository(h.db)
        for club in clubs_records[:premium_clubs]:
            await repo.update(
                club.id,
                full_name=club.full_name,
                short_name=club.short_name,
                premium_emoji_id=BOLD_ID,
                actor_id=ADMIN_ID,
            )
    return season, participants, clubs_records, h.app.schedule


async def get_match(h: Harness, match_id: int):
    ctx = await h.app.schedule.get_match_context(match_id)
    assert ctx is not None
    return ctx[0]


# --- Меню, генерация, предпросмотр -------------------------------------------


async def test_schedule_menu_generation_preview_confirm_and_access(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    season, participants, clubs, schedule = await make_ui_season(h, generate=False)

    await h.click(ADMIN_ID, MenuCB(action="schedule").pack(), message_id=10)
    text = edit_text(h)
    text = edit_text(h)
    assert "📅 <b>Расписание</b>" in text
    assert "Расписание ещё не сгенерировано" in text
    assert "▶️ Сгенерировать расписание" in button_texts(edit_markup(h))
    assert await schedule.get_current_version(season.id) is None

    await h.click(
        ADMIN_ID, ScheduleCB(action="gen_preview", season_id=season.id).pack(), message_id=10
    )
    text = edit_text(h)
    assert "👁 <b>Предпросмотр расписания регулярного этапа</b>" in text
    assert "Туров: <b>18</b> · матчей: <b>90</b>" in text
    assert "✅ Сгенерировать" in button_texts(edit_markup(h))
    # До подтверждения в БД ничего не записано.
    assert await schedule.get_current_version(season.id) is None
    assert await schedule.overview(season.id)  # читается без версии
    assert (await schedule.overview(season.id)).version is None

    await h.click(
        ADMIN_ID, ScheduleCB(action="gen_confirm", season_id=season.id).pack(), message_id=10
    )
    text = edit_text(h)
    assert "Версия расписания: <b>v1</b>" in text
    assert "Матчей: <b>90</b> (регулярка: 90, плей-офф: 0)" in text
    assert "Туров: <b>18</b> (регулярный: 18, плей-офф: 0)" in text
    assert h.last_answer().text == "Расписание сгенерировано: v1"
    version = await schedule.get_current_version(season.id)
    assert version is not None and version.version == 1
    assert "🔄 Перегенерировать" in button_texts(edit_markup(h))

    # Повторный предпросмотр предупреждает о замене текущей версии.
    await h.click(
        ADMIN_ID, ScheduleCB(action="gen_preview", season_id=season.id).pack(), message_id=10
    )
    assert "будет заменена новой" in edit_text(h)
    assert await schedule.get_current_version(season.id) is not None
    assert (await schedule.overview(season.id)).version.version == 1

    # Посторонний пользователь не может открыть или изменить расписание.
    edits_before = len(h.edits())
    sends_before = len(h.sends())
    payloads = [
        ScheduleCB(action="open", season_id=season.id).pack(),
        ScheduleCB(action="gen_confirm", season_id=season.id).pack(),
        ScheduleCB(action="ops", season_id=season.id).pack(),
        MatchCB(action="view", match_id=(await schedule.list_matches(season.id))[0].id).pack(),
        SchedulePublishCB(
            action="confirm", season_id=season.id, round_number=1, method="bot_api"
        ).pack(),
        PlayoffCB(action="confirm", season_id=season.id).pack(),
    ]
    for index, payload in enumerate(payloads):
        await h.click(STRANGER_ID, payload, message_id=200 + index)
    assert h.last_answer().show_alert is True
    assert h.last_answer().text == "⛔ Доступ запрещён."
    assert len(h.edits()) == edits_before
    assert len(h.sends()) == sends_before
    assert (await schedule.overview(season.id)).version.version == 1


# --- Просмотр расписания ------------------------------------------------------


async def test_schedule_views_rounds_calendar_clubs_and_match_card(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    season, participants, clubs, schedule = await make_ui_season(h)

    await h.click(ADMIN_ID, ScheduleCB(action="open", season_id=season.id).pack(), message_id=10)
    text = edit_text(h)
    assert "Версия расписания: <b>v1</b>" in text
    assert "Статусы матчей:" in text
    assert "Запланирован" in text and "90" in text
    overview_buttons = button_texts(edit_markup(h))
    for label in (
        "📆 Календарь",
        "📋 Туры",
        "🗓 По датам",
        "📜 Весь сезон",
        "🛡 Матчи клуба",
        "⏭ Ближайшие",
        "🏆 Плей-офф",
        "🛠 Операции",
        "📤 Опубликовать тур",
        "🕘 История",
    ):
        assert label in overview_buttons

    await h.click(
        ADMIN_ID, ScheduleCB(action="rounds", season_id=season.id, page=1).pack(), message_id=10
    )
    text = edit_text(h)
    assert "📋 <b>Туры сезона</b>" in text
    assert "Страница 1 из 3" in text
    assert "📅 <b>Тур 1</b>" in text
    await h.click(
        ADMIN_ID, ScheduleCB(action="rounds", season_id=season.id, page=2).pack(), message_id=10
    )
    assert "Страница 2 из 3" in edit_text(h)

    await h.click(
        ADMIN_ID,
        ScheduleCB(action="round", season_id=season.id, value="1").pack(),
        message_id=10,
    )
    text = edit_text(h)
    assert "<b>Тур 1</b>" in text
    assert "02.01.2027" in text
    assert "Дополнительно" in button_texts(edit_markup(h))
    first = (await schedule.matches_for_round(season.id, 1))[0]

    # Карточка матча и меню редактирования.
    await h.click(ADMIN_ID, MatchCB(action="view", match_id=first.id).pack(), message_id=10)
    card = edit_text(h)
    assert first.home_label in card and first.away_label in card
    assert "02.01.2027" in card
    assert "Дополнительно" in button_texts(edit_markup(h))
    await h.click(ADMIN_ID, MatchCB(action="edit", match_id=first.id).pack(), message_id=10)
    edit_buttons = button_texts(edit_markup(h))
    assert "📅 Изменить дату" in edit_buttons
    assert "🕖 Изменить время" in edit_buttons
    assert "🏟 Изменить стадион" in edit_buttons

    # Весь сезон с пагинацией.
    await h.click(
        ADMIN_ID, ScheduleCB(action="all", season_id=season.id, page=1).pack(), message_id=10
    )
    text = edit_text(h)
    assert "📜 <b>Весь сезон</b>" in text
    assert "всего матчей: <b>90</b>" in text
    assert "Страница 1 из 12" in text
    await h.click(
        ADMIN_ID, ScheduleCB(action="all", season_id=season.id, page=2).pack(), message_id=10
    )
    assert "Страница 2 из 12" in edit_text(h)
    assert len(button_texts(edit_markup(h))) <= 11

    # По датам и матчи конкретного дня.
    await h.click(
        ADMIN_ID, ScheduleCB(action="dates", season_id=season.id, page=1).pack(), message_id=10
    )
    assert "🗓 <b>Матчи по датам</b>" in edit_text(h)
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="day", season_id=season.id, value="2027-01-02").pack(),
        message_id=10,
    )
    text = edit_text(h)
    assert "🗓 <b>Матчи на 02.01.2027</b>" in text
    assert esc(first.home_label) in text
    assert "📆 К календарю" in button_texts(edit_markup(h))

    # Календарь: переключение месяцев и выбор дня.
    await h.click(
        ADMIN_ID, ScheduleCB(action="calendar", season_id=season.id).pack(), message_id=10
    )
    cal_text = edit_text(h)
    assert "📆 <b>Календарь матчей</b>" in cal_text
    assert "01.2027" in button_texts(edit_markup(h))
    assert "02.01.2027" not in cal_text
    target = f"v{season.id}"
    await h.click(
        ADMIN_ID,
        CalendarCB(target=target, action="month_next", year=2027, month=1).pack(),
        message_id=10,
    )
    assert "02.2027" in edit_text(h)
    assert "02.2027" in button_texts(edit_markup(h))
    await h.click(
        ADMIN_ID,
        CalendarCB(target=target, action="day", year=2027, month=2, day=2).pack(),
        message_id=10,
    )
    assert "🗓 <b>Матчи на 02.02.2027</b>" in edit_text(h)
    # Возврат из календаря выбора даты обратно к обзору.
    await h.click(
        ADMIN_ID, ScheduleCB(action="calendar", season_id=season.id).pack(), message_id=10
    )
    await h.click(
        ADMIN_ID,
        CalendarCB(target=target, action="back", year=2027, month=2).pack(),
        message_id=10,
    )
    assert "📅 <b>Расписание</b>" in edit_text(h)

    # Матчи клуба.
    await h.click(
        ADMIN_ID, ScheduleCB(action="clubs", season_id=season.id).pack(), message_id=10
    )
    assert "🛡 <b>Матчи клуба</b>" in edit_text(h)
    await h.click(
        ADMIN_ID,
        ScheduleCB(
            action="club_matches",
            season_id=season.id,
            page=1,
            value=str(participants[0].id),
        ).pack(),
        message_id=10,
    )
    text = edit_text(h)
    assert "матчи в сезоне №1" in text
    assert "всего матчей: 18" in text
    assert "Страница 1 из 3" in text

    # Ближайшие матчи.
    await h.click(
        ADMIN_ID, ScheduleCB(action="upcoming", season_id=season.id).pack(), message_id=10
    )
    assert "⏭ <b>Ближайшие матчи</b>" in edit_text(h)
    assert "02.01.2027" in edit_text(h)


# --- Ручное изменение матча ---------------------------------------------------


async def test_match_edit_date_time_stadium_via_ui(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    season, participants, clubs, schedule = await make_ui_season(h, clubs=6)
    first = (await schedule.matches_for_round(season.id, 1))[0]

    # Изменение даты через календарь.
    await h.click(ADMIN_ID, MatchCB(action="edit_date", match_id=first.id).pack(), message_id=10)
    pick = edit_text(h)
    assert "Ручное изменение: новая дата матча" in pick
    assert "Сейчас выбрано: <b>02.01.2027</b>" in pick
    target = f"e{first.id}"
    await h.click(
        ADMIN_ID,
        CalendarCB(target=target, action="month_next", year=2027, month=1).pack(),
        message_id=10,
    )
    assert "Месяц: <b>02.2027</b>" in edit_text(h)
    new_date = date(2027, 6, 5)
    await h.click(
        ADMIN_ID,
        CalendarCB(
            target=target, action="day", year=2027, month=6, day=5
        ).pack(),
        message_id=10,
    )
    preview = edit_text(h)
    assert "👁 <b>Ручное изменение матча</b>" in preview
    assert "Затронуто матчей: <b>1</b>" in preview
    assert "05.06.2027" in preview
    assert "✅ Применить" in button_texts(edit_markup(h))
    assert await h.fsm_state() == ScheduleStates.confirm.state
    assert (await get_match(h, first.id)).match_date == START

    await h.click(
        ADMIN_ID,
        ScheduleCB(action="confirm_op", season_id=season.id).pack(),
        message_id=10,
    )
    result = edit_text(h)
    assert "✅ <b>Изменение применено</b>" in result
    assert "Изменено матчей: <b>1</b>" in result
    updated = await get_match(h, first.id)
    assert updated.match_date == new_date
    assert updated.status == MATCH_STATUS_POSTPONED
    assert updated.original_date == START
    assert await h.fsm_state() is None

    # Время через текстовый ввод: валидация и подтверждение.
    await h.click(ADMIN_ID, MatchCB(action="edit", match_id=first.id).pack(), message_id=10)
    await h.click(ADMIN_ID, MatchCB(action="edit_time", match_id=first.id).pack(), message_id=10)
    assert "Новое время матча" in edit_text(h)
    assert await h.fsm_state() == ScheduleStates.entering.state
    sends_before = len(h.sends(ADMIN_ID))
    await h.send_text(ADMIN_ID, "99:99", message_id=20)
    assert "Некорректное время" in send_text(h)
    assert len(h.sends(ADMIN_ID)) == sends_before + 1
    assert await h.fsm_state() == ScheduleStates.entering.state

    await h.send_text(ADMIN_ID, "20:15", message_id=21)
    preview = send_text(h)
    assert "👁 <b>Ручное изменение матча</b>" in preview
    assert "20:15" in preview
    assert "✅ Применить" in button_texts(h.last_send(ADMIN_ID).reply_markup)
    assert await h.fsm_state() == ScheduleStates.confirm.state
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="confirm_op", season_id=season.id).pack(),
        message_id=10,
    )
    assert "✅ <b>Изменение применено</b>" in edit_text(h)
    assert (await get_match(h, first.id)).start_time.strftime("%H:%M") == "20:15"

    # Стадион через выбор из списка (каталог занимает несколько страниц).
    stadium = await h.app.stadiums.create(
        name="Тест-Арена", city="Москва", actor_id=ADMIN_ID
    )
    page = 1
    while True:
        await h.click(
            ADMIN_ID,
            MatchCB(action="edit_stadium", match_id=first.id, page=page).pack(),
            message_id=10,
        )
        stadium_screen = edit_text(h)
        assert "Выберите новый стадион" in stadium_screen
        stadium_buttons = button_texts(edit_markup(h))
        if any("Тест-Арена" in label for label in stadium_buttons):
            break
        page += 1
        assert page <= 10
    await h.click(
        ADMIN_ID,
        MatchCB(
            action="edit_stadium_pick",
            match_id=first.id,
            value=str(stadium.id),
        ).pack(),
        message_id=10,
    )
    preview = edit_text(h)
    assert "Тест-Арена" in preview
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="confirm_op", season_id=season.id).pack(),
        message_id=10,
    )
    updated = await get_match(h, first.id)
    assert updated.stadium_id == stadium.id
    assert updated.stadium_name == "Тест-Арена"
    assert updated.match_date == new_date
    assert updated.start_time.strftime("%H:%M") == "20:15"


async def test_protected_match_cannot_be_edited_via_ui(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    season, participants, clubs, schedule = await make_ui_season(h, clubs=6)
    first = (await schedule.matches_for_round(season.id, 1))[0]
    await set_match_status(h.db, first.id, "finished")

    await h.click(ADMIN_ID, MatchCB(action="view", match_id=first.id).pack(), message_id=10)
    card = edit_text(h)
    assert "Завершён" in card
    assert "✏️ Изменить матч" not in button_texts(edit_markup(h))
    assert "📅 Перенести" not in button_texts(edit_markup(h))

    await h.click(ADMIN_ID, MatchCB(action="edit", match_id=first.id).pack(), message_id=10)
    assert h.last_answer().show_alert is True
    assert "защищён" in (h.last_answer().text or "")

    await h.click(ADMIN_ID, MatchCB(action="postpone", match_id=first.id).pack(), message_id=10)
    assert h.last_answer().show_alert is True
    assert "защищён" in (h.last_answer().text or "")

    await h.click(ADMIN_ID, MatchCB(action="edit_time", match_id=first.id).pack(), message_id=10)
    assert h.last_answer().show_alert is True
    assert "защищён" in (h.last_answer().text or "")
    assert await h.fsm_state() is None


# --- Переносы матча/тура/сезона и резерв --------------------------------------


async def test_postpone_match_round_and_reserve_via_ui(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    reserve_match = date(2027, 6, 6)
    reserve_round = date(2027, 6, 13)
    settings = replace(
        default_season_settings(),
        reserve_dates=(reserve_match, reserve_round),
    )
    season, participants, clubs, schedule = await make_ui_season(h, settings=settings, clubs=6)
    matches = await schedule.matches_for_round(season.id, 1)
    first, second = matches[0], matches[1]

    # Конфликт: перенос на день, когда участник уже играет.
    await h.click(ADMIN_ID, MatchCB(action="postpone", match_id=first.id).pack(), message_id=10)
    assert "Перенос матча: новая дата" in edit_text(h)
    await h.click(
        ADMIN_ID,
        CalendarCB(
            target=f"m{first.id}", action="day", year=2027, month=1, day=3
        ).pack(),
        message_id=10,
    )
    conflict_preview = edit_text(h)
    assert "⚠️ <b>Обнаружены конфликты</b>" in conflict_preview
    assert "✅ Применить" not in button_texts(edit_markup(h))
    assert (await get_match(h, first.id)).match_date == START

    # Успешный перенос матча через календарь.
    await h.click(ADMIN_ID, MatchCB(action="postpone", match_id=first.id).pack(), message_id=10)
    target_date = date(2027, 6, 5)
    await h.click(
        ADMIN_ID,
        CalendarCB(
            target=f"m{first.id}", action="day", year=2027, month=6, day=5
        ).pack(),
        message_id=10,
    )
    preview = edit_text(h)
    assert "👁 <b>Перенос матча</b>" in preview
    assert "✅ Применить" in button_texts(edit_markup(h))
    await h.click(
        ADMIN_ID, ScheduleCB(action="confirm_op", season_id=season.id).pack(), message_id=10
    )
    assert "✅ <b>Изменение применено</b>" in edit_text(h)
    moved = await get_match(h, first.id)
    assert moved.match_date == target_date
    assert moved.status == MATCH_STATUS_POSTPONED
    assert moved.original_date == START

    # Перенос матча на резервный день.
    await h.click(ADMIN_ID, MatchCB(action="reserve", match_id=second.id).pack(), message_id=10)
    picker = edit_text(h)
    assert "📌 <b>Перенос на резервный день</b>" in picker
    assert f"📌 {reserve_match.strftime('%d.%m.%Y')}" in button_texts(edit_markup(h))
    await h.click(
        ADMIN_ID,
        MoveCB(
            action="reserve_preview",
            season_id=season.id,
            target_id=second.id,
            value=reserve_match.isoformat(),
        ).pack(),
        message_id=10,
    )
    preview = edit_text(h)
    assert "👁 <b>Перенос на резервный день</b>" in preview
    assert "✅ Применить" in button_texts(edit_markup(h))
    await h.click(
        ADMIN_ID, ScheduleCB(action="confirm_op", season_id=season.id).pack(), message_id=10
    )
    assert (await get_match(h, second.id)).match_date == reserve_match
    assert (await get_match(h, second.id)).status == MATCH_STATUS_POSTPONED

    # Перенос целого тура через календарь из карточки тура.
    round2 = await schedule.matches_for_round(season.id, 2)
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="round", season_id=season.id, value="2").pack(),
        message_id=10,
    )
    await h.click(ADMIN_ID, button_callbacks(edit_markup(h))["Дополнительно"], message_id=10)
    round_buttons = button_texts(edit_markup(h))
    assert "Перенести тур" in round_buttons
    assert "На резервный день" in round_buttons
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="round_move", season_id=season.id, value="2").pack(),
        message_id=10,
    )
    pick = edit_text(h)
    assert "Перенос тура «Тур 2»: дата старта" in pick
    new_round_date = date(2027, 6, 12)
    await h.click(
        ADMIN_ID,
        CalendarCB(
            target=f"r{season.id}x2", action="day", year=2027, month=6, day=12
        ).pack(),
        message_id=10,
    )
    preview = edit_text(h)
    assert "👁 <b>Перенос тура</b>" in preview
    assert "Затронуто матчей: <b>3</b>" in preview
    await h.click(
        ADMIN_ID, ScheduleCB(action="confirm_op", season_id=season.id).pack(), message_id=10
    )
    assert "Изменено матчей: <b>3</b>" in edit_text(h)
    for item in round2:
        updated = await get_match(h, item.id)
        assert updated.match_date == new_round_date
        assert updated.status == MATCH_STATUS_POSTPONED
        assert updated.original_date == item.match_date

    # Перенос целого тура на резервный день.
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="round", season_id=season.id, value="3").pack(),
        message_id=10,
    )
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="round_reserve", season_id=season.id, value="3").pack(),
        message_id=10,
    )
    picker = edit_text(h)
    assert "тур #3" in picker
    await h.click(
        ADMIN_ID,
        MoveCB(
            action="reserve_preview",
            season_id=season.id,
            target_id=-3,
            value=reserve_round.isoformat(),
        ).pack(),
        message_id=10,
    )
    preview = edit_text(h)
    assert "👁 <b>Перенос на резервный день</b>" in preview
    await h.click(
        ADMIN_ID, ScheduleCB(action="confirm_op", season_id=season.id).pack(), message_id=10
    )
    for item in await schedule.matches_for_round(season.id, 3):
        assert (await get_match(h, item.id)).match_date == reserve_round
        assert (await get_match(h, item.id)).status == MATCH_STATUS_POSTPONED


async def test_shift_interval_start_time_history_and_undo_via_ui(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    season, participants, clubs, schedule = await make_ui_season(h, clubs=6)
    before = await schedule.matches_for_round(season.id, 1)
    first_id = before[0].id

    await h.click(ADMIN_ID, ScheduleCB(action="ops", season_id=season.id).pack(), message_id=10)
    assert "🛠 <b>Операции с расписанием</b>" in edit_text(h)

    # Сдвиг через своё значение.
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="shift", season_id=season.id, value="7,").pack(),
        message_id=10,
    )
    assert "⏩ <b>Сдвиг оставшейся части сезона</b>" in edit_text(h)
    assert "Сдвиг: <b>+7</b> игровых дн." in edit_text(h)
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="shift_input", season_id=season.id, value="").pack(),
        message_id=10,
    )
    assert "Сдвиг сезона: введите число игровых дней" in edit_text(h)
    assert await h.fsm_state() == ScheduleStates.entering.state
    await h.send_text(ADMIN_ID, "abc", message_id=20)
    assert "целое число" in send_text(h)
    assert await h.fsm_state() == ScheduleStates.entering.state
    await h.send_text(ADMIN_ID, "3", message_id=21)
    assert "Сдвиг: <b>+3</b> игровых дн." in send_text(h)
    assert await h.fsm_state() is None
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="shift_preview", season_id=season.id, value="3,").pack(),
        message_id=10,
    )
    preview = edit_text(h)
    assert "👁 <b>Сдвиг оставшейся части сезона</b>" in preview
    affected = (await schedule.overview(season.id)).matches_count
    assert f"Затронуто матчей: <b>{affected}</b>" in preview
    await h.click(
        ADMIN_ID, ScheduleCB(action="confirm_op", season_id=season.id).pack(), message_id=10
    )
    assert "✅ <b>Изменение применено</b>" in edit_text(h)
    shifted_first = await get_match(h, first_id)
    assert shifted_first.match_date > START
    assert shifted_first.status == MATCH_STATUS_POSTPONED

    # Отмена последнего изменения через экран предпросмотра.
    await h.click(
        ADMIN_ID, ScheduleCB(action="undo_preview", season_id=season.id).pack(), message_id=10
    )
    undo_screen = edit_text(h)
    assert "↩️ <b>Отмена последнего изменения расписания</b>" in undo_screen
    assert "Сдвиг оставшейся части сезона" in undo_screen
    undo_buttons = button_callbacks(edit_markup(h))
    assert "✅ Отменить изменение" in undo_buttons
    await h.click(ADMIN_ID, undo_buttons["✅ Отменить изменение"], message_id=10)
    result = edit_text(h)
    assert "✅ <b>Изменение расписания отменено</b>" in result
    restored = await get_match(h, first_id)
    assert restored.match_date == START
    assert restored.status == MATCH_STATUS_SCHEDULED

    # Интервал: предпросмотр и применение.
    await h.click(
        ADMIN_ID, ScheduleCB(action="interval", season_id=season.id).pack(), message_id=10
    )
    assert "⏱ <b>Изменение интервала между будущими матчами</b>" in edit_text(h)
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="interval_preview", season_id=season.id, value="45").pack(),
        message_id=10,
    )
    preview = edit_text(h)
    assert "👁 <b>Изменение интервала между будущими матчами</b>" in preview
    assert "✅ Применить" in button_texts(edit_markup(h))
    await h.click(
        ADMIN_ID, ScheduleCB(action="confirm_op", season_id=season.id).pack(), message_id=10
    )
    assert "✅ <b>Изменение применено</b>" in edit_text(h)
    after_interval = await schedule.matches_for_round(season.id, 1)
    assert [item.start_time.strftime("%H:%M") for item in after_interval] == [
        "19:00",
        "19:45",
        "20:30",
    ]

    # Время начала дня: предпросмотр и применение.
    await h.click(
        ADMIN_ID, ScheduleCB(action="start_time", season_id=season.id).pack(), message_id=10
    )
    assert "🕖 <b>Изменение времени начала игрового дня</b>" in edit_text(h)
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="start_time_preview", season_id=season.id, value="1200").pack(),
        message_id=10,
    )
    preview = edit_text(h)
    assert "👁 <b>Изменение времени начала игрового дня</b>" in preview
    await h.click(
        ADMIN_ID, ScheduleCB(action="confirm_op", season_id=season.id).pack(), message_id=10
    )
    after_start = await schedule.matches_for_round(season.id, 1)
    assert [item.start_time.strftime("%H:%M") for item in after_start] == [
        "12:00",
        "12:45",
        "13:30",
    ]

    # История изменений и пагинация.
    await h.click(
        ADMIN_ID,
        ScheduleCB(action="history", season_id=season.id, page=1).pack(),
        message_id=10,
    )
    history_text = edit_text(h)
    assert "🕘 <b>История изменений расписания</b>" in history_text
    assert "Изменение времени начала игрового дня" in history_text
    assert "Изменение интервала между будущими матчами" in history_text
    assert "Сдвиг оставшейся части сезона" in history_text
    assert "↩️ отменено" in history_text
    assert "Страница 1 из" in history_text


# --- Плей-офф -----------------------------------------------------------------


async def test_playoff_custom_dates_and_generation_via_ui(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    season, participants, clubs, schedule = await make_ui_season(h)

    await h.click(
        ADMIN_ID, ScheduleCB(action="playoff", season_id=season.id).pack(), message_id=10
    )
    text = edit_text(h)
    assert "🏆 <b>Сетка плей-офф — предварительное расписание</b>" in text
    assert "матчей всего: <b>9</b>" in text
    assert "3-е место — 6-е место" in text
    assert "4-е место — 5-е место" in text
    assert "Победитель четвертьфинала (пара 2)" in text
    buttons = button_texts(edit_markup(h))
    assert any(label.startswith("📅 Четвертьфинал:") for label in buttons)
    assert any("Сгенерировать плей-офф" in label for label in buttons)
    assert len(await schedule.list_matches(season.id, stage="playoff")) == 0

    await h.click(
        ADMIN_ID,
        PlayoffCB(action="pick_date", season_id=season.id, value="0").pack(),
        message_id=10,
    )
    picker = edit_text(h)
    assert "Дата старта стадии «Четвертьфинал»" in picker
    assert "Сейчас выбрано: <b>06.03.2027</b>" in picker

    # Неигровой день (среда) не принимается.
    await h.click(
        ADMIN_ID,
        CalendarCB(
            target=f"p{season.id}x0", action="day", year=2027, month=3, day=10
        ).pack(),
        message_id=10,
    )
    assert h.last_answer().show_alert is True
    assert "не подходит" in (h.last_answer().text or "")
    assert "Дата старта стадии «Четвертьфинал»" in edit_text(h)

    # Игровой день (суббота после полуфиналов) для финала сохраняется как
    # выбранная дата стадии.
    await h.click(
        ADMIN_ID,
        PlayoffCB(action="pick_date", season_id=season.id, value="2").pack(),
        message_id=10,
    )
    assert "Дата старта стадии «Финал»" in edit_text(h)
    await h.click(
        ADMIN_ID,
        CalendarCB(
            target=f"p{season.id}x2", action="day", year=2027, month=3, day=27
        ).pack(),
        message_id=10,
    )
    updated_preview = edit_text(h)
    assert "дата старта: <b>27.03.2027</b>" in updated_preview
    await h.click(
        ADMIN_ID,
        PlayoffCB(action="confirm", season_id=season.id).pack(),
        message_id=10,
    )
    done = edit_text(h)
    assert "✅ <b>Плей-офф сгенерирован</b>" in done
    assert "Матчей плей-офф: <b>9</b>" in done
    overview = await schedule.overview(season.id)
    assert overview.matches_count == 99
    assert overview.playoff_matches == 9
    playoff_matches = await schedule.list_matches(season.id, stage="playoff")
    qf_dates = {
        item.match_date for item in playoff_matches if item.stage_code == "quarterfinal"
    }
    assert qf_dates == {date(2027, 3, 6), date(2027, 3, 7)}
    final_dates = {
        item.match_date for item in playoff_matches if item.stage_code == "final"
    }
    assert final_dates == {date(2027, 3, 27)}
    assert all(
        item.home_participant_id is None and item.away_participant_id is None
        for item in playoff_matches
    )


# --- Публикация расписания тура ----------------------------------------------


async def test_publish_round_preview_confirm_to_test_channel(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    season, participants, clubs, schedule = await make_ui_season(
        h, clubs=6, premium_clubs=2
    )

    await h.click(
        ADMIN_ID,
        ScheduleCB(action="publish_rounds", season_id=season.id, page=1).pack(),
        message_id=10,
    )
    text = edit_text(h)
    assert "📤 <b>Публикация расписания тура</b>" in text
    assert "Выберите тур для предпросмотра" in text
    round_buttons = button_texts(edit_markup(h))
    assert any("📤 Тур 1" in label for label in round_buttons)

    # Предпросмотр: нативное сообщение с Premium-эмблемами + панель администратора.
    await h.click(
        ADMIN_ID,
        SchedulePublishCB(action="preview", season_id=season.id, round_number=1).pack(),
        message_id=10,
    )
    native = h.last_send(ADMIN_ID)
    assert "🌟 ТУР 1" in (native.text or "")
    assert "19:00" in (native.text or "")
    assert any(
        entity.type == "custom_emoji" and entity.custom_emoji_id == BOLD_ID
        for entity in (native.entities or [])
    )
    panel = edit_text(h)
    assert "👁 <b>Предпросмотр публикации тура</b>" in panel
    assert "Premium-эмодзи: <b>" in panel
    assert "Автоматическая публикация и отписи не запускаются." in panel
    assert h.sends(TEST_CHANNEL_ID) == []
    assert await h.publication_rows() == []
    method_buttons = button_texts(edit_markup(h))
    assert "🤖 Опубликовать через Bot API" in method_buttons

    # Экран подтверждения способа публикации — сообщение ещё не отправлено.
    await h.click(
        ADMIN_ID,
        SchedulePublishCB(
            action="method", season_id=season.id, round_number=1, method="bot_api"
        ).pack(),
        message_id=10,
    )
    confirm_text = edit_text(h)
    assert "⚠️ <b>Подтверждение публикации расписания тура</b>" in confirm_text
    assert f"<code>{TEST_CHANNEL_ID}</code>" in confirm_text
    assert "Способ: <b>Telegram Bot API</b>" in confirm_text
    assert h.sends(TEST_CHANNEL_ID) == []
    assert await h.publication_rows() == []
    confirm_buttons = button_callbacks(edit_markup(h))
    assert "✅ Опубликовать" in confirm_buttons

    # Подтверждение: отправка только в выбранный канал и запись попытки.
    await h.click(ADMIN_ID, confirm_buttons["✅ Опубликовать"], message_id=10)
    result = edit_text(h)
    assert "📤 <b>Результат публикации расписания</b>" in result
    assert "✅ Сообщение отправлено в выбранный канал." in result
    assert "Проверка пройдена" in result
    channel_calls = h.sends(TEST_CHANNEL_ID)
    assert len(channel_calls) == 1
    assert "🌟 ТУР 1" in (channel_calls[0].text or "")
    rows = await h.publication_rows()
    assert len(rows) == 1
    assert rows[0]["template_id"] is None
    assert rows[0]["method"] == "bot_api"
    assert rows[0]["channel_id"] == str(TEST_CHANNEL_ID)
    assert rows[0]["sent"] == 1
    assert rows[0]["verified"] == 1
    assert int(rows[0]["expected_formatting_count"]) > 0
    assert str(BOLD_ID) in str(rows[0]["expected_custom_emoji_ids"])


# --- Снятие клуба с учётом будущих матчей -------------------------------------


async def test_withdraw_club_via_ui_with_match_cancellation(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    season, participants, clubs, schedule = await make_ui_season(h, clubs=6)
    participant = participants[0]
    club = clubs[0]
    matches = await schedule.matches_for_participant(season.id, participant.id)
    assert len(matches) == 10  # 6 клубов, 2 круга → 10 матчей

    await h.click(
        ADMIN_ID, ClubCB(action="withdraw", club_id=club.id).pack(), message_id=10
    )
    confirm = edit_text(h)
    assert "⚠️ <b>Снять клуб с турнира?</b>" in confirm
    assert f"Слот #{participant.id}" in confirm
    assert (
        f"найдено будущих матчей клуба: <b>{len(matches)}</b>" in confirm
    )
    buttons = button_callbacks(edit_markup(h))
    assert "🚫 Снять и отменить матчи" in buttons
    assert "🚫 Снять без отмены матчей" in buttons
    assert "❌ Отмена" in buttons
    # До подтверждения ничего не меняется.
    assert (await h.app.seasons.get_participant(participant.id)).status == "active"
    assert all(
        [
            (await get_match(h, item.id)).status == MATCH_STATUS_SCHEDULED
            for item in matches
        ]
    )

    await h.click(ADMIN_ID, buttons["🚫 Снять и отменить матчи"], message_id=10)
    done = edit_text(h)
    assert "✅ <b>Клуб снят с турнира</b>" in done
    assert f"Отменено будущих матчей: <b>{len(matches)}</b>" in done
    withdrawn = await h.app.seasons.get_participant(participant.id)
    assert withdrawn is not None and withdrawn.status == "withdrawn"
    assert withdrawn.id == participant.id
    for item in matches:
        actual = await get_match(h, item.id)
        assert actual.status == MATCH_STATUS_CANCELLED
        assert actual.match_date == item.match_date
    # Матчи остальных клубов между собой не отменены.
    others = [
        item
        for item in await schedule.list_matches(season.id)
        if participant.id not in (item.home_participant_id, item.away_participant_id)
    ]
    assert len(others) > 0
    assert all(
        [
            (await get_match(h, item.id)).status == MATCH_STATUS_SCHEDULED
            for item in others
        ]
    )
    history, total = await schedule.history(season.id, page=1, per_page=20)
    assert total >= 1
    withdrawn_entry = next(
        entry for entry in history if entry.action == "participant_withdrawn"
    )
    assert withdrawn_entry.matches_count == len(matches)
    assert withdrawn_entry.undoable is False


async def test_withdraw_participant_via_season_ui_without_cancelling_matches(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    season, participants, clubs, schedule = await make_ui_season(h, clubs=6)
    participant = participants[1]
    matches = await schedule.matches_for_participant(season.id, participant.id)
    assert len(matches) == 10

    await h.click(
        ADMIN_ID,
        SeasonCB(
            action="participant_withdraw_confirm",
            season_id=season.id,
            value=str(participant.id),
        ).pack(),
        message_id=10,
    )
    confirm = edit_text(h)
    assert "⚠️ <b>Снять клуб с турнира?</b>" in confirm
    assert "найдено будущих матчей клуба: <b>10</b>" in confirm
    buttons = button_callbacks(edit_markup(h))
    assert "🚫 Снять и отменить матчи" in buttons
    assert "🚫 Снять без отмены матчей" in buttons
    await h.click(ADMIN_ID, buttons["🚫 Снять без отмены матчей"], message_id=10)
    done = edit_text(h)
    assert "✅ <b>Клуб снят с турнира</b>" in done
    assert "Будущие матчи не отменялись." in done
    withdrawn = await SeasonRepository(h.db).get_participant(participant.id)
    assert withdrawn is not None and withdrawn.status == "withdrawn"
    for item in matches:
        actual = await get_match(h, item.id)
        assert actual.status == MATCH_STATUS_SCHEDULED
        assert actual.match_date == item.match_date
    # В расписании не появилось отменённых матчей.
    overview = await schedule.overview(season.id)
    assert overview.status_counts == {"scheduled": 30}
    # Отмена кнопкой «❌ Отмена» не снимает участника (проверяем на третьем слоте).
    third = participants[2]
    await h.click(
        ADMIN_ID,
        SeasonCB(
            action="participant_withdraw_confirm",
            season_id=season.id,
            value=str(third.id),
        ).pack(),
        message_id=10,
    )
    cancel_buttons = button_callbacks(edit_markup(h))
    await h.click(ADMIN_ID, cancel_buttons["❌ Отмена"], message_id=10)
    still_active = await h.app.seasons.get_participant(third.id)
    assert still_active is not None and still_active.status == "active"
