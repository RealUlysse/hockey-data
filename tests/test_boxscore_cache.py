"""A boxscore cached before the game stays empty, and must be re-fetched."""

import gzip
import json
import pathlib

import hockey_data.ingest as ingest


def _write(cache: pathlib.Path, game_id: str, payload: dict) -> None:
    boxscore = cache / "boxscore"
    boxscore.mkdir(parents=True, exist_ok=True)
    with gzip.open(boxscore / f"{game_id}.json.gz", "wt", encoding="utf-8") as handle:
        json.dump(payload, handle)


def _payload(*players: dict) -> dict:
    return {
        "playerByGameStats": {
            "homeTeam": {"forwards": list(players), "defense": [], "goalies": []},
            "awayTeam": {"forwards": [], "defense": [], "goalies": []},
        }
    }


def test_an_empty_cached_boxscore_is_flagged(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "API_CACHE", tmp_path)
    _write(tmp_path, "111", _payload())
    assert ingest.cached_boxscore_is_empty("111") is True


def test_a_filled_cached_boxscore_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "API_CACHE", tmp_path)
    _write(tmp_path, "222", _payload({"playerId": 1}))
    assert ingest.cached_boxscore_is_empty("222") is False


def test_an_uncached_game_is_not_flagged(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "API_CACHE", tmp_path)
    assert ingest.cached_boxscore_is_empty("333") is False


def test_ingest_module_exposes_the_date_helper():
    """`ingest_api_season` uses `date.today()`; it broke once with a NameError."""
    from datetime import date

    assert ingest.date is date
