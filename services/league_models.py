"""Доменная модель лиги: статусы сезонов, настройки сезона и черновики мастера.

Все параметры сезона хранятся в SeasonSettings и проверяются здесь, а не в
обработчиках интерфейса. Значения по умолчанию не привязаны к конкретному
году или числу клубов: администратор меняет их в мастере сезона.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, time
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_START_DATE = date(2027, 1, 2)
DEFAULT_TIMEZONE = "Europe/Moscow"

MIN_CLUBS = 2
MAX_CLUBS = 64
MIN_REGULAR_ROUNDS = 1
MAX_REGULAR_ROUNDS = 10
MAX_POINTS = 100
MIN_MATCH_INTERVAL = 5
MAX_MATCH_INTERVAL = 720
MIN_MAX_MATCHES_PER_DAY = 1
MAX_MAX_MATCHES_PER_DAY = 50
MAX_LINEUP_DEADLINE = 1440
MAX_PLAYOFF_STAGES = 4
MAX_STAGE_MATCHES = 32
MAX_PLAYOFF_TEAMS = 64
MAX_SEASON_NUMBER = 9999
MAX_NAME_LENGTH = 80
MIN_YEAR = 2000
MAX_YEAR = 2100

SEASON_STATUSES: tuple[str, ...] = ("draft", "active", "finished", "archived")
SEASON_STATUS_DRAFT = "draft"
SEASON_STATUS_ACTIVE = "active"
SEASON_STATUS_FINISHED = "finished"
SEASON_STATUS_ARCHIVED = "archived"

SEASON_STATUS_LABELS: Mapping[str, str] = MappingProxyType(
    {
        SEASON_STATUS_DRAFT: "черновик",
        SEASON_STATUS_ACTIVE: "активный",
        SEASON_STATUS_FINISHED: "завершён",
        SEASON_STATUS_ARCHIVED: "архив",
    }
)

WEEKDAY_SHORT: Mapping[int, str] = MappingProxyType(
    {1: "Пн", 2: "Вт", 3: "Ср", 4: "Чт", 5: "Пт", 6: "Сб", 7: "Вс"}
)
WEEKDAY_FULL: Mapping[int, str] = MappingProxyType(
    {
        1: "Понедельник",
        2: "Вторник",
        3: "Среда",
        4: "Четверг",
        5: "Пятница",
        6: "Суббота",
        7: "Воскресенье",
    }
)

STAGE_CODE_RE = re.compile(r"^[a-z0-9_]{1,24}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
RU_DATE_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})$")


class LeagueError(ValueError):
    """Базовая ошибка доменной логики лиги."""


class SeasonSettingsError(LeagueError):
    """Некорректные настройки сезона."""


class SeasonDraftError(LeagueError):
    """Некорректные данные черновика сезона в мастере."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def format_date(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def format_time(value: time) -> str:
    return value.strftime("%H:%M")


def format_weekdays(days: tuple[int, ...] | list[int], *, full: bool = False) -> str:
    labels = WEEKDAY_FULL if full else WEEKDAY_SHORT
    return ", ".join(labels[day] for day in sorted(set(days)))


def parse_ru_date(raw: str) -> date:
    """Разбирает дату в формате ДД.ММ.ГГГГ; при ошибке — понятное сообщение."""
    text = raw.strip()
    match = RU_DATE_RE.match(text)
    if not match:
        raise SeasonDraftError("Дата должна быть в формате ДД.ММ.ГГГГ, например 02.01.2027.")
    day, month, year = (int(part) for part in match.groups())
    if not (MIN_YEAR <= year <= MAX_YEAR):
        raise SeasonDraftError(f"Год должен быть в диапазоне {MIN_YEAR}–{MAX_YEAR}.")
    try:
        return date(year, month, day)
    except ValueError as exc:
        raise SeasonDraftError("Такой даты не существует. Проверьте день и месяц.") from exc


def format_date_iso(value: date) -> str:
    return value.isoformat()


def parse_iso_date(raw: Any, field: str = "Дата") -> date:
    if not isinstance(raw, str):
        raise SeasonDraftError(f"{field}: ожидалась дата в формате ГГГГ-ММ-ДД.")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise SeasonDraftError(f"{field}: некорректная дата {raw!r}.") from exc


def parse_time_str(raw: Any, field: str = "Время") -> time:
    if not isinstance(raw, str):
        raise SeasonDraftError(f"{field}: ожидалось время в формате ЧЧ:ММ.")
    match = TIME_RE.match(raw.strip())
    if not match:
        raise SeasonDraftError(f"{field}: время должно быть в формате ЧЧ:ММ, например 19:00.")
    return time(int(match.group(1)), int(match.group(2)))


@dataclass(frozen=True, slots=True)
class PlayoffStage:
    code: str
    title: str
    matches: int
    byes: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not STAGE_CODE_RE.match(self.code):
            raise SeasonSettingsError(
                "Код стадии плей-офф должен состоять из латинских букв в нижнем регистре, "
                "цифр и подчёркиваний."
            )
        if not isinstance(self.title, str) or not self.title.strip():
            raise SeasonSettingsError("У стадии плей-офф должно быть название.")
        if len(self.title) > 40:
            raise SeasonSettingsError("Название стадии плей-офф слишком длинное (максимум 40).")
        if not _is_int(self.matches) or not (1 <= self.matches <= MAX_STAGE_MATCHES):
            raise SeasonSettingsError(
                f"Количество матчей на стадии «{self.title}» должно быть от 1 до {MAX_STAGE_MATCHES}."
            )
        if not _is_int(self.byes) or not (0 <= self.byes <= MAX_PLAYOFF_TEAMS):
            raise SeasonSettingsError(
                f"Количество команд, напрямую попадающих на стадию «{self.title}», "
                f"должно быть от 0 до {MAX_PLAYOFF_TEAMS}."
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "title": self.title,
            "matches": self.matches,
            "byes": self.byes,
        }

    @classmethod
    def from_dict(cls, data: Any) -> PlayoffStage:
        if not isinstance(data, Mapping):
            raise SeasonSettingsError("Стадия плей-офф должна быть объектом.")
        try:
            return cls(
                code=data["code"],
                title=data["title"],
                matches=data["matches"],
                byes=data.get("byes", 0),
            )
        except KeyError as exc:
            raise SeasonSettingsError(f"В стадии плей-офф отсутствует поле {exc.args[0]!r}.") from exc


DEFAULT_PLAYOFF_STAGES: tuple[PlayoffStage, ...] = (
    PlayoffStage(code="quarterfinal", title="Четвертьфинал", matches=2, byes=0),
    PlayoffStage(code="semifinal", title="Полуфинал", matches=2, byes=2),
    PlayoffStage(code="final", title="Финал", matches=1, byes=0),
)


@dataclass(frozen=True, slots=True)
class SeasonSettings:
    """Параметры одного сезона (хранятся отдельно для каждого сезона)."""

    clubs_count: int = 10
    regular_rounds: int = 2
    points_win: int = 3
    points_draw: int = 1
    points_loss: int = 0
    playoff_teams: int = 6
    playoff_stages: tuple[PlayoffStage, ...] = DEFAULT_PLAYOFF_STAGES
    game_weekdays: tuple[int, ...] = (6, 7)
    game_day_start: time = time(19, 0)
    match_interval_minutes: int = 30
    max_matches_per_day: int = 5
    lineup_deadline_minutes: int = 20
    round_awards_time: time = time(23, 30)
    standings_time: time = time(23, 40)
    off_dates: tuple[date, ...] = ()
    reserve_dates: tuple[date, ...] = ()
    timezone: str = DEFAULT_TIMEZONE

    def __post_init__(self) -> None:
        normalized = self.validate_and_normalize()
        for field_name, value in normalized.items():
            object.__setattr__(self, field_name, value)

    def validate_and_normalize(self) -> dict[str, Any]:
        if not _is_int(self.clubs_count) or not (MIN_CLUBS <= self.clubs_count <= MAX_CLUBS):
            raise SeasonSettingsError(
                f"Количество клубов должно быть от {MIN_CLUBS} до {MAX_CLUBS}."
            )
        if not _is_int(self.regular_rounds) or not (
            MIN_REGULAR_ROUNDS <= self.regular_rounds <= MAX_REGULAR_ROUNDS
        ):
            raise SeasonSettingsError(
                f"Количество кругов регулярного этапа должно быть от {MIN_REGULAR_ROUNDS} "
                f"до {MAX_REGULAR_ROUNDS}."
            )
        for value, title in (
            (self.points_win, "за победу"),
            (self.points_draw, "за ничью"),
            (self.points_loss, "за поражение"),
        ):
            if not _is_int(value) or not (0 <= value <= MAX_POINTS):
                raise SeasonSettingsError(
                    f"Очки {title} должны быть целым числом от 0 до {MAX_POINTS}."
                )
        if not (self.points_win > self.points_draw > self.points_loss >= 0):
            raise SeasonSettingsError(
                "Правила начисления очков должны удовлетворять условию: "
                "победа > ничья > поражение ≥ 0."
            )

        stages = tuple(self.playoff_stages)
        if not stages or len(stages) > MAX_PLAYOFF_STAGES:
            raise SeasonSettingsError(
                f"В плей-офф должно быть от 1 до {MAX_PLAYOFF_STAGES} стадий."
            )
        if not all(isinstance(stage, PlayoffStage) for stage in stages):
            raise SeasonSettingsError("Стадии плей-офф должны быть объектами PlayoffStage.")
        codes = [stage.code for stage in stages]
        if len(set(codes)) != len(codes):
            raise SeasonSettingsError("Коды стадий плей-офф не должны повторяться.")
        if stages[0].byes != 0:
            raise SeasonSettingsError(
                "На первой стадии плей-офф не может быть прямых путёвок (byes)."
            )
        for index in range(1, len(stages)):
            entrants = stages[index - 1].matches + stages[index].byes
            if stages[index].matches * 2 != entrants:
                raise SeasonSettingsError(
                    f"Стадия «{stages[index].title}»: участников {entrants} "
                    f"(победители прошлой стадии + прямые путёвки), "
                    f"а матчей {stages[index].matches} — нужно ровно {entrants // 2} "
                    "при чётном числе участников."
                )

        computed_teams = stages[0].matches * 2 + sum(stage.byes for stage in stages[1:])
        if not _is_int(self.playoff_teams) or not (2 <= self.playoff_teams <= MAX_PLAYOFF_TEAMS):
            raise SeasonSettingsError(
                f"Количество команд в плей-офф должно быть от 2 до {MAX_PLAYOFF_TEAMS}."
            )
        if self.playoff_teams > self.clubs_count:
            raise SeasonSettingsError(
                "Количество команд в плей-офф не может превышать количество клубов."
            )
        if computed_teams != self.playoff_teams:
            raise SeasonSettingsError(
                f"Формат плей-офф не сходится: по стадиям участвует {computed_teams} команд "
                f"(2 × матчи первой стадии + прямые путёвки), а выбрано {self.playoff_teams}."
            )

        days = tuple(sorted(set(self.game_weekdays)))
        if not days or any(not _is_int(day) or day not in WEEKDAY_SHORT for day in days):
            raise SeasonSettingsError("Выберите хотя бы один игровой день недели (Пн–Вс).")
        if len(days) != len(tuple(self.game_weekdays)):
            raise SeasonSettingsError("Игровые дни недели не должны повторяться.")

        if not isinstance(self.game_day_start, time) or self.game_day_start.tzinfo is not None:
            raise SeasonSettingsError("Время начала игрового дня должно быть местным временем ЧЧ:ММ.")
        if not _is_int(self.match_interval_minutes) or not (
            MIN_MATCH_INTERVAL <= self.match_interval_minutes <= MAX_MATCH_INTERVAL
        ):
            raise SeasonSettingsError(
                f"Интервал между матчами должен быть от {MIN_MATCH_INTERVAL} "
                f"до {MAX_MATCH_INTERVAL} минут."
            )
        if not _is_int(self.max_matches_per_day) or not (
            MIN_MAX_MATCHES_PER_DAY <= self.max_matches_per_day <= MAX_MAX_MATCHES_PER_DAY
        ):
            raise SeasonSettingsError(
                f"Максимум матчей в день должен быть от {MIN_MAX_MATCHES_PER_DAY} "
                f"до {MAX_MAX_MATCHES_PER_DAY}."
            )
        if not _is_int(self.lineup_deadline_minutes) or not (
            0 <= self.lineup_deadline_minutes <= MAX_LINEUP_DEADLINE
        ):
            raise SeasonSettingsError(
                f"Дедлайн отписи должен быть от 0 до {MAX_LINEUP_DEADLINE} минут до матча."
            )

        for value, title in (
            (self.round_awards_time, "время публикации наград тура"),
            (self.standings_time, "время публикации турнирной таблицы"),
        ):
            if not isinstance(value, time) or value.tzinfo is not None:
                raise SeasonSettingsError(f"{title.capitalize()} должно быть местным временем ЧЧ:ММ.")

        off_dates = tuple(sorted(set(self.off_dates)))
        reserve_dates = tuple(sorted(set(self.reserve_dates)))
        for values, title in ((off_dates, "Выходные"), (reserve_dates, "Резервные")):
            if any(not isinstance(item, date) for item in values):
                raise SeasonSettingsError(f"{title} даты должны быть корректными датами.")
            if len(values) != len(tuple(self.off_dates if title == "Выходные" else self.reserve_dates)):
                raise SeasonSettingsError(f"{title} даты не должны повторяться.")
        overlap = sorted(set(off_dates) & set(reserve_dates))
        if overlap:
            listed = ", ".join(format_date(item) for item in overlap)
            raise SeasonSettingsError(
                f"Дата не может быть одновременно выходной и резервной: {listed}."
            )

        if not isinstance(self.timezone, str) or not self.timezone:
            raise SeasonSettingsError("Не указан часовой пояс сезона.")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise SeasonSettingsError(f"Часовой пояс {self.timezone!r} не найден.") from exc

        return {
            "regular_rounds": self.regular_rounds,
            "playoff_stages": stages,
            "game_weekdays": days,
            "off_dates": off_dates,
            "reserve_dates": reserve_dates,
        }

    @property
    def total_regular_rounds(self) -> int:
        """Число туров регулярного этапа.

        Чётное число клубов: (клубы − 1) × круги.
        Нечётное число клубов: каждый круг содержит N туров с одним пропуском.
        """
        per_circle = self.clubs_count if self.clubs_count % 2 == 1 else self.clubs_count - 1
        return per_circle * self.regular_rounds

    @property
    def total_regular_matches(self) -> int:
        return self.total_regular_rounds * self.matches_per_regular_round

    @property
    def matches_per_regular_round(self) -> int:
        return self.clubs_count // 2

    @property
    def playoff_stage_legs(self) -> tuple[int, ...]:
        """Число матчей в каждой паре стадии плей-офф.

        Все стадии, кроме финальной, играются дома и в гостях (2 матча на пару),
        финальная стадия — один матч на пару. Это не зашито в конкретный формат:
        число пар и прямых путёвок берётся из playoff_stages.
        """
        last = len(self.playoff_stages) - 1
        return tuple(2 if index < last else 1 for index in range(len(self.playoff_stages)))

    @property
    def total_playoff_matches(self) -> int:
        return sum(
            stage.matches * legs
            for stage, legs in zip(self.playoff_stages, self.playoff_stage_legs, strict=True)
        )

    @property
    def total_season_matches(self) -> int:
        return self.total_regular_matches + self.total_playoff_matches

    def to_dict(self) -> dict[str, Any]:
        return {
            "clubs_count": self.clubs_count,
            "regular_rounds": self.regular_rounds,
            "points_win": self.points_win,
            "points_draw": self.points_draw,
            "points_loss": self.points_loss,
            "playoff_teams": self.playoff_teams,
            "playoff_stages": [stage.to_dict() for stage in self.playoff_stages],
            "game_weekdays": list(self.game_weekdays),
            "game_day_start": format_time(self.game_day_start),
            "match_interval_minutes": self.match_interval_minutes,
            "max_matches_per_day": self.max_matches_per_day,
            "lineup_deadline_minutes": self.lineup_deadline_minutes,
            "round_awards_time": format_time(self.round_awards_time),
            "standings_time": format_time(self.standings_time),
            "off_dates": [item.isoformat() for item in self.off_dates],
            "reserve_dates": [item.isoformat() for item in self.reserve_dates],
            "timezone": self.timezone,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SeasonSettings:
        """Восстанавливает настройки из БД/JSON; ошибки — SeasonSettingsError."""
        if not isinstance(data, Mapping):
            raise SeasonSettingsError("Настройки сезона должны быть объектом.")
        stages_raw = data.get("playoff_stages")
        if not isinstance(stages_raw, list):
            raise SeasonSettingsError("Поле playoff_stages должно быть списком стадий плей-офф.")
        weekdays_raw = data.get("game_weekdays")
        if not isinstance(weekdays_raw, list):
            raise SeasonSettingsError("Поле game_weekdays должно быть списком дней недели.")
        off_raw = data.get("off_dates", [])
        reserve_raw = data.get("reserve_dates", [])
        if not isinstance(off_raw, list) or not isinstance(reserve_raw, list):
            raise SeasonSettingsError("Выходные и резервные даты должны быть списками.")

        def _dates(values: list[Any], title: str) -> tuple[date, ...]:
            result: list[date] = []
            for item in values:
                if not isinstance(item, str):
                    raise SeasonSettingsError(f"{title}: ожидалась дата в формате ГГГГ-ММ-ДД.")
                try:
                    result.append(date.fromisoformat(item))
                except ValueError as exc:
                    raise SeasonSettingsError(f"{title}: некорректная дата {item!r}.") from exc
            return tuple(result)

        try:
            return cls(
                clubs_count=data["clubs_count"],
                regular_rounds=data["regular_rounds"],
                points_win=data["points_win"],
                points_draw=data["points_draw"],
                points_loss=data["points_loss"],
                playoff_teams=data["playoff_teams"],
                playoff_stages=tuple(PlayoffStage.from_dict(item) for item in stages_raw),
                game_weekdays=tuple(weekdays_raw),
                game_day_start=parse_time_str(data["game_day_start"], "Начало игрового дня"),
                match_interval_minutes=data["match_interval_minutes"],
                max_matches_per_day=data["max_matches_per_day"],
                lineup_deadline_minutes=data["lineup_deadline_minutes"],
                round_awards_time=parse_time_str(data["round_awards_time"], "Время наград"),
                standings_time=parse_time_str(data["standings_time"], "Время таблицы"),
                off_dates=_dates(off_raw, "Выходные"),
                reserve_dates=_dates(reserve_raw, "Резервные"),
                timezone=data["timezone"],
            )
        except KeyError as exc:
            raise SeasonSettingsError(f"В настройках сезона отсутствует поле {exc.args[0]!r}.") from exc
        except (TypeError, SeasonDraftError) as exc:
            raise SeasonSettingsError(str(exc)) from exc


def default_season_settings(timezone: str = DEFAULT_TIMEZONE) -> SeasonSettings:
    return SeasonSettings(timezone=timezone)


def settings_to_draft(settings: SeasonSettings) -> dict[str, Any]:
    """JSON-совместимое представление настроек для FSM-черновика."""
    return settings.to_dict()


def draft_to_settings(draft: Mapping[str, Any]) -> SeasonSettings:
    """Собирает и валидирует SeasonSettings из черновика FSM."""
    return SeasonSettings.from_dict(draft)


def new_season_draft(
    number: int,
    *,
    timezone: str = DEFAULT_TIMEZONE,
    name: str | None = None,
    start_date: date | None = None,
) -> dict[str, Any]:
    """Черновик нового сезона со значениями по умолчанию."""
    settings = default_season_settings(timezone)
    draft: dict[str, Any] = {
        "name": name or f"Сезон {number}",
        "number": number,
        "start_date": format_date_iso(start_date or DEFAULT_START_DATE),
    }
    draft.update(settings_to_draft(settings))
    return draft


def copied_season_draft(
    settings: SeasonSettings,
    *,
    number: int,
    start_date: date,
    name: str | None = None,
) -> dict[str, Any]:
    """Черновик нового сезона на основе настроек предыдущего сезона."""
    draft: dict[str, Any] = {
        "name": name or f"Сезон {number}",
        "number": number,
        "start_date": format_date_iso(start_date),
    }
    draft.update(settings_to_draft(settings))
    return draft


def season_to_draft(
    *,
    name: str,
    number: int,
    start_date: date,
    settings: SeasonSettings,
) -> dict[str, Any]:
    draft: dict[str, Any] = {
        "name": name,
        "number": number,
        "start_date": format_date_iso(start_date),
    }
    draft.update(settings_to_draft(settings))
    return draft


def validate_season_basics(draft: Mapping[str, Any]) -> tuple[str, int, date]:
    """Проверяет название, номер и дату начала черновика."""
    raw_name = draft.get("name")
    if not isinstance(raw_name, str):
        raise SeasonDraftError("Укажите название сезона.")
    name = " ".join(raw_name.split())
    if not name:
        raise SeasonDraftError("Название сезона не может быть пустым.")
    if len(name) > MAX_NAME_LENGTH:
        raise SeasonDraftError(f"Название сезона слишком длинное (максимум {MAX_NAME_LENGTH}).")
    number = draft.get("number")
    if not _is_int(number) or not (1 <= number <= MAX_SEASON_NUMBER):
        raise SeasonDraftError(f"Номер сезона должен быть целым числом от 1 до {MAX_SEASON_NUMBER}.")
    start_date = parse_iso_date(draft.get("start_date"), "Дата начала сезона")
    if not (MIN_YEAR <= start_date.year <= MAX_YEAR):
        raise SeasonDraftError(f"Год начала сезона должен быть в диапазоне {MIN_YEAR}–{MAX_YEAR}.")
    return name, number, start_date


def parse_draft(draft: Mapping[str, Any]) -> tuple[str, int, date, SeasonSettings]:
    """Полная проверка черновика перед сохранением в SQLite."""
    name, number, start_date = validate_season_basics(draft)
    try:
        settings = draft_to_settings(draft)
    except SeasonSettingsError as exc:
        raise SeasonDraftError(str(exc)) from exc
    return name, number, start_date, settings


def replace_stage_titles(settings: SeasonSettings, titles: list[str]) -> SeasonSettings:
    """Вспомогательная функция для тестов/редактора: заменить названия стадий."""
    stages = tuple(
        replace(stage, title=title) for stage, title in zip(settings.playoff_stages, titles, strict=True)
    )
    return replace(settings, playoff_stages=stages)
