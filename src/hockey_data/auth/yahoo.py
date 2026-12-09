"""Yahoo Fantasy authentication.

Two ways to authenticate:

1. ``import_from_browser`` - reuse the session you already have in your
   everyday browser (Brave/Chrome/Chromium). This is the fastest and most
   reliable path and supports Google ("Sign in with Google") accounts.

2. ``login_yahoo`` - open a real supported browser through Playwright and
   wait (by polling for the Yahoo session cookie) until you have logged in.
   No terminal interaction is required, so it also works when launched from
   scripts.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from rich.console import Console

from hockey_data import config

console = Console()

# Yahoo sets this cookie on .yahoo.com once you are really logged in.
AUTH_COOKIE = "Y"

# Cookie importers exposed by browser_cookie3
_BROWSER_IMPORTERS = {
    "brave": "brave",
    "chrome": "chrome",
    "chromium": "chromium",
    "edge": "edge",
    "firefox": "firefox",
}

# Real browser executables, in order of preference. Using an installed
# browser avoids Google's "This browser or app may not be secure" block.
_BROWSER_CANDIDATES = [
    "/usr/bin/brave-browser",
    "/usr/bin/brave",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
]


def _cookie_to_dict(cookie) -> dict:
    """Normalise a browser_cookie3 cookie to the Playwright shape."""
    return {
        "name": cookie.name,
        "value": cookie.value,
        "domain": cookie.domain,
        "path": cookie.path or "/",
        "expires": cookie.expires,
        "secure": bool(cookie.secure),
        "httpOnly": False,
    }


def save_cookies(cookies: list[dict]) -> Path:
    """Persist cookies in the shared Playwright-compatible format."""
    config.YAHOO_COOKIES.parent.mkdir(parents=True, exist_ok=True)
    with open(config.YAHOO_COOKIES, "w") as f:
        json.dump(cookies, f, indent=2)
    try:
        config.YAHOO_COOKIES.chmod(0o600)
    except OSError:
        pass
    return config.YAHOO_COOKIES


def has_auth_cookie(cookies: list[dict]) -> bool:
    return any(c.get("name") == AUTH_COOKIE for c in cookies)


def import_from_browser(browser: str = "brave") -> bool:
    """Import Yahoo cookies from an installed browser's cookie store."""
    importer_name = _BROWSER_IMPORTERS.get(browser.lower())
    if not importer_name:
        console.print(f"[red]Unsupported browser: {browser}[/red]")
        console.print(f"Supported: {', '.join(_BROWSER_IMPORTERS)}")
        return False

    try:
        import browser_cookie3
    except ImportError:
        console.print(
            "[red]browser-cookie3 is not installed.[/red]\n"
            "Run: [cyan]pip install browser-cookie3[/cyan]"
        )
        return False

    console.print(f"[yellow]Reading Yahoo cookies from {browser}...[/yellow]")
    try:
        importer = getattr(browser_cookie3, importer_name)
        jar = importer(domain_name="yahoo.com")
        cookies = [_cookie_to_dict(c) for c in jar]
    except Exception as exc:  # pragma: no cover - environment specific
        console.print(f"[red]Could not read {browser} cookies: {exc}[/red]")
        console.print(
            "[yellow]Tip: close the browser or make sure the cookie database "
            "is readable, then try again.[/yellow]"
        )
        return False

    if not cookies:
        console.print(f"[red]No Yahoo cookies found in {browser}.[/red]")
        return False

    if not has_auth_cookie(cookies):
        console.print(
            f"[red]Found {len(cookies)} Yahoo cookies but no `{AUTH_COOKIE}` "
            "session cookie.[/red]\n"
            f"[yellow]Log into Yahoo Fantasy in {browser} first, then retry.[/yellow]"
        )
        return False

    path = save_cookies(cookies)
    console.print(f"[green]✓ Imported {len(cookies)} cookies from {browser}[/green]")
    console.print(f"[dim]Saved to {path}[/dim]")
    return True


def login_yahoo(timeout: int = 600) -> bool:
    """Open a real browser and wait until the Yahoo session cookie exists.

    The browser is driven by Playwright, but we deliberately do not rely on
    ``input()``: polling the cookie jar makes this work both interactively and
    when launched from an automated shell.
    """
    from playwright.sync_api import sync_playwright

    executable = next((p for p in _BROWSER_CANDIDATES if Path(p).exists()), None)
    if executable is None:
        console.print(
            "[red]No supported browser found (Brave/Chrome/Chromium).[/red]\n"
            "[yellow]Install one, or use: hockey-data auth-import-browser --browser brave[/yellow]"
        )
        return False

    profile_dir = config.DATA_DIR / "browser-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    console.print(f"[yellow]Launching {Path(executable).name}...[/yellow]")
    console.print(
        "\n[green]Log into Yahoo Fantasy in the browser window.[/green]\n"
        "This command closes the browser automatically as soon as your session "
        "is detected — no need to press Enter.\n"
        f"[dim]Waiting up to {timeout // 60} minutes...[/dim]\n"
    )

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            str(profile_dir),
            executable_path=executable,
            headless=False,
            viewport={"width": 1400, "height": 900},
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(f"{config.YAHOO_FANTASY_BASE}/", wait_until="domcontentloaded")
            deadline = time.time() + timeout
            last_notice = 0
            while time.time() < deadline:
                cookies = context.cookies()
                if has_auth_cookie(cookies) and any(
                    c.get("name") == "Y" and c.get("value") for c in cookies
                ):
                    # Give the browser a moment to finish writing the session
                    time.sleep(2)
                    cookies = context.cookies()
                    path = save_cookies(cookies)
                    console.print(
                        f"[green]✓ Login detected — saved {len(cookies)} cookies[/green]"
                    )
                    console.print(f"[dim]Saved to {path}[/dim]")
                    return True
                if time.time() - last_notice > 30:
                    last_notice = time.time()
                    remaining = int(deadline - time.time())
                    console.print(
                        f"[dim]Still waiting for login... ({remaining}s left)[/dim]"
                    )
                time.sleep(2)
            console.print("[red]Timed out waiting for a Yahoo login.[/red]")
            return False
        finally:
            context.close()


def verify_yahoo_session() -> bool:
    """Check the saved cookies against the live Yahoo Fantasy site."""
    from hockey_data.auth.session import load_yahoo_cookies, yahoo_request

    cookies = load_yahoo_cookies()
    if not has_auth_cookie(cookies):
        return False
    try:
        resp = yahoo_request(f"{config.YAHOO_FANTASY_BASE}/hockey")
    except Exception as exc:  # pragma: no cover - network specific
        console.print(f"[red]Verification request failed: {exc}[/red]")
        return False
    return resp.status_code == 200 and "Sign in" not in resp.text
