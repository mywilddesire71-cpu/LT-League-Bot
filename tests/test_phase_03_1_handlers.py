"""Интеграционные тесты Phase 03.1: каталог, фильтры клубов, эмблемы, массовый выбор."""

from __future__ import annotations

from datetime import date

from bot.callbacks import ClubCB, ClubWizardCB, MenuCB, SeasonCB
from bot.handlers.club_ui import ClubEmojiStates, ClubListStates
from bot.handlers.season_ui import ParticipantPickerStates
from services.league_models import PlayoffStage, SeasonSettings
from tests.fakes import ADMIN_ID, BOLD_ID
from tests.test_handlers import Harness, build_harness, button_texts


def edit_text(h: Harness) -> str:
    return h.last_edit().text or ""


def edit_markup(h: Harness):
    return h.last_edit().reply_markup


def send_text(h: Harness, chat_id: int = ADMIN_ID) -> str:
    return h.last_text(chat_id)


def custom_emoji_message(text: str, emoji_id: str):
    """Возвращает текст с подменой «ЭМОДЗИ» на Premium-эмодзи и сущность custom_emoji."""
    from aiogram.types import MessageEntity

    text_part = text.replace("ЭМОДЗИ", "🏆")
    index = text_part.index("🏆")
    offset = len(text_part[:index].encode("utf-16-le")) // 2
    entities = [
        MessageEntity(type="custom_emoji", offset=offset, length=2, custom_emoji_id=emoji_id)
    ]
    return text_part, entities


async def _club_by_name(h: Harness, name: str):
    clubs = await h.app.clubs.search_all()
    return next(club for club in clubs if club.full_name == name)


# --- Список клубов: поиск, фильтры стран, «без эмблемы», сохранение фильтров ---


async def test_club_list_search_country_and_without_emoji_filters_persist(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    emoji = await h.app.emojis.create(
        custom_emoji_id=BOLD_ID, name="Эмблема лиги", actor_id=ADMIN_ID
    )
    inter = await _club_by_name(h, "Интер")
    arsenal = await _club_by_name(h, "Арсенал")
    await h.app.clubs.assign_premium_emoji(
        inter.id, emoji.custom_emoji_id, actor_id=ADMIN_ID
    )

    await h.click(ADMIN_ID, MenuCB(action="clubs").pack(), message_id=10)
    text = edit_text(h)
    assert "Страница 1 из 6 · всего: 27" in text
    assert "🔎 Фильтры:" not in text
    buttons = button_texts(edit_markup(h))
    assert "💎 Без эмблемы (26)" in buttons
    assert "✅ 🌍 Все страны" in buttons
    assert "🇮🇹 Италия (5)" in buttons
    assert "🏴󠁧󠁢󠁥󠁮󠁧󠁿 Англия (6)" in buttons
    assert "♻️ Сбросить фильтры" not in buttons
    # До назначения эмблемы используется резервный флаг страны (в списке он же badge).
    assert "Арсенал" in text and "АРС" not in text

    # Фильтр «без Premium-эмблемы»: Интер (с эмблемой) исключается.
    await h.click(ADMIN_ID, ClubCB(action="no_emoji", page=1).pack(), message_id=10)
    text = edit_text(h)
    assert "🔎 Фильтры: <b>без Premium-эмблемы (26)</b>" in text
    assert "Страница 1 из 6 · всего: 26" in text
    buttons = button_texts(edit_markup(h))
    assert "✅ Без эмблемы (26)" in buttons
    assert "♻️ Сбросить фильтры" in buttons

    # Поиск «Интер» с этим фильтром не находит клуб с эмблемой.
    await h.click(ADMIN_ID, ClubCB(action="search").pack(), message_id=10)
    assert "Поиск клуба" in edit_text(h)
    assert await h.fsm_state() == ClubListStates.searching.state
    await h.send_text(ADMIN_ID, "Интер", message_id=20)
    assert "🔎 Фильтры: <b>поиск «Интер» · без Premium-эмблемы (26)</b>" in send_text(h)
    assert "Клубы по заданным фильтрам не найдены" in send_text(h)
    assert await h.fsm_state() is None

    # Сброс фильтров возвращает весь каталог.
    await h.click(ADMIN_ID, ClubCB(action="reset", page=1).pack(), message_id=10)
    assert "Фильтры сброшены" in (h.last_answer().text or "")
    assert "🔎 Фильтры:" not in edit_text(h)
    assert "Страница 1 из 6 · всего: 27" in edit_text(h)

    # Фильтр по стране: только клубы Италии; у Интера виден значок 💎.
    await h.click(
        ADMIN_ID, ClubCB(action="country", value="IT", page=1).pack(), message_id=10
    )
    text = edit_text(h)
    assert "🔎 Фильтры: <b>страна: 🇮🇹 Италия</b>" in text
    assert "Страница 1 из 1 · всего: 5" in text
    assert "🇮🇹 <b>Интер</b> 💎 · Италия" in text
    assert "Арсенал" not in text
    assert "✅ 🇮🇹 Италия (5)" in button_texts(edit_markup(h))

    # Карточка клуба из отфильтрованного списка показывает эмблему из библиотеки.
    await h.click(ADMIN_ID, ClubCB(action="view", club_id=inter.id).pack(), message_id=10)
    card = edit_text(h)
    assert "🛡 <b>Клуб #" in card
    assert f"<b>Эмблема лиги</b> <code>{BOLD_ID}</code>" in card
    assert "🎨 Заменить эмблему" in button_texts(edit_markup(h))
    assert "Оформление: 🇮🇹 · Premium-эмблема" in card
    # Возврат к списку сохраняет фильтр страны.
    await h.click(ADMIN_ID, ClubCB(action="list").pack(), message_id=10)
    assert "🔎 Фильтры: <b>страна: 🇮🇹 Италия</b>" in edit_text(h)
    assert "Страница 1 из 1 · всего: 5" in edit_text(h)

    # Поиск «арс» внутри Италии ничего не находит (оба фильтра активны).
    await h.click(ADMIN_ID, ClubCB(action="search").pack(), message_id=10)
    await h.send_text(ADMIN_ID, "арс", message_id=20)
    search_text = send_text(h)
    assert "поиск «арс»" in search_text and "страна: 🇮🇹 Италия" in search_text
    assert "Клубы по заданным фильтрам не найдены" in search_text
    assert await h.fsm_state() is None

    # Снятие фильтра страны оставляет поиск: «арс» → Арсенал, Барселона, Марсель.
    await h.click(
        ADMIN_ID, ClubCB(action="country", value="all", page=1).pack(), message_id=10
    )
    text = edit_text(h)
    assert "🔎 Фильтры: <b>поиск «арс»</b>" in text
    assert "Страница 1 из 1 · всего: 3" in text
    assert "Арсенал" in text and "Барселона" in text and "Марсель" in text
    assert "Интер" not in text

    # Форма нового клуба, отменённая без сохранения, возвращает фильтры списка.
    await h.click(ADMIN_ID, ClubCB(action="new").pack(), message_id=10)
    assert "Новый клуб" in edit_text(h)
    await h.click(ADMIN_ID, ClubWizardCB(action="cancel").pack(), message_id=10)
    assert "🔎 Фильтры: <b>поиск «арс»</b>" in edit_text(h)
    assert "Страница 1 из 1 · всего: 3" in edit_text(h)
    assert await h.fsm_state() is None

    # Просмотр карточки и возврат к списку также сохраняют поиск.
    await h.click(ADMIN_ID, ClubCB(action="view", club_id=arsenal.id).pack(), message_id=10)
    assert "🛡 <b>Клуб #" in edit_text(h)
    await h.click(ADMIN_ID, ClubCB(action="list").pack(), message_id=10)
    assert "🔎 Фильтры: <b>поиск «арс»</b>" in edit_text(h)
    assert "Страница 1 из 1 · всего: 3" in edit_text(h)

    # Очистка поиска через «-» возвращает полный каталог.
    await h.click(ADMIN_ID, ClubCB(action="search").pack(), message_id=10)
    await h.send_text(ADMIN_ID, "-", message_id=20)
    assert "🔎 Фильтры:" not in send_text(h)
    assert "Страница 1 из 6 · всего: 27" in send_text(h)


# --- Premium-эмблема из карточки клуба -------------------------------------


async def test_club_premium_emoji_assign_from_card_errors_and_clear(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    logo = await h.app.emojis.create(
        custom_emoji_id=BOLD_ID, name="Эмблема лиги", actor_id=ADMIN_ID
    )
    arsenal = await _club_by_name(h, "Арсенал")
    outside_id = "999888777666555444"

    await h.click(ADMIN_ID, MenuCB(action="clubs").pack(), message_id=10)
    await h.click(ADMIN_ID, ClubCB(action="view", club_id=arsenal.id).pack(), message_id=10)
    card = edit_text(h)
    assert "Оформление: 🏴󠁧󠁢󠁥󠁮󠁧󠁿 · резервное оформление" in card
    assert "Premium-эмблема: не назначена · резервное оформление: 🏴󠁧󠁢󠁥󠁮󠁧󠁿 (флаг страны)" in card
    assert "🌍 Страна: <b>Англия</b> · код <code>GB-ENG</code>" in card
    assert "Альтернативные обозначения (OCR)" in card
    buttons = button_texts(edit_markup(h))
    assert "🎨 Назначить эмблему" in buttons
    assert "🧹 Снять эмблему" not in buttons

    # У клуба без эмблемы снятие недоступно.
    await h.click(ADMIN_ID, ClubCB(action="clear_emoji", club_id=arsenal.id).pack(), message_id=10)
    assert "нет Premium-эмблемы" in (h.last_answer().text or "")
    assert h.last_answer().show_alert is True

    # Переход в ожидание Premium-эмодзи.
    await h.click(
        ADMIN_ID, ClubCB(action="assign_emoji", club_id=arsenal.id).pack(), message_id=10
    )
    assert "Назначение Premium-эмблемы из карточки клуба" in edit_text(h)
    assert "Отправьте сюда сообщение" in edit_text(h)
    assert await h.fsm_state() == ClubEmojiStates.waiting_emoji.state

    # Обычный текст без custom_emoji: ошибка, состояние ожидания сохраняется.
    await h.send_text(ADMIN_ID, "просто текст", message_id=20)
    assert "не найдено Premium-эмодзи" in send_text(h)
    assert await h.fsm_state() == ClubEmojiStates.waiting_emoji.state

    # Некорректный custom_emoji_id отклоняется с понятной ошибкой.
    text, entities = custom_emoji_message("ЭМОДЗИ", "12abc")
    await h.send_text(ADMIN_ID, text, entities=entities, message_id=21)
    assert "custom_emoji_id должен быть положительным целым числом" in send_text(h)
    assert await h.fsm_state() == ClubEmojiStates.waiting_emoji.state
    assert (await h.app.clubs.get(arsenal.id)).premium_emoji_id is None

    # Эмблема вне библиотеки: сохраняется только ID, связь с библиотекой не создаётся.
    text, entities = custom_emoji_message("ЭМОДЗИ", outside_id)
    await h.send_text(ADMIN_ID, text, entities=entities, message_id=22)
    sends = h.sends(ADMIN_ID)
    assert "✅ <b>Premium-эмблема назначена</b>" in (sends[-2].text or "")
    assert f"<code>{outside_id}</code>" in (sends[-2].text or "")
    assert "в библиотеке не найден — сохранён только ID эмблемы" in (sends[-2].text or "")
    assert "не в библиотеке" in (sends[-1].text or "")
    assert "🎨 Заменить эмблему" in button_texts(sends[-1].reply_markup)
    assert await h.fsm_state() is None
    assigned = await h.app.clubs.get(arsenal.id)
    assert assigned is not None
    assert assigned.premium_emoji_id == outside_id
    assert assigned.emoji_library_id is None
    assert assigned.emoji_name is None
    assert assigned.badge == "🏴󠁧󠁢󠁥󠁮󠁧󠁿"

    # Замена эмблемой из библиотеки: связь устанавливается автоматически.
    await h.click(
        ADMIN_ID, ClubCB(action="assign_emoji", club_id=arsenal.id).pack(), message_id=10
    )
    text, entities = custom_emoji_message("Награда ЭМОДЗИ", logo.custom_emoji_id)
    await h.send_text(ADMIN_ID, text, entities=entities, message_id=23)
    sends = h.sends(ADMIN_ID)
    assert "есть в библиотеке — связь установлена" in (sends[-2].text or "")
    assert f"<b>Эмблема лиги</b> <code>{BOLD_ID}</code>" in (sends[-1].text or "")
    assert await h.fsm_state() is None
    assigned = await h.app.clubs.get(arsenal.id)
    assert assigned is not None
    assert assigned.premium_emoji_id == BOLD_ID
    assert assigned.emoji_library_id == logo.id
    assert assigned.emoji_name == "Эмблема лиги"

    # Повторное назначение той же эмблемы: ошибка, затем отмена кнопкой карточки.
    await h.click(
        ADMIN_ID, ClubCB(action="assign_emoji", club_id=arsenal.id).pack(), message_id=10
    )
    text, entities = custom_emoji_message("ЭМОДЗИ", BOLD_ID)
    await h.send_text(ADMIN_ID, text, entities=entities, message_id=24)
    assert "уже назначена" in send_text(h)
    assert await h.fsm_state() == ClubEmojiStates.waiting_emoji.state
    await h.click(ADMIN_ID, ClubCB(action="view", club_id=arsenal.id).pack(), message_id=10)
    assert await h.fsm_state() is None
    assert "🎨 Заменить эмблему" in button_texts(edit_markup(h))
    assert (await h.app.clubs.get(arsenal.id)).premium_emoji_id == BOLD_ID

    # Снятие: запрос подтверждения, отмена не меняет клуб, подтверждение снимает.
    await h.click(ADMIN_ID, ClubCB(action="clear_emoji", club_id=arsenal.id).pack(), message_id=10)
    assert "Снять Premium-эмблему?" in edit_text(h)
    assert f"<code>{BOLD_ID}</code>" in edit_text(h)
    assert "резервный флаг страны" in edit_text(h)
    buttons = button_texts(edit_markup(h))
    assert "🧹 Да, снять эмблему" in buttons and "❌ Отмена" in buttons
    await h.click(ADMIN_ID, ClubCB(action="view", club_id=arsenal.id).pack(), message_id=10)
    assert (await h.app.clubs.get(arsenal.id)).premium_emoji_id == BOLD_ID
    await h.click(ADMIN_ID, ClubCB(action="clear_emoji", club_id=arsenal.id).pack(), message_id=10)
    await h.click(
        ADMIN_ID,
        ClubCB(action="clear_emoji_confirm", club_id=arsenal.id).pack(),
        message_id=10,
    )
    assert "Premium-эмблема снята" in (h.last_answer().text or "")
    assert await h.fsm_state() is None
    card = edit_text(h)
    assert "Premium-эмблема: не назначена · резервное оформление: 🏴󠁧󠁢󠁥󠁮󠁧󠁿 (флаг страны)" in card
    assert "🎨 Назначить эмблему" in button_texts(edit_markup(h))
    cleared = await h.app.clubs.get(arsenal.id)
    assert cleared is not None
    assert cleared.premium_emoji_id is None
    assert cleared.emoji_library_id is None
    assert cleared.emoji_name is None
    assert cleared.badge == "🏴󠁧󠁢󠁥󠁮󠁧󠁿"

    audit, _ = await h.app.audit.list_for_entity("club", arsenal.id, page=1, per_page=20)
    assert any(item.action == "club_emoji_assigned" for item in audit)
    assert any(item.action == "club_emoji_removed" for item in audit)


# --- Массовый выбор участников сезона --------------------------------------


def _picker_buttons(h: Harness) -> list[str]:
    return button_texts(edit_markup(h))


async def test_participant_picker_multi_select_search_filter_limits_and_confirm(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    settings = SeasonSettings(
        clubs_count=3,
        regular_rounds=1,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1),),
    )
    season = await h.app.seasons.create(
        name="Сезон",
        number=1,
        start_date=date(2027, 1, 2),
        settings=settings,
        created_by=ADMIN_ID,
    )
    all_clubs = await h.app.clubs.search_all()
    assert len(all_clubs) == 27
    by_name = {club.full_name: club for club in all_clubs}
    arsenal = by_name["Арсенал"]
    juventus = by_name["Ювентус"]
    inter = by_name["Интер"]
    atalanta = by_name["Аталанта"]
    bayern = by_name["Бавария"]

    await h.click(ADMIN_ID, SeasonCB(action="participants", season_id=season.id).pack(), message_id=10)
    assert "Участников пока нет" in edit_text(h)
    await h.click(
        ADMIN_ID, SeasonCB(action="add_participant", season_id=season.id).pack(), message_id=10
    )
    text = edit_text(h)
    assert "Добавить клубы в сезон" in text
    assert "свободных слотов: <b>3</b>" in text
    assert "Выбрано: <b>0</b> из <b>3</b> доступных слотов" in text
    assert "Страница 1 из 5 · всего: 27" in text
    assert await h.fsm_state() == ParticipantPickerStates.active.state
    buttons = _picker_buttons(h)
    assert any(item.startswith("⬜") and "Арсенал" in item for item in buttons)
    assert any("Выбрать всех на странице" in item for item in buttons)
    assert any("Подтвердить состав" in item for item in buttons)
    assert "❌ Отмена" in buttons

    # Отметка клуба и снятие отметки.
    toggle_arsenal = SeasonCB(
        action="participant_toggle", season_id=season.id, page=1, value=str(arsenal.id)
    ).pack()
    await h.click(ADMIN_ID, toggle_arsenal, message_id=10)
    assert "Выбрано: <b>1</b> из <b>3</b> доступных слотов" in edit_text(h)
    assert any(
        item.startswith("✅") and "Арсенал" in item for item in _picker_buttons(h)
    )
    assert "✅ Подтвердить состав (1)" in _picker_buttons(h)
    await h.click(ADMIN_ID, toggle_arsenal, message_id=10)
    assert "Выбрано: <b>0</b> из <b>3</b> доступных слотов" in edit_text(h)
    await h.click(ADMIN_ID, toggle_arsenal, message_id=10)
    assert "Выбрано: <b>1</b> из <b>3</b> доступных слотов" in edit_text(h)

    # Поиск другого клуба: отметка Арсенала сохраняется, можно отметить Ювентус.
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_search", season_id=season.id, page=1).pack(),
        message_id=10,
    )
    assert "Поиск клуба для добавления" in edit_text(h)
    assert "Отмеченные клубы сохранятся" in edit_text(h)
    assert await h.fsm_state() == ParticipantPickerStates.searching.state
    await h.send_text(ADMIN_ID, "Ювентус", message_id=20)
    picker_text = send_text(h)
    assert "🔎 Фильтры: <b>поиск «Ювентус»</b>" in picker_text
    assert "Выбрано: <b>1</b> из <b>3</b> доступных слотов" in picker_text
    assert "Страница 1 из 1 · всего: 1" in picker_text
    assert await h.fsm_state() == ParticipantPickerStates.active.state
    toggle_juve = SeasonCB(
        action="participant_toggle", season_id=season.id, page=1, value=str(juventus.id)
    ).pack()
    await h.click(ADMIN_ID, toggle_juve, message_id=10)
    assert "Выбрано: <b>2</b> из <b>3</b> доступных слотов" in edit_text(h)
    assert "поиск «Ювентус»" in edit_text(h)
    assert any(item.startswith("✅") and "Ювентус" in item for item in _picker_buttons(h))

    # Сброс поиска: обе отметки сохраняются; на 5-й странице Ювентус всё ещё отмечен.
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_search_reset", season_id=season.id, page=1).pack(),
        message_id=10,
    )
    text = edit_text(h)
    assert "🔎 Фильтры:" not in text
    assert "Страница 1 из 5 · всего: 27" in text
    assert "Выбрано: <b>2</b> из <b>3</b> доступных слотов" in text
    assert any(item.startswith("✅") and "Арсенал" in item for item in _picker_buttons(h))
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_page", season_id=season.id, page=5).pack(),
        message_id=10,
    )
    assert "Страница 5 из 5 · всего: 27" in edit_text(h)
    assert "Выбрано: <b>2</b> из <b>3</b> доступных слотов" in edit_text(h)
    assert any(item.startswith("✅") and "Ювентус" in item for item in _picker_buttons(h))

    # Фильтр по стране: только Италия, отметки сохраняются.
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_country", season_id=season.id, page=1, value="IT").pack(),
        message_id=10,
    )
    text = edit_text(h)
    assert "🔎 Фильтры: <b>страна: 🇮🇹 Италия</b>" in text
    assert "Страница 1 из 1 · всего: 5" in text
    assert "Выбрано: <b>2</b> из <b>3</b> доступных слотов" in text
    buttons = _picker_buttons(h)
    assert any(item.startswith("✅") and "Ювентус" in item for item in buttons)
    assert any(item.startswith("⬜") and "Интер" in item for item in buttons)
    assert not any("Арсенал" in item for item in buttons)
    assert "✅ 🇮🇹 Италия (5)" in buttons

    # «Выбрать всех на странице»: свободен 1 слот, добавляется только Аталанта, остальные пропущены.
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_select_page", season_id=season.id, page=1).pack(),
        message_id=10,
    )
    alert = h.last_answer()
    assert alert.show_alert is True
    assert alert.text == (
        "Выбрано клубов: 1. Не хватило свободных слотов: 3 (всего свободно 3)."
    )
    assert "Выбрано: <b>3</b> из <b>3</b> доступных слотов" in edit_text(h)
    assert any(item.startswith("✅") and "Аталанта" in item for item in _picker_buttons(h))
    assert any(item.startswith("⬜") and "Интер" in item for item in _picker_buttons(h))

    # Превышение лимита: ещё один клуб отметить нельзя.
    await h.click(
        ADMIN_ID,
        SeasonCB(
            action="participant_toggle", season_id=season.id, page=1, value=str(inter.id)
        ).pack(),
        message_id=10,
    )
    alert = h.last_answer()
    assert alert.show_alert is True
    assert "Достигнут лимит сезона: выбрано клубов 3 из 3" in (alert.text or "")
    assert "Выбрано: <b>3</b> из <b>3</b> доступных слотов" in edit_text(h)

    # Снятие отметки и полная очистка выбора.
    await h.click(
        ADMIN_ID,
        SeasonCB(
            action="participant_toggle", season_id=season.id, page=1, value=str(atalanta.id)
        ).pack(),
        message_id=10,
    )
    assert "Выбрано: <b>2</b> из <b>3</b> доступных слотов" in edit_text(h)
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_clear", season_id=season.id, page=1).pack(),
        message_id=10,
    )
    assert "Выбор очищен" in (h.last_answer().text or "")
    assert "Выбрано: <b>0</b> из <b>3</b> доступных слотов" in edit_text(h)
    assert "🧹 Очистить выбор" not in _picker_buttons(h)

    # Подтверждение пустого выбора отклоняется.
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_confirm", season_id=season.id, page=1).pack(),
        message_id=10,
    )
    alert = h.last_answer()
    assert alert.show_alert is True
    assert "Выберите хотя бы один клуб для добавления" in (alert.text or "")
    assert await h.fsm_state() == ParticipantPickerStates.active.state
    assert await h.app.seasons.list_participants(season.id) == ([], 0)

    # Отмечаем два клуба и подтверждаем состав одной кнопкой.
    for club in (inter, juventus):
        await h.click(
            ADMIN_ID,
            SeasonCB(
                action="participant_toggle", season_id=season.id, page=1, value=str(club.id)
            ).pack(),
            message_id=10,
        )
    assert "Выбрано: <b>2</b> из <b>3</b> доступных слотов" in edit_text(h)
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_confirm", season_id=season.id, page=1).pack(),
        message_id=10,
    )
    assert "Добавлено клубов в сезон: 2" in (h.last_answer().text or "")
    assert await h.fsm_state() is None
    participants_text = edit_text(h)
    assert "Участники сезона" in participants_text
    assert "Интер" in participants_text and "Ювентус" in participants_text
    assert "🟢 активен" in participants_text
    assert "Арсенал" not in participants_text
    _, total = await h.app.seasons.list_participants(season.id)
    assert total == 2

    # Повторное открытие: уже участвующие клубы скрыты, лимит учитывает их.
    await h.click(
        ADMIN_ID, SeasonCB(action="add_participant", season_id=season.id).pack(), message_id=10
    )
    text = edit_text(h)
    assert "свободных слотов: <b>1</b>" in text
    assert "Страница 1 из 5 · всего: 25" in text
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_search", season_id=season.id, page=1).pack(),
        message_id=10,
    )
    await h.send_text(ADMIN_ID, "Интер", message_id=20)
    assert "поиск «Интер»" in send_text(h)
    assert "Клубы по заданным фильтрам не найдены" in send_text(h)
    assert await h.fsm_state() == ParticipantPickerStates.active.state
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participant_search_reset", season_id=season.id, page=1).pack(),
        message_id=10,
    )
    assert "Страница 1 из 5 · всего: 25" in edit_text(h)
    assert not any("Интер" in item or "Ювентус" in item for item in _picker_buttons(h))

    # Отмена выбора возвращает к списку участников и не сохраняет отметки.
    await h.click(
        ADMIN_ID,
        SeasonCB(
            action="participant_toggle", season_id=season.id, page=1, value=str(bayern.id)
        ).pack(),
        message_id=10,
    )
    assert "Выбрано: <b>1</b> из <b>1</b> доступных слотов" in edit_text(h)
    await h.click(
        ADMIN_ID,
        SeasonCB(action="participants", season_id=season.id).pack(),
        message_id=10,
    )
    assert await h.fsm_state() is None
    assert "Участники сезона" in edit_text(h)
    assert "Интер" in edit_text(h) and "Ювентус" in edit_text(h)
    assert "Бавария" not in edit_text(h)
    _, total = await h.app.seasons.list_participants(season.id)
    assert total == 2
