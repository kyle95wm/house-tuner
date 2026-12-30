"""Recordings: the server records a channel to a file, from a start time to an end time.

A recording is a job with an end time. Losing the stream leaves a gap in it; only the end
time, a person, or a full disk stops it. When the video stops coming:

1. It reconnects, for as long as it takes (the proxy tries a few times by itself first; when
   that gives up, this opens the channel again, waiting at most RETRY_MAX_S between tries).
2. After SILENT_S without any video, or once it keeps dropping (the proxy gave up on it), it
   moves to the same channel on another provider that has a stream free (links.py), and
   stays there while that works.
3. What's still missing is kept with the recording (Recording.gaps).

It holds a lease like a TV does (slots.py), so it counts towards the provider's limit and
shows on the admin page. It never takes a stream from anyone. A TV may take the
recording's stream over: it then carries on from another provider if one is free, else it
ends there and keeps what it has.

The provider connection is the proxy's (proxy.Upstream, or hls_relay.HlsRelay for HLS), the
same way a pause buffer uses it (timeshift.py).

Files, in RECORDINGS_DIR: "<title> - <channel> - <date time> [<id>].ts", the segments one
after another (plain MPEG-TS, which any player opens), and the same name with .index: a line
of JSON per segment saying where it is, how long and from when. The index makes it an HLS
playlist (playlist()), which copes with gaps and a change of provider, and lets a recording
carry on after the server restarts: whatever isn't in the index is cut off first.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

import anyio
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .. import links, standby
from ..config import get_settings
from ..db import session_scope
from ..epg import store
from ..lineup import source_ids_for
from ..models import Recording, SourceChannel
from ..useragents import user_agent_for
from . import health, reconcile, timeshift
from .hls_relay import HlsRelay, RelayError, is_hls_url
from .proxy import MAX_DROPS, PTS_WRAP, TS, Segmenter, TsInspector, Upstream, UpstreamFailed, hub
from .slots import RECORDING, Lease, SourceFull, slots
from .urls import live_url

log = logging.getLogger("housetuner.recorder")

# Recording a programme from the guide starts this much early and ends this much late, unless
# whoever books it says otherwise.
PAD_BEFORE_S = 0
PAD_AFTER_S = 2 * 60
SEGMENT_S = 4.0
# No video for this long: try the same channel on another provider.
SILENT_S = 30.0
# Between tries at a channel that doesn't answer: doubling from the first to the second.
RETRY_MIN_S = 1.0
RETRY_MAX_S = 30.0
# Between looks for a free stream, when there's none.
FULL_RETRY_S = 10.0
TICK_S = 1.0
# A new connection is taken from up to this long ago, when the channel is open already.
PREROLL_S = 10.0
# Missing video shorter than this isn't a gap (a provider's hiccup), nor is the time it
# takes to start, up to EDGE_S.
GAP_S = 3.0
EDGE_S = 15.0
# The video's own clock further out than this from where the last segment left it has jumped
# (an advert, say): players have to be told.
JUMP_S = 1.0
HEAD = TS * 500  # enough of a segment to find its first picture
DISK_CHECK_S = 10.0
MAX_QUEUED = 32
# An HLS provider's clock further out than this isn't believed.
CLOCK_OUT_MS = 120_000
# The manager: how often it looks for recordings to start, and for programmes that moved.
CHECK_EVERY_S = 5.0
GUIDE_EVERY_S = 300.0
MOVED_WITHIN_S = 3 * 3600
SOON_S = 15 * 60


def min_free() -> int:
    """Bytes always left free on the recordings' disk."""
    return max(1, get_settings().recordings_keep_free_gb) * 1024 ** 3


def folder() -> Path | None:
    """Where recordings go, or None when this server doesn't record (the backup never does:
    the bookings in its copy of the data are the main server's)."""
    d = get_settings().recordings_dir.strip()
    return Path(d) if d and not standby.is_standby() else None


# ---- the file ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Seg:
    offset: int
    size: int
    duration: float  # seconds
    at_ms: int  # wall clock of its first frame
    discontinuity: bool

    @property
    def end_ms(self) -> int:
        return self.at_ms + round(self.duration * 1000)


def first_pts(data: bytes, pid: int | None) -> int | None:
    """The first timestamp (90 kHz) on one of a segment's tracks."""
    for off in range(0, len(data) - TS + 1, TS):
        if data[off + 1] & 0x40 and (((data[off + 1] & 0x1F) << 8) | data[off + 2]) == pid:
            pts = TsInspector.pes_pts(data[off:off + TS])
            if pts is not None:
                return pts
    return None


def video_start(data: bytes) -> int | None:
    """When a segment's picture starts, by its own clock (90 kHz)."""
    head = data[:min(len(data) - len(data) % TS, HEAD)]
    ts = TsInspector()
    ts.inspect(head)
    return first_pts(head, ts.video_pid)


def jumped(before: int | None, duration: float, after: int | None) -> bool:
    """Whether the clock jumped between a segment that starts at [before] and the next one."""
    if before is None or after is None:
        return False
    out = (after - before - round(duration * 90_000)) % PTS_WRAP
    return min(out, PTS_WRAP - out) > JUMP_S * 90_000


def index_path(path: Path) -> Path:
    return path.with_suffix(".index")


def read_index(path: Path, elsewhere: bool = False) -> list[Seg]:
    """The recording's segments that are really in its file ([elsewhere]: which is on the
    NAS, whole)."""
    try:
        size = 1 << 62 if elsewhere else path.stat().st_size
        lines = index_path(path).read_text().splitlines()
    except OSError:
        return []
    out: list[Seg] = []
    at = 0
    for line in lines:
        try:
            d = json.loads(line)
            seg = Seg(int(d["o"]), int(d["n"]), float(d["d"]), int(d["t"]), bool(d.get("x")))
        except (ValueError, KeyError, TypeError):
            break  # a line cut off by a power cut: nothing after it counts
        if seg.offset != at or seg.offset + seg.size > size:
            break
        out.append(seg)
        at += seg.size
    return out


class RecordingFile:
    """The .ts file and its index. The methods block: call them in a worker thread."""

    def __init__(self, path: Path):
        self.path = path
        self.index = index_path(path)
        self.segs: list[Seg] = []

    def open(self) -> None:
        """Carry on from what's there, dropping a segment that was only half written."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.segs = read_index(self.path)
        if self.path.exists():
            with self.path.open("r+b") as f:
                f.truncate(self.size)
            self._write_index(self.segs, "w")

    @property
    def size(self) -> int:
        return self.segs[-1].offset + self.segs[-1].size if self.segs else 0

    def _write_index(self, segs: list[Seg], mode: str) -> None:
        with self.index.open(mode) as f:
            f.writelines(json.dumps({"o": s.offset, "n": s.size, "d": round(s.duration, 3), "t": s.at_ms,
                                     **({"x": 1} if s.discontinuity else {})}) + "\n" for s in segs)

    def write_index(self, segs: list[Seg]) -> None:
        self._write_index(segs, "w")

    def append(self, data: bytes, duration: float, at_ms: int, discontinuity: bool) -> None:
        seg = Seg(self.size, len(data), duration, at_ms, discontinuity and bool(self.segs))
        with self.path.open("r+b" if self.path.exists() else "wb") as f:
            f.seek(seg.offset)  # over whatever a failed write left
            f.write(data)
        self._write_index([seg], "a")
        self.segs.append(seg)


def find_gaps(segs: list[Seg], start: float, end: float) -> list[list[int]]:
    """The parts of [start, end) with no video, as [from, to] in epoch seconds."""
    if not segs:
        return [[int(start), int(end)]] if end > start else []
    out = []
    if segs[0].at_ms / 1000 - start > EDGE_S:
        out.append([int(start), segs[0].at_ms // 1000])
    for a, b in zip(segs, segs[1:]):
        if b.at_ms - a.end_ms > GAP_S * 1000:
            out.append([a.end_ms // 1000, b.at_ms // 1000])
    if end - segs[-1].end_ms / 1000 > EDGE_S:
        out.append([segs[-1].end_ms // 1000, int(end)])
    return out


def playlist(segs: list[Seg], uri: str, finished: bool) -> str:
    """The recording as HLS: byte ranges of the one file at [uri]."""
    lines = ["#EXTM3U", "#EXT-X-VERSION:4",
             f"#EXT-X-PLAYLIST-TYPE:{'VOD' if finished else 'EVENT'}",
             f"#EXT-X-TARGETDURATION:{max([1] + [int(x.duration + 0.999) for x in segs])}",
             "#EXT-X-MEDIA-SEQUENCE:0"]
    for x in segs:
        if x.discontinuity:
            lines.append("#EXT-X-DISCONTINUITY")
        t = time.gmtime(x.at_ms // 1000)
        lines += [f"#EXT-X-PROGRAM-DATE-TIME:{time.strftime('%Y-%m-%dT%H:%M:%S', t)}.{x.at_ms % 1000:03d}Z",
                  f"#EXTINF:{x.duration:.3f},", f"#EXT-X-BYTERANGE:{x.size}@{x.offset}", uri]
    if finished:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def file_name(title: str, channel: str, start: int, rec_id: int) -> str:
    def clean(text: str, most: int) -> str:
        text = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]+', " ", text)
        text = " ".join(text.split()).strip(". ")
        return text.encode()[:most].decode("utf-8", "ignore").strip(". ")

    when = time.strftime("%Y-%m-%d %H%M", time.localtime(start))
    parts = [clean(title, 120) or "Recording", clean(channel, 60) if channel != title else "", when]
    return " - ".join(p for p in parts if p) + f" [{rec_id}].ts"


# ---- taking video from a provider connection ------------------------------------------------


class _Feed:
    """One stay on a provider connection: what it sends goes to the job until it's over."""

    def __init__(self, job: Job, lease: Lease):
        self.job = job
        self.lease_id = lease.id
        self.channel_name = lease.channel_name
        self.over = ""  # why nothing more is coming
        self.failing = False  # it went quiet, or keeps dropping: try another provider
        # A TS channel, or an HLS one (the names timeshift._start_hls fills in).
        self.upstream: Upstream | None = None
        self.cutter: _Cutter | None = None
        self.relay: HlsRelay | None = None
        self.task: asyncio.Task | None = None
        self.clock_ms: int | None = None  # added to an HLS provider's times
        self.new = False  # it has sent something that wasn't recorded before

    def add(self, data: bytes, duration: float, pdt_ms: int, discontinuity: bool) -> None:
        """An HLS segment (called by timeshift._record_hls)."""
        if self.over:
            return
        if self.clock_ms is None:
            now_ms = int(time.time() * 1000)
            self.clock_ms = now_ms - pdt_ms if abs(now_ms - pdt_ms) > CLOCK_OUT_MS else 0
        at = pdt_ms + self.clock_ms
        last = self.job.last_end_ms
        if not self.new and last is not None and at + duration * 500 < last:
            return  # the playlist still lists what was recorded before reconnecting
        # From here on, all of it is new, even where its times go back a little (adverts' do).
        self.new = True
        self.job.add(data, duration, at, discontinuity)

    def finish(self, why: str) -> None:
        if not self.over:
            self.over = why or "ended"
            self.job.wake.set()

    def let_go(self) -> None:
        """Stop taking video, and close the connection if nobody else is using it."""
        up, rel = self.upstream, self.relay
        self.upstream = self.relay = None
        if up is not None:
            up.drop_recorder(self.lease_id)
            if self.cutter is not None:
                self.cutter.flush()
            if up.lingering:
                up.close("recording let go")
        if self.task is not None:
            self.task.cancel()
        if rel is not None:
            rel.drop_recording(self.lease_id)
            rel.drop_hls(self.lease_id)
            if rel.lingering:
                rel.close("recording let go")
                hub._forget_relay(rel)
        self.finish("let go")


class _Cutter(Segmenter):
    """Cuts a TS channel into keyframe-aligned segments for the recording. Unlike a pause
    buffer, it keeps the part of a segment that had arrived when the connection dropped."""

    def __init__(self, feed: _Feed):
        super().__init__(None)
        self.out = feed
        self.MIN_FIRST_S = self.MIN_S = SEGMENT_S
        self.fed_at = 0.0
        self.kf_pts: int | None = None

    def feed(self, data: bytes, kf: int | None, pts: int | None, header: bytes, now: float | None = None) -> None:
        super().feed(data, kf, pts, header, now)
        self.fed_at = time.time() if now is None else now
        if kf is not None:
            self.kf_pts = pts

    def _start(self, buf: bytes, pts: int | None, now: float) -> None:
        super()._start(buf, pts, now)
        self.fed_at, self.kf_pts = now, pts

    def _finish(self, dur: float) -> None:
        self.next_pdt = self.start_pdt + dur * 1000
        self.last_dur_ms = dur * 1000
        self.out.job.add(bytes(self.building), dur, int(self.start_pdt), self.discontinuity,
                         age=max(0.0, time.time() - self.fed_at))
        self.discontinuity = False
        self.seq += 1

    def flush(self) -> None:
        if self.building is not None and len(self.building) > TS * 10:
            dur = max(0.1, self.fed_at - self.start_wall)
            if self.kf_pts is not None and self.start_pts is not None:
                by_video = ((self.kf_pts - self.start_pts) % PTS_WRAP) / 90_000
                if by_video < 30:
                    dur = max(dur, by_video)
            self._finish(dur)
        self.building = None

    def restart(self) -> None:
        self.flush()
        super().restart()

    def upstream_closed(self, why: str) -> None:
        up = self.out.upstream
        self.out.failing = up is not None and up.reconnects > MAX_DROPS
        self.flush()
        self.out.finish(why)


# ---- one recording ------------------------------------------------------------------------


class Job:
    """A recording being made (or about to be)."""

    def __init__(self, row: Recording, root: Path):
        self.id = row.id
        self.channel_id = row.channel_id
        self.title = row.title or row.channel_name
        self.user_id = row.user_id
        self.start, self.end = row.start, row.end
        self.name = row.file or file_name(self.title, row.channel_name, row.start, row.id)
        self.file = RecordingFile(root / self.name)
        self.device_id = f"{RECORDING}{row.id}"
        self.lease: Lease | None = None
        self.lost: Lease | None = None  # our lease, once someone else ended it
        self.feed: _Feed | None = None
        self.problem = ""  # what it's waiting for, while there's no video
        self.stopped = row.message if row.cut_short else ""  # why it ended before its end time
        self.unusable: set[int] = set()  # channels whose format can't be recorded
        self.hopeless = False  # ...and there are no others
        self.last_video = time.monotonic()
        self.last_end_ms: int | None = None
        self.wake = asyncio.Event()
        self._broken = False  # the next segment doesn't follow on from the last
        self._last_start: tuple[int | None, float] = (None, 0.0)  # its video's clock, and its length
        self._queue: asyncio.Queue = asyncio.Queue()
        self._disk_checked = -1e9
        self._closing = False
        self.task = asyncio.create_task(self._main(), name=f"recording {self.id}")

    # -- video coming in (on the event loop)
    def add(self, data: bytes, duration: float, at_ms: int, discontinuity: bool, age: float = 0.0) -> None:
        """[age]: how long ago the last of it arrived (a part segment kept from a stream that
        has since gone quiet isn't news that it's working)."""
        if not data:
            return
        self.last_video = max(self.last_video, time.monotonic() - age)
        if age < GAP_S:
            self.problem = ""
        if self._queue.qsize() >= MAX_QUEUED:
            log.warning("recording %s: the disk can't keep up, a segment was skipped", self.id)
            self._broken = True
            return
        start = video_start(data)
        if jumped(*self._last_start, start):
            discontinuity = True
        self._last_start = (start, duration)
        if self.last_end_ms is not None:
            at_ms = max(at_ms, self.last_end_ms)  # a new connection may begin a little earlier
        self.last_end_ms = at_ms + round(duration * 1000)
        self._queue.put_nowait((data, duration, at_ms, discontinuity or self._broken))
        self._broken = False

    async def _write(self) -> None:
        while (item := await self._queue.get()) is not None:
            try:
                await asyncio.to_thread(self.file.append, *item)
            except OSError as e:
                log.warning("recording %s: couldn't write a segment: %s", self.id, e)
                self.problem = f"The server couldn't write to its disk ({e.strerror or e})"
                self._broken = True

    # -- streams
    def _acquire(self, elsewhere: bool = False) -> Lease | None:
        """A free stream for the channel, on its own provider or another; None if there's
        none (what we hold already is kept). [elsewhere]: not the channel we're on. Blocks."""
        current = self.lease.channel_id if self.lease is not None else None
        with session_scope() as s:
            ch = s.scalar(select(SourceChannel).where(SourceChannel.id == self.channel_id)
                          .options(selectinload(SourceChannel.source)))
            if ch is None:
                self.problem = "The channel isn't in the lineup any more"
                return None
            others = [c for c, _ in links.linked(s, ch, sources=source_ids_for(s, self.user_id))]
            every = [c for c in ([ch] if ch.source.enabled else []) + others]
            usable = [c for c in every if c.id not in self.unusable]
            self.hopeless = bool(every) and not usable
            ids = [c.id for c in usable]
            if elsewhere and current in ids:  # the next one along, so that each gets its turn
                i = ids.index(current)
                usable = usable[i + 1:] + usable[:i]
            elif elsewhere:
                usable = [c for c in usable if c.id != current]
            else:
                down = health.down()
                usable.sort(key=lambda c: c.id in down)  # ones that didn't play lately last
            for c in usable:
                src = c.source
                try:
                    reconcile.check_up(src)
                    reconcile.before_tune(s, src, device_id=self.device_id, channel_id=c.id)
                    lease, _ = slots.acquire(
                        device_id=self.device_id, device_name=f"Recording: {self.title}"[:100],
                        priority=0,  # any TV may take it over, once whoever is there has said so
                        source_id=src.id, source_name=src.name, max_streams=src.max_streams,
                        channel_id=c.id, channel_name=c.name if c is ch else f"{c.name} (for {ch.name})",
                        channel_number=c.number,
                        upstream_url=live_url(src, c), user_agent=user_agent_for(s, src), via_vpn=src.vpn,
                    )
                except SourceFull:
                    self.problem = f"Waiting for a free stream on {src.name}"
                    continue
                except reconcile.ProviderDown:
                    self.problem = f"{src.name} isn't answering"
                    continue
                if c is not ch:
                    lease.fallback_from, lease.asked_channel_id = ch.source.name, ch.id
                    lease.asked_channel_name = ch.name
                return lease
        return None

    async def _get_stream(self, elsewhere: bool = False) -> bool:
        lease = await anyio.to_thread.run_sync(self._acquire, elsewhere)
        if lease is None:
            return False
        if self.lease is None or lease.source_id != self.lease.source_id:
            log.info("recording %s (%s): from %s on %s", self.id, self.title, lease.channel_name, lease.source_name)
        self.lease, self.lost = lease, None
        return True

    def _fresh_url(self, lease: Lease) -> None:
        """The channel's address now: some providers' (Pluto TV's) go out of date."""
        with session_scope() as s:
            ch = s.get(SourceChannel, lease.channel_id, options=[selectinload(SourceChannel.source)])
            if ch is not None:
                lease.upstream_url, lease.user_agent = live_url(ch.source, ch), user_agent_for(s, ch.source)

    async def _open(self, lease: Lease) -> None:
        """Start taking video. Raises UpstreamFailed, RelayError or timeshift.CantRecord."""
        # Streams that just ended go first, so the provider never sees more than it allows.
        hub.drop_viewers(lambda lid: not slots.is_active(lid), "ended")
        args = dict(
            key=(lease.source_id, lease.channel_id, lease.id),
            url=lease.upstream_url, user_agent=lease.user_agent,
            max_streams=slots.capacity(lease.source_id, lease.max_streams) or 1,
            source_name=lease.source_name, channel_name=lease.channel_name, via_vpn=lease.via_vpn,
        )
        since = max(self.start, time.time() - PREROLL_S, (self.last_end_ms or 0) / 1000)
        feed = self.feed = _Feed(self, lease)
        self._broken = True  # a new connection's timestamps start over
        if is_hls_url(lease.upstream_url):
            feed.relay = hub.relay(lease_id=lease.id, **args)
            await timeshift._start_hls(feed, feed.relay, since)
            if feed.over and feed.task is not None:
                feed.task.cancel()  # let go of while it was starting
        else:
            feed.upstream = hub._upstream(**args)
            feed.cutter = _Cutter(feed)
            feed.upstream.add_recorder(lease.id, feed.cutter, since)

    def let_go(self) -> None:
        if self.feed is not None:
            self.feed.let_go()

    # -- keeping it going
    def _over(self) -> bool:
        return bool(self.stopped) or time.time() >= self.end

    async def _nap(self, seconds: float) -> None:
        """Wait, but not past the end, nor once there's something to do."""
        self.wake.clear()
        if not self._over() and self.lost is None:
            try:
                await asyncio.wait_for(self.wake.wait(), max(0.01, min(seconds, self.end - time.time())))
            except asyncio.TimeoutError:
                pass

    def _still_ours(self) -> bool:
        """Do we hold our lease? If someone ended it, let go of the stream, then tell them so."""
        lease = self.lease
        if lease is None or self.lost is not None:
            return False
        if slots.is_active(lease.id) or lease.ended_reason == "replaced":  # (by our own next one)
            return True
        self.let_go()
        self.lost = lease
        self.wake.set()
        slots.heartbeat(lease.id, self.device_id)
        return False

    async def _beat(self) -> None:
        """Every second: keep the lease alive, and let go as soon as it has been ended (a TV
        taking it over waits for that)."""
        while True:
            if self._still_ours():
                slots.heartbeat(self.lease.id, self.device_id)
            if time.monotonic() - self._disk_checked >= DISK_CHECK_S:
                self._disk_checked = time.monotonic()
                try:
                    free = await asyncio.to_thread(timeshift._free_bytes, self.file.path.parent)
                except OSError:
                    free = min_free()
                if free < min_free():
                    self.stop("The server's disk is too full")
            await asyncio.sleep(TICK_S)

    async def _take(self, lease: Lease) -> None:
        """Take video from [lease] until it stops coming (or the recording is over)."""
        opened = time.monotonic()
        self.feed = None
        try:
            await anyio.to_thread.run_sync(self._fresh_url, lease)
            if self._still_ours():
                await self._open(lease)
            while not self._over() and self.lost is None and not self.feed.over:
                quiet = SILENT_S - (time.monotonic() - max(opened, self.last_video))
                if quiet <= 0:
                    self.problem = f"{lease.source_name} stopped sending video"
                    self.feed.failing = True
                    break
                await self._nap(min(quiet, TICK_S))
            else:
                if self.feed is not None and self.feed.over and self.lost is None:
                    self.problem = f"{lease.source_name}: {self.feed.over}"
        except timeshift.NeverRecord as e:
            self.unusable.add(lease.channel_id)
            self.problem = str(e)
        except (UpstreamFailed, RelayError, timeshift.CantRecord) as e:
            self.problem = str(e)
        finally:
            self.let_go()

    async def _record(self) -> None:
        delay = RETRY_MIN_S
        tried: set[int] = set()  # channels opened since there was last any video
        while not self._over():
            if self.lease is None:
                if not await self._get_stream():
                    if self.hopeless:
                        self.stopped = self.problem
                        return
                    await self._nap(FULL_RETRY_S)
                    continue
            lease, before = self.lease, self.last_video
            await self._take(lease)
            if self._over():
                return
            if self.last_video != before:
                delay = RETRY_MIN_S
                tried.clear()
            tried.add(lease.channel_id)
            if not self._still_ours():
                why, by = self.lost.ended_reason, self.lost.ended_by
                self.lease = self.lost = None
                if why == "stopped":
                    self.stopped = f"Stopped from {by}"
                elif why == "taken_over" and not await self._get_stream():
                    self.stopped = f"{by} needed the stream"
                continue
            log.info("recording %s (%s): %s", self.id, self.title, self.problem)
            useless = lease.channel_id in self.unusable
            failing = self.feed is not None and self.feed.failing
            if useless or failing or time.monotonic() - self.last_video >= SILENT_S:
                if await self._get_stream(elsewhere=True):
                    if self.lease.channel_id not in tried:
                        continue
                elif useless:
                    if self.hopeless:
                        self.stopped = self.problem
                        return
                    slots.release(lease.id, self.device_id)  # no use to us: someone else may want it
                    self.lease = None
            await self._nap(delay)
            delay = min(delay * 2, RETRY_MAX_S)

    async def _main(self) -> None:
        beat = writer = None
        try:
            await asyncio.to_thread(self.file.open)
            if self.file.segs:  # carrying on after a restart
                self._broken = True
                self.last_end_ms = self.file.segs[-1].end_ms
                log.info("recording %s (%s): carrying on after a restart", self.id, self.title)
            while (wait := self.start - time.time()) > 0 and not self._over():
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), wait)
                except asyncio.TimeoutError:
                    pass
            if not await asyncio.to_thread(self._begin):
                return  # cancelled in its last seconds
            self.last_video = time.monotonic()
            writer = asyncio.create_task(self._write())
            beat = asyncio.create_task(self._beat())
            while not self._over():
                try:
                    await self._record()
                except Exception:  # noqa: BLE001 - whatever went wrong, the recording goes on
                    log.exception("recording %s: trying again", self.id)
                    self.let_go()
                    await self._nap(RETRY_MIN_S)
        except asyncio.CancelledError:
            if not self._closing:
                raise
        except Exception as e:  # noqa: BLE001 - its folder can't be used, say
            log.exception("recording %s failed", self.id)
            self.stopped = f"The server couldn't record ({e.__class__.__name__})"
        finally:
            if beat is not None:
                beat.cancel()
            self.let_go()
            if self.lease is not None:
                slots.release(self.lease.id, self.device_id)
                self.lease = None
            if writer is not None:
                self._queue.put_nowait(None)
                await writer
        if not self._closing:
            await self._finish()

    def _begin(self) -> bool:
        with session_scope() as s:
            row = s.get(Recording, self.id)
            if row is None or row.state not in ("scheduled", "recording"):
                return False
            row.state, row.file = "recording", self.name
            return True

    async def _finish(self) -> None:
        segs = self.file.segs
        ended = min(time.time(), self.end)
        result = dict(
            state="done" if segs else "failed", file=self.name if segs else "", size=self.file.size,
            seconds=int(sum(x.duration for x in segs)), gaps=find_gaps(segs, self.start, ended),
            cut_short=bool(self.stopped),
            message=self.stopped or ("" if segs else self.problem or "The server was off"),
        )
        for wait in (1, 5, 30, None):
            try:
                await asyncio.to_thread(self._save, **result)
                break
            except Exception:  # noqa: BLE001 - a busy database: the recording itself is safe
                log.exception("recording %s: couldn't save how it went", self.id)
                if wait is None:
                    return  # still "recording": the manager finishes it from its file
                await asyncio.sleep(wait)
        missing = sum(b - a for a, b in result["gaps"])
        log.info("recording %s (%s): %s, %d min, %d s missing%s", self.id, self.title, result["state"],
                 result["seconds"] // 60, missing, f" ({result['message']})" if result["message"] else "")

    def _save(self, **values) -> None:
        with session_scope() as s:
            row = s.get(Recording, self.id)
            if row is not None:
                for k, v in values.items():
                    setattr(row, k, v)

    def stop(self, why: str) -> None:
        self.stopped = self.stopped or why
        self.wake.set()

    async def close(self) -> None:
        """The server is stopping: keep what there is, and leave it to carry on next time."""
        self._closing = True
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


# ---- booking ---------------------------------------------------------------------------------


def book(
    s: Session, ch: SourceChannel, *, start: int, end: int, title: str = "", user_id: int | None = None,
    asked_by: str = "",
) -> Recording:
    """Record [ch] from [start] to [end], exactly (record now, or a set time)."""
    if end <= start or end <= time.time():
        raise ValueError("That time has passed")
    row = Recording(channel_id=ch.id, channel_name=ch.name, source_id=ch.source_id, title=(title or ch.name)[:300],
                    start=int(start), end=int(end), user_id=user_id, asked_by=asked_by[:100])
    s.add(row)
    s.flush()
    return row


def book_programme(
    s: Session, ch: SourceChannel, prog: store.Prog, *, user_id: int | None = None, asked_by: str = "",
    before: int = PAD_BEFORE_S, after: int = PAD_AFTER_S, from_start: bool = False,
) -> Recording:
    """Record a programme from the guide, with a little either side ([before] and [after], in
    seconds). One that has begun is recorded from now on (what came before isn't a gap:
    nobody had asked for it), unless it's wanted [from_start]: then what came before is a gap
    like any other, which fill.py gets from catch-up once the recording is over."""
    now = int(time.time())
    from_start = from_start and prog.start < now
    row = book(s, ch, start=prog.start if from_start else max(now, prog.start - before), end=prog.stop + after, title=prog.title,
               user_id=user_id, asked_by=asked_by)
    row.pad_before, row.pad_after, row.from_start = before, after, from_start
    row.subtitle, row.description = prog.subtitle[:300], prog.description
    row.programme_start, row.programme_stop = prog.start, prog.stop
    return row


def stop(rec_id: int, by: str = "") -> bool:
    """Cancel a booked recording, or end one that's being made (keeping what it has)."""
    why = f"Stopped by {by}" if by else "Stopped"
    with session_scope() as s:
        row = s.get(Recording, rec_id)
        if row is None or row.state not in ("scheduled", "recording"):
            return False
        if row.state == "scheduled":
            row.state, row.message = "cancelled", why
        else:
            # The manager passes this on to the job (this may be a worker thread, or the
            # command line in another process).
            row.end, row.cut_short, row.message = int(time.time()), True, why
    return True


def follow_guide(s: Session, now: float | None = None) -> int:
    """Move booked recordings whose programme has moved in the guide. Returns how many."""
    now = time.time() if now is None else now
    rows = s.scalars(select(Recording).where(
        Recording.state == "scheduled", Recording.programme_start.is_not(None), Recording.start > now)).all()
    booked = {(r.channel_id, r.programme_start) for r in rows}
    moved = 0
    for r in rows:
        ch = s.get(SourceChannel, r.channel_id) if r.channel_id else None
        if ch is None or not ch.epg_id:
            continue
        at = r.programme_start
        near = store.window(ch.guide_source_id, [ch.epg_id], at - MOVED_WITHIN_S, at + MOVED_WITHIN_S)[ch.epg_id]
        same = [p for p in near if p.title == r.title and (p.start == at or (r.channel_id, p.start) not in booked)]
        if not same:
            continue  # gone from the guide: record at the time it was booked for
        p = min(same, key=lambda p: abs(p.start - at))
        if (p.start, p.stop) == (at, r.programme_stop) or p.stop <= now:
            continue
        log.info("recording %s (%s): moved in the guide by %d min", r.id, r.title, (p.start - at) // 60)
        booked.discard((r.channel_id, at))
        booked.add((r.channel_id, p.start))
        r.programme_start, r.programme_stop = p.start, p.stop
        r.start, r.end = p.start - r.pad_before, p.stop + r.pad_after
        moved += 1
    return moved


def due_soon() -> int:
    """Recordings about to start, or waiting for a stream: a restart waits for these (one
    that holds a stream is counted with the streams)."""
    if folder() is None:
        return 0
    waiting = sum(1 for j in list(jobs.values()) if j.lease is None and not j.task.done())
    with session_scope() as s:
        return waiting + (s.scalar(select(func.count()).select_from(Recording).where(
            Recording.state == "scheduled", Recording.start <= time.time() + SOON_S,
            Recording.end > time.time(), Recording.id.not_in(list(jobs)))) or 0)


# ---- the manager --------------------------------------------------------------------------


jobs: dict[int, Job] = {}


def drop(should_drop) -> None:
    """Let go of the stream of every recording for whose lease should_drop(lease_id) (the
    proxy calls this for leases that have ended, before it opens another channel)."""
    for job in list(jobs.values()):
        if job.feed is not None and should_drop(job.feed.lease_id):
            job.let_go()


def _due() -> tuple[list[Recording], dict[int, tuple[int, str]]]:
    """Recordings to start (or carry on with), and the end time of those being made."""
    with session_scope() as s:
        rows = s.scalars(select(Recording).where(Recording.state.in_(("scheduled", "recording")),
                                                 Recording.start <= time.time() + CHECK_EVERY_S * 2)).all()
        return ([r for r in rows if r.id not in jobs],
                {r.id: (r.end, r.message if r.cut_short else "") for r in rows})


async def check(root: Path) -> None:
    """Start what's due, and pass on changed end times."""
    new, ends = await asyncio.to_thread(_due)
    for rec_id, job in list(jobs.items()):
        if job.task.done():
            del jobs[rec_id]
        elif rec_id in ends:
            end, why = ends[rec_id]
            if why:
                job.stop(why)
            elif end != job.end:
                job.end = end
                job.wake.set()
        else:
            job.stop("Cancelled")  # cancelled in its last seconds, or deleted
    for row in new:
        if row.id not in jobs:
            jobs[row.id] = Job(row, root)


def _follow_guide() -> None:
    with session_scope() as s:
        follow_guide(s)


async def run() -> None:
    root = folder()
    if root is None:
        return
    guide_at = -1e9
    while True:
        try:
            if time.monotonic() - guide_at >= GUIDE_EVERY_S:
                guide_at = time.monotonic()
                await asyncio.to_thread(_follow_guide)
            await check(root)
        except Exception:  # noqa: BLE001 - recordings must go on
            log.exception("looking for recordings to start failed")
        await asyncio.sleep(CHECK_EVERY_S)


async def shutdown() -> None:
    await asyncio.gather(*(j.close() for j in list(jobs.values())))
    jobs.clear()
