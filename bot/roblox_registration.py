"""Roblox registration and moderation screens for the public statistics router."""

from contextlib import suppress
from datetime import UTC, datetime, timedelta
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import User
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.context import AppContext
from bot.public_navigation import PublicCB, PublicSession, button, page_nav
from database.league_repositories import LeagueDataError
from database.public_roblox import AccountConflict
from services.roblox_accounts import RobloxAccount, RobloxUnavailable, avatar_url

_OWNER_ACTIONS = {"rb_register", "rb_submit", "rb_refresh"}
_ADMIN_ACTIONS = {
    "requests", "rb_history", "rb_review", "rb_approve", "rb_reject", "rb_choose", "rb_accounts",
    "rb_account", "rb_fix", "rb_revoke_review", "rb_revoke", "rb_sync",
    "rb_legacy", "rb_legacy_review", "rb_legacy_remove",
}


def account_from_row(row) -> RobloxAccount:
    return RobloxAccount(row["roblox_id"], row["username"], row["display_name"], avatar_url(row["avatar_url"]))


def _request_account(row) -> RobloxAccount:
    return RobloxAccount(row["roblox_id"], row["roblox_username"], row["roblox_display"], avatar_url(row["roblox_avatar"]))


def account_card(account: RobloxAccount, *, verified: bool = False) -> str:
    mark = "\n✓ Профиль подтверждён LTL" if verified else ""
    return (f"<b>Roblox · {escape(account.username)}</b>\n"
            f"Display Name · {escape(account.display_name)}\nRoblox User ID · <code>{account.user_id}</code>{mark}")


async def send_card(
    bot: Bot, chat_id: int, text: str, builder: InlineKeyboardBuilder, photo: str = "", *, rich: str | None = None,
) -> None:
    markup = builder.adjust(1).as_markup()
    if photo:
        captions = (rich, text) if rich else (text,)
        for caption in captions:
            try:
                await bot.send_photo(chat_id, photo=photo, caption=caption, parse_mode="HTML", reply_markup=markup)
                return
            except TelegramBadRequest:
                continue
    await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


async def _notify_user(bot: Bot, telegram_id: int, text: str) -> None:
    builder = InlineKeyboardBuilder()
    button(builder, "Мой профиль", "own")
    with suppress(TelegramAPIError):
        await send_card(bot, telegram_id, text, builder)


async def _review_card(app: AppContext, request, builder: InlineKeyboardBuilder) -> tuple[str, str]:
    account = _request_account(request)
    profile = await app.public.profile(request["player_id"])
    if profile:
        stats = (f"{escape(profile['nickname'])} · матчи {profile['matches']} · "
                 f"голы {profile['goals']} · ассисты {profile['assists']} · сейвы {profile['saves']}")
    else:
        stats = "Точного совпадения со статистикой нет."
    labels = {"pending": "ожидает решения", "approved": "одобрена", "rejected": "отклонена",
              "cancelled": "отозвана", "expired": "истекла"}
    state = request["state"]
    if state == "pending" and datetime.fromisoformat(request["created_at"]) < datetime.now(UTC) - timedelta(days=7):
        state = "expired"
    label = escape(request["telegram_label"] or "Открыть Telegram-аккаунт")
    text = (f"<b>Заявка LTL ID</b> · {labels[state]}\n\n{account_card(account)}\n"
            f'Telegram · <a href="tg://user?id={request["telegram_id"]}">{label}</a>\n'
            f"LTL · {stats}")
    if state == "pending":
        button(builder, "Одобрить", "rb_approve", request["id"])
        button(builder, "Отклонить", "rb_reject", request["id"])
        button(builder, "Выбрать статистику вручную", "rb_choose", request["id"])
    builder.button(text="Открыть профиль Roblox", url=account.url)
    button(builder, "К заявкам LTL ID", "requests")
    return text, account.avatar


async def refresh_owner(app: AppContext, linked, *, force: bool = False):
    if not linked:
        return None
    if not force and datetime.fromisoformat(linked["checked_at"]) > datetime.now(UTC) - timedelta(minutes=10):
        return linked
    try:
        account = await app.roblox.by_id(linked["roblox_id"])
    except RobloxUnavailable:
        if force:
            raise
        return linked
    if account is None:
        if force:
            raise LeagueDataError("Roblox-профиль сейчас недоступен.")
        return linked
    await app.public.sync_roblox_account(account)
    return await app.public.account_for(linked["player_id"])


async def registration_screen(
    app: AppContext, bot: Bot, user: User, key: PublicCB, session: PublicSession, builder: InlineKeyboardBuilder,
) -> tuple[str, str]:
    route = key.action
    if route == "rb_register":
        session.candidate = None
        session.input_mode = "rb_username"
        return "<b>Регистрация LTL ID</b>\nВведите Username Roblox.", ""
    if route == "rb_submit":
        candidate = session.candidate
        if not candidate or key.item != candidate.user_id:
            raise LeagueDataError("Откройте свежий предпросмотр Roblox-аккаунта.")
        label = f"@{user.username}" if user.username else user.full_name
        request_id = await app.public.submit_registration(user.id, label, candidate)
        session.candidate = None
        row = await app.public.registration(request_id)
        for admin_id in sorted(app.settings.admin_ids):
            controls = InlineKeyboardBuilder()
            text, photo = await _review_card(app, row, controls)
            with suppress(TelegramAPIError):
                await send_card(bot, admin_id, text, controls, photo)
        button(builder, "Мой профиль", "own")
        return "Заявка отправлена администраторам.", ""
    if route in {"requests", "rb_history"}:
        history = route == "rb_history"
        rows = await app.public.registrations(key.page * 8, history=history)
        for row in rows[:8]:
            button(builder, row["roblox_username"], "rb_review", row["id"])
        page_nav(builder, key, len(rows))
        button(builder, "Ожидающие заявки" if history else "История", "requests" if history else "rb_history")
        button(builder, "Подтверждённые привязки", "rb_accounts")
        button(builder, "Старые привязки", "rb_legacy")
        button(builder, "Минимум матчей в рейтинге", "minimum")
        button(builder, "‹ В панель управления", "admin")
        heading = "История LTL ID" if history else "Заявки LTL ID"
        return f"<b>{heading}</b>" + ("" if rows else "\nЗаявок нет."), ""
    if route == "rb_legacy":
        rows = await app.public.legacy_links(key.page * 8)
        for link in rows[:8]:
            button(builder, link["nickname_key"], "rb_legacy_review", link["player_id"])
        page_nav(builder, key, len(rows))
        button(builder, "‹ К заявкам", "requests")
        return "<b>Старые привязки без Roblox ID</b>" + ("" if rows else "\nПривязок нет."), ""
    if route == "rb_legacy_review":
        link = await app.public.legacy_link(key.item)
        if link is None:
            raise LeagueDataError("Старая привязка недоступна.")
        session.revoke_legacy_id = key.item
        button(builder, "Отменить старую привязку", "rb_legacy_remove", key.item)
        button(builder, "‹ К списку", "rb_legacy")
        name = escape(link["nickname_key"])
        return f"<b>{name}</b>\nПользователь может связать старый профиль с Roblox через «Мой профиль».", ""
    if route == "rb_legacy_remove":
        if session.revoke_legacy_id != key.item:
            raise LeagueDataError("Подтверждение устарело.")
        session.revoke_legacy_id = 0
        owner = await app.public.revoke_legacy(key.item)
        await _notify_user(bot, owner, "Администратор отменил старую привязку LTL. Можно подать новую заявку.")
        button(builder, "‹ К старым привязкам", "rb_legacy")
        return "Старая привязка отменена.", ""
    if route == "rb_accounts":
        rows = await app.public.roblox_links(key.page * 8, conflicts=bool(key.item))
        for row in rows[:8]:
            warning = " · проверить" if row["needs_review"] else ""
            button(builder, row["username"] + warning, "rb_account", row["player_id"])
        page_nav(builder, key, len(rows))
        button(builder, "Все привязки" if key.item else "Требуют проверки", "rb_accounts", 0 if key.item else 1)
        button(builder, "‹ К заявкам", "requests")
        return "<b>Подтверждённые привязки</b>" + ("" if rows else "\nПривязок нет."), ""
    if route in {"rb_account", "rb_sync", "rb_fix", "rb_revoke_review", "rb_revoke"}:
        if route == "rb_revoke":
            if session.revoke_id != key.item:
                raise LeagueDataError("Подтверждение устарело.")
            session.revoke_id = 0
            owner = await app.public.revoke_roblox(key.item)
            await _notify_user(bot, owner, "Администратор отменил привязку Roblox к вашему профилю LTL.")
            button(builder, "К привязкам", "rb_accounts")
            return "Привязка отменена.", ""
        linked = await app.public.account_for(key.item)
        if linked is None:
            raise LeagueDataError("Привязка недоступна.")
        roblox_id = linked["roblox_id"]
        if route == "rb_sync":
            linked = await refresh_owner(app, linked, force=True)
            if linked is None:
                raise LeagueDataError("Привязка недоступна.")
        if route == "rb_revoke_review":
            session.revoke_id = roblox_id
            button(builder, "Подтвердить отмену привязки", "rb_revoke", roblox_id)
            button(builder, "Назад", "rb_account", linked["player_id"])
            return f"Отменить привязку <b>{escape(linked['username'])}</b>?", ""
        if route == "rb_fix":
            session.input_mode = "rb_fix"
            session.request = roblox_id
            button(builder, "Назад", "rb_account", linked["player_id"])
            return "Введите точный никнейм из статистики. Новое сопоставление заменит прежнее.", ""
        button(builder, "Синхронизировать", "rb_sync", linked["player_id"])
        button(builder, "Исправить сопоставление", "rb_fix", linked["player_id"])
        button(builder, "Отменить привязку", "rb_revoke_review", linked["player_id"])
        button(builder, "К привязкам", "rb_accounts")
        account = account_from_row(linked)
        text = account_card(account, verified=True)
        names = await app.public.known_roblox_names(roblox_id)
        if len(names) > 1:
            text += "\nИзвестные Username · " + ", ".join(escape(name) for name in names)
        if linked["needs_review"]:
            text += "\nНовый Username требует проверки статистики."
        return text, account.avatar
    row = await app.public.registration(key.item)
    if row is None or row["roblox_id"] is None:
        raise LeagueDataError("Заявка недоступна.")
    if route == "rb_review":
        return await _review_card(app, row, builder)
    if route in {"rb_approve", "rb_choose"}:
        if row["state"] != "pending":
            raise LeagueDataError("Заявка уже обработана или устарела.")
        fresh = await app.roblox.by_id(row["roblox_id"])
        if fresh is None:
            raise LeagueDataError("Roblox-профиль сейчас недоступен.")
        changed = fresh.username.casefold() != row["roblox_username"].casefold()
        row = await app.public.refresh_registration(key.item, fresh)
        if changed:
            text, photo = await _review_card(app, row, builder)
            return "Username изменился. Проверьте обновлённую заявку.\n\n" + text, photo
    if route == "rb_choose":
        session.input_mode = "rb_choose"
        session.request = key.item
        button(builder, "К заявке", "rb_review", key.item)
        return "Введите точный никнейм из статистики. Это одобрит заявку с выбранным профилем.", ""
    try:
        await app.public.decide_registration(key.item, user.id, approve=route == "rb_approve")
    except AccountConflict as exc:
        button(builder, "Выбрать статистику вручную", "rb_choose", key.item)
        button(builder, "К заявке", "rb_review", key.item)
        return escape(str(exc)), ""
    accepted = route == "rb_approve"
    await _notify_user(bot, row["telegram_id"], "Заявка LTL ID одобрена." if accepted else "Заявка LTL ID отклонена. Можно подать новую.")
    button(builder, "К заявкам", "requests")
    return ("Привязка подтверждена." if accepted else "Заявка отклонена."), ""


async def registration_input(
    app: AppContext, bot: Bot, user: User, session: PublicSession, raw: str, builder: InlineKeyboardBuilder,
) -> tuple[str, str]:
    if session.input_mode == "rb_username":
        account = await app.roblox.by_username(raw)
        if not account:
            raise LeagueDataError("Username Roblox не найден. Проверьте написание.")
        session.candidate = account
        button(builder, "Да, это я", "rb_submit", account.user_id)
        button(builder, "Нет, другой аккаунт", "rb_register")
        builder.button(text="Открыть профиль Roblox", url=account.url)
        return account_card(account), account.avatar
    if not 1 <= len(raw) <= 64:
        raise LeagueDataError("Введите от 1 до 64 символов.")
    if session.input_mode == "rb_choose":
        row = await app.public.decide_registration(session.request, user.id, approve=True, selected_name=raw)
        await _notify_user(bot, row["telegram_id"], "Заявка LTL ID одобрена.")
        button(builder, "К заявкам", "requests")
        return "Привязка подтверждена.", ""
    await app.public.fix_roblox_mapping(session.request, raw)
    button(builder, "К привязкам", "rb_accounts")
    return "Сопоставление исправлено.", ""
