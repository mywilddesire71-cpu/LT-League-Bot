"""Limited client for the public Roblox account and thumbnail endpoints."""

from __future__ import annotations

import asyncio
import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from time import monotonic
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar

_USERS = "https://users.roblox.com/v1"
_HEADSHOT = "https://thumbnails.roblox.com/v1/users/avatar-headshot"
_USERNAME = re.compile(r"[A-Za-z0-9_]{1,20}\Z")


class RobloxUnavailable(ValueError):
    """Roblox could not answer within the request budget."""


def avatar_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 400:
        return ""
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if (parts.scheme == "https" and host.endswith(".rbxcdn.com") and parts.port in (None, 443)
                and parts.username is None and parts.password is None):
            return value
    except ValueError:
        pass
    return ""


@dataclass(frozen=True, slots=True)
class RobloxAccount:
    user_id: int
    username: str
    display_name: str
    avatar: str = ""

    @property
    def url(self) -> str:
        return f"https://www.roblox.com/users/{self.user_id}/profile"


class RobloxAccounts:
    def __init__(self) -> None:
        self._http: ClientSession | None = None
        self._cache: OrderedDict[tuple[str, str | int], tuple[float, RobloxAccount | None]] = OrderedDict()
        self._lock = asyncio.Lock()
        self._next_request = 0.0
        self._blocked_until = 0.0

    async def close(self) -> None:
        if self._http is not None:
            await self._http.close()
            self._http = None

    async def _json(self, method: str, url: str, **kwargs):
        now = monotonic()
        if now < self._blocked_until:
            raise RobloxUnavailable("Roblox временно ограничил запросы. Попробуйте позже.")
        await asyncio.sleep(max(0, self._next_request - now))
        self._next_request = monotonic() + 0.35
        if self._http is None:
            self._http = ClientSession(timeout=ClientTimeout(total=4, connect=2), cookie_jar=DummyCookieJar())
        try:
            async with self._http.request(method, url, allow_redirects=False, **kwargs) as response:
                if response.status == 404:
                    return None
                if response.status == 429:
                    retry = response.headers.get("Retry-After", "")
                    delay = min(120, max(5, int(retry))) if retry.isascii() and retry.isdecimal() and len(retry) <= 5 else 20
                    self._blocked_until = monotonic() + delay
                    raise RobloxUnavailable("Roblox временно ограничил запросы. Попробуйте позже.")
                if response.status != 200:
                    raise RobloxUnavailable("Roblox временно недоступен. Попробуйте позже.")
                data = await response.json()
                if not isinstance(data, dict):
                    raise RobloxUnavailable("Roblox вернул неожиданный ответ.")
                return data
        except (ClientError, TimeoutError, ValueError) as exc:
            if isinstance(exc, RobloxUnavailable):
                raise
            raise RobloxUnavailable("Roblox временно недоступен. Попробуйте позже.") from exc

    @staticmethod
    def _parse(data: dict) -> RobloxAccount:
        user_id, username, display = data.get("id"), data.get("name"), data.get("displayName")
        if type(user_id) is not int or not 0 < user_id < 2**63 or not isinstance(username, str) or not _USERNAME.fullmatch(username):
            raise RobloxUnavailable("Roblox вернул неожиданный ответ.")
        return RobloxAccount(user_id, username, display[:64] if isinstance(display, str) else username)

    async def _with_avatar(self, account: RobloxAccount) -> RobloxAccount:
        try:
            response = await self._json("GET", _HEADSHOT, params={
                "userIds": account.user_id, "size": "150x150", "format": "Png", "isCircular": "false",
            })
        except RobloxUnavailable:
            return account
        entries = (response or {}).get("data")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and entry.get("targetId") == account.user_id and entry.get("state") == "Completed":
                    return replace(account, avatar=avatar_url(entry.get("imageUrl")))
        return account

    async def _lookup(self, key: tuple[str, str | int]) -> RobloxAccount | None:
        # One upstream lookup in flight. Waiting for the queue is bounded as well.
        try:
            async with asyncio.timeout(12), self._lock:
                cached = self._cache.get(key)
                if cached and cached[0] > monotonic():
                    self._cache.move_to_end(key)
                    return cached[1]
                kind, identifier = key
                if kind == "username":
                    data = await self._json("POST", f"{_USERS}/usernames/users",
                                            json={"usernames": [identifier], "excludeBannedUsers": True})
                    entries = (data or {}).get("data", [])
                    if not isinstance(entries, list):
                        raise RobloxUnavailable("Roblox вернул неожиданный ответ.")
                    result = next((self._parse(row) for row in entries if isinstance(row, dict)
                                   and str(row.get("name", "")).casefold() == identifier), None)
                else:
                    data = await self._json("POST", f"{_USERS}/users",
                                            json={"userIds": [identifier], "excludeBannedUsers": True})
                    entries = (data or {}).get("data", [])
                    if not isinstance(entries, list):
                        raise RobloxUnavailable("Roblox вернул неожиданный ответ.")
                    result = next((self._parse(row) for row in entries if isinstance(row, dict)
                                   and row.get("id") == identifier), None)
                if result:
                    result = await self._with_avatar(result)
                self._cache[key] = (monotonic() + (300 if kind == "id" and result else 60), result)
                self._cache.move_to_end(key)
                while len(self._cache) > 256:
                    self._cache.popitem(last=False)
                return result
        except TimeoutError as exc:
            raise RobloxUnavailable("Roblox не ответил вовремя. Попробуйте позже.") from exc

    async def by_username(self, username: str) -> RobloxAccount | None:
        if not _USERNAME.fullmatch(username):
            raise ValueError("Введите Username Roblox латиницей, цифрами или с подчёркиванием, до 20 символов.")
        return await self._lookup(("username", username.casefold()))

    async def by_id(self, user_id: int) -> RobloxAccount | None:
        return await self._lookup(("id", user_id))
