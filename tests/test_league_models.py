"""Тесты доменной модели настроек сезона (значения по умолчанию и валидация)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, time

import pytest

from services.league_models import (
    DEFAULT_PLAYOFF_STAGES,
    PlayoffStage,
    SeasonDraftError,
    SeasonSettings,
    SeasonSettingsError,
    copied_season_draft,
    default_season_settings,
    format_weekdays,
    new_season_draft,
    parse_draft,
    parse_ru_date,
    season_to_draft,
)


def test_default_season_settings_values() -> None:
    settings = default_season_settings()
    assert settings.clubs_count == 10
    assert settings.regular_rounds == 2
    assert settings.total_regular_rounds == 18
    assert settings.matches_per_regular_round == 5
    assert settings.total_regular_matches == 90
    assert (settings.points_win, settings.points_draw, settings.points_loss) == (3, 1, 0)
    assert settings.playoff_teams == 6
    assert settings.playoff_stages == DEFAULT_PLAYOFF_STAGES
    assert [stage.code for stage in settings.playoff_stages] == ["quarterfinal", "semifinal", "final"]
    assert [stage.matches for stage in settings.playoff_stages] == [2, 2, 1]
    assert [stage.byes for stage in settings.playoff_stages] == [0, 2, 0]
    assert settings.total_playoff_matches == 9
    assert settings.total_season_matches == 99
    assert settings.game_weekdays == (6, 7)
    assert settings.game_day_start == time(19, 0)
    assert settings.match_interval_minutes == 30
    assert settings.max_matches_per_day == 5
    assert settings.lineup_deadline_minutes == 20
    assert settings.round_awards_time == time(23, 30)
    assert settings.standings_time == time(23, 40)
    assert settings.off_dates == ()
    assert settings.reserve_dates == ()
    assert settings.timezone == "Europe/Moscow"


def test_settings_are_universal_not_hardcoded() -> None:
    stages = (
        PlayoffStage(code="quarterfinal", title="1/4", matches=4),
        PlayoffStage(code="semifinal", title="1/2", matches=2),
        PlayoffStage(code="final", title="Финал", matches=1),
    )
    settings = SeasonSettings(
        clubs_count=8,
        regular_rounds=3,
        points_win=2,
        points_draw=1,
        points_loss=0,
        playoff_teams=8,
        playoff_stages=stages,
        game_weekdays=(1, 3, 5),
        game_day_start=time(10, 15),
        match_interval_minutes=45,
        max_matches_per_day=12,
        lineup_deadline_minutes=5,
        round_awards_time=time(18, 0),
        standings_time=time(18, 5),
        off_dates=(date(2027, 1, 6), date(2027, 2, 23)),
        reserve_dates=(date(2027, 3, 1),),
        timezone="Asia/Yekaterinburg",
    )
    assert settings.total_regular_rounds == 21
    assert settings.total_regular_matches == 84
    # 1/4: 4 пары × 2 матча = 8, 1/2: 2 пары × 2 матча = 4, финал: 1 матч.
    assert settings.total_playoff_matches == 13
    assert settings.off_dates == (date(2027, 1, 6), date(2027, 2, 23))

    restored = SeasonSettings.from_dict(settings.to_dict())
    assert restored == settings


def test_other_valid_playoff_format_with_byes() -> None:
    stages = (
        PlayoffStage(code="qf", title="Квалификация", matches=2),
        PlayoffStage(code="sf", title="Полуфинал", matches=2, byes=2),
        PlayoffStage(code="final", title="Финал", matches=1),
    )
    settings = SeasonSettings(clubs_count=6, playoff_teams=6, playoff_stages=stages)
    assert settings.total_playoff_matches == 9
    # 10 клубов, топ-2 напрямую в полуфинал: 2 матча 1/4 + 2 полуфинала + финал = 6 команд.
    assert SeasonSettings(playoff_teams=6).playoff_teams == 6


def test_odd_club_count_round_robin_dimensions() -> None:
    """Нечётное число клубов: в каждом круге N туров с одним пропуском."""
    settings = SeasonSettings(
        clubs_count=9,
        regular_rounds=2,
        playoff_teams=4,
        playoff_stages=(
            PlayoffStage(code="semifinal", title="Полуфинал", matches=2),
            PlayoffStage(code="final", title="Финал", matches=1),
        ),
    )
    assert settings.total_regular_rounds == 18
    assert settings.matches_per_regular_round == 4
    assert settings.total_regular_matches == 72
    # 1/2: 2 пары × 2 матча = 4, финал: 1 матч.
    assert settings.total_playoff_matches == 5
    assert settings.total_season_matches == 77


@pytest.mark.parametrize(
    ("kwargs", "fragment"),
    [
        ({"clubs_count": 1}, "Количество клубов"),
        ({"clubs_count": 65}, "Количество клубов"),
        ({"regular_rounds": 0}, "Количество кругов"),
        ({"points_win": 1, "points_draw": 1}, "победа > ничья"),
        ({"points_draw": 0, "points_loss": 0}, "победа > ничья"),
        ({"points_loss": -1}, "Очки"),
        ({"game_weekdays": ()}, "игровой день"),
        ({"match_interval_minutes": 1}, "Интервал"),
        ({"max_matches_per_day": 0}, "Максимум матчей"),
        ({"lineup_deadline_minutes": -1}, "Дедлайн"),
        ({"timezone": "Mars/Olympus"}, "часовой пояс"),
        ({"off_dates": (date(2027, 1, 2),), "reserve_dates": (date(2027, 1, 2),)}, "одновременно"),
        ({"playoff_teams": 4}, "не сходится"),
        ({"clubs_count": 4, "playoff_teams": 6}, "не может превышать"),
        (
            {
                "playoff_stages": (
                    PlayoffStage(code="qf", title="1/4", matches=2),
                    PlayoffStage(code="sf", title="1/2", matches=1),
                    PlayoffStage(code="final", title="Финал", matches=1),
                )
            },
            "участников",
        ),
    ],
)
def test_invalid_settings_raise(kwargs: dict[str, object], fragment: str) -> None:
    with pytest.raises(SeasonSettingsError) as exc_info:
        SeasonSettings(**kwargs)  # type: ignore[arg-type]
    assert fragment.lower() in str(exc_info.value).lower()


def test_stage_validation() -> None:
    with pytest.raises(SeasonSettingsError):
        PlayoffStage(code="Bad Code", title="Стадия", matches=1)
    with pytest.raises(SeasonSettingsError):
        PlayoffStage(code="qf", title="", matches=1)
    with pytest.raises(SeasonSettingsError):
        PlayoffStage(code="qf", title="Стадия", matches=0)
    with pytest.raises(SeasonSettingsError):
        SeasonSettings(
            playoff_stages=(
                PlayoffStage(code="qf", title="1/4", matches=2, byes=1),
                PlayoffStage(code="sf", title="1/2", matches=2, byes=2),
                PlayoffStage(code="final", title="Финал", matches=1),
            )
        )
    with pytest.raises(SeasonSettingsError):
        SeasonSettings(
            playoff_stages=(
                PlayoffStage(code="qf", title="1/4", matches=2),
                PlayoffStage(code="qf", title="1/2", matches=2, byes=2),
                PlayoffStage(code="final", title="Финал", matches=1),
            )
        )


def test_settings_from_dict_reports_bad_data() -> None:
    data = SeasonSettings().to_dict()
    del data["clubs_count"]
    with pytest.raises(SeasonSettingsError, match="отсутствует поле"):
        SeasonSettings.from_dict(data)
    with pytest.raises(SeasonSettingsError):
        SeasonSettings.from_dict("not a mapping")  # type: ignore[arg-type]
    data = SeasonSettings().to_dict()
    data["game_day_start"] = "25:99"
    with pytest.raises(SeasonSettingsError):
        SeasonSettings.from_dict(data)
    data = SeasonSettings().to_dict()
    data["off_dates"] = ["not-a-date"]
    with pytest.raises(SeasonSettingsError):
        SeasonSettings.from_dict(data)


def test_replace_playoff_teams_requires_revalidation() -> None:
    settings = SeasonSettings()
    with pytest.raises(SeasonSettingsError):
        replace(settings, playoff_teams=8)


def test_drafts_and_ru_dates() -> None:
    draft = new_season_draft(3, timezone="Europe/Moscow")
    assert draft["name"] == "Сезон 3"
    assert draft["number"] == 3
    assert draft["start_date"] == "2027-01-02"
    name, number, start, settings = parse_draft(draft)
    assert (name, number, start) == ("Сезон 3", 3, date(2027, 1, 2))
    assert settings == default_season_settings()

    copied = copied_season_draft(settings, number=4, start_date=date(2028, 1, 2))
    assert copied["number"] == 4
    assert copied["start_date"] == "2028-01-02"
    assert copied["clubs_count"] == 10

    existing = season_to_draft(name="Лига", number=5, start_date=date(2027, 5, 1), settings=settings)
    assert existing["name"] == "Лига"

    assert parse_ru_date("02.01.2027") == date(2027, 1, 2)
    for bad in ("2027-01-02", "31.02.2027", "01.13.2027", "x"):
        with pytest.raises(SeasonDraftError):
            parse_ru_date(bad)

    bad_draft = dict(draft)
    bad_draft["number"] = 0
    with pytest.raises(SeasonDraftError):
        parse_draft(bad_draft)
    bad_draft = dict(draft)
    bad_draft["name"] = "   "
    with pytest.raises(SeasonDraftError):
        parse_draft(bad_draft)
    bad_draft = dict(draft)
    bad_draft["points_win"] = 0
    with pytest.raises(SeasonDraftError):
        parse_draft(bad_draft)

    assert format_weekdays((7, 6, 1)) == "Пн, Сб, Вс"
