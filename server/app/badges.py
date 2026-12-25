"""Team badges for the sports screen: small pictures from TheSportsDB, kept in DATA_DIR/badges.

Browsers only ever ask this server for them. One that isn't here yet is fetched in the
background and left out until it is; one that can't be fetched is tried again hours later.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .config import get_settings

log = logging.getLogger("housetuner.badges")

TICK_S = 2
RETRY_S = 6 * 3600
MAX_BYTES = 300_000
MAX_WAITING = 1000
_NAME = re.compile(r"\d{1,20}-[0-9a-f]{10}\.png")
_PNG = b"\x89PNG\r\n\x1a\n"

_waiting: dict[str, str] = {}  # file name -> address
_failed: dict[str, float] = {}  # file name -> when it may be tried again


def folder() -> Path:
    return get_settings().data_dir / "badges"


def path_of(name: str) -> Path | None:
    """The file for a name from a browser, or None when there isn't one."""
    if not _NAME.fullmatch(name):
        return None
    p = folder() / name
    return p if p.is_file() else None


def _allowed(url: str) -> bool:
    u = urlparse(url)
    host = u.hostname or ""
    return u.scheme == "https" and (host == "thesportsdb.com" or host.endswith(".thesportsdb.com"))


def get(team_id: str, url: str) -> str:
    """The file name of a team's badge, or "" when it isn't here (yet: it's asked for).
    A new picture has a new address, and so a new name: browsers can keep them for good."""
    if not url or not _allowed(url):
        return ""
    name = f"{team_id}-{hashlib.sha1(url.encode()).hexdigest()[:10]}.png"
    if not _NAME.fullmatch(name):
        return ""
    if (folder() / name).is_file():
        return name
    if _failed.get(name, 0) <= time.time() and len(_waiting) < MAX_WAITING:
        _waiting.setdefault(name, url)
    return ""


async def fetch_waiting(client: httpx.AsyncClient) -> int:
    """Fetch the badges asked for, one at a time. Returns how many were saved."""
    saved = 0
    while _waiting:
        name, url = next(iter(_waiting.items()))
        try:
            r = await client.get(f"{url}/tiny")  # their small size
            if r.status_code != 200 or not r.content.startswith(_PNG) or len(r.content) > MAX_BYTES:
                raise ValueError(f"HTTP {r.status_code}, not a small PNG")
            folder().mkdir(parents=True, exist_ok=True)
            tmp = folder() / f"{name}.tmp"
            tmp.write_bytes(r.content)
            tmp.replace(folder() / name)
            _failed.pop(name, None)
            saved += 1
        except (httpx.HTTPError, ValueError, OSError) as e:
            _failed[name] = time.time() + RETRY_S
            log.info("Couldn't fetch a team badge (%s)", type(e).__name__)
        finally:
            _waiting.pop(name, None)
    return saved


async def run() -> None:
    async with httpx.AsyncClient(timeout=20) as client:
        while True:
            await asyncio.sleep(TICK_S)
            try:
                if n := await fetch_waiting(client):
                    log.info("Team badges: %d fetched", n)
            except Exception as e:  # noqa: BLE001 - only pictures: carry on
                log.warning("Fetching team badges failed (%s)", type(e).__name__)


def forget() -> None:
    _waiting.clear()
    _failed.clear()
