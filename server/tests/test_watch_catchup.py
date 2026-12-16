"""/watch: past programmes (catch-up) in a browser."""

import asyncio
import shutil
import subprocess
import time
from types import SimpleNamespace

import httpx
import pytest

from app.streams import slots as slots_module
from app.streams import webplay
from app.streams.slots import slots

from .conftest import XTREAM_SOURCE, csrf_of
from .test_devices import paired_headers
from .test_lineup import channel_id
from .test_watch import FakeStream, started, wtune  # noqa: F401 (fixture)


@pytest.fixture
def web_catchup(admin, provider, monkeypatch):
    """Signed in as admin, a proxied provider allowing 1 stream, browsers' streams faked."""
    calls = []

    def start_catchup(lease, native=False):
        ws = FakeStream(lease)
        webplay.streams[lease.id] = ws
        calls.append(ws)
        return ws

    monkeypatch.setattr(webplay, "start_catchup", start_catchup)
    monkeypatch.setattr(slots_module, "TAKEOVER_WAIT_S", 0.2)
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "mode": "proxy", "max_streams": "1"})
    admin.csrf = csrf_of(admin, "/admin/settings")
    admin.catchups = calls
    yield admin
    webplay.streams.clear()


def test_channels_say_how_many_days_they_keep(web_catchup):
    lists = web_catchup.get("/watch/api/lists").json()
    cat = lists["providers"][0]["categories"][0]
    chans = {c["name"]: c for c in web_catchup.get(f"/watch/api/channels?category={cat['id']}").json()["channels"]}
    assert chans["News One"]["catchup_days"] == 7 and chans["News Two"]["catchup_days"] == 0


def test_a_browser_plays_a_past_programme(web_catchup):
    start = int(time.time()) - 3600
    r = wtune(web_catchup, catchup_start=start, catchup_end=start + 1800, catchup_title="Morning News")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["playlist"] == f"/watch/api/streams/{d['lease_id']}/index.m3u8"
    assert d["catchup"] == {"title": "Morning News", "start": start, "end": start + 1800}
    assert "secret" not in r.text
    ws = web_catchup.catchups[0]
    assert ws.lease.catchup_title == "Morning News" and "/timeshift/alice/secret/30/" in ws.lease.upstream_url
    assert "catch-up: Morning News" in web_catchup.get("/admin").text
    # It's a connection of its own: the plan (1 stream) is full, even for live on the same channel.
    tv = paired_headers(web_catchup)
    assert web_catchup.post("/api/v1/streams/tune", headers=tv, json={"channel_id": channel_id("101")}).status_code == 409
    # A past programme isn't sent to a TV (it would play the channel live).
    r = web_catchup.post(f"/watch/api/streams/{d['lease_id']}/send", json={"device_id": "x"},
                         headers={"X-CSRF": web_catchup.csrf})
    assert r.status_code == 409


def test_a_channel_without_an_archive_says_so(web_catchup):
    r = wtune(web_catchup, "102", catchup_start=int(time.time()) - 3600)
    assert r.status_code == 400 and "doesn't keep" in r.json()["message"]
    r = wtune(web_catchup, catchup_start=int(time.time()) - 30 * 86400)
    assert r.status_code == 400 and "keeps only 7 days" in r.json()["message"]
    assert not web_catchup.catchups


def test_going_back_to_live_ends_the_past_programme(web_catchup, started):
    start = int(time.time()) - 3600
    past = wtune(web_catchup, catchup_start=start).json()["lease_id"]
    assert wtune(web_catchup).status_code == 200
    assert not slots.is_active(past)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")
def test_ffmpeg_makes_a_playlist_from_the_start(tmp_path, monkeypatch):
    """The real ffmpeg, fed a short past programme (silent sound) by a fake provider: the
    playlist keeps every segment, ends when the programme does, and starts at the start."""
    ts = tmp_path / "past.ts"
    made = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
         "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "12", "-c:v", "libx264", "-g", "25",
         "-c:a", "aac", "-f", "mpegts", str(ts)], capture_output=True)
    if made.returncode != 0:
        pytest.skip("ffmpeg can't make H.264 here")
    data = ts.read_bytes()

    def handler(request: httpx.Request):
        return httpx.Response(200, headers={"content-type": "video/mp2t"}, content=data)

    monkeypatch.setattr(webplay, "ROOT", tmp_path / "web")
    monkeypatch.setattr(webplay, "CATCHUP_READRATE", "100")
    monkeypatch.setattr(webplay, "room_for_catchup", lambda lease: None)
    monkeypatch.setattr(webplay.hub, "client_for", lambda via_vpn: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    active = {"on": True}
    monkeypatch.setattr(webplay.slots, "is_active", lambda lid: active["on"])
    lease = SimpleNamespace(id="L1", device_name="Owner · Firefox", channel_name="News (catch-up: Morning News)",
                            source_name="Fake", upstream_url="http://provider.test/timeshift/a/b/30/x/101.ts",
                            user_agent="", via_vpn=0)

    async def main():
        ws = webplay.start_catchup(lease)
        for _ in range(300):
            if ws.playlist().is_file() and "#EXT-X-ENDLIST" in ws.playlist().read_text():
                break
            await asyncio.sleep(0.05)
        text = ws.playlist().read_text()
        assert ws.ready_to_start() and not ws.error
        assert "#EXT-X-PLAYLIST-TYPE:EVENT" in text and "#EXT-X-ENDLIST" in text
        assert abs(sum(ws.durations()) - 12) < 1.5  # every segment kept
        assert "#EXT-X-START:TIME-OFFSET=-" in ws.start_playlist()
        assert {p.name for p in ws.dir.iterdir()} >= {"index.m3u8", "s000000.ts"}
        active["on"] = False  # the tab closed: the folder goes
        await asyncio.wait_for(ws.task, 5)
        assert not ws.dir.exists() and "L1" not in webplay.streams

    asyncio.run(main())
