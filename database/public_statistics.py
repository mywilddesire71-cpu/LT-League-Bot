"""Paginated read model for confirmed public statistics and profile ownership."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hmac import compare_digest
from secrets import token_hex

from database.db import Database, Transaction
from database.league_repositories import LeagueDataError
from database.public_center import PublicCenterMixin
from database.public_roblox import PublicRobloxMixin
from services.result_models import nickname_key

PAGE_SIZE = 8
RANKING = {
    "rating": "Средняя оценка", "goals": "Голы", "assists": "Ассисты",
    "saves": "Сейвы", "points": "Гол + пас", "mvp": "MVP", "form": "Текущая форма",
}
_POSITION = {"GK", "CM", "ST", "OTHER"}
_VISIBLE = """
    FROM seasons s LEFT JOIN production_seasons binding ON binding.season_id=s.id
    WHERE s.is_public=1 AND s.status IN ('active','finished','archived')
      AND ((? IS NULL AND binding.channel_id IS NULL) OR binding.channel_id=?)
"""
_IDENTITIES = """
    SELECT alias.player_id, l.player_id AS anchor, a.username
    FROM public_roblox_aliases alias
    JOIN public_profile_links l ON l.scope=alias.scope AND l.roblox_id=alias.roblox_id
    JOIN public_roblox_accounts a ON a.scope=l.scope AND a.roblox_id=l.roblox_id
    WHERE alias.scope=?
"""
_WITH_APPEARANCES = f"WITH visible AS (SELECT s.id {_VISIBLE}), identities AS ({_IDENTITIES})"
_APPEARANCES = """
    SELECT COALESCE(i.anchor,u.id) AS player_id, COALESCE(i.username,p.nickname) AS nickname, p.position, p.position_group, p.goals, p.assists, p.saves,
           CASE p.team_side WHEN 'home' THEN r.home_club_id ELSE r.away_club_id END AS club_id,
           CASE p.team_side WHEN 'home' THEN COALESCE(hc.full_name,m.home_label)
                ELSE COALESCE(ac.full_name,m.away_label) END AS team,
           r.season_id, r.id AS result_id, r.match_id, r.home_score, r.away_score, m.stage,
           m.match_date, m.kickoff_at, m.home_label, m.away_label,
           json_extract(mr.snapshot_json, '$.players.' || json_quote(p.player_key) || '.value') AS rating,
           CASE WHEN json_extract(mr.snapshot_json, '$.mvp') = p.player_key THEN 1 ELSE 0 END AS mvp
    FROM match_results r JOIN visible v ON v.id=r.season_id
    JOIN schedule_matches m ON m.id=r.match_id
    JOIN match_player_stats p ON p.result_id=r.id
    JOIN public_players u ON u.nickname_key=p.nickname_key
    LEFT JOIN identities i ON i.player_id=u.id
    LEFT JOIN clubs hc ON hc.id=r.home_club_id LEFT JOIN clubs ac ON ac.id=r.away_club_id
    LEFT JOIN match_ratings mr ON mr.result_id=r.id AND json_valid(mr.snapshot_json)
    WHERE r.kind='normal' AND r.confirmed_at IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM match_player_stats other JOIN public_players op ON op.nickname_key=other.nickname_key
          LEFT JOIN identities oi ON oi.player_id=op.id
          WHERE other.result_id=p.result_id AND other.id<>p.id
            AND COALESCE(oi.anchor,op.id)=COALESCE(i.anchor,u.id)
      )
"""
_TOTALS = """
    COUNT(*) AS matches, SUM(goals) AS goals, SUM(assists) AS assists, SUM(saves) AS saves,
    SUM(goals+assists) AS points, AVG(rating) AS rating, MAX(rating) AS best, SUM(mvp) AS mvp
"""


@dataclass(slots=True)
class RankingFilters:
    metric: str = "rating"
    season: int = 0
    club: int = 0
    position: str = ""
    stage: str = ""


class PublicStatistics(PublicRobloxMixin, PublicCenterMixin):
    visible_sql = _VISIBLE
    appearance_with = _WITH_APPEARANCES
    appearance_sql = _APPEARANCES
    totals_sql = _TOTALS
    page_size = PAGE_SIZE

    def __init__(self, db: Database, production_channel: int | None, test_channel: int | str) -> None:
        self.db = db
        self.production = production_channel
        self.scope = f"production:{production_channel}" if production_channel else f"test:{test_channel}"
        self.params = (production_channel, production_channel)
        self.appearance_params = (*self.params, self.scope)

    async def seasons(self, *, offset: int = 0, limit: int = PAGE_SIZE + 1):
        return await self.db.fetchall(
            f"SELECT s.id, s.name, s.number, s.status {_VISIBLE} "
            "ORDER BY s.status='active' DESC, s.number DESC LIMIT ? OFFSET ?", (*self.params, limit, offset),
        )

    async def season(self, season_id: int = 0):
        if not season_id:
            rows = await self.seasons(limit=1)
            return rows[0] if rows else None
        return await self.db.fetchone(f"SELECT s.id, s.name, s.number, s.status {_VISIBLE} AND s.id=?",
                                      (*self.params, season_id))

    async def teams(self, season_id: int, offset: int = 0, *, all_seasons: bool = False):
        return await self.db.fetchall(
            f"WITH visible AS (SELECT s.id {_VISIBLE}) "
            "SELECT DISTINCT c.id, c.full_name, c.premium_emoji_id, c.country_code "
            "FROM season_participants p JOIN visible v ON v.id=p.season_id JOIN clubs c ON c.id=p.club_id "
            "WHERE (? OR p.season_id=?) ORDER BY c.full_name LIMIT ? OFFSET ?",
            (*self.params, all_seasons, season_id, PAGE_SIZE + 1, offset),
        )

    async def club_visible(self, club_id: int) -> bool:
        return bool(await self.db.fetchone(
            f"WITH visible AS (SELECT s.id {_VISIBLE}) "
            "SELECT 1 FROM season_participants p JOIN visible v ON v.id=p.season_id WHERE p.club_id=? LIMIT 1",
            (*self.params, club_id),
        ))

    async def search(self, query: str, offset: int = 0):
        key = nickname_key(query)
        if not key:
            return []
        return await self.db.fetchall(
            f"""{_WITH_APPEARANCES}, players AS (
                    {_APPEARANCES} AND (instr(p.nickname_key, ?) > 0 OR instr(lower(i.username), ?) > 0)
                    UNION ALL
                    SELECT l.player_id, a.username, '', '', 0, 0, 0, NULL, '',
                           NULL, NULL, NULL, NULL, NULL, '', '', '', '', '', NULL, 0
                    FROM public_profile_links l JOIN public_roblox_accounts a
                      ON a.scope=l.scope AND a.roblox_id=l.roblox_id
                    WHERE l.scope=? AND instr(a.username_key,?)>0
                ), latest AS (
                    SELECT *, ROW_NUMBER() OVER (PARTITION BY player_id ORDER BY kickoff_at DESC, result_id DESC) AS last
                    FROM players
                )
                SELECT player_id, nickname, team FROM latest WHERE last=1
                ORDER BY CASE WHEN lt_nickname_key(nickname)=? THEN 0 ELSE 1 END,
                         nickname COLLATE NOCASE, player_id LIMIT ? OFFSET ?""",
            (*self.appearance_params, key, key, self.scope, key, key, PAGE_SIZE + 1, offset),
        )

    async def profile(self, player_id: int):
        return await self.db.fetchone(
            f"""{_WITH_APPEARANCES}, player AS ({_APPEARANCES} AND COALESCE(i.anchor,u.id)=?),
                  latest AS (SELECT * FROM player ORDER BY kickoff_at DESC, result_id DESC LIMIT 1),
                  totals AS (SELECT {_TOTALS} FROM player)
                SELECT latest.nickname, latest.position, latest.team, latest.club_id,
                       c.country_code, c.premium_emoji_id, totals.*
                FROM latest CROSS JOIN totals LEFT JOIN clubs c ON c.id=latest.club_id""",
            (*self.appearance_params, player_id),
        )

    async def history(self, player_id: int, offset: int = 0, *, limit: int = PAGE_SIZE + 1):
        return await self.db.fetchall(
            f"{_WITH_APPEARANCES} {_APPEARANCES} AND COALESCE(i.anchor,u.id)=? "
            "ORDER BY m.kickoff_at DESC, r.id DESC LIMIT ? OFFSET ?", (*self.appearance_params, player_id, limit, offset),
        )

    async def seasonal(self, player_id: int, offset: int = 0):
        return await self.db.fetchall(
            f"""{_WITH_APPEARANCES}, player AS ({_APPEARANCES} AND COALESCE(i.anchor,u.id)=?)
                SELECT s.name, {_TOTALS} FROM player JOIN seasons s ON s.id=player.season_id
                GROUP BY s.id ORDER BY s.number DESC LIMIT ? OFFSET ?""",
            (*self.appearance_params, player_id, PAGE_SIZE + 1, offset),
        )

    async def minimum(self) -> int:
        row = await self.db.fetchone("SELECT min_matches FROM public_statistics_settings WHERE scope=?", (self.scope,))
        return row["min_matches"] if row else 1

    async def set_minimum(self, value: int) -> None:
        if not 1 <= value <= 100:
            raise LeagueDataError("Введите число от 1 до 100.")
        await self.db.execute(
            "INSERT INTO public_statistics_settings VALUES (?,?) "
            "ON CONFLICT(scope) DO UPDATE SET min_matches=excluded.min_matches", (self.scope, value),
        )

    async def ranking(self, filters: RankingFilters, offset: int = 0):
        metric = filters.metric if filters.metric in RANKING else "rating"
        clauses, params = [], list(self.appearance_params)
        for column, value in (("season_id", filters.season), ("club_id", filters.club),
                              ("position_group", filters.position if filters.position in _POSITION else ""),
                              ("stage", filters.stage if filters.stage in {"regular", "playoff"} else "")):
            if value:
                clauses.append(f"{column}=?")
                params.append(value)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        limit = await self.minimum() if metric == "rating" else 1
        return await self.db.fetchall(
            f"""{_WITH_APPEARANCES}, appearances AS ({_APPEARANCES}),
                filtered AS (
                    SELECT *, ROW_NUMBER() OVER (PARTITION BY player_id ORDER BY kickoff_at DESC, result_id DESC) AS recent
                    FROM appearances {where}
                ),
                totals AS (
                    SELECT player_id, {_TOTALS}, AVG(CASE WHEN recent <= 5 THEN rating END) AS form
                    FROM filtered GROUP BY player_id HAVING COUNT(*) >= ?
                )
                SELECT totals.*, f.nickname, f.team FROM totals JOIN filtered f USING(player_id)
                WHERE f.recent=1 AND totals.{metric} IS NOT NULL
                ORDER BY totals.{metric} DESC, totals.matches DESC, totals.player_id LIMIT ? OFFSET ?""",
            (*params, limit, PAGE_SIZE + 1, offset),
        )

    async def results(self, season_id: int, offset: int = 0):
        return await self.db.fetchall(
            f"""WITH visible AS (SELECT s.id {_VISIBLE})
                SELECT m.id, m.match_date, m.home_label, m.away_label, r.home_score, r.away_score, r.kind
                FROM match_results r JOIN visible v ON v.id=r.season_id JOIN schedule_matches m ON m.id=r.match_id
                WHERE r.season_id=? AND r.confirmed_at IS NOT NULL
                ORDER BY m.kickoff_at DESC, r.id DESC LIMIT ? OFFSET ?""",
            (*self.params, season_id, PAGE_SIZE + 1, offset),
        )

    async def award_rounds(self, season_id: int, offset: int = 0, *, round_id: int = 0):
        return await self.db.fetchall(
            f"""WITH visible AS (SELECT s.id {_VISIBLE})
                SELECT q.id, q.title, q.round_number,
                       EXISTS(SELECT 1 FROM schedule_matches m WHERE m.round_id=q.id
                              AND m.status NOT IN ('finished','cancelled')) AS provisional
                FROM schedule_rounds q JOIN visible v ON v.id=q.season_id
                WHERE q.season_id=? AND (?=0 OR q.id=?) AND EXISTS(
                    SELECT 1 FROM schedule_matches m JOIN match_results r ON r.match_id=m.id
                    JOIN match_ratings mr ON mr.result_id=r.id
                    WHERE m.round_id=q.id AND r.confirmed_at IS NOT NULL AND r.kind='normal'
                )
                ORDER BY q.round_number DESC, q.id DESC LIMIT ? OFFSET ?""",
            (*self.params, season_id, round_id, round_id, PAGE_SIZE + 1, offset),
        )

    async def _visible_player(self, tx: Transaction, player_id: int) -> bool:
        return bool(await tx.fetchone(
            f"""WITH visible AS (SELECT s.id {_VISIBLE})
                SELECT 1 FROM public_players u JOIN match_player_stats p ON p.nickname_key=u.nickname_key
                JOIN match_results r ON r.id=p.result_id JOIN visible v ON v.id=r.season_id
                WHERE u.id=? AND r.kind='normal' AND r.confirmed_at IS NOT NULL LIMIT 1""",
            (*self.params, player_id),
        ))

    async def _alias_overlap(self, tx: Transaction, players: list[int]) -> bool:
        if len(players) < 2:
            return False
        placeholders = ",".join("?" for _ in players)
        return bool(await tx.fetchone(
            f"""WITH visible AS (SELECT s.id {_VISIBLE})
                SELECT 1 FROM public_players u JOIN match_player_stats p ON p.nickname_key=u.nickname_key
                JOIN match_results r ON r.id=p.result_id JOIN visible v ON v.id=r.season_id
                WHERE u.id IN ({placeholders}) AND r.kind='normal' AND r.confirmed_at IS NOT NULL
                GROUP BY r.id HAVING COUNT(*) > 1 LIMIT 1""",
            (*self.params, *players),
        ))

    async def own_profile(self, telegram_id: int) -> int | None:
        row = await self.db.fetchone(
            "SELECT player_id FROM public_profile_links WHERE scope=? AND telegram_id=?", (self.scope, telegram_id),
        )
        return row["player_id"] if row else None

    @staticmethod
    def _time() -> tuple[str, str, str]:
        now = datetime.now(UTC)
        return now.isoformat(), (now - timedelta(days=7)).isoformat(), (now - timedelta(minutes=10)).isoformat()

    async def own_request(self, telegram_id: int):
        _, expiry, _ = self._time()
        return await self.db.fetchone(
            "SELECT id, player_id, code, roblox_id, roblox_username FROM public_link_requests WHERE scope=? AND telegram_id=? "
            "AND state='pending' AND created_at>=?", (self.scope, telegram_id, expiry),
        )

    async def _require_unambiguous(self, tx: Transaction, player_id: int) -> None:
        collision = await tx.fetchone(
            f"""WITH visible AS (SELECT s.id {_VISIBLE})
                SELECT 1 FROM public_players u JOIN match_player_stats p ON p.nickname_key=u.nickname_key
                JOIN match_results r ON r.id=p.result_id JOIN visible v ON v.id=r.season_id
                WHERE u.id=? AND r.kind='normal' AND r.confirmed_at IS NOT NULL
                GROUP BY r.id HAVING COUNT(*) > 1 LIMIT 1""", (*self.params, player_id),
        )
        if collision:
            raise LeagueDataError("В результатах есть разные игроки с таким никнеймом. Обратитесь к администратору.")

    async def request_link(self, telegram_id: int, player_id: int) -> str:
        if not await self.profile(player_id):
            raise LeagueDataError("Профиль недоступен.")
        now, expiry, cooldown = self._time()
        async with self.db.transaction() as tx:
            await self._require_unambiguous(tx, player_id)
            await tx.execute(
                "UPDATE public_link_requests SET state='expired' WHERE scope=? AND state='pending' AND created_at<?",
                (self.scope, expiry),
            )
            if await tx.fetchone(
                "SELECT 1 FROM public_profile_links WHERE scope=? AND (player_id=? OR telegram_id=?)",
                (self.scope, player_id, telegram_id),
            ):
                raise LeagueDataError("У этого профиля или аккаунта уже есть привязка.")
            if await tx.fetchone(
                "SELECT 1 FROM public_link_requests WHERE scope=? AND telegram_id=? "
                "AND (state='pending' OR created_at>=?)", (self.scope, telegram_id, cooldown),
            ):
                raise LeagueDataError("У вас уже есть заявка или действует пауза между заявками.")
            pending = await tx.fetchone(
                "SELECT COUNT(*) AS n FROM public_link_requests WHERE scope=? AND state='pending'", (self.scope,),
            )
            if pending["n"] >= 100:
                raise LeagueDataError("Очередь заявок заполнена. Попробуйте позже.")
            code = token_hex(4).upper()
            await tx.execute(
                "INSERT INTO public_link_requests(scope, player_id, telegram_id, code, state, created_at) "
                "VALUES (?,?,?,?,'pending',?)", (self.scope, player_id, telegram_id, code, now),
            )
            return code

    async def cancel(self, telegram_id: int) -> None:
        await self.db.execute(
            "UPDATE public_link_requests SET state='cancelled' WHERE scope=? AND telegram_id=? AND state='pending'",
            (self.scope, telegram_id),
        )

    async def requests(self, offset: int = 0):
        _, expiry, _ = self._time()
        return await self.db.fetchall(
            "SELECT id, player_id, code FROM public_link_requests WHERE scope=? AND state='pending' "
            "AND created_at>=? ORDER BY id LIMIT ? OFFSET ?", (self.scope, expiry, PAGE_SIZE + 1, offset),
        )

    async def decide(self, request_id: int, actor: int, *, approve: bool, code: str = "") -> None:
        now, expiry, _ = self._time()
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                 "SELECT id, player_id, telegram_id, code FROM public_link_requests "
                "WHERE scope=? AND id=? AND roblox_id IS NULL AND state='pending' AND created_at>=?", (self.scope, request_id, expiry),
            )
            if row is None:
                raise LeagueDataError("Заявка уже обработана или устарела.")
            if approve:
                if not code.isascii() or not compare_digest(row["code"], code.strip().upper()):
                    raise LeagueDataError("Код подтверждения не совпал.")
                await self._require_unambiguous(tx, row["player_id"])
                if not await tx.fetchone(
                    f"{_WITH_APPEARANCES} SELECT 1 FROM ({_APPEARANCES} AND COALESCE(i.anchor,u.id)=?) LIMIT 1",
                    (*self.appearance_params, row["player_id"]),
                ):
                    raise LeagueDataError("Профиль больше недоступен.")
                if await tx.fetchone(
                    "SELECT 1 FROM public_profile_links WHERE scope=? AND (player_id=? OR telegram_id=?)",
                    (self.scope, row["player_id"], row["telegram_id"]),
                ):
                    raise LeagueDataError("Игрок или аккаунт уже привязан. Отклоните заявку.")
                await tx.execute(
                    "INSERT INTO public_profile_links(scope,player_id,telegram_id) VALUES (?,?,?)",
                    (self.scope, row["player_id"], row["telegram_id"]),
                )
            await tx.execute(
                "UPDATE public_link_requests SET state=?, decided_at=?, decided_by=? WHERE id=?",
                ("approved" if approve else "rejected", now, actor, request_id),
            )
