"""Ingest the NHL web API into side tables and promote them to production."""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from hockey_data import config, db
from hockey_data.scrapers.nhl import _request

API_CACHE = config.CACHE_DIR / "nhl_api"


def _cache_path(kind: str, key: str) -> Path:
    return API_CACHE / kind / f"{key}.json.gz"


def _get_cached(kind: str, key: str, url: str, refresh: bool = False) -> Any:
    path = _cache_path(kind, key)
    if path.exists() and not refresh:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    payload = _request(url)
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return payload


def cached_boxscore_is_empty(nhl_game_id: str) -> bool:
    """Un boxscore mis en cache avant le match restera vide pour toujours.

    Le cache est écrit au premier appel : si le match n'était pas encore joué,
    on y a stocké une réponse vide, et `refresh=False` la resservira
    indéfiniment. C'est ce qui a laissé trois jours de matchs non promus.
    """
    path = _cache_path("boxscore", str(nhl_game_id))
    if not path.exists():
        return False
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return True
    stats = payload.get("playerByGameStats") or {}
    return not any(
        section.get(group)
        for section in stats.values()
        if isinstance(section, dict)
        for group in ("forwards", "defense", "goalies")
    )


def fetch_boxscore(nhl_game_id: str, refresh: bool = False) -> dict:
    return _get_cached(
        "boxscore",
        str(nhl_game_id),
        f"https://api-web.nhle.com/v1/gamecenter/{nhl_game_id}/boxscore",
        refresh=refresh,
    )


def fetch_play_by_play(nhl_game_id: str, refresh: bool = False) -> dict:
    return _get_cached(
        "pbp",
        str(nhl_game_id),
        f"https://api-web.nhle.com/v1/gamecenter/{nhl_game_id}/play-by-play",
        refresh=refresh,
    )


def clock_seconds(value: str) -> int:
    minutes, _, seconds = str(value or "0:00").partition(":")
    return int(minutes or 0) * 60 + int(seconds or 0)


def parse_boxscore(data: dict) -> tuple[list[dict], list[dict]]:
    """Skater and goalie rows from one boxscore payload."""
    skaters: list[dict] = []
    goalies: list[dict] = []
    for side in ("awayTeam", "homeTeam"):
        team = (data.get(side) or {}).get("abbrev")
        stats = (data.get("playerByGameStats") or {}).get(side) or {}
        for group in ("forwards", "defense"):
            for row in stats.get(group) or []:
                skaters.append(
                    {
                        "nhl_player_id": int(row["playerId"]),
                        "team": team,
                        "g": int(row.get("goals") or 0),
                        "a": int(row.get("assists") or 0),
                        "sog": int(row.get("sog") or 0),
                        "hits": int(row.get("hits") or 0),
                        "blocks": int(row.get("blockedShots") or 0),
                        "pp_goals": int(row.get("powerPlayGoals") or 0),
                        "pim": int(row.get("pim") or 0),
                        "plus_minus": int(row.get("plusMinus") or 0),
                        "toi_seconds": clock_seconds(row.get("toi")),
                    }
                )
        for row in stats.get("goalies") or []:
            shutout = 0
            if (
                int(row.get("goalsAgainst") or 0) == 0
                and str(row.get("decision") or "") == "W"
                and clock_seconds(row.get("toi")) >= 59 * 60
            ):
                shutout = 1
            goalies.append(
                {
                    "nhl_player_id": int(row["playerId"]),
                    "team": team,
                    "ga": int(row.get("goalsAgainst") or 0),
                    "saves": int(row.get("saves") or 0),
                    "shots": int(row.get("shotsAgainst") or 0),
                    "toi_seconds": clock_seconds(row.get("toi")),
                    "decision": str(row.get("decision") or ""),
                    "starter": int(bool(row.get("starter"))),
                    "shutout": shutout,
                }
            )
    return skaters, goalies


def _strength(code: str) -> Optional[tuple[str, bool]]:
    """Return (team strength, is_power_play) from a situation code.

    The code is four digits as goalie/skaters/skaters/goalie, e.g. ``1551`` for
    5v5 and ``1451`` for a 5v4. A skater advantage only counts as a power play
    when the short-handed side still has its goalie on the ice (so 6v5 with the
    goalie pulled is even strength).
    """
    if not code or len(code) != 4 or not code.isdigit():
        return None
    away_goalie, away_skaters, home_skaters, home_goalie = (int(d) for d in code)
    if away_skaters == home_skaters:
        return "EV", False
    # Six skaters on the advantaged side is an extra attacker, not a power play.
    if max(away_skaters, home_skaters) > 5:
        return "EV", False
    if away_skaters > home_skaters:
        return "PP_AWAY", home_goalie == 1
    return "PP_HOME", away_goalie == 1


def _play_seconds(play: dict) -> int:
    period = int((play.get("periodDescriptor") or {}).get("number") or 1)
    return (period - 1) * 1200 + clock_seconds(play.get("timeInPeriod"))


def parse_play_by_play(data: dict) -> dict[int, dict]:
    """Per-player power-play points and faceoff wins/losses from one PBP.

    Strength is derived from the actual penalty clock rather than the on-ice
    skater counts: a goal is a power-play point when the scoring team is
    shorthanded fewer times than its opponent at that moment. Misconducts
    (10 minutes) do not change strength and are ignored.
    """
    extra: dict[int, dict] = defaultdict(
        lambda: {"ppp": 0, "fow": 0, "fol": 0}
    )
    plays = data.get("plays") or []
    penalties: list[tuple[int, int, object]] = []
    for play in plays:
        if play.get("typeDescKey") != "penalty":
            continue
        details = play.get("details") or {}
        try:
            minutes = int(details.get("duration") or 0)
        except (TypeError, ValueError):
            continue
        if minutes not in (2, 4, 5):
            continue
        start = _play_seconds(play)
        penalties.append(
            (start, start + minutes * 60, details.get("eventOwnerTeamId"))
        )
    for play in plays:
        kind = play.get("typeDescKey")
        details = play.get("details") or {}
        if kind == "goal":
            goal_team = details.get("eventOwnerTeamId")
            moment = _play_seconds(play)
            # A penalty recorded at the same second as the goal is the call
            # after the play, not a man advantage; require it to start first.
            own = sum(
                1
                for start, end, team in penalties
                if team == goal_team and start < moment < end
            )
            opponent = sum(
                1
                for start, end, team in penalties
                if team != goal_team and start < moment < end
            )
            if opponent <= own:
                continue
            for key in ("scoringPlayerId", "assist1PlayerId", "assist2PlayerId"):
                player_id = details.get(key)
                if player_id:
                    extra[int(player_id)]["ppp"] += 1
        elif kind == "faceoff":
            winner = details.get("winningPlayerId")
            loser = details.get("losingPlayerId")
            if winner:
                extra[int(winner)]["fow"] += 1
            if loser:
                extra[int(loser)]["fol"] += 1
    return {player_id: dict(values) for player_id, values in extra.items()}


def ingest_api_season(
    conn: sqlite3.Connection,
    season: str,
    *,
    workers: int = 8,
    refresh: bool = False,
    limit: int = 0,
) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    games = conn.execute(
        "SELECT nhl_game_id, game_date FROM games WHERE season = ? AND game_type = 2 "
        "AND nhl_game_id IS NOT NULL ORDER BY game_date",
        (season,),
    ).fetchall()
    today = date.today().isoformat()
    entries = [(str(row["nhl_game_id"]), str(row["game_date"] or "")) for row in games]
    if limit:
        entries = entries[:limit]
    counts = {"ok": 0, "failed": 0}

    def work(entry):
        nhl_game_id, game_date = entry
        # A game that has been played but whose cached boxscore is empty must be
        # fetched again, or the score never lands.
        force = refresh or (
            game_date and game_date <= today and cached_boxscore_is_empty(nhl_game_id)
        )
        try:
            return (
                nhl_game_id,
                fetch_boxscore(nhl_game_id, refresh=force),
                fetch_play_by_play(nhl_game_id, refresh=force),
                None,
            )
        except Exception as error:  # network failures are reported per game
            return nhl_game_id, None, None, error

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for nhl_game_id, boxscore, pbp, error in pool.map(work, entries):
            if error is not None:
                counts["failed"] += 1
                continue
            skaters, goalies = parse_boxscore(boxscore)
            extra = parse_play_by_play(pbp)
            for row in skaters:
                row.update(
                    {
                        "season": season,
                        "nhl_game_id": nhl_game_id,
                        "ppp": extra.get(row["nhl_player_id"], {}).get("ppp", 0),
                        "fow": extra.get(row["nhl_player_id"], {}).get("fow", 0),
                        "fol": extra.get(row["nhl_player_id"], {}).get("fol", 0),
                    }
                )
            for row in goalies:
                row.update({"season": season, "nhl_game_id": nhl_game_id})
            if skaters:
                db.upsert_many(conn, "api_skater_games", skaters)
            if goalies:
                db.upsert_many(conn, "api_goalie_games", goalies)
            conn.commit()
            counts["ok"] += 1
    return counts


def fetch_roster(team: str, season: str, refresh: bool = False) -> dict:
    team = NHL_ABBREV.get(team, team)
    nhl_season = f"{season[:4]}{int(season[:4]) + 1}"
    return _get_cached(
        "roster",
        f"{team}_{nhl_season}",
        f"https://api-web.nhle.com/v1/roster/{team}/{nhl_season}",
        refresh=refresh,
    )


def ingest_rosters(
    conn: sqlite3.Connection,
    seasons: Iterable[str],
    *,
    teams: Optional[Iterable[str]] = None,
    workers: int = 6,
) -> int:
    """Store NHL roster pages: id, name, position and team per season."""
    from concurrent.futures import ThreadPoolExecutor

    from hockey_data.names import NHL_TEAMS

    season_list = list(seasons)
    team_list = [team for team in (teams or NHL_TEAMS.keys())]
    jobs = [(team, season) for season in season_list for team in team_list]
    rows: list[dict] = []

    def work(job):
        team, season = job
        try:
            return fetch_roster(team, season), team, season, None
        except Exception as error:  # a missing roster is not fatal
            return None, team, season, error

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for payload, team, season, error in pool.map(work, jobs):
            if error is not None or not payload:
                continue
            for group in ("forwards", "defensemen", "goalies"):
                for player in payload.get(group) or []:
                    name = player.get("firstName", {}).get("default", "")
                    last = player.get("lastName", {}).get("default", "")
                    rows.append(
                        {
                            "season": season,
                            "team": team,
                            "nhl_player_id": int(player["id"]),
                            "first_name": name,
                            "last_name": last,
                            "position": player.get("positionCode"),
                            "sweater": player.get("sweaterNumber"),
                            "birth_date": player.get("birthDate"),
                        }
                    )
    if rows:
        db.upsert_many(conn, "api_rosters", rows)
        conn.commit()
    return len(rows)


def build_player_crosswalk(conn: sqlite3.Connection, *, write: bool = True) -> dict:
    """Match NHL ids to our player ids using names, team and position.

    The shift charts already resolved most players; this fills the rest from
    the roster pages. A name that is unique across the league is safe, a name
    shared by two players (the Elias Petterssons) is resolved by team and
    position, and anything still ambiguous is left unmatched rather than
    guessed.
    """
    from hockey_data.names import normalize_name

    players = [
        dict(row)
        for row in conn.execute("SELECT player_id, name, team, position FROM players")
    ]
    by_name: dict[str, list[dict]] = defaultdict(list)
    for row in players:
        by_name[normalize_name(row["name"])].append(row)

    roster_rows = conn.execute(
        "SELECT DISTINCT nhl_player_id, first_name, last_name, position, team "
        "FROM api_rosters"
    ).fetchall()
    existing = {
        int(row["nhl_player_id"]): int(row["player_id"])
        for row in conn.execute(
            "SELECT nhl_player_id, player_id FROM nhl_player_map "
            "WHERE player_id IS NOT NULL"
        )
    }
    resolved: dict[int, dict] = {}
    ambiguous: list[dict] = []
    unknown: list[dict] = []
    for row in roster_rows:
        nhl_id = int(row["nhl_player_id"])
        name = f"{row['first_name']} {row['last_name']}".strip()
        normalized = normalize_name(name)
        candidates = by_name.get(normalized, [])
        if nhl_id in existing:
            resolved[nhl_id] = {
                "player_id": existing[nhl_id],
                "name": name,
                "team": row["team"],
                "source": "shift-chart",
            }
            continue
        if len(candidates) == 1:
            resolved[nhl_id] = {
                "player_id": candidates[0]["player_id"],
                "name": name,
                "team": row["team"],
                "source": "roster-name",
            }
            continue
        if len(candidates) > 1:
            position = str(row["position"] or "").upper()
            pool = [
                candidate
                for candidate in candidates
                if (
                    (position.startswith("D") and str(candidate["position"] or "").upper().startswith("D"))
                    or (
                        not position.startswith(("D", "G"))
                        and not str(candidate["position"] or "").upper().startswith(("D", "G"))
                    )
                )
            ]
            same_team = [c for c in pool if c["team"] == row["team"]]
            if len(same_team) == 1:
                resolved[nhl_id] = {
                    "player_id": same_team[0]["player_id"],
                    "name": name,
                    "team": row["team"],
                    "source": "roster-position-team",
                }
            elif len(pool) == 1:
                resolved[nhl_id] = {
                    "player_id": pool[0]["player_id"],
                    "name": name,
                    "team": row["team"],
                    "source": "roster-position",
                }
            else:
                ambiguous.append({"nhl_player_id": nhl_id, "name": name})
            continue
        # Transliteration differs between sources (Gurianov/Guryanov,
        # Okhotiuk/Okhotyuk, Janmark/Janmark-Nylen). Accept a close name when
        # it is clearly the best candidate and position or team agrees.
        import difflib

        scored = sorted(
            (
                (
                    difflib.SequenceMatcher(None, normalized, candidate).ratio(),
                    candidate,
                )
                for candidate in by_name
            ),
            reverse=True,
        )
        if scored:
            best_score, best_name = scored[0]
            runner_up = scored[1][0] if len(scored) > 1 else 0.0
            position = str(row["position"] or "").upper()
            candidate = by_name[best_name][0] if len(by_name[best_name]) == 1 else None
            compatible = candidate is not None and (
                candidate["team"] == row["team"]
                or (
                    position.startswith("D")
                    and str(candidate["position"] or "").upper().startswith("D")
                )
                or (
                    not position.startswith(("D", "G"))
                    and not str(candidate["position"] or "").upper().startswith(("D", "G"))
                )
            )
            if (
                candidate is not None
                and best_score >= 0.80
                and best_score - runner_up >= 0.04
                and compatible
            ):
                resolved[nhl_id] = {
                    "player_id": candidate["player_id"],
                    "name": name,
                    "team": row["team"],
                    "source": "fuzzy-name",
                }
                continue
        unknown.append({"nhl_player_id": nhl_id, "name": name, "team": row["team"]})
    # One name can belong to more than one NHL player (two Matt Murrays). When
    # several NHL ids resolve to the same player row, keep the one whose age
    # matches the age recorded in the player table.
    by_player: dict[int, list[int]] = defaultdict(list)
    for nhl_id, info in resolved.items():
        by_player[info["player_id"]].append(nhl_id)
    if any(len(ids) > 1 for ids in by_player.values()):
        ages = {
            int(row["nhl_player_id"]): row["birth_date"]
            for row in conn.execute(
                "SELECT DISTINCT nhl_player_id, birth_date FROM api_rosters "
                "WHERE birth_date IS NOT NULL"
            )
        }
        player_age = {
            int(row["player_id"]): row["age"]
            for row in conn.execute("SELECT player_id, age FROM players")
        }
        for player_id, ids in by_player.items():
            if len(ids) < 2:
                continue
            expected = player_age.get(player_id)
            best = None
            for nhl_id in ids:
                birth = ages.get(nhl_id)
                if not birth or expected is None:
                    continue
                diff = abs((2026 - int(birth[:4])) - int(expected))
                if best is None or diff < best[0]:
                    best = (diff, nhl_id)
            if best is not None:
                dropped = []
                for nhl_id in ids:
                    if nhl_id != best[1]:
                        resolved.pop(nhl_id, None)
                        dropped.append(nhl_id)
                        unknown.append(
                            {
                                "nhl_player_id": nhl_id,
                                "name": "duplicate name",
                                "team": "",
                            }
                        )
                if write and dropped:
                    # Clear the stale mapping so the conflicting id is not
                    # silently attributed to the same player.
                    db.upsert_many(
                        conn,
                        "nhl_player_map",
                        [
                            {
                                "nhl_player_id": nhl_id,
                                "player_id": None,
                                "name": "duplicate name",
                                "team": "",
                                "matched": 0,
                            }
                            for nhl_id in dropped
                        ],
                    )
                    conn.commit()
    if write and resolved:
        db.upsert_many(
            conn,
            "nhl_player_map",
            [
                {
                    "nhl_player_id": nhl_id,
                    "player_id": info["player_id"],
                    "name": info["name"],
                    "team": info["team"],
                    "matched": 1,
                }
                for nhl_id, info in resolved.items()
            ],
        )
        conn.commit()
    return {
        "resolved": len(resolved),
        "ambiguous": ambiguous,
        "unknown": unknown,
        "by_source": dict(
            defaultdict(int, {info["source"]: 0 for info in resolved.values()})
        ),
    }


def _has_table(conn: sqlite3.Connection, name: str, schema: str = "main") -> bool:
    row = conn.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def sync_api_games(
    conn: sqlite3.Connection, date_from: str, date_to: str
) -> dict:
    """Promote api_* rows into the production game tables for a date range.

    The API is now the fastest way to pick up new games; this writes them in
    the shape the feature builder and team form already expect. Columns the
    API does not carry (special-team goals split, secondary assists, score) are
    filled with derivable values or left at zero.
    """
    from hockey_data.names import canonical_team

    games = conn.execute(
        """
        SELECT g.game_id, g.nhl_game_id, g.season, g.game_date,
               g.home_team, g.away_team
        FROM games g
        WHERE g.game_date BETWEEN ? AND ?
          AND EXISTS (
            SELECT 1 FROM api_skater_games a WHERE a.nhl_game_id = g.nhl_game_id
          )
        ORDER BY g.game_date
        """,
        (date_from, date_to),
    ).fetchall()
    skater_rows: list[dict] = []
    goalie_rows: list[dict] = []
    # Shift-chart TOI is a fact: `hockey-data shifts` fills player_game_toi, and
    # the promote joins it so strength splits survive. Without it every row
    # lands with NULL es/pp/sh seconds, which reads as "no power play".
    has_shift_toi = _has_table(conn, "player_game_toi")
    for game in games:
        game_id = game["game_id"]
        nhl_game_id = game["nhl_game_id"]
        home_team = game["home_team"]
        away_team = game["away_team"]
        # The HTML TOI-report fallback keys its rows by a synthetic negative
        # id. Resolve those through nhl_player_map, or every strength split
        # lands as NULL for games that had no JSON shift feed.
        toi: dict[int, sqlite3.Row] = {}
        if has_shift_toi:
            for row in conn.execute(
                "SELECT nhl_player_id, ev_seconds, pp_seconds, sh_seconds "
                "FROM player_game_toi WHERE nhl_game_id = ?",
                (nhl_game_id,),
            ):
                key = int(row["nhl_player_id"])
                if key < 0:
                    # The HTML fallback keys rows by a synthetic negative id;
                    # resolve it through the NHL-to-facts crosswalk.
                    mapped = conn.execute(
                        "SELECT player_id FROM nhl_player_map "
                        "WHERE nhl_player_id = ? AND player_id IS NOT NULL",
                        (key,),
                    ).fetchone()
                    if mapped is not None:
                        key = int(mapped["player_id"])
                toi[key] = row
        for row in conn.execute(
            "SELECT * FROM api_skater_games WHERE nhl_game_id = ?", (nhl_game_id,)
        ):
            player_id = int(row["nhl_player_id"])
            # The API uses TBL/NJD/LAK/SJS while the games table uses TB/NJ/
            # LA/SJ. Canonicalize before deriving home/opponent, or the
            # home-team rows get their own team as the opponent.
            team = canonical_team(row["team"]) or row["team"]
            opponent = canonical_team(
                away_team if team == home_team else home_team
            ) or home_team
            shift = toi.get(player_id)
            goals = int(row["g"] or 0)
            pp_goals = min(int(row["pp_goals"] or 0), goals)
            shots = int(row["sog"] or 0)
            skater_rows.append(
                {
                    "player_id": player_id,
                    "game_id": game_id,
                    "season": game["season"],
                    "game_date": game["game_date"],
                    "team": team,
                    "opponent": opponent,
                    "home": int(team == home_team),
                    "score": None,
                    "toi_seconds": int(row["toi_seconds"] or 0),
                    "es_seconds": int(shift["ev_seconds"] or 0) if shift else None,
                    "pp_seconds": int(shift["pp_seconds"] or 0) if shift else None,
                    "sh_seconds": int(shift["sh_seconds"] or 0) if shift else None,
                    "g": goals,
                    "a": int(row["a"] or 0),
                    "p": goals + int(row["a"] or 0),
                    "pim": int(row["pim"] or 0),
                    "plus_minus": int(row["plus_minus"] or 0),
                    "esg": max(0, goals - pp_goals),
                    "ppg": pp_goals,
                    "shg": 0,
                    "esa": 0,
                    "ppa": 0,
                    "sha": 0,
                    "ppp": int(row["ppp"] or 0),
                    "shp": 0,
                    "sog": shots,
                    "sh_pct": (goals / shots) if shots else 0.0,
                    "hits": int(row["hits"] or 0),
                    "blocks": int(row["blocks"] or 0),
                    "fow": int(row["fow"] or 0),
                    "fol": int(row["fol"] or 0),
                }
            )
        for row in conn.execute(
            "SELECT * FROM api_goalie_games WHERE nhl_game_id = ?", (nhl_game_id,)
        ):
            player_id = int(row["nhl_player_id"])
            team = canonical_team(row["team"]) or row["team"]
            opponent = canonical_team(
                away_team if team == home_team else home_team
            ) or home_team
            toi_seconds = int(row["toi_seconds"] or 0)
            shots = int(row["shots"] or 0)
            saves = int(row["saves"] or 0)
            decision = str(row["decision"] or "")
            # Dressed backups (including emergency goalies) appear in the
            # boxscore with 0:00 and no shots. They are not players in the
            # model and would land as orphan rows keyed to an unknown id.
            if toi_seconds == 0 and shots == 0:
                continue
            goalie_rows.append(
                {
                    "player_id": player_id,
                    "game_id": game_id,
                    "season": game["season"],
                    "game_date": game["game_date"],
                    "team": team,
                    "opponent": opponent,
                    "home": int(team == home_team),
                    "toi_seconds": toi_seconds,
                    "ga": int(row["ga"] or 0),
                    "sv": saves,
                    "shots_against": shots,
                    "wins": int(decision == "W"),
                    "losses": int(decision == "L"),
                    "shutouts": int(row["shutout"] or 0),
                    "gaa": (int(row["ga"] or 0) * 3600.0 / toi_seconds) if toi_seconds else None,
                    "sv_pct": (saves / shots) if shots else None,
                    "score": None,
                }
            )
    if skater_rows:
        db.upsert_many(conn, "skater_games", skater_rows)
    if goalie_rows:
        db.upsert_many(conn, "goalie_games", goalie_rows)
    conn.commit()
    return {"games": len(games), "skaters": len(skater_rows), "goalies": len(goalie_rows)}
