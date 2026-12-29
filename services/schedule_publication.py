"""Native Telegram posts for regular rounds and playoff legs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import groupby
from zoneinfo import ZoneInfo

from database.catalog import flag_for_country_code
from database.schedule_records import ScheduleMatchRecord, ScheduleRoundRecord
from services.entities import FormattedMessage, utf16_len
from services.result_posts import _Builder
from services.schedule_models import MATCH_STATUS_CANCELLED

TIME_ZONES = (
    ("RU", ZoneInfo("Europe/Moscow")),
    ("UA", ZoneInfo("Europe/Kyiv")),
    ("KZ", ZoneInfo("Asia/Almaty")),
)


@dataclass(frozen=True, slots=True)
class ScheduleStyle:
    emoji_ids: Mapping[tuple[str, str], str] = field(default_factory=dict)
    fallbacks: Mapping[str, str] = field(default_factory=dict)
    venues: Mapping[int, tuple[str, str, str]] = field(default_factory=dict)
    club_flags: Mapping[int, str] = field(default_factory=dict)
    signature: str = "@ltleague"


def _title(round_record: ScheduleRoundRecord, leg: int, legs: int) -> str:
    if not round_record.is_playoff:
        return f"ТУР {round_record.round_number}"
    stage = round_record.stage_code
    if stage == "final":
        return "ФИНАЛ"
    short, name = {
        "quarterfinal": ("1/4", "ЧЕТВЕРТЬФИНАЛ"),
        "semifinal": ("1/2", "ПОЛУФИНАЛ"),
        "round16": ("1/8", "1/8 ФИНАЛА"),
    }.get(stage, (round_record.title.upper(), round_record.title.upper()))
    if legs > 1:
        return f"{short}, {'ПЕРВЫЕ' if leg == 1 else 'ОТВЕТНЫЕ'} МАТЧИ"
    return name


def _render(
    title: str, matches: Sequence[ScheduleMatchRecord], style: ScheduleStyle, show_dates: bool,
) -> FormattedMessage:
    builder = _Builder(style.fallbacks)

    def icon(slot: str, default: str, country: str = "") -> None:
        emoji = style.emoji_ids.get((slot, country))
        if emoji:
            builder.add_premium(default, emoji)
        else:
            builder.add(default)

    with builder.span("bold"):
        icon("league", "🌟")
        builder.add(f" {title}")
    builder.add("\n\n")
    with builder.span("blockquote"), builder.span("bold"):
        for index, match in enumerate(matches):
            if index:
                builder.add("\n\n")
            if match.status == MATCH_STATUS_CANCELLED:
                builder.add("🚫 ")
            builder.add_emblem(premium_emoji_id=match.home_premium_emoji_id,
                               flag=style.club_flags.get(match.home_club_id or 0, ""), fallback="⚽")
            builder.add(f" «{match.home_label}» — «{match.away_label}» ")
            builder.add_emblem(premium_emoji_id=match.away_premium_emoji_id,
                               flag=style.club_flags.get(match.away_club_id or 0, ""), fallback="⚽")
            venue = style.venues.get(match.stadium_id or 0)
            if venue or match.stadium_name:
                stadium, city, country = venue or (match.stadium_name, "", "")
                builder.add("\n")
                icon("stadium", "🏟")
                builder.add(" ")
                flag = flag_for_country_code(country)
                if flag:
                    icon("flag", flag, country)
                    builder.add(" ")
                builder.add(f"{stadium}, {city}" if city else stadium)
            builder.add("\n")
            icon("time", "🕒")
            builder.add(" // — ")
            for zone_index, (code, zone) in enumerate(TIME_ZONES):
                if zone_index:
                    builder.add(" | ")
                icon("flag", flag_for_country_code(code), code)
                local = match.kickoff_at.astimezone(zone)
                date_text = f"{local:%d.%m} " if show_dates or local.date() != match.match_date else ""
                builder.add(f" {date_text}{local:%H:%M}")
    builder.add(f"\n\n{style.signature}")
    return builder.build()


def build_schedule_parts(
    round_record: ScheduleRoundRecord, matches: Sequence[ScheduleMatchRecord], style: ScheduleStyle, *,
    limit: int, legs: int = 1,
) -> list[FormattedMessage]:
    if not matches:
        raise ValueError("В туре нет матчей для публикации.")
    parts: list[FormattedMessage] = []
    ordered = sorted(matches, key=lambda match: (match.leg_number, match.kickoff_at, match.id))
    for leg, group in groupby(ordered, key=lambda match: match.leg_number if round_record.is_playoff else 1):
        fixtures = list(group)
        title = _title(round_record, leg, legs)
        if round_record.is_playoff:
            title = f"// — {title}"
        show_dates = len({item.match_date for item in fixtures}) > 1
        pending: list[ScheduleMatchRecord] = []
        current: FormattedMessage | None = None
        for match in fixtures:
            candidate = _render(title, [*pending, match], style, show_dates)
            if utf16_len(candidate.text) <= limit:
                pending.append(match)
                current = candidate
                continue
            if current is None:
                raise ValueError("Один матч не помещается в публикацию Telegram.")
            parts.append(current)
            pending = [match]
            current = _render(title, pending, style, show_dates)
            if utf16_len(current.text) > limit:
                raise ValueError("Один матч не помещается в публикацию Telegram.")
        if current:
            parts.append(current)
    return parts

