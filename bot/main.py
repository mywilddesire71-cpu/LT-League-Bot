"""Точка входа LT League Bot (long polling)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand

from bot.automation_runtime import AutomationRuntime
from bot.context import AppContext
from bot.handlers import build_admin_router, build_league_router
from bot.handlers.automation_ui import build_discussion_router
from bot.handlers.public import build_public_router
from config.logging import setup_logging
from config.runtime import instance
from config.settings import ConfigError, Settings, load_settings
from database.db import Database

logger = logging.getLogger(__name__)


async def run_bot(settings: Settings) -> None:
    database = Database(settings.database_path)
    bot = Bot(settings.bot_token)
    dispatcher = Dispatcher(storage=MemoryStorage())
    automation = None
    context = None
    try:
        await database.connect()
        context = AppContext.create(settings, database)
        await context.routing.restore()
        context.automation.scope = context.routing.current.scope
        dispatcher["app"] = context
        dispatcher.include_router(build_discussion_router())
        dispatcher.include_router(build_public_router())
        dispatcher.include_router(build_admin_router(settings.admin_ids))
        dispatcher.include_router(build_league_router(settings.admin_ids))
        automation = asyncio.create_task(AutomationRuntime(context, bot).run())
        selected = context.routing.current
        logger.info("LT League Bot запущен · режим %s · канал %s", selected.mode, selected.channel)
        try:
            async with asyncio.timeout(12):
                await bot.set_my_commands([
                    BotCommand(command="start", description="Главное меню"),
                    BotCommand(command="cancel", description="Отменить действие"),
                ])
        except (TelegramAPIError, TimeoutError) as exc:
            logger.warning("Не удалось установить команды бота: %s", type(exc).__name__)
        await dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
            close_bot_session=False,
            tasks_concurrency_limit=6,
        )
    finally:
        if automation is not None:
            automation.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await automation
        # Aiogram may still have updates executing when polling has stopped.
        active_updates = tuple(dispatcher._handle_update_tasks)
        if active_updates:
            _, pending = await asyncio.wait(active_updates, timeout=5)
            for task in pending:
                task.cancel()
            await asyncio.gather(*active_updates, return_exceptions=True)
        try:
            if context is not None:
                await context.roblox.close()
            await bot.session.close()
        finally:
            await database.close()
        logger.info("LT League Bot остановлен")


async def main() -> None:
    if os.name == "posix":
        os.umask(0o077)
    try:
        settings = load_settings()
        setup_logging(logging.INFO, settings.secret_values())
        with instance(settings):
            await run_bot(settings)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}")
        raise SystemExit(2) from exc


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
