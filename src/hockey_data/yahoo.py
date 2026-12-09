"""Ingestion des positions Yahoo (joueurs disponibles et repêchés)."""

from __future__ import annotations

import sqlite3

from hockey_data import db
from hockey_data.names import (
    _first_name_compatible,
    _name_tokens,
    canonical_team,
    normalize_name,
)
from hockey_data.scrapers.yahoo import YahooScraper


def _match_yahoo_to_players(conn, yahoo_rows: list[dict]) -> int:
    rows = conn.execute(
        "SELECT player_id, name, team, kind, position FROM players"
    ).fetchall()
    players = [dict(row) for row in rows]
    by_name: dict[str, list[dict]] = {}
    by_last: dict[tuple[str, str], list[dict]] = {}
    for player in players:
        tokens = _name_tokens(player["name"])
        if not tokens:
            continue
        by_name.setdefault(" ".join(tokens), []).append(player)
        by_last.setdefault((player["kind"], tokens[-1]), []).append(player)

    # Two different Yahoo players can share a name and even a team. One
    # player id must not be assigned twice, and a same-name duplicate
    # without a team match is too ambiguous to link safely.
    name_counts: dict[tuple[str, str], int] = {}
    for player in yahoo_rows:
        key = (player.get("kind") or "skater", " ".join(_name_tokens(player.get("name", ""))))
        name_counts[key] = name_counts.get(key, 0) + 1
    assigned: set[int] = set()

    def assign(player: dict, candidate: dict) -> None:
        nonlocal matched
        candidate_id = int(candidate["player_id"])
        if candidate_id in assigned:
            return
        player["player_id"] = candidate_id
        assigned.add(candidate_id)
        matched += 1

    matched = 0
    for player in yahoo_rows:
        kind = player.get("kind") or "skater"
        team = canonical_team(player.get("team"))
        tokens = _name_tokens(player.get("name", ""))
        if not tokens:
            continue
        name_key = (kind, " ".join(tokens))

        exact = [
            candidate
            for candidate in by_name.get(" ".join(tokens), [])
            if candidate.get("kind") == kind
        ]
        if exact:
            same_team = [c for c in exact if c.get("team") == team]
            if len(same_team) == 1:
                assign(player, same_team[0])
                continue
            if len(same_team) > 1:
                # Two players can share a name on the same team. Yahoo slot
                # eligibility resolves the common forward/defense case.
                slot_tokens = {
                    token.strip().upper()
                    for token in str(player.get("positions") or "")
                    .replace("/", ",")
                    .split(",")
                    if token.strip()
                }
                target_group = (
                    "D"
                    if "D" in slot_tokens
                    else "F"
                    if slot_tokens & {"C", "LW", "RW"}
                    else None
                )
                by_group = [
                    candidate
                    for candidate in same_team
                    if target_group is None
                    or str(candidate.get("position") or "").upper().startswith(
                        target_group
                    )
                ]
                if len(by_group) == 1:
                    assign(player, by_group[0])
                continue
            # A single exact-name player with a different listed team is a
            # plausible trade. With a duplicate Yahoo name, insist on a team
            # match to avoid linking the wrong person.
            if name_counts.get(name_key, 0) == 1:
                assign(player, exact[0])
            continue

        candidates = [
            candidate
            for candidate in by_last.get((kind, tokens[-1]), [])
            if candidate.get("kind") == kind
        ]
        if not candidates and team:
            # The database and Yahoo occasionally differ by one letter in a
            # surname (Vasilevskiy/Vasilevski). Only accept a fuzzy surname
            # when it is on the same NHL team and the first name is compatible.
            from difflib import SequenceMatcher

            surname = tokens[-1]
            candidates = []
            for candidate in players:
                if candidate.get("kind") != kind or candidate.get("team") != team:
                    continue
                candidate_tokens = _name_tokens(candidate["name"])
                if not candidate_tokens:
                    continue
                if (
                    SequenceMatcher(None, surname, candidate_tokens[-1]).ratio()
                    >= 0.86
                ):
                    candidates.append(candidate)
        if not candidates:
            continue

        # The first token is the given name. Treat everything after it as the
        # surname so hyphenated/multi-part surnames do not get mistaken for a
        # middle name.
        first_names = tokens[:1]
        compatible = []
        for candidate in candidates:
            candidate_tokens = _name_tokens(candidate["name"])
            if not candidate_tokens:
                continue
            if _first_name_compatible(first_names, candidate_tokens[:1]):
                compatible.append(candidate)
        compatible = [
            candidate
            for candidate in compatible
            if int(candidate["player_id"]) not in assigned
        ]
        if not compatible:
            continue
        same_team = [c for c in compatible if c.get("team") == team]
        if same_team:
            if len(same_team) == 1:
                assign(player, same_team[0])
                continue
            pool = same_team
        elif name_counts.get(name_key, 0) == 1:
            pool = compatible
        else:
            continue
        if len(pool) == 1:
            assign(player, pool[0])
            continue

        # Same last name and compatible first name(s), but still ambiguous.
        # Accept only a clearly better full-name match.
        from difflib import SequenceMatcher

        target = " ".join(tokens)
        scored = sorted(
            (
                (
                    SequenceMatcher(
                        None, target, " ".join(_name_tokens(c["name"]))
                    ).ratio(),
                    c,
                )
                for c in pool
            ),
            key=lambda item: item[0],
        )
        if scored[-1][0] >= 0.92:
            if len(scored) == 1 or scored[-1][0] - scored[-2][0] >= 0.05:
                assign(player, scored[-1][1])
    return matched


def sync_positions(conn: sqlite3.Connection, league_id: str) -> dict:
    """Scrape les listes Yahoo (T + A) et met à jour ``yahoo_players``."""
    scraper = YahooScraper()
    rows: list[dict] = []
    for kind in ("skater", "goalie"):
        for status in ("T", "A"):
            rows.extend(
                scraper.scrape_player_list(league_id, kind=kind, status=status)
            )
    matched = _match_yahoo_to_players(conn, rows)
    db.upsert(conn, "yahoo_players", rows)
    conn.commit()
    return {"scraped": len(rows), "matched": matched}
