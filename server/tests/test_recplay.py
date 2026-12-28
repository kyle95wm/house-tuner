"""Recordings in a browser: byte ranges of the file, and Dolby sound made into AAC."""

import array
import asyncio
import math
import shutil
import subprocess

import pytest

from app.streams import recplay
from app.streams.proxy import PTS_WRAP, TS, TsInspector
from app.streams.recorder import RecordingFile, read_index

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
HZ = 440


def make_ts(path, codec="ac3", seconds=12, offset=0.0, channels=2, video="libx264"):
    """A picture with a keyframe a second, and a steady tone (never played out loud)."""
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s=320x180:r=25:d={seconds}",
        "-f", "lavfi", "-i", f"sine=f={HZ}:r=48000:d={seconds}", "-c:v", video, "-g", "25", "-bf", "0",
        "-pix_fmt", "yuv420p", "-c:a", codec, "-ac", str(channels), "-b:a", "192k", "-output_ts_offset", str(offset),
        "-muxdelay", "0.5", "-f", "mpegts", str(path)], check=True)
    return path.read_bytes()


def record(path, *streams, seconds=2):
    """[streams] as the recorder would have saved them: cut at keyframes every [seconds]."""
    f = RecordingFile(path)
    f.open()
    at = 1_700_000_000_000
    for data in streams:
        ts = TsInspector()
        ts.inspect(data[:TS * 100])
        cuts = []
        for off in range(0, len(data), TS):
            if data[off + 1] & 0x40 and ts.inspect(data[off:off + TS]) is not None:
                cuts.append((off, ts.kf_pts))
        cuts = cuts[::seconds]
        for i, (off, pts) in enumerate(cuts):
            end, dur = (cuts[i + 1][0], ((cuts[i + 1][1] - pts) % PTS_WRAP) / 90_000) if i + 1 < len(cuts) else (len(data), seconds)
            f.append(ts.header() + data[off:end], dur, at, i == 0)
            at += round(dur * 1000)
    return read_index(path)


def pcm(aac: bytes) -> array.array:
    out = subprocess.run(["ffmpeg", "-v", "error", "-f", "aac", "-i", "pipe:0", "-ac", "1", "-f", "s16le", "pipe:1"],
                         input=aac, capture_output=True, check=True).stdout
    return array.array("h", out)


def sounds(path, segs):
    async def all_of_them():
        return [await recplay.sound(path, segs, n) for n in range(len(segs))]
    return asyncio.run(all_of_them())


def when(piece: bytes) -> int:
    assert piece[:3] == b"ID3" and b"com.apple.streaming.transportStreamTimestamp\0" in piece[:73]
    return int.from_bytes(piece[65:73], "big")


@needs_ffmpeg
@pytest.mark.parametrize("offset", [0.0, 5000.0, PTS_WRAP / 90_000 - 5.0])  # the last: the clock starts over
def test_dolby_sound_joins_without_a_click(tmp_path, offset):
    path = tmp_path / "a.ts"
    segs = record(path, make_ts(tmp_path / "in.ts", offset=offset, channels=6))
    assert len(segs) == 6
    pieces = sounds(path, segs)
    # Each one starts where the last ended, on the stream's own clock.
    n = [len(recplay.frames(p[73:])) for p in pieces]
    for a, b, count in zip(pieces, pieces[1:], n):
        assert abs((when(b) - when(a)) % PTS_WRAP - count * recplay.FRAME_TICKS) < recplay.FRAME_TICKS
    assert abs(sum(n) * recplay.FRAME / recplay.RATE - 12) < 0.1
    if offset == PTS_WRAP / 90_000 - 5.0:
        return  # (the grid itself has a step there, once every 26 hours)
    # The tone is unbroken: a click would show against the sine that fits it.
    wave = pcm(b"".join(p[73:] for p in pieces))[24_000:-24_000]
    step = 2 * math.pi * HZ / 48_000
    peak = max(abs(x) for x in wave)
    assert peak > 500
    # For a pure tone x[i-1] + x[i+1] = 2 cos(step) x[i].
    worst = max(abs(wave[i - 1] + wave[i + 1] - 2 * math.cos(step) * wave[i]) for i in range(1, len(wave) - 1))
    assert worst < peak * 0.05


@needs_ffmpeg
def test_sound_lines_up_with_the_picture(tmp_path):
    """A tone that starts 3.5 s in still does."""
    src = tmp_path / "in.ts"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=25:d=8", "-f", "lavfi",
        "-i", "sine=f=440:r=48000:d=8,volume='if(lt(t,3.5),0,1)':eval=frame", "-c:v", "libx264", "-g", "25", "-bf", "0",
        "-pix_fmt", "yuv420p", "-c:a", "ac3", "-f", "mpegts", str(src)], check=True)
    path = tmp_path / "a.ts"
    segs = record(path, src.read_bytes())
    pieces = sounds(path, segs)
    data = path.read_bytes()
    ts = TsInspector()
    ts.inspect(data[:TS * 100])
    first_picture = recplay.first_pts(data, ts.video_pid)
    wave = pcm(b"".join(p[73:] for p in pieces))
    peak = max(abs(x) for x in wave)
    tone = next(i for i, x in enumerate(wave) if abs(x) > peak / 4) / 48_000
    # (A decoder without the ID3 tags starts one frame late: its first has no run-up.)
    assert abs((when(pieces[0]) - first_picture) / 90_000 + tone - 3.5) < 0.06


@needs_ffmpeg
def test_a_break_in_the_stream(tmp_path):
    """Either side of a gap the clocks have nothing to do with each other."""
    path = tmp_path / "a.ts"
    segs = record(path, make_ts(tmp_path / "1.ts", seconds=4, offset=9000), make_ts(tmp_path / "2.ts", seconds=4, offset=10))
    assert [x.discontinuity for x in segs] == [False, False, True, False]
    pieces = sounds(path, segs)
    assert when(pieces[2]) / 90_000 < 20 < 9000 < when(pieces[1]) / 90_000
    for p in pieces:
        assert abs(len(recplay.frames(p[73:])) * recplay.FRAME / recplay.RATE - 2) < 0.05


@needs_ffmpeg
def test_what_needs_converting(tmp_path):
    path = tmp_path / "a.ts"
    segs = record(path, make_ts(tmp_path / "1.ts", codec="aac", seconds=2), make_ts(tmp_path / "2.ts", seconds=2))
    segs, tracks = recplay.load(path)
    assert tracks.video == "h264" and tracks.audio == ("aac", "ac3") and tracks.video_codec.startswith("avc1.")
    assert recplay.converts(tracks, dolby=False) and not recplay.converts(tracks, dolby=True)
    master = recplay.master(tracks)
    assert tracks.video_codec in master and 'URI="sound.m3u8"' in master
    video, sound = recplay.video_playlist(segs, True), recplay.sound_playlist(segs, True)
    assert video.count("#EXTINF") == sound.count("#EXTINF") == len(segs)
    assert video.count("#EXT-X-DISCONTINUITY") == sound.count("#EXT-X-DISCONTINUITY") == 1
    assert "BYTERANGE" in video and "BYTERANGE" not in sound and "sound/1.aac" in sound
    # Still recording: not the newest one, and from the beginning rather than the end.
    live = recplay.sound_playlist(segs, False)
    assert live.count("#EXTINF") == len(segs) - 1 and "TIME-OFFSET=0" in live and "ENDLIST" not in live


@needs_ffmpeg
def test_no_sound_at_all_is_silence(tmp_path):
    src = tmp_path / "in.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=25:d=2", "-c:v", "libx264",
                    "-g", "25", "-pix_fmt", "yuv420p", "-f", "mpegts", str(src)], check=True)
    path = tmp_path / "a.ts"
    segs = record(path, src.read_bytes())
    [p] = sounds(path, segs)
    assert len(recplay.frames(p[73:])) > 80 and max(pcm(p[73:])) == 0
    assert not recplay.converts(recplay.load(path)[1], dolby=False)
