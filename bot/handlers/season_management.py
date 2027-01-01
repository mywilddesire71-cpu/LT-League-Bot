"""Season labels, visibility and two-step deletion in the admin panel."""

import sqlite3
from dataclasses import asdict
from html import escape
from secrets import token_hex
from time import monotonic

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import SeasonCB
from bot.context import AppContext
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from bot.handlers.season_ui import _show_season
from database.league_repositories import LeagueDataError, SeasonDeletion


class SeasonManagement(StatesGroup):
    rename = State()
    deleting = State()


def _deletion_text(summary: SeasonDeletion, *, final: bool) -> str:
    title = "Окончательное подтверждение" if final else "Удаление сезона"
    return (
        f"<b>{title} · {escape(summary.name)}</b>\n\n"
        f"Матчи · {summary.matches}\nРезультаты · {summary.results}\n"
        f"Оценки игроков · {summary.ratings}\nСохранённые назначения наград · {summary.awards}\n"
        f"Задачи к отмене · {summary.jobs}\n\n"
        "Перед удалением бот сохранит резервную копию SQLite. "
        "Опубликованные сообщения Telegram останутся в канале."
    )


def _deletion_keyboard(season_id: int, step: str, token: str, label: str):
    builder = InlineKeyboardBuilder()
    builder.button(text=label, callback_data=SeasonCB(action=step, season_id=season_id, value=token))
    builder.button(text="Отмена", callback_data=SeasonCB(action="view", season_id=season_id))
    return builder.adjust(1).as_markup()


def register_season_management(router: Router) -> None:
    @router.callback_query(SeasonCB.filter(F.action.in_({"rename", "hide", "restore_visibility"})))
    async def manage(
        callback: CallbackQuery, callback_data: SeasonCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        await state.clear()
        key = callback_data
        try:
            if key.action != "rename":
                await app.seasons.set_visibility(
                    key.season_id, key.action == "restore_visibility", actor_id=callback.from_user.id,
                )
                await _answer(callback, "Видимость обновлена.")
                await _show_season(callback, bot, app, key.season_id)
                return
            season = await app.seasons.get(key.season_id)
            if season is None:
                raise LeagueDataError("Сезон больше недоступен.")
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        await state.set_state(SeasonManagement.rename)
        await state.set_data({"rename_season": season.id})
        builder = InlineKeyboardBuilder()
        builder.button(text="Отмена", callback_data=SeasonCB(action="view", season_id=season.id))
        await _answer(callback)
        await _edit_or_send(
            callback, bot, f"<b>{escape(season.name)}</b>\nОтправьте новое название сезона.", builder.as_markup(),
        )

    @router.message(SeasonManagement.rename, F.text)
    async def rename(message: Message, state: FSMContext, app: AppContext) -> None:
        _require_admin(message.from_user.id, app)
        data = await state.get_data()
        season_id = data.get("rename_season")
        if not isinstance(season_id, int):
            await state.clear()
            await message.answer("Сессия истекла. Откройте карточку сезона.")
            return
        try:
            await app.seasons.rename(season_id, message.text, actor_id=message.from_user.id)
        except LeagueDataError as exc:
            await message.answer(str(exc), parse_mode=None)
            return
        await state.clear()
        builder = InlineKeyboardBuilder()
        builder.button(text="К сезону", callback_data=SeasonCB(action="view", season_id=season_id))
        await message.answer("Название сохранено.", reply_markup=builder.as_markup())

    @router.callback_query(SeasonCB.filter(F.action.in_({"delete", "delete_review", "delete_final"})))
    async def delete(
        callback: CallbackQuery, callback_data: SeasonCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        actor = callback.from_user.id
        _require_admin(actor, app)
        key = callback_data
        try:
            current = await app.seasons.deletion_summary(key.season_id)
            if current.status == "active":
                raise LeagueDataError("Активируйте другой сезон и завершите этот перед удалением.")
            if current.awaiting_switch:
                raise LeagueDataError("Прежде чем удалять этот сезон, активируйте другой.")
            if key.action != "delete":
                pending = (await state.get_data()).get("season_deletion")
                if (
                    not pending or await state.get_state() != SeasonManagement.deleting.state
                    or pending["actor"] != actor or pending["step"] != key.action
                    or pending["token"] != key.value or monotonic() >= pending["expires"]
                    or pending["summary"] != asdict(current)
                ):
                    raise LeagueDataError("Подтверждение устарело. Откройте удаление заново.")
            await state.clear()
            if key.action == "delete_final":
                await _answer(callback)
                async with app.automation.dispatch_lock, app.routing.lock:
                    backup = await app.seasons.delete_with_backup(current, app.settings.data_dir / "backups")
                    if app.routing.current.season_id == current.id:
                        await app.routing.test_mode()
                        app.automation.scope = app.routing.current.scope
                    app.automation.wake.set()
                builder = InlineKeyboardBuilder()
                builder.button(text="К сезонам", callback_data=SeasonCB(action="list"))
                await _edit_or_send(
                    callback, bot,
                    f"Сезон «{escape(current.name)}» удалён.\n"
                    f"Копия SQLite в каталоге backups · <code>{escape(backup.name)}</code>",
                    builder.as_markup(),
                )
                return
            final = key.action == "delete_review"
            next_step = "delete_final" if final else "delete_review"
            token = token_hex(8)
            await state.set_state(SeasonManagement.deleting)
            await state.set_data({"season_deletion": {
                "actor": actor, "step": next_step, "token": token,
                "expires": monotonic() + 300, "summary": asdict(current),
            }})
            await _answer(callback)
            await _edit_or_send(
                callback, bot, _deletion_text(current, final=final),
                _deletion_keyboard(current.id, next_step, token, "Удалить окончательно" if final else "Продолжить"),
            )
        except (LeagueDataError, sqlite3.Error) as exc:
            detail = str(exc) if isinstance(exc, LeagueDataError) else "Не удалось удалить сезон. Изменения отменены."
            if key.action == "delete_final":
                builder = InlineKeyboardBuilder()
                builder.button(text="К сезону", callback_data=SeasonCB(action="view", season_id=key.season_id))
                await _edit_or_send(callback, bot, escape(detail), builder.as_markup())
            await _answer(callback, detail, show_alert=True)
