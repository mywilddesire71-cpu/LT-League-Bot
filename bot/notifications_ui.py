"""Private preference and favorite controls shared with public profiles."""

from datetime import UTC, datetime
from html import escape

from bot.public_navigation import PublicCB, button, page_nav
from database.league_repositories import LeagueDataError
from database.notifications import OPTIONS, PAGE

NOTIFICATION_ACTIONS = {"notifications", "n_option", "n_disable", "n_favorites", "n_club", "n_player", "n_remove"}


async def favorite_button(repo, user: int, kind: str, target: int, builder) -> None:
    if repo.allowed(user):
        saved = await repo.favorite(user, kind, target)
        button(builder, "Убрать из подписок" if saved else "Подписаться", f"n_{kind}", target, int(not saved))


async def notification_view(app, key, user: int, builder) -> str:
    repo = app.notifications
    if not repo.allowed(user):
        return "<b>Уведомления</b>\nЛичные уведомления станут доступны в основном сезоне."
    action = key.action
    if action == "n_option":
        options = tuple(OPTIONS)
        if key.item >= len(options) or key.page not in (0, 1):
            raise LeagueDataError("Настройка недоступна.")
        await repo.set_option(user, options[key.item], bool(key.page), datetime.now(UTC))
        app.automation.wake.set()
    if action == "n_disable":
        await repo.disable(user)
    if action in {"n_club", "n_player", "n_remove"}:
        if key.page not in (0, 1):
            raise LeagueDataError("Подписка недоступна.")
        kind = ("club" if key.page == 0 else "player") if action == "n_remove" else action.removeprefix("n_")
        await repo.set_favorite(user, kind, key.item, action != "n_remove" and bool(key.page), datetime.now(UTC))
        if action != "n_remove":
            button(builder, "‹ К профилю", "club" if kind == "club" else "profile", key.item)
        key = PublicCB(action="n_favorites")
    if key.action == "n_favorites":
        rows = await repo.favorites(user, key.page * PAGE)
        lines = ["<b>Подписки</b>", "Подписаться можно из карточки клуба или игрока."]
        if "following" not in await repo.preferences(user):
            lines.append("Рассылка результатов по подпискам выключена.")
        for row in rows[:PAGE]:
            kind, target = row["kind"], row["target"]
            if kind == "club":
                visible = await app.public.club_seasons(target)
                name = row["full_name"] if visible else None
            else:
                linked = await app.public.account_for(target)
                visible = await app.public.profile(target) if linked is None else None
                name = linked["username"] if linked else visible["nickname"] if visible else None
            if name:
                lines.append(escape(name))
            button(builder, ("Удалить · " + (name or "Профиль недоступен"))[:64], "n_remove",
                   target, int(kind == "player"))
        if not rows:
            lines.append("Подписок пока нет.")
        page_nav(builder, key, len(rows))
        button(builder, "‹ К настройкам", "notifications")
        return "\n".join(lines)
    enabled = await repo.preferences(user)
    for position, (kind, title) in enumerate(OPTIONS.items()):
        button(builder, ("✓ " if kind in enabled else "○ ") + title, "n_option", position, int(kind not in enabled))
    button(builder, "Управление подписками", "n_favorites")
    if enabled:
        button(builder, "Отключить все уведомления", "n_disable")
    return ("<b>Уведомления</b>\nВыберите, какие события бот может присылать в личный чат.\n"
            "Напоминания и переносы используют принятый состав конкретного матча.")
