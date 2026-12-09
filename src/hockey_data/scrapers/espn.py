"""ESPN NHL injury report ingestion."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from typing import Optional

from bs4 import BeautifulSoup
from curl_cffi import requests
from rich.console import Console

from hockey_data import db
from hockey_data.names import (
    _first_name_compatible,
    _name_tokens,
    canonical_team,
    normalize_name,
)

console = Console()
INJURIES_URL = "https://www.espn.com/nhl/injuries"

STATUS_MAP = {
    "injured reserve": "ir",
    "ir": "ir",
    "out": "out",
    "day-to-day": "dtd",
    "day to day": "dtd",
    "dtd": "dtd",
}


def fetch_injuries_html() -> str:
    response = requests.get(
        INJURIES_URL,
        impersonate="chrome",
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=45,
    )
    response.raise_for_status()
    return response.text


def parse_return_date(value: str | None, as_of: date) -> Optional[str]:
    text = str(value or "").strip()
    if not text or text in {"-", "—", "N/A"}:
        return None
    for fmt in ("%b %d", "%B %d"):
        try:
            parsed = datetime.strptime(
                f"{text} {as_of.year}", f"{fmt} %Y"
            ).date()
            break
        except ValueError:
            parsed = None
    if parsed is None:
        return None
    candidate = parsed.replace(year=as_of.year)
    if candidate < as_of:
        candidate = candidate.replace(year=as_of.year + 1)
    return candidate.isoformat()


def parse_injuries(html: str, as_of: date) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    records: list[dict] = []
    for table in soup.select("table.Table"):
        team_span = table.find_previous(
            "span", class_=lambda value: value and "injuries__teamName" in value
        )
        team = canonical_team(team_span.get_text(" ", strip=True)) if team_span else None
        rows = table.find_all("tr")
        header: list[str] = []
        for row in rows:
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
            if any(cell.upper() == "NAME" for cell in cells):
                header = [cell.upper() for cell in cells]
                break
        if not header:
            continue
        for row in rows:
            link = row.find("a", href=lambda href: href and "/nhl/player/_/id/" in href)
            if not link:
                continue
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td")]
            if not cells:
                continue
            values = {
                column: cells[index]
                for index, column in enumerate(header)
                if index < len(cells)
            }
            name = link.get_text(" ", strip=True)
            status_text = values.get("STATUS", "")
            status = STATUS_MAP.get(status_text.strip().lower())
            if not name or not status:
                continue
            records.append(
                {
                    "name": name,
                    "team": team,
                    "position": values.get("POS", ""),
                    "expected_return": parse_return_date(
                        values.get("EST. RETURN DATE"), as_of
                    ),
                    "status": status,
                    "comment": values.get("COMMENT", ""),
                    "espn_url": str(link.get("href")),
                }
            )
    return records


def _position_group(position: str | None) -> str | None:
    position = str(position or "").upper()
    if position == "G":
        return "G"
    if position == "D":
        return "D"
    if position in {"C", "LW", "RW"}:
        return "F"
    return None


def _match_player(
    players: list[dict], name: str, team: str | None, position: str | None
) -> Optional[dict]:
    target = normalize_name(name)
    candidates = [player for player in players if normalize_name(player["name"]) == target]
    if not candidates:
        # ESPN sometimes uses a nickname or shortened first name (Nick vs
        # Nicholas, Sam vs Samuel). Match the surname exactly and require a
        # compatible first name.
        target_tokens = _name_tokens(name)
        if target_tokens:
            for player in players:
                player_tokens = _name_tokens(player["name"])
                if not player_tokens or player_tokens[-1] != target_tokens[-1]:
                    continue
                if _first_name_compatible(target_tokens[:1], player_tokens[:1]):
                    candidates.append(player)
    if not candidates:
        return None
    if team:
        same_team = [player for player in candidates if player.get("team") == team]
        if same_team:
            candidates = same_team
    group = _position_group(position)
    if group:
        grouped = [
            player
            for player in candidates
            if str(player.get("position") or "").upper().startswith(group)
            or (group == "F" and str(player.get("position") or "").upper() == "F")
        ]
        if grouped:
            candidates = grouped
    if len(candidates) == 1:
        return candidates[0]
    return None


def record_daily_snapshot(conn: sqlite3.Connection, as_of: date) -> int:
    """Enregistre le statut effectif du jour (ESPN + overrides) dans l'historique."""
    day = as_of.isoformat()
    conn.execute(
        "DELETE FROM player_availability_history "
        "WHERE source = 'daily' AND start_date = ?",
        (day,),
    )
    merged: dict[int, str] = {}
    for player_id, status in conn.execute(
        "SELECT player_id, status FROM player_availability WHERE source = 'espn'"
    ):
        merged[int(player_id)] = str(status or "")
    try:
        for player_id, status in conn.execute(
            "SELECT player_id, status FROM player_availability_override"
        ):
            merged[int(player_id)] = str(status or "")
    except sqlite3.OperationalError:
        pass

    snapshot_status = {
        "ir": "ir",
        "injured reserve": "ir",
        "dtd": "dtd",
        "day-to-day": "dtd",
        "out": "injured",
        "injured": "injured",
        "healthy": "ok",
        "ok": "ok",
    }
    rows = []
    for player_id, status in merged.items():
        canonical = snapshot_status.get(status.strip().lower())
        if canonical is None or canonical == "ok":
            continue
        rows.append((player_id, day, day, canonical, "daily"))
    conn.executemany(
        "INSERT OR REPLACE INTO player_availability_history "
        "(player_id, start_date, end_date, status, source) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return len(rows)


def sync_espn_injuries(
    conn: sqlite3.Connection,
    *,
    as_of: Optional[date] = None,
    dry_run: bool = False,
) -> dict:
    as_of = as_of or date.today()
    records = parse_injuries(fetch_injuries_html(), as_of)
    if not records:
        return {
            "as_of": as_of.isoformat(),
            "parsed": 0,
            "matched": [],
            "unmatched": [],
            "updated": 0,
            "snapshot": 0,
            "dry_run": dry_run,
        }
    players = [
        dict(row)
        for row in conn.execute(
            "SELECT player_id, name, team, position, kind FROM players"
        )
    ]
    existing = {
        int(row["player_id"]): dict(row)
        for row in conn.execute("SELECT * FROM player_availability")
    }
    matched: list[dict] = []
    unmatched: list[dict] = []
    for record in records:
        player = _match_player(
            players, record["name"], record["team"], record["position"]
        )
        if not player:
            unmatched.append(record)
            continue
        player_id = int(player["player_id"])
        if existing.get(player_id, {}).get("source") == "manual":
            continue
        matched.append({**record, "player_id": player_id, "team": player.get("team")})

    snapshot = 0
    if not dry_run:
        conn.execute("DELETE FROM player_availability WHERE source = 'espn'")
        rows = [
            {
                "player_id": record["player_id"],
                "status": record["status"],
                "expected_return": record["expected_return"],
                "source": "espn",
                "note": record["comment"][:1000] or None,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            for record in matched
        ]
        db.upsert(conn, "player_availability", rows)
        conn.commit()
        snapshot = record_daily_snapshot(conn, as_of)

    return {
        "as_of": as_of.isoformat(),
        "parsed": len(records),
        "matched": matched,
        "unmatched": unmatched,
        "updated": 0 if dry_run else len(matched),
        "snapshot": snapshot,
        "dry_run": dry_run,
    }
