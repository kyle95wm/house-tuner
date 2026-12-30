"""Filling a finished recording's gaps from the provider's catch-up.

Once a recording is over, what's missing from it is asked for from the channel's archive (or
that of the same channel on another provider), cut into segments like the rest, and put in
its place. That's also how one asked for partway through a programme gets the programme's start
(Recording.from_start). The provider's clock may be a little out, so a join can repeat or miss a few
seconds. What can't be had stays listed as missing.

It needs a stream, like anything else, and is the least important user of one: it only
takes a free one, and slots.acquire() gives it to anyone else who wants it.

The recording's file is written anew with the parts in order, then swapped in while nobody
is playing a recording (players hold byte positions in it). Two files can't be swapped at
once, so recover() finishes a swap the server stopped in the middle of.

Recordings are moved to the NAS (nas.py) after this: Recording.filled says it's done with.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

import anyio
import httpx
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from .. import links
from ..db import session_scope
from ..lineup import source_ids_for
from ..models import Recording, SourceChannel
from ..useragents import user_agent_for
from . import reconcile, recorder, recplay, timeshift
from .catchup import CatchupError, catchup_url
from .hls_relay import is_hls_url
from .proxy import PTS_WRAP, TS, TsInspector, UpstreamFailed, hub
from .recorder import RecordingFile, Seg, find_gaps, index_path, read_index
from .slots import FILLING, Lease, SourceFull, slots

log = logging.getLogger("housetuner.fill")

CHECK_EVERY_S = 30.0
# After the recording ends: archives run a little behind.
SETTLE_S = 5 * 60
# Tries that go wrong, and how long between them. No stream free doesn't count as one...
TRIES = 3
RETRY_S = 10 * 60
# ...nor does one that got at least this much of what's missing.
GOOD_S = 60.0
# ...but it isn't waited for past this.
GIVE_UP_S = 12 * 3600
BLOCK = TS * 256
MAX_SEGMENT = 24 * 1024 * 1024


class CantFill(Exception):
    pass


class Taken(Exception):
    """Someone else needed the stream."""


@dataclass
class Plan:
    """A recording with parts missing, and where they might be had."""
    path: Path
    title: str
    segs: list[Seg]
    start: int
    end: float
    gaps: list[list[int]]
    channels: list[int]


_tries: dict[int, tuple[int, float]] = {}  # recording -> (how many went wrong, when to try next)
_busy: dict[str, asyncio.Task] = {}  # lease -> what's being fetched on it


def drop(should_drop) -> None:
    """Stop fetching on leases that have ended (the proxy calls this before it opens a
    channel, as recorder.drop)."""
    for lease_id, task in list(_busy.items()):
        if should_drop(lease_id):
            task.cancel()


# ---- cutting -------------------------------------------------------------------------------


class Cutter:
    """Cuts an archive's stream into segments, timed by the video's own clock from [at_ms]."""

    def __init__(self, at_ms: int):
        self.ts = TsInspector()
        self.at_ms = float(at_ms)
        self.rest = b""
        self.building: bytearray | None = None
        self.start_pts: int | None = None

    def feed(self, data: bytes) -> list[tuple[bytes, float, int]]:
        """More of the stream. Returns the segments it completes: (data, seconds, at_ms)."""
        self.rest += data
        out = []
        while len(self.rest) >= TS * 2:
            if self.rest[0] != 0x47 or self.rest[TS] != 0x47:
                n = next((i for i in range(1, len(self.rest) - TS) if self.rest[i] == 0x47 and self.rest[i + TS] == 0x47), None)
                if n is None:
                    self.rest = self.rest[-TS:]
                    break
                self.rest = self.rest[n:]
                continue
            n = min(BLOCK, len(self.rest) // TS * TS)
            block, self.rest = self.rest[:n], self.rest[n:]
            if (seg := self._block(block)) is not None:
                out.append(seg)
        return out

    def _block(self, data: bytes) -> tuple[bytes, float, int] | None:
        kf = self.ts.inspect(data)
        pts = self.ts.kf_pts
        if kf is None or pts is None:
            if self.building is not None:
                self.building += data
                if len(self.building) > MAX_SEGMENT:
                    raise CantFill("the archive's video can't be cut")
            return None
        done = None
        if self.building is not None:
            dur = ((pts - self.start_pts) % PTS_WRAP) / 90_000
            if 0 < dur < recorder.SEGMENT_S:
                self.building += data
                return None
            self.building += data[:kf]
            if 0 < dur < 60:  # else its clock jumped, and there's no telling how long it is
                done = bytes(self.building), dur, round(self.at_ms)
                self.at_ms += dur * 1000
        self.building, self.start_pts = bytearray(self.ts.header() + data[kf:]), pts
        return done


# ---- fetching ------------------------------------------------------------------------------


async def _fetch(lease: Lease, url: str, asked_ms: int, gap: list[int], out: RecordingFile) -> None:
    """The part of an archive's stream (which begins at [asked_ms]) that's in [gap]."""
    lo, hi = gap[0] * 1000, gap[1] * 1000
    cut = Cutter(asked_ms)
    headers = {"Accept-Encoding": "identity", **({"User-Agent": lease.user_agent} if lease.user_agent else {})}
    before = len(out.segs)
    async with hub.client_for(lease.via_vpn).stream("GET", url, headers=headers) as r:
        if r.status_code >= 400:
            raise CantFill(f"it said HTTP {r.status_code}")
        if "mpegurl" in r.headers.get("content-type", "").lower() or is_hls_url(str(r.url)):
            raise CantFill("its archive isn't a plain stream")
        async for chunk in r.aiter_bytes():
            for data, dur, at in cut.feed(chunk):
                middle = at + dur * 500
                if lo <= middle < hi:
                    await asyncio.to_thread(out.append, data, dur, at, len(out.segs) == before)
            if cut.at_ms >= hi:
                break
    if len(out.segs) == before:
        raise CantFill("it sent none of the missing part")


def _lease(channel_id: int, rec_id: int, title: str, gaps: list[list[int]]) -> tuple[Lease | None, list[tuple[str, int, list[int]]]]:
    """A free stream for the channel's archive (None: there isn't one now), and what to ask
    for: (address, when it begins in ms, gap). Raises CantFill. Blocks."""
    now = int(time.time())
    device_id = f"{FILLING}{rec_id}"
    with session_scope() as s:
        ch = s.scalar(select(SourceChannel).where(SourceChannel.id == channel_id).options(selectinload(SourceChannel.source)))
        if ch is None:
            raise CantFill("the channel is gone")
        src = ch.source
        ask = []
        for gap in gaps:
            begin = gap[0] // 60 * 60  # Xtream's archives go by the minute
            try:
                url = catchup_url(src, ch, begin, gap[1] + 60, now)
            except CatchupError as e:
                log.info("recording %s: %s: %s", rec_id, src.name, e)
                continue
            if not is_hls_url(url):
                ask.append((url, begin * 1000, gap))
        if not ask:
            raise CantFill("its archive can't be used")
        try:
            reconcile.check_up(src)
            reconcile.before_tune(s, src, device_id=device_id, channel_id=ch.id)
            lease, _ = slots.acquire(
                device_id=device_id, device_name=f"Filling gaps: {title}"[:100], priority=0,
                source_id=src.id, source_name=src.name, max_streams=src.max_streams,
                channel_id=ch.id, channel_name=ch.name, channel_number=ch.number,
                upstream_url=ask[0][0], user_agent=user_agent_for(s, src), via_vpn=src.vpn, catchup_title=title,
            )
        except (SourceFull, reconcile.ProviderDown):
            return None, []
        return lease, ask


def _rest(gap: list[int], segs: list[Seg]) -> list[int] | None:
    """What's left of [gap] once [segs] of it have come, in order: an archive's stream may end
    or break off early. None: all of it is there (to within a segment)."""
    if not segs:
        return gap
    got = segs[-1].end_ms
    if gap[1] * 1000 - got <= max(recorder.GAP_S, recorder.SEGMENT_S) * 1000:
        return None
    return [-(-got // 1000), gap[1]]


async def _from(channel_id: int, rec_id: int, title: str, gaps: list[list[int]], out: RecordingFile) -> list[list[int]] | None:
    """Fetch what [channel_id]'s archive has of [gaps] into [out]. Returns what's still
    missing, or None when there was no stream for it."""
    lease, ask = await anyio.to_thread.run_sync(_lease, channel_id, rec_id, title, gaps)
    if lease is None:
        return None
    device_id = lease.device_id
    left = list(gaps)
    try:
        # As for any catch-up (api/streams.py): the hub doesn't count this connection.
        hub.drop_viewers(lambda lid: not slots.is_active(lid), "ended")
        others = sum(1 for x in slots.active(lease.source_id) if (x.catchup_title or not x.upstream_url) and x.id != lease.id)
        hub.make_room(lease.source_id, slots.capacity(lease.source_id, lease.max_streams) - others, keep=None)
        for url, asked_ms, gap in ask:
            before = len(out.segs)
            task = _busy[lease.id] = asyncio.create_task(_fetch(lease, url, asked_ms, gap, out))
            try:
                while not task.done():
                    await asyncio.wait({task}, timeout=recorder.TICK_S)
                    if slots.is_active(lease.id):
                        slots.heartbeat(lease.id, device_id)
                    else:
                        task.cancel()
                task.result()
            except asyncio.CancelledError:
                if slots.is_active(lease.id):
                    raise  # the server is stopping
                raise Taken from None
            except (CantFill, UpstreamFailed, httpx.HTTPError) as e:
                log.info("recording %s: %s's catch-up: %s", rec_id, lease.source_name, e or type(e).__name__)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                _busy.pop(lease.id, None)
            i = left.index(gap)
            rest = _rest(gap, out.segs[before:])
            left[i:i + 1] = [rest] if rest else []
    finally:
        if slots.is_active(lease.id):
            slots.release(lease.id, device_id)
        else:
            slots.heartbeat(lease.id, device_id)  # it has let go: whoever took it can start
    return left


# ---- putting it in -------------------------------------------------------------------------


def _new(path: Path) -> tuple[Path, Path]:
    return path.with_suffix(".ts.new"), path.with_suffix(".index.new")


def merge(path: Path, segs: list[Seg], extra: RecordingFile) -> list[Seg]:
    """Write the recording anew beside itself, with [extra]'s segments in their places.
    Blocks. swap() then puts it in place."""
    parts = sorted([(x.at_ms, 0, x) for x in segs] + [(x.at_ms, 1, x) for x in extra.segs], key=lambda p: p[:2])
    new_ts, new_index = _new(path)
    out: list[Seg] = []
    at, last = 0, 0
    with path.open("rb") as a, extra.path.open("rb") as b, new_ts.open("wb") as f:
        for i, (_, which, x) in enumerate(parts):
            src = b if which else a
            src.seek(x.offset)
            data = src.read(x.size)
            if len(data) != x.size:
                raise OSError(f"{path.name} is shorter than its index says")
            f.write(data)
            joins = bool(i) and which != parts[i - 1][1]  # timestamps start over
            out.append(replace(x, offset=at, at_ms=max(x.at_ms, last) if which else x.at_ms,
                               discontinuity=bool(i) and (x.discontinuity or joins)))
            at, last = at + x.size, out[-1].end_ms
        f.flush()
        os.fsync(f.fileno())
    written = RecordingFile(path)
    written.index = new_index
    written.write_index(out)
    return out


def swap(path: Path) -> None:
    """Put the new file in place (the index last: see recover())."""
    new_ts, new_index = _new(path)
    os.replace(new_ts, path)
    os.replace(new_index, index_path(path))


def recover(root: Path) -> None:
    """After a restart: finish a swap that was under way, and clear away anything half made."""
    for new_index in root.glob("*.index.new"):
        path = root / (new_index.name.removesuffix(".index.new") + ".ts")
        if not _new(path)[0].exists() and path.exists():
            os.replace(new_index, index_path(path))
    for pattern in ("*.index.new", "*.ts.new", "*.fill", "*.fill-index"):
        for f in root.glob(pattern):
            f.unlink(missing_ok=True)


# ---- the manager ---------------------------------------------------------------------------


def _save(rec_id: int, **values) -> bool:
    with session_scope() as s:
        row = s.get(Recording, rec_id)
        if row is None:
            return False
        for k, v in values.items():
            setattr(row, k, v)
    return True


def _waiting() -> list[int]:
    now = time.time()
    with session_scope() as s:
        rows = s.scalars(select(Recording).where(
            Recording.state == "done", Recording.file != "", Recording.filled.is_(False), Recording.on_nas.is_(False),
        ).order_by(Recording.end)).all()
        out = []
        for r in rows:
            if not r.gaps or r.end < now - GIVE_UP_S:
                r.filled = True
            elif r.end + SETTLE_S <= now and _tries.get(r.id, (0, 0.0))[1] <= time.monotonic():
                out.append(r.id)
        return out


def _archives(s, ch: SourceChannel | None, user_id: int | None) -> list[SourceChannel]:
    """The channel, and the same one on other providers, where they keep past programmes."""
    if ch is None:
        return []
    every = [ch] if ch.source.enabled else []
    every += [c for c, _ in links.linked(s, ch, sources=source_ids_for(s, user_id))]
    return [c for c in every if c.catchup_days > 0]


def can_have(s, ch: SourceChannel, user_id: int | None, start: int, end: int) -> bool:
    """Whether some provider's archive should have [start, end) of the channel, in a form that
    can be put in a recording."""
    for c in _archives(s, ch, user_id):
        try:
            if not is_hls_url(catchup_url(c.source, c, start, end, int(time.time()))):
                return True
        except CatchupError:
            pass
    return False


def _plan(root: Path, rec_id: int) -> Plan | None:
    """What to look for, and where; None if there's nothing to do (which is then noted)."""
    with session_scope() as s:
        r = s.get(Recording, rec_id)
        if r is None:
            return None
        path = root / r.file
        segs = read_index(path)
        if not segs:
            r.filled = True  # its file has been removed
            return None
        # As far as it was meant to have got: its last gap may be its end.
        end = max([segs[-1].end_ms / 1000] + [g[1] for g in r.gaps])
        gaps = find_gaps(segs, r.start, end)
        ch = s.scalar(select(SourceChannel).where(SourceChannel.id == r.channel_id).options(selectinload(SourceChannel.source)))
        channels = [c.id for c in _archives(s, ch, r.user_id)]
        if not gaps or not channels:
            r.gaps, r.filled = gaps, True
            return None
        return Plan(path, r.title or r.channel_name, segs, r.start, end, gaps, channels)


async def _fill(root: Path, rec_id: int) -> None:
    plan = await asyncio.to_thread(_plan, root, rec_id)
    if plan is None:
        return
    free = await asyncio.to_thread(timeshift._free_bytes, root)
    if free - plan.path.stat().st_size * 1.1 < recorder.min_free():
        _tries[rec_id] = (_tries.get(rec_id, (0, 0.0))[0], time.monotonic() + RETRY_S)
        return  # it's written out anew: no room for that
    extra = RecordingFile(plan.path.with_suffix(".fill"))
    extra.index = plan.path.with_suffix(".fill-index")
    left, waiting = plan.gaps, False
    try:
        for channel_id in plan.channels:
            try:
                rest = await _from(channel_id, rec_id, plan.title, left, extra)
            except CantFill as e:
                log.info("recording %s: %s", rec_id, e)
                continue
            except Taken:
                waiting = True
                break
            if rest is None:
                waiting = True
                continue
            left = rest
            if not left:
                break
        # One that got a good part of it before it broke off didn't go wrong: the rest is next.
        some = sum(x.duration for x in extra.segs) >= GOOD_S
        wrong = _tries.get(rec_id, (0, 0.0))[0] + (1 if left and not waiting and not some else 0)
        over = not left or wrong >= TRIES
        values: dict = {"filled": over}
        if extra.segs:
            merged = await asyncio.to_thread(merge, plan.path, plan.segs, extra)
            while recplay.watching():
                await asyncio.sleep(recorder.TICK_S)
            gaps = find_gaps(merged, plan.start, plan.end)
            values.update(gaps=gaps, seconds=int(sum(x.duration for x in merged)), size=merged[-1].offset + merged[-1].size)
            await asyncio.to_thread(swap, plan.path)
            log.info("recording %s (%s): filled %d s from catch-up, %d s still missing", rec_id, plan.title,
                     sum(x.duration for x in extra.segs), sum(b - a for a, b in gaps))
        if not await asyncio.to_thread(_save, rec_id, **values):  # deleted meanwhile
            plan.path.unlink(missing_ok=True)
            index_path(plan.path).unlink(missing_ok=True)
        if over:
            _tries.pop(rec_id, None)
        else:
            _tries[rec_id] = (wrong, time.monotonic() + (CHECK_EVERY_S * 2 if waiting else RETRY_S))
    finally:
        for f in (extra.path, extra.index, *_new(plan.path)):
            with suppress(OSError):
                f.unlink(missing_ok=True)


async def check(root: Path) -> None:
    for rec_id in await asyncio.to_thread(_waiting):
        try:
            await _fill(root, rec_id)
        except Exception:  # noqa: BLE001 - the recording itself is as it was
            log.exception("recording %s: filling its gaps failed", rec_id)
            n = _tries.get(rec_id, (0, 0.0))[0] + 1
            _tries[rec_id] = (n, time.monotonic() + RETRY_S)
            if n >= TRIES:
                await asyncio.to_thread(_save, rec_id, filled=True)


async def run() -> None:
    root = recorder.folder()
    if root is None:
        return
    if root.is_dir():
        await asyncio.to_thread(recover, root)
    while True:
        try:
            await check(root)
        except Exception:  # noqa: BLE001 - keep going
            log.exception("looking for gaps to fill failed")
        await asyncio.sleep(CHECK_EVERY_S)
