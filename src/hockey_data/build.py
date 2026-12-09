"""Build the facts dataset from the NHL API and Yahoo.

Quanthockey is no longer used: season totals are derived from the game logs and
player metadata comes from the NHL roster pages.
"""

from __future__ import annotations

from datetime import date
from typing import Iterable

from rich.console import Console

from hockey_data import db
from hockey_data.scrapers import nhl
from hockey_data.scrapers.yahoo import YahooScraper
from hockey_data.yahoo import _match_yahoo_to_players

console = Console()


def current_season_label(today: date | None = None) -> str:
    """NHL season label for a date (July starts the next season)."""
    today = today or date.today()
    start = today.year if today.month >= 7 else today.year - 1
    return f"{start}-{str(start + 1)[-2:]}"


def build_schedule(conn, seasons: Iterable[str], refresh: bool = False) -> dict:
    summary: dict[str, int] = {}
    for season in seasons:
        console.print(f"[yellow]NHL schedule {season}...[/yellow]")
        game_rows, team_rows = nhl.schedule_rows(season, refresh=refresh)
        db.upsert(conn, "games", game_rows)
        db.upsert(conn, "team_games", team_rows)
        conn.commit()
        summary[season] = len(game_rows)
        console.print(f"[green]  {len(game_rows)} regular-season games[/green]")
    return summary


def rebuild_season_totals(conn, seasons: Iterable[str] | None = None) -> dict:
    """Derive ``player_seasons`` from the per-game skater and goalie logs."""
    season_list = list(seasons or [])
    if not season_list:
        season_list = [
            row[0]
            for row in conn.execute(
                "SELECT season FROM skater_games UNION "
                "SELECT season FROM goalie_games ORDER BY season"
            )
        ]
    placeholders = ",".join("?" for _ in season_list)
    conn.execute(
        f"DELETE FROM player_seasons WHERE season IN ({placeholders})", season_list
    )
    skaters = conn.execute(
        f"""
        INSERT INTO player_seasons (
            player_id, season, team, gp, g, a, p, pim, plus_minus,
            toi_seconds, es_seconds, pp_seconds, sh_seconds, ppp, shp,
            sog, hits, blocks, fow, fol
        )
        SELECT player_id, season, team,
               SUM(CASE
                     WHEN COALESCE(toi_seconds, 0) > 0
                       OR COALESCE(g, 0) + COALESCE(a, 0) + COALESCE(sog, 0)
                          + COALESCE(hits, 0) + COALESCE(blocks, 0) > 0
                     THEN 1 ELSE 0
                   END),
               SUM(g), SUM(a), SUM(g) + SUM(a), SUM(pim), SUM(plus_minus),
               SUM(toi_seconds), SUM(es_seconds), SUM(pp_seconds),
               SUM(sh_seconds), SUM(ppp), SUM(shp),
               SUM(sog), SUM(hits), SUM(blocks), SUM(fow), SUM(fol)
        FROM skater_games
        WHERE season IN ({placeholders})
        GROUP BY player_id, season, team
        """,
        season_list,
    ).rowcount
    goalies = conn.execute(
        f"""
        INSERT INTO player_seasons (
            player_id, season, team, gp, wins, losses, ga, sv,
            shots_against, shutouts, toi_seconds, gaa, sv_pct
        )
        SELECT player_id, season, team, COUNT(*),
               SUM(wins), SUM(losses), SUM(ga), SUM(sv),
               SUM(shots_against), SUM(shutouts), SUM(toi_seconds),
               CASE WHEN SUM(toi_seconds) > 0
                    THEN SUM(ga) * 3600.0 / SUM(toi_seconds) END,
               CASE WHEN SUM(shots_against) > 0
                    THEN SUM(sv) * 1.0 / SUM(shots_against) END
        FROM goalie_games
        WHERE season IN ({placeholders})
        GROUP BY player_id, season, team
        """,
        season_list,
    ).rowcount
    conn.commit()
    return {"skaters": skaters, "goalies": goalies}


def refresh_player_metadata(conn) -> int:
    """Refresh name/team/kind/position from the NHL rosters and last game."""
    last_team: dict[int, str] = {}
    for table in ("skater_games", "goalie_games"):
        for player_id, team in conn.execute(
            f"""
            SELECT player_id, team FROM (
                SELECT player_id, team,
                       ROW_NUMBER() OVER (
                           PARTITION BY player_id ORDER BY game_date DESC
                       ) AS rn
                FROM {table}
            ) WHERE rn = 1
            """
        ):
            last_team[int(player_id)] = team

    rows = []
    for player_id, first, last, team, position in conn.execute(
        """
        SELECT r.nhl_player_id, r.first_name, r.last_name, r.team, r.position
        FROM api_rosters r
        JOIN (
            SELECT nhl_player_id, MAX(season) AS season
            FROM api_rosters GROUP BY nhl_player_id
        ) latest
          ON latest.nhl_player_id = r.nhl_player_id
         AND latest.season = r.season
        GROUP BY r.nhl_player_id
        """
    ):
        position = (position or "").upper()
        kind = "goalie" if position == "G" else "skater"
        coarse = "G" if kind == "goalie" else "D" if position == "D" else "F"
        name = f"{first or ''} {last or ''}".strip()
        rows.append(
            {
                "player_id": int(player_id),
                "name": name,
                "team": last_team.get(int(player_id)) or team,
                "kind": kind,
                "position": coarse,
            }
        )
    if rows:
        db.upsert_many(conn, "players", rows)
        conn.commit()
    return len(rows)


def build_yahoo(
    conn,
    league_id: str,
    season: str,
    *,
    refresh: bool = True,
) -> dict:
    yahoo = YahooScraper()
    console.print(f"[yellow]Yahoo league {league_id} settings...[/yellow]")
    settings = yahoo.scrape_settings(league_id)
    setting_rows = [
        {"league_id": league_id, "key": key, "value": value}
        for key, value in settings.get("settings", {}).items()
    ]
    category_rows = [
        {
            "league_id": league_id,
            "category": category["category"],
            "weight": category["weight"],
            "kind": category["kind"],
        }
        for category in settings.get("categories", [])
    ]
    db.upsert(conn, "league_settings", setting_rows)
    db.upsert(conn, "scoring_categories", category_rows)
    conn.commit()
    console.print(
        f"[green]  {len(setting_rows)} settings, "
        f"{len(category_rows)} scoring categories[/green]"
    )

    console.print(f"[yellow]Yahoo weekly periods {season}...[/yellow]")
    weeks = yahoo.scrape_weeks(league_id, season)
    db.upsert(conn, "league_weeks", weeks)
    conn.commit()
    console.print(f"[green]  {len(weeks)} weeks[/green]")

    console.print("[yellow]Yahoo available players...[/yellow]")
    available = yahoo.scrape_available_players(league_id)
    # Players who have since been added to a roster must not remain in the
    # available-player snapshot set. Mark the previous snapshot stale first;
    # the current snapshot is upserted on top of it.
    conn.execute(
        "UPDATE yahoo_players SET availability = 'stale' WHERE league_id = ?",
        (league_id,),
    )
    matched = _match_yahoo_to_players(conn, available)
    db.upsert(conn, "yahoo_players", available)
    conn.commit()
    console.print(
        f"[green]  {len(available)} available players, "
        f"{matched} matched to players[/green]"
    )
    return {
        "settings": len(setting_rows),
        "categories": len(category_rows),
        "weeks": len(weeks),
        "available_players": len(available),
        "matched": matched,
    }


def build_database(
    *,
    seasons: Iterable[str],
    league_id: str,
    include_yahoo: bool = True,
    refresh: bool = False,
) -> dict:
    path = db.init_db()
    seasons = sorted(seasons)
    with db.connect(path) as conn:
        schedule = build_schedule(conn, seasons, refresh=refresh)
        totals = rebuild_season_totals(conn, seasons)
        refreshed = refresh_player_metadata(conn)
        yahoo = None
        if include_yahoo:
            try:
                yahoo = build_yahoo(
                    conn, league_id, current_season_label(), refresh=refresh
                )
            except Exception as exc:
                console.print(f"[red]Yahoo build failed: {exc}[/red]")
        result = {
            "db": str(path),
            "schedule": schedule,
            "totals": totals,
            "players_refreshed": refreshed,
            "yahoo": yahoo,
            "counts": db.counts(conn),
        }
        console.print("[bold green]Dataset build complete[/bold green]")
        return result
