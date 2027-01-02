"""Контейнер зависимостей приложения."""

from __future__ import annotations

from dataclasses import dataclass

from config.settings import Settings
from database.automation import AutomationRepository
from database.db import Database
from database.league_repositories import (
    AuditRepository,
    ClubRepository,
    EmojiRepository,
    SeasonRepository,
    StadiumRepository,
)
from database.notifications import NotificationRepository
from database.public_statistics import PublicStatistics
from database.repositories import PublicationRepository, TemplateRepository
from database.results_repositories import ResultsRepository
from database.schedule_repositories import ScheduleRepository
from ocr.service import OcrService
from publishers.bot_api import BotApiPublisher
from publishers.telethon_mtproto import TelethonPublisher
from services.channel_routing import ChannelRouting
from services.player_cards import PlayerCards
from services.publication_media import PublicationMedia
from services.publishing import PublishingService
from services.roblox_accounts import RobloxAccounts


@dataclass(slots=True)
class AppContext:
    settings: Settings
    db: Database
    templates: TemplateRepository
    publications: PublicationRepository
    bot_publisher: BotApiPublisher
    telethon_publisher: TelethonPublisher
    publishing: PublishingService
    stadiums: StadiumRepository
    emojis: EmojiRepository
    clubs: ClubRepository
    seasons: SeasonRepository
    schedule: ScheduleRepository
    audit: AuditRepository
    results: ResultsRepository
    ocr: OcrService
    automation: AutomationRepository
    media: PublicationMedia
    routing: ChannelRouting
    public: PublicStatistics
    notifications: NotificationRepository
    cards: PlayerCards
    roblox: RobloxAccounts

    @classmethod
    def create(
        cls,
        settings: Settings,
        db: Database,
        *,
        telethon_publisher: TelethonPublisher | None = None,
        ocr: OcrService | None = None,
    ) -> AppContext:
        templates = TemplateRepository(db)
        publications = PublicationRepository(db)
        bot_publisher = BotApiPublisher(settings)
        telethon = telethon_publisher or TelethonPublisher(settings)
        routing = ChannelRouting(settings, db)
        publishing = PublishingService(
            settings=settings,
            templates=templates,
            publications=publications,
            bot_publisher=bot_publisher,
            telethon_publisher=telethon,
            routing=routing,
        )
        schedule = ScheduleRepository(db)
        public = PublicStatistics(db, settings.production_channel_id, settings.test_channel_id)
        return cls(
            settings=settings,
            db=db,
            templates=templates,
            publications=publications,
            bot_publisher=bot_publisher,
            telethon_publisher=telethon,
            publishing=publishing,
            stadiums=StadiumRepository(db),
            emojis=EmojiRepository(db),
            clubs=ClubRepository(db),
            seasons=SeasonRepository(db),
            schedule=schedule,
            audit=AuditRepository(db),
            results=ResultsRepository(db, schedule=schedule, routing=routing),
            ocr=ocr or OcrService(),
            automation=AutomationRepository(db),
            media=PublicationMedia(db, settings.data_dir / "media"),
            routing=routing,
            public=public,
            notifications=NotificationRepository(public, settings.admin_ids, settings.test_channel_id),
            cards=PlayerCards(settings.data_dir / "player_cards"),
            roblox=RobloxAccounts(),
        )
