"""Фейковая сессия Bot API и построители Update для тестов обработчиков.

Фейковая сессия подменяет только транспорт HTTP: обработчики, фильтры,
middleware, FSM, SQLite и проверка сущностей работают по-настоящему.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage, TelegramMethod
from aiogram.types import (
    CallbackQuery,
    Chat,
    Message,
    MessageEntity,
    Update,
    User,
)

ADMIN_ID = 111111
STRANGER_ID = 222222
TEST_CHANNEL_ID = -1001234567890
BOT_TOKEN = "123456789:AAFakeSecretTokenForTests_abcdefghijklmnop"
API_HASH = "0123456789abcdef0123456789abcdef"

MIXED_TEXT = "😀 Привет, мир!\n🏆 Гол: курсив\nЦитата\nСсылка"
BOLD_ID = "5368324170671202286"


def utf16_offset(text: str, py_index: int) -> int:
    return len(text[:py_index].encode("utf-16-le")) // 2


def make_entity(
    text: str,
    substring: str,
    entity_type: str,
    *,
    occurrence: int = 0,
    **extra: Any,
) -> MessageEntity:
    start = -1
    search_from = 0
    for _ in range(occurrence + 1):
        start = text.index(substring, search_from)
        search_from = start + len(substring)
    end = start + len(substring)
    offset = utf16_offset(text, start)
    length = utf16_offset(text, end) - offset
    return MessageEntity(type=entity_type, offset=offset, length=length, **extra)


def mixed_entities(text: str = MIXED_TEXT) -> list[MessageEntity]:
    """Сущности для MIXED_TEXT: обычный эмодзи 😀 (суррогатная пара), Premium 🏆, форматы."""
    return [
        make_entity(text, "мир", "bold"),
        make_entity(text, "Гол", "underline"),
        make_entity(text, "курсив", "italic"),
        make_entity(text, "Цитата", "blockquote"),
        make_entity(text, "Ссылка", "text_link", url="https://example.com/lt"),
        make_entity(text, "🏆", "custom_emoji", custom_emoji_id=BOLD_ID),
    ]


def make_bot(session: FakeSession | None = None) -> Bot:
    return Bot(token=BOT_TOKEN, session=session or FakeSession())


def make_user(user_id: int, first_name: str = "Пользователь") -> User:
    return User(id=user_id, is_bot=False, first_name=first_name)


def make_private_message(
    *,
    user_id: int,
    text: str,
    entities: list[MessageEntity] | None = None,
    message_id: int = 1,
) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(UTC),
        chat=Chat(id=user_id, type="private"),
        from_user=make_user(user_id),
        text=text,
        entities=entities,
    )


def make_message_update(
    update_id: int,
    *,
    user_id: int,
    text: str,
    entities: list[MessageEntity] | None = None,
    message_id: int = 1,
) -> Update:
    return Update(
        update_id=update_id,
        message=make_private_message(
            user_id=user_id,
            text=text,
            entities=entities,
            message_id=message_id,
        ),
    )


def make_callback_update(
    update_id: int,
    *,
    user_id: int,
    data: str,
    message: Message | None,
) -> Update:
    callback = CallbackQuery(
        id=str(update_id),
        from_user=make_user(user_id),
        chat_instance="lt-league-test-chat-instance",
        data=data,
        message=message,
    )
    return Update(update_id=update_id, callback_query=callback)


@dataclass
class FakeSession(BaseSession):
    """Управляемая замена HTTP-сессии aiogram."""

    calls: list[TelegramMethod[Any]] = field(default_factory=list)
    sent_messages: list[Message] = field(default_factory=list)
    strip_custom_emoji_in_channels: bool = False
    strip_custom_emoji_everywhere: bool = False
    channel_error: Exception | None = None
    request_error: Exception | None = None
    fail_send_with_custom_emoji: Exception | None = None
    get_me_error: Exception | None = None
    get_chat_error: Exception | None = None
    bot_user: User = field(
        default_factory=lambda: User(
            id=999999,
            is_bot=True,
            first_name="LT League Bot",
            username="lt_league_test_bot",
        )
    )
    bot_channel_status: str = "administrator"
    bot_can_post_messages: bool = True
    _next_id: int = 5000

    def __post_init__(self) -> None:
        super().__init__()

    async def close(self) -> None:
        return None

    async def stream_content(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        if False:  # pragma: no cover - пустой асинхронный генератор
            yield b""

    def _new_message_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _handle_send_message(self, method: SendMessage) -> Message:
        chat_id = method.chat_id
        is_channel = isinstance(chat_id, int) and chat_id < 0
        if is_channel and self.channel_error is not None:
            raise self.channel_error
        entities = list(method.entities or [])
        if self.fail_send_with_custom_emoji is not None and any(
            entity.type == "custom_emoji" for entity in entities
        ):
            raise self.fail_send_with_custom_emoji
        if self.strip_custom_emoji_in_channels and is_channel:
            entities = [entity for entity in entities if entity.type != "custom_emoji"]
        if self.strip_custom_emoji_everywhere:
            entities = [entity for entity in entities if entity.type != "custom_emoji"]
        chat = Chat(id=int(chat_id), type="channel" if is_channel else "private")
        message = Message(
            message_id=self._new_message_id(),
            date=datetime.now(UTC),
            chat=chat,
            text=method.text,
            entities=entities or None,
        )
        self.sent_messages.append(message)
        return message

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,
    ) -> Any:
        self.calls.append(method)
        if self.request_error is not None:
            raise self.request_error
        name = type(method).__name__
        if name == "SendMessage":
            return self._handle_send_message(method)
        if name == "SendDocument":
            return Message(
                message_id=self._new_message_id(), date=datetime.now(UTC),
                chat=Chat(id=method.chat_id, type="private"), caption=method.caption,
            )
        if name == "SendPhoto":
            return Message(
                message_id=self._new_message_id(), date=datetime.now(UTC),
                chat=Chat(id=method.chat_id, type="private"),
                caption=method.caption, caption_entities=method.caption_entities,
            )
        if name == "GetCustomEmojiStickers":
            return []
        if name == "GetMe":
            if self.get_me_error is not None:
                raise self.get_me_error
            return self.bot_user
        if name == "GetChat":
            if self.get_chat_error is not None:
                raise self.get_chat_error
            return SimpleNamespace(
                id=getattr(method, "chat_id", None),
                type="channel",
                title="LT League Test Channel",
            )
        if name == "GetChatMember":
            return SimpleNamespace(
                status=self.bot_channel_status,
                can_post_messages=self.bot_can_post_messages,
            )
        if name in {"AnswerCallbackQuery", "EditMessageText", "SetMyCommands", "DeleteWebhook"}:
            return True
        raise AssertionError(f"FakeSession не ожидала метод {name}")

    # Удобные методы для проверок в тестах.
    def send_message_calls(self, chat_id: int | None = None) -> list[SendMessage]:
        result: list[SendMessage] = []
        for call in self.calls:
            if isinstance(call, SendMessage) and (chat_id is None or call.chat_id == chat_id):
                result.append(call)
        return result

    def callback_answers(self) -> list[Any]:
        from aiogram.methods import AnswerCallbackQuery

        return [call for call in self.calls if isinstance(call, AnswerCallbackQuery)]

    def sent_messages_to(self, chat_id: int) -> list[Message]:
        return [message for message in self.sent_messages if message.chat.id == chat_id]

    async def maybe_await(self, value: Any) -> Any:
        if inspect.isawaitable(value):
            return await value
        return value


class FakeTelethonClient:
    """Фейковый TelegramClient для проверки Telethon-публикатора без сети.

    Импортирует только используемые интерфейсы TelegramClient: connect,
    disconnect, is_user_authorized, get_me, get_input_entity, get_dialogs,
    send_message, get_messages.
    """

    def __init__(
        self,
        *,
        authorized: bool = True,
        premium: bool = True,
        username: str | None = "lt_premium_admin",
        user_id: int = 4242,
        resolve_channel_after_dialogs: bool = False,
        resolve_channel_error: Exception | None = None,
        send_error: Exception | None = None,
        sent_id: int | None = 777,
        strip_custom_emoji_on_send: bool = False,
        add_extra_readback: bool = False,
        get_messages_mode: str = "auto",
        get_messages_error: Exception | None = None,
        readback_text: str | None = None,
        connect_error: Exception | None = None,
    ) -> None:
        self.authorized = authorized
        self.premium = premium
        self.username = username
        self.user_id = user_id
        self.resolve_channel_after_dialogs = resolve_channel_after_dialogs
        self.resolve_channel_error = resolve_channel_error
        self.send_error = send_error
        self.sent_id = sent_id
        self.strip_custom_emoji_on_send = strip_custom_emoji_on_send
        self.add_extra_readback = add_extra_readback
        self.get_messages_mode = get_messages_mode
        self.get_messages_error = get_messages_error
        self.readback_text = readback_text
        self.connect_error = connect_error

        self.connected = False
        self.disconnect_count = 0
        self.get_dialogs_calls = 0
        self.send_calls: list[dict[str, Any]] = []
        self.get_messages_calls: list[tuple[Any, Any]] = []
        self.get_input_entity_calls: list[Any] = []
        self._stored_text: str | None = None
        self._stored_entities: list[Any] = []

    async def connect(self) -> None:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False
        self.disconnect_count += 1

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def get_me(self) -> Any:
        if not self.authorized:
            return None
        return SimpleNamespace(
            id=self.user_id,
            username=self.username,
            premium=self.premium,
        )

    async def get_input_entity(self, channel_id: Any) -> Any:
        self.get_input_entity_calls.append(channel_id)
        if self.resolve_channel_error is not None:
            raise self.resolve_channel_error
        if self.resolve_channel_after_dialogs and self.get_dialogs_calls == 0:
            raise ValueError(f"Cannot find any entity corresponding to {channel_id!r}")
        return SimpleNamespace(channel_id=channel_id, kind="resolved_input_entity")

    async def get_dialogs(self, limit: Any = None) -> list[Any]:
        self.get_dialogs_calls += 1
        return []

    async def send_message(
        self,
        entity: Any,
        text: str,
        *,
        formatting_entities: Any = None,
        link_preview: Any = None,
        parse_mode: Any = None,
    ) -> Any:
        from telethon.tl import types as tl

        entities = list(formatting_entities or [])
        self.send_calls.append(
            {
                "entity": entity,
                "text": text,
                "formatting_entities": entities,
                "link_preview": link_preview,
                "parse_mode": parse_mode,
            }
        )
        if self.send_error is not None:
            raise self.send_error
        if self.strip_custom_emoji_on_send:
            entities = [e for e in entities if not isinstance(e, tl.MessageEntityCustomEmoji)]
        self._stored_text = text
        self._stored_entities = entities
        if self.sent_id is None:
            return SimpleNamespace(id=None)
        return SimpleNamespace(id=self.sent_id)

    async def upload_file(self, content: bytes, *, file_name: str) -> Any:
        from telethon.tl.types import InputFile

        self.uploaded_banner = content
        return InputFile(42, 1, file_name, "test")

    async def send_file(self, entity: Any, media: Any, *, caption: str, **kwargs: Any) -> Any:
        result = await self.send_message(entity, caption, **kwargs)
        self.send_calls[-1]["media"] = media
        return result

    async def get_messages(self, entity: Any, ids: Any = None) -> Any:
        from telethon.tl import types as tl

        self.get_messages_calls.append((entity, ids))
        if self.get_messages_mode == "error":
            assert self.get_messages_error is not None
            raise self.get_messages_error
        if self.get_messages_mode == "none":
            return None
        if self.get_messages_mode == "list_none":
            return []
        entities = list(self._stored_entities)
        if self.add_extra_readback:
            entities.append(tl.MessageEntityUrl(0, 1))
            entities.append(tl.MessageEntityMention(0, 1))
        return SimpleNamespace(
            id=ids,
            message=self._stored_text if self.readback_text is None else self.readback_text,
            entities=entities,
        )
