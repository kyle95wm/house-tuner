"""Send to TV: TVs with House Tuner open keep a "listen" request open to the server, and
/watch can hand them something to play.

A TV's listen request waits up to LISTEN_WAIT_S for a command, then the TV asks again at
once, so a TV counts as listening while a request is open or one ended moments ago. A
command waits up to COMMAND_TTL_S for the TV to pick it up.

Everything here runs on the server's one event loop (both ports share it).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

LISTEN_WAIT_S = 25
LISTENING_GRACE_S = 10
COMMAND_TTL_S = 20


@dataclass
class _Tv:
    open: int = 0
    last_seen: float = 0.0
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    command: dict | None = None
    command_at: float = 0.0


_tvs: dict[str, _Tv] = {}


def _clock() -> float:
    return time.monotonic()


def listening() -> set[str]:
    """Device ids of the TVs that can be sent to now."""
    now = _clock()
    return {d for d, t in _tvs.items() if t.open > 0 or now - t.last_seen < LISTENING_GRACE_S}


def is_listening(device_id: str) -> bool:
    return device_id in listening()


def send(device_id: str, command: dict) -> bool:
    """Queue [command] for the TV; False if it isn't listening."""
    if not is_listening(device_id):
        return False
    tv = _tvs[device_id]
    tv.command, tv.command_at = command, _clock()
    tv.wake.set()
    return True


def cancel(device_id: str, lease_id: str) -> None:
    """Withdraw a command about [lease_id] that the TV hasn't picked up."""
    tv = _tvs.get(device_id)
    if tv is not None and tv.command and tv.command.get("takeover_lease_id") == lease_id:
        tv.command = None


async def listen(device_id: str, wait_s: float = LISTEN_WAIT_S) -> dict | None:
    """Wait for a command for this TV; None when there isn't one in [wait_s]."""
    tv = _tvs.setdefault(device_id, _Tv())
    tv.open += 1
    tv.last_seen = _clock()
    try:
        if tv.command is None:
            tv.wake.clear()
            try:
                await asyncio.wait_for(tv.wake.wait(), wait_s)
            except asyncio.TimeoutError:
                pass
        cmd, tv.command = tv.command, None
        if cmd is not None and _clock() - tv.command_at > COMMAND_TTL_S:
            cmd = None
        return cmd
    finally:
        tv.open -= 1
        tv.last_seen = _clock()


def forget(device_id: str) -> None:
    """A removed TV: drop it (its open request still ends normally)."""
    tv = _tvs.pop(device_id, None)
    if tv is not None:
        tv.wake.set()
