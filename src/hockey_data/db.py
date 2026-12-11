"""SQLite storage for hockey facts (games, rosters, availability, positions).

The database holds observable facts only: what happened on the ice, who is
available, which positions a player can fill. Anything a model derives from
them lives somewhere else, in whatever tool consumes this file.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from hockey_data import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS shift_games (
    nhl_game_id TEXT PRIMARY KEY,
    season TEXT NOT NULL,
    game_date TEXT,
    status TEXT,
    shifts INTEGER,
    players INTEGER,
    checked_at TEXT
);

CREATE TABLE IF NOT EXISTS player_game_toi (
    season TEXT NOT NULL,
    nhl_game_id TEXT NOT NULL,
    nhl_player_id INTEGER NOT NULL,
    team TEXT,
    ev_seconds INTEGER,
    pp_seconds INTEGER,
    sh_seconds INTEGER,
    total_seconds INTEGER,
    PRIMARY KEY (nhl_game_id, nhl_player_id)
);

CREATE TABLE IF NOT EXISTS players (
    player_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    position TEXT,
    age INTEGER,
    team TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS player_seasons (
    player_id INTEGER NOT NULL,
    season TEXT NOT NULL,
    team TEXT NOT NULL,
    gp INTEGER,
    g INTEGER,
    a INTEGER,
    p INTEGER,
    pim INTEGER,
    plus_minus INTEGER,
    toi_seconds INTEGER,
    es_seconds INTEGER,
    pp_seconds INTEGER,
    sh_seconds INTEGER,
    ppp INTEGER,
    shp INTEGER,
    sog INTEGER,
    hits INTEGER,
    blocks INTEGER,
    fow INTEGER,
    fol INTEGER,
    wins INTEGER,
    losses INTEGER,
    ga INTEGER,
    sv INTEGER,
    shots_against INTEGER,
    shutouts INTEGER,
    gaa REAL,
    sv_pct REAL,
    PRIMARY KEY (player_id, season, team)
);

CREATE TABLE IF NOT EXISTS games (
    game_id TEXT PRIMARY KEY,
    nhl_game_id TEXT,
    season TEXT NOT NULL,
    game_date TEXT NOT NULL,
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    game_type INTEGER DEFAULT 2
);

CREATE TABLE IF NOT EXISTS team_games (
    team TEXT NOT NULL,
    game_id TEXT NOT NULL,
    season TEXT NOT NULL,
    game_date TEXT NOT NULL,
    opponent TEXT NOT NULL,
    home INTEGER NOT NULL,
    PRIMARY KEY (team, game_id)
);

CREATE TABLE IF NOT EXISTS skater_games (
    player_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    season TEXT NOT NULL,
    game_date TEXT NOT NULL,
    team TEXT,
    opponent TEXT,
    home INTEGER,
    score TEXT,
    toi_seconds INTEGER,
    es_seconds INTEGER,
    pp_seconds INTEGER,
    sh_seconds INTEGER,
    g INTEGER,
    a INTEGER,
    p INTEGER,
    pim INTEGER,
    plus_minus INTEGER,
    esg INTEGER,
    ppg INTEGER,
    shg INTEGER,
    esa INTEGER,
    ppa INTEGER,
    sha INTEGER,
    ppp INTEGER,
    shp INTEGER,
    sog INTEGER,
    sh_pct REAL,
    hits INTEGER,
    blocks INTEGER,
    fow INTEGER,
    fol INTEGER,
    PRIMARY KEY (player_id, game_id)
);

CREATE TABLE IF NOT EXISTS goalie_games (
    player_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    season TEXT NOT NULL,
    game_date TEXT NOT NULL,
    team TEXT,
    opponent TEXT,
    home INTEGER,
    score TEXT,
    toi_seconds INTEGER,
    ga INTEGER,
    sv INTEGER,
    shots_against INTEGER,
    wins INTEGER,
    losses INTEGER,
    shutouts INTEGER,
    gaa REAL,
    sv_pct REAL,
    PRIMARY KEY (player_id, game_id)
);

CREATE TABLE IF NOT EXISTS league_settings (
    league_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT,
    PRIMARY KEY (league_id, key)
);

CREATE TABLE IF NOT EXISTS scoring_categories (
    league_id TEXT NOT NULL,
    category TEXT NOT NULL,
    weight REAL NOT NULL,
    kind TEXT NOT NULL,
    PRIMARY KEY (league_id, category)
);

CREATE TABLE IF NOT EXISTS league_weeks (
    league_id TEXT NOT NULL,
    season TEXT NOT NULL,
    week INTEGER NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    PRIMARY KEY (league_id, season, week)
);

CREATE TABLE IF NOT EXISTS yahoo_players (
    league_id TEXT NOT NULL,
    yahoo_player_id TEXT NOT NULL,
    name TEXT NOT NULL,
    team TEXT,
    positions TEXT,
    kind TEXT,
    status TEXT,
    availability TEXT,
    opponent TEXT,
    pct_rostered REAL,
    fan_pts REAL,
    stats_json TEXT,
    player_id INTEGER,
    updated_at TEXT,
    PRIMARY KEY (league_id, yahoo_player_id)
);

CREATE TABLE IF NOT EXISTS player_availability (
    player_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    expected_return TEXT,
    source TEXT,
    note TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS player_availability_override (
    player_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    expected_return TEXT,
    note TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS player_availability_history (
    player_id INTEGER NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (player_id, start_date, source)
);
CREATE INDEX IF NOT EXISTS idx_availability_history_dates
    ON player_availability_history (start_date, end_date);

CREATE TABLE IF NOT EXISTS nhl_player_map (
    nhl_player_id INTEGER PRIMARY KEY,
    player_id INTEGER,
    name TEXT,
    team TEXT,
    matched INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS api_skater_games (
    season TEXT NOT NULL,
    nhl_game_id TEXT NOT NULL,
    nhl_player_id INTEGER NOT NULL,
    team TEXT,
    g INTEGER, a INTEGER, sog INTEGER, hits INTEGER, blocks INTEGER,
    pp_goals INTEGER, pim INTEGER, plus_minus INTEGER,
    toi_seconds INTEGER, ppp INTEGER, fow INTEGER, fol INTEGER,
    PRIMARY KEY (nhl_game_id, nhl_player_id)
);

CREATE TABLE IF NOT EXISTS api_goalie_games (
    season TEXT NOT NULL,
    nhl_game_id TEXT NOT NULL,
    nhl_player_id INTEGER NOT NULL,
    team TEXT,
    ga INTEGER, saves INTEGER, shots INTEGER, toi_seconds INTEGER,
    decision TEXT, starter INTEGER, shutout INTEGER,
    PRIMARY KEY (nhl_game_id, nhl_player_id)
);

CREATE TABLE IF NOT EXISTS api_rosters (
    season TEXT NOT NULL,
    team TEXT NOT NULL,
    nhl_player_id INTEGER NOT NULL,
    first_name TEXT, last_name TEXT, position TEXT, sweater INTEGER,
    birth_date TEXT,
    PRIMARY KEY (season, team, nhl_player_id)
);

CREATE INDEX IF NOT EXISTS idx_skater_games_season_date
    ON skater_games (season, game_date);
CREATE INDEX IF NOT EXISTS idx_skater_games_player_date
    ON skater_games (player_id, game_date);
CREATE INDEX IF NOT EXISTS idx_goalie_games_season_date
    ON goalie_games (season, game_date);
CREATE INDEX IF NOT EXISTS idx_goalie_games_player_date
    ON goalie_games (player_id, game_date);
CREATE INDEX IF NOT EXISTS idx_team_games_season_date
    ON team_games (season, game_date);
CREATE INDEX IF NOT EXISTS idx_yahoo_players_league
    ON yahoo_players (league_id);
"""

UPSERT_KEYS: dict[str, tuple[str, ...]] = {
    "players": ("player_id",),
    "player_seasons": ("player_id", "season", "team"),
    "games": ("game_id",),
    "team_games": ("team", "game_id"),
    "skater_games": ("player_id", "game_id"),
    "goalie_games": ("player_id", "game_id"),
    "league_settings": ("league_id", "key"),
    "scoring_categories": ("league_id", "category"),
    "league_weeks": ("league_id", "season", "week"),
    "yahoo_players": ("league_id", "yahoo_player_id"),
    "player_availability": ("player_id",),
    "player_availability_override": ("player_id",),
    "nhl_player_map": ("nhl_player_id",),
    "api_skater_games": ("nhl_game_id", "nhl_player_id"),
    "api_goalie_games": ("nhl_game_id", "nhl_player_id"),
    "api_rosters": ("season", "team", "nhl_player_id"),
    # Les présences et les splits de force ont été déplacés ici : leurs clés
    # d'upsert doivent suivre, sinon `shifts` échoue sur chaque match.
    "shift_games": ("nhl_game_id",),
    "player_game_toi": ("nhl_game_id", "nhl_player_id"),
}

def facts_tables() -> set[str]:
    """Every table this package defines, parsed from the schema."""
    return set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA))


def prune_foreign_tables(conn: sqlite3.Connection) -> list[str]:
    """Drop every table this package does not own.

    An imported file may carry tables written by whatever tool consumed it
    (caches, derived tables, history). None of that belongs in a facts
    database, and naming them here would tie this package to a specific tool.
    """
    keep = facts_tables()
    dropped = []
    for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%'"
    ):
        if name in keep:
            continue
        conn.execute(f"DROP TABLE IF EXISTS {name}")
        dropped.append(name)
    conn.commit()
    return dropped


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Open the project database, creating it and the schema if needed."""
    db_path = path or config.DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


# Columns added after the first schema version. CREATE TABLE IF NOT EXISTS
# does not alter existing tables, so keep this list for local upgrades.
MIGRATION_COLUMNS: dict[str, dict[str, str]] = {
    "api_rosters": {"birth_date": "TEXT"},
    "goalie_games": {"score": "TEXT"},
}


def _migrate(conn: sqlite3.Connection) -> None:
    # Tables retired from the schema; drop them when upgrading an old database.
    for table in ("player_pair_toi", "player_game_role", "player_aliases"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    # Quanthockey ids are gone: the Yahoo link is the canonical player id.
    yahoo_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(yahoo_players)")
    }
    if "player_id" not in yahoo_columns and "quanthockey_player_id" in yahoo_columns:
        conn.execute(
            "ALTER TABLE yahoo_players "
            "RENAME COLUMN quanthockey_player_id TO player_id"
        )
    for table, columns in MIGRATION_COLUMNS.items():
        existing = {
            row["name"]
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for column, column_type in columns.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")


def init_db(path: Path | None = None) -> Path:
    """Create all tables and indexes, returning the database path."""
    db_path = path or config.DB_PATH
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
    return db_path


def upsert(
    conn: sqlite3.Connection,
    table: str,
    rows: Iterable[dict[str, Any]],
    *,
    keys: dict[str, tuple[str, ...]] | None = None,
) -> int:
    """Insert or update rows in ``table`` using its natural key.

    Rows may omit columns; missing values become NULL. Returns the number of
    input rows processed (not the number of changed SQLite rows).
    ``keys`` overrides the module key map, for callers that own extra tables.
    """
    rows = list(rows)
    if not rows:
        return 0
    key_columns = (keys or UPSERT_KEYS).get(table)
    if not key_columns:
        raise ValueError(f"No upsert key configured for table {table!r}")

    columns: list[str] = []
    for row in rows:
        for column in row:
            if column not in columns:
                columns.append(column)
    placeholders = ", ".join("?" for _ in columns)
    column_sql = ", ".join(columns)
    updates = ", ".join(
        f"{column}=excluded.{column}" for column in columns if column not in key_columns
    )
    conflict_sql = ", ".join(key_columns)
    if updates:
        sql = (
            f"INSERT INTO {table} ({column_sql}) VALUES ({placeholders}) "
            f"ON CONFLICT ({conflict_sql}) DO UPDATE SET {updates}"
        )
    else:
        sql = (
            f"INSERT OR IGNORE INTO {table} ({column_sql}) "
            f"VALUES ({placeholders})"
        )

    values = [[row.get(column) for column in columns] for row in rows]
    conn.executemany(sql, values)
    return len(rows)


def upsert_many(
    conn: sqlite3.Connection,
    table: str,
    rows: Iterable[dict[str, Any]],
    chunk_size: int = 1000,
    *,
    keys: dict[str, tuple[str, ...]] | None = None,
) -> int:
    """Chunked upsert for long scrapes."""
    total = 0
    chunk: list[dict[str, Any]] = []
    for row in rows:
        chunk.append(row)
        if len(chunk) >= chunk_size:
            total += upsert(conn, table, chunk, keys=keys)
            conn.commit()
            chunk = []
    if chunk:
        total += upsert(conn, table, chunk, keys=keys)
        conn.commit()
    return total


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = [
        "players",
        "player_seasons",
        "games",
        "team_games",
        "skater_games",
        "goalie_games",
        "league_weeks",
        "yahoo_players",
        "player_availability",
        "league_settings",
        "scoring_categories",
    ]
    result: dict[str, int] = {}
    for table in tables:
        try:
            result[table] = int(
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            )
        except sqlite3.OperationalError:
            result[table] = 0
    return result
