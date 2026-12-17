"""The backup server: a second copy of the server that TVs switch to when the main one is down.

The main server (ROLE=primary, the default) and the backup (ROLE=standby in .env) run the
same code. The backup:

- gets a copy of the main server's data every few minutes: deploy/standby-sync.sh runs
  `snapshot` on the main server, copies the files to DATA_DIR/incoming here and marks them
  ready, and this server loads them itself (run()), while it isn't streaming. (Loading from
  another process while the server runs can corrupt SQLite on Docker's Mac file sharing.)
- refuses to start streams while the main server is up, so a provider never sees more
  connections than it allows (each server only knows its own streams);
- runs none of the background jobs that talk to providers (lineup and guide refreshes,
  connection checks): for the length of a reboot the copied data is enough.

The TV app knows both addresses and uses the backup only while it can't reach the main
server. Anything changed on the backup (a favourite, a new TV) is overwritten by the next
copy once the main server is back.

    python -m app.standby snapshot [--guide]   # on the main server: copies in DATA_DIR/sync
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path

import httpx

from .config import get_settings

log = logging.getLogger(__name__)

PRIMARY_CHECK_S = 5  # how long an answer about the main server is reused


def is_standby() -> bool:
    return get_settings().role.strip().lower() == "standby"


# ---- is the main server up? ----------------------------------------------------------

_lock = threading.Lock()
_checked_at = 0.0
_up = False


def primary_up() -> bool:
    """True if the main server answers its health check (asked at most every 5 s)."""
    global _checked_at, _up
    url = get_settings().primary_url.strip().rstrip("/")
    if not url:
        return False
    with _lock:
        if time.monotonic() - _checked_at < PRIMARY_CHECK_S:
            return _up
        cert = get_settings().data_dir / "sync" / "primary.crt"
        try:
            r = httpx.get(f"{url}/healthz", timeout=2.0, verify=str(cert) if cert.exists() else False)
            _up = r.status_code == 200
        except httpx.HTTPError:
            _up = False
        _checked_at = time.monotonic()
        return _up


# ---- copying the data --------------------------------------------------------------

def _backup(src: Path, dest: Path) -> None:
    """Copy one SQLite database with SQLite's own backup, so it's consistent while in use."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    d = sqlite3.connect(tmp)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    os.replace(tmp, dest)


def snapshot(with_guide: bool) -> None:
    """On the main server: write consistent copies of the data to DATA_DIR/sync."""
    data = get_settings().data_dir
    out = data / "sync"
    _backup(data / "housetuner.db", out / "housetuner.db")
    if with_guide:
        for f in sorted((data / "epg").glob("source-*.db")):
            _backup(f, out / "epg" / f.name)
    shutil.copyfile(data / "tls" / "server.crt", out / "primary.crt")
    print(f"Snapshot written to {out}" + (" (with the guide)" if with_guide else ""))


def status_path() -> Path:
    return get_settings().data_dir / "sync-status.json"


def restore() -> None:
    """On the backup, in the server's own process: load DATA_DIR/incoming into the live data."""
    from .db import get_engine

    data = get_settings().data_dir
    inc = data / "incoming"
    # Into the open database with SQLite's backup, through the server's own engine.
    engine = get_engine()
    s = sqlite3.connect(f"file:{inc / 'housetuner.db'}?mode=ro", uri=True)
    raw = engine.raw_connection()
    try:
        s.backup(raw.driver_connection)
    finally:
        raw.close()
        s.close()
    engine.dispose()  # no pooled connection keeps anything from before
    # The guide files are opened per request, so swapping the file is enough.
    guide = 0
    for f in sorted((inc / "epg").glob("source-*.db")):
        (data / "epg").mkdir(exist_ok=True)
        tmp = data / "epg" / (f.name + ".tmp")
        shutil.copyfile(f, tmp)
        os.replace(tmp, data / "epg" / f.name)
        f.unlink()
        guide += 1
    if (inc / "primary.crt").exists():
        (data / "sync").mkdir(exist_ok=True)
        shutil.copyfile(inc / "primary.crt", data / "sync" / "primary.crt")
    (inc / "housetuner.db").unlink()
    st = _read_status()
    st["synced_at"] = int(time.time())
    if guide:
        st["guide_synced_at"] = st["synced_at"]
    status_path().write_text(json.dumps(st))
    print("Restored the main server's data" + (f" and {guide} guide file(s)" if guide else ""))


READY = "ready"  # written by standby-sync.sh once the copies are all in DATA_DIR/incoming


async def run(every_s: float = 10) -> None:
    """On the backup: load each new copy of the main server's data, unless TVs are using us."""
    from .streams.slots import slots

    inc = get_settings().data_dir / "incoming"
    while True:
        await asyncio.sleep(every_s)
        try:
            if (inc / READY).exists() and (inc / "housetuner.db").exists() and not slots.active():
                (inc / READY).unlink()
                await asyncio.to_thread(restore)
                log.info("Loaded the main server's data")
        except Exception:  # noqa: BLE001
            log.exception("Loading the main server's data failed")


def _read_status() -> dict:
    try:
        return json.loads(status_path().read_text())
    except (OSError, ValueError):
        return {}


def sync_status() -> dict:
    """When the backup last got a copy of the data (epoch seconds), for the admin page."""
    return _read_status()


def backup_status() -> dict | None:
    """On the main server: the backup's health (role, streams, synced_at), or None if not set up.

    {"up": False} when it doesn't answer. Only status is read, so its certificate isn't checked.
    """
    url = get_settings().standby_url.strip().rstrip("/")
    if not url:
        return None
    try:
        r = httpx.get(f"{url}/healthz", timeout=2.0, verify=False)
        r.raise_for_status()
        return {"up": True, "url": url, **r.json()}
    except (httpx.HTTPError, ValueError):
        return {"up": False, "url": url}




if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "snapshot":
        snapshot(with_guide="--guide" in sys.argv)
    else:
        sys.exit(__doc__)
