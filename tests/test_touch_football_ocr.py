"""Регрессии Phase 04.1. Исходные изображения передаются локально."""

from __future__ import annotations

import os
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from ocr.service import OcrService, apply_page_side
from services.result_models import DraftPayload, PlayerDraft, new_draft_payload
from services.results_logic import apply_parsed_half, apply_touch_football_players, validate_draft

_REFERENCE = {
    1: (
        ("MIL", 5, 0, "PAR"), ((140, 7, 56), (110, 2, 44)), "walttXdesiree",
        {"walttXdesiree": {"goals": 5}, "youseemee": {"assists": 1},
         "Vinchester": {"saves": 3}, "Verp_Luka": {"saves": 1}},
    ),
    2: (
        ("PAR", 1, 4, "MIL"), ((104, 2, 44), (131, 9, 55)), "youseemee",
        {"walttXdesiree": {"goals": 2}, "youseemee": {"goals": 1, "assists": 1},
         "Verp_Luka": {"goals": 1}, "Vinchester": {"saves": 3}},
    ),
}


@pytest.mark.parametrize("half", [1, 2])
async def test_calibration_screenshots(half: int) -> None:
    directory = os.getenv("LT_OCR_CALIBRATION_DIR")
    if not directory or not (path := Path(directory) / f"half-{half}.png").is_file():
        pytest.skip("Set LT_OCR_CALIBRATION_DIR to the local directory with half-1.png and half-2.png.")
    service = OcrService()
    if not await service.is_available():
        pytest.skip("Tesseract is unavailable.")
    expected_score, expected_stats, expected_mvp, expected_players = _REFERENCE[half]
    original = path.read_bytes()
    reduced = BytesIO()
    with Image.open(BytesIO(original)) as image:
        image.convert("RGB").resize((1280, 720), Image.Resampling.LANCZOS).save(reduced, "JPEG", quality=70)
    for data, check_players in ((original, True), (reduced.getvalue(), False)):
        facts = SimpleNamespace(
            home_tokens=("MIL",), away_tokens=("OTHER",), home_label="Milan", away_label="Other",
        )
        recognition = await service.recognize(data, half=half, facts=facts)
        assert recognition.left_side is None
        assert "не совпадают с выбранным матчем" in recognition.side_message
        page = recognition.page
        assert tuple(page[key] for key in ("left_abbreviation", "left_score", "right_score",
                                           "right_abbreviation")) == expected_score
        assert tuple(tuple(page["team_stats"][side][key] for key in ("shots", "shots_on_target", "possession"))
                     for side in ("left", "right")) == expected_stats
        if not check_players:
            continue
        assert page["mvp_name"] == expected_mvp
        players = {
            row["nickname"]: {key: row[key] for key in ("goals", "assists", "saves") if key in row}
            for row in page["players"]
        }
        # The remaining first-half name is disputed. Verify its displayed value
        # separately and leave identification to the administrator's roster.
        if half == 1:
            unverified = set(players) - set(expected_players)
            assert len(unverified) == 1
            assert players.pop(unverified.pop()) == {"saves": 3}
        assert players == expected_players
        assert all(row.get("source_side") is None for row in page["players"])


def test_unknown_score_survives_reload_and_blocks_confirmation() -> None:
    payload = new_draft_payload(1, home_label="H", away_label="A")
    apply_parsed_half(payload, 1, {"left_side": "home", "home_score": None, "away_score": 0})
    restored = DraftPayload.from_dict(payload.to_dict())
    assert restored.half(1).home_score is None
    assert restored.half(1).away_score == 0
    assert restored.total_score() == (None, 0)
    assert validate_draft(restored).errors


def test_leaderboard_uses_roster_and_maps_each_half_independently() -> None:
    payload = new_draft_payload(1, home_label="H", away_label="A")
    page = {
        "touch_football": True, "left_score": 2, "right_score": 0, "mvp_name": "Runner",
        "players": [{"nickname": "Runner", "goals": 2}, {"nickname": "Missing", "goals": 1},
                    {"nickname": "Duplicate", "saves": 3}],
    }
    first = apply_page_side(page, left_side="home", half=1)
    apply_parsed_half(payload, 1, first)
    assert payload.players == []
    runner = PlayerDraft(key="p1", nickname="Runner", team_side="home", halves=(1, 2), note="lineup")
    payload.players = [
        runner,
        PlayerDraft(key="p2", nickname="Duplicate", team_side="home", halves=(1, 2), note="lineup"),
        PlayerDraft(key="p3", nickname="Duplicate", team_side="away", halves=(1, 2), note="lineup"),
    ]
    warnings = apply_touch_football_players(payload, 1, first)
    assert any("Duplicate" in warning and "подтвердите" in warning for warning in warnings)
    assert any("Missing" in warning for warning in warnings)
    second = apply_page_side({**page, "left_score": 1, "right_score": 3}, left_side="away", half=2)
    apply_parsed_half(payload, 2, second)
    assert payload.total_score() == (5, 1)
    assert runner.goals == 4
    assert runner.half_stats == {"1": {"goals": 2}, "2": {"goals": 2}}
    assert payload.team_stat(2, "home").mvp_name == "Runner"
    assert all(not player.half_stats for player in payload.players[1:])
    assert any("не совпадает со счётом" in warning for warning in validate_draft(payload).warnings)
