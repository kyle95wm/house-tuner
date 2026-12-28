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
    # Each says where it is: its category and provider, as on the TVs.
    assert found[0]["provider"] == "Main" and found[0]["category"] == cat["name"]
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


@pytest.fixture
def web2(admin, provider, started):
    """Signed in as admin, with a proxied provider allowing 2 streams."""
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "mode": "proxy", "max_streams": "2"})
    admin.csrf = csrf_of(admin, "/admin/settings")
    return admin


def test_a_second_picture_plays_beside_the_first(web2, started):
    main = wtune(web2, "101").json()
    second = wtune(web2, "102", second=True)
    assert second.status_code == 200, second.text
    second = second.json()
    assert second["lease_id"] != main["lease_id"] and len(started) == 2
    # Both keep playing, each with its own heartbeat.
    for d in (main, second):
        assert web2.post(f"/watch/api/streams/{d['lease_id']}/heartbeat").status_code == 200
    # It's named as the browser's second picture where others see it.
    tv = pair(web2, 7, "Living Room", 80)
    full = tune(web2, tv, "201")
    assert full.status_code == 409, full.text
    full = full.json()["detail"]
    assert sorted(x["device"] for x in full["in_use"]) == ["Owner · a browser", "Owner · a browser (2nd picture)"]
    # Changing the second picture's channel leaves the main one playing, and the other way round.
    again = wtune(web2, "101", second=True).json()
    assert web2.post(f"/watch/api/streams/{second['lease_id']}/heartbeat").json()["reason"] == "replaced"
    assert web2.post(f"/watch/api/streams/{main['lease_id']}/heartbeat").status_code == 200
    main2 = wtune(web2, "102").json()
    assert web2.post(f"/watch/api/streams/{again['lease_id']}/heartbeat").status_code == 200
    # Closing it frees its stream for a TV.
    assert web2.post(f"/watch/api/streams/{again['lease_id']}/stop?csrf={web2.csrf}").status_code == 200
    assert web2.post(f"/watch/api/streams/{main2['lease_id']}/heartbeat").status_code == 200
    assert tune(web2, tv, "201").status_code == 200


def test_a_second_picture_only_uses_a_free_stream(web, started):
    main = wtune(web, "101").json()
    # One stream allowed, and the main picture has it: the second picture can't take it over.
    full = wtune(web, "102", second=True)
    assert full.status_code == 409
    [entry] = full.json()["in_use"]
    taken = wtune(web, "102", second=True, takeover_lease_id=entry["lease_id"])
    assert taken.status_code == 409
    assert web.post(f"/watch/api/streams/{main['lease_id']}/heartbeat").status_code == 200


def test_removing_a_browser_stops_both_pictures(web2, started):
    leases = [wtune(web2, "101").json()["lease_id"], wtune(web2, "102", second=True).json()["lease_id"]]
    from app.streams.slots import slots
    device_id = slots.get_active(leases[0]).device_id
    slots.end_device(device_id)
    assert all(slots.get_active(x) is None for x in leases)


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
    assert "<b>House Tuner Home (main server)</b>" in page
    assert "192.168.1.30:8788/watch" in page  # the backup isn't answering here: its own page, later


def test_browsers_get_the_aac_track_when_there_is_one():
    from types import SimpleNamespace
    from app.streams.proxy import AudioInfo
    ws = webplay.WebStream.__new__(webplay.WebStream)
    ws.tracks = [AudioInfo(257, "ac3", "eng"), AudioInfo(258, "aac", "eng"), AudioInfo(259, "ac3", "spa")]
    ws.audio_pid, ws.dolby_ok, ws.native = None, False, False
    ws.lease, ws.dir, ws.upstream = SimpleNamespace(id="x"), webplay.ROOT / "x", None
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


def _web_stream(tmp_path, video_type):
    from types import SimpleNamespace
    from app.streams.proxy import AudioInfo
    ws = webplay.WebStream.__new__(webplay.WebStream)
    ws.tracks = [AudioInfo(257, "aac", "eng")]
    ws.audio_pid, ws.dolby_ok, ws.native = None, False, True
    ws.lease, ws.dir = SimpleNamespace(id="x"), tmp_path
    ws.upstream = SimpleNamespace(ts=SimpleNamespace(video_type=video_type))
    ws.direct = False
    return ws


def test_hevc_channels_get_fmp4_segments_for_safari(tmp_path):
    """Safari shows a black picture for HEVC in MPEG-TS (the providers' 24/7 channels)."""
    cmd = _web_stream(tmp_path, "hevc")._command()
    assert cmd[cmd.index("-hls_segment_type") + 1] == "fmp4"
    assert cmd[cmd.index("-tag:v") + 1] == "hvc1"
    assert cmd[cmd.index("-hls_segment_filename") + 1].endswith(".m4s")
    cmd = _web_stream(tmp_path, "h264")._command()
    assert cmd[cmd.index("-hls_segment_type") + 1] == "mpegts" and "-tag:v" not in cmd
    for name in ("s000001.ts", "s000001.m4s", "init.mp4"):
        assert webplay.SEGMENT_RE.match(name)
    for name in ("index.m3u8", "../init.mp4", "s1.m4s"):
        assert not webplay.SEGMENT_RE.match(name)


def test_ffmpeg_makes_playable_fmp4_from_hevc(tmp_path):
    """The real ffmpeg, fed HEVC in MPEG-TS (with silent sound) with a keyframe only every
    10 s, like some 24/7 channels: init.mp4, .m4s segments of about 2 s anyway, an fMP4
    playlist that names them, tagged hvc1, that decodes from the first segment on."""
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    src = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
         "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "12", "-c:v", "libx265", "-preset", "ultrafast",
         "-x265-params", "keyint=250:min-keyint=250:scenecut=0:log-level=error", "-c:a", "aac", "-f", "mpegts", "pipe:1"],
        capture_output=True)
    if src.returncode != 0:
        pytest.skip("ffmpeg can't make HEVC here")
    ws = _web_stream(tmp_path, "hevc")
    cmd = [c for c in ws._command() if c != "fatal"]
    cmd[cmd.index("-loglevel") + 1:cmd.index("-loglevel") + 1] = ["error"]
    cmd[0] = "ffmpeg"
    out = subprocess.run(cmd, input=src.stdout, capture_output=True)
    assert out.returncode == 0, out.stderr.decode()[-500:]
    playlist = ws.playlist().read_text()
    assert '#EXT-X-MAP:URI="init.mp4"' in playlist and ws.segments_ready() >= 2
    assert (tmp_path / "init.mp4").is_file() and b"hvc1" in (tmp_path / "init.mp4").read_bytes()
    lengths = ws.durations()
    assert len(lengths) >= 5 and max(lengths) < 2.5, lengths
    assert "TIME-OFFSET=-%.3f," % sum(lengths) in ws.start_playlist()  # from the first segment
    # The segments, from the first, decode without errors.
    whole = tmp_path / "whole.mp4"
    whole.write_bytes(b"".join((tmp_path / n).read_bytes()
                               for n in ["init.mp4"] + [x for x in playlist.splitlines() if x.endswith(".m4s")]))
    dec = subprocess.run(["ffmpeg", "-v", "error", "-i", str(whole), "-f", "null", "-"], capture_output=True)
    assert dec.returncode == 0 and not dec.stderr.strip(), dec.stderr.decode()[-500:]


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
    cookie = web.cookies.get("housetuner_watch")
    token = _page_token(web)
    assert token
    # A different browser session, as on the other server: nobody signed in.
    from fastapi.testclient import TestClient
    other = TestClient(web.app, follow_redirects=False)
    assert other.get("/watch/api/lists").status_code == 401
    r = other.post("/watch/handoff", data={"token": token, "play": str(channel_id("101")), "why": "failover"})
    assert r.status_code == 303 and r.headers["location"] == f"/watch?play={channel_id('101')}&why=failover"
    assert other.cookies.get("housetuner_watch") == cookie  # same browser, so the same device and priority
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


# ---- all streams in use: send the channel to a TV that has one ---------------------------

def play_on(c, device_id, external_id="102"):
    return c.post(f"/watch/api/tvs/{device_id}/play", json={"channel_id": channel_id(external_id)}, headers={"X-CSRF": c.csrf})


def test_when_full_the_channel_can_go_to_the_tv_using_the_stream(web, started, no_listeners):
    tv = pair(web, 7, "Living Room", 90)  # a higher priority than the browser's
    assert tune(web, tv, "101").status_code == 200
    [x] = wtune(web, "102").json()["in_use"]
    assert "send_to" not in x  # not open on House Tuner
    listen(web, tv)
    r = wtune(web, "102")
    assert r.status_code == 409
    [x] = r.json()["in_use"]
    assert x["can_take_over"] is False and x["send_to"]
    assert play_on(web, x["send_to"]).status_code == 200
    cmd = listen(web, tv)
    assert cmd == {"type": "play", "channel_id": channel_id("102"), "takeover_lease_id": None, "from": "Owner · a browser"}
    assert tune(web, tv, "102").status_code == 200  # on the stream it already had
    [t] = web.get("/watch/api/tvs").json()["tvs"]
    assert t["id"] == x["send_to"] and t["channel_id"] == channel_id("102")


def test_a_past_programme_isnt_offered_to_the_tv(web, started, no_listeners, monkeypatch):
    from app.web import watch
    monkeypatch.setattr(watch, "catchup_url", lambda *a: "http://provider.test/past.ts")
    tv = pair(web, 7, "Living Room", 50)
    tune(web, tv, "101")
    listen(web, tv)
    r = wtune(web, "102", catchup_start=1_700_000_000, catchup_end=1_700_003_600)
    assert r.status_code == 409 and "send_to" not in r.json()["in_use"][0]




def test_playing_on_a_tv_checks_who_asks_and_the_tv(web, started, no_listeners):
    tv = pair(web, 7, "Living Room", 50)
    listen(web, tv)
    device_id = web.get("/watch/api/tvs").json()["tvs"][0]["id"]
    assert web.post(f"/watch/api/tvs/{device_id}/play", json={"channel_id": channel_id("102")}).status_code in (400, 403)  # no CSRF
    assert play_on(web, "nope").json()["detail"]["reason"] == "not_on_tv"
    no_listeners._tvs.clear()
    r = play_on(web, device_id)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "not_listening"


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




# ---- the star: favourites from the web player ---------------------------------------


def star(c, external_id="101"):
    return c.get(f"/watch/api/favourites/{channel_id(external_id)}")


def set_star(c, group_id, on, external_id="101", csrf=True):
    return c.post(f"/watch/api/favourites/{group_id}/channels/{channel_id(external_id)}", json={"on": on},
                  headers={"X-CSRF": c.csrf} if csrf else {})


def _page_csrf(c) -> str:
    import re
    return re.search(r'csrf: "([^"]+)"', c.get("/watch").text).group(1)


def test_the_star_adds_and_removes_the_channel(web):
    from app.db import session_scope
    from app.lineup import create_fav_group
    from app.models import Source
    with session_scope() as s:
        src = s.query(Source).one()
        create_fav_group(s, "Sport", src.id)
    r = star(web).json()
    assert r["editable"] is True
    assert [(x["label"], x["on"]) for x in r["lists"]] == [("Favourites", False), ("Main · Sport", False)]
    main, sport = (x["id"] for x in r["lists"])
    assert set_star(web, main, True, csrf=False).status_code == 400  # needs the token
    r = set_star(web, main, True)
    assert r.status_code == 200 and [x["on"] for x in r.json()["lists"]] == [True, False]
    assert set_star(web, sport, True).json()["lists"][1]["on"] is True
    assert set_star(web, main, True).status_code == 200  # already there: no change
    favs = web.get("/watch/api/lists").json()["favourites"]
    assert [(f["label"], f["count"]) for f in favs] == [("Favourites", 1), ("Main · Sport", 1)]
    assert [x["on"] for x in set_star(web, main, False).json()["lists"]] == [False, True]
    assert "Group Favourites: removed News One (web player)" in web.get("/admin").text
    # A channel that isn't shown (excluded) can't be looked up or added.
    from app.models import SourceChannel
    with session_scope() as s:
        s.get(SourceChannel, channel_id("102")).excluded = True
    assert star(web, "102").status_code == 404
    assert set_star(web, main, True, "102").status_code == 404


def test_the_star_follows_who_may_change_the_lists(web):
    from app.db import session_scope
    from app.lineup import ensure_own_lists
    from .test_accounts import add_user, login
    household = star(web).json()["lists"][0]["id"]
    # A viewer sees the household's lists but may not change them.
    add_user(web, "gran", "viewer")
    gran = login(web.app, "gran", "family-pass-1")
    gran.csrf = _page_csrf(gran)
    r = star(gran).json()
    assert r["editable"] is False and r["lists"][0]["id"] == household
    assert set_star(gran, household, True).status_code == 403
    # Family members (the Favourites permission) may.
    add_user(web, "mum", "family")
    mum = login(web.app, "mum", "family-pass-1")
    mum.csrf = _page_csrf(mum)
    assert set_star(mum, household, True).status_code == 200
    # With lists of their own, someone changes only those: the household's and anyone
    # else's are not theirs to change.
    kid_id = add_user(web, "kid", "viewer")
    with session_scope() as s:
        ensure_own_lists(s, kid_id, copy_household=False)
    kid = login(web.app, "kid", "family-pass-1")
    kid.csrf = _page_csrf(kid)
    r = star(kid).json()
    own = r["lists"][0]["id"]
    assert r["editable"] is True and own != household and r["lists"][0]["on"] is False
    assert set_star(kid, own, True).status_code == 200
    assert set_star(kid, household, False).status_code == 404
    assert set_star(gran, own, False).status_code == 404
    assert set_star(web, own, False).status_code == 404  # an owner too: it's not a list this page shows
    assert star(mum).json()["lists"][0]["on"] is True  # the household's still has it
    assert star(kid).json()["lists"][0]["on"] is True


def _growing_playlist(web, started, tmp_path, lengths):
    """Ask for the playlist while the stream's segments arrive one by one ([lengths]);
    returns the playlist and how many segments there were when it came."""
    from types import SimpleNamespace
    lease = wtune(web).json()["lease_id"]
    ws = started[0]
    ws.dir, ws.direct, ws.split, ws.error = tmp_path, False, False, ""
    ws.task = SimpleNamespace(done=lambda: False)
    ws.mark = lambda step: None
    ws.least_at = None
    ws.playlist = lambda: tmp_path / "index.m3u8"
    for name in ("start_playlist", "ready_to_start", "segments_ready"):
        setattr(ws, name, getattr(webplay.WebStream, name).__get__(ws))
    calls = []

    def durations():
        n = min(len(calls) // 2 + 1, len(lengths))
        calls.append(n)
        (tmp_path / "index.m3u8").write_text(
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:8\n"
            + "".join(f"#EXTINF:{d},\ns{i:06d}.ts\n" for i, d in enumerate(lengths[:n])))
        return lengths[:n]
    ws.durations = durations
    text = web.get(f"/watch/api/streams/{lease}/index.m3u8").text
    return text, text.count("#EXTINF:")


def test_the_page_starts_with_six_seconds_in_hand(web, started, tmp_path):
    """The playlist waits for 6 s of video, and tells the player to start that far back, so
    it has a few seconds in hand instead of sitting at the newest segment."""
    text, n = _growing_playlist(web, started, tmp_path, [2.0] * 5)
    assert n == 3 and text.startswith("#EXTM3U\n#EXT-X-START:TIME-OFFSET=-6.000,PRECISE=YES\n")
    # Later in the stream it's still 6 s back from the newest, not from the oldest kept.
    many = "#EXTM3U\n" + "".join(f"#EXTINF:2.000,\ns{i:06d}.ts\n" for i in range(8))
    assert "TIME-OFFSET=-6.000," in webplay.with_start(many)
    assert "TIME-OFFSET=-16.000," in webplay.with_start(many, None)
    assert webplay.with_start("#EXTM3U\n") == "#EXTM3U\n"


def test_short_segments_count_by_their_length(web, started, tmp_path):
    """Keyframes 0.7 s apart: three segments were only 2 s in hand, and the picture froze."""
    text, n = _growing_playlist(web, started, tmp_path, [0.7] * 12)
    assert n == 9 and "TIME-OFFSET=-6.300," in text


def test_a_provider_in_real_time_starts_with_four_seconds(web, started, tmp_path, monkeypatch):
    """It would take 2 s more to get to 6: a second's wait is enough."""
    monkeypatch.setattr(webplay, "START_WAIT_S", 0.3)
    text, n = _growing_playlist(web, started, tmp_path, [2.0, 2.0])
    assert n == 2 and "TIME-OFFSET=-4.000," in text


def test_keyframes_far_apart_start_after_one_segment(web, started, tmp_path):
    """Some 24/7 channels have a keyframe every 10 s, so each segment is 10 s long: one is
    enough, or the page waited over 20 s for a second one and gave up."""
    text, n = _growing_playlist(web, started, tmp_path, [10.427, 10.427, 4.17])
    assert n == 1 and "TIME-OFFSET=-10.427," in text


def test_the_page_reports_its_first_minutes_stalls(web, started, caplog):
    lease = wtune(web).json()["lease_id"]
    caplog.set_level("INFO", logger="app.web.watch")
    url = f"/watch/api/streams/{lease}/stalls"
    h = {"X-CSRF": web.csrf}
    assert web.post(url, json={"seconds": 60, "count": 3, "ms": 7400, "longest_ms": 4100}, headers=h).status_code == 200
    assert web.post(url, json={"seconds": 60, "count": 1, "ms": 2500, "longest_ms": 2500}, headers=h).status_code == 200
    assert web.post(url, json={"seconds": 60, "count": 0, "ms": 0, "longest_ms": 0}, headers=h).status_code == 200
    lines = [r.getMessage() for r in caplog.records if "web stream" in r.getMessage()]
    assert lines[-3].endswith("stalled 3 times in its first 60s: 7.4s in all, longest 4.1s")
    assert lines[-2].endswith("stalled once in its first 60s: 2.5s in all")
    assert lines[-1].endswith("no stalls in its first 60s")
    # A channel change ends the lease first; the report for it still counts.
    assert wtune(web, "102").status_code == 200
    assert web.post(url, json={"seconds": 12, "count": 0, "ms": 0, "longest_ms": 0}, headers=h).status_code == 200
    assert web.post("/watch/api/streams/nope/stalls", json={"seconds": 1, "count": 0, "ms": 0, "longest_ms": 0},
                    headers=h).status_code == 404


def test_a_new_browsers_first_requests_can_come_together(web):
    """The page asks for several things as it opens, before this browser is known."""
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient

    from app.models import Device
    from app.db import session_scope

    cookies = {**dict(web.cookies), "housetuner_watch": "a-brand-new-browser-1"}

    def ask(path):
        return TestClient(web.app, cookies=cookies, raise_server_exceptions=False).get(path).status_code

    with ThreadPoolExecutor(6) as pool:
        assert set(pool.map(ask, ["/watch/api/lists", "/watch/api/recordings", "/watch/api/watching"] * 4)) == {200}
    with session_scope() as s:
        assert s.query(Device).filter(Device.id.like("%a-brand-new-browser-1")).count() == 1
