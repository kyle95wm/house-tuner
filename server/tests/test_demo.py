"""The demo (demo/): its made-up provider, the data it starts with, and its pretend TVs,
which use the TV app's API. If a change to the server breaks the demo, these fail."""
from __future__ import annotations

import json
import random
import threading

import httpx
import pytest
from sqlalchemy import func, select

from app.config import get_settings
from app.db import session_scope
from app.models import Device, FavGroup, Source, SourceChannel, User, ViewingSession
from app.sources import refresh
from demo import provider, seed
from demo.tvs import FakeTV

from .conftest import csrf_of


@pytest.fixture
def demo(client, monkeypatch, tmp_path):
    """A server set up as the demo, reading the demo provider (no video: nothing streams)."""
    media = tmp_path / "media"
    media.mkdir()
    for cid in range(1, 13):
        (media / f"{cid}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr(provider, "MEDIA", media)
    monkeypatch.setenv("DEMO", "1")
    get_settings.cache_clear()
    refresh.http_transport = httpx.ASGITransport(app=provider.create_app("/files/demo-logos"))
    assert seed.seed("http://demo.test") is True
    return client


def tvs_info() -> list[dict]:
    return json.loads(seed.tvs_file(get_settings().data_dir).read_text())


def test_seed_sets_everything_up(demo):
    with session_scope() as s:
        src = s.scalar(select(Source))
        assert (src.name, src.type, src.url) == ("Demo TV", "xtream", "http://demo.test")
        assert src.last_refresh_ok and src.epg_ok, (src.last_refresh_message, src.epg_message)
        channels = s.scalars(select(SourceChannel)).all()
        assert len(channels) == len(provider.CHANNELS)
        assert all(c.epg_id for c in channels)  # every channel has its guide
        assert {c.logo for c in channels} == {f"/files/demo-logos/{n}.png" for n in range(1, 13)}
        assert {u.username for u in s.scalars(select(User))} == {"admin", "sam", "alex"}
        assert s.scalar(select(func.count()).select_from(Device).where(Device.status == "approved")) == 3
        main = s.scalar(select(FavGroup).where(FavGroup.builtin == "favourites"))
        assert len(main.members) == len(seed.FAVOURITES)
        assert s.scalar(select(func.count()).select_from(ViewingSession)) > 20
    # Logos are served by the server itself, for browsers.
    assert demo.get("/files/demo-logos/1.png").status_code == 200
    # Started again: left as it is, apart from where the provider is.
    assert seed.seed("http://127.0.0.1:9999") is False
    with session_scope() as s:
        assert s.scalar(select(Source)).url == "http://127.0.0.1:9999"
        assert s.scalar(select(func.count()).select_from(User)) == 3


def test_demo_pages_say_so_and_give_the_logins(demo):
    login = demo.get("/admin/login").text
    assert "Demo: sign in as" in login
    r = demo.post("/admin/login", data={"csrf": csrf_of(demo, "/admin/login"), "username": "admin", "password": "demo"})
    assert r.status_code == 303
    assert "This is a <strong>demo</strong>" in demo.get("/admin").text
    assert "This is a demo" in demo.get("/").text


def test_not_a_demo_says_nothing(client):
    assert "Demo:" not in client.get("/admin/login").text
    assert "This is a demo" not in client.get("/").text


def test_fake_tv_watches_and_is_stopped(demo):
    info = tvs_info()[0]
    tv = FakeTV(demo, info, random.Random(1))
    assert tv.channels()  # channels in the categories it likes
    reply = tv.tune(tv.channels()[0])
    assert reply and reply["url"].startswith("http://demo.test/live/demo/demo/")
    lease = reply["lease_id"]
    assert tv.heartbeat(lease) == "ok"
    # Stopped from the admin page: the next heartbeat says so.
    from app.streams.slots import slots
    assert slots.stop(lease, by="Owner")
    assert tv.heartbeat(lease) == "stopped"


def test_fake_tv_watch_ends_cleanly(demo):
    tv = FakeTV(demo, tvs_info()[1], random.Random(2))
    assert tv.watch(0, read_stream=False) == "done"
    from app.streams.slots import slots
    assert slots.active() == []


def test_new_tv_pairs_once_approved(demo):
    info = tvs_info()[-1]
    assert not info["token"]
    tv = FakeTV(demo, info)
    code = tv.pair()
    assert len(code) == 7
    r = demo.post("/admin/login", data={"csrf": csrf_of(demo, "/admin/login"), "username": "admin", "password": "demo"})
    assert r.status_code == 303
    assert code in demo.get("/admin/devices").text
    r = demo.post(f"/admin/devices/{info['id']}", data={
        "csrf": csrf_of(demo, "/admin/settings"), "action": "approve", "name": "Kitchen", "priority": "50"})
    assert r.status_code in (200, 303)
    assert tv.pair() == ""
    assert tv.token and tv.name == "Kitchen"
    assert tv.channels()


def test_fake_tv_plays_what_is_sent_to_it(demo):
    from app.streams import remote

    info_id = tvs_info()[0]["id"]
    tv = FakeTV(demo, tvs_info()[0])
    channel = tv.channels()[0]
    got = []
    t = threading.Thread(target=lambda: got.append(tv.listen(wait=5)))
    t.start()
    for _ in range(100):
        if remote.is_listening(info_id):
            break
        threading.Event().wait(0.05)
    assert remote.send(info_id, {"type": "play", "channel_id": channel, "takeover_lease_id": None, "from": "a browser"})
    t.join(10)
    assert got and got[0]["channel_id"] == channel
    assert tv.wake.is_set() and tv.command["channel_id"] == channel
