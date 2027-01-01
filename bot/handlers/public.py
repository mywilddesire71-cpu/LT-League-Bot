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
from bot.public_navigation import PublicCB, PublicSession, PublicSessions, button, home_keyboard, page_nav
from bot.public_views import SECTIONS, league_view
from database.catalog import flag_for_country_code
from database.league_repositories import LeagueDataError
from database.public_statistics import PAGE_SIZE, RANKING, PublicStatistics
from services.rating_emojis import rating_label
from services.ratings import rating_key

_POSITION = {"": "Все", "GK": "ГК", "CM": "ЦП", "ST": "НАП", "OTHER": "Другие"}
_STAGE = {"": "Все", "regular": "Регулярный сезон", "playoff": "Плей-офф"}
_ADMIN = {"admin", "requests", "verify_link", "reject_link", "minimum"}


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


def _code_text(code: str) -> str:
    return (f"Код заявки · <code>{escape(code)}</code>\n\n"
            "Передайте код администратору через подтверждённый игровой аккаунт "
            "или другой известный лиге канал. Заявка действует 7 дней.")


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
        if key.page < 0 or key.page > 10000 or key.item < 0:
            await _answer(callback, "Страница недоступна.", show_alert=True)
            return
        if action in _ADMIN and actor not in app.settings.admin_ids:
            await _answer(callback, "Действие доступно администратору.", show_alert=True)
            return
        session = sessions.admit(actor)
        if session is None:
            await _answer(callback, "Слишком много запросов. Подождите несколько секунд.")
            return
        session.input_mode = ""
        await state.clear()
        if action in {"home", "admin"}:
            if action == "admin":
                _require_admin(actor, app)
                text, markup = await _dashboard(app)
            else:
                text, markup = "<b>LTL · Статистика</b>", home_keyboard(actor in app.settings.admin_ids)
            await _answer(callback)
            await _edit_or_send(callback, bot, text, markup)
            return

        builder = InlineKeyboardBuilder()
        rich = None
        try:
            if action in {"profile", "season_stats", "history", "own"}:
                own_id = await app.public.own_profile(actor) if action == "own" else None
                if action == "own" and not own_id:
                    request = await app.public.own_request(actor)
                    if request:
                        text = "Заявка на рассмотрении.\n\n" + _code_text(request["code"])
                        button(builder, "Отозвать заявку", "cancel_link")
                    else:
                        text = "<b>Мой профиль</b>\nНайдите свой игровой никнейм и подайте заявку на привязку."
                        button(builder, "Найти игрока", "search")
                else:
                    profile_key = PublicCB(action="profile", item=own_id) if own_id else key
                    text, rich = await _profile(app, profile_key, builder)
                    if action == "profile" and builder.export():
                        button(builder, "Подать заявку на привязку", "link", key.item)
                        if session.query:
                            button(builder, "‹ К поиску", "search_page")
            elif action == "search":
                session.input_mode = "search"
                text = "<b>Поиск игрока</b>\nВведите никнейм целиком или его часть."
            elif action == "search_page":
                text = await _search(app.public, session, key, builder)
            elif action == "link":
                if not await app.public.profile(key.item):
                    raise LeagueDataError("Профиль недоступен.")
                button(builder, "Создать заявку", "link_send", key.item)
                text = "Создать заявку? Для привязки администратор проверит, что игровой профиль принадлежит вам."
            elif action == "link_send":
                text = _code_text(await app.public.request_link(actor, key.item))
                button(builder, "Мой профиль", "own")
            elif action == "cancel_link":
                await app.public.cancel(actor)
                text = "Заявка отозвана."
            elif action in {"requests", "verify_link", "reject_link", "minimum"}:
                _require_admin(actor, app)
                if action == "requests":
                    rows = await app.public.requests(key.page * PAGE_SIZE)
                    text = "<b>Заявки на привязку</b>" if rows else "Ожидающих заявок нет."
                    for row in rows[:PAGE_SIZE]:
                        profile = await app.public.profile(row["player_id"])
                        name = profile["nickname"] if profile else "Профиль недоступен"
                        button(builder, f"Проверить · {name}", "verify_link", row["id"])
                        button(builder, f"Отклонить · {name}", "reject_link", row["id"])
                    page_nav(builder, key, len(rows))
                    button(builder, "Минимум матчей в рейтинге", "minimum")
                elif action == "verify_link":
                    session.input_mode = "verify"
                    session.request = key.item
                    text = "Введите код, полученный от подтверждённого владельца игрового профиля."
                elif action == "reject_link":
                    await app.public.decide(key.item, actor, approve=False)
                    text = "Заявка отклонена."
                    button(builder, "‹ К заявкам", "requests")
                else:
                    session.input_mode = "minimum"
                    text = f"Текущий минимум · {await app.public.minimum()}. Введите число от 1 до 100."
                button(builder, "‹ В панель управления", "admin")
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
        except LeagueDataError as exc:
            await _answer(callback, str(exc), show_alert=True)
            return
        _main_button(builder)
        markup = builder.adjust(1).as_markup()
        await _answer(callback)
        if rich:
            try:
                await callback.message.edit_text(rich, parse_mode="HTML", reply_markup=markup)
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return
        await _edit_or_send(callback, bot, text, markup)

    @router.message(_Input(sessions))
    async def input_text(message: Message, app: AppContext) -> None:
        actor = message.from_user.id
        session = sessions.admit(actor)
        if session is None or not session.input_mode:
            return
        raw = message.text.strip()
        builder = InlineKeyboardBuilder()
        if session.input_mode == "search":
            if not 1 <= len(raw) <= 64:
                await message.answer("Введите от 1 до 64 символов.")
                return
            session.query = raw
            text = await _search(app.public, session, PublicCB(action="search_page"), builder)
        else:
            _require_admin(actor, app)
            try:
                if session.input_mode == "minimum":
                    if not raw.isascii() or not raw.isdecimal() or len(raw) > 3:
                        raise LeagueDataError("Введите число от 1 до 100.")
                    await app.public.set_minimum(int(raw))
                    text = "Минимум сохранён."
                else:
                    await app.public.decide(session.request, actor, approve=True, code=raw)
                    text = "Привязка подтверждена."
            except LeagueDataError as exc:
                await message.answer(str(exc))
                return
            button(builder, "‹ К заявкам", "requests")
        session.input_mode = ""
        _main_button(builder)
        await message.answer(text, reply_markup=builder.adjust(1).as_markup(), parse_mode="HTML")

    return router
