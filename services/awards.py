"""Season form and round awards from saved match ratings."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from services.ratings import rating_key
from services.result_models import nickname_key, position_group

AWARD_SLOTS = {"mvp": "Игрок тура", "gk": "ГК", "cm": "ЦП", "st1": "НАП", "st2": "НАП"}
_GROUPS = {"gk": "GK", "cm": "CM", "st1": "ST", "st2": "ST"}


@dataclass(frozen=True, slots=True)
class RatedAppearance:
    result_id: int
    player_key: str
    round_id: int
    nickname: str
    position: str
    rating: int
    raw: Decimal
    played_at: str
    emoji_id: str | None
    flag: str
    goals: int = 0
    assists: int = 0
    saves: int = 0

    @property
    def key(self) -> str:
        return f"{self.result_id}/{self.player_key}"

    @property
    def identity(self) -> str:
        return nickname_key(self.nickname)


@dataclass(frozen=True, slots=True)
class PlayerForm:
    nickname: str
    average: int
    form: tuple[int, ...]
    matches: int


def season_form(rows: Sequence[RatedAppearance]) -> list[PlayerForm]:
    grouped: dict[str, list[RatedAppearance]] = {}
    for row in sorted(rows, key=lambda row: (row.played_at, row.result_id), reverse=True):
        appearances = grouped.setdefault(row.identity, [])
        if all(item.result_id != row.result_id for item in appearances):
            appearances.append(row)
    return sorted(
        (PlayerForm(entries[0].nickname, rating_key(Decimal(sum(item.rating for item in entries)) / (10 * len(entries))),
                    tuple(item.rating for item in entries[:5]), len(entries))
         for entries in grouped.values()),
        key=lambda item: (-item.average, -item.matches, nickname_key(item.nickname)),
    )


def award_candidates(rows: Sequence[RatedAppearance], slot: str) -> list[RatedAppearance]:
    group = _GROUPS.get(slot)
    return sorted(
        (item for item in rows if group is None or position_group(item.position) == group),
        key=lambda item: (-item.rating, -item.raw, item.identity, item.result_id, item.player_key),
    )


def round_awards(
    rows: Sequence[RatedAppearance], choices: Mapping[str, str],
) -> tuple[dict[str, RatedAppearance], list[str]]:
    picked: dict[str, RatedAppearance] = {}
    used: set[str] = set()
    warnings = []
    for slot in AWARD_SLOTS:
        if pinned := choices.get(slot):
            candidate = next((row for row in award_candidates(rows, slot) if row.key == pinned), None)
            if candidate is None or (slot != "mvp" and candidate.identity in used):
                warnings.append(f"Ручной выбор «{AWARD_SLOTS[slot]}» устарел или дублирует игрока.")
                continue
            picked[slot] = candidate
            if slot != "mvp":
                used.add(candidate.identity)
    for slot in AWARD_SLOTS:
        if slot in picked:
            continue
        candidate = next((row for row in award_candidates(rows, slot)
                          if slot == "mvp" or row.identity not in used), None)
        if candidate:
            picked[slot] = candidate
            if slot != "mvp":
                used.add(candidate.identity)
    return picked, warnings
