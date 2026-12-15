"""Channels that didn't play lately, so the sports hub tries other channels showing a game
first. Fed by the proxy (a channel that never sent anything) and by the TVs and browsers
(a channel that didn't start, or that played after all). In memory: a restart forgets them."""
from __future__ import annotations

import threading
import time

DOWN_FOR_S = 3600  # after this long, a channel gets another chance
_MAX = 5000

_down: dict[int, float] = {}
_lock = threading.Lock()


class ChannelDown(Exception):
    """Raised at tune time: the channel failed lately, and a linked one may work."""


def failed(channel_id: int, now: float | None = None) -> None:
    with _lock:
        if len(_down) < _MAX or channel_id in _down:
            _down[channel_id] = time.time() if now is None else now


def working(channel_id: int) -> None:
    with _lock:
        _down.pop(channel_id, None)


def down(now: float | None = None) -> set[int]:
    """The channels that failed within the last hour."""
    now = time.time() if now is None else now
    with _lock:
        for cid in [c for c, t in _down.items() if now - t >= DOWN_FOR_S]:
            del _down[cid]
        return set(_down)


def avoid(channel_id: int, alternatives: list[int], live: bool = True) -> set[int] | None:
    """For a tune: the failed channels to skip, when [channel_id] is one of them and one of
    its [alternatives] (the same channel on other providers) isn't. Else None: play it."""
    if not live:
        return None
    gone = down()
    if channel_id in gone and any(a not in gone for a in alternatives):
        return gone
    return None


def forget() -> None:
    with _lock:
        _down.clear()
