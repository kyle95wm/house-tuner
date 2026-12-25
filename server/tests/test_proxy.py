"""The stream proxy: provider connections, keyframe cache, slow TVs, refusals."""

import asyncio

import httpx
import pytest

from app.streams import proxy as proxy_module
from app.streams import health, reconcile
from app.streams.proxy import ProxyHub, TsInspector, UpstreamFailed, Viewer, hub
from app.streams.slots import slots

from .conftest import XTREAM_SOURCE
from .test_slots import beat, pair, tune

# ---- a tiny MPEG-TS stream: PAT, PMT (H.264 on PID 0x100), keyframes and other frames


def _pkt(pid: int, payload: bytes, pusi: bool = False, cc: int = 0) -> bytes:
    head = bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, 0x10 | (cc & 0x0F)])
    return (head + payload).ljust(188, b"\xff")


PAT = _pkt(0, bytes.fromhex("00 00B00D 0001 C1 00 00 0001 F000 00000000"), pusi=True)
PMT = _pkt(0x1000, bytes.fromhex("00 02B012 0001 C1 00 00 E100 F000 1B E100 F000 00000000"), pusi=True)
PES = bytes.fromhex("000001E0 0000 80 80 05 2100010001")
IDR = _pkt(0x100, PES + bytes.fromhex("00000001 65 88"), pusi=True)
P = _pkt(0x100, PES + bytes.fromhex("00000001 41 9A"), pusi=True)


def test_inspector_finds_keyframes():
    ts = TsInspector()
    assert ts.inspect(PAT + PMT) is None
    assert ts.video_pid == 0x100 and ts.video_type == "h264"
    assert ts.inspect(P + P + IDR + P) == 2 * 188
    assert ts.header() == PAT + PMT


def _provider(*bodies, calls=None):
    """A provider whose n-th connection gets bodies[n] (an async generator factory or a status)."""

    def handler(request: httpx.Request):
        n = len(calls) if calls is not None else 0
        if calls is not None:
            calls.append(request)
        body = bodies[min(n, len(bodies) - 1)]
        if isinstance(body, int):
            return httpx.Response(body)
        return httpx.Response(200, headers={"content-type": "video/mp2t"}, content=body())

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))





def test_a_lingering_channel_is_closed_to_make_room():
    async def main():
        async def stream():
            yield PAT + PMT + IDR
            await asyncio.sleep(30)

        h = ProxyHub(client=_provider(stream))
        one, a = await h.join(key=(1, 1), url="http://p/1.ts", user_agent="VLC", max_streams=1, lease_id="a")
        h.drop_lease("a")
        assert one.lingering and h.open_count(1) == 1
        two, _ = await h.join(key=(1, 2), url="http://p/2.ts", user_agent="VLC", max_streams=1, lease_id="a2")
        assert h.open_count(1) == 1 and (1, 1) not in h.upstreams and two.key == (1, 2)
        await h.aclose()

    _run(main())


def test_a_channel_nobody_watches_is_not_opened_again_when_it_drops():
    """The provider dropped it, perhaps to make way for the channel they changed to: opening
    it again would cut that one off."""
    async def main():
        calls, drop = [], asyncio.Event()

        async def stream():
            yield PAT + PMT + IDR
            await drop.wait()

        h = ProxyHub(client=_provider(stream, calls=calls))
        up, _ = await h.join(key=(1, 1), url="http://p/1.ts", user_agent="VLC", max_streams=2, lease_id="a")
        h.drop_lease("a")
        assert up.lingering
        drop.set()
        await asyncio.sleep(0.1)
        assert len(calls) == 1 and h.open_count(1) == 0
        # With somebody watching it is opened again, as before.
        drop.clear()
        await h.join(key=(1, 1), url="http://p/1.ts", user_agent="VLC", max_streams=2, lease_id="a")
        drop.set()
        await asyncio.sleep(0.1)
        assert len(calls) >= 3
        await h.aclose()

    _run(main())


def test_streams_the_provider_ends_are_counted_but_timeouts_arent():
    async def main(error):
        cut = []

        async def stream():
            yield PAT + PMT + IDR
            await asyncio.sleep(0.02)
            if error:
                raise error

        async def steady():
            yield PAT + PMT + IDR
            await asyncio.sleep(30)

        h = ProxyHub(client=_provider(stream, steady, calls=[]))
        h.on_cut_off_hook = cut.append
        await h.join(key=(1, 1), url="http://p/1.ts", user_agent="VLC", max_streams=2, lease_id="a")
        await asyncio.sleep(0.2)
        await h.aclose()  # closing it ourselves doesn't count either
        return cut

    assert _run(main(None)) == [1]
    assert _run(main(httpx.RemoteProtocolError("closed"))) == [1]
    assert _run(main(httpx.ReadTimeout("quiet"))) == []


def test_a_refusing_provider_is_retried_then_reported(monkeypatch):
    monkeypatch.setattr(proxy_module, "GRACE_S", 0.4)
    refused = []

    async def main():
        calls = []
        h = ProxyHub(client=_provider(403, calls=calls))
        h.on_refused_hook = refused.append
        with pytest.raises(UpstreamFailed, match="403"):
            await h.join(key=(3, 1), url="http://p/1.ts", user_agent="VLC", max_streams=2, lease_id="a")
        assert len(calls) >= 2  # retried
        assert (3, 1) not in h.upstreams
        await h.aclose()

    _run(main())
    assert refused and refused[0] == 3  # asks reconciliation to check the account
    assert health.down() == set()  # the account's trouble, not the channel's


def test_a_missing_stream_is_not_retried_but_the_account_is_checked():
    refused = []

    async def main():
        calls = []
        h = ProxyHub(client=_provider(404, calls=calls))
        h.on_refused_hook = refused.append
        with pytest.raises(UpstreamFailed, match="404"):
            await h.join(key=(3, 1), url="http://p/1.ts", user_agent="VLC", max_streams=2, lease_id="a")
        assert len(calls) == 1
        await h.aclose()

    _run(main())
    assert refused == [3]
    assert health.down() == {1}  # the sports hub tries other channels first


def test_a_channel_that_plays_is_working_again():
    health.failed(7)

    async def main():
        async def stream():
            yield PAT + PMT + IDR
            await asyncio.sleep(30)

        h = ProxyHub(client=_provider(stream))
        await h.join(key=(1, 7), url="http://p/7.ts", user_agent="VLC", max_streams=2, lease_id="a")
        await h.aclose()

    _run(main())
    assert health.down() == set()


def test_a_slow_tv_is_dropped(monkeypatch):
    monkeypatch.setattr(proxy_module, "MAX_BEHIND", 1000)

    async def main():
        v = Viewer("a", b"")
        for _ in range(10):
            v.push(b"x" * 188)
        assert v.closed == "slow"

    _run(main())


def test_reconciliation_needs_two_polls_to_agree():
    slots.reset()
    reconcile._last_external.clear()
    # The provider still counts a connection we just closed: not trusted yet.
    assert reconcile.apply(5, active_cons=2, max_connections=2, our_count=1) == 0
    # It's still there 30 s later: something else (a phone?) is using the account.
    assert reconcile.apply(5, active_cons=2, max_connections=2, our_count=1) == 1
    assert slots.capacity(5, max_streams=4) == 1  # the provider's limit (2) minus that one
    assert reconcile.apply(5, active_cons=1, max_connections=2, our_count=1) == 0
    slots.reset()


# ---- through the API: a proxied source and three TVs


@pytest.fixture
def proxied_house(admin, provider):
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "mode": "proxy", "max_streams": "1"})
    return {
        "living": pair(admin, 1, "Living Room", 80),
        "bedroom": pair(admin, 2, "Bedroom", 50),
        "kitchen": pair(admin, 3, "Kitchen", 50),
    }





def test_the_proxy_streams_to_the_tv(admin, proxied_house, monkeypatch):
    monkeypatch.setattr(proxy_module, "GRACE_S", 0.3)

    async def stream():
        yield PAT + PMT + IDR + P

    calls = []
    hub._client = _provider(stream, 403, calls=calls)
    lease = tune(admin, proxied_house["bedroom"], "101").json()
    path = f"/api/v1/streams/{lease['lease_id']}/live.ts"

    assert admin.get(path, headers=proxied_house["kitchen"]).status_code == 404  # not its lease
    r = admin.get(path, headers=proxied_house["bedroom"])
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp2t"
    assert r.content == PAT + PMT + IDR + P
    assert calls[0].url.path == "/live/alice/secret/101.ts"
    assert calls[0].headers["user-agent"].startswith("VLC")


def test_vpn_sources_fail_closed_when_no_vpn_is_set_up(admin, provider):
    from app.models import Source
    from app.db import session_scope
    from sqlalchemy import select

    # The form refuses it while the server has no VPN.
    r = admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "mode": "proxy", "via_vpn": "on"})
    assert "no VPN set up" in r.text
    # Even if it were set (say, VPN_PROXY removed later), nothing goes out directly.
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "mode": "proxy"})
    with session_scope() as s:
        src = s.scalar(select(Source))
        src.via_vpn = True
        sid = src.id
    r = admin.post_form(f"/admin/sources/{sid}/refresh")
    with session_scope() as s:
        src = s.get(Source, sid)
        assert src.last_refresh_ok is False and "VPN" in src.last_refresh_message
    assert "no VPN is set up on the server" in admin.get("/admin").text


def test_vpn_sources_go_through_the_vpn_proxy(monkeypatch):
    from app.config import get_settings
    from app.sources.refresh import _client

    monkeypatch.setenv("VPN_PROXY", "http://gluetun:8888")
    get_settings.cache_clear()
    try:
        c = _client("VLC", via_vpn=True)
        assert any(m is not None for m in c._mounts.values())
        assert all(m is None for m in _client("VLC")._mounts.values())
        h = ProxyHub()
        assert h.client_for(True) is not h.client_for(False)
    finally:
        get_settings.cache_clear()


def test_a_gzipped_stream_is_unpacked():
    """Titanium's streams come through Cloudflare, which gzips them: the proxy asks for them
    uncompressed, and unpacks them when they come compressed anyway."""
    import gzip

    asked = []

    def handler(request: httpx.Request):
        asked.append(request.headers.get("accept-encoding"))
        body = gzip.compress(PAT + PMT + IDR + P)
        return httpx.Response(200, headers={"content-type": "text/plain", "content-encoding": "gzip"}, content=body)

    async def main():
        h = ProxyHub(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        up, v = await h.join(key=(1, 9), url="http://p/9.ts", user_agent="VLC", max_streams=2, lease_id="a")
        await asyncio.sleep(0.05)
        assert v.take().startswith(PAT + PMT + IDR)
        await h.aclose()

    _run(main())
    assert asked[0] == "identity"
