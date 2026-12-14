"""Provider reconciliation: what does the provider itself say is connected?

Xtream providers report `active_cons` (connections now) and `max_connections` (the plan's
limit). Anything beyond our own connections is *external*: a phone app, another device,
someone else sharing the login. Free slots shrink to match, so a TV gets the "in use"
prompt instead of a stream the provider would refuse.

Checked about as often as an ordinary player app would, and mostly when it can change
something:
- just before a TV takes the last free stream (if the last check is over FRESH_S old), so
  it gets the "in use" prompt rather than a stream the provider would refuse;
- while we're playing: every EXTERNAL_EVERY_S while something outside House Tuner is using
  the account (to see it go), every ACTIVE_EVERY_S otherwise;
- while we aren't: every ACTIVE_EVERY_S while something outside is on, IDLE_EVERY_S
  otherwise (the admin page's account status and expiry);
- straight after the provider refuses a stream;
- every DOWN_EVERY_S while the provider is down (see below).
A provider is *down* when its account check fails and none of our streams from it are
working: tunes then fail straight away (or play the same channel from another provider)
instead of waiting for the provider each time. The first check that works, or a stream
that starts, brings it back.
Providers are slow to notice a closed connection, so an external count only counts once
two checks agree; a new one is checked again CONFIRM_S later. Every check uses the
source's own user agent, like its playlists, guides and streams. M3U sources have no such
API: their limit is the admin's setting alone.
"""

from __future__ import annotations

import asyncio
import logging
import time

import anyio
from sqlalchemy import select

from ..db import session_scope
from ..models import Source
from ..sources.refresh import RefreshError, _client
from ..sources.xtream import XtreamClient, XtreamError
from ..useragents import user_agent_for
from .proxy import hub
from .slots import slots

log = logging.getLogger("housetuner.reconcile")

ACTIVE_EVERY_S = 600
EXTERNAL_EVERY_S = 90
IDLE_EVERY_S = 3600
CONFIRM_S = 30
FRESH_S = 60
BEFORE_TUNE_TIMEOUT_S = 2.0
TICK_S = 2
DOWN_EVERY_S = 60

_last_poll: dict[int, float] = {}
_last_external: dict[int, int] = {}
_confirm_at: dict[int, float] = {}
_urgent: set[int] = set()
_background: set[asyncio.Task] = set()
down: dict[int, dict] = {}  # source id -> {"since": epoch s, "why": the check's error}


class ProviderDown(Exception):
    def __init__(self, source_name: str):
        super().__init__(f"{source_name} isn't working right now")
        self.source = source_name


def check_up(src: Source) -> None:
    """Call before tuning: raises ProviderDown when the provider is down."""
    if src.id in down:
        raise ProviderDown(src.name)


def mark_down(source_id: int, why: str) -> None:
    if any(up.got_data for k, up in list(hub.upstreams.items()) if k[0] == source_id):
        return  # a stream from it is playing: its account check is what's broken
    if source_id not in down:
        log.warning("source %s is down: %s", source_id, why)
        down[source_id] = {"since": int(time.time()), "why": why}


def mark_up(source_id: int) -> None:
    if down.pop(source_id, None) is not None:
        log.info("source %s is working again", source_id)


def poll_soon(source_id: int) -> None:
    _urgent.add(source_id)


def _as_dict(s, r: Source) -> dict:
    return {"id": r.id, "url": r.url, "username": r.username, "password": r.password, "mode": r.mode,
            "via_vpn": r.vpn, "user_agent": user_agent_for(s, r)}


def _xtream_sources() -> list[dict]:
    with session_scope() as s:
        rows = s.scalars(select(Source).where(Source.enabled.is_(True), Source.type == "xtream")).all()
        return [_as_dict(s, r) for r in rows]


def _save(source_id: int, info: dict) -> None:
    with session_scope() as s:
        src = s.get(Source, source_id)
        if src is not None:
            src.account_info = {**(src.account_info or {}), **info, "checked_at": int(time.time())}


def ours(source_id: int, proxied: bool) -> int:
    """Connections we have open to this provider right now."""
    if proxied:
        # The hub holds the live channels; a catch-up has its own connection, through
        # the server or opened by the TV itself, that the hub doesn't hold.
        return hub.open_count(source_id) + sum(1 for x in slots.active(source_id) if x.catchup_title or not x.upstream_url)
    return slots.connections(slots.active(source_id))


def apply(source_id: int, active_cons: int, max_connections: int, our_count: int) -> int:
    """Update the slot manager from one poll. Returns the external count now in force."""
    slots.provider_max[source_id] = max_connections
    seen = max(0, active_cons - our_count)
    prev = _last_external.get(source_id, 0)
    _last_external[source_id] = seen
    # Only trust it when two polls in a row agree something else is connected.
    slots.external[source_id] = min(seen, prev)
    if seen > slots.external[source_id]:
        _confirm_at[source_id] = time.monotonic() + CONFIRM_S  # check again soon, not in 10 min
    else:
        _confirm_at.pop(source_id, None)
    return slots.external[source_id]


async def poll(src: dict, save_later: bool = False) -> None:
    """[save_later]: called from inside a tune, whose own database transaction is still
    open: store the account info in the background, once the tune has finished, instead of
    waiting (up to SQLite's 5 s) for that transaction."""
    proxied = src["mode"] == "proxy"
    async with _client(src["user_agent"], src["via_vpn"]) as client:
        info = await XtreamClient(src["url"], src["username"], src["password"], client).account_info()
    mark_up(src["id"])
    ext = apply(src["id"], info["active_cons"], info["max_connections"], ours(src["id"], proxied))
    keep = {k: info[k] for k in ("active_cons", "max_connections", "status")}
    if save_later:
        task = asyncio.create_task(anyio.to_thread.run_sync(_save, src["id"], keep))
        _background.add(task)
        task.add_done_callback(_background.discard)
    else:
        await anyio.to_thread.run_sync(_save, src["id"], keep)
    if ext:
        log.info("source %s: %s connection(s) outside House Tuner", src["id"], ext)


def due_in(sid: int, busy: bool, now: float) -> float:
    """Seconds until this source's next scheduled check (0 or less: now)."""
    if sid in _urgent:
        return 0.0
    if sid in down:
        return _last_poll.get(sid, -1e9) + DOWN_EVERY_S - now
    confirm = _confirm_at.get(sid)
    if confirm is not None and now >= confirm:
        return 0.0
    if not busy:
        # Nothing of ours playing: the check before the next tune covers the moment it matters.
        every = ACTIVE_EVERY_S if slots.external.get(sid) else IDLE_EVERY_S
    else:
        every = EXTERNAL_EVERY_S if slots.external.get(sid) else ACTIVE_EVERY_S
    return _last_poll.get(sid, -1e9) + every - now


def before_tune(s, src: Source, *, device_id: str, channel_id: int) -> None:
    """Call from a tune (in a worker thread) before asking for a slot: when this TV is about
    to take the last free stream on an Xtream source and the last check is stale, check now,
    so a phone app found on the account gives the "in use" prompt, and one that has gone
    frees its stream. Never fails the tune: a slow or failed check is just skipped."""
    if src.type != "xtream" or not slots.takes_last(
        src.id, src.max_streams, device_id=device_id, channel_id=channel_id,
    ):
        return
    if time.monotonic() - _last_poll.get(src.id, -1e9) < FRESH_S:
        return
    info = _as_dict(s, src)
    _last_poll[src.id] = time.monotonic()

    async def check() -> None:
        with anyio.move_on_after(BEFORE_TUNE_TIMEOUT_S):
            await poll(info, save_later=True)

    try:
        anyio.from_thread.run(check)
    except (XtreamError, RefreshError) as e:
        log.warning("source %s: account check before tuning failed: %s", src.id, e)
        mark_down(src.id, str(e))
        check_up(src)
    except Exception:  # noqa: BLE001 - never block a channel change on this
        log.exception("source %s: account check before tuning failed", src.id)


async def run() -> None:
    hub.on_refused_hook = poll_soon
    hub.on_working_hook = mark_up
    while True:
        try:
            now = time.monotonic()
            for src in await anyio.to_thread.run_sync(_xtream_sources):
                sid = src["id"]
                busy = ours(sid, src["mode"] == "proxy") > 0
                if due_in(sid, busy, now) <= 0:
                    _urgent.discard(sid)
                    _confirm_at.pop(sid, None)
                    _last_poll[sid] = now
                    try:
                        await poll(src)
                    except (XtreamError, RefreshError) as e:
                        if sid not in down:
                            log.warning("source %s: account check failed: %s", sid, e)
                        mark_down(sid, str(e))
        except Exception:
            log.exception("reconcile loop error")
        await asyncio.sleep(TICK_S)
