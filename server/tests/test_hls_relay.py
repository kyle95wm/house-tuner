"""HLS passthrough: proxied channels the provider only offers as HLS."""

import httpx
from sqlalchemy import select

from app.db import session_scope
from app.models import SourceChannel
from app.streams import health, hls_relay
from app.streams.proxy import hub
from app.streams.slots import slots

from .conftest import XTREAM_SOURCE
from .test_slots import pair

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=2000000
hd/index.m3u8?token=abc
"""
MEDIA = """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:7
#EXT-X-KEY:METHOD=AES-128,URI="https://keys.test/k.key"
#EXTINF:6.0,
seg7.ts
#EXTINF:6.0,
/abs/seg8.ts
"""


def _m3u_proxy(admin, max_streams="1"):
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "type": "m3u", "mode": "proxy",
                                           "url": "http://provider.test/playlist.m3u",
                                           "username": "", "password": "", "max_streams": max_streams})
    with session_scope() as s:
        return {c.name: c.id for c in s.scalars(select(SourceChannel))}


def _fake_provider(calls):
    def handler(request: httpx.Request):
        calls.append(str(request.url))
        path = request.url.path
        if path == "/kids1.m3u8" or path == "/movies1.m3u8":
            return httpx.Response(200, text=MASTER, headers={"content-type": "application/vnd.apple.mpegurl"})
        if path == "/hd/index.m3u8":
            return httpx.Response(200, text=MEDIA)
        if path.endswith(".ts"):
            return httpx.Response(200, content=b"\x47" * 188, headers={"content-type": "video/mp2t"})
        if path == "/k.key":
            return httpx.Response(200, content=b"0123456789abcdef")
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_an_hls_channel_is_relayed_without_showing_the_provider(admin, provider):
    hls_relay.cache.__init__()
    ids = _m3u_proxy(admin, max_streams="2")
    calls = []
    hub._client = _fake_provider(calls)
    a, b = pair(admin, 1, "Streamer", 50), pair(admin, 2, "Shield", 50)

    t = admin.post("/api/v1/streams/tune", json={"channel_id": ids["Kids One"]}, headers=a).json()
    assert t["proxied"] and t["url"].endswith("/hls/index.m3u8")
    path = t["url"].split("testserver")[-1]

    master = admin.get(path, headers=a)
    assert master.status_code == 200 and "streams.test" not in master.text and "token" not in master.text
    variant = [x for x in master.text.splitlines() if x and not x.startswith("#")][0]
    assert variant.endswith(".m3u8")
    base = path.rsplit("/", 1)[0]

    media = admin.get(f"{base}/{variant}", headers=a).text
    assert "keys.test" not in media and "seg7" not in media
    segs = [x for x in media.splitlines() if x and not x.startswith("#")]
    assert len(segs) == 2 and all(x.endswith(".ts") for x in segs)
    assert 'URI="' in media and ".key" in media
    assert "#EXT-X-MEDIA-SEQUENCE:7" in media

    r = admin.get(f"{base}/{segs[1]}", headers=a)
    assert r.status_code == 200 and r.content[:1] == b"\x47"
    assert "http://streams.test/abs/seg8.ts" in calls

    # A second TV on the same channel gets its own slot.
    t2 = admin.post("/api/v1/streams/tune", json={"channel_id": ids["Kids One"]}, headers=b).json()
    assert t2["url"].endswith("/hls/index.m3u8")
    before = len(calls)
    base2 = t2["url"].split("testserver")[-1].rsplit("/", 1)[0]
    admin.get(f"{base2}/index.m3u8", headers=b)
    admin.get(f"{base2}/{variant}", headers=b)
    assert admin.get(f"{base2}/{segs[1]}", headers=b).status_code == 200
    assert slots.connections(slots.active(1)) == 2

    # Nothing it wasn't given, and nothing for another TV's lease.
    assert admin.get(f"{base}/deadbeef.ts", headers=a).status_code == 404
    assert admin.get(f"{base}/{segs[1]}", headers=b).status_code == 404


def test_the_provider_refusing_is_reported(admin, provider):
    hls_relay.cache.__init__()
    ids = _m3u_proxy(admin)
    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    a = pair(admin, 1, "Streamer", 50)
    t = admin.post("/api/v1/streams/tune", json={"channel_id": ids["Movies One"]}, headers=a).json()
    r = admin.get(t["url"].split("testserver")[-1], headers=a)
    assert r.status_code == 502 and "403" in r.json()["detail"]["message"]
    assert health.down() == set()  # the account's trouble, not the channel's


def test_a_missing_hls_channel_is_noted_and_a_working_one_cleared(admin, provider):
    hls_relay.cache.__init__()
    ids = _m3u_proxy(admin)
    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    a = pair(admin, 1, "Streamer", 50)
    t = admin.post("/api/v1/streams/tune", json={"channel_id": ids["Movies One"]}, headers=a).json()
    assert admin.get(t["url"].split("testserver")[-1], headers=a).status_code == 502
    assert health.down() == {ids["Movies One"]}

    hls_relay.cache.__init__()
    hub.relays.clear()
    hub._client = _fake_provider([])
    t = admin.post("/api/v1/streams/tune", json={"channel_id": ids["Movies One"]}, headers=a).json()
    assert admin.get(t["url"].split("testserver")[-1], headers=a).status_code == 200
    assert health.down() == set()


def test_ts_channels_of_an_m3u_source_still_use_the_ts_proxy(admin, provider):
    ids = _m3u_proxy(admin)
    a = pair(admin, 1, "Streamer", 50)
    t = admin.post("/api/v1/streams/tune", json={"channel_id": ids["No Group Channel"]}, headers=a).json()
    assert t["url"].endswith("/live.ts")


def test_rewrite_keeps_tags_and_resolves_relative_links():
    rel = hls_relay.HlsRelay((1, 1), "http://p.test/a/index.m3u8", "VLC", None)
    out = rel.rewrite("#EXTM3U\n#EXTINF:4,\n../b/s1.ts?x=1\n", "http://p.test/a/index.m3u8", "")
    rid = out.splitlines()[-1]
    assert rel.ids[rid] == "http://p.test/b/s1.ts?x=1" and rid.endswith(".ts")


def test_a_browser_plays_an_hls_channel_through_the_relay(admin, provider, monkeypatch):
    from app.streams import webplay
    from .conftest import csrf_of

    hls_relay.cache.__init__()
    ids = _m3u_proxy(admin, max_streams="2")
    calls = []
    hub._client = _fake_provider(calls)
    started = []
    monkeypatch.setattr(webplay, "start", lambda *a, **k: started.append(a))
    csrf = csrf_of(admin, "/admin/settings")

    r = admin.post("/watch/api/tune", json={"channel_id": ids["Kids One"]}, headers={"X-CSRF": csrf})
    assert r.status_code == 200, r.text
    d = r.json()
    lid = d["lease_id"]
    assert d["playlist"] == f"/watch/api/streams/{lid}/index.m3u8"
    assert started == []  # no ffmpeg or segmenter: the provider's HLS as it is

    master = admin.get(d["playlist"])
    assert master.status_code == 200 and "streams.test" not in master.text and "token" not in master.text
    variant = [x for x in master.text.splitlines() if x and not x.startswith("#")][0]
    assert variant.startswith("hls/") and variant.endswith(".m3u8")
    base = f"/watch/api/streams/{lid}"
    media = admin.get(f"{base}/{variant}").text
    segs = [x for x in media.splitlines() if x and not x.startswith("#")]
    assert len(segs) == 2 and "seg7" not in media
    seg = admin.get(f"{base}/hls/{segs[1]}")
    assert seg.status_code == 200 and seg.content[:1] == b"\x47"

    # Status and heartbeat treat it as playing; the page lists the player's own sound tracks.
    info = admin.get(f"{base}/info").json()
    assert info["audio"] == [] and info["relayed"] is True and info["error"] is None
    beat = admin.post(f"{base}/heartbeat")
    assert beat.status_code == 200 and beat.json()["error"] is None

    # Only this browser's stream, and only files the relay handed out.
    assert admin.get(f"{base}/hls/deadbeef.ts").status_code == 404
    assert admin.get("/watch/api/streams/nope/hls/x.ts").status_code == 404


def _ts(*inputs: str) -> bytes:
    """A second of MPEG-TS made by ffmpeg from lavfi [inputs] (with timestamps well away
    from zero, as a live stream's are)."""
    import subprocess

    args = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    for i in inputs:
        args += ["-f", "lavfi", "-t", "1", "-i", i]
    args += ["-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-output_ts_offset", "40", "-f", "mpegts", "pipe:1"]
    return subprocess.run(args, capture_output=True, check=True).stdout


def test_a_segment_without_sound_gets_a_silent_track(admin, provider):
    """Pluto TV's video-only ads left the TVs silent for the programme after them."""
    import subprocess

    hls_relay.cache.__init__()
    silent, with_sound = _ts("testsrc=size=160x90:rate=25"), _ts("testsrc=size=160x90:rate=25", "sine=r=48000")
    assert hls_relay.lacks_sound(silent) and not hls_relay.lacks_sound(with_sound)
    assert hls_relay.ts_stream_types(b"\x00" * 4000) is None  # encrypted: left alone

    ids = _m3u_proxy(admin)
    calls = []
    hub._client = _fake_provider(calls)
    real = hub._client._transport.handle_async_request

    async def segments(request):
        if request.url.path.endswith("seg7.ts"):
            return httpx.Response(200, content=silent, headers={"content-type": "video/mp2t"})
        if request.url.path.endswith("seg8.ts"):
            return httpx.Response(200, content=with_sound, headers={"content-type": "video/mp2t"})
        return await real(request)

    hub._client._transport.handle_async_request = segments
    a = pair(admin, 1, "Streamer", 50)
    path = admin.post("/api/v1/streams/tune", json={"channel_id": ids["Kids One"]}, headers=a).json()["url"].split("testserver")[-1]
    base = path.rsplit("/", 1)[0]
    variant = [x for x in admin.get(path, headers=a).text.splitlines() if x and not x.startswith("#")][0]
    seg7, seg8 = [x for x in admin.get(f"{base}/{variant}", headers=a).text.splitlines() if x and not x.startswith("#")]

    fixed = admin.get(f"{base}/{seg7}", headers=a).content
    assert 0x0F in hls_relay.ts_stream_types(fixed)  # AAC added

    def times(data: bytes, stream: str) -> list[str]:
        return subprocess.run(["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", "packet=pts_time",
                               "-of", "csv=p=0", "-"], input=data, capture_output=True, check=True).stdout.decode().split()

    assert times(fixed, "v") == times(silent, "v")  # the video untouched, timestamps and all
    sound = [float(x.strip(",")) for x in times(fixed, "a")]
    video = sorted(float(x.strip(",")) for x in times(fixed, "v"))
    assert video[0] > 40 and abs(sound[0] - video[0]) < 0.05 and abs(sound[-1] - video[-1]) < 0.1  # alongside the video

    assert admin.get(f"{base}/{seg8}", headers=a).content == with_sound  # one with sound is passed on as it came
    assert admin.get(f"{base}/{seg7}", headers=a).content == fixed  # made once, then from the cache
