"""Тесты репозиториев Phase 02: сезоны, клубы, стадионы, эмодзи, аудит."""

from __future__ import annotations

from datetime import date

import pytest

from database.db import Database
from database.league_repositories import (
    AuditRepository,
    ClubRepository,
    DuplicateError,
    EmojiRepository,
    InvalidStateError,
    LeagueDataError,
    NotFoundError,
    SeasonRepository,
    StadiumRepository,
)
from database.schedule_repositories import ScheduleRepository
from services.league_models import (
    PlayoffStage,
    SeasonSettings,
    default_season_settings,
)
from tests.fakes import ADMIN_ID

ACTOR = ADMIN_ID


async def make_season(
    seasons: SeasonRepository,
    *,
    name: str = "Сезон 2027",
    number: int = 1,
    settings: SeasonSettings | None = None,
    start: date = date(2027, 1, 2),
):
    return await seasons.create(
        name=name,
        number=number,
        start_date=start,
        settings=settings or default_season_settings(),
        created_by=ACTOR,
    )


async def test_season_create_get_list_and_unique_fields(database: Database) -> None:
    seasons = SeasonRepository(database)
    first = await make_season(seasons)
    assert first.id == 1
    assert first.status == "draft"
    assert first.number == 1
    assert first.start_date == date(2027, 1, 2)
    assert first.settings == default_season_settings()
    assert first.participants_count == 0
    assert (await seasons.count()) == 1
    assert (await seasons.max_number()) == 1
    assert (await seasons.latest()).id == first.id  # type: ignore[union-attr]

    with pytest.raises(DuplicateError, match="номером 1"):
        await make_season(seasons, name="Другой", number=1)
    with pytest.raises(DuplicateError, match="названием"):
        await make_season(seasons, name="сезон 2027", number=2)

    second = await make_season(seasons, name="Сезон 2028", number=2, start=date(2028, 1, 2))
    records, total = await seasons.list_page(page=1, per_page=1)
    assert total == 2
    assert [item.number for item in records] == [2]
    records, total = await seasons.list_page(page=2, per_page=1)
    assert [item.number for item in records] == [1]
    assert second.id == 2


async def test_season_settings_independent_between_seasons(database: Database) -> None:
    seasons = SeasonRepository(database)
    first = await make_season(seasons)
    custom = SeasonSettings(
        clubs_count=8,
        regular_rounds=1,
        points_win=2,
        points_draw=1,
        points_loss=0,
        playoff_teams=4,
        playoff_stages=(
            PlayoffStage(code="semifinal", title="Полуфинал", matches=2),
            PlayoffStage(code="final", title="Финал", matches=1),
        ),
        game_weekdays=(1, 3),
        game_day_start=default_season_settings().game_day_start.replace(hour=12),
        off_dates=(date(2027, 1, 6),),
        reserve_dates=(date(2027, 1, 7),),
    )
    second = await make_season(seasons, name="Сезон 2", number=2, settings=custom)
    assert second.settings == custom
    reloaded_first = await seasons.get(first.id)
    assert reloaded_first is not None
    assert reloaded_first.settings == default_season_settings()

    updated = await seasons.update(
        first.id,
        name="Сезон 2027 (изм.)",
        number=10,
        start_date=date(2027, 2, 1),
        settings=custom,
        actor_id=ACTOR,
    )
    assert updated.number == 10
    assert updated.start_date == date(2027, 2, 1)
    assert updated.settings == custom
    reloaded_second = await seasons.get(second.id)
    assert reloaded_second is not None
    assert reloaded_second.settings == custom
    assert reloaded_second.number == 2

    with pytest.raises(DuplicateError):
        await seasons.update(
            first.id,
            name="Сезон 2",
            number=10,
            start_date=date(2027, 2, 1),
            settings=custom,
            actor_id=ACTOR,
        )


async def test_season_status_transitions_and_roster(database: Database) -> None:
    seasons = SeasonRepository(database)
    clubs = ClubRepository(database)
    settings = SeasonSettings(clubs_count=2, playoff_teams=2, playoff_stages=(
        PlayoffStage(code="final", title="Финал", matches=1),
    ))
    season = await make_season(seasons, settings=settings)

    with pytest.raises(InvalidStateError, match="активных участников 0"):
        await seasons.activate(season.id, actor_id=ACTOR)

    club_ids = []
    for index in range(2):
        club = await clubs.create(
            full_name=f"Клуб {index}",
            short_name=f"К{index}",
            actor_id=ACTOR,
        )
        club_ids.append(club.id)

    participant = await seasons.add_participant(season.id, club_ids[0], actor_id=ACTOR)
    assert participant.id == 1
    assert participant.status == "active"
    with pytest.raises(DuplicateError, match="уже участвует"):
        await seasons.add_participant(season.id, club_ids[0], actor_id=ACTOR)
    await seasons.add_participant(season.id, club_ids[1], actor_id=ACTOR)

    third = await clubs.create(full_name="Третий", short_name="Т", actor_id=ACTOR)
    with pytest.raises(InvalidStateError, match="предусмотрено 2"):
        await seasons.add_participant(season.id, third.id, actor_id=ACTOR)

    active = await seasons.activate(season.id, actor_id=ACTOR)
    assert active.status == "active"
    with pytest.raises(InvalidStateError, match="черновик"):
        await seasons.update(
            season.id,
            name="Нельзя",
            number=1,
            start_date=date(2027, 1, 2),
            settings=settings,
            actor_id=ACTOR,
        )
    with pytest.raises(InvalidStateError):
        await seasons.add_participant(season.id, third.id, actor_id=ACTOR)
    with pytest.raises(InvalidStateError):
        await seasons.activate(season.id, actor_id=ACTOR)

    finished = await seasons.finish(season.id, actor_id=ACTOR)
    assert finished.status == "finished"
    with pytest.raises(InvalidStateError):
        await seasons.finish(season.id, actor_id=ACTOR)
    archived = await seasons.archive(season.id, actor_id=ACTOR)
    assert archived.status == "archived"
    with pytest.raises(InvalidStateError):
        await seasons.archive(season.id, actor_id=ACTOR)
    with pytest.raises(InvalidStateError, match="[Сс]нимать"):
        await seasons.withdraw_participant(1, actor_id=ACTOR)

    audit = AuditRepository(database)
    records, total = await audit.list_for_season(season.id, page=1, per_page=50)
    actions = [item.action for item in records]
    assert total >= 5
    assert {"season_created", "season_activated", "season_finished", "season_archived"} <= set(actions)


async def test_club_crud_ten_clubs_duplicates_and_pagination(database: Database) -> None:
    clubs = ClubRepository(database)
    baseline_total = await clubs.count()
    assert baseline_total == 27
    created = []
    for index in range(10):
        club = await clubs.create(
            full_name=f"Футбольный клуб {index}",
            short_name=f"ФК{index}",
            aliases=[f"FC {index}", f"Ф{index}"],
            country="Россия",
            emoji="⚽",
            actor_id=ACTOR,
        )
        created.append(club)
    assert await clubs.count() == baseline_total + 10
    assert len({club.id for club in created}) == 10
    page1, total = await clubs.list_page(page=1, per_page=5)
    page2, _ = await clubs.list_page(page=2, per_page=5)
    assert total == baseline_total + 10
    assert len(page1) == 5 and len(page2) == 5
    assert {club.id for club in page1}.isdisjoint({club.id for club in page2})
    # Сортировка по алфавиту сохраняется между страницами.
    all_clubs = await clubs.list_all()
    assert [club.full_name.casefold() for club in all_clubs] == sorted(
        club.full_name.casefold() for club in all_clubs
    )
    collected: list[int] = []
    pages = (total + 4) // 5
    for number in range(1, pages + 1):
        chunk, _ = await clubs.list_page(page=number, per_page=5)
        collected.extend(club.id for club in chunk)
    assert len(collected) == total == len(set(collected))

    with pytest.raises(DuplicateError, match="полное название"):
        await clubs.create(full_name="футбольный клуб 0", short_name="Уникум", actor_id=ACTOR)
    with pytest.raises(DuplicateError, match="краткое название"):
        await clubs.create(full_name="Уникум", short_name="фк0", actor_id=ACTOR)
    with pytest.raises(DuplicateError, match="альтернативное обозначение"):
        await clubs.create(
            full_name="Уникум 2", short_name="У2", aliases=["fc 1"], actor_id=ACTOR
        )
    with pytest.raises(DuplicateError, match="должны совпадать"):
        await clubs.create(
            full_name="Уникум 3", short_name="Уникум 3", actor_id=ACTOR
        )
    dedup = await clubs.create(
        full_name="Уникум 4", short_name="У4", aliases=["Алиас", "алиас"], actor_id=ACTOR
    )
    assert dedup.aliases == ("Алиас",)
    with pytest.raises(DuplicateError, match="совпадает с названием"):
        await clubs.create(
            full_name="Уникум 5", short_name="У5", aliases=["уникум 5"], actor_id=ACTOR
        )
    assert await clubs.get(99999) is None

    updated = await clubs.update(
        created[0].id,
        full_name="Футбольный клуб 0 (новый)",
        short_name="ФК0",
        aliases=["FC0"],
        country="Казахстан",
        emoji="🏆",
        manager_telegram_id=123456,
        actor_id=ACTOR,
    )
    assert updated.full_name == "Футбольный клуб 0 (новый)"
    assert updated.aliases == ("FC0",)
    assert updated.manager_telegram_id == 123456

    with pytest.raises(DuplicateError, match="краткое название"):
        await clubs.update(
            created[0].id,
            full_name="Футбольный клуб 0 (новый)",
            short_name="ФК1",
            actor_id=ACTOR,
        )


async def test_club_rename_and_premium_emoji_from_library(database: Database) -> None:
    clubs = ClubRepository(database)
    emojis = EmojiRepository(database)
    emoji = await emojis.create(
        custom_emoji_id="5368324170671202286",
        name="Эмблема лиги",
        role="эмблема",
        fallback_char="🏆",
        actor_id=ACTOR,
    )
    club = await clubs.create(
        full_name="Старое имя",
        short_name="СТАР",
        emoji_library_id=emoji.id,
        actor_id=ACTOR,
    )
    assert club.premium_emoji_id == "5368324170671202286"
    assert club.emoji_library_id == emoji.id
    assert emoji.clubs_count == 0  # счётчик берётся из свежей записи

    reloaded_emoji = await emojis.get(emoji.id)
    assert reloaded_emoji is not None and reloaded_emoji.clubs_count == 1

    renamed = await clubs.rename(
        club.id,
        full_name="Новое имя",
        short_name="НОВ",
        actor_id=ACTOR,
    )
    assert renamed.id == club.id
    assert (renamed.full_name, renamed.short_name) == ("Новое имя", "НОВ")
    assert renamed.premium_emoji_id == "5368324170671202286"
    with pytest.raises(InvalidStateError, match="не изменились"):
        await clubs.rename(club.id, full_name="Новое имя", short_name="НОВ", actor_id=ACTOR)

    other = await clubs.create(full_name="Другой клуб", short_name="ДР", actor_id=ACTOR)
    with pytest.raises(DuplicateError):
        await clubs.rename(
            club.id, full_name="Другой клуб", short_name="НОВ", actor_id=ACTOR
        )
    assert other.id != club.id

    audit = AuditRepository(database)
    records, _ = await audit.list_for_entity("club", club.id, page=1, per_page=20)
    assert [item.action for item in records][0] == "club_renamed"
    assert any(item.action == "club_created" for item in records)


async def test_replace_club_preserves_slot_id_history_and_player_stats(database: Database) -> None:
    seasons = SeasonRepository(database)
    clubs = ClubRepository(database)
    settings = default_season_settings()
    season = await make_season(seasons, settings=settings)
    old_club = await clubs.create(full_name="Старый клуб", short_name="СТ", actor_id=ACTOR)
    new_club = await clubs.create(full_name="Новый клуб", short_name="НОВ", actor_id=ACTOR)
    other_club = await clubs.create(full_name="Другой", short_name="ДР", actor_id=ACTOR)
    participant = await seasons.add_participant(season.id, old_club.id, actor_id=ACTOR)
    other_participant = await seasons.add_participant(season.id, other_club.id, actor_id=ACTOR)

    history = await seasons.replace_club(
        participant.id,
        new_club.id,
        inherit_points=True,
        inherit_results=False,
        preserve_old_club_history=True,
        preserve_player_stats=True,
        reason="Клуб сменил владельца",
        actor_id=ACTOR,
    )
    assert history.old_club_id == old_club.id
    assert history.new_club_id == new_club.id
    assert history.participant_id == participant.id
    assert history.inherit_points is True
    assert history.inherit_results is False
    assert history.preserve_old_club_history is True
    assert history.preserve_player_stats is True
    assert history.reason == "Клуб сменил владельца"

    after = await seasons.get_participant(participant.id)
    assert after is not None
    assert after.id == participant.id  # ID слота участника стабилен
    assert after.club_id == new_club.id
    assert after.club_full_name == "Новый клуб"
    assert after.replaced_at is not None
    assert after.status == "active"

    # Старый клуб не удалён физически; история и записи аудита сохранены.
    assert await clubs.get(old_club.id) is not None
    old_club_history, _ = await seasons.replacement_history(
        season_id=season.id, club_id=old_club.id
    )
    assert [item.id for item in old_club_history] == [history.id]
    new_club_history, _ = await seasons.replacement_history(club_id=new_club.id)
    assert [item.id for item in new_club_history] == [history.id]
    by_participant, _ = await seasons.replacement_history(participant_id=participant.id)
    assert [item.id for item in by_participant] == [history.id]
    audit = AuditRepository(database)
    records, _ = await audit.list_for_entity("participant", participant.id, page=1, per_page=20)
    assert records[0].action == "club_replaced"
    assert records[0].details["old_club_id"] == old_club.id
    assert records[0].details["new_club_id"] == new_club.id

    with pytest.raises(InvalidStateError, match="совпадает с текущим"):
        await seasons.replace_club(
            participant.id,
            new_club.id,
            inherit_points=True,
            inherit_results=True,
            actor_id=ACTOR,
        )
    with pytest.raises(DuplicateError, match="уже участвует"):
        await seasons.replace_club(
            participant.id,
            other_club.id,
            inherit_points=True,
            inherit_results=True,
            actor_id=ACTOR,
        )
    with pytest.raises(NotFoundError):
        await seasons.replace_club(
            participant.id,
            99999,
            inherit_points=True,
            inherit_results=True,
            actor_id=ACTOR,
        )
    # Слот другого клуба не затронут.
    untouched = await seasons.get_participant(other_participant.id)
    assert untouched is not None and untouched.club_id == other_club.id

    # Повторная замена того же слота на прежний клуб работает и пишет вторую запись.
    second = await seasons.replace_club(
        participant.id,
        old_club.id,
        inherit_points=False,
        inherit_results=True,
        actor_id=ACTOR,
    )
    assert second.id == history.id + 1
    final = await seasons.get_participant(participant.id)
    assert final is not None and final.id == participant.id and final.club_id == old_club.id


async def test_withdraw_and_archived_club_restrictions(database: Database) -> None:
    seasons = SeasonRepository(database)
    clubs = ClubRepository(database)
    season = await make_season(seasons)
    club = await clubs.create(full_name="Снимаемый клуб", short_name="СК", actor_id=ACTOR)
    participant = await seasons.add_participant(season.id, club.id, actor_id=ACTOR)

    withdrawn = await seasons.withdraw_participant(participant.id, actor_id=ACTOR)
    assert withdrawn.status == "withdrawn"
    assert withdrawn.withdrawn_at is not None
    with pytest.raises(InvalidStateError, match="уже снят"):
        await seasons.withdraw_participant(participant.id, actor_id=ACTOR)
    # Снятый клуб нельзя заменить (слот не активен).
    replacement = await clubs.create(full_name="Замена", short_name="ЗАМ", actor_id=ACTOR)
    with pytest.raises(InvalidStateError):
        await seasons.replace_club(
            participant.id,
            replacement.id,
            inherit_points=False,
            inherit_results=False,
            actor_id=ACTOR,
        )
    with pytest.raises(NotFoundError):
        await seasons.withdraw_participant(99999, actor_id=ACTOR)


async def test_stadiums_crud_uniqueness_and_delete_protection(database: Database) -> None:
    stadiums = StadiumRepository(database)
    clubs = ClubRepository(database)
    baseline = await stadiums.count()
    assert baseline == 26
    first = await stadiums.create(name="LT Арена", city="Москва", capacity=15000, actor_id=ACTOR)
    assert first.name == "LT Арена" and first.clubs_count == 0
    # Вместимость больше не используется и игнорируется при сохранении.
    assert first.capacity is None
    with pytest.raises(DuplicateError, match="уже существует"):
        await stadiums.create(name="lt арена", actor_id=ACTOR)
    ignored = await stadiums.create(name="Без вместимости", capacity=0, actor_id=ACTOR)
    assert ignored.capacity is None
    await stadiums.delete(ignored.id, actor_id=ACTOR)

    updated = await stadiums.update(
        first.id, name="LT Арена 2", city="Санкт-Петербург", capacity=20000, actor_id=ACTOR
    )
    assert updated.city == "Санкт-Петербург" and updated.capacity is None
    row = await database.fetchone("SELECT capacity FROM stadiums WHERE id = ?", (first.id,))
    assert row is not None and row["capacity"] is None
    audit = AuditRepository(database)
    records, _ = await audit.list_for_entity("stadium", first.id, page=1, per_page=20)
    assert records and all("capacity" not in item.details for item in records)
    with pytest.raises(NotFoundError):
        await stadiums.update(9999, name="X", actor_id=ACTOR)

    await clubs.create(
        full_name="Клуб со стадионом", short_name="КС", stadium_id=first.id, actor_id=ACTOR
    )
    reloaded = await stadiums.get(first.id)
    assert reloaded is not None and reloaded.clubs_count == 1
    with pytest.raises(InvalidStateError, match="используют клубов: 1"):
        await stadiums.delete(first.id, actor_id=ACTOR)

    second = await stadiums.create(name="Запасной", capacity=None, actor_id=ACTOR)
    await stadiums.delete(second.id, actor_id=ACTOR)
    assert await stadiums.get(second.id) is None
    with pytest.raises(NotFoundError):
        await stadiums.delete(second.id, actor_id=ACTOR)

    for index in range(6):
        await stadiums.create(name=f"Стадион {index}", actor_id=ACTOR)
    expected_total = baseline + 1 + 6
    items, total = await stadiums.list_page(page=2, per_page=5)
    assert total == expected_total == 33
    assert len(items) == 5
    assert len(await stadiums.list_all()) == expected_total


async def test_emoji_library_crud_and_reuse(database: Database) -> None:
    emojis = EmojiRepository(database)
    clubs = ClubRepository(database)
    first = await emojis.create(
        custom_emoji_id="5368324170671202286",
        name="Золотой мяч",
        role="награда",
        fallback_char="⚽",
        actor_id=ACTOR,
    )
    second = await emojis.create(
        custom_emoji_id=1234567890,  # type: ignore[arg-type]
        name="Кубок",
        role="трофей",
        actor_id=ACTOR,
    )
    assert first.custom_emoji_id == "5368324170671202286"
    assert second.custom_emoji_id == "1234567890"
    assert first.created_by == ACTOR

    with pytest.raises(DuplicateError, match="уже есть в библиотеке"):
        await emojis.create(custom_emoji_id="5368324170671202286", name="Другое", actor_id=ACTOR)
    with pytest.raises(DuplicateError, match="названием"):
        await emojis.create(custom_emoji_id="999", name="золотой мяч", actor_id=ACTOR)
    with pytest.raises(LeagueDataError):
        await emojis.create(custom_emoji_id="abc", name="Плохой ID", actor_id=ACTOR)
    with pytest.raises(NotFoundError):
        await emojis.update(9999, name="X", actor_id=ACTOR)

    updated = await emojis.update(first.id, name="Мяч лиги", role="эмблема", actor_id=ACTOR)
    assert (updated.name, updated.role) == ("Мяч лиги", "эмблема")
    with pytest.raises(DuplicateError, match="названием"):
        await emojis.update(second.id, name="мяч лиги", actor_id=ACTOR)

    club_a = await clubs.create(
        full_name="Клуб А", short_name="А", emoji_library_id=first.id, actor_id=ACTOR
    )
    club_b = await clubs.create(
        full_name="Клуб Б", short_name="Б", emoji_library_id=first.id, actor_id=ACTOR
    )
    assert club_a.premium_emoji_id == club_b.premium_emoji_id == "5368324170671202286"
    reloaded = await emojis.get(first.id)
    assert reloaded is not None and reloaded.clubs_count == 2

    with pytest.raises(NotFoundError):
        await clubs.create(
            full_name="Клуб В", short_name="В", emoji_library_id=9999, actor_id=ACTOR
        )

    used = await emojis.delete(first.id, actor_id=ACTOR)
    assert used == 2
    assert await emojis.get(first.id) is None
    club_a_after = await clubs.get(club_a.id)
    assert club_a_after is not None
    # ID Premium-эмодзи в клубе сохранился, ссылка на библиотеку обнулилась.
    assert club_a_after.premium_emoji_id == "5368324170671202286"
    assert club_a_after.emoji_library_id is None

    for index in range(5):
        await emojis.create(
            custom_emoji_id=str(700000 + index), name=f"Эмодзи {index}", actor_id=ACTOR
        )
    page, total = await emojis.list_page(page=2, per_page=3)
    assert total == 6
    assert len(page) == 3


async def test_audit_recent_and_pagination(database: Database) -> None:
    audit = AuditRepository(database)
    for index in range(7):
        await audit.log(
            actor_id=ACTOR,
            action="test_action",
            entity_type="test",
            entity_id=index,
            season_id=1 if index < 5 else None,
            summary=f"Действие {index}",
            details={"index": index},
        )
    page1, total = await audit.list_recent(page=1, per_page=5)
    page2, _ = await audit.list_recent(page=2, per_page=5)
    assert total == 7
    assert len(page1) == 5 and len(page2) == 2
    assert page1[0].summary == "Действие 6"
    assert page1[0].details == {"index": 6}
    season_records, season_total = await audit.list_for_season(1, page=1, per_page=10)
    assert season_total == 5
    assert len(season_records) == 5


async def test_copied_from_and_audit_details(database: Database) -> None:
    seasons = SeasonRepository(database)
    first = await make_season(seasons)
    second = await seasons.create(
        name="Сезон 2",
        number=2,
        start_date=date(2028, 1, 2),
        settings=first.settings,
        created_by=ACTOR,
        copied_from_season_id=first.id,
    )
    assert second.copied_from_season_id == first.id
    with pytest.raises(NotFoundError):
        await seasons.create(
            name="Сезон 3",
            number=3,
            start_date=date(2029, 1, 2),
            settings=first.settings,
            created_by=ACTOR,
            copied_from_season_id=99999,
        )
    audit = AuditRepository(database)
    records, _ = await audit.list_for_entity("season", second.id, page=1, per_page=10)
    assert records[0].action == "season_created"
    assert records[0].details["copied_from_season_id"] == first.id
    assert records[0].details["settings"]["clubs_count"] == 10


# --- Phase 03.1: каталог, поиск, эмблемы и массовый выбор участников --------


async def test_catalog_search_filters_countries_and_badges(database: Database) -> None:
    clubs = ClubRepository(database)
    all_clubs = await clubs.list_all()
    assert len(all_clubs) == 27
    assert [club.full_name.casefold() for club in all_clubs] == sorted(
        club.full_name.casefold() for club in all_clubs
    )

    arsenal = next(club for club in all_clubs if club.full_name == "Арсенал")
    assert arsenal.country_code == "GB-ENG"
    assert arsenal.country == "Англия"
    assert arsenal.badge == "🏴󠁧󠁢󠁥󠁮󠁧󠁿"
    assert arsenal.stadium_name == "Эмирейтс Стэдиум"
    assert arsenal.emoji_name is None

    by_query = await clubs.search_all(query="арсен")
    assert [club.full_name for club in by_query] == ["Арсенал"]
    # Поиск подстрокой по всем названиям, сокращениям и алиасам.
    by_substring = await clubs.search_all(query="арс")
    assert [club.full_name for club in by_substring] == [
        "Арсенал",
        "Барселона",
        "Марсель",
    ]
    by_short = await clubs.search_all(query="мю")
    assert [club.full_name for club in by_short] == ["Бавария", "Манчестер Юнайтед"]
    by_alias = await clubs.search_all(query="сливочные")
    assert [club.full_name for club in by_alias] == ["Реал Мадрид"]
    by_partial = await clubs.search_all(query="манчестер")
    assert [club.full_name for club in by_partial] == [
        "Манчестер Сити",
        "Манчестер Юнайтед",
    ]

    spain = await clubs.search_all(country="ES")
    assert [club.full_name for club in spain] == [
        "Атлетик Бильбао",
        "Атлетико Мадрид",
        "Барселона",
        "Валенсия",
        "Реал Бетис",
        "Реал Мадрид",
        "Севилья",
    ]
    spain_by_name = await clubs.search_all(country="Испания")
    assert [club.id for club in spain_by_name] == [club.id for club in spain]
    combo = await clubs.search_all(query="реал", country="ES")
    assert [club.full_name for club in combo] == ["Реал Бетис", "Реал Мадрид"]

    countries = await clubs.countries()
    counts = {key: count for key, _label, count in countries}
    assert counts == {"DE": 5, "ES": 7, "FR": 3, "GB-ENG": 6, "IT": 5, "MC": 1}
    labels = {key: label for key, label, _count in countries}
    assert labels["GB-ENG"] == "🏴󠁧󠁢󠁥󠁮󠁧󠁿 Англия"
    assert labels["ES"] == "🇪🇸 Испания"
    assert [label for _key, label, _count in countries] == sorted(
        (label for _key, label, _count in countries),
        key=lambda value: " ".join(value.split()).casefold(),
    )

    # Клуб без страны попадает в отдельную группу, резервный значок — щит.
    orphan = await clubs.create(
        full_name="Клуб без страны", short_name="БС", actor_id=ACTOR
    )
    assert orphan.badge == "🛡"
    countries_with_orphan = await clubs.countries()
    assert ("__none__", "🌐 Без страны", 1) in countries_with_orphan
    without_country = await clubs.search_all(country="__none__")
    assert [club.id for club in without_country] == [orphan.id]

    # Страна может быть задана кодом или названием при сохранении.
    by_code = await clubs.create(
        full_name="Клуб по коду",
        short_name="КОД",
        country_code="de",
        actor_id=ACTOR,
    )
    assert by_code.country_code == "DE"
    assert by_code.country == "Германия"
    by_name = await clubs.create(
        full_name="Клуб по названию",
        short_name="НАЗ",
        country="Италия",
        actor_id=ACTOR,
    )
    assert by_name.country_code == "IT"
    assert by_name.badge == "🇮🇹"

    # Поиск с пагинацией.
    page1, total = await clubs.search_page(query="а", page=1, per_page=5)
    assert total >= 10 and len(page1) == 5
    page2, _ = await clubs.search_page(query="а", page=2, per_page=5)
    assert {club.id for club in page1}.isdisjoint({club.id for club in page2})

    # Фильтр «без эмблемы» и связь с библиотекой.
    assert await clubs.without_premium_emoji_count() == 30
    bayern = next(club for club in all_clubs if club.full_name == "Бавария")
    emojis = EmojiRepository(database)
    logo = await emojis.create(
        custom_emoji_id="5368324170671202286",
        name="Логотип Баварии",
        actor_id=ACTOR,
    )
    assigned = await clubs.assign_premium_emoji(
        bayern.id, logo.custom_emoji_id, actor_id=ACTOR
    )
    assert assigned.emoji_library_id == logo.id
    assert assigned.emoji_name == "Логотип Баварии"
    assert await clubs.without_premium_emoji_count() == 29
    without_emoji = await clubs.search_all(without_emoji=True)
    assert len(without_emoji) == 29
    assert bayern.id not in {club.id for club in without_emoji}
    with_emoji = await clubs.search_all(without_emoji=False)
    assert len(with_emoji) == 30
    combined = await clubs.search_all(query="бавария", without_emoji=True)
    assert combined == []
    page, total = await clubs.search_page(
        country="DE", without_emoji=True, page=1, per_page=2
    )
    # 5 клубов Германии из каталога + «Клуб по коду» (DE) − Бавария с эмблемой.
    assert total == 5 and len(page) == 2


async def test_emoji_assignment_clear_and_future_match_sync(database: Database) -> None:
    clubs = ClubRepository(database)
    seasons = SeasonRepository(database)
    emojis = EmojiRepository(database)
    schedule = ScheduleRepository(database)
    audit = AuditRepository(database)

    all_clubs = await clubs.list_all()
    arsenal = next(club for club in all_clubs if club.full_name == "Арсенал")
    chelsea = next(club for club in all_clubs if club.full_name == "Челси")
    liverpool = next(club for club in all_clubs if club.full_name == "Ливерпуль")
    assert arsenal.premium_emoji_id is None
    assert arsenal.badge == "🏴󠁧󠁢󠁥󠁮󠁧󠁿"

    settings = SeasonSettings(
        clubs_count=2,
        regular_rounds=2,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1),),
    )
    season = await make_season(seasons, settings=settings)
    await seasons.add_participants(season.id, [arsenal.id, chelsea.id], actor_id=ACTOR)
    await seasons.activate(season.id, actor_id=ACTOR)
    await schedule.generate_regular(season.id, actor_id=ACTOR)
    rows = await database.fetchall("SELECT * FROM schedule_matches ORDER BY id")
    assert rows
    arsenal_rows = [
        row
        for row in rows
        if arsenal.id in (row["home_club_id"], row["away_club_id"])
    ]
    assert len(arsenal_rows) >= 2
    # Один матч с участием Арсенала завершаем — он не должен обновляться.
    finished_id = arsenal_rows[0]["id"]
    await database.execute(
        "UPDATE schedule_matches SET status = 'finished' WHERE id = ?",
        (finished_id,),
    )

    logo = await emojis.create(
        custom_emoji_id="5368324170671202286",
        name="Эмблема Арсенала",
        role="эмблема",
        actor_id=ACTOR,
    )
    assigned = await clubs.assign_premium_emoji(
        arsenal.id, logo.custom_emoji_id, actor_id=ACTOR
    )
    assert assigned.premium_emoji_id == logo.custom_emoji_id
    assert assigned.emoji_library_id == logo.id
    assert assigned.emoji_name == "Эмблема Арсенала"
    assert assigned.badge == "🏴󠁧󠁢󠁥󠁮󠁧󠁿"

    for row in await database.fetchall("SELECT * FROM schedule_matches ORDER BY id"):
        is_home = row["home_club_id"] == arsenal.id
        is_away = row["away_club_id"] == arsenal.id
        if row["id"] == finished_id:
            assert row["home_premium_emoji_id"] is None
            assert row["away_premium_emoji_id"] is None
            continue
        if is_home:
            assert row["home_premium_emoji_id"] == logo.custom_emoji_id
        elif row["home_club_id"] == chelsea.id:
            assert row["home_premium_emoji_id"] is None
        if is_away:
            assert row["away_premium_emoji_id"] == logo.custom_emoji_id
        elif row["away_club_id"] == chelsea.id:
            assert row["away_premium_emoji_id"] is None

    records, _ = await audit.list_for_entity("club", arsenal.id, page=1, per_page=20)
    assigned_record = next(
        item for item in records if item.action == "club_emoji_assigned"
    )
    assert assigned_record.details["premium_emoji_id"] == logo.custom_emoji_id
    assert assigned_record.details["emoji_library_id"] == logo.id
    assert assigned_record.details["schedule_matches_updated"] >= 1

    with pytest.raises(InvalidStateError, match="уже назначена"):
        await clubs.assign_premium_emoji(
            arsenal.id, logo.custom_emoji_id, actor_id=ACTOR
        )

    # Эмблема вне библиотеки: сохраняется только ID и резервный флаг.
    outside = await clubs.assign_premium_emoji(
        liverpool.id, "999888777666555444", actor_id=ACTOR
    )
    assert outside.premium_emoji_id == "999888777666555444"
    assert outside.emoji_library_id is None
    assert outside.emoji_name is None
    assert outside.badge == "🏴󠁧󠁢󠁥󠁮󠁧󠁿"

    # Снятие эмблемы: возвращается резервный флаг, будущие матчи обновляются.
    cleared = await clubs.clear_premium_emoji(arsenal.id, actor_id=ACTOR)
    assert cleared.premium_emoji_id is None
    assert cleared.emoji_library_id is None
    assert cleared.emoji_name is None
    assert cleared.badge == "🏴󠁧󠁢󠁥󠁮󠁧󠁿"
    for row in await database.fetchall("SELECT * FROM schedule_matches ORDER BY id"):
        assert row["home_premium_emoji_id"] is None
        assert row["away_premium_emoji_id"] is None
    records, _ = await audit.list_for_entity("club", arsenal.id, page=1, per_page=20)
    assert any(item.action == "club_emoji_removed" for item in records)
    with pytest.raises(InvalidStateError, match="нет Premium-эмблемы"):
        await clubs.clear_premium_emoji(arsenal.id, actor_id=ACTOR)

    with pytest.raises(LeagueDataError):
        await clubs.assign_premium_emoji(arsenal.id, "abc", actor_id=ACTOR)
    with pytest.raises(NotFoundError):
        await clubs.assign_premium_emoji(99999, logo.custom_emoji_id, actor_id=ACTOR)
    with pytest.raises(NotFoundError):
        await clubs.clear_premium_emoji(99999, actor_id=ACTOR)


async def test_add_participants_mass_selection_duplicates_limit_archive_and_rollback(
    database: Database,
) -> None:
    seasons = SeasonRepository(database)
    clubs = ClubRepository(database)
    audit = AuditRepository(database)
    settings = SeasonSettings(
        clubs_count=4,
        regular_rounds=1,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1),),
    )
    season = await make_season(seasons, settings=settings)
    all_clubs = await clubs.list_all()
    first, second, third, fourth, fifth, sixth = all_clubs[:6]

    created = await seasons.add_participants(
        season.id, [first.id, second.id, second.id, first.id], actor_id=ACTOR
    )
    assert [item.club_id for item in created] == [first.id, second.id]
    assert [item.id for item in created] == [1, 2]
    assert all(item.status == "active" for item in created)
    assert created[0].club_country_code == first.country_code
    assert created[0].club_country == first.country
    assert created[0].badge == first.badge
    reloaded = await seasons.get(season.id)
    assert reloaded is not None and reloaded.active_participants_count == 2
    reloaded = await seasons.get(season.id)
    assert reloaded is not None and reloaded.participants_count == 2
    records, _ = await audit.list_for_season(season.id, page=1, per_page=50)
    added_actions = [item for item in records if item.action == "participant_added"]
    assert len(added_actions) == 2
    assert {item.details["batch_size"] for item in added_actions} == {2}

    # Один дубликат в пакете откатывает весь пакет.
    with pytest.raises(DuplicateError, match="уже участвует"):
        await seasons.add_participants(
            season.id, [third.id, first.id, fourth.id], actor_id=ACTOR
        )
    participants, total = await seasons.list_participants(season.id, page=1, per_page=50)
    assert total == 2 and [item.club_id for item in participants] == [first.id, second.id]

    # Лимит: при 2 активных и лимите 4 пакет из 3 клубов отклоняется целиком.
    with pytest.raises(InvalidStateError, match="свободных слотов 2"):
        await seasons.add_participants(
            season.id, [third.id, fourth.id, fifth.id], actor_id=ACTOR
        )
    participants, total = await seasons.list_participants(season.id, page=1, per_page=50)
    assert total == 2

    added = await seasons.add_participants(
        season.id, [third.id, fourth.id], actor_id=ACTOR
    )
    assert [item.club_id for item in added] == [third.id, fourth.id]
    reloaded = await seasons.get(season.id)
    assert reloaded is not None and reloaded.active_participants_count == 4

    with pytest.raises(InvalidStateError, match="свободных слотов 0"):
        await seasons.add_participants(season.id, [fifth.id], actor_id=ACTOR)

    # Пустой список, некорректные и несуществующие ID.
    with pytest.raises(LeagueDataError, match="Не выбрано"):
        await seasons.add_participants(season.id, [], actor_id=ACTOR)
    with pytest.raises(LeagueDataError):
        await seasons.add_participants(season.id, [0], actor_id=ACTOR)
    with pytest.raises(LeagueDataError):
        await seasons.add_participants(season.id, ["1"], actor_id=ACTOR)  # type: ignore[list-item]
    with pytest.raises(NotFoundError):
        await seasons.add_participants(season.id, [99999], actor_id=ACTOR)

    # Архивный клуб нельзя добавить; пакет откатывается целиком.
    second_season = await make_season(
        seasons, name="Сезон 2", number=2, settings=settings
    )
    archived = await clubs.create(
        full_name="Архивный клуб", short_name="АРХ", actor_id=ACTOR
    )
    await database.execute(
        "UPDATE clubs SET is_archived = 1 WHERE id = ?", (archived.id,)
    )
    with pytest.raises(InvalidStateError, match="в архиве"):
        await seasons.add_participants(
            second_season.id, [fifth.id, archived.id], actor_id=ACTOR
        )
    reloaded = await seasons.get(second_season.id)
    assert reloaded is not None and reloaded.participants_count == 0

    # Снятый клуб заблокирован от повторного добавления, но освобождает слот.
    added_fifth = await seasons.add_participants(
        second_season.id, [fifth.id], actor_id=ACTOR
    )
    await seasons.withdraw_participant(added_fifth[0].id, actor_id=ACTOR)
    with pytest.raises(DuplicateError, match="уже участвует"):
        await seasons.add_participants(second_season.id, [fifth.id], actor_id=ACTOR)
    added_sixth = await seasons.add_participants(
        second_season.id, [sixth.id], actor_id=ACTOR
    )
    assert [item.club_id for item in added_sixth] == [sixth.id]
    reloaded = await seasons.get(second_season.id)
    assert reloaded is not None
    assert reloaded.participants_count == 2
    assert reloaded.active_participants_count == 1

    # В активном сезоне добавление запрещено (в том числе одиночное).
    small_settings = SeasonSettings(
        clubs_count=2,
        regular_rounds=1,
        playoff_teams=2,
        playoff_stages=(PlayoffStage(code="final", title="Финал", matches=1),),
    )
    active_season = await make_season(
        seasons, name="Активный сезон", number=3, settings=small_settings
    )
    await seasons.add_participants(
        active_season.id, [first.id, second.id], actor_id=ACTOR
    )
    await seasons.activate(active_season.id, actor_id=ACTOR)
    with pytest.raises(InvalidStateError, match="черновик"):
        await seasons.add_participant(active_season.id, fifth.id, actor_id=ACTOR)
    reloaded = await seasons.get(active_season.id)
    assert reloaded is not None and reloaded.participants_count == 2
    with pytest.raises(NotFoundError):
        await seasons.add_participant(99999, first.id, actor_id=ACTOR)
