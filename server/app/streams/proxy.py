"""The stream proxy: the server holds a TV's provider connection and passes it on.

For a source in proxy mode, TVs play  https://<server>/api/v1/streams/<lease>/live.ts
instead of the provider's URL, so the provider login never leaves the server. Each
stream opens its own provider connection (an *upstream*); its pause buffer and a
browser's player read from that same connection.

Fast zapping: each upstream keeps the stream from its most recent keyframe in memory
(the *keyframe cache*, normally 0.5-2 s of video), sent first so the player can start
decoding at once instead of waiting for the next keyframe.

Slow players: a reader that falls more than MAX_BEHIND bytes behind is dropped (its
player reconnects).

Linger: when the stream stops, the upstream stays open LINGER_S seconds, so a player
reconnecting costs nothing. A lingering upstream is closed at once if its slot is needed.

Everything here runs on the server's single event loop, so no locks are needed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

import httpx

from . import health
from .hls_relay import HlsRelay

log = logging.getLogger("housetuner.proxy")

TS = 188
SYNC = 0x47
LINGER_S = 5.0
# A browser on HLS segments (webplay.py) that hasn't fetched a playlist for this long has gone.
HLS_GONE_S = 15.0
# How long to keep retrying a provider that refuses or drops us (it may still be counting
# the connection we just closed).
GRACE_S = 6.0
# Drops in a row (each within a minute of connecting) before a channel is given up.
MAX_DROPS = 5
# Keep at most this much in the keyframe cache; longer GOPs just don't get cached.
MAX_GOP = 12 * 1024 * 1024
# A TV this far behind the live stream is dropped and reconnects.
MAX_BEHIND = 24 * 1024 * 1024
# The last few seconds of every channel, whole GOPs, so a pause buffer (timeshift.py) can
# start a little before the pause: a TV plays live.ts some seconds behind what we receive.
# timeshift.PREROLL_S plus a GOP or two, and never more than RECENT_BYTES.
RECENT_S = 14.0
RECENT_BYTES = 32 * 1024 * 1024

VIDEO_TYPES = {0x01: "mpeg1", 0x02: "mpeg2", 0x10: "mpeg4", 0x1B: "h264", 0x24: "hevc"}


@dataclass
class AudioInfo:
    pid: int
    codec: str  # "ac3", "eac3", "aac", "mp2"
    language: str  # ISO 639-2, or ""


_LANG_NAMES = {
    "eng": "English", "spa": "Spanish", "fre": "French", "fra": "French", "ger": "German", "deu": "German",
    "ita": "Italian", "por": "Portuguese", "dut": "Dutch", "nld": "Dutch", "pol": "Polish", "rus": "Russian",
    "ara": "Arabic", "hin": "Hindi", "chi": "Chinese", "zho": "Chinese", "jpn": "Japanese", "kor": "Korean",
}
_CODEC_NAMES = {"ac3": "Dolby", "eac3": "Dolby Digital Plus", "aac": "AAC", "mp2": "MPEG"}
_CODEC_TAGS = {"ac3": "ac-3", "eac3": "ec-3", "aac": "mp4a.40.2", "mp2": "mp4a.40.34"}


def audio_label(a: AudioInfo, n: int) -> str:
    lang = _LANG_NAMES.get(a.language, a.language.upper() if a.language else f"Audio {n}")
    return f"{lang} ({_CODEC_NAMES.get(a.codec, a.codec)})"


def _audio_codec(stype: int, desc: bytes) -> str | None:
    if stype in (0x03, 0x04):
        return "mp2"
    if stype in (0x0F, 0x11):
        return "aac"
    if stype == 0x81:
        return "ac3"
    if stype == 0x87:
        return "eac3"
    if stype == 0x06:
        k = 0
        while k + 1 < len(desc):
            if desc[k] == 0x6A:
                return "ac3"
            if desc[k] == 0x7A:
                return "eac3"
            k += 2 + desc[k + 1]
    return None


def _language(desc: bytes) -> str:
    k = 0
    while k + 1 < len(desc):
        if desc[k] == 0x0A and desc[k + 1] >= 3:
            code = desc[k + 2:k + 5].decode("latin-1").lower()
            return code if code.isalpha() else ""
        k += 2 + desc[k + 1]
    return ""


def _crc32_mpeg(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


class UpstreamFailed(Exception):
    """The provider refused the stream or didn't send anything."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


# ---- MPEG-TS inspection ---------------------------------------------------------------


def _payload(pkt: bytes) -> bytes:
    afc = (pkt[3] >> 4) & 3
    if afc == 2:
        return b""
    start = 4
    if afc == 3:
        start += 1 + pkt[4]
    return pkt[start:] if start < TS else b""


def _section(pkt: bytes) -> bytes:
    """The PSI section in a packet that starts one (PAT/PMT)."""
    p = _payload(pkt)
    if not p:
        return b""
    return p[1 + p[0]:]


@dataclass
class TsInspector:
    """Finds the video stream (PAT -> PMT) and spots packets that start a keyframe."""

    pmt_pids: set[int] = field(default_factory=set)
    video_pid: int | None = None
    video_type: str | None = None
    pat: bytes = b""
    pmt: bytes = b""
    kf_pts: int | None = None  # PTS (90 kHz) of the last keyframe found by inspect()
    # HLS: video and each audio track go in separate segments ("renditions").
    # HLS players can't cope with several audio tracks muxed in one segment (Media3 fails
    # with SampleQueueMappingException), but take alternate audio renditions in their stride.
    pmt_pid: int | None = None
    video_codec: str | None = None  # RFC 6381, e.g. "avc1.64001f" (from the SPS), for CODECS
    audio_tracks: list[AudioInfo] = field(default_factory=list)
    parts: list[tuple[frozenset[int], bytes]] = field(default_factory=list)  # (pids, PMT packet): video, then each audio
    # Per audio pid: the packets of the sound frame (PES) still being sent when the last
    # segment was cut, which start the next segment's audio part instead (see split()).
    carry: dict[int, bytearray] = field(default_factory=dict)

    def split(self, data: bytes) -> list[bytes] | None:
        """A segment (whole packets) as [video, audio 1, audio 2, ...], or None to keep it whole.

        Segments are cut at video keyframes, which falls in the middle of a sound frame
        (an audio PES) more often than not. Players that read each segment on their own
        (Safari) drop a frame cut in two, a click at every cut. So each audio part ends
        before its last PES starts, and that PES opens the next segment's audio part."""
        if not self.parts:
            return None
        heads = [bytearray() for _ in self.parts]  # PAT and PMT
        bodies = [bytearray() for _ in self.parts]
        last_start = [-1] * len(self.parts)  # in bodies[i]: where the last PES starts
        pmt_pid = self.pmt_pid
        for off in range(0, len(data) - TS + 1, TS):
            pid = ((data[off + 1] & 0x1F) << 8) | data[off + 2]
            if pid == pmt_pid:
                if data[off + 1] & 0x40:
                    cc = data[off + 3] & 0x0F
                    for i, (_, pmt) in enumerate(self.parts):
                        (heads[i] if not bodies[i] else bodies[i]).extend(pmt[:3] + bytes([0x10 | cc]) + pmt[4:])
                continue
            pkt = data[off:off + TS]
            for i, (pids, _) in enumerate(self.parts):
                if pid in pids:
                    if pid == 0 and not bodies[i]:
                        heads[i] += pkt
                        continue
                    if i and pid != 0 and data[off + 1] & 0x40:
                        last_start[i] = len(bodies[i])
                    bodies[i] += pkt
        outs = [bytes(heads[0] + bodies[0])]
        for i, (pids, _) in enumerate(self.parts[1:], 1):
            apid = next((x for x in pids if x != 0), None)
            held = self.carry.pop(apid, bytearray())
            if last_start[i] < 0 or (last_start[i] == 0 and not held):
                # No frame starts here (one longer than a segment), or the only one starts
                # the very first segment: send it as it is rather than an empty part.
                outs.append(bytes(heads[i] + held + bodies[i]))
                continue
            outs.append(bytes(heads[i] + held + bodies[i][:last_start[i]]))
            self.carry[apid] = bodies[i][last_start[i]:]
        return outs

    def reset_carry(self) -> None:
        """Timestamps start over (a new provider connection): drop the held-back frames."""
        self.carry.clear()

    def header(self) -> bytes:
        """PAT + PMT, sent ahead of the keyframe cache so a new player can find the streams."""
        return self.pat + self.pmt

    @staticmethod
    def pes_pts(pkt: bytes) -> int | None:
        p = _payload(pkt)
        if len(p) < 14 or p[0:3] != b"\x00\x00\x01" or not p[7] & 0x80:
            return None
        return (((p[9] >> 1) & 7) << 30) | (p[10] << 22) | ((p[11] >> 1) << 15) | (p[12] << 7) | (p[13] >> 1)

    def is_keyframe_start(self, pkt: bytes) -> bool:
        """Call for every packet that starts a PES (payload_unit_start) on the video PID."""
        afc = (pkt[3] >> 4) & 3
        # The muxer's random_access_indicator, when it sets one (still read the SPS below).
        rai = bool(afc & 2 and pkt[4] > 0 and pkt[5] & 0x40)
        p = _payload(pkt)
        if len(p) < 9 or p[0:3] != b"\x00\x00\x01":
            return rai
        es = p[9 + p[8]:]
        vt = self.video_type
        i = es.find(b"\x00\x00\x01")
        while 0 <= i < len(es) - 3:
            b = es[i + 3]
            if vt == "h264" and (b & 0x1F) in (5, 7):  # IDR slice or SPS
                if (b & 0x1F) == 7 and i + 6 < len(es):  # profile, constraints, level
                    self.video_codec = f"avc1.{es[i + 4]:02x}{es[i + 5]:02x}{es[i + 6]:02x}"
                return True
            if vt == "hevc" and ((b >> 1) & 0x3F) in (16, 17, 18, 19, 20, 21, 32, 33):  # IRAP, VPS, SPS
                return True
            if vt in ("mpeg2", "mpeg1") and b == 0xB3:  # sequence header
                return True
            if vt == "mpeg4" and b == 0xB0:  # visual object sequence
                return True
            i = es.find(b"\x00\x00\x01", i + 3)
        return rai

    def inspect(self, data: bytes) -> int | None:
        """Look at a run of whole packets; return the offset of the last keyframe start, if any."""
        found = None
        for off in range(0, len(data), TS):
            b1 = data[off + 1]
            if not b1 & 0x40:  # only packets that start something are interesting
                continue
            pid = ((b1 & 0x1F) << 8) | data[off + 2]
            if pid == 0:
                pkt = data[off:off + TS]
                self.pat = pkt
                self._parse_pat(_section(pkt))
            elif pid in self.pmt_pids:
                pkt = data[off:off + TS]
                if pkt != self.pmt:
                    self.pmt = pkt
                    self.pmt_pid = pid
                    self._parse_pmt(_section(pkt), pkt)
            elif pid == self.video_pid and self.is_keyframe_start(data[off:off + TS]):
                found = off
                self.kf_pts = self.pes_pts(data[off:off + TS])
        return found

    def _parse_pat(self, sec: bytes) -> None:
        if len(sec) < 12 or sec[0] != 0x00:
            return
        end = min(len(sec), 3 + (((sec[1] & 0x0F) << 8) | sec[2])) - 4
        pids = set()
        for i in range(8, end - 3, 4):
            program = (sec[i] << 8) | sec[i + 1]
            if program != 0:
                pids.add(((sec[i + 2] & 0x1F) << 8) | sec[i + 3])
        if pids:
            self.pmt_pids = pids

    def _parse_pmt(self, sec: bytes, pkt: bytes = b"") -> None:
        if len(sec) < 16 or sec[0] != 0x02:
            return
        length = 3 + (((sec[1] & 0x0F) << 8) | sec[2])
        end = min(len(sec), length) - 4
        info_end = 12 + (((sec[10] & 0x0F) << 8) | sec[11])
        i = info_end
        video = None
        audio: list[tuple[int, int, AudioInfo]] = []  # (start, end) of each entry in the section
        while i + 5 <= end:
            stype = sec[i]
            pid = ((sec[i + 1] & 0x1F) << 8) | sec[i + 2]
            entry_end = i + 5 + (((sec[i + 3] & 0x0F) << 8) | sec[i + 4])
            desc = sec[i + 5:entry_end]
            if stype in VIDEO_TYPES and video is None:
                self.video_pid, self.video_type = pid, VIDEO_TYPES[stype]
                video = (i, entry_end, pid)
            elif (codec := _audio_codec(stype, desc)) is not None:
                audio.append((i, entry_end, AudioInfo(pid, codec, _language(desc))))
            i = entry_end
        self.audio_tracks = [a for _, _, a in audio]
        self.parts = []
        if video is None or not audio or length > len(sec) or not pkt:
            return  # a PMT over several packets, or nothing to split: segments stay whole
        pcr = ((sec[8] & 0x1F) << 8) | sec[9]

        def pmt_packet(entry: tuple[int, int], pcr_pid: int) -> bytes:
            body = bytearray(sec[3:info_end])  # program number .. program info
            body[5:7] = bytes([0xE0 | (pcr_pid >> 8), pcr_pid & 0xFF])
            body += sec[entry[0]:entry[1]]
            n = len(body) + 4
            section = bytes([0x02, 0xB0 | (n >> 8), n & 0xFF]) + bytes(body)
            section += _crc32_mpeg(section).to_bytes(4, "big")
            return (pkt[:3] + b"\x10" + b"\x00" + section).ljust(TS, b"\xff")

        # The video keeps the PCR if it carries it; audio-only parts go without (HLS plays
        # by timestamps).
        self.parts = [(frozenset({0, video[2], pcr}), pmt_packet(video[:2], pcr if pcr == video[2] else 0x1FFF))]
        for start, stop, a in audio:
            self.parts.append((frozenset({0, a.pid}), pmt_packet((start, stop), 0x1FFF)))


# ---- HLS segments -----------------------------------------------------------------------------


@dataclass
class Segment:
    seq: int
    data: bytes
    duration: float  # seconds
    pdt_ms: int  # wall clock of its first frame (EXT-X-PROGRAM-DATE-TIME)
    discontinuity: bool = False
    # Split into renditions: [video, audio 1, ...]; data is then the video. None: whole.
    parts: list[bytes] | None = None
    audio: list[AudioInfo] | None = None

    def part(self, n: int) -> bytes | None:
        """0 = video (or the whole segment), 1.. = audio tracks."""
        if self.parts is None:
            return self.data if n == 0 else None
        return self.parts[n] if 0 <= n < len(self.parts) else None


PTS_WRAP = 1 << 33


class Segmenter:
    """Cuts the TS stream into HLS segments at keyframes.
    
    Every segment starts with PAT + PMT + a keyframe, so it plays on its own. Each gets a
    wall-clock time from the video's own timestamps (anchored once to the server clock).
    """

    MIN_FIRST_S = 0.5  # the first segments are short, so playing starts quickly
    MIN_S = 1.5
    KEEP = 12
    MAX_SEGMENT = 24 * 1024 * 1024

    def __init__(self, inspector: TsInspector | None = None):
        self.inspector = inspector  # splits segments into video and audio renditions
        self.segments: deque[Segment] = deque(maxlen=self.KEEP)
        self.seq = 0
        self.building: bytearray | None = None
        self.start_pts: int | None = None
        self.start_wall = 0.0
        self.start_pdt = 0.0
        self.next_pdt: float | None = None  # where the timeline continues (ms)
        self.last_dur_ms = 2000.0
        self.discontinuity = False
        self.ready = asyncio.Event()

    def feed(self, data: bytes, kf: int | None, pts: int | None, header: bytes, now: float | None = None) -> None:
        """[now]: when [data] arrived, for stream replayed from memory (else: now)."""
        now = time.time() if now is None else now
        if kf is None:
            if self.building is not None:
                self.building += data
                if len(self.building) > self.MAX_SEGMENT:
                    self.building = None  # no keyframes coming: wait for the next one
            return
        if self.building is None:
            self._start(header + data[kf:], pts, now)
            return
        dur = self._duration(pts, now)
        if dur >= (self.MIN_FIRST_S if self.seq < 2 else self.MIN_S):
            self.building += data[:kf]
            self._finish(dur)
            self._start(header + data[kf:], pts, now)
        else:
            self.building += data

    def restart(self) -> None:
        """The provider connection restarted: timestamps start over."""
        if self.inspector is not None:
            self.inspector.reset_carry()
        self.building = None
        self.next_pdt = None
        self.discontinuity = True

    def _duration(self, pts: int | None, now: float) -> float:
        if pts is not None and self.start_pts is not None:
            d = ((pts - self.start_pts) % PTS_WRAP) / 90_000
            if 0 < d < 30:
                return d
        return now - self.start_wall

    def _start(self, buf: bytes, pts: int | None, now: float) -> None:
        self.building = bytearray(buf)
        self.start_pts = pts
        self.start_wall = now
        wall_ms = now * 1000
        if self.next_pdt is None:
            self.start_pdt = wall_ms
            return
        # The timeline runs on the video's own durations, but follows the provider's real
        # delivery pace: if it sends slightly slower (or faster) than real time, a fixed
        # timeline would drift away from "now". Nudge it by at most 2.5% of a segment.
        pdt = self.next_pdt
        drift = wall_ms - pdt
        if abs(drift) > 10_000:  # timestamps jumped
            pdt = wall_ms
        else:
            limit = 0.025 * self.last_dur_ms
            pdt += max(-limit, min(limit, drift * 0.25))
        self.start_pdt = pdt

    def edge_lag_ms(self) -> int | None:
        """How far the newest listed segment's end is behind real time (diagnostics)."""
        if not self.segments:
            return None
        last = self.segments[-1]
        return int(time.time() * 1000 - (last.pdt_ms + last.duration * 1000))

    def _finish(self, dur: float) -> None:
        self.next_pdt = self.start_pdt + dur * 1000
        self.last_dur_ms = dur * 1000
        data = bytes(self.building)
        parts = self.inspector.split(data) if self.inspector is not None else None
        self.segments.append(Segment(
            self.seq, parts[0] if parts else data, dur, int(self.start_pdt), self.discontinuity,
            parts=parts, audio=list(self.inspector.audio_tracks) if parts else None,
        ))
        self.discontinuity = False
        self.seq += 1
        self.ready.set()

    def get(self, seq: int) -> Segment | None:
        return next((x for x in self.segments if x.seq == seq), None)

    def audio(self) -> list[AudioInfo] | None:
        """The audio renditions TVs get (from the newest segment), or None: segments are whole."""
        return self.segments[-1].audio if self.segments else None

    def master(self) -> str | None:
        """The master playlist listing the audio tracks, or None when segments are whole."""
        tracks = self.audio()
        if not tracks:
            return None
        lines = ["#EXTM3U", "#EXT-X-VERSION:4", "#EXT-X-INDEPENDENT-SEGMENTS"]
        for n, a in enumerate(tracks, 1):
            attrs = [
                "TYPE=AUDIO", 'GROUP-ID="aud"', f'NAME="{audio_label(a, n)}"',
                f"DEFAULT={'YES' if n == 1 else 'NO'}", "AUTOSELECT=YES", f'URI="a{n}.m3u8"',
            ]
            if a.language:
                attrs.insert(3, f'LANGUAGE="{a.language}"')
            lines.append("#EXT-X-MEDIA:" + ",".join(attrs))
        # CODECS tells the player the video stream has no audio of its own (without it,
        # Media3 also loads the default audio track and can mix them up).
        video = self.inspector.video_codec if self.inspector else None
        codecs = ""
        if video:
            tags = [video] + list(dict.fromkeys(_CODEC_TAGS[a.codec] for a in tracks if a.codec in _CODEC_TAGS))
            codecs = f',CODECS="{",".join(tags)}"'
        lines.append(f'#EXT-X-STREAM-INF:BANDWIDTH=8000000{codecs},AUDIO="aud"')
        lines.append("v.m3u8")
        return "\n".join(lines) + "\n"

    def playlist(self, shift_ms: int = 0, part: int = 0) -> str:
        """A media playlist: [part] 0 = video (or whole segments), n = audio track n.
        [shift_ms]: the TV's clock error, added to every PROGRAM-DATE-TIME."""
        segs = list(self.segments)
        if part:
            segs = [x for x in segs if x.part(part) is not None]
        target = max([1] + [int(x.duration + 0.999) for x in segs])
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{target}",
            f"#EXT-X-MEDIA-SEQUENCE:{segs[0].seq if segs else 0}",
        ]
        for x in segs:
            if x.discontinuity:
                lines.append("#EXT-X-DISCONTINUITY")
            pdt = x.pdt_ms + shift_ms
            t = time.gmtime(pdt // 1000)
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{time.strftime('%Y-%m-%dT%H:%M:%S', t)}.{pdt % 1000:03d}Z")
            lines.append(f"#EXTINF:{x.duration:.3f},")
            lines.append(f"seg/{x.seq}.ts" if part == 0 else f"seg/a{part}/{x.seq}.ts")
        return "\n".join(lines) + "\n"


# ---- viewers and upstreams ---------------------------------------------------------------


class Viewer:
    """A reader of an upstream (the TV's player): its own queue of bytes still to send."""

    def __init__(self, lease_id: str, initial: bytes):
        self.lease_id = lease_id
        self.chunks: deque[bytes] = deque([initial] if initial else [])
        self.pending = len(initial)
        self.wake = asyncio.Event()
        self.closed: str | None = None  # why: "slow", "ended", "restart", "failed"
        if initial:
            self.wake.set()

    def push(self, data: bytes) -> None:
        if self.closed:
            return
        if self.pending > MAX_BEHIND:
            self.close("slow")
            return
        self.chunks.append(data)
        self.pending += len(data)
        self.wake.set()

    def close(self, reason: str) -> None:
        if not self.closed:
            self.closed = reason
            self.wake.set()

    def take(self) -> bytes:
        out = b"".join(self.chunks)
        self.chunks.clear()
        self.pending = 0
        return out


class Upstream:
    """One provider connection, passed on to its readers (the TV, a pause buffer, a browser)."""

    def __init__(
        self, hub: ProxyHub, key: tuple[int, int], url: str, user_agent: str, source_name: str,
        channel_name: str, client: httpx.AsyncClient,
    ):
        self.hub = hub
        self.client = client
        self.key = key
        self.url = url
        self.user_agent = user_agent
        self.source_name = source_name
        self.channel_name = channel_name
        self.viewers: set[Viewer] = set()
        self.hls: dict[str, float] = {}  # lease id -> last playlist fetch (monotonic)
        self.segmenter: Segmenter | None = None
        # Pause buffers (timeshift.py) recording this channel, by lease id. They keep the
        # upstream open with no TV connected: the paused TV's lease still holds its slot.
        self.recorders: dict[str, Segmenter] = {}
        self.ts = TsInspector()
        self.gop: bytearray | None = None  # stream since the last keyframe, PAT/PMT first
        self.gop_pts: int | None = None  # that keyframe's PTS, and when it arrived (time.time())
        self.gop_wall = 0.0
        # Finished GOPs before [gop], oldest first: (arrived, keyframe PTS, bytes from PAT/PMT).
        self.recent: deque[tuple[float, int | None, bytes]] = deque()
        self.recent_bytes = 0
        self.ready: asyncio.Future = asyncio.get_running_loop().create_future()
        self.idle_since: float | None = None
        self.opened_at = time.time()
        self.bytes_in = 0
        self.reconnects = 0
        self.task = asyncio.create_task(self._run(), name=f"upstream {key}")

    # -- state the admin page shows
    def public(self) -> dict:
        return {
            "source": self.source_name,
            "channel": self.channel_name,
            "viewers": len(self.viewers) + len(self.hls),
            "since": int(self.opened_at),
            "mbps": None,
            "lingering": not self.viewers and not self.recorders,
            "recording": len(self.recorders),
        }

    @property
    def lingering(self) -> bool:
        return not self.viewers and not self.hls and not self.recorders

    def _check_idle(self) -> None:
        if self.lingering and self.idle_since is None:
            self.idle_since = time.monotonic()

    def touch_hls(self, lease_id: str) -> Segmenter:
        if self.segmenter is None:
            self.segmenter = Segmenter(self.ts)
            if self.gop is not None:
                # Start from the keyframe cache, timed as if the segmenter had been running
                # when that keyframe came, so the first segment is ready a keyframe sooner.
                self.segmenter._start(bytes(self.gop), self.gop_pts, self.gop_wall)
        self.hls[lease_id] = time.monotonic()
        self.idle_since = None
        return self.segmenter

    def drop_hls(self, lease_id: str) -> None:
        if self.hls.pop(lease_id, None) is not None:
            self._check_idle()

    def add_recorder(self, lease_id: str, rec: Segmenter, since: float | None = None) -> None:
        """Start [rec] from the newest keyframe at or before [since] (wall clock), as far
        back as the recent GOPs go; None: from the keyframe cache."""
        gops = list(self.recent)
        if self.gop is not None:
            gops.append((self.gop_wall, self.gop_pts, bytes(self.gop)))
        if since is not None and gops:
            older = [i for i, g in enumerate(gops) if g[0] <= since]
            gops = gops[older[-1] if older else 0:]
        else:
            gops = gops[-1:]
        for n, (wall, pts, data) in enumerate(gops):
            # Each GOP already starts with PAT + PMT and its keyframe, timed as it arrived.
            if n == 0:
                rec._start(data, pts, wall)
            else:
                rec.feed(data, 0, pts, b"", now=wall)
        self.recorders[lease_id] = rec
        self.idle_since = None

    def _keep_recent(self, now: float) -> None:
        """The finished GOP goes on the recent list; the oldest go past RECENT_S/BYTES."""
        g = bytes(self.gop)
        self.recent.append((self.gop_wall, self.gop_pts, g))
        self.recent_bytes += len(g)
        while self.recent and (self.recent_bytes > RECENT_BYTES or now - self.recent[0][0] > RECENT_S):
            self.recent_bytes -= len(self.recent.popleft()[2])

    def _forget_recent(self) -> None:
        """A GOP went missing (too long, or the connection restarted): older ones no longer join on."""
        self.recent.clear()
        self.recent_bytes = 0

    def drop_recorder(self, lease_id: str) -> None:
        if self.recorders.pop(lease_id, None) is not None:
            self._check_idle()

    def attach(self, lease_id: str) -> Viewer:
        initial = bytes(self.gop) if self.gop else b""
        v = Viewer(lease_id, initial)
        self.viewers.add(v)
        self.idle_since = None
        return v

    def detach(self, v: Viewer) -> None:
        self.viewers.discard(v)
        self._check_idle()

    def close(self, reason: str = "closed") -> None:
        for v in list(self.viewers):
            v.close(reason)
        self.viewers.clear()
        self.hls.clear()
        # Recordings keep what they have (the TV can still watch it) and end there.
        for rec in list(self.recorders.values()):
            rec.upstream_closed(reason)
        self.recorders.clear()
        if not self.ready.done():
            self.ready.set_exception(UpstreamFailed(reason))
            self.ready.exception()  # mark retrieved
        self.task.cancel()
        self.hub._forget(self)

    def _broadcast(self, data: bytes) -> None:
        kf = self.ts.inspect(data)
        if self.segmenter is not None or self.recorders:
            pts, head = self.ts.kf_pts if kf is not None else None, self.ts.header()
            if self.segmenter is not None:
                self.segmenter.feed(data, kf, pts, head)
            for rec in list(self.recorders.values()):
                rec.feed(data, kf, pts, head)
        if kf is not None:
            now = time.time()
            if self.gop is not None:
                self.gop += data[:kf]  # the end of the GOP before
                self._keep_recent(now)
            head = self.ts.header()
            self.gop = bytearray(head) + data[kf:]
            self.gop_pts, self.gop_wall = self.ts.kf_pts, now
        elif self.gop is not None:
            self.gop += data
            if len(self.gop) > MAX_GOP:
                self.gop = None
                self._forget_recent()
        for v in list(self.viewers):
            v.push(data)
            if v.closed:
                self.detach(v)

    async def _run(self) -> None:
        connected_once = False
        failure: UpstreamFailed | None = None
        while True:
            deadline = time.monotonic() + GRACE_S
            delay = 0.3
            while True:
                timed_out = False
                try:
                    await self._stream()
                    failure = UpstreamFailed("the provider ended the stream")
                except UpstreamFailed as e:
                    failure = e
                except httpx.HTTPError as e:
                    timed_out = isinstance(e, httpx.TimeoutException)
                    failure = UpstreamFailed(f"could not reach the provider ({e.__class__.__name__})")
                except asyncio.CancelledError:
                    return
                except Exception as e:  # never leave TVs hanging on a bug
                    log.exception("upstream %s crashed", self.key)
                    failure = UpstreamFailed(f"proxy error: {e.__class__.__name__}")
                if self.got_data:
                    connected_once = True
                    break  # it had been working: start a fresh grace period
                if time.monotonic() + delay > deadline:
                    break
                if failure.status in (404, 410) and not connected_once:
                    self.hub.on_refused(self.key[0])  # is the whole provider down?
                    break  # asking again won't make it there
                if failure.status in (401, 403, 429, 458) or failure.status is None or failure.status >= 500:
                    self.hub.on_refused(self.key[0])
                await asyncio.sleep(delay)
                delay = min(delay * 2, 2.0)
            if self.got_data:
                # Dropped mid-stream. Players can't follow a restarted stream's timestamps,
                # so their connections end and they reconnect (getting a fresh keyframe).
                # A stream that ran for a while before dropping doesn't count against it.
                if time.monotonic() - self.connected_at > 60:
                    self.reconnects = 0
                self.reconnects += 1
                if not timed_out:  # it went quiet: a bad line, not the provider ending it
                    self.hub.on_cut_off(self.key[0])
                if self.lingering:  # (checked before the viewers are let go, below)
                    # Nobody is watching: opening it again would only take a connection from
                    # the channel they changed to.
                    log.info("upstream %s dropped (%s) with nobody watching: closed", self.key, failure)
                    self.close("idle")
                    return
                log.info("upstream %s dropped (%s); reconnecting", self.key, failure)
                self.gop = None
                self._forget_recent()
                if self.segmenter is not None:
                    self.segmenter.restart()  # HLS TVs carry on after a discontinuity
                for rec in list(self.recorders.values()):
                    rec.restart()  # so do recordings
                for v in list(self.viewers):
                    v.close("restart")
                    self.detach(v)
                if self.reconnects > MAX_DROPS:
                    break
                continue
            break
        log.warning("upstream %s gave up: %s (connected before: %s)", self.key, failure, connected_once)
        # Never played: this channel isn't working (not a full or refusing provider).
        if not connected_once and failure.status not in (401, 403, 429, 458):
            health.failed(self.key[1])
        self.close(str(failure))

    got_data = False
    connected_at = 0.0

    async def _stream(self) -> None:
        self.got_data = False
        # Uncompressed, please: some providers' streams come through Cloudflare, which gzips
        # them otherwise. (If one does anyway, aiter_bytes unpacks it.)
        headers = {"User-Agent": self.user_agent, "Accept": "*/*", "Accept-Encoding": "identity",
                   "Connection": "keep-alive"}
        async with self.client.stream("GET", self.url, headers=headers) as r:
            if r.status_code != 200:
                raise UpstreamFailed(f"the provider said HTTP {r.status_code}", r.status_code)
            ctype = r.headers.get("content-type", "")
            if "mpegurl" in ctype.lower() or "text/html" in ctype.lower():
                raise UpstreamFailed(f"the provider sent {ctype}, not a TS stream", 415)
            carry = b""
            async for chunk in r.aiter_bytes():  # as it arrives; a chunk size would wait to fill it
                data = carry + chunk
                # Re-align on the sync byte if needed (start of stream, or corruption).
                if data and data[0] != SYNC:
                    i = data.find(bytes([SYNC]))
                    while i != -1 and i + TS < len(data) and data[i + TS] != SYNC:
                        i = data.find(bytes([SYNC]), i + 1)
                    if i == -1:
                        carry = b""
                        continue
                    data = data[i:]
                whole = len(data) - len(data) % TS
                carry = data[whole:]
                if not whole:
                    continue
                block = data[:whole]
                self.bytes_in += whole
                if not self.got_data:
                    self.got_data = True
                    self.connected_at = time.monotonic()
                    self.hub.on_working(self.key[0])
                    health.working(self.key[1])
                    if not self.ready.done():
                        self.ready.set_result(True)
                self._broadcast(block)
            raise UpstreamFailed("the provider ended the stream")


class ProxyHub:
    """All open upstreams, keyed by (source id, channel id)."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client
        self._vpn_clients: dict[int, httpx.AsyncClient] = {}
        self.upstreams: dict[tuple[int, int], Upstream] = {}
        self.relays: dict[tuple[int, int], HlsRelay] = {}  # HLS channels (see hls_relay.py)
        # A closed relay's links (id -> provider URL) and the TVs that used it: a paused TV
        # comes back with links from before, so they're kept while one of them is still tuned.
        self.relay_ids: dict[tuple[int, int], tuple[OrderedDict, set[str]]] = {}
        self.refused_at: dict[int, float] = {}
        self.on_refused_hook = None  # set by reconcile: poll the provider after a refusal
        self.on_working_hook = None  # set by reconcile: a stream started, so it isn't down
        self.on_cut_off_hook = None  # set by reconcile: is another app using the account?

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            from ..sources.refresh import _ssl_context  # our own cert too, for test playlists

            self._client = httpx.AsyncClient(
                verify=_ssl_context(),
                timeout=httpx.Timeout(connect=8.0, read=20.0, write=10.0, pool=5.0),
                follow_redirects=True,
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=0),
            )
        return self._client

    def client_for(self, via_vpn: int) -> httpx.AsyncClient:
        """The direct client, or one through VPN [via_vpn]'s proxy (1 or 2; True is 1),
        never falling back to direct."""
        if not via_vpn:
            return self.client
        slot = int(via_vpn)
        if slot not in self._vpn_clients:
            from ..sources.refresh import RefreshError, vpn_proxy

            try:
                proxy = vpn_proxy(slot)
            except RefreshError as e:
                raise UpstreamFailed(str(e)) from None
            self._vpn_clients[slot] = httpx.AsyncClient(
                proxy=proxy,
                timeout=httpx.Timeout(connect=8.0, read=20.0, write=10.0, pool=5.0),
                follow_redirects=True,
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=0),
            )
        return self._vpn_clients[slot]

    def _forget(self, up: Upstream) -> None:
        if self.upstreams.get(up.key) is up:
            del self.upstreams[up.key]

    def on_refused(self, source_id: int) -> None:
        self.refused_at[source_id] = time.monotonic()
        if self.on_refused_hook:
            self.on_refused_hook(source_id)

    def on_working(self, source_id: int) -> None:
        if self.on_working_hook:
            self.on_working_hook(source_id)

    def on_cut_off(self, source_id: int) -> None:
        if self.on_cut_off_hook:
            self.on_cut_off_hook(source_id)

    def open_count(self, source_id: int) -> int:
        return sum(1 for k in list(self.upstreams) + list(self.relays) if k[0] == source_id)

    def make_room(self, source_id: int, max_streams: int, keep: tuple[int, int] | None) -> None:
        """Close lingering upstreams of a source so a new one stays within its limit.
        [keep]: the channel about to open (nothing to do if it's already open); None for a
        connection the hub doesn't hold (catch-up)."""
        if keep is not None and (keep in self.upstreams or keep in self.relays):
            return
        both = list(self.upstreams.items()) + list(self.relays.items())
        lingering = sorted(
            (u for k, u in both if k[0] == source_id and u.lingering),
            key=lambda u: u.idle_since or 0,
        )
        while lingering and self.open_count(source_id) >= max_streams:
            u = lingering.pop(0)
            u.close("making room")
            if isinstance(u, HlsRelay):
                self._forget_relay(u)

    def close_channel(self, key: tuple[int, int], reason: str) -> None:
        up = self.upstreams.get(key)
        if up:
            up.close(reason)

    def drop_viewers(self, should_drop, reason: str = "ended") -> None:
        """Disconnect every TV for which should_drop(lease_id) is true (and stop its
        pause-buffer recording, which would otherwise keep its channel open)."""
        from . import fill, recorder, timeshift
        from .slots import slots

        # Only once the lease has ended: a paused TV reconnecting its own stream keeps it.
        timeshift.drop(lambda lid: should_drop(lid) and not slots.is_active(lid))
        recorder.drop(lambda lid: should_drop(lid) and not slots.is_active(lid))
        fill.drop(lambda lid: should_drop(lid) and not slots.is_active(lid))
        for up in list(self.upstreams.values()):
            for v in list(up.viewers):
                if should_drop(v.lease_id):
                    v.close(reason)
                    up.detach(v)
            for lid in list(up.hls):
                if should_drop(lid):
                    up.drop_hls(lid)
        for rel in list(self.relays.values()):
            for lid in list(rel.hls):
                if should_drop(lid):
                    rel.drop_hls(lid)

    def drop_lease(self, lease_id: str, reason: str = "ended") -> None:
        self.drop_viewers(lambda lid: lid == lease_id, reason)

    def _upstream(
        self, key: tuple[int, int], url: str, user_agent: str, max_streams: int,
        source_name: str, channel_name: str, via_vpn: int,
    ) -> Upstream:
        up = self.upstreams.get(key)
        if up is None or up.task.done():
            self.make_room(key[0], max_streams, key)
            client = self.client_for(via_vpn)  # raises if the VPN is wanted but not set up
            up = Upstream(self, key, url, user_agent, source_name, channel_name, client)
            self.upstreams[key] = up
        return up


    def relay(
        self, *, key: tuple[int, int], url: str, user_agent: str, max_streams: int, lease_id: str,
        source_name: str = "", channel_name: str = "", via_vpn: int = 0,
    ) -> HlsRelay:
        """An HLS channel's relay (opened if needed), with this TV marked as watching."""
        rel = self.relays.get(key)
        if rel is None:
            self.make_room(key[0], max_streams, key)
            kept = self.relay_ids.pop(key, None)
            rel = HlsRelay(key, url, user_agent, self.client_for(via_vpn), source_name, channel_name,
                           ids=kept[0] if kept else None)
            if kept:
                rel.leases |= kept[1]
            self.relays[key] = rel
        rel.touch(lease_id)
        return rel

    def _forget_relay(self, rel: HlsRelay) -> None:
        if self.relays.get(rel.key) is rel:
            del self.relays[rel.key]
            self.relay_ids[rel.key] = (rel.ids, set(rel.leases))


    async def join(
        self, *, key: tuple[int, int], url: str, user_agent: str, max_streams: int,
        lease_id: str, source_name: str = "", channel_name: str = "", timeout: float = 15.0,
        via_vpn: int = 0,
    ) -> tuple[Upstream, Viewer]:
        """Attach a TV to a channel's upstream, opening it if needed. Raises UpstreamFailed."""
        up = self._upstream(key, url, user_agent, max_streams, source_name, channel_name, via_vpn)
        v = up.attach(lease_id)
        try:
            await asyncio.wait_for(asyncio.shield(up.ready), timeout)
        except asyncio.TimeoutError:
            up.detach(v)
            if not up.viewers:
                up.close("no data from the provider")
            health.failed(key[1])
            raise UpstreamFailed("the provider didn't send anything") from None
        except UpstreamFailed:
            up.detach(v)
            raise
        return up, v

    async def sweep(self) -> None:
        """Forget HLS TVs that stopped fetching, and close upstreams nobody uses any more."""
        from .slots import slots

        from . import timeshift

        timeshift.sweep()  # recordings of ended leases go first, so their channels can close
        now = time.monotonic()
        for up in list(self.upstreams.values()) + list(self.relays.values()):
            for lid, seen in list(up.hls.items()):
                if now - seen > HLS_GONE_S or not slots.is_active(lid):
                    up.drop_hls(lid)
        for key, rel in list(self.relays.items()):
            rel.leases = {lid for lid in rel.leases if lid in rel.hls or slots.is_active(lid)}
            rel.forget_others(rel.leases)
            if rel.lingering and rel.idle_since is not None and now - rel.idle_since > LINGER_S:
                self._forget_relay(rel)
        for key, (_, leases) in list(self.relay_ids.items()):
            leases = {lid for lid in leases if slots.is_active(lid)}
            if leases:
                self.relay_ids[key] = (self.relay_ids[key][0], leases)
            else:
                del self.relay_ids[key]  # nobody left who could ask for its links
        for up in list(self.upstreams.values()):
            if up.lingering and up.idle_since is not None and now - up.idle_since > LINGER_S:
                up.close("idle")

    async def run_sweeper(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                await self.sweep()
            except Exception:
                log.exception("proxy sweep failed")

    def status(self) -> list[dict]:
        return [u.public() for u in list(self.upstreams.values()) + list(self.relays.values())]

    async def aclose(self) -> None:
        from . import timeshift

        timeshift.stop_all()
        for up in list(self.upstreams.values()):
            up.close("server stopping")
        self.relays.clear()
        self.relay_ids.clear()
        for c in (self._client, *self._vpn_clients.values()):
            if c is not None:
                await c.aclose()
        self._client = None
        self._vpn_clients = {}


hub = ProxyHub()
