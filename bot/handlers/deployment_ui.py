"""Publication destination and active-season readiness."""

from datetime import datetime
from html import escape
from secrets import token_hex
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import MenuCB, ScheduleCB, SeasonCB
from bot.context import AppContext
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from services.channel_routing import ChannelRoutingError


def register_deployment_handlers(router: Router) -> None:
    @router.callback_query(MenuCB.filter(F.action.in_({"channel", "channel_prod", "channel_test", "readiness"})))
    async def on_deployment(
        callback: CallbackQuery, callback_data: MenuCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        if callback.message is None or callback.message.chat.type != "private":
            await _answer(callback, "Откройте настройки в личном чате с ботом.", show_alert=True)
            return
        action = callback_data.action
        await state.clear()
        buttons = InlineKeyboardBuilder()
        selected = app.routing.current
        text = f"<b>Канал публикаций</b>\n\nРежим: <b>{selected.mode}</b>\nКанал: <code>{escape(str(selected.channel))}</code>"
        season = await app.seasons.active()
        if action == "channel_prod":
            if season is None:
                await _answer(callback, "Сначала активируйте сезон.", show_alert=True)
                return
            try:
                target = await app.routing.verify(bot, app.telethon_publisher)
            except Exception as exc:  # provider failures must fail closed
                detail = str(exc) if isinstance(exc, ChannelRoutingError) else type(exc).__name__
                await _answer(callback, f"Доступ не подтверждён: {detail}"[:180], show_alert=True)
                return
            nonce = token_hex(8)
            await state.set_data({"production_approval": [
                nonce, callback.from_user.id, season.id, target, selected.token,
            ]})
            buttons.button(text="Подтвердить PRODUCTION", callback_data=MenuCB(action=f"prod_{nonce}"))
            text = (f"<b>Включить PRODUCTION?</b>\n\n"
                    f"Канал <code>{target}</code> · сезон «{escape(season.name)}».\n"
                    "Отписи будут выходить автоматически, если они включены в сезоне.")
        elif action == "channel_test":
            async with app.automation.dispatch_lock, app.routing.lock:
                await app.routing.test_mode()
                app.automation.scope = app.routing.current.scope
            app.automation.wake.set()
            text = f"Включён TEST · <code>{escape(str(app.routing.current.channel))}</code>"
        elif action == "readiness":
            if season is None:
                text = "<b>Готовность сезона</b>\n\nАктивируйте сезон, чтобы проверить настройки."
                buttons.button(text="Сезоны", callback_data=MenuCB(action="seasons"))
            else:
                participants, total = await app.seasons.list_participants(season.id, per_page=100)
                matches = await app.schedule.list_matches(season.id)
                options = (await app.automation.options()).get(season.id, {})
                jobs = await app.automation.jobs(season.id)
                job = next((item for item in jobs if item["state"] in {"queued", "retry"}), None)
                timezone = ZoneInfo(season.settings.timezone)
                names = {"checkin": "отпись", "awards": "награды", "standings": "таблица"}
                next_job = "нет"
                if job:
                    due = datetime.fromisoformat(job["retry_at"] or job["due_at"]).astimezone(timezone)
                    next_job = f"{due:%d.%m %H:%M} · {names.get(job['kind'], 'публикация')}"
                    if fixture := next((item for item in matches if item.id == job["match_id"]), None):
                        next_job = f"{due:%d.%m %H:%M} · {escape(fixture.home_label)} — {escape(fixture.away_label)}"
                logos = sum(bool(item.club_premium_emoji_id) for item in participants if item.status == "active")
                mode = "доступен" if await app.routing.permits(season.id) else "недоступен для этого сезона"
                matchcall = "назначен" if await app.media.configured("MATCHCALL") else "не назначен"
                schedule = "назначен" if await app.media.configured("MATCHES") else "не назначен"
                text = (
                    f"<b>Готовность · {escape(season.name)}</b>\n\n"
                    f"Старт: {season.start_date:%d.%m.%Y}\nКоманды: {total}/{season.settings.clubs_count}\n"
                    f"Расписание: {len(matches)} матчей\nPremium-эмблемы: {logos}/{total}\n"
                    f"MATCHCALL: {matchcall} · MATCHES: {schedule}\n"
                    f"Автоматизация: {', '.join(names[key] for key in options if key in names) or 'выключена'}\n"
                    f"Канал: {selected.mode} · {escape(str(selected.channel))} · {mode}\n"
                    f"Награды: {season.settings.round_awards_time:%H:%M} · таблица: {season.settings.standings_time:%H:%M}\n"
                    f"Часовой пояс: {escape(season.settings.timezone)}\nБлижайшая задача: {next_job}"
                )
                buttons.button(text="Карточка сезона", callback_data=SeasonCB(action="view", season_id=season.id))
                buttons.button(text="Расписание", callback_data=ScheduleCB(action="open", season_id=season.id))
        elif selected.mode == "TEST":
            buttons.button(text="Проверить PRODUCTION", callback_data=MenuCB(action="channel_prod"))
        else:
            buttons.button(text="Вернуться в TEST", callback_data=MenuCB(action="channel_test"))
        buttons.button(text="⬅️ Назад", callback_data=MenuCB(action="settings"))
        await _answer(callback)
        await _edit_or_send(callback, bot, text, buttons.adjust(1).as_markup())

    @router.callback_query(MenuCB.filter(F.action.startswith("prod_")))
    async def confirm_production(
        callback: CallbackQuery, callback_data: MenuCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        if callback.message is None or callback.message.chat.type != "private":
            await _answer(callback, "Подтвердите переключение в личном чате.", show_alert=True)
            return
        pending = (await state.get_data()).get("production_approval")
        await state.clear()
        if not pending or pending[:2] != [callback_data.action[5:], callback.from_user.id]:
            await _answer(callback, "Запустите проверку PRODUCTION заново.", show_alert=True)
            return
        try:
            target = await app.routing.verify(bot, app.telethon_publisher)
            async with app.automation.dispatch_lock, app.routing.lock:
                if target != pending[3] or app.routing.current.token != pending[4]:
                    raise ChannelRoutingError("Канал или режим изменился. Повторите проверку.")
                await app.routing.activate(pending[2], target, callback.from_user.id)
                app.automation.scope = app.routing.current.scope
            app.automation.wake.set()
        except Exception as exc:  # provider failures must fail closed
            detail = str(exc) if isinstance(exc, ChannelRoutingError) else type(exc).__name__
            await _answer(callback, f"PRODUCTION не включён: {detail}"[:180], show_alert=True)
            return
        await _answer(callback, "PRODUCTION включён.")
        buttons = InlineKeyboardBuilder()
        buttons.button(text="К каналу публикаций", callback_data=MenuCB(action="channel"))
        await _edit_or_send(callback, bot, f"PRODUCTION · <code>{target}</code>", buttons.as_markup())

