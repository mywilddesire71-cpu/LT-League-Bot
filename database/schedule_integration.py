"""Интеграция расписания с клубами и участниками (Phase 03).

Хелперы выполняются внутри уже открытой транзакции репозиториев Phase 02:
переименование и изменение клуба, замена клуба в слоте участника обновляют
только будущие (редактируемые) матчи текущей версии расписания. Сыгранные
матчи и история не изменяются.
"""

from __future__ import annotations

from typing import Any, Protocol

from database.db import Transaction

EDITABLE_STATUSES: tuple[str, ...] = ("scheduled", "postponed")


class _Executor(Protocol):
    async def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]: ...
    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int: ...


async def sync_future_matches_for_club(
    tx: Transaction | _Executor,
    club_id: int,
    *,
    short_name: str,
    premium_emoji_id: str | None,
    stadium_id: int | None,
    stadium_name: str,
    update_labels: bool = True,
    update_emoji: bool = False,
    update_stadium: bool = False,
) -> int:
    """Обновляет будущие матчи клуба в текущих версиях расписания.

    Возвращает число изменённых матчей. Матчи со статусами «Завершён»,
    «Ожидает результата» и «Отменён» не затрагиваются.
    """
    rows = await tx.fetchall(
        """
        SELECT m.* FROM schedule_matches m
        JOIN schedule_versions v ON v.id = m.version_id AND v.status = 'current'
        WHERE (m.home_club_id = ? OR m.away_club_id = ?)
          AND m.status IN ('scheduled', 'postponed')
        """,
        (club_id, club_id),
    )
    changed = 0
    for row in rows:
        sets: list[str] = []
        params: list[Any] = []
        is_home = row["home_club_id"] == club_id
        is_away = row["away_club_id"] == club_id
        if update_labels:
            if is_home and row["home_label"] != short_name:
                sets.append("home_label = ?")
                params.append(short_name)
            if is_away and row["away_label"] != short_name:
                sets.append("away_label = ?")
                params.append(short_name)
        if update_emoji:
            if is_home and row["home_premium_emoji_id"] != premium_emoji_id:
                sets.append("home_premium_emoji_id = ?")
                params.append(premium_emoji_id)
            if is_away and row["away_premium_emoji_id"] != premium_emoji_id:
                sets.append("away_premium_emoji_id = ?")
                params.append(premium_emoji_id)
        if update_stadium and is_home and (
            row["stadium_id"] != stadium_id or row["stadium_name"] != stadium_name
        ):
            sets.append("stadium_id = ?")
            params.append(stadium_id)
            sets.append("stadium_name = ?")
            params.append(stadium_name)
        if not sets:
            continue
        params.append(row["id"])
        await tx.execute(
            f"UPDATE schedule_matches SET {', '.join(sets)} WHERE id = ?", tuple(params)
        )
        changed += 1
    return changed


async def sync_future_matches_for_participant(
    tx: Transaction | _Executor,
    participant_id: int,
    *,
    new_club_id: int,
    short_name: str,
    premium_emoji_id: str | None,
    stadium_id: int | None,
    stadium_name: str,
) -> int:
    """Замена клуба в слоте: обновляет будущие матчи, сохраняя ID слота.

    historical-матчи (завершённые, ожидающие результата, отменённые) не
    изменяются; ярлыки плейсхолдеров плей-офф без слота тоже не трогаются.
    """
    rows = await tx.fetchall(
        """
        SELECT m.* FROM schedule_matches m
        JOIN schedule_versions v ON v.id = m.version_id AND v.status = 'current'
        WHERE (m.home_participant_id = ? OR m.away_participant_id = ?)
          AND m.status IN ('scheduled', 'postponed')
        """,
        (participant_id, participant_id),
    )
    changed = 0
    for row in rows:
        sets: list[str] = []
        params: list[Any] = []
        if row["home_participant_id"] == participant_id:
            if row["home_club_id"] != new_club_id:
                sets.append("home_club_id = ?")
                params.append(new_club_id)
            if row["home_label"] != short_name:
                sets.append("home_label = ?")
                params.append(short_name)
            if row["home_premium_emoji_id"] != premium_emoji_id:
                sets.append("home_premium_emoji_id = ?")
                params.append(premium_emoji_id)
            if row["stadium_id"] != stadium_id or row["stadium_name"] != stadium_name:
                sets.append("stadium_id = ?")
                params.append(stadium_id)
                sets.append("stadium_name = ?")
                params.append(stadium_name)
        if row["away_participant_id"] == participant_id:
            if row["away_club_id"] != new_club_id:
                sets.append("away_club_id = ?")
                params.append(new_club_id)
            if row["away_label"] != short_name:
                sets.append("away_label = ?")
                params.append(short_name)
            if row["away_premium_emoji_id"] != premium_emoji_id:
                sets.append("away_premium_emoji_id = ?")
                params.append(premium_emoji_id)
        if not sets:
            continue
        params.append(row["id"])
        await tx.execute(
            f"UPDATE schedule_matches SET {', '.join(sets)} WHERE id = ?", tuple(params)
        )
        changed += 1
    return changed
