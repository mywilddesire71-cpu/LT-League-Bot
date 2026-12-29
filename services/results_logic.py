"""Чистая доменная логика Phase 04: объединение таймов, правки, валидация.

Модуль не обращается к SQLite, Telegram и OCR-движкам: на входе — черновик
(`DraftPayload`) или разобранные OCR-данные таймов (обычные dict), на выходе —
новый черновик и списки предупреждений/ошибок. Это позволяет тестировать
правила без реальных скриншотов и без запуска бота.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from services.result_models import (
    HALF_LABELS,
    HALVES,
    KIND_CANCELLED,
    KIND_NORMAL,
    KIND_TECH_AWAY_LOSS,
    KIND_TECH_HOME_LOSS,
    MAX_NICKNAME_LENGTH,
    MAX_PLAYER_STAT,
    MAX_PLAYERS_PER_TEAM,
    MAX_POSITION_LENGTH,
    MAX_POSSESSION,
    MAX_SCORE,
    POSITION_HINTS,
    POSSESSION_TOLERANCE,
    RESULT_KINDS,
    SIDE_AWAY,
    SIDE_HOME,
    SIDE_LABELS,
    SIDES,
    STANDARD_LINEUP_COUNTS,
    TECH_LOSS_SCORE,
    DraftPayload,
    HalfDraft,
    PlayerDraft,
    SubstitutionDraft,
    TeamHalfDraft,
    nickname_key,
    normalize_nickname,
    position_group,
)

KIND_LABELS: dict[str, str] = {
    KIND_NORMAL: "Обычный результат",
    KIND_TECH_HOME_LOSS: "Техническое поражение хозяев (0:3)",
    KIND_TECH_AWAY_LOSS: "Техническое поражение гостей (3:0)",
    KIND_CANCELLED: "Матч отменён",
}

OTHER_SIDE = {SIDE_HOME: SIDE_AWAY, SIDE_AWAY: SIDE_HOME}


class ResultDraftError(ValueError):
    """Некорректные данные черновика результата (понятное администратору сообщение)."""


@dataclass(slots=True)
class ValidationReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def has_warnings(self) -> bool:
        return bool(self.warnings)


@dataclass(slots=True)
class LineupEntry:
    team_side: str
    nickname: str
    position: str
    halves: tuple[int, ...] | None = None


@dataclass(slots=True)
class LineupParseResult:
    entries: list[LineupEntry | SubstitutionDraft] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# --- Никнеймы и похожесть ----------------------------------------------------


def nicknames_similar(left: str, right: str) -> bool:
    """Похожи ли никнеймы (для предупреждения, но не для автозамены)."""
    a, b = nickname_key(left), nickname_key(right)
    if not a or not b or a == b:
        return False
    if min(len(a), len(b)) >= 3 and (a in b or b in a):
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.8


def find_similar_players(
    payload: DraftPayload, side: str, nickname: str, *, exclude_key: str = ""
) -> list[PlayerDraft]:
    return [
        item
        for item in payload.players
        if item.team_side == side
        and item.key != exclude_key
        and nicknames_similar(item.nickname, nickname)
    ]


# --- Объединение распознанных таймов ----------------------------------------

_PARSED_STAT_NAMES = ("goals", "assists", "saves")
_STAT_LABELS: dict[str, str] = {"goals": "голы", "assists": "ассисты", "saves": "сейвы"}


def _parsed_player_side(row: dict[str, Any], left_side: str | None) -> str | None:
    side = row.get("team_side")
    if side in SIDES:
        return side
    source = row.get("source_side")
    if source not in ("left", "right") or left_side not in SIDES:
        return None
    return left_side if source == "left" else OTHER_SIDE[left_side]


def _add_parsed_player(
    payload: DraftPayload,
    *,
    half: int,
    side: str,
    row: dict[str, Any],
    warnings: list[str],
) -> None:
    nickname = normalize_nickname(str(row.get("nickname", "")))
    if not nickname:
        warnings.append(f"{HALF_LABELS[half]}: строка игрока без никнейма пропущена.")
        return
    nickname = nickname[:MAX_NICKNAME_LENGTH]
    values: dict[str, int | None] = {}
    for name in _PARSED_STAT_NAMES:
        raw = row.get(name)
        values[name] = int(raw) if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else None
    missing = [_STAT_LABELS[name] for name, value in values.items() if value is None]
    if missing:
        warnings.append(
            f"{HALF_LABELS[half]}: у игрока «{nickname}» ({SIDE_LABELS[side]}) "
            f"не распознаны: {', '.join(missing)}. Проверьте значения вручную."
        )

    key = nickname_key(nickname)
    same_side = payload.players_for(side)
    exact = [item for item in same_side if nickname_key(item.nickname) == key]
    if exact:
        if str(half) in exact[0].half_stats:
            warnings.append(
                f"{HALF_LABELS[half]}: игрок «{nickname}» ({SIDE_LABELS[side]}) "
                "встречается в распознавании дважды — добавлена отдельная запись."
            )
        else:
            existing = exact[0]
            existing.half_stats[str(half)] = dict(values)
            existing.halves = tuple(sorted(set(existing.halves) | {half}))
            existing.confidence = min(
                float(existing.confidence), float(row.get("confidence", 1.0) or 1.0)
            )
            recalculate_totals(payload)
            return
    similar = find_similar_players(payload, side, nickname)
    player = PlayerDraft(
        key=f"p{payload.next_player_index()}",
        nickname=nickname,
        team_side=side,
        position="",
        half_stats={str(half): dict(values)},
        halves=(half,),
        source_side=str(row.get("source_side", "") or ""),
        confidence=float(row.get("confidence", 1.0) or 1.0),
    )
    payload.players.append(player)
    if similar:
        variants = ", ".join(f"«{item.nickname}»" for item in similar[:3])
        warnings.append(
            f"Никнейм «{nickname}» ({SIDE_LABELS[side]}, {HALF_LABELS[half]}) похож на "
            f"уже добавленного игрока: {variants}. Автоматически не объединено — "
            "проверьте и при необходимости используйте «Объединить записи»."
        )
    recalculate_totals(payload)


def _side_for_parsed_team_stats(
    raw_side: str, left_side: str | None
) -> str | None:
    if raw_side in SIDES:
        return raw_side
    if raw_side in ("left", "right") and left_side in SIDES:
        return left_side if raw_side == "left" else OTHER_SIDE[left_side]
    return None


def apply_touch_football_players(
    payload: DraftPayload, half: int, parsed: Mapping[str, Any],
) -> list[str]:
    """Заполняет пропуски только при точном и уникальном совпадении с составом."""
    warnings: list[str] = []
    prefix = f"{HALF_LABELS[half]}: подтвердите игрока "
    payload.notes[:] = [note for note in payload.notes if not note.startswith(prefix)]

    def roster_match(nickname: str, details: str) -> PlayerDraft | None:
        key = nickname_key(nickname)
        candidates = [
            player for player in payload.players
            if player.note in ("lineup", "manual") and half in player.halves
        ]
        exact = [player for player in candidates if nickname_key(player.nickname) == key]
        if len(exact) == 1:
            return exact[0]
        similar = exact or [player for player in candidates if nicknames_similar(nickname, player.nickname)]
        options = ", ".join(f"«{player.nickname}» ({SIDE_LABELS[player.team_side]})" for player in similar)
        hint = f" Возможные совпадения: {options}." if options else ""
        warnings.append(
            f"{prefix}«{nickname}» ({details}) по составу "
            f"и внесите данные в его карточку.{hint}"
        )
        return None

    for row in parsed.get("players") or []:
        if not isinstance(row, Mapping) or not (nickname := str(row.get("nickname") or "")):
            continue
        details = ", ".join(f"{_STAT_LABELS[stat]}: {row[stat]}" for stat in _PARSED_STAT_NAMES
                            if type(row.get(stat)) is int)
        if not details or (player := roster_match(nickname, details)) is None:
            continue
        stats = player.half_stats.setdefault(str(half), {})
        for stat in _PARSED_STAT_NAMES:
            value = row.get(stat)
            if type(value) is int and 0 <= value <= MAX_PLAYER_STAT and stats.get(stat) is None:
                stats[stat] = value
    if (mvp := str(parsed.get("mvp_name") or "")) and (player := roster_match(mvp, "MVP")):
        target = payload.team_stat(half, player.team_side)
        if not target.mvp_name:
            target.mvp_name = player.nickname
    recalculate_totals(payload)
    return list(dict.fromkeys(warnings))


def apply_parsed_half(
    payload: DraftPayload,
    half: int,
    parsed: Mapping[str, Any],
    *,
    reset_stats: bool = True,
) -> list[str]:
    """Применяет распознанный тайм к черновику, не затрагивая другой тайм.

    Статистика тайма перезаписывается; игроки, добавленные только из этого
    тайма, заменяются новыми распознанными записями; у игроков обоих таймов
    обновляется только разбивка этого тайма. Ручные записи и данные другого
    тайма сохраняются. Требует определённой стороны (`left_side`).
    """
    if half not in HALVES:
        raise ResultDraftError("Тайм должен быть 1 или 2.")
    if not isinstance(parsed, Mapping):
        raise ResultDraftError(f"Нет распознанных данных для {HALF_LABELS[half].lower()}.")
    left_side = parsed.get("left_side")
    if left_side not in SIDES:
        raise ResultDraftError(
            f"Для {HALF_LABELS[half].lower()} не определено, какой клуб слева, "
            "а какой справа. Уточните стороны перед объединением."
        )
    warnings: list[str] = []
    half_draft = payload.half(half)
    half_draft.left_side = left_side
    half_draft.home_score = _clamp_score_local(parsed.get("home_score"))
    half_draft.away_score = _clamp_score_local(parsed.get("away_score"))
    half_draft.left_abbreviation = str(parsed.get("left_abbreviation", "") or "")
    half_draft.right_abbreviation = str(parsed.get("right_abbreviation", "") or "")
    for item in parsed.get("warnings") or []:
        text = str(item).strip()
        if text and text not in warnings:
            warnings.append(text)

    half_key = str(half)
    if reset_stats:
        payload.team_stats = [item for item in payload.team_stats if item.half != half]
    raw_team_stats = parsed.get("team_stats") or {}
    if isinstance(raw_team_stats, Mapping):
        for raw_side, stats in raw_team_stats.items():
            if not isinstance(stats, Mapping):
                continue
            side = _side_for_parsed_team_stats(str(raw_side), left_side)
            if side is None:
                continue
            target = payload.team_stat(half, side)
            target.possession = _optional_float(stats.get("possession"))
            target.shots = _optional_int(stats.get("shots"))
            target.shots_on_target = _optional_int(stats.get("shots_on_target"))
            target.mvp_name = normalize_nickname(str(stats.get("mvp_name", "") or ""))

    if reset_stats:
        kept: list[PlayerDraft] = []
        for player in payload.players:
            auto = player.note not in ("manual", "lineup")
            only_this_half = (
                auto
                and set(player.halves) == {half}
                and bool(player.half_stats)
                and set(player.half_stats) == {half_key}
            )
            if only_this_half:
                payload.rating_overrides.pop(player.key, None)
                if payload.mvp_override == player.key:
                    payload.mvp_override = None
                continue
            removed = player.half_stats.pop(half_key, {})
            if parsed.get("touch_football"):
                for stat in _PARSED_STAT_NAMES:
                    if removed.get(stat) is not None and all(
                        values.get(stat) is None for values in player.half_stats.values()
                    ):
                        setattr(player, stat, 0)
            if auto and half in player.halves:
                remaining = tuple(item for item in player.halves if item != half)
                if remaining:
                    player.halves = remaining
                elif not player.half_stats:
                    payload.rating_overrides.pop(player.key, None)
                    if payload.mvp_override == player.key:
                        payload.mvp_override = None
                    continue
            kept.append(player)
        payload.players = kept
        recalculate_totals(payload)

    if parsed.get("touch_football"):
        warnings.extend(apply_touch_football_players(payload, half, parsed))
    rows = [] if parsed.get("touch_football") else parsed.get("players") or []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        data = dict(row)
        side = _parsed_player_side(data, left_side)
        if side is None:
            warnings.append(
                f"{HALF_LABELS[half]}: не удалось определить команду игрока "
                f"«{data.get('nickname', '?')}» — строка пропущена."
            )
            continue
        _add_parsed_player(payload, half=half, side=side, row=data, warnings=warnings)
    recalculate_totals(payload)
    for item in warnings:
        if item not in payload.notes:
            payload.notes.append(item)
    return warnings


def merge_parsed_halves(
    *,
    match_id: int,
    home_label: str,
    away_label: str,
    parsed_halves: dict[int, dict[str, Any]],
) -> tuple[DraftPayload, list[str]]:
    """Собирает черновик из разобранных OCR-данных двух таймов.

    `parsed_halves[half]` содержит: `left_side` ('home'/'away'/None),
    `home_score`, `away_score`, `players` (nickname, source_side/team_side,
    goals/assists/saves, confidence), `team_stats` (side -> поля), `warnings`.
    Статистика таймов суммируется только по подтверждённым сторонам; похожие
    никнеймы не объединяются автоматически.
    """
    warnings: list[str] = []
    payload = DraftPayload(
        match_id=match_id,
        home_label=home_label,
        away_label=away_label,
        halves=[HalfDraft(half=1), HalfDraft(half=2)],
    )
    payload.players.clear()
    for half in HALVES:
        parsed = parsed_halves.get(half)
        if not isinstance(parsed, dict):
            raise ResultDraftError(f"Нет распознанных данных для {HALF_LABELS[half].lower()}.")
        left_side = parsed.get("left_side")
        if left_side not in SIDES:
            raise ResultDraftError(
                f"Для {HALF_LABELS[half].lower()} не определено, какой клуб слева, "
                "а какой справа. Уточните стороны перед объединением."
            )
        half_draft = payload.half(half)
        half_draft.left_side = left_side
        half_draft.home_score = _clamp_score_local(parsed.get("home_score"))
        half_draft.away_score = _clamp_score_local(parsed.get("away_score"))
        half_draft.left_abbreviation = str(parsed.get("left_abbreviation", "") or "")
        half_draft.right_abbreviation = str(parsed.get("right_abbreviation", "") or "")

        for item in parsed.get("warnings") or []:
            text = str(item).strip()
            if text and text not in warnings:
                warnings.append(text)

        if parsed.get("touch_football"):
            warnings.extend(apply_touch_football_players(payload, half, parsed))
        rows = [] if parsed.get("touch_football") else parsed.get("players") or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            side = _parsed_player_side(row, left_side)
            if side is None:
                warnings.append(
                    f"{HALF_LABELS[half]}: не удалось определить команду игрока "
                    f"«{row.get('nickname', '?')}» — строка пропущена."
                )
                continue
            _add_parsed_player(payload, half=half, side=side, row=row, warnings=warnings)

        raw_team_stats = parsed.get("team_stats") or {}
        if isinstance(raw_team_stats, dict):
            for raw_side, stats in raw_team_stats.items():
                if not isinstance(stats, dict):
                    continue
                side = _side_for_parsed_team_stats(str(raw_side), left_side)
                if side is None:
                    continue
                target = payload.team_stat(half, side)
                target.possession = _optional_float(stats.get("possession"))
                target.shots = _optional_int(stats.get("shots"))
                target.shots_on_target = _optional_int(stats.get("shots_on_target"))
                target.mvp_name = normalize_nickname(str(stats.get("mvp_name", "") or ""))
    recalculate_totals(payload)
    payload.notes.extend(item for item in warnings if item not in payload.notes)
    return payload, warnings


def _clamp_score_local(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_SCORE else None


def _optional_int(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_float(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def recalculate_totals(payload: DraftPayload) -> None:
    """Пересчитывает суммы игрока из значений по таймам (если они есть)."""
    for player in payload.players:
        if not player.half_stats:
            continue
        for name in _PARSED_STAT_NAMES:
            known = [
                int(values[name])
                for values in player.half_stats.values()
                if isinstance(values, dict) and values.get(name) is not None
            ]
            if known:
                setattr(player, name, sum(known))
        # Позиция по умолчанию — из первого указанного тайма.
        if player.position_by_half and not player.position:
            player.position = next(iter(player.position_by_half.values()))


# --- Ручное редактирование черновика ----------------------------------------


def _parse_non_negative_int(raw: Any, *, title: str, maximum: int = MAX_PLAYER_STAT) -> int:
    text = str(raw).strip()
    if not text or not re.fullmatch(r"\d{1,3}", text):
        raise ResultDraftError(f"{title}: введите целое число от 0 до {maximum}.")
    value = int(text)
    if value < 0 or value > maximum:
        raise ResultDraftError(f"{title}: допустимое значение от 0 до {maximum}.")
    return value


def _team_side_from_token(
    token: str, home_label: str, away_label: str, home_full: str = "", away_full: str = ""
) -> str | None:
    text = normalize_nickname(token).casefold()
    if not text:
        return None
    aliases = {
        "хозяева": SIDE_HOME,
        "хоз": SIDE_HOME,
        "дом": SIDE_HOME,
        "1": SIDE_HOME,
        "home": SIDE_HOME,
        "гости": SIDE_AWAY,
        "гость": SIDE_AWAY,
        "2": SIDE_AWAY,
        "away": SIDE_AWAY,
    }
    if text in aliases:
        return aliases[text]
    candidates: list[str] = []
    for value, side in (
        (home_label, SIDE_HOME),
        (home_full, SIDE_HOME),
        (away_label, SIDE_AWAY),
        (away_full, SIDE_AWAY),
    ):
        if normalize_nickname(value):
            candidates.append((normalize_nickname(value).casefold(), side))
    matches = {side for name, side in candidates if name == text}
    if len(matches) == 1:
        return next(iter(matches))
    return None


def swap_sides(payload: DraftPayload) -> DraftPayload:
    """Меняет стороны home/away местами во всём черновике."""
    for half in payload.halves:
        half.home_score, half.away_score = half.away_score, half.home_score
        if half.left_side in SIDES:
            half.left_side = OTHER_SIDE[half.left_side]
    for player in payload.players:
        player.team_side = OTHER_SIDE[player.team_side]
    for stats in payload.team_stats:
        stats.side = OTHER_SIDE[stats.side]
    for sub in payload.substitutions:
        sub.team_side = OTHER_SIDE[sub.team_side]
    return payload


def edit_player_field(payload: DraftPayload, key: str, field: str, raw: str) -> PlayerDraft:
    player = payload.player(key)
    if player is None:
        raise ResultDraftError("Игрок не найден в черновике (возможно, он уже удалён).")
    if field == "nickname":
        nickname = normalize_nickname(raw)
        if not nickname:
            raise ResultDraftError("Никнейм не может быть пустым.")
        if len(nickname) > MAX_NICKNAME_LENGTH:
            raise ResultDraftError(f"Никнейм длиннее {MAX_NICKNAME_LENGTH} символов.")
        player.nickname = nickname
    elif field == "position":
        position = " ".join(raw.split())
        if not position:
            raise ResultDraftError("Позиция не может быть пустой (например: ГК, ЦП, НАП).")
        if len(position) > MAX_POSITION_LENGTH:
            raise ResultDraftError(f"Позиция длиннее {MAX_POSITION_LENGTH} символов.")
        player.position = position
        player.position_by_half = {}
    elif field == "team_side":
        side = _team_side_from_token(
            raw, payload.home_label, payload.away_label
        )
        if side is None:
            raise ResultDraftError(
                f"Неизвестная команда. Укажите «{payload.home_label}», «{payload.away_label}», "
                "«хозяева» или «гости»."
            )
        player.team_side = side
    elif field in _PARSED_STAT_NAMES:
        value = _parse_non_negative_int(raw, title=_STAT_LABELS[field].capitalize())
        setattr(player, field, value)
        # Ручное изменение итогового значения: разбивка по таймам больше не актуальна.
        for values in player.half_stats.values():
            if isinstance(values, dict):
                values[field] = None
    else:
        raise ResultDraftError(f"Неизвестное поле игрока: {field}.")
    if player.note == "checkin":
        player.note = "manual"
    return player


def delete_player(payload: DraftPayload, key: str) -> PlayerDraft:
    player = payload.player(key)
    if player is None:
        raise ResultDraftError("Игрок уже удалён из черновика.")
    payload.players = [item for item in payload.players if item.key != key]
    payload.rating_overrides.pop(key, None)
    if payload.mvp_override == key:
        payload.mvp_override = None
    return player


def merge_players(payload: DraftPayload, key_a: str, key_b: str) -> PlayerDraft:
    """Объединяет запись B в запись A (только внутри одной команды)."""
    if key_a == key_b:
        raise ResultDraftError("Выберите две разные записи игрока.")
    first = payload.player(key_a)
    second = payload.player(key_b)
    if first is None or second is None:
        raise ResultDraftError("Одна из записей игрока уже удалена.")
    if first.team_side != second.team_side:
        raise ResultDraftError(
            "Объединять можно только записи одной команды. Сначала перенесите игрока "
            "в нужную команду."
        )
    merged_half_stats: dict[str, dict[str, int | None]] = {
        half: dict(values) for half, values in first.half_stats.items()
    }
    for half, values in second.half_stats.items():
        target = merged_half_stats.get(half)
        if target is None:
            merged_half_stats[half] = dict(values)
            continue
        for name, value in values.items():
            current = target.get(name)
            if value is None:
                continue
            target[name] = value if current is None else int(current) + int(value)
    first.half_stats = merged_half_stats
    first.halves = tuple(sorted(set(first.halves) | set(second.halves)))
    first.goals = int(first.goals) + int(second.goals)
    first.assists = int(first.assists) + int(second.assists)
    first.saves = int(first.saves) + int(second.saves)
    if not first.position and second.position:
        first.position = second.position
    for half, value in second.position_by_half.items():
        first.position_by_half.setdefault(half, value)
    if not first.nickname.strip():
        first.nickname = second.nickname
    first.confidence = min(float(first.confidence), float(second.confidence))
    first.note = "merged"
    delete_player(payload, key_b)
    recalculate_totals(payload)
    return first


def add_player_from_text(
    payload: DraftPayload,
    text: str,
    *,
    home_full: str = "",
    away_full: str = "",
) -> PlayerDraft:
    """Добавляет игрока строкой: `Команда | Никнейм | Позиция | голы | ассисты | сейвы`."""
    parts = [part.strip() for part in text.split("|")]
    if len(parts) < 3:
        raise ResultDraftError(
            "Формат: Команда | Никнейм | Позиция | голы | ассисты | сейвы. "
            "Последние три поля можно не указывать (будут 0)."
        )
    side = _team_side_from_token(
        parts[0], payload.home_label, payload.away_label, home_full, away_full
    )
    if side is None:
        raise ResultDraftError(
            f"Команда не распознана: «{parts[0]}». Укажите «{payload.home_label}» "
            f"или «{payload.away_label}» (можно «хозяева»/«гости»)."
        )
    nickname = normalize_nickname(parts[1])
    if not nickname:
        raise ResultDraftError("Никнейм не может быть пустым.")
    if len(nickname) > MAX_NICKNAME_LENGTH:
        raise ResultDraftError(f"Никнейм длиннее {MAX_NICKNAME_LENGTH} символов.")
    if len(payload.players_for(side)) >= MAX_PLAYERS_PER_TEAM:
        raise ResultDraftError(
            f"В команде уже {MAX_PLAYERS_PER_TEAM} игроков — это максимум."
        )
    position = " ".join(parts[2].split())
    if not position:
        raise ResultDraftError("Позиция не может быть пустой (например: ГК, ЦП, НАП).")
    if len(position) > MAX_POSITION_LENGTH:
        raise ResultDraftError(f"Позиция длиннее {MAX_POSITION_LENGTH} символов.")
    stats: list[int] = []
    for index, title in enumerate(("Голы", "Ассисты", "Сейвы")):
        raw = parts[3 + index] if len(parts) > 3 + index else "0"
        stats.append(_parse_non_negative_int(raw or "0", title=title))
    player = PlayerDraft(
        key=f"p{payload.next_player_index()}",
        nickname=nickname,
        team_side=side,
        position=position,
        goals=stats[0],
        assists=stats[1],
        saves=stats[2],
        halves=HALVES,
        note="manual",
    )
    payload.players.append(player)
    return player


# --- Счёт и командная статистика --------------------------------------------

_SCORE_PAIR_RE = re.compile(r"(\d{1,2})\s*[:\-–—xх]\s*(\d{1,2})")
_HALF_SCORE_RE = re.compile(
    r"(?<!\d)([12])\s*(?:-?й|й)?\s*(?:тайм|т)?\s*[:=\-]?\s*(\d{1,2})\s*[:\-–—xх]\s*(\d{1,2})"
)


def parse_score_pair(raw: str, *, maximum: int = MAX_SCORE) -> tuple[int, int]:
    text = (raw or "").strip()
    digits = len(str(maximum))
    match = re.fullmatch(rf"(\d{{1,{digits}}})\s*[:\-–—xх]\s*(\d{{1,{digits}}})", text)
    if not match:
        raise ResultDraftError(f"Счёт нужно указать в формате 5:2 (два целых числа от 0 до {maximum}).")
    home, away = int(match.group(1)), int(match.group(2))
    if home > maximum or away > maximum:
        raise ResultDraftError(f"Счёт должен быть от 0:0 до {maximum}:{maximum}.")
    return home, away


def parse_scores_input(raw: str) -> dict[int, tuple[int, int]]:
    """Разбирает ввод счёта таймов: `5:2, 0:1` или `1т 5:2`, `2т 0:1`."""
    text = " ".join((raw or "").replace(";", ",").split())
    if not text:
        raise ResultDraftError("Введите счёт таймов, например: 5:2, 0:1.")
    result: dict[int, tuple[int, int]] = {}
    consumed: list[tuple[int, int]] = []
    for match in _HALF_SCORE_RE.finditer(text):
        half = int(match.group(1))
        if half in result:
            raise ResultDraftError(f"Счёт {HALF_LABELS[half].lower()} указан дважды.")
        home, away = int(match.group(2)), int(match.group(3))
        if home > MAX_SCORE or away > MAX_SCORE:
            raise ResultDraftError(f"Счёт должен быть от 0:0 до {MAX_SCORE}:{MAX_SCORE}.")
        result[half] = (home, away)
        consumed.append(match.span())
    rest = text
    for start, end in sorted(consumed, reverse=True):
        rest = rest[:start] + " " + rest[end:]
    rest = re.sub(r"[,;]", " ", rest)
    loose = [(int(m.group(1)), int(m.group(2))) for m in _SCORE_PAIR_RE.finditer(rest)]
    # Убираем цифры уже разобранных пар из остатка, чтобы не принять их за новые.
    leftover_tokens = re.findall(r"\d{1,2}", _SCORE_PAIR_RE.sub(" ", rest))
    if leftover_tokens and not loose:
        raise ResultDraftError("Не удалось разобрать счёт. Пример: 5:2, 0:1.")
    free_halves = [half for half in HALVES if half not in result]
    if loose:
        if not consumed and len(loose) == 1:
            raise ResultDraftError(
                "Укажите счёт обоих таймов: «5:2, 0:1» (1-й и 2-й тайм) "
                "или один тайм с пометкой: «2т 0:1»."
            )
        for (home, away), half in zip(loose, free_halves, strict=False):
            if home > MAX_SCORE or away > MAX_SCORE:
                raise ResultDraftError(f"Счёт должен быть от 0:0 до {MAX_SCORE}:{MAX_SCORE}.")
            result[half] = (home, away)
        if len(loose) > len(free_halves):
            raise ResultDraftError("Указано слишком много счётов. Нужны только 1-й и 2-й таймы.")
    if not result:
        raise ResultDraftError("Введите счёт таймов, например: 5:2, 0:1.")
    return result


def apply_scores(payload: DraftPayload, raw: str) -> dict[int, tuple[int, int]]:
    scores = parse_scores_input(raw)
    for half, (home, away) in scores.items():
        target = payload.half(half)
        target.home_score, target.away_score = home, away
    return scores


def _extract_pair_after(text: str, keyword_pattern: str) -> tuple[float, float] | None:
    match = re.search(
        keyword_pattern + r"[^\d]{0,20}(\d{1,3}(?:[.,]\d+)?)\s*%?\s*[:\-–—xх/]\s*"
        r"(\d{1,3}(?:[.,]\d+)?)\s*%?",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    first = float(match.group(1).replace(",", "."))
    second = float(match.group(2).replace(",", "."))
    return first, second


def parse_team_stats_text(payload: DraftPayload, raw: str) -> list[int]:
    """Разбирает строки вида `1т: владение 55:45, удары 10:7, в створ 5:3`.

    Возвращает список затронутых таймов. Значения — в порядке home:away.
    """
    updated: list[int] = []
    errors: list[str] = []
    lines = [line.strip() for line in (raw or "").splitlines() if line.strip()]
    if not lines:
        raise ResultDraftError("Введите командную статистику по таймам.")
    for line in lines:
        if total := re.fullmatch(r"(?:итог|матч)\s*:\s*(.+)", line, re.I):
            _apply_match_stat(payload, total[1])
            updated.append(0)
            continue
        head = re.match(r"^\s*([12])\s*(?:-?й)?\s*(?:тайм|т)?\s*[:=\-]?\s*(.+)$", line, re.I)
        if not head:
            errors.append(f"Строка «{line}»: начните с «1т:» или «2т:».")
            continue
        half = int(head.group(1))
        body = head.group(2)
        parsed_any = False
        on_target = _extract_pair_after(body, r"в\s+створ")
        if on_target is not None:
            for side, value in zip(SIDES, on_target, strict=True):
                payload.team_stat(half, side).shots_on_target = int(round(value))
            body = re.sub(r"в\s+створ[^,;]*", " ", body, flags=re.I)
            parsed_any = True
        shots = _extract_pair_after(body, r"(?<!в\s)(?<!в)удары")
        if shots is not None:
            for side, value in zip(SIDES, shots, strict=True):
                payload.team_stat(half, side).shots = int(round(value))
            body = re.sub(r"удары[^,;]*", " ", body, flags=re.I)
            parsed_any = True
        possession = _extract_pair_after(body, r"владение(?:\s+мячом)?")
        if possession is not None:
            first, second = possession
            if not (0 <= first <= MAX_POSSESSION and 0 <= second <= MAX_POSSESSION):
                errors.append(
                    f"{HALF_LABELS[half]}: владение должно быть в диапазоне от 0 до 100%."
                )
            else:
                for side, value in zip(SIDES, possession, strict=True):
                    payload.team_stat(half, side).possession = round(value, 1)
            parsed_any = True
        if not parsed_any:
            errors.append(
                f"{HALF_LABELS[half]}: не найдено ни «владение», ни «удары», ни «в створ». "
                "Пример: 1т: владение 55:45, удары 10:7, в створ 5:3."
            )
            continue
        updated.append(half)
    if errors:
        raise ResultDraftError("\n".join(errors))
    return sorted(set(updated))


# --- Составы и позиции -------------------------------------------------------

_HALVES_SPEC_RE = re.compile(r"^\s*(1|2|1\s*[-–,]\s*2|1\s*и\s*2)\s*$")
_SUB_RE = re.compile(
    r"^\s*(?:замена|замены|sub)\s*[:\-]?\s*(.+?)\s*(?:->|→|=>|—>)\s*(.+?)"
    r"(?:\s*\(([12])\s*-?\s*й?\s*тайм\))?\s*$",
    re.IGNORECASE,
)


def _parse_halves_spec(raw: str) -> tuple[int, ...]:
    text = " ".join(raw.split())
    if not text:
        return HALVES
    if text in ("1", "2"):
        return (int(text),)
    if re.fullmatch(r"1\s*[-–,]\s*2", text) or text == "1 и 2":
        return HALVES
    raise ResultDraftError(f"Таймы указываются как 1, 2 или 1-2 (получено «{raw}»).")


def parse_lineups_text(
    text: str,
    *,
    home_label: str,
    away_label: str,
    home_full: str = "",
    away_full: str = "",
) -> LineupParseResult:
    """Разбирает текстовый формат составов:

    ```
    Милан:
    Vinchester | ГК
    Player | ЦП | 2
    Замена: Old -> New (2-й тайм)
    ```
    """
    result = LineupParseResult()
    current_side: str | None = None
    seen_names: dict[str, set[str]] = {SIDE_HOME: set(), SIDE_AWAY: set()}
    for number, raw_line in enumerate((text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith(":"):
            token = line[:-1].strip()
            side = _team_side_from_token(token, home_label, away_label, home_full, away_full)
            if side is None:
                result.errors.append(
                    f"Строка {number}: команда «{token}» не распознана. "
                    f"Используйте «{home_label}:» или «{away_label}:»."
                )
                current_side = None
            else:
                current_side = side
            continue
        if current_side is None:
            result.errors.append(
                f"Строка {number}: сначала укажите команду, например «{home_label}:»."
            )
            continue
        sub_match = _SUB_RE.match(line)
        if sub_match:
            half = int(sub_match.group(3)) if sub_match.group(3) else 2
            result.entries.append(
                SubstitutionDraft(
                    team_side=current_side,
                    half=half,
                    player_out=normalize_nickname(sub_match.group(1)),
                    player_in=normalize_nickname(sub_match.group(2)),
                )
            )
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 2:
            result.errors.append(
                f"Строка {number}: формат «Никнейм | Позиция» "
                f"(позиции: {', '.join(POSITION_HINTS)})."
            )
            continue
        nickname = normalize_nickname(parts[0])
        position = " ".join(parts[1].split())
        if not nickname:
            result.errors.append(f"Строка {number}: пустой никнейм.")
            continue
        if len(nickname) > MAX_NICKNAME_LENGTH:
            result.errors.append(
                f"Строка {number}: никнейм длиннее {MAX_NICKNAME_LENGTH} символов."
            )
            continue
        if not position:
            result.errors.append(f"Строка {number}: укажите позицию (ГК, ЦП, НАП и т.п.).")
            continue
        if len(position) > MAX_POSITION_LENGTH:
            result.errors.append(
                f"Строка {number}: позиция длиннее {MAX_POSITION_LENGTH} символов."
            )
            continue
        parsed_halves: tuple[int, ...] | None = None
        if len(parts) > 2 and parts[2]:
            try:
                parsed_halves = _parse_halves_spec(parts[2])
            except ResultDraftError as exc:
                result.errors.append(f"Строка {number}: {exc}")
                continue
        key = nickname_key(nickname)
        if key in seen_names[current_side]:
            result.errors.append(
                f"Строка {number}: игрок «{nickname}» уже указан в составе "
                f"команды «{SIDE_LABELS[current_side]}»."
            )
            continue
        seen_names[current_side].add(key)
        result.entries.append(
            LineupEntry(
                team_side=current_side,
                nickname=nickname,
                position=position,
                halves=parsed_halves,
            )
        )
    if not result.entries and not result.errors:
        result.errors.append("Список составов пуст. Укажите хотя бы одного игрока.")
    return result


def apply_lineups_text(
    payload: DraftPayload,
    text: str,
    *,
    home_full: str = "",
    away_full: str = "",
) -> list[str]:
    """Сопоставляет составы с распознанными игроками и обновляет черновик.

    Возвращает предупреждения (например, состав добавлен как новый игрок и
    похож на уже распознанного — объединение остаётся за администратором).
    """
    lines = text.splitlines()
    clear_substitutions = any(line.strip().casefold() == "очистить замены" for line in lines)
    parsed = parse_lineups_text(
        "\n".join(line for line in lines if line.strip().casefold() != "очистить замены"),
        home_label=payload.home_label,
        away_label=payload.away_label,
        home_full=home_full,
        away_full=away_full,
    )
    if parsed.errors:
        raise ResultDraftError("\n".join(parsed.errors))
    if clear_substitutions:
        payload.substitutions.clear()
    warnings: list[str] = []
    for entry in parsed.entries:
        if isinstance(entry, SubstitutionDraft):
            if not entry.player_out or not entry.player_in:
                raise ResultDraftError("В замене должны быть указаны оба игрока.")
            if entry not in payload.substitutions:
                payload.substitutions.append(entry)
            continue
        side = entry.team_side
        key = nickname_key(entry.nickname)
        existing = [
            item
            for item in payload.players_for(side)
            if nickname_key(item.nickname) == key
        ]
        if existing:
            player = existing[0]
            player.note = "lineup"
            player.position = entry.position
            target_halves = entry.halves or tuple(player.halves) or HALVES
            player.position_by_half = {
                str(half): entry.position
                for half in (entry.halves or HALVES)
                if entry.halves is None or half in target_halves
            }
            if entry.halves is not None:
                player.halves = tuple(sorted(set(player.halves) | set(entry.halves)))
                player.confirmed_halves = entry.halves
            continue
        similar = find_similar_players(payload, side, entry.nickname)
        if len(payload.players_for(side)) >= MAX_PLAYERS_PER_TEAM:
            raise ResultDraftError(
                f"В команде «{SIDE_LABELS[side]}» уже {MAX_PLAYERS_PER_TEAM} игроков."
            )
        roster_halves = entry.halves or HALVES
        player = PlayerDraft(
            key=f"p{payload.next_player_index()}",
            nickname=entry.nickname,
            team_side=side,
            position=entry.position,
            halves=roster_halves,
            confirmed_halves=entry.halves or (),
            position_by_half={str(half): entry.position for half in roster_halves},
            note="lineup",
        )
        payload.players.append(player)
        if similar:
            variants = ", ".join(f"«{item.nickname}»" for item in similar[:3])
            warnings.append(
                f"Игрок из состава «{entry.nickname}» ({SIDE_LABELS[side]}) не совпал по "
                f"написанию с распознанным: {variants}. Добавлена отдельная запись — "
                "если это тот же игрок, объедините записи вручную."
            )
    return warnings


# --- Ручной ввод результата текстом -----------------------------------------

_MATCH_STATS = {"удары": "shots", "в створ": "shots_on_target", "владение": "possession"}


def _apply_match_stat(payload: DraftPayload, line: str) -> None:
    label, _, raw = line.partition(":")
    field_name = _MATCH_STATS.get(label.strip().casefold())
    if field_name is None:
        raise ResultDraftError("Укажите «Удары», «В створ» или «Владение».")
    values = raw.strip()
    pair: tuple[int | float | None, int | float | None]
    if values == "—":
        pair = (None, None)
    elif field_name == "possession":
        match = re.fullmatch(r"(\d{1,3}(?:[.,]\d+)?)\s*%?\s*:\s*(\d{1,3}(?:[.,]\d+)?)\s*%?", values)
        if match is None:
            raise ResultDraftError("Формат владения: 71,5:27,5.")
        pair = (float(match[1].replace(",", ".")), float(match[2].replace(",", ".")))
        if any(value > MAX_POSSESSION for value in pair):
            raise ResultDraftError("Владение должно быть от 0 до 100%.")
    else:
        match = re.fullmatch(r"(\d{1,9})\s*:\s*(\d{1,9})", values)
        if match is None:
            raise ResultDraftError("Количество ударов укажите двумя целыми числами, например 29:3.")
        pair = (int(match[1]), int(match[2]))
    for side, value in zip(SIDES, pair, strict=True):
        setattr(payload.team_stat(0, side), field_name, value)


def parse_manual_result_text(
    text: str,
    *,
    match_id: int,
    home_label: str,
    away_label: str,
    home_full: str = "",
    away_full: str = "",
    home_aliases: tuple[str, ...] = (),
    away_aliases: tuple[str, ...] = (),
    quick_import: bool = False,
    previous: DraftPayload | None = None,
) -> tuple[DraftPayload, list[str]]:
    """Ручной ввод результата без скриншотов:

    ```
    1т: 5:2
    2т: 0:1
    Милан:
    Nick | ЦП | 2 | 1 | 0
    ```
    """
    payload = DraftPayload(
        match_id=match_id,
        home_label=home_label,
        away_label=away_label,
        halves=[HalfDraft(half=half, home_score=None, away_score=None) for half in HALVES],
    )
    errors: list[str] = []
    warnings: list[str] = []
    current_side: str | None = None
    seen_score_halves: set[int] = set()
    declared_score: tuple[int, int] | None = None
    header_seen = False
    seen_match_stats: set[str] = set()
    club_names = (
        {normalize_nickname(value).casefold() for value in (home_label, home_full, *home_aliases) if value},
        {normalize_nickname(value).casefold() for value in (away_label, away_full, *away_aliases) if value},
    )
    for number, raw_line in enumerate((text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if quick_import and not header_seen:
            header_seen = True
            clubs = re.split(r"\s+[—–-]\s+", line, maxsplit=1)
            if len(clubs) != 2 or any(
                normalize_nickname(name).casefold() not in allowed
                for name, allowed in zip(clubs, club_names, strict=True)
            ):
                raise ResultDraftError(f"В первой строке укажите выбранный матч «{home_label} — {away_label}».")
            continue
        label, colon, value = line.partition(":")
        key = label.strip().casefold()
        if colon and key in ("счёт", "счет", "таймы", *_MATCH_STATS):
            try:
                if key in ("счёт", "счет"):
                    if declared_score is not None:
                        raise ResultDraftError("Итоговый счёт указан дважды.")
                    declared_score = parse_score_pair(value, maximum=len(HALVES) * MAX_SCORE)
                elif key == "таймы":
                    if seen_score_halves:
                        raise ResultDraftError("Счёт таймов указан повторно.")
                    halves = value.split(",")
                    if len(halves) != 2:
                        raise ResultDraftError("Укажите счёт обоих таймов в формате 6:0, 2:0.")
                    for half, score in zip(HALVES, halves, strict=True):
                        payload.half(half).home_score, payload.half(half).away_score = parse_score_pair(score)
                        seen_score_halves.add(half)
                else:
                    if key in seen_match_stats:
                        raise ResultDraftError("Показатель командной статистики указан дважды.")
                    _apply_match_stat(payload, line)
                    seen_match_stats.add(key)
            except ResultDraftError as exc:
                errors.append(f"Строка {number}: {exc}")
            continue
        score_match = re.match(
            r"^\s*([12])\s*(?:-?й)?\s*(?:тайм|т)?\s*[:=\-]?\s*(\d{1,2})\s*[:\-–—xх]\s*(\d{1,2})\s*$",
            line,
            re.IGNORECASE,
        )
        if score_match:
            half = int(score_match.group(1))
            home, away = int(score_match.group(2)), int(score_match.group(3))
            if home > MAX_SCORE or away > MAX_SCORE:
                errors.append(f"Строка {number}: счёт должен быть от 0:0 до {MAX_SCORE}:{MAX_SCORE}.")
                continue
            if half in seen_score_halves:
                errors.append(f"Строка {number}: счёт {HALF_LABELS[half].lower()} указан повторно.")
                continue
            seen_score_halves.add(half)
            target = payload.half(half)
            target.home_score, target.away_score = home, away
            continue
        if line.endswith(":"):
            token = line[:-1].strip()
            side = _team_side_from_token(token, home_label, away_label, home_full, away_full)
            if quick_import and side in SIDES and normalize_nickname(token).casefold() not in club_names[SIDES.index(side)]:
                side = None
            if side is None:
                errors.append(
                    f"Строка {number}: команда «{token}» не распознана. "
                    f"Используйте «{home_label}:» или «{away_label}:»."
                )
                current_side = None
            else:
                current_side = side
            continue
        if current_side is None:
            errors.append(
                f"Строка {number}: сначала укажите тайм («1т: 5:2») или команду "
                f"(«{home_label}:»)."
            )
            continue
        if sub := _SUB_RE.fullmatch(line):
            if quick_import and sub[3] is None:
                errors.append(f"Строка {number}: укажите тайм замены, например «(2-й тайм)».")
                continue
            substitution = SubstitutionDraft(
                team_side=current_side, half=int(sub[3] or 2),
                player_out=normalize_nickname(sub[1]), player_in=normalize_nickname(sub[2]),
            )
            if substitution not in payload.substitutions:
                payload.substitutions.append(substitution)
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 3:
            errors.append(
                f"Строка {number}: формат «Никнейм | Позиция | голы | ассисты | сейвы» "
                "(последние три поля можно не указывать)."
            )
            continue
        nickname = normalize_nickname(parts[0])
        position = " ".join(parts[1].split())
        if not nickname or not position:
            errors.append(f"Строка {number}: нужны никнейм и позиция.")
            continue
        if len(nickname) > MAX_NICKNAME_LENGTH:
            errors.append(f"Строка {number}: никнейм длиннее {MAX_NICKNAME_LENGTH} символов.")
            continue
        if len(position) > MAX_POSITION_LENGTH:
            errors.append(f"Строка {number}: позиция длиннее {MAX_POSITION_LENGTH} символов.")
            continue
        try:
            stat_parts = parts[2:5]
            explicit_halves = parts[5] if len(parts) == 6 else ""
            if "+" in parts[2]:
                stat_parts = parts[2].split("+")
                explicit_halves = parts[3] if len(parts) == 4 else ""
                if len(stat_parts) != 3 or len(parts) > 4:
                    raise ResultDraftError("Используйте формат «голы+ассисты+сейвы».")
            elif len(parts) > 6 or (quick_import and len(stat_parts) != 3):
                raise ResultDraftError("Укажите голы, ассисты и сейвы, включая явные нули.")
            stats = [
                _parse_non_negative_int(stat_parts[index] if len(stat_parts) > index else "0", title=title)
                for index, title in enumerate(("Голы", "Ассисты", "Сейвы"))
            ]
            halves = _parse_halves_spec(explicit_halves) if explicit_halves else (() if quick_import else HALVES)
        except ResultDraftError as exc:
            errors.append(f"Строка {number}: {exc}")
            continue
        if len(payload.players_for(current_side)) >= MAX_PLAYERS_PER_TEAM:
            errors.append(f"Строка {number}: в команде уже {MAX_PLAYERS_PER_TEAM} игроков.")
            continue
        key = nickname_key(nickname)
        if any(nickname_key(item.nickname) == key for item in payload.players_for(current_side)):
            errors.append(f"Строка {number}: игрок «{nickname}» уже есть в этой команде.")
            continue
        payload.players.append(
            PlayerDraft(
                key=f"p{payload.next_player_index()}",
                nickname=nickname,
                team_side=current_side,
                position=position,
                goals=stats[0],
                assists=stats[1],
                saves=stats[2],
                halves=halves,
                confirmed_halves=halves if explicit_halves else (),
                note="manual",
            )
        )
    if quick_import and declared_score is None:
        errors.append("Укажите итоговый счёт, например «Счёт: 8:0».")
    if quick_import and seen_score_halves != set(HALVES):
        errors.append("Укажите счёт обоих таймов.")
    if declared_score is not None and seen_score_halves == set(HALVES) and declared_score != payload.total_score():
        errors.append("Итоговый счёт не совпадает с суммой таймов.")
    if errors:
        raise ResultDraftError("\n".join(errors))
    if seen_score_halves != set(HALVES):
        warnings.append("Счёт указан не для всех таймов. Заполните его в редакторе.")
    if quick_import and previous is not None:
        _match_imported_players(payload, previous, warnings)
    return payload, warnings


def _match_imported_players(payload: DraftPayload, previous: DraftPayload, warnings: list[str]) -> None:
    occupied = {player.key for player in previous.players}
    for player in payload.players:
        candidates = [
            row for row in previous.players_for(player.team_side)
            if nickname_key(row.nickname) == nickname_key(player.nickname)
        ]
        if len(candidates) == 1:
            row = candidates[0]
            player.key = row.key
            player.nickname = row.nickname
            if not player.halves:
                player.halves = row.halves
                player.confirmed_halves = row.confirmed_halves
            player.position_by_half = {
                half: position for half, position in row.position_by_half.items()
                if int(half) in player.halves
            }
            continue
        similar = [row for row in previous.players if nicknames_similar(row.nickname, player.nickname)]
        if similar or candidates:
            names = ", ".join(f"«{row.nickname}» ({SIDE_LABELS[row.team_side]})" for row in similar or candidates)
            warnings.append(f"Проверьте игрока «{player.nickname}» по составу. Возможные совпадения: {names}.")
        index = 1
        while f"p{index}" in occupied:
            index += 1
        player.key = f"p{index}"
        occupied.add(player.key)
    if not payload.substitutions:
        payload.substitutions = list(previous.substitutions)
    matched = {player.key for player in payload.players} & {player.key for player in previous.players}
    payload.rating_overrides = {key: value for key, value in previous.rating_overrides.items() if key in matched}
    payload.mvp_override = previous.mvp_override if previous.mvp_override in matched else None


# --- Валидация ---------------------------------------------------------------


def validate_draft(payload: DraftPayload) -> ValidationReport:
    report = ValidationReport()
    errors = report.errors
    warnings = report.warnings

    half_by_id: dict[int, HalfDraft] = {}
    for half in payload.halves:
        if half.half not in HALVES:
            errors.append(f"Неизвестный тайм: {half.half}.")
            continue
        if half.half in half_by_id:
            errors.append(f"{HALF_LABELS[half.half].capitalize()} указан дважды.")
            continue
        half_by_id[half.half] = half
        for side, value in ((SIDE_HOME, half.home_score), (SIDE_AWAY, half.away_score)):
            if value is None:
                errors.append(f"{HALF_LABELS[half.half]}, {SIDE_LABELS[side].lower()}: счёт не указан.")
            elif isinstance(value, bool) or not isinstance(value, int):
                errors.append(
                    f"{HALF_LABELS[half.half]}, {SIDE_LABELS[side].lower()} счёт: ожидалось целое число."
                )
            elif value < 0 or value > MAX_SCORE:
                errors.append(
                    f"{HALF_LABELS[half.half]}: счёт должен быть от 0 до {MAX_SCORE} "
                    f"(сейчас {value})."
                )
    for half in HALVES:
        if half not in half_by_id:
            errors.append(f"Не указан счёт {HALF_LABELS[half].lower()}.")

    keys: set[str] = set()
    nicknames_by_side: dict[str, Counter[str]] = {SIDE_HOME: Counter(), SIDE_AWAY: Counter()}
    goals_by_side: dict[str, int] = {SIDE_HOME: 0, SIDE_AWAY: 0}
    for player in payload.players:
        if not player.key or player.key in keys:
            errors.append(f"Игрок «{player.nickname}»: повторяющийся внутренний ключ.")
        keys.add(player.key)
        if player.team_side not in SIDES:
            errors.append(f"Игрок «{player.nickname}»: недопустимая команда {player.team_side!r}.")
            continue
        nickname = normalize_nickname(player.nickname)
        if not nickname:
            errors.append("Найден игрок с пустым никнеймом.")
            continue
        if len(nickname) > MAX_NICKNAME_LENGTH:
            errors.append(f"Никнейм «{nickname[:20]}…» длиннее {MAX_NICKNAME_LENGTH} символов.")
        nicknames_by_side[player.team_side][nickname_key(nickname)] += 1
        if not player.position.strip():
            warnings.append(
                f"У игрока «{nickname}» ({SIDE_LABELS[player.team_side]}) не указана позиция."
            )
        elif len(player.position) > MAX_POSITION_LENGTH:
            errors.append(f"Игрок «{nickname}»: позиция длиннее {MAX_POSITION_LENGTH} символов.")
        for name, title in (("goals", "Голы"), ("assists", "Ассисты"), ("saves", "Сейвы")):
            value = getattr(player, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                errors.append(f"Игрок «{nickname}»: {title.lower()} должны быть неотрицательным целым.")
            elif value > MAX_PLAYER_STAT:
                errors.append(
                    f"Игрок «{nickname}»: {title.lower()} не могут быть больше {MAX_PLAYER_STAT}."
                )
        goals_by_side[player.team_side] += max(0, int(player.goals or 0))
        if any(item not in HALVES for item in player.halves):
            errors.append(f"Игрок «{nickname}»: некорректно указаны таймы участия.")
        for half_raw, position in player.position_by_half.items():
            if half_raw not in ("1", "2"):
                errors.append(f"Игрок «{nickname}»: неизвестный тайм позиции {half_raw!r}.")
            elif len(position) > MAX_POSITION_LENGTH:
                errors.append(f"Игрок «{nickname}»: позиция длиннее {MAX_POSITION_LENGTH} символов.")

    for side in SIDES:
        for key, count in nicknames_by_side[side].items():
            if count > 1:
                display = next(
                    (
                        item.nickname
                        for item in payload.players_for(side)
                        if nickname_key(item.nickname) == key
                    ),
                    key,
                )
                errors.append(
                    f"Дублирование игрока «{display}» в команде «{SIDE_LABELS[side]}» "
                    f"({count} записи). Удалите лишнюю или объедините записи."
                )
        if len(payload.players_for(side)) > MAX_PLAYERS_PER_TEAM:
            errors.append(
                f"В команде «{SIDE_LABELS[side]}» больше {MAX_PLAYERS_PER_TEAM} игроков."
            )

    both = set(nicknames_by_side[SIDE_HOME]) & set(nicknames_by_side[SIDE_AWAY])
    for key in sorted(both):
        display = next(
            (item.nickname for item in payload.players if nickname_key(item.nickname) == key), key
        )
        warnings.append(
            f"Никнейм «{display}» указан в обеих командах — проверьте принадлежность игрока."
        )

    for half in (0, *HALVES):
        scope = HALF_LABELS.get(half, "Весь матч")
        team_possessions: dict[str, float] = {}
        for side in SIDES:
            stats = payload.get_team_stat(half, side)
            if stats is None:
                continue
            if stats.possession is not None:
                if not isinstance(stats.possession, (int, float)) or isinstance(
                    stats.possession, bool
                ):
                    errors.append(f"{scope}: владение должно быть числом.")
                elif not (0 <= stats.possession <= MAX_POSSESSION):
                    errors.append(
                        f"{scope}, {SIDE_LABELS[side].lower()}: владение "
                        f"{stats.possession}% вне диапазона 0–100%."
                    )
                else:
                    team_possessions[side] = float(stats.possession)
            for name, title in (("shots", "Удары"), ("shots_on_target", "Удары в створ")):
                value = getattr(stats, name)
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, int) or value < 0
                ):
                    errors.append(
                        f"{scope}, {SIDE_LABELS[side].lower()}: "
                        f"«{title.lower()}» должны быть неотрицательным целым."
                    )
            if (
                isinstance(stats.shots, int)
                and not isinstance(stats.shots, bool)
                and isinstance(stats.shots_on_target, int)
                and not isinstance(stats.shots_on_target, bool)
                and stats.shots >= 0
                and stats.shots_on_target > stats.shots
            ):
                errors.append(
                    f"{scope}, {SIDE_LABELS[side].lower()}: ударов в створ "
                    f"({stats.shots_on_target}) не может быть больше ударов ({stats.shots})."
                )
        if len(team_possessions) == 2:
            total = sum(team_possessions.values())
            if abs(total - 100.0) > POSSESSION_TOLERANCE:
                warnings.append(
                    f"{scope}: сумма владения мячом {total:g}% "
                    f"(ожидалось около 100%). Проверьте значения."
                )

    for side, score_half_attr in ((SIDE_HOME, "home_score"), (SIDE_AWAY, "away_score")):
        total_score = sum(
            int(getattr(item, score_half_attr))
            for item in payload.halves
            if item.half in HALVES and isinstance(getattr(item, score_half_attr), int)
        )
        if goals_by_side[side] != total_score:
            label = payload.home_label if side == SIDE_HOME else payload.away_label
            warnings.append(
                f"Сумма голов игроков команды «{label or SIDE_LABELS[side]}» ({goals_by_side[side]}) "
                f"не совпадает со счётом команды ({total_score}). Возможны автоголы "
                "или ошибки распознавания — проверьте данные."
            )

    for side in SIDES:
        side_players = payload.players_for(side)
        label = (payload.home_label if side == SIDE_HOME else payload.away_label) or SIDE_LABELS[side]
        if not side_players:
            warnings.append(
                f"В составе команды «{label}» нет игроков — индивидуальная статистика "
                "не будет сохранена (голы/ассисты/сейвы не придумываются)."
            )
            continue
        groups = Counter(position_group(item.position) for item in side_players)
        expected = dict(STANDARD_LINEUP_COUNTS)
        actual = {
            "GK": groups.get("GK", 0),
            "CM": groups.get("CM", 0),
            "ST": groups.get("ST", 0),
            "OTHER": groups.get("OTHER", 0),
        }
        if actual != {**expected, "OTHER": 0}:
            warnings.append(
                f"Состав команды «{label}» не соответствует стандарту 4×4 "
                f"(ГК 1, ЦП 1, НАП 2): ГК {actual['GK']}, ЦП {actual['CM']}, "
                f"НАП {actual['ST']}, другие позиции {actual['OTHER']}. "
                "Допустимо (например, 3×3) после вашего подтверждения."
            )

    for sub in payload.substitutions:
        if sub.team_side not in SIDES or sub.half not in HALVES:
            errors.append("Замена указана с некорректной командой или таймом.")
        if not normalize_nickname(sub.player_out) or not normalize_nickname(sub.player_in):
            errors.append("В замене должны быть указаны оба игрока.")
    return report



def payload_from_bundle(bundle: object, facts: object | None = None) -> DraftPayload:
    """Восстанавливает редактируемый черновик из подтверждённого результата.

    Используется при исправлении результата: все сохранённые таймы, статистика
    игроков (включая разбивку по таймам), командная статистика, составы и
    замены переносятся в черновик без выдумывания отсутствующих значений.
    """
    result = bundle.result  # type: ignore[attr-defined]
    home_label = getattr(facts, "home_label", "") if facts is not None else ""
    away_label = getattr(facts, "away_label", "") if facts is not None else ""
    halves = [
        HalfDraft(
            half=int(item.half),
            home_score=int(item.home_score),
            away_score=int(item.away_score),
            left_side=item.left_side if item.left_side in SIDES else None,
            left_abbreviation=str(item.left_abbreviation or ""),
            right_abbreviation=str(item.right_abbreviation or ""),
        )
        for item in bundle.halves  # type: ignore[attr-defined]
    ]
    player_halves: dict[str, dict[str, dict[str, int | None]]] = {}
    confidences: dict[str, list[float]] = {}
    source_sides: dict[str, set[str]] = {}
    for row in bundle.player_halves:  # type: ignore[attr-defined]
        player_halves.setdefault(row.player_key, {})[str(int(row.half))] = {
            "goals": row.goals,
            "assists": row.assists,
            "saves": row.saves,
        }
        if row.confidence is not None:
            confidences.setdefault(row.player_key, []).append(float(row.confidence))
        if row.source_side:
            source_sides.setdefault(row.player_key, set()).add(row.source_side)
    lineup_rows: dict[str, list[object]] = {}
    for row in bundle.lineups:  # type: ignore[attr-defined]
        lineup_rows.setdefault(row.player_key, []).append(row)
    players: list[PlayerDraft] = []
    for item in bundle.players:  # type: ignore[attr-defined]
        rows = lineup_rows.get(item.player_key, [])
        position_by_half: dict[str, str] = {}
        active: set[int] = set()
        for row in rows:
            position = str(row.position or "").strip()
            if position == "?":
                position = ""
            for half in HALVES:
                try:
                    in_range = int(row.half_from) <= half <= int(row.half_to)
                except (TypeError, ValueError):
                    in_range = False
                if not in_range:
                    continue
                active.add(half)
                if position:
                    position_by_half[str(half)] = position
        half_stats = player_halves.get(item.player_key, {})
        if not active:
            active = {int(key) for key in half_stats if str(key).isdigit() and int(key) in HALVES}
        halves_tuple = tuple(sorted(active))
        note = ""
        position = str(item.position or "")
        if position_by_half and len(set(position_by_half.values())) > 1:
            position = next(iter(position_by_half.values()))
        conf_values = confidences.get(item.player_key, [])
        confidence = min(conf_values) if conf_values else 1.0
        sides = source_sides.get(item.player_key, set())
        players.append(
            PlayerDraft(
                key=str(item.player_key),
                nickname=str(item.nickname),
                team_side=item.team_side,
                position=position,
                goals=int(item.goals),
                assists=int(item.assists),
                saves=int(item.saves),
                halves=halves_tuple,
                half_stats=half_stats,
                position_by_half=position_by_half,
                source_side=next(iter(sides)) if len(sides) == 1 else "",
                confidence=confidence,
                note=note,
            )
        )
    payload = DraftPayload(
        match_id=int(result.match_id),
        home_label=home_label,
        away_label=away_label,
        halves=halves,
        players=players,
        team_stats=[
            TeamHalfDraft(
                half=int(item.half),
                side=item.side,
                possession=item.possession,
                shots=item.shots,
                shots_on_target=item.shots_on_target,
                mvp_name=str(item.mvp_name or ""),
            )
            for item in bundle.team_stats  # type: ignore[attr-defined]
        ],
        substitutions=[
            SubstitutionDraft(
                team_side=item.team_side,
                half=int(item.half),
                player_out=str(item.player_out or ""),
                player_in=str(item.player_in or ""),
                position=str(item.position or ""),
                note=str(item.note or ""),
            )
            for item in bundle.substitutions  # type: ignore[attr-defined]
        ],
    )
    ratings = getattr(bundle, "ratings", {})
    payload.ratings = dict(ratings)
    payload.rating_overrides = dict(ratings.get("overrides", {}))
    payload.mvp_override = ratings.get("mvp_override")
    participation = ratings.get("participation", {})
    for player in payload.players:
        player.confirmed_halves = tuple(participation.get(player.key, ()))
    return payload

def result_kind_scores(kind: str) -> tuple[int, int] | None:
    """Возвращает стандартный счёт для технического результата или None."""
    if kind == KIND_TECH_HOME_LOSS:
        return TECH_LOSS_SCORE
    if kind == KIND_TECH_AWAY_LOSS:
        return (TECH_LOSS_SCORE[1], TECH_LOSS_SCORE[0])
    return None


def validate_result_kind(kind: str) -> None:
    if kind not in RESULT_KINDS:
        raise ResultDraftError(f"Неизвестный тип результата: {kind!r}.")
    if kind not in (KIND_NORMAL, KIND_CANCELLED) and result_kind_scores(kind) is None:
        raise ResultDraftError(f"Для типа «{kind}» не определён счёт.")


__all__ = [
    "LineupEntry",
    "LineupParseResult",
    "ResultDraftError",
    "ValidationReport",
    "add_player_from_text",
    "apply_lineups_text",
    "apply_parsed_half",
    "apply_scores",
    "delete_player",
    "edit_player_field",
    "find_similar_players",
    "merge_parsed_halves",
    "merge_players",
    "nicknames_similar",
    "parse_lineups_text",
    "parse_manual_result_text",
    "parse_score_pair",
    "parse_scores_input",
    "payload_from_bundle",
    "parse_team_stats_text",
    "recalculate_totals",
    "result_kind_scores",
    "swap_sides",
    "validate_draft",
    "validate_result_kind",
]
