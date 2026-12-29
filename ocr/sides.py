"""Определение сторон скриншота (левая/правая команда) по сокращениям и алиасам.

Сокращения на скриншотах могут отличаться от названий клубов в БД, а во втором
тайме команды могут поменяться сторонами. Поэтому каждая половина скриншота
определяется отдельно; при неоднозначности возвращается None — администратор
подтверждает сторону вручную (никаких угадываний).
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from services.result_models import SIDE_AWAY, SIDE_HOME

# Латинские буквы, визуально совпадающие с кириллическими (и наоборот), — OCR
# часто путает алфавит в коротких сокращениях. Заменяем только для сравнения.
_LAT_TO_CYR = str.maketrans(
    {
        "a": "а",
        "b": "в",
        "c": "с",
        "e": "е",
        "h": "н",
        "k": "к",
        "m": "м",
        "o": "о",
        "p": "р",
        "t": "т",
        "x": "х",
        "y": "у",
    }
)

_PUNCTUATION = " \t\r\n.,:;!?|/\\-_—–•·\"'«»()[]{}"


def normalize_team_token(value: str) -> str:
    """Нормализует обозначение команды: регистр, пробелы, пунктуация по краям."""
    text = " ".join(str(value or "").replace("\u00a0", " ").split())
    text = text.strip(_PUNCTUATION).casefold()
    # Убираем точки внутри сокращений вида «М.С.» → «мс».
    text = re.sub(r"(?<=\w)\.(?=\w)", "", text)
    return text.strip(_PUNCTUATION)


def team_token_keys(value: str) -> set[str]:
    base = normalize_team_token(value)
    if not base:
        return set()
    swapped = base.translate(_LAT_TO_CYR)
    keys: set[str] = set()
    for item in (base, swapped):
        keys.add(item)
        keys.add(item.replace(" ", ""))
    return {item for item in keys if item}


def team_keys(tokens: Iterable[str]) -> set[str]:
    keys: set[str] = set()
    for token in tokens:
        keys |= team_token_keys(token)
    return keys


def _match_side(
    token: str, home_keys: set[str], away_keys: set[str]
) -> tuple[str | None, bool]:
    """Возвращает (сторона, была ли неоднозначность)."""
    keys = team_token_keys(token)
    if not keys:
        return None, False
    home_hit = bool(keys & home_keys)
    away_hit = bool(keys & away_keys)
    if home_hit and away_hit:
        return None, True
    if home_hit:
        return SIDE_HOME, False
    if away_hit:
        return SIDE_AWAY, False
    return None, False


def resolve_left_side(
    left_abbreviation: str,
    right_abbreviation: str,
    *,
    home_tokens: Iterable[str],
    away_tokens: Iterable[str],
) -> str | None:
    """Определяет, какая команда (home/away) слева на скриншоте.

    Сравниваются оба обозначения (слева и справа) с названиями/алиасами команд.
    Если ни одно не совпало, оба совпали противоречиво или совпадение
    неоднозначно — возвращается None, и администратор выбирает сторону вручную.
    """
    home = team_keys(home_tokens)
    away = team_keys(away_tokens)
    if not home or not away:
        return None
    left_side, left_ambiguous = _match_side(left_abbreviation, home, away)
    right_side, right_ambiguous = _match_side(right_abbreviation, home, away)
    if left_ambiguous or right_ambiguous:
        return None
    if left_side is not None and right_side is not None:
        if left_side == right_side:
            return None  # обе стороны указывают на одну команду — доверять нельзя
        return left_side
    if left_side is not None:
        return left_side
    if right_side is not None:
        return SIDE_AWAY if right_side == SIDE_HOME else SIDE_HOME
    return None


def resolve_side_by_token(
    token: str, *, home_tokens: Iterable[str], away_tokens: Iterable[str]
) -> str | None:
    """Определяет команду по одному обозначению (для ручного выбора стороны)."""
    side, ambiguous = _match_side(token, team_keys(home_tokens), team_keys(away_tokens))
    return None if ambiguous else side


__all__ = [
    "normalize_team_token",
    "resolve_left_side",
    "resolve_side_by_token",
    "team_keys",
    "team_token_keys",
]
