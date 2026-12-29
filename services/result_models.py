"""Доменные модели Phase 04 (OCR & Match Results): черновик результата и константы.

Модуль не зависит от SQLite, aiogram и OCR-движков: черновик сериализуется в
JSON и хранится в `result_drafts.payload_json`, поэтому переживает перезапуск
бота. Все изменения черновика выполняются чистыми функциями из
`services.results_logic`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SIDE_HOME = "home"
SIDE_AWAY = "away"
SIDES: tuple[str, str] = (SIDE_HOME, SIDE_AWAY)
SIDE_LABELS: dict[str, str] = {SIDE_HOME: "Хозяева", SIDE_AWAY: "Гости"}
SIDE_SHORT: dict[str, str] = {SIDE_HOME: "хоз.", SIDE_AWAY: "гости"}

KIND_NORMAL = "normal"
KIND_TECH_HOME_LOSS = "technical_home_loss"
KIND_TECH_AWAY_LOSS = "technical_away_loss"
KIND_CANCELLED = "cancelled"
RESULT_KINDS: tuple[str, ...] = (
    KIND_NORMAL,
    KIND_TECH_HOME_LOSS,
    KIND_TECH_AWAY_LOSS,
    KIND_CANCELLED,
)
KIND_LABELS: dict[str, str] = {
    KIND_NORMAL: "Обычный результат",
    KIND_TECH_HOME_LOSS: "Техническое поражение хозяев (0:3)",
    KIND_TECH_AWAY_LOSS: "Техническое поражение гостей (3:0)",
    KIND_CANCELLED: "Матч отменён (без результата)",
}
# Стандартный счёт технического поражения: 0:3 в пользу соперника.
TECH_LOSS_SCORE: tuple[int, int] = (0, 3)

SOURCE_OCR = "ocr"
SOURCE_MANUAL = "manual"
SOURCE_TECHNICAL = "technical"
RESULT_SOURCES: tuple[str, ...] = (SOURCE_OCR, SOURCE_MANUAL, SOURCE_TECHNICAL)

HALVES: tuple[int, int] = (1, 2)
HALF_LABELS: dict[int, str] = {1: "1-й тайм", 2: "2-й тайм"}

MAX_SCORE = 99
MAX_PLAYER_STAT = 99
MAX_NICKNAME_LENGTH = 40
MAX_POSITION_LENGTH = 16
MAX_PLAYERS_PER_TEAM = 32
MAX_POSSESSION = 100.0
POSSESSION_TOLERANCE = 1.0

# Состав 4×4: 1 вратарь, 1 центральный полузащитник, 2 нападающих.
STANDARD_LINEUP_COUNTS: dict[str, int] = {"GK": 1, "CM": 1, "ST": 2}
POSITION_GROUP_LABELS: dict[str, str] = {
    "GK": "ГК (вратарь)",
    "CM": "ЦП (центральный полузащитник)",
    "ST": "НАП (нападающий)",
    "OTHER": "другая позиция",
}
POSITION_ALIASES: dict[str, str] = {
    "gk": "GK",
    "гк": "GK",
    "вр": "GK",
    "вратарь": "GK",
    "goalkeeper": "GK",
    "cm": "CM",
    "цп": "CM",
    "центральный полузащитник": "CM",
    "midfielder": "CM",
    "st": "ST",
    "нап": "ST",
    "нап.": "ST",
    "нападающий": "ST",
    "форвард": "ST",
    "striker": "ST",
    "forward": "ST",
}
# Варианты записи позиций для подсказок интерфейса.
POSITION_HINTS: tuple[str, ...] = ("ГК", "ЦП", "НАП")

# Ограничения загрузки/распознавания скриншотов.
MAX_SCREENSHOT_BYTES = 10 * 1024 * 1024
MIN_SCREENSHOT_BYTES = 64
OCR_TIMEOUT_SECONDS = 60.0
OCR_MAX_CONCURRENT = 2
OCR_MAX_IMAGE_SIDE = 2400
OCR_MIN_UPSCALE_SIDE = 900
SCREENSHOT_EXTENSIONS: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".webp", ".bmp")


def position_group(position: str) -> str:
    """Каноническая группа позиции: GK / CM / ST / OTHER."""
    cleaned = " ".join((position or "").split()).strip(".,").casefold()
    if not cleaned:
        return ""
    if cleaned in POSITION_ALIASES:
        return POSITION_ALIASES[cleaned]
    if cleaned.startswith(("gk", "гк", "вр")):
        return "GK"
    if cleaned.startswith(("cm", "цп")):
        return "CM"
    if cleaned.startswith(("st", "нап", "фор")):
        return "ST"
    return "OTHER"


def normalize_nickname(value: str) -> str:
    """Нормализует никнейм для сравнения: регистр, пробелы, невидимые символы."""
    cleaned = "".join(
        char for char in str(value or "") if char not in "\u200b\u200c\u200d\ufeff"
    )
    return " ".join(cleaned.split()).strip()


def nickname_key(value: str) -> str:
    return normalize_nickname(value).casefold()


@dataclass(slots=True)
class HalfDraft:
    half: int
    home_score: int | None = 0
    away_score: int | None = 0
    left_side: str | None = None
    left_abbreviation: str = ""
    right_abbreviation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "half": int(self.half),
            "home_score": self.home_score,
            "away_score": self.away_score,
            "left_side": self.left_side,
            "left_abbreviation": self.left_abbreviation,
            "right_abbreviation": self.right_abbreviation,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], half: int) -> HalfDraft:
        return cls(
            half=half,
            home_score=None if data.get("home_score", 0) is None else int(data.get("home_score", 0) or 0),
            away_score=None if data.get("away_score", 0) is None else int(data.get("away_score", 0) or 0),
            left_side=data.get("left_side") if data.get("left_side") in SIDES else None,
            left_abbreviation=str(data.get("left_abbreviation", "") or ""),
            right_abbreviation=str(data.get("right_abbreviation", "") or ""),
        )


@dataclass(slots=True)
class TeamHalfDraft:
    half: int
    side: str
    possession: float | None = None
    shots: int | None = None
    shots_on_target: int | None = None
    mvp_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "half": int(self.half),
            "side": self.side,
            "possession": self.possession,
            "shots": self.shots,
            "shots_on_target": self.shots_on_target,
            "mvp_name": self.mvp_name,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TeamHalfDraft:
        possession = data.get("possession")
        return cls(
            half=int(data.get("half", 1)),
            side=data.get("side", SIDE_HOME),
            possession=float(possession) if possession is not None else None,
            shots=int(data["shots"]) if data.get("shots") is not None else None,
            shots_on_target=(
                int(data["shots_on_target"])
                if data.get("shots_on_target") is not None
                else None
            ),
            mvp_name=str(data.get("mvp_name", "") or ""),
        )


@dataclass(slots=True)
class PlayerDraft:
    key: str
    nickname: str
    team_side: str
    position: str = ""
    goals: int = 0
    assists: int = 0
    saves: int = 0
    halves: tuple[int, ...] = (1, 2)
    half_stats: dict[str, dict[str, int | None]] = field(default_factory=dict)
    position_by_half: dict[str, str] = field(default_factory=dict)
    source_side: str = ""
    confidence: float = 1.0
    note: str = ""
    confirmed_halves: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "nickname": self.nickname,
            "team_side": self.team_side,
            "position": self.position,
            "goals": int(self.goals),
            "assists": int(self.assists),
            "saves": int(self.saves),
            "halves": [int(item) for item in self.halves],
            "half_stats": {
                str(half): {name: value for name, value in values.items()}
                for half, values in self.half_stats.items()
            },
            "position_by_half": {
                str(half): value for half, value in self.position_by_half.items()
            },
            "source_side": self.source_side,
            "confidence": float(self.confidence),
            "note": self.note,
            "confirmed_halves": list(self.confirmed_halves),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PlayerDraft:
        halves_raw = data.get("halves")
        if halves_raw is None:
            halves_raw = HALVES
        halves = tuple(sorted({int(item) for item in halves_raw if int(item) in HALVES}))
        half_stats: dict[str, dict[str, int | None]] = {}
        for half, values in (data.get("half_stats") or {}).items():
            if not isinstance(values, dict):
                continue
            half_stats[str(half)] = {
                "goals": _opt_int(values.get("goals")),
                "assists": _opt_int(values.get("assists")),
                "saves": _opt_int(values.get("saves")),
            }
        return cls(
            key=str(data.get("key", "")),
            nickname=str(data.get("nickname", "")),
            team_side=data.get("team_side") if data.get("team_side") in SIDES else SIDE_HOME,
            position=str(data.get("position", "") or ""),
            goals=int(data.get("goals", 0) or 0),
            assists=int(data.get("assists", 0) or 0),
            saves=int(data.get("saves", 0) or 0),
            halves=(halves or HALVES) if halves_raw else (),
            half_stats=half_stats,
            position_by_half={
                str(half): str(value)
                for half, value in (data.get("position_by_half") or {}).items()
                if str(value)
            },
            source_side=str(data.get("source_side", "") or ""),
            confidence=float(data.get("confidence", 1.0) or 0.0),
            note=str(data.get("note", "") or ""),
            confirmed_halves=tuple(item for item in (data.get("confirmed_halves") or []) if item in HALVES),
        )

    def stat_in_half(self, half: int, name: str) -> int | None:
        values = self.half_stats.get(str(half))
        if not values:
            return None
        return values.get(name)

    def position_for_half(self, half: int) -> str:
        value = self.position_by_half.get(str(half))
        if value:
            return value
        return self.position


def _opt_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class SubstitutionDraft:
    team_side: str
    half: int
    player_out: str
    player_in: str
    position: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "team_side": self.team_side,
            "half": int(self.half),
            "player_out": self.player_out,
            "player_in": self.player_in,
            "position": self.position,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SubstitutionDraft:
        return cls(
            team_side=data.get("team_side") if data.get("team_side") in SIDES else SIDE_HOME,
            half=int(data.get("half", 2)),
            player_out=str(data.get("player_out", "") or ""),
            player_in=str(data.get("player_in", "") or ""),
            position=str(data.get("position", "") or ""),
            note=str(data.get("note", "") or ""),
        )


@dataclass(slots=True)
class DraftPayload:
    """Полное редактируемое содержимое черновика результата матча."""

    match_id: int
    home_label: str = ""
    away_label: str = ""
    halves: list[HalfDraft] = field(default_factory=list)
    players: list[PlayerDraft] = field(default_factory=list)
    team_stats: list[TeamHalfDraft] = field(default_factory=list)
    substitutions: list[SubstitutionDraft] = field(default_factory=list)
    # Примечания OCR/валидации, не привязанные к конкретному полю.
    notes: list[str] = field(default_factory=list)
    ratings: dict[str, Any] = field(default_factory=dict)
    rating_overrides: dict[str, int] = field(default_factory=dict)
    mvp_override: str | None = None

    def __post_init__(self) -> None:
        if not self.halves:
            self.halves = [HalfDraft(half=1), HalfDraft(half=2)]
        by_half = {item.half: item for item in self.halves}
        for half in HALVES:
            if half not in by_half:
                self.halves.append(HalfDraft(half=half))
        self.halves.sort(key=lambda item: item.half)

    def half(self, half: int) -> HalfDraft:
        for item in self.halves:
            if item.half == half:
                return item
        created = HalfDraft(half=half)
        self.halves.append(created)
        self.halves.sort(key=lambda item: item.half)
        return created

    def total_score(self) -> tuple[int | None, int | None]:
        home = [item.home_score for item in self.halves]
        away = [item.away_score for item in self.halves]
        return (
            None if None in home else sum(value for value in home if value is not None),
            None if None in away else sum(value for value in away if value is not None),
        )

    def team_stat(self, half: int, side: str) -> TeamHalfDraft:
        for item in self.team_stats:
            if item.half == half and item.side == side:
                return item
        created = TeamHalfDraft(half=half, side=side)
        self.team_stats.append(created)
        return created

    def get_team_stat(self, half: int, side: str) -> TeamHalfDraft | None:
        for item in self.team_stats:
            if item.half == half and item.side == side:
                return item
        return None

    def players_for(self, side: str) -> list[PlayerDraft]:
        return [item for item in self.players if item.team_side == side]

    def player(self, key: str) -> PlayerDraft | None:
        for item in self.players:
            if item.key == key:
                return item
        return None

    def next_player_index(self) -> int:
        used: set[int] = set()
        for item in self.players:
            if item.key.startswith("p") and item.key[1:].isdigit():
                used.add(int(item.key[1:]))
        return max(used, default=0) + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "match_id": int(self.match_id),
            "home_label": self.home_label,
            "away_label": self.away_label,
            "halves": [item.to_dict() for item in self.halves],
            "players": [item.to_dict() for item in self.players],
            "team_stats": [item.to_dict() for item in self.team_stats],
            "substitutions": [item.to_dict() for item in self.substitutions],
            "notes": list(self.notes),
            "ratings": self.ratings,
            "rating_overrides": self.rating_overrides,
            "mvp_override": self.mvp_override,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, match_id: int | None = None) -> DraftPayload:
        raw_halves = data.get("halves") or []
        halves: list[HalfDraft] = []
        for index, item in enumerate(raw_halves):
            if isinstance(item, dict):
                halves.append(HalfDraft.from_dict(item, int(item.get("half", index + 1))))
        payload = cls(
            match_id=int(match_id if match_id is not None else data.get("match_id", 0) or 0),
            home_label=str(data.get("home_label", "") or ""),
            away_label=str(data.get("away_label", "") or ""),
            halves=halves,
            players=[
                PlayerDraft.from_dict(item)
                for item in (data.get("players") or [])
                if isinstance(item, dict)
            ],
            team_stats=[
                TeamHalfDraft.from_dict(item)
                for item in (data.get("team_stats") or [])
                if isinstance(item, dict)
            ],
            substitutions=[
                SubstitutionDraft.from_dict(item)
                for item in (data.get("substitutions") or [])
                if isinstance(item, dict)
            ],
            notes=[str(item) for item in (data.get("notes") or [])],
            ratings=dict(data.get("ratings") or {}),
            rating_overrides={key: value for key, value in (data.get("rating_overrides") or {}).items()
                              if type(value) is int and 30 <= value <= 100},
            mvp_override=data.get("mvp_override"),
        )
        return payload


def new_draft_payload(
    match_id: int,
    *,
    home_label: str,
    away_label: str,
    home_score: int = 0,
    away_score: int = 0,
) -> DraftPayload:
    """Пустой черновик ручного ввода: два тайма и пустые составы."""
    return DraftPayload(
        match_id=match_id,
        home_label=home_label,
        away_label=away_label,
        halves=[
            HalfDraft(half=1, home_score=home_score, away_score=away_score),
            HalfDraft(half=2),
        ],
    )


def lineups_from_payload(payload: DraftPayload) -> list[dict[str, Any]]:
    """Преобразует игроков черновика в строки составов (позиция по таймам)."""
    rows: list[dict[str, Any]] = []
    order = 0
    for side in SIDES:
        for player in payload.players_for(side):
            if not player.halves:
                continue
            order += 1
            halves = sorted(set(player.halves))
            first_pos = player.position_for_half(halves[0]) or player.position
            split = any(
                (player.position_for_half(half) or player.position) != first_pos
                for half in halves
            )
            if split:
                groups = [
                    (
                        half,
                        player.position_for_half(half) or player.position,
                    )
                    for half in halves
                ]
                sorted_positions = sorted(set(pos for _, pos in groups))
                if len(sorted_positions) > 1:
                    for pos in sorted_positions:
                        pos_halves = [half for half, value in groups if value == pos]
                        rows.append(
                            {
                                "team_side": side,
                                "player_key": player.key,
                                "nickname": player.nickname,
                                "position": pos or "—",
                                "half_from": min(pos_halves),
                                "half_to": max(pos_halves),
                                "sort_order": order,
                            }
                        )
                    continue
            rows.append(
                {
                    "team_side": side,
                    "player_key": player.key,
                    "nickname": player.nickname,
                    "position": first_pos or "—",
                    "half_from": min(halves),
                    "half_to": max(halves),
                    "sort_order": order,
                }
            )
    return rows
