"""Callback-данные inline-кнопок."""

from __future__ import annotations

from aiogram.filters.callback_data import CallbackData


class MenuCB(CallbackData, prefix="menu"):
    action: str


class TemplateCB(CallbackData, prefix="tpl"):
    action: str
    template_id: int


class PublishCB(CallbackData, prefix="pub"):
    action: str
    method: str = ""
    template_id: int = 0


class SeasonCB(CallbackData, prefix="season"):
    action: str
    season_id: int = 0
    page: int = 1
    value: str = ""


class SeasonWizardCB(CallbackData, prefix="swiz"):
    action: str
    value: str = ""
    delta: int = 0


class CalendarCB(CallbackData, prefix="cal"):
    target: str
    action: str
    year: int = 0
    month: int = 0
    day: int = 0


class ClubCB(CallbackData, prefix="club"):
    action: str
    club_id: int = 0
    page: int = 1
    value: str = ""


class ClubWizardCB(CallbackData, prefix="cwiz"):
    action: str
    field: str = ""
    value: str = ""
    page: int = 1


class ReplaceCB(CallbackData, prefix="repl"):
    action: str
    participant_id: int = 0
    club_id: int = 0
    page: int = 1


class StadiumCB(CallbackData, prefix="stad"):
    action: str
    stadium_id: int = 0
    page: int = 1
    value: str = ""


class EmojiCB(CallbackData, prefix="emoji"):
    action: str
    emoji_id: int = 0
    page: int = 1
    value: str = ""


class PublicationEmojiCB(CallbackData, prefix="postemoji"):
    action: str
    slot: str = ""
    country: str = ""
    page: int = 1
    emoji_id: int = 0


class RatingEmojiCB(CallbackData, prefix="rateemoji"):
    action: str
    rating: int = 0
    page: int = 1
    emoji_id: int = 0
    token: str = ""


class RatingsCB(CallbackData, prefix="ratings"):
    action: str
    season_id: int = 0
    round_id: int = 0
    page: int = 1
    slot: str = ""
    value: str = ""
    automation_id: int = 0


class AutomationCB(CallbackData, prefix="auto"):
    action: str
    season: int = 0
    item: int = 0
    rev: int = 0
    kind: str = ""
    page: int = 1


class ScheduleCB(CallbackData, prefix="sched"):
    action: str
    season_id: int = 0
    page: int = 1
    value: str = ""


class MatchCB(CallbackData, prefix="match"):
    action: str
    match_id: int = 0
    page: int = 1
    value: str = ""


class MoveCB(CallbackData, prefix="move"):
    action: str
    season_id: int = 0
    target_id: int = 0
    value: str = ""


class PlayoffCB(CallbackData, prefix="poff"):
    action: str
    season_id: int = 0
    value: str = ""


class SchedulePublishCB(CallbackData, prefix="spub"):
    action: str
    season_id: int = 0
    round_number: int = 0
    method: str = ""


# --- Phase 04: результаты, таблица, плей-офф ---------------------------------


class ResultCB(CallbackData, prefix="res"):
    action: str
    season_id: int = 0
    value: str = ""
    page: int = 1


class ResultMatchCB(CallbackData, prefix="rmat"):
    action: str
    match_id: int = 0
    value: str = ""
    page: int = 1


class ResultEditCB(CallbackData, prefix="redit"):
    action: str
    match_id: int = 0
    value: str = ""
    page: int = 1


class ResultPublishCB(CallbackData, prefix="rpub"):
    action: str
    result_id: int = 0
    method: str = ""


class StandingsCB(CallbackData, prefix="stnd"):
    action: str
    season_id: int = 0
    value: str = ""
    page: int = 1


class StandingsPublishCB(CallbackData, prefix="stpub"):
    action: str
    season_id: int = 0
    round_number: int = 0
    method: str = ""


class ResultPlayoffCB(CallbackData, prefix="pof"):
    action: str
    value: str = ""
    season_id: int = 0
