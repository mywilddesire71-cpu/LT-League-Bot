"""Primary navigation, check-in preview and backup commands."""

from datetime import UTC, datetime
from html import escape
from json import loads
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.automation_runtime import UPCOMING, AutomationRuntime
from bot.callbacks import MatchCB, MenuCB, ResultMatchCB, ResultPlayoffCB
from bot.context import AppContext
from bot.dashboard import checkin_link, checkin_status
from bot.handlers.admin import _answer, _edit_or_send, _require_admin
from bot.preview import send_native_preview
from services.backup import create_backup


def register_league_navigation(router: Router) -> None:
    @router.callback_query(MenuCB.filter(F.action.in_({"league", "backup", "backup_do"})))
    async def on_league_navigation(
        callback: CallbackQuery, callback_data: MenuCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        old = await state.get_data()
        await state.clear()
        builder = InlineKeyboardBuilder()
        action = callback_data.action
        if action == "league":
            text = "<b>🏟 Управление лигой</b>"
            for label, route in (("Сезоны", "seasons"), ("Клубы", "clubs"), ("Стадионы", "stadiums")):
                builder.button(text=label, callback_data=MenuCB(action=route))
            if season := await app.seasons.active():
                builder.button(text="Плей-офф", callback_data=ResultPlayoffCB(action="open", season_id=season.id))
            builder.button(text="⬅️ Главное меню", callback_data=MenuCB(action="menu"))
        else:
            text = "<b>Резервная копия</b>\n\nАрхив содержит SQLite и баннеры."
            if action == "backup":
                await state.set_data({"backup": True})
                builder.button(text="Создать и отправить", callback_data=MenuCB(action="backup_do"))
            elif not old.get("backup"):
                await _answer(callback, "Подтвердите создание копии заново.", show_alert=True)
                return
            builder.button(text="⬅️ Назад", callback_data=MenuCB(action="settings"))
        await _answer(callback)
        if action == "backup_do":
            try:
                with TemporaryDirectory(prefix="lt-backup-") as directory:
                    path = await create_backup(app.db, app.media.directory, Path(directory))
                    if path.stat().st_size > 50_000_000:
                        text = "Архив превышает лимит отправки Telegram."
                    else:
                        await bot.send_document(callback.from_user.id, FSInputFile(path, filename="lt-league-backup.zip"))
                        text = "Резервная копия отправлена."
            except ValueError as exc:
                text = escape(str(exc))
            except OSError:
                text = "Не удалось создать резервную копию. Проверьте доступность файлов баннеров."
            except TelegramAPIError:
                text = "Telegram не принял резервную копию."
        await _edit_or_send(callback, bot, text, builder.adjust(1).as_markup())

    @router.callback_query(MatchCB.filter(F.action.in_({"checkin", "checkin_send", "lineups"})))
    async def on_match_tools(
        callback: CallbackQuery, callback_data: MatchCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        _require_admin(callback.from_user.id, app)
        ctx = await app.schedule.get_match_context(callback_data.match_id)
        if ctx is None:
            await _answer(callback, "Матч не найден.", show_alert=True)
            return
        match, season = ctx
        action = callback_data.action
        builder = InlineKeyboardBuilder()
        back = MatchCB(action="view", match_id=match.id)
        runtime = AutomationRuntime(app, bot)
        if action == "lineups":
            await state.clear()
            rows = await app.db.fetchall(
                "SELECT side, players FROM automation_lineups WHERE match_id=? AND state='accepted' ORDER BY side",
                (match.id,),
            )
            text = "<b>👥 Составы команд</b>"
            if rows:
                for row in rows:
                    label = match.home_label if row["side"] == "home" else match.away_label
                    names = [" · ".join(filter(None, (item["nickname"], item.get("position"))))
                             for item in loads(row["players"])]
                    text += f"\n\n<b>{escape(label)}</b>\n" + escape("\n".join(names))
            else:
                text += "\n\nСоставы ещё не приняты."
            if match.status not in {"finished", "cancelled"}:
                builder.button(text="Ввести составы", callback_data=ResultMatchCB(
                    action="editor_new", match_id=match.id, value="lineups",
                ))
        elif action == "checkin_send":
            saved = (await state.get_data()).get("checkin")
            if not saved or saved[0] != match.id:
                await _answer(callback, "Откройте свежий предпросмотр.", show_alert=True)
                return
            await state.clear()
            await _answer(callback)
            try:
                text = escape(await runtime.manual_checkin(match.id, callback.from_user.id, tuple(saved[1:])))
            except OSError:
                text = "Файл MATCHCALL недоступен."
            builder.button(text="⬅️ Назад", callback_data=back)
            await _edit_or_send(callback, bot, text, builder.adjust(1).as_markup())
            return
        else:
            await state.clear()
            row = await checkin_status(app, match)
            if row and row["state"] in {"sent", "sending", "uncertain"}:
                text = "Отпись опубликована." if row["state"] == "sent" else "Отправка уже начата или требует проверки."
                if row["message_id"] and (link := checkin_link(row["channel_id"], row["message_id"])):
                    builder.button(text="Открыть отпись", url=link)
            elif (season.status != "active" or match.status not in UPCOMING or match.kickoff_at <= datetime.now(UTC)
                    or not match.home_participant_id or not match.away_participant_id):
                text = "Отпись для этого матча сейчас недоступна."
            else:
                selected = app.routing.current
                if not await app.routing.permits(season.id, selected):
                    await _answer(callback, "Сезон недоступен для текущего канала.", show_alert=True)
                    return
                facts = await app.results.match_facts(match.id)
                message = await runtime._checkin_message(facts)
                try:
                    banner = await app.media.get("MATCHCALL")
                except OSError:
                    await _answer(callback, "Файл MATCHCALL недоступен.", show_alert=True)
                    return
                preview = await send_native_preview(bot, callback.from_user.id, message, app.settings.secret_values(),
                                                    banner=banner)
                if preview.native_sent:
                    await state.set_data({"checkin": [
                        match.id, selected.token, match.kickoff_at.astimezone(UTC).isoformat(), message.text,
                        message.entities_json(), banner.name if banner else None,
                    ]})
                    builder.button(text="✅ Опубликовать", callback_data=MatchCB(action="checkin_send", match_id=match.id))
                    text = f"Опубликовать отпись в {selected.mode} ({selected.channel})?\n{match.kickoff_at.astimezone(ZoneInfo(season.settings.timezone)):%d.%m %H:%M}"
                    if preview.warning:
                        text += "\n" + escape(preview.warning)
                else:
                    text = escape(preview.warning or "Предпросмотр недоступен.")
        builder.button(text="⬅️ Назад", callback_data=back)
        await _answer(callback)
        await _edit_or_send(callback, bot, text, builder.adjust(1).as_markup())

