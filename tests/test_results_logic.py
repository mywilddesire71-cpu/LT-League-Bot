"""Чистые тесты доменной логики Phase 04 (без SQLite, Telegram и OCR-движков)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from database.results_records import (
    LineupRecord,
    MatchResultRecord,
    PlayerHalfStatsRecord,
    PlayerStatsRecord,
    ResultBundle,
    ResultHalfRecord,
    SubstitutionRecord,
    TeamStatsRecord,
)
from services.result_models import (
    KIND_CANCELLED,
    KIND_NORMAL,
    KIND_TECH_AWAY_LOSS,
    KIND_TECH_HOME_LOSS,
    SIDE_AWAY,
    SIDE_HOME,
    DraftPayload,
    HalfDraft,
    PlayerDraft,
    SubstitutionDraft,
    new_draft_payload,
)
from services.results_logic import (
    ResultDraftError,
    add_player_from_text,
    apply_lineups_text,
    apply_parsed_half,
    apply_scores,
    delete_player,
    edit_player_field,
    find_similar_players,
    merge_parsed_halves,
    merge_players,
    nicknames_similar,
    parse_lineups_text,
    parse_manual_result_text,
    parse_score_pair,
    parse_scores_input,
    parse_team_stats_text,
    payload_from_bundle,
    recalculate_totals,
    result_kind_scores,
    swap_sides,
    validate_draft,
    validate_result_kind,
)


def test_quick_import_matches_existing_roster_and_rejects_mismatched_clubs_or_score() -> None:
    previous = new_draft_payload(5, home_label="Милан", away_label="ПСЖ")
    previous.players = [
        PlayerDraft("p7", "Starter", SIDE_HOME, position="ГК", halves=(1,), note="lineup"),
    ]
    text = "Милан — ПСЖ\nСчёт: 1:0\nТаймы: 1:0, 0:0\nМилан:\nstarter | ГК | 0+0+0"
    kwargs = dict(match_id=5, home_label="Милан", away_label="ПСЖ", quick_import=True, previous=previous)
    payload, warnings = parse_manual_result_text(text, **kwargs)
    assert not warnings
    assert payload.team_stats == []
    assert payload.players[0].nickname == "Starter" and payload.players[0].key == "p7"
    assert payload.players[0].halves == (1,)
    assert payload.players[0].half_stats == {}
    with pytest.raises(ResultDraftError, match="выбранный матч"):
        parse_manual_result_text(text.replace("Милан — ПСЖ", "ПСЖ — Милан"), **kwargs)
    with pytest.raises(ResultDraftError, match="суммой таймов"):
        parse_manual_result_text(text.replace("Счёт: 1:0", "Счёт: 2:0"), **kwargs)
    parse_team_stats_text(payload, "Итог: Владение: 51,25:48.75")
    assert payload.team_stat(0, SIDE_HOME).possession == 51.25
    parse_team_stats_text(payload, "Итог: Владение: —")
    assert payload.team_stat(0, SIDE_HOME).possession is None


def _whatsapp_half_one() -> dict:
    return {
        "left_side": SIDE_HOME,
        "left_abbreviation": "MIL",
        "right_abbreviation": "PAR",
        "home_score": 5,
        "away_score": 0,
        "players": [
            {"nickname": "Vinchester", "source_side": "left", "goals": 4, "assists": 1, "saves": 0, "confidence": 0.95},
            {"nickname": "Pedri", "source_side": "left", "goals": 1, "assists": 2, "saves": 3, "confidence": 0.9},
            {"nickname": "Parisien", "source_side": "right", "goals": 0, "assists": 0, "saves": 5, "confidence": 0.8},
            {"nickname": "OnlyFirst", "source_side": "right", "goals": 0, "assists": 1, "saves": 0, "confidence": 1.0},
        ],
        "team_stats": {
            "left": {"possession": 60.0, "shots": 12, "shots_on_target": 8, "mvp_name": "Vinchester"},
            "right": {"possession": 40.0, "shots": 4, "shots_on_target": 2, "mvp_name": ""},
        },
        "warnings": ["Предупреждение первого тайма"],
    }


def _whatsapp_half_two() -> dict:
    # Во втором тайме команды поменялись сторонами: слева PAR, справа MIL.
    return {
        "left_side": SIDE_AWAY,
        "left_abbreviation": "PAR",
        "right_abbreviation": "MIL",
        "home_score": 4,
        "away_score": 1,
        "players": [
            {"nickname": "Parisien", "source_side": "left", "goals": 1, "assists": 0, "saves": 4, "confidence": 0.85},
            {"nickname": "vinchester", "source_side": "right", "goals": 3, "assists": 2, "saves": 0, "confidence": 0.9},
            {"nickname": "Pedri", "source_side": "right", "goals": 1, "assists": 1, "saves": 2, "confidence": 0.9},
            {"nickname": "OnlySecond", "source_side": "left", "goals": 0, "assists": 0, "saves": 2, "confidence": 0.9},
        ],
        "team_stats": {
            "left": {"possession": 55.0, "shots": 7, "shots_on_target": 4, "mvp_name": "Parisien"},
            "right": {"possession": 45.0, "shots": 11, "shots_on_target": 6, "mvp_name": "Vinchester"},
        },
        "warnings": [],
    }


def _valid_payload() -> DraftPayload:
    payload = new_draft_payload(
        1, home_label="Милан", away_label="ПСЖ", home_score=2, away_score=1
    )
    payload.halves[0].home_score = 2
    payload.halves[0].away_score = 1
    payload.halves[1].home_score = 0
    payload.halves[1].away_score = 0
    payload.players = [
        PlayerDraft("p1", "MilanGK", SIDE_HOME, "ГК"),
        PlayerDraft("p2", "MilanCM", SIDE_HOME, "ЦП", goals=2, assists=1),
        PlayerDraft("p3", "MilanST1", SIDE_HOME, "НАП"),
        PlayerDraft("p4", "MilanST2", SIDE_HOME, "НАП"),
        PlayerDraft("p5", "ParisGK", SIDE_AWAY, "ГК"),
        PlayerDraft("p6", "ParisCM", SIDE_AWAY, "ЦП", assists=1),
        PlayerDraft("p7", "ParisST1", SIDE_AWAY, "НАП", goals=1),
        PlayerDraft("p8", "ParisST2", SIDE_AWAY, "НАП", saves=2),
    ]
    for half in (1, 2):
        payload.team_stat(half, SIDE_HOME).possession = 51.0
        payload.team_stat(half, SIDE_AWAY).possession = 49.0
        payload.team_stat(half, SIDE_HOME).shots = 10
        payload.team_stat(half, SIDE_HOME).shots_on_target = 5
        payload.team_stat(half, SIDE_AWAY).shots = 8
        payload.team_stat(half, SIDE_AWAY).shots_on_target = 4
    return payload


# --- Черновик и сериализация -------------------------------------------------


def test_draft_payload_round_trip_and_defaults() -> None:
    payload = _valid_payload()
    payload.team_stat(1, SIDE_HOME).mvp_name = "MilanCM"
    payload.substitutions.append(
        SubstitutionDraft(SIDE_HOME, 2, "MilanST1", "MilanST2", "НАП")
    )
    payload.halves[1].left_side = SIDE_AWAY
    data = payload.to_dict()
    restored = DraftPayload.from_dict(data)

    assert restored.match_id == 1
    assert restored.home_label == "Милан"
    assert restored.total_score() == (2, 1)
    assert [item.half for item in restored.halves] == [1, 2]
    assert restored.half(2).left_side == SIDE_AWAY
    assert len(restored.players) == 8
    assert restored.players[1].goals == 2
    assert restored.team_stat(1, SIDE_HOME).mvp_name == "MilanCM"
    assert restored.substitutions[0].player_in == "MilanST2"
    # Поля с умолчаниями восстанавливаются в корректные типы.
    assert DraftPayload.from_dict({"match_id": 9}).total_score() == (0, 0)
    assert restored.player("p1").team_side == SIDE_HOME
    assert restored.players_for(SIDE_HOME)[0].key == "p1"


def test_payload_next_player_index_and_stat_defaults() -> None:
    payload = new_draft_payload(5, home_label="A", away_label="B")
    assert payload.total_score() == (0, 0)
    assert payload.next_player_index() == 1
    payload.players.append(PlayerDraft("p7", "X", SIDE_HOME))
    payload.players.append(PlayerDraft("custom", "Y", SIDE_AWAY))
    assert payload.next_player_index() == 8
    stat = payload.team_stat(2, SIDE_AWAY)
    assert stat.half == 2 and stat.side == SIDE_AWAY
    assert payload.get_team_stat(2, SIDE_AWAY) is stat
    assert payload.get_team_stat(1, SIDE_AWAY) is None


def test_player_helpers_half_position_and_opt_int() -> None:
    player = PlayerDraft("p1", "Nick", SIDE_HOME, "ЦП")
    player.half_stats = {"1": {"goals": 1, "assists": None, "saves": 0}}
    assert player.stat_in_half(1, "goals") == 1
    assert player.stat_in_half(1, "assists") is None
    assert player.stat_in_half(2, "goals") is None
    assert player.position_for_half(1) == "ЦП"
    player.position_by_half = {"2": "НАП"}
    assert player.position_for_half(1) == "ЦП"
    assert player.position_for_half(2) == "НАП"
    restored = PlayerDraft.from_dict(
        {
            "key": "p1",
            "nickname": "Nick",
            "team_side": "bad",
            "half_stats": {"1": {"goals": "2", "assists": "bad", "saves": ""}},
            "halves": [0, 2, 2, 7],
        }
    )
    assert restored.team_side == SIDE_HOME
    assert restored.halves == (2,)
    assert restored.half_stats == {"1": {"goals": 2, "assists": None, "saves": None}}
    # Некорректный набор таймов заменяется на оба.
    assert PlayerDraft.from_dict({"key": "p2", "nickname": "N", "halves": [9]}).halves == (1, 2)


# --- Объединение таймов ------------------------------------------------------


def test_merge_two_halves_with_swapped_sides_sums_to_9_1() -> None:
    payload, warnings = merge_parsed_halves(
        match_id=10,
        home_label="Милан",
        away_label="ПСЖ",
        parsed_halves={1: _whatsapp_half_one(), 2: _whatsapp_half_two()},
    )
    assert payload.total_score() == (9, 1)
    assert [(item.half, item.home_score, item.away_score) for item in payload.halves] == [
        (1, 5, 0),
        (2, 4, 1),
    ]
    assert payload.half(1).left_side == SIDE_HOME
    assert payload.half(2).left_side == SIDE_AWAY
    assert payload.half(1).left_abbreviation == "MIL"
    assert payload.half(2).left_abbreviation == "PAR"

    vinchester = next(item for item in payload.players if item.nickname == "Vinchester")
    assert vinchester.team_side == SIDE_HOME
    assert vinchester.goals == 7
    assert vinchester.assists == 3
    assert vinchester.saves == 0
    assert vinchester.halves == (1, 2)
    assert vinchester.stat_in_half(1, "goals") == 4
    assert vinchester.stat_in_half(2, "goals") == 3
    # Регистр никнейма во втором тайме не создаёт дубль.
    assert len([item for item in payload.players if item.nickname.casefold() == "vinchester"]) == 1

    pedri = next(item for item in payload.players if item.nickname == "Pedri")
    assert (pedri.goals, pedri.assists, pedri.saves) == (2, 3, 5)
    parisien = next(item for item in payload.players if item.nickname == "Parisien")
    assert parisien.team_side == SIDE_AWAY
    assert (parisien.goals, parisien.assists, parisien.saves) == (1, 0, 9)

    # Игроки, найденные только в одном тайме, сохраняются отдельными записями.
    only_first = next(item for item in payload.players if item.nickname == "OnlyFirst")
    only_second = next(item for item in payload.players if item.nickname == "OnlySecond")
    assert only_first.team_side == SIDE_AWAY and only_first.halves == (1,)
    assert only_second.team_side == SIDE_AWAY and only_second.halves == (2,)
    assert only_second.stat_in_half(1, "saves") is None

    # Командная статистика разложена по home/away с учётом смены сторон,
    # исходные значения обоих таймов хранятся раздельно.
    first_home = payload.team_stat(1, SIDE_HOME)
    assert (first_home.possession, first_home.shots, first_home.shots_on_target) == (60.0, 12, 8)
    assert first_home.mvp_name == "Vinchester"
    second_home = payload.team_stat(2, SIDE_HOME)
    assert (second_home.possession, second_home.shots, second_home.shots_on_target) == (45.0, 11, 6)
    assert second_home.mvp_name == "Vinchester"
    second_away = payload.team_stat(2, SIDE_AWAY)
    assert (second_away.possession, second_away.shots, second_away.shots_on_target) == (55.0, 7, 4)
    assert payload.team_stat(1, SIDE_AWAY).mvp_name == ""

    assert warnings == ["Предупреждение первого тайма"]
    assert "Предупреждение первого тайма" in payload.notes


def test_merge_does_not_auto_merge_similar_nicknames() -> None:
    first = {
        "left_side": SIDE_HOME,
        "home_score": 1,
        "away_score": 0,
        "players": [{"nickname": "Vinchester", "source_side": "left", "goals": 1, "assists": 0, "saves": 0}],
        "team_stats": {},
    }
    second = {
        "left_side": SIDE_HOME,
        "home_score": 1,
        "away_score": 0,
        "players": [{"nickname": "Vinchestr", "source_side": "left", "goals": 1, "assists": 0, "saves": 0}],
        "team_stats": {},
    }
    payload, warnings = merge_parsed_halves(
        match_id=1, home_label="A", away_label="B", parsed_halves={1: first, 2: second}
    )
    names = [item.nickname for item in payload.players]
    assert names == ["Vinchester", "Vinchestr"]
    assert any("похож на уже добавленного игрока" in item for item in warnings)
    assert any("Автоматически не объединено" in item for item in warnings)


def test_merge_handles_missing_stats_and_duplicate_in_same_half() -> None:
    parsed = {
        "left_side": SIDE_HOME,
        "home_score": 2,
        "away_score": 0,
        "players": [
            {"nickname": "Striker", "source_side": "left", "goals": 1, "assists": None, "saves": 0},
            {"nickname": "striker", "source_side": "left", "goals": 1, "assists": 0, "saves": 0},
        ],
        "team_stats": {},
    }
    payload, warnings = merge_parsed_halves(
        match_id=1,
        home_label="A",
        away_label="B",
        parsed_halves={1: parsed, 2: {"left_side": SIDE_HOME, "home_score": 0, "away_score": 0, "players": [], "team_stats": {}}},
    )
    records = [item for item in payload.players if item.nickname.casefold() == "striker"]
    assert len(records) == 2
    assert any("не распознаны: ассисты" in item for item in warnings)
    assert any("встречается в распознавании дважды" in item for item in warnings)
    assert records[0].goals == 1
    assert records[0].assists == 0


def test_merge_parsed_halves_requires_side_and_both_halves() -> None:
    with pytest.raises(ResultDraftError, match="не определено, какой клуб слева"):
        merge_parsed_halves(
            match_id=1,
            home_label="A",
            away_label="B",
            parsed_halves={1: {"left_side": None}, 2: _whatsapp_half_two()},
        )
    with pytest.raises(ResultDraftError, match="Нет распознанных данных для 2-й тайм"):
        merge_parsed_halves(
            match_id=1,
            home_label="A",
            away_label="B",
            parsed_halves={1: _whatsapp_half_one()},
        )


def test_apply_parsed_half_replaces_only_own_half_and_keeps_manual() -> None:
    payload, _ = merge_parsed_halves(
        match_id=1,
        home_label="Милан",
        away_label="ПСЖ",
        parsed_halves={1: _whatsapp_half_one(), 2: _whatsapp_half_two()},
    )
    manual = add_player_from_text(payload, "Милан | Coach | ЦП | 0 | 0 | 0")
    payload.players.append(
        PlayerDraft("extra", "ManualOnly", SIDE_HOME, "НАП", note="manual", goals=0)
    )

    replacement = {
        "left_side": SIDE_HOME,
        "left_abbreviation": "MIL",
        "right_abbreviation": "PAR",
        "home_score": 2,
        "away_score": 1,
        "players": [
            {"nickname": "Vinchester", "source_side": "left", "goals": 2, "assists": 0, "saves": 0},
            {"nickname": "Newbie", "source_side": "left", "goals": 0, "assists": 1, "saves": 0},
            {"nickname": "Parisien", "source_side": "right", "goals": 1, "assists": 0, "saves": 2},
        ],
        "team_stats": {
            "left": {"possession": 52.0, "shots": 6, "shots_on_target": 3, "mvp_name": ""},
            "right": {"possession": 48.0, "shots": 5, "shots_on_target": 2, "mvp_name": ""},
        },
        "warnings": [],
    }
    warnings = apply_parsed_half(payload, 1, replacement)

    # Счёт первого тайма обновлён, второго — сохранён.
    assert payload.total_score() == (6, 2)
    assert payload.half(1).home_score == 2 and payload.half(2).home_score == 4
    assert payload.half(1).left_side == SIDE_HOME
    # Первый тайм перезаписан: OnlyFirst (только 1-й тайм) исчез, Newbie появился.
    nicknames = {item.nickname for item in payload.players}
    assert "OnlyFirst" not in nicknames
    assert "Newbie" in nicknames
    # Игрок обоих таймов сохранил второй тайм, а первый заменился.
    vinchester = next(item for item in payload.players if item.nickname == "Vinchester")
    assert vinchester.stat_in_half(1, "goals") == 2
    assert vinchester.stat_in_half(2, "goals") == 3
    assert (vinchester.goals, vinchester.assists) == (5, 2)
    # Ручные игроки не затронуты.
    assert payload.player(manual.key) is not None
    assert payload.player("extra") is not None
    # Игрок только второго тайма не тронут.
    assert "OnlySecond" in nicknames
    # Статистика первого тайма заменена, второго — осталась.
    assert payload.team_stat(1, SIDE_HOME).possession == 52.0
    assert payload.team_stat(2, SIDE_HOME).possession == 45.0
    assert payload.half(1).left_abbreviation == "MIL"
    assert isinstance(warnings, list)


def test_apply_parsed_half_validates_inputs() -> None:
    payload = new_draft_payload(1, home_label="A", away_label="B")
    with pytest.raises(ResultDraftError, match="Тайм должен быть 1 или 2"):
        apply_parsed_half(payload, 3, {"left_side": SIDE_HOME})
    with pytest.raises(ResultDraftError, match="Нет распознанных данных"):
        apply_parsed_half(payload, 1, None)  # type: ignore[arg-type]
    with pytest.raises(ResultDraftError, match="не определено, какой клуб слева"):
        apply_parsed_half(payload, 1, {"left_side": None})


def test_apply_parsed_half_reset_stats_false_appends_and_keeps() -> None:
    payload, _ = merge_parsed_halves(
        match_id=1,
        home_label="Милан",
        away_label="ПСЖ",
        parsed_halves={1: _whatsapp_half_one(), 2: _whatsapp_half_two()},
    )
    extra = {
        "left_side": SIDE_HOME,
        "home_score": 1,
        "away_score": 0,
        "players": [{"nickname": "Vinchester", "source_side": "left", "goals": 1, "assists": 0, "saves": 0}],
        "team_stats": {"left": {"possession": 70.0}},
    }
    apply_parsed_half(payload, 1, extra, reset_stats=False)
    # Без перезаписи статистика тайма меняется поверх, а старые игроки не удаляются.
    assert payload.half(1).home_score == 1
    assert payload.team_stat(1, SIDE_HOME).possession == 70.0
    assert len([item for item in payload.players if item.nickname == "Vinchester"]) == 2
    assert any(item.nickname == "OnlyFirst" for item in payload.players)


# --- Редакторские операции ---------------------------------------------------


def test_swap_sides_swaps_everything() -> None:
    payload = _valid_payload()
    payload.halves[0].left_side = SIDE_HOME
    payload.halves[1].left_side = SIDE_AWAY
    payload.team_stat(1, SIDE_HOME).shots = 11
    payload.team_stat(1, SIDE_AWAY).shots = 3
    payload.substitutions.append(SubstitutionDraft(SIDE_HOME, 2, "A", "B"))
    swap_sides(payload)
    assert payload.total_score() == (1, 2)
    assert payload.half(1).left_side == SIDE_AWAY
    assert payload.half(2).left_side == SIDE_HOME
    assert payload.players_for(SIDE_HOME)[0].nickname == "ParisGK"
    assert payload.players_for(SIDE_AWAY)[0].nickname == "MilanGK"
    assert payload.team_stat(1, SIDE_AWAY).shots == 11
    assert payload.team_stat(1, SIDE_HOME).shots == 3
    assert payload.substitutions[0].team_side == SIDE_AWAY


def test_edit_player_field_nickname_position_team_and_stats() -> None:
    payload = _valid_payload()
    player = payload.player("p2")
    assert player is not None
    player.position_by_half = {"1": "ЦП", "2": "НАП"}
    player.half_stats = {"1": {"goals": 2, "assists": 1, "saves": 0}, "2": {"goals": 0, "assists": 0, "saves": 0}}

    edit_player_field(payload, "p2", "nickname", "  New   Nick\u200b ")
    assert player.nickname == "New Nick"
    with pytest.raises(ResultDraftError, match="Никнейм не может быть пустым"):
        edit_player_field(payload, "p2", "nickname", "   ")
    with pytest.raises(ResultDraftError, match="длиннее 40"):
        edit_player_field(payload, "p2", "nickname", "x" * 41)

    edit_player_field(payload, "p2", "position", "  НАП  ")
    assert player.position == "НАП"
    assert player.position_by_half == {}
    with pytest.raises(ResultDraftError, match="Позиция не может быть пустой"):
        edit_player_field(payload, "p2", "position", "")
    with pytest.raises(ResultDraftError, match="длиннее 16"):
        edit_player_field(payload, "p2", "position", "x" * 17)

    edit_player_field(payload, "p2", "team_side", "ПСЖ")
    assert player.team_side == SIDE_AWAY
    edit_player_field(payload, "p2", "team_side", "хозяева")
    assert player.team_side == SIDE_HOME
    with pytest.raises(ResultDraftError, match="Неизвестная команда"):
        edit_player_field(payload, "p2", "team_side", "Барселона")

    player.half_stats = {"1": {"goals": 2, "assists": 1, "saves": 0}, "2": {"goals": 0, "assists": 0, "saves": 0}}
    edit_player_field(payload, "p2", "goals", "5")
    assert player.goals == 5
    # Ручная правка итогового значения очищает разбивку по таймам только у этого поля.
    assert player.stat_in_half(1, "goals") is None
    assert player.stat_in_half(2, "goals") is None
    assert player.stat_in_half(1, "assists") == 1

    for bad in ("", "-1", "100", "abc", "1.5"):
        with pytest.raises(ResultDraftError):
            edit_player_field(payload, "p2", "assists", bad)
    with pytest.raises(ResultDraftError, match="Неизвестное поле"):
        edit_player_field(payload, "p2", "unknown", "1")
    with pytest.raises(ResultDraftError, match="Игрок не найден"):
        edit_player_field(payload, "missing", "goals", "1")


def test_delete_add_and_merge_players() -> None:
    payload = new_draft_payload(1, home_label="Милан", away_label="ПСЖ")
    first = add_player_from_text(payload, "Милан | Alpha | ЦП | 2 | 1 | 0")
    assert (first.goals, first.assists, first.saves) == (2, 1, 0)
    assert first.note == "manual"
    second = add_player_from_text(payload, "гости | Beta | НАП | 1")
    assert second.team_side == SIDE_AWAY
    assert (second.goals, second.assists, second.saves) == (1, 0, 0)

    with pytest.raises(ResultDraftError, match="Формат"):
        add_player_from_text(payload, "Милан | Alpha")
    with pytest.raises(ResultDraftError, match="Команда не распознана"):
        add_player_from_text(payload, "Барса | Alpha | ЦП")
    with pytest.raises(ResultDraftError, match="Никнейм не может быть пустым"):
        add_player_from_text(payload, "Милан |  | ЦП")
    with pytest.raises(ResultDraftError, match="Позиция не может быть пустой"):
        add_player_from_text(payload, "Милан | Alpha | ")
    with pytest.raises(ResultDraftError, match="Голы"):
        add_player_from_text(payload, "Милан | Alpha | ЦП | -1")

    # Объединение записей одной команды: статистика и разбивка по таймам суммируются.
    payload.players.clear()
    a = PlayerDraft(
        "p1",
        "Vinchester",
        SIDE_HOME,
        "ЦП",
        goals=1,
        assists=0,
        saves=0,
        halves=(1,),
        half_stats={"1": {"goals": 1, "assists": None, "saves": 0}},
        confidence=0.9,
    )
    b = PlayerDraft(
        "p2",
        "Vinchestr",
        SIDE_HOME,
        "НАП",
        goals=2,
        assists=1,
        saves=0,
        halves=(1, 2),
        half_stats={"1": {"goals": 2, "assists": 1, "saves": 0}, "2": {"goals": 0, "assists": 0, "saves": 0}},
        confidence=0.7,
    )
    c = PlayerDraft("p3", "Other", SIDE_AWAY, "ГК")
    payload.players = [a, b, c]
    merged = merge_players(payload, "p1", "p2")
    assert merged is a
    assert merged.note == "merged"
    assert merged.halves == (1, 2)
    # В одном тайме показатели складываются для перекрывающихся полей.
    assert merged.stat_in_half(1, "goals") == 3
    assert merged.stat_in_half(1, "assists") == 1
    assert merged.goals == 3 and merged.assists == 1
    assert merged.position == "ЦП"
    assert merged.confidence == 0.7
    assert payload.player("p2") is None
    assert len(payload.players) == 2

    with pytest.raises(ResultDraftError, match="две разные записи"):
        merge_players(payload, "p1", "p1")
    with pytest.raises(ResultDraftError, match="только записи одной команды"):
        merge_players(payload, "p1", "p3")
    with pytest.raises(ResultDraftError, match="уже удалена"):
        merge_players(payload, "p1", "p2")

    removed = delete_player(payload, "p3")
    assert removed.nickname == "Other"
    with pytest.raises(ResultDraftError, match="уже удалён"):
        delete_player(payload, "p3")


def test_similarity_helpers() -> None:
    assert nicknames_similar("Vinchester", "vinchestr") is True
    assert nicknames_similar("Vinchester", "Vinchester") is False
    assert nicknames_similar("GK", "GK") is False
    assert nicknames_similar("Alpha", "Omega") is False
    payload = new_draft_payload(1, home_label="A", away_label="B")
    payload.players.append(PlayerDraft("p1", "Vinchester", SIDE_HOME))
    found = find_similar_players(payload, SIDE_HOME, "Vinchestr")
    assert [item.key for item in found] == ["p1"]
    assert find_similar_players(payload, SIDE_HOME, "Vinchestr", exclude_key="p1") == []
    assert find_similar_players(payload, SIDE_AWAY, "Vinchestr") == []


# --- Счёт, статистика, составы, ручной ввод ----------------------------------


def test_parse_score_pair_and_scores_input() -> None:
    assert parse_score_pair(" 5 : 2 ") == (5, 2)
    assert parse_score_pair("3-1") == (3, 1)
    assert parse_score_pair("0:99") == (0, 99)
    for bad in ("", "5", "5:2:1", "100:0", "a:b"):
        with pytest.raises(ResultDraftError):
            parse_score_pair(bad)

    assert parse_scores_input("5:2, 0:1") == {1: (5, 2), 2: (0, 1)}
    assert parse_scores_input("5:2, 0:1") == {1: (5, 2), 2: (0, 1)}
    assert parse_scores_input("1т 5:2, 2т 0:1") == {1: (5, 2), 2: (0, 1)}
    assert parse_scores_input("2т: 0:1") == {2: (0, 1)}
    assert parse_scores_input("1-й тайм 3-1; 2-й тайм 1-0") == {1: (3, 1), 2: (1, 0)}
    with pytest.raises(ResultDraftError, match="Укажите счёт обоих таймов"):
        parse_scores_input("5:2")
    with pytest.raises(ResultDraftError, match="указан дважды"):
        parse_scores_input("1т 5:2, 1т 0:1")
    with pytest.raises(ResultDraftError):
        parse_scores_input("")
    with pytest.raises(ResultDraftError):
        parse_scores_input("abc")
    with pytest.raises(ResultDraftError, match="слишком много"):
        parse_scores_input("5:2, 0:1, 1:0")

    payload = new_draft_payload(1, home_label="A", away_label="B")
    changes = apply_scores(payload, "1т 3:1")
    assert changes == {1: (3, 1)}
    assert payload.half(1).home_score == 3 and payload.half(2).home_score == 0


def test_parse_team_stats_text_valid_and_errors() -> None:
    payload = new_draft_payload(1, home_label="A", away_label="B")
    touched = parse_team_stats_text(
        payload,
        "1т: владение 55:45, удары 10:7, в створ 5:3\n"
        "2т: удары 8:9, в створ 2:4, владение 48.5:51.5",
    )
    assert touched == [1, 2]
    home1 = payload.team_stat(1, SIDE_HOME)
    away1 = payload.team_stat(1, SIDE_AWAY)
    assert (home1.possession, home1.shots, home1.shots_on_target) == (55.0, 10, 5)
    assert (away1.possession, away1.shots, away1.shots_on_target) == (45.0, 7, 3)
    home2 = payload.team_stat(2, SIDE_HOME)
    away2 = payload.team_stat(2, SIDE_AWAY)
    assert (home2.possession, home2.shots, home2.shots_on_target) == (48.5, 8, 2)
    assert (away2.possession, away2.shots, away2.shots_on_target) == (51.5, 9, 4)

    with pytest.raises(ResultDraftError, match="Введите командную статистику"):
        parse_team_stats_text(payload, "   ")
    with pytest.raises(ResultDraftError, match="начните с «1т:»"):
        parse_team_stats_text(payload, "владение 50:50")
    with pytest.raises(ResultDraftError, match="не найдено ни"):
        parse_team_stats_text(payload, "1т: что-то 5:6")
    with pytest.raises(ResultDraftError, match="в диапазоне от 0 до 100"):
        parse_team_stats_text(payload, "1т: владение 120:20")


def test_parse_lineups_text_and_apply() -> None:
    parsed = parse_lineups_text(
        "Милан:\n"
        "Vinchester | ГК\n"
        "Pedri | ЦП | 2\n"
        "Striker | НАП | 1-2\n"
        "Замена: Old -> New (2-й тайм)\n"
        "ПСЖ:\n"
        "Parisien | ВР | 1 и 2\n",
        home_label="Милан",
        away_label="ПСЖ",
    )
    assert parsed.errors == []
    assert len(parsed.entries) == 5
    first, second, third, sub, away_player = parsed.entries
    assert (first.nickname, first.position, first.halves, first.team_side) == ("Vinchester", "ГК", None, SIDE_HOME)
    assert second.halves == (2,)
    assert third.halves == (1, 2)
    assert isinstance(sub, SubstitutionDraft)
    assert (sub.team_side, sub.half, sub.player_out, sub.player_in) == (SIDE_HOME, 2, "Old", "New")
    assert (away_player.team_side, away_player.position, away_player.halves) == (SIDE_AWAY, "ВР", (1, 2))

    bad = parse_lineups_text(
        "Неизвестно:\n"
        "Nick | ГК\n"
        "Милан:\n"
        "Nick | ГК\n"
        "nick | ЦП\n"
        "MissingPosition\n"
        " | ГК\n"
        "Player | \n"
        "Player2 | ГК | 3\n",
        home_label="Милан",
        away_label="ПСЖ",
    )
    assert any("команда «Неизвестно» не распознана" in item for item in bad.errors)
    assert any("уже указан в составе" in item for item in bad.errors)
    assert any("формат «Никнейм | Позиция»" in item for item in bad.errors)
    assert any("пустой никнейм" in item for item in bad.errors)
    assert any("укажите позицию" in item for item in bad.errors)
    assert any("Таймы указываются как" in item for item in bad.errors)
    assert parse_lineups_text("", home_label="A", away_label="B").errors == [
        "Список составов пуст. Укажите хотя бы одного игрока."
    ]


def test_apply_lineups_matches_recognized_and_warns_about_similar() -> None:
    payload = new_draft_payload(1, home_label="Милан", away_label="ПСЖ")
    payload.players = [
        PlayerDraft("p1", "Vinchester", SIDE_HOME, halves=(1,)),
        PlayerDraft("p2", "Pedri", SIDE_HOME, "ЦП", note="ocr"),
    ]
    warnings = apply_lineups_text(
        payload,
        "Милан:\n"
        "Vinchester | ГК | 1\n"
        "Pedri | ЦП | 1-2\n"
        "Vinchestr | НАП\n"
        "Замена: Vinchester -> Vinchestr (2-й тайм)\n",
    )
    vinchester = payload.player("p1")
    assert vinchester is not None
    assert vinchester.position == "ГК"
    assert vinchester.position_by_half == {"1": "ГК"}
    assert vinchester.halves == (1,)
    pedri = payload.player("p2")
    assert pedri.position == "ЦП"
    assert pedri.position_by_half == {"1": "ЦП", "2": "ЦП"}
    assert pedri.halves == (1, 2)
    added = next(item for item in payload.players if item.nickname == "Vinchestr")
    assert added.note == "lineup"
    assert added.position == "НАП"
    assert added.position_by_half == {"1": "НАП", "2": "НАП"}
    assert any("не совпал по написанию" in item for item in warnings)
    assert payload.substitutions[-1].player_in == "Vinchestr"

    payload2 = new_draft_payload(1, home_label="A", away_label="B")
    with pytest.raises(ResultDraftError, match="команда"):
        apply_lineups_text(payload2, "C:\nX | ГК\n")


def test_parse_manual_result_text_full_and_warnings() -> None:
    payload, warnings = parse_manual_result_text(
        "1т: 5:2\n"
        "2т: 0:1\n"
        "Милан:\n"
        "Vinchester | ЦП | 2 | 1 | 0\n"
        "Pedri | НАП | 3\n"
        "ПСЖ:\n"
        "Parisien | ГК | 0 | 0 | 4 | 1-2\n",
        match_id=7,
        home_label="Милан",
        away_label="ПСЖ",
    )
    assert warnings == []
    assert payload.match_id == 7
    assert payload.total_score() == (5, 3)
    assert payload.half(1).home_score == 5 and payload.half(1).away_score == 2
    assert payload.half(2).home_score == 0 and payload.half(2).away_score == 1
    vinchester = payload.players[0]
    assert (vinchester.team_side, vinchester.position, vinchester.goals, vinchester.assists, vinchester.saves) == (
        SIDE_HOME, "ЦП", 2, 1, 0,
    )
    pedri = payload.players[1]
    assert (pedri.goals, pedri.assists, pedri.saves) == (3, 0, 0)
    parisien = payload.players[2]
    assert (parisien.team_side, parisien.goals, parisien.assists, parisien.saves, parisien.halves) == (
        SIDE_AWAY, 0, 0, 4, (1, 2),
    )
    assert all(item.note == "manual" for item in payload.players)

    no_scores, warnings2 = parse_manual_result_text(
        "Милан:\nPlayer | ГК | 0\n",
        match_id=7,
        home_label="Милан",
        away_label="ПСЖ",
    )
    assert no_scores.total_score() == (None, None)
    assert validate_draft(no_scores).errors
    assert warnings2 == ["Счёт указан не для всех таймов. Заполните его в редакторе."]

    with pytest.raises(ResultDraftError) as exc_info:
        parse_manual_result_text(
            "Барса:\nNick | ГК | 0\n"
            "Милан:\nNick | ГК | 0\nnick | ЦП | 0\nBadLine\n | ГК | 0\nX |  | 0\n"
            "1т: 1:0\n1т: 2:0\n"
            "Милан:\nPlayer | ГК | -1\n",
            match_id=7,
            home_label="Милан",
            away_label="ПСЖ",
        )
    text = str(exc_info.value)
    assert "команда «Барса» не распознана" in text
    assert "сначала укажите тайм" in text
    assert "уже есть в этой команде" in text
    assert "формат «Никнейм | Позиция | голы | ассисты | сейвы»" in text
    assert "нужны никнейм и позиция" in text
    assert "указан повторно" in text
    assert "Голы" in text


# --- Валидация ---------------------------------------------------------------


def test_validate_valid_draft_has_no_errors_or_warnings() -> None:
    report = validate_draft(_valid_payload())
    assert report.ok is True
    assert report.errors == []
    assert report.warnings == []
    assert report.has_warnings is False


def test_validate_reports_score_errors_and_missing_half() -> None:
    payload = _valid_payload()
    payload.halves[0].home_score = -1
    payload.halves[0].away_score = 100
    payload.halves[1].home_score = "2"  # type: ignore[assignment]
    payload.halves.append(HalfDraft(1))
    payload.halves = [item for item in payload.halves if item.half != 2 or item is payload.halves[1]]
    report = validate_draft(payload)
    assert not report.ok
    joined = "\n".join(report.errors)
    assert "1-й тайм: счёт должен быть от 0 до 99 (сейчас -1)" in joined
    assert "1-й тайм: счёт должен быть от 0 до 99 (сейчас 100)" in joined
    assert "2-й тайм, хозяева счёт: ожидалось целое число" in joined
    assert "1-й тайм указан дважды" in joined


def test_validate_missing_second_half_and_unknown_half() -> None:
    payload = _valid_payload()
    payload.halves = [HalfDraft(1, 2, 1), HalfDraft(3)]
    report = validate_draft(payload)
    assert "Неизвестный тайм: 3." in report.errors
    assert "Не указан счёт 2-й тайм." in report.errors


def test_validate_player_errors() -> None:
    payload = _valid_payload()
    payload.players = [
        PlayerDraft("p1", "Dup", SIDE_HOME, "ГК", goals=-1),
        PlayerDraft("p2", "dup", SIDE_HOME, "ЦП", assists=100, halves=(9,)),
        PlayerDraft("p3", "", SIDE_AWAY, ""),
        PlayerDraft("p1", "KeyDup", SIDE_AWAY, "x" * 17, saves="2"),  # type: ignore[arg-type]
        PlayerDraft("p5", "BadSide", "middle"),
        PlayerDraft("p6", "BadHalf", SIDE_HOME, "ГК", position_by_half={"3": "x", "1": "y" * 17}),
        PlayerDraft("p7", "x" * 41, SIDE_HOME, "ГК"),
    ]
    report = validate_draft(payload)
    joined = "\n".join(report.errors)
    assert "повторяющийся внутренний ключ" in joined
    assert "недопустимая команда 'middle'" in joined
    assert "Найден игрок с пустым никнеймом" in joined
    assert "Дублирование игрока «Dup»" in joined
    assert "голы должны быть неотрицательным целым" in joined
    assert "ассисты не могут быть больше 99" in joined
    assert "сейвы должны быть неотрицательным целым" in joined
    assert "некорректно указаны таймы участия" in joined
    assert "позиция длиннее 16" in joined
    assert "неизвестный тайм позиции '3'" in joined
    assert "длиннее 40" in joined


def test_validate_too_many_players_and_both_team_warning() -> None:
    payload = _valid_payload()
    payload.halves = [HalfDraft(1, 0, 0), HalfDraft(2, 0, 0)]
    payload.players = [
        PlayerDraft(f"p{i}", f"Player{i}", SIDE_HOME, "ГК") for i in range(33)
    ] + [PlayerDraft("a1", "shared", SIDE_HOME, "ЦП"), PlayerDraft("a2", "Shared", SIDE_AWAY, "ЦП")]
    report = validate_draft(payload)
    assert any("больше 32 игроков" in item for item in report.errors)
    assert any("Никнейм «shared» указан в обеих командах" in item for item in report.warnings)
    assert not report.ok


def test_validate_warnings_no_position_goals_mismatch_and_lineups() -> None:
    payload = new_draft_payload(1, home_label="Милан", away_label="ПСЖ", home_score=0, away_score=0)
    payload.players = [
        PlayerDraft("p1", "A", SIDE_HOME, "", goals=1),
        PlayerDraft("p2", "B", SIDE_HOME, "ГК"),
    ]
    report = validate_draft(payload)
    assert report.ok
    joined = "\n".join(report.warnings)
    assert "не указана позиция" in joined
    assert "не совпадает со счётом команды (0)" in joined
    assert "Голы игроков команды «ПСЖ» (0)" not in joined
    assert "нет игроков" in joined
    assert "не соответствует стандарту 4×4" in joined
    assert report.has_warnings


def test_validate_team_stats_errors_and_warnings() -> None:
    payload = _valid_payload()
    payload.team_stat(1, SIDE_HOME).possession = 101.0
    payload.team_stat(1, SIDE_AWAY).possession = True  # type: ignore[assignment]
    payload.team_stat(2, SIDE_HOME).possession = 80.0
    payload.team_stat(2, SIDE_AWAY).possession = 40.0
    payload.team_stat(1, SIDE_HOME).shots = 3
    payload.team_stat(1, SIDE_HOME).shots_on_target = 5
    payload.team_stat(2, SIDE_AWAY).shots = -1
    payload.team_stat(2, SIDE_HOME).shots_on_target = "4"  # type: ignore[assignment]
    report = validate_draft(payload)
    joined_errors = "\n".join(report.errors)
    joined_warnings = "\n".join(report.warnings)
    assert "владение 101.0% вне диапазона 0–100%" in joined_errors
    assert "владение должно быть числом" in joined_errors
    assert "«удары» должны быть неотрицательным целым" in joined_errors
    assert "«удары в створ» должны быть неотрицательным целым" in joined_errors
    assert "ударов в створ (5) не может быть больше ударов (3)" in joined_errors
    assert "сумма владения мячом 120%" in joined_warnings
    # Наполовину заполненная пара владения не даёт предупреждения о сумме.
    assert "1-й тайм: сумма владения" not in joined_warnings


def test_validate_substitutions_and_extra_positions() -> None:
    payload = _valid_payload()
    payload.substitutions = [
        SubstitutionDraft(SIDE_HOME, 1, "A", "B"),
        SubstitutionDraft("bad", 3, "", "B"),
        SubstitutionDraft(SIDE_AWAY, 2, "C", ""),
    ]
    report = validate_draft(payload)
    joined = "\n".join(report.errors)
    assert "некорректной командой или таймом" in joined
    assert report.errors.count("В замене должны быть указаны оба игрока.") == 2


def test_validate_nonstandard_3x3_is_only_warning_and_other_positions() -> None:
    payload = _valid_payload()
    payload.players = [
        PlayerDraft("h1", "H1", SIDE_HOME, "ГК"),
        PlayerDraft("h2", "H2", SIDE_HOME, "ЦП"),
        PlayerDraft("h3", "H3", SIDE_HOME, "НАП", goals=2),
        PlayerDraft("h4", "H4", SIDE_HOME, "защитник"),
        PlayerDraft("a1", "A1", SIDE_AWAY, "ГК"),
        PlayerDraft("a2", "A2", SIDE_AWAY, "ЦП"),
        PlayerDraft("a3", "A3", SIDE_AWAY, "НАП", goals=1),
    ]
    report = validate_draft(payload)
    assert report.ok
    assert any("другие позиции 1" in item for item in report.warnings)
    assert any("Состав команды «ПСЖ» не соответствует стандарту 4×4" in item for item in report.warnings)


def test_result_kind_helpers() -> None:
    assert result_kind_scores(KIND_TECH_HOME_LOSS) == (0, 3)
    assert result_kind_scores(KIND_TECH_AWAY_LOSS) == (3, 0)
    assert result_kind_scores(KIND_CANCELLED) is None
    assert result_kind_scores(KIND_NORMAL) is None
    for kind in (KIND_NORMAL, KIND_CANCELLED, KIND_TECH_HOME_LOSS, KIND_TECH_AWAY_LOSS):
        validate_result_kind(kind)
    with pytest.raises(ResultDraftError, match="Неизвестный тип результата"):
        validate_result_kind("weird")


def test_recalculate_totals_uses_only_known_half_values_and_first_position() -> None:
    player = PlayerDraft(
        "p1",
        "X",
        SIDE_HOME,
        halves=(1, 2),
        half_stats={
            "1": {"goals": 2, "assists": None, "saves": 1},
            "2": {"goals": None, "assists": 3, "saves": 2},
        },
        position_by_half={"2": "НАП", "1": "ЦП"},
    )
    payload = DraftPayload(1, players=[player])
    recalculate_totals(payload)
    assert (player.goals, player.assists, player.saves) == (2, 3, 3)
    assert player.position == "НАП"
    manual = PlayerDraft("p2", "Y", SIDE_HOME, goals=5, assists=5, saves=5)
    payload.players.append(manual)
    recalculate_totals(payload)
    assert (manual.goals, manual.assists, manual.saves) == (5, 5, 5)


# --- Восстановление черновика из подтверждённого результата ------------------


def test_payload_from_bundle_preserves_halves_stats_positions_and_subs() -> None:
    now = datetime(2027, 1, 1, tzinfo=UTC)
    result = MatchResultRecord(
        id=5,
        season_id=1,
        match_id=10,
        kind=KIND_NORMAL,
        source="ocr",
        home_score=3,
        away_score=2,
        home_participant_id=1,
        away_participant_id=2,
        home_club_id=1,
        away_club_id=2,
        has_ocr=True,
        confirmed_by=1,
        confirmed_at=now,
        created_at=now,
        updated_at=now,
    )
    bundle = ResultBundle(
        result=result,
        halves=(
            ResultHalfRecord(1, 2, 1, SIDE_HOME, "MIL", "PAR"),
            ResultHalfRecord(2, 1, 1, SIDE_AWAY, "PAR", "MIL"),
        ),
        team_stats=(
            TeamStatsRecord(1, SIDE_HOME, 55.0, 10, 5, "Vinchester"),
            TeamStatsRecord(2, SIDE_AWAY, 45.0, 8, 3, ""),
        ),
        players=(
            PlayerStatsRecord(1, "p1", "Vinchester", SIDE_HOME, "ЦП", 2, 1, 0, 1),
            PlayerStatsRecord(2, "p2", "Pedri", SIDE_HOME, "НАП", 1, 0, 2, 2),
            PlayerStatsRecord(3, "p3", "NoStats", SIDE_HOME, "", 0, 0, 0, 3),
        ),
        player_halves=(
            PlayerHalfStatsRecord("p1", 1, "Vinchester", SIDE_HOME, "left", 1, 1, 0, 0.9),
            PlayerHalfStatsRecord("p1", 2, "Vinchester", SIDE_HOME, "right", 1, 0, 0, 0.7),
            PlayerHalfStatsRecord("p2", 2, "Pedri", SIDE_HOME, "right", 1, 0, 2, 0.8),
        ),
        lineups=(
            LineupRecord(SIDE_HOME, "p1", "Vinchester", "ЦП", 1, 1, True, 1),
            LineupRecord(SIDE_HOME, "p1", "Vinchester", "НАП", 2, 2, False, 1),
            LineupRecord(SIDE_HOME, "p2", "Pedri", "НАП", 2, 2, False, 2),
            LineupRecord(SIDE_HOME, "p3", "NoStats", "?", 1, 2, True, 3),
        ),
        substitutions=(SubstitutionRecord(SIDE_HOME, 2, "Old", "New", "НАП", "note"),),
    )

    class Facts:
        home_label = "Милан"
        away_label = "ПСЖ"

    payload = payload_from_bundle(bundle, Facts())
    assert payload.match_id == 10
    assert payload.home_label == "Милан" and payload.away_label == "ПСЖ"
    assert [(h.half, h.home_score, h.away_score, h.left_side) for h in payload.halves] == [
        (1, 2, 1, SIDE_HOME),
        (2, 1, 1, SIDE_AWAY),
    ]
    vinchester = payload.player("p1")
    assert vinchester is not None
    assert vinchester.nickname == "Vinchester"
    assert (vinchester.goals, vinchester.assists, vinchester.saves) == (2, 1, 0)
    assert vinchester.halves == (1, 2)
    assert vinchester.position_by_half == {"1": "ЦП", "2": "НАП"}
    assert vinchester.position == "ЦП"
    assert vinchester.stat_in_half(1, "goals") == 1
    assert vinchester.stat_in_half(2, "goals") == 1
    assert vinchester.confidence == 0.7
    assert vinchester.source_side == ""
    pedri = payload.player("p2")
    assert pedri is not None
    assert pedri.halves == (2,)
    assert pedri.position == "НАП"
    assert pedri.stat_in_half(2, "saves") == 2
    no_stats = payload.player("p3")
    assert no_stats is not None
    assert no_stats.halves == (1, 2)
    assert no_stats.position == ""
    assert no_stats.position_by_half == {}
    assert payload.team_stat(1, SIDE_HOME).possession == 55.0
    assert payload.team_stat(1, SIDE_HOME).mvp_name == "Vinchester"
    assert payload.team_stat(2, SIDE_AWAY).shots == 8
    assert payload.substitutions[0].player_in == "New"
    # Восстановленный черновик проходит валидацию без ошибок.
    assert validate_draft(payload).ok
