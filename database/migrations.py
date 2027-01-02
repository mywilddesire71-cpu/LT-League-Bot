"""Версионируемые миграции SQLite.

Миграция 1 — схема Phase 01 (templates, publication_attempts).
Миграция 2 — схема Phase 02 (сезоны, клубы, стадионы, эмодзи, аудит).
Миграция 3 — схема Phase 03 (расписание, туры, матчи, плей-офф, история).
Миграция 4 — Phase 03.1 Club Database: country_code и встроенный каталог
27 клубов / 26 стадионов (идемпотентно, без перезаписи существующих данных).
Миграция 5 — Phase 04 OCR & Match Results: черновики, OCR-данные, подтверждённые
результаты, статистика таймов/игроков/команд, составы, замены, история
исправлений, статусы публикаций, плей-офф-исходы и настройки таблицы.
Миграция 6 — настройки оформления публикаций и коды стран стадионов.
Миграция 7 — каталог Premium-эмодзи оценок.
Миграция 8 — версии формул, снимки оценок и награды.
Миграция 9 — задачи автоматизации, обсуждения и заявки составов.
Миграция 10 — Premium-эмодзи зон турнирной таблицы.

Миграции идемпотентны и выполняются в транзакции: существующая база Phase 01/02
сохраняет данные без изменений.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

import aiosqlite

from database.catalog import CATALOG_CLUBS, catalog_migration_sql
from services.ratings import DEFAULT_FORMULA
from services.result_models import nickname_key, position_group

logger = logging.getLogger(__name__)

PHASE_01_SCHEMA = """
CREATE TABLE IF NOT EXISTS templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    text TEXT NOT NULL,
    entities_json TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publication_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id INTEGER REFERENCES templates(id) ON DELETE SET NULL,
    method TEXT NOT NULL CHECK (method IN ('bot_api', 'telethon')),
    channel_id TEXT NOT NULL,
    sent INTEGER NOT NULL CHECK (sent IN (0, 1)),
    verified INTEGER NOT NULL CHECK (verified IN (0, 1)),
    message_id INTEGER,
    expected_custom_emoji_ids TEXT NOT NULL,
    actual_custom_emoji_ids TEXT NOT NULL,
    expected_formatting_count INTEGER NOT NULL,
    actual_formatting_count INTEGER NOT NULL,
    error TEXT,
    details TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_templates_created_at ON templates (id DESC);
CREATE INDEX IF NOT EXISTS idx_publications_created_at ON publication_attempts (id DESC);
"""

PHASE_02_SCHEMA = """
CREATE TABLE IF NOT EXISTS stadiums (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    city TEXT NOT NULL DEFAULT '',
    capacity INTEGER CHECK (capacity IS NULL OR capacity > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_stadiums_name_nocase
    ON stadiums (name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS emoji_library (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    custom_emoji_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    fallback_char TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_emoji_library_name_nocase
    ON emoji_library (name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS clubs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,
    short_name TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    country TEXT NOT NULL DEFAULT '',
    emoji TEXT NOT NULL DEFAULT '',
    premium_emoji_id TEXT,
    emoji_library_id INTEGER REFERENCES emoji_library(id) ON DELETE SET NULL,
    stadium_id INTEGER REFERENCES stadiums(id) ON DELETE SET NULL,
    manager_telegram_id INTEGER,
    is_archived INTEGER NOT NULL DEFAULT 0 CHECK (is_archived IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_clubs_full_name_nocase
    ON clubs (full_name COLLATE NOCASE);
CREATE UNIQUE INDEX IF NOT EXISTS idx_clubs_short_name_nocase
    ON clubs (short_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_clubs_stadium ON clubs (stadium_id);
CREATE INDEX IF NOT EXISTS idx_clubs_emoji_library ON clubs (emoji_library_id);

CREATE TABLE IF NOT EXISTS seasons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    number INTEGER NOT NULL UNIQUE CHECK (number > 0),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'active', 'finished', 'archived')),
    start_date TEXT NOT NULL,
    copied_from_season_id INTEGER REFERENCES seasons(id) ON DELETE SET NULL,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_seasons_name_nocase
    ON seasons (name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_seasons_status ON seasons (status, number DESC);

CREATE TABLE IF NOT EXISTS season_settings (
    season_id INTEGER PRIMARY KEY REFERENCES seasons(id) ON DELETE CASCADE,
    clubs_count INTEGER NOT NULL CHECK (clubs_count >= 2),
    regular_rounds INTEGER NOT NULL CHECK (regular_rounds >= 1),
    points_win INTEGER NOT NULL CHECK (points_win >= 0),
    points_draw INTEGER NOT NULL CHECK (points_draw >= 0),
    points_loss INTEGER NOT NULL CHECK (points_loss >= 0),
    playoff_teams INTEGER NOT NULL CHECK (playoff_teams >= 2),
    playoff_stages_json TEXT NOT NULL,
    game_weekdays_json TEXT NOT NULL,
    game_day_start TEXT NOT NULL,
    match_interval_minutes INTEGER NOT NULL CHECK (match_interval_minutes > 0),
    max_matches_per_day INTEGER NOT NULL CHECK (max_matches_per_day >= 1),
    lineup_deadline_minutes INTEGER NOT NULL CHECK (lineup_deadline_minutes >= 0),
    round_awards_time TEXT NOT NULL,
    standings_time TEXT NOT NULL,
    off_dates_json TEXT NOT NULL DEFAULT '[]',
    reserve_dates_json TEXT NOT NULL DEFAULT '[]',
    timezone TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS season_participants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    club_id INTEGER NOT NULL REFERENCES clubs(id) ON DELETE RESTRICT,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'replaced', 'withdrawn')),
    joined_at TEXT NOT NULL,
    withdrawn_at TEXT,
    replaced_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (season_id, club_id)
);

CREATE INDEX IF NOT EXISTS idx_participants_season
    ON season_participants (season_id, id);
CREATE INDEX IF NOT EXISTS idx_participants_club
    ON season_participants (club_id, season_id);

CREATE TABLE IF NOT EXISTS club_replacement_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    participant_id INTEGER NOT NULL REFERENCES season_participants(id) ON DELETE RESTRICT,
    old_club_id INTEGER NOT NULL REFERENCES clubs(id) ON DELETE RESTRICT,
    new_club_id INTEGER NOT NULL REFERENCES clubs(id) ON DELETE RESTRICT,
    inherit_points INTEGER NOT NULL CHECK (inherit_points IN (0, 1)),
    inherit_results INTEGER NOT NULL CHECK (inherit_results IN (0, 1)),
    preserve_old_club_history INTEGER NOT NULL DEFAULT 1
        CHECK (preserve_old_club_history IN (0, 1)),
    preserve_player_stats INTEGER NOT NULL DEFAULT 1
        CHECK (preserve_player_stats IN (0, 1)),
    reason TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_replacement_season
    ON club_replacement_history (season_id, id);
CREATE INDEX IF NOT EXISTS idx_replacement_old_club
    ON club_replacement_history (old_club_id, id);
CREATE INDEX IF NOT EXISTS idx_replacement_new_club
    ON club_replacement_history (new_club_id, id);
CREATE INDEX IF NOT EXISTS idx_replacement_participant
    ON club_replacement_history (participant_id, id);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER,
    season_id INTEGER,
    summary TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log (entity_type, entity_id, id);
CREATE INDEX IF NOT EXISTS idx_audit_season ON audit_log (season_id, id);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log (action, id);
"""


PHASE_03_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version > 0),
    status TEXT NOT NULL DEFAULT 'current' CHECK (status IN ('current', 'archived')),
    note TEXT NOT NULL DEFAULT '',
    reserve_dates_json TEXT NOT NULL DEFAULT '[]',
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (season_id, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_schedule_versions_current
    ON schedule_versions (season_id) WHERE status = 'current';
CREATE INDEX IF NOT EXISTS idx_schedule_versions_season
    ON schedule_versions (season_id, version DESC);

CREATE TABLE IF NOT EXISTS schedule_rounds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    version_id INTEGER NOT NULL REFERENCES schedule_versions(id) ON DELETE CASCADE,
    round_number INTEGER NOT NULL CHECK (round_number > 0),
    stage TEXT NOT NULL DEFAULT 'regular' CHECK (stage IN ('regular', 'playoff')),
    stage_code TEXT NOT NULL DEFAULT 'regular',
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (version_id, round_number)
);

CREATE INDEX IF NOT EXISTS idx_schedule_rounds_season
    ON schedule_rounds (season_id, version_id, round_number);
CREATE INDEX IF NOT EXISTS idx_schedule_rounds_version
    ON schedule_rounds (version_id, round_number);

CREATE TABLE IF NOT EXISTS playoff_stages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    version_id INTEGER NOT NULL REFERENCES schedule_versions(id) ON DELETE CASCADE,
    stage_index INTEGER NOT NULL CHECK (stage_index >= 0),
    code TEXT NOT NULL,
    title TEXT NOT NULL,
    pairings_count INTEGER NOT NULL CHECK (pairings_count > 0),
    legs INTEGER NOT NULL CHECK (legs IN (1, 2)),
    created_at TEXT NOT NULL,
    UNIQUE (version_id, stage_index)
);

CREATE INDEX IF NOT EXISTS idx_playoff_stages_version
    ON playoff_stages (version_id, stage_index);

CREATE TABLE IF NOT EXISTS playoff_ties (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    version_id INTEGER NOT NULL REFERENCES schedule_versions(id) ON DELETE CASCADE,
    stage_id INTEGER NOT NULL REFERENCES playoff_stages(id) ON DELETE CASCADE,
    tie_index INTEGER NOT NULL CHECK (tie_index >= 0),
    title TEXT NOT NULL,
    home_label TEXT NOT NULL,
    away_label TEXT NOT NULL,
    home_seed INTEGER,
    away_seed INTEGER,
    home_source_tie_id INTEGER REFERENCES playoff_ties(id) ON DELETE SET NULL,
    away_source_tie_id INTEGER REFERENCES playoff_ties(id) ON DELETE SET NULL,
    home_participant_id INTEGER REFERENCES season_participants(id) ON DELETE SET NULL,
    away_participant_id INTEGER REFERENCES season_participants(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    UNIQUE (stage_id, tie_index)
);

CREATE INDEX IF NOT EXISTS idx_playoff_ties_version ON playoff_ties (version_id, stage_id, tie_index);
CREATE INDEX IF NOT EXISTS idx_playoff_ties_home ON playoff_ties (home_participant_id);
CREATE INDEX IF NOT EXISTS idx_playoff_ties_away ON playoff_ties (away_participant_id);

CREATE TABLE IF NOT EXISTS playoff_tie_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    version_id INTEGER NOT NULL REFERENCES schedule_versions(id) ON DELETE CASCADE,
    source_tie_id INTEGER NOT NULL REFERENCES playoff_ties(id) ON DELETE CASCADE,
    target_tie_id INTEGER NOT NULL REFERENCES playoff_ties(id) ON DELETE CASCADE,
    target_side TEXT NOT NULL CHECK (target_side IN ('home', 'away')),
    created_at TEXT NOT NULL,
    UNIQUE (target_tie_id, target_side)
);

CREATE INDEX IF NOT EXISTS idx_playoff_links_source ON playoff_tie_links (source_tie_id);
CREATE INDEX IF NOT EXISTS idx_playoff_links_target ON playoff_tie_links (target_tie_id);

CREATE TABLE IF NOT EXISTS schedule_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    version_id INTEGER NOT NULL REFERENCES schedule_versions(id) ON DELETE CASCADE,
    round_id INTEGER NOT NULL REFERENCES schedule_rounds(id) ON DELETE CASCADE,
    round_number INTEGER NOT NULL CHECK (round_number > 0),
    stage TEXT NOT NULL CHECK (stage IN ('regular', 'playoff')),
    stage_code TEXT NOT NULL DEFAULT 'regular',
    match_date TEXT NOT NULL,
    start_time TEXT NOT NULL,
    timezone TEXT NOT NULL,
    kickoff_at TEXT NOT NULL,
    lineup_deadline_at TEXT NOT NULL,
    home_participant_id INTEGER REFERENCES season_participants(id) ON DELETE SET NULL,
    away_participant_id INTEGER REFERENCES season_participants(id) ON DELETE SET NULL,
    home_club_id INTEGER REFERENCES clubs(id) ON DELETE SET NULL,
    away_club_id INTEGER REFERENCES clubs(id) ON DELETE SET NULL,
    home_label TEXT NOT NULL DEFAULT '',
    away_label TEXT NOT NULL DEFAULT '',
    home_premium_emoji_id TEXT,
    away_premium_emoji_id TEXT,
    stadium_id INTEGER REFERENCES stadiums(id) ON DELETE SET NULL,
    stadium_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'scheduled'
        CHECK (status IN ('scheduled', 'postponed', 'awaiting_result', 'finished', 'cancelled')),
    tie_id INTEGER REFERENCES playoff_ties(id) ON DELETE SET NULL,
    leg_number INTEGER NOT NULL DEFAULT 0 CHECK (leg_number >= 0),
    original_date TEXT,
    original_time TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_matches_version_round
    ON schedule_matches (version_id, round_number, id);
CREATE INDEX IF NOT EXISTS idx_matches_version_date
    ON schedule_matches (version_id, match_date, start_time, id);
CREATE INDEX IF NOT EXISTS idx_matches_home
    ON schedule_matches (home_participant_id, version_id, match_date);
CREATE INDEX IF NOT EXISTS idx_matches_away
    ON schedule_matches (away_participant_id, version_id, match_date);
CREATE INDEX IF NOT EXISTS idx_matches_club
    ON schedule_matches (home_club_id, away_club_id);
CREATE INDEX IF NOT EXISTS idx_matches_tie
    ON schedule_matches (tie_id, leg_number);
CREATE INDEX IF NOT EXISTS idx_matches_status
    ON schedule_matches (version_id, status, lineup_deadline_at);

CREATE TABLE IF NOT EXISTS schedule_change_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    version_id INTEGER REFERENCES schedule_versions(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    summary TEXT NOT NULL,
    matches_count INTEGER NOT NULL DEFAULT 0,
    changes_json TEXT NOT NULL DEFAULT '[]',
    before_json TEXT NOT NULL DEFAULT '{}',
    after_json TEXT NOT NULL DEFAULT '{}',
    undoable INTEGER NOT NULL DEFAULT 1 CHECK (undoable IN (0, 1)),
    undone_at TEXT,
    undone_by INTEGER,
    actor_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_schedule_history_season
    ON schedule_change_history (season_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_schedule_history_undo
    ON schedule_change_history (season_id, undoable, undone_at, id DESC);
"""


PHASE_04_SCHEMA = """
CREATE TABLE IF NOT EXISTS match_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    match_id INTEGER NOT NULL UNIQUE REFERENCES schedule_matches(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'normal'
        CHECK (kind IN ('normal', 'technical_home_loss', 'technical_away_loss', 'cancelled')),
    source TEXT NOT NULL DEFAULT 'manual'
        CHECK (source IN ('ocr', 'manual', 'technical')),
    home_score INTEGER CHECK (home_score IS NULL OR home_score >= 0),
    away_score INTEGER CHECK (away_score IS NULL OR away_score >= 0),
    home_participant_id INTEGER REFERENCES season_participants(id) ON DELETE SET NULL,
    away_participant_id INTEGER REFERENCES season_participants(id) ON DELETE SET NULL,
    home_club_id INTEGER REFERENCES clubs(id) ON DELETE SET NULL,
    away_club_id INTEGER REFERENCES clubs(id) ON DELETE SET NULL,
    has_ocr INTEGER NOT NULL DEFAULT 0 CHECK (has_ocr IN (0, 1)),
    confirmed_by INTEGER NOT NULL,
    confirmed_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (kind = 'cancelled' OR (home_score IS NOT NULL AND away_score IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_match_results_season ON match_results (season_id, id);
CREATE INDEX IF NOT EXISTS idx_match_results_confirmed_at ON match_results (season_id, confirmed_at);

CREATE TABLE IF NOT EXISTS match_result_halves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id INTEGER NOT NULL REFERENCES match_results(id) ON DELETE CASCADE,
    half INTEGER NOT NULL CHECK (half IN (1, 2)),
    home_score INTEGER NOT NULL CHECK (home_score >= 0),
    away_score INTEGER NOT NULL CHECK (away_score >= 0),
    left_side TEXT CHECK (left_side IS NULL OR left_side IN ('home', 'away')),
    left_abbreviation TEXT NOT NULL DEFAULT '',
    right_abbreviation TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (result_id, half)
);

CREATE TABLE IF NOT EXISTS match_team_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id INTEGER NOT NULL REFERENCES match_results(id) ON DELETE CASCADE,
    half INTEGER NOT NULL CHECK (half IN (0, 1, 2)),
    side TEXT NOT NULL CHECK (side IN ('home', 'away')),
    possession REAL CHECK (possession IS NULL OR (possession >= 0 AND possession <= 100)),
    shots INTEGER CHECK (shots IS NULL OR shots >= 0),
    shots_on_target INTEGER CHECK (shots_on_target IS NULL OR shots_on_target >= 0),
    mvp_name TEXT NOT NULL DEFAULT '',
    UNIQUE (result_id, half, side)
);

CREATE TABLE IF NOT EXISTS match_player_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id INTEGER NOT NULL REFERENCES match_results(id) ON DELETE CASCADE,
    player_key TEXT NOT NULL,
    nickname TEXT NOT NULL,
    team_side TEXT NOT NULL CHECK (team_side IN ('home', 'away')),
    position TEXT NOT NULL DEFAULT '',
    goals INTEGER NOT NULL DEFAULT 0 CHECK (goals >= 0),
    assists INTEGER NOT NULL DEFAULT 0 CHECK (assists >= 0),
    saves INTEGER NOT NULL DEFAULT 0 CHECK (saves >= 0),
    sort_order INTEGER NOT NULL DEFAULT 0,
    UNIQUE (result_id, player_key)
);

CREATE INDEX IF NOT EXISTS idx_match_player_stats_result ON match_player_stats (result_id, team_side, sort_order);

CREATE TABLE IF NOT EXISTS match_player_half_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id INTEGER NOT NULL REFERENCES match_results(id) ON DELETE CASCADE,
    player_key TEXT NOT NULL,
    half INTEGER NOT NULL CHECK (half IN (1, 2)),
    nickname TEXT NOT NULL,
    team_side TEXT CHECK (team_side IS NULL OR team_side IN ('home', 'away')),
    source_side TEXT NOT NULL DEFAULT '',
    goals INTEGER CHECK (goals IS NULL OR goals >= 0),
    assists INTEGER CHECK (assists IS NULL OR assists >= 0),
    saves INTEGER CHECK (saves IS NULL OR saves >= 0),
    confidence REAL,
    UNIQUE (result_id, half, player_key)
);

CREATE TABLE IF NOT EXISTS match_lineups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id INTEGER NOT NULL REFERENCES match_results(id) ON DELETE CASCADE,
    team_side TEXT NOT NULL CHECK (team_side IN ('home', 'away')),
    player_key TEXT NOT NULL DEFAULT '',
    nickname TEXT NOT NULL,
    position TEXT NOT NULL,
    half_from INTEGER NOT NULL DEFAULT 1 CHECK (half_from IN (1, 2)),
    half_to INTEGER NOT NULL DEFAULT 2 CHECK (half_to IN (1, 2)),
    starting INTEGER NOT NULL DEFAULT 1 CHECK (starting IN (0, 1)),
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_match_lineups_result ON match_lineups (result_id, team_side, sort_order);

CREATE TABLE IF NOT EXISTS match_substitutions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id INTEGER NOT NULL REFERENCES match_results(id) ON DELETE CASCADE,
    team_side TEXT NOT NULL CHECK (team_side IN ('home', 'away')),
    half INTEGER NOT NULL CHECK (half IN (1, 2)),
    player_out TEXT NOT NULL,
    player_in TEXT NOT NULL,
    position TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_match_substitutions_result ON match_substitutions (result_id, half);

CREATE TABLE IF NOT EXISTS match_result_ocr (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id INTEGER NOT NULL REFERENCES match_results(id) ON DELETE CASCADE,
    half INTEGER NOT NULL CHECK (half IN (1, 2)),
    source_kind TEXT NOT NULL CHECK (source_kind IN ('photo', 'document')),
    file_id TEXT NOT NULL DEFAULT '',
    file_unique_id TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0 CHECK (file_size >= 0),
    engine TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0 CHECK (duration_ms >= 0),
    raw_json TEXT NOT NULL DEFAULT '{}',
    parsed_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE (result_id, half)
);

CREATE TABLE IF NOT EXISTS match_result_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id INTEGER REFERENCES match_results(id) ON DELETE SET NULL,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    match_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    summary TEXT NOT NULL,
    before_json TEXT NOT NULL DEFAULT '{}',
    after_json TEXT NOT NULL DEFAULT '{}',
    actor_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_result_history_match ON match_result_history (match_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_result_history_season ON match_result_history (season_id, id DESC);

CREATE TABLE IF NOT EXISTS result_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    match_id INTEGER NOT NULL UNIQUE REFERENCES schedule_matches(id) ON DELETE CASCADE,
    source TEXT NOT NULL DEFAULT 'ocr' CHECK (source IN ('ocr', 'manual')),
    edit_result_id INTEGER REFERENCES match_results(id) ON DELETE SET NULL,
    payload_json TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_result_drafts_season ON result_drafts (season_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS result_draft_ocr (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL REFERENCES result_drafts(id) ON DELETE CASCADE,
    half INTEGER NOT NULL CHECK (half IN (1, 2)),
    source_kind TEXT NOT NULL CHECK (source_kind IN ('photo', 'document')),
    file_id TEXT NOT NULL DEFAULT '',
    file_unique_id TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0 CHECK (file_size >= 0),
    engine TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0 CHECK (duration_ms >= 0),
    raw_json TEXT NOT NULL DEFAULT '{}',
    parsed_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE (draft_id, half)
);

CREATE TABLE IF NOT EXISTS result_publication_status (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id INTEGER NOT NULL REFERENCES match_results(id) ON DELETE CASCADE,
    publication_type TEXT NOT NULL DEFAULT 'channel_post' CHECK (publication_type IN ('channel_post')),
    channel_id TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sent', 'verified', 'failed', 'stale')),
    message_id INTEGER,
    publication_attempt_id INTEGER REFERENCES publication_attempts(id) ON DELETE SET NULL,
    error TEXT,
    updated_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (result_id, publication_type)
);

CREATE INDEX IF NOT EXISTS idx_result_publications_result ON result_publication_status (result_id, id);

CREATE TABLE IF NOT EXISTS playoff_tie_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    version_id INTEGER NOT NULL REFERENCES schedule_versions(id) ON DELETE CASCADE,
    tie_id INTEGER NOT NULL UNIQUE REFERENCES playoff_ties(id) ON DELETE CASCADE,
    winner_participant_id INTEGER NOT NULL REFERENCES season_participants(id) ON DELETE RESTRICT,
    loser_participant_id INTEGER REFERENCES season_participants(id) ON DELETE SET NULL,
    method TEXT NOT NULL CHECK (method IN ('aggregate', 'shootout', 'admin_decision')),
    home_total INTEGER,
    away_total INTEGER,
    note TEXT NOT NULL DEFAULT '',
    confirmed_by INTEGER NOT NULL,
    confirmed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_playoff_outcomes_version ON playoff_tie_outcomes (version_id);

CREATE TABLE IF NOT EXISTS standings_preferences (
    season_id INTEGER PRIMARY KEY REFERENCES seasons(id) ON DELETE CASCADE,
    criteria_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS standings_publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    round_number INTEGER CHECK (round_number IS NULL OR round_number > 0),
    channel_id TEXT NOT NULL,
    method TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'verified', 'failed')),
    message_id INTEGER,
    publication_attempt_id INTEGER REFERENCES publication_attempts(id) ON DELETE SET NULL,
    error TEXT,
    actor_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_standings_publications_season
    ON standings_publications (season_id, id DESC);
"""


def publication_style_migration_sql() -> str:
    schema = """
ALTER TABLE stadiums ADD COLUMN country_code TEXT NOT NULL DEFAULT '';
CREATE TABLE publication_emoji_settings (
    slot TEXT NOT NULL CHECK (slot IN ('league', 'stadium', 'flag', 'mvp')),
    country_code TEXT NOT NULL DEFAULT '',
    emoji_id INTEGER NOT NULL REFERENCES emoji_library(id) ON DELETE CASCADE,
    CHECK ((slot = 'flag') = (country_code <> '')),
    PRIMARY KEY (slot, country_code)
);
INSERT INTO publication_emoji_settings (slot, emoji_id)
SELECT 'league', id FROM emoji_library
WHERE LOWER(TRIM(role)) = 'tournament' OR TRIM(role) IN ('турнир', 'Турнир', 'ТУРНИР')
ORDER BY name COLLATE NOCASE, id LIMIT 1;
INSERT INTO publication_emoji_settings (slot, emoji_id)
SELECT 'stadium', id FROM emoji_library
WHERE LOWER(TRIM(role)) = 'stadium' OR TRIM(role) IN ('стадион', 'Стадион', 'СТАДИОН')
ORDER BY name COLLATE NOCASE, id LIMIT 1;
"""
    countries = {(club.stadium_name, club.stadium_city): club.country_code for club in CATALOG_CLUBS}
    for (name, city), code in countries.items():
        name = name.replace("'", "''")
        city = city.replace("'", "''")
        schema += (
            f"UPDATE stadiums SET country_code = '{code}'"
            f" WHERE name = '{name}' COLLATE NOCASE AND city = '{city}' COLLATE NOCASE;\n"
        )
    return schema


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str


MIGRATIONS: tuple[Migration, ...] = (
    Migration(version=1, name="phase_01_foundation", sql=PHASE_01_SCHEMA),
    Migration(version=2, name="phase_02_league_core", sql=PHASE_02_SCHEMA),
    Migration(version=3, name="phase_03_schedule_engine", sql=PHASE_03_SCHEMA),
    Migration(
        version=4,
        name="phase_03_1_club_database",
        sql=catalog_migration_sql(),
    ),
    Migration(
        version=5,
        name="phase_04_ocr_results",
        sql=PHASE_04_SCHEMA,
    ),
    Migration(version=6, name="phase_04_4_publication_style", sql=publication_style_migration_sql()),
    Migration(
        version=7,
        name="phase_05_rating_emojis",
        sql="""
        CREATE TABLE rating_emoji_settings (
            rating INTEGER PRIMARY KEY CHECK (rating BETWEEN 30 AND 100),
            emoji_id INTEGER NOT NULL UNIQUE REFERENCES emoji_library(id) ON DELETE CASCADE
        );
        """,
    ),
    Migration(version=8, name="phase_05_ratings_awards", sql=f"""
        CREATE TABLE rating_formulas (
            version INTEGER PRIMARY KEY,
            formula_json TEXT NOT NULL,
            created_by INTEGER,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO rating_formulas (version, formula_json) VALUES (1, '{json.dumps(DEFAULT_FORMULA)}');
        CREATE TABLE match_ratings (
            result_id INTEGER PRIMARY KEY REFERENCES match_results(id) ON DELETE CASCADE,
            formula_version INTEGER NOT NULL REFERENCES rating_formulas(version),
            snapshot_json TEXT NOT NULL
        );
        CREATE TABLE round_award_choices (
            round_id INTEGER PRIMARY KEY REFERENCES schedule_rounds(id) ON DELETE CASCADE,
            choices_json TEXT NOT NULL
        );
    """),
    Migration(version=9, name="phase_06_automation", sql="""
        CREATE TABLE automation_options (
            season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK(kind IN ('checkin','awards','standings')),
            owner_id INTEGER NOT NULL,
            PRIMARY KEY (season_id, kind)
        );
        CREATE TABLE automation_jobs (
            id INTEGER PRIMARY KEY,
            task_key TEXT NOT NULL UNIQUE,
            season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK(kind IN ('checkin','awards','standings')),
            match_id INTEGER,
            round_id INTEGER,
            owner_id INTEGER NOT NULL,
            due_at TEXT NOT NULL,
            deadline TEXT,
            state TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            retry_at TEXT,
            text TEXT,
            entities TEXT,
            warning TEXT,
            source_stamp TEXT,
            error TEXT,
            channel_id TEXT,
            message_id INTEGER,
            revision INTEGER NOT NULL DEFAULT 0,
            notified_revision INTEGER NOT NULL DEFAULT -1,
            stale_marked INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX ix_automation_due ON automation_jobs(state, due_at, retry_at);
        CREATE INDEX ix_automation_season ON automation_jobs(season_id, due_at);
        CREATE INDEX ix_automation_posts ON automation_jobs(channel_id, message_id);
        CREATE INDEX ix_match_result_history_season_id ON match_result_history(season_id, id);
        CREATE TABLE automation_discussion (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            job_id INTEGER NOT NULL REFERENCES automation_jobs(id) ON DELETE CASCADE,
            PRIMARY KEY(chat_id, message_id)
        );
        CREATE TABLE automation_lineups (
            id INTEGER PRIMARY KEY,
            job_id INTEGER NOT NULL REFERENCES automation_jobs(id) ON DELETE CASCADE,
            match_id INTEGER NOT NULL,
            side TEXT CHECK(side IN ('home','away')),
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            author_id INTEGER,
            original TEXT NOT NULL,
            players TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('review','accepted','superseded','rejected')),
            problem TEXT,
            UNIQUE(chat_id,message_id)
        );
        CREATE UNIQUE INDEX ix_automation_accepted
            ON automation_lineups(match_id, side) WHERE state = 'accepted';
    """),
    Migration(version=10, name="phase_06_1_standings_zones", sql="""
        CREATE TABLE publication_emoji_settings_v10 (
            slot TEXT NOT NULL CHECK (slot IN (
                'league','stadium','flag','mvp','zone_green','zone_yellow','zone_red','zone_blue','zone_purple'
            )),
            country_code TEXT NOT NULL DEFAULT '',
            emoji_id INTEGER NOT NULL REFERENCES emoji_library(id) ON DELETE CASCADE,
            CHECK ((slot = 'flag') = (country_code <> '')),
            PRIMARY KEY (slot, country_code)
        );
        INSERT INTO publication_emoji_settings_v10 SELECT slot,country_code,emoji_id FROM publication_emoji_settings;
        DROP TABLE publication_emoji_settings;
        ALTER TABLE publication_emoji_settings_v10 RENAME TO publication_emoji_settings;
    """),
    Migration(version=11, name="phase_06_2_publication_media", sql="""
        CREATE TABLE publication_emoji_settings_v11 (
            slot TEXT NOT NULL CHECK (slot IN (
                'league','stadium','flag','mvp','time','zone_green','zone_yellow','zone_red','zone_blue','zone_purple'
            )),
            country_code TEXT NOT NULL DEFAULT '',
            emoji_id INTEGER NOT NULL REFERENCES emoji_library(id) ON DELETE CASCADE,
            CHECK ((slot = 'flag') = (country_code <> '')),
            PRIMARY KEY (slot, country_code)
        );
        INSERT INTO publication_emoji_settings_v11 SELECT slot,country_code,emoji_id FROM publication_emoji_settings;
        DROP TABLE publication_emoji_settings;
        ALTER TABLE publication_emoji_settings_v11 RENAME TO publication_emoji_settings;
        CREATE TABLE publication_banners (
            kind TEXT PRIMARY KEY CHECK(kind IN ('MATCHCALL','MATCHES')),
            filename TEXT NOT NULL UNIQUE,
            width INTEGER NOT NULL,
            height INTEGER NOT NULL,
            size_bytes INTEGER NOT NULL
        );
        CREATE TABLE schedule_publication_settings (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            signature TEXT NOT NULL
        );
    """),
    Migration(version=12, name="phase_07_club_display_names", sql="""
        UPDATE clubs SET aliases_json = (
            SELECT json_group_array(value) FROM json_each(json_insert(clubs.aliases_json, '$[#]', clubs.full_name))
            WHERE value <> 'Боруссия' COLLATE NOCASE AND value <> clubs.short_name COLLATE NOCASE
        ), full_name = 'Боруссия'
        WHERE full_name = 'Боруссия Дортмунд' COLLATE NOCASE
          AND NOT EXISTS (SELECT 1 FROM clubs WHERE full_name = 'Боруссия' COLLATE NOCASE);
        UPDATE clubs SET aliases_json = (
            SELECT json_group_array(value) FROM json_each(json_insert(clubs.aliases_json, '$[#]', clubs.full_name))
            WHERE value <> 'Айнтрахт' COLLATE NOCASE AND value <>
                CASE WHEN clubs.short_name = 'Айнтрахт' COLLATE NOCASE THEN clubs.full_name ELSE clubs.short_name END COLLATE NOCASE
        ), short_name = CASE WHEN short_name = 'Айнтрахт' COLLATE NOCASE THEN full_name ELSE short_name END,
           full_name = 'Айнтрахт'
        WHERE full_name = 'Айнтрахт Франкфурт' COLLATE NOCASE
          AND NOT EXISTS (SELECT 1 FROM clubs WHERE full_name = 'Айнтрахт' COLLATE NOCASE);

        UPDATE schedule_matches
        SET home_label = COALESCE((SELECT full_name FROM clubs WHERE id = home_club_id), home_label),
            away_label = COALESCE((SELECT full_name FROM clubs WHERE id = away_club_id), away_label);
        UPDATE playoff_ties
        SET home_label = COALESCE((SELECT c.full_name FROM season_participants p JOIN clubs c ON c.id=p.club_id
                                   WHERE p.id = home_participant_id), home_label),
            away_label = COALESCE((SELECT c.full_name FROM season_participants p JOIN clubs c ON c.id=p.club_id
                                   WHERE p.id = away_participant_id), away_label);
    """),
    Migration(version=13, name="phase_08_channel_isolation", sql="""
        ALTER TABLE templates ADD COLUMN channel_scope TEXT NOT NULL DEFAULT '';
        ALTER TABLE automation_jobs ADD COLUMN scope TEXT NOT NULL DEFAULT '';
        CREATE INDEX ix_automation_scope_state ON automation_jobs(scope, state, due_at);
        CREATE INDEX ix_publication_attempts_channel ON publication_attempts(channel_id);
        CREATE TABLE production_seasons (
            season_id INTEGER PRIMARY KEY REFERENCES seasons(id) ON DELETE CASCADE,
            channel_id INTEGER NOT NULL,
            approved_by INTEGER NOT NULL,
            approved_at TEXT NOT NULL
        );
        CREATE TABLE legacy_test_destination (
            id INTEGER PRIMARY KEY CHECK(id=1),
            channel_id TEXT NOT NULL
        );
        CREATE TABLE active_publication_mode (
            id INTEGER PRIMARY KEY CHECK(id=1),
            season_id INTEGER NOT NULL REFERENCES production_seasons(season_id) ON DELETE CASCADE,
            channel_id INTEGER NOT NULL
        );
        CREATE TABLE publication_delivery (
            channel_id TEXT NOT NULL,
            delivery_key TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('sending','sent','uncertain')),
            message_id INTEGER,
            PRIMARY KEY(channel_id, delivery_key)
        );
        ALTER TABLE result_publication_status RENAME TO previous_result_publication_status;
        CREATE TABLE result_publication_status (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            result_id INTEGER NOT NULL REFERENCES match_results(id) ON DELETE CASCADE,
            publication_type TEXT NOT NULL,
            channel_id TEXT NOT NULL DEFAULT '',
            method TEXT, status TEXT NOT NULL, message_id INTEGER,
            publication_attempt_id INTEGER REFERENCES publication_attempts(id) ON DELETE SET NULL,
            error TEXT, updated_by INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(result_id, publication_type, channel_id)
        );
        INSERT INTO result_publication_status SELECT id, result_id, publication_type, COALESCE(channel_id, ''),
            method,status,message_id,publication_attempt_id,error,updated_by,created_at,updated_at
            FROM previous_result_publication_status;
        DROP TABLE previous_result_publication_status;
        CREATE INDEX idx_result_publications_result ON result_publication_status (result_id, id);
    """),
    Migration(version=14, name="phase_09_public_statistics", sql="""
        ALTER TABLE match_player_stats ADD COLUMN nickname_key TEXT NOT NULL DEFAULT '';
        ALTER TABLE match_player_stats ADD COLUMN position_group TEXT NOT NULL DEFAULT '';
        UPDATE match_player_stats SET nickname_key=lt_nickname_key(nickname), position_group=lt_position_group(position);
        CREATE INDEX ix_public_player_appearances ON match_player_stats(nickname_key, result_id);
        CREATE TABLE public_players (
            id INTEGER PRIMARY KEY,
            nickname_key TEXT NOT NULL UNIQUE
        );
        INSERT INTO public_players(nickname_key)
        SELECT DISTINCT nickname_key FROM match_player_stats WHERE nickname_key <> '' ORDER BY nickname_key;
        CREATE TABLE public_profile_links (
            scope TEXT NOT NULL,
            player_id INTEGER NOT NULL REFERENCES public_players(id),
            telegram_id INTEGER NOT NULL,
            PRIMARY KEY(scope, player_id),
            UNIQUE(scope, telegram_id)
        );
        CREATE TABLE public_link_requests (
            id INTEGER PRIMARY KEY,
            scope TEXT NOT NULL,
            player_id INTEGER NOT NULL REFERENCES public_players(id),
            telegram_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('pending','approved','rejected','cancelled','expired')),
            created_at TEXT NOT NULL,
            decided_at TEXT,
            decided_by INTEGER
        );
        CREATE UNIQUE INDEX ix_public_link_pending_user ON public_link_requests(scope, telegram_id)
            WHERE state='pending';
        CREATE INDEX ix_public_link_queue ON public_link_requests(scope, state, id);
        CREATE TABLE public_statistics_settings (
            scope TEXT PRIMARY KEY,
            min_matches INTEGER NOT NULL CHECK(min_matches BETWEEN 1 AND 100)
        );
    """),
    Migration(version=15, name="phase_09_1_1_season_visibility", sql="""
        ALTER TABLE seasons ADD COLUMN is_public INTEGER NOT NULL DEFAULT 1 CHECK(is_public IN (0,1));
        ALTER TABLE seasons ADD COLUMN awaiting_switch INTEGER NOT NULL DEFAULT 0 CHECK(awaiting_switch IN (0,1));
    """),
    Migration(version=16, name="phase_09_1_2_roblox_accounts", sql="""
        ALTER TABLE public_profile_links ADD COLUMN roblox_id INTEGER;
        CREATE UNIQUE INDEX ix_public_link_roblox ON public_profile_links(scope,roblox_id) WHERE roblox_id IS NOT NULL;
        CREATE INDEX ix_public_roblox_owner ON public_profile_links(roblox_id,telegram_id) WHERE roblox_id IS NOT NULL;
        CREATE INDEX ix_public_telegram_owner ON public_profile_links(telegram_id,roblox_id) WHERE roblox_id IS NOT NULL;
        ALTER TABLE public_link_requests ADD COLUMN roblox_id INTEGER;
        ALTER TABLE public_link_requests ADD COLUMN roblox_username TEXT NOT NULL DEFAULT '';
        ALTER TABLE public_link_requests ADD COLUMN roblox_display TEXT NOT NULL DEFAULT '';
        ALTER TABLE public_link_requests ADD COLUMN roblox_avatar TEXT NOT NULL DEFAULT '';
        ALTER TABLE public_link_requests ADD COLUMN telegram_label TEXT NOT NULL DEFAULT '';
        UPDATE public_link_requests SET state='cancelled' WHERE state='pending' AND roblox_id IS NULL;
        CREATE UNIQUE INDEX ix_public_request_roblox ON public_link_requests(scope,roblox_id)
            WHERE state='pending' AND roblox_id IS NOT NULL;
        CREATE TABLE public_roblox_accounts (
            scope TEXT NOT NULL, roblox_id INTEGER NOT NULL, username TEXT NOT NULL,
            username_key TEXT NOT NULL, display_name TEXT NOT NULL, avatar_url TEXT NOT NULL,
            checked_at TEXT NOT NULL, needs_review INTEGER NOT NULL DEFAULT 0 CHECK(needs_review IN (0,1)),
            PRIMARY KEY(scope,roblox_id)
        );
        CREATE TABLE public_roblox_names (
            scope TEXT NOT NULL, roblox_id INTEGER NOT NULL, username_key TEXT NOT NULL,
            username TEXT NOT NULL, first_seen TEXT NOT NULL,
            PRIMARY KEY(scope,roblox_id,username_key),
            FOREIGN KEY(scope,roblox_id) REFERENCES public_roblox_accounts(scope,roblox_id) ON DELETE CASCADE
        );
        CREATE TABLE public_roblox_aliases (
            scope TEXT NOT NULL, roblox_id INTEGER NOT NULL, player_id INTEGER NOT NULL REFERENCES public_players(id),
            PRIMARY KEY(scope,player_id),
            FOREIGN KEY(scope,roblox_id) REFERENCES public_roblox_accounts(scope,roblox_id) ON DELETE CASCADE
        );
        CREATE INDEX ix_roblox_alias_account ON public_roblox_aliases(scope,roblox_id);
    """),
    Migration(version=17, name="phase_09_3_personal_notifications", sql="""
        CREATE TABLE notification_award_snapshots (
            transport TEXT NOT NULL, channel TEXT NOT NULL, delivery TEXT NOT NULL,
            season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
            round_id INTEGER NOT NULL REFERENCES schedule_rounds(id) ON DELETE CASCADE,
            scope TEXT NOT NULL, extras TEXT NOT NULL,
            PRIMARY KEY(transport,channel,delivery)
        );
        CREATE TABLE notification_preferences (
            scope TEXT NOT NULL, telegram_id INTEGER NOT NULL, kind TEXT NOT NULL, enabled_at TEXT NOT NULL,
            PRIMARY KEY(scope,telegram_id,kind)
        );
        CREATE TABLE notification_favorites (
            scope TEXT NOT NULL, telegram_id INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('club','player')),
            target INTEGER NOT NULL, added_at TEXT NOT NULL, PRIMARY KEY(scope,telegram_id,kind,target)
        );
        CREATE INDEX ix_notification_favorite_target ON notification_favorites(scope,kind,target,telegram_id);
        CREATE TABLE notification_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK(kind IN ('result','move','checkin','reminder','awards')),
            ref INTEGER NOT NULL, match_id INTEGER REFERENCES schedule_matches(id) ON DELETE CASCADE,
            stamp TEXT NOT NULL, happened TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            extras TEXT NOT NULL DEFAULT '{}', UNIQUE(kind,ref,stamp)
        );
        CREATE INDEX ix_notification_event_season ON notification_events(season_id,id);
        CREATE TABLE notification_progress (
            scope TEXT PRIMARY KEY, event_id INTEGER NOT NULL DEFAULT 0,
            recipient INTEGER NOT NULL DEFAULT 0, resume_at TEXT
        );
        CREATE TABLE notification_queue (
            id INTEGER PRIMARY KEY,
            scope TEXT NOT NULL, telegram_id INTEGER NOT NULL, dedupe TEXT NOT NULL,
            event_id INTEGER NOT NULL REFERENCES notification_events(id) ON DELETE CASCADE,
            state TEXT NOT NULL DEFAULT 'queued'
                CHECK(state IN ('queued','sending','sent','cancelled','failed','uncertain')),
            due_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            UNIQUE(scope,telegram_id,dedupe)
        );
        CREATE INDEX ix_notification_queue_due ON notification_queue(scope,state,due_at,id);
        CREATE INDEX ix_notification_queue_event ON notification_queue(event_id);

        CREATE TRIGGER notify_new_result AFTER INSERT ON match_results
        WHEN NEW.kind <> 'cancelled'
        BEGIN
            INSERT OR IGNORE INTO notification_events(season_id,kind,ref,match_id,stamp)
            VALUES(NEW.season_id,'result',NEW.match_id,NEW.match_id,NEW.updated_at);
        END;
        CREATE TRIGGER notify_updated_result AFTER UPDATE ON match_results
        WHEN NEW.kind <> 'cancelled' AND OLD.updated_at <> NEW.updated_at
        BEGIN
            INSERT OR IGNORE INTO notification_events(season_id,kind,ref,match_id,stamp)
            VALUES(NEW.season_id,'result',NEW.match_id,NEW.match_id,NEW.updated_at);
        END;
        CREATE TRIGGER notify_moved_match AFTER UPDATE OF kickoff_at ON schedule_matches
        WHEN julianday(OLD.kickoff_at) <> julianday(NEW.kickoff_at)
            AND NEW.status IN ('scheduled','postponed')
        BEGIN
            INSERT INTO notification_events(season_id,kind,ref,match_id,stamp,extras)
            VALUES(NEW.season_id,'move',NEW.id,NEW.id,
                   NEW.kickoff_at || ':' || lower(hex(randomblob(8))),json_object('from',OLD.kickoff_at,'to',NEW.kickoff_at));
        END;
        CREATE TRIGGER notify_published_manual_awards AFTER UPDATE OF state ON publication_delivery
        WHEN NEW.state='sent' AND OLD.state='sending' AND NEW.message_id IS NOT NULL
        BEGIN
            INSERT OR IGNORE INTO notification_events(season_id,kind,ref,stamp,extras)
            SELECT season_id,'awards',round_id,scope,extras FROM notification_award_snapshots
            WHERE transport='manual' AND channel=NEW.channel_id AND delivery=NEW.delivery_key;
            DELETE FROM notification_award_snapshots
            WHERE transport='manual' AND channel=NEW.channel_id AND delivery=NEW.delivery_key;
        END;
        CREATE TRIGGER notify_published_auto_awards AFTER UPDATE OF state ON automation_jobs
        WHEN NEW.kind='awards' AND NEW.state='sent' AND OLD.state='sending' AND NEW.message_id IS NOT NULL
        BEGIN
            INSERT OR IGNORE INTO notification_events(season_id,kind,ref,stamp,extras)
            SELECT season_id,'awards',round_id,scope,extras FROM notification_award_snapshots
            WHERE transport='auto' AND channel=NEW.channel_id AND delivery=CAST(NEW.id AS TEXT);
            DELETE FROM notification_award_snapshots
            WHERE transport='auto' AND channel=NEW.channel_id AND delivery=CAST(NEW.id AS TEXT);
        END;
        CREATE TRIGGER notify_published_checkin AFTER UPDATE OF state ON automation_jobs
        WHEN NEW.kind='checkin' AND NEW.state='sent' AND OLD.state<>'sent' AND NEW.message_id IS NOT NULL
            AND EXISTS (SELECT 1 FROM schedule_matches WHERE id=NEW.match_id)
        BEGIN
            INSERT OR IGNORE INTO notification_events(season_id,kind,ref,match_id,stamp)
            VALUES(NEW.season_id,'checkin',NEW.id,NEW.match_id,COALESCE(NEW.deadline,''));
        END;
        CREATE TRIGGER notify_checkin_for_accepted_lineup AFTER INSERT ON automation_lineups
        WHEN NEW.state='accepted'
        BEGIN
            INSERT OR IGNORE INTO notification_events(season_id,kind,ref,match_id,stamp)
            SELECT j.season_id,'checkin',j.id,j.match_id,'lineup:' || NEW.id
            FROM automation_jobs j JOIN schedule_matches m ON m.id=j.match_id
            WHERE j.id=NEW.job_id AND j.state='sent' AND j.kind='checkin' AND j.message_id IS NOT NULL;
        END;
        CREATE TRIGGER notify_checkin_for_reviewed_lineup AFTER UPDATE OF state ON automation_lineups
        WHEN NEW.state='accepted' AND OLD.state<>'accepted'
        BEGIN
            INSERT OR IGNORE INTO notification_events(season_id,kind,ref,match_id,stamp)
            SELECT j.season_id,'checkin',j.id,j.match_id,'lineup:' || NEW.id
            FROM automation_jobs j JOIN schedule_matches m ON m.id=j.match_id
            WHERE j.id=NEW.job_id AND j.state='sent' AND j.kind='checkin' AND j.message_id IS NOT NULL;
        END;
    """),
)
LATEST_VERSION = MIGRATIONS[-1].version


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


async def _applied_versions(connection: aiosqlite.Connection) -> set[int]:
    cursor = await connection.execute("SELECT version FROM schema_migrations")
    try:
        rows = await cursor.fetchall()
    finally:
        await cursor.close()
    return {int(row[0]) for row in rows}


async def apply_migrations(connection: aiosqlite.Connection) -> list[int]:
    """Применяет недостающие миграции и возвращает список применённых версий."""
    await connection.create_function("lt_nickname_key", 1, nickname_key, deterministic=True)
    await connection.create_function("lt_position_group", 1, position_group, deterministic=True)
    await connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    await connection.commit()
    applied = await _applied_versions(connection)
    newly_applied: list[int] = []
    for migration in MIGRATIONS:
        if migration.version in applied:
            continue
        record = (
            f"INSERT INTO schema_migrations (version, name, applied_at) "
            f"VALUES ({migration.version}, '{migration.name}', '{_utc_now()}');"
        )
        script = f"BEGIN IMMEDIATE;\n{migration.sql}\n{record}\nCOMMIT;"
        try:
            await connection.executescript(script)
        except Exception:
            try:
                await connection.execute("ROLLBACK")
            except Exception:  # noqa: BLE001 - откат мог уже произойти
                logger.warning("Не удалось откатить миграцию %s", migration.version)
            raise
        newly_applied.append(migration.version)
        logger.info("Применена миграция SQLite %s (%s)", migration.version, migration.name)
    return newly_applied


async def current_schema_version(connection: aiosqlite.Connection) -> int:
    cursor = await connection.execute(
        "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
    )
    try:
        row = await cursor.fetchone()
    finally:
        await cursor.close()
    return int(row[0]) if row is not None else 0
