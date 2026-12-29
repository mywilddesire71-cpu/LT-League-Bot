"""Versioned match ratings for Touch Football."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from services.result_models import HALVES, SIDE_HOME, DraftPayload, nickname_key, position_group

POSITIONS = ("GK", "CM", "ST")
POSITION_LABELS = {"GK": "ГК", "CM": "ЦП", "ST": "НАП"}
DEFAULT_FORMULA = {
    "base": "6.0", "minimum": "3.0", "maximum": "10.0",
    "win": "0.25", "draw": "0", "loss": "-0.25",
    "goals_full": "3", "assists_full": "3", "saves_full": "8",
    "tail_weight": "0.5", "conceded_limit": "6",
    "GK": {"goals": "0.95", "assists": "0.65", "saves": "0.24", "conceded": "0.12", "clean_sheet": "0.45"},
    "CM": {"goals": "0.80", "assists": "0.60", "saves": "0.15", "conceded": "0.05", "clean_sheet": "0.15"},
    "ST": {"goals": "0.70", "assists": "0.50", "saves": "0.10", "conceded": "0.03", "clean_sheet": "0.05"},
}


def _decimal(value: Any) -> Decimal:
    try:
        number = Decimal(str(value).strip().replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError(f"Некорректное число: {value}.") from exc
    if not number.is_finite() or abs(number) > 100 or number.as_tuple().exponent < -4:
        raise ValueError("Укажите число от −100 до 100, до четырёх знаков после запятой.")
    return number


def validate_formula(values: dict) -> dict:
    """Canonical JSON-compatible settings, with decimal strings throughout."""
    result: dict = {}
    for key, default in DEFAULT_FORMULA.items():
        try:
            if isinstance(default, dict):
                position = {field: _decimal(values[key][field]) for field in default}
                if any(not 0 <= item <= 10 for item in position.values()):
                    raise ValueError("Позиционные коэффициенты должны быть от 0 до 10.")
                result[key] = {field: str(number) for field, number in position.items()}
            else:
                number = _decimal(values[key])
                if (key.endswith("_full") or key == "conceded_limit") and (number < 0 or number != int(number)):
                    raise ValueError(f"{key}: требуется неотрицательное целое.")
                result[key] = str(number)
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Отсутствует параметр {key}.") from exc
    low, high, base = (_decimal(result[key]) for key in ("minimum", "maximum", "base"))
    if not 3 <= low <= base <= high <= 10 or any(value * 10 != int(value * 10) for value in (low, high)):
        raise ValueError("Пределы укажите с точностью до десятых: 3.0 ≤ минимум ≤ база ≤ максимум ≤ 10.0.")
    if not 0 <= _decimal(result["tail_weight"]) <= 1:
        raise ValueError("Вес последующих действий должен быть от 0 до 1.")
    return result


@dataclass(frozen=True, slots=True)
class RatingFormula:
    version: int
    values: dict


def rating_key(value: Decimal) -> int:
    return int((value * 10).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def calculate_rating(
    formula: RatingFormula, position: str, *, goals: int, assists: int, saves: int,
    team_score: int, opponent_score: int, conceded: int = 0, clean_sheet: bool = False,
) -> tuple[Decimal, int]:
    cfg = formula.values
    weights = cfg.get(position, cfg["CM"])
    rating = Decimal(cfg["base"])
    for name, count in (("goals", goals), ("assists", assists), ("saves", saves)):
        threshold = int(Decimal(cfg[f"{name}_full"]))
        effective = min(count, threshold) + max(0, count - threshold) * Decimal(cfg["tail_weight"])
        rating += effective * Decimal(weights[name])
    outcome = "win" if team_score > opponent_score else "loss" if team_score < opponent_score else "draw"
    rating += Decimal(cfg[outcome])
    # Unknown positions use neutral attacking coefficients, without positional defence adjustments.
    if position in POSITIONS:
        rating -= min(conceded, int(Decimal(cfg["conceded_limit"]))) * Decimal(weights["conceded"])
        if clean_sheet and opponent_score == 0:
            rating += Decimal(weights["clean_sheet"])
    return rating, rating_key(max(Decimal(cfg["minimum"]), min(Decimal(cfg["maximum"]), rating)))


def match_ratings(payload: DraftPayload, formula: RatingFormula) -> dict:
    scores = payload.total_score()
    if None in scores:
        return {"version": formula.version}
    home_score, away_score = scores
    assert home_score is not None and away_score is not None
    rows = {}
    for player in payload.players:
        if player.team_side not in ("home", "away"):
            continue
        if any(type(value) is not int or value < 0 for value in (player.goals, player.assists, player.saves)):
            continue
        is_home = player.team_side == SIDE_HOME
        team_score, opponent_score = (home_score, away_score) if is_home else (away_score, home_score)
        nickname = nickname_key(player.nickname)
        partial = {
            sub.half for sub in payload.substitutions if sub.team_side == player.team_side
            and nickname in (nickname_key(sub.player_in), nickname_key(sub.player_out))
        }
        confirmed = set(player.confirmed_halves).intersection(HALVES)
        full = confirmed if confirmed == set(HALVES) else confirmed - partial
        conceded = sum((payload.half(half).away_score if is_home else payload.half(half).home_score) or 0
                       for half in full)
        raw, value = calculate_rating(
            formula, position_group(player.position), goals=player.goals, assists=player.assists,
            saves=player.saves, team_score=team_score, opponent_score=opponent_score,
            conceded=conceded, clean_sheet=bool(full),
        )
        override = payload.rating_overrides.get(player.key)
        rows[player.key] = {"raw": str(raw), "automatic": value, "value": value if override is None else override}
    ranking = {key: Decimal(row["raw"]) for key, row in rows.items()}
    best = max(ranking.values(), default=0)
    leaders = sorted(key for key, value in ranking.items() if value == best)
    manual = payload.mvp_override if payload.mvp_override in rows else None
    return {"version": formula.version, "players": rows,
            "mvp": manual or (leaders[0] if len(leaders) == 1 else None), "ties": leaders if len(leaders) > 1 else [],
            "mvp_override": manual, "overrides": {key: value for key, value in payload.rating_overrides.items()
                                                  if key in rows},
            "participation": {player.key: list(player.confirmed_halves) for player in payload.players}}
