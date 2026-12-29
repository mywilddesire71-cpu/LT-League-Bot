"""Load publication style and banner for the schedule preview and send."""

from aiogram import Bot

from bot.context import AppContext
from bot.preview import resolve_emoji_fallbacks
from database.catalog import flag_for_country_code
from database.league_repositories import SeasonRecord
from database.schedule_records import ScheduleMatchRecord, ScheduleRoundRecord
from services.entities import FormattedMessage
from services.publication_media import CAPTION_LIMIT, Banner
from services.schedule_publication import ScheduleStyle, build_schedule_parts


async def styled_schedule(
    app: AppContext, bot: Bot, season: SeasonRecord, round_record: ScheduleRoundRecord,
    matches: list[ScheduleMatchRecord],
) -> tuple[list[FormattedMessage], Banner | None]:
    slots = await app.emojis.publication_emojis()
    venues = {}
    club_flags = {}
    for key in {match.stadium_id for match in matches} - {None}:
        if venue := await app.stadiums.get(key):
            venues[key] = (venue.name, venue.city, venue.country_code)
    club_ids = {club for match in matches for club in (match.home_club_id, match.away_club_id) if club is not None}
    for key in club_ids:
        if club := await app.clubs.get(key):
            club_flags[key] = flag_for_country_code(club.country_code)
    used_slots = {("league", ""), ("stadium", ""), ("time", ""), ("flag", "RU"), ("flag", "UA"), ("flag", "KZ")}
    used_slots.update(("flag", venue[2]) for venue in venues.values())
    emoji_ids = {key: item.custom_emoji_id for key, item in slots.items() if key in used_slots}
    ids = set(emoji_ids.values())
    ids.update(item for match in matches for item in (match.home_premium_emoji_id, match.away_premium_emoji_id) if item)
    known = {item.custom_emoji_id: item.fallback_char for item in await app.emojis.list_all() if item.fallback_char}
    fallbacks = await resolve_emoji_fallbacks(bot, ids, known)
    banner = await app.media.get("MATCHES")
    legs = next(
        (count for stage, count in zip(season.settings.playoff_stages, season.settings.playoff_stage_legs, strict=True)
         if stage.code == round_record.stage_code),
        max(match.leg_number for match in matches),
    )
    style = ScheduleStyle(emoji_ids, fallbacks, venues, club_flags, await app.media.signature())
    return build_schedule_parts(round_record, matches, style, limit=CAPTION_LIMIT if banner else 4096, legs=legs), banner

