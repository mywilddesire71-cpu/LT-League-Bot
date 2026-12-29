"""Разбор слов OCR в структуру тайма: счёт, стороны, игроки и командная статистика.

Парсер не привязан к жёстким координатам: строки собираются по вертикальному
перекрытию слов, колонки — по горизонтальным разрывам, а стороны определяются
по сокращениям команд в шапке и заголовкам таблиц (с запасным делением по
центру изображения). Если данных не хватает, парсер не выдумывает значения:
он оставляет поле пустым и добавляет предупреждение для администратора.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from ocr.base import OcrWord
from ocr.sides import normalize_team_token, team_token_keys
from services.result_models import MAX_PLAYER_STAT, MAX_SCORE

_STAT_KEYWORD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("possession", re.compile(r"владени\w*|possession|влад\.?", re.IGNORECASE)),
    (
        "shots_on_target",
        re.compile(r"в\s*створ\w*|удары\s*в\s*створ\w*|shots?\s*on\s*target", re.IGNORECASE),
    ),
    ("shots", re.compile(r"(?<!в\s)(?<!в)удары|(?<!on\s)\bshots?\b", re.IGNORECASE)),
    ("mvp", re.compile(r"\bmvp\b|лучший\s+игрок|игрок\s+матча", re.IGNORECASE)),
)
_MVP_PATTERN = _STAT_KEYWORD_PATTERNS[-1][1]
_SCORE_SEPARATORS = {":", "-", "–", "—", "x", "х", "×", "="}
_NUMBER_RE = re.compile(r"\d{1,3}(?:[.,]\d+)?")
_DASH_VALUES = {"-", "—", "–", "н/д", "n/a"}
_HALF_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![\d])([12])\s*(?:-?й|й)?\s*тайм\b", re.IGNORECASE),
    re.compile(r"(?<![\d])([12])\s*т\b\.?", re.IGNORECASE),
    re.compile(r"\b([12])(?:st|nd)\s*half\b", re.IGNORECASE),
)


@dataclass(frozen=True, slots=True)
class ParsedScreenshot:
    """Результат разбора скриншота в координатах «слева/справа»."""

    half_hint: int | None
    left_abbreviation: str
    right_abbreviation: str
    left_score: int | None
    right_score: int | None
    players: tuple[dict[str, Any], ...]
    team_stats: dict[str, dict[str, Any]]
    mvp_name: str
    warnings: tuple[str, ...]
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "half_hint": self.half_hint,
            "left_abbreviation": self.left_abbreviation,
            "right_abbreviation": self.right_abbreviation,
            "left_score": self.left_score,
            "right_score": self.right_score,
            "players": [dict(item) for item in self.players],
            "team_stats": {side: dict(values) for side, values in self.team_stats.items()},
            "mvp_name": self.mvp_name,
            "warnings": list(self.warnings),
            "text": self.text,
        }


@dataclass(slots=True)
class _Word:
    text: str
    x: float
    y: float
    width: float
    height: float
    confidence: float

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    @property
    def center_x(self) -> float:
        return self.x + self.width / 2

    @property
    def center_y(self) -> float:
        return self.y + self.height / 2


@dataclass(slots=True)
class _Line:
    words: list[_Word]

    @property
    def text(self) -> str:
        return " ".join(item.text for item in self.words)

    @property
    def top(self) -> float:
        return min(item.y for item in self.words)

    @property
    def bottom(self) -> float:
        return max(item.bottom for item in self.words)

    @property
    def left(self) -> float:
        return min(item.x for item in self.words)

    @property
    def right(self) -> float:
        return max(item.right for item in self.words)

    @property
    def center_x(self) -> float:
        return (self.left + self.right) / 2

    @property
    def center_y(self) -> float:
        return (self.top + self.bottom) / 2

    @property
    def height(self) -> float:
        return max(1.0, self.bottom - self.top)


def _clean(text: str) -> str:
    return " ".join(str(text or "").replace("\u00a0", " ").split())


def _to_words(words: Iterable[OcrWord]) -> list[_Word]:
    result: list[_Word] = []
    for item in words:
        text = _clean(item.text)
        if not text:
            continue
        result.append(
            _Word(
                text=text,
                x=float(item.x),
                y=float(item.y),
                width=max(1.0, float(item.width)),
                height=max(1.0, float(item.height)),
                confidence=max(0.0, min(1.0, float(item.confidence))),
            )
        )
    return result


def _median_height(words: Sequence[_Word]) -> float:
    if not words:
        return 16.0
    heights = sorted(item.height for item in words)
    return max(4.0, heights[len(heights) // 2])


def _group_lines(words: Sequence[_Word]) -> list[_Line]:
    """Собирает слова в строки по вертикальному перекрытию (без жёстких y)."""
    if not words:
        return []
    tolerance = _median_height(words) * 0.6
    ordered = sorted(words, key=lambda item: (item.center_y, item.x))
    lines: list[_Line] = []
    for word in ordered:
        best: _Line | None = None
        best_delta = tolerance
        for line in lines[-4:]:
            delta = abs(line.center_y - word.center_y)
            if delta <= best_delta:
                best = line
                best_delta = delta
        if best is None:
            lines.append(_Line(words=[word]))
        else:
            best.words.append(word)
    for line in lines:
        line.words.sort(key=lambda item: item.x)
    lines.sort(key=lambda item: (item.top, item.left))
    return lines


def _split_segments(line: _Line, gap: float) -> list[_Line]:
    """Делит строку на колонки-сегменты по крупным горизонтальным разрывам."""
    if not line.words:
        return []
    segments: list[_Line] = []
    current: list[_Word] = [line.words[0]]
    for word in line.words[1:]:
        if word.x - current[-1].right > gap:
            segments.append(_Line(words=current))
            current = [word]
        else:
            current.append(word)
    segments.append(_Line(words=current))
    return segments


def _join_sorted(words: Sequence[_Word]) -> str:
    return " ".join(item.text for item in sorted(words, key=lambda item: (item.y, item.x)))


def _detect_half(text: str) -> int | None:
    found: set[int] = set()
    for pattern in _HALF_PATTERNS:
        for match in pattern.finditer(text):
            try:
                value = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if value in (1, 2):
                found.add(value)
    if len(found) == 1:
        return next(iter(found))
    return None


def _score_from_tokens(tokens: Sequence[_Word]) -> tuple[int, int, int, int] | None:
    """Ищет счёт в токенах строки. Возвращает (left, right, start_idx, end_idx)."""
    texts = [item.text for item in tokens]
    for index, text in enumerate(texts):
        single = re.fullmatch(r"(\d{1,2})\s*[:xх×\-–—=]\s*(\d{1,2})", text)
        if single:
            left, right = int(single.group(1)), int(single.group(2))
            if left <= MAX_SCORE and right <= MAX_SCORE:
                return left, right, index, index
        if re.fullmatch(r"\d{1,2}", text) and index + 2 < len(texts):
            middle = texts[index + 1]
            last = texts[index + 2]
            if middle in _SCORE_SEPARATORS and re.fullmatch(r"\d{1,2}", last):
                left, right = int(text), int(last)
                if left <= MAX_SCORE and right <= MAX_SCORE:
                    return left, right, index, index + 2
    # Слипшиеся токены вида «5:2PAR» / «MIL5:2».
    joined = " ".join(texts)
    match = re.search(r"(?<!\d)(\d{1,2})\s*[:xх×\-–—=]\s*(\d{1,2})(?!\d)", joined)
    if match:
        left, right = int(match.group(1)), int(match.group(2))
        if left <= MAX_SCORE and right <= MAX_SCORE:
            return left, right, -1, -1
    return None


def _has_letter(text: str) -> bool:
    return any(char.isalpha() for char in text)


def _clean_abbreviation(text: str) -> str:
    cleaned = str(text or "").strip(" \t.,:;!?|/\\-_—–•·\"'«»()[]{}")
    cleaned = re.sub(r"[^\w\u0400-\u04FF.\- ]", "", cleaned).strip()
    return cleaned[:24]


def _extract_score_and_teams(
    lines: Sequence[_Line], page_height: float, warnings: list[str]
) -> tuple[str, str, int | None, int | None, int | None]:
    """Возвращает (left_abbr, right_abbr, left_score, right_score, score_line_index)."""
    candidates: list[tuple[float, int, tuple[int, int, int, int], _Line]] = []
    for _index, line in enumerate(lines):
        if line.center_y > page_height * 0.55:
            continue
        parsed = _score_from_tokens(line.words)
        if parsed is None:
            continue
        height = max(item.height for item in line.words)
        candidates.append((line.top, -height, parsed, line))
    if not candidates:
        return "", "", None, None, None
    candidates.sort(key=lambda item: (item[0], item[1]))
    _, _, (left_score, right_score, start, end), line = candidates[0]
    score_line_index = lines.index(line) if line in lines else None

    left_abbr = ""
    right_abbr = ""
    if start >= 0 and end >= 0:
        before = [item.text for item in line.words[:start]]
        after = [item.text for item in line.words[end + 1 :]]
        for text in reversed(before):
            if _has_letter(text):
                left_abbr = _clean_abbreviation(text)
                break
        for text in after:
            if _has_letter(text):
                right_abbr = _clean_abbreviation(text)
                break
    if not left_abbr or not right_abbr:
        # Команды могут быть строкой выше/ниже счёта (логотип и сокращение).
        score_y = line.center_y
        nearby = sorted(
            (item for item in lines if item is not line and abs(item.center_y - score_y) <= line.height * 3.5),
            key=lambda item: abs(item.center_y - score_y),
        )
        for other in nearby:
            letters = [item for item in other.words if _has_letter(item.text)]
            if not letters:
                continue
            left_part = [item for item in letters if item.center_x <= line.left + line.height * 0.5]
            right_part = [item for item in letters if item.center_x >= line.right - line.height * 0.5]
            if not left_abbr and left_part:
                left_abbr = _clean_abbreviation(left_part[-1].text)
            if not right_abbr and right_part:
                right_abbr = _clean_abbreviation(right_part[0].text)
            if left_abbr and right_abbr:
                break
        if not left_abbr or not right_abbr:
            center = (line.left + line.right) / 2
            for other in nearby:
                letters = [item for item in other.words if _has_letter(item.text)]
                if not letters:
                    continue
                if not left_abbr:
                    left_candidates = [item for item in letters if item.center_x < center]
                    if left_candidates:
                        left_abbr = _clean_abbreviation(left_candidates[-1].text)
                if not right_abbr:
                    right_candidates = [item for item in letters if item.center_x >= center]
                    if right_candidates:
                        right_abbr = _clean_abbreviation(right_candidates[0].text)
                if left_abbr and right_abbr:
                    break
    if not left_abbr or not right_abbr:
        warnings.append("В шапке скриншота не удалось уверенно распознать сокращения обеих команд.")
    return left_abbr, right_abbr, left_score, right_score, score_line_index


def _stat_kind(text: str) -> str | None:
    """Определяет строку командной статистики (в порядке приоритета)."""
    for kind, pattern in _STAT_KEYWORD_PATTERNS[:3]:
        if pattern.search(text):
            if kind == "shots" and _STAT_KEYWORD_PATTERNS[1][1].search(text):
                return "shots_on_target"
            return kind
    if _MVP_PATTERN.search(text):
        return "mvp"
    return None


def _numbers_after_keyword(text: str, kind: str) -> list[float]:
    pattern = dict(_STAT_KEYWORD_PATTERNS)[kind]
    match = pattern.search(text)
    if match is None:
        return []
    tail = text[match.end() :]
    # Значение может стоять и перед подписью (например, «55% Владение»), но
    # типичный формат — «Владение 55% 45%»; числа до подписи не берём.
    tail = tail.split(",")[0] if kind in ("possession",) else tail
    numbers: list[float] = []
    for raw in _NUMBER_RE.findall(tail):
        try:
            numbers.append(float(raw.replace(",", ".")))
        except ValueError:
            continue
    return numbers


def _extract_team_stats(
    lines: Sequence[_Line],
    *,
    page_width: float,
    warnings: list[str],
) -> tuple[dict[str, dict[str, Any]], str]:
    team_stats: dict[str, dict[str, Any]] = {
        "left": {
            "possession": None,
            "shots": None,
            "shots_on_target": None,
            "mvp_name": "",
        },
        "right": {
            "possession": None,
            "shots": None,
            "shots_on_target": None,
            "mvp_name": "",
        },
    }
    mvp_name = ""
    for line in lines:
        text = line.text
        kind = _stat_kind(text)
        if kind is None:
            continue
        if kind == "mvp":
            match = _MVP_PATTERN.search(text)
            tail = text[match.end() :] if match else ""
            tail = re.sub(r"^[\s:;\-—–|]+", "", tail)
            # Имя MVP — буквенные токены после подписи (числа и значки пропускаем).
            words = [
                item.strip(" .,:;|()[]")
                for item in tail.split()
                if _has_letter(item) and not _NUMBER_RE.fullmatch(item)
            ]
            if words and not mvp_name:
                mvp_name = " ".join(words)[:40]
            continue
        if kind not in ("possession", "shots", "shots_on_target"):
            continue
        values = _numbers_after_keyword(text, kind)
        if not values:
            warnings.append(f"Командная статистика «{text[:40]}»: не найдено числовое значение.")
            continue
        if len(values) == 1:
            sides_values = [("left" if line.center_x < page_width / 2 else "right", values[0])]
        else:
            sides_values = [("left", values[0]), ("right", values[1])]
        for side, raw_value in sides_values:
            if kind == "possession":
                if not 0 <= raw_value <= 100:
                    warnings.append(f"Владение {raw_value:g}% вне диапазона 0–100 — значение пропущено.")
                    continue
                value: float | int = round(float(raw_value), 1)
            else:
                if raw_value < 0 or raw_value > 10_000:
                    warnings.append(f"Показатель {raw_value:g} вне допустимого диапазона — пропущен.")
                    continue
                value = int(round(raw_value))
            if team_stats[side][kind] is not None:
                warnings.append(
                    f"Показатель «{kind}» для стороны {side} встретился дважды — "
                    "оставлено первое значение."
                )
                continue
            team_stats[side][kind] = value
    return team_stats, mvp_name


def _is_number_token(text: str) -> bool:
    return bool(re.fullmatch(r"\d{1,3}", text))


def _is_dash_token(text: str) -> bool:
    return text.casefold() in _DASH_VALUES


def _join_stat_segments(segments: Sequence[_Line], *, max_gap: float) -> list[_Line]:
    """Склеивает короткий никнейм с идущей справа колонкой статистики.

    У короткого никнейма («Pedri») правый край слова ближе к левому краю
    таблицы, чем у длинного, поэтому разрыв до первой цифры может превысить
    обычный порог деления строки на колонки. Если справа от никнейма без чисел
    идёт сегмент, начинающийся с числа или прочерка, это одна строка игрока.
    """
    merged: list[_Line] = []
    index = 0
    while index < len(segments):
        current = segments[index]
        if index + 1 < len(segments):
            following = segments[index + 1]
            first = following.words[0] if following.words else None
            nickname_only = not any(
                _is_number_token(item.text) or _is_dash_token(item.text) for item in current.words
            ) and any(_has_letter(item.text) for item in current.words)
            stats_only = first is not None and (
                _is_number_token(first.text) or _is_dash_token(first.text)
            )
            if nickname_only and stats_only and following.left - current.right <= max_gap:
                merged.append(_Line(words=[*current.words, *following.words]))
                index += 2
                continue
        merged.append(current)
        index += 1
    return merged


def _parse_player_segment(
    segment: _Line, warnings: list[str]
) -> tuple[dict[str, Any], float, float] | None:
    """Разбирает сегмент как строку игрока. Возвращает (данные, x никнейма, масштаб)."""
    tokens = [item for item in segment.words if item.text]
    if not tokens:
        return None
    first_stat_index: int | None = None
    for index, item in enumerate(tokens):
        if _is_number_token(item.text) or _is_dash_token(item.text):
            first_stat_index = index
            break
    if first_stat_index is None or first_stat_index == 0:
        return None
    nickname_tokens = tokens[:first_stat_index]
    stat_tokens = tokens[first_stat_index:]
    if not any(_has_letter(item.text) for item in nickname_tokens):
        return None
    nickname = " ".join(item.text for item in nickname_tokens)
    nickname = nickname.strip(" \t.,:;|-_—–•·\"'«»()[]{}")
    if not nickname or len(nickname) < 2:
        return None
    values: list[int | None] = []
    ignored: list[str] = []
    for item in stat_tokens:
        text = item.text.strip(".,;:")
        if _is_number_token(text):
            value = int(text)
            values.append(min(value, MAX_PLAYER_STAT))
        elif _is_dash_token(item.text):
            values.append(None)
        else:
            ignored.append(item.text)
    if not values:
        return None
    if len(values) < 3:
        warnings.append(
            f"Игрок «{nickname}»: распознано только {len(values)} из 3 показателей "
            "(голы, ассисты, сейвы) — недостающие проверьте вручную."
        )
    if len(values) > 3:
        warnings.append(
            f"Игрок «{nickname}»: лишние числовые колонки ({len(values)}) — "
            "взяты первые три (голы, ассисты, сейвы)."
        )
    values = values[:3]
    while len(values) < 3:
        values.append(None)
    if ignored:
        warnings.append(
            f"Игрок «{nickname}»: нераспознанные обозначения после статистики: "
            + ", ".join(ignored[:3])
        )
    used = nickname_tokens + [
        item for item in stat_tokens if _is_number_token(item.text.strip(".,;:")) or _is_dash_token(item.text)
    ]
    confidence = round(sum(item.confidence for item in used) / max(1, len(used)), 2)
    if confidence < 0.6:
        warnings.append(
            f"Игрок «{nickname}»: низкая уверенность OCR ({int(confidence * 100)}%) — проверьте запись."
        )
    return (
        {
            "nickname": nickname,
            "goals": values[0],
            "assists": values[1],
            "saves": values[2],
            "confidence": confidence,
        },
        nickname_tokens[0].x,
        used[0].height,
    )


def _team_matches_side(
    text: str,
    left_keys: set[str],
    right_keys: set[str],
) -> str | None:
    keys = team_token_keys(text)
    if not keys:
        return None
    left_hit = bool(keys & left_keys)
    right_hit = bool(keys & right_keys)
    if left_hit and not right_hit:
        return "left"
    if right_hit and not left_hit:
        return "right"
    return None


def parse_screenshot(
    words: Sequence[OcrWord],
    *,
    page_width: int,
    page_height: int,
) -> ParsedScreenshot:
    """Разбирает слова OCR в структуру тайма (без привязки к конкретному разрешению)."""
    warnings: list[str] = []
    converted = _to_words(words)
    width = max(1.0, float(page_width))
    height = max(1.0, float(page_height))
    if not converted:
        return ParsedScreenshot(
            half_hint=None,
            left_abbreviation="",
            right_abbreviation="",
            left_score=None,
            right_score=None,
            players=(),
            team_stats={
                "left": {"possession": None, "shots": None, "shots_on_target": None, "mvp_name": ""},
                "right": {"possession": None, "shots": None, "shots_on_target": None, "mvp_name": ""},
            },
            mvp_name="",
            warnings=("На изображении не найдено текста.",),
            text="",
        )
    median = _median_height(converted)
    lines = _group_lines(converted)
    full_text = "\n".join(line.text for line in lines)
    half_hint = _detect_half(full_text)

    left_abbr, right_abbr, left_score, right_score, score_line_index = _extract_score_and_teams(
        lines, height, warnings
    )
    if left_score is None or right_score is None:
        warnings.append("Счёт в шапке скриншота не распознан — введите его вручную.")

    team_stats, mvp_name = _extract_team_stats(lines, page_width=width, warnings=warnings)

    left_keys = team_token_keys(left_abbr)
    right_keys = team_token_keys(right_abbr)
    gap = max(median * 2.6, width * 0.04)
    join_gap = max(median * 12, width * 0.15)

    # Заголовки команд: сегменты без чисел, совпадающие с сокращением команды.
    headings: list[tuple[str, float, float, float]] = []
    stat_line_indexes = {
        index
        for index, line in enumerate(lines)
        if _stat_kind(line.text) is not None
    }
    segments_by_line: list[tuple[int, _Line, list[_Line]]] = []
    for index, line in enumerate(lines):
        segments = _join_stat_segments(_split_segments(line, gap), max_gap=join_gap)
        segments_by_line.append((index, line, segments))
        if index == score_line_index or index in stat_line_indexes:
            continue
        for segment in segments:
            kind = _stat_kind(segment.text)
            if kind is not None:
                continue
            has_numbers = any(
                _is_number_token(item.text) or _is_dash_token(item.text) for item in segment.words
            )
            if has_numbers:
                continue
            side = _team_matches_side(segment.text, left_keys, right_keys)
            if side is not None:
                headings.append((side, segment.left, segment.right, segment.center_y))
    headings.sort(key=lambda item: item[3])

    players: list[dict[str, Any]] = []
    for index, line, segments in segments_by_line:
        if index == score_line_index or index in stat_line_indexes:
            continue
        if _stat_kind(line.text) is not None:
            continue
        for segment in segments:
            parsed_player = _parse_player_segment(segment, warnings)
            if parsed_player is None:
                continue
            data, nickname_x, _scale = parsed_player
            # 1) Ближайший заголовок команды выше сегмента с горизонтальным перекрытием.
            side: str | None = None
            best_top = -1.0
            for head_side, head_left, head_right, head_center_y in headings:
                if head_center_y > segment.center_y + median * 0.3:
                    continue
                near_x = (
                    segment.left >= head_left - width * 0.12
                    and segment.left <= head_right + width * 0.38
                )
                if near_x and head_center_y > best_top:
                    side = head_side
                    best_top = head_center_y
            # 2) Запасной вариант: деление по центру изображения.
            if side is None:
                side = "left" if nickname_x + median < width / 2 else "right"
            data["source_side"] = side
            players.append(data)

    only_left = players and not any(item["source_side"] == "right" for item in players)
    if only_left and headings and all(item[0] == "left" for item in headings):
        warnings.append(
            "Все распознанные игроки отнесены к левой команде по заголовкам — "
            "если составы обеих команд на скриншоте, проверьте стороны."
        )
    only_right = players and not any(item["source_side"] == "left" for item in players)
    if only_right and headings and all(item[0] == "right" for item in headings):
        warnings.append(
            "Все распознанные игроки отнесены к правой команде по заголовкам — "
            "проверьте стороны."
        )

    # MVP: привязываем к стороне только если никнейм однозначно найден среди игроков.
    if mvp_name:
        target_key = normalize_team_token(mvp_name)
        exact = [
            item
            for item in players
            if normalize_team_token(str(item["nickname"])) == target_key and target_key
        ]
        matched_side: str | None = None
        matched_name = mvp_name
        if exact:
            sides = {item["source_side"] for item in exact}
            if len(sides) == 1:
                matched_side = next(iter(sides))
                matched_name = str(exact[0]["nickname"])
        else:
            ratio_best = 0.0
            candidates = []
            for item in players:
                ratio = SequenceMatcher(
                    None, target_key, normalize_team_token(str(item["nickname"]))
                ).ratio()
                if ratio > ratio_best:
                    ratio_best = ratio
                    candidates = [item]
                elif ratio == ratio_best:
                    candidates.append(item)
            sides = {item["source_side"] for item in candidates}
            if ratio_best >= 0.85 and len(sides) == 1:
                matched_side = next(iter(sides))
                matched_name = str(candidates[0]["nickname"])
        if matched_side is not None:
            team_stats[matched_side]["mvp_name"] = matched_name
        else:
            warnings.append(
                f"MVP «{mvp_name}» не удалось однозначно сопоставить с игроком одной из команд — "
                "поле MVP не заполнено."
            )

    return ParsedScreenshot(
        half_hint=half_hint,
        left_abbreviation=left_abbr,
        right_abbreviation=right_abbr,
        left_score=left_score,
        right_score=right_score,
        players=tuple(players),
        team_stats=team_stats,
        mvp_name=mvp_name,
        warnings=tuple(dict.fromkeys(warnings)),
        text=full_text,
    )


__all__ = ["ParsedScreenshot", "parse_screenshot"]
