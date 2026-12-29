"""Shared result snapshot and style for manual and scheduled standings posts."""

from __future__ import annotations

from collections.abc import Sequence

from aiogram import Bot

from bot.context import AppContext
from bot.preview import resolve_emoji_fallbacks
from database.league_repositories import SeasonRecord
from database.results_records import MatchFacts, SeasonStandingsData
from services.entities import FormattedMessage
from services.result_posts import build_standings_post
from services.standings import STANDINGS_ZONE_EMOJI, StandingMatch, StandingRow


def standings_round(
    fixtures: Sequence[MatchFacts], results: Sequence[StandingMatch], through_round: int | None,
) -> tuple[int | None, bool]:
    confirmed = {item.match_id for item in results if item.stage == "regular" and item.confirmed_at is not None}
    regular = [item for item in fixtures if item.stage == "regular"]
    if through_round is None:
        through_round = max(
            (item.round_number for item in regular if item.match_id in confirmed or item.status == "cancelled"),
            default=None,
        )
    if through_round is None:
        return None, False
    before = [item for item in regular if item.round_number <= through_round]
    return through_round, (
        not any(item.round_number == through_round for item in before)
        or any(item.match_id not in confirmed and item.status != "cancelled" for item in before)
    )


async def styled_standings_post(
    app: AppContext, bot: Bot, season: SeasonRecord, data: SeasonStandingsData, rows: Sequence[StandingRow],
    through_round: int | None = None,
) -> FormattedMessage:
    settings = await app.emojis.publication_emojis()
    league = settings.get(("league", ""))
    league_id = league.custom_emoji_id if league else None
    zone_ids = {color: settings[(f"zone_{color}", "")].custom_emoji_id
                for color in STANDINGS_ZONE_EMOJI if (f"zone_{color}", "") in settings}
    ids = {row.premium_emoji_id for row in rows if row.premium_emoji_id} | set(zone_ids.values())
    if league_id:
        ids.add(league_id)
    known = {item.custom_emoji_id: item.fallback_char for item in await app.emojis.list_all() if item.fallback_char}
    assets = await resolve_emoji_fallbacks(bot, ids, known)
    number, provisional = standings_round(await app.results.season_facts(season.id), data.matches, through_round)
    return build_standings_post(
        rows, season.settings, round_number=number, provisional=provisional, league_emoji_id=league_id,
        zone_emoji_ids=zone_ids, emoji_fallbacks=assets,
    )
