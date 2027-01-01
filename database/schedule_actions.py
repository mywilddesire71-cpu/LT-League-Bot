"""Операции над расписанием Phase 03: ручное редактирование, переносы, отмена.

Все массовые изменения выполняются в одной транзакции SQLite, пишут историю
в schedule_change_history и защищают завершённые/ожидающие результата/
отменённые матчи от автоматического изменения.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any

from database.db import Database, Transaction
from database.league_repositories import (
    InvalidStateError,
    LeagueDataError,
    NotFoundError,
    SeasonRecord,
    _audit_insert,
    utc_now,
)
from database.schedule_records import (
    ScheduleHistoryRecord,
    ScheduleMatchRecord,
    ScheduleVersionRecord,
    match_from_row,
    snapshot_match,
)
from services.league_models import MAX_YEAR, MIN_YEAR, SeasonSettings, format_date
from services.schedule_generator import (
    compute_kickoff_utc,
    compute_lineup_deadline_utc,
    is_date_blocked,
    next_game_day,
)
from services.schedule_models import (
    EDITABLE_MATCH_STATUSES,
    MATCH_STATUS_CANCELLED,
    MATCH_STATUS_POSTPONED,
    MATCH_STATUS_SCHEDULED,
    SCHEDULE_CHANGE_ACTIONS,
    ChangePreview,
    MatchChange,
    ScheduleConflictError,
    ScheduleError,
)

UNSET = object()

OP_SWAP = "swap_times"
OP_EDIT = "edit"
OP_POSTPONE_MATCH = "postpone_match"
OP_POSTPONE_ROUND = "postpone_round"
OP_SHIFT_SEASON = "shift_season"
OP_RESERVE = "reserve"
OP_INTERVAL = "interval"
OP_START_TIME = "start_time"
OP_SEASON_START = "season_start"

_OP_ACTIONS: dict[str, str] = {
    OP_SWAP: "match_times_swapped",
    OP_EDIT: "match_edited",
    OP_POSTPONE_MATCH: "match_postponed",
    OP_POSTPONE_ROUND: "round_postponed",
    OP_SHIFT_SEASON: "season_shifted",
    OP_RESERVE: "match_reserve",
    OP_INTERVAL: "interval_changed",
    OP_START_TIME: "start_time_changed",
    OP_SEASON_START: "season_start_changed",
}
_OP_TITLES: dict[str, str] = {
    OP_SWAP: "Обмен временем двух матчей",
    OP_EDIT: "Ручное изменение матча",
    OP_POSTPONE_MATCH: "Перенос матча",
    OP_POSTPONE_ROUND: "Перенос тура",
    OP_SHIFT_SEASON: "Сдвиг оставшейся части сезона",
    OP_RESERVE: "Перенос на резервный день",
    OP_INTERVAL: "Изменение интервала между будущими матчами",
    OP_START_TIME: "Изменение времени начала игрового дня",
    OP_SEASON_START: "Новая дата начала сезона и сдвиг расписания",
}


@dataclass(frozen=True, slots=True)
class _MatchUpdate:
    match_id: int
    new_date: date
    new_time: time
    status: str
    stadium_id: int | None
    stadium_name: str
    original_date: date | None
    original_time: time | None
    kickoff_at: datetime
    lineup_deadline_at: datetime
    changed: bool


@dataclass(frozen=True, slots=True)
class _OperationPlan:
    action: str
    title: str
    summary: str
    changes: tuple[MatchChange, ...]
    updates: tuple[_MatchUpdate, ...]
    conflicts: tuple[str, ...]
    blocked: tuple[str, ...]
    protected_count: int
    new_start: date | None = None


def _start_date(raw: Any) -> date:
    value = _parse_date_param(raw, title="Дата начала сезона")
    if not MIN_YEAR <= value.year <= MAX_YEAR:
        raise ScheduleError(f"Год начала сезона должен быть в диапазоне {MIN_YEAR}–{MAX_YEAR}.")
    return value


def _start_signature(season: SeasonRecord, version: ScheduleVersionRecord, plan: _OperationPlan) -> list:
    return [
        version.id, season.start_date.isoformat(), [
            [row.match_id, row.old_date.isoformat(), row.old_time.isoformat(), row.old_status, row.new_date.isoformat()]
            for row in plan.changes
        ],
    ]


def _swap_signature(version: ScheduleVersionRecord, plan: _OperationPlan) -> list:
    return [
        version.id,
        [[item.match_id, item.old_date.isoformat(), item.old_time.isoformat(), item.old_status]
         for item in plan.changes],
        [[item.match_id, item.kickoff_at.isoformat(), item.lineup_deadline_at.isoformat()]
         for item in plan.updates],
    ]


def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _time_from_minutes(value: int) -> time | None:
    if value < 0 or value >= 24 * 60:
        return None
    return time(value // 60, value % 60)


def _shift_skipping_blocked(value: date, delta: int, settings: SeasonSettings) -> date:
    """Сдвигает дату на delta игровых дней, пропуская выходные и резерв."""
    remaining = abs(delta)
    step = 1 if delta > 0 else -1
    cursor = value
    found = 0
    while found < remaining:
        cursor += timedelta(days=step)
        if is_date_blocked(cursor, settings, use_reserve_dates=True) is None:
            found += 1
    return cursor


def _parse_time_param(raw: Any, *, title: str = "Время") -> time:
    if isinstance(raw, time):
        return raw
    if isinstance(raw, str):
        try:
            hours, minutes = raw.split(":")
            return time(int(hours), int(minutes))
        except (ValueError, AttributeError):
            pass
    raise ScheduleError(f"{title}: укажите время в формате ЧЧ:ММ.")


def _parse_date_param(raw: Any, *, title: str = "Дата") -> date:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    raise ScheduleError(f"{title}: укажите дату в формате ГГГГ-ММ-ДД.")


class ScheduleActionsMixin:
    _db: Database

    # --- Публичный API операций --------------------------------------------

    async def preview_operation(
        self, season_id: int, params: dict[str, Any]
    ) -> ChangePreview:
        season, version, matches, settings = await self._operation_context(self._db, season_id)
        plan = self._build_plan(season, version, settings, matches, params)
        if plan.new_start is not None:
            params = {**params, "start_signature": _start_signature(season, version, plan)}
        if params.get("op") == OP_SWAP:
            params = {**params, "swap_signature": _swap_signature(version, plan)}
        return self._to_preview(plan, params)

    async def change_start_without_schedule(
        self, season_id: int, new_date: date, expected: date, *, actor_id: int,
    ) -> None:
        new_start = _start_date(new_date)
        async with self._db.transaction() as tx:
            season = await self._load_season(tx, season_id)
            if season.status not in ("draft", "active"):
                raise InvalidStateError("Изменить дату можно только для черновика или активного сезона.")
            if season.start_date != expected or await self._fetch_current_version(tx, season_id) is not None:
                raise InvalidStateError("Дата или расписание изменились. Откройте предпросмотр заново.")
            await tx.execute("UPDATE seasons SET start_date=?, updated_at=? WHERE id=?",
                             (new_start.isoformat(), utc_now().isoformat(), season_id))
            await _audit_insert(
                tx, actor_id=actor_id, action="season_start_changed", entity_type="season", entity_id=season_id,
                season_id=season_id, summary="Изменена дата начала сезона",
                details={"old": expected.isoformat(), "new": new_start.isoformat()},
            )

    async def apply_operation(
        self, season_id: int, params: dict[str, Any], *, actor_id: int
    ) -> ScheduleHistoryRecord:
        async with self._db.transaction() as tx:
            season, version, matches, settings = await self._operation_context(
                tx, season_id
            )
            plan = self._build_plan(season, version, settings, matches, params)
            if plan.blocked:
                raise ScheduleError(" ".join(plan.blocked))
            if plan.conflicts:
                raise ScheduleConflictError(" ".join(plan.conflicts))
            if plan.new_start and params.get("start_signature") != _start_signature(season, version, plan):
                raise InvalidStateError("Расписание изменилось. Откройте предпросмотр заново.")
            if params.get("op") == OP_SWAP and params.get("swap_signature") != _swap_signature(version, plan):
                raise InvalidStateError("Расписание изменилось. Откройте предпросмотр заново.")
            if not plan.changes and not plan.new_start:
                raise ScheduleError("Изменения не выбраны: расписание останется прежним.")
            by_id = {item.id: item for item in matches}
            before = [snapshot_match(by_id[update.match_id]) for update in plan.updates]
            now = utc_now().isoformat()
            before_meta, after_meta = {}, {}
            if plan.new_start:
                before_meta["season_start"] = season.start_date.isoformat()
                after_meta["season_start"] = plan.new_start.isoformat()
                await tx.execute("UPDATE seasons SET start_date=?, updated_at=? WHERE id=?",
                                 (plan.new_start.isoformat(), now, season_id))
            for update in plan.updates:
                await tx.execute(
                    """
                    UPDATE schedule_matches SET
                        match_date = ?, start_time = ?, kickoff_at = ?, lineup_deadline_at = ?,
                        status = ?, stadium_id = ?, stadium_name = ?,
                        original_date = ?, original_time = ?, updated_at = ?
                    WHERE id = ? AND season_id = ? AND status IN ('scheduled', 'postponed')
                    """,
                    (
                        update.new_date.isoformat(),
                        update.new_time.strftime("%H:%M"),
                        update.kickoff_at.isoformat(),
                        update.lineup_deadline_at.isoformat(),
                        update.status,
                        update.stadium_id,
                        update.stadium_name,
                        update.original_date.isoformat() if update.original_date else None,
                        update.original_time.strftime("%H:%M") if update.original_time else None,
                        now,
                        update.match_id,
                        season_id,
                    ),
                )
            after: list[dict[str, Any]] = []
            for update in plan.updates:
                refreshed = await self._load_match(tx, update.match_id)
                if refreshed is not None:
                    after.append(snapshot_match(refreshed))
            changes_payload = [
                {
                    "match_id": item.match_id,
                    "round_number": item.round_number,
                    "home_label": item.home_label,
                    "away_label": item.away_label,
                    "old_date": item.old_date.isoformat(),
                    "old_time": item.old_time.strftime("%H:%M"),
                    "new_date": item.new_date.isoformat(),
                    "new_time": item.new_time.strftime("%H:%M"),
                    "old_status": item.old_status,
                    "new_status": item.new_status,
                    "note": item.note,
                }
                for item in plan.changes
            ]
            history_id = await self._insert_history(
                tx,
                season_id=season_id,
                version_id=version.id,
                action=plan.action,
                summary=plan.summary,
                changes=changes_payload,
                before={"matches": before, **before_meta},
                after={"matches": after, **after_meta},
                undoable=True,
                actor_id=actor_id,
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action=plan.action,
                entity_type="schedule",
                entity_id=version.id,
                season_id=season_id,
                summary=plan.summary,
                details={"history_id": history_id, "matches": len(plan.updates)},
            )
        entry = await self.history_entry(history_id)
        assert entry is not None
        return entry

    async def preview_edit_match(
        self,
        season_id: int,
        match_id: int,
        *,
        match_date: date | None = None,
        start_time: time | None = None,
        stadium_id: Any = UNSET,
        stadium_name: str | None = None,
    ) -> ChangePreview:
        params: dict[str, Any] = {"op": OP_EDIT, "match_id": match_id}
        if match_date is not None:
            params["match_date"] = match_date
        if start_time is not None:
            params["start_time"] = start_time
        if stadium_id is not UNSET:
            params["stadium_id"] = stadium_id
            params["stadium_name"] = stadium_name
        return await self.preview_operation(season_id, params)

    async def edit_match(
        self,
        season_id: int,
        match_id: int,
        *,
        actor_id: int,
        match_date: date | None = None,
        start_time: time | None = None,
        stadium_id: Any = UNSET,
        stadium_name: str | None = None,
    ) -> ScheduleHistoryRecord:
        params: dict[str, Any] = {"op": OP_EDIT, "match_id": match_id}
        if match_date is not None:
            params["match_date"] = match_date
        if start_time is not None:
            params["start_time"] = start_time
        if stadium_id is not UNSET:
            params["stadium_id"] = stadium_id
            params["stadium_name"] = stadium_name
        return await self.apply_operation(season_id, params, actor_id=actor_id)

    async def preview_postpone_match(
        self,
        season_id: int,
        match_id: int,
        new_date: date,
        new_time: time | None = None,
    ) -> ChangePreview:
        params: dict[str, Any] = {
            "op": OP_POSTPONE_MATCH,
            "match_id": match_id,
            "new_date": new_date,
        }
        if new_time is not None:
            params["new_time"] = new_time
        return await self.preview_operation(season_id, params)

    async def postpone_match(
        self,
        season_id: int,
        match_id: int,
        new_date: date,
        *,
        actor_id: int,
        new_time: time | None = None,
    ) -> ScheduleHistoryRecord:
        params: dict[str, Any] = {
            "op": OP_POSTPONE_MATCH,
            "match_id": match_id,
            "new_date": new_date,
        }
        if new_time is not None:
            params["new_time"] = new_time
        return await self.apply_operation(season_id, params, actor_id=actor_id)

    async def preview_postpone_round(
        self, season_id: int, round_number: int, new_date: date
    ) -> ChangePreview:
        return await self.preview_operation(
            season_id,
            {"op": OP_POSTPONE_ROUND, "round_number": round_number, "new_date": new_date},
        )

    async def postpone_round(
        self, season_id: int, round_number: int, new_date: date, *, actor_id: int
    ) -> ScheduleHistoryRecord:
        return await self.apply_operation(
            season_id,
            {"op": OP_POSTPONE_ROUND, "round_number": round_number, "new_date": new_date},
            actor_id=actor_id,
        )

    async def preview_shift_season(
        self, season_id: int, delta_days: int, *, from_date: date | None = None
    ) -> ChangePreview:
        params: dict[str, Any] = {"op": OP_SHIFT_SEASON, "delta_days": delta_days}
        if from_date is not None:
            params["from_date"] = from_date
        return await self.preview_operation(season_id, params)

    async def shift_season(
        self,
        season_id: int,
        delta_days: int,
        *,
        actor_id: int,
        from_date: date | None = None,
    ) -> ScheduleHistoryRecord:
        params: dict[str, Any] = {"op": OP_SHIFT_SEASON, "delta_days": delta_days}
        if from_date is not None:
            params["from_date"] = from_date
        return await self.apply_operation(season_id, params, actor_id=actor_id)

    async def preview_reserve(
        self,
        season_id: int,
        reserve_date: date,
        *,
        match_id: int | None = None,
        round_number: int | None = None,
    ) -> ChangePreview:
        params: dict[str, Any] = {
            "op": OP_RESERVE,
            "reserve_date": reserve_date,
        }
        if match_id is not None:
            params["match_id"] = match_id
        if round_number is not None:
            params["round_number"] = round_number
        return await self.preview_operation(season_id, params)

    async def move_to_reserve(
        self,
        season_id: int,
        reserve_date: date,
        *,
        actor_id: int,
        match_id: int | None = None,
        round_number: int | None = None,
    ) -> ScheduleHistoryRecord:
        params: dict[str, Any] = {"op": OP_RESERVE, "reserve_date": reserve_date}
        if match_id is not None:
            params["match_id"] = match_id
        if round_number is not None:
            params["round_number"] = round_number
        return await self.apply_operation(season_id, params, actor_id=actor_id)

    async def preview_change_interval(
        self,
        season_id: int,
        new_interval_minutes: int,
        *,
        from_date: date | None = None,
    ) -> ChangePreview:
        params: dict[str, Any] = {
            "op": OP_INTERVAL,
            "new_interval_minutes": new_interval_minutes,
        }
        if from_date is not None:
            params["from_date"] = from_date
        return await self.preview_operation(season_id, params)

    async def change_interval(
        self,
        season_id: int,
        new_interval_minutes: int,
        *,
        actor_id: int,
        from_date: date | None = None,
    ) -> ScheduleHistoryRecord:
        params: dict[str, Any] = {
            "op": OP_INTERVAL,
            "new_interval_minutes": new_interval_minutes,
        }
        if from_date is not None:
            params["from_date"] = from_date
        return await self.apply_operation(season_id, params, actor_id=actor_id)

    async def preview_change_day_start(
        self,
        season_id: int,
        new_start_time: time,
        *,
        from_date: date | None = None,
    ) -> ChangePreview:
        params: dict[str, Any] = {"op": OP_START_TIME, "new_start_time": new_start_time}
        if from_date is not None:
            params["from_date"] = from_date
        return await self.preview_operation(season_id, params)

    async def change_day_start(
        self,
        season_id: int,
        new_start_time: time,
        *,
        actor_id: int,
        from_date: date | None = None,
    ) -> ScheduleHistoryRecord:
        params: dict[str, Any] = {"op": OP_START_TIME, "new_start_time": new_start_time}
        if from_date is not None:
            params["from_date"] = from_date
        return await self.apply_operation(season_id, params, actor_id=actor_id)

    # --- Контекст и план -----------------------------------------------------

    async def _operation_context(
        self, executor: Database | Transaction, season_id: int
    ) -> tuple[
        SeasonRecord,
        ScheduleVersionRecord,
        list[ScheduleMatchRecord],
        SeasonSettings,
    ]:
        season = await self._load_season(executor, season_id)
        row = await self._fetch_current_version(executor, season_id)
        if row is None:
            raise InvalidStateError("У сезона ещё нет сгенерированного расписания.")
        version = self._version_record(row)
        settings = self._merge_reserve_settings(season.settings, version.reserve_dates)
        matches = await self._load_matches(executor, version.id)
        return season, version, matches, settings

    def _build_plan(
        self,
        season: SeasonRecord,
        version: ScheduleVersionRecord,
        settings: SeasonSettings,
        matches: list[ScheduleMatchRecord],
        params: dict[str, Any],
    ) -> _OperationPlan:
        op = str(params.get("op", ""))
        if op not in _OP_ACTIONS:
            raise ScheduleError(f"Неизвестная операция расписания: {op!r}.")
        action = _OP_ACTIONS[op]
        title = _OP_TITLES[op]
        by_id = {item.id: item for item in matches}
        conflicts: list[str] = []
        blocked: list[str] = []
        protected_count = 0
        targets: dict[int, _MatchUpdate] = {}
        summary_parts: list[str] = []
        new_start: date | None = None

        def update_for(
            match: ScheduleMatchRecord,
            *,
            new_date: date | None = None,
            new_time: time | None = None,
            stadium_id: Any = UNSET,
            stadium_name: Any = UNSET,
        ) -> _MatchUpdate:
            nd = new_date or match.match_date
            nt = new_time or match.start_time
            moved = nd != match.match_date or nt != match.start_time
            orig_date = match.original_date
            orig_time = match.original_time
            status = match.status
            if moved:
                if orig_date is None:
                    orig_date = match.match_date
                if orig_time is None:
                    orig_time = match.start_time
                base_date = orig_date or match.match_date
                base_time = orig_time or match.start_time
                status = (
                    MATCH_STATUS_SCHEDULED
                    if (nd == base_date and nt == base_time)
                    else MATCH_STATUS_POSTPONED
                )
            new_stadium_id = match.stadium_id if stadium_id is UNSET else stadium_id
            new_stadium_name = (
                match.stadium_name if stadium_name is UNSET else (stadium_name or "")
            )
            kickoff = compute_kickoff_utc(nd, nt, settings.timezone)
            deadline = compute_lineup_deadline_utc(kickoff, settings.lineup_deadline_minutes)
            changed = (
                nd != match.match_date
                or nt != match.start_time
                or status != match.status
                or new_stadium_id != match.stadium_id
                or new_stadium_name != match.stadium_name
            )
            return _MatchUpdate(
                match_id=match.id,
                new_date=nd,
                new_time=nt,
                status=status,
                stadium_id=new_stadium_id,
                stadium_name=new_stadium_name,
                original_date=orig_date,
                original_time=orig_time,
                kickoff_at=kickoff,
                lineup_deadline_at=deadline,
                changed=changed,
            )

        def add_single(match_id: Any, builder: Any) -> None:
            nonlocal protected_count
            try:
                mid = int(match_id)
            except (TypeError, ValueError) as exc:
                raise ScheduleError("Не указан матч для изменения.") from exc
            match = by_id.get(mid)
            if match is None:
                raise NotFoundError(f"Матч #{mid} не найден в текущем расписании сезона.")
            if not match.is_editable:
                protected_count += 1
                blocked.append(
                    f"Матч #{match.id} ({match.home_label} — {match.away_label}, "
                    f"{format_date(match.match_date)}) имеет статус "
                    f"«{match.status_label}»: изменять его запрещено."
                )
                return
            targets[match.id] = builder(match)

        def add_round(round_number: Any, builder: Any) -> int:
            nonlocal protected_count
            try:
                rn = int(round_number)
            except (TypeError, ValueError) as exc:
                raise ScheduleError("Не указан тур для изменения.") from exc
            round_matches = [item for item in matches if item.round_number == rn]
            if not round_matches:
                raise NotFoundError(f"Тур #{rn} не найден в текущем расписании сезона.")
            editable = [item for item in round_matches if item.is_editable]
            protected_count += len(round_matches) - len(editable)
            if not editable:
                blocked.append(
                    f"В туре #{rn} нет матчей, доступных для изменения: все матчи уже "
                    "завершены, ожидают результата или отменены."
                )
            for match in editable:
                targets[match.id] = builder(match)
            return len(editable)

        def from_date_param() -> date:
            raw = params.get("from_date")
            if raw is not None:
                return _parse_date_param(raw, title="Дата начала изменений")
            editable_dates = [item.match_date for item in matches if item.is_editable]
            if not editable_dates:
                return date.today()
            return min(editable_dates)

        if op == OP_SWAP:
            first = by_id.get(params.get("first_id"))
            second = by_id.get(params.get("second_id"))
            if first is None or second is None:
                raise NotFoundError("Оба матча должны быть в текущем расписании сезона.")
            if first.id == second.id or first.round_id != second.round_id:
                raise ScheduleError("Выберите два разных матча одного тура.")
            now = utc_now()
            if any(not match.is_editable or match.kickoff_at <= now for match in (first, second)):
                raise ScheduleError("Оба матча должны быть запланированы и ещё не начаться.")
            for match, slot in ((first, second), (second, first)):
                update = update_for(match, new_date=slot.match_date, new_time=slot.start_time)
                if update.kickoff_at <= now:
                    raise ScheduleError("Новый слот уже начался.")
                targets[match.id] = replace(
                    update, status=match.status, original_date=match.original_date, original_time=match.original_time,
                )
        elif op == OP_EDIT:

            def build_edit(match: ScheduleMatchRecord) -> _MatchUpdate:
                new_date = params.get("match_date")
                new_time = params.get("start_time")
                parsed_date = (
                    _parse_date_param(new_date, title="Новая дата") if new_date else None
                )
                parsed_time = (
                    _parse_time_param(new_time, title="Новое время") if new_time else None
                )
                new_stadium_id: Any = UNSET
                new_stadium_name: Any = UNSET
                if "stadium_id" in params:
                    raw_sid = params.get("stadium_id")
                    if raw_sid in (None, "", 0):
                        new_stadium_id = None
                        new_stadium_name = ""
                    else:
                        try:
                            sid = int(raw_sid)
                        except (TypeError, ValueError) as exc:
                            raise ScheduleError("Некорректный стадион.") from exc
                        new_stadium_id = sid
                        new_stadium_name = str(params.get("stadium_name") or "")
                if parsed_date is None and parsed_time is None and new_stadium_id is UNSET:
                    blocked.append("Не выбрано ни одного изменения матча.")
                return update_for(
                    match,
                    new_date=parsed_date,
                    new_time=parsed_time,
                    stadium_id=new_stadium_id,
                    stadium_name=new_stadium_name,
                )

            add_single(params.get("match_id"), build_edit)

        elif op == OP_POSTPONE_MATCH:
            raw_date = params.get("new_date")
            parsed_date = _parse_date_param(raw_date, title="Новая дата матча")
            raw_time = params.get("new_time")
            parsed_time = _parse_time_param(raw_time, title="Новое время") if raw_time else None

            def build_match(match: ScheduleMatchRecord) -> _MatchUpdate:
                return update_for(match, new_date=parsed_date, new_time=parsed_time)

            add_single(params.get("match_id"), build_match)

        elif op == OP_POSTPONE_ROUND:
            raw_date = params.get("new_date")
            parsed_date = _parse_date_param(raw_date, title="Новая дата тура")
            reason = is_date_blocked(parsed_date, settings, use_reserve_dates=True)
            if reason:
                conflicts.append(
                    f"Дата {format_date(parsed_date)} не подходит для старта тура: {reason}."
                )
            round_number = params.get("round_number")
            try:
                rn = int(round_number)
            except (TypeError, ValueError) as exc:
                raise ScheduleError("Не указан тур для переноса.") from exc
            round_matches = [item for item in matches if item.round_number == rn]
            old_dates = sorted({item.match_date for item in round_matches})
            date_map: dict[date, date] = {}
            cursor = parsed_date
            for index, old_date in enumerate(old_dates):
                if index > 0:
                    cursor = _shift_skipping_blocked(cursor, 1, settings)
                date_map[old_date] = cursor

            def build_round(match: ScheduleMatchRecord) -> _MatchUpdate:
                return update_for(match, new_date=date_map[match.match_date])

            add_round(round_number, build_round)

        elif op == OP_SEASON_START:
            new_start = _start_date(params.get("new_date"))
            if season.status not in ("draft", "active"):
                blocked.append("Изменить дату можно только для черновика или активного сезона.")
            if new_start == season.start_date:
                blocked.append("Выбранная дата уже сохранена.")
            offset = new_start - season.start_date
            editable = [match for match in matches if match.is_editable]
            protected_count = len(matches) - len(editable)
            last_played = max((match.match_date for match in matches if match.status in ("finished", "awaiting_result")),
                              default=new_start)
            shifted_days: dict[date, date] = {}
            cursor = max(new_start, last_played)
            for day in sorted({item.match_date for item in editable}):
                shifted = next_game_day(max(day + offset, cursor), settings)
                shifted_days[day] = shifted
                cursor = shifted + timedelta(days=1)
            for match in editable:
                targets[match.id] = update_for(match, new_date=shifted_days[match.match_date])

        elif op == OP_SHIFT_SEASON:
            try:
                delta = int(params.get("delta_days", 0))
            except (TypeError, ValueError) as exc:
                raise ScheduleError("Сдвиг сезона должен быть целым числом дней.") from exc
            if delta == 0:
                blocked.append("Сдвиг на 0 дней не меняет расписание.")
            from_date = from_date_param()
            affected = [
                item
                for item in matches
                if item.match_date >= from_date and item.is_editable
            ]
            protected_count = sum(
                1 for item in matches if item.match_date >= from_date and not item.is_editable
            )
            if not affected:
                blocked.append(
                    f"После {format_date(from_date)} нет будущих матчей, доступных для сдвига."
                )

            def build_shift(match: ScheduleMatchRecord) -> _MatchUpdate:
                return update_for(
                    match, new_date=_shift_skipping_blocked(match.match_date, delta, settings)
                )

            for item in affected:
                targets[item.id] = build_shift(item)

        elif op == OP_RESERVE:
            raw_date = params.get("reserve_date")
            reserve_date = _parse_date_param(raw_date, title="Резервная дата")
            if reserve_date in set(settings.off_dates):
                blocked.append(
                    f"Дата {format_date(reserve_date)} отмечена как выходная и не может "
                    "быть резервным днём."
                )
            elif reserve_date not in set(settings.reserve_dates):
                reserved = ", ".join(format_date(item) for item in settings.reserve_dates)
                blocked.append(
                    f"Дата {format_date(reserve_date)} не входит в резервные даты версии "
                    f"расписания ({reserved or 'список пуст'})."
                )

            def build_reserve(match: ScheduleMatchRecord) -> _MatchUpdate:
                return update_for(match, new_date=reserve_date)

            if params.get("match_id") is not None:
                add_single(params.get("match_id"), build_reserve)
            elif params.get("round_number") is not None:
                add_round(params.get("round_number"), build_reserve)
            else:
                blocked.append("Не указано, что перенести на резервный день: матч или тур.")

        elif op == OP_INTERVAL:
            try:
                new_interval = int(params.get("new_interval_minutes", 0))
            except (TypeError, ValueError) as exc:
                raise ScheduleError("Интервал должен быть целым числом минут.") from exc
            if new_interval < 1 or new_interval > 720:
                blocked.append("Интервал между матчами должен быть от 1 до 720 минут.")
            from_date = from_date_param()
            affected = [
                item
                for item in matches
                if item.match_date >= from_date and item.is_editable
            ]
            protected_count = sum(
                1 for item in matches if item.match_date >= from_date and not item.is_editable
            )
            by_date: dict[date, list[ScheduleMatchRecord]] = defaultdict(list)
            for item in affected:
                by_date[item.match_date].append(item)
            if not affected:
                blocked.append(
                    f"После {format_date(from_date)} нет будущих матчей для изменения интервала."
                )
            for day, day_matches in sorted(by_date.items()):
                ordered = sorted(day_matches, key=lambda item: (item.start_time, item.id))
                first_min = _minutes(ordered[0].start_time)
                for index, match in enumerate(ordered):
                    slot = first_min + index * new_interval
                    value = _time_from_minutes(slot)
                    if value is None:
                        conflicts.append(
                            f"{format_date(day)}: матч #{match.id} не помещается в сутки "
                            f"при интервале {new_interval} мин."
                        )
                        continue
                    targets[match.id] = update_for(match, new_time=value)
            summary_parts.append(f"новый интервал {new_interval} мин")

        elif op == OP_START_TIME:
            raw_start = params.get("new_start_time")
            new_day_time = _parse_time_param(raw_start, title="Время начала игрового дня")
            from_date = from_date_param()
            affected = [
                item
                for item in matches
                if item.match_date >= from_date and item.is_editable
            ]
            protected_count = sum(
                1 for item in matches if item.match_date >= from_date and not item.is_editable
            )
            by_date = defaultdict(list)
            for item in affected:
                by_date[item.match_date].append(item)
            if not affected:
                blocked.append(
                    f"После {format_date(from_date)} нет будущих матчей для изменения "
                    "времени начала."
                )
            for day, day_matches in sorted(by_date.items()):
                first_min = min(_minutes(item.start_time) for item in day_matches)
                delta_min = _minutes(new_day_time) - first_min
                for match in day_matches:
                    value = _time_from_minutes(_minutes(match.start_time) + delta_min)
                    if value is None:
                        conflicts.append(
                            f"{format_date(day)}: матч #{match.id} выходит за пределы суток "
                            f"при начале дня {new_day_time.strftime('%H:%M')}."
                        )
                        continue
                    targets[match.id] = update_for(match, new_time=value)
            summary_parts.append(f"начало игрового дня {new_day_time.strftime('%H:%M')}")

        else:  # pragma: no cover - защищено проверкой выше
            raise ScheduleError(f"Операция {op!r} не поддерживается.")

        # Убираем незатронутые матчи.
        updates = [update for update in targets.values() if update.changed]

        _validate_targets(
            settings, matches, updates, conflicts, enforce_day_start=(op != OP_START_TIME)
        )

        changes: list[MatchChange] = []
        for update in sorted(
            updates, key=lambda item: (item.new_date, item.new_time, item.match_id)
        ):
            match = by_id[update.match_id]
            if (
                match.match_date == update.new_date
                and match.start_time == update.new_time
                and match.status == update.status
            ):
                if (
                    match.stadium_id != update.stadium_id
                    or match.stadium_name != update.stadium_name
                ):
                    old_stadium = match.stadium_name or "без стадиона"
                    new_stadium = update.stadium_name or "без стадиона"
                    note = f"стадион: {old_stadium} → {new_stadium}"
                else:
                    note = ""
            else:
                note = ""
            changes.append(
                MatchChange(
                    match_id=match.id,
                    round_number=match.round_number,
                    old_date=match.match_date,
                    old_time=match.start_time,
                    new_date=update.new_date,
                    new_time=update.new_time,
                    home_label=match.home_label,
                    away_label=match.away_label,
                    old_status=match.status,
                    new_status=update.status,
                    note=note,
                )
            )

        if op == OP_EDIT and len(changes) == 1:
            change = changes[0]
            summary_parts.append(
                f"матч #{change.match_id}: {format_date(change.old_date)} "
                f"{change.old_time.strftime('%H:%M')} → {format_date(change.new_date)} "
                f"{change.new_time.strftime('%H:%M')}"
            )
            if change.note:
                summary_parts.append(change.note)
        elif op in (OP_POSTPONE_MATCH, OP_RESERVE) and len(changes) == 1:
            change = changes[0]
            summary_parts.append(
                f"матч #{change.match_id} ({change.home_label} — {change.away_label}): "
                f"{format_date(change.old_date)} {change.old_time.strftime('%H:%M')} → "
                f"{format_date(change.new_date)} {change.new_time.strftime('%H:%M')}"
            )
        elif op == OP_POSTPONE_ROUND:
            summary_parts.append(
                f"тур #{params.get('round_number')} → {format_date(parsed_date)} "
                f"(матчей: {len(changes)})"
            )
        elif op == OP_SEASON_START:
            assert new_start is not None
            summary_parts.append(
                f"начало сезона {format_date(season.start_date)} → {format_date(new_start)}; "
                f"матчей к сдвигу: {len(changes)}"
            )
        elif op == OP_SHIFT_SEASON:
            summary_parts.append(
                f"сдвиг на {params.get('delta_days')} игровых дн. с {format_date(from_date)} "
                f"(матчей: {len(changes)})"
            )
        elif op == OP_RESERVE and len(changes) > 1:
            summary_parts.append(
                f"тур #{params.get('round_number')} на резервный день "
                f"{format_date(reserve_date)} (матчей: {len(changes)})"
            )
        if op in (OP_INTERVAL, OP_START_TIME):
            summary_parts.append(f"затронуто матчей: {len(changes)}")
        summary = (
            f"{title}: " + "; ".join(part for part in summary_parts if part)
            if summary_parts
            else title
        )
        return _OperationPlan(
            action=action,
            title=title,
            summary=summary,
            changes=tuple(changes),
            updates=tuple(updates),
            conflicts=tuple(conflicts),
            blocked=tuple(blocked),
            protected_count=protected_count,
            new_start=new_start,
        )

    def _to_preview(self, plan: _OperationPlan, params: dict[str, Any]) -> ChangePreview:
        notes: list[str] = []
        if plan.blocked:
            notes.append("Применение невозможно:")
            notes.extend(f"• {item}" for item in plan.blocked)
        if plan.conflicts:
            notes.append("Обнаружены конфликты:")
            notes.extend(f"• {item}" for item in plan.conflicts)
        if plan.protected_count and not plan.blocked:
            notes.append(
                f"Защищённых матчей (завершённые/ожидающие результата/отменённые), "
                f"которые не будут изменены: {plan.protected_count}."
            )
        return ChangePreview(
            action=plan.action,
            title=plan.title,
            summary=plan.summary,
            changes=plan.changes,
            conflicts=plan.conflicts,
            blocked=plan.blocked,
            protected_count=plan.protected_count,
            extra={"notes": notes, "params": params, "season_start_changed": plan.new_start is not None},
        )

    # --- Отмена последнего изменения ---------------------------------------

    async def undo_last(
        self, season_id: int, *, actor_id: int, history_id: int | None = None
    ) -> ScheduleHistoryRecord:
        async with self._db.transaction() as tx:
            season = await self._load_season(tx, season_id)
            version_row = await self._fetch_current_version(tx, season_id)
            if version_row is None:
                raise InvalidStateError("У сезона нет текущей версии расписания.")
            version_id = int(version_row["id"])
            if history_id is not None:
                row = await tx.fetchone(
                    "SELECT * FROM schedule_change_history WHERE id = ? AND season_id = ?",
                    (history_id, season_id),
                )
            else:
                row = await tx.fetchone(
                    """
                    SELECT * FROM schedule_change_history
                    WHERE season_id = ? AND version_id = ? AND undoable = 1
                      AND undone_at IS NULL
                    ORDER BY id DESC LIMIT 1
                    """,
                    (season_id, version_id),
                )
            if row is None:
                raise InvalidStateError("Нет доступного изменения расписания для отмены.")
            entry = await self._history_from_row(row)
            if not entry.undoable:
                raise InvalidStateError("Это изменение нельзя отменить.")
            if entry.is_undone:
                raise InvalidStateError("Это изменение уже отменено.")
            latest_row = await tx.fetchone(
                """
                SELECT id FROM schedule_change_history
                WHERE season_id = ? AND version_id = ? AND undoable = 1
                  AND undone_at IS NULL
                ORDER BY id DESC LIMIT 1
                """,
                (season_id, version_id),
            )
            if latest_row is None or int(latest_row["id"]) != entry.id:
                raise InvalidStateError(
                    "Отменить можно только последнее изменение расписания: "
                    "сначала отмените более новые изменения."
                )
            if entry.version_id != version_id:
                raise InvalidStateError(
                    "Отменить можно только изменение текущей версии расписания."
                )
            snapshots = entry.before.get("matches")
            old_start = entry.before.get("season_start")
            if not isinstance(snapshots, list) or (not snapshots and not old_start):
                raise LeagueDataError("В истории изменения нет данных для отмены.")
            if old_start and entry.after.get("season_start") != season.start_date.isoformat():
                raise InvalidStateError("Дата начала уже изменена. Повторно откройте историю расписания.")
            updates: list[tuple[dict[str, Any], ScheduleMatchRecord]] = []
            swap = entry.action == _OP_ACTIONS[OP_SWAP]
            swapped_slots = {item["id"]: (item["match_date"], item["start_time"])
                             for item in entry.after.get("matches", [])} if swap else {}
            for raw in snapshots:
                if not isinstance(raw, dict) or "id" not in raw:
                    raise LeagueDataError("Повреждён снимок матча в истории расписания.")
                current = await self._load_match(tx, int(raw["id"]))
                if current is None:
                    raise ScheduleError(
                        f"Матч #{raw['id']} из истории больше не существует; отмена невозможна."
                    )
                if current.is_protected:
                    raise InvalidStateError(
                        f"Нельзя отменить изменение: матч #{current.id} "
                        f"({current.home_label} — {current.away_label}) уже имеет статус "
                        f"«{current.status_label}» и защищён от автоматического изменения."
                    )
                if swap:
                    slot = (current.match_date.isoformat(), current.start_time.strftime("%H:%M"))
                    if current.kickoff_at <= utc_now() or slot != swapped_slots.get(current.id):
                        raise InvalidStateError("Матч уже начался или его время изменилось. Отмена обмена невозможна.")
                    restored = compute_kickoff_utc(
                        date.fromisoformat(raw["match_date"]), time.fromisoformat(raw["start_time"]),
                        season.settings.timezone,
                    )
                    if restored <= utc_now():
                        raise InvalidStateError("Исходный слот уже начался. Отмена обмена невозможна.")
                    raw = {**snapshot_match(current), "match_date": raw["match_date"], "start_time": raw["start_time"]}
                updates.append((raw, current))
            now = utc_now().isoformat()
            changes_payload: list[dict[str, Any]] = []
            before_payload: list[dict[str, Any]] = []
            for raw, current in updates:
                restored_date = date.fromisoformat(str(raw["match_date"]))
                restored_time = time.fromisoformat(str(raw["start_time"]))
                restored_status = str(raw.get("status") or MATCH_STATUS_SCHEDULED)
                if restored_status not in EDITABLE_MATCH_STATUSES:
                    restored_status = MATCH_STATUS_SCHEDULED
                stadium_id = raw.get("stadium_id")
                stadium_name = str(raw.get("stadium_name") or "")
                orig_date = raw.get("original_date")
                orig_time = raw.get("original_time")
                before_payload.append(snapshot_match(current))
                restored_kickoff = compute_kickoff_utc(
                    restored_date, restored_time, season.settings.timezone
                )
                restored_deadline = compute_lineup_deadline_utc(
                    restored_kickoff, season.settings.lineup_deadline_minutes
                )
                await tx.execute(
                    """
                    UPDATE schedule_matches SET
                        match_date = ?, start_time = ?, kickoff_at = ?, lineup_deadline_at = ?,
                        status = ?, stadium_id = ?, stadium_name = ?,
                        original_date = ?, original_time = ?, updated_at = ?
                    WHERE id = ? AND season_id = ?
                    """,
                    (
                        restored_date.isoformat(),
                        restored_time.strftime("%H:%M"),
                        restored_kickoff.isoformat(),
                        restored_deadline.isoformat(),
                        restored_status,
                        stadium_id,
                        stadium_name,
                        str(orig_date) if orig_date else None,
                        str(orig_time) if orig_time else None,
                        now,
                        current.id,
                        season_id,
                    ),
                )
                changes_payload.append(
                    {
                        "match_id": current.id,
                        "round_number": current.round_number,
                        "home_label": current.home_label,
                        "away_label": current.away_label,
                        "old_date": current.match_date.isoformat(),
                        "old_time": current.start_time.strftime("%H:%M"),
                        "new_date": restored_date.isoformat(),
                        "new_time": restored_time.strftime("%H:%M"),
                        "old_status": current.status,
                        "new_status": restored_status,
                        "note": f"отмена изменения #{entry.id}",
                    }
                )
            if old_start:
                await tx.execute("UPDATE seasons SET start_date=?, updated_at=? WHERE id=?", (old_start, now, season_id))
            await tx.execute(
                "UPDATE schedule_change_history SET undone_at = ?, undone_by = ? WHERE id = ?",
                (now, actor_id, entry.id),
            )
            after_payload: list[dict[str, Any]] = []
            for _raw, current in updates:
                refreshed = await self._load_match(tx, current.id)
                if refreshed is not None:
                    after_payload.append(snapshot_match(refreshed))
            previous_label = SCHEDULE_CHANGE_ACTIONS.get(entry.action, entry.action)
            summary = f"Отменено изменение расписания #{entry.id} ({previous_label}): {entry.summary}"
            new_history_id = await self._insert_history(
                tx,
                season_id=season_id,
                version_id=version_id,
                action="undo",
                summary=summary,
                changes=changes_payload,
                before={"matches": before_payload, "undo_of": entry.id},
                after={"matches": after_payload},
                undoable=False,
                actor_id=actor_id,
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="schedule_undo",
                entity_type="schedule",
                entity_id=version_id,
                season_id=season_id,
                summary=summary,
                details={"history_id": new_history_id, "undo_of": entry.id},
            )
        record = await self.history_entry(new_history_id)
        assert record is not None
        return record

    async def undo_preview(self, season_id: int) -> tuple[ScheduleHistoryRecord | None, str]:
        """Возвращает последнее отменяемое изменение и причину, почему отмена невозможна."""
        entry = await self.last_undoable(season_id)
        if entry is None:
            return None, "Нет доступного изменения расписания для отмены."
        version = await self.get_current_version(season_id)
        if version is None or entry.version_id != version.id:
            return entry, "Последнее изменение относится к архивной версии расписания."
        snapshots = entry.before.get("matches")
        if not isinstance(snapshots, list) or not snapshots:
            return entry, "В истории изменения нет данных для отмены."
        for raw in snapshots:
            if not isinstance(raw, dict) or "id" not in raw:
                return entry, "Повреждён снимок матча в истории расписания."
            match = await self.get_match(int(raw["id"]))
            if match is None:
                return entry, f"Матч #{raw['id']} больше не существует."
            if entry.action == _OP_ACTIONS[OP_SWAP] and match.kickoff_at <= utc_now():
                return entry, "Один из матчей уже начался. Отмена обмена невозможна."
            if match.is_protected:
                return (
                    entry,
                    f"Матч #{match.id} уже имеет статус «{match.status_label}» и защищён "
                    "от автоматического изменения.",
                )
        return entry, ""

    # --- Снятие клуба: отмена будущих матчей --------------------------------

    async def assign_playoff_participant(
        self,
        tie_id: int,
        *,
        side: str,
        participant_id: int,
        actor_id: int | None = None,
    ) -> None:
        """Интерфейс будущего автозаполнения: назначает участника на сторону пары.

        Заменяет текстовый плейсхолдер («Победитель четвертьфинала» и т.п.)
        в будущих матчах пары на реальный клуб, сохраняя ID слота участника.
        """
        if side not in ("home", "away"):
            raise ScheduleError("Сторона пары должна быть 'home' или 'away'.")
        now = utc_now().isoformat()
        async with self._db.transaction() as tx:
            tie = await tx.fetchone(
                """
                SELECT t.*, st.title AS stage_title, v.status AS version_status
                FROM playoff_ties t
                JOIN playoff_stages st ON st.id = t.stage_id
                JOIN schedule_versions v ON v.id = t.version_id
                WHERE t.id = ?
                """,
                (tie_id,),
            )
            if tie is None:
                raise NotFoundError(f"Пара плей-офф #{tie_id} не найдена.")
            if tie["version_status"] != "current":
                raise InvalidStateError("Заполнять можно только пары текущей версии расписания.")
            participant = await tx.fetchone(
                """
                SELECT p.id, p.club_id, c.full_name, c.premium_emoji_id,
                       c.stadium_id, COALESCE(st.name, '') AS stadium_name
                FROM season_participants p
                JOIN clubs c ON c.id = p.club_id
                LEFT JOIN stadiums st ON st.id = c.stadium_id
                WHERE p.id = ? AND p.season_id = ? AND p.status = 'active'
                """,
                (participant_id, tie["season_id"]),
            )
            if participant is None:
                raise InvalidStateError("Участник не найден или не активен в этом сезоне.")
            old_label = tie[f"{side}_label"]
            await tx.execute(
                f"UPDATE playoff_ties SET {side}_participant_id = ?, {side}_label = ?, "
                f"{side}_seed = NULL, {side}_source_tie_id = NULL WHERE id = ?",
                (participant_id, participant["full_name"], tie_id),
            )
            rows = await tx.fetchall(
                "SELECT * FROM schedule_matches WHERE tie_id = ? "
                "AND status IN ('scheduled', 'postponed')",
                (tie_id,),
            )
            assigned = 0
            for row in rows:
                sets: list[str] = []
                params: list[Any] = []
                for match_side in ("home", "away"):
                    if row[f"{match_side}_label"] != old_label:
                        continue
                    sets.extend(
                        [
                            f"{match_side}_participant_id = ?",
                            f"{match_side}_club_id = ?",
                            f"{match_side}_label = ?",
                            f"{match_side}_premium_emoji_id = ?",
                        ]
                    )
                    params.extend(
                        [
                            participant_id,
                            participant["club_id"],
                            participant["full_name"],
                            participant["premium_emoji_id"],
                        ]
                    )
                    if match_side == "home":
                        sets.extend(["stadium_id = ?", "stadium_name = ?"])
                        params.extend([participant["stadium_id"], participant["stadium_name"]])
                if sets:
                    sets.append("updated_at = ?")
                    params.append(now)
                    params.append(row["id"])
                    await tx.execute(
                        f"UPDATE schedule_matches SET {', '.join(sets)} WHERE id = ?",
                        tuple(params),
                    )
                    assigned += 1
            summary = (
                f"Слот плей-офф «{old_label}» заполнен клубом "
                f"«{participant['full_name']}» (слот #{participant_id})"
            )
            await self._insert_history(
                tx,
                season_id=tie["season_id"],
                version_id=tie["version_id"],
                action="playoff_participant_assigned",
                summary=summary,
                changes=[],
                before={"tie_id": tie_id, "side": side, "label": old_label},
                after={
                    "participant_id": participant_id,
                    "club_id": participant["club_id"],
                    "matches_updated": assigned,
                },
                undoable=False,
                actor_id=actor_id,
            )
            await _audit_insert(
                tx,
                actor_id=actor_id,
                action="playoff_participant_assigned",
                entity_type="playoff_tie",
                entity_id=tie_id,
                season_id=tie["season_id"],
                summary=summary,
                details={"side": side, "participant_id": participant_id},
            )

    async def cancel_future_matches_for_participant(
        self, participant_id: int, *, actor_id: int, reason: str = ""
    ) -> list[ScheduleMatchRecord]:
        """Отменяет будущие матчи слота участника во всех текущих версиях.

        Завершённые и ожидающие результата матчи не меняются. История пишется
        отдельно для каждого затронутого сезона.
        """
        now = utc_now().isoformat()
        cancelled_ids: list[int] = []
        async with self._db.transaction() as tx:
            rows = await tx.fetchall(
                """
                SELECT m.* FROM schedule_matches m
                JOIN schedule_versions v ON v.id = m.version_id AND v.status = 'current'
                WHERE (m.home_participant_id = ? OR m.away_participant_id = ?)
                  AND m.status IN ('scheduled', 'postponed')
                ORDER BY m.season_id, m.match_date, m.start_time, m.id
                """,
                (participant_id, participant_id),
            )
            matches = [match_from_row(row) for row in rows]
            by_season: dict[int, list[ScheduleMatchRecord]] = defaultdict(list)
            for item in matches:
                by_season[item.season_id].append(item)
            for season_id, season_matches in by_season.items():
                version_ids = sorted({item.version_id for item in season_matches})
                before = [snapshot_match(item) for item in season_matches]
                changes_payload: list[dict[str, Any]] = []
                for item in season_matches:
                    await tx.execute(
                        "UPDATE schedule_matches SET status = ?, updated_at = ? "
                        "WHERE id = ? AND status IN ('scheduled', 'postponed')",
                        (MATCH_STATUS_CANCELLED, now, item.id),
                    )
                    cancelled_ids.append(item.id)
                    changes_payload.append(
                        {
                            "match_id": item.id,
                            "round_number": item.round_number,
                            "home_label": item.home_label,
                            "away_label": item.away_label,
                            "old_date": item.match_date.isoformat(),
                            "old_time": item.start_time.strftime("%H:%M"),
                            "new_date": item.match_date.isoformat(),
                            "new_time": item.start_time.strftime("%H:%M"),
                            "old_status": item.status,
                            "new_status": MATCH_STATUS_CANCELLED,
                            "note": "снятие клуба",
                        }
                    )
                after = []
                for item in season_matches:
                    refreshed = await self._load_match(tx, item.id)
                    if refreshed is not None:
                        after.append(snapshot_match(refreshed))
                summary = (
                    f"Снятие слота участника #{participant_id}: отменено будущих матчей "
                    f"{len(season_matches)}"
                )
                if reason:
                    summary += f" ({reason})"
                history_id = await self._insert_history(
                    tx,
                    season_id=season_id,
                    version_id=version_ids[0] if len(version_ids) == 1 else None,
                    action="participant_withdrawn",
                    summary=summary,
                    changes=changes_payload,
                    before={"matches": before, "participant_id": participant_id},
                    after={"matches": after, "participant_id": participant_id},
                    undoable=False,
                    actor_id=actor_id,
                )
                await _audit_insert(
                    tx,
                    actor_id=actor_id,
                    action="participant_withdrawn",
                    entity_type="participant",
                    entity_id=participant_id,
                    season_id=season_id,
                    summary=summary,
                    details={
                        "history_id": history_id,
                        "cancelled_matches": len(season_matches),
                        "reason": reason,
                    },
                )
        if not cancelled_ids:
            return []
        placeholders = ", ".join("?" for _ in cancelled_ids)
        rows = await self._db.fetchall(
            f"SELECT * FROM schedule_matches WHERE id IN ({placeholders}) ORDER BY id",
            tuple(cancelled_ids),
        )
        return [match_from_row(row) for row in rows]


def _validate_targets(
    settings: SeasonSettings,
    matches: list[ScheduleMatchRecord],
    updates: list[_MatchUpdate],
    conflicts: list[str],
    *,
    enforce_day_start: bool = True,
) -> None:
    """Проверяет лимит матчей в день, занятость клубов и границы суток."""
    if not updates:
        return
    updated_at = {item.match_id: item for item in updates}
    updated_ids = set(updated_at)
    day_start = _minutes(settings.game_day_start)
    interval = settings.match_interval_minutes
    day_limit = settings.max_matches_per_day

    # Границы времени и суток.
    for update in updates:
        minutes = _minutes(update.new_time)
        if enforce_day_start and minutes < day_start:
            conflicts.append(
                f"Матч #{update.match_id}: время "
                f"{update.new_time.strftime('%H:%M')} раньше начала игрового дня "
                f"{settings.game_day_start.strftime('%H:%M')}."
            )
        elif minutes + interval > 24 * 60:
            conflicts.append(
                f"Матч #{update.match_id}: время "
                f"{update.new_time.strftime('%H:%M')} не помещается в сутки "
                f"с учётом интервала {interval} мин."
            )

    # Оверлей состояния расписания после применения изменений.
    overlay: list[tuple[ScheduleMatchRecord, date, time, str]] = []
    for item in matches:
        update = updated_at.get(item.id)
        if update is not None:
            overlay.append((item, update.new_date, update.new_time, update.status))
        else:
            overlay.append((item, item.match_date, item.start_time, item.status))

    changed_dates = {u.new_date for u in updates} | {
        item.match_date for item in matches if item.id in updated_ids
    }
    per_day: dict[date, int] = defaultdict(int)
    for _match, day, _t, status in overlay:
        if status != MATCH_STATUS_CANCELLED:
            per_day[day] += 1
    for day in sorted(changed_dates):
        count = per_day.get(day, 0)
        if count > day_limit:
            conflicts.append(
                f"На {format_date(day)} приходится матчей: {count}, "
                f"а максимум в день — {day_limit}."
            )

    # Занятость участников: два матча одного слота не могут идти одновременно.
    participant_slots: dict[int, list[tuple[date, int, ScheduleMatchRecord]]] = defaultdict(list)
    labels: dict[int, str] = {}
    for match, day, start, status in overlay:
        if status == MATCH_STATUS_CANCELLED:
            continue
        for pid, label in (
            (match.home_participant_id, match.home_label),
            (match.away_participant_id, match.away_label),
        ):
            if pid is None:
                continue
            participant_slots[pid].append((day, _minutes(start), match))
            if match.id in updated_ids:
                labels[pid] = label
    reported: set[tuple[int, int]] = set()
    for pid, entries in participant_slots.items():
        entries.sort(key=lambda item: (item[0], item[1], item[2].id))
        for index in range(len(entries) - 1):
            day_a, start_a, match_a = entries[index]
            day_b, start_b, match_b = entries[index + 1]
            if day_a != day_b:
                continue
            if abs(start_b - start_a) >= interval:
                continue
            if match_a.id == match_b.id:
                continue
            if match_a.id not in updated_ids and match_b.id not in updated_ids:
                continue
            key = (min(match_a.id, match_b.id), max(match_a.id, match_b.id))
            if key in reported:
                continue
            reported.add(key)
            label = labels.get(pid, f"участник #{pid}")
            conflicts.append(
                f"Участник «{label}» {format_date(day_a)} играет два матча одновременно: "
                f"#{match_a.id} в {time(start_a // 60, start_a % 60).strftime('%H:%M')} "
                f"и #{match_b.id} в {time(start_b // 60, start_b % 60).strftime('%H:%M')}."
            )
