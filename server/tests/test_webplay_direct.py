"""/watch direct mode: a browser that can play the channel's sound as it is gets the hub's
own segments, with no ffmpeg."""

import asyncio
from collections import deque
import re
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from app.streams import proxy as proxy_module
from app.streams import webplay
from app.streams.proxy import AudioInfo, Segmenter, TsInspector, Upstream, hub
from app.streams.slots import Lease, slots

from .conftest import XTREAM_SOURCE, csrf_of
from .test_proxy import PAT, _provider
from .test_segments import frame
from .test_segment_audio import _audio, _es, _lang, _pids, _pmt, key_sps
from .test_watch import wtune

# H.264, English Dolby, English AAC.
PMT3 = _pmt(_es(0x1B, 0x100), _es(0x81, 0x101, _lang("eng")), _es(0x0F, 0x102, _lang("eng")))


@pytest.fixture
def browser(admin, provider, monkeypatch):
    monkeypatch.setattr(proxy_module, "GRACE_S", 0.3)
    monkeypatch.setattr(webplay, "FFMPEG", "/nonexistent/ffmpeg")  # direct mode must not need it
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "mode": "proxy"})
    admin.csrf = csrf_of(admin, "/admin/settings")

    async def stream():
        yield PAT + PMT3
        for t in range(60):  # a keyframe a second of video, ten a second of real time
            yield key_sps(t) + _audio(0x101, t) + _audio(0x102, t) + frame(t + 0.5)
            await asyncio.sleep(0.1)
        await asyncio.sleep(30)

    hub._client = _provider(stream)
    yield admin
    for ws in list(webplay.streams.values()):
        ws.stop()
    webplay.streams.clear()


def test_a_browser_gets_the_hubs_segments_with_the_aac_track(browser):
    t = wtune(browser)
    assert t.status_code == 200
    base = t.json()["playlist"].rsplit("/", 1)[0]
    master = browser.get(t.json()["playlist"])
    assert master.status_code == 200
    text = master.text
    # Only the AAC track (the second), offered as the one audio rendition.
    assert text.count("#EXT-X-MEDIA:") == 1
    assert 'URI="a2.m3u8"' in text and 'NAME="English (AAC)"' in text
    assert 'CODECS="avc1.64001f,mp4a.40.2"' in text and text.strip().endswith("v.m3u8")

    ws = webplay.streams[t.json()["lease_id"]]
    assert ws.direct and ws.proc is None and not ws.converting

    video = browser.get(f"{base}/v.m3u8").text
    sound = browser.get(f"{base}/a2.m3u8").text
    assert "#EXT-X-START:" in video and "#EXT-X-START:" in sound
    seq = re.findall(r"seg/(\d+)\.ts", video)[0]
    assert f"seg/a2/{seq}.ts" in sound
    v = browser.get(f"{base}/seg/{seq}.ts")
    a = browser.get(f"{base}/seg/a2/{seq}.ts")
    assert v.status_code == a.status_code == 200
    assert set(_pids(v.content)) == {0, 0x1000, 0x100}
    assert set(_pids(a.content)) == {0, 0x1000, 0x102}
    assert browser.get(f"{base}/seg/99999.ts").status_code == 404
    # The browser counts as watching the channel while it plays.
    up = next(iter(hub.upstreams.values()))
    assert ws.lease.id in up.hls and not up.viewers


def test_the_page_reports_its_start_time_and_the_log_says_where_it_went(browser, caplog):
    t = wtune(browser).json()
    assert browser.get(t["playlist"]).status_code == 200
    ws = webplay.streams[t["lease_id"]]
    assert list(ws.marks) == ["provider", "tracks", "segment 1", "playlist"]
    with caplog.at_level("INFO", logger="app.web.watch"):
        r = browser.post(f"/watch/api/streams/{t['lease_id']}/started", json={"ms": 2345})
    assert r.status_code == 200
    line = next(m for m in caplog.messages if "picture after" in m)
    assert "picture after 2.3s" in line and "new provider connection, direct, hls.js" in line
    assert "playlist " in line and "first segments " in line
    assert browser.post("/watch/api/streams/nope/started", json={"ms": 1}).status_code == 404


def test_the_info_says_its_not_converting(browser):
    t = wtune(browser).json()
    info = browser.get(f"/watch/api/streams/{t['lease_id']}/info").json()
    assert info["converting"] is False and len(info["audio"]) == 2


def _ws(tracks, video_type="h264", parts=True, dolby_ok=False, native=False):
    ws = webplay.WebStream.__new__(webplay.WebStream)
    ws.tracks, ws.audio_pid, ws.dolby_ok, ws.native = tracks, None, dolby_ok, native
    ws.lease = SimpleNamespace(id="x")
    ws.upstream = SimpleNamespace(ts=SimpleNamespace(video_type=video_type, parts=[1] if parts else []))
    return ws


def test_when_direct_mode_is_used():
    dolby, aac = AudioInfo(0x101, "ac3", "eng"), AudioInfo(0x102, "aac", "eng")
    assert _ws([dolby, aac]).can_go_direct()  # the AAC track plays as it is
    assert not _ws([dolby]).can_go_direct()  # Dolby needs converting outside Safari
    assert _ws([dolby], dolby_ok=True, native=True).can_go_direct()  # Safari plays Dolby
    # Safari restarts its AAC decoder at every segment of a separate audio rendition (a
    # blip each time), so its AAC goes through ffmpeg; hls.js plays it direct.
    assert not _ws([aac], dolby_ok=True, native=True).can_go_direct()
    assert not _ws([aac], video_type="mpeg2").can_go_direct()  # browsers can't play MPEG-2
    assert not _ws([aac], parts=False).can_go_direct()  # segments not split into renditions
    assert not _ws([]).can_go_direct()


def test_a_new_segmenter_starts_from_the_keyframe_cache():
    async def main():
        up = Upstream.__new__(Upstream)
        up.segmenter, up.hls, up.viewers, up.idle_since, up.recorders = None, {}, set(), None, {}
        up.ts, up.gop, up.gop_pts, up.recent, up.recent_bytes = TsInspector(), None, None, deque(), 0
        up._broadcast(PAT + PMT3 + key_sps(0) + frame(0.5))
        arrived = time.time()
        seg = up.touch_hls("lease")
        assert seg.building is not None and abs(seg.start_wall - arrived) < 0.5
        up._broadcast(key_sps(1))  # the next keyframe ends the first segment
        assert len(seg.segments) == 1 and seg.segments[0].duration == pytest.approx(1.0)

    asyncio.run(main())


def test_without_a_keyframe_cache_the_segmenter_waits_for_one():
    async def main():
        up = Upstream.__new__(Upstream)
        up.segmenter, up.hls, up.viewers, up.idle_since, up.recorders = None, {}, set(), None, {}
        up.ts, up.gop, up.gop_pts, up.recent, up.recent_bytes = TsInspector(), None, None, deque(), 0
        seg = up.touch_hls("lease")
        assert isinstance(seg, Segmenter) and seg.building is None

    asyncio.run(main())


def test_changing_channel_lets_go_of_the_old_one_first(browser, provider):
    """A provider that allows one connection: the browser's channel before is closed before
    the new one opens. (Both were open for a few seconds, and the provider ended the new one.)"""
    first = wtune(browser).json()
    assert browser.get(first["playlist"]).status_code == 200
    source_id = next(iter(hub.upstreams))[0]
    slots.provider_max[source_id] = 1
    provider.max_connections = 1  # what the account check before a tune finds, if it runs
    most = []
    opened = Upstream.__init__

    def opening(self, *a, **kw):
        opened(self, *a, **kw)
        most.append(hub.open_count(source_id))  # before this one is counted
    Upstream.__init__ = opening
    try:
        second = wtune(browser, "102").json()
        assert browser.get(second["playlist"]).status_code == 200
    finally:
        Upstream.__init__ = opened
        slots.provider_max.pop(source_id, None)
    assert most == [0] and hub.open_count(source_id) == 1


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_converted_channel_carries_on_when_the_provider_drops_it(monkeypatch, tmp_path):
    """The provider ends the connection and the hub opens it again: the same playlist goes
    on, after a discontinuity, instead of the page saying the channel stopped."""
    clip = tmp_path / "clip.ts"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=5.1", "-t", "6", "-c:v", "libx264", "-g", "25",
                    "-c:a", "ac3", "-f", "mpegts", str(clip)], check=True)
    data = clip.read_bytes()
    monkeypatch.setattr(webplay, "ROOT", tmp_path / "web")
    monkeypatch.setattr(slots, "is_active", lambda lid: True)

    async def main():
        calls = []

        async def drops():
            for i in range(0, len(data), 188 * 200):
                yield data[i:i + 188 * 200]
                await asyncio.sleep(0.01)

        async def stays():
            async for x in drops():
                yield x
            await asyncio.sleep(30)

        hub._client = _provider(drops, stays, calls=calls)
        lease = Lease("L1", "d", "Laptop", 0, 1, "P", 7, "News", 1, time.time(), time.monotonic(),
                      upstream_url="http://p/7.ts")
        ws = webplay.start(lease)
        try:
            for _ in range(100):
                await asyncio.sleep(0.1)
                text = ws.playlist().read_text() if ws.playlist().is_file() else ""
                if "#EXT-X-DISCONTINUITY\n" in text and sum(ws.durations()) > 7:
                    break
            assert len(calls) == 2 and not ws.error and not ws.task.done()
            assert "#EXT-X-DISCONTINUITY\n" in text and "#EXT-X-ENDLIST" not in text
            names = [x for x in text.splitlines() if x.startswith("s0")]
            assert len(names) == len(set(names)) and names == sorted(names)
            assert all((ws.dir / x).is_file() for x in names)
        finally:
            ws.stop()
            await asyncio.gather(ws.task, return_exceptions=True)
            webplay.streams.clear()
            await hub.aclose()

    asyncio.run(main())


def test_stopping_as_video_arrives_still_stops(monkeypatch, tmp_path):
    """asyncio.wait_for loses a cancel that comes just as its wait ends (Python 3.11): the
    stream carried on, and nothing could stop it."""
    monkeypatch.setattr(webplay, "ROOT", tmp_path / "web")
    monkeypatch.setattr(slots, "is_active", lambda lid: True)
    monkeypatch.setattr(webplay.WebStream, "_command", lambda self, carry_on=False: ["cat"])

    async def main():
        async def stream():
            yield PAT + _pmt(_es(0x1B, 0x100), _es(0x81, 0x101, _lang("eng"))) + key_sps(0)
            await asyncio.sleep(30)

        hub._client = _provider(stream)
        lease = Lease("L1", "d", "Laptop", 0, 1, "P", 7, "News", 1, time.time(), time.monotonic(),
                      upstream_url="http://p/7.ts")
        ws = webplay.start(lease)
        try:
            for _ in range(50):
                await asyncio.sleep(0.1)
                if ws.proc is not None:
                    break
            await asyncio.sleep(0.3)  # all passed on: waiting for more
            assert ws.proc is not None and not ws.task.done()
            [viewer] = ws.upstream.viewers
            viewer.wake.set()
            await asyncio.sleep(0)
            ws.stop()
            done, _ = await asyncio.wait([ws.task], timeout=3)
            assert done, "still running after being stopped"
        finally:
            ws.stop()
            await asyncio.wait([ws.task], timeout=3)
            webplay.streams.clear()
            await hub.aclose()

    asyncio.run(main())
