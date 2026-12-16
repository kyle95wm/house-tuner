"""HLS segments with several audio tracks: video and each audio track as separate renditions."""

import asyncio

import re

from app.streams import proxy as proxy_module
from app.streams.proxy import Segmenter, TsInspector, _crc32_mpeg, _section, hub

from .conftest import XTREAM_SOURCE
from .test_proxy import PAT, _pkt, _provider
from .test_slots import pair, tune
from .test_segments import frame, key



def _pmt(*entries: bytes, pcr: int = 0x100) -> bytes:
    body = bytes([0x00, 0x01, 0xC1, 0x00, 0x00, 0xE0 | (pcr >> 8), pcr & 0xFF, 0xF0, 0x00]) + b"".join(entries)
    n = len(body) + 4
    sec = bytes([0x02, 0xB0 | (n >> 8), n & 0xFF]) + body
    sec += _crc32_mpeg(sec).to_bytes(4, "big")
    return _pkt(0x1000, b"\x00" + sec, pusi=True, cc=5)


def _es(stype: int, pid: int, desc: bytes = b"") -> bytes:
    return bytes([stype, 0xE0 | (pid >> 8), pid & 0xFF, 0xF0 | (len(desc) >> 8), len(desc) & 0xFF]) + desc


def _lang(code: str) -> bytes:
    return bytes([0x0A, 4]) + code.encode() + b"\x00"


PMT4 = _pmt(
    _es(0x1B, 0x100),
    _es(0x81, 0x101, _lang("eng")),
    _es(0x0F, 0x102, _lang("eng")),
    _es(0x81, 0x103, _lang("spa")),
    _es(0x06, 0x104, bytes([0x7A, 1, 0]) + _lang("fre")),  # E-AC-3 signalled by descriptor
)


def _audio(pid: int, sec: float) -> bytes:
    pts = int(sec * 90_000)
    stamp = bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, ((pts >> 14) & 0xFE) | 1, (pts >> 7) & 0xFF, ((pts << 1) & 0xFE) | 1])
    return _pkt(pid, bytes.fromhex("000001C0 0000 80 80 05") + stamp + b"\x0b\x77", pusi=True)


def key_sps(sec: float) -> bytes:
    """A keyframe that starts with an SPS: H.264 High profile (0x64), level 3.1 (0x1f)."""
    pts = int(sec * 90_000)
    stamp = bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, ((pts >> 14) & 0xFE) | 1, (pts >> 7) & 0xFF, ((pts << 1) & 0xFE) | 1])
    es = bytes.fromhex("00000001 67 64 00 1F AC") + bytes.fromhex("00000001 65 88")
    return _pkt(0x100, bytes.fromhex("000001E0 0000 80 80 05") + stamp + es, pusi=True)


def _pids(data: bytes) -> list[int]:
    return [((data[i + 1] & 0x1F) << 8) | data[i + 2] for i in range(0, len(data), 188)]


def _streams(pmt_pkt: bytes) -> list[tuple[int, int]]:
    sec = _section(pmt_pkt)
    n = 3 + (((sec[1] & 0x0F) << 8) | sec[2])
    assert _crc32_mpeg(sec[:n - 4]).to_bytes(4, "big") == sec[n - 4:n]  # valid CRC
    i, out = 12 + (((sec[10] & 0x0F) << 8) | sec[11]), []
    while i + 5 <= n - 4:
        out.append((sec[i], ((sec[i + 1] & 0x1F) << 8) | sec[i + 2]))
        i += 5 + (((sec[i + 3] & 0x0F) << 8) | sec[i + 4])
    return out


def test_the_inspector_finds_every_audio_track():
    ts = TsInspector()
    ts.inspect(PAT + PMT4)
    assert [(a.pid, a.codec, a.language) for a in ts.audio_tracks] == [
        (0x101, "ac3", "eng"), (0x102, "aac", "eng"), (0x103, "ac3", "spa"), (0x104, "eac3", "fre"),
    ]
    assert len(ts.parts) == 5
    assert _streams(ts.parts[0][1]) == [(0x1B, 0x100)]
    assert _streams(ts.parts[3][1]) == [(0x81, 0x103)]


def test_a_segment_splits_into_video_and_each_audio_track():
    ts = TsInspector()
    ts.inspect(PAT + PMT4)
    seg = PAT + PMT4 + key(0) + _audio(0x101, 0) + _audio(0x102, 0) + _audio(0x103, 0) + _audio(0x104, 0) + frame(0.5)
    parts = ts.split(seg)
    assert _pids(parts[0]) == [0, 0x1000, 0x100, 0x100]
    assert _pids(parts[1]) == [0, 0x1000, 0x101]
    assert _pids(parts[4]) == [0, 0x1000, 0x104]
    # Each part's PMT lists only its own stream and keeps the continuity counter.
    pmt_v, pmt_a3 = parts[0][188:376], parts[3][188:376]
    assert _streams(pmt_v) == [(0x1B, 0x100)] and _streams(pmt_a3) == [(0x81, 0x103)]
    assert pmt_v[3] & 0x0F == PMT4[3] & 0x0F == 5
    # A layout change (one audio track left) is picked up.
    ts.inspect(PAT + _pmt(_es(0x1B, 0x100), _es(0x0F, 0x102, _lang("eng"))))
    assert len(ts.split(seg)) == 2


def test_without_audio_tracks_segments_stay_whole():
    ts = TsInspector()
    ts.inspect(PAT + _pmt(_es(0x1B, 0x100)))
    assert ts.split(PAT + key(0)) is None




def test_codec_read_when_keyframe_flagged_by_muxer():
    """Some channels flag keyframes with the random-access marker: the SPS must still be read."""
    ts = TsInspector()
    ts.inspect(PAT + PMT4)
    p = key_sps(0)
    # Same packet with an adaptation field carrying the random_access_indicator.
    payload = p[4:184]
    flagged = bytes([0x47, 0x41, 0x00, 0x30, 0x03, 0x40, 0xFF, 0xFF]) + payload[:180]
    assert ts.is_keyframe_start(flagged)
    assert ts.video_codec == "avc1.64001f"


def _cont(pid: int) -> bytes:
    """The rest of a sound frame: a packet that doesn't start a PES."""
    return _pkt(pid, b"\xaa" * 20)


def _starts(part: bytes) -> list[bool]:
    """For each audio packet (after PAT and PMT): does it start a PES?"""
    return [bool(part[i + 1] & 0x40) for i in range(0, len(part), 188) if _pids(part[i:i + 188])[0] not in (0, 0x1000)]


def test_a_sound_frame_cut_by_a_segment_moves_whole_to_the_next():
    # Keyframes rarely line up with sound frames: the frame sent across a cut would be
    # split between two segments, and Safari (which reads each on its own) clicks.
    ts = TsInspector()
    ts.inspect(PAT + PMT4)
    head = PAT + PMT4
    one = ts.split(head + key(0) + _audio(0x102, 0) + _cont(0x102) + _audio(0x102, 0.5) + _cont(0x102))
    two = ts.split(head + key(1) + _cont(0x102) + _audio(0x102, 1.0) + _cont(0x102))
    three = ts.split(head + key(2) + _audio(0x102, 1.5) + _cont(0x102))
    aac = 2  # the AAC track's part
    # Each audio part starts with a whole frame, and every frame arrives once, whole.
    assert _starts(one[aac]) == [True, False]  # the frame at 0.5 s waits for its tail
    assert _starts(two[aac]) == [True, False, False]  # 0.5 s, its tail from this segment
    assert _starts(three[aac]) == [True, False]  # 1.0 s; 1.5 s is held for the next
    assert _pids(two[aac])[:2] == [0, 0x1000]  # PAT and PMT still lead
    # Video is cut as before.
    assert _pids(two[0]) == [0, 0x1000, 0x100]
    # A new provider connection drops what was held.
    ts.reset_carry()
    assert _starts(ts.split(head + key(0) + _audio(0x102, 0))[aac]) == [True]
