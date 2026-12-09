"""Reconstruction d'un historique de blessures depuis les archives Wayback d'ESPN.

Wayback conserve des snapshots de ``espn.com/nhl/injuries``. On les parse, on
associe les noms aux ``player_id``, puis on écrit des intervalles
``player_availability_history`` que le moteur peut lire à une date donnée.
"""

from __future__ import annotations

import gzip
import json
import re
import sqlite3
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from .data import STATUS_MAP, connect_ro

CDX_URL = (
    "http://web.archive.org/cdx/search/cdx"
    "?url=espn.com/nhl/injuries&from={start}&to={end}"
    "&output=json&filter=statuscode:200&collapse=digest&fl=timestamp&limit=2000"
)
SNAPSHOT_URL = "https://web.archive.org/web/{timestamp}id_/https://www.espn.com/nhl/injuries"

SCHEMA = """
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
"""


def normalize_name(value: str) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _fetch(url: str) -> bytes:
    last_error: Exception | None = None
    for attempt in range(6):
        request = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"}
        )
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                data = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return data
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (429, 503) and attempt < 5:
                time.sleep(10 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError as exc:
            last_error = exc
            if attempt < 5:
                time.sleep(5 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"fetch failed: {url}") from last_error


def list_snapshots(start: date, end: date) -> list[str]:
    url = CDX_URL.format(start=start.strftime("%Y%m%d"), end=end.strftime("%Y%m%d"))
    payload = json.loads(_fetch(url))
    return [row[0] for row in payload[1:]]


def fetch_snapshot(timestamp: str, cache_dir: Path, refresh: bool = False) -> str:
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"{timestamp}.html"
    if path.exists() and not refresh:
        return path.read_text(encoding="utf-8", errors="ignore")
    data = _fetch(SNAPSHOT_URL.format(timestamp=timestamp))
    path.write_bytes(data)
    time.sleep(1.2)
    return data.decode("utf-8", errors="ignore")


def parse_snapshot(html: str) -> list[dict[str, str]]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    records: list[dict[str, str]] = []
    for table in soup.find_all("table"):
        for row in table.find_all("tr")[1:]:
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"])]
            if len(cells) < 4:
                continue
            name, _position, expected_return, status = cells[:4]
            if not name or name.strip().upper() == "NAME":
                continue
            mapped = STATUS_MAP.get(status.strip().lower())
            if mapped is None:
                continue
            records.append(
                {
                    "name": name,
                    "status": mapped,
                    "expected_return": expected_return,
                    "comment": cells[4] if len(cells) > 4 else "",
                }
            )
    return records


def build_history(
    db_path: str | Path,
    season: str,
    start: date,
    end: date,
    cache_dir: str | Path,
    *,
    refresh: bool = False,
    progress=lambda message: None,
) -> int:
    cache = Path(cache_dir)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(SCHEMA)
        by_name: dict[str, list[int]] = {}
        for player_id, name in conn.execute("SELECT player_id, name FROM players"):
            by_name.setdefault(normalize_name(name), []).append(int(player_id))

        timestamps = list_snapshots(start, end)
        progress(f"{len(timestamps)} snapshots Wayback")

        parsed: list[tuple[date, dict[int, str]]] = []
        by_date: dict[date, dict[int, str]] = {}
        for timestamp in timestamps:
            snapshot_date = datetime.strptime(timestamp[:8], "%Y%m%d").date()
            html = fetch_snapshot(timestamp, cache, refresh)
            statuses: dict[int, str] = {}
            matched = 0
            for record in parse_snapshot(html):
                ids = by_name.get(normalize_name(record["name"]), [])
                if len(ids) == 1:
                    statuses[ids[0]] = record["status"]
                    matched += 1
            progress(f"{snapshot_date}: {matched} joueurs blessés")
            by_date.setdefault(snapshot_date, {}).update(statuses)
        parsed = sorted(by_date.items())

        conn.execute(
            "DELETE FROM player_availability_history "
            "WHERE source = 'wayback' AND start_date BETWEEN ? AND ?",
            (start.isoformat(), end.isoformat()),
        )
        rows = 0
        for index, (snapshot_date, statuses) in enumerate(parsed):
            if index + 1 < len(parsed):
                interval_end = parsed[index + 1][0] - timedelta(days=1)
            else:
                interval_end = end
            for player_id, status in statuses.items():
                conn.execute(
                    "INSERT OR REPLACE INTO player_availability_history "
                    "(player_id, start_date, end_date, status, source) "
                    "VALUES (?, ?, ?, ?, 'wayback')",
                    (
                        player_id,
                        snapshot_date.isoformat(),
                        interval_end.isoformat(),
                        status,
                    ),
                )
                rows += 1
        conn.commit()
        return rows
    finally:
        conn.close()
