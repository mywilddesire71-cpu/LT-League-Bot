"""Тесты OCR-логики Phase 04 на синтетических словах и изображениях Pillow.

Здесь проверяются парсер, определение сторон, предобработка и сервис с
подменённым движком. Это НЕ проверка точности реального OCR на скриншотах:
синтетические координаты не являются реальными данными распознавания.
"""

from __future__ import annotations

import asyncio
import io
import subprocess
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import pytest

from ocr.base import OcrError, OcrPage, OcrTimeoutError, OcrUnavailableError, OcrWord
from ocr.parser import parse_screenshot
from ocr.preprocess import pillow_available, preprocess_image
from ocr.service import OcrRecognition, OcrService, apply_page_side
from ocr.sides import (
    normalize_team_token,
    resolve_left_side,
    resolve_side_by_token,
    team_keys,
    team_token_keys,
)
from ocr.tesseract_engine import TesseractCliEngine, _parse_tsv_output
from services.result_models import MAX_SCREENSHOT_BYTES


def w(
    text: str,
    x: float,
    y: float,
    width: float = 60,
    height: float = 20,
    confidence: float = 1.0,
) -> OcrWord:
    return OcrWord(text=text, x=x, y=y, width=width, height=height, confidence=confidence)


def _base_screen(half_text: str = "1-й тайм") -> list[OcrWord]:
    """Синтетический скриншот 1200×800 с шапкой MIL 5:2 PAR и статистикой."""
    words = [
        w("MIL", 80, 40, 60),
        w("5:2", 560, 40, 60),
        w("PAR", 1040, 40, 60),
        w(half_text, 550, 90, 100),
        w("Владение", 460, 150, 100),
        w("60%", 600, 150, 50),
        w("40%", 670, 150, 50),
        w("Удары", 480, 180, 80),
        w("12", 600, 180, 30),
        w("7", 660, 180, 30),
        w("В створ", 470, 210, 90),
        w("5", 600, 210, 30),
        w("3", 660, 210, 30),
        w("MVP", 530, 240, 40),
        w("Vinchester", 580, 240, 120),
        w("MIL", 70, 300, 50),
        w("PAR", 760, 300, 50),
        w("Vinchester", 70, 340, 110),
        w("4", 200, 340, 15),
        w("1", 235, 340, 15),
        w("0", 270, 340, 15),
        w("Pedri", 70, 375, 55),
        w("1", 200, 375, 15),
        w("2", 235, 375, 15),
        w("3", 270, 375, 15),
        w("Parisien", 760, 340, 80),
        w("0", 860, 340, 15),
        w("0", 895, 340, 15),
        w("5", 930, 340, 15),
        w("Dash", 760, 375, 50),
        w("0", 860, 375, 15),
        w("-", 895, 375, 15),
        w("1", 930, 375, 15),
        w("TwoStats", 70, 415, 80),
        w("2", 200, 415, 15),
        w("1", 235, 415, 15),
        w("Extra", 70, 450, 50),
        w("1", 200, 450, 15),
        w("2", 235, 450, 15),
        w("3", 270, 450, 15),
        w("abc", 305, 450, 30),
        w("Many", 70, 485, 45),
        w("1", 200, 485, 15),
        w("2", 235, 485, 15),
        w("3", 270, 485, 15),
        w("4", 305, 485, 15),
        w("LowConf", 70, 520, 70, confidence=0.4),
        w("0", 200, 520, 15, confidence=0.4),
        w("0", 235, 520, 15, confidence=0.4),
        w("0", 270, 520, 15, confidence=0.4),
    ]
    return words


def _scale_words(words: list[OcrWord], factor: float) -> list[OcrWord]:
    return [
        OcrWord(
            text=item.text,
            x=item.x * factor,
            y=item.y * factor,
            width=item.width * factor,
            height=item.height * factor,
            confidence=item.confidence,
        )
        for item in words
    ]


def _tiny_screen(header: str = "MIL", right: str = "PAR") -> list[OcrWord]:
    words = [
        w(header, 100, 40, 60),
        w("3:1", 540, 40, 60),
        w(right, 1040, 40, 60),
        w("Alpha", 100, 300, 60),
        w("2", 190, 300, 15),
        w("1", 230, 300, 15),
        w("0", 260, 300, 15),
        w("Beta", 840, 300, 50),
        w("1", 930, 300, 15),
        w("0", 960, 300, 15),
        w("0", 990, 300, 15),
    ]
    return words


# --- Стороны и токены команд -------------------------------------------------


def test_side_token_normalization_duplicates_and_homoglyphs() -> None:
    assert normalize_team_token("  М.С.  ") == "мс"
    assert normalize_team_token("«Милан»") == "милан"
    assert normalize_team_token("") == ""
    keys = team_token_keys("М.С.")
    assert "мс" in keys
    assert team_token_keys("") == set()
    assert team_keys(["Milan", "Милан", ""]) >= {"milan", "милан"}
    # Латинские буквы, визуально совпадающие с кириллицей, сравниваются как равные.
    assert team_token_keys("MOCK") & team_token_keys("МОСК")
    assert team_token_keys("MOC") & team_token_keys("МОС")


def test_resolve_left_side_by_abbreviations_and_tokens() -> None:
    home = ["Милан", "МИЛ", "MIL", "Milan"]
    away = ["ПСЖ", "PSG", "PAR", "Париж"]
    assert resolve_left_side("МИЛ", "ПСЖ", home_tokens=home, away_tokens=away) == "home"
    assert resolve_left_side("ПСЖ", "МИЛ", home_tokens=home, away_tokens=away) == "away"
    assert resolve_left_side("MIL", "PAR", home_tokens=home, away_tokens=away) == "home"
    assert resolve_left_side("PAR", "MIL", home_tokens=home, away_tokens=away) == "away"
    # Достаточно одной уверенно распознанной стороны.
    assert resolve_left_side("MIL", "???", home_tokens=home, away_tokens=away) == "home"
    assert resolve_left_side("???", "PAR", home_tokens=home, away_tokens=away) == "home"
    assert resolve_left_side("???", "MIL", home_tokens=home, away_tokens=away) == "away"
    # Неоднозначность, противоречие и отсутствие совпадений → ручной выбор.
    assert resolve_left_side("XXX", "YYY", home_tokens=home, away_tokens=away) is None
    assert resolve_left_side("MIL", "MIL", home_tokens=home, away_tokens=away) is None
    # Обе стороны указывают на одну и ту же гостевую команду — не доверяем.
    assert resolve_left_side("ПСЖ", "PAR", home_tokens=home, away_tokens=away) is None
    assert resolve_left_side("MIL", "PAR", home_tokens=[], away_tokens=away) is None
    assert resolve_left_side("", "", home_tokens=home, away_tokens=away) is None
    # Если обозначение есть у обеих команд — не угадываем.
    assert (
        resolve_left_side(
            "MIL", "???", home_tokens=["Милан", "MIL"], away_tokens=["Зенит", "ЗЕН", "MIL"]
        )
        is None
    )


def test_resolve_side_by_token() -> None:
    home = ["Милан", "МИЛ"]
    away = ["ПСЖ", "PSG"]
    assert resolve_side_by_token("MIL", home_tokens=home + ["MIL"], away_tokens=away) == "home"
    assert resolve_side_by_token("PSG", home_tokens=home, away_tokens=away) == "away"
    assert resolve_side_by_token("???", home_tokens=home, away_tokens=away) is None
    assert (
        resolve_side_by_token("MIL", home_tokens=["MIL"], away_tokens=["MIL"])
        is None
    )


# --- Парсер скриншота --------------------------------------------------------


def test_parse_full_synthetic_screenshot() -> None:
    parsed = parse_screenshot(_base_screen(), page_width=1200, page_height=800)
    assert parsed.half_hint == 1
    assert parsed.left_abbreviation == "MIL"
    assert parsed.right_abbreviation == "PAR"
    assert (parsed.left_score, parsed.right_score) == (5, 2)
    assert parsed.mvp_name == "Vinchester"
    assert parsed.team_stats["left"] == {
        "possession": 60.0,
        "shots": 12,
        "shots_on_target": 5,
        "mvp_name": "Vinchester",
    }
    assert parsed.team_stats["right"] == {
        "possession": 40.0,
        "shots": 7,
        "shots_on_target": 3,
        "mvp_name": "",
    }
    by_name = {item["nickname"]: item for item in parsed.players}
    assert set(by_name) == {
        "Vinchester",
        "Pedri",
        "Parisien",
        "Dash",
        "TwoStats",
        "Extra",
        "Many",
        "LowConf",
    }
    assert by_name["Vinchester"] == {
        "nickname": "Vinchester",
        "goals": 4,
        "assists": 1,
        "saves": 0,
        "confidence": 1.0,
        "source_side": "left",
    }
    assert by_name["Pedri"]["source_side"] == "left"
    assert by_name["Parisien"]["source_side"] == "right"
    assert by_name["Parisien"]["saves"] == 5
    # Дефис означает отсутствующее значение, а не ноль.
    assert by_name["Dash"]["assists"] is None
    assert (by_name["Dash"]["goals"], by_name["Dash"]["saves"]) == (0, 1)
    assert by_name["Dash"]["source_side"] == "right"
    assert [by_name[name]["source_side"] for name in ("TwoStats", "Extra", "Many", "LowConf")] == [
        "left",
        "left",
        "left",
        "left",
    ]
    assert (by_name["TwoStats"]["goals"], by_name["TwoStats"]["assists"], by_name["TwoStats"]["saves"]) == (2, 1, None)
    assert (by_name["Many"]["goals"], by_name["Many"]["assists"], by_name["Many"]["saves"]) == (1, 2, 3)
    assert by_name["LowConf"]["confidence"] == 0.4

    warnings = "\n".join(parsed.warnings)
    assert "Игрок «TwoStats»: распознано только 2 из 3 показателей" in warnings
    assert "Игрок «Extra»: нераспознанные обозначения после статистики: abc" in warnings
    assert "Игрок «Many»: лишние числовые колонки (4)" in warnings
    assert "Игрок «LowConf»: низкая уверенность OCR (40%)" in warnings
    assert "Все распознанные игроки отнесены" not in warnings
    assert "MVP «Vinchester»" not in warnings
    assert "1-й тайм" in parsed.text and "MIL 5:2 PAR" in parsed.text
    data = parsed.to_dict()
    assert data["half_hint"] == 1
    assert len(data["players"]) == 8
    assert data["team_stats"]["right"]["shots"] == 7
    assert isinstance(data["warnings"], list)


def test_parse_is_resolution_independent() -> None:
    base = parse_screenshot(_base_screen(), page_width=1200, page_height=800)
    for factor in (0.5, 1.5, 2.25):
        scaled = parse_screenshot(
            _scale_words(_base_screen(), factor),
            page_width=int(1200 * factor),
            page_height=int(800 * factor),
        )
        assert (scaled.left_score, scaled.right_score) == (base.left_score, base.right_score)
        assert (scaled.left_abbreviation, scaled.right_abbreviation) == (
            base.left_abbreviation,
            base.right_abbreviation,
        )
        assert scaled.half_hint == base.half_hint
        assert scaled.team_stats == base.team_stats
        assert sorted(
            (item["nickname"], item["goals"], item["assists"], item["saves"], item["source_side"])
            for item in scaled.players
        ) == sorted(
            (item["nickname"], item["goals"], item["assists"], item["saves"], item["source_side"])
            for item in base.players
        )


def test_parse_empty_words_reports_no_text() -> None:
    parsed = parse_screenshot([], page_width=100, page_height=100)
    assert parsed.left_score is None and parsed.right_score is None
    assert parsed.players == ()
    assert parsed.team_stats["left"]["possession"] is None
    assert parsed.team_stats["left"]["mvp_name"] == ""
    assert parsed.warnings == ("На изображении не найдено текста.",)
    assert parsed.to_dict()["half_hint"] is None

    only_spaces = parse_screenshot([w("   ", 10, 10)], page_width=100, page_height=100)
    assert only_spaces.players == ()
    assert only_spaces.warnings == ("На изображении не найдено текста.",)


def test_parse_no_score_and_no_team_abbreviations() -> None:
    words = [
        w("Alpha", 100, 300, 60),
        w("1", 180, 300, 15),
        w("2", 215, 300, 15),
        w("3", 250, 300, 15),
        w("Beta", 800, 300, 50),
        w("0", 880, 300, 15),
        w("0", 915, 300, 15),
        w("0", 950, 300, 15),
    ]
    parsed = parse_screenshot(words, page_width=1000, page_height=600)
    assert (parsed.left_score, parsed.right_score) == (None, None)
    assert (parsed.left_abbreviation, parsed.right_abbreviation) == ("", "")
    assert "Счёт в шапке скриншота не распознан — введите его вручную." in parsed.warnings
    # Без заголовков игроки делятся по центру изображения.
    assert [(item["nickname"], item["source_side"]) for item in parsed.players] == [
        ("Alpha", "left"),
        ("Beta", "right"),
    ]


def test_parse_score_with_separate_tokens_and_nearby_team_abbreviations() -> None:
    words = [
        w("MIL", 200, 5, 50),
        w("PAR", 450, 5, 50),
        w("5", 300, 40, 20),
        w(":", 330, 40, 10),
        w("2", 350, 40, 20),
        w("1-й тайм", 420, 80, 90),
    ]
    parsed = parse_screenshot(words, page_width=1000, page_height=600)
    assert (parsed.left_score, parsed.right_score) == (5, 2)
    assert (parsed.left_abbreviation, parsed.right_abbreviation) == ("MIL", "PAR")
    assert parsed.half_hint == 1
    assert "Счёт в шапке" not in "\n".join(parsed.warnings)


def test_parse_fused_score_and_team_tokens() -> None:
    words = [
        w("MIL", 360, 0, 50),
        w("PAR", 500, 0, 50),
        w("MIL5:2PAR", 400, 30, 110),
    ]
    parsed = parse_screenshot(words, page_width=1000, page_height=600)
    assert (parsed.left_score, parsed.right_score) == (5, 2)
    assert (parsed.left_abbreviation, parsed.right_abbreviation) == ("MIL", "PAR")
    # Слитный токен самой строки счёта не считается абзацем команд.
    fused_line_only = parse_screenshot([w("MIL5:2PAR", 400, 30, 110)], page_width=1000, page_height=600)
    assert (fused_line_only.left_score, fused_line_only.right_score) == (5, 2)
    assert "не удалось уверенно распознать сокращения" in "\n".join(fused_line_only.warnings)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1-й тайм", 1),
        ("2-й тайм", 2),
        ("1т", 1),
        ("2 тайм", 2),
        ("1st half", 1),
        ("2nd half", 2),
        ("Матч без пометки тайма", None),
        ("1-й тайм / 2-й тайм", None),
    ],
)
def test_parse_half_hint_variants(text: str, expected: int | None) -> None:
    parsed = parse_screenshot(_tiny_screen() + [w(text, 450, 90, 120)], page_width=1200, page_height=800)
    assert parsed.half_hint == expected


def test_parse_team_stats_edge_cases_and_mvp_ambiguity() -> None:
    words = [
        w("MIL", 80, 40, 60),
        w("0:0", 560, 40, 60),
        w("PAR", 1040, 40, 60),
        w("Владение", 400, 120, 100),
        w("120%", 520, 120, 50),
        w("Удары", 400, 150, 80),
        w("10", 500, 150, 30),
        w("Удары", 400, 180, 80),
        w("12", 500, 180, 30),
        w("Удары в створ", 450, 210, 130),
        w("5", 600, 210, 30),
        w("3", 680, 210, 30),
        w("Владение", 450, 240, 100),
        w("55%", 600, 240, 50),
        w("45%", 680, 240, 50),
        w("Владение", 450, 270, 100),
        w("%", 600, 270, 20),
        w("MVP", 500, 300, 50),
        w("Ghost", 560, 300, 70),
        w("Ghost", 100, 400, 60),
        w("1", 180, 400, 15),
        w("0", 215, 400, 15),
        w("0", 250, 400, 15),
        w("Ghost", 840, 400, 60),
        w("1", 920, 400, 15),
        w("0", 955, 400, 15),
        w("0", 990, 400, 15),
    ]
    parsed = parse_screenshot(words, page_width=1200, page_height=800)
    left = parsed.team_stats["left"]
    right = parsed.team_stats["right"]
    # Владение 120% отброшено, но ничего не «додумано».
    assert left["possession"] == 55.0
    assert right["possession"] == 45.0
    # Первое значение ударов сохранено, повторное — предупреждение; справа
    # удары не указаны и не придумываются.
    assert left["shots"] == 10
    assert right["shots"] is None
    assert left["shots_on_target"] == 5
    assert right["shots_on_target"] == 3
    assert right["mvp_name"] == "" and left["mvp_name"] == ""
    assert parsed.mvp_name == "Ghost"
    warnings = "\n".join(parsed.warnings)
    assert "Владение 120% вне диапазона 0–100 — значение пропущено." in warnings
    assert "Показатель «shots» для стороны left встретился дважды" in warnings
    assert "Командная статистика «Владение %»: не найдено числовое значение." in warnings
    assert "MVP «Ghost» не удалось однозначно сопоставить с игроком одной из команд" in warnings
    ghosts = [item for item in parsed.players if item["nickname"] == "Ghost"]
    assert {item["source_side"] for item in ghosts} == {"left", "right"}


def test_parse_right_side_single_team_stats_values() -> None:
    words = [
        w("MIL", 80, 40, 60),
        w("1:0", 560, 40, 60),
        w("PAR", 1040, 40, 60),
        w("Удары", 800, 150, 80),
        w("9", 900, 150, 30),
        w("Удары", 150, 180, 80),
        w("4", 250, 180, 30),
    ]
    parsed = parse_screenshot(words, page_width=1200, page_height=600)
    assert parsed.team_stats["right"]["shots"] == 9
    assert parsed.team_stats["left"]["shots"] == 4
    assert parsed.team_stats["left"]["shots_on_target"] is None


def test_parse_mvp_fuzzy_match_to_one_side() -> None:
    words = [
        w("MIL", 80, 40, 60),
        w("1:0", 560, 40, 60),
        w("PAR", 1040, 40, 60),
        w("MVP", 500, 120, 50),
        w("Vinchestr", 560, 120, 100),
        w("Vinchester", 100, 300, 110),
        w("1", 220, 300, 15),
        w("0", 255, 300, 15),
        w("0", 290, 300, 15),
    ]
    parsed = parse_screenshot(words, page_width=1200, page_height=600)
    assert parsed.team_stats["left"]["mvp_name"] == "Vinchester"
    assert parsed.team_stats["right"]["mvp_name"] == ""
    assert "не удалось однозначно сопоставить" not in "\n".join(parsed.warnings)


def test_parse_warns_when_all_players_assigned_to_one_side_by_headings() -> None:
    left_only = [
        w("MIL", 80, 40, 60),
        w("1:0", 560, 40, 60),
        w("PAR", 1040, 40, 60),
        w("MIL", 70, 300, 50),
        w("Alpha", 70, 340, 60),
        w("1", 200, 340, 15),
        w("0", 235, 340, 15),
        w("0", 270, 340, 15),
    ]
    parsed = parse_screenshot(left_only, page_width=1200, page_height=600)
    assert [item["source_side"] for item in parsed.players] == ["left"]
    assert any("Все распознанные игроки отнесены к левой команде" in item for item in parsed.warnings)

    right_only = [
        w("MIL", 80, 40, 60),
        w("0:1", 560, 40, 60),
        w("PAR", 1040, 40, 60),
        w("PAR", 760, 300, 50),
        w("Beta", 760, 340, 60),
        w("1", 880, 340, 15),
        w("0", 915, 340, 15),
        w("0", 950, 340, 15),
    ]
    parsed_right = parse_screenshot(right_only, page_width=1200, page_height=600)
    assert [item["source_side"] for item in parsed_right.players] == ["right"]
    assert any("Все распознанные игроки отнесены к правой команде" in item for item in parsed_right.warnings)


def test_parse_player_warnings_for_low_short_and_ignored_tokens() -> None:
    words = [
        w("MIL", 80, 40, 60),
        w("1:0", 560, 40, 60),
        w("PAR", 1040, 40, 60),
        w("A", 100, 300, 10),  # слишком короткий никнейм — не игрок
        w("1", 130, 300, 15),
        w("Valid", 100, 340, 50, confidence=0.5),
        w("1", 180, 340, 15, confidence=0.5),
        w("н/д", 215, 340, 25, confidence=0.5),
        w("abc", 250, 340, 25, confidence=0.5),
        w("Stats", 100, 380, 50),
        w("1", 180, 380, 15),
        w("2", 215, 380, 15),
        w("3", 250, 380, 15),
        w("4", 285, 380, 15),
        w("5", 320, 380, 15),
    ]
    parsed = parse_screenshot(words, page_width=1200, page_height=600)
    names = [item["nickname"] for item in parsed.players]
    assert names == ["Valid", "Stats"]
    stats = parsed.players[1]
    assert (stats["goals"], stats["assists"], stats["saves"]) == (1, 2, 3)
    warnings = "\n".join(parsed.warnings)
    assert "Игрок «Valid»: распознано только 2 из 3 показателей" in warnings
    assert "Игрок «Valid»: нераспознанные обозначения после статистики: abc" in warnings
    # 3 значения из 5: лишние колонки, берутся первые три.
    assert "Игрок «Stats»: лишние числовые колонки (5)" in warnings


# --- apply_page_side / OcrRecognition ----------------------------------------


def test_apply_page_side_home_away_and_ambiguous() -> None:
    page = {
        "left_score": 3,
        "right_score": 1,
        "left_abbreviation": "MIL",
        "right_abbreviation": "PAR",
        "players": [
            {"nickname": "A", "source_side": "left", "goals": 1, "assists": 2, "saves": 3, "confidence": 0.9, "extra": "x"},
            {"nickname": "B", "source_side": "right", "goals": 0, "assists": 0, "saves": 1},
            "not-a-dict",
        ],
        "team_stats": {"left": {"possession": 55.0}},
        "warnings": ["w1"],
    }
    home = apply_page_side(page, left_side="home", half=1)
    assert home["left_side"] == "home"
    assert (home["home_score"], home["away_score"]) == (3, 1)
    assert (home["left_score"], home["right_score"]) == (3, 1)
    assert home["half"] == 1
    assert home["warnings"] == ["w1"]
    assert home["players"][0] == {
        "nickname": "A",
        "source_side": "left",
        "goals": 1,
        "assists": 2,
        "saves": 3,
        "confidence": 0.9,
    }
    assert len(home["players"]) == 2
    assert home["team_stats"]["left"] == {"possession": 55.0}
    assert home["team_stats"]["right"] == {}

    away = apply_page_side(page, left_side="away")
    assert away["left_side"] == "away"
    assert (away["home_score"], away["away_score"]) == (1, 3)
    assert "half" not in away

    ambiguous = apply_page_side(page, left_side=None, half=2)
    assert ambiguous["left_side"] is None
    assert ambiguous["home_score"] is None and ambiguous["away_score"] is None
    assert ambiguous["half"] == 2
    assert [item["source_side"] for item in ambiguous["players"]] == ["left", "right"]

    invalid = apply_page_side(page, left_side="center")
    assert invalid["left_side"] is None and invalid["home_score"] is None


def test_ocr_recognition_with_left_side_and_meta() -> None:
    rec = OcrRecognition(
        half=1,
        engine="fake",
        duration_ms=12,
        preprocess_ms=3,
        width=1200,
        height=800,
        image_bytes=999,
        peak_python_bytes=4096,
        raw_text="MIL 5:2 PAR",
        raw_words=({"text": "MIL", "x": 1.0},),
        page={
            "left_score": 5,
            "right_score": 2,
            "left_abbreviation": "MIL",
            "right_abbreviation": "PAR",
            "players": [{"nickname": "A", "source_side": "left", "goals": 1, "assists": 0, "saves": 0}],
            "team_stats": {},
        },
        parsed={},
        left_side=None,
        side_message="Выберите сторону",
        warnings=("side warning",),
    )
    updated = rec.with_left_side("away")
    assert updated.left_side == "away"
    assert updated.side_message == ""
    assert (updated.parsed["home_score"], updated.parsed["away_score"]) == (2, 5)
    assert updated.parsed["left_side"] == "away"
    assert updated.parsed["half"] == 1
    assert updated.page["warnings"] == ["side warning"]
    assert updated.warnings == ("side warning",)
    with pytest.raises(ValueError, match="Сторона должна быть"):
        rec.with_left_side("middle")

    meta = updated.to_ocr_meta(
        source_kind="photo",
        file_meta={"file_id": "fid", "file_unique_id": "uid", "file_name": "a.png", "mime_type": "image/png"},
    )
    assert meta["half"] == 1
    assert meta["source_kind"] == "photo"
    assert meta["file_id"] == "fid"
    assert meta["file_name"] == "a.png"
    assert meta["file_size"] == 999  # запасной вариант — размер изображения
    assert meta["engine"] == "fake"
    assert meta["duration_ms"] == 12
    assert meta["raw"]["text"] == "MIL 5:2 PAR"
    assert meta["raw"]["width"] == 1200
    assert meta["raw"]["warnings"] == ["side warning"]
    assert meta["parsed"] == updated.parsed
    rec_no_half = OcrRecognition(
        half=None,
        engine="fake",
        duration_ms=0,
        preprocess_ms=0,
        width=1,
        height=1,
        image_bytes=0,
        peak_python_bytes=0,
        raw_text="",
        raw_words=(),
        page={},
        parsed={},
        left_side=None,
        side_message="",
    )
    assert rec_no_half.to_ocr_meta(source_kind="document", file_meta={})["half"] == 0


# --- Предобработка изображения ----------------------------------------------


def _png_bytes(width: int = 400, height: int = 300, *, format: str = "PNG", mode: str = "RGB") -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new(mode, (width, height), "white" if mode != "L" else 255)
    if mode == "RGB":
        draw = ImageDraw.Draw(image)
        draw.rectangle((10, 10, max(11, width - 10), max(11, height - 10)), outline="black", width=2)
        draw.line((10, 10, width - 10, height - 10), fill="black", width=2)
    buffer = io.BytesIO()
    image.save(buffer, format=format)
    return buffer.getvalue()


def test_preprocess_upscales_small_image_and_returns_png() -> None:
    if not pillow_available():
        pytest.skip("Pillow не установлена")
    from PIL import Image

    data = _png_bytes(300, 200)
    prepared = preprocess_image(data)
    assert (prepared.original_width, prepared.original_height) == (300, 200)
    assert prepared.scale == 3.0
    assert (prepared.width, prepared.height) == (900, 600)
    assert prepared.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(prepared.png_bytes)) as result:
        assert result.size == (900, 600)
        assert result.mode == "L"
    # Маленькое изображение масштабируется до цели ~1500 по длинной стороне, но не более ×3.
    prepared_small = preprocess_image(_png_bytes(100, 50))
    assert prepared_small.width == 300 and prepared_small.height == 150
    # Не слишком маленькое изображение не апскейлится (порог 900).
    prepared_mid = preprocess_image(_png_bytes(1000, 500))
    assert prepared_mid.scale == 1.0
    assert (prepared_mid.width, prepared_mid.height) == (1000, 500)


def test_preprocess_downsizes_large_image_and_accepts_jpeg() -> None:
    if not pillow_available():
        pytest.skip("Pillow не установлена")
    prepared = preprocess_image(_png_bytes(3000, 1500))
    assert prepared.scale == pytest.approx(0.8)
    assert (prepared.width, prepared.height) == (2400, 1200)
    assert (prepared.original_width, prepared.original_height) == (3000, 1500)

    jpeg = preprocess_image(_png_bytes(1000, 600, format="JPEG"))
    assert (jpeg.width, jpeg.height) == (1000, 600)
    assert jpeg.png_bytes.startswith(b"\x89PNG")


def test_preprocess_errors() -> None:
    with pytest.raises(OcrError, match="слишком маленький или пустой"):
        preprocess_image(b"short")
    with pytest.raises(OcrError, match="Не удалось открыть изображение"):
        preprocess_image(b"x" * 100)
    with pytest.raises(OcrError, match="больше 10 МБ"):
        preprocess_image(b"x" * (MAX_SCREENSHOT_BYTES + 1))
    with pytest.raises(OcrError, match="Не удалось открыть изображение"):
        preprocess_image(b"\x00" * 200)
    if pillow_available():
        with pytest.raises(OcrError, match="слишком маленькое"):
            preprocess_image(_png_bytes(10, 10))
        with pytest.raises(OcrError, match="Разрешение изображения слишком велико"):
            preprocess_image(_png_bytes(6500, 6500, mode="L"))


# --- OcrService с подменённым движком ---------------------------------------


class _FakeEngine:
    name = "fake_ocr"

    def __init__(
        self,
        *,
        words_factory=None,
        available: bool = True,
        delay: float = 0.0,
        error: Exception | None = None,
        active_counter: list[int] | None = None,
        max_active: list[int] | None = None,
    ) -> None:
        self.words_factory = words_factory
        self.available = available
        self.delay = delay
        self.error = error
        self.calls: list[dict] = []
        self.active_counter = active_counter
        self.max_active = max_active

    def is_available(self) -> bool:
        return self.available

    def recognize(self, image_path: Path, *, width: int, height: int) -> OcrPage:
        self.calls.append({"path": Path(image_path), "width": width, "height": height, "existed": Path(image_path).is_file(), "data": Path(image_path).read_bytes()})
        if self.active_counter is not None:
            self.active_counter[0] += 1
            if self.max_active is not None:
                self.max_active[0] = max(self.max_active[0], self.active_counter[0])
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.error is not None:
                raise self.error
            words = ()
            if self.words_factory is not None:
                words = self.words_factory(width, height)
            return OcrPage(width=width, height=height, words=tuple(words), engine=self.name)
        finally:
            if self.active_counter is not None:
                self.active_counter[0] -= 1


def _recognition_words(width: int, height: int) -> list[OcrWord]:
    base = [
        w("MIL", 80, 40, 60),
        w("5:2", 560, 40, 60),
        w("PAR", 1040, 40, 60),
        w("1-й тайм", 550, 90, 100),
        w("Vinchester", 70, 340, 110),
        w("4", 200, 340, 15),
        w("1", 235, 340, 15),
        w("0", 270, 340, 15),
        w("Parisien", 760, 340, 80),
        w("0", 860, 340, 15),
        w("0", 895, 340, 15),
        w("5", 930, 340, 15),
    ]
    sx, sy = width / 1200, height / 800
    return [
        OcrWord(
            text=item.text,
            x=item.x * sx,
            y=item.y * sy,
            width=item.width * sx,
            height=item.height * sy,
            confidence=item.confidence,
        )
        for item in base
    ]


def _facts() -> SimpleNamespace:
    return SimpleNamespace(
        match_id=1,
        home_label="Милан",
        away_label="ПСЖ",
        home_tokens=("Милан", "МИЛ", "MIL"),
        away_tokens=("ПСЖ", "PSG", "PAR"),
    )


async def test_ocr_service_is_lazy_and_recognizes_with_side_and_meta(tmp_path: Path) -> None:
    created: list[_FakeEngine] = []

    def factory() -> _FakeEngine:
        engine = _FakeEngine(words_factory=_recognition_words)
        created.append(engine)
        return engine

    service = OcrService(factory, timeout_seconds=5)
    assert created == []
    assert service.recognitions_count == 0
    assert await service.is_available() is True
    assert len(created) == 1
    engine = created[0]
    assert service.engine_name == "fake_ocr"
    assert service.recognitions_count == 0

    data = _png_bytes(400, 300)
    rec = await service.recognize(data, half=1, facts=_facts())
    assert service.recognitions_count == 1
    assert len(created) == 1
    assert len(engine.calls) == 1
    call = engine.calls[0]
    # Временный файл существует во время вызова и содержит подготовленный PNG.
    assert call["existed"] is True
    assert call["data"].startswith(b"\x89PNG\r\n\x1a\n")
    assert (call["width"], call["height"]) == (1200, 900)
    assert not call["path"].exists()
    assert rec.engine == "fake_ocr"
    assert rec.half == 1
    assert rec.preprocess_ms >= 0
    assert rec.duration_ms >= 0
    assert rec.width == 1200 and rec.height == 900
    assert rec.image_bytes == len(data)
    assert rec.left_side == "home"
    assert rec.side_message == ""
    assert (rec.parsed["home_score"], rec.parsed["away_score"]) == (5, 2)
    assert rec.parsed["left_side"] == "home"
    assert rec.parsed["half"] == 1
    # page — сырой разбор в координатах «слева/справа», parsed — уже по хозяевам/гостям.
    assert rec.page["left_score"] == 5 and rec.page["right_score"] == 2
    assert "home_score" not in rec.page
    assert [item["nickname"] for item in rec.parsed["players"]] == ["Vinchester", "Parisien"]
    assert rec.raw_text.startswith("MIL 5:2 PAR")
    assert rec.raw_words[0]["text"] == "MIL"
    assert rec.raw_words[0]["width"] == pytest.approx(60)
    assert rec.raw_words[0]["height"] == pytest.approx(20 * 900 / 800)
    assert service.last_duration_ms == rec.duration_ms
    assert service.last_peak_python_bytes >= 0
    assert tracemalloc.is_tracing() is False


async def test_ocr_service_ambiguous_side_then_manual_with_left_side(tmp_path: Path) -> None:
    def factory() -> _FakeEngine:
        return _FakeEngine(
            words_factory=lambda width, height: [
                OcrWord("XXX", 80, 40, 60, 20),
                OcrWord("4:1", 560, 40, 60, 20),
                OcrWord("YYY", 1040, 40, 60, 20),
                OcrWord("1-й тайм", 550, 90, 100, 20),
            ]
        )

    service = OcrService(factory, timeout_seconds=5)
    data = _png_bytes(300, 200)
    rec = await service.recognize(data, half=1, facts=_facts())
    assert rec.left_side is None
    assert rec.parsed["left_side"] is None
    assert rec.parsed["home_score"] is None and rec.parsed["away_score"] is None
    assert (rec.parsed["left_score"], rec.parsed["right_score"]) == (4, 1)
    assert "Не удалось однозначно определить, какая команда слева" in rec.side_message
    assert "«XXX» / «YYY»" in rec.side_message
    assert rec.side_message in rec.warnings
    assert rec.side_message in rec.page["warnings"]

    chosen = rec.with_left_side("away")
    assert chosen.left_side == "away"
    assert chosen.side_message == ""
    assert (chosen.parsed["home_score"], chosen.parsed["away_score"]) == (1, 4)

    # Явно переданная сторона имеет приоритет над автоопределением.
    rec2 = await service.recognize(data, half=2, facts=_facts(), left_side="home")
    assert rec2.left_side == "home"
    assert rec2.parsed["half"] == 2
    # На скриншоте указан 1-й тайм, но файл загружен как 2-й.
    assert any("На скриншоте указан 1-й тайм, но файл загружен для 2-й тайм" in item for item in rec2.warnings)
    # Счёт при этом берётся из распознанного.
    assert (rec2.parsed["home_score"], rec2.parsed["away_score"]) == (4, 1)


async def test_ocr_service_half_from_hint_and_no_facts(tmp_path: Path) -> None:
    service = OcrService(
        lambda: _FakeEngine(words_factory=_recognition_words), timeout_seconds=5
    )
    data = _png_bytes(300, 200)
    rec = await service.recognize(data)
    assert rec.half == 1  # из подсказки «1-й тайм» на скриншоте
    assert rec.left_side is None
    assert rec.side_message == ""
    assert rec.parsed["home_score"] is None and rec.parsed["away_score"] is None
    assert rec.parsed["left_score"] == 5 and rec.parsed["right_score"] == 2
    assert len(rec.parsed["players"]) == 2

    service2 = OcrService(
        lambda: _FakeEngine(
            words_factory=lambda w_, h_: [OcrWord("MIL", 80, 40, 60, 20), OcrWord("1:0", 560, 40, 60, 20)]
        )
    )
    rec2 = await service2.recognize(data, facts=_facts())
    assert rec2.half is None
    assert rec2.parsed["half"] is None if "half" in rec2.parsed else True
    assert rec2.left_side == "home"


async def test_ocr_service_availability_failure_and_lazy_retry(tmp_path: Path) -> None:
    calls: list[int] = []

    class BrokenEngine(_FakeEngine):
        def is_available(self) -> bool:
            raise RuntimeError("boom")

    def broken_factory() -> BrokenEngine:
        calls.append(1)
        return BrokenEngine()

    service = OcrService(broken_factory)
    assert await service.is_available() is False
    # Повторная проверка не создаёт движок заново.
    assert await service.is_available() is False
    assert len(calls) == 1
    assert service.engine_name == "fake_ocr"

    def raising_factory() -> _FakeEngine:
        raise RuntimeError("нет движка")

    failing = OcrService(raising_factory)
    assert await failing.is_available() is False
    assert failing.engine_name == "—"
    with pytest.raises(RuntimeError):
        await failing.recognize(_png_bytes(300, 200))


async def test_ocr_service_validates_size_and_side_before_engine_creation() -> None:
    created: list[int] = []

    def factory() -> _FakeEngine:
        created.append(1)
        return _FakeEngine()

    service = OcrService(factory)
    with pytest.raises(OcrError, match="слишком маленький или пустой"):
        await service.recognize(b"x" * 10)
    with pytest.raises(OcrError, match="больше 10 МБ"):
        await service.recognize(b"x" * (MAX_SCREENSHOT_BYTES + 1))
    with pytest.raises(ValueError, match="left_side"):
        await service.recognize(_png_bytes(100, 100), left_side="middle")
    assert created == []
    custom = OcrService(factory, max_bytes=1024)
    with pytest.raises(OcrError, match="больше 0 МБ"):
        await custom.recognize(b"x" * 1025)
    assert created == []


async def test_ocr_service_timeout_and_worker_errors(tmp_path: Path) -> None:
    slow = OcrService(lambda: _FakeEngine(delay=0.4, words_factory=_recognition_words), timeout_seconds=0.05)
    with pytest.raises(OcrTimeoutError, match="не уложилось в отведённое время"):
        await slow.recognize(_png_bytes(200, 150))
    # Даём фоновому потоку завершиться, чтобы не оставлять временные файлы.
    await asyncio.sleep(0.5)
    assert slow.recognitions_count == 0

    boom = OcrService(lambda: _FakeEngine(error=RuntimeError("engine crash")), timeout_seconds=5)
    with pytest.raises(OcrError, match="Не удалось распознать скриншот"):
        await boom.recognize(_png_bytes(200, 150))
    assert boom.recognitions_count == 0

    class OcrSpecificError(_FakeEngine):
        def recognize(self, image_path: Path, *, width: int, height: int) -> OcrPage:
            raise OcrError("Понятная ошибка движка")

    specific = OcrService(lambda: OcrSpecificError(), timeout_seconds=5)
    with pytest.raises(OcrError, match="Понятная ошибка движка"):
        await specific.recognize(_png_bytes(200, 150))

    # Ошибка предобработки (не изображение) пробрасывается как OcrError.
    invalid = OcrService(lambda: _FakeEngine(), timeout_seconds=5)
    with pytest.raises(OcrError, match="Не удалось открыть изображение"):
        await invalid.recognize(b"not an image " * 20)
    assert invalid.recognitions_count == 0


async def test_ocr_service_limits_concurrency(tmp_path: Path) -> None:
    active = [0]
    peak = [0]
    created: list[_FakeEngine] = []

    def factory() -> _FakeEngine:
        engine = _FakeEngine(
            delay=0.08,
            words_factory=lambda w_, h_: [],
            active_counter=active,
            max_active=peak,
        )
        created.append(engine)
        return engine

    service = OcrService(factory, max_concurrent=1, timeout_seconds=5)
    data = _png_bytes(200, 150)
    await asyncio.gather(*(service.recognize(data) for _ in range(3)))
    assert service.recognitions_count == 3
    assert len(created) == 1
    assert len(created[0].calls) == 3
    assert peak[0] == 1
    assert active[0] == 0
    assert all(not call["path"].exists() for call in created[0].calls)

    active2 = [0]
    peak2 = [0]
    service2 = OcrService(
        lambda: _FakeEngine(
            delay=0.08,
            words_factory=lambda w_, h_: [],
            active_counter=active2,
            max_active=peak2,
        ),
        max_concurrent=2,
        timeout_seconds=5,
    )
    await asyncio.gather(*(service2.recognize(data) for _ in range(4)))
    assert peak2[0] == 2
    assert active2[0] == 0


async def test_ocr_service_recreates_semaphore_for_new_event_loop(tmp_path: Path) -> None:
    service = OcrService(
        lambda: _FakeEngine(words_factory=lambda w_, h_: []),
        max_concurrent=1,
        timeout_seconds=5,
    )
    data = _png_bytes(200, 150)
    await service.recognize(data)
    first_semaphore = service._semaphore
    assert first_semaphore is not None

    def run_in_new_loop() -> None:
        asyncio.run(service.recognize(data))

    await asyncio.to_thread(run_in_new_loop)
    assert service._semaphore is not first_semaphore
    assert service.recognitions_count == 2


def test_recognize_worker_removes_temp_file_on_engine_failure() -> None:
    from ocr.service import _recognize_worker

    engine = _FakeEngine(error=RuntimeError("fail"))
    data = _png_bytes(200, 150)
    with pytest.raises(RuntimeError, match="fail"):
        _recognize_worker(engine, data)
    assert engine.calls
    assert engine.calls[0]["existed"] is True
    assert not engine.calls[0]["path"].exists()


# --- Tesseract CLI: разбор TSV и ошибки без установленного движка -----------


def test_parse_tsv_output_filters_words_and_confidence() -> None:
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    output = (
        header
        + "5\t1\t1\t1\t1\t1\t10\t20\t30\t18\t91.5\tMIL\n"
        + "4\t1\t1\t1\t1\t0\t10\t20\t30\t18\t-1\t\n"
        + "5\t1\t1\t1\t1\t2\t50\t20\t25\t18\t-1\tnoise\n"
        + "5\t1\t1\t1\t1\t3\t80\t20\t25\t18\t0\t5:2\n"
        + "5\t1\t1\t1\t1\t4\t120\t20\t40\t18\tbad\tPAR\n"
        + "  \n"
    )
    words = _parse_tsv_output(output)
    # Строки без confidence (отрицательный или нечисловой) отбрасываются.
    assert [(item.text, item.confidence) for item in words] == [
        ("MIL", 0.915),
        ("5:2", 0.0),
    ]
    assert (words[0].x, words[0].y, words[0].width, words[0].height) == (10.0, 20.0, 30.0, 18.0)
    assert _parse_tsv_output("") == []
    assert _parse_tsv_output("   \n") == []


def test_tesseract_engine_unavailable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("ocr.tesseract_engine.shutil.which", lambda _: None)
    monkeypatch.setenv("TESSERACT_CMD", "")
    monkeypatch.setattr("ocr.tesseract_engine.Path.is_file", lambda self: False)
    engine = TesseractCliEngine(command="definitely-missing-tesseract")
    assert engine.is_available() is False
    with pytest.raises(OcrUnavailableError, match="Tesseract не найден"):
        engine.recognize(tmp_path / "x.png", width=10, height=10)


def test_tesseract_engine_builds_command_and_parses_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    word_row = "5\t1\t1\t1\t1\t1\t10\t20\t30\t18\t95\tMIL\n"
    commands: list[list[str]] = []

    class Result:
        def __init__(self, stdout: bytes, returncode: int = 0, stderr: bytes = b"") -> None:
            self.stdout = stdout
            self.stderr = stderr
            self.returncode = returncode

    responses: list[Result] = [Result(b"List of available languages (2):\neng\nrus\n"), Result((header + word_row).encode())]
    monkeypatch.setattr("ocr.tesseract_engine.shutil.which", lambda _: "/fake/tesseract")
    engine = TesseractCliEngine(timeout_seconds=7, psm=4)

    def fake_run(args: list[str]) -> Result:
        commands.append(list(args))
        return responses.pop(0)

    monkeypatch.setattr(engine, "_run", fake_run)
    page = engine.recognize(tmp_path / "img.png", width=640, height=480)
    assert commands[0] == ["/fake/tesseract", "--list-langs"]
    assert commands[1] == [
        "/fake/tesseract",
        str(tmp_path / "img.png"),
        "stdout",
        "-l",
        "rus+eng",
        "--psm",
        "4",
        "tsv",
    ]
    assert page.width == 640 and page.height == 480
    assert page.engine == "tesseract_cli"
    assert page.duration_ms >= 0
    assert [item.text for item in page.words] == ["MIL"]
    assert page.words[0].confidence == 0.95
    assert page.full_text() == "MIL"


def test_tesseract_engine_language_fallbacks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Result:
        def __init__(self, stdout: bytes, returncode: int = 0, stderr: bytes = b"") -> None:
            self.stdout = stdout
            self.stderr = stderr
            self.returncode = returncode

    for available, expected_args in (
        (b"List of available languages (1):\neng\n", ["-l", "eng"]),
        (b"List of available languages (0):\n", []),
        (b"", []),
    ):
        commands: list[list[str]] = []

        def fake_run(args: list[str], _avail=available, _commands=commands) -> Result:
            _commands.append(list(args))
            if "--list-langs" in args:
                return Result(_avail)
            return Result(b"")

        monkeypatch.setattr("ocr.tesseract_engine.shutil.which", lambda _: "tesseract")
        engine = TesseractCliEngine()
        monkeypatch.setattr(engine, "_run", fake_run)
        page = engine.recognize(tmp_path / "x.png", width=10, height=10)
        assert page.words == ()
        expected_command = ["tesseract", str(tmp_path / "x.png"), "stdout", *expected_args, "--psm", "6", "tsv"]
        assert commands[1] == expected_command


def test_tesseract_engine_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("ocr.tesseract_engine.shutil.which", lambda _: "tesseract")

    class Result:
        def __init__(self, stdout: bytes, returncode: int = 0, stderr: bytes = b"") -> None:
            self.stdout = stdout
            self.stderr = stderr
            self.returncode = returncode

    engine = TesseractCliEngine()

    def timeout_run(args: list[str]):
        if "--list-langs" in args:
            return Result(b"")
        raise subprocess.TimeoutExpired(cmd="tesseract", timeout=1)

    monkeypatch.setattr(engine, "_run", timeout_run)
    with pytest.raises(OcrError, match="не ответил вовремя"):
        engine.recognize(tmp_path / "x.png", width=1, height=1)

    engine2 = TesseractCliEngine()

    def oserror_run(args: list[str]):
        if "--list-langs" in args:
            return Result(b"")
        raise OSError("cannot execute")

    monkeypatch.setattr(engine2, "_run", oserror_run)
    with pytest.raises(OcrUnavailableError, match="Не удалось запустить"):
        engine2.recognize(tmp_path / "x.png", width=1, height=1)

    engine3 = TesseractCliEngine()

    def fail_run(args: list[str]):
        if "--list-langs" in args:
            return Result(b"")
        return Result(b"", returncode=1, stderr=b"bad image")

    monkeypatch.setattr(engine3, "_run", fail_run)
    with pytest.raises(OcrError, match="не смог обработать изображение"):
        engine3.recognize(tmp_path / "x.png", width=1, height=1)
