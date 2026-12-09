"""CLI d'ingestion des données NHL / blessures / positions.

Produit une base SQLite unique consommée par le moteur de ligue.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

from . import config, db
from .auth.session import is_yahoo_authenticated, load_yahoo_cookies
from .auth.yahoo import import_from_browser, login_yahoo, verify_yahoo_session
from .availability import build_history
from .build import build_database, build_yahoo, current_season_label, rebuild_season_totals
from .ingest import (
    build_player_crosswalk,
    ingest_api_season,
    ingest_rosters,
    sync_api_games,
)
from .scrapers import nhl
from .shifts import ingest_shifts
from .scrapers.espn import sync_espn_injuries
from .yahoo import sync_positions

TABLES = [
    "players",
    "player_seasons",
    "api_rosters",
    "games",
    "team_games",
    "skater_games",
    "goalie_games",
    "yahoo_players",
    "nhl_player_map",
    "player_availability",
    "player_availability_override",
    "player_availability_history",
    "league_weeks",
    "league_settings",
    "scoring_categories",
]


def _target(args: argparse.Namespace) -> Path | None:
    return Path(args.db) if args.db else None


def cmd_init(args: argparse.Namespace) -> int:
    path = db.init_db(_target(args))
    print(path)
    return 0


def cmd_import_legacy(args: argparse.Namespace) -> int:
    source = Path(args.source).resolve()
    if not source.exists():
        raise SystemExit(f"source database not found: {source}")
    target = _target(args) or config.DB_PATH
    if target.exists() and not args.force:
        raise SystemExit(f"{target} exists; use --force to overwrite")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()

    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    db.init_db(target)
    conn = db.connect(target)
    try:
        dropped = db.prune_foreign_tables(conn)
    finally:
        conn.close()
    if dropped:
        print(f"dropped {len(dropped)} foreign table(s): {', '.join(dropped)}")
    print(f"imported {source} -> {target}")
    return 0



def cmd_shifts(args: argparse.Namespace) -> int:
    """Ingest NHL shift charts, with the HTML time-on-ice reports as fallback."""
    season_list = [part.strip() for part in args.seasons.split(",") if part.strip()]
    db.init_db(_target(args))
    conn = db.connect(_target(args))
    try:
        counts = ingest_shifts(
            conn,
            season_list,
            since=args.since,
            refresh=args.refresh,
            limit=args.limit,
            workers=args.workers,
        )
    finally:
        conn.close()
    print(
        f"ingested {counts['games']} games: ok {counts['ok']}, "
        f"mismatch {counts['mismatch']}, unmapped {counts['unmapped']}, "
        f"empty {counts['empty']}, failed {counts['failed']}"
    )
    return 0



def cmd_export_season(args: argparse.Namespace) -> int:
    """Write a standalone database for one season, plus the season before it.

    Built for someone replaying a season offline: only the facts the engine
    reads, only the seasons asked for, and the NHL roster positions so the
    C/LW/RW eligibility is the real one.
    """
    source = _target(args) or config.DB_PATH
    if not source.exists():
        raise SystemExit(f"database not found: {source}")
    seasons = [args.season]
    if args.prior:
        seasons.append(args.prior)

    target = Path(args.out)
    if target.exists():
        target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    db.init_db(target)

    # What a league replay reads: players, schedule, game logs, availability,
    # and the NHL positions that make slot eligibility realistic.
    exported = (
        "players",
        "team_games",
        "skater_games",
        "goalie_games",
        "player_availability",
        "player_availability_history",
        "api_rosters",
        "yahoo_players",
    )
    # Tables copiées en projection et non en entier : la feuille de positions
    # Yahoo est ce qui rend l'éligibilité C/LW/RW réelle, mais elle porte
    # l'identifiant de la ligue et des colonnes de session qui n'ont rien à
    # faire dans un instantané public.
    projections = {
        "yahoo_players": {
            "league_id": "'league'",
            "yahoo_player_id": "yahoo_player_id",
            "name": "name",
            "team": "team",
            "positions": "positions",
            "kind": "kind",
            "status": "status",
            "player_id": "player_id",
        }
    }
    conn = sqlite3.connect(f"file:{target}", uri=True)
    try:
        conn.execute("ATTACH DATABASE ? AS src", (str(source),))
        present = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM src.sqlite_master WHERE type = 'table'"
            )
        }
        copied: dict[str, int] = {}
        for table in exported:
            if table not in present:
                continue
            # Copy by column name, never by position: a table that gained a
            # column since the schema was written (`goalie_games.score` was
            # appended by an ALTER on the live database) would otherwise shift
            # every value after it and silently corrupt the snapshot.
            if table in projections:
                columns = list(projections[table])
                collist = ", ".join(columns)
                selectlist = ", ".join(projections[table][name] for name in columns)
            else:
                target_columns = [
                    row[1] for row in conn.execute(f"PRAGMA main.table_info({table})")
                ]
                source_columns = {
                    row[1] for row in conn.execute(f"PRAGMA src.table_info({table})")
                }
                columns = [name for name in target_columns if name in source_columns]
                collist = ", ".join(columns)
                selectlist = collist
            if "season" in columns:
                placeholders = ",".join("?" * len(seasons))
                conn.execute(
                    f"INSERT INTO main.{table} ({collist})"
                    f" SELECT {selectlist} FROM src.{table}"
                    f" WHERE season IN ({placeholders})",
                    seasons,
                )
            else:
                conn.execute(
                    f"INSERT INTO main.{table} ({collist})"
                    f" SELECT {selectlist} FROM src.{table}"
                )
            copied[table] = conn.execute(
                f"SELECT COUNT(*) FROM main.{table}"
            ).fetchone()[0]
        conn.commit()
    finally:
        conn.close()
    # Drop the empty tables the schema creates but the export does not use.
    cleanup = sqlite3.connect(target)
    try:
        for table in db.facts_tables() - set(exported):
            cleanup.execute(f"DROP TABLE IF EXISTS {table}")
        cleanup.execute("VACUUM")
        cleanup.commit()
    finally:
        cleanup.close()
    size = target.stat().st_size / 1e6
    print(f"wrote {target} ({size:.1f} MB) for seasons {', '.join(seasons)}")
    print("  " + ", ".join(f"{table}:{rows}" for table, rows in copied.items()))
    return 0


def cmd_sync_games(args: argparse.Namespace) -> int:
    conn = db.connect(_target(args))
    try:
        result = ingest_api_season(conn, args.season, workers=args.workers, refresh=args.refresh)
        date_from = args.date_from or f"{args.season[:4]}-09-01"
        date_to = args.date_to or f"{int(args.season[:4]) + 1}-07-01"
        promoted = sync_api_games(conn, date_from, date_to)
        coverage = shift_coverage(conn, date_from, date_to)
    finally:
        conn.close()
    print(f"ingest: {result}")
    print(f"promoted {date_from} -> {date_to}: {promoted}")
    if coverage["missing_games"] or coverage["null_splits"]:
        print(
            f"warning: {coverage['missing_games']} of these games have no shift "
            f"TOI, {coverage['null_splits']} skater rows have no strength split; "
            "run `hockey-data shifts --seasons <season>`"
        )
    return 0


def cmd_sync_rosters(args: argparse.Namespace) -> int:
    conn = db.connect(_target(args))
    try:
        count = ingest_rosters(conn, [args.season], workers=args.workers)
    finally:
        conn.close()
    print(f"{count} roster rows for {args.season}")
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    seasons = [part.strip() for part in args.seasons.split(",") if part.strip()]
    conn = db.connect(_target(args))
    try:
        for season in seasons:
            game_rows, team_rows = nhl.schedule_rows(season, refresh=args.refresh)
            db.upsert(conn, "games", game_rows)
            db.upsert(conn, "team_games", team_rows)
            conn.commit()
            print(f"{season}: {len(game_rows)} regular-season games")
    finally:
        conn.close()
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    seasons = [part.strip() for part in args.seasons.split(",") if part.strip()]
    result = build_database(
        seasons=seasons,
        league_id=args.league_id,
        refresh=args.refresh,
        include_yahoo=args.yahoo,
    )
    for name, count in result.get("counts", {}).items():
        print(f"{name:32} {count}")
    return 0


def cmd_totals(args: argparse.Namespace) -> int:
    seasons = (
        [part.strip() for part in args.seasons.split(",") if part.strip()]
        if args.seasons
        else None
    )
    conn = db.connect(_target(args))
    try:
        result = rebuild_season_totals(conn, seasons)
    finally:
        conn.close()
    print(f"{result['skaters']} skater rows, {result['goalies']} goalie rows")
    return 0


def cmd_yahoo(args: argparse.Namespace) -> int:
    conn = db.connect(_target(args))
    try:
        current = args.season or current_season_label()
        result = build_yahoo(conn, args.league_id, current)
    finally:
        conn.close()
    print(result)
    return 0


def cmd_crosswalk(args: argparse.Namespace) -> int:
    conn = db.connect(_target(args))
    try:
        report = build_player_crosswalk(conn, write=not args.dry_run)
        total = conn.execute("SELECT COUNT(*) FROM nhl_player_map").fetchone()[0]
    finally:
        conn.close()
    print(
        f"resolved {report['resolved']}, ambiguous {len(report['ambiguous'])}, "
        f"unknown {len(report['unknown'])}, map rows {total}"
    )
    for row in report["ambiguous"][:10]:
        print(f"  ambiguous: {row['name']}")
    for row in report["unknown"][:10]:
        print(f"  unknown: {row['name']} ({row.get('team')})")
    return 0


def cmd_injuries(args: argparse.Namespace) -> int:
    conn = db.connect(_target(args))
    try:
        result = sync_espn_injuries(conn, dry_run=args.dry_run)
    finally:
        conn.close()
    print(
        f"{result['parsed']} parsed, {result['updated']} written, "
        f"{result['snapshot']} snapshotted, {len(result['unmatched'])} unmatched"
    )
    for row in result["unmatched"]:
        print(f"  unmatched: {row['name']} ({row.get('team')})")
    return 0


def cmd_yahoo_positions(args: argparse.Namespace) -> int:
    conn = db.connect(_target(args))
    try:
        result = sync_positions(conn, args.league_id)
    finally:
        conn.close()
    print(f"{result['scraped']} players, {result['matched']} matched")
    return 0


def cmd_availability_history(args: argparse.Namespace) -> int:
    target = _target(args) or config.DB_PATH
    conn = sqlite3.connect(str(target))
    try:
        row = conn.execute(
            "SELECT MIN(game_date), MAX(game_date) FROM team_games WHERE season = ?",
            (args.season,),
        ).fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        raise SystemExit(f"no games for season {args.season}")
    start = date.fromisoformat(args.start or row[0])
    end = date.fromisoformat(args.end or row[1])
    print(f"{args.season}: {start} -> {end}")
    count = build_history(
        target, args.season, start, end, args.cache, refresh=args.refresh, progress=print
    )
    print(f"{count} intervals written")
    return 0


def cmd_availability(args: argparse.Namespace) -> int:
    if not args.clear and not args.status:
        raise SystemExit("provide --status or --clear")
    conn = db.connect(_target(args))
    try:
        if args.clear:
            conn.execute(
                "DELETE FROM player_availability_override WHERE player_id = ?",
                (args.player_id,),
            )
        else:
            db.upsert(
                conn,
                "player_availability_override",
                [
                    {
                        "player_id": int(args.player_id),
                        "status": args.status.lower(),
                        "expected_return": args.return_date,
                        "note": None,
                        "updated_at": datetime.now().isoformat(timespec="seconds"),
                    }
                ],
            )
        conn.commit()
    finally:
        conn.close()
    print("ok" if not args.clear else "cleared")
    return 0


def cmd_auth_import(args: argparse.Namespace) -> int:
    ok = import_from_browser(args.browser)
    return 0 if ok else 1


def cmd_auth_login(args: argparse.Namespace) -> int:
    ok = login_yahoo(timeout=args.timeout)
    return 0 if ok else 1


def cmd_auth_status(args: argparse.Namespace) -> int:
    if not is_yahoo_authenticated():
        print("not authenticated")
        return 1
    print(f"{len(load_yahoo_cookies())} cookies")
    if args.check:
        ok = verify_yahoo_session()
        print("live check: ok" if ok else "live check: failed")
        return 0 if ok else 1
    return 0




def shift_coverage(conn: sqlite3.Connection, date_from: str | None = None,
                   date_to: str | None = None,
                   season: str | None = None) -> dict:
    """Games already played that have no shift-chart TOI.

    Strength splits (``pp/es/sh_seconds``) come from the shift feed, which the
    JSON endpoint stopped serving. ``hockey-data shifts`` rebuilds them from
    the HTML TOI reports, but nothing runs it on its own: without a coverage
    check a gap sits in the data as "unknown" indefinitely.
    """
    where = [
        "g.game_type = 2",
        # A game only counts once its boxscore is in: games scheduled for
        # tonight are not "missing shifts", they simply have not been played.
        "EXISTS (SELECT 1 FROM api_skater_games a WHERE a.nhl_game_id = g.nhl_game_id)",
    ]
    params: list[str] = []
    if date_from:
        where.append("g.game_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("g.game_date <= ?")
        params.append(date_to)
    if not season:
        row = conn.execute(
            "SELECT season FROM games g WHERE EXISTS ("
            " SELECT 1 FROM api_skater_games a WHERE a.nhl_game_id = g.nhl_game_id)"
            " ORDER BY g.game_date DESC LIMIT 1"
        ).fetchone()
        season = row[0] if row else None
    if season:
        where.append("g.season = ?")
        params.append(season)
    played = {
        row[0]
        for row in conn.execute(
            "SELECT g.nhl_game_id FROM games g WHERE "
            + " AND ".join(where)
            + " AND g.nhl_game_id IS NOT NULL",
            params,
        )
    }
    covered = {
        row[0]
        for row in conn.execute(
            "SELECT nhl_game_id FROM shift_games WHERE status IN ('ok','mismatch')"
        )
    }
    missing = played - covered
    row = conn.execute(
        "SELECT MAX(game_date) FROM skater_games WHERE pp_seconds IS NOT NULL"
    ).fetchone()
    last_split = row[0] if row else None
    nulls = 0
    if last_split:
        nulls = conn.execute(
            "SELECT COUNT(*) FROM skater_games WHERE pp_seconds IS NULL"
            " AND game_date > ?",
            (last_split,),
        ).fetchone()[0]
    return {
        "missing_games": len(missing),
        "null_splits": nulls,
        "last_split": last_split,
    }


def cmd_status(args: argparse.Namespace) -> int:
    target = _target(args) or config.DB_PATH
    if not target.exists():
        raise SystemExit(f"database not found: {target}")
    conn = sqlite3.connect(str(target))
    try:
        print(f"database: {target}")
        for table in TABLES:
            try:
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.OperationalError:
                count = "—"
            print(f"{table:32} {count}")
        foreign = sorted(
            {
                name
                for (name,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            }
            - db.facts_tables()
        )
        if foreign:
            print(
                "warning: tables not owned by this package are present "
                f"({', '.join(foreign)}); run `import-legacy` into a clean file "
                "or drop them"
            )
        coverage = shift_coverage(conn)
        if coverage["missing_games"] or coverage["null_splits"]:
            print(
                f"warning: {coverage['missing_games']} played games have no shift "
                f"TOI and {coverage['null_splits']} skater rows have no strength "
                f"split (last split: {coverage['last_split']}); "
                "run `hockey-data shifts --seasons <season>`"
            )
    finally:
        conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hockey-data")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create the SQLite database")
    init.add_argument("--db", default=None)
    init.set_defaults(func=cmd_init)

    legacy = sub.add_parser("import-legacy", help="copy an existing hockey DB")
    legacy.add_argument("--from", dest="source", required=True)
    legacy.add_argument("--db", default=None)
    legacy.add_argument("--force", action="store_true")
    legacy.set_defaults(func=cmd_import_legacy)

    export = sub.add_parser(
        "export-season", help="write a standalone facts database for a season"
    )
    export.add_argument("--season", default="2025-26")
    export.add_argument("--prior", default="2024-25")
    export.add_argument("--out", required=True)
    export.add_argument("--db", default=None)
    export.set_defaults(func=cmd_export_season)

    shifts = sub.add_parser(
        "shifts", help="ingest NHL shift charts into strength time on ice"
    )
    shifts.add_argument(
        "--seasons",
        default="2021-22,2022-23,2023-24,2024-25,2025-26,2026-27",
    )
    shifts.add_argument("--db", default=None)
    shifts.add_argument("--since", default=None, help="only games on or after YYYY-MM-DD")
    shifts.add_argument("--limit", type=int, default=0)
    shifts.add_argument("--workers", type=int, default=6)
    shifts.add_argument("--refresh", action="store_true")
    shifts.set_defaults(func=cmd_shifts)

    games = sub.add_parser("sync-games", help="fetch NHL games and promote boxscores")
    games.add_argument("--season", default="2026-27")
    games.add_argument("--db", default=None)
    games.add_argument("--workers", type=int, default=8)
    games.add_argument("--refresh", action="store_true")
    games.add_argument("--from", dest="date_from", default=None)
    games.add_argument("--to", dest="date_to", default=None)
    games.set_defaults(func=cmd_sync_games)

    rosters = sub.add_parser("sync-rosters", help="fetch NHL rosters")
    rosters.add_argument("--season", default="2026-27")
    rosters.add_argument("--db", default=None)
    rosters.add_argument("--workers", type=int, default=6)
    rosters.set_defaults(func=cmd_sync_rosters)

    schedule = sub.add_parser("schedule", help="refresh the NHL regular-season schedule")
    schedule.add_argument("--seasons", default="2026-27")
    schedule.add_argument("--db", default=None)
    schedule.add_argument("--refresh", action="store_true")
    schedule.set_defaults(func=cmd_schedule)

    build = sub.add_parser(
        "build", help="build the historical dataset (schedule, totals, Yahoo)"
    )
    build.add_argument("--seasons", default="2023-24,2024-25,2025-26,2026-27")
    build.add_argument("--league-id", default=None)
    build.add_argument("--db", default=None)
    build.add_argument("--refresh", action="store_true")
    build.add_argument("--yahoo", action=argparse.BooleanOptionalAction, default=True)
    build.set_defaults(func=cmd_build)

    totals = sub.add_parser(
        "totals", help="rebuild player_seasons from the game logs"
    )
    totals.add_argument("--seasons", default=None)
    totals.add_argument("--db", default=None)
    totals.set_defaults(func=cmd_totals)

    yahoo = sub.add_parser(
        "yahoo", help="scrape Yahoo settings, weeks and available players"
    )
    yahoo.add_argument("--league-id", default=None)
    yahoo.add_argument("--season", default=None)
    yahoo.add_argument("--db", default=None)
    yahoo.set_defaults(func=cmd_yahoo)

    crosswalk = sub.add_parser(
        "crosswalk", help="match NHL ids to the database's player ids"
    )
    crosswalk.add_argument("--db", default=None)
    crosswalk.add_argument("--dry-run", action="store_true")
    crosswalk.set_defaults(func=cmd_crosswalk)

    injuries = sub.add_parser("injuries", help="fetch ESPN injuries + daily snapshot")
    injuries.add_argument("--db", default=None)
    injuries.add_argument("--dry-run", action="store_true")
    injuries.set_defaults(func=cmd_injuries)

    yahoo = sub.add_parser("yahoo-positions", help="scrape Yahoo positions")
    yahoo.add_argument("--league-id", default=None)
    yahoo.add_argument("--db", default=None)
    yahoo.set_defaults(func=cmd_yahoo_positions)

    auth_import = sub.add_parser(
        "auth-import-browser", help="import Yahoo cookies from a browser"
    )
    auth_import.add_argument("--browser", default="brave")
    auth_import.set_defaults(func=cmd_auth_import)

    auth_login = sub.add_parser(
        "auth-login", help="open a browser to log into Yahoo"
    )
    auth_login.add_argument("--timeout", type=int, default=600)
    auth_login.set_defaults(func=cmd_auth_login)

    auth_status = sub.add_parser("auth-status", help="check the Yahoo session")
    auth_status.add_argument("--check", action="store_true")
    auth_status.set_defaults(func=cmd_auth_status)

    availability = sub.add_parser(
        "availability", help="set or clear a manual availability override"
    )
    availability.add_argument("--db", default=None)
    availability.add_argument("--player-id", type=int, required=True)
    availability.add_argument("--status", default=None, help="ok, dtd, out, ir")
    availability.add_argument("--return-date", default=None)
    availability.add_argument("--clear", action="store_true")
    availability.set_defaults(func=cmd_availability)

    history = sub.add_parser(
        "availability-history", help="rebuild injury history from Wayback"
    )
    history.add_argument("--season", default="2025-26")
    history.add_argument("--db", default=None)
    history.add_argument("--cache", default="data/wayback")
    history.add_argument("--start", default=None)
    history.add_argument("--end", default=None)
    history.add_argument("--refresh", action="store_true")
    history.set_defaults(func=cmd_availability_history)

    status = sub.add_parser("status", help="show table counts")
    status.add_argument("--db", default=None)
    status.set_defaults(func=cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
