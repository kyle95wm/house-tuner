"""Streams for the /watch page: a channel turned into HLS a browser can play.

When the browser can play the channel's sound as it is (AAC, or Dolby in Safari) and the
picture is H.264, it gets HLS segments cut by the proxy hub (proxy.Segmenter): no ffmpeg. This is
"direct" mode. Except AAC in Safari: its own player restarts the AAC decoder at every
segment of a separate audio rendition, a blip every second or two (worst with the
providers' HE-AAC). There, ffmpeg makes plain AAC muxed with the picture, the layout
Safari is built for. Dolby needs no warm-up and stays direct.

Otherwise each browser watching gets its own ffmpeg, fed from its provider connection
(the proxy hub, like a TV on live.ts). ffmpeg copies the picture as
it is (captions travel inside it) and converts the sound to stereo AAC, because only
Safari plays Dolby audio. Its output is a short rolling HLS playlist in a temporary
folder: MPEG-TS segments, or fMP4 for an HEVC picture (Safari can't show HEVC from
MPEG-TS). Both are served by app/web/watch.py.

A stream stops when its lease ends (closed tab: no heartbeat; taken over; another
channel), when ffmpeg fails, or when the provider stops sending.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path

from .proxy import _CODEC_TAGS, AudioInfo, Segmenter, Upstream, UpstreamFailed, audio_label, hub
from .slots import Lease, slots

log = logging.getLogger("housetuner.webplay")

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
ROOT = Path(os.environ.get("WEB_STREAMS_DIR", Path(tempfile.gettempdir()) / "housetuner-web"))
SEGMENT_S = 2
# Segments ready before the page starts playing, and where it starts: at the oldest of
# them. Starting right at the newest left a phone a few seconds in hand, so the first
# hiccup from the provider or the Wi-Fi stalled it.
START_SEGMENTS = 3
# ...or fewer, once they hold this much: segments end at keyframes, and on some 24/7
# channels those are 10 s apart, so even two segments took over 20 s to arrive.
START_SECONDS = 4.0
# s000001.ts (H.264), or init.mp4 and s000001.m4s (HEVC: Safari only plays it from fMP4).
SEGMENT_RE = re.compile(r"^(s\d{6}\.(ts|m4s)|init\.mp4)$")


class WebStream:
    def __init__(self, lease: Lease, audio_pid: int | None = None, dolby_ok: bool = False, native: bool = False):
        self.lease = lease
        self.audio_pid = audio_pid
        self.dolby_ok = dolby_ok
        self.native = native  # the browser's own HLS player (Safari), not hls.js
        # Its own folder: after an audio change the old ffmpeg may still be tidying up.
        self.dir = ROOT / f"{lease.id}-{secrets.token_hex(4)}"
        self.tracks: list[AudioInfo] = []
        self.converting = False  # the sound is being converted to AAC
        self.error = ""
        self.started = time.monotonic()
        self.proc: asyncio.subprocess.Process | None = None
        # Direct mode: the hub's segments instead of ffmpeg's.
        self.direct = False
        self.split = False  # segments cut every SEGMENT_S, not at keyframes (see _command)
        self.upstream: Upstream | None = None
        self.segmenter: Segmenter | None = None
        self.ready = asyncio.Event()  # tracks known (or failed)
        # How long each step of starting took (ms since started), for the log line that
        # says where a slow start went (see timeline()).
        self.marks: dict[str, int] = {}
        self.provider_was_open = False
        self.task = asyncio.create_task(self._run(), name=f"web stream {lease.id}")

    # -- what the page shows
    def audio(self) -> list[dict]:
        cur = self.current_pid()
        return [{"pid": a.pid, "label": audio_label(a, i + 1), "selected": a.pid == cur} for i, a in enumerate(self.tracks)]

    def current_pid(self) -> int | None:
        pids = [a.pid for a in self.tracks]
        if self.audio_pid in pids:
            return self.audio_pid
        if not self.tracks:
            return None
        first = self.tracks[0]
        if first.codec in ("ac3", "eac3") and not self.dolby_ok:
            # The same language in AAC, when the channel sends it, plays without converting.
            same = next((a for a in self.tracks if a.codec == "aac" and a.language == first.language), None)
            if same is not None:
                return same.pid
        return first.pid

    def mark(self, step: str) -> None:
        self.marks.setdefault(step, int((time.monotonic() - self.started) * 1000))

    def durations(self) -> list[float]:
        """The lengths of the segments in the playlist (about one keyframe interval each)."""
        if self.direct:
            n = self.audio_part()
            return [x.duration for x in list(self.segmenter.segments) if x.part(n) is not None]
        try:
            lines = self.playlist().read_text().splitlines()
        except OSError:
            return []
        return [float(x[8:].split(",")[0]) for x in lines if x.startswith("#EXTINF:")]

    def first_durations(self) -> list[float]:
        return [round(d, 1) for d in self.durations()[:3]]

    def ready_to_start(self) -> bool:
        """Enough segments for the page to start with a few seconds in hand."""
        have = self.durations()
        return len(have) >= START_SEGMENTS or sum(have) >= START_SECONDS

    def timeline(self, picture_ms: int | None = None) -> str:
        mode = "direct" if self.direct else ("ffmpeg, converting sound" if self.converting else "ffmpeg")
        steps = ", ".join(f"{k} {v / 1000:.1f}s" for k, v in self.marks.items())
        segs = "+".join(f"{d:g}" for d in self.first_durations()) or "?"
        head = f"picture after {picture_ms / 1000:.1f}s" if picture_ms is not None else "started"
        return (f"{head} ({'open' if self.provider_was_open else 'new'} provider connection, {mode}, "
                f"{'Safari' if self.native else 'hls.js'}): {steps}; first segments {segs}s")

    def playlist(self) -> Path:
        return self.dir / "index.m3u8"

    def start_playlist(self) -> str:
        """The playlist for the page, telling it to start START_SEGMENTS back from the newest
        segment (players only read EXT-X-START when they start). Cut every SEGMENT_S, only
        the first segment surely starts with a keyframe, so the page starts there."""
        return with_start(self.playlist().read_text(), 0 if self.split else START_SEGMENTS)

    def segments_ready(self) -> int:
        return len(self.durations())

    # -- direct mode
    def can_go_direct(self) -> bool:
        ts = self.upstream.ts if self.upstream else None
        track = next((a for a in self.tracks if a.pid == self.current_pid()), None)
        return (
            ts is not None and ts.video_type == "h264" and bool(ts.parts) and track is not None
            and ((track.codec == "aac" and not self.native) or (self.dolby_ok and track.codec in ("ac3", "eac3")))
        )

    def _audio_list(self) -> list[AudioInfo]:
        return (self.segmenter.audio() if self.segmenter else None) or self.tracks

    def audio_part(self) -> int:
        """The rendition (1..) of the chosen sound in the hub's segments."""
        pid = self.current_pid()
        return next((n for n, a in enumerate(self._audio_list(), 1) if a.pid == pid), 1)

    def master(self) -> str:
        """Direct mode's playlist: the video and the chosen sound, as one audio rendition."""
        n = self.audio_part()
        tracks = self._audio_list()
        a = tracks[n - 1] if n <= len(tracks) else None
        codecs = [c for c in (self.upstream.ts.video_codec, _CODEC_TAGS.get(a.codec) if a else None) if c]
        codecs_attr = f',CODECS="{",".join(codecs)}"' if len(codecs) == 2 else ""
        name = audio_label(a, n) if a else "Sound"
        return (
            "#EXTM3U\n#EXT-X-VERSION:4\n#EXT-X-INDEPENDENT-SEGMENTS\n"
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="{name}",DEFAULT=YES,AUTOSELECT=YES,URI="a{n}.m3u8"\n'
            f'#EXT-X-STREAM-INF:BANDWIDTH=8000000{codecs_attr},AUDIO="aud"\nv.m3u8\n'
        )

    async def _run_direct(self, up: Upstream) -> None:
        lease = self.lease
        self.segmenter = up.touch_hls(lease.id)
        self.direct = True
        self.ready.set()
        while True:
            await asyncio.sleep(1.0)
            if hub.upstreams.get(up.key) is not up:
                self.error = "The provider stopped sending this channel"
                return
            if not slots.is_active(lease.id):
                return  # another channel, taken over, stopped, or the tab closed
            up.touch_hls(lease.id)  # keeps this browser on the channel's segments

    # -- running
    def _command(self) -> list[str]:
        pid = self.current_pid()
        track = next((a for a in self.tracks if a.pid == pid), None)
        # Safari gets its AAC re-encoded (see the top): the providers' HE-AAC blips there.
        keep = track is not None and (
            (track.codec == "aac" and not self.native) or (self.dolby_ok and track.codec in ("ac3", "eac3")))
        self.converting = track is not None and not keep
        audio_map = ["-map", f"0:i:{pid:#x}"] if pid is not None else ["-map", "0:a:0?"]
        audio_codec = ["-c:a", "copy"] if keep else ["-c:a", "aac", "-ac", "2", "-b:a", "160k"]
        # HEVC (the providers' 24/7 channels): Safari shows a black picture from HEVC in
        # MPEG-TS, so it goes in fMP4 segments, tagged hvc1 as Apple's players need.
        hevc = self.upstream is not None and self.upstream.ts.video_type == "hevc"
        # Some of them have a keyframe only every 10 s. Cut at keyframes, each segment is
        # that long, appears only once all of it has arrived, and Safari looks for the next
        # one about as rarely: it stalled. So these are cut every SEGMENT_S whatever the
        # keyframes (the page starts at the first segment, which begins with one).
        self.split = hevc
        flags = "delete_segments+omit_endlist+temp_file" + ("+split_by_time" if hevc else "+independent_segments")
        segments = (
            ["-tag:v", "hvc1", "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
             "-hls_segment_filename", str(self.dir / "s%06d.m4s")]
            if hevc else
            ["-hls_segment_type", "mpegts", "-hls_segment_filename", str(self.dir / "s%06d.ts")]
        )
        return [
            FFMPEG, "-hide_banner", "-nostats", "-loglevel", "fatal",
            # Light probing: the stream comes from the keyframe cache, PAT/PMT first, so
            # ffmpeg finds the tracks quickly; waiting longer only delays the first picture.
            "-fflags", "+genpts+discardcorrupt", "-analyzeduration", "500000", "-probesize", "1000000",
            "-f", "mpegts", "-i", "pipe:0",
            "-map", "0:v:0?", *audio_map, "-c:v", "copy", *audio_codec, "-sn", "-dn",
            # The first segments end at the next keyframe, so the page can start sooner (cut by
            # time, they're SEGMENT_S anyway: shorter ones would only scroll the first, with
            # the keyframe the page starts at, out of the playlist).
            "-f", "hls", "-hls_time", str(SEGMENT_S), *([] if hevc else ["-hls_init_time", "0.5"]),
            "-hls_list_size", "8",
            "-hls_flags", flags,
            *segments,
            str(self.playlist()),
        ]

    async def _run(self) -> None:
        lease = self.lease
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True, exist_ok=True)
        up = viewer = None
        stderr_task = None
        try:
            old = hub.upstreams.get((lease.source_id, lease.channel_id, lease.id))
            self.provider_was_open = old is not None and not old.task.done() and old.got_data
            try:
                up, viewer = await hub.join(
                    key=(lease.source_id, lease.channel_id, lease.id),
                    url=lease.upstream_url,
                    user_agent=lease.user_agent,
                    max_streams=slots.capacity(lease.source_id, lease.max_streams) or 1,
                    lease_id=lease.id,
                    source_name=lease.source_name,
                    channel_name=lease.channel_name,
                    via_vpn=lease.via_vpn,
                )
            except UpstreamFailed as e:
                self.error = f"The provider didn't send this channel ({e})"
                return
            self.upstream = up
            self.mark("provider")
            # The tracks are in the PMT, normally among the first packets.
            for _ in range(20):
                if up.ts.video_pid is not None:
                    break
                await asyncio.sleep(0.1)
            self.tracks = list(up.ts.audio_tracks)
            self.mark("tracks")
            if self.can_go_direct():
                up.touch_hls(lease.id)  # before letting go of the byte stream, so it doesn't linger
                up.detach(viewer)
                viewer = None
                await self._run_direct(up)
                return
            self.ready.set()
            self.proc = await asyncio.create_subprocess_exec(
                *self._command(), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            self.mark("ffmpeg")
            stderr_task = asyncio.create_task(self._log_errors())
            checked = time.monotonic()
            while True:
                if viewer.chunks:
                    assert self.proc.stdin is not None
                    self.proc.stdin.write(viewer.take())
                    await self.proc.stdin.drain()
                elif viewer.closed:
                    self.error = "The provider stopped sending this channel" if viewer.closed != "ended" else ""
                    return
                else:
                    viewer.wake.clear()
                    try:
                        await asyncio.wait_for(viewer.wake.wait(), 1.0)
                    except asyncio.TimeoutError:
                        pass
                if self.proc.returncode is not None:
                    self.error = self.error or "Couldn't convert this channel for the browser"
                    return
                if time.monotonic() - checked >= 1.0:
                    checked = time.monotonic()
                    if not slots.is_active(lease.id):
                        return  # another channel, taken over, stopped, or the tab closed
        except (BrokenPipeError, ConnectionResetError):
            self.error = self.error or "Couldn't convert this channel for the browser"
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001 - never leave the page hanging on a bug
            log.exception("web stream %s failed", lease.id)
            self.error = f"Server error: {type(e).__name__}"
        finally:
            if self.error:
                log.warning("web stream for %s (%s) failed: %s", lease.device_name, lease.channel_name, self.error)
                failed[lease.id] = (time.monotonic(), self.error)
                for k in [k for k, (t, _) in failed.items() if time.monotonic() - t > 600]:
                    del failed[k]
            self.ready.set()
            if up is not None and viewer is not None:
                up.detach(viewer)
            # (Not after an audio change: the new stream for this lease holds the same mark.)
            if up is not None and self.direct and streams.get(lease.id) in (None, self):
                up.drop_hls(lease.id)
            await self._stop_ffmpeg()
            if stderr_task:
                stderr_task.cancel()
            shutil.rmtree(self.dir, ignore_errors=True)
            if streams.get(lease.id) is self:
                del streams[lease.id]

    async def _log_errors(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        async for line in self.proc.stderr:
            text = line.decode(errors="replace").strip()
            if text:
                log.warning("ffmpeg (%s, %s): %s", self.lease.device_name, self.lease.channel_name, text[:300])

    async def _stop_ffmpeg(self) -> None:
        p = self.proc
        if p is None or p.returncode is not None:
            return
        try:
            if p.stdin:
                p.stdin.close()
            p.terminate()
            await asyncio.wait_for(p.wait(), 3)
        except (asyncio.TimeoutError, ProcessLookupError):
            try:
                p.kill()
            except ProcessLookupError:
                pass
        except Exception:  # noqa: BLE001
            pass

    def stop(self) -> None:
        self.task.cancel()


streams: dict[str, WebStream] = {}
# Why recent web streams failed (lease id -> (when, message)), so the page can say why.
failed: dict[str, tuple[float, str]] = {}


def start(lease: Lease, audio_pid: int | None = None, dolby_ok: bool = False, native: bool = False) -> WebStream:
    old = streams.get(lease.id)
    if old is not None:
        streams.pop(lease.id, None)
        old.stop()
    ws = WebStream(lease, audio_pid, dolby_ok, native)
    streams[lease.id] = ws
    return ws


def clean_up() -> None:
    """At startup: remove what a previous run left behind."""
    shutil.rmtree(ROOT, ignore_errors=True)


def with_start(text: str, segments: int = START_SEGMENTS) -> str:
    """[text] with an EXT-X-START that begins [segments] segments back from the newest
    (0: at the oldest)."""
    durations = [float(x[8:].split(",")[0]) for x in text.splitlines() if x.startswith("#EXTINF:")]
    if not durations or not text.startswith("#EXTM3U"):
        return text
    back = sum(durations[-segments:] if segments else durations)
    return text.replace("#EXTM3U\n", f"#EXTM3U\n#EXT-X-START:TIME-OFFSET=-{back:.3f},PRECISE=YES\n", 1)
