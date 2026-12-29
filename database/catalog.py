"""Встроенный каталог клубов и стадионов Phase 03.1.

Названия клубов и стадионов сохранены в точности как в задании. Короткие
названия и альтернативные обозначения (OCR) — редактируемые предложения
администратора, а не гарантированные обозначения Touch Football.

Модуль не зависит от остальных модулей проекта, чтобы миграция v4 могла
импортировать его без циклов.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

CATALOG_CREATED_AT = "2026-12-26T00:00:00+00:00"

COUNTRY_FLAGS: dict[str, str] = {
    "DE": "🇩🇪",
    "GB-ENG": "🏴󠁧󠁢󠁥󠁮󠁧󠁿",
    "GB": "🇬🇧",
    "IT": "🇮🇹",
    "ES": "🇪🇸",
    "FR": "🇫🇷",
    "MC": "🇲🇨",
    "RU": "🇷🇺",
    "BY": "🇧🇾",
    "KZ": "🇰🇿",
    "UA": "🇺🇦",
    "PT": "🇵🇹",
    "NL": "🇳🇱",
    "TR": "🇹🇷",
    "BE": "🇧🇪",
    "CH": "🇨🇭",
    "AT": "🇦🇹",
    "PL": "🇵🇱",
}

COUNTRY_NAMES_BY_CODE: dict[str, str] = {
    "DE": "Германия",
    "GB-ENG": "Англия",
    "GB": "Великобритания",
    "IT": "Италия",
    "ES": "Испания",
    "FR": "Франция",
    "MC": "Монако",
    "RU": "Россия",
    "BY": "Беларусь",
    "KZ": "Казахстан",
    "UA": "Украина",
    "PT": "Португалия",
    "NL": "Нидерланды",
    "TR": "Турция",
    "BE": "Бельгия",
    "CH": "Швейцария",
    "AT": "Австрия",
    "PL": "Польша",
}

COUNTRY_CODES_BY_NAME: dict[str, str] = {
    name.casefold(): code for code, name in COUNTRY_NAMES_BY_CODE.items()
}
COUNTRY_CODES_BY_NAME.update(
    {
        "англия (gb-eng)": "GB-ENG",
        "россия (ru)": "RU",
        "беларусь (by)": "BY",
        "республика беларусь": "BY",
        "казахстан (kz)": "KZ",
        "италия (it)": "IT",
        "испания (es)": "ES",
        "франция (fr)": "FR",
        "германия (de)": "DE",
    }
)


@dataclass(frozen=True, slots=True)
class CatalogStadium:
    name: str
    city: str


@dataclass(frozen=True, slots=True)
class CatalogClub:
    full_name: str
    country: str
    country_code: str
    stadium_name: str
    stadium_city: str
    short_name: str
    aliases: tuple[str, ...]


# 27 клубов. Интер и Милан ссылаются на одну запись «Джузеппе Меацца» (Милан).
CATALOG_CLUBS: tuple[CatalogClub, ...] = (
    CatalogClub(
        "Айнтрахт Франкфурт", "Германия", "DE", "Дойче Банк Парк", "Франкфурт-на-Майне",
        "Айнтрахт",
        ("Eintracht Frankfurt", "Айнтрахт Ф", "Франкфурт", "Айнтрахт (Франкфурт)"),
    ),
    CatalogClub(
        "Арсенал", "Англия", "GB-ENG", "Эмирейтс Стэдиум", "Лондон",
        "АРС",
        ("Arsenal", "Арсенал Лондон", "Арсенал (Лондон)", "Канониры"),
    ),
    CatalogClub(
        "Аталанта", "Италия", "IT", "Нью Бэлэнс Арена", "Бергамо",
        "АТА",
        ("Atalanta", "Аталанта Бергамо", "Бергамо"),
    ),
    CatalogClub(
        "Атлетик Бильбао", "Испания", "ES", "Сан-Мамес", "Бильбао",
        "Атлетик",
        ("Athletic Bilbao", "Атлетик (Бильбао)", "Бильбао"),
    ),
    CatalogClub(
        "Атлетико Мадрид", "Испания", "ES", "Сивитас Метрополитано", "Мадрид",
        "Атлетико",
        ("Atletico Madrid", "Атлетико (Мадрид)", "Матрасники"),
    ),
    CatalogClub(
        "Бавария", "Германия", "DE", "Альянц Арена", "Мюнхен",
        "БАВ",
        ("Bayern", "Bayern Munich", "Бавария Мюнхен", "Мюнхен"),
    ),
    CatalogClub(
        "Байер", "Германия", "DE", "БайАрена", "Леверкузен",
        "БАЙ",
        ("Bayer", "Bayer Leverkusen", "Байер Леверкузен", "Леверкузен"),
    ),
    CatalogClub(
        "Барселона", "Испания", "ES", "Спотифай Камп Ноу", "Барселона",
        "БАР",
        ("Barcelona", "Барса", "FC Barcelona", "Барселона (Каталония)"),
    ),
    CatalogClub(
        "Боруссия Дортмунд", "Германия", "DE", "Сигнал Идуна Парк", "Дортмунд",
        "Боруссия Д",
        ("Borussia Dortmund", "Боруссия", "Боруссия (Дортмунд)", "Дортмунд"),
    ),
    CatalogClub(
        "Валенсия", "Испания", "ES", "Месталья", "Валенсия",
        "ВАЛ",
        ("Valencia", "Валенсия (Испания)", "Летучие мыши"),
    ),
    CatalogClub(
        "Интер", "Италия", "IT", "Джузеппе Меацца", "Милан",
        "ИНТ",
        ("Inter", "Inter Milan", "Интер Милан", "Интернационале"),
    ),
    CatalogClub(
        "Ливерпуль", "Англия", "GB-ENG", "Энфилд", "Ливерпуль",
        "ЛИВ",
        ("Liverpool", "Ливерпуль (Англия)", "Красные"),
    ),
    CatalogClub(
        "Лилль", "Франция", "FR", "Пьер Моруа", "Вильнёв-д'Аск",
        "ЛИЛ",
        ("Lille", "Лилль (Франция)", "LOSC"),
    ),
    CatalogClub(
        "Манчестер Сити", "Англия", "GB-ENG", "Этихад", "Манчестер",
        "Ман Сити",
        ("Manchester City", "Сити", "МС", "Горожане"),
    ),
    CatalogClub(
        "Манчестер Юнайтед", "Англия", "GB-ENG", "Олд Траффорд", "Манчестер",
        "МЮ",
        ("Manchester United", "Ман Юнайтед", "МЮ (Манчестер)", "Красные дьяволы"),
    ),
    CatalogClub(
        "Марсель", "Франция", "FR", "Оранж Велодром", "Марсель",
        "МАР",
        ("Marseille", "Олимпик Марсель", "Марсель (Франция)"),
    ),
    CatalogClub(
        "Милан", "Италия", "IT", "Джузеппе Меацца", "Милан",
        "МИЛ",
        ("AC Milan", "Милан (Италия)", "Россонери"),
    ),
    CatalogClub(
        "Монако", "Монако", "MC", "Стад Луи II", "Монако",
        "МОН",
        ("Monaco", "АС Монако", "Монако (княжество)"),
    ),
    CatalogClub(
        "Наполи", "Италия", "IT", "Диего Армандо Марадона", "Неаполь",
        "НАП",
        ("Napoli", "Наполи (Неаполь)", "Неаполь"),
    ),
    CatalogClub(
        "ПСЖ", "Франция", "FR", "Парк де Пренс", "Париж",
        "Пари Сен-Жермен",
        ("Paris Saint-Germain", "PSG", "ПСЖ Париж", "Париж"),
    ),
    CatalogClub(
        "РБ Лейпциг", "Германия", "DE", "Ред Булл Арена", "Лейпциг",
        "Лейпциг",
        ("RB Leipzig", "Ред Булл Лейпциг", "Лейпциг (Германия)"),
    ),
    CatalogClub(
        "Реал Бетис", "Испания", "ES", "Бенито Вильямарин", "Севилья",
        "Бетис",
        ("Real Betis", "Бетис Севилья", "Реал Бетис (Севилья)", "Зелёно-белые"),
    ),
    CatalogClub(
        "Реал Мадрид", "Испания", "ES", "Сантьяго Бернабеу", "Мадрид",
        "Реал",
        ("Real Madrid", "Реал (Мадрид)", "Сливочные", "Реал М"),
    ),
    CatalogClub(
        "Севилья", "Испания", "ES", "Рамон Санчес Писхуан", "Севилья",
        "СЕВ",
        ("Sevilla", "Севилья (Испания)", "Севилья ФК"),
    ),
    CatalogClub(
        "Тоттенхэм", "Англия", "GB-ENG", "Тоттенхэм Хотспур Стэдиум", "Лондон",
        "ТОТ",
        ("Tottenham", "Тоттенхэм Хотспур", "Шпоры", "Тоттенхэм Лондон"),
    ),
    CatalogClub(
        "Челси", "Англия", "GB-ENG", "Стэмфорд Бридж", "Лондон",
        "ЧЕЛ",
        ("Chelsea", "Челси Лондон", "Аристократы"),
    ),
    CatalogClub(
        "Ювентус", "Италия", "IT", "Альянц Стадиум", "Турин",
        "ЮВЕ",
        ("Juventus", "Ювентус Турин", "Старая синьора", "Бьянконери"),
    ),
)


def _unique_stadiums() -> tuple[CatalogStadium, ...]:
    seen: set[str] = set()
    result: list[CatalogStadium] = []
    for club in CATALOG_CLUBS:
        key = club.stadium_name.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(CatalogStadium(name=club.stadium_name, city=club.stadium_city))
    return tuple(result)


CATALOG_STADIUMS: tuple[CatalogStadium, ...] = _unique_stadiums()


def normalize_country_code(value: str | None) -> str:
    """Нормализует код страны: верхний регистр, без лишних пробелов."""
    if not value:
        return ""
    return " ".join(str(value).split()).upper()


def flag_for_country_code(country_code: str | None) -> str:
    code = normalize_country_code(country_code)
    if not code:
        return ""
    if code in COUNTRY_FLAGS:
        return COUNTRY_FLAGS[code]
    letters = code.replace("-", "")
    if len(letters) == 2 and letters.isalpha() and letters.isascii():
        return "".join(chr(0x1F1E6 + ord(char) - ord("A")) for char in letters)
    return ""


def country_name_for_code(country_code: str | None) -> str:
    return COUNTRY_NAMES_BY_CODE.get(normalize_country_code(country_code), "")


def country_code_for_name(country: str | None) -> str:
    if not country:
        return ""
    return COUNTRY_CODES_BY_NAME.get(" ".join(str(country).split()).casefold(), "")


def flag_for_country_name(country: str | None) -> str:
    return flag_for_country_code(country_code_for_name(country))


def catalog_club_flag(club: CatalogClub) -> str:
    return flag_for_country_code(club.country_code)


def _sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def catalog_migration_sql() -> str:
    """Возвращает SQL-скрипт миграции v4 (без BEGIN/COMMIT и записи о версии)."""
    lines: list[str] = [
        "ALTER TABLE clubs ADD COLUMN country_code TEXT NOT NULL DEFAULT '';",
        "CREATE INDEX IF NOT EXISTS idx_clubs_country_code ON clubs (country_code);",
        "",
        "-- Стадионы каталога: добавляются только отсутствующие, существующие не изменяются.",
    ]
    created_at = _sql_quote(CATALOG_CREATED_AT)
    for stadium in CATALOG_STADIUMS:
        name = _sql_quote(stadium.name)
        city = _sql_quote(stadium.city)
        lines.append(
            "INSERT INTO stadiums (name, city, created_at, updated_at)\n"
            f"SELECT {name}, {city}, {created_at}, {created_at}\n"
            "WHERE NOT EXISTS (\n"
            f"    SELECT 1 FROM stadiums WHERE name = {name} COLLATE NOCASE\n"
            ");"
        )

    lines.extend(
        [
            "",
            "-- Клубы каталога: добавляются только если ни одно их обозначение не занято.",
        ]
    )
    for club in CATALOG_CLUBS:
        all_names = [club.full_name, club.short_name, *club.aliases]
        names_sql = ", ".join(_sql_quote(name) for name in all_names)
        alias_checks = " OR ".join(
            f"instr(aliases_json, {_sql_quote(json.dumps(name, ensure_ascii=False))}) > 0"
            for name in all_names
        )
        alias_json = json.dumps(list(club.aliases), ensure_ascii=False)
        flag = catalog_club_flag(club)
        lines.append(
            "INSERT INTO clubs (\n"
            "    full_name, short_name, aliases_json, country, country_code, emoji,\n"
            "    premium_emoji_id, emoji_library_id, stadium_id, manager_telegram_id,\n"
            "    is_archived, created_at, updated_at\n"
            ")\n"
            f"SELECT {_sql_quote(club.full_name)}, {_sql_quote(club.short_name)}, "
            f"{_sql_quote(alias_json)}, {_sql_quote(club.country)}, "
            f"{_sql_quote(club.country_code)}, {_sql_quote(flag)},\n"
            "       NULL, NULL,\n"
            "       (SELECT id FROM stadiums\n"
            f"         WHERE name = {_sql_quote(club.stadium_name)} COLLATE NOCASE\n"
            "         ORDER BY id LIMIT 1),\n"
            "       NULL, 0,\n"
            f"       {created_at}, {created_at}\n"
            "WHERE NOT EXISTS (\n"
            "    SELECT 1 FROM clubs\n"
            f"    WHERE full_name COLLATE NOCASE IN ({names_sql})\n"
            f"       OR short_name COLLATE NOCASE IN ({names_sql})\n"
            f"       OR {alias_checks}\n"
            ");"
        )
    return "\n".join(lines)


__all__ = [
    "CATALOG_CLUBS",
    "CATALOG_CREATED_AT",
    "CATALOG_STADIUMS",
    "COUNTRY_CODES_BY_NAME",
    "COUNTRY_FLAGS",
    "COUNTRY_NAMES_BY_CODE",
    "CatalogClub",
    "CatalogStadium",
    "catalog_club_flag",
    "catalog_migration_sql",
    "country_code_for_name",
    "country_name_for_code",
    "flag_for_country_code",
    "flag_for_country_name",
    "normalize_country_code",
]
