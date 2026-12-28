"""Restart this server from the admin page (Settings).

The process shuts down cleanly (stats flushed, like any stop) and exits; Docker's
`restart: unless-stopped` starts it again a few seconds later. The same code runs on the
main server and the backup, so each admin page restarts its own server.

"When nobody is watching" waits, like deploy/deploy-server.sh, until no TV or browser is
playing anything (and nothing is recording, or about to), and gives up after MAX_WAIT_S without restarting.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Callable

from .streams import recorder, recplay
from .streams.slots import slots

log = logging.getLogger("housetuner.restart")

EXIT_CODE = 3  # anything Docker restarts on; not 0, so the logs show it was on purpose
CHECK_EVERY_S = 5.0
MAX_WAIT_S = 4 * 3600
GRACE_S = 1.0  # lets the page that asked for it load before the server stops

# Set by serve.py: tells both web servers to shut down. None when not running from serve.py.
stopper: Callable[[], None] | None = None
requested = False  # serve.py exits with EXIT_CODE once the servers have stopped

_task: asyncio.Task | None = None
_waiting_since: float | None = None
_gave_up_at: float | None = None
_going = False  # committed: the server stops within GRACE_S


def supported() -> bool:
    """Only in Docker, where something starts the server again. RESTART_SUPPORTED=1 for tests."""
    return os.environ.get("RESTART_SUPPORTED") == "1" or os.path.exists("/.dockerenv")


def playing() -> int:
    return len(slots.active()) + recorder.due_soon() + recplay.watching()


def status() -> dict:
    return {
        "waiting_since": _waiting_since,
        "gave_up_at": _gave_up_at,
        "restarting": _going,
    }


def restart_now() -> None:
    _start(when_idle=False)


def restart_when_idle() -> None:
    _start(when_idle=True)


def cancel() -> bool:
    """Stop waiting for viewers. False if nothing was waiting."""
    global _task, _waiting_since
    if _task is None or _task.done() or _going:
        return False
    _task.cancel()
    _task, _waiting_since = None, None
    log.info("Restart cancelled")
    return True


def reset() -> None:
    """For tests."""
    global _task, _waiting_since, _gave_up_at, requested, _going
    if _task is not None:
        _task.cancel()
    _task = _waiting_since = _gave_up_at = None
    requested = _going = False


def _start(when_idle: bool) -> None:
    global _task, _waiting_since, _gave_up_at, _going
    if _going:
        return
    if _task is not None and not _task.done():
        _task.cancel()
    _gave_up_at = None
    _going = not when_idle
    _waiting_since = time.time() if when_idle else None
    _task = asyncio.get_running_loop().create_task(_run(when_idle))


async def _run(when_idle: bool) -> None:
    global _waiting_since, _gave_up_at, _going
    if when_idle:
        while (n := playing()) > 0:
            if time.time() - (_waiting_since or 0) >= MAX_WAIT_S:
                log.warning("Restart: still %d stream(s) playing after %d hours, not restarting", n, MAX_WAIT_S // 3600)
                _waiting_since, _gave_up_at = None, time.time()
                return
            await asyncio.sleep(CHECK_EVERY_S)
        _waiting_since, _going = None, True
    await asyncio.sleep(GRACE_S)
    _stop()


def _stop() -> None:
    global requested
    requested = True
    log.info("Restarting (asked for on the admin page)")
    if stopper is not None:
        stopper()
