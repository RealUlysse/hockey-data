"""The facts database owns exactly the tables this package declares."""

import sqlite3

from hockey_data import db


def test_shift_tables_are_facts():
    # Shift charts and the strength splits derived from them are observable
    # facts, so they belong here rather than in a consumer's database.
    facts = db.facts_tables()
    assert "shift_games" in facts
    assert "player_game_toi" in facts


def test_prune_drops_only_foreign_tables():
    conn = sqlite3.connect(":memory:")
    conn.executescript(db.SCHEMA)
    conn.execute("CREATE TABLE someone_elses_cache (x INTEGER)")
    conn.execute("INSERT INTO players VALUES (1, 'A', 'skater', 'C', 25, 'MTL', 'x')")
    dropped = db.prune_foreign_tables(conn)
    assert dropped == ["someone_elses_cache"]
    assert conn.execute("SELECT COUNT(*) FROM players").fetchone()[0] == 1


def test_facts_tables_are_upsertable():
    for table in ("players", "skater_games", "yahoo_players", "nhl_player_map"):
        assert table in db.UPSERT_KEYS


def test_shift_tables_are_upsertable():
    # Moving the shift tables into the facts package without their upsert keys
    # made `shifts` fail on every game.
    assert "shift_games" in db.UPSERT_KEYS
    assert "player_game_toi" in db.UPSERT_KEYS
