"""Public Telegram cards for clubs and matches."""

import json
import re
from html import escape

from bot.public_navigation import PublicCB, button, page_nav
from database.catalog import flag_for_country_code
from database.league_repositories import LeagueDataError
from database.public_center import club_form
from database.public_statistics import PAGE_SIZE
from services.rating_emojis import rating_label
from services.standings import compute_standings, format_goal_diff

CENTER_ACTIONS = {"club", "club_games", "club_players", "club_years", "club_year", "match", "match_players"}
_STATUS = {
    "scheduled": "Запланирован", "postponed": "Перенесён", "awaiting_result": "Ожидает результата",
    "finished": "Завершён", "cancelled": "Отменён",
    "technical_home_loss": "Техническое поражение хозяев", "technical_away_loss": "Техническое поражение гостей",
}


def club_badge(emoji_id, country) -> str:
    fallback = escape(flag_for_country_code(country or "") or "⚽")
    if emoji_id and str(emoji_id).isdecimal():
        return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'
    return fallback


def plain(text: str) -> str:
    return re.sub(r'</?tg-emoji(?: emoji-id="[0-9]+")?>', "", text)


def fixture_label(row) -> str:
    score = f"{row['home_score']}:{row['away_score']}" if row["home_score"] is not None else "—"
    return f"{row['home_label']} {score} {row['away_label']}"


def _match_date(row) -> str:
    return f"{row['match_date'][8:10]}.{row['match_date'][5:7]}.{row['match_date'][:4]} {row['start_time'][:5]}"


async def standings_for(app, season):
    data = await app.results.standings_data(season.id)
    criteria = await app.results.get_standings_criteria(season.id)
    return data, compute_standings(data.participants, data.matches, settings=season.settings,
                                   criteria=criteria, replacements=data.replacements)


async def _club_view(app, key, session, builder) -> str:
    if key.action == "club_year":
        if not key.page or not await app.public.club_seasons(key.item, season_id=key.page):
            raise LeagueDataError("Сезон клуба недоступен.")
        session.view_season = key.page
        key = PublicCB(action="club", item=key.item)
    seasons = await app.public.club_seasons(key.item)
    if not seasons:
        raise LeagueDataError("Клуб недоступен.")
    selected = await app.public.club_seasons(key.item, season_id=session.view_season) if session.view_season else seasons
    club = (selected or seasons)[0]
    heading = f"{club_badge(club['premium_emoji_id'], club['country_code'])} <b>{escape(club['full_name'])}</b>"
    offset = key.page * PAGE_SIZE
    if key.action == "club_years":
        rows = await app.public.club_seasons(key.item, offset)
        for row in rows[:PAGE_SIZE]:
            button(builder, row["name"][:64], "club_year", key.item, row["id"])
        page_nav(builder, key, len(rows))
        return f"{heading}\nИстория сезонов"
    title = f"{heading}\n{escape(club['name'])}"
    if key.action == "club_games":
        rows = await app.public.club_fixtures(key.item, club["id"], offset)
        for row in rows[:PAGE_SIZE]:
            button(builder, f"{_match_date(row)[:5]} · {fixture_label(row)}"[:64], "match", row["id"])
        page_nav(builder, key, len(rows))
        return title + "\nКалендарь и результаты" + ("" if rows else "\nМатчей пока нет.")
    if key.action == "club_players":
        rows = await app.public.club_players(key.item, club["id"], offset)
        lines = [title, "", "Игроки, выступавшие за клуб в этом сезоне", "Голы + ассисты + сейвы"]
        for row in rows[:PAGE_SIZE]:
            rating = f" · {row['rating'] / 10:.1f}" if row["rating"] is not None else ""
            lines.append(f"{escape(row['nickname'])} · {row['matches']} игр · "
                         f"{row['goals']}+{row['assists']}+{row['saves']}{rating} · MVP {row['mvp']}")
            button(builder, row["nickname"][:64], "profile", row["player_id"])
        page_nav(builder, key, len(rows))
        return "\n".join(lines + ([] if rows else ["Подтверждённых выступлений пока нет."]))
    season = await app.seasons.get(club["id"])
    if season is None:
        raise LeagueDataError("Сезон клуба недоступен.")
    _, standings = await standings_for(app, season)
    lines = [title]
    standing = next((row for row in standings if row.club_id == key.item), None)
    if standing:
        lines.extend((
            f"Место {standing.position} · <b>{standing.points} очк.</b> · {standing.played} игр в лиге",
            f"В {standing.wins} · Н {standing.draws} · П {standing.losses}",
            f"Голы {standing.goals_for}:{standing.goals_against} · {format_goal_diff(standing.goal_diff)}",
        ))
    rows = await app.public.club_fixtures(key.item, club["id"], mode="form")
    form = club_form(rows, key.item)
    for count in (5, 10):
        if form:
            lines.append(f"Последние {count} · {' '.join(form[:count])}")
    upcoming = await app.public.club_fixtures(key.item, club["id"], mode="next")
    if upcoming:
        row = upcoming[0]
        lines.extend(("", f"Ближайший матч · {_match_date(row)} {escape(row['timezone'])}",
                      escape(fixture_label(row))))
        button(builder, "Ближайший матч", "match", row["id"])
    button(builder, "Календарь и результаты", "club_games", key.item)
    button(builder, "Игроки клуба", "club_players", key.item)
    button(builder, "История сезонов", "club_years", key.item)
    button(builder, "Турнирная таблица", "table", club["id"])
    return "\n".join(lines)


def _team_metrics(row) -> list[str]:
    lines = []
    stats = {(s["half"], s["side"]): s for s in json.loads(row["stats"])}
    for half, label in ((0, "Матч"), (1, "1-й тайм"), (2, "2-й тайм")):
        pairs = []
        for field, name in (("possession", "Владение"), ("shots", "Удары"), ("target", "В створ")):
            values = [stats.get((half, side), {}).get(field) for side in ("home", "away")]
            if any(value is not None for value in values):
                cells = ["—" if value is None else f"{value:g}%" if field == "possession" else str(value)
                         for value in values]
                pairs.append(f"{name} {' : '.join(cells)}")
        if pairs:
            lines.append(f"{label} · " + " | ".join(pairs))
    saves = json.loads(row["player_saves"])
    if saves:
        lines.append(f"Сейвы игроков · {saves.get('home', '—')} : {saves.get('away', '—')}")
    return lines


def formation_lines(lineups, row) -> list[str]:
    lines = []
    for side in ("home", "away"):
        starters = [item for item in lineups if item["team_side"] == side]
        groups = [[item["nickname"] for item in starters if item["position_group"] == pos]
                  for pos in ("GK", "CM", "ST")]
        if [len(group) for group in groups] == [1, 1, 2] and len(starters) == 4:
            lines.append(f"<b>{escape(row[side + '_label'])} · 1–1–2</b>")
            lines.extend(f"{pos} · {escape(' / '.join(group))}"
                         for pos, group in zip(("ГК", "ЦП", "НАП"), groups, strict=True))
    return lines


async def _match_view(app, key, session, builder) -> str:
    row = await app.public.match_card(key.item)
    if row is None:
        raise LeagueDataError("Матч недоступен.")
    session.view_season = row["season_id"]
    teams = {side: club_badge(row[side + "_emoji"], row[side + "_country"]) for side in ("home", "away")}
    heading = f"{teams['home']} <b>{escape(fixture_label(row))}</b> {teams['away']}"
    if key.action == "match_players":
        entries = await app.public.match_players(key.item, key.page * PAGE_SIZE)
        lines = [heading, "", "Составы · голы + ассисты + сейвы"]
        side = ""
        for player in entries[:PAGE_SIZE]:
            if player["team_side"] != side:
                side = player["team_side"]
                lines.append(f"<b>{escape(row[side + '_label'])}</b>")
            parts = [escape(player["display_name"])]
            if player["position"]:
                parts.append(escape(player["position"]))
            if player["goals"] is not None:
                parts.append(f"{player['goals']}+{player['assists']}+{player['saves']}")
            if player["rating"] is not None:
                parts.append(rating_label(player["rating"]))
            if player["mvp"]:
                parts.append("MVP")
            lines.append(" · ".join(parts))
            if player["player_id"]:
                button(builder, player["display_name"][:64], "profile", player["player_id"])
        page_nav(builder, key, len(entries))
        return "\n".join(lines if entries else lines + ["Подтверждённых составов пока нет."])
    lines = [heading, f"{escape(row['season_name'])} · {escape(row['round_title'])}",
             f"{_match_date(row)} · {escape(row['timezone'])}"]
    if row["stadium_name"]:
        venue = ", ".join(filter(None, (row["stadium_name"], row["stadium_city"])))
        lines.append(escape(venue))
    lines.append(_STATUS.get(row["kind"], _STATUS.get(row["status"], "")))
    halves = sorted(json.loads(row["halves"]), key=lambda item: item["half"])
    if halves:
        lines.append("Таймы · " + " | ".join(f"{h['half']}-й {h['home']}:{h['away']}" for h in halves))
    metrics = _team_metrics(row)
    if metrics:
        lines.extend(("", *metrics))
    formation = formation_lines(await app.public.match_formation(key.item), row) if row["kind"] == "normal" else []
    if row["mvp_name"]:
        lines.append(f"MVP · {escape(row['mvp_name'])}")
    if formation:
        lines.extend(("", *formation))
    if row["kind"] == "normal":
        button(builder, "Составы и оценки", "match_players", key.item)
    for side in ("home", "away"):
        if row[side + "_club_id"]:
            button(builder, row[side + "_label"][:64], "club", row[side + "_club_id"])
    return "\n".join(lines)


async def center_view(app, key, session, builder):
    if key.action in {"match", "match_players"}:
        text = await _match_view(app, key, session, builder)
    else:
        text = await _club_view(app, key, session, builder)
    fallback = plain(text)
    return fallback, text if text != fallback else None
