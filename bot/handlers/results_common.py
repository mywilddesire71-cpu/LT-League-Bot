"""Общие помощники inline-интерфейса Phase 04 (результаты, таблица, плей-офф)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import asynccontextmanager
from typing import Any

from aiogram import Bot
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot import results_texts as texts
from bot.context import AppContext
from bot.handlers.admin import _answer, _edit_or_send
from config.logging import redact_secrets
from database.league_repositories import LeagueDataError
from services.entities import CUSTOM_EMOJI, FormattedMessage
from services.results_logic import ResultDraftError

logger = logging.getLogger(__name__)

EXPECTED_ERRORS = (LeagueDataError, ResultDraftError, ValueError)


def chat_id(callback: CallbackQuery) -> int:
    if isinstance(callback.message, Message):
        return callback.message.chat.id
    return callback.from_user.id


def premium_count(message: FormattedMessage) -> int:
    return len(message.custom_emoji_ids)


def formatting_count(message: FormattedMessage) -> int:
    return sum(1 for item in message.entities if item.type != CUSTOM_EMOJI)


def back_keyboard(callback_data: str, *, label: str = "⬅️ Назад") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=label, callback_data=callback_data))
    return builder.as_markup()


def pages_count(total: int, per_page: int) -> int:
    return max(1, (max(0, int(total)) + max(1, per_page) - 1) // max(1, per_page))


def slice_page(items: Sequence[Any], page: int, per_page: int) -> tuple[list[Any], int, int]:
    pages = pages_count(len(items), per_page)
    current = max(1, min(int(page or 1), pages))
    start = (current - 1) * per_page
    return list(items[start : start + per_page]), current, pages


def short(text: str, limit: int = 180) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


async def show(
    callback: CallbackQuery,
    bot: Bot,
    text: str,
    reply_markup: InlineKeyboardMarkup | None,
    *,
    toast: str | None = None,
) -> None:
    """Отвечает на callback (при необходимости тостом) и обновляет сообщение."""
    await _answer(callback, toast)
    await _edit_or_send(callback, bot, text, reply_markup)


@asynccontextmanager
async def safe_callback(
    callback: CallbackQuery,
    bot: Bot,
    app: AppContext,
    *,
    back_markup: InlineKeyboardMarkup | None = None,
):
    """Ловит ожидаемые и неожиданные ошибки, не роняя обработчик.

    Понятные доменные ошибки показываются администратору как есть (после
    HTML-экранирования); неожиданные — логируются, а в сообщение попадает
    только очищенная от секретов краткая информация.
    """
    try:
        yield
    except PermissionError:
        await _answer(callback, "Недостаточно прав для этой операции.", show_alert=True)
    except EXPECTED_ERRORS as exc:
        message = str(exc).strip() or "Операция не выполнена."
        await _answer(callback, short(message), show_alert=True)
        try:
            await _edit_or_send(
                callback, bot, texts.format_operation_error(message), back_markup
            )
        except Exception:  # noqa: BLE001 - ошибка интерфейса не должна ронять бота
            logger.exception("Не удалось показать сообщение об ошибке операции")
    except Exception as exc:  # noqa: BLE001 - защита обработчика от падения
        logger.exception("Непредвиденная ошибка в интерфейсе Phase 04")
        detail = redact_secrets(
            f"{type(exc).__name__}: {exc}", app.settings.secret_values()
        )
        await _answer(
            callback,
            "Операция не выполнена. Подробности в сообщении.",
            show_alert=True,
        )
        try:
            await _edit_or_send(
                callback, bot, texts.format_operation_error(detail), back_markup
            )
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось показать сообщение о непредвиденной ошибке")
