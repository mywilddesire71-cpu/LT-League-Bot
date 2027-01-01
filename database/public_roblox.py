"""Roblox identity extensions to the existing public profile link repository."""

from datetime import UTC, datetime, timedelta

from database.db import Database, Transaction
from database.league_repositories import LeagueDataError
from services.result_models import nickname_key
from services.roblox_accounts import RobloxAccount, avatar_url


class AccountConflict(LeagueDataError):
    """Automatic mapping is unsafe and needs a manual decision."""


class PublicRobloxMixin:
    db: Database
    scope: str

    async def account_for(self, player_id: int):
        return await self.db.fetchone(
            """SELECT a.*, l.player_id FROM public_profile_links l
               JOIN public_roblox_accounts a ON a.scope=l.scope AND a.roblox_id=l.roblox_id
               WHERE l.scope=? AND (l.player_id=? OR EXISTS (SELECT 1 FROM public_roblox_aliases alias
                     WHERE alias.scope=l.scope AND alias.roblox_id=l.roblox_id AND alias.player_id=?))""",
            (self.scope, player_id, player_id),
        )

    async def registration(self, request_id: int):
        return await self.db.fetchone("SELECT * FROM public_link_requests WHERE scope=? AND id=?",
                                      (self.scope, request_id))

    async def registrations(self, offset: int = 0, *, history: bool = False):
        _, expiry, _ = self._time()
        limit = 9
        return await self.db.fetchall(
            """SELECT * FROM public_link_requests WHERE scope=? AND roblox_id IS NOT NULL AND
               ((?=1 AND (state<>'pending' OR created_at<?))
                OR (?=0 AND state='pending' AND created_at>=?))
               ORDER BY id DESC LIMIT ? OFFSET ?""",
            (self.scope, history, expiry, history, expiry, limit, offset),
        )

    async def refresh_registration(self, request_id: int, account: RobloxAccount):
        _, expiry, _ = self._time()
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                "SELECT id FROM public_link_requests WHERE scope=? AND id=? AND roblox_id=? "
                "AND state='pending' AND created_at>=?", (self.scope, request_id, account.user_id, expiry),
            )
            if row is None:
                raise LeagueDataError("Заявка уже обработана или устарела.")
            await tx.execute(
                "UPDATE public_link_requests SET player_id=?,roblox_username=?,roblox_display=?,roblox_avatar=? WHERE id=?",
                (await self._registry(tx, account.username), account.username, account.display_name,
                 avatar_url(account.avatar), request_id),
            )
            return await tx.fetchone("SELECT * FROM public_link_requests WHERE id=?", (request_id,))

    async def _registry(self, tx: Transaction, username: str) -> int:
        key = nickname_key(username)
        await tx.execute("INSERT OR IGNORE INTO public_players(nickname_key) VALUES (?)", (key,))
        row = await tx.fetchone("SELECT id FROM public_players WHERE nickname_key=?", (key,))
        assert row
        return row["id"]

    async def submit_registration(self, telegram_id: int, telegram_label: str, account: RobloxAccount) -> int:
        now, expiry, _ = self._time()
        async with self.db.transaction() as tx:
            await tx.execute(
                "UPDATE public_link_requests SET state='expired' WHERE scope=? AND state='pending' AND created_at<?",
                (self.scope, expiry),
            )
            if await tx.fetchone(
                "SELECT 1 FROM public_profile_links WHERE scope=? AND (roblox_id=? OR (telegram_id=? AND roblox_id IS NOT NULL))",
                (self.scope, account.user_id, telegram_id),
            ):
                raise AccountConflict("Этот Roblox-аккаунт или Telegram уже привязан.")
            if await tx.fetchone(
                "SELECT 1 FROM public_link_requests WHERE scope=? AND state='pending' AND (telegram_id=? OR roblox_id=?)",
                (self.scope, telegram_id, account.user_id),
            ):
                raise AccountConflict("Для этого Roblox-аккаунта или Telegram уже есть заявка.")
            pending = await tx.fetchone(
                "SELECT COUNT(*) AS n FROM public_link_requests WHERE scope=? AND state='pending'", (self.scope,),
            )
            recent = await tx.fetchone(
                "SELECT COUNT(*) AS n FROM public_link_requests WHERE scope=? AND telegram_id=? AND created_at>=?",
                (self.scope, telegram_id, (datetime.now(UTC) - timedelta(hours=1)).isoformat()),
            )
            if pending["n"] >= 100 or recent["n"] >= 5:
                raise LeagueDataError("Достигнут лимит заявок. Попробуйте позже.")
            return await tx.execute(
                """INSERT INTO public_link_requests (
                    scope,player_id,telegram_id,code,state,created_at,roblox_id,
                    roblox_username,roblox_display,roblox_avatar,telegram_label
                ) VALUES (?,?,?,'','pending',?,?,?,?,?,?)""",
                (self.scope, await self._registry(tx, account.username), telegram_id, now, account.user_id,
                 account.username, account.display_name, avatar_url(account.avatar), telegram_label[:160]),
            )

    async def _write_account(self, tx: Transaction, account: RobloxAccount, *, review: bool) -> None:
        now, _, _ = self._time()
        key = nickname_key(account.username)
        await tx.execute(
            """INSERT INTO public_roblox_accounts VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(scope,roblox_id) DO UPDATE SET username=excluded.username,username_key=excluded.username_key,
                   display_name=excluded.display_name,avatar_url=excluded.avatar_url,checked_at=excluded.checked_at,
                   needs_review=excluded.needs_review""",
            (self.scope, account.user_id, account.username, key, account.display_name, avatar_url(account.avatar), now, review),
        )
        await tx.execute("INSERT OR IGNORE INTO public_roblox_names VALUES (?,?,?,?,?)",
                         (self.scope, account.user_id, key, account.username, now))

    async def _check_mapping(self, tx: Transaction, roblox_id: int, telegram_id: int, players: list[int]) -> None:
        for player_id in players:
            if await tx.fetchone(
                """SELECT 1 FROM public_roblox_aliases
                   WHERE scope=? AND player_id=? AND roblox_id<>?
                   UNION ALL SELECT 1 FROM public_profile_links WHERE scope=? AND player_id=? AND telegram_id<>?
                   LIMIT 1""", (self.scope, player_id, roblox_id, self.scope, player_id, telegram_id),
            ):
                raise AccountConflict("Статистика уже связана с другим аккаунтом. Выберите профиль вручную.")
            try:
                await self._require_unambiguous(tx, player_id)
            except LeagueDataError as exc:
                raise AccountConflict("Никнейм неоднозначен. Выберите статистику вручную или исправьте результаты.") from exc
        if await self._alias_overlap(tx, players):
            raise AccountConflict("Никнеймы встречаются в одном матче. Проверьте сопоставление вручную.")

    async def _attach(self, tx: Transaction, roblox_id: int, players: list[int]) -> None:
        for player in players:
            await tx.execute("INSERT INTO public_roblox_aliases VALUES (?,?,?) ON CONFLICT DO NOTHING",
                             (self.scope, roblox_id, player))

    async def _manual_player(self, tx: Transaction, name: str) -> int:
        row = await tx.fetchone("SELECT id FROM public_players WHERE nickname_key=?", (nickname_key(name),))
        if not row or not await self._visible_player(tx, row["id"]):
            raise AccountConflict("Нет подтверждённой статистики с таким никнеймом в этом режиме.")
        return row["id"]

    async def decide_registration(
        self, request_id: int, actor: int, *, approve: bool, selected_name: str | None = None,
    ):
        now, expiry, _ = self._time()
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                """SELECT * FROM public_link_requests WHERE scope=? AND id=? AND roblox_id IS NOT NULL
                   AND state='pending' AND created_at>=?""", (self.scope, request_id, expiry),
            )
            if row is None:
                raise LeagueDataError("Заявка уже обработана или устарела.")
            if approve:
                account = RobloxAccount(row["roblox_id"], row["roblox_username"], row["roblox_display"], row["roblox_avatar"])
                requester = row["telegram_id"]
                if await tx.fetchone(
                    "SELECT 1 FROM public_profile_links WHERE roblox_id IS NOT NULL AND "
                    "((roblox_id=? AND telegram_id<>?) OR (telegram_id=? AND roblox_id<>?)) LIMIT 1",
                    (account.user_id, requester, requester, account.user_id),
                ):
                    raise AccountConflict("Аккаунты уже образуют другую подтверждённую пару.")
                legacy = await tx.fetchone(
                    "SELECT player_id,roblox_id FROM public_profile_links WHERE scope=? AND telegram_id=?",
                    (self.scope, requester),
                )
                if (legacy and legacy["roblox_id"] is not None) or await tx.fetchone(
                    "SELECT 1 FROM public_profile_links WHERE scope=? AND roblox_id=?", (self.scope, account.user_id),
                ):
                    raise AccountConflict("Один из аккаунтов уже привязан.")
                if selected_name is not None:
                    anchor = await self._manual_player(tx, selected_name)
                    players = [anchor]
                else:
                    anchor = legacy["player_id"] if legacy else row["player_id"]
                    players = list(dict.fromkeys((anchor, row["player_id"])))
                await self._check_mapping(tx, account.user_id, requester, players)
                await self._write_account(tx, account, review=False)
                if legacy:
                    await tx.execute(
                        "UPDATE public_profile_links SET player_id=?,roblox_id=? WHERE scope=? AND telegram_id=?",
                        (anchor, account.user_id, self.scope, requester),
                    )
                else:
                    await tx.execute(
                        "INSERT INTO public_profile_links(scope,player_id,telegram_id,roblox_id) VALUES (?,?,?,?)",
                        (self.scope, anchor, requester, account.user_id),
                    )
                await self._attach(tx, account.user_id, players)
                await tx.execute("UPDATE public_link_requests SET player_id=? WHERE id=?", (anchor, request_id))
            await tx.execute(
                "UPDATE public_link_requests SET state=?,decided_at=?,decided_by=? WHERE id=?",
                ("approved" if approve else "rejected", now, actor, request_id),
            )
            return row

    async def sync_roblox_account(self, account: RobloxAccount) -> bool:
        """Attach a renamed Username when safe. A conflict keeps all confirmed history intact."""
        async with self.db.transaction() as tx:
            link = await tx.fetchone(
                "SELECT player_id,telegram_id FROM public_profile_links WHERE scope=? AND roblox_id=?",
                (self.scope, account.user_id),
            )
            if link is None:
                return False
            previous = await tx.fetchone(
                "SELECT username_key,needs_review FROM public_roblox_accounts WHERE scope=? AND roblox_id=?",
                (self.scope, account.user_id),
            )
            # Do not undo a manual mapping merely because the same Username was fetched again.
            if previous and previous["username_key"] == nickname_key(account.username):
                await self._write_account(tx, account, review=bool(previous["needs_review"]))
                return not previous["needs_review"]
            rows = await tx.fetchall("SELECT player_id FROM public_roblox_aliases WHERE scope=? AND roblox_id=?",
                                     (self.scope, account.user_id))
            alias = await self._registry(tx, account.username)
            players = list(dict.fromkeys([link["player_id"], *(row["player_id"] for row in rows), alias]))
            try:
                await self._check_mapping(tx, account.user_id, link["telegram_id"], players)
            except AccountConflict:
                await self._write_account(tx, account, review=True)
                return False
            await self._write_account(tx, account, review=False)
            await self._attach(tx, account.user_id, players)
            return True

    async def fix_roblox_mapping(self, roblox_id: int, name: str) -> None:
        async with self.db.transaction() as tx:
            link = await tx.fetchone(
                "SELECT telegram_id FROM public_profile_links WHERE scope=? AND roblox_id=?", (self.scope, roblox_id),
            )
            if link is None:
                raise LeagueDataError("Привязка недоступна.")
            player = await self._manual_player(tx, name)
            await self._check_mapping(tx, roblox_id, link["telegram_id"], [player])
            await tx.execute("DELETE FROM public_roblox_aliases WHERE scope=? AND roblox_id=?", (self.scope, roblox_id))
            await tx.execute("UPDATE public_profile_links SET player_id=? WHERE scope=? AND roblox_id=?",
                             (player, self.scope, roblox_id))
            await self._attach(tx, roblox_id, [player])
            await tx.execute("UPDATE public_roblox_accounts SET needs_review=0 WHERE scope=? AND roblox_id=?",
                             (self.scope, roblox_id))

    async def revoke_roblox(self, roblox_id: int) -> int:
        async with self.db.transaction() as tx:
            link = await tx.fetchone(
                "SELECT telegram_id FROM public_profile_links WHERE scope=? AND roblox_id=?", (self.scope, roblox_id),
            )
            if link is None:
                raise LeagueDataError("Привязка уже отменена.")
            await tx.execute("DELETE FROM public_roblox_aliases WHERE scope=? AND roblox_id=?", (self.scope, roblox_id))
            await tx.execute("DELETE FROM public_profile_links WHERE scope=? AND roblox_id=?", (self.scope, roblox_id))
            return link["telegram_id"]

    async def known_roblox_names(self, roblox_id: int) -> list[str]:
        rows = await self.db.fetchall(
            "SELECT username FROM public_roblox_names WHERE scope=? AND roblox_id=? ORDER BY first_seen DESC LIMIT 10",
            (self.scope, roblox_id),
        )
        return [row["username"] for row in rows]

    async def legacy_links(self, offset: int = 0):
        return await self.db.fetchall(
            "SELECT l.player_id,u.nickname_key FROM public_profile_links l JOIN public_players u ON u.id=l.player_id "
            "WHERE l.scope=? AND l.roblox_id IS NULL ORDER BY u.nickname_key LIMIT 9 OFFSET ?", (self.scope, offset),
        )

    async def legacy_link(self, player_id: int):
        return await self.db.fetchone(
            "SELECT l.telegram_id,u.nickname_key FROM public_profile_links l JOIN public_players u ON u.id=l.player_id "
            "WHERE l.scope=? AND l.roblox_id IS NULL AND l.player_id=?", (self.scope, player_id),
        )

    async def revoke_legacy(self, player_id: int) -> int:
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                "SELECT telegram_id FROM public_profile_links WHERE scope=? AND roblox_id IS NULL AND player_id=?",
                (self.scope, player_id),
            )
            if row is None:
                raise LeagueDataError("Старая привязка уже заменена или отменена.")
            await tx.execute("DELETE FROM public_profile_links WHERE scope=? AND player_id=?", (self.scope, player_id))
            return row["telegram_id"]

    async def roblox_links(self, offset: int = 0, *, conflicts: bool = False):
        return await self.db.fetchall(
            """SELECT a.*, l.player_id FROM public_roblox_accounts a JOIN public_profile_links l
               ON l.scope=a.scope AND l.roblox_id=a.roblox_id WHERE a.scope=? AND (?=0 OR a.needs_review=1)
               ORDER BY a.needs_review DESC,a.username_key,a.roblox_id LIMIT 9 OFFSET ?""",
            (self.scope, conflicts, offset),
        )
