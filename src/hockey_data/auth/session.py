"""Session helpers for authenticated Yahoo requests."""

from __future__ import annotations

import json
from typing import Optional

from rich.console import Console

from hockey_data import config

console = Console()

AUTH_COOKIE = "Y"


def load_yahoo_cookies() -> list[dict]:
    """Load Yahoo cookies from storage (Playwright-compatible format)."""
    if not config.YAHOO_COOKIES.exists():
        return []
    try:
        with open(config.YAHOO_COOKIES) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        console.print(f"[red]Error loading cookies: {exc}[/red]")
        return []


def yahoo_cookie_jar() -> dict[str, str]:
    """Return a simple name -> value mapping usable by curl_cffi/httpx.

    Flattening by name loses domain scoping: Yahoo sets `SPTB` once per fantasy
    domain, and the one for `hockey.fantasysports.yahoo.com` is what
    authenticates. Prefer :func:`yahoo_cookie_bag` for real requests.
    """
    return {c["name"]: c["value"] for c in load_yahoo_cookies() if c.get("value")}


def yahoo_cookie_bag():
    """Cookies with their domain, so duplicates survive."""
    from curl_cffi.requests import Cookies

    bag = Cookies()
    for cookie in load_yahoo_cookies():
        if not cookie.get("value"):
            continue
        bag.set(
            cookie["name"],
            cookie["value"],
            domain=cookie.get("domain") or "",
            path=cookie.get("path") or "/",
        )
    return bag


def yahoo_request(url: str, **kwargs):
    """GET a Yahoo URL with the saved session.

    Uses curl_cffi (browser TLS impersonation) when available and falls back
    to httpx otherwise.
    """
    jar = yahoo_cookie_jar()
    if not jar:
        raise RuntimeError("No Yahoo cookies saved. Run `hockey-data auth-status` first.")
    bag = yahoo_cookie_bag()

    try:
        from curl_cffi import requests as curl_requests

        return curl_requests.get(
            url,
            cookies=bag,
            impersonate="chrome120",
            timeout=kwargs.pop("timeout", 30),
            **kwargs,
        )
    except ImportError:  # pragma: no cover - curl_cffi is a declared dependency
        import httpx

        client = httpx.Client(
            cookies=bag,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            },
            follow_redirects=True,
            timeout=kwargs.pop("timeout", 30),
        )
        return client.get(url, **kwargs)


def create_yahoo_session() -> Optional[object]:
    """Backwards-compatible alias returning a lightweight session object."""
    if not is_yahoo_authenticated():
        console.print(
            "[yellow]No Yahoo session. Run `hockey-data auth-import-browser` "
            "or `hockey-data auth-login`.[/yellow]"
        )
        return None
    return yahoo_request


def is_yahoo_authenticated() -> bool:
    """True when the saved cookie jar contains a Yahoo login cookie."""
    return any(c.get("name") == AUTH_COOKIE for c in load_yahoo_cookies())
