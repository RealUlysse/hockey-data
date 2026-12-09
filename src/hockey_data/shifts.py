"""Shift-chart ingestion and line-combination role features.

The NHL shift endpoint gives one row per shift. From those rows we derive, per
game, how long each player spent at each strength and how long every pair of
teammates was on the ice together. That pair table is what makes line changes
visible: a player's minutes can stay flat while his linemates change.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime
from typing import Iterable, Optional

from hockey_data import db
from hockey_data.names import canonical_team, normalize_name

STRENGTHS = ("EV", "PP", "SH")

# A goalie shift spans most of a period; skaters never come close. Filtering on
# the longest single shift keeps goalies out without needing positions.
GOALIE_SHIFT_SECONDS = 900


def repair_text(value: str) -> str:
    """Undo UTF-8 read as latin-1, which the shift feed occasionally returns."""
    if not value or "Ã" not in value:
        return value or ""
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def clock_seconds(value: str) -> int:
    """``"MM:SS"`` -> seconds."""
    minutes, _, seconds = str(value).partition(":")
    return int(minutes) * 60 + int(seconds or 0)


def parse_shift_game(rows: Iterable[dict]) -> dict:
    """Turn raw shift rows into strength TOI per player."""
    intervals: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
    players: dict[int, dict] = {}
    longest: dict[int, int] = defaultdict(int)

    for row in rows:
        try:
            player_id = int(row["playerId"])
            period = int(row["period"])
        except (KeyError, TypeError, ValueError):
            continue
        team = canonical_team(str(row.get("teamAbbrev") or "")) or str(
            row.get("teamAbbrev") or ""
        ).upper()
        start = clock_seconds(row.get("startTime") or "0:00")
        end = clock_seconds(row.get("endTime") or "0:00")
        if end <= start:
            continue
        offset = (period - 1) * 1200
        start += offset
        end += offset
        intervals[player_id].append((start, end, team))
        longest[player_id] = max(longest[player_id], end - start)
        players.setdefault(
            player_id,
            {
                "name": (
                    f"{repair_text(row.get('firstName') or '')} "
                    f"{repair_text(row.get('lastName') or '')}"
                ).strip(),
                "team": team,
            },
        )

    for player_id, shift in longest.items():
        if shift >= GOALIE_SHIFT_SECONDS:
            intervals.pop(player_id, None)
            players.pop(player_id, None)

    events: list[tuple[int, int, int, str]] = []
    for player_id, spans in intervals.items():
        for start, end, team in spans:
            events.append((start, 1, player_id, team))
            events.append((end, -1, player_id, team))
    if not events:
        return {"players": {}, "toi": {}}
    events.sort()

    toi: dict[int, dict[str, int]] = {
        player_id: {strength: 0 for strength in STRENGTHS} for player_id in intervals
    }
    active: dict[str, set[int]] = defaultdict(set)

    def flush(start: int, end: int) -> None:
        duration = end - start
        if duration <= 0 or len(active) < 2:
            return
        counts = {team: len(members) for team, members in active.items() if members}
        if len(counts) < 2:
            return
        teams = list(counts)
        high = max(counts.values())
        strength_for: dict[str, str] = {}
        for team in teams:
            other = teams[1] if team == teams[0] else teams[0]
            if counts[team] == counts[other] or high > 5:
                strength_for[team] = "EV"
            elif counts[team] > counts[other]:
                strength_for[team] = "PP"
            else:
                strength_for[team] = "SH"
        for team, members in active.items():
            if not members:
                continue
            strength = strength_for[team]
            for player_id in members:
                toi[player_id][strength] += duration

    index = 0
    previous = events[0][0]
    while index < len(events):
        moment = events[index][0]
        flush(previous, moment)
        while index < len(events) and events[index][0] == moment:
            _, delta, player_id, team = events[index]
            if delta > 0:
                active[team].add(player_id)
            else:
                active[team].discard(player_id)
            index += 1
        previous = moment

    for player in toi.values():
        player["total"] = sum(player[strength] for strength in STRENGTHS)
    return {"players": players, "toi": dict(toi)}


TOI_ROW_COLUMNS = 6
_PERIODS = {"OT": 4, "SO": 5}


def parse_toi_report(html: str, team: str, lookup: dict) -> list[dict]:
    """Parse a legacy NHL TOI report into shift rows.

    The report has one heading cell per player ("4 SCHNEIDER, BRADEN") followed
    by rows of shift number, period, start, end, duration and event. Player ids
    are not present, so each name is resolved to our id and returned as a
    negative key (``-player_id``) which cannot collide with an NHL id.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    rows: list[dict] = []
    current: Optional[tuple[int, str, str]] = None
    for tr in soup.find_all("tr"):
        cells = tr.find_all("td")
        if not cells:
            continue
        heading = next(
            (cell for cell in cells if "playerHeading" in (cell.get("class") or [])),
            None,
        )
        if heading is not None:
            text = heading.get_text(" ", strip=True)
            number, _, name = text.partition(" ")
            last, _, first = name.partition(",")
            first = first.strip()
            last = last.strip().title()
            if not last:
                current = None
                continue
            full_name = f"{first.title()} {last}".strip()
            # Two players can share a name (the Elias Petterssons), so the
            # report heading's sweater number is part of the key. The ingest
            # step resolves the name and breaks ties on time on ice.
            import zlib

            key = zlib.crc32(
                f"{team}|{number}|{last}|{first}".encode("utf-8")
            ) % 1_000_000_000
            current = (-key, first.title(), last)
            continue
        # Shift rows are exactly six cells. The per-period summary block has
        # more, and its first cell is also a digit, so the width check matters.
        if current is None or len(cells) != TOI_ROW_COLUMNS:
            continue
        values = [cell.get_text(" ", strip=True) for cell in cells]
        if not values[0].isdigit():
            continue
        if values[1].upper() not in {"1", "2", "3", "4", "OT", "SO"}:
            continue
        if ":" not in values[4]:
            continue
        period_text = values[1].upper()
        start_text, _, _ = values[2].partition("/")
        end_text, _, _ = values[3].partition("/")
        start_text, end_text = start_text.strip(), end_text.strip()
        if ":" not in start_text or ":" not in end_text:
            continue
        try:
            period = int(period_text)
        except ValueError:
            period = _PERIODS.get(period_text)
            if period is None:
                continue
        rows.append(
            {
                "playerId": current[0],
                "firstName": current[1],
                "lastName": current[2],
                "teamAbbrev": team,
                "period": period,
                "startTime": start_text,
                "endTime": end_text,
            }
        )
    return rows


def fetch_html_shifts(
    nhl_game_id: str, away_team: str, home_team: str, lookup: dict
) -> list[dict]:
    """Both TOI reports (away and home) as shift rows."""
    from hockey_data.scrapers.nhl import fetch_toi_report

    rows: list[dict] = []
    for side, team in (("TV", away_team), ("TH", home_team)):
        try:
            html = fetch_toi_report(nhl_game_id, side)
        except Exception:
            continue
        rows.extend(parse_toi_report(html, team, lookup))
    return rows


def player_lookup(conn: sqlite3.Connection) -> dict[str, dict]:
    """Name indexes for matching shift rows to our player ids.

    Shift rows carry NHL spellings ("Alex Ovechkin") while the player table
    keeps the full name ("Alexander Ovechkin"), and two players can share a
    name (the two Elias Petterssons). So the index keeps *candidate lists* and
    the caller disambiguates with the box score when it can.
    """
    exact: dict[tuple[str, str], list[int]] = defaultdict(list)
    last: dict[tuple[str, str], list[int]] = defaultdict(list)
    for row in conn.execute("SELECT player_id, name, team FROM players"):
        player_id = int(row["player_id"])
        normalized = normalize_name(row["name"])
        team = str(row["team"] or "").upper()
        for key in ((normalized, team), (normalized, "")):
            if player_id not in exact[key]:
                exact[key].append(player_id)
        parts = normalized.split()
        if parts:
            for key in ((parts[-1], team), (parts[-1], "")):
                if player_id not in last[key]:
                    last[key].append(player_id)
    return {"exact": dict(exact), "last": dict(last)}


def resolve_candidates(lookup: dict, name: str, team: str) -> list[int]:
    normalized = normalize_name(name)
    parts = normalized.split()
    exact = lookup.get("exact", {})
    candidates = list(exact.get((normalized, team), [])) or list(
        exact.get((normalized, ""), [])
    )
    if candidates or not parts:
        return candidates
    last = lookup.get("last", {})
    fallback = list(last.get((parts[-1], team), [])) or list(
        last.get((parts[-1], ""), [])
    )
    return fallback


def resolve_player(lookup: dict, name: str, team: str) -> Optional[int]:
    candidates = resolve_candidates(lookup, name, team)
    return candidates[0] if candidates else None


def ingest_shift_game(
    conn: sqlite3.Connection,
    *,
    nhl_game_id: str,
    season: str,
    game_date: str,
    rows: list[dict],
    lookup: dict[tuple[str, str], int],
    toi_truth: Optional[dict[int, float]] = None,
    tolerance: float = 5.0,
) -> dict:
    parsed = parse_shift_game(rows)
    players = parsed["players"]
    toi = parsed["toi"]

    mapping_rows = []
    toi_rows = []
    unmatched = 0
    truth = toi_truth or {}
    for player_id, info in players.items():
        candidates = resolve_candidates(
            lookup, info.get("name", ""), info.get("team", "")
        )
        player_id_q = None
        if len(candidates) == 1:
            player_id_q = candidates[0]
        elif candidates:
            # Two players can share a name (the Elias Petterssons). The box
            # score breaks the tie: pick the candidate whose expected TOI is
            # closest to the shift total.
            total = toi.get(player_id, {}).get("total", 0)
            player_id_q = min(
                candidates,
                key=lambda candidate: abs(
                    total - truth.get(candidate, 1e9)
                ),
            )
        if player_id_q is None:
            unmatched += 1
        mapping_rows.append(
            {
                "nhl_player_id": player_id,
                "player_id": player_id_q,
                "name": info.get("name"),
                "team": info.get("team"),
                "matched": int(player_id_q is not None),
            }
        )
        seconds = toi.get(player_id, {})
        toi_rows.append(
            {
                "season": season,
                "nhl_game_id": nhl_game_id,
                "nhl_player_id": player_id,
                "team": info.get("team"),
                "ev_seconds": int(seconds.get("EV", 0)),
                "pp_seconds": int(seconds.get("PP", 0)),
                "sh_seconds": int(seconds.get("SH", 0)),
                "total_seconds": int(seconds.get("total", 0)),
            }
        )
    if mapping_rows:
        db.upsert_many(conn, "nhl_player_map", mapping_rows)
    if toi_rows:
        db.upsert_many(conn, "player_game_toi", toi_rows)

    status = "empty" if not players else "ok"
    differences: list[float] = []
    if toi_truth:
        by_q = {
            row["player_id"]: row["total_seconds"]
            for row in toi_rows
            if row.get("player_id") is not None
        }
        for player_id_q, expected in toi_truth.items():
            actual = by_q.get(player_id_q)
            if actual is None or expected is None or expected <= 0:
                continue
            differences.append(abs(actual - float(expected)))
        if not players:
            status = "empty"
        elif unmatched > max(2, 0.20 * len(players)):
            # A team-abbreviation or name mismatch shows up here first; a game
            # with many unmatched players cannot be trusted for features.
            status = "unmapped"
        elif differences:
            bad = sum(1 for value in differences if value > tolerance)
            if bad > max(1, 0.02 * len(differences)):
                status = "mismatch"

    db.upsert(
        conn,
        "shift_games",
        [
            {
                "nhl_game_id": nhl_game_id,
                "season": season,
                "game_date": game_date,
                "status": status,
                "shifts": len(rows),
                "players": len(players),
                "checked_at": datetime.now().isoformat(timespec="seconds"),
            }
        ],
    )
    return {
        "status": status,
        "players": len(players),
        "unmatched": unmatched,
        "differences": differences,
    }


def games_to_ingest(
    conn: sqlite3.Connection,
    seasons: list[str],
    *,
    since: Optional[str] = None,
    refresh: bool = False,
) -> list[sqlite3.Row]:
    """Games whose shift chart is missing, oldest first."""
    placeholders = ",".join("?" * len(seasons))
    query = (
        "SELECT g.nhl_game_id, g.season, g.game_date, g.game_id, "
        "g.away_team, g.home_team "
        "FROM games g WHERE g.season IN ("
        + placeholders
        + ") AND g.game_type = 2 AND g.nhl_game_id IS NOT NULL "
        "AND g.game_date <= date('now') "
        # Only games whose boxscore is in: tonight's schedule is not a missing
        # shift feed, and the HTML reports do not exist yet.
        "AND EXISTS (SELECT 1 FROM api_skater_games a "
        "WHERE a.nhl_game_id = g.nhl_game_id)"
    )
    if not refresh:
        query += (
            " AND NOT EXISTS (SELECT 1 FROM shift_games s "
            "WHERE s.nhl_game_id = g.nhl_game_id AND s.status IN ('ok','mismatch'))"
        )
    params: list[str] = list(seasons)
    if since:
        query += " AND g.game_date >= ?"
        params.append(since)
    query += " ORDER BY g.game_date"
    return conn.execute(query, params).fetchall()


def ingest_shifts(
    conn: sqlite3.Connection,
    seasons: Iterable[str],
    *,
    since: Optional[str] = None,
    refresh: bool = False,
    limit: int = 0,
    workers: int = 6,
) -> dict:
    """Fetch and store shift charts for every game that needs them.

    The JSON feed stops serving whole blocks of games, so an empty answer falls
    back to the legacy HTML time-on-ice reports before giving up.
    """
    from concurrent.futures import ThreadPoolExecutor

    from hockey_data.scrapers.nhl import fetch_shift_chart

    season_list = list(seasons)
    lookup = player_lookup(conn)
    games = games_to_ingest(
        conn, season_list, since=since, refresh=refresh
    )
    if limit:
        games = games[:limit]
    counts = {"ok": 0, "mismatch": 0, "unmapped": 0, "failed": 0, "empty": 0}

    def fetch(game):
        try:
            return game, fetch_shift_chart(
                str(game["nhl_game_id"]), refresh=refresh
            ), None
        except Exception as error:  # network failures are reported per game
            return game, None, error

    batch_size = max(1, workers * 4)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for start in range(0, len(games), batch_size):
            for game, rows, error in pool.map(
                fetch, games[start : start + batch_size]
            ):
                truth = {
                    int(row["nhl_player_id"]): float(row["toi_seconds"] or 0)
                    for row in conn.execute(
                        "SELECT nhl_player_id, toi_seconds FROM api_skater_games "
                        "WHERE nhl_game_id = ?",
                        (game["nhl_game_id"],),
                    )
                }
                try:
                    if error is not None:
                        raise error
                    if not rows:
                        rows = fetch_html_shifts(
                            str(game["nhl_game_id"]),
                            game["away_team"],
                            game["home_team"],
                            lookup,
                        )
                    result = ingest_shift_game(
                        conn,
                        nhl_game_id=str(game["nhl_game_id"]),
                        season=game["season"],
                        game_date=game["game_date"],
                        rows=rows,
                        lookup=lookup,
                        toi_truth=truth,
                    )
                    conn.commit()
                    counts[result["status"]] = counts.get(result["status"], 0) + 1
                except Exception as error:  # network or parse failure: keep going
                    conn.rollback()
                    counts["failed"] += 1
                    print(
                        f"  {game['nhl_game_id']}: {type(error).__name__}: {error}"
                    )
    counts["games"] = len(games)
    return counts
