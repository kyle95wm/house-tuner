"""What each TV reports about its own playback: player errors and their causes, restarts,
re-tunes and why, stalls. The admin page lists the latest per TV, so a hiccup
on any TV can be explained without plugging into it."""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass

log = logging.getLogger("gtv.tv")

KEEP = 40        # events kept per TV
MAX_TEXT = 300
# The app numbers its events from its clock at start-up, so they normally only go up. A seq
# this far below the last one isn't a resend (a TV resends at most 50) but the TV starting
# again with its clock set back (it had been wrong, ahead): its numbering starts afresh.
RESTART_GAP = 10_000


@dataclass(frozen=True)
class TvEvent:
    at: float  # when it happened, by the server's clock (epoch seconds)
    text: str


def _clean(text: str) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:MAX_TEXT]


class TvEvents:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: dict[str, deque[TvEvent]] = {}
        self._last_seq: dict[str, int] = {}

    def reset(self) -> None:
        with self._lock:
            self._events.clear()
            self._last_seq.clear()

    def add(self, device_id: str, device_name: str, items: list[tuple[int, int | None, str]], skew_ms: int | None) -> int:
        """Record [items] (seq, the TV's clock in ms, text). A TV resends what it isn't sure
        arrived, so anything at or below the last seq seen is a repeat, unless it's far below
        (RESTART_GAP: the TV restarted its numbering). Returns how many were new."""
        now = time.time()
        added = 0
        with self._lock:
            last = self._last_seq.get(device_id, -1)
            box = self._events.setdefault(device_id, deque(maxlen=KEEP))
            for seq, t_ms, text in sorted(items, key=lambda i: i[0]):
                if seq < last - RESTART_GAP:
                    last = seq - 1
                if seq <= last:
                    continue
                last = seq
                text = _clean(text)
                if not text:
                    continue
                at = (t_ms - (skew_ms or 0)) / 1000 if t_ms else now
                at = min(now, max(now - 86_400, at))  # a TV clock far off: keep it sensible
                box.append(TvEvent(at, text))
                added += 1
                log.info("%s: %s", device_name, text)
            self._last_seq[device_id] = last
        return added

    def recent(self, device_id: str, n: int = 12) -> list[TvEvent]:
        """Newest first."""
        with self._lock:
            return sorted(self._events.get(device_id, ()), key=lambda e: e.at, reverse=True)[:n]


tv_events = TvEvents()
