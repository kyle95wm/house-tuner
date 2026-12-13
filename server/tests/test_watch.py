"""/watch: live TV in a browser, with the same stream limits and takeovers as the TVs."""

from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509

from app.streams import slots as slots_module
from app.streams import webplay
from app.tls import ensure_web_certificate, web_paths

from .conftest import XTREAM_SOURCE, csrf_of
from .test_lineup import channel_id
from .test_slots import beat, pair, tune


class FakeStream:
    """Stands in for ffmpeg: tests here are about leases, not video."""

    def __init__(self, lease, audio_pid=None, dolby_ok=False):
        self.lease, self.audio_pid, self.dolby_ok = lease, audio_pid, dolby_ok
        self.tracks, self.converting, self.error = [], True, ""
        self.stopped = False

    def stop(self):
        self.stopped = True


@pytest.fixture
def started(monkeypatch):
    calls = []

    def start(lease, audio_pid=None, dolby_ok=False, native=False):
        ws = FakeStream(lease, audio_pid, dolby_ok)
        webplay.streams[lease.id] = ws
        calls.append(ws)
        return ws

    monkeypatch.setattr(webplay, "start", start)
    yield calls
    webplay.streams.clear()


@pytest.fixture
def web(admin, provider, started, monkeypatch):
    """Signed in as admin, a proxied provider allowing 1 stream, and two TVs."""
    monkeypatch.setattr(slots_module, "TAKEOVER_WAIT_S", 0.2)
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "mode": "proxy", "max_streams": "1"})
    admin.csrf = csrf_of(admin, "/admin/settings")
    return admin


def wtune(c, external_id="101", **extra):
    return c.post("/watch/api/tune", json={"channel_id": channel_id(external_id), **extra}, headers={"X-CSRF": c.csrf})


def test_signed_out_goes_to_sign_in_and_the_api_says_so(client):
    r = client.get("/watch")
    assert r.status_code == 303 and r.headers["location"] == "/admin/login"
    assert client.get("/watch/api/lists").status_code == 401


def test_the_tvs_port_sends_browsers_to_the_setup_page(admin):
    r = admin.get("https://192.168.1.20:8787/watch")
    assert r.status_code == 303 and r.headers["location"] == "http://192.168.1.20:8788/watch"


def test_page_lists_and_channels(web):
    r = web.get("/watch")
    assert r.status_code == 200 and "hls.min.js" in r.text
    lists = web.get("/watch/api/lists").json()
    assert [p["name"] for p in lists["providers"]] == ["Main"]
    cat = lists["providers"][0]["categories"][0]
    chans = web.get(f"/watch/api/channels?category={cat['id']}").json()["channels"]
    assert chans and {"id", "number", "name", "logo"} <= set(chans[0])
    found = web.get("/watch/api/find?q=news").json()["channels"]
    assert [c["name"] for c in found] == ["News One", "News Two"]
    # With a provider picked, searches stay within it.
    src = lists["providers"][0]["id"]
    assert [c["name"] for c in web.get(f"/watch/api/find?q=news&source={src}").json()["channels"]] == ["News One", "News Two"]
    assert web.get(f"/watch/api/find?q=news&source={src + 1}").json()["channels"] == []
    num = str(found[0]["number"])
    assert web.get(f"/watch/api/find?q={num}&source={src}").json()["channels"][0]["name"] == "News One"
    assert web.get(f"/watch/api/find?q={num}&source={src + 1}").json()["channels"] == []
    # The provider login never reaches the browser.
    assert "secret" not in str(lists) + str(chans)


def test_a_browser_is_a_device_with_its_own_lease(web, started):
    r = wtune(web)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["playlist"] == f"/watch/api/streams/{d['lease_id']}/index.m3u8"
    assert len(started) == 1 and started[0].lease.upstream_url
    assert "secret" not in r.text
    # It shows on the Devices page's Browsers tab, named after the person and the browser,
    # and not among the TVs.
    page = web.get("/admin/devices?show=browsers").text
    assert "Owner · a browser" in page and "Browsers <span class=\"muted\">1</span>" in page
    assert "Owner · a browser" not in web.get("/admin/devices").text
    assert web.post(f"/watch/api/streams/{d['lease_id']}/heartbeat").status_code == 200
    # The same browser keeps the same device: changing channel isn't blocked by itself.
    assert wtune(web, "102").status_code == 200


def test_stream_limits_and_takeovers_work_both_ways(web):
    tv = pair(web, 1, "Living Room", 80)
    first = tune(web, tv, "101")
    assert first.status_code == 200
    # The browser (priority 50) can't take the Living Room's stream (80).
    full = wtune(web, "102")
    assert full.status_code == 409
    entry = full.json()["in_use"][0]
    assert entry["device"] == "Living Room" and entry["can_take_over"] is False
    refused = wtune(web, "102", takeover_lease_id=entry["lease_id"])
    assert refused.status_code == 403 and refused.json()["reason"] == "lower_priority"
    # The channel the TV is watching needs a stream of its own too.
    assert wtune(web, "101").status_code == 409


def test_a_tv_can_take_over_a_browser(web):
    b = wtune(web, "101").json()
    tv = pair(web, 2, "Bedroom", 50)
    full = tune(web, tv, "102")
    assert full.status_code == 409
    lease = full.json()["detail"]["in_use"][0]
    assert lease["device"] == "Owner · a browser" and lease["can_take_over"]
    assert tune(web, tv, "102", takeover_lease_id=lease["lease_id"]).status_code == 200
    r = web.post(f"/watch/api/streams/{b['lease_id']}/heartbeat")
    assert r.status_code == 410 and r.json()["reason"] == "taken_over" and r.json()["by"] == "Bedroom"
    assert beat(web, tv, tune(web, tv, "102").json()["lease_id"]).status_code == 200


def test_closing_the_tab_frees_the_stream(web, started):
    b = wtune(web).json()
    assert web.post(f"/watch/api/streams/{b['lease_id']}/stop").status_code == 400  # no token
    assert web.post(f"/watch/api/streams/{b['lease_id']}/stop?csrf={web.csrf}").status_code == 200
    assert started[0].stopped
    tv = pair(web, 3, "Kitchen", 10)
    assert tune(web, tv, "102").status_code == 200


def test_tuning_needs_the_token(web):
    r = web.post("/watch/api/tune", json={"channel_id": channel_id("101")})
    assert r.status_code == 400


def test_a_revoked_browser_cannot_play(web):
    wtune(web)
    from app.db import session_scope
    from app.models import Device
    with session_scope() as s:
        d = s.query(Device).filter(Device.model == "Web browser").one()
        d.status = "revoked"
    r = wtune(web)
    assert r.status_code == 403 and r.json()["detail"]["reason"] == "revoked"


def test_without_the_watch_permission(web):
    from .test_accounts import add_user, login
    add_user(web, "nana", "none")
    nana = login(web.app, "nana", "family-pass-1")
    assert nana.get("/watch/api/lists").status_code == 403
    assert nana.get("/watch").status_code == 403


def test_the_admin_link_shows_only_when_the_admin_pages_have_something_for_you(web):
    from app.db import session_scope
    from app.models import User
    from .test_accounts import add_user, login
    assert '<a href="/watch"' in web.get("/admin").text  # the admin menu goes to the player
    assert 'href="/admin" class="muted-link">Admin<' in web.get("/watch").text  # an owner
    uid = add_user(web, "kid", "viewer")
    with session_scope() as s:
        s.get(User, uid).permissions = "watch"  # watching and nothing else
    kid = login(web.app, "kid", "family-pass-1")
    page = kid.get("/watch").text
    assert ">Admin<" not in page and 'href="/admin/account"' in page  # their own account instead
    assert kid.get("/admin/account").status_code == 200
    viewer = add_user(web, "gran", "viewer")  # also sees what TVs are playing
    assert viewer and ">Admin<" in login(web.app, "gran", "family-pass-1").get("/watch").text
    add_user(web, "nana", "none")
    assert '<a href="/watch"' not in login(web.app, "nana", "family-pass-1").get("/admin").text


def test_family_preset_includes_watching():
    from app.users import PRESETS
    assert "watch" in PRESETS["family"][1]


def test_browser_certificate_is_short_lived_and_renewed(tmp_path):
    ips, names = ["192.168.1.20", "127.0.0.1"], ["localhost"]
    did = ensure_web_certificate(tmp_path, ips, names)
    assert "authority" in did and "browser certificate" in did
    p = web_paths(tmp_path)
    ca = x509.load_pem_x509_certificate(p["ca_crt"].read_bytes())
    leaf = x509.load_pem_x509_certificate(p["crt"].read_bytes())
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    nc = ca.extensions.get_extension_for_class(x509.NameConstraints).value
    assert {str(n.value) for n in nc.permitted_subtrees} == {"192.168.1.20/32", "127.0.0.1/32", "localhost"}
    assert leaf.issuer == ca.subject
    assert leaf.not_valid_after_utc - leaf.not_valid_before_utc <= timedelta(days=825)
    assert ensure_web_certificate(tmp_path, ips, names) == ""  # nothing to do
    # Near the end, a new one from the same authority.
    later = datetime.now(timezone.utc) + timedelta(days=720)
    assert "browser certificate" in ensure_web_certificate(tmp_path, ips, names, now=later)
    assert x509.load_pem_x509_certificate(p["ca_crt"].read_bytes()) == ca
    # Renamed authority (a backup server): a new one, and a browser certificate from it.
    did = ensure_web_certificate(tmp_path, ips, names, ca_name="House Tuner Home (backup server)")
    assert "House Tuner Home (backup server) certificate authority" in did
    new_ca = x509.load_pem_x509_certificate(p["ca_crt"].read_bytes())
    assert x509.load_pem_x509_certificate(p["crt"].read_bytes()).issuer == new_ca.subject != ca.subject
    ensure_web_certificate(tmp_path, ips, names)  # back to the main name for the rest
    # Another address: reissued.
    assert ensure_web_certificate(tmp_path, ["192.168.1.30", "127.0.0.1"], names, now=later)


def test_setup_page_and_certificate_download(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import install
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    c = TestClient(install.app)
    assert c.get("/watch/housetuner-home.crt").status_code == 404
    ensure_web_certificate(tmp_path, ["192.168.1.20"], ["localhost"])
    r = c.get("/watch/housetuner-home.crt")
    assert r.status_code == 200 and r.headers["content-type"] == "application/x-x509-ca-cert"
    x509.load_der_x509_certificate(r.content)
    assert b"PRIVATE" not in r.content
    assert 'filename="House Tuner Home (main server).crt"' in r.headers["content-disposition"]
    monkeypatch.setenv("STANDBY_URL", "https://192.168.1.30:8787")
    page = c.get("http://192.168.1.20:8788/watch").text
    assert "https://192.168.1.20:8789/watch" in page and "Certificate Trust Settings" in page
    assert "<b>House Tuner Home (main server)</b>" in page and "192.168.1.30:8788/watch" in page


def test_browsers_get_the_aac_track_when_there_is_one():
    from types import SimpleNamespace
    from app.streams.proxy import AudioInfo
    ws = webplay.WebStream.__new__(webplay.WebStream)
    ws.tracks = [AudioInfo(257, "ac3", "eng"), AudioInfo(258, "aac", "eng"), AudioInfo(259, "ac3", "spa")]
    ws.audio_pid, ws.dolby_ok, ws.native = None, False, False
    ws.lease, ws.dir = SimpleNamespace(id="x"), webplay.ROOT / "x"
    assert ws.current_pid() == 258
    assert "copy" in ws._command() and not ws.converting
    ws.dolby_ok = True
    assert ws.current_pid() == 257 and not ws.converting  # Safari keeps Dolby
    ws.dolby_ok, ws.audio_pid = False, 259
    ws._command()
    assert ws.current_pid() == 259 and ws.converting  # picked Spanish: converted
    # Safari's own player: AAC is re-encoded (plain AAC, with the picture), Dolby kept.
    ws.dolby_ok, ws.native, ws.audio_pid = True, True, 258
    cmd = ws._command()
    assert ws.converting and cmd[cmd.index("-c:a") + 1] == "aac"
    ws.audio_pid = 257
    cmd = ws._command()
    assert not ws.converting and cmd[cmd.index("-c:a") + 1] == "copy"


def _page_token(c) -> str:
    import json
    import re
    m = re.search(r"handoff: (\"[^\"]*\")", c.get("/watch").text)
    return json.loads(m.group(1))


def test_handoff_signs_in_on_the_other_server_as_the_same_browser(web, monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("STANDBY_URL", "https://192.168.1.30:8787")
    get_settings.cache_clear()
    assert 'other: "https://192.168.1.30:8789"' in web.get("/watch").text
    wtune(web)  # makes this browser's device
    cookie = web.cookies.get("gtv_watch")
    token = _page_token(web)
    assert token
    # A different browser session, as on the other server: nobody signed in.
    from fastapi.testclient import TestClient
    other = TestClient(web.app, follow_redirects=False)
    assert other.get("/watch/api/lists").status_code == 401
    r = other.post("/watch/handoff", data={"token": token, "play": str(channel_id("101")), "why": "failover"})
    assert r.status_code == 303 and r.headers["location"] == f"/watch?play={channel_id('101')}&why=failover"
    assert other.cookies.get("gtv_watch") == cookie  # same browser, so the same device and priority
    assert other.get("/watch/api/lists").status_code == 200
    assert other.get(f"/watch/api/channel/{channel_id('101')}").json()["name"] == "News One"
    get_settings.cache_clear()


def test_a_bad_or_stale_handoff_asks_for_a_sign_in(web):
    from fastapi.testclient import TestClient
    token = _page_token(web)
    other = TestClient(web.app, follow_redirects=False)
    r = other.post("/watch/handoff", data={"token": token + "x"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/login"
    # A password change signs the person out everywhere, handoffs included.
    from app.db import session_scope
    from app.models import User
    with session_scope() as s:
        s.query(User).filter(User.username == "admin").one().session_version += 1
    r = other.post("/watch/handoff", data={"token": token})
    assert r.headers["location"] == "/admin/login"
    assert other.get("/watch/api/lists").status_code == 401


def test_signing_in_returns_to_watch(client):
    assert client.get("/watch").headers["location"] == "/admin/login"
    token = csrf_of(client, "/admin/login")
    r = client.post("/admin/login", data={"csrf": token, "username": "admin", "password": "test-admin-pw"})
    assert r.headers["location"] == "/watch"


# ---- Send to TV ----------------------------------------------------------------------

def listen(c, tv, wait=0.05):
    r = c.get(f"/api/v1/devices/listen?wait={wait}", headers=tv)
    assert r.status_code == 200
    return r.json()["command"]


@pytest.fixture
def no_listeners():
    from app.streams import remote
    remote._tvs.clear()
    yield remote
    remote._tvs.clear()


def test_send_to_tv_hands_the_stream_over_whatever_the_priority(web, started, no_listeners):
    # The only stream is the browser's; the Bedroom TV (priority 10) is on its menus.
    b = wtune(web, "101").json()
    tv = pair(web, 3, "Bedroom", 10)
    assert web.get("/watch/api/tvs").json()["tvs"] == []  # not open on House Tuner
    assert listen(web, tv) is None
    tvs = web.get("/watch/api/tvs").json()["tvs"]
    assert [(t["name"], t["playing"]) for t in tvs] == [("Bedroom", None)]
    r = web.post(f"/watch/api/streams/{b['lease_id']}/send", json={"device_id": tvs[0]["id"]}, headers={"X-CSRF": web.csrf})
    assert r.status_code == 200
    cmd = listen(web, tv)
    assert cmd == {"type": "play", "channel_id": channel_id("101"), "takeover_lease_id": b["lease_id"], "from": "Owner · a browser"}
    # Another channel on the same full provider still works: the stream was handed over.
    got = tune(web, tv, "102", takeover_lease_id=cmd["takeover_lease_id"])
    assert got.status_code == 200 and got.json()["took_over"] is None
    r = web.post(f"/watch/api/streams/{b['lease_id']}/heartbeat")
    assert r.status_code == 410 and r.json() == {"reason": "handed_off", "by": "Bedroom"}
    assert listen(web, tv) is None  # the command went once


def test_send_to_tv_on_the_same_channel(web, started, no_listeners):
    b = wtune(web, "101").json()
    tv = pair(web, 4, "Den", 50)
    listen(web, tv)
    device_id = web.get("/watch/api/tvs").json()["tvs"][0]["id"]
    web.post(f"/watch/api/streams/{b['lease_id']}/send", json={"device_id": device_id}, headers={"X-CSRF": web.csrf})
    cmd = listen(web, tv)
    assert tune(web, tv, "101", takeover_lease_id=cmd["takeover_lease_id"]).status_code == 200
    assert web.post(f"/watch/api/streams/{b['lease_id']}/heartbeat").json()["reason"] == "handed_off"


def test_a_takeover_lease_alone_doesnt_beat_priority(web, started, no_listeners):
    # Without Send to TV, a low-priority TV still can't take the browser's stream.
    b = wtune(web, "101").json()
    tv = pair(web, 5, "Attic", 10)
    assert tune(web, tv, "102", takeover_lease_id=b["lease_id"]).status_code == 403


def test_send_to_a_tv_that_isnt_listening_and_unsend(web, started, no_listeners):
    b = wtune(web, "101").json()
    tv = pair(web, 6, "Garage", 50)
    h = {"X-CSRF": web.csrf}
    r = web.post(f"/watch/api/streams/{b['lease_id']}/send", json={"device_id": "nope"}, headers=h)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "not_listening"
    assert web.post(f"/watch/api/streams/{b['lease_id']}/send", json={"device_id": "x"}).status_code in (400, 403)  # no CSRF
    listen(web, tv)
    device_id = web.get("/watch/api/tvs").json()["tvs"][0]["id"]
    web.post(f"/watch/api/streams/{b['lease_id']}/send", json={"device_id": device_id}, headers=h)
    assert web.post(f"/watch/api/streams/{b['lease_id']}/unsend", headers=h).status_code == 200
    assert listen(web, tv) is None  # withdrawn before the TV picked it up
    assert tune(web, tv, "102", takeover_lease_id=b["lease_id"]).status_code == 200  # an ordinary takeover (50 vs 50)
    assert web.post(f"/watch/api/streams/{b['lease_id']}/heartbeat").json()["reason"] == "taken_over"
    # A browser isn't offered as a TV, and a revoked TV can't listen.
    assert all(t["name"] != "Owner · a browser" for t in web.get("/watch/api/tvs").json()["tvs"])
    assert web.get("/api/v1/devices/listen?wait=0", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_a_failed_stream_says_why(web, started):
    lease = wtune(web).json()["lease_id"]
    # The stream gave up and removed itself; the page still learns the reason.
    del webplay.streams[lease]
    webplay.failed[lease] = (0.0, "The provider didn't send this channel (HTTP 403)")
    try:
        r = web.get(f"/watch/api/streams/{lease}/index.m3u8")
        assert r.status_code == 502 and "HTTP 403" in r.json()["detail"]["message"]
    finally:
        webplay.failed.clear()
    assert web.get(f"/watch/api/streams/{lease}/index.m3u8").status_code == 404


def test_the_loading_cover_really_hides():
    from pathlib import Path
    css = (Path(webplay.__file__).parents[1] / "web/static/watch.css").read_text()
    assert ".overlay[hidden]" in css  # .overlay sets display: flex, which beats the hidden attribute


