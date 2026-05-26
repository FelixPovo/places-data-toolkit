"""Cookie loading: convert EditThisCookie-style JSON exports into the format
Playwright's `context.add_cookies()` expects.
"""
from __future__ import annotations

import json
from pathlib import Path


def _normalize_same_site(v) -> str:
    if v is None:
        return "Lax"
    s = str(v).lower()
    if s in ("no_restriction", "none"):
        return "None"
    if s in ("lax",):
        return "Lax"
    if s in ("strict",):
        return "Strict"
    if s in ("unspecified", ""):
        return "Lax"
    return "Lax"


def load_cookies(path: Path) -> list[dict]:
    """Load a JSON cookie export and return a Playwright-compatible list.

    Supports the common Chrome extension formats:
      - EditThisCookie: top-level array of objects with `name`, `value`,
        `domain`, `path`, `expirationDate`, `sameSite`, `hostOnly`, ...
      - Cookie-Editor: same shape.
      - Playwright storage_state format: object with `cookies` key.
    """
    if not path.exists():
        return []
    raw = json.loads(path.read_text())
    if isinstance(raw, dict) and "cookies" in raw:
        raw = raw["cookies"]
    if not isinstance(raw, list):
        return []

    out: list[dict] = []
    for c in raw:
        try:
            cookie = {
                "name": c["name"],
                "value": c["value"],
                "path": c.get("path", "/"),
                "secure": bool(c.get("secure", False)),
                "httpOnly": bool(c.get("httpOnly", False)),
                "sameSite": _normalize_same_site(c.get("sameSite")),
            }
            # Domain: Playwright accepts either `domain` or `url`. Cookies
            # with hostOnly=true need leading-dot stripped.
            domain = c.get("domain", "")
            if c.get("hostOnly") and domain.startswith("."):
                domain = domain.lstrip(".")
            if domain:
                cookie["domain"] = domain
            # Expiration: convert from float-seconds to int-seconds.
            exp = c.get("expirationDate")
            if exp is not None and not c.get("session", False):
                cookie["expires"] = int(exp)
            out.append(cookie)
        except KeyError:
            continue
    return out
