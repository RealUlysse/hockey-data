"""Export must copy by column name.

A live database can gain a column after a schema is written (`goalie_games.score`
was appended by an ALTER). A positional ``INSERT ... SELECT *`` then shifts every
value after it, which corrupted a published snapshot once already.
"""

import sqlite3
from types import SimpleNamespace

from hockey_data import db
from hockey_data.cli import cmd_export_season


def test_export_copies_by_column_name(tmp_path):
    source = tmp_path / "facts.db"
    db.init_db(source)
    conn = sqlite3.connect(source)
    # Rebuild goalie_games with the live ordering: score last, not eighth.
    conn.executescript(
        """
        CREATE TABLE goalie_games_legacy AS
        SELECT player_id, game_id, season, game_date, team, opponent, home,
               toi_seconds, ga, sv, shots_against, wins, losses, shutouts,
               gaa, sv_pct, score
        FROM goalie_games;
        DROP TABLE goalie_games;
        CREATE TABLE goalie_games AS SELECT * FROM goalie_games_legacy;
        DROP TABLE goalie_games_legacy;
        """
    )
    conn.execute(
        "INSERT INTO goalie_games VALUES"
        " (1, 'g1', '2025-26', '2025-10-07', 'AAA', 'BBB', 1,"
        "  3544, 3, 34, 37, 0, 1, 0, 3.05, 0.919, '(2-3)')"
    )
    conn.commit()
    conn.close()

    out = tmp_path / "snapshot.db"
    cmd_export_season(
        SimpleNamespace(
            season="2025-26", prior="2024-25", out=str(out), db=str(source)
        )
    )

    check = sqlite3.connect(out)
    row = check.execute(
        "SELECT score, toi_seconds, ga, sv, shots_against, wins FROM goalie_games"
    ).fetchone()
    check.close()
    assert row == ("(2-3)", 3544, 3, 34, 37, 0)


def test_the_positions_ship_without_the_league_id(tmp_path):
    """Multi-position eligibility is needed; the league id is not."""
    source = tmp_path / "facts.db"
    db.init_db(source)
    conn = sqlite3.connect(source)
    conn.execute(
        "INSERT INTO yahoo_players (league_id, yahoo_player_id, name, positions,"
        " player_id) VALUES ('141318', '7556', 'Test Player', 'C,LW', 42)"
    )
    conn.commit()
    conn.close()

    out = tmp_path / "snapshot.db"
    cmd_export_season(
        SimpleNamespace(
            season="2025-26", prior="2024-25", out=str(out), db=str(source)
        )
    )

    check = sqlite3.connect(out)
    row = check.execute(
        "SELECT league_id, positions, player_id FROM yahoo_players"
    ).fetchone()
    check.close()
    assert row == ("league", "C,LW", 42)
