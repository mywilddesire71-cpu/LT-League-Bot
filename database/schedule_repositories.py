"""Репозиторий расписания Phase 03: версии, туры, матчи, плей-офф, история."""

from __future__ import annotations

from database.db import Database
from database.schedule_actions import UNSET, ScheduleActionsMixin
from database.schedule_records import (
    PlayoffStageRecord,
    PlayoffTieRecord,
    ScheduleHistoryRecord,
    ScheduleMatchRecord,
    ScheduleOverview,
    ScheduleRoundRecord,
    ScheduleVersionRecord,
)
from database.schedule_repo_core import PlayoffPlan, ScheduleCoreMixin


class ScheduleRepository(ScheduleCoreMixin, ScheduleActionsMixin):
    """Единая точка доступа к расписанию сезона."""

    def __init__(self, db: Database) -> None:
        self._db = db


__all__ = [
    "PlayoffPlan",
    "PlayoffStageRecord",
    "PlayoffTieRecord",
    "ScheduleHistoryRecord",
    "ScheduleMatchRecord",
    "ScheduleOverview",
    "ScheduleRepository",
    "ScheduleRoundRecord",
    "ScheduleVersionRecord",
    "UNSET",
]
