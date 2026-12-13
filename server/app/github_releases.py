"""App updates from GitHub: every few hours, look at the newest release of APP_RELEASES_REPO
and download its APK into DATA_DIR/releases, where the install page and the in-app updater
find it (see releases.py). Off when APP_RELEASES_REPO is empty.

The APK's size, and its SHA-256 when GitHub gives one, are checked before it's used; the TVs
check the SHA-256 again, and Android only installs it over the app if it's signed with the
same key.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time

import httpx

from . import releases
from .config import get_settings

log = logging.getLogger("gtv.github")

EVERY_S = 6 * 3600
FIRST_AFTER_S = 60
KEEP = 3  # newest APKs kept in the releases folder

# For the admin page: when it last looked and what happened.
status: dict = {"checked_at": None, "newest": "", "error": ""}


def _api_url(repo: str) -> str:
    return f"https://api.github.com/repos/{repo}/releases/latest"


def pick_asset(release: dict) -> dict | None:
    """The release's APK, named like the published ones (see releases.APK_RE)."""
    for a in release.get("assets") or []:
        if releases.APK_RE.search(a.get("name", "")):
            return a
    return None


async def check(client: httpx.AsyncClient | None = None) -> str:
    """Look once. Returns what happened, in a few words."""
    repo = get_settings().app_releases_repo.strip()
    if not repo:
        return "off"
    own = client is None
    client = client or httpx.AsyncClient(timeout=60, follow_redirects=True,
                                         headers={"User-Agent": "housetuner-server"})
    try:
        r = await client.get(_api_url(repo), headers={"Accept": "application/vnd.github+json"})
        if r.status_code == 404:
            raise RuntimeError(f"no published release found for {repo}")
        r.raise_for_status()
        asset = pick_asset(r.json())
        if asset is None:
            raise RuntimeError("the newest release has no APK")
        m = releases.APK_RE.search(asset["name"])
        code = int(m["code"])
        status["newest"] = m["name"]
        have = releases.latest()
        if have is not None and have.version_code >= code:
            return f"up to date ({have.version_name})"
        folder = get_settings().data_dir / "releases"
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / (asset["name"] + ".part")
        h = hashlib.sha256()
        size = 0
        async with client.stream("GET", asset["browser_download_url"]) as resp:
            resp.raise_for_status()
            with open(tmp, "wb") as f:
                async for chunk in resp.aiter_bytes(1 << 16):
                    f.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
        want_size = asset.get("size")
        digest = str(asset.get("digest") or "")
        if (want_size and size != want_size) or (digest.startswith("sha256:") and digest[7:] != h.hexdigest()):
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"{asset['name']} didn't download correctly")
        tmp.rename(folder / asset["name"])
        for old in releases.releases()[:-KEEP]:
            old.path.unlink(missing_ok=True)
        log.info("Downloaded app %s from GitHub (%s)", m["name"], repo)
        return f"downloaded {m['name']}"
    finally:
        status["checked_at"] = time.time()
        if own:
            await client.aclose()


async def run() -> None:
    await asyncio.sleep(FIRST_AFTER_S)
    while True:
        try:
            did = await check()
            status["error"] = ""
            log.debug("GitHub releases: %s", did)
        except Exception as e:  # noqa: BLE001 - keep checking later
            status["error"] = str(e)
            log.warning("Couldn't check GitHub for app updates: %s", e)
        await asyncio.sleep(EVERY_S)
