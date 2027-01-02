"""Private, scoped subscriptions and the durable notification outbox."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from database.league_repositories import LeagueDataError
from services.result_models import nickname_key

if TYPE_CHECKING:
    from database.public_statistics import PublicStatistics
    from services.awards import RatedAppearance

OPTIONS = {
    "result": "Мой результат", "mvp": "MVP матча", "team": "Сборная тура",
    "award": "Игрок тура", "reminder": "Матч за 30 минут", "checkin": "Отпись команды",
    "move": "Перенос матча", "following": "Результаты по подпискам",
}
PAGE = 8
BATCH = 48

# Alias ownership is scoped. A legacy approved link still points to its original player.
_OWNERS = """
    SELECT link.player_id AS alias,link.player_id AS player_id,link.telegram_id
    FROM public_profile_links link WHERE link.scope=:scope
    UNION
    SELECT a.player_id,link.player_id,link.telegram_id
    FROM public_roblox_aliases a JOIN public_profile_links link
      ON link.scope=a.scope AND link.roblox_id=a.roblox_id
    WHERE a.scope=:scope
"""
_RESULT = """
    SELECT r.id,r.home_club_id,r.away_club_id FROM match_results r
    WHERE r.match_id=:match AND r.confirmed_at IS NOT NULL AND r.kind<>'cancelled'
"""
_APPEARANCES = """
    SELECT p.result_id,p.player_key,u.id AS raw_player, r.home_club_id,r.away_club_id,
        json_extract(mr.snapshot_json,'$.mvp')=p.player_key AS mvp
    FROM result r JOIN match_player_stats p ON p.result_id=r.id
    JOIN public_players u USING(nickname_key)
    LEFT JOIN match_ratings mr ON mr.result_id=r.id AND json_valid(mr.snapshot_json)
"""
_RESULT_RECIPIENTS = """
    SELECT o.telegram_id, 'result' AS kind, p.player_key, o.player_id AS target, NULL AS since
    FROM appearances p JOIN owners o ON o.alias=p.raw_player AND o.alias IS NOT NULL
    GROUP BY o.telegram_id HAVING COUNT(*)=1
    UNION ALL
    SELECT o.telegram_id, 'mvp', p.player_key,o.player_id,NULL
    FROM appearances p JOIN owners o ON o.alias=p.raw_player
    GROUP BY o.telegram_id HAVING COUNT(*)=1 AND MAX(p.mvp)=1
    UNION ALL
    SELECT f.telegram_id,'following',NULL,f.target,f.added_at
    FROM notification_favorites f JOIN result r ON f.target IN (r.home_club_id,r.away_club_id)
    WHERE f.scope=:scope AND f.kind='club'
    UNION ALL
    SELECT f.telegram_id,'following',NULL,f.target,f.added_at
    FROM notification_favorites f JOIN appearances p
    LEFT JOIN owners actual ON actual.alias=p.raw_player
    LEFT JOIN owners saved ON saved.alias=f.target
    WHERE f.scope=:scope AND f.kind='player'
      AND COALESCE(saved.player_id,f.target)=COALESCE(actual.player_id,p.raw_player)
"""
_PARTICIPANTS = """
    SELECT o.telegram_id,:kind AS kind,NULL AS player_key,o.player_id AS target,NULL AS since
    FROM automation_lineups l JOIN automation_jobs j ON j.id=l.job_id
    JOIN schedule_matches m ON m.id=l.match_id
    JOIN json_each(l.players) member
    JOIN public_players u ON u.nickname_key=lt_nickname_key(json_extract(member.value,'$.nickname'))
    JOIN owners o ON o.alias=u.id
    WHERE l.match_id=:match AND l.state='accepted' AND j.scope=:channel_scope
      AND NOT EXISTS (
          SELECT 1 FROM club_replacement_history change WHERE change.season_id=m.season_id
          AND change.participant_id=CASE l.side WHEN 'home' THEN m.home_participant_id ELSE m.away_participant_id END
          AND julianday(change.created_at)>=julianday(j.due_at)
      )
    GROUP BY o.telegram_id HAVING COUNT(DISTINCT l.side)=1
"""
_MANAGERS = """
    SELECT c.manager_telegram_id,'checkin',NULL,o.player_id,NULL
    FROM schedule_matches m JOIN clubs c ON c.id IN (m.home_club_id,m.away_club_id)
    JOIN owners o ON o.telegram_id=c.manager_telegram_id AND o.alias=o.player_id
    WHERE m.id=:match
"""
_AWARD_RECIPIENTS = """
    SELECT o.telegram_id, winner.key AS kind,p.player_key,o.player_id,NULL
    FROM json_each(:extras) winner JOIN json_each(winner.value) entry
    JOIN match_player_stats p ON p.result_id=json_extract(entry.value,'$[0]')
        AND p.player_key=json_extract(entry.value,'$[1]') AND p.nickname_key=json_extract(entry.value,'$[2]')
    JOIN match_results r ON r.id=p.result_id AND r.confirmed_at IS NOT NULL AND r.kind='normal'
    JOIN schedule_matches m ON m.id=r.match_id AND m.round_id=:ref AND m.season_id=:season
    JOIN public_players u USING(nickname_key) JOIN owners o ON o.alias=u.id
    WHERE NOT EXISTS (
        SELECT 1 FROM match_player_stats other JOIN public_players ou ON ou.nickname_key=other.nickname_key
        JOIN owners oo ON oo.alias=ou.id AND oo.telegram_id=o.telegram_id
        WHERE other.result_id=p.result_id AND other.id<>p.id
    )
"""


class NotificationRepository:
    def __init__(self, public: PublicStatistics, test_admins: Iterable[int], test_channel: str | int) -> None:
        self.db = public.db
        self.public = public
        self.scope = public.scope
        self.production = public.production
        self.test_admins = frozenset(test_admins)
        self.test_channel = str(test_channel).casefold()

    def allowed(self, user: int) -> bool:
        return bool(self.production) or user in self.test_admins

    async def preferences(self, user: int) -> set[str]:
        rows = await self.db.fetchall(
            "SELECT kind FROM notification_preferences WHERE scope=? AND telegram_id=?", (self.scope, user),
        )
        return {row["kind"] for row in rows}

    async def set_option(self, user: int, kind: str, enabled: bool, now: datetime) -> None:
        if kind not in OPTIONS or not self.allowed(user):
            raise LeagueDataError("Настройка уведомлений недоступна.")
        if enabled:
            await self.db.execute(
                "INSERT OR IGNORE INTO notification_preferences VALUES (?,?,?,?)",
                (self.scope, user, kind, now.isoformat()),
            )
        else:
            await self.db.execute(
                "DELETE FROM notification_preferences WHERE scope=? AND telegram_id=? AND kind=?",
                (self.scope, user, kind),
            )

    async def disable(self, user: int) -> None:
        async with self.db.transaction() as tx:
            await tx.execute("DELETE FROM notification_preferences WHERE scope=? AND telegram_id=?", (self.scope, user))
            await tx.execute(
                "UPDATE notification_queue SET state='cancelled' WHERE scope=? AND telegram_id=? AND state='queued'",
                (self.scope, user),
            )

    async def favorite(self, user: int, kind: str, target: int) -> bool:
        return bool(await self.db.fetchone(
            "SELECT 1 FROM notification_favorites WHERE scope=? AND telegram_id=? AND kind=? AND target=?",
            (self.scope, user, kind, target),
        ))

    async def set_favorite(self, user: int, kind: str, target: int, enabled: bool, now: datetime) -> None:
        if kind not in {"club", "player"} or not self.allowed(user):
            raise LeagueDataError("Подписки недоступны.")
        if not enabled:
            await self.db.execute(
                "DELETE FROM notification_favorites WHERE scope=? AND telegram_id=? AND kind=? AND target=?",
                (self.scope, user, kind, target),
            )
            return
        if kind == "club":
            visible = await self.public.club_seasons(target)
        else:
            visible = await self.public.profile(target) or await self.public.account_for(target)
        if not visible:
            raise LeagueDataError("Профиль недоступен.")
        async with self.db.transaction() as tx:
            count = await tx.fetchone(
                "SELECT COUNT(*) AS n FROM notification_favorites WHERE scope=? AND telegram_id=?", (self.scope, user),
            )
            if count["n"] >= 100:
                raise LeagueDataError("Достигнут лимит в 100 подписок.")
            await tx.execute("INSERT OR IGNORE INTO notification_favorites VALUES (?,?,?,?,?)",
                             (self.scope, user, kind, target, now.isoformat()))

    async def favorites(self, user: int, offset: int):
        return await self.db.fetchall(
            """SELECT f.kind,f.target,c.full_name,p.nickname_key
               FROM notification_favorites f
               LEFT JOIN clubs c ON f.kind='club' AND c.id=f.target
               LEFT JOIN public_players p ON f.kind='player' AND p.id=f.target
               WHERE f.scope=? AND f.telegram_id=?
               ORDER BY f.kind,f.target LIMIT ? OFFSET ?""",
            (self.scope, user, PAGE + 1, offset),
        )

    async def _channel_scope(self) -> str:
        if self.production:
            return str(self.production)
        legacy = await self.db.fetchone("SELECT channel_id FROM legacy_test_destination WHERE id=1")
        return f"test:{self.test_channel}" if legacy and legacy["channel_id"] != self.test_channel else ""

    async def stage_awards(self, season_id: int, round_id: int, selected: Mapping[str, RatedAppearance], *,
                           transport: str, channel: str, delivery: str, scope: str) -> None:
        extras = {"team": [], "award": []}
        for slot, entry in selected.items():
            extras["award" if slot == "mvp" else "team"].append(
                [entry.result_id, entry.player_key, nickname_key(entry.nickname)],
            )
        async with self.db.transaction() as tx:
            await tx.execute("DELETE FROM notification_award_snapshots WHERE transport=? AND channel=? AND delivery=?",
                             (transport, channel, delivery))
            if not any(extras.values()):
                return
            await tx.execute(
                """INSERT INTO notification_award_snapshots
                   SELECT ?,?,?,season_id,id,?,? FROM schedule_rounds WHERE id=? AND season_id=?
                   AND EXISTS(SELECT 1 FROM schedule_matches WHERE round_id=?)
                   AND NOT EXISTS(SELECT 1 FROM schedule_matches WHERE round_id=?
                                  AND status NOT IN ('finished','cancelled'))""",
                (transport, channel, delivery, scope, json.dumps(extras), round_id, season_id, round_id, round_id),
            )

    async def plan_reminders(self, now: datetime) -> None:
        await self.db.execute(
            f"""WITH visible AS (SELECT s.id {self.public.visible_sql} AND s.status='active')
                INSERT OR IGNORE INTO notification_events(season_id,kind,ref,match_id,stamp,happened,extras)
                SELECT m.season_id,'reminder',m.id,m.id,m.kickoff_at || ':' || l.id,?,
                       json_object('kickoff',m.kickoff_at)
                FROM schedule_matches m JOIN visible v ON v.id=m.season_id
                JOIN schedule_versions sv ON sv.id=m.version_id AND sv.status='current'
                JOIN automation_lineups l ON l.match_id=m.id AND l.state='accepted'
                WHERE m.status IN ('scheduled','postponed')
                  AND julianday(m.kickoff_at)>julianday(?) AND julianday(m.kickoff_at)<=julianday(?)
                  AND EXISTS(SELECT 1 FROM notification_preferences WHERE scope=? AND kind='reminder')""",
            (*self.public.params, now.isoformat(), now.isoformat(), (now + timedelta(minutes=30)).isoformat(), self.scope),
        )

    async def event_valid(self, event, now: datetime) -> bool:
        if not await self.public.season(event["season_id"]):
            return False
        kind = event["kind"]
        if kind == "awards":
            return event["stamp"] == await self._channel_scope() and bool(await self.db.fetchone(
                """SELECT 1 FROM schedule_rounds q JOIN schedule_versions sv ON sv.id=q.version_id
                   WHERE q.id=? AND q.season_id=? AND sv.status='current'
                   AND NOT EXISTS(SELECT 1 FROM schedule_matches WHERE round_id=q.id
                                  AND status NOT IN ('finished','cancelled'))""",
                (event["ref"], event["season_id"]),
            ))
        match = await self.public.match_card(event["match_id"])
        if not match:
            return False
        if kind == "result":
            return match["result_id"] is not None and match["kind"] != "cancelled"
        if match["status"] not in {"scheduled", "postponed"} or datetime.fromisoformat(match["kickoff_at"]) <= now:
            return False
        if kind == "move":
            return json.loads(event["extras"])["to"] == match["kickoff_at"]
        if kind == "reminder":
            return json.loads(event["extras"])["kickoff"] == match["kickoff_at"]
        job = await self.db.fetchone(
            "SELECT deadline FROM automation_jobs WHERE id=? AND state='sent' AND scope=? AND message_id IS NOT NULL",
            (event["ref"], await self._channel_scope()),
        )
        return bool(job and job["deadline"]
                    and datetime.fromisoformat(job["deadline"]) == datetime.fromisoformat(match["kickoff_at"]))

    async def recipients(self, event, after: int, *, user: int | None = None):
        kind = event["kind"]
        extra_ctes = ""
        if kind == "result":
            extra_ctes = f", result AS ({_RESULT}), appearances AS ({_APPEARANCES})"
            candidates = _RESULT_RECIPIENTS
        elif kind == "awards":
            candidates = _AWARD_RECIPIENTS
        else:
            candidates = _PARTICIPANTS
            if kind == "checkin":
                candidates += " UNION ALL " + _MANAGERS
        eligible = f"""
            WITH owners AS ({_OWNERS}){extra_ctes},
                 candidates(telegram_id,kind,player_key,target,since) AS ({candidates}),
                 eligible AS (
                    SELECT DISTINCT c.telegram_id,c.kind,c.player_key,c.target FROM candidates c
                    JOIN notification_preferences p
                      ON p.scope=:scope AND p.telegram_id=c.telegram_id AND p.kind=c.kind
                    WHERE julianday(p.enabled_at)<=julianday(:happened)
                      AND (c.since IS NULL OR julianday(c.since)<=julianday(:happened))
                      AND (:production OR c.telegram_id IN (SELECT value FROM json_each(:admins)))
                      AND (:single IS NULL OR c.telegram_id=:single) AND c.telegram_id>:after
                 )
        """
        query = ("SELECT kind,player_key,target FROM eligible ORDER BY kind,target" if user is not None else
                 "SELECT DISTINCT telegram_id FROM eligible ORDER BY telegram_id LIMIT :batch")
        return await self.db.fetchall(eligible + query, {
            "scope": self.scope, "kind": kind, "match": event["match_id"], "ref": event["ref"],
            "season": event["season_id"], "extras": event["extras"], "happened": event["happened"],
            "production": bool(self.production), "admins": json.dumps(sorted(self.test_admins)),
            "single": user, "after": after, "batch": BATCH, "channel_scope": await self._channel_scope(),
        })

    async def discover(self, now: datetime, *, limit: int = 8) -> None:
        opt_in = await self.db.fetchone(
            "SELECT MIN(enabled_at) AS first FROM notification_preferences WHERE scope=?", (self.scope,),
        )
        if not opt_in["first"]:
            return
        await self.plan_reminders(now)
        for _ in range(limit):
            progress = await self.db.fetchone("SELECT * FROM notification_progress WHERE scope=?", (self.scope,))
            cursor = progress["event_id"] if progress else 0
            after = progress["recipient"] if progress else 0
            event = await self.db.fetchone(
                """SELECT * FROM notification_events WHERE id>=? AND julianday(happened)>=julianday(?)
                   ORDER BY id LIMIT 1""", (cursor if after else cursor + 1, opt_in["first"]),
            )
            if event is None or datetime.fromisoformat(event["happened"]) > now:
                return
            start = after if event["id"] == cursor else 0
            recipients = await self.recipients(event, start) if await self.event_valid(event, now) else ()
            more = len(recipients) == BATCH
            key = f"{event['kind']}:{event['ref']}"
            if event["kind"] == "reminder":
                key += ":" + json.loads(event["extras"])["kickoff"]
            elif event["kind"] == "move":
                key += f":{event['id']}"
            async with self.db.transaction() as tx:
                for recipient in recipients:
                    await tx.execute(
                        """INSERT INTO notification_queue(scope,telegram_id,dedupe,event_id,due_at)
                           VALUES(?,?,?,?,?)
                           ON CONFLICT(scope,telegram_id,dedupe) DO UPDATE SET event_id=excluded.event_id
                           WHERE notification_queue.state='queued'""",
                        (self.scope, recipient["telegram_id"], key, event["id"], now.isoformat()),
                    )
                await tx.execute(
                    """INSERT INTO notification_progress(scope,event_id,recipient) VALUES(?,?,?)
                       ON CONFLICT(scope) DO UPDATE SET event_id=excluded.event_id,recipient=excluded.recipient""",
                    (self.scope, event["id"], recipients[-1]["telegram_id"] if more else 0),
                )

    async def recover(self) -> None:
        await self.db.execute("UPDATE notification_queue SET state='uncertain' WHERE scope=? AND state='sending'",
                              (self.scope,))

    async def next_due(self, now: datetime):
        return await self.db.fetchone(
            """SELECT q.id,q.telegram_id,q.attempts,e.* FROM notification_queue q
               JOIN notification_events e ON e.id=q.event_id
               LEFT JOIN notification_progress p ON p.scope=q.scope
               WHERE q.scope=? AND q.state='queued' AND q.due_at<=? AND (p.resume_at IS NULL OR p.resume_at<=?)
               ORDER BY q.due_at,q.id LIMIT 1""",
            (self.scope, now.isoformat(), now.isoformat()),
        )

    async def claim(self, queue_id: int) -> bool:
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                """UPDATE notification_queue SET state='sending',attempts=attempts+1
                   WHERE id=? AND scope=? AND state='queued' RETURNING id""", (queue_id, self.scope),
            )
            return row is not None

    async def finish(self, queue_id: int, state: str, *, resume: datetime | None = None) -> None:
        async with self.db.transaction() as tx:
            if resume:
                await tx.execute(
                    """INSERT INTO notification_progress(scope,resume_at) VALUES(?,?)
                       ON CONFLICT(scope) DO UPDATE SET resume_at=MAX(COALESCE(resume_at,''),excluded.resume_at)""",
                    (self.scope, resume.isoformat()),
                )
            await tx.execute(
                """UPDATE notification_queue SET state=?,due_at=COALESCE(?,due_at)
                   WHERE id=? AND scope=? AND state='sending'""",
                (state, resume.isoformat() if resume else None, queue_id, self.scope),
            )
