"""Репозиторий Phase 04: результаты матчей, OCR-черновики, таблица, плей-офф.

Все изменения, затрагивающие несколько таблиц, выполняются в одной транзакции
`BEGIN IMMEDIATE ... COMMIT`: подтверждение результата, редактирование, отмена,
сохранение черновика и исходов плей-офф. Повторное подтверждение того же матча
запрещено уникальностью `match_results.match_id`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from database.catalog import flag_for_country_code
from database.db import Database, Transaction
from database.league_repositories import (
    InvalidStateError,
    LeagueDataError,
    NotFoundError,
    _audit_insert,
    utc_now,
)
from database.results_records import (
    DraftOcrRecord,
    DraftRecord,
    LineupRecord,
    MatchFacts,
    MatchResultRecord,
    PlayerHalfStatsRecord,
    PlayerStatsRecord,
    PlayoffState,
    PlayoffTieOutcomeRecord,
    ResultBundle,
    ResultHalfRecord,
    ResultHistoryRecord,
    ResultOcrRecord,
    ResultPublicationRecord,
    SeasonStandingsData,
    SubstitutionRecord,
    TeamStatsRecord,
    _dt,
    _json_dict,
)
from database.schedule_records import (
    PlayoffTieRecord,
    ScheduleMatchRecord,
    match_from_row,
)
from services.awards import RatedAppearance, award_candidates
from services.channel_routing import ChannelRouting
from services.playoff_logic import (
    METHOD_AGGREGATE,
    TIE_METHODS,
    MatchScore,
    evaluate_tie,
    next_tie_targets,
    preview_seed_assignments,
)
from services.ratings import RatingFormula, match_ratings, validate_formula
from services.result_models import (
    KIND_CANCELLED,
    KIND_NORMAL,
    KIND_TECH_AWAY_LOSS,
    KIND_TECH_HOME_LOSS,
    RESULT_KINDS,
    SOURCE_MANUAL,
    SOURCE_OCR,
    SOURCE_TECHNICAL,
    DraftPayload,
    PlayerDraft,
    lineups_from_payload,
    nickname_key,
    position_group,
)
from services.results_logic import (
    ResultDraftError,
    result_kind_scores,
    validate_draft,
    validate_result_kind,
)
from services.standings import (
    DEFAULT_CRITERIA,
    ReplacementEvent,
    StandingMatch,
    StandingParticipant,
    StandingsError,
    compute_standings,
    normalize_criteria,
)

_TECH_KINDS = (KIND_TECH_HOME_LOSS, KIND_TECH_AWAY_LOSS, KIND_CANCELLED)
_OCR_TABLES = ("match_result_ocr", "result_draft_ocr")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _parse_aliases(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    try:
        values = json.loads(str(raw))
    except (TypeError, ValueError, json.JSONDecodeError):
        return ()
    if not isinstance(values, list):
        return ()
    return tuple(str(item) for item in values if isinstance(item, str) and item.strip())


def _team_tokens(
    full_name: str, short_name: str, aliases: Sequence[str], label: str
) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for value in (full_name, short_name, label, *aliases):
        cleaned = " ".join(str(value or "").split())
        if cleaned and cleaned.casefold() not in seen:
            seen.add(cleaned.casefold())
            result.append(cleaned)
    return tuple(result)


def _club_flag(emoji: str, country_code: str) -> str:
    return (emoji or "").strip() or flag_for_country_code((country_code or "").strip()) or ""


def _result_from_row(row: Any) -> MatchResultRecord:
    return MatchResultRecord(
        id=int(row["id"]),
        season_id=int(row["season_id"]),
        match_id=int(row["match_id"]),
        kind=row["kind"],
        source=row["source"],
        home_score=row["home_score"],
        away_score=row["away_score"],
        home_participant_id=row["home_participant_id"],
        away_participant_id=row["away_participant_id"],
        home_club_id=row["home_club_id"],
        away_club_id=row["away_club_id"],
        has_ocr=bool(row["has_ocr"]),
        confirmed_by=int(row["confirmed_by"]),
        confirmed_at=_dt(row["confirmed_at"]),
        created_at=_dt(row["created_at"]),
        updated_at=_dt(row["updated_at"]),
    )


def _draft_from_row(row: Any) -> DraftRecord:
    return DraftRecord(
        id=int(row["id"]),
        season_id=int(row["season_id"]),
        match_id=int(row["match_id"]),
        source=row["source"],
        edit_result_id=row["edit_result_id"],
        payload=_json_dict(row["payload_json"]),
        revision=int(row["revision"]),
        created_by=int(row["created_by"]),
        created_at=_dt(row["created_at"]),
        updated_at=_dt(row["updated_at"]),
    )


def _draft_ocr_from_row(row: Any) -> DraftOcrRecord:
    return DraftOcrRecord(
        half=int(row["half"]),
        source_kind=row["source_kind"],
        file_id=row["file_id"] or "",
        file_unique_id=row["file_unique_id"] or "",
        file_name=row["file_name"] or "",
        mime_type=row["mime_type"] or "",
        file_size=int(row["file_size"] or 0),
        engine=row["engine"] or "",
        duration_ms=int(row["duration_ms"] or 0),
        raw=_json_dict(row["raw_json"]),
        parsed=_json_dict(row["parsed_json"]),
        created_at=_dt(row["created_at"]) if row["created_at"] else None,
    )


def _result_ocr_from_row(row: Any) -> ResultOcrRecord:
    return ResultOcrRecord(
        half=int(row["half"]),
        source_kind=row["source_kind"],
        file_id=row["file_id"] or "",
        file_unique_id=row["file_unique_id"] or "",
        file_name=row["file_name"] or "",
        mime_type=row["mime_type"] or "",
        file_size=int(row["file_size"] or 0),
        engine=row["engine"] or "",
        duration_ms=int(row["duration_ms"] or 0),
        raw=_json_dict(row["raw_json"]),
        parsed=_json_dict(row["parsed_json"]),
        created_at=_dt(row["created_at"]) if row["created_at"] else None,
    )


def _history_from_row(row: Any) -> ResultHistoryRecord:
    return ResultHistoryRecord(
        id=int(row["id"]),
        result_id=row["result_id"],
        season_id=int(row["season_id"]),
        match_id=int(row["match_id"]),
        action=row["action"],
        summary=row["summary"],
        before=_json_dict(row["before_json"]),
        after=_json_dict(row["after_json"]),
        actor_id=row["actor_id"],
        created_at=_dt(row["created_at"]),
    )


def _publication_from_row(row: Any) -> ResultPublicationRecord:
    return ResultPublicationRecord(
        result_id=int(row["result_id"]),
        publication_type=row["publication_type"],
        channel_id=row["channel_id"],
        method=row["method"] or "",
        status=row["status"],
        message_id=row["message_id"],
        publication_attempt_id=row["publication_attempt_id"],
        error=row["error"],
        updated_by=row["updated_by"],
        updated_at=_dt(row["updated_at"]),
    )


def _outcome_from_row(row: Any) -> PlayoffTieOutcomeRecord:
    return PlayoffTieOutcomeRecord(
        id=int(row["id"]),
        season_id=int(row["season_id"]),
        version_id=int(row["version_id"]),
        tie_id=int(row["tie_id"]),
        winner_participant_id=int(row["winner_participant_id"]),
        loser_participant_id=row["loser_participant_id"],
        method=row["method"],
        home_total=row["home_total"],
        away_total=row["away_total"],
        note=row["note"] or "",
        confirmed_by=int(row["confirmed_by"]),
        confirmed_at=_dt(row["confirmed_at"]),
    )


def _tie_from_row(row: Any) -> PlayoffTieRecord:
    return PlayoffTieRecord(
        id=int(row["id"]),
        season_id=int(row["season_id"]),
        version_id=int(row["version_id"]),
        stage_id=int(row["stage_id"]),
        tie_index=int(row["tie_index"]),
        title=row["title"],
        home_label=row["home_label"],
        away_label=row["away_label"],
        home_seed=row["home_seed"],
        away_seed=row["away_seed"],
        home_source_tie_id=row["home_source_tie_id"],
        away_source_tie_id=row["away_source_tie_id"],
        home_participant_id=row["home_participant_id"],
        away_participant_id=row["away_participant_id"],
        created_at=_dt(row["created_at"]),
    )


class ResultsRepository:
    """Хранилище результатов, черновиков, таблицы, публикаций и плей-офф."""

    def __init__(
        self, db: Database, schedule: Any | None = None, *, routing: ChannelRouting | None = None,
    ) -> None:
        self._routing = routing
        self._db = db
        self._schedule = schedule

    async def _check_result_channel(self, tx: Transaction, season_id: int) -> None:
        if self._routing is None:
            return
        binding = await tx.fetchone("SELECT channel_id FROM production_seasons WHERE season_id=?", (season_id,))
        destination = self._routing.current
        if binding and (destination.season_id != season_id or destination.channel != binding["channel_id"]):
            raise InvalidStateError("Для редактирования этого сезона включите его канал PRODUCTION.")

    # --- Факты о матче --------------------------------------------------------

    @staticmethod
    def _facts_from_row(row: Any) -> MatchFacts:
        home_aliases = _parse_aliases(row["home_aliases"])
        away_aliases = _parse_aliases(row["away_aliases"])
        home_full = row["home_full_name"] or row["home_label"] or ""
        away_full = row["away_full_name"] or row["away_label"] or ""
        return MatchFacts(
            match_id=int(row["id"]),
            season_id=int(row["season_id"]),
            version_id=int(row["version_id"]),
            round_id=int(row["round_id"]),
            round_number=int(row["round_number"]),
            round_title=row["round_title"] or "",
            stage=row["stage"],
            stage_code=row["stage_code"],
            match_date=datetime.fromisoformat(row["match_date"]).date(),
            start_time=datetime.strptime(row["start_time"], "%H:%M").time(),
            status=row["status"],
            stadium_name=(row["match_stadium_name"] or row["stadium_name"] or ""),
            stadium_city=row["stadium_city"] or "",
            stadium_country_code=row["stadium_country_code"] or "",
            home_participant_id=row["home_participant_id"],
            away_participant_id=row["away_participant_id"],
            home_club_id=row["home_club_id"],
            away_club_id=row["away_club_id"],
            home_label=home_full,
            away_label=away_full,
            home_full_name=home_full,
            away_full_name=away_full,
            home_flag=_club_flag(row["home_emoji"] or "", row["home_country_code"] or ""),
            away_flag=_club_flag(row["away_emoji"] or "", row["away_country_code"] or ""),
            home_premium_emoji_id=row["home_premium_emoji_id"],
            away_premium_emoji_id=row["away_premium_emoji_id"],
            home_tokens=_team_tokens(
                home_full, row["home_short_name"] or "", home_aliases, row["home_label"] or ""
            ),
            away_tokens=_team_tokens(
                away_full, row["away_short_name"] or "", away_aliases, row["away_label"] or ""
            ),
        )

    _FACTS_SQL = """
        SELECT m.*, r.title AS round_title,
               st.name AS match_stadium_name, COALESCE(st.city, st_named.city, '') AS stadium_city,
               COALESCE(st.country_code, st_named.country_code, '') AS stadium_country_code,
               hc.full_name AS home_full_name, hc.short_name AS home_short_name,
               hc.aliases_json AS home_aliases, hc.country_code AS home_country_code,
               hc.emoji AS home_emoji,
               ac.full_name AS away_full_name, ac.short_name AS away_short_name,
               ac.aliases_json AS away_aliases, ac.country_code AS away_country_code,
               ac.emoji AS away_emoji
        FROM schedule_matches m
        JOIN schedule_rounds r ON r.id = m.round_id
        LEFT JOIN stadiums st ON st.id = m.stadium_id
        LEFT JOIN stadiums st_named ON m.stadium_id IS NULL AND st_named.name = m.stadium_name COLLATE NOCASE
        LEFT JOIN clubs hc ON hc.id = m.home_club_id
        LEFT JOIN clubs ac ON ac.id = m.away_club_id
    """

    async def match_facts(self, match_id: int) -> MatchFacts | None:
        row = await self._db.fetchone(f"{self._FACTS_SQL} WHERE m.id = ?", (match_id,))
        return self._facts_from_row(row) if row else None

    async def season_facts(self, season_id: int) -> list[MatchFacts]:
        """Матчи текущей версии расписания сезона (для интерфейса результатов)."""
        rows = await self._db.fetchall(
            f"""{self._FACTS_SQL}
            JOIN schedule_versions v ON v.id = m.version_id AND v.status = 'current'
            WHERE m.season_id = ?
            ORDER BY m.round_number, m.match_date, m.start_time, m.id
            """,
            (season_id,),
        )
        return [self._facts_from_row(row) for row in rows]

    # --- Черновики ------------------------------------------------------------

    async def get_draft(self, match_id: int) -> DraftRecord | None:
        row = await self._db.fetchone(
            "SELECT * FROM result_drafts WHERE match_id = ?", (match_id,)
        )
        return _draft_from_row(row) if row else None

    async def draft_revisions(self, season_id: int) -> dict[int, int]:
        """Ревизии черновиков сезона: {match_id: revision} (для списков матчей)."""
        rows = await self._db.fetchall(
            "SELECT match_id, revision FROM result_drafts WHERE season_id = ?",
            (season_id,),
        )
        return {int(row["match_id"]): int(row["revision"]) for row in rows}

    async def get_draft_by_id(self, draft_id: int) -> DraftRecord | None:
        row = await self._db.fetchone("SELECT * FROM result_drafts WHERE id = ?", (draft_id,))
        return _draft_from_row(row) if row else None

    async def save_draft(
        self,
        *,
        match_id: int,
        season_id: int | None = None,
        source: str = SOURCE_MANUAL,
        payload: DraftPayload | dict[str, Any],
        created_by: int,
        edit_result_id: int | None = None,
    ) -> DraftRecord:
        """Создаёт или обновляет черновик матча (переживает перезапуск бота)."""
        if source not in ("ocr", "manual"):
            raise LeagueDataError(f"Неизвестный источник черновика: {source!r}.")
        data = payload.to_dict() if isinstance(payload, DraftPayload) else dict(payload)
        data["match_id"] = int(match_id)
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            match = await tx.fetchone(
                "SELECT id, season_id FROM schedule_matches WHERE id = ?", (match_id,)
            )
            if match is None:
                raise NotFoundError(f"Матч #{match_id} не найден.")
            await self._check_result_channel(tx, int(match["season_id"]))
            if season_id is not None and int(season_id) != int(match["season_id"]):
                raise LeagueDataError("Матч относится к другому сезону.")
            existing = await tx.fetchone(
                "SELECT * FROM result_drafts WHERE match_id = ?", (match_id,)
            )
            if isinstance(payload, DraftPayload):
                payload.match_id = int(match_id)
                await self._apply_checkin_lineups(tx, payload)
                old_version = _json_dict(existing["payload_json"]).get("ratings", {}).get("version") if existing else None
                version = payload.ratings.get("version") or old_version
                formula = await self._formula(tx, version)
                payload.ratings = match_ratings(payload, formula)
                data = payload.to_dict()
            text = _dumps(data)
            if existing is not None:
                draft_id = int(existing["id"])
                new_edit_id = (
                    edit_result_id if edit_result_id is not None else existing["edit_result_id"]
                )
                await tx.execute(
                    "UPDATE result_drafts SET source = ?, edit_result_id = ?, payload_json = ?, "
                    "revision = revision + 1, updated_at = ? WHERE id = ?",
                    (source, new_edit_id, text, now, draft_id),
                )
            else:
                draft_id = await tx.execute(
                    "INSERT INTO result_drafts (season_id, match_id, source, edit_result_id, "
                    "payload_json, revision, created_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
                    (
                        int(match["season_id"]),
                        match_id,
                        source,
                        edit_result_id,
                        text,
                        created_by,
                        now,
                        now,
                    ),
                )
        record = await self.get_draft_by_id(draft_id)
        assert record is not None
        return record

    async def delete_draft(self, match_id: int) -> bool:
        async with self._db.transaction() as tx:
            existing = await tx.fetchone(
                "SELECT id, season_id FROM result_drafts WHERE match_id = ?", (match_id,)
            )
            if existing is None:
                return False
            await self._check_result_channel(tx, int(existing["season_id"]))
            await tx.execute("DELETE FROM result_drafts WHERE id = ?", (int(existing["id"]),))
        return True

    async def save_draft_ocr(
        self,
        draft_id: int,
        half: int,
        *,
        source_kind: str,
        file_id: str = "",
        file_unique_id: str = "",
        file_name: str = "",
        mime_type: str = "",
        file_size: int = 0,
        engine: str = "",
        duration_ms: int = 0,
        raw: dict[str, Any] | None = None,
        parsed: dict[str, Any] | None = None,
    ) -> None:
        if half not in (1, 2):
            raise LeagueDataError("Тайм должен быть 1 или 2.")
        if source_kind not in ("photo", "document"):
            raise LeagueDataError("Источник скриншота должен быть photo или document.")
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            draft = await tx.fetchone("SELECT id, season_id FROM result_drafts WHERE id = ?", (draft_id,))
            if draft is None:
                raise NotFoundError("Черновик не найден.")
            await self._check_result_channel(tx, int(draft["season_id"]))
            await tx.execute(
                "INSERT INTO result_draft_ocr (draft_id, half, source_kind, file_id, "
                "file_unique_id, file_name, mime_type, file_size, engine, duration_ms, "
                "raw_json, parsed_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(draft_id, half) DO UPDATE SET source_kind = excluded.source_kind, "
                "file_id = excluded.file_id, file_unique_id = excluded.file_unique_id, "
                "file_name = excluded.file_name, mime_type = excluded.mime_type, "
                "file_size = excluded.file_size, engine = excluded.engine, "
                "duration_ms = excluded.duration_ms, raw_json = excluded.raw_json, "
                "parsed_json = excluded.parsed_json, created_at = excluded.created_at",
                (
                    draft_id,
                    half,
                    source_kind,
                    file_id,
                    file_unique_id,
                    file_name,
                    mime_type,
                    max(0, int(file_size)),
                    engine,
                    max(0, int(duration_ms)),
                    _dumps(raw or {}),
                    _dumps(parsed or {}),
                    now,
                ),
            )

    async def draft_ocr(self, draft_id: int) -> list[DraftOcrRecord]:
        rows = await self._db.fetchall(
            "SELECT * FROM result_draft_ocr WHERE draft_id = ? ORDER BY half", (draft_id,)
        )
        return [_draft_ocr_from_row(row) for row in rows]

    async def delete_draft_ocr(self, draft_id: int, half: int | None = None) -> None:
        if half is None:
            await self._db.execute(
                "DELETE FROM result_draft_ocr WHERE draft_id = ?", (draft_id,)
            )
        else:
            await self._db.execute(
                "DELETE FROM result_draft_ocr WHERE draft_id = ? AND half = ?",
                (draft_id, half),
            )

    # --- Подтверждение, редактирование, отмена результата ----------------------

    @staticmethod
    def _scores_for_kind(
        kind: str, payload: DraftPayload | None
    ) -> tuple[int | None, int | None]:
        validate_result_kind(kind)
        if kind == KIND_NORMAL:
            if payload is None:
                raise ResultDraftError("Для обычного результата нужен черновик с данными.")
            return payload.total_score()
        if kind == KIND_CANCELLED:
            return None, None
        scores = result_kind_scores(kind)
        assert scores is not None
        return scores

    async def _insert_result_children(
        self, tx: Transaction, result_id: int, payload: DraftPayload
    ) -> None:
        for half in sorted(payload.halves, key=lambda item: item.half):
            await tx.execute(
                "INSERT INTO match_result_halves (result_id, half, home_score, away_score, "
                "left_side, left_abbreviation, right_abbreviation, raw_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result_id,
                    int(half.half),
                    int(half.home_score),
                    int(half.away_score),
                    half.left_side,
                    half.left_abbreviation,
                    half.right_abbreviation,
                    _dumps(half.to_dict()),
                ),
            )
        for stats in payload.team_stats:
            await tx.execute(
                "INSERT INTO match_team_stats (result_id, half, side, possession, shots, "
                "shots_on_target, mvp_name) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    result_id,
                    int(stats.half),
                    stats.side,
                    stats.possession,
                    stats.shots,
                    stats.shots_on_target,
                    stats.mvp_name,
                ),
            )
        for order, player in enumerate(payload.players):
            key = nickname_key(player.nickname)
            if key:
                await tx.execute("INSERT OR IGNORE INTO public_players(nickname_key) VALUES (?)", (key,))
            await tx.execute(
                "INSERT INTO match_player_stats (result_id, player_key, nickname, team_side, "
                "position, goals, assists, saves, sort_order, nickname_key, position_group) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result_id,
                    player.key,
                    player.nickname,
                    player.team_side,
                    player.position,
                    int(player.goals),
                    int(player.assists),
                    int(player.saves),
                    order,
                    key,
                    position_group(player.position),
                ),
            )
            for half_key, values in player.half_stats.items():
                if not isinstance(values, dict):
                    continue
                try:
                    half_number = int(half_key)
                except (TypeError, ValueError):
                    continue
                if half_number not in (1, 2):
                    continue
                await tx.execute(
                    "INSERT INTO match_player_half_stats (result_id, player_key, half, nickname, "
                    "team_side, source_side, goals, assists, saves, confidence) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        result_id,
                        player.key,
                        half_number,
                        player.nickname,
                        player.team_side,
                        player.source_side,
                        values.get("goals"),
                        values.get("assists"),
                        values.get("saves"),
                        float(player.confidence),
                    ),
                )
        for item in lineups_from_payload(payload):
            await tx.execute(
                "INSERT INTO match_lineups (result_id, team_side, player_key, nickname, "
                "position, half_from, half_to, starting, sort_order) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result_id,
                    item["team_side"],
                    item["player_key"],
                    item["nickname"],
                    item["position"],
                    int(item["half_from"]),
                    int(item["half_to"]),
                    1 if int(item["half_from"]) == 1 else 0,
                    int(item["sort_order"]),
                ),
            )
        for sub in payload.substitutions:
            await tx.execute(
                "INSERT INTO match_substitutions (result_id, team_side, half, player_out, "
                "player_in, position, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    result_id,
                    sub.team_side,
                    int(sub.half),
                    sub.player_out,
                    sub.player_in,
                    sub.position,
                    sub.note,
                ),
            )

    @staticmethod
    async def _insert_ocr_rows(
        tx: Transaction, result_id: int, ocr_meta: Sequence[dict[str, Any]]
    ) -> None:
        now = utc_now().isoformat()
        for meta in ocr_meta:
            half = int(meta.get("half", 0))
            if half not in (1, 2):
                continue
            source_kind = str(meta.get("source_kind", "photo"))
            if source_kind not in ("photo", "document"):
                source_kind = "photo"
            await tx.execute(
                "INSERT INTO match_result_ocr (result_id, half, source_kind, file_id, "
                "file_unique_id, file_name, mime_type, file_size, engine, duration_ms, "
                "raw_json, parsed_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result_id,
                    half,
                    source_kind,
                    str(meta.get("file_id", "") or ""),
                    str(meta.get("file_unique_id", "") or ""),
                    str(meta.get("file_name", "") or ""),
                    str(meta.get("mime_type", "") or ""),
                    max(0, int(meta.get("file_size", 0) or 0)),
                    str(meta.get("engine", "") or ""),
                    max(0, int(meta.get("duration_ms", 0) or 0)),
                    _dumps(meta.get("raw") or {}),
                    _dumps(meta.get("parsed") or meta.get("half_data") or {}),
                    now,
                ),
            )

    @staticmethod
    async def _load_snapshot(tx: Transaction, result_id: int) -> dict[str, Any]:
        row = await tx.fetchone("SELECT * FROM match_results WHERE id = ?", (result_id,))
        if row is None:
            return {}
        halves = await tx.fetchall(
            "SELECT half, home_score, away_score, left_side FROM match_result_halves "
            "WHERE result_id = ? ORDER BY half",
            (result_id,),
        )
        player_rows = await tx.fetchall(
            "SELECT nickname, team_side, position, goals, assists, saves FROM match_player_stats "
            "WHERE result_id = ? ORDER BY sort_order, id",
            (result_id,),
        )
        team_rows = await tx.fetchall(
            "SELECT half, side, possession, shots, shots_on_target, mvp_name "
            "FROM match_team_stats WHERE result_id = ? ORDER BY half, side",
            (result_id,),
        )
        ratings = await tx.fetchone("SELECT snapshot_json FROM match_ratings WHERE result_id = ?", (result_id,))
        return {
            "ratings": _json_dict(ratings["snapshot_json"]) if ratings else {},
            "kind": row["kind"],
            "source": row["source"],
            "home_score": row["home_score"],
            "away_score": row["away_score"],
            "halves": [
                {
                    "half": int(item["half"]),
                    "home_score": int(item["home_score"]),
                    "away_score": int(item["away_score"]),
                    "left_side": item["left_side"],
                }
                for item in halves
            ],
            "team_stats": [
                {
                    "half": int(item["half"]),
                    "side": item["side"],
                    "possession": item["possession"],
                    "shots": item["shots"],
                    "shots_on_target": item["shots_on_target"],
                    "mvp_name": item["mvp_name"],
                }
                for item in team_rows
            ],
            "players": [
                {
                    "nickname": item["nickname"],
                    "team_side": item["team_side"],
                    "position": item["position"],
                    "goals": int(item["goals"]),
                    "assists": int(item["assists"]),
                    "saves": int(item["saves"]),
                }
                for item in player_rows
            ],
        }

    @staticmethod
    async def _playoff_warnings(tx: Transaction, match_row: Any) -> list[str]:
        tie_id = match_row["tie_id"]
        if tie_id is None:
            return []
        row = await tx.fetchone("SELECT title FROM playoff_ties WHERE id = ?", (tie_id,))
        if row is None:
            return []
        outcomes = await tx.fetchone(
            "SELECT COUNT(*) AS total FROM playoff_tie_outcomes WHERE tie_id = ?", (tie_id,)
        )
        # Связи сетки хранятся в playoff_tie_links: назначение участника очищает
        # source_tie_id в самой паре, но ссылка «откуда пришёл победитель» остаётся.
        advanced = await tx.fetchone(
            """
            SELECT COUNT(*) AS total
            FROM playoff_tie_links l
            JOIN playoff_ties n ON n.id = l.target_tie_id
            WHERE l.source_tie_id = ?
              AND ((l.target_side = 'home' AND n.home_participant_id IS NOT NULL)
                OR (l.target_side = 'away' AND n.away_participant_id IS NOT NULL))
            """,
            (tie_id,),
        )
        warnings: list[str] = []
        if int(outcomes["total"] if outcomes else 0) > 0:
            warnings.append(
                f"Матч входит в пару плей-офф «{row['title']}», исход которой уже подтверждён. "
                "Изменение повлияет на плей-офф: сыгранные матчи и следующие пары "
                "автоматически не изменяются — проверьте сетку вручную."
            )
        if int(advanced["total"] if advanced else 0) > 0:
            warnings.append(
                f"Победитель пары «{row['title']}» уже продвинут по сетке. "
                "Следующие пары автоматически не изменяются — проверьте вручную."
            )
        return warnings

    @staticmethod
    async def _history_insert(
        tx: Transaction,
        *,
        result_id: int | None,
        season_id: int,
        match_id: int,
        action: str,
        summary: str,
        before: dict[str, Any],
        after: dict[str, Any],
        actor_id: int | None,
    ) -> int:
        return await tx.execute(
            "INSERT INTO match_result_history (result_id, season_id, match_id, action, summary, "
            "before_json, after_json, actor_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                result_id,
                season_id,
                match_id,
                action,
                summary,
                _dumps(before),
                _dumps(after),
                actor_id,
                utc_now().isoformat(),
            ),
        )

    async def confirm_result(
        self,
        *,
        match_id: int,
        payload: DraftPayload | None = None,
        kind: str = KIND_NORMAL,
        source: str = SOURCE_MANUAL,
        actor_id: int,
        ocr_meta: Sequence[dict[str, Any]] | None = None,
    ) -> tuple[MatchResultRecord, list[str]]:
        """Подтверждает результат матча; повторное подтверждение запрещено."""
        if kind not in RESULT_KINDS:
            raise ResultDraftError(f"Неизвестный тип результата: {kind!r}.")
        if source not in (SOURCE_OCR, SOURCE_MANUAL, SOURCE_TECHNICAL):
            raise LeagueDataError(f"Неизвестный источник результата: {source!r}.")
        if kind == KIND_NORMAL:
            if payload is None:
                raise ResultDraftError("Нет данных черновика для подтверждения.")
            report = validate_draft(payload)
            if report.errors:
                raise ResultDraftError("Проверьте данные перед подтверждением:\n" + "\n".join(report.errors))
        home_score, away_score = self._scores_for_kind(kind, payload)
        now = utc_now().isoformat()
        warnings: list[str] = []
        async with self._db.transaction() as tx:
            match = await tx.fetchone(
                """
                SELECT m.*, v.status AS version_status
                FROM schedule_matches m
                JOIN schedule_versions v ON v.id = m.version_id
                WHERE m.id = ?
                """,
                (match_id,),
            )
            if match is None:
                raise NotFoundError(f"Матч #{match_id} не найден.")
            await self._check_result_channel(tx, int(match["season_id"]))
            if match["version_status"] != "current":
                raise InvalidStateError(
                    "Подтверждать результат можно только для матча текущей версии расписания."
                )
            existing = await tx.fetchone(
                "SELECT id FROM match_results WHERE match_id = ?", (match_id,)
            )
            if existing is not None:
                raise InvalidStateError(
                    "Результат этого матча уже подтверждён. Используйте редактирование "
                    "или отмену результата."
                )
            warnings = await self._playoff_warnings(tx, match)
            result_id = await tx.execute(
                "INSERT INTO match_results (season_id, match_id, kind, source, home_score, "
                "away_score, home_participant_id, away_participant_id, home_club_id, "
                "away_club_id, has_ocr, confirmed_by, confirmed_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(match["season_id"]),
                    match_id,
                    kind,
                    source,
                    home_score,
                    away_score,
                    match["home_participant_id"],
                    match["away_participant_id"],
                    match["home_club_id"],
                    match["away_club_id"],
                    1 if ocr_meta else 0,
                    actor_id,
                    now,
                    now,
                    now,
                ),
            )
            if kind == KIND_NORMAL:
                assert payload is not None
                await self._insert_result_children(tx, result_id, payload)
                await self._store_ratings(tx, result_id, payload)
            if ocr_meta:
                await self._insert_ocr_rows(tx, result_id, ocr_meta)
            new_status = "cancelled" if kind == KIND_CANCELLED else "finished"
            await tx.execute(
                "UPDATE schedule_matches SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, now, match_id),
            )
            summary = self._confirm_summary(match, kind, home_score, away_score)
            await self._history_insert(
                tx,
                result_id=result_id,
                season_id=int(match["season_id"]),
                match_id=match_id,
                action="technical_confirmed" if kind != KIND_NORMAL else "confirmed",
                summary=summary,
                before={"match_status": match["status"]},
                after={
                    "match_status": new_status,
                    "kind": kind,
                    "source": source,
                    "home_score": home_score,
                    "away_score": away_score,
                },
                actor_id=actor_id,
            )
            await tx.execute("DELETE FROM result_drafts WHERE match_id = ?", (match_id,))
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="match_result_confirmed",
                entity_type="match_result",
                entity_id=result_id,
                season_id=int(match["season_id"]),
                summary=summary,
                details={"match_id": match_id, "kind": kind, "source": source},
            )
        record = await self.get_result(result_id)
        assert record is not None
        return record, warnings

    @staticmethod
    def _confirm_summary(
        match: Any, kind: str, home_score: int | None, away_score: int | None
    ) -> str:
        if kind == KIND_CANCELLED:
            return f"Матч #{match['id']} ({match['home_label']} — {match['away_label']}): отменён"
        label = "технический результат" if kind != KIND_NORMAL else "результат"
        return (
            f"Матч #{match['id']} ({match['home_label']} — {match['away_label']}): "
            f"подтверждён {label} {home_score}:{away_score}"
        )

    async def set_technical_result(
        self, match_id: int, kind: str, *, actor_id: int, note: str = ""
    ) -> tuple[MatchResultRecord, list[str]]:
        """Техпоражение одной из команд (0:3) или отмена матча без статистики."""
        if kind not in _TECH_KINDS:
            raise ResultDraftError("Ожидался технический результат: техпоражение или отмена матча.")
        record, warnings = await self.confirm_result(
            match_id=match_id,
            payload=None,
            kind=kind,
            source=SOURCE_TECHNICAL,
            actor_id=actor_id,
        )
        if note.strip():
            async with self._db.transaction() as tx:
                await self._history_insert(
                    tx,
                    result_id=record.id,
                    season_id=record.season_id,
                    match_id=match_id,
                    action="technical_note",
                    summary=f"Примечание к техрезультату: {note.strip()[:300]}",
                    before={},
                    after={"note": note.strip()[:300]},
                    actor_id=actor_id,
                )
        return record, warnings

    async def update_result(
        self,
        result_id: int,
        payload: DraftPayload,
        *,
        actor_id: int,
        source: str | None = None,
        ocr_meta: Sequence[dict[str, Any]] | None = None,
    ) -> tuple[MatchResultRecord, list[str]]:
        """Исправляет подтверждённый обычный результат (история сохраняется)."""
        report = validate_draft(payload)
        if report.errors:
            raise ResultDraftError("Проверьте данные перед сохранением:\n" + "\n".join(report.errors))
        if source is not None and source not in (SOURCE_OCR, SOURCE_MANUAL):
            raise LeagueDataError(f"Недопустимый источник: {source!r}.")
        home_score, away_score = payload.total_score()
        now = utc_now().isoformat()
        warnings: list[str] = []
        async with self._db.transaction() as tx:
            result = await tx.fetchone("SELECT * FROM match_results WHERE id = ?", (result_id,))
            if result is None:
                raise NotFoundError(f"Результат #{result_id} не найден.")
            await self._check_result_channel(tx, int(result["season_id"]))
            if result["kind"] != KIND_NORMAL:
                raise InvalidStateError(
                    "Редактировать можно только обычный результат. Технический результат "
                    "отмените и оформите заново."
                )
            match = await tx.fetchone(
                """
                SELECT m.*, v.status AS version_status
                FROM schedule_matches m
                JOIN schedule_versions v ON v.id = m.version_id
                WHERE m.id = ?
                """,
                (int(result["match_id"]),),
            )
            if match is None:
                raise NotFoundError("Матч результата не найден.")
            if match["version_status"] != "current":
                raise InvalidStateError("Редактировать можно только результат текущей версии.")
            warnings = await self._playoff_warnings(tx, match)
            before = await self._load_snapshot(tx, result_id)
            await tx.execute("DELETE FROM match_result_halves WHERE result_id = ?", (result_id,))
            await tx.execute("DELETE FROM match_team_stats WHERE result_id = ?", (result_id,))
            await tx.execute("DELETE FROM match_player_stats WHERE result_id = ?", (result_id,))
            await tx.execute(
                "DELETE FROM match_player_half_stats WHERE result_id = ?", (result_id,)
            )
            await tx.execute("DELETE FROM match_lineups WHERE result_id = ?", (result_id,))
            await tx.execute("DELETE FROM match_substitutions WHERE result_id = ?", (result_id,))
            await self._insert_result_children(tx, result_id, payload)
            await self._store_ratings(tx, result_id, payload)
            has_ocr = int(result["has_ocr"] or 0)
            if ocr_meta is not None:
                await tx.execute("DELETE FROM match_result_ocr WHERE result_id = ?", (result_id,))
                await self._insert_ocr_rows(tx, result_id, ocr_meta)
                has_ocr = 1 if ocr_meta else 0
            await tx.execute(
                "UPDATE match_results SET home_score = ?, away_score = ?, source = ?, "
                "has_ocr = ?, updated_at = ? WHERE id = ?",
                (
                    home_score,
                    away_score,
                    source or result["source"],
                    has_ocr,
                    now,
                    result_id,
                ),
            )
            after = await self._load_snapshot(tx, result_id)
            summary = (
                f"Матч #{match['id']} ({match['home_label']} — {match['away_label']}): "
                f"результат исправлен {before.get('home_score')}:{before.get('away_score')} → "
                f"{home_score}:{away_score}"
            )
            await self._history_insert(
                tx,
                result_id=result_id,
                season_id=int(result["season_id"]),
                match_id=int(result["match_id"]),
                action="edited",
                summary=summary,
                before=before,
                after=after,
                actor_id=actor_id,
            )
            await tx.execute("DELETE FROM result_drafts WHERE match_id = ?", (int(result["match_id"]),))
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="match_result_updated",
                entity_type="match_result",
                entity_id=result_id,
                season_id=int(result["season_id"]),
                summary=summary,
                details={"match_id": int(result["match_id"])},
            )
        record = await self.get_result(result_id)
        assert record is not None
        return record, warnings

    async def cancel_result(
        self, result_id: int, *, actor_id: int, reason: str = ""
    ) -> list[str]:
        """Отменяет подтверждённый результат: матч возвращается в «ожидает результата»."""
        now = utc_now().isoformat()
        warnings: list[str] = []
        async with self._db.transaction() as tx:
            result = await tx.fetchone("SELECT * FROM match_results WHERE id = ?", (result_id,))
            if result is None:
                raise NotFoundError(f"Результат #{result_id} не найден.")
            match = await tx.fetchone(
                """
                SELECT m.*, v.status AS version_status
                FROM schedule_matches m
                JOIN schedule_versions v ON v.id = m.version_id
                WHERE m.id = ?
                """,
                (int(result["match_id"]),),
            )
            if match is None:
                raise NotFoundError("Матч результата не найден.")
            if match["version_status"] != "current":
                raise InvalidStateError("Отменять можно только результат текущей версии.")
            await self._check_result_channel(tx, int(result["season_id"]))
            warnings = await self._playoff_warnings(tx, match)
            before = await self._load_snapshot(tx, result_id)
            await tx.execute("DELETE FROM match_results WHERE id = ?", (result_id,))
            await tx.execute(
                "UPDATE schedule_matches SET status = ?, updated_at = ? WHERE id = ?",
                ("awaiting_result", now, int(result["match_id"])),
            )
            summary = (
                f"Матч #{match['id']} ({match['home_label']} — {match['away_label']}): "
                f"подтверждённый результат отменён"
                + (f" ({reason.strip()[:200]})" if reason.strip() else "")
            )
            await self._history_insert(
                tx,
                result_id=None,
                season_id=int(result["season_id"]),
                match_id=int(result["match_id"]),
                action="cancelled",
                summary=summary,
                before=before,
                after={"match_status": "awaiting_result"},
                actor_id=actor_id,
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="match_result_cancelled",
                entity_type="match_result",
                entity_id=result_id,
                season_id=int(result["season_id"]),
                summary=summary,
                details={"match_id": int(result["match_id"])},
            )
        return warnings

    # --- Чтение результатов -----------------------------------------------------

    async def get_result(self, result_id: int) -> MatchResultRecord | None:
        row = await self._db.fetchone("SELECT * FROM match_results WHERE id = ?", (result_id,))
        return _result_from_row(row) if row else None

    async def get_result_by_match(self, match_id: int) -> MatchResultRecord | None:
        row = await self._db.fetchone(
            "SELECT * FROM match_results WHERE match_id = ?", (match_id,)
        )
        return _result_from_row(row) if row else None

    async def result_ocr(self, result_id: int) -> list[ResultOcrRecord]:
        rows = await self._db.fetchall(
            "SELECT * FROM match_result_ocr WHERE result_id = ? ORDER BY half", (result_id,)
        )
        return [_result_ocr_from_row(row) for row in rows]

    async def get_bundle(self, result_id: int) -> ResultBundle | None:
        result = await self.get_result(result_id)
        if result is None:
            return None
        halves = tuple(
            ResultHalfRecord(
                half=int(row["half"]),
                home_score=int(row["home_score"]),
                away_score=int(row["away_score"]),
                left_side=row["left_side"],
                left_abbreviation=row["left_abbreviation"] or "",
                right_abbreviation=row["right_abbreviation"] or "",
            )
            for row in await self._db.fetchall(
                "SELECT * FROM match_result_halves WHERE result_id = ? ORDER BY half",
                (result_id,),
            )
        )
        team_stats = tuple(
            TeamStatsRecord(
                half=int(row["half"]),
                side=row["side"],
                possession=row["possession"],
                shots=row["shots"],
                shots_on_target=row["shots_on_target"],
                mvp_name=row["mvp_name"] or "",
            )
            for row in await self._db.fetchall(
                "SELECT * FROM match_team_stats WHERE result_id = ? ORDER BY half, side",
                (result_id,),
            )
        )
        players = tuple(
            PlayerStatsRecord(
                id=int(row["id"]),
                player_key=row["player_key"],
                nickname=row["nickname"],
                team_side=row["team_side"],
                position=row["position"] or "",
                goals=int(row["goals"]),
                assists=int(row["assists"]),
                saves=int(row["saves"]),
                sort_order=int(row["sort_order"]),
            )
            for row in await self._db.fetchall(
                "SELECT * FROM match_player_stats WHERE result_id = ? ORDER BY sort_order, id",
                (result_id,),
            )
        )
        player_halves = tuple(
            PlayerHalfStatsRecord(
                player_key=row["player_key"],
                half=int(row["half"]),
                nickname=row["nickname"],
                team_side=row["team_side"],
                source_side=row["source_side"] or "",
                goals=row["goals"],
                assists=row["assists"],
                saves=row["saves"],
                confidence=row["confidence"],
            )
            for row in await self._db.fetchall(
                "SELECT * FROM match_player_half_stats WHERE result_id = ? ORDER BY half, id",
                (result_id,),
            )
        )
        lineups = tuple(
            LineupRecord(
                team_side=row["team_side"],
                player_key=row["player_key"] or "",
                nickname=row["nickname"],
                position=row["position"],
                half_from=int(row["half_from"]),
                half_to=int(row["half_to"]),
                starting=bool(row["starting"]),
                sort_order=int(row["sort_order"]),
            )
            for row in await self._db.fetchall(
                "SELECT * FROM match_lineups WHERE result_id = ? ORDER BY sort_order, id",
                (result_id,),
            )
        )
        substitutions = tuple(
            SubstitutionRecord(
                team_side=row["team_side"],
                half=int(row["half"]),
                player_out=row["player_out"],
                player_in=row["player_in"],
                position=row["position"] or "",
                note=row["note"] or "",
            )
            for row in await self._db.fetchall(
                "SELECT * FROM match_substitutions WHERE result_id = ? ORDER BY id",
                (result_id,),
            )
        )
        ocr = tuple(await self.result_ocr(result_id))
        ratings = await self._db.fetchone(
            "SELECT snapshot_json FROM match_ratings WHERE result_id = ?", (result_id,),
        ) if result.kind == KIND_NORMAL else None
        return ResultBundle(
            result=result,
            halves=halves,
            team_stats=team_stats,
            players=players,
            player_halves=player_halves,
            lineups=lineups,
            substitutions=substitutions,
            ocr=ocr,
            ratings=_json_dict(ratings["snapshot_json"]) if ratings else {},
        )

    async def get_bundle_by_match(self, match_id: int) -> ResultBundle | None:
        result = await self.get_result_by_match(match_id)
        if result is None:
            return None
        return await self.get_bundle(result.id)

    async def list_results(self, season_id: int) -> list[MatchResultRecord]:
        rows = await self._db.fetchall(
            "SELECT * FROM match_results WHERE season_id = ? ORDER BY id", (season_id,)
        )
        return [_result_from_row(row) for row in rows]

    async def history(
        self, season_id: int, *, match_id: int | None = None, limit: int = 20
    ) -> list[ResultHistoryRecord]:
        sql = "SELECT * FROM match_result_history WHERE season_id = ?"
        params: list[Any] = [season_id]
        if match_id is not None:
            sql += " AND match_id = ?"
            params.append(match_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 100)))
        rows = await self._db.fetchall(sql, tuple(params))
        return [_history_from_row(row) for row in rows]

    # --- Таблица ----------------------------------------------------------------

    async def standings_data(self, season_id: int) -> SeasonStandingsData:
        version = await self._db.fetchone(
            "SELECT id FROM schedule_versions WHERE season_id = ? AND status = 'current'",
            (season_id,),
        )
        season = await self._db.fetchone("SELECT * FROM seasons WHERE id = ?", (season_id,))
        if season is None:
            raise NotFoundError(f"Сезон #{season_id} не найден.")
        participant_rows = await self._db.fetchall(
            """
            SELECT p.id AS participant_id, p.club_id, c.full_name, c.short_name,
                   c.emoji, c.country_code, c.premium_emoji_id
            FROM season_participants p
            JOIN clubs c ON c.id = p.club_id
            WHERE p.season_id = ? AND p.status = 'active'
            ORDER BY p.id
            """,
            (season_id,),
        )
        participants = tuple(
            StandingParticipant(
                participant_id=int(row["participant_id"]),
                club_id=int(row["club_id"]),
                label=row["full_name"],
                short_label=row["short_name"],
                flag=_club_flag(row["emoji"] or "", row["country_code"] or ""),
                premium_emoji_id=row["premium_emoji_id"],
            )
            for row in participant_rows
        )
        replacement_rows = await self._db.fetchall(
            "SELECT participant_id, old_club_id, new_club_id, inherit_points, "
            "inherit_results, created_at FROM club_replacement_history "
            "WHERE season_id = ? ORDER BY id",
            (season_id,),
        )
        replacements = tuple(
            ReplacementEvent(
                participant_id=int(row["participant_id"]),
                old_club_id=int(row["old_club_id"]),
                new_club_id=int(row["new_club_id"]),
                inherit_points=bool(row["inherit_points"]),
                inherit_results=bool(row["inherit_results"]),
                created_at=_dt(row["created_at"]),
            )
            for row in replacement_rows
        )
        if version is None:
            return SeasonStandingsData(
                season_id=season_id,
                participants=participants,
                replacements=replacements,
            )
        version_id = int(version["id"])
        rows = await self._db.fetchall(
            """
            SELECT m.id AS match_id, m.round_number, m.stage,
                   m.home_participant_id, m.away_participant_id,
                   r.id AS result_id, r.home_score AS result_home_score,
                   r.away_score AS result_away_score, r.kind AS result_kind,
                   r.confirmed_at AS result_confirmed_at
            FROM schedule_matches m
            LEFT JOIN match_results r ON r.match_id = m.id
            WHERE m.version_id = ? AND m.stage = 'regular'
            ORDER BY m.round_number, m.match_date, m.start_time, m.id
            """,
            (version_id,),
        )
        matches: list[StandingMatch] = []
        unconfirmed = 0
        last_round = 0
        for row in rows:
            last_round = max(last_round, int(row["round_number"]))
            if row["result_id"] is None:
                unconfirmed += 1
            matches.append(
                StandingMatch(
                    match_id=int(row["match_id"]),
                    round_number=int(row["round_number"]),
                    stage=row["stage"],
                    home_participant_id=row["home_participant_id"],
                    away_participant_id=row["away_participant_id"],
                    home_score=row["result_home_score"],
                    away_score=row["result_away_score"],
                    kind=row["result_kind"] or KIND_NORMAL,
                    confirmed_at=(
                        _dt(row["result_confirmed_at"])
                        if row["result_confirmed_at"]
                        else None
                    ),
                )
            )
        return SeasonStandingsData(
            season_id=season_id,
            participants=participants,
            matches=tuple(matches),
            replacements=replacements,
            total_regular_matches=len(matches),
            unconfirmed_regular=unconfirmed,
            last_regular_round=last_round,
            version_id=version_id,
        )

    async def get_standings_criteria(self, season_id: int) -> tuple[str, ...]:
        row = await self._db.fetchone(
            "SELECT criteria_json FROM standings_preferences WHERE season_id = ?", (season_id,)
        )
        if row is None:
            return DEFAULT_CRITERIA
        try:
            raw = json.loads(row["criteria_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            return DEFAULT_CRITERIA
        if not isinstance(raw, list):
            return DEFAULT_CRITERIA
        try:
            return normalize_criteria(raw)
        except StandingsError:
            return DEFAULT_CRITERIA

    async def save_standings_criteria(
        self, season_id: int, criteria: Sequence[str], actor_id: int | None = None
    ) -> tuple[str, ...]:
        normalized = normalize_criteria(criteria)
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            await tx.execute(
                "INSERT INTO standings_preferences (season_id, criteria_json, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(season_id) DO UPDATE SET "
                "criteria_json = excluded.criteria_json, updated_at = excluded.updated_at",
                (season_id, _dumps(list(normalized)), now),
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="standings_criteria_saved",
                entity_type="season",
                entity_id=season_id,
                season_id=season_id,
                summary="Изменены критерии сортировки таблицы",
                details={"criteria": list(normalized)},
            )
        return normalized

    # --- Публикации -------------------------------------------------------------

    async def save_result_publication(
        self,
        result_id: int,
        *,
        channel_id: str,
        method: str,
        status: str,
        message_id: int | None = None,
        publication_attempt_id: int | None = None,
        error: str | None = None,
        actor_id: int | None = None,
    ) -> None:
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            await tx.execute(
                "INSERT INTO result_publication_status (result_id, publication_type, channel_id, "
                "method, status, message_id, publication_attempt_id, error, updated_by, "
                "created_at, updated_at) VALUES (?, 'channel_post', ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                 "ON CONFLICT(result_id, publication_type, channel_id) DO UPDATE SET "
                "channel_id = excluded.channel_id, method = excluded.method, "
                "status = excluded.status, message_id = excluded.message_id, "
                "publication_attempt_id = excluded.publication_attempt_id, "
                "error = excluded.error, updated_by = excluded.updated_by, "
                "updated_at = excluded.updated_at",
                (
                    result_id,
                    channel_id,
                    method,
                    status,
                    message_id,
                    publication_attempt_id,
                    error,
                    actor_id,
                    now,
                    now,
                ),
            )

    async def get_result_publication(self, result_id: int, channel: str | None = None) -> ResultPublicationRecord | None:
        if channel is None and self._routing is not None:
            channel = str(self._routing.current.channel)
        row = await self._db.fetchone(
            "SELECT * FROM result_publication_status WHERE result_id = ? AND publication_type = 'channel_post'"
            " AND (? IS NULL OR channel_id = ?) ORDER BY id DESC LIMIT 1",
            (result_id, channel, channel),
        )
        return _publication_from_row(row) if row else None

    async def save_standings_publication(
        self,
        season_id: int,
        round_number: int | None,
        *,
        channel_id: str,
        method: str,
        status: str,
        message_id: int | None = None,
        publication_attempt_id: int | None = None,
        error: str | None = None,
        actor_id: int | None = None,
    ) -> int:
        return await self._db.execute(
            "INSERT INTO standings_publications (season_id, round_number, channel_id, method, "
            "status, message_id, publication_attempt_id, error, actor_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                season_id,
                round_number,
                channel_id,
                method,
                status,
                message_id,
                publication_attempt_id,
                error,
                actor_id,
                utc_now().isoformat(),
            ),
        )

    async def list_standings_publications(
        self, season_id: int, *, limit: int = 10, channel: str | None = None,
    ) -> list[dict[str, Any]]:
        if channel is None and self._routing is not None:
            channel = str(self._routing.current.channel)
        rows = await self._db.fetchall(
            "SELECT * FROM standings_publications WHERE season_id=? AND (? IS NULL OR channel_id=?) "
            "ORDER BY id DESC LIMIT ?",
            (season_id, channel, channel, max(1, min(int(limit), 50))),
        )
        return [dict(row) for row in rows]

    # --- Плей-офф ---------------------------------------------------------------

    async def playoff_state(self, season_id: int) -> PlayoffState:
        version = await self._db.fetchone(
            "SELECT id FROM schedule_versions WHERE season_id = ? AND status = 'current'",
            (season_id,),
        )
        if version is None:
            return PlayoffState(season_id=season_id)
        version_id = int(version["id"])
        tie_rows = await self._db.fetchall(
            """
            SELECT t.* FROM playoff_ties t
            JOIN playoff_stages st ON st.id = t.stage_id
            WHERE t.version_id = ?
            ORDER BY st.stage_index, t.tie_index, t.id
            """,
            (version_id,),
        )
        link_rows = await self._db.fetchall(
            "SELECT source_tie_id, target_tie_id, target_side FROM playoff_tie_links "
            "WHERE version_id = ?",
            (version_id,),
        )
        home_links = {
            int(row["target_tie_id"]): int(row["source_tie_id"])
            for row in link_rows
            if row["target_side"] == "home"
        }
        away_links = {
            int(row["target_tie_id"]): int(row["source_tie_id"])
            for row in link_rows
            if row["target_side"] == "away"
        }
        # Назначение участника очищает *_source_tie_id в playoff_ties, но структура
        # сетки хранится в playoff_tie_links — восстанавливаем ссылки для продвижения.
        ties = tuple(
            replace(
                tie,
                home_source_tie_id=(
                    tie.home_source_tie_id if tie.home_source_tie_id is not None else home_links.get(tie.id)
                ),
                away_source_tie_id=(
                    tie.away_source_tie_id if tie.away_source_tie_id is not None else away_links.get(tie.id)
                ),
            )
            for tie in (_tie_from_row(row) for row in tie_rows)
        )
        match_rows = await self._db.fetchall(
            "SELECT * FROM schedule_matches WHERE version_id = ? AND tie_id IS NOT NULL "
            "ORDER BY tie_id, leg_number, id",
            (version_id,),
        )
        grouped: dict[int, list[ScheduleMatchRecord]] = {}
        for row in match_rows:
            match = match_from_row(row)
            if match.tie_id is not None:
                grouped.setdefault(match.tie_id, []).append(match)
        matches_by_tie = {tie_id: tuple(items) for tie_id, items in grouped.items()}
        score_rows = await self._db.fetchall(
            """
            SELECT r.match_id, r.home_score, r.away_score, r.kind
            FROM match_results r
            JOIN schedule_matches m ON m.id = r.match_id
            WHERE m.version_id = ? AND m.tie_id IS NOT NULL
            """,
            (version_id,),
        )
        scores = {
            int(row["match_id"]): MatchScore(
                match_id=int(row["match_id"]),
                home_score=row["home_score"],
                away_score=row["away_score"],
                kind=row["kind"],
            )
            for row in score_rows
        }
        outcome_rows = await self._db.fetchall(
            "SELECT * FROM playoff_tie_outcomes WHERE version_id = ?", (version_id,)
        )
        outcomes = {
            int(row["tie_id"]): _outcome_from_row(row) for row in outcome_rows
        }
        data = await self.standings_data(season_id)
        standings = tuple(
            compute_standings(
                data.participants, data.matches, settings=await self._season_settings(season_id)
            )
        )
        return PlayoffState(
            season_id=season_id,
            version_id=version_id,
            ties=ties,
            matches_by_tie=matches_by_tie,
            scores_by_match=scores,
            outcomes=outcomes,
            standings=standings,
            unconfirmed_regular=data.unconfirmed_regular,
        )

    async def _season_settings(self, season_id: int):
        from database.league_repositories import SeasonRepository

        season = await SeasonRepository(self._db).get(season_id)
        if season is None:
            raise NotFoundError(f"Сезон #{season_id} не найден.")
        return season.settings

    async def evaluate_tie(self, season_id: int, tie_id: int):
        """Возвращает (tie, evaluation) для пары текущей версии расписания."""
        state = await self.playoff_state(season_id)
        for tie in state.ties:
            if tie.id == tie_id:
                evaluation = evaluate_tie(
                    tie,
                    state.matches_by_tie.get(tie.id, ()),
                    state.scores_by_match,
                    state.outcomes.get(tie.id),
                )
                return tie, evaluation, state
        raise NotFoundError(f"Пара плей-офф #{tie_id} не найдена в текущем расписании.")

    async def save_tie_outcome(
        self,
        tie_id: int,
        *,
        winner_participant_id: int,
        method: str,
        note: str = "",
        actor_id: int,
    ) -> PlayoffTieOutcomeRecord:
        if method not in TIE_METHODS:
            raise LeagueDataError(f"Неизвестный способ определения победителя: {method!r}.")
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            tie = await tx.fetchone(
                """
                SELECT t.*, v.status AS version_status, st.title AS stage_title
                FROM playoff_ties t
                JOIN schedule_versions v ON v.id = t.version_id
                JOIN playoff_stages st ON st.id = t.stage_id
                WHERE t.id = ?
                """,
                (tie_id,),
            )
            if tie is None:
                raise NotFoundError(f"Пара плей-офф #{tie_id} не найдена.")
            if tie["version_status"] != "current":
                raise InvalidStateError("Изменять исходы можно только в текущей версии расписания.")
            home_pid = tie["home_participant_id"]
            away_pid = tie["away_participant_id"]
            if home_pid is None or away_pid is None:
                raise InvalidStateError(
                    "В паре ещё не определены оба участника — сначала заполните сетку."
                )
            if winner_participant_id not in (home_pid, away_pid):
                raise InvalidStateError("Победитель должен быть участником этой пары.")
            match_rows = await tx.fetchall(
                "SELECT * FROM schedule_matches WHERE tie_id = ?", (tie_id,)
            )
            scores: dict[int, MatchScore] = {}
            for row in match_rows:
                result = await tx.fetchone(
                    "SELECT * FROM match_results WHERE match_id = ?", (int(row["id"]),)
                )
                if result is not None:
                    scores[int(row["id"])] = MatchScore(
                        match_id=int(row["id"]),
                        home_score=result["home_score"],
                        away_score=result["away_score"],
                        kind=result["kind"],
                    )
            tie_record = _tie_from_row(tie)
            matches = tuple(match_from_row(row) for row in match_rows)
            evaluation = evaluate_tie(tie_record, matches, scores, None)
            if method == METHOD_AGGREGATE:
                if not evaluation.decided or evaluation.method != METHOD_AGGREGATE:
                    raise InvalidStateError(
                        "По сумме матчей победитель не определён (или не все матчи сыграны). "
                        "Выберите серию пенальти или решение администратора."
                    )
                if winner_participant_id != evaluation.winner_participant_id:
                    raise InvalidStateError(
                        "Победитель по сумме матчей не совпадает с введённым — проверьте данные."
                    )
            loser_pid = away_pid if winner_participant_id == home_pid else home_pid
            existing = await tx.fetchone(
                "SELECT id FROM playoff_tie_outcomes WHERE tie_id = ?", (tie_id,)
            )
            if existing is not None:
                await tx.execute(
                    "UPDATE playoff_tie_outcomes SET winner_participant_id = ?, "
                    "loser_participant_id = ?, method = ?, home_total = ?, away_total = ?, "
                    "note = ?, confirmed_by = ?, confirmed_at = ? WHERE tie_id = ?",
                    (
                        winner_participant_id,
                        loser_pid,
                        method,
                        evaluation.home_total,
                        evaluation.away_total,
                        note.strip()[:300],
                        actor_id,
                        now,
                        tie_id,
                    ),
                )
            else:
                await tx.execute(
                    "INSERT INTO playoff_tie_outcomes (season_id, version_id, tie_id, "
                    "winner_participant_id, loser_participant_id, method, home_total, "
                    "away_total, note, confirmed_by, confirmed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(tie["season_id"]),
                        int(tie["version_id"]),
                        tie_id,
                        winner_participant_id,
                        loser_pid,
                        method,
                        evaluation.home_total,
                        evaluation.away_total,
                        note.strip()[:300],
                        actor_id,
                        now,
                    ),
                )
            summary = (
                f"Пара «{tie['title']}»: победитель — слот #{winner_participant_id} "
                f"({method}); общий счёт {evaluation.home_total}:{evaluation.away_total}"
            )
            await self._history_insert(
                tx,
                result_id=None,
                season_id=int(tie["season_id"]),
                match_id=int(match_rows[0]["id"]) if match_rows else 0,
                action="playoff_outcome",
                summary=summary,
                before={},
                after={
                    "tie_id": tie_id,
                    "winner_participant_id": winner_participant_id,
                    "method": method,
                    "home_total": evaluation.home_total,
                    "away_total": evaluation.away_total,
                },
                actor_id=actor_id,
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="playoff_outcome_saved",
                entity_type="playoff_tie",
                entity_id=tie_id,
                season_id=int(tie["season_id"]),
                summary=summary,
                details={"winner_participant_id": winner_participant_id, "method": method},
            )
        row = await self._db.fetchone(
            "SELECT * FROM playoff_tie_outcomes WHERE tie_id = ?", (tie_id,)
        )
        assert row is not None
        return _outcome_from_row(row)

    async def playoff_seed_preview(self, season_id: int):
        """Предпросмотр заполнения сетки по итоговым местам регулярки."""
        data = await self.standings_data(season_id)
        settings = await self._season_settings(season_id)
        standings = compute_standings(
            data.participants, data.matches, settings=settings
        )
        state = await self.playoff_state(season_id)
        return preview_seed_assignments(
            standings, state.ties, unconfirmed_regular=data.unconfirmed_regular
        ), state, standings

    async def confirm_playoff_participants(
        self, season_id: int, *, actor_id: int
    ) -> tuple[list[str], list[str]]:
        """Заполняет сеяные слоты существующей сетки по итоговым местам регулярки."""
        if self._schedule is None:
            raise RuntimeError("Репозиторий расписания не подключён.")
        preview, state, standings = await self.playoff_seed_preview(season_id)
        if preview.unconfirmed_regular:
            return [], list(preview.warnings)
        if not preview.assignments:
            return [], list(preview.warnings)
        if state.version_id is None:
            return [], ["У сезона нет текущей версии расписания."]
        names = {row.participant_id: row.label for row in standings}
        applied: list[str] = []
        for item in preview.assignments:
            await self._schedule.assign_playoff_participant(
                item.tie_id,
                side=item.side,
                participant_id=item.participant_id,
                actor_id=actor_id,
            )
            applied.append(
                f"Пара #{item.tie_id}: место №{item.seed} → «{names.get(item.participant_id, item.label)}»"
            )
        return applied, list(preview.warnings)

    async def advance_playoff_winners(
        self, season_id: int, *, actor_id: int
    ) -> list[str]:
        """Продвигает определённых победителей в следующие пары (без перезаписи занятых)."""
        if self._schedule is None:
            raise RuntimeError("Репозиторий расписания не подключён.")
        state = await self.playoff_state(season_id)
        if state.version_id is None:
            return []
        names = {row.participant_id: row.label for row in state.standings}
        ties: dict[int, PlayoffTieRecord] = {tie.id: tie for tie in state.ties}
        order = [tie.id for tie in state.ties]
        targets = next_tie_targets(state.ties)
        messages: list[str] = []
        for tie_id in order:
            tie = ties[tie_id]
            evaluation = evaluate_tie(
                tie,
                state.matches_by_tie.get(tie_id, ()),
                state.scores_by_match,
                state.outcomes.get(tie_id),
            )
            if not evaluation.decided or evaluation.winner_participant_id is None:
                continue
            winner = evaluation.winner_participant_id
            winner_name = names.get(winner, f"слот #{winner}")
            for target_tie_id, side in targets.get(tie_id, ()):
                target = ties.get(target_tie_id)
                if target is None:
                    continue
                current = target.home_participant_id if side == "home" else target.away_participant_id
                if current == winner:
                    continue
                if current is not None:
                    messages.append(
                        f"Пара «{target.title}»: слот {side} уже занят другим участником — "
                        f"победитель «{winner_name}» автоматически не заменяет его."
                    )
                    continue
                await self._schedule.assign_playoff_participant(
                    target_tie_id, side=side, participant_id=winner, actor_id=actor_id
                )
                ties[target_tie_id] = replace(
                    target,
                    **(
                        {"home_participant_id": winner}
                        if side == "home"
                        else {"away_participant_id": winner}
                    ),
                )
                messages.append(
                    f"Победитель пары «{tie.title}» — «{winner_name}» — переведён в пару "
                    f"«{target.title}» (слот {side})."
                )
        return messages

    async def history_by_match(self, match_id: int, *, limit: int = 10) -> list[ResultHistoryRecord]:
        rows = await self._db.fetchall(
            "SELECT * FROM match_result_history WHERE match_id = ? ORDER BY id DESC LIMIT ?",
            (match_id, max(1, min(int(limit), 50))),
        )
        return [_history_from_row(row) for row in rows]


    @staticmethod
    async def _formula(db: Database | Transaction, version: int | None = None) -> RatingFormula:
        row = await db.fetchone(
            "SELECT version, formula_json FROM rating_formulas"
            " WHERE (? IS NULL OR version = ?) ORDER BY version DESC LIMIT 1", (version, version),
        )
        if row is None:
            raise NotFoundError("Версия формулы рейтингов не найдена.")
        return RatingFormula(int(row["version"]), _json_dict(row["formula_json"]))

    async def rating_formula(self, version: int | None = None) -> RatingFormula:
        return await self._formula(self._db, version)

    async def save_rating_formula(self, values: dict, *, expected_version: int, actor_id: int) -> RatingFormula:
        values = validate_formula(values)
        async with self._db.transaction() as tx:
            current = await self._formula(tx)
            if current.version != expected_version:
                raise InvalidStateError("Формула изменилась. Откройте настройки заново.")
            version = await tx.execute(
                "INSERT INTO rating_formulas (formula_json, created_by) VALUES (?, ?)", (_dumps(values), actor_id),
            )
        return RatingFormula(version, values)

    async def _store_ratings(self, tx: Transaction, result_id: int, payload: DraftPayload) -> None:
        previous = await tx.fetchone("SELECT formula_version FROM match_ratings WHERE result_id = ?", (result_id,))
        version = previous["formula_version"] if previous else payload.ratings.get("version")
        formula = await self._formula(tx, version)
        snapshot = match_ratings(payload, formula)
        await tx.execute(
            "INSERT INTO match_ratings (result_id, formula_version, snapshot_json) VALUES (?, ?, ?)"
            " ON CONFLICT(result_id) DO UPDATE SET snapshot_json = excluded.snapshot_json",
            (result_id, formula.version, _dumps(snapshot)),
        )

    @staticmethod
    async def _apply_checkin_lineups(tx: Transaction, payload: DraftPayload) -> None:
        rows = await tx.fetchall(
            """SELECT l.side, l.players FROM automation_lineups l JOIN automation_jobs j ON j.id=l.job_id
               WHERE l.match_id=? AND l.state='accepted' AND j.state='sent'""", (payload.match_id,),
        )
        for side in ("home", "away"):
            imported = [player for player in payload.players_for(side) if player.note != "checkin"]
            row = next((row for row in rows if row["side"] == side), None)
            if row is None:
                payload.players[:] = [player for player in payload.players if player.team_side != side
                                      or player.note != "checkin" or player.goals or player.assists or player.saves]
                continue
            names = json.loads(row["players"])
            by_name = {nickname_key(item["nickname"]): item for item in names}
            side_players = payload.players_for(side)
            for player in side_players:
                item = by_name.get(nickname_key(player.nickname))
                if item and item["position"] and (not player.position or player.note == "checkin"):
                    player.position = item["position"]
                if item is None and player.note == "checkin" and not (player.goals or player.assists or player.saves):
                    payload.players.remove(player)
            if not imported:
                have = {nickname_key(player.nickname) for player in payload.players_for(side)}
                for item in names:
                    if nickname_key(item["nickname"]) not in have:
                        payload.players.append(PlayerDraft(
                            f"p{payload.next_player_index()}", item["nickname"], side,
                            position=item["position"], halves=(), note="checkin",
                        ))

    async def refresh_checkin_draft(self, match_id: int) -> None:
        async with self._db.transaction() as tx:
            row = await tx.fetchone("SELECT * FROM result_drafts WHERE match_id=?", (match_id,))
            if row is None:
                return
            original = _json_dict(row["payload_json"])
            payload = DraftPayload.from_dict(original, match_id=match_id)
            await self._apply_checkin_lineups(tx, payload)
            if payload.to_dict()["players"] == original.get("players", []):
                return
            payload.ratings = match_ratings(payload, await self._formula(tx, payload.ratings.get("version")))
            await tx.execute(
                "UPDATE result_drafts SET payload_json=?, revision=revision+1, updated_at=? WHERE id=?",
                (_dumps(payload.to_dict()), utc_now().isoformat(), row["id"]),
            )

    @staticmethod
    async def _rated_players(
        db: Database | Transaction, season_id: int, round_id: int | None = None,
    ) -> list[RatedAppearance]:
        rows = await db.fetchall(
            """SELECT r.id AS result_id, s.round_id, s.match_date, s.start_time, p.player_key, p.nickname,
                      p.position, p.team_side, p.goals, p.assists, p.saves, s.home_premium_emoji_id, s.away_premium_emoji_id,
                      hc.country_code AS home_country, ac.country_code AS away_country, mr.snapshot_json
               FROM match_ratings mr JOIN match_results r ON r.id = mr.result_id
               JOIN schedule_matches s ON s.id = r.match_id
               JOIN match_player_stats p ON p.result_id = r.id
               LEFT JOIN clubs hc ON hc.id = r.home_club_id
               LEFT JOIN clubs ac ON ac.id = r.away_club_id
               WHERE r.season_id = ? AND r.kind = 'normal' AND (? IS NULL OR s.round_id = ?)""",
            (season_id, round_id, round_id),
        )
        snapshots: dict[int, dict] = {}
        result = []
        for row in rows:
            result_id = row["result_id"]
            if result_id not in snapshots:
                snapshots[result_id] = _json_dict(row["snapshot_json"]).get("players", {})
            tally = snapshots[result_id].get(row["player_key"])
            if tally is not None:
                side = row["team_side"]
                result.append(RatedAppearance(
                    result_id=result_id, player_key=row["player_key"], round_id=row["round_id"],
                    nickname=row["nickname"], position=row["position"], rating=tally["value"],
                    raw=Decimal(tally["raw"]), played_at=f"{row['match_date']}T{row['start_time']}",
                    emoji_id=row[f"{side}_premium_emoji_id"], flag=flag_for_country_code(row[f"{side}_country"]),
                    goals=row["goals"], assists=row["assists"], saves=row["saves"],
                ))
        return result

    async def rated_players(self, season_id: int, round_id: int | None = None) -> list[RatedAppearance]:
        return await self._rated_players(self._db, season_id, round_id)

    async def award_choices(self, round_id: int) -> dict[str, str]:
        row = await self._db.fetchone("SELECT choices_json FROM round_award_choices WHERE round_id = ?", (round_id,))
        return _json_dict(row["choices_json"]) if row else {}

    async def set_award_choice(self, season_id: int, round_id: int, slot: str, key: str | None) -> None:
        async with self._db.transaction() as tx:
            row = await tx.fetchone("SELECT choices_json FROM round_award_choices WHERE round_id = ?", (round_id,))
            choices = _json_dict(row["choices_json"]) if row else {}
            if key is None:
                choices.pop(slot, None)
            else:
                players = await self._rated_players(tx, season_id, round_id)
                candidate = next((player for player in award_candidates(players, slot) if player.key == key), None)
                if candidate is None:
                    raise InvalidStateError("Игрок недоступен для этой награды.")
                identities = {player.key: player.identity for player in players}
                if slot != "mvp" and any(
                    other not in ("mvp", slot) and identities.get(value) == candidate.identity
                    for other, value in choices.items()
                ):
                    raise InvalidStateError("Игрок уже выбран для другой позиции сборной.")
                choices[slot] = key
            await tx.execute(
                "INSERT INTO round_award_choices (round_id, choices_json) VALUES (?, ?)"
                " ON CONFLICT(round_id) DO UPDATE SET choices_json = excluded.choices_json",
                (round_id, _dumps(choices)),
            )

def current_utc() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


__all__ = ["ResultsRepository", "current_utc"]
