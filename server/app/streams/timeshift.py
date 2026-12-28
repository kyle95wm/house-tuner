"""Pause buffer (time-shift): when a TV pauses a live channel, the server records that
channel from that moment, so when the TV carries on it plays from where it paused (and
then stays that far behind live), on every proxied channel, not only ones whose provider
keeps an archive.

    POST /api/v1/streams/<lease>/pause                start recording (see api/streams.py)
    GET  /api/v1/streams/<lease>/shift/index.m3u8     the recording so far, as HLS
    GET  /api/v1/streams/<lease>/shift/seg/<n>.ts

The recording uses the provider connection the TV's lease already holds, so it never
costs another of the provider's streams:
- MPEG-TS channels: a TsRecorder taps the lease's Upstream (like proxy.Segmenter does)
  and cuts keyframe-aligned segments of SEGMENT_S or more. It starts
  from the upstream's keyframe cache, so the recording begins just before the pause.
- HLS channels (Pluto TV): a task follows the variant playlist the TV was playing through
  the relay and copies each new segment as it appears.
While something records it, the upstream or relay doesn't count as idle, so the sweep
doesn't close it even after the paused TV's own connection has been dropped as slow.

Segments go to files under ROOT (inside the container, not the /data folder, which is
shared from macOS and slow for this), with only a small index in memory. A recording ends,
and its files are deleted, as soon as its lease ends (channel change, stop, takeover,
expiry); the whole folder is emptied when the server starts.

Limits: MAX_SHIFT_S of video per recording (the oldest is dropped beyond that), at most
MAX_TOTAL_BYTES for all of them together, and MIN_FREE_BYTES always left free on the
disk: past either, the oldest segments of the biggest recording go first.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

from .hls_relay import HlsRelay, RelayError, _is_m3u, _m3u_body, lacks_sound
from .proxy import Segmenter, Upstream

log = logging.getLogger("housetuner.timeshift")

# Where recordings go: TIMESHIFT_DIR, else a folder inside the container.
ROOT = Path(os.environ.get("TIMESHIFT_DIR") or "/var/tmp/housetuner-timeshift")
MAX_SHIFT_S = 3 * 3600
MAX_TOTAL_BYTES = 20 * 1024 ** 3
MIN_FREE_BYTES = 5 * 1024 ** 3
# A new recording needs room for at least a few minutes (about 8 minutes of an 8 Mbit/s
# channel) beyond MIN_FREE_BYTES, or the TV is told it can't pause here.
MIN_START_BYTES = 512 * 1024 ** 2
MAX_RECORDINGS = 8
# MPEG-TS channels: a segment is cut at the first keyframe after this much video.
SEGMENT_S = 4.0
# How long a playlist request waits for a new recording's first segment.
FIRST_SEGMENT_WAIT_S = 8.0
# Segments waiting to be written; past this the disk can't keep up and one is skipped.
MAX_QUEUED = 16
# A recording starts this long before the pause arrives: a TV plays live.ts some seconds
# behind what the server receives (and HLS further behind the playlist's end), so on resume
# the viewer sees a few seconds again rather than missing any. The TV may name the moment
# itself (POST /pause {"at_ms"}). TS channels go back as far as proxy.RECENT_S allows.
PREROLL_S = 10.0
HLS_POLL_MIN_S = 1.0
# An HLS channel whose playlist can't be fetched for this long has ended.
HLS_GIVE_UP_S = 60.0


class CantRecord(Exception):
    """Why this lease can't be recorded (shown to the TV as 409 cant_record)."""


class NeverRecord(CantRecord):
    """The channel's format can't be recorded: trying again won't help."""


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


@dataclass
class RecSeg:
    seq: int
    duration: float  # seconds
    pdt_ms: int  # wall clock of its first frame
    discontinuity: bool
    size: int


class Recording:
    """One lease's recording: segment files in its own folder and their index."""

    def __init__(self, lease_id: str, key: tuple[int, int], channel_name: str, kind: str):
        self.lease_id = lease_id
        self.key = key
        self.channel_name = channel_name
        self.kind = kind  # "ts" or "hls"
        self.dir = ROOT / lease_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.segs: deque[RecSeg] = deque()
        self.next_seq = 0
        self.bytes = 0
        self.seconds = 0.0
        self.disc_trimmed = 0  # discontinuities dropped off the front (EXT-X-DISCONTINUITY-SEQUENCE)
        self.created = time.monotonic()
        self.paused_at = time.time()
        self.finished = False  # the source stopped for good: the playlist gets ENDLIST
        self.finishing = False
        self.stopped = False
        self.gap = False  # a segment was lost: the next one starts a discontinuity
        self.first_pdt: int | None = None  # of the first segment, even before it's written
        self.ready = asyncio.Event()  # the first segment is written
        self.queue: asyncio.Queue = asyncio.Queue()
        self.writer = asyncio.create_task(self._write_loop(), name=f"timeshift writer {lease_id}")
        # The files are written and deleted in worker threads; this keeps a write from
        # recreating a file after the folder was deleted.
        self._lock = threading.Lock()
        self._deleted = False
        # What feeds it, so stop() can let go: the TS upstream, or the HLS relay and task.
        self.upstream: Upstream | None = None
        self.relay: HlsRelay | None = None
        self.task: asyncio.Task | None = None
        self.recorder: TsRecorder | None = None

    # -- adding segments (on the event loop)
    def add(self, data: bytes, duration: float, pdt_ms: int, discontinuity: bool) -> None:
        if self.stopped or self.finishing or not data:
            return
        if self.queue.qsize() >= MAX_QUEUED:
            log.warning("time-shift %s: the disk can't keep up, a segment was skipped", self.channel_name)
            self.gap = True
            return
        disc = discontinuity or self.gap
        self.gap = False
        if self.first_pdt is None:
            self.first_pdt = pdt_ms
        self.queue.put_nowait((data, duration, pdt_ms, disc))

    def _write_file(self, path: Path, data: bytes) -> bool:
        with self._lock:
            if self._deleted:
                return False
            path.write_bytes(data)
            return True

    async def _write_loop(self) -> None:
        while True:
            item = await self.queue.get()
            if item is None:  # finish(): everything before it is written
                self.finished = True
                self.ready.set()
                return
            data, duration, pdt_ms, disc = item
            seq = self.next_seq
            try:
                ok = await asyncio.to_thread(self._write_file, self.path(seq), data)
            except OSError as e:
                log.warning("time-shift %s: couldn't write a segment: %s", self.channel_name, e)
                self.gap = True
                continue
            if not ok or self.stopped:
                return
            self.next_seq += 1
            # The first segment of a recording starts it: nothing to be discontinuous with.
            self.segs.append(RecSeg(seq, duration, pdt_ms, disc and bool(self.segs or seq), len(data)))
            self.bytes += len(data)
            self.seconds += duration
            while self.seconds > MAX_SHIFT_S and len(self.segs) > 1:
                self.drop_oldest()
            enforce_limits()
            self.ready.set()

    def drop_oldest(self) -> None:
        s = self.segs.popleft()
        self.bytes -= s.size
        self.seconds -= s.duration
        # The new first segment's discontinuity is no longer listed (a player only needs
        # it between two listed segments), so it counts as gone too.
        if self.segs and self.segs[0].discontinuity:
            self.disc_trimmed += 1
            self.segs[0].discontinuity = False
        try:
            self.path(s.seq).unlink()
        except OSError:
            pass

    # -- reading
    def path(self, seq: int) -> Path:
        return self.dir / f"{seq}.ts"

    def has(self, seq: int) -> bool:
        return bool(self.segs) and self.segs[0].seq <= seq <= self.segs[-1].seq

    @property
    def started_at_ms(self) -> int | None:
        """Wall clock of the first frame still kept (null until known)."""
        if self.segs:
            return self.segs[0].pdt_ms
        if self.first_pdt is not None:
            return self.first_pdt
        if self.recorder is not None and self.recorder.building is not None:
            return int(self.recorder.start_pdt)
        return None

    def playlist(self) -> str:
        segs = list(self.segs)
        target = max([1] + [int(x.duration + 0.999) for x in segs])
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            # No PLAYLIST-TYPE:EVENT: an EVENT playlist may never drop segments, and this
            # one does past MAX_SHIFT_S. A plain live playlist may; EXT-X-START still has
            # the player begin at the pause rather than the live edge.
            "#EXT-X-START:TIME-OFFSET=0,PRECISE=YES",
            f"#EXT-X-TARGETDURATION:{target}",
            f"#EXT-X-MEDIA-SEQUENCE:{segs[0].seq if segs else self.next_seq}",
        ]
        if self.disc_trimmed:
            lines.append(f"#EXT-X-DISCONTINUITY-SEQUENCE:{self.disc_trimmed}")
        for x in segs:
            if x.discontinuity:
                lines.append("#EXT-X-DISCONTINUITY")
            t = time.gmtime(x.pdt_ms // 1000)
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{time.strftime('%Y-%m-%dT%H:%M:%S', t)}.{x.pdt_ms % 1000:03d}Z")
            lines.append(f"#EXTINF:{x.duration:.3f},")
            lines.append(f"seg/{x.seq}.ts")
        if self.finished:
            lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    def response(self) -> dict:
        return {"recording": True, "max_s": int(MAX_SHIFT_S), "started_at_ms": self.started_at_ms,
                "finished": self.finished}

    def label(self) -> str:
        """For the admin page's "now playing"."""
        mins = int((time.time() - self.paused_at) // 60)
        what = f"paused {mins} min ago" if mins else "paused just now"
        return what + (" (channel ended)" if self.finished else "")

    # -- ending
    def finish(self, why: str) -> None:
        """The source stopped for good: keep what we have, and end the playlist once the
        segments still being written are listed (nothing may follow ENDLIST)."""
        if not self.finishing and not self.stopped:
            self.finishing = True
            log.info("time-shift %s: recording ended (%s)", self.channel_name, why)
            self.queue.put_nowait(None)

    def stop(self) -> None:
        """The lease ended: stop recording and delete the files."""
        if self.stopped:
            return
        self.stopped = True
        self.finished = True
        self.ready.set()
        if recordings.get(self.lease_id) is self:
            del recordings[self.lease_id]
        if self.upstream is not None:
            self.upstream.drop_recorder(self.lease_id)
        if self.relay is not None:
            self.relay.drop_recording(self.lease_id)
        if self.task is not None:
            self.task.cancel()
        self.writer.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._delete_files()
            return
        t = loop.create_task(asyncio.to_thread(self._delete_files))
        _background.add(t)
        t.add_done_callback(_background.discard)

    def _delete_files(self) -> None:
        with self._lock:
            self._deleted = True
            shutil.rmtree(self.dir, ignore_errors=True)


recordings: dict[str, Recording] = {}
_background: set[asyncio.Task] = set()


def enforce_limits() -> None:
    """Keep within MAX_TOTAL_BYTES and MIN_FREE_BYTES: drop the oldest segments of the
    biggest recording (the oldest one, between equals) until both hold."""
    recs = list(recordings.values())
    if not recs:
        return
    total = sum(r.bytes for r in recs)
    try:
        free = _free_bytes(ROOT)
    except OSError:
        free = MIN_FREE_BYTES
    while total > MAX_TOTAL_BYTES or free < MIN_FREE_BYTES:
        trimmable = [r for r in recs if len(r.segs) > 1]
        if not trimmable:
            break
        r = max(trimmable, key=lambda x: (x.bytes, -x.created))
        size = r.segs[0].size
        r.drop_oldest()
        total -= size
        free += size


# ---- MPEG-TS channels -------------------------------------------------------------------


class TsRecorder(Segmenter):
    """The HLS segmenter (proxy.Segmenter), writing whole segments (video and every audio
    track in one, as live.ts carries them) to a recording instead of keeping a few."""

    def __init__(self, recording: Recording):
        super().__init__(None)
        self.recording = recording
        self.MIN_FIRST_S = self.MIN_S = SEGMENT_S

    def _finish(self, dur: float) -> None:
        self.next_pdt = self.start_pdt + dur * 1000
        self.last_dur_ms = dur * 1000
        self.recording.add(bytes(self.building), dur, int(self.start_pdt), self.discontinuity)
        self.discontinuity = False
        self.seq += 1

    def upstream_closed(self, why: str) -> None:
        # What was being cut when the provider went away is still worth keeping.
        if self.building is not None and len(self.building) > 188 * 10:
            self._finish(max(0.1, time.time() - self.start_wall))
        self.building = None
        self.recording.finish(why)


def _start_ts(rec: Recording, up: Upstream, since: float) -> None:
    r = TsRecorder(rec)
    rec.recorder = r
    rec.upstream = up
    up.add_recorder(rec.lease_id, r, since)


# ---- HLS channels -------------------------------------------------------------------------


@dataclass
class _Entry:
    seq: int
    uri: str
    duration: float
    discontinuity: bool
    pdt_ms: int | None


@dataclass
class _Media:
    target: float
    entries: list[_Entry]
    endlist: bool
    key: bool  # encrypted
    fmp4: bool


def _pdt(value: str) -> int | None:
    try:
        return int(datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def parse_media(text: str, base: str) -> _Media:
    seq = 0
    target = 6.0
    entries: list[_Entry] = []
    dur, disc, pdt = 0.0, False, None
    endlist = key = fmp4 = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(s.split(":", 1)[1] or 0)
        elif s.startswith("#EXT-X-TARGETDURATION:"):
            target = float(s.split(":", 1)[1] or 6)
        elif s.startswith("#EXTINF:"):
            try:
                dur = float(s.split(":", 1)[1].split(",")[0])
            except ValueError:
                dur = target
        elif s == "#EXT-X-DISCONTINUITY":
            disc = True
        elif s.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            pdt = _pdt(s.split(":", 1)[1])
        elif s.startswith("#EXT-X-KEY:"):
            key = "METHOD=NONE" not in s
        elif s.startswith("#EXT-X-MAP:"):
            fmp4 = True
        elif s == "#EXT-X-ENDLIST":
            endlist = True
        elif s and not s.startswith("#"):
            entries.append(_Entry(seq, urljoin(base, s), dur, disc, pdt))
            seq += 1
            dur, disc, pdt = 0.0, False, None
    return _Media(target, entries, endlist, key, fmp4)


_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def best_variant(text: str, base: str) -> str | None:
    """The highest-BANDWIDTH variant of a master playlist. Raises CantRecord when its
    sound comes as a separate rendition (only whole segments are recorded)."""
    best, best_bw, best_audio = None, -1, ""
    audio_groups: set[str] = set()
    lines = [x.strip() for x in text.splitlines()]
    for i, s in enumerate(lines):
        if s.startswith("#EXT-X-MEDIA:"):
            attrs = {k: v.strip('"') for k, v in _ATTR.findall(s[len("#EXT-X-MEDIA:"):])}
            if attrs.get("TYPE") == "AUDIO" and attrs.get("URI"):
                audio_groups.add(attrs.get("GROUP-ID", ""))
        elif s.startswith("#EXT-X-STREAM-INF:"):
            attrs = {k: v.strip('"') for k, v in _ATTR.findall(s[len("#EXT-X-STREAM-INF:"):])}
            uri = next((x for x in lines[i + 1:] if x and not x.startswith("#")), None)
            try:
                bw = int(attrs.get("BANDWIDTH", "0"))
            except ValueError:
                bw = 0
            if uri and bw > best_bw:
                best, best_bw, best_audio = urljoin(base, uri), bw, attrs.get("AUDIO", "")
    if best and best_audio in audio_groups:
        raise NeverRecord("This channel's sound comes separately from its picture, which can't be recorded yet")
    return best


async def _variant_of(rel: HlsRelay, lease_id: str) -> str:
    url = rel.variant_of.get(lease_id)
    if url:
        return url
    body, _, final = await rel._fetch(rel.url, playlist=True)
    if not _is_m3u(body):
        raise CantRecord("The provider didn't send an HLS playlist")
    text = _m3u_body(body).decode("utf-8", "replace")
    if "#EXTINF" in text:
        return rel.url  # the channel's playlist is the media playlist itself
    url = best_variant(text, final)
    if not url:
        raise CantRecord("The channel's playlist has no streams")
    return url


async def _fetch_media(rel: HlsRelay, url: str) -> _Media:
    body, _, final = await rel._fetch(url, playlist=True)
    if not _is_m3u(body):
        raise RelayError("the provider didn't send an HLS playlist", 415)
    return parse_media(_m3u_body(body).decode("utf-8", "replace"), final)


async def _segment(rel: HlsRelay, url: str) -> bytes:
    """A segment as the relay hands it to TVs: a video-only one gets a silent sound track."""
    body, _, _ = await rel._fetch(url, playlist=False)
    if lacks_sound(body):
        body = await rel._with_silence(url, body)
    return body


def _first_entry(media: _Media, since: float) -> int:
    """The segment covering wall-clock [since]: by the provider's PROGRAM-DATE-TIME, else
    counting EXTINF durations back from the playlist's end (taken as now)."""
    entries = media.entries
    start = time.time() - sum(e.duration for e in entries)
    first = 0
    for i, e in enumerate(entries):
        at = e.pdt_ms / 1000 if e.pdt_ms is not None else start
        if at <= since:
            first = i
        start += e.duration
    return first


async def _record_hls(rec: Recording, rel: HlsRelay, url: str, first: _Media, since: float) -> None:
    media = first
    todo = media.entries[_first_entry(media, since):]
    last_seq: int | None = None
    next_pdt: float | None = None
    failing_since: float | None = None
    try:
        while True:
            gap = False
            for e in todo:
                if last_seq is not None and e.seq > last_seq + 1:
                    gap = True  # segments we never saw (the playlist moved on too fast)
                try:
                    data = await _segment(rel, e.uri)
                except RelayError as err:
                    log.info("time-shift %s: segment %s lost: %s", rec.channel_name, e.seq, err)
                    last_seq, gap = e.seq, True
                    continue
                if e.pdt_ms is not None:
                    pdt = e.pdt_ms
                elif next_pdt is None or gap or e.discontinuity:
                    # No clock from the provider: reckon this segment's real time from how
                    # far it is from the end of the playlist.
                    after = sum(x.duration for x in media.entries if x.seq >= e.seq)
                    pdt = time.time() * 1000 - after * 1000
                else:
                    pdt = next_pdt
                rec.add(data, e.duration, int(pdt), e.discontinuity or gap)
                next_pdt = pdt + e.duration * 1000
                last_seq, gap = e.seq, False
            if media.endlist:
                rec.finish("the channel's playlist ended")
                return
            await asyncio.sleep(max(HLS_POLL_MIN_S, media.target / 2))
            try:
                media = await _fetch_media(rel, url)
                failing_since = None
            except RelayError as err:
                failing_since = failing_since or time.monotonic()
                if time.monotonic() - failing_since > HLS_GIVE_UP_S:
                    rec.finish(f"the provider stopped answering ({err})")
                    return
                todo = []
                continue
            if last_seq is not None and media.entries and media.entries[-1].seq < last_seq:
                # The media sequence went backwards: the channel's stream started over.
                last_seq = None
                todo = media.entries[-1:]
                todo[0].discontinuity = True
                continue
            todo = [e for e in media.entries if last_seq is None or e.seq > last_seq]
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - keep what was recorded rather than lose it all
        log.exception("time-shift %s: recording failed", rec.channel_name)
        rec.finish("error")


async def _start_hls(rec: Recording, rel: HlsRelay, since: float) -> None:
    try:
        url = await _variant_of(rel, rec.lease_id)
        media = await _fetch_media(rel, url)
    except RelayError as e:
        raise CantRecord(f"The provider didn't answer: {e}") from e
    if media.key:
        raise NeverRecord("This channel is encrypted, so it can't be recorded")
    if media.fmp4:
        raise NeverRecord("This channel's format (fragmented MP4) can't be recorded yet")
    if not media.entries:
        raise CantRecord("The channel's playlist is empty")
    rec.relay = rel
    rel.add_recording(rec.lease_id)
    rec.task = asyncio.create_task(
        _record_hls(rec, rel, url, media, since),
        name=f"timeshift hls {rec.lease_id}",
    )


# ---- starting and stopping ---------------------------------------------------------------


def _check_room() -> None:
    if len(recordings) >= MAX_RECORDINGS:
        raise CantRecord("Too many TVs are paused already")
    try:
        ROOT.mkdir(parents=True, exist_ok=True)
        free = _free_bytes(ROOT)
    except OSError as e:
        raise CantRecord(f"The server can't record: {e}") from e
    if free - MIN_FREE_BYTES < MIN_START_BYTES:
        raise CantRecord("The server's disk is too full to record")


def _since(at_ms: int | None) -> float:
    return at_ms / 1000 if at_ms is not None else time.time() - PREROLL_S


async def start_ts(lease, up: Upstream, at_ms: int | None = None) -> Recording:
    """Record a lease's MPEG-TS channel from its (open) upstream, from [at_ms] (wall
    clock), else PREROLL_S ago, as far back as the upstream's recent GOPs go."""
    rec = recordings.get(lease.id)
    if rec is not None:
        return rec
    _check_room()
    rec = Recording(lease.id, (lease.source_id, lease.channel_id, lease.id), lease.channel_name, "ts")
    recordings[lease.id] = rec
    _start_ts(rec, up, _since(at_ms))
    log.info("time-shift: recording %s for %s", lease.channel_name, lease.device_name)
    return rec


async def start_hls(lease, rel: HlsRelay, at_ms: int | None = None) -> Recording:
    """Record a lease's HLS channel through its relay, from the segment covering [at_ms]
    (else PREROLL_S ago), or the playlist's oldest."""
    rec = recordings.get(lease.id)
    if rec is not None:
        return rec
    _check_room()
    rec = Recording(lease.id, (lease.source_id, lease.channel_id, lease.id), lease.channel_name, "hls")
    recordings[lease.id] = rec
    try:
        await _start_hls(rec, rel, _since(at_ms))
    except BaseException:
        rec.stop()
        raise
    log.info("time-shift: recording %s (HLS) for %s", lease.channel_name, lease.device_name)
    return rec


def get(lease_id: str) -> Recording | None:
    return recordings.get(lease_id)


def drop(should_drop) -> None:
    """Stop (and delete) the recordings of every lease for which should_drop(lease_id)."""
    for lid, rec in list(recordings.items()):
        if should_drop(lid):
            rec.stop()


def sweep() -> None:
    """Called every second by the hub: recordings of leases that have ended go."""
    from .slots import slots

    drop(lambda lid: not slots.is_active(lid))


def stop_all() -> None:
    drop(lambda lid: True)


def clean_up() -> None:
    """At startup: recordings from before are of leases that no longer exist."""
    try:
        if ROOT.is_dir():
            for p in ROOT.iterdir():
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
    except OSError as e:
        log.warning("couldn't empty %s: %s", ROOT, e)


def label(lease_id: str) -> str | None:
    rec = recordings.get(lease_id)
    return rec.label() if rec is not None else None
