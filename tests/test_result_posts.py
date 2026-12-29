"""Тесты формирования постов Phase 04: канал, трансфермаркет, турнирная таблица."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time

import pytest

from database.results_records import (
    MatchFacts,
    MatchResultRecord,
    PlayerStatsRecord,
    ResultBundle,
)
from services.entities import CUSTOM_EMOJI, Entity, FormattedMessage, utf16_len
from services.league_models import PlayoffStage, default_season_settings
from services.result_models import (
    KIND_CANCELLED,
    KIND_NORMAL,
    KIND_TECH_HOME_LOSS,
    SIDE_AWAY,
    SIDE_HOME,
    SOURCE_MANUAL,
)
from services.result_posts import (
    FALLBACK_EMBLEM,
    ZONE_EMOJI,
    PostBuildError,
    build_channel_post,
    build_standings_post,
    build_transfermarkt_text,
    round_caption,
    standings_title,
)
from services.standings import StandingRow
from tests.fakes import BOLD_ID, TEST_CHANNEL_ID  # noqa: F401

CONFIRMED_AT = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)
PREMIUM_ID = BOLD_ID
AWAY_PREMIUM_ID = "5368324170671202287"


def make_facts(**overrides) -> MatchFacts:
    data = {
        "match_id": 1,
        "season_id": 1,
        "version_id": 1,
        "round_id": 1,
        "round_number": 6,
        "round_title": "Тур 6",
        "stage": "regular",
        "stage_code": "regular",
        "match_date": date(2027, 1, 2),
        "start_time": time(19, 0),
        "status": "finished",
        "stadium_name": "Нью Бэлэнс Арена",
        "stadium_city": "Бергамо",
        "stadium_country_code": "IT",
        "home_participant_id": 11,
        "away_participant_id": 22,
        "home_club_id": 101,
        "away_club_id": 202,
        "home_label": "АТА",
        "away_label": "СЕВ",
        "home_full_name": "Аталанта",
        "away_full_name": "Севилья",
        "home_flag": "🇮🇹",
        "away_flag": "🇪🇸",
        "home_premium_emoji_id": None,
        "away_premium_emoji_id": None,
        "home_tokens": ("Аталанта", "АТА"),
        "away_tokens": ("Севилья", "СЕВ"),
    }
    data.update(overrides)
    return MatchFacts(**data)


def make_result(**overrides) -> MatchResultRecord:
    data = {
        "id": 7,
        "season_id": 1,
        "match_id": 1,
        "kind": KIND_NORMAL,
        "source": SOURCE_MANUAL,
        "home_score": 3,
        "away_score": 2,
        "home_participant_id": 11,
        "away_participant_id": 22,
        "home_club_id": 101,
        "away_club_id": 202,
        "has_ocr": False,
        "confirmed_by": 111111,
        "confirmed_at": CONFIRMED_AT,
        "created_at": CONFIRMED_AT,
        "updated_at": CONFIRMED_AT,
    }
    data.update(overrides)
    return MatchResultRecord(**data)


def player(
    index: int,
    nickname: str,
    side: str,
    *,
    position: str = "ЦП",
    goals: int = 0,
    assists: int = 0,
    saves: int = 0,
) -> PlayerStatsRecord:
    return PlayerStatsRecord(
        id=index,
        player_key=f"p{index}",
        nickname=nickname,
        team_side=side,
        position=position,
        goals=goals,
        assists=assists,
        saves=saves,
        sort_order=index - 1,
    )


def make_bundle(result: MatchResultRecord | None = None, players: tuple = ()) -> ResultBundle:
    return ResultBundle(result=result or make_result(), players=tuple(players))


def make_row(
    position: int,
    *,
    label: str,
    points: int,
    goals_for: int,
    goals_against: int,
    flag: str = "",
    premium_emoji_id: str | None = None,
) -> StandingRow:
    return StandingRow(
        position=position,
        participant_id=100 + position,
        club_id=200 + position,
        label=label,
        short_label=label[:3],
        flag=flag,
        premium_emoji_id=premium_emoji_id,
        played=6,
        wins=points // 3,
        draws=points % 3,
        losses=0,
        goals_for=goals_for,
        goals_against=goals_against,
        points=points,
    )


# --- Канальный пост -------------------------------------------------------------


def test_channel_post_exact_format_from_requirements() -> None:
    facts = make_facts()
    bundle = make_bundle(
        make_result(home_score=3, away_score=2),
        (
            player(1, "pedri", SIDE_HOME, position="ГК", goals=0, assists=0, saves=7),
            player(2, "lautaro", SIDE_HOME, position="НАП", goals=2, assists=1, saves=0),
            player(3, "navas", SIDE_AWAY, position="ЦП", goals=1, assists=2, saves=0),
            player(4, "bono", SIDE_AWAY, position="ГК", goals=0, assists=0, saves=5),
        ),
    )
    message = build_channel_post(bundle, facts)
    assert isinstance(message, FormattedMessage)
    assert message.text == (
        "🇮🇹 «Аталанта» 3:2 «Севилья» 🇪🇸\n"
        "🌟 6-й тур\n"
        "🏟 🇮🇹 Нью Бэлэнс Арена, Бергамо\n\n"
        "🇮🇹 pedri | 0+0+7\n"
        "🇮🇹 lautaro | 2+1+0\n\n"
        "🇪🇸 navas | 1+2+0\n"
        "🇪🇸 bono | 0+0+5"
    )
    heading, stats = message.text.split("\n\n", 1)
    assert message.entities == (
        Entity("bold", 0, utf16_len(heading)),
        Entity("blockquote", utf16_len(heading + "\n\n"), utf16_len(stats)),
    )


def test_channel_post_optional_lines_and_fallbacks() -> None:
    # Без стадиона, города, флагов и игроков.
    facts = make_facts(
        home_flag="",
        away_flag="",
        stadium_name="",
        stadium_city="",
        home_premium_emoji_id=None,
        away_premium_emoji_id=None,
    )
    bundle = make_bundle(make_result(home_score=0, away_score=0))
    message = build_channel_post(bundle, facts)
    assert message.text == "«Аталанта» 0:0 «Севилья»\n🌟 6-й тур"

    # Только название стадиона без города и без флага хозяев.
    facts = make_facts(stadium_city="", home_flag="", stadium_country_code="")
    message = build_channel_post(bundle, facts)
    assert message.text == (
        "«Аталанта» 0:0 «Севилья» 🇪🇸\n"
        "🌟 6-й тур\n"
        "🏟 Нью Бэлэнс Арена"
    )

    # Только город без названия стадиона — флаг хозяев перед городом.
    facts = make_facts(stadium_name="")
    message = build_channel_post(bundle, facts)
    assert "🏟 🇮🇹 Бергамо" in message.text

    # Пустые полные названия — сначала краткие подписи, затем «Хозяева»/«Гости».
    facts = make_facts(home_full_name="", away_full_name="", home_flag="", away_flag="")
    message = build_channel_post(bundle, facts)
    assert message.text.startswith("«АТА» 0:0 «СЕВ»\n")
    facts = make_facts(
        home_full_name="",
        away_full_name="",
        home_label="",
        away_label="",
        home_flag="",
        away_flag="",
    )
    message = build_channel_post(bundle, facts)
    assert message.text.startswith("«Хозяева» 0:0 «Гости»\n")

    # Без эмблемы и флага имя начинается в первой позиции строки.
    facts = make_facts(home_flag="", away_flag="", stadium_name="", stadium_city="")
    bundle = make_bundle(
        make_result(),
        (player(1, "solo", SIDE_HOME, position="", goals=1, assists=2, saves=3),),
    )
    message = build_channel_post(bundle, facts)
    assert message.text.splitlines()[-2:] == ["", "solo | 1+2+3"]


def test_channel_post_playoff_caption_and_round_caption_helper() -> None:
    facts = make_facts(
        stage="playoff",
        stage_code="semifinal",
        round_number=19,
        round_title="Полуфинал · пара 1",
        stadium_name="",
        stadium_city="",
    )
    message = build_channel_post(make_bundle(), facts)
    assert message.text.splitlines()[1] == "🌟 Полуфинал · пара 1"

    # Пустое название стадии плей-офф — «Плей-офф».
    facts = make_facts(stage="playoff", round_title="  ", stadium_name="", stadium_city="")
    assert build_channel_post(make_bundle(), facts).text.splitlines()[1] == "🌟 Плей-офф"

    assert round_caption(6, "Тур 6") == "6-й тур"
    assert round_caption(0, "Перенесённый тур") == "Перенесённый тур"
    assert round_caption(0, "  ") == "Матч"
    assert round_caption(0, "", stage="playoff") == "Плей-офф"
    assert round_caption(21, "Финал", stage="playoff") == "Финал"


def test_channel_post_premium_emblems_use_custom_emoji_entities() -> None:
    facts = make_facts(
        home_premium_emoji_id=PREMIUM_ID,
        away_premium_emoji_id=AWAY_PREMIUM_ID,
    )
    bundle = make_bundle(
        make_result(home_score=3, away_score=2),
        (player(1, "pedri", SIDE_HOME, position="ГК", saves=7),),
    )
    message = build_channel_post(bundle, facts)
    lines = message.text.splitlines()
    assert lines[0] == "⚽ «Аталанта» 3:2 «Севилья» ⚽"
    # Флаг хозяев в строке стадиона остаётся флагом (эмблема в шапке — отдельно).
    assert lines[2] == "🏟 🇮🇹 Нью Бэлэнс Арена, Бергамо"
    assert message.custom_emoji_ids == (PREMIUM_ID, AWAY_PREMIUM_ID, PREMIUM_ID)
    first, second, _ = message.custom_emoji_entities
    assert first.type == CUSTOM_EMOJI and second.type == CUSTOM_EMOJI
    assert message.entity_text(first) == FALLBACK_EMBLEM
    assert message.entity_text(second) == FALLBACK_EMBLEM
    # Смещения в UTF-16: эмблема хозяев в начале, эмблема гостей — в конце строки.
    assert first.offset == 0 and first.length == len(FALLBACK_EMBLEM)
    away_position = message.text.index("⚽", 1)
    assert second.offset == len(message.text[:away_position].encode("utf-16-le")) // 2

    # Premium имеет приоритет над флагом; если флага нет — пробел после эмблемы остаётся.
    facts = make_facts(
        home_premium_emoji_id=PREMIUM_ID,
        away_premium_emoji_id=None,
        home_flag="",
        away_flag="",
    )
    message = build_channel_post(make_bundle(), facts)
    assert message.text.splitlines()[0] == "⚽ «Аталанта» 3:2 «Севилья»"
    assert message.custom_emoji_ids == (PREMIUM_ID,)


def test_result_post_utf16_quote_wraps_every_player_emoji() -> None:
    tournament_id, stadium_id, flag_id = "1234", "5678", "3456"
    facts = make_facts(
        home_full_name="Клуб 🚀", stage="playoff", round_title="Финал", stadium_country_code="JP",
        home_premium_emoji_id=PREMIUM_ID, away_premium_emoji_id=AWAY_PREMIUM_ID,
    )
    bundle = make_bundle(players=(
        player(1, "zero🧤", SIDE_HOME),
        player(2, "second", SIDE_HOME, saves=4),
        player(3, "away", SIDE_AWAY, goals=2),
    ))
    message = build_channel_post(
        bundle, facts, tournament_emoji_id=tournament_id, stadium_emoji_id=stadium_id, stadium_flag_emoji_id=flag_id,
        emoji_fallbacks={PREMIUM_ID: "🦅", AWAY_PREMIUM_ID: "🦁", tournament_id: "🏆", stadium_id: "🏟️"},
    )
    header = "🦅 «Клуб 🚀» 3:2 «Севилья» 🦁\n🏆 Финал\n🏟️ 🇯🇵 Нью Бэлэнс Арена, Бергамо"
    stats = "🦅 zero🧤 | 0+0+0\n🦅 second | 0+0+4\n\n🦁 away | 2+0+0"
    assert message.text == header + "\n\n" + stats
    quote, = (entity for entity in message.entities if entity.type == "blockquote")
    bold, = (entity for entity in message.entities if entity.type == "bold")
    assert (bold.offset, bold.length) == (0, utf16_len(header))
    assert (quote.offset, quote.length) == (utf16_len(header + "\n\n"), utf16_len(stats))
    expected_ids = (PREMIUM_ID, AWAY_PREMIUM_ID, tournament_id, stadium_id, flag_id,
                    PREMIUM_ID, PREMIUM_ID, AWAY_PREMIUM_ID)
    assert message.custom_emoji_ids == expected_ids
    fallbacks = ("🦅", "🦁", "🏆", "🏟️", "🇯🇵", "🦅", "🦅", "🦁")
    for entity, char in zip(message.custom_emoji_entities, fallbacks, strict=True):
        assert message.entity_text(entity) == char
        assert entity.length == utf16_len(char)
    assert [entity.offset - quote.offset for entity in message.custom_emoji_entities[5:]] == [
        0, utf16_len("🦅 zero🧤 | 0+0+0\n"),
        utf16_len("🦅 zero🧤 | 0+0+0\n🦅 second | 0+0+4\n\n"),
    ]


def test_channel_post_build_errors() -> None:
    facts = make_facts()
    cancelled = make_bundle(make_result(kind=KIND_CANCELLED, home_score=None, away_score=None))
    with pytest.raises(PostBuildError, match="Матч отменён — пост результата не формируется"):
        build_channel_post(cancelled, facts)
    with pytest.raises(PostBuildError, match="Факты матча не соответствуют результату"):
        build_channel_post(make_bundle(), make_facts(match_id=2))
    with pytest.raises(PostBuildError, match="нет счёта"):
        build_channel_post(make_bundle(make_result(home_score=None, away_score=None)), facts)
    with pytest.raises(PostBuildError, match="нет счёта"):
        build_channel_post(make_bundle(make_result(away_score=None)), facts)


# --- Трансфермаркет ---------------------------------------------------------------


def test_transfermarkt_text_exact_format() -> None:
    facts = make_facts()
    bundle = make_bundle(
        make_result(home_score=3, away_score=2),
        (
            player(
                1,
                "pedri",
                SIDE_HOME,
                position="ГК",
                goals=0,
                assists=0,
                saves=7,
            ),
            player(2, "lautaro", SIDE_HOME, position="", goals=2, assists=1, saves=0),
            player(3, "navas", SIDE_AWAY, position="ЦП", goals=1, assists=2, saves=0),
        ),
    )
    text = build_transfermarkt_text(bundle, facts)
    assert text == (
        "Счет: 3:2\n"
        "Аталанта:\n"
        "pedri | ГК | 0+0+7\n"
        "lautaro | — | 2+1+0\n"
        "Севилья:\n"
        "navas | ЦП | 1+2+0"
    )

    # Команды без игроков: заголовки остаются, хвостовых пробелов нет.
    text = build_transfermarkt_text(make_bundle(), facts)
    assert text == "Счет: 3:2\nАталанта:\nСевилья:"

    # Резервные названия команд, если полные и краткие пусты.
    facts = make_facts(home_full_name="", away_full_name="", home_label="", away_label="")
    assert build_transfermarkt_text(make_bundle(), facts).startswith(
        "Счет: 3:2\nХозяева:\nГости:"
    )


def test_transfermarkt_build_errors() -> None:
    facts = make_facts()
    with pytest.raises(PostBuildError, match="Матч отменён — текст для трансфермаркета"):
        build_transfermarkt_text(
            make_bundle(make_result(kind=KIND_CANCELLED, home_score=None)), facts
        )
    with pytest.raises(PostBuildError, match="нет счёта — текст не сформировать"):
        build_transfermarkt_text(make_bundle(make_result(home_score=None, away_score=1)), facts)
    # Технический результат — обычный счёт 0:3, текст формируется без статистики.
    technical = make_bundle(make_result(kind=KIND_TECH_HOME_LOSS, home_score=0, away_score=3))
    assert build_transfermarkt_text(technical, facts) == "Счет: 0:3\nАталанта:\nСевилья:"


# --- Турнирная таблица ------------------------------------------------------------


def test_standings_post_with_round_zones_and_emblems() -> None:
    settings = default_season_settings()
    rows = [
        make_row(1, label="Аталанта", points=15, goals_for=18, goals_against=6, flag="🇮🇹"),
        make_row(
            2,
            label="Милан",
            points=14,
            goals_for=15,
            goals_against=8,
            premium_emoji_id=PREMIUM_ID,
        ),
        make_row(3, label="Севилья", points=13, goals_for=12, goals_against=8, flag="🇪🇸"),
        make_row(4, label="ПСЖ", points=10, goals_for=11, goals_against=11),
        make_row(5, label="Ливерпуль", points=9, goals_for=10, goals_against=9),
        make_row(6, label="Арсенал", points=7, goals_for=9, goals_against=10),
        make_row(7, label="Реал", points=5, goals_for=8, goals_against=12),
        make_row(8, label="Порту", points=4, goals_for=7, goals_against=13),
        make_row(9, label="Бенфика", points=2, goals_for=5, goals_against=15),
        make_row(10, label="Спартак", points=1, goals_for=3, goals_against=17),
    ]
    message = build_standings_post(rows, settings, round_number=6)
    lines = message.text.splitlines()
    assert lines[0] == "🌟 Турнирная таблица лиги после 6-го тура:"
    assert lines[1] == ""
    assert lines[-4:] == [
        "", "🟩 — Плей-офф, полуфиналы", "🟨 — Плей-офф, четвертьфиналы", "🟥 — Вылет",
    ]
    heading, lines = lines[0], ["", *lines[2:-4]]
    assert lines[1] == "🟩 1. «🇮🇹» | Аталанта — 15 очк. | +12"
    assert lines[2] == "🟩 2. «⚽» | Милан — 14 очк. | +7"
    assert lines[3] == "🟨 3. «🇪🇸» | Севилья — 13 очк. | +4"
    assert lines[4] == "🟨 4. «⚽» | ПСЖ — 10 очк. | 0"
    assert lines[5] == "🟨 5. «⚽» | Ливерпуль — 9 очк. | +1"
    assert lines[6] == "🟨 6. «⚽» | Арсенал — 7 очк. | −1"
    assert lines[7] == "🟥 7. «⚽» | Реал — 5 очк. | −4"
    assert lines[8] == "🟥 8. «⚽» | Порту — 4 очк. | −6"
    assert lines[9] == "🟥 9. «⚽» | Бенфика — 2 очк. | −10"
    assert lines[10] == "🟥 10. «⚽» | Спартак — 1 очк. | −14"
    # Одна Premium-эмблема: у Милана, смещение в UTF-16 с учётом эмодзи зоны.
    assert message.custom_emoji_ids == (PREMIUM_ID,)
    bold, = message.formatting_entities
    assert bold.type == "bold" and message.entity_text(bold) == heading
    entity, = message.custom_emoji_entities
    assert entity.type == CUSTOM_EMOJI
    assert message.entity_text(entity) == FALLBACK_EMBLEM
    expected_offset = (
        utf16_len(heading)
        + 2
        + len(lines[1].encode("utf-16-le")) // 2
        + 1
        + len("🟩 2. «".encode("utf-16-le")) // 2
    )
    assert entity.offset == expected_offset


def test_standings_post_title_without_round_and_custom_zones() -> None:
    settings = replace(
        default_season_settings(),
        clubs_count=5,
        playoff_teams=4,
        playoff_stages=(
            PlayoffStage(code="semifinal", title="Полуфинал", matches=2, byes=0),
            PlayoffStage(code="final", title="Финал", matches=1, byes=0),
        ),
    )
    rows = [
        make_row(index, label=f"Клуб {index}", points=10 - index, goals_for=8, goals_against=8)
        for index in range(1, 6)
    ]
    message = build_standings_post(rows, settings)
    lines = message.text.splitlines()
    assert lines[0] == "🌟 Турнирная таблица лиги:"
    # Без прямых путёвок все участники плей-офф — жёлтая зона, 5-е место — красная.
    assert [line[0] for line in lines[2:7]] == ["🟨", "🟨", "🟨", "🟨", "🟥"]
    assert lines[2] == "🟨 1. «⚽» | Клуб 1 — 9 очк. | 0"

    # Нулевой или отрицательный номер тура — заголовок без «после N-го тура».
    assert build_standings_post(rows, settings, round_number=0).text.splitlines()[0] == (
        "🌟 Турнирная таблица лиги:"
    )
    assert build_standings_post(rows, settings, round_number=-1).text.splitlines()[0] == (
        "🌟 Турнирная таблица лиги:"
    )

    assert standings_title(None) == "Турнирная таблица лиги:"
    assert standings_title(0) == "Турнирная таблица лиги:"
    assert standings_title(6) == "Турнирная таблица лиги после 6-го тура:"
    assert {key: ZONE_EMOJI[key] for key in ("green", "yellow", "red")} == {
        "green": "🟩", "yellow": "🟨", "red": "🟥",
    }


def test_standings_post_empty_rows_error() -> None:
    with pytest.raises(PostBuildError, match="нет участников"):
        build_standings_post([], default_season_settings())
