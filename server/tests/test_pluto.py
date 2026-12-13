"""Pluto TV sources: a session instead of a login, renewed before it runs out."""

import time

from sqlalchemy import select

from app.db import session_scope
from app.epg.ingest import guide_url
from app.models import Source, SourceChannel
from app.sources import pluto, refresh
from app.streams.urls import live_url

PLUTO_SOURCE = {"name": "Pluto", "type": "pluto", "url": "", "mode": "direct",
                "max_streams": "4", "refresh_hours": "24", "user_agent_preset": "vlc",
                "enabled": "on"}


def _source() -> Source:
    with session_scope() as s:
        return s.scalars(select(Source)).one()


def _channels() -> dict[str, SourceChannel]:
    with session_scope() as s:
        return {c.external_id: c for c in s.scalars(select(SourceChannel))}


def test_add_pluto_source_needs_no_address(admin, provider):
    r = admin.post_form("/admin/sources/new", PLUTO_SOURCE)
    assert r.status_code == 303
    src = _source()
    assert src.type == "pluto" and src.url == pluto.BOOT_URL
    assert src.last_refresh_ok, src.last_refresh_message
    assert src.last_refresh_message == "3 channels in 3 categories (Canada lineup)"
    chans = _channels()
    assert set(chans) == {"canews", "camovies", "caodd"}  # the non-stitched one is left out
    # A channel in several Pluto categories goes in the last (its genre, not a promotion);
    # leftovers go in "Other", and categories left empty are dropped.
    assert chans["camovies"].group_title == "Movies"
    assert chans["canews"].group_title == "News"
    assert chans["caodd"].group_title == "Other"
    assert chans["canews"].tvg_id == "canews" and chans["canews"].num == 100
    assert chans["canews"].logo == "https://images.pluto.test/news.png"
    assert chans["canews"].url == "https://stitcher.pluto.test/v2/stitch/hls/channel/canews/master.m3u8"


def test_stream_url_carries_the_current_session(admin, provider):
    admin.post_form("/admin/sources/new", PLUTO_SOURCE)
    src, ch = _source(), _channels()["canews"]
    url = live_url(src, ch)
    assert url.startswith(ch.url + "?clientID=")
    assert "sid=sess-1" in url and "jwt=jwt-1" in url and "masterJWTPassthrough=true" in url


def test_guide_follows_the_region(admin, provider):
    admin.post_form("/admin/sources/new", PLUTO_SOURCE)
    src = _source()
    assert guide_url({"type": "pluto", "epg_url": "", "account_info": src.account_info, "url": src.url}) \
        == "https://i.mjh.nz/PlutoTV/ca.xml.gz"


def test_session_renewed_before_it_runs_out_with_the_same_client_id(admin, provider):
    admin.post_form("/admin/sources/new", PLUTO_SOURCE)
    assert refresh._due_source_ids() == []  # fresh session, refreshed just now
    with session_scope() as s:
        src = s.scalars(select(Source)).one()
        src.account_info = {**src.account_info, "pluto_expires": int(time.time()) + 3600}
        source_id = src.id
    assert refresh._due_source_ids() == [source_id]
    admin.post_form(f"/admin/sources/{source_id}/refresh")
    assert len(provider.pluto_boots) == 2 and provider.pluto_boots[0] == provider.pluto_boots[1]
    assert "jwt=jwt-2" in live_url(_source(), _channels()["canews"])


def test_region_comes_from_where_the_request_does(admin, provider):
    provider.pluto_region = "US"
    admin.post_form("/admin/sources/new", PLUTO_SOURCE)
    src = _source()
    assert "United States lineup" in src.last_refresh_message
    assert "usnews" in _channels()
    assert src.account_info["playlist_epg_url"] == "https://i.mjh.nz/PlutoTV/us.xml.gz"


def test_pluto_through_vpn_needs_proxy_mode(admin, provider, monkeypatch):
    from app.admin import routes
    monkeypatch.setattr(routes.vpn, "configured", lambda slot=1: True)
    r = admin.post_form("/admin/sources/new", {**PLUTO_SOURCE, "via_vpn": "on"})
    assert "needs Proxy mode" in r.text
    with session_scope() as s:
        assert s.scalars(select(Source)).first() is None


def test_pluto_through_the_second_vpn(admin, provider, monkeypatch):
    from app.config import get_settings
    from app.streams.proxy import ProxyHub
    monkeypatch.setattr(get_settings(), "vpn2_proxy", "http://gluetun2:8888")
    seen = []
    real = refresh._client
    monkeypatch.setattr(refresh, "_client", lambda ua, via_vpn=0: seen.append(via_vpn) or real(ua, 0))
    r = admin.post_form("/admin/sources/new", {**PLUTO_SOURCE, "mode": "proxy", "vpn": "2"})
    assert r.status_code == 303, r.text
    src = _source()
    assert src.via_vpn and src.vpn_slot == 2 and src.vpn == 2
    assert seen == [2]
    assert refresh.vpn_proxy(2) == "http://gluetun2:8888"
    monkeypatch.setattr(get_settings(), "vpn_proxy", "http://gluetun:8888")
    hub = ProxyHub()
    assert hub.client_for(2) is hub.client_for(2) and hub.client_for(2) is not hub.client_for(1)


def test_second_vpn_must_be_set_up(admin, provider):
    r = admin.post_form("/admin/sources/new", {**PLUTO_SOURCE, "mode": "proxy", "vpn": "2"})
    assert "second VPN isn" in r.text
