"""Active-season context for the administrator's primary navigation."""

from datetime import UTC, datetime

from bot.context import AppContext
from database.schedule_records import ScheduleMatchRecord

UPCOMING = {"scheduled", "postponed"}


async def current_fixtures(
    app: AppContext, season_id: int,
) -> tuple[int | None, ScheduleMatchRecord | None]:
    matches = await app.schedule.list_matches(season_id)
    now = datetime.now(UTC)
    upcoming = [item for item in matches if item.status in UPCOMING and item.kickoff_at > now
                and item.home_participant_id is not None and item.away_participant_id is not None]
    nearest = min(upcoming, key=lambda item: (item.kickoff_at, item.id), default=None)
    pending = [item.round_number for item in matches if item.status == "awaiting_result"]
    number = nearest.round_number if nearest else min(pending, default=None)
    if number is None:
        number = max((item.round_number for item in matches), default=None)
    return number, nearest


async def checkin_status(app: AppContext, match: ScheduleMatchRecord):
    return await app.automation.checkin_occurrence(match.id, match.kickoff_at.astimezone(UTC))


def checkin_link(channel_id: str | int, message_id: int) -> str | None:
    channel = str(channel_id)
    if channel.startswith("-100") and channel[4:].isdigit():
        return f"https://t.me/c/{channel[4:]}/{message_id}"
    if channel.startswith("@") and channel[1:].replace("_", "").isalnum():
        return f"https://t.me/{channel[1:]}/{message_id}"
    return None

