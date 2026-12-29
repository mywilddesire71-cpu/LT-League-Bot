"""Проверка прав администратора для всех сообщений и callback-запросов."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message, TelegramObject

from bot.texts import DENIED_CALLBACK, DENIED_MESSAGE

logger = logging.getLogger(__name__)


def _is_start_command(text: str | None) -> bool:
    if not text:
        return False
    first_token = text.strip().split(maxsplit=1)[0] if text.strip() else ""
    return first_token == "/start" or first_token.startswith("/start@")


class AdminOnlyMiddleware(BaseMiddleware):
    """Не пропускает не-администраторов к обработчикам панели."""

    def __init__(self, admin_ids: frozenset[int] | set[int]) -> None:
        self._admin_ids = frozenset(admin_ids)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        user_id = getattr(user, "id", None)
        if user_id is not None and user_id in self._admin_ids:
            data["is_admin"] = True
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            logger.info("Отказ в административном callback пользователю %s", user_id)
            with suppress(TelegramAPIError):
                await event.answer(DENIED_CALLBACK, show_alert=True)
            return None

        if isinstance(event, Message):
            logger.info("Отказ в административной команде пользователю %s", user_id)
            # Отвечаем только на /start, остальные сообщения обычных пользователей игнорируем.
            if _is_start_command(event.text):
                with suppress(TelegramAPIError):
                    await event.answer(DENIED_MESSAGE)
        return None
