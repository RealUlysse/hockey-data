"""Accès read-only aux données brutes de la base `hockey-data`.

Le engine et le SDK partagent ces requêtes. Aucune évaluation ici : uniquement
des faits (identité, calendrier, stats par match).
"""

from __future__ import annotations

import bisect
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

POSITION_MAP = {"C": "C", "L": "LW", "R": "RW", "D": "D", "G": "G"}
STATUS_MAP = {
    "healthy": "ok",
    "ok": "ok",
    "ir": "ir",
    "injured reserve": "ir",
    "dtd": "dtd",
    "day-to-day": "dtd",
    "out": "injured",
    "injured": "injured",
    "suspended": "suspended",
}


class DataError(RuntimeError):
    pass


@dataclass
class PlayerInfo:
    id: int
    name: str
    team: str | None
    positions: list[str]
    kind: str
    status: str = "ok"
    expected_return: str | None = None
    note: str | None = None


@dataclass
class SeasonData:
    season: str
    players: dict[int, PlayerInfo]
    weeks: list[tuple[date, date]]
    skater_week: list[dict[int, dict[str, float]]]
    goalie_week: list[dict[int, dict[str, float]]]
    goalie_apps: list[dict[int, int]]
    team_week_games: dict[tuple[str, int], int]
    prior_totals: dict[int, dict[str, float]] = field(default_factory=dict)
    skater_day: dict[date, dict[int, dict[str, float]]] = field(default_factory=dict)
    goalie_day: dict[date, dict[int, dict[str, float]]] = field(default_factory=dict)
    goalie_day_apps: dict[date, dict[int, int]] = field(default_factory=dict)
    game_dates: list[date] = field(default_factory=list)

    @property
    def n_weeks(self) -> int:
        return len(self.weeks)


def connect_ro(path: str | Path) -> sqlite3.Connection:
    uri = f"file:{Path(path).resolve()}?mode=ro"
    try:
        return sqlite3.connect(uri, uri=True)
    except sqlite3.OperationalError as exc:  # pragma: no cover - dépend du FS
        raise DataError(f"cannot open database read-only: {path}") from exc


def load_players(conn: sqlite3.Connection) -> dict[int, PlayerInfo]:
    players: dict[int, PlayerInfo] = {}
    for player_id, name, kind, position, team in conn.execute(
        "SELECT player_id, name, kind, position, team FROM players"
    ):
        if kind == "goalie":
            positions = ["G"]
        elif position == "F":
            positions = ["C", "LW", "RW"]
        elif position in POSITION_MAP:
            positions = [POSITION_MAP[position]]
        elif position:
            positions = [position]
        else:
            positions = []
        players[int(player_id)] = PlayerInfo(
            id=int(player_id), name=name, team=team, positions=positions, kind=kind
        )

    # La position NHL la plus récente est plus précise que le regroupement F/D.
    latest: dict[int, tuple[str, str]] = {}
    for nhl_id, season, position in conn.execute(
        "SELECT nhl_player_id, season, position FROM api_rosters"
    ):
        mapped = POSITION_MAP.get(position or "")
        if not mapped:
            continue
        current = latest.get(int(nhl_id))
        if current is None or (season or "") > current[0]:
            latest[int(nhl_id)] = (season or "", mapped)
    for nhl_id, (_, position) in latest.items():
        info = players.get(nhl_id)
        if info is not None:
            info.positions = [position]

    # Éligibilité multi-positions : Yahoo (prioritaire).
    try:
        league = conn.execute(
            "SELECT league_id FROM yahoo_players "
            "GROUP BY league_id ORDER BY COUNT(*) DESC LIMIT 1"
        ).fetchone()
        if league:
            for player_id, positions in conn.execute(
                "SELECT player_id, positions FROM yahoo_players "
                "WHERE league_id = ? AND player_id IS NOT NULL",
                (league[0],),
            ):
                info = players.get(int(player_id))
                values = [
                    part.strip().upper()
                    for part in str(positions or "").split(",")
                    if part.strip()
                ]
                if info is not None and values:
                    info.positions = values
    except sqlite3.OperationalError:
        pass

    try:
        for player_id, status, expected_return, note in conn.execute(
            "SELECT player_id, status, expected_return, note FROM player_availability"
        ):
            info = players.get(int(player_id))
            if info is not None:
                info.status = STATUS_MAP.get(str(status or "").lower(), "ok")
                info.expected_return = expected_return
                info.note = note
    except sqlite3.OperationalError:
        pass

    try:
        for player_id, status, expected_return, note in conn.execute(
            "SELECT player_id, status, expected_return, note FROM player_availability_override"
        ):
            info = players.get(int(player_id))
            if info is not None:
                info.status = STATUS_MAP.get(str(status or "").lower(), "ok")
                info.expected_return = expected_return
                info.note = note
    except sqlite3.OperationalError:
        pass
    return players


def player_totals(conn: sqlite3.Connection, season: str) -> dict[int, dict[str, float]]:
    return player_totals_until(conn, season, None)


def player_totals_until(
    conn: sqlite3.Connection, season: str, until: str | None
) -> dict[int, dict[str, float]]:
    """Sommes brutes par joueur pour une saison, jusqu'à ``until`` inclus."""
    clause = " AND game_date <= ?" if until else ""
    params: tuple = (season, until) if until else (season,)
    totals: dict[int, dict[str, float]] = {}
    for row in conn.execute(
        f"""
        SELECT player_id,
               COUNT(*),
               COALESCE(SUM(g), 0),
               COALESCE(SUM(a), 0),
               COALESCE(SUM(ppp), 0),
               COALESCE(SUM(sog), 0),
               COALESCE(SUM(hits), 0),
               COALESCE(SUM(blocks), 0)
        FROM skater_games
        WHERE season = ?{clause}
        GROUP BY player_id
        """,
        params,
    ):
        player_id, gp, g, a, ppp, sog, hits, blocks = row
        totals[int(player_id)] = {
            "kind": "skater",
            "gp": float(gp),
            "g": float(g),
            "a": float(a),
            "ppp": float(ppp),
            "sog": float(sog),
            "hits": float(hits),
            "blocks": float(blocks),
        }
    for row in conn.execute(
        f"""
        SELECT player_id,
               COUNT(*),
               COALESCE(SUM(wins), 0),
               COALESCE(SUM(ga), 0),
               COALESCE(SUM(sv), 0),
               COALESCE(SUM(shutouts), 0)
        FROM goalie_games
        WHERE season = ?{clause}
        GROUP BY player_id
        """,
        params,
    ):
        player_id, gp, wins, ga, sv, shutouts = row
        totals[int(player_id)] = {
            "kind": "goalie",
            "gp": float(gp),
            "wins": float(wins),
            "ga": float(ga),
            "sv": float(sv),
            "shutouts": float(shutouts),
        }
    return totals


def load_weeks(conn: sqlite3.Connection, season: str) -> list[tuple[date, date]]:
    dates = [
        date.fromisoformat(value)
        for (value,) in conn.execute(
            "SELECT DISTINCT game_date FROM team_games WHERE season = ? ORDER BY game_date",
            (season,),
        )
    ]
    if not dates:
        raise DataError(f"no team_games for season {season}")
    origin = dates[0] - timedelta(days=dates[0].weekday())
    indices = sorted({(day - origin).days // 7 for day in dates})
    return [
        (origin + timedelta(weeks=index), origin + timedelta(weeks=index, days=6))
        for index in indices
    ]


def _week_index(day: date, starts: list[date]) -> int:
    return bisect.bisect_right(starts, day) - 1


def load_weekly(conn: sqlite3.Connection, season: str, weeks: list[tuple[date, date]]):
    starts = [week[0] for week in weeks]
    skater: list[dict[int, dict[str, float]]] = [
        defaultdict(lambda: defaultdict(float)) for _ in weeks
    ]
    goalie: list[dict[int, dict[str, float]]] = [
        defaultdict(lambda: defaultdict(float)) for _ in weeks
    ]
    apps: list[dict[int, int]] = [defaultdict(int) for _ in weeks]

    for player_id, game_date, g, a, ppp, sog, hits, blocks in conn.execute(
        "SELECT player_id, game_date, g, a, ppp, sog, hits, blocks "
        "FROM skater_games WHERE season = ?",
        (season,),
    ):
        index = _week_index(date.fromisoformat(game_date), starts)
        if not 0 <= index < len(weeks):
            continue
        bucket = skater[index][int(player_id)]
        bucket["g"] += g or 0
        bucket["a"] += a or 0
        bucket["ppp"] += ppp or 0
        bucket["sog"] += sog or 0
        bucket["hits"] += hits or 0
        bucket["blocks"] += blocks or 0

    for player_id, game_date, wins, ga, sv, shutouts in conn.execute(
        "SELECT player_id, game_date, wins, ga, sv, shutouts "
        "FROM goalie_games WHERE season = ?",
        (season,),
    ):
        index = _week_index(date.fromisoformat(game_date), starts)
        if not 0 <= index < len(weeks):
            continue
        bucket = goalie[index][int(player_id)]
        bucket["wins"] += wins or 0
        bucket["ga"] += ga or 0
        bucket["sv"] += sv or 0
        bucket["shutouts"] += shutouts or 0
        apps[index][int(player_id)] += 1

    return skater, goalie, apps


def load_team_weeks(conn: sqlite3.Connection, season: str, weeks) -> dict[tuple[str, int], int]:
    starts = [week[0] for week in weeks]
    counts: dict[tuple[str, int], int] = defaultdict(int)
    for team, game_date in conn.execute(
        "SELECT team, game_date FROM team_games WHERE season = ?", (season,)
    ):
        index = _week_index(date.fromisoformat(game_date), starts)
        if 0 <= index < len(weeks):
            counts[(team, index)] += 1
    return dict(counts)


def load_daily(conn: sqlite3.Connection, season: str):
    """Agrégats bruts par jour, pour le tick quotidien."""
    skater: dict[date, dict[int, dict[str, float]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(float))
    )
    goalie: dict[date, dict[int, dict[str, float]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(float))
    )
    apps: dict[date, dict[int, int]] = defaultdict(lambda: defaultdict(int))

    for player_id, game_date, g, a, ppp, sog, hits, blocks, toi in conn.execute(
        "SELECT player_id, game_date, g, a, ppp, sog, hits, blocks, toi_seconds "
        "FROM skater_games WHERE season = ?",
        (season,),
    ):
        day = date.fromisoformat(game_date)
        bucket = skater[day][int(player_id)]
        bucket["g"] += g or 0
        bucket["a"] += a or 0
        bucket["ppp"] += ppp or 0
        bucket["sog"] += sog or 0
        bucket["hits"] += hits or 0
        bucket["blocks"] += blocks or 0
        bucket["toi"] += toi or 0
        bucket["games"] += 1

    for player_id, game_date, wins, ga, sv, shutouts, toi in conn.execute(
        "SELECT player_id, game_date, wins, ga, sv, shutouts, toi_seconds "
        "FROM goalie_games WHERE season = ?",
        (season,),
    ):
        day = date.fromisoformat(game_date)
        bucket = goalie[day][int(player_id)]
        bucket["wins"] += wins or 0
        bucket["ga"] += ga or 0
        bucket["sv"] += sv or 0
        bucket["shutouts"] += shutouts or 0
        bucket["toi"] += toi or 0
        bucket["games"] += 1
        apps[day][int(player_id)] += 1

    return (
        {day: dict(players) for day, players in skater.items()},
        {day: dict(players) for day, players in goalie.items()},
        {day: dict(counts) for day, counts in apps.items()},
    )


def load_game_dates(conn: sqlite3.Connection, season: str) -> list[date]:
    return [
        date.fromisoformat(value)
        for (value,) in conn.execute(
            "SELECT DISTINCT game_date FROM team_games WHERE season = ? ORDER BY game_date",
            (season,),
        )
    ]


def load_season(path: str | Path, season: str, prior: str | None = None) -> SeasonData:
    conn = connect_ro(path)
    try:
        players = load_players(conn)
        weeks = load_weeks(conn, season)
        skater, goalie, apps = load_weekly(conn, season, weeks)
        team_weeks = load_team_weeks(conn, season, weeks)
        skater_day, goalie_day, goalie_day_apps = load_daily(conn, season)
        game_dates = load_game_dates(conn, season)
        prior_totals = player_totals(conn, prior) if prior else {}
    finally:
        conn.close()
    return SeasonData(
        season=season,
        players=players,
        weeks=weeks,
        skater_week=skater,
        goalie_week=goalie,
        goalie_apps=apps,
        team_week_games=team_weeks,
        prior_totals=prior_totals,
        skater_day=skater_day,
        goalie_day=goalie_day,
        goalie_day_apps=goalie_day_apps,
        game_dates=game_dates,
    )


def truncate_weeks(data: SeasonData, n: int) -> SeasonData:
    """Limite le nombre de semaines simulées (les indices restent valides)."""
    if n < len(data.weeks):
        cutoff = data.weeks[n][0]
        data.game_dates = [day for day in data.game_dates if day < cutoff]
    data.weeks = data.weeks[:n]
    data.skater_week = data.skater_week[:n]
    data.goalie_week = data.goalie_week[:n]
    data.goalie_apps = data.goalie_apps[:n]
    return data


def load_player_info(path: str | Path) -> dict[int, PlayerInfo]:
    conn = connect_ro(path)
    try:
        return load_players(conn)
    finally:
        conn.close()


def load_availability(path: str | Path) -> dict[int, str]:
    """Statuts : base ESPN, puis overrides manuels qui priment."""
    conn = connect_ro(path)
    out: dict[int, str] = {}
    try:
        try:
            out = {
                int(player_id): STATUS_MAP.get(str(status or "").lower(), "ok")
                for player_id, status in conn.execute(
                    "SELECT player_id, status FROM player_availability"
                )
            }
        except sqlite3.OperationalError:
            out = {}
        try:
            for player_id, status in conn.execute(
                "SELECT player_id, status FROM player_availability_override"
            ):
                out[int(player_id)] = STATUS_MAP.get(str(status or "").lower(), "ok")
        except sqlite3.OperationalError:
            pass
        return out
    finally:
        conn.close()


def load_historical_availability(path: str | Path, day: str) -> dict[int, str]:
    """Statuts reconstruits pour une date (table ``player_availability_history``)."""
    conn = connect_ro(path)
    try:
        out: dict[int, str] = {}
        for player_id, status in conn.execute(
            "SELECT player_id, status FROM player_availability_history "
            "WHERE start_date <= ? AND end_date >= ? "
            "ORDER BY CASE source WHEN 'daily' THEN 1 ELSE 0 END",
            (day, day),
        ):
            out[int(player_id)] = STATUS_MAP.get(str(status or "").lower(), "ok")
        return out
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def load_totals_until(path: str | Path, season: str, until: str) -> dict[int, dict[str, float]]:
    conn = connect_ro(path)
    try:
        return player_totals_until(conn, season, until)
    finally:
        conn.close()


def load_day_games(
    path: str | Path, season: str, day: str, player_ids: list[int]
) -> dict[int, dict[str, Any]]:
    """Match du jour pour les joueurs qui ont joué (sinon absents du dict)."""
    if not player_ids:
        return {}
    conn = connect_ro(path)
    try:
        placeholders = ",".join("?" for _ in player_ids)
        query = f"""
        SELECT player_id, team, opponent, home, score FROM (
            SELECT player_id, team, opponent, home, score
            FROM skater_games
            WHERE season = ? AND game_date = ? AND player_id IN ({placeholders})
            UNION ALL
            SELECT player_id, team, opponent, home, score
            FROM goalie_games
            WHERE season = ? AND game_date = ? AND player_id IN ({placeholders})
        )
        """
        params = [season, day, *player_ids, season, day, *player_ids]
        out: dict[int, dict[str, Any]] = {}
        for player_id, team, opponent, home, score in conn.execute(query, params):
            out[int(player_id)] = {
                "date": day,
                "team": team,
                "opponent": opponent,
                "home": bool(home),
                "score": score,
            }
        return out
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def load_all_last_games(
    path: str | Path, season: str, until: str
) -> dict[int, dict[str, Any]]:
    """Dernier match de chaque joueur, sans filtre de liste."""
    conn = connect_ro(path)
    try:
        query = """
        SELECT player_id, game_date, team, opponent, home, score FROM (
            SELECT player_id, game_date, team, opponent, home, score,
                   ROW_NUMBER() OVER (PARTITION BY player_id ORDER BY game_date DESC) AS rn
            FROM (
                SELECT player_id, game_date, team, opponent, home, score
                FROM skater_games WHERE season = ? AND game_date <= ?
                UNION ALL
                SELECT player_id, game_date, team, opponent, home, score
                FROM goalie_games WHERE season = ? AND game_date <= ?
            )
        ) WHERE rn = 1
        """
        out: dict[int, dict[str, Any]] = {}
        for player_id, game_date, team, opponent, home, score in conn.execute(
            query, (season, until, season, until)
        ):
            out[int(player_id)] = {
                "date": game_date,
                "team": team,
                "opponent": opponent,
                "home": bool(home),
                "score": score,
            }
        return out
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def load_last_games(
    path: str | Path, season: str, until: str, player_ids: list[int]
) -> dict[int, dict[str, Any]]:
    """Dernier match joué par joueur (date, équipe, adversaire, domicile, score)."""
    if not player_ids:
        return {}
    conn = connect_ro(path)
    try:
        placeholders = ",".join("?" for _ in player_ids)
        query = f"""
        SELECT player_id, game_date, team, opponent, home, score FROM (
            SELECT player_id, game_date, team, opponent, home, score,
                   ROW_NUMBER() OVER (PARTITION BY player_id ORDER BY game_date DESC) AS rn
            FROM (
                SELECT player_id, game_date, team, opponent, home, score
                FROM skater_games
                WHERE season = ? AND game_date <= ? AND player_id IN ({placeholders})
                UNION ALL
                SELECT player_id, game_date, team, opponent, home, score
                FROM goalie_games
                WHERE season = ? AND game_date <= ? AND player_id IN ({placeholders})
            )
        ) WHERE rn = 1
        """
        params = [season, until, *player_ids, season, until, *player_ids]
        out: dict[int, dict[str, Any]] = {}
        for player_id, game_date, team, opponent, home, score in conn.execute(query, params):
            out[int(player_id)] = {
                "date": game_date,
                "team": team,
                "opponent": opponent,
                "home": bool(home),
                "score": score,
            }
        return out
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def load_eligible_positions(
    path: str | Path, league_id: str | None = None
) -> dict[int, list[str]]:
    """Positions d'éligibilité, avec priorité aux valeurs réelles de Yahoo.

    ``yahoo_players`` ne contient que les joueurs **disponibles** (free agents) :
    les joueurs déjà repêchés dans la vraie ligue en sont absents. On part donc
    des dernières positions connues (repli ``F`` -> ``C/LW/RW``) puis on
    écrase avec les positions Yahoo quand elles existent.
    """
    conn = connect_ro(path)
    out: dict[int, list[str]] = {}
    try:
        if league_id is None:
            league_row = conn.execute(
                "SELECT league_id FROM yahoo_players "
                "GROUP BY league_id ORDER BY COUNT(*) DESC LIMIT 1"
            ).fetchone()
            league_id = league_row[0] if league_row else None
        if league_id:
            for player_id, positions in conn.execute(
                "SELECT player_id, positions FROM yahoo_players "
                "WHERE league_id = ? AND player_id IS NOT NULL",
                (league_id,),
            ):
                values = [
                    part.strip().upper()
                    for part in str(positions or "").split(",")
                    if part.strip()
                ]
                if values:
                    out[int(player_id)] = values
        return out
    except sqlite3.OperationalError:
        return out
    finally:
        conn.close()
