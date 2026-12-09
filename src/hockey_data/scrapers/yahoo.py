"""Yahoo Fantasy Hockey scraper (authenticated pages)."""

from __future__ import annotations

import json
import re
import time
from datetime import date, datetime
from typing import Any, Dict, Iterable, Optional

from bs4 import BeautifulSoup
from rich.console import Console
from rich.table import Table

from hockey_data import config
from hockey_data.auth.session import is_yahoo_authenticated, yahoo_request
from hockey_data.names import canonical_team
from hockey_data.scrapers.base import BaseScraper

console = Console()

TEAM_URL_RE = re.compile(
    r"^(?:https://hockey\.fantasysports\.yahoo\.com)?/hockey/(\d+)/(\d+)$"
)
LEAGUE_URL_RE = re.compile(
    r"^(?:https://hockey\.fantasysports\.yahoo\.com)?/hockey/(\d+)$"
)
PLAYER_URL_RE = re.compile(r"/nhl/players/(\d+)")
TEAM_POS_RE = re.compile(
    r"\b([A-Z]{2,3})\s*-\s*((?:C|LW|RW|D|G|W|F)(?:,(?:C|LW|RW|D|G|W|F))*)"
)

# Nav links that also live under /hockey/<league>/<team>
GENERIC_LINK_TEXT = {
    "",
    "my team",
    "watch list",
    "team log",
    "edit team info",
    "player updates",
    "view matchup",
    "settings",
    "league",
}


class YahooScraper(BaseScraper):
    """Scraper for Yahoo Fantasy Hockey."""

    BASE = config.YAHOO_FANTASY_BASE

    def __init__(self) -> None:
        super().__init__()

    # ------------------------------------------------------------------ utils
    def _get(self, url: str):
        if not is_yahoo_authenticated():
            raise RuntimeError(
                "Not authenticated. Run `hockey-data auth-import-browser` or "
                "`hockey-data auth-login` first."
            )
        response = yahoo_request(url)
        # Yahoo bounces a session it no longer trusts to its privacy-choices
        # page and still answers 200. Every scraper would then parse an empty
        # page and report "no data" instead of "session expired": fail loudly.
        if "consent.yahoo.com" in str(response.url):
            raise RuntimeError(
                "Yahoo redirected to its consent page. Open the league page in "
                "the browser, accept the privacy prompt, then rerun "
                "`hockey-data auth-import-browser`."
            )
        return response

    @staticmethod
    def _text(node) -> str:
        return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()

    @staticmethod
    def _team_name_from_title(title: str) -> tuple[str, str]:
        """'Some League - Team X | Fantasy Hockey | Yahoo! Sports' -> names."""
        title = title.split("|")[0].strip()
        if " - " in title:
            league, team = title.split(" - ", 1)
            return league.strip(), team.strip()
        return title.strip(), ""

    # ------------------------------------------------------------ discovery
    def get_my_teams(self, refresh: bool = True) -> list[dict]:
        """Return the user's leagues/teams detected from the fantasy home page."""
        cache = config.DATA_DIR / "my_teams.json"
        if not refresh and cache.exists():
            import json

            try:
                return json.load(open(cache))
            except (OSError, ValueError):
                pass

        resp = self._get(f"{self.BASE}/hockey")
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        teams: dict[str, dict] = {}
        # Walk each league link and find the smallest card around it that also
        # contains team links. Yahoo renders the user's own team first in the
        # matchup block, so the first non-generic team link is "my team".
        for link in soup.find_all("a", href=LEAGUE_URL_RE):
            m = LEAGUE_URL_RE.search(link["href"])
            if not m:
                continue
            league_id = m.group(1)
            league_name = self._text(link)
            if league_name.lower() in GENERIC_LINK_TEXT:
                continue

            node = link
            card = None
            for _ in range(10):
                node = node.parent
                if node is None:
                    break
                if node.find("a", href=TEAM_URL_RE):
                    card = node
                    break
            if card is None:
                continue

            for team_link in card.find_all("a", href=TEAM_URL_RE):
                team_name = self._text(team_link)
                if team_name.lower() in GENERIC_LINK_TEXT:
                    continue
                tm = TEAM_URL_RE.search(team_link["href"])
                if not tm:
                    continue
                key = f"{tm.group(1)}/{tm.group(2)}"
                teams.setdefault(
                    key,
                    {
                        "league_id": tm.group(1),
                        "team_id": tm.group(2),
                        "team_name": team_name,
                        "league_name": league_name,
                    },
                )
                break  # first team in the card belongs to the user

        # Fallback: the "My Team" nav link is definitely the user's current team
        for link in soup.find_all("a", href=TEAM_URL_RE):
            if self._text(link).lower() == "my team":
                tm = TEAM_URL_RE.search(link["href"])
                if tm:
                    key = f"{tm.group(1)}/{tm.group(2)}"
                    teams.setdefault(
                        key,
                        {
                            "league_id": tm.group(1),
                            "team_id": tm.group(2),
                            "team_name": "",
                        },
                    )

        result = sorted(teams.values(), key=lambda t: (t.get("league_name", ""), t["team_id"]))
        import json

        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            with open(cache, "w") as f:
                json.dump(result, f, indent=2)
        except OSError:
            pass
        return result

    def resolve_my_team(
        self, league_id: Optional[str] = None
    ) -> Optional[tuple[str, str]]:
        """Return (league_id, team_id) for my team, preferring a drafted league."""
        found = self.get_my_teams()
        if not found:
            return None
        if league_id:
            match = next((t for t in found if t["league_id"] == league_id), None)
            return (match["league_id"], match["team_id"]) if match else None
        for candidate in found:
            try:
                probe = self.scrape_roster(
                    candidate["league_id"], candidate["team_id"], quiet=True
                )
            except RuntimeError:
                break
            if probe["skaters"] or probe["goalies"]:
                return candidate["league_id"], candidate["team_id"]
        return found[0]["league_id"], found[0]["team_id"]

    # -------------------------------------------------------------- scraping
    def scrape(self, league_id: Optional[str] = None, team_id: Optional[str] = None, **kwargs) -> Any:
        if league_id and team_id:
            return self.scrape_roster(league_id, team_id)
        if league_id:
            return self.scrape_league(league_id)
        return self.get_my_teams()

    def scrape_league(self, league_id: str) -> dict:
        """Scrape league standings/teams from the league home page."""
        console.print(f"[yellow]Scraping league {league_id}...[/yellow]")
        resp = self._get(f"{self.BASE}/hockey/{league_id}")
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        data: dict = {
            "league_id": league_id,
            "league_name": (soup.title.string or "").split("|")[0].strip(),
            "url": str(resp.url),
            "teams": [],
        }

        standings = None
        for table in soup.find_all("table"):
            header = [self._text(c) for c in table.find_all("tr")[0].find_all(["th", "td"])]
            if "Team" in header and "Rank" in header:
                standings = table
                break

        if standings is None:
            console.print("[yellow]No standings table found (league may not have drafted).[/yellow]")
            return data

        header = [self._text(c) for c in standings.find_all("tr")[0].find_all(["th", "td"])]
        for row in standings.find_all("tr")[1:]:
            cells = row.find_all(["td", "th"])
            if len(cells) < 2:
                continue
            record = {"rank": self._text(cells[0])}
            team_links = row.find_all("a", href=TEAM_URL_RE)
            team_link = next(
                (a for a in team_links if self._text(a)),
                team_links[0] if team_links else None,
            )
            if team_link:
                m = TEAM_URL_RE.search(team_link["href"])
                record["team_name"] = self._text(team_link)
                record["team_id"] = m.group(2) if m else None
            else:
                record["team_name"] = self._text(cells[1])
            for idx, key in enumerate(["w_lt", "pct", "pts", "waiver", "moves"], start=2):
                if idx < len(cells):
                    record[key] = self._text(cells[idx]).lstrip("+")
            data["teams"].append(record)

        console.print(f"[green]Found {len(data['teams'])} teams[/green]")
        return data

    # ------------------------------------------------------------ league data
    def scrape_settings(self, league_id: str) -> dict:
        """Scrape league settings and category scoring weights."""
        url = f"{self.BASE}/hockey/{league_id}/settings"
        resp = self._get(url)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        settings: dict[str, str] = {}
        categories: list[dict] = []
        for table in soup.find_all("table"):
            rows = table.find_all("tr")
            if not rows:
                continue
            header = [self._text(c) for c in rows[0].find_all(["th", "td"])]
            if header[:2] == ["Setting", "Value"] or (
                header and header[0].lower() == "setting"
            ):
                for row in rows[1:]:
                    cells = [self._text(c) for c in row.find_all(["th", "td"])]
                    if len(cells) >= 2:
                        settings[cells[0].rstrip(":")] = cells[1]
                continue

            if not header:
                continue
            category_header = header[0].lower()
            if "stat category" not in category_header:
                continue
            kind = "goalie" if "goaltender" in category_header else "skater"
            for row in rows[1:]:
                cells = [self._text(c) for c in row.find_all(["th", "td"])]
                if len(cells) < 2 or not cells[0]:
                    continue
                label, raw_weight = cells[0], cells[1]
                match = re.search(r"\(([^)]+)\)\s*$", label)
                category = match.group(1).strip() if match else label.strip()
                try:
                    weight = float(raw_weight)
                except ValueError:
                    continue
                categories.append(
                    {"category": category, "weight": weight, "kind": kind}
                )

        return {
            "league_id": league_id,
            "url": url,
            "settings": settings,
            "categories": categories,
        }

    def scrape_weeks(
        self, league_id: str, season: str, max_weeks: int = 30
    ) -> list[dict]:
        """Scrape Yahoo's weekly scoring periods.

        Yahoo's matchup page renders the selected week's Monday-Sunday dates.
        The final week can end on a Saturday.
        """
        weeks: list[dict] = []
        previous_days: list[tuple[str, str, str]] | None = None
        start_year = int(season[:4])
        for week in range(1, max_weeks + 1):
            url = f"{self.BASE}/hockey/{league_id}/matchup?week={week}"
            resp = self._get(url)
            if resp.status_code != 200:
                break
            soup = BeautifulSoup(resp.text, "lxml")
            text = " ".join(soup.get_text(" ", strip=True).split())
            found = re.findall(
                r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+(\d{1,2})/(\d{1,2})\b", text
            )
            days = list(dict.fromkeys(found))
            if not days or days == previous_days:
                break
            dates: list[date] = []
            for _, month, day in days:
                year = start_year if int(month) >= 7 else start_year + 1
                dates.append(date(year, int(month), int(day)))
            weeks.append(
                {
                    "league_id": league_id,
                    "season": season,
                    "week": week,
                    "start_date": min(dates).isoformat(),
                    "end_date": max(dates).isoformat(),
                }
            )
            previous_days = days
        return weeks

    @staticmethod
    def _number(value: str | None, percent: bool = False) -> float | None:
        text = (value or "").strip().replace(",", "")
        if text in {"", "-", "—", "N/A"}:
            return None
        had_percent = text.endswith("%")
        text = text.rstrip("%")
        try:
            number = float(text)
        except ValueError:
            return None
        if percent or had_percent:
            return number / 100.0
        return number

    @staticmethod
    def _player_id_from_row(row) -> Optional[str]:
        link = row.find("a", href=PLAYER_URL_RE)
        if not link:
            return None
        match = PLAYER_URL_RE.search(link["href"])
        return match.group(1) if match else None

    def scrape_player_list(
        self,
        league_id: str,
        kind: str = "skater",
        status: str = "A",
        stat1: str = "S_S_2026",
        max_pages: int = 80,
    ) -> list[dict]:
        """Scrape a paginated Yahoo player list.

        ``status='A'`` returns all available players, including free agents
        and waiver candidates.
        """
        pos = "G" if kind == "goalie" else "P"
        players: dict[str, dict] = {}
        # Yahoo paginates the player list by offset in ``count``: 0 is the
        # first page, 25 the next. Starting at 25 silently skipped the first
        # page and cut the pool short.
        count = 0
        previous_ids: set[str] = set()
        for _ in range(max_pages):
            url = (
                f"{self.BASE}/hockey/{league_id}/players"
                f"?status={status}&pos={pos}&stat1={stat1}"
                f"&sort=NAME&sdir=1&count={count}"
            )
            resp = self._get(url)
            # Yahoo answers a burst with HTTP 999. Back off and retry rather
            # than silently returning a partial player list.
            for delay in (5, 15):
                if resp.status_code != 999:
                    break
                time.sleep(delay)
                resp = self._get(url)
            if resp.status_code != 200:
                break
            soup = BeautifulSoup(resp.text, "lxml")
            table = None
            for candidate in soup.find_all("table"):
                if candidate.find("a", href=PLAYER_URL_RE):
                    table = candidate
                    break
            if table is None:
                break

            rows = table.find_all("tr")
            header: list[str] = []
            header_idx = 0
            for i, row in enumerate(rows[:6]):
                cells = [self._text(c) for c in row.find_all(["th", "td"])]
                if len(cells) >= 6 and any("Fan Pts" in c for c in cells):
                    header = [c or "col" for c in cells]
                    header_idx = i
                    break
            if not header:
                break

            page_ids: set[str] = set()
            for row in rows[header_idx + 1 :]:
                yahoo_id = self._player_id_from_row(row)
                if not yahoo_id:
                    continue
                page_ids.add(yahoo_id)
                if yahoo_id in players:
                    continue
                link = row.find("a", href=PLAYER_URL_RE)
                name = self._text(link) if link else ""
                cells = [self._text(c) for c in row.find_all(["td", "th"])]
                record: dict = {
                    "league_id": league_id,
                    "yahoo_player_id": yahoo_id,
                    "name": name,
                    "kind": kind,
                    "status": None,
                    "availability": status,
                    "opponent": None,
                    "team": None,
                    "positions": None,
                    "pct_rostered": None,
                    "fan_pts": None,
                    "stats_json": "{}",
                    "player_id": None,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
                raw_stats: dict[str, str] = {}
                for idx, column in enumerate(header):
                    if idx >= len(cells):
                        break
                    value = cells[idx]
                    raw_stats[column] = value
                    if column.startswith("Opp"):
                        record["opponent"] = value or None
                    elif column == "Roster Status":
                        record["status"] = value or None
                    elif column == "Fan Pts":
                        record["fan_pts"] = self._number(value)
                    elif column == "% Ros":
                        record["pct_rostered"] = self._number(value, percent=True)
                    elif column in {"G", "A", "PPP", "SOG", "HIT", "BLK", "W", "GA", "SV", "SHO"}:
                        raw_stats[column] = value
                # The name cell contains "TEAM - POS" and sometimes game time.
                name_cell = cells[2] if len(cells) > 2 else ""
                team_pos = TEAM_POS_RE.search(name_cell)
                if team_pos:
                    record["team"] = canonical_team(team_pos.group(1))
                    record["positions"] = team_pos.group(2)
                record["stats_json"] = json.dumps(raw_stats, sort_keys=True)
                players[yahoo_id] = record

            if not page_ids or page_ids <= previous_ids:
                break
            previous_ids = page_ids
            count += 25
            # Keep the page rate low enough that Yahoo does not answer 999.
            time.sleep(0.6)
        return list(players.values())

    def scrape_available_players(self, league_id: str) -> list[dict]:
        """Return all available skaters and goalies, with current stats."""
        players: list[dict] = []
        players.extend(self.scrape_player_list(league_id, kind="skater"))
        players.extend(self.scrape_player_list(league_id, kind="goalie"))
        return players

    def _parse_roster_table(self, table, kind: str) -> list[dict]:
        rows = table.find_all("tr")
        if not rows:
            return []

        header_idx = None
        header: list[str] = []
        for i, row in enumerate(rows):
            cells = [self._text(c) for c in row.find_all(["th", "td"])]
            if cells and cells[0] == "Pos":
                header_idx = i
                header = cells
                break
        if header_idx is None:
            return []

        # The current-week view and the date-specific (next Monday) view have
        # different column offsets: the date view adds an "Edit" column. Map
        # by header label instead of fixed indexes so both views parse the
        # team/position and stats correctly.
        column = {
            label: index for index, label in enumerate(header) if label
        }
        metadata = {
            "Pos",
            "Edit",
            "Forwards/Defensemen",
            "Goaltenders",
            "Opp",
            "Fan Pts",
            "% Start",
            "% Ros",
            "Pre-Season",
        }
        players: list[dict] = []
        for row in rows[header_idx + 1 :]:
            cells = row.find_all(["td", "th"])
            if len(cells) < 6:
                continue
            player_link = row.find("a", href=PLAYER_URL_RE)
            if not player_link:
                continue
            player_name = self._text(player_link)
            player_id = PLAYER_URL_RE.search(player_link["href"])
            name_cell = player_link.find_parent(["td", "th"])
            raw_player_text = self._text(name_cell)
            team_pos = TEAM_POS_RE.search(raw_player_text)
            values = [self._text(cell) for cell in cells]

            def value(label: str) -> Optional[str]:
                index = column.get(label)
                if index is None or index >= len(values):
                    return None
                return values[index] or None

            stats = {
                label: values[index]
                for label, index in column.items()
                if label not in metadata and index < len(values)
            }

            players.append(
                {
                    "slot": values[0],
                    "name": player_name,
                    "yahoo_player_id": player_id.group(1) if player_id else None,
                    "nhl_team": team_pos.group(1) if team_pos else None,
                    "positions": team_pos.group(2) if team_pos else None,
                    "opponent": value("Opp"),
                    "fan_pts": value("Fan Pts"),
                    "pct_start": value("% Start"),
                    "pct_rostered": value("% Ros"),
                    "preseason_rank": value("Pre-Season"),
                    "stats": stats,
                    "kind": kind,
                }
            )
        return players

    # Yahoo stat views: season totals are the most useful default.
    STAT_VIEWS = {
        "season": "?stat1=S&stat2=S_2026",
        "projected": "?stat1=P&ssort=D",
        "average": "?stat1=AS&ssort=D",
        "week": "",
    }

    def _roster_suffix(self, stats: str, as_of: Optional[str]) -> str:
        suffix = self.STAT_VIEWS.get(stats, "")
        if as_of:
            separator = "&" if "?" in suffix else "?"
            suffix = f"{suffix}{separator}date={as_of}"
        return suffix

    def scrape_roster(
        self,
        league_id: str,
        team_id: str,
        stats: str = "season",
        quiet: bool = False,
        as_of: Optional[str] = None,
    ) -> dict:
        """Scrape a team's roster (skaters + goalies).

        ``as_of`` accepts a date string. Yahoo returns the roster for that
        scoring date, including pending adds/drops that apply to the next
        weekly roster. Use the next league week's Monday to evaluate the
        lineup that will actually be available.
        """
        if not quiet:
            console.print(f"[yellow]Scraping roster {league_id}/{team_id}...[/yellow]")
        suffix = self._roster_suffix(stats, as_of)
        resp = self._get(f"{self.BASE}/hockey/{league_id}/{team_id}{suffix}")
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")
        league_name, team_name = self._team_name_from_title(soup.title.string or "")

        skaters, goalies = [], []
        for table in soup.find_all("table"):
            label = self._text(table)[:400]
            if "Forwards/Defensemen" in label:
                parsed = self._parse_roster_table(table, "skater")
                if parsed:
                    skaters = parsed
            elif "Goaltenders" in label:
                parsed = self._parse_roster_table(table, "goalie")
                if parsed:
                    goalies = parsed

        data = {
            "league_id": league_id,
            "league_name": league_name,
            "team_id": team_id,
            "team_name": team_name,
            "stats_view": stats,
            "url": str(resp.url),
            "skaters": skaters,
            "goalies": goalies,
        }
        if not quiet:
            console.print(
                f"[green]{team_name}: {len(skaters)} skaters, {len(goalies)} goalies[/green]"
            )
        return data

    # ------------------------------------------------------------------ print
    def print_league(self, data: dict) -> None:
        table = Table(title=f"{data.get('league_name') or 'League'} — Standings")
        table.add_column("#", style="magenta")
        table.add_column("Team", style="green")
        table.add_column("W-L-T")
        table.add_column("Pct")
        table.add_column("Pts")
        table.add_column("Waiver")
        table.add_column("Moves")
        for team in data.get("teams", []):
            table.add_row(
                team.get("rank", ""),
                team.get("team_name", ""),
                team.get("w_lt", ""),
                team.get("pct", ""),
                team.get("pts", ""),
                team.get("waiver", ""),
                team.get("moves", ""),
            )
        console.print(table)

    def print_my_teams(self, teams: Iterable[dict]) -> None:
        table = Table(title="My Yahoo Fantasy Hockey Teams")
        table.add_column("League", style="cyan")
        table.add_column("League ID")
        table.add_column("Team", style="green")
        table.add_column("Team ID")
        for t in teams:
            table.add_row(
                t.get("league_name") or "?",
                t["league_id"],
                t.get("team_name") or "?",
                t["team_id"],
            )
        console.print(table)

    def print_roster(self, data: dict) -> None:
        for group, label in ((data["skaters"], "Skaters"), (data["goalies"], "Goalies")):
            if not group:
                continue
            table = Table(title=f"{data['team_name']} — {label}")
            table.add_column("Slot", style="magenta")
            table.add_column("Player", style="green")
            table.add_column("Team")
            table.add_column("Pos")
            table.add_column("Opp")
            table.add_column("Fan Pts")
            table.add_column("% Start")
            table.add_column("% Ros")
            for p in group:
                table.add_row(
                    p["slot"] or "",
                    p["name"],
                    p["nhl_team"] or "",
                    p["positions"] or "",
                    p["opponent"] or "",
                    p["fan_pts"] or "",
                    p["pct_start"] or "",
                    p["pct_rostered"] or "",
                )
            console.print(table)
