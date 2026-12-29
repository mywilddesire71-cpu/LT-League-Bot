"""Calendar rules and text parsing for publication automation."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from database.results_records import MatchFacts
from services.league_models import SeasonSettings
from services.result_models import nickname_key

KINDS = {"checkin": "Отпись", "awards": "Награды", "standings": "Таблица"}
COMPLETE = ("finished", "cancelled")
UPCOMING = ("scheduled", "postponed")


@dataclass(frozen=True, slots=True)
class PlannedJob:
    key: str
    kind: str
    due: datetime
    match_id: int | None = None
    round_id: int | None = None
    deadline: datetime | None = None


def plan_jobs(
    season_id: int, settings: SeasonSettings, facts: Iterable[MatchFacts], now: datetime,
    kinds: set[str],
) -> list[PlannedJob]:
    zone = ZoneInfo(settings.timezone)
    today = now.astimezone(zone).date()
    fixtures = list(facts)
    jobs = []
    round_days = set()
    for match in fixtures:
        start = datetime.combine(match.match_date, match.start_time, zone).astimezone(UTC)
        if ("checkin" in kinds and match.status in UPCOMING
                and match.home_participant_id is not None and match.away_participant_id is not None):
            due = start - timedelta(minutes=settings.lineup_deadline_minutes)
            jobs.append(PlannedJob(f"checkin:{match.match_id}:{start.isoformat()}", "checkin", due,
                                   match_id=match.match_id, deadline=start))
        if match.status != "cancelled":
            round_days.add((match.round_id, match.match_date))
    if "awards" in kinds:
        for round_id, day in sorted(round_days):
            if day >= today:
                due = datetime.combine(day, settings.round_awards_time, zone).astimezone(UTC)
                jobs.append(PlannedJob(f"awards:{season_id}:{round_id}:{day}", "awards", due, round_id=round_id))
    if "standings" in kinds and fixtures:
        first = min(match.match_date for match in fixtures)
        day = max(first, today)
        for date in (day, day + timedelta(days=1)):
            due = datetime.combine(date, settings.standings_time, zone).astimezone(UTC)
            jobs.append(PlannedJob(f"standings:{season_id}:{date}", "standings", due))
    return jobs


def lineup_players(lines: Iterable[str]) -> list[dict[str, str]]:
    entries = []
    seen = set()
    for line in lines:
        if not line.strip():
            continue
        value = re.sub(r"^\s*(?:[•*\-]|\d+[.)])\s*", "", line).strip()
        match = re.fullmatch(r"(?:(ГК|ЦП|НАП)(?:\s*[:|—-]\s*|\s+))?(.+?)(?:\s*\|\s*(ГК|ЦП|НАП))?", value, re.I)
        if not match:
            raise ValueError("Не удалось разобрать строку игрока.")
        name = " ".join(match[2].split())
        position = (match[1] or match[3] or "").upper()
        key = nickname_key(name)
        if not key or len(name) > 40 or "|" in name:
            raise ValueError("Проверьте никнеймы игроков и позиции.")
        if key in seen:
            raise ValueError("В составе есть повторяющиеся никнеймы.")
        seen.add(key)
        entries.append({"nickname": name, "position": position})
    if len(entries) not in (3, 4):
        raise ValueError("Ожидается 3 или 4 игрока, по одному на строку.")
    positions = [item["position"] for item in entries if item["position"]]
    limits = {"ГК": 1, "ЦП": 1, "НАП": 2}
    if any(positions.count(role) > limit for role, limit in limits.items()):
        raise ValueError("Позиции не соответствуют составу 1–1–2 или 3×3.")
    return entries


def parse_lineup(text: str, facts: MatchFacts) -> tuple[str, list[dict[str, str]]]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("В комментарии нет состава.")
    name = re.sub(r"^(?:\d+[.)]\s*)?(?:🏆\s*)?(?:[—–:-]\s*)?", "", lines[0]).rstrip(":")
    key = nickname_key(name)
    matches = [
        side for side, tokens in (("home", (*facts.home_tokens, facts.home_label, facts.home_full_name)),
                                  ("away", (*facts.away_tokens, facts.away_label, facts.away_full_name)))
        if key and key in {nickname_key(token) for token in tokens}
    ]
    if len(matches) != 1:
        raise ValueError("Первая строка должна однозначно указывать клуб выбранного матча.")
    players = [line for line in lines[1:] if not re.fullmatch(
        r"(?:\d+[.)]\s*)?(?:👥\s*)?(?:[—–:-]\s*)?состав(?: команды)?\s*:?", line, re.I,
    )]
    return matches[0], lineup_players(players)
