"""Edge cases in tuning, the stream proxy and the HLS relay: slots counted twice, links lost
after a pause, cancelled fetches, playlists with a byte order mark, and the like."""

import asyncio
import logging
import time

import httpx
import pytest
from sqlalchemy import select

from app.db import session_scope
from app.models import Source
from app.streams import catchup, hls_relay, reconcile
from app.streams import proxy as proxy_module
from app.streams.hls_relay import HlsRelay, RelayError
from app.streams.proxy import ProxyHub, hub
from app.streams.slots import SlotManager, SourceFull, slots
from app.streams.tv_events import TvEvents

from .test_lineup import channel_id
from .test_proxy import IDR, P, PAT, PMT, _provider, proxied_house  # noqa: F401 (fixture)
from .test_slots import tune

MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nhd/index.m3u8?token=abc\n"
MEDIA = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nseg1.ts\n"
BOM = b"\xef\xbb\xbf"


def _run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def kw(dev, ch, **extra):
    d = dict(device_id=dev, device_name=dev, priority=50, source_id=1, source_name="S",
             max_streams=2, channel_id=ch, channel_name=str(ch), channel_number=ch)
    d.update(extra)
    return d


# ---- slots ------------------------------------------------------------------------


def test_a_tv_cant_take_over_its_own_stream_to_get_past_the_limit():
    m = SlotManager()
    a, _ = m.acquire(**kw("A", 10))
    m.acquire(**kw("B", 20))
    m.external[1] = 1  # a phone app appears: one connection left for us, and B has it
    with pytest.raises(SourceFull):
        m.acquire(**kw("A", 30))
    with pytest.raises(SourceFull):
        m.acquire(**kw("A", 30, takeover_lease_id=a.id))
    assert m.is_active(a.id)





# ---- provider reconciliation --------------------------------------------------------


def test_a_catchup_on_a_proxied_source_isnt_counted_as_something_else():
    slots.reset()
    reconcile._last_external.clear()
    hub.upstreams.clear()
    hub.relays.clear()
    # TV A plays a past programme: one provider connection, not in the hub.
    slots.acquire(**kw("A", 10, catchup_title="news", upstream_url="http://p/timeshift"))
    assert reconcile.ours(1, proxied=True) == 1
    for _ in range(2):  # the provider reports that one connection, twice
        reconcile.apply(1, 1, 2, reconcile.ours(1, proxied=True))
    assert slots.external[1] == 0
    slots.acquire(**kw("B", 20, upstream_url="http://p/live"))  # the plan's second stream is still ours
    slots.reset()


# ---- tuning through the API ---------------------------------------------------------


def _source_id() -> int:
    with session_scope() as s:
        return s.scalar(select(Source.id))


class _FakeUpstream:
    """Stands in for a lingering live channel in the hub."""

    def __init__(self, key, lease_id):
        self.key = key
        self.viewers = set()
        self.hls = {lease_id: time.monotonic()}
        self.idle_since = None
        self.closed = False

    @property
    def lingering(self):
        return not self.hls

    def drop_hls(self, lid):
        self.hls.pop(lid, None)
        self.idle_since = time.monotonic()

    def close(self, reason="closed"):
        self.closed = True
        hub.upstreams.pop(self.key, None)


def test_a_catchup_closes_the_tvs_lingering_live_channel_first(admin, proxied_house, monkeypatch):
    monkeypatch.setattr(proxy_module, "GRACE_S", 0.3)
    h = proxied_house
    live = tune(admin, h["bedroom"], "101").json()
    old = _FakeUpstream((_source_id(), channel_id("101")), live["lease_id"])
    hub.upstreams[old.key] = old

    async def stream():
        yield PAT + PMT + IDR + P

    calls = []
    hub._client = _provider(stream, calls=calls)
    start = int(time.time()) - 3600
    cu = admin.post("/api/v1/streams/tune", headers=h["bedroom"], json={
        "channel_id": channel_id("101"), "catchup_start": start, "catchup_end": start + 600}).json()
    r = admin.get(f"/api/v1/streams/{cu['lease_id']}/catchup.ts", headers=h["bedroom"])
    assert r.status_code == 200
    # The plan allows one stream: the live channel let go before the catch-up opened.
    assert old.closed and old.key not in hub.upstreams


def test_taking_over_a_catchup_the_tv_opened_itself_waits_for_it(admin, proxied_house, monkeypatch):
    h = proxied_house
    sid = _source_id()
    # The kitchen plays a past programme straight from the provider (an HLS archive).
    victim, _ = slots.acquire(**kw("4f1c2b9e-0000-4000-8000-000000000103", channel_id("102"), source_id=sid,
                                   max_streams=1, catchup_title="news", priority=50))
    waited = []
    monkeypatch.setattr(slots, "wait_until_stopped", lambda lease, timeout=None: waited.append(lease.id) or True)
    r = tune(admin, h["living"], "101", takeover_lease_id=victim.id)
    assert r.status_code == 200, r.text
    assert waited == [victim.id]


# ---- the HLS relay --------------------------------------------------------------------


def test_a_cancelled_fetch_doesnt_strand_the_other_tvs():
    async def main():
        hls_relay.cache.__init__()
        gate = asyncio.Event()

        async def handler(req):
            await gate.wait()
            return httpx.Response(200, content=b"\x47" * 376)

        rel = HlsRelay((1, 1), "http://p.test/x.m3u8", "ua", _client(handler))
        first = asyncio.create_task(rel._fetch("http://p.test/s.ts", False))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(rel._fetch("http://p.test/s.ts", False))
        await asyncio.sleep(0.05)
        first.cancel()  # the first TV hangs up
        await asyncio.sleep(0.05)
        gate.set()
        done, _ = await asyncio.wait({second}, timeout=2)
        assert done, "the second TV waited forever"
        with pytest.raises(RelayError):
            second.result()
        assert "http://p.test/s.ts" not in hls_relay.cache.inflight

    _run(main())


def test_a_cancelled_silence_job_is_forgotten(monkeypatch):
    async def main():
        hls_relay.cache.__init__()

        async def slow(body):
            await asyncio.sleep(100)

        monkeypatch.setattr(hls_relay, "add_silence", slow)
        rel = HlsRelay((1, 1), "http://p.test/x.m3u8", "ua", _client(lambda r: httpx.Response(200)))
        first = asyncio.create_task(rel._with_silence("u", b"body"))
        await asyncio.sleep(0.05)
        waiting = asyncio.create_task(rel._with_silence("u", b"body"))
        await asyncio.sleep(0.05)
        first.cancel()
        await asyncio.sleep(0.05)
        assert "silence:u" not in hls_relay.cache.inflight
        assert waiting.done() and waiting.result() == b"body"  # the segment as it came

    _run(main())


def test_a_cancelled_ffmpeg_is_killed(monkeypatch):
    killed = []

    class Proc:
        returncode = None

        async def communicate(self, data):
            await asyncio.sleep(100)

        def kill(self):
            killed.append(True)

    async def fake_exec(*a, **k):
        return Proc()

    async def main():
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        t = asyncio.create_task(hls_relay._run(["ffmpeg"], b""))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    _run(main())
    assert killed


def _provider_hls(bom: bool = False):
    def handler(req):
        pre = BOM if bom else b""
        if req.url.path == "/x.m3u8":
            return httpx.Response(200, content=pre + MASTER.encode())
        if req.url.path == "/hd/index.m3u8":
            return httpx.Response(200, content=pre + MEDIA.encode())
        return httpx.Response(200, content=b"\x47" * 376)

    return _client(handler)


def test_a_paused_tv_can_still_use_its_links_after_the_relay_closed(monkeypatch):
    async def main():
        hls_relay.cache.__init__()
        monkeypatch.setattr(slots, "is_active", lambda lid: lid == "L")
        h = ProxyHub(client=_provider_hls())
        args = dict(key=(1, 1), url="http://p.test/x.m3u8", user_agent="ua", max_streams=2, lease_id="L")
        rel = h.relay(**args)
        variant = [x for x in (await rel.index("")).splitlines() if x and not x.startswith("#")][0]
        media = (await rel.resource(variant, ""))[0].decode()
        seg = [x for x in media.splitlines() if x and not x.startswith("#")][0]
        # The TV pauses: nothing asked for a while, so the relay closes.
        rel.hls["L"] = time.monotonic() - proxy_module.HLS_GONE_S - 1
        await h.sweep()
        rel.idle_since = time.monotonic() - proxy_module.LINGER_S - 1
        await h.sweep()
        assert (1, 1) not in h.relays
        rel2 = h.relay(**args)
        assert rel2 is not rel
        assert (await rel2.resource(variant, ""))[1] == hls_relay.MPEGURL
        assert (await rel2.resource(seg, ""))[0][:1] == b"\x47"
        # Once no TV that used it is tuned in, its links are let go.
        monkeypatch.setattr(slots, "is_active", lambda lid: False)
        await h.sweep()
        rel2.idle_since = time.monotonic() - proxy_module.LINGER_S - 1
        await h.sweep()
        await h.sweep()
        assert (1, 1) not in h.relay_ids

    _run(main())


def test_forgotten_variant_links_are_found_again_from_the_main_playlist():
    async def main():
        hls_relay.cache.__init__()
        rel = HlsRelay((1, 1), "http://p.test/x.m3u8", "ua", _provider_hls())
        variant = [x for x in (await rel.index("")).splitlines() if x and not x.startswith("#")][0]
        rel.ids.clear()
        assert (await rel.resource(variant, ""))[1] == hls_relay.MPEGURL
        with pytest.raises(RelayError):
            await rel.resource("nonsense.ts", "")

    _run(main())


def test_playlists_with_a_byte_order_mark_are_rewritten():
    async def main():
        hls_relay.cache.__init__()
        rel = HlsRelay((1, 1), "http://p.test/x.m3u8", "ua", _provider_hls(bom=True))
        master = await rel.index("")
        assert master.startswith("#EXTM3U") and "token" not in master
        variant = [x for x in master.splitlines() if x and not x.startswith("#")][0]
        body, ctype = await rel.resource(variant, "")
        assert ctype == hls_relay.MPEGURL and body.startswith(b"#EXTM3U")
        assert b"seg1" not in body and b"p.test" not in body

    _run(main())


# ---- smaller things --------------------------------------------------------------------


def test_an_unknown_provider_time_zone_is_logged_once(caplog):
    catchup._warned_zones.clear()
    with caplog.at_level(logging.WARNING, logger="housetuner.catchup"):
        catchup._zone("Mars/Olympus_Mons")
        catchup._zone("Mars/Olympus_Mons")
    assert sum("Mars/Olympus_Mons" in r.getMessage() for r in caplog.records) == 1


def test_tv_events_after_the_tvs_clock_went_back_are_kept():
    ev = TvEvents()
    future = int(time.time() * 1000) + 86_400_000  # one boot with the clock a day ahead
    assert ev.add("tv", "TV", [(future, None, "one"), (future + 1, None, "two")], None) == 2
    assert ev.add("tv", "TV", [(future + 1, None, "two")], None) == 0  # a resend
    now = int(time.time() * 1000)  # the clock is fixed: numbering starts again lower
    assert ev.add("tv", "TV", [(now, None, "three")], None) == 1
    assert ev.add("tv", "TV", [(now, None, "three")], None) == 0
    assert [e.text for e in ev.recent("tv")][0] == "three"
