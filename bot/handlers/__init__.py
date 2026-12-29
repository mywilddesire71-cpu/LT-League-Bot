"""Обработчики Telegram-бота (Phase 01 и Phase 02)."""

from bot.handlers.admin import build_admin_router
from bot.handlers.league import build_league_router

__all__ = ["build_admin_router", "build_league_router"]
