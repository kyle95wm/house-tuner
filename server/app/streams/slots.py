"""Stream slots: who is using each provider's limited connections.

Each source allows `max_streams` connections at once (2 for most providers). Every TV
that plays something holds a *lease* on one of them, kept alive by a heartbeat every
HEARTBEAT_S seconds. A lease with no heartbeat for EXPIRE_AFTER_S is freed, so a TV
that loses power or network can't hold a slot forever.

When a source is full, a TV may take over a lease held by a TV of equal or lower
priority. The holder learns at its next heartbeat (410 "taken_over") and stops; the
taker's tune call waits for that before returning, so the provider never sees more
connections than it allows.

Leases live in memory: the server runs as one process, and they only matter while TVs
are watching. After a restart each TV's next heartbeat gets 404 and the TV re-tunes.
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field

HEARTBEAT_S = 10
EXPIRE_AFTER_S = 35
# Ended leases are remembered this long, so the TV learns why at its next heartbeat.
REMEMBER_ENDED_S = 600
# How long a takeover waits for the other TV to confirm it stopped.
TAKEOVER_WAIT_S = 12.0


# A browser's second picture (the web player's multi view) tunes as a viewer of its own,
# under the browser's id with this added, so its stream follows the same rules.
SECOND_PICTURE = "~2"


def owner_device(device_id: str) -> str:
    """The device a lease belongs to: a second picture's is its browser's."""
    return device_id.removesuffix(SECOND_PICTURE)


# A recording (recorder.py) holds a lease like a TV does, as "rec-<its id>".
RECORDING = "rec-"


# ...and so does filling a finished one's gaps from catch-up (fill.py), which gives its
# stream up to anyone.
FILLING = "rec-fill-"


def is_recording(device_id: str) -> bool:
    return device_id.startswith(RECORDING)


@dataclass
class Lease:
    id: str
    device_id: str
    device_name: str
    priority: int
    source_id: int
    source_name: str
    channel_id: int
    channel_name: str
    channel_number: int
    started: float  # wall clock, for display
    last_beat: float  # monotonic
    ended_reason: str | None = None  # taken_over | stopped | expired | replaced | released | handed_off
    ended_by: str = ""
    ended_message: str = ""  # optional note from the admin page, shown on the TV
    ended_at: float = 0.0
    acknowledged: bool = False  # the TV has been told it ended
    ack_event: threading.Event = field(default_factory=threading.Event, repr=False)
    upstream_url: str = field(default="", repr=False)  # contains the provider login
    user_agent: str = ""
    max_streams: int = 2
    via_vpn: int = 0  # 0 direct, else the VPN slot
    # A past programme (catch-up) and what it's called.
    catchup_title: str = ""
    # For viewing stats: the channel the TV asked for when this one is a fallback from
    # another provider (that provider's name in [fallback_from]), and whose stream it took.
    fallback_from: str = ""
    asked_channel_id: int = 0
    asked_channel_name: str = ""
    took_over: str = ""
    # Send to TV: the TV this stream is being handed to (it may take it whatever its priority).
    handed_to: str = ""


    def public(self, viewer_priority: int | None = None) -> dict:
        d = {
            "lease_id": self.id,
            "device": self.device_name,
            "channel": self.channel_name,
            "channel_number": self.channel_number,
            "since": int(self.started),
        }
        if viewer_priority is not None:
            d["can_take_over"] = viewer_priority >= self.priority
        return d


class SourceFull(Exception):
    def __init__(self, in_use: list[Lease]):
        super().__init__("source full")
        self.in_use = in_use


class TakeoverRefused(Exception):
    pass


class SlotManager:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self._active: dict[str, Lease] = {}
        self._ended: dict[str, Lease] = {}
        # From provider reconciliation (Xtream active_cons): connections the provider sees
        # that aren't ours, and the provider's own limit.
        self.external: dict[int, int] = {}
        self.provider_max: dict[int, int] = {}
        # Viewing stats waiting to be written (stats.py): finished streams, and times a TV
        # found a provider full.
        self.finished: list[dict] = []
        self.full_events: list[dict] = []
        # When someone last pressed Stop on each device's stream (see stopped_within).
        self._stopped_at: dict[str, float] = {}

    def reset(self) -> None:
        with self._lock:
            self._active.clear()
            self._ended.clear()
            self.external.clear()
            self.provider_max.clear()
            self.finished.clear()
            self.full_events.clear()
            self._stopped_at.clear()

    def capacity(self, source_id: int, max_streams: int) -> int:
        """Connections House Tuner may use now: the admin's limit, lowered by the provider's
        own limit and by connections something else (a phone app?) is using."""
        cap = max(1, max_streams)
        pm = self.provider_max.get(source_id, 0)
        if pm > 0:
            cap = min(cap, pm)
        return max(0, cap - self.external.get(source_id, 0))

    @staticmethod
    def connections(leases: list[Lease]) -> int:
        """Provider connections used by these leases: one each."""
        return len(leases)

    # ---- internal (call with the lock held) ----------------------------------

    def _end(self, lease: Lease, reason: str, by: str = "") -> None:
        lease.ended_reason = reason
        lease.ended_by = by
        lease.ended_at = self.clock()
        if self._active.pop(lease.id, None) is not None:
            # An expired TV stopped at its last heartbeat, not when we noticed.
            gone = max(0.0, lease.ended_at - lease.last_beat) if reason == "expired" else 0.0
            ended_wall = time.time() - gone
            self.finished.append({
                "device_id": owner_device(lease.device_id), "device_name": lease.device_name,
                "source_id": lease.source_id, "source_name": lease.source_name,
                "channel_id": lease.asked_channel_id or lease.channel_id,
                "channel_name": lease.asked_channel_name or lease.channel_name,
                "catchup": bool(lease.catchup_title), "fallback_from": lease.fallback_from,
                "took_over": lease.took_over, "ended_reason": reason,
                "started": lease.started, "ended": ended_wall,
            })
        self._ended[lease.id] = lease
        # A TV that ended its own lease (or switched channel) doesn't need telling.
        if reason in ("replaced", "released"):
            lease.acknowledged = True
            lease.ack_event.set()

    def _prune(self) -> None:
        now = self.clock()
        for lease in [x for x in self._active.values() if now - x.last_beat > EXPIRE_AFTER_S]:
            self._end(lease, "expired")
            lease.ack_event.set()  # nobody is listening any more
        for lid in [k for k, x in self._ended.items() if now - x.ended_at > REMEMBER_ENDED_S]:
            del self._ended[lid]

    def note_full(self, source_id: int, source_name: str, device_name: str) -> None:
        with self._lock:
            self.full_events.append({"source_id": source_id, "source_name": source_name,
                                     "device_name": device_name, "at": time.time()})

    def drain_stats(self) -> tuple[list[dict], list[dict]]:
        """Finished streams and full-provider events since the last call (stats.py)."""
        with self._lock:
            self._prune()
            done, full = self.finished, self.full_events
            self.finished, self.full_events = [], []
            return done, full

    # ---- queries ---------------------------------------------------------------

    def active(self, source_id: int | None = None) -> list[Lease]:
        with self._lock:
            self._prune()
            leases = [x for x in self._active.values() if source_id is None or x.source_id == source_id]
        return sorted(leases, key=lambda x: x.started)

    def for_device(self, device_id: str) -> Lease | None:
        return next((x for x in self.active() if x.device_id == device_id), None)

    # ---- tuning ------------------------------------------------------------------

    def takes_last(self, source_id: int, max_streams: int, *, device_id: str, channel_id: int) -> bool:
        """Would this TV's tune use the last free connection (or find none)? Counted as
        acquire() counts: its own stream frees up."""
        with self._lock:
            self._prune()
            in_use = [x for x in self._active.values() if x.source_id == source_id and x.device_id != device_id]
            return self.connections(in_use) + 1 >= self.capacity(source_id, max_streams)

    def can_switch(self, source_id: int, max_streams: int, device_id: str) -> bool:
        """Could this TV change to any channel on this provider now? Counted as acquire()
        counts: its own stream frees up."""
        with self._lock:
            self._prune()
            in_use = [x for x in self._active.values() if x.source_id == source_id and x.device_id != device_id]
            return self.connections(in_use) < self.capacity(source_id, max_streams)

    def acquire(
        self,
        *,
        device_id: str,
        device_name: str,
        priority: int,
        source_id: int,
        source_name: str,
        max_streams: int,
        channel_id: int,
        channel_name: str,
        channel_number: int,
        takeover_lease_id: str | None = None,
        upstream_url: str = "",
        user_agent: str = "",
        via_vpn: int = 0,
        catchup_title: str = "",
    ) -> tuple[Lease, Lease | None]:
        """Grant a lease, or raise SourceFull / TakeoverRefused.

        Returns (new lease, lease taken over or None). A TV holds at most one lease:
        its own stream on the same provider counts as free, so changing channel on a
        full plan always works; its old lease ends only once the new one is granted.
        """
        with self._lock:
            self._prune()
            mine = [x for x in self._active.values() if x.device_id == device_id]
            # This TV's own stream on the same provider frees up when it switches.
            in_use = [x for x in self._active.values() if x.source_id == source_id and x.device_id != device_id]
            cap = self.capacity(source_id, max_streams)
            victim = None
            if not takeover_lease_id and self.connections(in_use) >= cap:
                filling = next((x for x in in_use if x.device_id.startswith(FILLING)), None)
                if filling is not None and self.connections([x for x in in_use if x is not filling]) < cap:
                    takeover_lease_id = filling.id  # nobody needs to be asked about that
            if self.connections(in_use) >= cap:
                if not takeover_lease_id:
                    raise SourceFull(sorted(in_use, key=lambda x: x.started))
                victim = self._active.get(takeover_lease_id)
                # A TV can't take over its own stream: that one frees up anyway (counted
                # above), and "taking" it would let the TV past the limit.
                if victim is None or victim.source_id != source_id or victim.device_id == device_id:
                    # It ended meanwhile; if that freed a slot, just carry on.
                    if self.connections(in_use) >= cap:
                        raise SourceFull(sorted(in_use, key=lambda x: x.started))
                    victim = None
                else:
                    if priority < victim.priority and victim.handed_to != device_id:
                        raise TakeoverRefused(victim.device_name)
                    self._end(victim, "handed_off" if victim.handed_to == device_id else "taken_over", by=device_name)

            # Granted: only now let go of what this TV was watching. If the request had
            # failed, the TV would still be playing its old channel on its old lease.
            for old in mine:
                self._end(old, "replaced")
            # Send to TV: the stream it was handed ends now that the TV has its own.
            handed = self._active.get(takeover_lease_id) if takeover_lease_id else None
            if handed is not None and handed.handed_to == device_id and not handed.ended_reason:
                self._end(handed, "handed_off", by=device_name)

            now = self.clock()
            lease = Lease(
                id=secrets.token_urlsafe(12),
                device_id=device_id,
                device_name=device_name,
                priority=priority,
                source_id=source_id,
                source_name=source_name,
                channel_id=channel_id,
                channel_name=channel_name,
                channel_number=channel_number,
                started=time.time(),
                last_beat=now,
                upstream_url=upstream_url,
                user_agent=user_agent,
                max_streams=max_streams,
                via_vpn=via_vpn,
                catchup_title=catchup_title,
            )
            self._active[lease.id] = lease
            return lease, victim

    def wait_until_stopped(self, lease: Lease, timeout: float | None = None) -> bool:
        """Block until the TV that held [lease] has been told it ended (or it expires)."""
        return lease.ack_event.wait(TAKEOVER_WAIT_S if timeout is None else timeout)

    def holder_for(self, lease_id: str, device_id: str) -> str:
        """The id [lease_id] is held under when it's [device_id]'s second picture; else [device_id].
        (Lookups by lease then find the device's own pictures, and nobody else's.)"""
        second = device_id + SECOND_PICTURE
        with self._lock:
            lease = self._active.get(lease_id) or self._ended.get(lease_id)
        return second if lease is not None and lease.device_id == second else device_id

    def get_active(self, lease_id: str, device_id: str | None = None) -> Lease | None:
        with self._lock:
            lease = self._active.get(lease_id)
        if lease is None or (device_id is not None and lease.device_id != device_id):
            return None
        return lease

    def get(self, lease_id: str, device_id: str) -> Lease | None:
        """[device_id]'s lease, still running or recently ended."""
        with self._lock:
            lease = self._active.get(lease_id) or self._ended.get(lease_id)
        return lease if lease is not None and lease.device_id == device_id else None

    def is_active(self, lease_id: str) -> bool:
        return lease_id in self._active  # a dict lookup; fine without the lock

    def heartbeat(self, lease_id: str, device_id: str) -> Lease | None:
        """Keep a lease alive. Returns the lease (check ended_reason), or None if unknown."""
        with self._lock:
            self._prune()
            lease = self._active.get(lease_id)
            if lease is not None and lease.device_id == device_id:
                lease.last_beat = self.clock()
                return lease
            ended = self._ended.get(lease_id)
            if ended is not None and ended.device_id == device_id:
                ended.acknowledged = True
                ended.ack_event.set()
                return ended
            return None

    def release(self, lease_id: str, device_id: str) -> None:
        with self._lock:
            lease = self._active.get(lease_id)
            if lease is not None and lease.device_id == device_id:
                self._end(lease, "released")
            ended = self._ended.get(lease_id)
            if ended is not None and ended.device_id == device_id:
                ended.acknowledged = True
                ended.ack_event.set()

    def stop(self, lease_id: str, by: str = "the admin page", message: str = "") -> bool:
        """End a lease from the admin page. The TV stops at its next heartbeat and shows [message]."""
        with self._lock:
            lease = self._active.get(lease_id)
            if lease is None:
                return False
            lease.ended_message = message.strip()[:120]
            self._end(lease, "stopped", by=by)
            self._stopped_at[owner_device(lease.device_id)] = self.clock()
            return True

    def taken_over_within(self, device_id: str, seconds: float) -> bool:
        """Whether this device's last stream was taken over in the last [seconds]."""
        with self._lock:
            mine = [x for x in self._ended.values() if x.device_id == device_id]
            last = max(mine, key=lambda x: x.ended_at, default=None)
            return (last is not None and last.ended_reason == "taken_over"
                    and self.clock() - last.ended_at < seconds)

    def stopped_within(self, device_id: str, seconds: float) -> bool:
        """Whether Stop was pressed on this device's stream in the last [seconds]."""
        with self._lock:
            at = self._stopped_at.get(device_id)
            return at is not None and self.clock() - at < seconds

    def end_device(self, device_id: str, reason: str = "stopped") -> None:
        """End every lease of a TV (revoked or deleted)."""
        with self._lock:
            for lease in [x for x in self._active.values() if owner_device(x.device_id) == device_id]:
                self._end(lease, reason, by="the admin page")


slots = SlotManager()
