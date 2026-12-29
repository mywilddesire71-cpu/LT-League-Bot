"""Интеграционные тесты репозитория Phase 04 на настоящем SQLite."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from database.db import Database
from database.league_repositories import (
    ClubRepository,
    InvalidStateError,
    LeagueDataError,
    NotFoundError,
    SeasonRepository,
)
from database.results_records import MatchFacts
from database.results_repositories import ResultsRepository
from database.schedule_repositories import ScheduleRepository
from services.league_models import PlayoffStage, default_season_settings
from services.result_models import (
    KIND_CANCELLED,
    KIND_NORMAL,
    KIND_TECH_AWAY_LOSS,
    KIND_TECH_HOME_LOSS,
    SIDE_AWAY,
    SIDE_HOME,
    SOURCE_MANUAL,
    SOURCE_OCR,
    DraftPayload,
    PlayerDraft,
    SubstitutionDraft,
    new_draft_payload,
)
from services.results_logic import ResultDraftError
from services.standings import DEFAULT_CRITERIA, StandingsError
from tests.fakes import ADMIN_ID
from tests.test_schedule_repositories import make_standard_season

ACTOR = ADMIN_ID


def four_club_settings():
    """Настройки сезона на 4 клуба (иначе активация требует 10 участников)."""
    return replace(
        default_season_settings(),
        clubs_count=4,
        playoff_teams=4,
        playoff_stages=(
            PlayoffStage(code="semifinal", title="Полуфинал", matches=2, byes=0),
            PlayoffStage(code="final", title="Финал", matches=1, byes=0),
        ),
    )


async def make_four_club_season(database: Database, **kwargs):
    return await make_standard_season(
        database, settings=four_club_settings(), clubs=4, **kwargs
    )


def make_payload(
    facts: MatchFacts,
    home_score: int = 2,
    away_score: int = 1,
    *,
    home_nick: str = "HomeStar",
    away_nick: str = "AwayStar",
) -> DraftPayload:
    """Черновик с двумя таймами, игроками, статистикой и заменой."""
    payload = new_draft_payload(
        facts.match_id,
        home_label=facts.home_label,
        away_label=facts.away_label,
        home_score=home_score,
        away_score=away_score,
    )
    first_home = max(0, home_score - 1)
    second_home = home_score - first_home
    payload.halves[0].home_score = first_home
    payload.halves[0].away_score = 0
    payload.halves[0].left_side = SIDE_HOME
    payload.halves[0].left_abbreviation = "HOME"
    payload.halves[0].right_abbreviation = "AWAY"
    payload.halves[1].home_score = second_home
    payload.halves[1].away_score = away_score
    # Во втором тайме команды меняются сторонами.
    payload.halves[1].left_side = SIDE_AWAY
    payload.halves[1].left_abbreviation = "AWAY"
    payload.halves[1].right_abbreviation = "HOME"
    payload.players = [
        PlayerDraft(
            "p1",
            home_nick,
            SIDE_HOME,
            "НАП",
            goals=home_score,
            assists=1,
            saves=0,
            halves=(1, 2),
            half_stats={
                "1": {"goals": first_home, "assists": 1, "saves": 0},
                "2": {"goals": second_home, "assists": 0, "saves": 0},
            },
            position_by_half={"1": "ЦП", "2": "НАП"},
            source_side="left",
            confidence=0.95,
            note="ocr",
        ),
        PlayerDraft(
            "p2",
            away_nick,
            SIDE_AWAY,
            "ГК",
            goals=away_score,
            assists=0,
            saves=4,
            halves=(1, 2),
            half_stats={
                "1": {"goals": 0, "assists": 0, "saves": 2},
                "2": {"goals": away_score, "assists": 0, "saves": 2},
            },
            source_side="right",
            confidence=0.8,
            note="ocr",
        ),
    ]
    for half in (1, 2):
        home_stat = payload.team_stat(half, SIDE_HOME)
        home_stat.possession = 55.0
        home_stat.shots = 10
        home_stat.shots_on_target = 5
        home_stat.mvp_name = home_nick
        away_stat = payload.team_stat(half, SIDE_AWAY)
        away_stat.possession = 45.0
        away_stat.shots = 8
        away_stat.shots_on_target = 3
    payload.substitutions.append(
        SubstitutionDraft(SIDE_HOME, 2, "OldPlayer", "NewPlayer", "НАП")
    )
    return payload


def make_ocr_meta(half: int = 1) -> dict:
    return {
        "half": half,
        "source_kind": "photo",
        "file_id": f"file-{half}",
        "file_unique_id": f"uniq-{half}",
        "file_name": f"half{half}.png",
        "mime_type": "image/png",
        "file_size": 12345,
        "engine": "fake_ocr",
        "duration_ms": 42,
        "raw": {"text": "MIL 2:1 PAR", "width": 1200, "height": 800},
        "parsed": {"left_score": 2, "right_score": 1},
    }


async def first_match(repo: ResultsRepository, season_id: int) -> MatchFacts:
    facts = await repo.season_facts(season_id)
    assert facts
    return facts[0]


# --- Черновики -----------------------------------------------------------------


async def test_draft_survives_reconnect_and_increments_revision(
    database: Database, tmp_path: Path
) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await first_match(repo, season.id)
    payload = make_payload(facts)

    # Подтверждаем другой матч, чтобы ссылка на редактируемый результат была валидной.
    all_facts = await repo.season_facts(season.id)
    other_facts = all_facts[1]
    other_record, _ = await repo.confirm_result(
        match_id=other_facts.match_id, payload=make_payload(other_facts), actor_id=ACTOR
    )

    created = await repo.save_draft(
        match_id=facts.match_id, season_id=season.id, payload=payload, created_by=ACTOR
    )
    assert created.id > 0
    assert created.match_id == facts.match_id
    assert created.season_id == season.id
    assert created.source == SOURCE_MANUAL
    assert created.revision == 1
    assert created.created_by == ACTOR
    assert created.edit_result_id is None
    assert created.payload["home_label"] == facts.home_label
    assert created.payload["match_id"] == facts.match_id

    # «Перезапуск»: закрываем соединение и открываем новую БД/репозиторий на том же файле.
    db_path = database.path
    await database.close()
    reopened = Database(db_path)
    await reopened.connect()
    try:
        repo2 = ResultsRepository(reopened)
        loaded = await repo2.get_draft(facts.match_id)
        assert loaded is not None
        assert loaded.id == created.id
        assert loaded.revision == 1
        restored = DraftPayload.from_dict(loaded.payload)
        assert restored.total_score() == (2, 1)
        assert [item.nickname for item in restored.players] == ["HomeStar", "AwayStar"]

        payload.halves[0].home_score = 2
        payload.halves[1].home_score = 0
        payload.halves[1].away_score = 1
        updated = await repo2.save_draft(
            match_id=facts.match_id,
            season_id=season.id,
            source=SOURCE_OCR,
            payload=payload,
            created_by=ACTOR,
            edit_result_id=other_record.id,
        )
        assert updated.id == created.id
        assert updated.revision == 2
        assert updated.source == SOURCE_OCR
        assert updated.edit_result_id == other_record.id
        assert await repo2.draft_revisions(season.id) == {facts.match_id: 2}
        # Повторное сохранение без edit_result_id не сбрасывает прежний идентификатор.
        again = await repo2.save_draft(
            match_id=facts.match_id, payload=payload.to_dict(), created_by=ACTOR + 1
        )
        assert again.revision == 3
        assert again.edit_result_id == other_record.id
        assert (await repo2.get_draft_by_id(created.id)).revision == 3  # type: ignore[union-attr]
        assert await repo2.delete_draft(facts.match_id) is True
        assert await repo2.get_draft(facts.match_id) is None
        assert await repo2.delete_draft(facts.match_id) is False
        assert await repo2.draft_revisions(season.id) == {}
    finally:
        await reopened.close()


async def test_save_draft_validates_match_season_source_and_not_found(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await first_match(repo, season.id)
    payload = make_payload(facts)
    with pytest.raises(NotFoundError, match="Матч #999999 не найден"):
        await repo.save_draft(match_id=999999, payload=payload, created_by=ACTOR)
    with pytest.raises(LeagueDataError, match="другому сезону"):
        await repo.save_draft(
            match_id=facts.match_id, season_id=999999, payload=payload, created_by=ACTOR
        )
    with pytest.raises(LeagueDataError, match="Неизвестный источник черновика"):
        await repo.save_draft(
            match_id=facts.match_id, source="telepathy", payload=payload, created_by=ACTOR
        )
    assert await repo.get_draft(facts.match_id) is None
    # Без явного сезона берётся сезон матча.
    record = await repo.save_draft(match_id=facts.match_id, payload=payload.to_dict(), created_by=ACTOR)
    assert record.season_id == season.id


async def test_draft_ocr_upsert_and_delete(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await first_match(repo, season.id)
    draft = await repo.save_draft(
        match_id=facts.match_id, payload=make_payload(facts), created_by=ACTOR
    )
    with pytest.raises(NotFoundError, match="Черновик не найден"):
        await repo.save_draft_ocr(999999, 1, source_kind="photo")
    with pytest.raises(LeagueDataError, match="Тайм должен быть 1 или 2"):
        await repo.save_draft_ocr(draft.id, 3, source_kind="photo")
    with pytest.raises(LeagueDataError, match="photo или document"):
        await repo.save_draft_ocr(draft.id, 1, source_kind="video")

    await repo.save_draft_ocr(
        draft.id,
        1,
        source_kind="photo",
        file_id="f1",
        file_name="first.png",
        engine="fake",
        duration_ms=12,
        raw={"text": "raw1"},
        parsed={"left_score": 1},
    )
    await repo.save_draft_ocr(
        draft.id,
        2,
        source_kind="document",
        file_id="f2",
        file_size=-5,
        duration_ms=-1,
        parsed={"left_score": 2},
    )
    rows = await repo.draft_ocr(draft.id)
    assert [(row.half, row.source_kind) for row in rows] == [(1, "photo"), (2, "document")]
    assert rows[0].file_id == "f1" and rows[0].raw == {"text": "raw1"}
    assert rows[0].parsed == {"left_score": 1}
    assert rows[1].file_size == 0 and rows[1].duration_ms == 0
    assert rows[0].created_at is not None

    # Повторная загрузка того же тайма заменяет запись, а не дублирует её.
    await repo.save_draft_ocr(
        draft.id, 1, source_kind="document", file_id="f1-new", parsed={"left_score": 3}
    )
    rows = await repo.draft_ocr(draft.id)
    assert len(rows) == 2
    assert rows[0].source_kind == "document"
    assert rows[0].file_id == "f1-new"
    assert rows[0].parsed == {"left_score": 3}

    await repo.delete_draft_ocr(draft.id, 1)
    assert [row.half for row in await repo.draft_ocr(draft.id)] == [2]
    await repo.delete_draft_ocr(draft.id)
    assert await repo.draft_ocr(draft.id) == []
    # Удаление черновика каскадно удаляет его OCR-записи.
    await repo.save_draft_ocr(draft.id, 1, source_kind="photo")
    await repo.delete_draft(facts.match_id)
    assert await repo.draft_ocr(draft.id) == []


# --- Подтверждение обычного результата ----------------------------------------


async def test_confirm_result_writes_children_ocr_history_and_removes_draft(
    database: Database,
) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await first_match(repo, season.id)
    payload = make_payload(facts, 3, 1)
    draft = await repo.save_draft(
        match_id=facts.match_id, source=SOURCE_OCR, payload=payload, created_by=ACTOR
    )
    await repo.save_draft_ocr(draft.id, 1, source_kind="photo", file_id="f1")
    ocr_meta = [make_ocr_meta(1), make_ocr_meta(2)]

    record, warnings = await repo.confirm_result(
        match_id=facts.match_id,
        payload=payload,
        source=SOURCE_OCR,
        actor_id=ACTOR,
        ocr_meta=ocr_meta,
    )
    assert warnings == []
    assert record.id > 0
    assert record.match_id == facts.match_id
    assert record.season_id == season.id
    assert record.kind == KIND_NORMAL
    assert record.source == SOURCE_OCR
    assert (record.home_score, record.away_score) == (3, 1)
    assert record.home_participant_id == facts.home_participant_id
    assert record.away_participant_id == facts.away_participant_id
    assert record.home_club_id == facts.home_club_id
    assert record.away_club_id == facts.away_club_id
    assert record.has_ocr is True
    assert record.confirmed_by == ACTOR
    assert record.confirmed_at.tzinfo is not None

    # Матч переведён в «завершён», черновик и его OCR удалены.
    match = await ScheduleRepository(database).get_match(facts.match_id)
    assert match is not None and match.status == "finished"
    assert await repo.get_draft(facts.match_id) is None
    assert await repo.draft_ocr(draft.id) == []

    bundle = await repo.get_bundle(record.id)
    assert bundle is not None
    assert [(h.half, h.home_score, h.away_score, h.left_side) for h in bundle.halves] == [
        (1, 2, 0, SIDE_HOME),
        (2, 1, 1, SIDE_AWAY),
    ]
    assert bundle.halves[0].left_abbreviation == "HOME"
    assert bundle.team_stat(1, SIDE_HOME) is not None
    stat = bundle.team_stat(1, SIDE_HOME)
    assert (stat.possession, stat.shots, stat.shots_on_target, stat.mvp_name) == (
        55.0,
        10,
        5,
        "HomeStar",
    )
    assert bundle.team_stat(2, SIDE_AWAY).shots == 8
    assert len(bundle.team_stats) == 4
    assert [item.nickname for item in bundle.players_for(SIDE_HOME)] == ["HomeStar"]
    assert [item.nickname for item in bundle.players_for(SIDE_AWAY)] == ["AwayStar"]
    home = bundle.players[0]
    assert (home.player_key, home.position, home.goals, home.assists, home.saves, home.sort_order) == (
        "p1",
        "НАП",
        3,
        1,
        0,
        0,
    )
    assert len(bundle.player_halves) == 4
    first_half = next(
        item for item in bundle.player_halves if item.player_key == "p1" and item.half == 1
    )
    assert (first_half.nickname, first_half.team_side, first_half.source_side) == (
        "HomeStar",
        SIDE_HOME,
        "left",
    )
    assert (first_half.goals, first_half.assists, first_half.saves) == (2, 1, 0)
    assert first_half.confidence == 0.95
    # Составы: у HomeStar две позиции по таймам (ЦП в 1-м, НАП во 2-м).
    lineups = sorted(
        (item for item in bundle.lineups if item.player_key == "p1"),
        key=lambda item: item.half_from,
    )
    assert [(item.position, item.half_from, item.half_to, item.starting) for item in lineups] == [
        ("ЦП", 1, 1, True),
        ("НАП", 2, 2, False),
    ]
    assert len(bundle.substitutions) == 1
    assert bundle.substitutions[0].team_side == SIDE_HOME
    assert (bundle.substitutions[0].player_out, bundle.substitutions[0].player_in) == (
        "OldPlayer",
        "NewPlayer",
    )
    assert [item.half for item in bundle.ocr] == [1, 2]
    assert bundle.ocr[0].engine == "fake_ocr"
    assert bundle.ocr[0].file_id == "file-1"
    assert bundle.ocr[0].raw["text"] == "MIL 2:1 PAR"
    assert bundle.ocr[1].parsed == {"left_score": 2, "right_score": 1}
    assert await repo.result_ocr(record.id) == list(bundle.ocr)
    assert await repo.get_result_by_match(facts.match_id) == record
    assert await repo.get_bundle_by_match(facts.match_id) == bundle
    assert await repo.list_results(season.id) == [record]
    assert await repo.get_bundle(999999) is None
    assert await repo.get_bundle_by_match(999999) is None

    history = await repo.history(season.id)
    assert len(history) == 1
    entry = history[0]
    assert entry.action == "confirmed"
    assert entry.result_id == record.id
    assert entry.match_id == facts.match_id
    assert entry.actor_id == ACTOR
    assert entry.before == {"match_status": "scheduled"}
    assert entry.after["home_score"] == 3 and entry.after["away_score"] == 1
    assert entry.after["match_status"] == "finished" and entry.after["kind"] == KIND_NORMAL
    assert "3:1" in entry.summary
    assert await repo.history_by_match(facts.match_id, limit=5) == history
    assert await repo.history(999999) == []

    audit = await database.fetchone(
        "SELECT * FROM audit_log WHERE action = 'match_result_confirmed' AND entity_id = ?",
        (record.id,),
    )
    assert audit is not None
    assert audit["entity_type"] == "match_result"
    assert audit["season_id"] == season.id


async def test_confirm_result_is_protected_from_repeat_and_bad_input(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await first_match(repo, season.id)
    payload = make_payload(facts)

    with pytest.raises(ResultDraftError, match="Нет данных черновика"):
        await repo.confirm_result(match_id=facts.match_id, actor_id=ACTOR)
    with pytest.raises(ResultDraftError, match="Неизвестный тип результата"):
        await repo.confirm_result(match_id=facts.match_id, kind="weird", actor_id=ACTOR)
    with pytest.raises(LeagueDataError, match="Неизвестный источник результата"):
        await repo.confirm_result(
            match_id=facts.match_id, payload=payload, source="telepathy", actor_id=ACTOR
        )
    with pytest.raises(NotFoundError, match="не найден"):
        await repo.confirm_result(match_id=999999, payload=payload, actor_id=ACTOR)

    broken = make_payload(facts)
    broken.halves[0].home_score = -1
    with pytest.raises(ResultDraftError, match="Проверьте данные перед подтверждением"):
        await repo.confirm_result(match_id=facts.match_id, payload=broken, actor_id=ACTOR)
    assert await repo.get_result_by_match(facts.match_id) is None
    match = await ScheduleRepository(database).get_match(facts.match_id)
    assert match is not None and match.status == "scheduled"

    record, _warnings = await repo.confirm_result(
        match_id=facts.match_id, payload=payload, actor_id=ACTOR
    )
    # Повторное подтверждение того же матча (даже с другим счётом) запрещено.
    other = make_payload(facts, 5, 0)
    with pytest.raises(InvalidStateError, match="уже подтверждён"):
        await repo.confirm_result(match_id=facts.match_id, payload=other, actor_id=ACTOR)
    assert await repo.get_result_by_match(facts.match_id) == record
    rows = await database.fetchall(
        "SELECT * FROM match_results WHERE match_id = ?", (facts.match_id,)
    )
    assert len(rows) == 1
    assert await repo.get_result(999999) is None

    # Матч архивной версии расписания подтвердить нельзя.
    second = (await repo.season_facts(season.id))[1]
    await database.execute(
        "UPDATE schedule_versions SET status = 'archived' WHERE id = ?", (facts.version_id,)
    )
    with pytest.raises(InvalidStateError, match="только для матча текущей версии"):
        await repo.confirm_result(match_id=second.match_id, payload=make_payload(second), actor_id=ACTOR)


async def test_confirm_result_without_ocr_meta_keeps_has_ocr_false(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await first_match(repo, season.id)
    record, _warnings = await repo.confirm_result(
        match_id=facts.match_id,
        payload=make_payload(facts),
        source=SOURCE_MANUAL,
        actor_id=ACTOR,
    )
    assert record.has_ocr is False
    assert await repo.result_ocr(record.id) == []
    # OCR-запись с невалидным таймом игнорируется, а не роняет подтверждение.
    # (Проверяем через отдельный матч, чтобы не нарушать уникальность.)
    second = (await repo.season_facts(season.id))[1]
    record2, _ = await repo.confirm_result(
        match_id=second.match_id,
        payload=make_payload(second),
        actor_id=ACTOR,
        ocr_meta=[
            {"half": 0, "source_kind": "photo"},
            {"half": 1, "source_kind": "voice", "file_size": -10, "duration_ms": -5},
        ],
    )
    assert record2.has_ocr is True
    rows = await repo.result_ocr(record2.id)
    assert len(rows) == 1
    assert rows[0].source_kind == "photo"
    assert rows[0].file_size == 0 and rows[0].duration_ms == 0


# --- Техрезультаты -------------------------------------------------------------


async def test_technical_results_have_no_player_stats(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await repo.season_facts(season.id)
    with pytest.raises(ResultDraftError, match="Ожидался технический результат"):
        await repo.set_technical_result(facts[0].match_id, KIND_NORMAL, actor_id=ACTOR)
    with pytest.raises(ResultDraftError, match="Ожидался технический результат"):
        await repo.set_technical_result(facts[0].match_id, "weird", actor_id=ACTOR)

    home_loss, warnings = await repo.set_technical_result(
        facts[0].match_id, KIND_TECH_HOME_LOSS, actor_id=ACTOR, note="  Неявка хозяев  "
    )
    assert warnings == []
    assert (home_loss.kind, home_loss.source) == (KIND_TECH_HOME_LOSS, "technical")
    assert (home_loss.home_score, home_loss.away_score) == (0, 3)
    assert home_loss.has_ocr is False
    bundle = await repo.get_bundle(home_loss.id)
    assert bundle is not None
    assert bundle.halves == () and bundle.players == () and bundle.team_stats == ()
    assert bundle.lineups == () and bundle.substitutions == () and bundle.ocr == ()

    away_loss, _ = await repo.set_technical_result(
        facts[1].match_id, KIND_TECH_AWAY_LOSS, actor_id=ACTOR
    )
    assert (away_loss.kind, away_loss.source) == (KIND_TECH_AWAY_LOSS, "technical")
    assert (away_loss.home_score, away_loss.away_score) == (3, 0)

    cancelled, _ = await repo.set_technical_result(
        facts[2].match_id, KIND_CANCELLED, actor_id=ACTOR
    )
    assert cancelled.kind == KIND_CANCELLED and cancelled.source == "technical"
    assert (cancelled.home_score, cancelled.away_score) == (None, None)

    statuses = {
        item.id: item.status
        for item in await ScheduleRepository(database).list_matches(season.id)
        if item.id in {facts[0].match_id, facts[1].match_id, facts[2].match_id}
    }
    assert statuses == {
        facts[0].match_id: "finished",
        facts[1].match_id: "finished",
        facts[2].match_id: "cancelled",
    }
    history = await repo.history_by_match(facts[0].match_id)
    assert [item.action for item in history] == ["technical_note", "technical_confirmed"]
    assert "Неявка хозяев" in history[0].summary
    assert history[1].after["kind"] == KIND_TECH_HOME_LOSS
    assert history[1].after["home_score"] == 0 and history[1].after["away_score"] == 3
    assert "технический результат 0:3" in history[1].summary
    cancelled_history = await repo.history_by_match(facts[2].match_id)
    assert cancelled_history[0].after["home_score"] is None
    assert "отменён" in cancelled_history[0].summary
    # Повторный техрезультат запрещён.
    with pytest.raises(InvalidStateError, match="уже подтверждён"):
        await repo.set_technical_result(facts[0].match_id, KIND_CANCELLED, actor_id=ACTOR)


# --- Редактирование и отмена ---------------------------------------------------


async def test_update_result_replaces_children_and_records_history(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await first_match(repo, season.id)
    original = make_payload(facts, 2, 1)
    record, _ = await repo.confirm_result(
        match_id=facts.match_id,
        payload=original,
        source=SOURCE_MANUAL,
        actor_id=ACTOR,
        ocr_meta=[make_ocr_meta(1)],
    )
    assert record.has_ocr is True

    # Черновик исправления сохраняется в БД до подтверждения.
    fixed = make_payload(facts, 4, 2, home_nick="HomeStar", away_nick="AwayStar")
    fixed.players.append(PlayerDraft("p3", "ExtraPlayer", SIDE_HOME, "ЦП", goals=0))
    fixed.substitutions.clear()
    draft = await repo.save_draft(
        match_id=facts.match_id,
        source=SOURCE_MANUAL,
        payload=fixed,
        created_by=ACTOR,
        edit_result_id=record.id,
    )
    assert draft.edit_result_id == record.id

    updated, warnings = await repo.update_result(
        record.id,
        fixed,
        actor_id=ACTOR,
        source=SOURCE_OCR,
        ocr_meta=[make_ocr_meta(1), make_ocr_meta(2)],
    )
    assert warnings == []
    assert updated.id == record.id
    assert updated.source == SOURCE_OCR
    assert (updated.home_score, updated.away_score) == (4, 2)
    assert updated.has_ocr is True
    assert updated.confirmed_by == ACTOR
    # Черновик исправления удалён после сохранения.
    assert await repo.get_draft(facts.match_id) is None

    bundle = await repo.get_bundle(record.id)
    assert bundle is not None
    assert [(h.half, h.home_score, h.away_score) for h in bundle.halves] == [(1, 3, 0), (2, 1, 2)]
    assert [item.nickname for item in bundle.players] == ["HomeStar", "AwayStar", "ExtraPlayer"]
    assert bundle.players[0].goals == 4
    assert bundle.substitutions == ()
    assert [item.half for item in bundle.ocr] == [1, 2]
    assert len(bundle.players) == 3
    # Дочерние строки не размножились.
    assert len(bundle.halves) == 2 and len(bundle.team_stats) == 4

    history = await repo.history_by_match(facts.match_id)
    assert history[0].action == "edited"
    assert history[0].result_id == record.id
    assert history[0].before["home_score"] == 2 and history[0].before["away_score"] == 1
    assert history[0].after["home_score"] == 4 and history[0].after["away_score"] == 2
    assert len(history[0].before["players"]) == 2
    assert len(history[0].after["players"]) == 3
    assert "2:1 → 4:2" in history[0].summary
    audit = await database.fetchone(
        "SELECT * FROM audit_log WHERE action = 'match_result_updated' AND entity_id = ?",
        (record.id,),
    )
    assert audit is not None and audit["season_id"] == season.id

    # Без ocr_meta прежние OCR-строки сохраняются, источник не меняется.
    again = make_payload(facts, 4, 2)
    kept, _ = await repo.update_result(record.id, again, actor_id=ACTOR)
    assert kept.has_ocr is True
    assert kept.source == SOURCE_OCR
    assert len(await repo.result_ocr(record.id)) == 2
    # Явная пустая последовательность OCR очищает OCR-записи.
    cleared, _ = await repo.update_result(record.id, again, actor_id=ACTOR, ocr_meta=[])
    assert cleared.has_ocr is False
    assert await repo.result_ocr(record.id) == []
    assert (await repo.history_by_match(facts.match_id))[0].action == "edited"


async def test_update_result_validation_and_state_errors(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await repo.season_facts(season.id)

    with pytest.raises(NotFoundError, match="Результат #999999 не найден"):
        await repo.update_result(999999, make_payload(facts[0]), actor_id=ACTOR)

    technical, _ = await repo.set_technical_result(
        facts[0].match_id, KIND_TECH_HOME_LOSS, actor_id=ACTOR
    )
    with pytest.raises(InvalidStateError, match="только обычный результат"):
        await repo.update_result(technical.id, make_payload(facts[0]), actor_id=ACTOR)

    record, _ = await repo.confirm_result(
        match_id=facts[1].match_id, payload=make_payload(facts[1]), actor_id=ACTOR
    )
    broken = make_payload(facts[1])
    broken.halves = []
    broken.halves.append(broken.half(1))
    broken.half(1).home_score = 500
    with pytest.raises(ResultDraftError, match="Проверьте данные перед сохранением"):
        await repo.update_result(record.id, broken, actor_id=ACTOR)
    with pytest.raises(LeagueDataError, match="Недопустимый источник"):
        await repo.update_result(record.id, make_payload(facts[1]), actor_id=ACTOR, source="ocrr")
    # Ошибки валидации не изменили сохранённый результат.
    assert (await repo.get_result(record.id)).home_score == 2  # type: ignore[union-attr]

    # Результат матча архивной версии редактировать нельзя.
    await database.execute(
        "UPDATE schedule_versions SET status = 'archived' WHERE id = ?", (facts[1].version_id,)
    )
    with pytest.raises(InvalidStateError, match="только результат текущей версии"):
        await repo.update_result(record.id, make_payload(facts[1], 3, 0), actor_id=ACTOR)


async def test_cancel_result_removes_it_and_allows_reconfirm(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await first_match(repo, season.id)
    record, _ = await repo.confirm_result(
        match_id=facts.match_id,
        payload=make_payload(facts),
        actor_id=ACTOR,
        ocr_meta=[make_ocr_meta(1)],
    )

    with pytest.raises(NotFoundError, match="Результат #999999 не найден"):
        await repo.cancel_result(999999, actor_id=ACTOR)

    warnings = await repo.cancel_result(record.id, actor_id=ACTOR, reason="  Ошибка ввода  ")
    assert warnings == []
    assert await repo.get_result(record.id) is None
    assert await repo.get_result_by_match(facts.match_id) is None
    assert await repo.result_ocr(record.id) == []
    for table in (
        "match_result_halves",
        "match_team_stats",
        "match_player_stats",
        "match_player_half_stats",
        "match_lineups",
        "match_substitutions",
        "match_result_ocr",
    ):
        row = await database.fetchone(
            f"SELECT COUNT(*) AS total FROM {table} WHERE result_id = ?", (record.id,)
        )
        assert row is not None and row["total"] == 0
    match = await ScheduleRepository(database).get_match(facts.match_id)
    assert match is not None and match.status == "awaiting_result"

    history = await repo.history_by_match(facts.match_id)
    assert history[0].action == "cancelled"
    assert history[0].result_id is None
    assert "Ошибка ввода" in history[0].summary
    assert history[0].before["home_score"] == 2
    assert history[0].after == {"match_status": "awaiting_result"}
    audit = await database.fetchone(
        "SELECT * FROM audit_log WHERE action = 'match_result_cancelled' AND entity_id = ?",
        (record.id,),
    )
    assert audit is not None

    # После отмены матч можно подтвердить заново — без дублирования очков/строк.
    again, _ = await repo.confirm_result(
        match_id=facts.match_id, payload=make_payload(facts, 1, 0), actor_id=ACTOR
    )
    assert again.id != record.id
    assert (again.home_score, again.away_score) == (1, 0)
    assert await repo.list_results(season.id) == [again]

    # Результат архивной версии отменять нельзя.
    await database.execute(
        "UPDATE schedule_versions SET status = 'archived' WHERE id = ?", (facts.version_id,)
    )
    with pytest.raises(InvalidStateError, match="только результат текущей версии"):
        await repo.cancel_result(again.id, actor_id=ACTOR)


# --- Таблица, критерии, публикации --------------------------------------------


async def test_standings_data_without_schedule_and_with_results(database: Database) -> None:
    season, participants, _clubs, _schedule, _version = await make_four_club_season(database, generate=False, activate=False)
    repo = ResultsRepository(database)
    # Черновик сезона: участники не активны, версии расписания нет.
    empty = await repo.standings_data(season.id)
    assert empty.season_id == season.id
    assert [item.participant_id for item in empty.participants] == [item.id for item in participants]
    assert empty.matches == ()
    assert empty.total_regular_matches == 0
    assert empty.unconfirmed_regular == 0
    assert empty.last_regular_round == 0
    assert empty.version_id is None
    with pytest.raises(NotFoundError, match="Сезон #999999 не найден"):
        await repo.standings_data(999999)

    # Активируем сезон и генерируем расписание.
    seasons = SeasonRepository(database)
    await seasons.activate(season.id, actor_id=ACTOR)
    schedule = ScheduleRepository(database)
    version = await schedule.generate_regular(season.id, actor_id=ACTOR)
    assert version is not None
    data = await repo.standings_data(season.id)
    assert data.version_id == version.id
    assert [item.participant_id for item in data.participants] == [
        item.id for item in participants
    ]
    first_participant = data.participants[0]
    assert first_participant.label == "Клуб 1" and first_participant.short_label == "К1"
    assert first_participant.flag == "" and first_participant.premium_emoji_id is None
    # 4 клуба × 2 круга: 6 туров по 2 матча = 12 матчей.
    assert data.total_regular_matches == 12
    assert data.unconfirmed_regular == len(data.matches) == data.total_regular_matches
    assert data.last_regular_round == max(item.round_number for item in data.matches)
    assert all(item.home_score is None and item.kind == KIND_NORMAL for item in data.matches)

    facts = await repo.season_facts(season.id)
    assert len(facts) == data.total_regular_matches
    # Подтверждаем один матч и проверяем, что он виден в срезе таблицы.
    confirmed, _ = await repo.confirm_result(
        match_id=facts[0].match_id, payload=make_payload(facts[0], 3, 0), actor_id=ACTOR
    )
    after = await repo.standings_data(season.id)
    assert after.unconfirmed_regular == data.total_regular_matches - 1
    row = next(item for item in after.matches if item.match_id == facts[0].match_id)
    assert (row.home_score, row.away_score, row.kind) == (3, 0, KIND_NORMAL)
    assert row.confirmed_at is not None
    # Эталонная запись остаётся только одна.
    assert (await repo.standings_data(season.id)).unconfirmed_regular == after.unconfirmed_regular
    assert confirmed.match_id == facts[0].match_id

    # Технический результат и отмена тоже попадают в срез.
    tech, _ = await repo.set_technical_result(
        facts[1].match_id, KIND_TECH_AWAY_LOSS, actor_id=ACTOR
    )
    cancelled, _ = await repo.set_technical_result(
        facts[2].match_id, KIND_CANCELLED, actor_id=ACTOR
    )
    final = await repo.standings_data(season.id)
    tech_row = next(item for item in final.matches if item.match_id == facts[1].match_id)
    assert (tech_row.home_score, tech_row.away_score, tech_row.kind) == (3, 0, KIND_TECH_AWAY_LOSS)
    cancel_row = next(item for item in final.matches if item.match_id == facts[2].match_id)
    assert (cancel_row.home_score, cancel_row.away_score, cancel_row.kind) == (
        None,
        None,
        KIND_CANCELLED,
    )
    assert final.unconfirmed_regular == data.total_regular_matches - 3
    assert tech.id > 0 and cancelled.id > 0

    # Замена клуба отражается в replacements.
    clubs = ClubRepository(database)
    new_club = await clubs.create(
        full_name="Новый клуб", short_name="НК", actor_id=ACTOR
    )
    replacement = await seasons.replace_club(
        participants[0].id,
        new_club.id,
        inherit_points=True,
        inherit_results=False,
        actor_id=ACTOR,
    )
    with_replacements = await repo.standings_data(season.id)
    assert len(with_replacements.replacements) == 1
    event = with_replacements.replacements[0]
    assert event.participant_id == participants[0].id
    assert event.old_club_id == replacement.old_club_id
    assert event.new_club_id == new_club.id
    assert event.inherit_points is True and event.inherit_results is False
    assert event.created_at.tzinfo is not None


async def test_standings_criteria_defaults_persistence_and_normalization(
    database: Database,
) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    assert await repo.get_standings_criteria(season.id) == DEFAULT_CRITERIA
    saved = await repo.save_standings_criteria(
        season.id, ["goal_diff", "points"], actor_id=ACTOR
    )
    assert saved == ("goal_diff", "points")
    assert await repo.get_standings_criteria(season.id) == ("goal_diff", "points")
    audit = await database.fetchone(
        "SELECT * FROM audit_log WHERE action = 'standings_criteria_saved' AND entity_id = ? "
        "ORDER BY id DESC",
        (season.id,),
    )
    assert audit is not None

    # Повторное сохранение обновляет одну строку настроек.
    await repo.save_standings_criteria(season.id, ["points", "wins"], actor_id=ACTOR)
    rows = await database.fetchall(
        "SELECT * FROM standings_preferences WHERE season_id = ?", (season.id,)
    )
    assert len(rows) == 1
    assert await repo.get_standings_criteria(season.id) == ("points", "wins")

    with pytest.raises(StandingsError):
        await repo.save_standings_criteria(season.id, ["points", "points"])
    with pytest.raises(StandingsError):
        await repo.save_standings_criteria(season.id, ["unknown"])

    # Повреждённый JSON в БД не роняет чтение — возвращаются критерии по умолчанию.
    await database.execute(
        "UPDATE standings_preferences SET criteria_json = ? WHERE season_id = ?",
        ("not json", season.id),
    )
    assert await repo.get_standings_criteria(season.id) == DEFAULT_CRITERIA
    await database.execute(
        "UPDATE standings_preferences SET criteria_json = ? WHERE season_id = ?",
        ('["points","bogus"]', season.id),
    )
    assert await repo.get_standings_criteria(season.id) == DEFAULT_CRITERIA


async def test_result_and_standings_publications(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database)
    repo = ResultsRepository(database)
    facts = await first_match(repo, season.id)
    record, _ = await repo.confirm_result(
        match_id=facts.match_id, payload=make_payload(facts), actor_id=ACTOR
    )
    assert await repo.get_result_publication(record.id) is None

    await repo.save_result_publication(
        record.id,
        channel_id="-1001234567890",
        method="bot_api",
        status="sent",
        message_id=555,
        actor_id=ACTOR,
    )
    pub = await repo.get_result_publication(record.id)
    assert pub is not None
    assert pub.result_id == record.id
    assert pub.publication_type == "channel_post"
    assert pub.channel_id == "-1001234567890"
    assert (pub.method, pub.status, pub.message_id, pub.publication_attempt_id) == (
        "bot_api",
        "sent",
        555,
        None,
    )
    assert pub.error is None and pub.updated_by == ACTOR

    # Повторная попытка обновляет запись (одна строка на результат).
    await repo.save_result_publication(
        record.id,
        channel_id="-1001234567890",
        method="telethon",
        status="failed",
        error="timeout",
        actor_id=ACTOR + 1,
    )
    pub = await repo.get_result_publication(record.id)
    assert pub is not None
    assert (pub.method, pub.status, pub.message_id, pub.error) == (
        "telethon",
        "failed",
        None,
        "timeout",
    )
    rows = await database.fetchall(
        "SELECT * FROM result_publication_status WHERE result_id = ?", (record.id,)
    )
    assert len(rows) == 1

    first_id = await repo.save_standings_publication(
        season.id,
        3,
        channel_id="-1001234567890",
        method="bot_api",
        status="sent",
        message_id=777,
        actor_id=ACTOR,
    )
    second_id = await repo.save_standings_publication(
        season.id, None, channel_id="-1001234567890", method="telethon", status="failed", error="x"
    )
    assert second_id > first_id
    listed = await repo.list_standings_publications(season.id)
    assert [item["id"] for item in listed] == [second_id, first_id]
    assert listed[1]["round_number"] == 3
    assert listed[0]["round_number"] is None
    assert listed[0]["error"] == "x"
    assert await repo.list_standings_publications(999999) == []


async def test_playoff_state_empty_without_schedule(database: Database) -> None:
    season, _participants, _clubs, _schedule, _version = await make_four_club_season(database, generate=False, activate=False)
    repo = ResultsRepository(database)
    state = await repo.playoff_state(season.id)
    assert state.season_id == season.id
    assert state.version_id is None
    assert state.ties == ()
    assert state.matches_by_tie == {}
    assert state.scores_by_match == {}
    assert state.outcomes == {}
    assert state.standings == ()
    assert state.unconfirmed_regular == 0
    with pytest.raises(NotFoundError, match="не найдена"):
        await repo.evaluate_tie(season.id, 1)
    with pytest.raises(RuntimeError, match="Репозиторий расписания не подключён"):
        await repo.confirm_playoff_participants(season.id, actor_id=ACTOR)
    with pytest.raises(RuntimeError, match="Репозиторий расписания не подключён"):
        await repo.advance_playoff_winners(season.id, actor_id=ACTOR)
