"""Роутер Phase 02: сезоны, клубы, стадионы, эмодзи, настройки, диагностика."""

from __future__ import annotations

from aiogram import Router

from bot.handlers.automation_ui import register_automation_handlers
from bot.handlers.club_ui import register_club_handlers
from bot.handlers.deployment_ui import register_deployment_handlers
from bot.handlers.directories_ui import register_directory_handlers
from bot.handlers.league_navigation import register_league_navigation
from bot.handlers.publication_media_ui import register_publication_media_handlers
from bot.handlers.publication_style_ui import register_publication_style_handlers
from bot.handlers.rating_emoji_ui import register_rating_emoji_handlers
from bot.handlers.ratings_ui import register_ratings_handlers
from bot.handlers.results_ui import register_results_handlers
from bot.handlers.schedule_ui import register_schedule_handlers
from bot.handlers.season_management import register_season_management
from bot.handlers.season_ui import register_season_handlers
from bot.handlers.standings_playoff_ui import register_standings_playoff_handlers
from bot.middlewares.admin import AdminOnlyMiddleware


def build_league_router(admin_ids: frozenset[int]) -> Router:
    router = Router(name="league")
    middleware = AdminOnlyMiddleware(admin_ids)
    router.message.outer_middleware(middleware)
    router.callback_query.outer_middleware(middleware)
    register_league_navigation(router)
    register_deployment_handlers(router)
    register_season_handlers(router)
    register_season_management(router)
    register_club_handlers(router)
    register_directory_handlers(router)
    register_publication_style_handlers(router)
    register_publication_media_handlers(router)
    register_rating_emoji_handlers(router)
    register_ratings_handlers(router)
    register_automation_handlers(router)
    register_schedule_handlers(router)
    register_results_handlers(router)
    register_standings_playoff_handlers(router)
    return router
