"""Admin screens for rating versions, season form and round awards."""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from html import escape
from secrets import token_hex
from typing import Any

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import AutomationCB, MenuCB, RatingsCB
from bot.context import AppContext
from bot.handlers.admin import _require_admin
from bot.handlers.results_common import safe_callback, show
from bot.preview import resolve_emoji_fallbacks, send_native_preview
from bot.results_texts import format_publish_report
from database.league_repositories import LeagueDataError
from database.results_records import MatchFacts
from publishers.base import METHOD_TELETHON
from services.awards import AWARD_SLOTS, award_candidates, round_awards, season_form
from services.entities import FormattedMessage
from services.publishing import formatted_delivery_key
from services.rating_emojis import rating_label
from services.ratings import DEFAULT_FORMULA, calculate_rating
from services.result_models import KIND_NORMAL, position_group
from services.result_posts import build_awards_post, round_caption

_PAGE = 8


class RatingsStates(StatesGroup):
    formula = State()
    example = State()


def _button(builder: InlineKeyboardBuilder, text: str, action: str, **fields: int | str) -> None:
    builder.button(text=text[:64], callback_data=RatingsCB(action=action, **fields))


def _paging(builder: InlineKeyboardBuilder, target: RatingsCB, count: int) -> None:
    if target.page > 1:
        builder.button(text="⬅️ Предыдущие", callback_data=target.model_copy(update={"page": target.page - 1}))
    if target.page * _PAGE < count:
        builder.button(text="Следующие ➡️", callback_data=target.model_copy(update={"page": target.page + 1}))


def _formula_text(version: int, values: dict) -> str:
    lines = []
    for key, value in values.items():
        if isinstance(value, dict):
            lines.extend(f"{key}.{field}={weight}" for field, weight in value.items())
        else:
            lines.append(f"{key}={value}")
    return f"<b>Формула рейтингов · версия {version}</b>\n\n<pre>{escape(chr(10).join(lines))}</pre>"


def register_ratings_handlers(router: Router) -> None:
    @router.callback_query(MenuCB.filter(F.action.in_({"ratings", "awards"})))
    @router.callback_query(RatingsCB.filter())
    async def on_ratings(
        callback: CallbackQuery, callback_data: MenuCB | RatingsCB, state: FSMContext, app: AppContext, bot: Bot,
    ) -> None:
        actor_id = callback.from_user.id
        _require_admin(actor_id, app)
        target = callback_data if isinstance(callback_data, RatingsCB) else RatingsCB(action="menu")
        if isinstance(callback_data, MenuCB) and callback_data.action == "awards":
            season = await app.seasons.active()
            target = RatingsCB(action="rounds", season_id=season.id) if season else RatingsCB(action="award_season")
        route = target.action
        old = await state.get_data()
        await state.clear()
        builder = InlineKeyboardBuilder()
        async with safe_callback(callback, bot, app):
            if route == "menu":
                text = "<b>📊 Рейтинги и награды</b>"
                for label, action in (
                    ("⚙️ Формула рейтингов", "formula"), ("📈 Форма игроков", "form_season"),
                    ("🏆 Награды тура", "award_season"),
                ):
                    _button(builder, label, action)
                builder.button(text="⬅️ Главное меню", callback_data=MenuCB(action="menu"))
            elif route in ("formula", "edit", "reset", "reset_do", "example"):
                formula = await app.results.rating_formula()
                latest_version = formula.version
                if route == "formula" and target.value:
                    if not target.value.isdecimal():
                        raise LeagueDataError("Некорректная версия формулы.")
                    formula = await app.results.rating_formula(int(target.value))
                if route == "reset_do":
                    if old.get("formula_reset") != formula.version:
                        raise LeagueDataError("Подтверждение сброса устарело.")
                    formula = await app.results.save_rating_formula(
                        DEFAULT_FORMULA, expected_version=formula.version, actor_id=actor_id,
                    )
                text = _formula_text(formula.version, formula.values)
                if route == "edit":
                    await state.set_data({"version": formula.version})
                    await state.set_state(RatingsStates.formula)
                    text += ("\nОтправьте только изменяемые параметры отдельными строками. "
                             "Например, <code>base=6.1</code> или <code>CM.saves=0.15</code>.")
                elif route == "example":
                    await state.set_state(RatingsStates.example)
                    text = ("Введите пример: <code>ГК | 0+0+10 | 2:0 | 0 | да</code>.\n"
                            "Поля: позиция, голы+ассисты+сейвы, счёт своей команды, "
                            "голы, пропущенные за полные таймы участия, подтверждённое участие для сухого матча.")
                elif route == "reset":
                    await state.set_data({"formula_reset": formula.version})
                    text = "Сохранить утверждённые стандартные коэффициенты новой версией?"
                    _button(builder, "✅ Сбросить", "reset_do")
                else:
                    if formula.version >= latest_version:
                        _button(builder, "✏️ Редактировать параметры", "edit")
                        _button(builder, "👁 Предпросмотр расчёта", "example")
                        _button(builder, "↩️ Стандартная формула", "reset")
                    else:
                        _button(builder, "Следующая версия ➡️", "formula", value=str(formula.version + 1))
                    if formula.version > 1:
                        _button(builder, "⬅️ Предыдущая версия", "formula", value=str(formula.version - 1))
                _button(builder, "⬅️ Назад", "menu" if route in ("formula", "reset_do") else "formula")
            elif route in ("form_season", "award_season"):
                seasons, total = await app.seasons.list_page(target.page, _PAGE)
                action = "form" if route == "form_season" else "rounds"
                for season in seasons:
                    _button(builder, season.name, action, season_id=season.id)
                _paging(builder, target, total)
                _button(builder, "⬅️ К рейтингам", "menu")
                text = "<b>Выберите сезон</b>"
            elif route == "form":
                entries = season_form(await app.results.rated_players(target.season_id))
                lines = ["<b>Форма игроков</b>", "Средняя оценка · матчи · последние пять, от нового к старому"]
                for item in entries[(target.page - 1) * _PAGE:target.page * _PAGE]:
                    recent = " ".join(rating_label(value) for value in item.form)
                    lines.append(f"{escape(item.nickname)} · {rating_label(item.average)} · {item.matches} · {recent}")
                text = "\n".join(lines + (["Подтверждённых оценок пока нет."] if not entries else []))
                _paging(builder, target, len(entries))
                _button(builder, "⬅️ К сезонам", "form_season")
            else:
                facts = await app.results.season_facts(target.season_id)
                if route == "rounds":
                    rounds = {item.round_id: item for item in facts}
                    for item in list(rounds.values())[(target.page - 1) * _PAGE:target.page * _PAGE]:
                        _button(builder, round_caption(item.round_number, item.round_title, stage=item.stage),
                                "awards", season_id=target.season_id, round_id=item.round_id)
                    _paging(builder, target, len(rounds))
                    _button(builder, "⬅️ К сезонам", "award_season")
                    text = "<b>Туры сезона</b>" if rounds else "В сезоне пока нет туров."
                else:
                    text = await _round_screen(callback, state, app, bot, target, old, facts, builder)
            await show(callback, bot, text, builder.adjust(1).as_markup())

    @router.message(RatingsStates.formula)
    async def on_formula(message: Message, state: FSMContext, app: AppContext) -> None:
        _require_admin(message.from_user.id, app)
        current = await app.results.rating_formula()
        data = await state.get_data()
        try:
            if current.version != data.get("version"):
                raise ValueError("Формула изменилась. Откройте настройки заново.")
            if not (raw := (message.text or "").strip()):
                raise ValueError("Отправьте параметры текстом.")
            values = deepcopy(current.values)
            for line in raw.splitlines():
                key, sep, value = line.partition("=")
                group, dot, field = key.strip().partition(".")
                scope = values.get(group) if dot else values
                field = field if dot else group
                if not sep or not isinstance(scope, dict) or field not in scope or isinstance(scope[field], dict):
                    raise ValueError(f"Неизвестный параметр: {key.strip()}.")
                scope[field] = value.strip()
            updated = await app.results.save_rating_formula(values, expected_version=current.version,
                                                            actor_id=message.from_user.id)
        except (ValueError, LeagueDataError) as exc:
            await message.answer(str(exc), parse_mode=None)
            return
        await state.clear()
        builder = InlineKeyboardBuilder()
        _button(builder, "⬅️ К формуле", "formula")
        await message.answer(_formula_text(updated.version, updated.values), reply_markup=builder.as_markup(),
                             parse_mode="HTML")

    @router.message(RatingsStates.example)
    async def on_example(message: Message, app: AppContext) -> None:
        _require_admin(message.from_user.id, app)
        try:
            position, counts, score, conceded, clean = [value.strip() for value in (message.text or "").split("|")]
            goals, assists, saves = map(int, counts.split("+"))
            own, other = map(int, score.split(":"))
            against = int(conceded)
            if (min(goals, assists, saves, own, other, against) < 0 or against > other
                    or clean.casefold() not in ("да", "нет") or position_group(position) == "OTHER"):
                raise ValueError
        except ValueError:
            await message.answer("Формат примера: ГК | 0+0+10 | 2:0 | 0 | да", parse_mode=None)
            return
        formula = await app.results.rating_formula()
        raw, value = calculate_rating(
            formula, position_group(position), goals=goals, assists=assists, saves=saves,
            team_score=own, opponent_score=other, conceded=against, clean_sheet=clean.casefold() == "да",
        )
        builder = InlineKeyboardBuilder()
        _button(builder, "⬅️ К формуле", "formula")
        await message.answer(f"Версия {formula.version}. До ограничений и округления: {raw}. Оценка: {rating_label(value)}.",
                             reply_markup=builder.as_markup(), parse_mode=None)


async def _round_screen(
    callback: CallbackQuery, state: FSMContext, app: AppContext, bot: Bot, target: RatingsCB,
    old: dict[str, Any], facts: Sequence[MatchFacts], builder: InlineKeyboardBuilder,
) -> str:
    matches = [item for item in facts if item.round_id == target.round_id]
    if not matches:
        raise LeagueDataError("Тур не найден в текущем расписании.")
    if target.slot and target.slot not in AWARD_SLOTS:
        raise LeagueDataError("Неизвестная награда.")
    rows = await app.results.rated_players(target.season_id, target.round_id)
    common = {"season_id": target.season_id, "round_id": target.round_id, "automation_id": target.automation_id}
    action = target.action
    if action == "award_pick":
        await app.results.set_award_choice(target.season_id, target.round_id, target.slot, target.value or None)
        if target.automation_id:
            app.automation.wake.set()
    if action == "award_candidates":
        if target.slot not in AWARD_SLOTS:
            raise LeagueDataError("Выберите награду.")
        candidates = award_candidates(rows, target.slot)
        for item in candidates[(target.page - 1) * _PAGE:target.page * _PAGE]:
            _button(builder, f"{item.nickname} · {rating_label(item.rating)}", "award_pick",
                    **common, slot=target.slot, value=item.key)
        _paging(builder, target, len(candidates))
        _button(builder, "Автоматический выбор", "award_pick", **common, slot=target.slot)
        _button(builder, "⬅️ К наградам", "awards", **common)
        return f"Выберите игрока · {AWARD_SLOTS[target.slot]}"
    choices = await app.results.award_choices(target.round_id)
    selected, warnings = round_awards(rows, choices)
    unfinished = sum(item.status not in ("finished", "cancelled") for item in matches)
    if unfinished:
        warnings.append(f"Незавершённых матчей: {unfinished}. Награды предварительные.")
    match_ids = {item.match_id for item in matches}
    rated_results = {item.result_id for item in rows}
    unrated = sum(
        result.kind == KIND_NORMAL and result.match_id in match_ids and result.id not in rated_results
        for result in await app.results.list_results(target.season_id)
    )
    if unrated:
        warnings.append(f"Подтверждённых матчей без индивидуальных оценок: {unrated}.")
    match = matches[0]
    title = round_caption(match.round_number, match.round_title, stage=match.stage)
    text = f"<b>Награды тура · {escape(title)}</b>"
    for slot, label in AWARD_SLOTS.items():
        item = selected.get(slot)
        text += f"\n{label}: {escape(item.nickname) + ' · ' + rating_label(item.rating) if item else '—'}"
        if action in {"award_edit", "award_pick"} or target.automation_id:
            _button(builder, f"✏️ {label}" + (f" · {slot[-1]}" if slot.startswith("st") else ""),
                    "award_candidates", **common, slot=slot)
    if warnings:
        text += "\n\n⚠️ " + "\n⚠️ ".join(escape(warning) for warning in warnings)
    if action == "award_send":
        pending = old.get("award_post")
        signature = {slot: [item.key, item.nickname, item.rating] for slot, item in selected.items()}
        if (not pending or pending["token"] != target.value or pending["round"] != target.round_id
                or pending["signature"] != signature or pending["unfinished"] != unfinished
                or pending["unrated"] != unrated):
            raise LeagueDataError("Предпросмотр наград устарел. Откройте его заново.")
        message = FormattedMessage.from_storage(pending["text"], pending["entities"])
        destination = await app.routing.authorize(pending["destination"], target.season_id)
        delivery = f"awards:{target.season_id}:{target.round_id}"
        await app.notifications.stage_awards(
            target.season_id, target.round_id, selected, transport="manual", channel=str(destination.channel),
            delivery=formatted_delivery_key(delivery, message), scope=destination.scope,
        )
        report = await app.publishing.publish_formatted(
            message, METHOD_TELETHON, bot, expected=pending["destination"], season_id=target.season_id,
            delivery_key=delivery,
        )
        text = format_publish_report(report, title="Публикация наград тура")
    elif action == "award_preview":
        destination = app.routing.current
        await app.routing.authorize(destination.token, target.season_id)
        values = {item.rating for item in selected.values()}
        ratings = {key: item.custom_emoji_id for key, item in (await app.emojis.rating_emojis()).items()
                   if key in values}
        crown = (await app.emojis.publication_emojis()).get(("mvp", ""))
        used = {item.emoji_id for item in selected.values() if item.emoji_id}
        used.update(ratings.values())
        if crown:
            used.add(crown.custom_emoji_id)
        known = {item.custom_emoji_id: item.fallback_char for item in await app.emojis.list_all() if item.fallback_char}
        fallbacks = await resolve_emoji_fallbacks(bot, used, known)
        post = build_awards_post(title, selected, rating_emojis=ratings, emoji_fallbacks=fallbacks,
                                 mvp_emoji_id=crown.custom_emoji_id if crown else None)
        preview = await send_native_preview(bot, callback.from_user.id, post, app.settings.secret_values())
        if preview.warning:
            text += "\n\n⚠️ " + escape(preview.warning)
        token = token_hex(4)
        await state.set_data({"award_post": {
            "destination": destination.token, "token": token, "round": target.round_id, "text": post.text, "entities": post.entities_json(),
            "signature": {slot: [item.key, item.nickname, item.rating] for slot, item in selected.items()},
            "unfinished": unfinished,
            "unrated": unrated,
        }})
        _button(builder, "✅ Опубликовать через Telethon", "award_send", **common, value=token)
    elif selected and not target.automation_id:
        _button(builder, "👁 Предпросмотр поста", "award_preview", **common)
        if action not in {"award_edit", "award_pick"}:
            _button(builder, "Дополнительно", "award_edit", **common)
    if target.automation_id:
        builder.button(text="⬅️ К задаче", callback_data=AutomationCB(
            action="job", season=target.season_id, item=target.automation_id,
        ))
    else:
        _button(builder, "⬅️ К турам", "rounds", season_id=target.season_id)
    return text
