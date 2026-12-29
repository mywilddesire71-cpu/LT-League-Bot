"""Административные обработчики: меню, тест Premium, тест шаблона, статус."""

from __future__ import annotations

import html
import logging
from contextlib import suppress
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from bot.callbacks import MenuCB, PublishCB, TemplateCB
from bot.context import AppContext
from bot.dashboard import checkin_status, current_fixtures
from bot.keyboards import (
    back_to_menu_keyboard,
    cancel_keyboard,
    confirm_keyboard,
    main_menu_keyboard,
    method_keyboard,
    result_keyboard,
    status_keyboard,
    templates_keyboard,
)
from bot.middlewares.admin import AdminOnlyMiddleware
from bot.preview import send_native_preview
from bot.texts import (
    CANCELLED_TEXT,
    STALE_SESSION_TEXT,
    STATUS_LOADING_TEXT,
    WAITING_PROMPT_TEXT,
    format_confirmation,
    format_preview_card,
    format_publish_result,
    format_status,
    format_template_list,
)
from config.logging import redact_secrets
from database.repositories import TemplateDataError, TemplateRecord
from publishers.base import METHOD_BOT_API, METHOD_TELETHON
from services.entities import EntityValidationError
from services.extraction import extract_from_aiogram_message
from services.publishing import TemplateNotFoundError
from services.system_status import collect_system_status

logger = logging.getLogger(__name__)


class PremiumTestStates(StatesGroup):
    waiting_for_message = State()
    choosing_method = State()
    confirming = State()


def _require_admin(user_id: int | None, app: AppContext) -> None:
    """Повторная проверка прав перед каждой защищённой операцией."""
    if user_id is None or user_id not in app.settings.admin_ids:
        raise PermissionError("Операция доступна только администраторам.")


def _chat_id(callback: CallbackQuery) -> int:
    if isinstance(callback.message, Message):
        return callback.message.chat.id
    return callback.from_user.id


async def _answer(
    callback: CallbackQuery,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    # Callback мог устареть (например, после долгой публикации) — это не критично.
    with suppress(TelegramBadRequest):
        await callback.answer(text=text, show_alert=show_alert)


async def _edit_or_send(
    callback: CallbackQuery,
    bot: Bot,
    text: str,
    reply_markup: InlineKeyboardMarkup | None,
) -> None:
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(
                text=text,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    await bot.send_message(
        chat_id=callback.from_user.id,
        text=text,
        reply_markup=reply_markup,
        parse_mode="HTML",
    )


async def _send_preview_flow(
    bot: Bot,
    chat_id: int,
    template: TemplateRecord,
    app: AppContext,
) -> None:
    preview = await send_native_preview(
        bot,
        chat_id,
        template.message,
        app.settings.secret_values(),
    )
    card = format_preview_card(
        template,
        timezone=app.settings.timezone,
        channel_id=str(app.routing.current.channel),
        native_warning=preview.warning,
    )
    await bot.send_message(
        chat_id=chat_id,
        text=card,
        reply_markup=method_keyboard(template.id),
        parse_mode="HTML",
    )


async def _dashboard(app: AppContext):
    season = await app.seasons.active()
    if season is None:
        return "<b>LT League</b>\nНет активного сезона.", main_menu_keyboard()
    number, nearest = await current_fixtures(app, season.id)
    lines = [f"<b>{html.escape(season.name)}</b>"]
    if number is not None:
        lines.append(f"Текущий тур · {number}")
    checkin_id = None
    if nearest:
        local = nearest.kickoff_at.astimezone(ZoneInfo(season.settings.timezone))
        lines.append(f"Ближайший матч · {local:%d.%m %H:%M}\n"
                     f"{html.escape(nearest.home_label)} — {html.escape(nearest.away_label)}")
        row = await checkin_status(app, nearest)
        if not row or row["state"] not in {"sent", "sending", "uncertain"}:
            checkin_id = nearest.id
    return "\n".join(lines), main_menu_keyboard(checkin_id)


def build_admin_router(admin_ids: frozenset[int]) -> Router:
    """Создаёт роутер с административными обработчиками и middleware."""
    router = Router(name="admin")
    middleware = AdminOnlyMiddleware(admin_ids)
    router.message.outer_middleware(middleware)
    router.callback_query.outer_middleware(middleware)

    @router.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext, app: AppContext) -> None:
        _require_admin(message.from_user.id if message.from_user else None, app)
        await state.clear()
        text, markup = await _dashboard(app)
        await message.answer(text, reply_markup=markup, parse_mode="HTML")

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext, app: AppContext) -> None:
        _require_admin(message.from_user.id if message.from_user else None, app)
        await state.clear()
        text, markup = await _dashboard(app)
        await message.answer(f"{CANCELLED_TEXT}\n\n{text}", reply_markup=markup, parse_mode="HTML")

    @router.message(PremiumTestStates.waiting_for_message)
    async def on_premium_message(
        message: Message,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(message.from_user.id if message.from_user else None, app)
        try:
            formatted = extract_from_aiogram_message(message)
        except EntityValidationError as exc:
            await message.answer(
                f"⚠️ {html.escape(str(exc))}\n\n"
                "Отправьте одно текстовое сообщение с Premium-эмодзи или нажмите «❌ Отмена».",
                parse_mode="HTML",
            )
            return

        if not formatted.custom_emoji_ids:
            await message.answer(
                "⚠️ В сообщении не найдено Premium-эмодзи (сущностей <code>custom_emoji</code>). "
                "Для теста Premium отправьте сообщение, в котором есть хотя бы один Premium-эмодзи. "
                "Шаблон не сохранён.",
                parse_mode="HTML",
            )
            return

        destination = app.routing.current
        local_dt = datetime.now(ZoneInfo(app.settings.timezone))
        name = f"Тест Premium · {local_dt:%d.%m.%Y %H:%M}"
        try:
            template = await app.templates.save(
                name=name,
                message=formatted,
                created_by=message.from_user.id,  # type: ignore[union-attr]
            )
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось сохранить шаблон в SQLite")
            await message.answer(
                "⚠️ Не удалось сохранить шаблон в SQLite. Сообщение не опубликовано; "
                "попробуйте ещё раз позже."
            )
            return

        if destination.scope:
            await app.db.execute("UPDATE templates SET channel_scope=? WHERE id=?", (destination.scope, template.id))
        await state.set_state(PremiumTestStates.choosing_method)
        await state.set_data({"template_id": template.id, "destination": destination.token})
        await _send_preview_flow(bot, message.chat.id, template, app)

    @router.callback_query(MenuCB.filter(F.action == "menu"))
    async def on_menu(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        text, markup = await _dashboard(app)
        await _edit_or_send(callback, bot, text, markup)

    @router.callback_query(MenuCB.filter(F.action == "premium"))
    async def on_premium_button(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.set_state(PremiumTestStates.waiting_for_message)
        await state.set_data({})
        await _answer(callback)
        await _edit_or_send(callback, bot, WAITING_PROMPT_TEXT, cancel_keyboard())

    @router.callback_query(MenuCB.filter(F.action == "templates"))
    async def on_templates(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        try:
            templates = await app.templates.list_recent(10)
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось получить список шаблонов")
            await _edit_or_send(
                callback,
                bot,
                "⚠️ Не удалось прочитать шаблоны из SQLite. Подробности в логах.",
                back_to_menu_keyboard(),
            )
            return
        await _edit_or_send(
            callback,
            bot,
            format_template_list(templates, app.settings.timezone),
            templates_keyboard(templates, app.settings.timezone),
        )

    async def show_status(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback)
        await _edit_or_send(callback, bot, STATUS_LOADING_TEXT, None)
        try:
            status = await collect_system_status(
                bot=bot,
                settings=app.settings,
                telethon=app.telethon_publisher,
                templates=app.templates,
                publications=app.publications,
                destination=app.routing.current.channel,
            )
            text = format_status(status)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Не удалось собрать статус системы")
            detail = redact_secrets(
                f"{type(exc).__name__}: {exc}", app.settings.secret_values()
            )
            text = "⚠️ Не удалось собрать статус системы: " + html.escape(detail)
        await _edit_or_send(callback, bot, text, status_keyboard())

    @router.callback_query(MenuCB.filter(F.action == "status"))
    async def on_status(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        await show_status(callback, state, app, bot)

    @router.callback_query(MenuCB.filter(F.action == "status_refresh"))
    async def on_status_refresh(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        await show_status(callback, state, app, bot)

    @router.callback_query(TemplateCB.filter(F.action == "view"))
    async def on_template_view(
        callback: CallbackQuery,
        callback_data: TemplateCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        try:
            template = await app.templates.get(callback_data.template_id)
        except TemplateDataError:
            await state.clear()
            await _answer(
                callback,
                "Шаблон повреждён в базе данных и не может быть использован.",
                show_alert=True,
            )
            return
        if template is None:
            await state.clear()
            await _answer(
                callback,
                "Шаблон не найден (возможно, база данных была очищена).",
                show_alert=True,
            )
            return
        await state.set_state(PremiumTestStates.choosing_method)
        await state.set_data({"template_id": template.id, "destination": app.routing.current.token})
        await _answer(callback)
        await _send_preview_flow(bot, _chat_id(callback), template, app)

    @router.callback_query(PublishCB.filter(F.action == "method"))
    async def on_method_chosen(
        callback: CallbackQuery,
        callback_data: PublishCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        method = callback_data.method
        if method not in (METHOD_BOT_API, METHOD_TELETHON):
            await _answer(callback, "Неизвестный способ публикации.", show_alert=True)
            return
        state_value = await state.get_state()
        data = await state.get_data()
        if (
            state_value != PremiumTestStates.choosing_method.state
            or data.get("template_id") != callback_data.template_id
            or data.get("destination") != app.routing.current.token
        ):
            await _answer(callback, STALE_SESSION_TEXT, show_alert=True)
            return
        try:
            template = await app.templates.get(callback_data.template_id)
        except TemplateDataError:
            await state.clear()
            await _answer(
                callback,
                "Шаблон повреждён в базе данных и не может быть использован.",
                show_alert=True,
            )
            return
        if template is None:
            await state.clear()
            await _answer(callback, "Шаблон не найден в базе данных.", show_alert=True)
            return

        await state.set_state(PremiumTestStates.confirming)
        await state.set_data({"template_id": template.id, "method": method, "destination": data["destination"]})
        await _answer(callback)
        await bot.send_message(
            chat_id=_chat_id(callback),
            text=format_confirmation(
                template,
                method=method,
                channel_id=str(app.routing.current.channel),
                timezone=app.settings.timezone,
            ),
            reply_markup=confirm_keyboard(template.id),
            parse_mode="HTML",
        )

    @router.callback_query(PublishCB.filter(F.action == "confirm"))
    async def on_confirm(
        callback: CallbackQuery,
        callback_data: PublishCB,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        state_value = await state.get_state()
        data = await state.get_data()
        template_id = data.get("template_id")
        method = data.get("method")
        if (
            state_value != PremiumTestStates.confirming.state
            or not isinstance(template_id, int)
            or template_id != callback_data.template_id
            or method not in (METHOD_BOT_API, METHOD_TELETHON)
        ):
            await _answer(callback, STALE_SESSION_TEXT, show_alert=True)
            return

        # Забираем подтверждение и очищаем состояние до отправки:
        # повторный клик по кнопке не приведёт к дублю публикации.
        await state.clear()
        await _answer(callback)
        chat_id = _chat_id(callback)
        try:
            report = await app.publishing.publish_template(template_id, method, bot, expected=data["destination"])
        except TemplateNotFoundError:
            await bot.send_message(
                chat_id=chat_id,
                text="⚠️ Шаблон не найден в базе данных. Публикация не выполнялась.",
                reply_markup=back_to_menu_keyboard(),
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Непредвиденная ошибка подтверждённой публикации")
            detail = redact_secrets(
                f"{type(exc).__name__}: {exc}", app.settings.secret_values()
            )
            await bot.send_message(
                chat_id=chat_id,
                text="⚠️ Не удалось выполнить публикацию: " + html.escape(detail),
                reply_markup=back_to_menu_keyboard(),
            )
            return
        await bot.send_message(
            chat_id=chat_id,
            text=format_publish_result(report),
            reply_markup=result_keyboard(),
            parse_mode="HTML",
        )

    @router.callback_query(PublishCB.filter(F.action == "cancel"))
    async def on_cancel(
        callback: CallbackQuery,
        state: FSMContext,
        app: AppContext,
        bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        await _answer(callback, "Отменено")
        await _edit_or_send(callback, bot, CANCELLED_TEXT, main_menu_keyboard())

    return router
