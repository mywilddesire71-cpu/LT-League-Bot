"""Scoped read queries for the public club and match center."""

from datetime import UTC, datetime

MATCH_COLUMNS = """
    m.id, m.match_date, m.start_time, m.timezone, m.kickoff_at,
    m.season_id, m.stage, m.stage_code, m.leg_number, m.status, q.title AS round_title,
    s.name AS season_name, m.stadium_name, st.city AS stadium_city,
    m.home_club_id, m.away_club_id, m.home_label, m.away_label,
    COALESCE(h.premium_emoji_id,m.home_premium_emoji_id) AS home_emoji,
    COALESCE(a.premium_emoji_id,m.away_premium_emoji_id) AS away_emoji,
    h.country_code AS home_country, a.country_code AS away_country,
    r.id AS result_id, r.kind, r.home_score, r.away_score
"""
MATCH_JOINS = """
    FROM schedule_matches m JOIN visible v ON v.id=m.season_id
    JOIN seasons s ON s.id=m.season_id
    JOIN schedule_versions sv ON sv.id=m.version_id
    JOIN schedule_rounds q ON q.id=m.round_id
    LEFT JOIN match_results r ON r.match_id=m.id AND r.season_id=m.season_id AND r.confirmed_at IS NOT NULL
    LEFT JOIN clubs h ON h.id=m.home_club_id LEFT JOIN clubs a ON a.id=m.away_club_id
    LEFT JOIN stadiums st ON st.id=m.stadium_id
"""
PUBLIC_FIXTURE = "(sv.status='current' OR r.id IS NOT NULL)"


def club_form(matches, club_id: int) -> list[str]:
    form = []
    for row in matches:
        home, away = row["home_score"], row["away_score"]
        scored, conceded = (home, away) if row["home_club_id"] == club_id else (away, home)
        form.append("В" if scored > conceded else "П" if scored < conceded else "Н")
    return form


# PublicStatistics keeps the visibility and identity SQL shared with profiles and rankings.
class PublicCenterMixin:
    async def club_seasons(self, club_id: int, offset: int = 0, *, season_id: int = 0):
        return await self.db.fetchall(
            f"""WITH visible AS (SELECT s.id {self.visible_sql})
                SELECT s.id, s.name, s.number, c.full_name, c.premium_emoji_id, c.country_code
                FROM visible v JOIN seasons s ON s.id=v.id
                JOIN clubs c ON c.id=?
                WHERE (?=0 OR s.id=?) AND EXISTS (
                    SELECT 1 FROM season_participants p WHERE p.season_id=s.id AND p.club_id=c.id
                    UNION ALL SELECT 1 FROM schedule_matches m JOIN match_results r ON r.match_id=m.id
                    WHERE m.season_id=s.id AND r.confirmed_at IS NOT NULL
                      AND c.id IN (r.home_club_id,r.away_club_id)
                )
                ORDER BY s.status='active' DESC, s.number DESC LIMIT ? OFFSET ?""",
            (*self.params, club_id, season_id, season_id, self.page_size + 1, offset),
        )

    async def club_fixtures(self, club_id: int, season_id: int, offset: int = 0, *, mode: str = "all"):
        extra = {
            "next": "AND r.id IS NULL AND m.status IN ('scheduled','postponed') "
                    "AND julianday(m.kickoff_at)>=julianday(?)",
            "form": "AND r.home_score IS NOT NULL AND r.away_score IS NOT NULL AND r.kind<>'cancelled'",
        }.get(mode, "")
        order = "DESC" if mode == "form" else "ASC"
        limit = {"next": 1, "form": 10}.get(mode, self.page_size + 1)
        args = (datetime.now(UTC).isoformat(),) if mode == "next" else ()
        return await self.db.fetchall(
            f"""WITH visible AS (SELECT s.id {self.visible_sql})
                SELECT {MATCH_COLUMNS} {MATCH_JOINS}
                WHERE m.season_id=? AND ? IN (m.home_club_id,m.away_club_id)
                  AND {PUBLIC_FIXTURE} {extra}
                ORDER BY julianday(m.kickoff_at) {order}, m.id {order} LIMIT ? OFFSET ?""",
            (*self.params, season_id, club_id, *args, limit, offset),
        )

    async def club_players(self, club_id: int, season_id: int, offset: int = 0):
        return await self.db.fetchall(
            f"""{self.appearance_with}, appearances AS ({self.appearance_sql} AND
                    r.season_id=? AND ?=CASE p.team_side WHEN 'home' THEN r.home_club_id ELSE r.away_club_id END),
                recent AS (
                    SELECT *, ROW_NUMBER() OVER (PARTITION BY player_id ORDER BY kickoff_at DESC,result_id DESC) AS last
                    FROM appearances
                ), totals AS (SELECT player_id, {self.totals_sql} FROM recent GROUP BY player_id)
                SELECT totals.*, recent.nickname, recent.position FROM totals JOIN recent USING(player_id)
                WHERE recent.last=1 ORDER BY matches DESC, nickname COLLATE NOCASE, player_id LIMIT ? OFFSET ?""",
            (*self.appearance_params, season_id, club_id, self.page_size + 1, offset),
        )

    async def match_card(self, match_id: int):
        return await self.db.fetchone(
            f"""WITH visible AS (SELECT s.id {self.visible_sql})
                SELECT {MATCH_COLUMNS},
                    (SELECT json_group_array(json_object('half', half, 'home', home_score, 'away', away_score))
                     FROM match_result_halves WHERE result_id=r.id AND r.kind='normal') AS halves,
                    (SELECT json_group_array(json_object('half', half, 'side', side, 'shots', shots,
                             'target', shots_on_target, 'possession', possession))
                     FROM match_team_stats WHERE result_id=r.id AND r.kind='normal') AS stats,
                    (SELECT json_group_object(team_side, saves) FROM (
                        SELECT team_side, SUM(saves) AS saves FROM match_player_stats
                        WHERE result_id=r.id AND r.kind='normal' GROUP BY team_side
                    )) AS player_saves,
                    (SELECT p.nickname FROM match_ratings mr JOIN match_player_stats p ON p.result_id=mr.result_id
                     WHERE mr.result_id=r.id AND r.kind='normal' AND json_valid(mr.snapshot_json)
                       AND json_extract(mr.snapshot_json, '$.mvp')=p.player_key) AS mvp_name
                {MATCH_JOINS} WHERE m.id=? AND {PUBLIC_FIXTURE}""",
            (*self.params, match_id),
        )

    async def match_players(self, match_id: int, offset: int = 0):
        return await self.db.fetchall(
            f"""{self.appearance_with}, confirmed AS (
                SELECT r.id, mr.snapshot_json
                FROM match_results r JOIN visible v ON v.id=r.season_id
                LEFT JOIN match_ratings mr ON mr.result_id=r.id AND json_valid(mr.snapshot_json)
                WHERE r.match_id=? AND r.kind='normal' AND r.confirmed_at IS NOT NULL
            ), entries AS (
                SELECT p.team_side, p.nickname, p.nickname_key, p.position, p.goals, p.assists, p.saves, p.sort_order,
                    json_extract(r.snapshot_json,'$.players.' || json_quote(p.player_key) || '.value') AS rating,
                    json_extract(r.snapshot_json,'$.mvp')=p.player_key AS mvp
                FROM confirmed r JOIN match_player_stats p ON p.result_id=r.id
                UNION ALL
                SELECT l.team_side,l.nickname,lt_nickname_key(l.nickname),l.position,NULL,NULL,NULL,l.sort_order,NULL,NULL
                FROM confirmed r JOIN match_lineups l ON l.result_id=r.id
                WHERE NOT EXISTS (SELECT 1 FROM match_player_stats p WHERE p.result_id=r.id
                    AND p.team_side=l.team_side AND (p.player_key=l.player_key OR p.nickname_key=lt_nickname_key(l.nickname)))
                AND l.id=(SELECT MIN(other.id) FROM match_lineups other WHERE other.result_id=l.result_id
                    AND other.team_side=l.team_side AND lt_nickname_key(other.nickname)=lt_nickname_key(l.nickname))
            )
            SELECT entries.*, COALESCE(i.anchor,u.id) AS player_id, COALESCE(i.username,entries.nickname) AS display_name
            FROM entries LEFT JOIN public_players u USING(nickname_key) LEFT JOIN identities i ON i.player_id=u.id
            ORDER BY team_side='away',sort_order,nickname_key LIMIT ? OFFSET ?""",
            (*self.appearance_params, match_id, self.page_size + 1, offset),
        )

    async def match_formation(self, match_id: int):
        return await self.db.fetchall(
            f"""WITH visible AS (SELECT s.id {self.visible_sql})
                SELECT l.team_side, l.nickname, l.position, lt_position_group(l.position) AS position_group
                FROM match_results r JOIN visible v ON v.id=r.season_id
                JOIN match_lineups l ON l.result_id=r.id
                JOIN match_ratings mr ON mr.result_id=r.id AND json_valid(mr.snapshot_json)
                WHERE r.match_id=? AND r.confirmed_at IS NOT NULL AND r.kind='normal' AND l.starting=1 AND l.half_from=1
                  AND EXISTS (SELECT 1 FROM json_each(mr.snapshot_json,
                      '$.participation.' || json_quote(l.player_key)) WHERE value=1)
                ORDER BY l.team_side='away', l.sort_order, l.id""",
            (*self.params, match_id),
        )
