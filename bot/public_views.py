"""Read-only league views from the existing schedule, standings and awards."""

from html import escape

from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.context import AppContext
from bot.public_center import fixture_label, standings_for
from bot.public_navigation import PublicCB, PublicSession, button, page_nav
from database.public_statistics import PAGE_SIZE
from services.awards import AWARD_SLOTS, round_awards
from services.rating_emojis import rating_label
from services.standings import format_goal_diff

SECTIONS = {
    "table": "Турнирная таблица", "schedule": "Расписание", "results": "Результаты",
    "teams": "Команды", "awards": "Награды",
}


async def league_view(app: AppContext, key: PublicCB, session: PublicSession, builder: InlineKeyboardBuilder) -> str:
    action = session.section if key.action in {"view_seasons", "view_select", "award"} else key.action
    if key.action == "view_seasons":
        rows = await app.public.seasons(offset=key.page * PAGE_SIZE)
        for row in rows[:PAGE_SIZE]:
            button(builder, row["name"], "view_select", row["id"])
        page_nav(builder, key, len(rows))
        button(builder, "‹ К разделу", action)
        return "<b>Сезоны</b>" if rows else "Публичных сезонов пока нет."

    if key.action == "view_select":
        if not await app.public.season(key.item):
            return "Сезон недоступен."
        session.view_season = key.item
        key = PublicCB(action=action)
    session.section = action
    if key.action in SECTIONS and key.item:
        if not await app.public.season(key.item):
            return "Сезон недоступен."
        session.view_season = key.item
    season_row = await app.public.season(session.view_season)
    if season_row is None and session.view_season:
        session.view_season = 0
        season_row = await app.public.season()
    if season_row is None:
        return "Публичных сезонов пока нет."
    season = await app.seasons.get(season_row["id"])
    if season is None:
        return "Сезон недоступен."
    offset = key.page * PAGE_SIZE
    lines = [f"<b>{SECTIONS[action]}</b> · {escape(season.name)}", ""]
    rows = []
    if action == "table":
        data, standings = await standings_for(app, season)
        rows = standings[offset:offset + PAGE_SIZE + 1]
        lines.extend(
            f"{row.position}. {escape(row.label)} · <b>{row.points} очк.</b> · {format_goal_diff(row.goal_diff)}"
            for row in rows[:PAGE_SIZE]
        )
        for row in rows[:PAGE_SIZE]:
            button(builder, f"{row.position}. {row.label}"[:64], "club", row.club_id)
        if data.unconfirmed_regular:
            lines.append("\nТекущая таблица · есть незавершённые матчи")
    elif action == "schedule":
        rows = await app.schedule.list_matches(season.id, limit=PAGE_SIZE + 1, offset=offset)
        lines.extend(
            f"{row.match_date:%d.%m} {row.start_time:%H:%M} · {escape(row.home_label)} — {escape(row.away_label)}"
            + (" · отменён" if row.status == "cancelled" else "") for row in rows[:PAGE_SIZE]
        )
        for row in rows[:PAGE_SIZE]:
            label = f"{row.match_date:%d.%m} · {row.home_label} — {row.away_label}"
            button(builder, label[:64], "match", row.id)
        if rows:
            lines.append(f"\nВремя · {escape(season.settings.timezone)}")
    elif action == "results":
        rows = await app.public.results(season.id, offset)
        for row in rows[:PAGE_SIZE]:
            score = (
                f"{row['home_score']}:{row['away_score']}"
                if row["home_score"] is not None and row["away_score"] is not None else "отменён"
            )
            lines.append(f"{row['match_date'][8:10]}.{row['match_date'][5:7]} · "
                         f"{escape(row['home_label'])} <b>{score}</b> {escape(row['away_label'])}")
            button(builder, fixture_label(row)[:64], "match", row["id"])
    elif action == "teams":
        rows = await app.public.teams(season.id, offset)
        for row in rows[:PAGE_SIZE]:
            button(builder, row["full_name"][:64], "club", row["id"])
    elif key.action == "award":
        found = await app.public.award_rounds(season.id, round_id=key.item)
        if not found:
            return "Награды тура недоступны."
        round_record = found[0]
        award_rows = await app.results.rated_players(season.id, round_record["id"])
        choices = await app.results.award_choices(round_record["id"])
        selected, _ = round_awards(award_rows, choices)
        lines.append(f"<b>{escape(round_record['title'])}</b>")
        if round_record["provisional"]:
            lines.append("Предварительно · тур не завершён")
        for slot, title in AWARD_SLOTS.items():
            row = selected.get(slot)
            if row:
                lines.append(f"{title} · {escape(row.nickname)} · {rating_label(row.rating)}")
        if not selected:
            lines.append("Награды пока недоступны.")
        button(builder, "‹ К турам", "awards")
        return "\n".join(lines)
    else:
        rows = await app.public.award_rounds(season.id, offset)
        for row in rows[:PAGE_SIZE]:
            button(builder, row["title"], "award", row["id"])
        if rows:
            lines.append("Выберите тур.")
    if not rows:
        lines.append("Данных пока нет.")
    page_nav(builder, key, len(rows))
    button(builder, "Выбрать сезон", "view_seasons")
    return "\n".join(lines)
