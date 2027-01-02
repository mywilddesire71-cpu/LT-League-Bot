"""Shared lightweight navigation for the public statistics router."""

from collections import OrderedDict
from dataclasses import dataclass, field
from time import monotonic

from aiogram.filters.callback_data import CallbackData
from aiogram.utils.keyboard import InlineKeyboardBuilder

from database.public_statistics import PAGE_SIZE, RankingFilters
from services.roblox_accounts import RobloxAccount


class PublicCB(CallbackData, prefix="public"):
    action: str
    item: int = 0
    page: int = 0


@dataclass(slots=True)
class PublicSession:
    seen: float
    budget: float = 16
    input_mode: str = ""
    request: int = 0
    candidate: RobloxAccount | None = None
    revoke_id: int = 0
    revoke_legacy_id: int = 0
    query: str = ""
    view_season: int = 0
    section: str = "table"
    current_view: tuple[PublicCB, int] | None = None
    back_views: list[tuple[PublicCB, int]] = field(default_factory=list)
    ranking: RankingFilters = field(default_factory=RankingFilters)


class PublicSessions:
    def __init__(self) -> None:
        self.sessions: OrderedDict[int, PublicSession] = OrderedDict()

    def get(self, user_id: int) -> PublicSession | None:
        session = self.sessions.get(user_id)
        return session if session and monotonic() - session.seen < 900 else None

    def admit(self, user_id: int) -> PublicSession | None:
        now = monotonic()
        session = self.get(user_id)
        if session is None:
            session = PublicSession(now)
            self.sessions[user_id] = session
            if len(self.sessions) > 2048:
                self.sessions.popitem(last=False)
        self.sessions.move_to_end(user_id)
        session.budget = min(16, session.budget + 2 * (now - session.seen))
        session.seen = now
        if session.budget < 1:
            return None
        session.budget -= 1
        return session


def button(builder: InlineKeyboardBuilder, label: str, action: str, item: int = 0, page: int = 0) -> None:
    builder.button(text=label, callback_data=PublicCB(action=action, item=item, page=page))


def page_nav(builder: InlineKeyboardBuilder, key: PublicCB, size: int) -> None:
    if key.page > 0:
        button(builder, "‹ Назад", key.action, key.item, key.page - 1)
    if size > PAGE_SIZE:
        button(builder, "Далее ›", key.action, key.item, key.page + 1)


def home_keyboard(admin: bool):
    builder = InlineKeyboardBuilder()
    for title, route in (
        ("👤 Мой профиль", "own"), ("🔎 Поиск игрока", "search"),
        ("🏆 Топ игроков", "rank"), ("📊 Турнирная таблица", "table"),
        ("📅 Расписание", "schedule"), ("⚽ Результаты", "results"),
        ("🛡 Команды", "teams"), ("🏅 Награды", "awards"),
        ("🔔 Уведомления", "notifications"),
    ):
        button(builder, title, route)
    if admin:
        button(builder, "Панель управления", "admin")
    return builder.adjust(2).as_markup()
