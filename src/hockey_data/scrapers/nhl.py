"""NHL schedule data from the public api-web.nhle.com API."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from hockey_data import config
from hockey_data.names import NHL_TEAMS, canonical_team

BASE_URL = "https://api-web.nhle.com"
SCHEDULE_CACHE_DIR = config.CACHE_DIR / "nhl"

SEASON_RE = re.compile(r"^(\d{4})-(\d{2})$")


def season_to_nhl(season: str) -> str:
    """Convert ``2024-25`` to the NHL API's ``20242025`` format."""
    match = SEASON_RE.match(season)
    if not match:
        raise ValueError(f"Invalid season label: {season!r}")
    return f"{match.group(1)}{match.group(1)[:2]}{match.group(2)}"


def _cache_path(season: str) -> Path:
    return SCHEDULE_CACHE_DIR / f"schedule_{season}.json"


def _request(url: str, *, attempts: int = 4) -> Any:
    from curl_cffi import requests

    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            response = requests.get(
                url,
                impersonate="chrome",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=45,
            )
            if response.status_code == 429:
                wait = 5 * (attempt + 1)
                time.sleep(wait)
                continue
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # network/API failures are retried
            last_error = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"NHL API request failed: {url} ({last_error})")


def fetch_team_schedule(team: str, season: str) -> list[dict]:
    """Return a team's regular-season games for one season."""
    abbr = canonical_team(team)
    if not abbr:
        return []
    nhl_abbr = abbr
    # The NHL API uses a few different abbreviations than Yahoo.
    aliases = {
        "LA": "LAK",
        "SJ": "SJS",
        "TB": "TBL",
        "NJ": "NJD",
    }
    nhl_abbr = aliases.get(nhl_abbr, nhl_abbr)
    url = f"{BASE_URL}/v1/club-schedule-season/{nhl_abbr}/{season_to_nhl(season)}"
    data = _request(url)
    games: list[dict] = []
    for game in data.get("games", []):
        if game.get("gameType") != 2:
            continue
        away = canonical_team(game.get("awayTeam", {}).get("abbrev"))
        home = canonical_team(game.get("homeTeam", {}).get("abbrev"))
        if not away or not home:
            continue
        games.append(
            {
                "nhl_game_id": str(game.get("id")),
                "season": season,
                "game_date": game.get("gameDate"),
                "away_team": away,
                "home_team": home,
                "game_type": game.get("gameType", 2),
            }
        )
    return games


def fetch_season_schedule(season: str, refresh: bool = False) -> list[dict]:
    """Fetch and deduplicate the full regular-season schedule for a season."""
    cache_path = _cache_path(season)
    if not refresh and cache_path.exists():
        try:
            with open(cache_path) as f:
                cached = json.load(f)
            if cached.get("season") == season and cached.get("games"):
                return cached["games"]
        except (OSError, ValueError):
            pass

    by_id: dict[str, dict] = {}
    errors: list[str] = []
    for team in NHL_TEAMS:
        try:
            for game in fetch_team_schedule(team, season):
                by_id[game["nhl_game_id"]] = game
        except Exception as exc:
            errors.append(f"{team}: {exc}")

    games = sorted(by_id.values(), key=lambda g: (g["game_date"], g["nhl_game_id"]))
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with open(cache_path, "w") as f:
        json.dump(
            {
                "season": season,
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
                "errors": errors,
                "games": games,
            },
            f,
            indent=2,
        )
    return games


def schedule_rows(season: str, refresh: bool = False) -> tuple[list[dict], list[dict]]:
    """Return ``(games, team_games)`` rows ready for SQLite upserts."""
    games = fetch_season_schedule(season, refresh=refresh)
    game_rows: list[dict] = []
    team_rows: list[dict] = []
    for game in games:
        game_id = f"{season}:{game['game_date']}:{game['away_team']}:{game['home_team']}"
        game_rows.append(
            {
                "game_id": game_id,
                "nhl_game_id": game.get("nhl_game_id"),
                "season": season,
                "game_date": game["game_date"],
                "home_team": game["home_team"],
                "away_team": game["away_team"],
                "game_type": game.get("game_type", 2),
            }
        )
        team_rows.append(
            {
                "team": game["away_team"],
                "game_id": game_id,
                "season": season,
                "game_date": game["game_date"],
                "opponent": game["home_team"],
                "home": 0,
            }
        )
        team_rows.append(
            {
                "team": game["home_team"],
                "game_id": game_id,
                "season": season,
                "game_date": game["game_date"],
                "opponent": game["away_team"],
                "home": 1,
            }
        )
    return game_rows, team_rows


# ------------------------------------------------------------- shift charts
SHIFT_URL = "https://api.nhle.com/stats/rest/en/shiftcharts"
SHIFT_CACHE_DIR = config.CACHE_DIR / "nhl_shifts"


def shift_cache_path(nhl_game_id: str) -> Path:
    return SHIFT_CACHE_DIR / f"{nhl_game_id}.json.gz"


def fetch_shift_chart(nhl_game_id: str, refresh: bool = False) -> list[dict]:
    """Return the raw shift rows for one NHL game.

    The payload is ~300 KB per game, so it is cached gzipped and the cache is
    safe to delete once the game has been parsed into the database.
    """
    import gzip

    path = shift_cache_path(nhl_game_id)
    if path.exists() and not refresh:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
    else:
        url = f"{SHIFT_URL}?cayenneExp=gameId={nhl_game_id}"
        payload = _request(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            json.dump(payload, handle)
    rows = payload.get("data") if isinstance(payload, dict) else payload
    return list(rows or [])


# ------------------------------------------------------- HTML TOI fallback
TOI_URL = "https://www.nhl.com/scores/htmlreports/{season}/{side}{number}.HTM"
TOI_CACHE_DIR = config.CACHE_DIR / "nhl_toi"


def fetch_toi_report(nhl_game_id: str, side: str, refresh: bool = False) -> str:
    """Fetch the legacy HTML time-on-ice report (``TV`` away, ``TH`` home).

    The shift-chart JSON is missing for a block of games that the HTML reports
    still cover, so this is the fallback when the API returns no rows.
    """
    import gzip

    start = str(nhl_game_id)[:4]
    season = f"{start}{int(start) + 1}"
    number = str(nhl_game_id)[-6:]
    path = TOI_CACHE_DIR / f"{nhl_game_id}_{side}.html.gz"
    if path.exists() and not refresh:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    url = TOI_URL.format(season=season, side=side, number=number)
    from curl_cffi import requests

    response = requests.get(
        url,
        impersonate="chrome",
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=45,
    )
    response.raise_for_status()
    text = response.text
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write(text)
    return text
