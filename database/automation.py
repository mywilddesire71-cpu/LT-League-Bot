"""Durable job and lineup storage for Phase 06."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from database.db import Database, Transaction
from services.automation import PlannedJob
from services.entities import FormattedMessage
from services.result_models import nickname_key


class LineupConflict(ValueError):
    """A player cannot be assigned to both clubs in a match."""


class AutomationRepository:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.dispatch_lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.scope = ""

    def _key(self, key: str) -> str:
        return f"{self.scope}|{key}" if self.scope else key

    async def options(self) -> dict[int, dict[str, int]]:
        result: dict[int, dict[str, int]] = {}
        for row in await self.db.fetchall("SELECT * FROM automation_options"):
            result.setdefault(row["season_id"], {})[row["kind"]] = row["owner_id"]
        return result

    async def enable(self, season_id: int, kind: str, owner: int, enabled: bool) -> None:
        if enabled:
            await self.db.execute(
                "INSERT INTO automation_options VALUES (?,?,?) ON CONFLICT(season_id,kind)"
                " DO UPDATE SET owner_id=excluded.owner_id", (season_id, kind, owner),
            )
        else:
            await self.db.execute("DELETE FROM automation_options WHERE season_id=? AND kind=?", (season_id, kind))

    async def active_seasons(self) -> set[int]:
        rows = await self.db.fetchall(
            """SELECT season_id FROM automation_options
               UNION SELECT j.season_id FROM automation_jobs j
               LEFT JOIN schedule_matches m ON m.id=j.match_id
               WHERE j.state IN ('queued','retry','ready') OR (j.state='stale' AND j.stale_marked=0)
                  OR (j.kind='checkin' AND j.state='sent' AND COALESCE(m.status,'')<>'finished')"""
        )
        return {row["season_id"] for row in rows}

    async def reconcile(
        self, season_id: int, plan: Sequence[PlannedJob], enabled: Mapping[str, int],
        valid_checkins: set[str], valid_round_days: set[tuple[int, str]], now: datetime,
    ) -> None:
        planned = {self._key(item.key): item for item in plan}
        valid_checkins = {self._key(key) for key in valid_checkins}
        instant = now.isoformat()
        async with self.db.transaction() as tx:
            rows = await tx.fetchall(
                """SELECT id, task_key, kind, round_id, state, due_at, deadline, text IS NULL AS never_built
                   FROM automation_jobs WHERE season_id=? AND scope=? AND
                   state IN ('queued','retry','ready','sent','inactive','stale','uncertain','failed','cancelled','expired')
                   ORDER BY id""",
                (season_id, self.scope),
            )
            existing = {row["task_key"].partition("~")[0]: row for row in rows}
            for row in rows:
                kind, key, state = row["kind"], row["task_key"].partition("~")[0], row["state"]
                if kind == "checkin" and state == "sent" and key not in valid_checkins:
                    await tx.execute("UPDATE automation_jobs SET state='stale', retry_at=NULL WHERE id=?", (row["id"],))
                    continue
                if state not in ("queued", "retry", "ready"):
                    continue
                cancel = kind not in enabled or (
                    kind == "checkin" and key not in valid_checkins
                ) or (kind == "awards" and (row["round_id"], key.rsplit(":", 1)[-1]) not in valid_round_days)
                expired = row["deadline"] is not None and row["deadline"] <= instant
                if cancel or expired:
                    await tx.execute(
                        "UPDATE automation_jobs SET state=?, error=? WHERE id=?",
                        ("expired" if expired else "inactive", "Матч уже начался" if expired else "Расписание или настройки изменились",
                         row["id"]),
                    )
            for key, job in planned.items():
                if job.kind not in enabled or (job.deadline and job.deadline <= now):
                    continue
                owner = enabled[job.kind]
                due = job.due.isoformat()
                previous = existing.get(key)
                if previous is None or previous["state"] == "stale":
                    task_key = key if previous is None else f"{key}~{previous['id']}"
                    await tx.execute(
                        """INSERT INTO automation_jobs
                           (task_key,season_id,kind,match_id,round_id,owner_id,due_at,deadline,scope)
                           VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(task_key) DO NOTHING""",
                        (task_key, season_id, job.kind, job.match_id, job.round_id, owner, due,
                         job.deadline.isoformat() if job.deadline else None, self.scope),
                    )
                else:
                    row = previous
                    if row["state"] == "inactive" or (row["state"] in ("queued", "retry")
                                                       and row["due_at"] != due and row["never_built"]):
                        await tx.execute(
                            """UPDATE automation_jobs SET due_at=?, owner_id=?, state='queued', error=NULL,
                               retry_at=NULL WHERE id=?""", (due, owner, row["id"]),
                        )

    async def recover(self) -> None:
        # A crash can happen after Telegram accepts the send. Never blindly replay it.
        await self.db.execute(
            "UPDATE automation_jobs SET state='uncertain', error='Перезапуск во время отправки' WHERE state='sending'"
        )

    async def get(self, job_id: int) -> Any:
        return await self.db.fetchone("SELECT * FROM automation_jobs WHERE id=? AND scope=?", (job_id, self.scope))

    async def jobs(self, season_id: int, *, history: bool = False) -> list:
        where = ("state NOT IN ('queued','retry','ready')" if history else "state IN ('queued','retry','ready')")
        order = "due_at DESC, id DESC" if history else "due_at, id"
        return await self.db.fetchall(
            f"SELECT * FROM automation_jobs WHERE season_id=? AND scope=? AND {where} ORDER BY {order} LIMIT 20",
            (season_id, self.scope),
        )

    async def due(self, now: datetime) -> list:
        instant = now.isoformat()
        return await self.db.fetchall(
            """SELECT * FROM automation_jobs WHERE
               scope=? AND ((state IN ('queued','retry') AND COALESCE(retry_at,due_at)<=?)
               OR (state='stale' AND stale_marked=0 AND (retry_at IS NULL OR retry_at<=?)))
               ORDER BY COALESCE(retry_at,due_at),id LIMIT 20""", (self.scope, instant, instant),
        )

    async def next_due(self) -> datetime | None:
        row = await self.db.fetchone(
            """SELECT MIN(COALESCE(retry_at,due_at)) AS due FROM automation_jobs
               WHERE scope=? AND state IN ('queued','retry')""", (self.scope,)
        )
        return datetime.fromisoformat(row["due"]) if row and row["due"] else None

    async def ready(self) -> list:
        return await self.db.fetchall("SELECT * FROM automation_jobs WHERE state='ready' AND scope=? ORDER BY id", (self.scope,))

    async def checkin_occurrence(self, match_id: int, kickoff: datetime) -> Any:
        key = self._key(f"checkin:{match_id}:{kickoff.isoformat()}")
        return await self.db.fetchone(
            "SELECT * FROM automation_jobs WHERE task_key=? OR task_key GLOB ? ORDER BY id DESC LIMIT 1",
            (key, key + "~*"),
        )

    async def ensure_manual_checkin(self, facts: Any, kickoff: datetime, now: datetime, actor_id: int) -> Any:
        row = await self.checkin_occurrence(facts.match_id, kickoff)
        if row is not None and row["state"] != "stale":
            return row
        key = self._key(f"checkin:{facts.match_id}:{kickoff.isoformat()}")
        if row:
            key += f"~{row['id']}"
        job_id = await self.db.execute(
            """INSERT INTO automation_jobs
               (task_key,season_id,kind,match_id,round_id,owner_id,due_at,deadline,state,scope)
               VALUES (?,?,'checkin',?,?,?,?,?,'inactive',?)""",
            (key, facts.season_id, facts.match_id, facts.round_id, actor_id, now.isoformat(), kickoff.isoformat(), self.scope),
        )
        return await self.get(job_id)

    async def claim(
        self, job_id: int, revision: int, now: datetime, message: FormattedMessage, *, approval: bool = False,
        manual: bool = False,
    ) -> bool:
        allowed = ("ready",) if approval else ("queued", "retry", "inactive", "failed", "cancelled") if manual else ("queued", "retry")
        instant = now.isoformat()
        async with self.db.transaction() as tx:
            row = await tx.fetchone("SELECT * FROM automation_jobs WHERE id=?", (job_id,))
            if (not row or row["scope"] != self.scope or row["state"] not in allowed or row["revision"] != revision
                    or (row["deadline"] and row["deadline"] <= instant)
                    or (manual and row["kind"] != "checkin")
                    or (not manual and not await tx.fetchone(
                        "SELECT 1 FROM automation_options WHERE season_id=? AND kind=?",
                        (row["season_id"], row["kind"]),
                    ))):
                return False
            await tx.execute(
                "UPDATE automation_jobs SET state='sending', attempts=attempts+1, text=?, entities=? WHERE id=?",
                (message.text, message.entities_json(), job_id),
            )
            return True

    async def finish(
        self, job_id: int, state: str, *, error: str | None = None, retry_at: datetime | None = None,
        channel_id: str | None = None, message_id: int | None = None,
    ) -> None:
        await self.db.execute(
            """UPDATE automation_jobs SET state=?, error=?, retry_at=?, channel_id=?, message_id=?
               WHERE id=? AND state='sending'""",
            (state, error, retry_at.isoformat() if retry_at else None, channel_id, message_id, job_id),
        )

    async def save_preview(self, row: Any, message: FormattedMessage, warning: str, stamp: str) -> None:
        entities = message.entities_json()
        if (row["state"], row["text"], row["entities"], row["warning"], row["source_stamp"]) == (
            "ready", message.text, entities, warning, stamp,
        ):
            return
        await self.db.execute(
            """UPDATE automation_jobs SET state='ready', text=?, entities=?, warning=?, error=NULL,
               source_stamp=?, retry_at=NULL, revision=revision+1
               WHERE id=? AND revision=? AND state IN ('queued','retry','ready')""",
            (message.text, entities, warning, stamp, row["id"], row["revision"]),
        )

    async def notify_result(self, job_id: int, revision: int, error: str | None = None) -> None:
        await self.db.execute(
            """UPDATE automation_jobs SET notified_revision=CASE WHEN ? IS NULL THEN ? ELSE notified_revision END,
               error=? WHERE id=? AND revision=? AND state='ready'""",
            (error, revision, error, job_id, revision),
        )

    async def defer_preview(self, job_id: int, state: str, error: str, retry: datetime | None = None) -> None:
        await self.db.execute(
            """UPDATE automation_jobs SET state=?, error=?, retry_at=?, revision=revision+1
               WHERE id=? AND state IN ('queued','retry','ready')""",
            (state, error, retry.isoformat() if retry else None, job_id),
        )

    async def resolve_stale(self, job_id: int, *, error: str | None, retry: datetime | None) -> None:
        await self.db.execute(
            "UPDATE automation_jobs SET stale_marked=?, error=?, retry_at=? WHERE id=? AND state='stale'",
            (int(retry is None), error, retry.isoformat() if retry else None, job_id),
        )

    async def control(self, job_id: int, action: str, now: datetime, *, revision: int) -> bool:
        instant = now.isoformat()
        async with self.db.transaction() as tx:
            row = await tx.fetchone("SELECT * FROM automation_jobs WHERE id=?", (job_id,))
            if not row or row["scope"] != self.scope or row["revision"] != revision:
                return False
            state = row["state"]
            if action == "cancel" and state in ("queued", "retry", "ready", "failed"):
                new_state, retry = "cancelled", None
            elif action == "retry" and state == "failed" and (not row["deadline"] or row["deadline"] > instant):
                new_state, retry = "queued", instant
            elif action == "snooze" and state == "ready":
                new_state, retry = "queued", (now + timedelta(minutes=15)).isoformat()
            else:
                return False
            await tx.execute(
                "UPDATE automation_jobs SET state=?, retry_at=?, revision=revision+1, error=NULL WHERE id=?",
                (new_state, retry, job_id),
            )
            return True

    async def bind_discussion(self, chat: int, message: int, job_id: int) -> None:
        await self.db.execute(
            "INSERT INTO automation_discussion VALUES (?,?,?) ON CONFLICT(chat_id,message_id) DO NOTHING",
            (chat, message, job_id),
        )

    async def discussion_job(self, chat: int, message: int) -> Any:
        return await self.db.fetchone(
            """SELECT j.* FROM automation_discussion d JOIN automation_jobs j ON j.id=d.job_id
               WHERE d.chat_id=? AND d.message_id=? AND j.state='sent' AND j.scope=?""", (chat, message, self.scope),
        )

    async def post_job(self, channel_id: int, message: int) -> Any:
        return await self.db.fetchone(
            "SELECT * FROM automation_jobs WHERE kind='checkin' AND state='sent' AND channel_id=? AND message_id=? AND scope=?",
            (str(channel_id), message, self.scope),
        )

    async def record_lineup(
        self, job: Any, chat: int, message: int, author: int | None, original: str,
        side: str | None, players: list[dict], problem: str | None,
    ) -> Any:
        async with self.db.transaction() as tx:
            if not await tx.fetchone("SELECT 1 FROM automation_jobs WHERE id=? AND state='sent'", (job["id"],)):
                return None
            if await tx.fetchone("SELECT id FROM automation_lineups WHERE chat_id=? AND message_id=?", (chat, message)):
                return None
            if not problem and await tx.fetchone(
                "SELECT id FROM automation_lineups WHERE match_id=? AND side=? AND state='accepted'",
                (job["match_id"], side),
            ):
                problem = "У клуба уже есть принятый состав. Подтвердите замену."
            if not problem and side and await self._conflicting_names(tx, job["match_id"], side, players):
                problem = "В составе есть никнейм игрока, уже заявленного соперником."
            entry = await tx.execute(
                """INSERT INTO automation_lineups
                   (job_id, match_id, side, chat_id, message_id, author_id, original, players, state, problem)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (job["id"], job["match_id"], side, chat, message, author, original,
                 json.dumps(players, ensure_ascii=False), "review" if problem else "accepted", problem),
            )
            return await tx.fetchone("SELECT * FROM automation_lineups WHERE id=?", (entry,))

    async def lineup(self, entry: int) -> Any:
        return await self.db.fetchone(
            "SELECT l.*, j.season_id, j.state AS job_state, j.deadline FROM automation_lineups l"
            " JOIN automation_jobs j ON j.id=l.job_id WHERE l.id=?", (entry,),
        )

    async def review_lineups(self, season_id: int) -> list:
        return await self.db.fetchall(
            """SELECT l.* FROM automation_lineups l JOIN automation_jobs j ON j.id=l.job_id
               WHERE j.season_id=? AND j.state='sent' AND l.state='review' ORDER BY l.id DESC LIMIT 20""",
            (season_id,),
        )

    @staticmethod
    async def _conflicting_names(tx: Transaction, match_id: int, side: str, players: list[dict]) -> bool:
        opponent = await tx.fetchone(
            "SELECT players FROM automation_lineups WHERE match_id=? AND side<>? AND state='accepted'",
            (match_id, side),
        )
        if not opponent:
            return False
        their_names = {nickname_key(item["nickname"]) for item in json.loads(opponent["players"])}
        return any(nickname_key(item["nickname"]) in their_names for item in players)

    async def decide_lineup(self, entry: int, side: str | None, players: list[dict]) -> bool:
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                "SELECT l.* FROM automation_lineups l JOIN automation_jobs j ON j.id=l.job_id"
                " WHERE l.id=? AND l.state='review' AND j.state='sent'", (entry,),
            )
            if not row:
                return False
            if side:
                if await self._conflicting_names(tx, row["match_id"], side, players):
                    raise LineupConflict("Один и тот же никнейм есть в принятом составе соперника.")
                await tx.execute(
                    "UPDATE automation_lineups SET state='superseded' WHERE match_id=? AND side=? AND state='accepted'",
                    (row["match_id"], side),
                )
            await tx.execute(
                "UPDATE automation_lineups SET state=?, side=?, players=? WHERE id=?",
                ("accepted" if side else "rejected", side, json.dumps(players, ensure_ascii=False), entry),
            )
            return True
