"""Интеграционные тесты сценариев бота через настоящий Dispatcher aiogram.

Подменяется только HTTP-транспорт Telegram (FakeSession) и клиент Telethon
(FakeTelethonClient). Фильтры, middleware, FSM, SQLite, извлечение сущностей,
проверка результата и тексты работают по-настоящему.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import Chat, InlineKeyboardMarkup, Message, MessageEntity, Update

from bot.callbacks import MenuCB, PublishCB, TemplateCB
from bot.context import AppContext
from bot.handlers.admin import PremiumTestStates, _require_admin, build_admin_router
from bot.handlers.league import build_league_router
from bot.texts import (
    CANCELLED_TEXT,
    DENIED_CALLBACK,
    DENIED_MESSAGE,
    STALE_SESSION_TEXT,
    STATUS_LOADING_TEXT,
    WAITING_PROMPT_TEXT,
    format_template_list,
)
from config.settings import Settings
from database.db import Database
from database.repositories import TemplateDataError
from publishers.telethon_mtproto import TelethonPublisher
from services.entities import FormattedMessage
from tests.fakes import (
    ADMIN_ID,
    BOLD_ID,
    MIXED_TEXT,
    STRANGER_ID,
    TEST_CHANNEL_ID,
    FakeSession,
    FakeTelethonClient,
    make_bot,
    make_callback_update,
    make_private_message,
    make_user,
    mixed_entities,
)

ALL_METHODS = ("bot_api", "telethon")
MAIN_MENU_BUTTONS = [
    "⚽ Результаты",
    "📅 Расписание",
    "📊 Таблица",
    "🏆 Награды",
    "🏟 Управление лигой",
    "⚙️ Настройки",
]


def button_texts(markup: InlineKeyboardMarkup | None) -> list[str]:
    assert markup is not None, "Ожидалась inline-клавиатура"
    return [button.text for row in markup.inline_keyboard for button in row]


def button_callbacks(markup: InlineKeyboardMarkup | None) -> dict[str, str | None]:
    assert markup is not None, "Ожидалась inline-клавиатура"
    return {button.text: button.callback_data for row in markup.inline_keyboard for button in row}


@dataclass
class Harness:
    settings: Settings
    db: Database
    session: FakeSession
    bot: Bot
    app: AppContext
    dp: Dispatcher
    telethon_client: FakeTelethonClient | None = None
    _counter: int = 0

    def update_id(self) -> int:
        self._counter += 1
        return self._counter

    async def feed(self, update: Update) -> object:
        return await self.dp.feed_update(self.bot, update)

    async def send_text(
        self,
        user_id: int,
        text: str | None,
        *,
        entities: list[MessageEntity] | None = None,
        message_id: int = 1,
    ) -> None:
        message = Message(
            message_id=message_id,
            date=datetime.now(UTC),
            chat=Chat(id=user_id, type="private"),
            from_user=make_user(user_id),
            text=text,
            entities=entities,
        )
        await self.feed(Update(update_id=self.update_id(), message=message))

    async def click(
        self,
        user_id: int,
        data: str,
        *,
        no_message: bool = False,
        message_id: int = 900,
    ) -> None:
        message = (
            None
            if no_message
            else make_private_message(
                user_id=user_id,
                text="Сообщение бота",
                message_id=message_id,
            )
        )
        await self.feed(
            make_callback_update(
                self.update_id(), user_id=user_id, data=data, message=message
            )
        )

    # --- Наблюдение за вызовами Bot API ---

    def sends(self, chat_id: int | None = None) -> list[SendMessage]:
        return self.session.send_message_calls(chat_id)

    def last_send(self, chat_id: int) -> SendMessage:
        calls = self.sends(chat_id)
        assert calls, f"В чат {chat_id} не отправлялось сообщений"
        return calls[-1]

    def last_text(self, chat_id: int = ADMIN_ID) -> str:
        return self.last_send(chat_id).text or ""

    def edits(self) -> list[EditMessageText]:
        return [call for call in self.session.calls if isinstance(call, EditMessageText)]

    def last_edit(self) -> EditMessageText:
        edits = self.edits()
        assert edits, "Не было вызовов editMessageText"
        return edits[-1]

    def answers(self) -> list[AnswerCallbackQuery]:
        return [call for call in self.session.calls if isinstance(call, AnswerCallbackQuery)]

    def last_answer(self) -> AnswerCallbackQuery:
        answers = self.answers()
        assert answers, "Не было вызовов answerCallbackQuery"
        return answers[-1]

    async def fsm_state(self, user_id: int = ADMIN_ID) -> str | None:
        key = StorageKey(bot_id=self.bot.id, chat_id=user_id, user_id=user_id)
        return await self.dp.storage.get_state(key)

    async def template_count(self) -> int:
        return await self.app.templates.count()

    async def publication_rows(self) -> list[dict[str, object]]:
        rows = await self.db.fetchall("SELECT * FROM publication_attempts ORDER BY id")
        return [dict(row) for row in rows]


async def build_harness(
    settings_factory,
    database: Database,
    *,
    with_telethon: bool = False,
    telethon_client: FakeTelethonClient | None = None,
    create_session_file: bool = True,
    **session_kwargs,
) -> Harness:
    settings = settings_factory(with_telethon=with_telethon)
    session = FakeSession(**session_kwargs)
    bot = make_bot(session)
    telethon_publisher = None
    if with_telethon:
        if create_session_file:
            settings.session_path.parent.mkdir(parents=True, exist_ok=True)
            settings.session_path.write_bytes(b"fake-telethon-session")
        client = telethon_client or FakeTelethonClient()
        telethon_client = client
        telethon_publisher = TelethonPublisher(settings, client_factory=lambda: client)
    app = AppContext.create(settings, database, telethon_publisher=telethon_publisher)
    dp = Dispatcher(storage=MemoryStorage())
    dp["app"] = app
    dp.include_router(build_admin_router(settings.admin_ids))
    dp.include_router(build_league_router(settings.admin_ids))
    return Harness(
        settings=settings,
        db=database,
        session=session,
        bot=bot,
        app=app,
        dp=dp,
        telethon_client=telethon_client,
    )


async def goto_waiting_for_premium(h: Harness) -> None:
    await h.send_text(ADMIN_ID, "/start")
    await h.click(ADMIN_ID, MenuCB(action="premium").pack(), message_id=10)


async def submit_premium_message(h: Harness, *, message_id: int = 20) -> None:
    await h.send_text(ADMIN_ID, MIXED_TEXT, entities=mixed_entities(), message_id=message_id)


async def goto_choosing_method(h: Harness) -> None:
    await goto_waiting_for_premium(h)
    await submit_premium_message(h)


async def goto_confirming(h: Harness, method: str = "bot_api") -> None:
    await goto_choosing_method(h)
    await h.click(
        ADMIN_ID,
        PublishCB(action="method", method=method, template_id=1).pack(),
        message_id=11,
    )


async def confirm_publish(h: Harness, *, template_id: int = 1) -> None:
    await h.click(
        ADMIN_ID,
        PublishCB(action="confirm", template_id=template_id).pack(),
        message_id=12,
    )


# --- Доступ и главное меню --------------------------------------------------


async def test_start_for_admin_shows_main_menu(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)

    await h.send_text(ADMIN_ID, "/start")

    assert len(h.sends()) == 1
    call = h.last_send(ADMIN_ID)
    assert call.chat_id == ADMIN_ID
    assert call.text == "<b>LT League</b>\nНет активного сезона."
    assert call.parse_mode == "HTML"
    assert button_texts(call.reply_markup) == MAIN_MENU_BUTTONS
    assert button_callbacks(call.reply_markup) == {
        "⚽ Результаты": MenuCB(action="results").pack(),
        "📅 Расписание": MenuCB(action="schedule").pack(),
        "📊 Таблица": MenuCB(action="standings").pack(),
        "🏆 Награды": MenuCB(action="awards").pack(),
        "🏟 Управление лигой": MenuCB(action="league").pack(),
        "⚙️ Настройки": MenuCB(action="settings").pack(),
    }
    # Кнопки расположены по две в строке.
    assert [len(row) for row in call.reply_markup.inline_keyboard] == [2, 2, 2]
    assert await h.fsm_state() is None
    assert await h.template_count() == 0


async def test_start_for_stranger_is_denied_without_menu(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)

    await h.send_text(STRANGER_ID, "/start")

    assert len(h.sends()) == 1
    call = h.last_send(STRANGER_ID)
    assert call.text == DENIED_MESSAGE
    assert call.reply_markup is None
    assert "Тест Premium" not in (call.text or "")
    assert h.edits() == []
    assert await h.fsm_state(STRANGER_ID) is None


async def test_stranger_plain_message_is_ignored(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)

    for text in ("привет", "🏆 текст", "/help"):
        await h.send_text(STRANGER_ID, text, entities=mixed_entities())

    assert h.session.calls == []
    assert await h.template_count() == 0


async def test_stranger_callback_is_denied_and_does_not_touch_data(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)

    payloads = [
        MenuCB(action="premium").pack(),
        MenuCB(action="templates").pack(),
        MenuCB(action="status").pack(),
        MenuCB(action="menu").pack(),
        TemplateCB(action="view", template_id=1).pack(),
        PublishCB(action="method", method="bot_api", template_id=1).pack(),
        PublishCB(action="confirm", template_id=1).pack(),
        PublishCB(action="cancel", template_id=1).pack(),
        "pub:confirm:1",
    ]
    for index, payload in enumerate(payloads):
        await h.click(STRANGER_ID, payload, message_id=100 + index)

    assert len(h.answers()) == len(payloads)
    for answer in h.answers():
        assert answer.text == DENIED_CALLBACK
        assert answer.show_alert is True
    assert h.sends() == []
    assert h.edits() == []
    assert await h.template_count() == 0
    assert await h.publication_rows() == []


async def test_stranger_message_does_not_interfere_with_admin_waiting_state(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await goto_waiting_for_premium(h)
    calls_before = len(h.session.calls)

    await h.send_text(STRANGER_ID, MIXED_TEXT, entities=mixed_entities(), message_id=30)

    assert len(h.session.calls) == calls_before
    assert await h.template_count() == 0
    assert await h.fsm_state() == PremiumTestStates.waiting_for_message.state


async def test_menu_callback_edits_message_and_answers_without_alert(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)

    await h.click(ADMIN_ID, MenuCB(action="menu").pack(), message_id=10)

    edit = h.last_edit()
    assert edit.text == "<b>LT League</b>\nНет активного сезона."
    assert edit.parse_mode == "HTML"
    assert edit.chat_id == ADMIN_ID
    assert edit.message_id == 10
    assert button_texts(edit.reply_markup) == MAIN_MENU_BUTTONS
    answer = h.last_answer()
    assert answer.text is None
    assert answer.show_alert is False
    assert answer.callback_query_id is not None


async def test_callback_without_message_falls_back_to_new_message(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)

    await h.click(ADMIN_ID, MenuCB(action="menu").pack(), no_message=True)

    assert h.edits() == []
    assert len(h.sends(ADMIN_ID)) == 1
    assert h.last_text(ADMIN_ID) == "<b>LT League</b>\nНет активного сезона."
    assert button_texts(h.last_send(ADMIN_ID).reply_markup) == MAIN_MENU_BUTTONS


# --- Тест Premium: извлечение, сохранение, предпросмотр ----------------------


async def test_premium_button_shows_prompt_and_sets_state(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await h.send_text(ADMIN_ID, "/start")

    await h.click(ADMIN_ID, MenuCB(action="premium").pack(), message_id=10)

    edit = h.last_edit()
    assert edit.text == WAITING_PROMPT_TEXT
    assert button_texts(edit.reply_markup) == ["❌ Отмена"]
    assert button_callbacks(edit.reply_markup) == {
        "❌ Отмена": PublishCB(action="cancel").pack()
    }
    assert await h.fsm_state() == PremiumTestStates.waiting_for_message.state


async def test_premium_message_saved_and_preview_card_shows_utf16_entities(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await goto_waiting_for_premium(h)

    await submit_premium_message(h)

    records = await h.app.templates.list_recent(10)
    assert len(records) == 1
    template = records[0]
    assert template.id == 1
    assert template.created_by == ADMIN_ID
    assert template.name.startswith("Тест Premium · ")
    assert template.message.text == MIXED_TEXT
    assert template.message.custom_emoji_ids == (BOLD_ID,)
    by_type = {entity.type: entity for entity in template.message.entities}
    assert set(by_type) == {"bold", "underline", "italic", "blockquote", "text_link", "custom_emoji"}
    assert [
        entity.type
        for entity in template.message.entities
        if entity.type == "custom_emoji"
    ] == ["custom_emoji"]
    assert template.message.entity_text(by_type["custom_emoji"]) == "🏆"
    assert template.message.entity_text(by_type["bold"]) == "мир"

    assert await h.fsm_state() == PremiumTestStates.choosing_method.state

    # В личный чат отправлено: меню, нативное превью, техническая карточка.
    admin_sends = h.sends(ADMIN_ID)
    assert len(admin_sends) == 3

    native = admin_sends[1]
    assert native.text == MIXED_TEXT
    native_types = [entity.type for entity in (native.entities or [])]
    assert "custom_emoji" in native_types
    custom_native = next(
        entity for entity in (native.entities or []) if entity.type == "custom_emoji"
    )
    assert custom_native.custom_emoji_id == BOLD_ID
    assert set(native_types) == {
        "bold",
        "underline",
        "italic",
        "blockquote",
        "text_link",
        "custom_emoji",
    }

    card = admin_sends[2]
    assert card.parse_mode == "HTML"
    card_text = card.text or ""
    assert "💎 <b>Предпросмотр шаблона #1</b>" in card_text
    assert "(смещения UTF-16)" in card_text
    assert "Нативное превью" not in card_text
    assert f"Тестовый канал: <code>{TEST_CHANNEL_ID}</code>" in card_text
    # UTF-16 смещения: «мир» идёт после 😀 (2 UTF-16 code units), поэтому offset = 11, а не 10.
    bold = by_type["bold"]
    assert bold.offset == 11
    assert f"<code>[11:{11 + bold.length}]</code>" in card_text
    assert "«мир»" in card_text
    custom = by_type["custom_emoji"]
    assert f"<code>[{custom.offset}:{custom.offset + custom.length}]</code>" in card_text
    assert f"ID <code>{BOLD_ID}</code>" in card_text
    assert "«🏆»" in card_text
    assert "жирный" in card_text
    assert "курсив" in card_text
    assert "цитата" in card_text
    assert "https://example.com/lt" in card_text

    assert button_texts(card.reply_markup) == [
        "🤖 Опубликовать через Bot API",
        "💎 Опубликовать через Telethon",
        "⬅️ В главное меню",
    ]
    callbacks = button_callbacks(card.reply_markup)
    assert callbacks["🤖 Опубликовать через Bot API"] == PublishCB(
        action="method", method="bot_api", template_id=1
    ).pack()
    assert callbacks["💎 Опубликовать через Telethon"] == PublishCB(
        action="method", method="telethon", template_id=1
    ).pack()

    # До подтверждения в тестовый канал ничего не отправлялось.
    assert h.sends(TEST_CHANNEL_ID) == []
    assert await h.publication_rows() == []


async def test_premium_message_without_custom_emoji_is_not_saved_and_allows_retry(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await goto_waiting_for_premium(h)

    text = "Просто жирный текст"
    entity = MessageEntity(type="bold", offset=7, length=7)
    await h.send_text(ADMIN_ID, text, entities=[entity], message_id=20)

    reply = h.last_text(ADMIN_ID)
    assert "не найдено Premium-эмодзи" in reply
    assert "Шаблон не сохранён" in reply
    assert await h.template_count() == 0
    assert await h.fsm_state() == PremiumTestStates.waiting_for_message.state

    # Администратор может сразу отправить корректное сообщение.
    await submit_premium_message(h, message_id=21)
    assert await h.template_count() == 1
    assert await h.fsm_state() == PremiumTestStates.choosing_method.state


async def test_premium_message_with_custom_emoji_without_id_is_rejected(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await goto_waiting_for_premium(h)

    entity = MessageEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id=None)
    await h.send_text(ADMIN_ID, "🏆", entities=[entity], message_id=20)

    reply = h.last_text(ADMIN_ID)
    assert "custom_emoji_id" in reply
    assert "Отправьте одно текстовое сообщение" in reply
    assert await h.template_count() == 0
    assert await h.fsm_state() == PremiumTestStates.waiting_for_message.state


async def test_premium_non_text_message_is_rejected(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await goto_waiting_for_premium(h)

    await h.send_text(ADMIN_ID, None, message_id=20)

    reply = h.last_text(ADMIN_ID)
    assert "Нужно текстовое сообщение" in reply
    assert "вложения не поддерживаются" in reply
    assert await h.template_count() == 0
    assert await h.fsm_state() == PremiumTestStates.waiting_for_message.state


async def test_native_preview_warns_when_custom_emoji_stripped_but_template_intact(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database, strip_custom_emoji_everywhere=True)
    await goto_waiting_for_premium(h)

    await submit_premium_message(h)

    admin_sends = h.sends(ADMIN_ID)
    native, card = admin_sends[1], admin_sends[2]
    # Именно то, что Telegram вернул боту в ответ на отправку превью.
    native_message = h.session.sent_messages_to(ADMIN_ID)[1]
    native_types = [entity.type for entity in (native_message.entities or [])]
    assert "custom_emoji" not in native_types
    assert "bold" in native_types
    assert native.text == MIXED_TEXT  # в запросе сущность custom_emoji была
    card_text = card.text or ""
    assert "⚠️ Нативное превью в этом чате пришло без Premium-эмодзи" in card_text
    assert "Сохранённый шаблон не изменён" in card_text

    # Шаблон в SQLite сохранил исходный Premium-эмодзи.
    records = await h.app.templates.list_recent(10)
    assert len(records) == 1
    assert records[0].message.custom_emoji_ids == (BOLD_ID,)
    assert await h.fsm_state() == PremiumTestStates.choosing_method.state


async def test_native_preview_api_error_does_not_block_template(
    settings_factory, database
) -> None:
    error = TelegramBadRequest(
        SendMessage(chat_id=ADMIN_ID, text="x"),
        "Bad Request: CUSTOM_EMOJI_INVALID",
    )
    h = await build_harness(
        settings_factory, database, fail_send_with_custom_emoji=error
    )
    await goto_waiting_for_premium(h)

    await submit_premium_message(h)

    card_text = h.last_text(ADMIN_ID)
    assert "⚠️ Нативное превью недоступно" in card_text
    assert "CUSTOM_EMOJI_INVALID" in card_text
    assert "💎 <b>Предпросмотр шаблона #1</b>" in card_text
    assert await h.template_count() == 1
    assert await h.fsm_state() == PremiumTestStates.choosing_method.state


# --- Публикация через Bot API ----------------------------------------------


async def test_full_bot_api_flow_requires_confirmation_and_verifies(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await goto_choosing_method(h)
    assert h.sends(TEST_CHANNEL_ID) == []

    # Выбор способа — только экран подтверждения, публикации ещё нет.
    await h.click(
        ADMIN_ID,
        PublishCB(action="method", method="bot_api", template_id=1).pack(),
        message_id=11,
    )
    confirmation = h.last_send(ADMIN_ID)
    confirmation_text = confirmation.text or ""
    assert "⚠️ <b>Подтверждение публикации</b>" in confirmation_text
    assert "Шаблон: <b>#1</b>" in confirmation_text
    assert "Способ: <b>Telegram Bot API</b>" in confirmation_text
    assert f"Канал: <code>{TEST_CHANNEL_ID}</code>" in confirmation_text
    assert "Premium-эмодзи к отправке: <b>1</b>" in confirmation_text
    assert "Сущностей форматирования: <b>5</b>" in confirmation_text
    assert button_texts(confirmation.reply_markup) == ["✅ Опубликовать", "❌ Отмена"]
    assert button_callbacks(confirmation.reply_markup) == {
        "✅ Опубликовать": PublishCB(action="confirm", template_id=1).pack(),
        "❌ Отмена": PublishCB(action="cancel", template_id=1).pack(),
    }
    assert h.sends(TEST_CHANNEL_ID) == []
    assert await h.publication_rows() == []
    assert await h.fsm_state() == PremiumTestStates.confirming.state

    # Явное подтверждение — сообщение уходит в TEST_CHANNEL_ID.
    await confirm_publish(h)

    channel_calls = h.sends(TEST_CHANNEL_ID)
    assert len(channel_calls) == 1
    sent = channel_calls[0]
    assert sent.chat_id == TEST_CHANNEL_ID
    assert sent.text == MIXED_TEXT
    sent_entities = list(sent.entities or [])
    sent_custom = [entity for entity in sent_entities if entity.type == "custom_emoji"]
    assert len(sent_custom) == 1
    assert sent_custom[0].custom_emoji_id == BOLD_ID
    assert {entity.type for entity in sent_entities} == {
        "bold",
        "underline",
        "italic",
        "blockquote",
        "text_link",
        "custom_emoji",
    }

    channel_messages = h.session.sent_messages_to(TEST_CHANNEL_ID)
    assert len(channel_messages) == 1
    channel_message_id = channel_messages[0].message_id

    result = h.last_send(ADMIN_ID)
    result_text = result.text or ""
    assert result.parse_mode == "HTML"
    assert "📤 <b>Результат публикации</b>" in result_text
    assert "Шаблон: <b>#1</b>" in result_text
    assert "Способ: <b>Telegram Bot API</b>" in result_text
    assert f"Канал: <code>{TEST_CHANNEL_ID}</code>" in result_text
    assert f"ID сообщения: <code>{channel_message_id}</code>" in result_text
    assert "📨 Отправка: ✅ Telegram принял сообщение" in result_text
    assert "✅ <b>Проверка пройдена</b>" in result_text
    assert "• Текст совпадает с исходным." in result_text
    assert "• Premium-эмодзи сохранены: 1 из 1." in result_text
    assert "• Форматирование сохранено: 5 из 5 сущностей." in result_text
    assert f"• ID: <code>{BOLD_ID}</code>" in result_text
    assert "Попытка записана в SQLite (запись #1)." in result_text
    assert "не пройдена" not in result_text
    assert button_texts(result.reply_markup) == ["🎨 К шаблонам", "⬅️ В главное меню"]

    rows = await h.publication_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["template_id"] == 1
    assert row["method"] == "bot_api"
    assert row["channel_id"] == str(TEST_CHANNEL_ID)
    assert row["sent"] == 1
    assert row["verified"] == 1
    assert row["message_id"] == channel_message_id
    assert row["expected_custom_emoji_ids"] == f'["{BOLD_ID}"]'
    assert row["actual_custom_emoji_ids"] == f'["{BOLD_ID}"]'
    assert row["expected_formatting_count"] == 5
    assert row["actual_formatting_count"] == 5
    assert row["error"] is None
    assert "Проверка пройдена" in (row["details"] or "")
    assert await h.fsm_state() is None

    # Повторное нажатие «Опубликовать» не создаёт дубль.
    await confirm_publish(h)
    assert h.last_answer().text == STALE_SESSION_TEXT
    assert h.last_answer().show_alert is True
    assert len(h.sends(TEST_CHANNEL_ID)) == 1
    assert len(await h.publication_rows()) == 1


async def test_bot_api_channel_without_custom_emoji_is_reported_honestly(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database, strip_custom_emoji_in_channels=True)
    await goto_confirming(h, "bot_api")

    await confirm_publish(h)

    channel_calls = h.sends(TEST_CHANNEL_ID)
    assert len(channel_calls) == 1
    # Публикатор не подменял Premium-эмодзи заранее: в запросе была сущность custom_emoji.
    request_entities = list(channel_calls[0].entities or [])
    assert any(
        entity.type == "custom_emoji" and entity.custom_emoji_id == BOLD_ID
        for entity in request_entities
    )

    result_text = h.last_text(ADMIN_ID)
    assert "📨 Отправка: ✅ Telegram принял сообщение" in result_text
    assert "❌ <b>Проверка не пройдена</b>" in result_text
    assert "✅ Текст: совпадает." in result_text
    assert "❌ Premium-эмодзи: ожидалось 1, получено 0." in result_text
    assert "✅ Форматирование: ожидалось 5, получено 5." in result_text
    assert f"Ожидались ID: <code>{BOLD_ID}</code>" in result_text
    assert "Получено custom_emoji-сущностей: <b>0</b>." in result_text
    assert "Premium-эмодзи не сохранились" in result_text
    assert "заменены обычными" in result_text
    assert "Для каналов Bot API обычно не сохраняет custom emoji" in result_text
    assert "Проверка пройдена" not in result_text
    assert "сохранены: 1 из 1" not in result_text

    rows = await h.publication_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["sent"] == 1
    assert row["verified"] == 0
    assert row["message_id"] is not None
    assert row["actual_custom_emoji_ids"] == "[]"
    assert row["expected_custom_emoji_ids"] == f'["{BOLD_ID}"]'
    assert row["actual_formatting_count"] == 5
    assert "Premium-эмодзи не сохранились" in (row["details"] or "")
    assert await h.fsm_state() is None


async def test_bot_api_channel_error_is_shown_in_result(settings_factory, database) -> None:
    error = TelegramBadRequest(
        SendMessage(chat_id=TEST_CHANNEL_ID, text="x"),
        "Bad Request: chat not found",
    )
    h = await build_harness(settings_factory, database, channel_error=error)
    await goto_confirming(h, "bot_api")

    await confirm_publish(h)

    result_text = h.last_text(ADMIN_ID)
    assert "❌ <b>Сообщение не опубликовано</b>" in result_text
    assert "Тестовый канал не найден или бот не добавлен в него." in result_text
    assert "TEST_CHANNEL_ID" in result_text
    assert "Bad Request: chat not found" in result_text
    assert "❌ <b>Проверка не пройдена</b>" not in result_text
    assert "ID сообщения:" not in result_text
    assert "Попытка записана в SQLite (запись #1)." in result_text

    rows = await h.publication_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["sent"] == 0
    assert row["verified"] == 0
    assert row["message_id"] is None
    assert row["actual_custom_emoji_ids"] == "[]"
    assert row["actual_formatting_count"] == 0
    assert "Тестовый канал не найден" in (row["error"] or "")
    assert await h.fsm_state() is None


# --- Публикация через Telethon ---------------------------------------------


async def test_full_telethon_flow_verifies_and_records(settings_factory, database) -> None:
    client = FakeTelethonClient()
    h = await build_harness(
        settings_factory, database, with_telethon=True, telethon_client=client
    )
    await goto_choosing_method(h)
    assert h.sends(TEST_CHANNEL_ID) == []

    await h.click(
        ADMIN_ID,
        PublishCB(action="method", method="telethon", template_id=1).pack(),
        message_id=11,
    )
    confirmation_text = h.last_text(ADMIN_ID)
    assert "Способ: <b>Telethon (Premium-аккаунт)</b>" in confirmation_text
    assert client.send_calls == []

    await confirm_publish(h)

    # Bot API в канал не отправлял.
    assert h.sends(TEST_CHANNEL_ID) == []
    assert len(client.send_calls) == 1
    call = client.send_calls[0]
    assert call["entity"].channel_id == TEST_CHANNEL_ID
    assert call["text"] == MIXED_TEXT
    assert call["parse_mode"] is None
    assert call["link_preview"] is False
    assert len(client.get_messages_calls) == 1
    assert client.get_messages_calls[0][1] == 777
    assert client.connected is False
    assert client.disconnect_count == 1

    result_text = h.last_text(ADMIN_ID)
    assert "📤 <b>Результат публикации</b>" in result_text
    assert "Способ: <b>Telethon (Premium-аккаунт)</b>" in result_text
    assert f"Канал: <code>{TEST_CHANNEL_ID}</code>" in result_text
    assert "ID сообщения: <code>777</code>" in result_text
    assert "✅ <b>Проверка пройдена</b>" in result_text
    assert "• Premium-эмодзи сохранены: 1 из 1." in result_text
    assert "• Форматирование сохранено: 5 из 5 сущностей." in result_text
    assert "Попытка записана в SQLite (запись #1)." in result_text

    rows = await h.publication_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["method"] == "telethon"
    assert row["channel_id"] == str(TEST_CHANNEL_ID)
    assert row["sent"] == 1
    assert row["verified"] == 1
    assert row["message_id"] == 777
    assert row["actual_custom_emoji_ids"] == f'["{BOLD_ID}"]'
    assert row["actual_formatting_count"] == 5


async def test_telethon_flow_without_credentials_reports_error(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await goto_confirming(h, "telethon")

    await confirm_publish(h)

    result_text = h.last_text(ADMIN_ID)
    assert "Способ: <b>Telethon (Premium-аккаунт)</b>" in result_text
    assert "❌ <b>Сообщение не опубликовано</b>" in result_text
    assert "Telethon не настроен" in result_text
    assert "API_ID и API_HASH" in result_text
    assert "Попытка записана в SQLite (запись #1)." in result_text
    assert h.sends(TEST_CHANNEL_ID) == []

    rows = await h.publication_rows()
    assert len(rows) == 1
    assert rows[0]["method"] == "telethon"
    assert rows[0]["sent"] == 0
    assert rows[0]["verified"] == 0
    assert "Telethon не настроен" in (rows[0]["error"] or "")


async def test_telethon_flow_without_premium_account_reports_error(
    settings_factory, database
) -> None:
    client = FakeTelethonClient(premium=False)
    h = await build_harness(
        settings_factory, database, with_telethon=True, telethon_client=client
    )
    await goto_confirming(h, "telethon")

    await confirm_publish(h)

    result_text = h.last_text(ADMIN_ID)
    assert "❌ <b>Сообщение не опубликовано</b>" in result_text
    assert "Telegram Premium" in result_text
    assert "публикация не выполнялась" in result_text
    assert h.sends(TEST_CHANNEL_ID) == []
    assert client.send_calls == []
    assert client.connected is False

    rows = await h.publication_rows()
    assert len(rows) == 1
    assert rows[0]["sent"] == 0
    assert rows[0]["verified"] == 0
    assert "Telegram Premium" in (rows[0]["error"] or "")


async def test_telethon_flow_detects_lost_premium_emoji(settings_factory, database) -> None:
    client = FakeTelethonClient(strip_custom_emoji_on_send=True)
    h = await build_harness(
        settings_factory, database, with_telethon=True, telethon_client=client
    )
    await goto_confirming(h, "telethon")

    await confirm_publish(h)

    result_text = h.last_text(ADMIN_ID)
    assert "❌ <b>Проверка не пройдена</b>" in result_text
    assert "❌ Premium-эмодзи: ожидалось 1, получено 0." in result_text
    assert "✅ Форматирование: ожидалось 5, получено 5." in result_text
    assert "Premium-эмодзи не сохранились" in result_text
    assert "Проверка пройдена" not in result_text

    rows = await h.publication_rows()
    assert len(rows) == 1
    assert rows[0]["sent"] == 1
    assert rows[0]["verified"] == 0
    assert rows[0]["actual_custom_emoji_ids"] == "[]"


# --- Шаблоны ----------------------------------------------------------------


async def test_templates_list_empty(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)

    await h.click(ADMIN_ID, MenuCB(action="templates").pack(), message_id=10)

    edit = h.last_edit()
    assert edit.text == format_template_list([], h.settings.timezone)
    assert "Сохранённых шаблонов пока нет" in (edit.text or "")
    assert button_texts(edit.reply_markup) == ["⬅️ В главное меню"]
    assert await h.fsm_state() is None


async def test_templates_list_and_view_publish_selected_template(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await goto_choosing_method(h)

    await h.click(ADMIN_ID, MenuCB(action="templates").pack(), message_id=30)

    list_edit = h.last_edit()
    list_text = list_edit.text or ""
    assert "🎨 <b>Тест шаблона</b>" in list_text
    assert "<b>#1</b>" in list_text
    assert "Premium-эмодзи: 1" in list_text
    assert "всего сущностей: 6" in list_text
    buttons = button_texts(list_edit.reply_markup)
    assert len(buttons) == 2
    assert buttons[0].startswith("#1 · ")
    assert "💎 1" in buttons[0]
    assert buttons[1] == "⬅️ В главное меню"
    assert button_callbacks(list_edit.reply_markup)[buttons[0]] == TemplateCB(
        action="view", template_id=1
    ).pack()
    assert await h.fsm_state() is None

    sends_before_view = len(h.sends(ADMIN_ID))
    await h.click(
        ADMIN_ID,
        TemplateCB(action="view", template_id=1).pack(),
        message_id=31,
    )
    admin_sends = h.sends(ADMIN_ID)
    assert len(admin_sends) == sends_before_view + 2
    assert admin_sends[-2].text == MIXED_TEXT  # нативное превью
    card = admin_sends[-1]
    assert "💎 <b>Предпросмотр шаблона #1</b>" in (card.text or "")
    assert button_texts(card.reply_markup)[0] == "🤖 Опубликовать через Bot API"
    assert await h.fsm_state() == PremiumTestStates.choosing_method.state

    # Публикация из карточки, открытой через список шаблонов.
    await h.click(
        ADMIN_ID,
        PublishCB(action="method", method="bot_api", template_id=1).pack(),
        message_id=32,
    )
    assert "⚠️ <b>Подтверждение публикации</b>" in h.last_text(ADMIN_ID)
    await confirm_publish(h)
    assert len(h.sends(TEST_CHANNEL_ID)) == 1
    assert "✅ <b>Проверка пройдена</b>" in h.last_text(ADMIN_ID)
    rows = await h.publication_rows()
    assert len(rows) == 1
    assert rows[0]["template_id"] == 1


async def test_template_view_not_found_and_corrupted(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)

    await h.click(ADMIN_ID, TemplateCB(action="view", template_id=42).pack(), message_id=10)
    assert h.last_answer().text == "Шаблон не найден (возможно, база данных была очищена)."
    assert h.last_answer().show_alert is True
    assert h.sends(ADMIN_ID) == []
    assert await h.fsm_state() is None

    template = await h.app.templates.save(
        name="Повреждённый",
        message=FormattedMessage(text="🏆", entities=()),
        created_by=ADMIN_ID,
    )
    # Портим сохранённый JSON напрямую в SQLite.
    await database.execute(
        "UPDATE templates SET entities_json = ? WHERE id = ?", ("[oops", template.id)
    )

    with pytest.raises(TemplateDataError):
        await h.app.templates.get(template.id)

    await h.click(
        ADMIN_ID,
        TemplateCB(action="view", template_id=template.id).pack(),
        message_id=11,
    )
    assert h.last_answer().text == "Шаблон повреждён в базе данных и не может быть использован."
    assert h.last_answer().show_alert is True
    assert h.sends(ADMIN_ID) == []
    assert await h.fsm_state() is None


# --- Отмена, устаревшие callback-и, защита от дублей ------------------------


async def test_cancel_from_waiting_state_clears_state_and_blocks_saving(
    settings_factory, database
) -> None:
    h = await build_harness(settings_factory, database)
    await goto_waiting_for_premium(h)

    await h.click(ADMIN_ID, PublishCB(action="cancel").pack(), message_id=10)

    edit = h.last_edit()
    assert edit.text == CANCELLED_TEXT
    assert button_texts(edit.reply_markup) == MAIN_MENU_BUTTONS
    assert h.last_answer().text == "Отменено"
    assert await h.fsm_state() is None

    calls_before = len(h.session.calls)
    await submit_premium_message(h)
    assert len(h.session.calls) == calls_before
    assert await h.template_count() == 0
    assert h.sends(TEST_CHANNEL_ID) == []


async def test_cancel_from_confirmation_prevents_publication(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await goto_confirming(h, "bot_api")

    await h.click(
        ADMIN_ID,
        PublishCB(action="cancel", template_id=1).pack(),
        message_id=12,
    )
    assert h.last_edit().text == CANCELLED_TEXT
    assert await h.fsm_state() is None

    await confirm_publish(h)
    assert h.last_answer().text == STALE_SESSION_TEXT
    assert h.last_answer().show_alert is True
    assert h.sends(TEST_CHANNEL_ID) == []
    assert await h.publication_rows() == []


async def test_cancel_command_clears_state(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await goto_waiting_for_premium(h)

    await h.send_text(ADMIN_ID, "/cancel", message_id=21)

    reply = h.last_text(ADMIN_ID)
    assert reply.startswith(CANCELLED_TEXT)
    assert "Нет активного сезона." in reply
    assert button_texts(h.last_send(ADMIN_ID).reply_markup) == MAIN_MENU_BUTTONS
    assert await h.fsm_state() is None

    calls_before = len(h.session.calls)
    await submit_premium_message(h)
    assert len(h.session.calls) == calls_before
    assert await h.template_count() == 0


async def test_method_callback_stale_unknown_and_wrong_template(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)

    # Без активного предпросмотра.
    await h.click(
        ADMIN_ID,
        PublishCB(action="method", method="bot_api", template_id=1).pack(),
        message_id=10,
    )
    assert h.last_answer().text == STALE_SESSION_TEXT
    assert h.last_answer().show_alert is True
    assert h.sends(ADMIN_ID) == []

    await goto_choosing_method(h)
    sends_before = len(h.sends(ADMIN_ID))

    # Неизвестный способ.
    await h.click(
        ADMIN_ID,
        PublishCB(action="method", method="carrier_pigeon", template_id=1).pack(),
        message_id=11,
    )
    assert h.last_answer().text == "Неизвестный способ публикации."
    assert h.last_answer().show_alert is True
    assert len(h.sends(ADMIN_ID)) == sends_before
    assert await h.fsm_state() == PremiumTestStates.choosing_method.state

    # Чужой template_id при активном состоянии для шаблона #1.
    await h.click(
        ADMIN_ID,
        PublishCB(action="method", method="bot_api", template_id=999).pack(),
        message_id=11,
    )
    assert h.last_answer().text == STALE_SESSION_TEXT
    assert h.last_answer().show_alert is True
    assert len(h.sends(ADMIN_ID)) == sends_before
    assert await h.fsm_state() == PremiumTestStates.choosing_method.state

    # После ошибок корректный выбор способа всё ещё работает.
    await h.click(
        ADMIN_ID,
        PublishCB(action="method", method="bot_api", template_id=1).pack(),
        message_id=11,
    )
    assert "⚠️ <b>Подтверждение публикации</b>" in h.last_text(ADMIN_ID)
    assert await h.fsm_state() == PremiumTestStates.confirming.state


async def test_confirm_without_confirmation_state_is_rejected(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await goto_choosing_method(h)

    await confirm_publish(h)

    assert h.last_answer().text == STALE_SESSION_TEXT
    assert h.last_answer().show_alert is True
    assert h.sends(TEST_CHANNEL_ID) == []
    assert await h.publication_rows() == []


async def test_stranger_cannot_use_stolen_confirm_callback(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)
    await goto_confirming(h, "bot_api")

    await h.click(
        STRANGER_ID,
        PublishCB(action="confirm", template_id=1).pack(),
        message_id=12,
    )
    assert h.last_answer().text == DENIED_CALLBACK
    assert h.last_answer().show_alert is True
    assert h.sends(TEST_CHANNEL_ID) == []
    assert await h.publication_rows() == []
    assert await h.fsm_state() == PremiumTestStates.confirming.state

    # Администратор по-прежнему может подтвердить публикацию.
    await confirm_publish(h)
    assert len(h.sends(TEST_CHANNEL_ID)) == 1
    rows = await h.publication_rows()
    assert len(rows) == 1 and rows[0]["verified"] == 1


async def test_open_handlers_recheck_admin_rights(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)

    assert _require_admin(ADMIN_ID, h.app) is None
    with pytest.raises(PermissionError):
        _require_admin(None, h.app)
    with pytest.raises(PermissionError):
        _require_admin(STRANGER_ID, h.app)


# --- Статус системы ---------------------------------------------------------


async def test_status_screen_shows_real_values_and_refreshes(settings_factory, database) -> None:
    h = await build_harness(settings_factory, database)

    await h.click(ADMIN_ID, MenuCB(action="status").pack(), message_id=10)

    edits = h.edits()
    assert len(edits) == 2
    assert edits[0].text == STATUS_LOADING_TEXT
    status_text = edits[1].text or ""
    assert "⚙️ <b>Статус системы</b>" in status_text
    assert "(Europe/Moscow)" in status_text
    assert "• Бот: ✅ @lt_league_test_bot (ID <code>999999</code>)" in status_text
    assert f"• Тестовый канал: <code>{TEST_CHANNEL_ID}</code> · LT League Test Channel" in status_text
    assert "• Доступ к каналу: ✅ доступен, бот — администратор канала" in status_text
    assert "• не настроен (API_ID и API_HASH не заданы)" in status_text
    assert "• Шаблонов: <b>0</b>" in status_text
    assert "• Попыток публикации: <b>0</b>, из них с успешной проверкой: <b>0</b>" in status_text
    assert button_texts(edits[1].reply_markup) == ["🔄 Обновить", "⬅️ В главное меню"]
    assert button_callbacks(edits[1].reply_markup)["🔄 Обновить"] == MenuCB(
        action="status_refresh"
    ).pack()

    # Счётчики меняются после реальной публикации.
    await goto_confirming(h, "bot_api")
    await confirm_publish(h)
    await h.click(ADMIN_ID, MenuCB(action="status_refresh").pack(), message_id=10)

    refreshed = h.last_edit().text or ""
    assert "• Шаблонов: <b>1</b>" in refreshed
    assert "• Попыток публикации: <b>1</b>, из них с успешной проверкой: <b>1</b>" in refreshed


async def test_status_shows_telethon_premium_session(settings_factory, database) -> None:
    client = FakeTelethonClient(premium=True, username="lt_admin")
    h = await build_harness(
        settings_factory, database, with_telethon=True, telethon_client=client
    )

    await h.click(ADMIN_ID, MenuCB(action="status").pack(), message_id=10)

    status_text = h.last_edit().text or ""
    assert "• авторизован (@lt_admin); Telegram Premium: да" in status_text
    assert client.disconnect_count == 1
    assert client.connected is False


async def test_status_shows_telethon_session_missing(settings_factory, database) -> None:
    client = FakeTelethonClient()
    h = await build_harness(
        settings_factory,
        database,
        with_telethon=True,
        telethon_client=client,
        create_session_file=False,
    )

    await h.click(ADMIN_ID, MenuCB(action="status").pack(), message_id=10)

    status_text = h.last_edit().text or ""
    assert "• сессия не найдена — выполните scripts/authorize_telethon.py" in status_text
    assert client.disconnect_count == 0
    assert not h.settings.session_path.exists()


async def test_status_reports_missing_channel_admin_rights(settings_factory, database) -> None:
    h = await build_harness(
        settings_factory,
        database,
        bot_channel_status="member",
        bot_can_post_messages=False,
    )

    await h.click(ADMIN_ID, MenuCB(action="status").pack(), message_id=10)

    status_text = h.last_edit().text or ""
    assert "• Доступ к каналу: ❌ бот не является администратором канала (статус: member)" in status_text

    h2 = await build_harness(
        settings_factory,
        database,
        bot_channel_status="administrator",
        bot_can_post_messages=False,
    )
    await h2.click(ADMIN_ID, MenuCB(action="status").pack(), message_id=10)
    status_text_2 = h2.last_edit().text or ""
    assert "бот — администратор канала, но без права публикации сообщений" in status_text_2


async def test_status_redacts_token_on_bot_api_failure(settings_factory, database) -> None:
    from tests.fakes import BOT_TOKEN

    def error() -> TelegramBadRequest:
        return TelegramBadRequest(
            SendMessage(chat_id=ADMIN_ID, text="x"),
            f"Bad Request: token {BOT_TOKEN} rejected",
        )

    h = await build_harness(
        settings_factory, database, get_me_error=error(), get_chat_error=error()
    )
    await h.click(ADMIN_ID, MenuCB(action="status").pack(), message_id=10)

    status_text = h.last_edit().text or ""
    assert "• Бот: ❌" in status_text
    assert "• Доступ к каналу: ❌" in status_text
    assert "token *** rejected" in status_text
    assert BOT_TOKEN not in status_text
    assert "AAFakeSecretTokenForTests" not in status_text
