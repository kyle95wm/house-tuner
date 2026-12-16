"""HLS segments cut at keyframes, timed by the video's own clock."""

import asyncio

import re
import time

from app.streams import proxy as proxy_module
from app.streams.proxy import Segmenter, TsInspector, hub

from .conftest import XTREAM_SOURCE
from .test_proxy import PAT, PMT, _pkt, _provider
from .test_slots import pair, tune



def _pes(pts: int, nal: int) -> bytes:
    stamp = bytes([
        0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, ((pts >> 14) & 0xFE) | 1,
        (pts >> 7) & 0xFF, ((pts << 1) & 0xFE) | 1,
    ])
    return _pkt(0x100, bytes.fromhex("000001E0 0000 80 80 05") + stamp + bytes([0, 0, 0, 1, nal, 0x88]), pusi=True)


def key(sec: float) -> bytes:
    return _pes(int(sec * 90_000), 0x65)


def frame(sec: float) -> bytes:
    return _pes(int(sec * 90_000), 0x41)


def test_inspector_reads_the_keyframe_timestamp():
    ts = TsInspector()
    ts.inspect(PAT + PMT)
    assert ts.inspect(frame(0.5) + key(2.0)) == 188
    assert ts.kf_pts == 180_000


def _feed(seg: Segmenter, ts: TsInspector, data: bytes):
    kf = ts.inspect(data)
    seg.feed(data, kf, ts.kf_pts if kf is not None else None, ts.header())


def test_segments_start_on_keyframes_and_carry_the_video_clock():
    async def main():
        ts, seg = TsInspector(), Segmenter()
        _feed(seg, ts, PAT + PMT + frame(0.0))  # before the first keyframe: dropped
        for t in range(0, 12, 1):  # a keyframe every second
            _feed(seg, ts, key(t) + frame(t + 0.5))
        segs = list(seg.segments)
        # The first two are short (quick start), then at least 1.5 s each.
        assert [round(x.duration, 1) for x in segs[:2]] == [1.0, 1.0]
        assert all(x.duration >= 1.5 for x in segs[2:])
        for x in segs:
            assert x.data.startswith(PAT + PMT)  # each plays on its own
            assert x.data[len(PAT + PMT):][:188][4:7] == b"\x00\x00\x01"
        # Program date-times follow the video timestamps.
        # (Here everything "arrives" at once, so the timeline leans back toward real time,
        # but never by more than 2.5% of a segment.)
        for a, b in zip(segs, segs[1:]):
            assert abs((b.pdt_ms - a.pdt_ms) - a.duration * 1000) <= 0.025 * a.duration * 1000 + 1
        pl = seg.playlist()
        assert pl.count("#EXT-X-PROGRAM-DATE-TIME:") == len(segs)
        assert f"#EXT-X-MEDIA-SEQUENCE:{segs[0].seq}" in pl and f"seg/{segs[-1].seq}.ts" in pl

    asyncio.run(main())


def test_a_restart_marks_a_discontinuity():
    async def main():
        ts, seg = TsInspector(), Segmenter()
        _feed(seg, ts, PAT + PMT)
        for t in range(4):
            _feed(seg, ts, key(t))
        seg.restart()
        for t in range(100, 104):  # the provider's clock jumped
            _feed(seg, ts, key(t))
        assert "#EXT-X-DISCONTINUITY" in seg.playlist()

    asyncio.run(main())




def test_the_timeline_follows_a_provider_that_runs_slow():
    """Provider delivers 1.5 s of video every 1.53 s (2% slow): the newest segment must
    not slip further and further behind real time, or TVs can't hold their offset."""

    async def main():
        import time as _time

        ts, seg = TsInspector(), Segmenter()
        clock = [1_000_000.0]
        real_time = _time.time
        try:
            _time.time = lambda: clock[0]
            proxy_module.time.time = _time.time
            _feed(seg, ts, PAT + PMT)
            for i in range(400):  # 10 minutes of video
                _feed(seg, ts, key(i * 1.5))
                clock[0] += 1.53
            lag = seg.edge_lag_ms()
        finally:
            _time.time = real_time
            proxy_module.time.time = real_time
        assert lag is not None and abs(lag) < 2500  # ~one segment; a fixed timeline would be 12 s behind

    asyncio.run(main())




def test_tv_events_show_on_admin(admin, provider):
    """A TV's own reports (errors, restarts, jumps) appear under it, once each, oldest dropped."""
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "mode": "proxy"})
    tv = pair(admin, 1, "Shield", 50)
    now = int(time.time() * 1000)
    ev = [{"seq": 5, "t": now - 4000, "text": "Player error: ERROR_CODE_UNSPECIFIED (SampleQueueMappingException)"},
          {"seq": 6, "t": now - 2000, "text": "Re-tuned: retry 1 after a player error"}]
    assert admin.post("/api/v1/streams/events", json={"device_time_ms": now, "events": ev}, headers=tv).status_code == 200
    # Resent (the TV wasn't sure it arrived) plus one new: only the new one is added.
    t = tune(admin, tv, "101").json()
    ev.append({"seq": 7, "t": now, "text": "Jumped to 8.0 s behind live\x00"})
    assert admin.post(f"/api/v1/streams/{t['lease_id']}/heartbeat", json={"device_time_ms": now, "events": ev}, headers=tv).status_code == 200
    page = admin.get("/admin").text
    assert page.count("SampleQueueMappingException") == 1 and "Re-tuned: retry 1" in page
    assert "What this TV reported" in page and "Jumped to 8.0 s behind live" in page
    assert page.index("Jumped to") < page.index("Re-tuned")  # newest first
    assert "Re-tuned: retry 1" in admin.get("/admin/devices").text
    # A heartbeat for a lease that ended still delivers its events.
    admin.delete(f"/api/v1/streams/{t['lease_id']}", headers=tv)
    admin.post(f"/api/v1/streams/{t['lease_id']}/heartbeat", json={"events": [{"seq": 8, "text": "Stopped"}]}, headers=tv)
    assert "Stopped" in admin.get("/admin/devices").text


def test_tv_events_are_logged_once(admin, provider, caplog):
    """Each report line is logged once, and a run of the same event (a player flapping between
    playing and buffering) is one line with a count, not one each."""
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "mode": "proxy"})
    tv = pair(admin, 1, "Family Room", 50)
    t = tune(admin, tv, "101").json()
    now = int(time.time() * 1000)
    ev = [{"seq": 100 + i, "t": now - 1000 + i, "text": "Stalled 0.0 s"} for i in range(14)]
    ev.append({"seq": 200, "t": now, "text": "Re-tuned: retry 1 after a player error"})
    with caplog.at_level("INFO", logger="housetuner.tv"):
        r = admin.post(f"/api/v1/streams/{t['lease_id']}/heartbeat", json={"device_time_ms": now, "events": ev}, headers=tv)
        assert r.status_code == 200
    lines = [rec.getMessage() for rec in caplog.records if rec.name == "housetuner.tv"]
    assert lines == ["Family Room: Stalled 0.0 s (×14)", "Family Room: Re-tuned: retry 1 after a player error"]
    page = admin.get("/admin/devices").text
    assert page.count("Stalled 0.0 s") == 1 and "(×14)" in page
