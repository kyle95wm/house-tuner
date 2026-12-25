"""Other apps (TiviMate, UHF...): the server as an Xtream Codes provider (app/other_apps.py)."""

import asyncio
import base64
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import app_logins, clips, other_apps, standby
from app.db import session_scope
from app.epg import ingest
from app.models import Device, FavGroup, Source
from app.streams import webplay
from app.streams.slots import slots

from .conftest import XTREAM_SOURCE
from .test_lineup import channel_id
from .test_slots import beat, pair, tune

DETAILS = re.compile(r"<dd>([^<]+)</dd>")


def make_login(admin, name="TiviMate") -> tuple[str, str]:
    r = admin.post_form("/admin/devices/apps/new", {"name": name})
    assert r.status_code == 303 and r.headers["location"] == "/admin/devices?show=apps"
    address, user, password = DETAILS.findall(admin.get("/admin/devices?show=apps").text)
    assert address.endswith(":8790")
    return user, password


@pytest.fixture
def xc(admin, provider, monkeypatch):
    """An app signed in to a server with one direct-mode provider allowing 1 stream."""
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "max_streams": "1"})
    c = TestClient(other_apps.app, base_url="http://192.168.1.20:8790", follow_redirects=False)
    c.user, c.password = make_login(admin)
    c.api = lambda action="", **q: c.get("/player_api.php", params={
        "username": c.user, "password": c.password, **({"action": action} if action else {}), **q}).json()
    other_apps._playing.clear()
    other_apps._refused.clear()
    other_apps._started.clear()
    monkeypatch.setattr(clips, "get", lambda name: f"clip {name}".encode())
    return c


def says(r) -> str:
    """Which clip an app got instead of its channel."""
    assert r.status_code == 200
    m = re.fullmatch(r"clip (\w+)", r.text) or re.search(r"^/clip/(\w+)\.ts$", r.text, re.M)
    return m[1]


@pytest.fixture
def sending(monkeypatch):
    """Stands in for the provider connection: what the app gets while its lease is checked."""
    seen = []

    async def live(lease_id, device):
        async def body():
            seen.append([x.device_name for x in slots.active()])
            yield b"video"
        return StreamingResponse(body(), media_type="video/mp2t")

    monkeypatch.setattr(other_apps.tv_streams, "live", live)
    return seen


def test_account(xc):
    a = xc.api()
    assert a["user_info"]["auth"] == 1 and a["user_info"]["status"] == "Active"
    assert a["server_info"]["url"] == "192.168.1.20" and a["server_info"]["port"] == "8790"
    assert "alice" not in str(a) and "secret" not in str(a)
    # The username's case doesn't matter, and some apps POST.
    r = xc.post("/player_api.php", data={"username": xc.user.upper(), "password": xc.password})
    assert r.json()["user_info"]["auth"] == 1


def test_wrong_logins_get_nothing(xc, admin):
    q = {"username": xc.user, "password": "nope"}
    assert xc.get("/player_api.php", params=q).json() == {"user_info": {"auth": 0}}
    assert xc.get("/player_api.php", params={**q, "action": "get_live_streams"}).json() == {"user_info": {"auth": 0}}
    for path in ("/xmltv.php", "/get.php"):
        assert xc.get(path, params=q).status_code == 403
    assert xc.get(f"/live/{xc.user}/nope/{channel_id('101')}.ts").status_code == 403
    # Someone's account is not a login here, and a login here isn't a TV's token.
    assert xc.get("/player_api.php", params={"username": "admin", "password": "test-admin-pw"}).json()["user_info"]["auth"] == 0
    with session_scope() as s:
        stored = s.scalar(select(Device.token_hash).where(Device.model == app_logins.OTHER_APP))
    for token in (xc.password, stored):
        assert admin.get("/api/v1/lineup", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_the_port_serves_nothing_else(xc):
    for path in ("/admin", "/admin/login", "/api/v1/hello", "/watch", "/healthz", "/docs", "/openapi.json"):
        # (Three parts look like /user/password/stream, so that one is a wrong login.)
        assert xc.get(path).status_code == (403 if path.count("/") == 3 else 404), path


def test_channels_and_favourites(xc, admin):
    with session_scope() as s:
        gid = s.scalar(select(FavGroup.id).where(FavGroup.builtin == "favourites"))
    cid = channel_id("201")
    admin.post_form(f"/admin/favourites/{gid}", {"action": "add", "channel_id": str(cid)})
    with session_scope() as s:
        from app.lineup import set_membership
        set_membership(s, s.get(FavGroup, gid), cid, True)
    cats = xc.api("get_live_categories")
    assert [c["category_name"] for c in cats] == ["Favourites", "News", "Sports"]
    streams = xc.api("get_live_streams")
    assert [x["name"] for x in streams] == ["Sports One", "News One", "News Two", "Sports One"]
    ids = [x["stream_id"] for x in streams]
    assert len(set(ids)) == 4 and max(ids) < 2**31  # a favourite has a number of its own
    assert other_apps._channel_id(f"{ids[0]}.ts") == other_apps._channel_id(ids[3]) == cid
    news = xc.api("get_live_streams", category_id=cats[1]["category_id"])
    assert [(x["name"], x["tv_archive"], x["tv_archive_duration"]) for x in news] == [("News One", 1, 7), ("News Two", 0, 0)]
    assert xc.api("get_vod_streams") == xc.api("get_series") == []


def test_excluded_channels_and_other_peoples_sources_stay_out(xc, admin):
    with session_scope() as s:
        s.scalar(select(Source)).household = False
    assert xc.api("get_live_streams") == [] == xc.api("get_live_categories")
    assert xc.get(f"/live/{xc.user}/{xc.password}/{channel_id('101')}.ts").status_code == 404


def _fetch_guide():
    with session_scope() as s:
        sid = s.scalar(select(Source.id))
    asyncio.run(ingest.refresh_guide(sid))


def test_guide(xc):
    _fetch_guide()
    news = next(x for x in xc.api("get_live_streams") if x["name"] == "News One")
    r = xc.get("/xmltv.php", params={"username": xc.user, "password": xc.password})
    tv = ET.fromstring(r.content)
    assert news["epg_channel_id"] in {c.get("id") for c in tv.iter("channel")}
    mine = [p for p in tv.iter("programme") if p.get("channel") == news["epg_channel_id"]]
    assert {"News at -10", "News at 0", "News at 10"} <= {p.findtext("title") for p in mine}  # past ones too: it keeps them

    now = xc.api("get_short_epg", stream_id=news["stream_id"], limit="2")["epg_listings"]
    assert [base64.b64decode(p["title"]).decode() for p in now] == ["News at 0", "News at 1"]
    whole = xc.api("get_simple_data_table", stream_id=news["stream_id"])["epg_listings"]
    assert sum(p["now_playing"] for p in whole) == 1 and whole[0]["has_archive"] == 1
    assert xc.api("get_short_epg", stream_id="junk") == {"epg_listings": []}


def test_guide_text_is_safe_xml():
    made = {1: {'a"<&': ("A & <B>\x01", 'http://x/?a=1&b="2"', 0)}}
    tv = ET.fromstring("".join(other_apps._xmltv(made)))
    assert tv.find("channel").get("id") == '1.a"<&' and tv.findtext("channel/display-name") == "A & <B>"


def test_m3u(xc):
    text = xc.get("/get.php", params={"username": xc.user, "password": xc.password, "type": "m3u_plus"}).text
    assert text.startswith('#EXTM3U url-tvg="http://192.168.1.20:8790/xmltv.php?')
    assert f"http://192.168.1.20:8790/live/{xc.user}/{xc.password}/{channel_id('101')}.ts" in text
    assert 'group-title="News"' in text and text.count('catchup="default"') == 1
    assert "provider.test" not in text and "alice" not in text


@pytest.mark.parametrize("form", ["/live/{u}/{p}/{c}.ts", "/{u}/{p}/{c}", "/{u}/{p}/{c}.ts"])
def test_playing_holds_a_stream_only_while_connected(xc, sending, form):
    r = xc.get(form.format(u=xc.user, p=xc.password, c=channel_id("101")))
    assert (r.status_code, r.content, r.headers["content-type"]) == (200, b"video", "video/mp2t")
    assert sending == [["TiviMate"]]
    assert slots.active() == []


def test_looking_with_head_uses_no_stream(xc, sending):
    path = f"/live/{xc.user}/{xc.password}/{channel_id('101')}.ts"
    assert xc.head(path).status_code == 200 and sending == [] and slots.active() == []
    assert xc.head(path.replace(xc.password, "nope")).status_code == 403


def test_a_full_provider_refuses_the_app_and_leaves_the_tv_alone(xc, admin, sending):
    tv = pair(admin, 1, "Living Room", 10)
    lease = tune(admin, tv, "102").json()["lease_id"]
    for ext in ("ts", "m3u8"):
        assert says(xc.get(f"/live/{xc.user}/{xc.password}/{channel_id('101')}.{ext}")) == "full"
    assert beat(admin, tv, lease).status_code == 200 and sending == []


def test_a_failed_start_frees_the_stream(xc, monkeypatch):
    async def live(lease_id, device):
        raise HTTPException(502, {"reason": "provider_failed"})
    monkeypatch.setattr(other_apps.tv_streams, "live", live)
    assert says(xc.get(f"/live/{xc.user}/{xc.password}/{channel_id('101')}.ts")) == "broken"
    assert slots.active() == []


def test_a_stream_ends_with_its_lease_even_when_the_app_isnt_reading(xc, admin):
    """A paused app holds its connection open: a takeover must still free the provider."""
    closed = []

    async def main():
        with session_scope() as s:
            d = s.scalar(select(Device).where(Device.model == app_logins.OTHER_APP))
        lease, _ = slots.acquire(device_id=d.id, device_name=d.name, priority=50, source_id=1, source_name="Main",
                                 max_streams=1, channel_id=1, channel_name="x", channel_number=1, upstream_url="http://p/1.ts",
                                 catchup_title="News")

        async def body():
            try:
                while True:
                    yield b"x"
            finally:
                closed.append(True)

        async def send(message):
            if message["type"] == "http.response.body":
                await asyncio.sleep(3600)  # not reading

        async def receive():
            await asyncio.sleep(3600)

        r = asyncio.create_task(other_apps._Stream(lease, body())({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send))
        await asyncio.sleep(0.2)
        assert slots.is_active(lease.id) and not r.done()
        slots.stop(lease.id)
        await asyncio.wait_for(r, 5)

    asyncio.run(main())
    assert closed == [True] and slots.active() == []


def test_catch_up(xc, monkeypatch):
    _fetch_guide()
    asked = []

    async def catchup_stream(lease_id, request, device):
        asked.append(slots.get_active(lease_id, device.id))

        async def body():
            yield b"past"
        return StreamingResponse(body(), status_code=206, headers={"content-range": "bytes 0-3/4", "content-length": "4"})

    monkeypatch.setattr(other_apps.tv_streams, "catchup_stream", catchup_stream)
    start = int(time.time()) // 3600 * 3600 - 5 * 3600
    when = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%d:%H-%M")
    r = xc.get(f"/timeshift/{xc.user}/{xc.password}/60/{when}/{channel_id('101')}.ts")
    assert (r.status_code, r.content, r.headers["content-range"]) == (206, b"past", "bytes 0-3/4")
    assert asked[0].catchup_title == "News at -5"
    # Asked of the provider in its own time zone (Toronto), whatever the app was told.
    assert re.search(r"/timeshift/alice/secret/60/[\d-]+:\d\d-00/101\.ts$", asked[0].upstream_url)
    assert when not in asked[0].upstream_url
    assert xc.get("/streaming/timeshift.php", params={"username": xc.user, "password": xc.password, "stream": channel_id("101"),
                                                      "start": when.replace(":", "_"), "duration": "60"}).status_code == 206
    # Channels that keep nothing, and addresses that make no sense.
    assert xc.get(f"/timeshift/{xc.user}/{xc.password}/60/{when}/{channel_id('102')}.ts").status_code == 404
    assert xc.get(f"/timeshift/{xc.user}/{xc.password}/60/soon/{channel_id('101')}.ts").status_code == 400
    assert slots.active() == []


def test_hls_asked_for_again_is_the_same_stream(xc, monkeypatch):
    calls = []
    monkeypatch.setattr(webplay, "start", lambda lease, **kw: calls.append(lease.id))
    path = f"/live/{xc.user}/{xc.password}/{channel_id('101')}.m3u8"
    first, again = xc.get(path), xc.get(path)
    assert first.status_code == 302 and first.headers["location"] == again.headers["location"] == f"/hls/{calls[0]}/index.m3u8"
    assert len(calls) == 1 and len(slots.active()) == 1
    xc.get(path.replace(str(channel_id("101")), str(channel_id("102"))))
    assert len(calls) == 2 and [x.id for x in slots.active()] == [calls[1]]
    assert xc.get(first.headers["location"]).status_code == 404  # that one has ended


def test_a_tvs_stream_cant_be_fetched_here(xc, admin):
    lease = tune(admin, pair(admin, 1, "Living Room", 50), "101").json()["lease_id"]
    assert xc.get(f"/hls/{lease}/index.m3u8").status_code == 404


def test_the_backup_only_streams_while_the_main_server_is_down(xc, sending, monkeypatch):
    path = f"/live/{xc.user}/{xc.password}/{channel_id('101')}.ts"
    monkeypatch.setattr(standby, "is_standby", lambda: True)
    monkeypatch.setattr(standby, "primary_up", lambda: True)
    assert says(xc.get(path)) == "backup"
    monkeypatch.setattr(standby, "primary_up", lambda: False)
    assert xc.get(path).status_code == 200


def test_stop_keeps_the_app_from_reconnecting_for_a_minute(xc, admin, sending, monkeypatch):
    monkeypatch.setattr(webplay, "start", lambda lease, **kw: None)
    now = [1000.0]
    monkeypatch.setattr(slots, "clock", lambda: now[0])
    path = f"/live/{xc.user}/{xc.password}/{channel_id('101')}"
    assert xc.get(path + ".m3u8").status_code == 302
    for page in ("/admin", "/admin/devices?show=apps"):  # nothing to type: apps can't show it
        text = admin.get(page).text
        assert "/stop" in text and "stop-message" not in text
    tv = pair(admin, 1, "Living Room", 50)
    r = admin.post_form(f"/admin/streams/{slots.active()[0].id}/stop")
    assert r.status_code == 303 and "play anything for a minute" in admin.get("/admin").text
    assert says(xc.get(path + ".m3u8")) == says(xc.get(path + ".ts")) == "stopped"
    assert says(xc.get(f"/live/{xc.user}/{xc.password}/{channel_id('102')}.ts")) == "stopped"
    assert slots.active() == [] and xc.api()["user_info"]["auth"] == 1  # the lineup still loads
    lease = tune(admin, tv, "101").json()["lease_id"]  # nobody else is held back
    admin.post_form(f"/admin/streams/{lease}/stop")
    assert tune(admin, tv, "101").status_code == 200  # nor a TV that was stopped
    slots.reset()
    assert xc.get(path + ".m3u8").status_code == 302
    admin.post_form(f"/admin/streams/{slots.active()[0].id}/stop")
    now[0] += 61
    assert xc.get(path + ".ts").status_code == 200


def test_an_app_that_keeps_retrying_after_stop_stays_stopped(xc, admin, sending, monkeypatch):
    monkeypatch.setattr(webplay, "start", lambda lease, **kw: None)
    now = [1000.0]
    monkeypatch.setattr(slots, "clock", lambda: now[0])
    path = f"/live/{xc.user}/{xc.password}/{channel_id('101')}"
    other = f"/live/{xc.user}/{xc.password}/{channel_id('102')}.ts"

    def stop():
        assert xc.get(path + ".m3u8").status_code == 302
        admin.post_form(f"/admin/streams/{slots.active()[0].id}/stop")

    stop()
    for _ in range(8):  # each time the clip ends, long past the minute
        now[0] += 21
        assert says(xc.get(path + ".ts")) == "stopped"
    assert xc.get(other).content == b"video"  # someone picked another channel
    stop()
    now[0] += 55
    assert says(xc.get(path + ".ts")) == "stopped"
    now[0] += 40  # it gave up; someone came back to it
    assert xc.get(path + ".ts").content == b"video"


def test_an_app_that_lost_its_stream_is_told_so(xc, admin, monkeypatch):
    monkeypatch.setattr(webplay, "start", lambda lease, **kw: None)
    now = [1000.0]
    monkeypatch.setattr(slots, "clock", lambda: now[0])
    path = f"/live/{xc.user}/{xc.password}/{channel_id('101')}.m3u8"
    assert xc.get(path).status_code == 302
    app_lease = slots.active()[0]
    slots.acquire(device_id="tv", device_name="Living Room", priority=90, source_id=app_lease.source_id,
                  source_name="Main", max_streams=1, channel_id=2, channel_name="x", channel_number=2,
                  upstream_url="http://p/2.ts", takeover_lease_id=app_lease.id)
    assert app_lease.ended_reason == "taken_over"
    assert says(xc.get(path)) == "taken_over"
    now[0] += 61
    slots.acquire(device_id="tv", device_name="Living Room", priority=90, source_id=app_lease.source_id,
                  source_name="Main", max_streams=1, channel_id=2, channel_name="x", channel_number=2,
                  upstream_url="http://p/2.ts")
    assert says(xc.get(path)) == "full"


def test_hls_that_never_starts_says_so_but_a_hiccup_doesnt(xc, monkeypatch):
    monkeypatch.setattr(webplay, "start", lambda lease, **kw: None)
    works = [False]

    async def playlist(lease_id, v):
        if works[0]:
            return Response("#EXTM3U")
        raise HTTPException(502, {"reason": "failed"})

    monkeypatch.setattr(other_apps.watch, "playlist", playlist)
    path = f"/live/{xc.user}/{xc.password}/{channel_id('101')}.m3u8"
    assert says(xc.get(xc.get(path).headers["location"])) == "broken" and slots.active() == []
    index = xc.get(path).headers["location"]
    works[0] = True
    assert xc.get(index).text == "#EXTM3U"
    works[0] = False
    assert xc.get(index).status_code == 502 and len(slots.active()) == 1  # the app tries again


def test_without_clips_apps_are_refused_as_before(xc, admin, monkeypatch):
    monkeypatch.setattr(clips, "get", lambda name: None)
    tune(admin, pair(admin, 1, "Living Room", 10), "102")
    assert xc.get(f"/live/{xc.user}/{xc.password}/{channel_id('101')}.ts").status_code == 403
    assert xc.get("/clip/full.ts").status_code == xc.get("/clip/nope.ts").status_code == 404


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_the_clips_are_real_video():
    data = clips._make("broken")  # the one with an apostrophe
    assert data and len(data) % 188 == 0 and data[0] == 0x47
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name:format=duration", "-of", "csv=p=0", "-"],
                         input=data, capture_output=True, check=True).stdout.decode()
    assert "h264" in out and "aac" in out


def test_a_clip_is_sent_about_as_fast_as_it_plays(monkeypatch):
    slept = []

    async def sleep(s):
        slept.append(s)

    monkeypatch.setattr(clips.asyncio, "sleep", sleep)
    data = bytes(188 * 1000)

    async def main():
        return [x async for x in clips.paced(data)]

    parts = asyncio.run(main())
    assert b"".join(parts) == data and all(len(x) % 188 == 0 for x in parts)
    assert clips.SECONDS - clips.AHEAD_S <= len(slept) <= clips.SECONDS - clips.AHEAD_S + 1


def test_admin_new_password_revoke_and_remove(xc, admin):
    with session_scope() as s:
        did = s.scalar(select(Device.id).where(Device.model == app_logins.OTHER_APP))
    admin.post_form(f"/admin/devices/{did}", {"action": "new_password"})
    page = admin.get("/admin/devices?show=apps").text
    _, user, password = DETAILS.findall(page)
    assert user == xc.user and password != xc.password
    assert xc.api()["user_info"]["auth"] == 0
    xc.password = password
    assert xc.api()["user_info"]["auth"] == 1
    # It's in its own tab, and never in the audit log.
    assert "TiviMate" not in admin.get("/admin/devices").text
    assert password not in admin.get("/admin").text
    admin.post_form(f"/admin/devices/{did}", {"action": "revoke"})
    assert xc.api()["user_info"]["auth"] == 0
    assert password not in admin.get("/admin/devices?show=apps").text
    admin.post_form(f"/admin/devices/{did}", {"action": "delete"})
    with session_scope() as s:
        assert s.get(Device, did) is None


def test_making_a_login_needs_the_tvs_permission(client):
    r = client.post("/admin/devices/apps/new", data={"name": "x"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/login"
