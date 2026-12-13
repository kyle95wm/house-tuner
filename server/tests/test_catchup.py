import time
from datetime import datetime
from zoneinfo import ZoneInfo

from app.models import Source, SourceChannel
from app.streams import proxy as proxy_module
from app.streams.catchup import CatchupError, catchup_url, fill
from app.streams.proxy import hub

from .conftest import XTREAM_SOURCE
from .test_devices import paired_headers
from .test_lineup import channel_id
from .test_proxy import IDR, P, PAT, PMT, _provider, proxied_house  # noqa: F401 (fixture)

START = 1_765_000_000  # 2025-12-06 05:46:40 UTC
NOW = START + 7200


def _m3u(kind: str, source: str = "", url: str = "http://tv.test/ch/mpegts?token=x") -> tuple[Source, SourceChannel]:
    return Source(type="m3u", url="", username="", password=""), SourceChannel(
        url=url, catchup_type=kind, catchup_source=source, catchup_days=3, external_id="7")


def test_placeholders():
    assert fill("?s={utc}&e=${end}&d={duration}&n={lutc}", START, START + 1800, NOW) == \
        f"?s={START}&e={START + 1800}&d=1800&n={NOW}"
    assert fill("/{Y}/{m}/{d}/{H}-{M}?min={duration:60}&o={offset}", START, START + 1800, NOW) == \
        "/2025/12/06/05-46?min=30&o=7200"
    assert fill("t={utc:YmdHMS}", START, START + 60, NOW) == "t=20251206054640"


def test_m3u_catchup_types():
    assert catchup_url(*_m3u("default", "http://a.test/x?start={utc}"), START, START + 600, NOW) == f"http://a.test/x?start={START}"
    assert catchup_url(*_m3u("append", "&from={utc}"), START, START + 600, NOW) == f"http://tv.test/ch/mpegts?token=x&from={START}"
    assert catchup_url(*_m3u("shift"), START, START + 600, NOW) == f"http://tv.test/ch/mpegts?token=x&utc={START}&lutc={NOW}"
    assert catchup_url(*_m3u("flussonic"), START, START + 600, NOW) == f"http://tv.test/ch/timeshift_abs-{START}.ts?token=x"
    assert catchup_url(*_m3u("flussonic", url="http://tv.test/ch/index.m3u8"), START, START + 600, NOW) == \
        f"http://tv.test/ch/index-{START}-600.m3u8"
    assert catchup_url(*_m3u("xc", url="http://tv.test:8080/live/u/p/55.ts"), START, START + 600, NOW) == \
        "http://tv.test:8080/timeshift/u/p/10/2025-12-06:05-46/55.ts"


def test_catchup_limits():
    src, ch = _m3u("shift")
    for start, why in ((NOW + 60, "hasn't started"), (NOW - 4 * 86400, "only 3 days")):
        try:
            catchup_url(src, ch, start, start + 600, NOW)
            raise AssertionError("allowed")
        except CatchupError as e:
            assert why in str(e)
    ch.catchup_days = 0
    try:
        catchup_url(src, ch, START, START + 600, NOW)
        raise AssertionError("allowed")
    except CatchupError as e:
        assert "doesn't keep" in str(e)


def test_xtream_catchup_is_in_the_providers_time_zone(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = paired_headers(admin)
    start = (int(time.time()) // 60 - 120) * 60
    r = admin.post("/api/v1/streams/tune", headers=headers, json={
        "channel_id": channel_id("101"), "catchup_start": start, "catchup_end": start + 1800, "catchup_title": "Morning News"})
    assert r.status_code == 200, r.text
    when = datetime.fromtimestamp(start, ZoneInfo("America/Toronto")).strftime("%Y-%m-%d:%H-%M")
    assert r.json()["url"] == f"http://provider.test/timeshift/alice/secret/30/{when}/101.ts"
    assert r.json()["catchup"] is True
    assert "catch-up: Morning News" in admin.get("/admin").text
    # 102 keeps no archive.
    r = admin.post("/api/v1/streams/tune", headers=headers, json={"channel_id": channel_id("102"), "catchup_start": start})
    assert r.status_code == 400 and "doesn't keep" in r.json()["detail"]["message"]


def test_proxied_catchup_passes_through_with_its_own_connection(admin, proxied_house, monkeypatch):  # noqa: F811
    monkeypatch.setattr(proxy_module, "GRACE_S", 0.3)

    async def stream():
        yield PAT + PMT + IDR + P

    calls = []
    hub._client = _provider(stream, calls=calls)
    start = int(time.time()) - 3600
    lease = admin.post("/api/v1/streams/tune", headers=proxied_house["bedroom"], json={
        "channel_id": channel_id("101"), "catchup_start": start, "catchup_end": start + 600}).json()
    assert lease["url"].endswith(f"/{lease['lease_id']}/catchup.ts") and "secret" not in str(lease)
    assert lease["proxied"] is True
    r = admin.get(f"/api/v1/streams/{lease['lease_id']}/catchup.ts", headers={**proxied_house["bedroom"], "Range": "bytes=0-"})
    assert r.status_code == 200 and r.content == PAT + PMT + IDR + P
    assert calls[0].url.path.startswith("/timeshift/alice/secret/10/") and calls[0].headers["range"] == "bytes=0-"
    # It's a connection of its own: the plan (1 stream) is full, even for live on the same channel.
    full = admin.post("/api/v1/streams/tune", headers=proxied_house["kitchen"], json={"channel_id": channel_id("101")})
    assert full.status_code == 409
