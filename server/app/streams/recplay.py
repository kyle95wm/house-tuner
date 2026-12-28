"""Playing recordings in a browser (/watch).

A recording is one .ts file with an index of its segments (recorder.py), so its playlist is
byte ranges of that file, and the browser can jump anywhere in it, even while it's still
being recorded. Nothing runs between requests, and no provider's stream is used.

The channels' sound is mostly Dolby, which only Safari plays. For other browsers the
playlist has the sound as a rendition of its own, stereo AAC, and each segment of it is
made when it's asked for: ffmpeg gets just the sound from around that segment. So that the
segments join without a click, all of them are cut from one grid of AAC frames, counted
from the stream's own clock, and each starts encoding a little early (WARM_UP frames, thrown
away) so that it has settled by its first frame.
"""

from __future__ import annotations

import asyncio
import logging
import math
import struct
import time
from dataclasses import dataclass
from pathlib import Path

from .. import nas
from .proxy import _CODEC_TAGS, PTS_WRAP, TS, TsInspector
from .recorder import Seg, first_pts, index_path, playlist, read_index
from .webplay import FFMPEG

log = logging.getLogger("housetuner.recplay")

HEAD = TS * 2000  # enough of a segment to find its tracks and first picture
RATE = 48_000
FRAME = 1024  # samples in an AAC frame
FRAME_TICKS = FRAME * 90_000 // RATE  # ...and in the stream's clock (90 kHz)
WARM_UP = 4
# Someone who fetched part of a recording this lately is watching it (players keep half a
# minute or so in hand).
WATCHING_S = 60.0
DOLBY = ("ac3", "eac3")


@dataclass(frozen=True)
class Tracks:
    """What's in a recording, from the start of each stretch of it."""
    video: str | None  # "h264", "hevc", ...
    video_codec: str | None
    audio: tuple[str, ...]  # the first sound track's codec in each stretch


def _read(path: Path, offset: int, size: int) -> bytes:
    """Raises nas.Unreachable if it's on a NAS that isn't answering."""
    try:
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read(size)
    except FileNotFoundError:
        if not nas.on():
            raise
        data = nas.read(path.name, offset, size)
    return data[:len(data) - len(data) % TS]


def look(path: Path, segs: list[Seg]) -> Tracks:
    """Reads the file: call it in a worker thread."""
    video = codec = None
    audio: list[str] = []
    for i, seg in enumerate(segs):
        if i and not seg.discontinuity:
            continue
        ts = TsInspector()
        ts.inspect(_read(path, seg.offset, min(seg.size, HEAD)))
        video, codec = video or ts.video_type, codec or ts.video_codec
        if ts.audio_tracks:
            audio.append(ts.audio_tracks[0].codec)
    return Tracks(video, codec, tuple(dict.fromkeys(audio)))


# Indexes and tracks of recordings played lately: {path: (index's time and size, ...)}.
_known: dict[Path, tuple[tuple, list[Seg], Tracks]] = {}


def load(path: Path, segs: list[Seg] | None = None, elsewhere: bool = False) -> tuple[list[Seg], Tracks]:
    """A recording's segments and tracks ([segs]: of one being made; [elsewhere]: on the
    NAS). Blocks."""
    if segs is not None:
        starts = tuple(x.offset for x in segs if x.discontinuity)
        stamp: tuple = ("live", bool(segs), starts)
    else:
        try:
            st = index_path(path).stat()
        except OSError:
            return [], Tracks(None, None, ())
        stamp = (st.st_mtime_ns, st.st_size)
    known = _known.get(path)
    if known is not None and known[0] == stamp:
        return (known[1] if segs is None else segs), known[2]
    found = read_index(path, elsewhere) if segs is None else segs
    tracks = look(path, found)
    while len(_known) >= 20:
        _known.pop(next(iter(_known)), None)
    _known[path] = (stamp, found, tracks)
    return found, tracks


def converts(tracks: Tracks, dolby: bool) -> bool:
    """Whether the sound has to be converted for this browser."""
    return any(c not in ("aac", *(DOLBY if dolby else ())) for c in tracks.audio)


def ready(segs: list[Seg], finished: bool) -> list[Seg]:
    """The segments to list: while recording, not the newest, whose sound is partly in the
    one after it."""
    return segs if finished else segs[:-1]


def from_the_start(text: str, finished: bool) -> str:
    """Players join a playlist that's still growing at its end: this one starts at 0."""
    return text if finished else text.replace("#EXTM3U\n", "#EXTM3U\n#EXT-X-START:TIME-OFFSET=0,PRECISE=YES\n", 1)


def video_playlist(segs: list[Seg], finished: bool, uri: str = "video.ts") -> str:
    return from_the_start(playlist(ready(segs, finished), uri, finished), finished)


def sound_playlist(segs: list[Seg], finished: bool) -> str:
    """The same segments, each a file of its own."""
    lines, n = [], 0
    for line in playlist(ready(segs, finished), "", finished).splitlines():
        if line.startswith("#EXT-X-BYTERANGE"):
            continue
        if line == "":
            line, n = f"sound/{n}.aac", n + 1
        lines.append(line)
    return from_the_start("\n".join(lines) + "\n", finished)


def master(tracks: Tracks) -> str:
    codecs = f',CODECS="{tracks.video_codec},{_CODEC_TAGS["aac"]}"' if tracks.video_codec else ""
    return ("#EXTM3U\n#EXT-X-VERSION:4\n#EXT-X-INDEPENDENT-SEGMENTS\n"
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Sound",DEFAULT=YES,AUTOSELECT=YES,URI="sound.m3u8"\n'
            f'#EXT-X-STREAM-INF:BANDWIDTH=8000000{codecs},AUDIO="aud"\nvideo.m3u8\n')


# ---- the sound, a segment at a time --------------------------------------------------------


def _sound_only(data: bytes, keep: set[int]) -> bytes:
    return b"".join(data[off:off + TS] for off in range(0, len(data), TS)
                    if (((data[off + 1] & 0x1F) << 8) | data[off + 2]) in keep)


@dataclass(frozen=True)
class Piece:
    """What to convert for one segment: frames [first, last) of the grid."""
    data: bytes  # the sound's packets
    pid: int | None  # None: no sound here
    first: int
    last: int


def gather(path: Path, segs: list[Seg], n: int) -> Piece:
    """Blocks. Sound is sent a little before or after the picture it goes with, so a
    segment's may be in the ones either side (unless the stream broke off there)."""
    seg = segs[n]
    data = _read(path, seg.offset, seg.size)
    ts = TsInspector()
    ts.inspect(data[:HEAD])
    start = first_pts(data, ts.video_pid)
    pid = ts.audio_tracks[0].pid if ts.audio_tracks else None
    if start is None:
        start = first_pts(data, pid) or 0
    # Within a minute of the clock starting over, ffmpeg counts up to that from below 0.
    if start >= PTS_WRAP - 60 * 90_000:
        start -= PTS_WRAP
    end = None
    parts = [data]
    if n + 1 < len(segs) and not segs[n + 1].discontinuity:
        after = _read(path, segs[n + 1].offset, segs[n + 1].size)
        pts = first_pts(after, ts.video_pid)
        if pts is not None and 0 < (length := (pts - start) % PTS_WRAP) < 60 * 90_000:
            end = start + length
            parts.append(after)
    if end is None:
        end = start + round(seg.duration * 90_000)
    if n and not seg.discontinuity:
        parts.insert(0, _read(path, segs[n - 1].offset, segs[n - 1].size))
    keep = {0, *ts.pmt_pids} | ({pid} if pid is not None else set())
    first = math.ceil(start / FRAME_TICKS)
    return Piece(b"".join(_sound_only(p, keep) for p in parts), pid, first, max(first + 1, math.ceil(end / FRAME_TICKS)))


def command(piece: Piece) -> list[str]:
    began = (piece.first - WARM_UP) * FRAME
    samples = (piece.last - piece.first + WARM_UP + 2) * FRAME
    out = ["-ac", "2", "-c:a", "aac", "-b:a", "160k", "-f", "adts", "pipe:1"]
    head = [FFMPEG, "-hide_banner", "-nostats", "-loglevel", "fatal"]
    if piece.pid is None:
        return [*head, "-f", "lavfi", "-i", f"anullsrc=r={RATE}:cl=stereo", "-af", f"atrim=end_sample={samples}", *out]
    return [
        *head, "-copyts", "-fflags", "+discardcorrupt", "-f", "mpegts", "-i", "pipe:0", "-map", f"0:i:{piece.pid:#x}",
        # On the grid: from its first sample exactly, silence where sound is missing, and
        # as long as it should be.
        "-af", (f"aresample={RATE}:async=1:first_pts={began},asetpts=N/SR/TB,"
                f"apad=whole_len={samples},atrim=end_sample={samples}"), *out,
    ]


def frames(adts: bytes) -> list[bytes]:
    out, i = [], 0
    while i + 7 <= len(adts) and adts[i] == 0xFF and adts[i + 1] & 0xF0 == 0xF0:
        n = ((adts[i + 3] & 3) << 11) | (adts[i + 4] << 3) | (adts[i + 5] >> 5)
        if n < 7 or i + n > len(adts):
            break
        out.append(adts[i:i + n])
        i += n
    return out


def timestamp(first: int) -> bytes:
    """The ID3 tag that says when a segment of bare AAC starts (HLS, section 3.4)."""
    body = b"com.apple.streaming.transportStreamTimestamp\0" + struct.pack(">Q", first * FRAME_TICKS % PTS_WRAP)
    frame = b"PRIV" + struct.pack(">I", len(body)) + b"\0\0" + body
    return b"ID3\x04\0\0" + bytes([0, 0, len(frame) >> 7, len(frame) & 0x7F]) + frame


class CantConvert(Exception):
    pass


async def sound(path: Path, segs: list[Seg], n: int) -> bytes:
    """Segment [n]'s sound, as AAC."""
    piece = await asyncio.to_thread(gather, path, segs, n)
    proc = await asyncio.create_subprocess_exec(
        *command(piece), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        async with asyncio.timeout(20):
            out, err = await proc.communicate(piece.data if piece.pid is not None else None)
    except asyncio.TimeoutError:
        raise CantConvert("ffmpeg took too long") from None
    finally:
        if proc.returncode is None:
            proc.kill()
    # The encoder's first frame is its own run-up: it plays before the first sample.
    made = frames(out)[1 + WARM_UP:][:piece.last - piece.first]
    if not made:
        raise CantConvert(err.decode(errors="replace").strip()[:300] or "no sound came out")
    return timestamp(piece.first) + b"".join(made)


# ---- who is watching -----------------------------------------------------------------------

_watching: dict[str, float] = {}  # browser -> when it last fetched some of a recording


def note(device_id: str) -> None:
    _watching[device_id] = time.monotonic()


def watching() -> int:
    """How many browsers are playing a recording: a deploy or restart waits for them."""
    now = time.monotonic()
    for k in [k for k, t in list(_watching.items()) if now - t > WATCHING_S]:
        _watching.pop(k, None)
    return len(_watching)
