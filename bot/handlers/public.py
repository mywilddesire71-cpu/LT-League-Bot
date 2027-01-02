"""Private-chat read-only statistics and moderated account links."""

from decimal import Decimal
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.filters.base import Filter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.context import AppContext
from bot.handlers.admin import _answer, _dashboard, _edit_or_send, _require_admin
from bot.notifications_ui import NOTIFICATION_ACTIONS, favorite_button, notification_view
from bot.player_cards import deliver_card
from bot.public_center import CENTER_ACTIONS, center_view
from bot.public_navigation import PublicCB, PublicSession, PublicSessions, button, home_keyboard, page_nav
from bot.public_views import SECTIONS, league_view
from bot.roblox_registration import (
    _ADMIN_ACTIONS,
    _OWNER_ACTIONS,
    account_from_row,
    refresh_owner,
    registration_input,
    registration_screen,
    send_card,
)
from database.catalog import flag_for_country_code
from database.league_repositories import LeagueDataError
from database.public_statistics import PAGE_SIZE, RANKING, PublicStatistics
from services.rating_emojis import rating_label
from services.ratings import rating_key
from services.roblox_accounts import RobloxUnavailable

_POSITION = {"": "Все", "GK": "ГК", "CM": "ЦП", "ST": "НАП", "OTHER": "Другие"}
_STAGE = {"": "Все", "regular": "Регулярный сезон", "playoff": "Плей-офф"}
_ADMIN = {"admin", "minimum"} | _ADMIN_ACTIONS


def _rating(value) -> str:
    return rating_label(rating_key(Decimal(str(value)) / 10)) if value is not None else "—"


def _stats(row) -> str:
    return (f"Матчи {row['matches']} · голы {row['goals']} · ассисты {row['assists']} · сейвы {row['saves']}"
            f"\nГол + пас {row['points']} · средняя {_rating(row['rating'])} · MVP {row['mvp']}")


def _main_button(builder: InlineKeyboardBuilder) -> None:
    button(builder, "‹ Главное меню", "home")


async def _search(repo: PublicStatistics, session: PublicSession, key: PublicCB, builder: InlineKeyboardBuilder) -> str:
    if not session.query:
        return "Введите никнейм или его часть."
    rows = await repo.search(session.query, key.page * PAGE_SIZE)
    for row in rows[:PAGE_SIZE]:
        button(builder, f"{row['nickname']} · {row['team']}", "profile", row["player_id"])
    page_nav(builder, key, len(rows))
    button(builder, "Новый поиск", "search")
    heading = f"<b>Поиск</b> · {escape(session.query)}"
    return heading + ("" if rows else "\nИгроки не найдены.")


async def _profile(app: AppContext, key: PublicCB, builder: InlineKeyboardBuilder) -> tuple[str, str | None]:
    row = await app.public.profile(key.item)
    if row is None:
        return "Профиль недоступен.", None
    if key.action == "history":
        rows = await app.public.history(key.item, key.page * PAGE_SIZE)
        lines = [f"<b>{escape(row['nickname'])} · история</b>", ""]
        for item in rows[:PAGE_SIZE]:
            lines.append(f"{item['match_date'][8:10]}.{item['match_date'][5:7]} · "
                         f"{escape(item['home_label'])} {item['home_score']}:{item['away_score']} "
                         f"{escape(item['away_label'])}\n"
                         f"{item['goals']}+{item['assists']}+{item['saves']} · оценка {_rating(item['rating'])}"
                         + (" · MVP" if item["mvp"] else ""))
            label = f"{item['match_date'][8:10]}.{item['match_date'][5:7]} · {item['home_label']} — {item['away_label']}"
            button(builder, label[:64], "match", item["match_id"])
        page_nav(builder, key, len(rows))
        button(builder, "‹ К профилю", "profile", key.item)
        return "\n".join(lines), None
    if key.action == "season_stats":
        rows = await app.public.seasonal(key.item, key.page * PAGE_SIZE)
        lines = [f"<b>{escape(row['nickname'])} · сезоны</b>", ""]
        lines.extend(f"<b>{escape(item['name'])}</b>\n{_stats(item)}" for item in rows[:PAGE_SIZE])
        page_nav(builder, key, len(rows))
        button(builder, "‹ К профилю", "profile", key.item)
        return "\n\n".join(lines), None
    games = await app.public.history(key.item, limit=10)
    latest = f"{row['team'] or 'Клуб —'} · {row['position'] or 'позиция —'}"
    flag = flag_for_country_code(row["country_code"] or "") or "⚽"
    club = f"{flag} {escape(latest)}"
    lines = [f"<b>{escape(row['nickname'])}</b>", club, "", _stats(row), f"Лучшая оценка {_rating(row['best'])}"]
    for size in (5, 10):
        form = " · ".join(_rating(item["rating"]) for item in games[:size])
        lines.append(f"Последние {size} · {form}" if form else f"Последние {size} · —")
    button(builder, "История матчей", "history", key.item)
    button(builder, "По сезонам", "season_stats", key.item)
    if row["club_id"]:
        button(builder, row["team"][:64], "club", row["club_id"])
    premium = None
    if row["premium_emoji_id"]:
        emoji_id = str(row["premium_emoji_id"])
        if emoji_id.isdecimal():
            asset = await app.emojis.get_by_custom_id(emoji_id)
            char = escape(asset.fallback_char or flag) if asset else flag
            rich = lines.copy()
            rich[1] = f'<tg-emoji emoji-id="{emoji_id}">{char}</tg-emoji> {escape(latest)}'
            premium = "\n".join(rich)
    return "\n".join(lines), premium


async def _rank(app: AppContext, key: PublicCB, session: PublicSession, builder: InlineKeyboardBuilder) -> str:
    filters = session.ranking
    if key.action == "rank":
        season = await app.public.season(filters.season) if filters.season else None
        if season is None:
            filters.season = 0
        if filters.club and not await app.public.club_visible(filters.club):
            filters.club = 0
        rows = await app.public.ranking(filters, key.page * PAGE_SIZE)
        lines = [f"<b>Топ игроков · {RANKING[filters.metric]}</b>"]
        if filters.metric == "rating":
            lines.append(f"Минимум матчей · {await app.public.minimum()}")
        club = await app.clubs.get(filters.club) if filters.club else None
        labels = [season["name"] if season else "Все сезоны",
                  club.full_name if club else "Все клубы", _POSITION[filters.position], _STAGE[filters.stage]]
        lines.append(" · ".join(escape(label) for label in labels))
        for index, row in enumerate(rows[:PAGE_SIZE], 1 + key.page * PAGE_SIZE):
            value = row[filters.metric]
            number = _rating(value) if filters.metric in {"rating", "form"} else str(value)
            button(builder, f"{index}. {row['nickname']} · {number} · {row['team']}", "profile", row["player_id"])
        if not rows:
            lines.append("Нет игроков с выбранными параметрами.")
        page_nav(builder, key, len(rows))
        button(builder, "Категория", "metrics")
        button(builder, "Фильтры", "filters")
        return "\n".join(lines)
    if key.action in {"metrics", "positions", "stages"}:
        choices = {"metrics": RANKING, "positions": _POSITION, "stages": _STAGE}[key.action]
        setter = {"metrics": "metric_set", "positions": "position_set", "stages": "stage_set"}[key.action]
        for index, title in enumerate(choices.values()):
            button(builder, title, setter, index)
    elif key.action in {"rank_seasons", "rank_clubs"}:
        seasons = key.action == "rank_seasons"
        rows = (
            await app.public.seasons(offset=key.page * PAGE_SIZE) if seasons
            else await app.public.teams(0, key.page * PAGE_SIZE, all_seasons=True)
        )
        setter = "season_set" if seasons else "club_set"
        button(builder, "Все", setter)
        for row in rows[:PAGE_SIZE]:
            button(builder, row["name"] if seasons else row["full_name"], setter, row["id"])
        page_nav(builder, key, len(rows))
    else:
        for title, route in (("Сезон", "rank_seasons"), ("Клуб", "rank_clubs"), ("Позиция", "positions"),
                             ("Стадия", "stages")):
            button(builder, title, route)
        button(builder, "Сбросить фильтры", "reset_rank")
    button(builder, "‹ К топу", "rank")
    return "<b>Настройка рейтинга</b>"


class _Input(Filter):
    def __init__(self, sessions: PublicSessions) -> None:
        self.sessions = sessions

    async def __call__(self, message: Message, state: FSMContext) -> bool:
        if not message.from_user or not message.text or message.text.startswith("/") or await state.get_state():
            return False
        session = self.sessions.get(message.from_user.id)
        return bool(session and session.input_mode)


def build_public_router() -> Router:
    router = Router(name="public_statistics")
    router.message.filter(F.chat.type == "private", F.from_user)
    router.callback_query.filter(F.message.chat.type == "private")
    sessions = PublicSessions()

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext, app: AppContext) -> None:
        session = sessions.admit(message.from_user.id)
        if session is None:
            return
        session.input_mode = ""
        await state.clear()
        await message.answer("<b>LTL · Статистика</b>", parse_mode="HTML",
                             reply_markup=home_keyboard(message.from_user.id in app.settings.admin_ids))

    @router.callback_query(PublicCB.filter())
    async def navigate(callback: CallbackQuery, callback_data: PublicCB, state: FSMContext, app: AppContext, bot: Bot):
        actor = callback.from_user.id
        key = callback_data
        action = key.action
        returning = action == "center_back"
        max_page = 2**63 - 1 if action in {"club_year", "card_photo", "card_png"} else 10_000
        if not 0 <= key.page <= max_page or not 0 <= key.item < 2**63:
            await _answer(callback, "Страница недоступна.", show_alert=True)
            return
        if action in _ADMIN and actor not in app.settings.admin_ids:
            await _answer(callback, "Действие доступно администратору.", show_alert=True)
            return
        session = sessions.admit(actor)
        if session is None:
            await _answer(callback, "Слишком много запросов. Подождите несколько секунд.")
            return
        if returning:
            if not session.back_views:
                await _answer(callback, "Предыдущий экран недоступен.")
                return
            key, session.view_season = session.back_views.pop()
            action = key.action
        previous = session.current_view
        session.input_mode = ""
        await state.clear()
        if action in {"home", "admin"}:
            session.current_view = None
            session.back_views.clear()
            if action == "admin":
                _require_admin(actor, app)
                text, markup = await _dashboard(app)
            else:
                text, markup = "<b>LTL · Статистика</b>", home_keyboard(actor in app.settings.admin_ids)
            await _answer(callback)
            await _edit_or_send(callback, bot, text, markup)
            return

        if action in {"card_photo", "card_png"}:
            await _answer(callback)
            if action == "card_png" or key.page:
                await deliver_card(app, bot, actor, key)
            return
        builder = InlineKeyboardBuilder()
        rich = None
        avatar = ""
        if action != "rb_revoke":
            session.revoke_id = 0
        if action != "rb_legacy_remove":
            session.revoke_legacy_id = 0
        try:
            if action in {"profile", "season_stats", "history", "own", "rb_refresh"}:
                own = action in {"own", "rb_refresh"}
                own_id = await app.public.own_profile(actor) if own else None
                if own and not own_id:
                    request = await app.public.own_request(actor)
                    if request:
                        text = "Заявка на рассмотрении."
                        if request["roblox_username"]:
                            text += f" · {escape(request['roblox_username'])}"
                        button(builder, "Отозвать заявку", "cancel_link")
                    else:
                        session.input_mode = "rb_username"
                        session.candidate = None
                        text = "<b>Мой профиль</b>\nВведите Username Roblox, чтобы начать регистрацию."
                else:
                    identifier = own_id if own else key.item
                    linked = await app.public.account_for(identifier)
                    if own and linked:
                        linked = await refresh_owner(app, linked, force=action == "rb_refresh")
                    canonical = linked["player_id"] if linked else identifier
                    profile_key = PublicCB(action="profile" if own else action, item=canonical, page=key.page)
                    text, rich = await _profile(app, profile_key, builder)
                    if linked and profile_key.action == "profile":
                        account = account_from_row(linked)
                        meta = f"Display Name · {escape(account.display_name)}\n✓ Профиль подтверждён LTL"
                        if not builder.export():
                            text = f"<b>{escape(account.username)}</b>\nПодтверждённых матчей пока нет."
                        text += "\n\n" + meta
                        rich = rich + "\n\n" + meta if rich else None
                        avatar = account.avatar
                        builder.button(text="Открыть профиль Roblox", url=account.url)
                        if own:
                            if linked["needs_review"]:
                                note = "\nСопоставление нового Username требует проверки администратора."
                                text += note
                                rich = rich + note if rich else None
                            button(builder, "Обновить Roblox-профиль", "rb_refresh")
                    if profile_key.action == "profile" and builder.export() and (linked or text.startswith("<b>")):
                        button(builder, "Карточка игрока", "card_seasons", canonical)
                    if action == "profile" and (linked or builder.export()):
                        await favorite_button(app.notifications, actor, "player", canonical, builder)
                    if not linked and profile_key.action == "profile":
                        request = await app.public.own_request(actor) if own else None
                        if request:
                            text += "\n\nЗаявка на Roblox-привязку на рассмотрении."
                            button(builder, "Отозвать заявку", "cancel_link")
                        else:
                            button(builder, "Связать с Roblox", "rb_register")
                    if action == "profile" and session.query:
                        button(builder, "‹ К поиску", "search_page")
            elif action == "card_seasons":
                linked = await app.public.account_for(key.item)
                profile_id = linked["player_id"] if linked else key.item
                seasons = await app.public.seasonal(profile_id, key.page * PAGE_SIZE)
                text = "<b>Карточка игрока</b>\nВыберите сезон." if seasons else "Подтверждённых матчей пока нет."
                for season in seasons[:PAGE_SIZE]:
                    button(builder, season["name"][:64], "card_photo", profile_id, season["season_id"])
                page_nav(builder, key, len(seasons))
                button(builder, "‹ К профилю", "profile", profile_id)
            elif action == "search":
                session.input_mode = "search"
                text = "<b>Поиск игрока</b>\nВведите никнейм целиком или его часть."
            elif action == "search_page":
                text = await _search(app.public, session, key, builder)
            elif action in {"link", "link_send"}:
                session.input_mode = "rb_username"
                session.candidate = None
                text = "<b>Регистрация LTL ID</b>\nВведите Username Roblox."
            elif action == "cancel_link":
                await app.public.cancel(actor)
                text = "Заявка отозвана."
                button(builder, "Мой профиль", "own")
            elif action == "minimum":
                _require_admin(actor, app)
                session.input_mode = "minimum"
                text = f"Текущий минимум · {await app.public.minimum()}. Введите число от 1 до 100."
                button(builder, "‹ К заявкам", "requests")
            elif action in _OWNER_ACTIONS or action in _ADMIN_ACTIONS:
                if action in _ADMIN_ACTIONS:
                    _require_admin(actor, app)
                text, avatar = await registration_screen(app, bot, callback.from_user, key, session, builder)
            elif action in NOTIFICATION_ACTIONS:
                text = await notification_view(app, key, actor, builder)
            elif action in CENTER_ACTIONS:
                text, rich = await center_view(app, key, session, builder)
                if action == "club_year":
                    key = PublicCB(action="club", item=key.item)
                if key.action == "club":
                    await favorite_button(app.notifications, actor, "club", key.item, builder)
            elif action in SECTIONS or action in {"view_seasons", "view_select", "award"}:
                text = await league_view(app, key, session, builder)
            elif action in {"rank", "metrics", "positions", "stages", "rank_seasons", "rank_clubs", "filters",
                            "metric_set", "season_set", "club_set", "position_set", "stage_set", "reset_rank"}:
                setters = {"metric_set": ("metric", tuple(RANKING)), "position_set": ("position", tuple(_POSITION)),
                           "stage_set": ("stage", tuple(_STAGE))}
                if action in setters:
                    field, choices = setters[action]
                    if key.item >= len(choices):
                        raise LeagueDataError("Настройка недоступна.")
                    setattr(session.ranking, field, choices[key.item])
                elif action in {"season_set", "club_set"}:
                    if key.item and action == "season_set" and not await app.public.season(key.item):
                        raise LeagueDataError("Сезон недоступен.")
                    if key.item and action == "club_set" and not await app.public.club_visible(key.item):
                        raise LeagueDataError("Клуб недоступен.")
                    setattr(session.ranking, "season" if action == "season_set" else "club", key.item)
                elif action == "reset_rank":
                    session.ranking = type(session.ranking)()
                if action in setters or action in {"season_set", "club_set", "reset_rank"}:
                    key = PublicCB(action="rank")
                text = await _rank(app, key, session, builder)
            else:
                await _answer(callback, "Действие недоступно.", show_alert=True)
                return
        except (LeagueDataError, RobloxUnavailable) as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        if action in CENTER_ACTIONS or action in SECTIONS or action in {
            "profile", "history", "season_stats", "search_page", "rank", "view_select",
        }:
            if action == "view_select":
                key = PublicCB(action=session.section)
            if not returning and previous and previous != (key, session.view_season):
                session.back_views.append(previous)
                del session.back_views[:-12]
            session.current_view = (key, session.view_season)
            if session.back_views:
                button(builder, "‹ Предыдущий экран", "center_back")
        _main_button(builder)
        markup = builder.adjust(1).as_markup()
        await _answer(callback)
        if avatar:
            await send_card(bot, actor, text, builder, avatar, rich=rich)
            return
        if rich:
            try:
                await callback.message.edit_text(rich, parse_mode="HTML", reply_markup=markup)
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return
        await _edit_or_send(callback, bot, text, markup)

    @router.message(_Input(sessions))
    async def input_text(message: Message, app: AppContext, bot: Bot) -> None:
        actor = message.from_user.id
        session = sessions.admit(actor)
        if session is None or not session.input_mode:
            return
        raw = message.text.strip()
        builder = InlineKeyboardBuilder()
        avatar = ""
        if session.input_mode == "search":
            if not 1 <= len(raw) <= 64:
                await message.answer("Введите от 1 до 64 символов.")
                return
            session.query = raw
            text = await _search(app.public, session, PublicCB(action="search_page"), builder)
        else:
            if session.input_mode != "rb_username":
                _require_admin(actor, app)
            try:
                if session.input_mode == "minimum":
                    if not raw.isascii() or not raw.isdecimal() or len(raw) > 3:
                        raise LeagueDataError("Введите число от 1 до 100.")
                    await app.public.set_minimum(int(raw))
                    text = "Минимум сохранён."
                    button(builder, "‹ К заявкам", "requests")
                else:
                    text, avatar = await registration_input(app, bot, message.from_user, session, raw, builder)
            except (LeagueDataError, RobloxUnavailable, ValueError) as exc:
                await message.answer(str(exc))
                return
        session.input_mode = ""
        _main_button(builder)
        await send_card(bot, actor, text, builder, avatar)

    return router
