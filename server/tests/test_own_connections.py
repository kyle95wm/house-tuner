"""Every TV and browser opens its own provider connection, in proxy mode too."""

import asyncio

from app.streams import proxy as proxy_module
from app.streams.proxy import ProxyHub
from app.streams.slots import slots

from .conftest import XTREAM_SOURCE
from .test_lineup import channel_id
from .test_proxy import IDR, P, PAT, PMT, _provider
from .test_slots import pair, tune
from .test_watch import started, web, wtune  # noqa: F401 - fixtures


def test_two_tvs_on_one_channel_use_two_connections(admin, provider):
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "mode": "proxy", "max_streams": "2"})
    a, b, c = pair(admin, 1, "Lounge", 50), pair(admin, 2, "Bedroom", 50), pair(admin, 3, "Kitchen", 50)
    assert tune(admin, a, "101").status_code == 200
    assert tune(admin, b, "101").status_code == 200
    assert slots.connections(slots.active()) == 2
    full = tune(admin, c, "101")
    assert full.status_code == 409
    d = full.json()["detail"]
    assert sorted(x["device"] for x in d["in_use"]) == ["Bedroom", "Lounge"]


def test_each_lease_gets_its_own_upstream(monkeypatch):
    monkeypatch.setattr(proxy_module, "GRACE_S", 0.3)

    async def main():
        calls = []

        async def stream():
            yield PAT + PMT + IDR + P
            await asyncio.sleep(30)

        h = ProxyHub(_provider(stream, stream, calls=calls))
        args = dict(url="http://p/1.ts", user_agent="VLC", max_streams=2)
        one, _ = await h.join(key=(1, 1, "a"), lease_id="a", **args)
        two, _ = await h.join(key=(1, 1, "b"), lease_id="b", **args)
        assert one is not two and len(calls) == 2
        assert h.open_count(1) == 2
        await h.aclose()

    asyncio.run(main())


def test_a_browser_and_a_tv_on_one_channel_use_two_streams(web):
    tv = pair(web, 1, "Living Room", 50)
    assert tune(web, tv, "101").status_code == 200
    # The source allows 1 stream: the browser can't have another, even on the same channel.
    r = wtune(web, "101")
    assert r.status_code == 409


def test_on_other_tvs_lists_every_provider(admin, provider, started):  # noqa: F811
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)  # direct mode
    tv = pair(admin, 6, "Living Room", 80)
    other = pair(admin, 7, "Kitchen", 50)
    assert tune(admin, tv, "101").status_code == 200
    got = admin.get("/api/v1/streams/watching", headers=other).json()["channels"]
    assert got == [{"id": channel_id("101"), "devices": ["Living Room"]}]
