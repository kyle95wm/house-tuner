"""Plex sources: an anonymous token instead of a login, kept and replaced when refused."""

from sqlalchemy import select

from app.db import session_scope
from app.epg.ingest import guide_url
from app.models import Source, SourceChannel
from app.sources import plex
from app.streams.urls import live_url

PLEX_SOURCE = {"name": "Plex", "type": "plex", "url": "", "mode": "direct",
               "max_streams": "4", "refresh_hours": "24", "user_agent_preset": "vlc",
               "enabled": "on"}


def _source() -> Source:
    with session_scope() as s:
        return s.scalars(select(Source)).one()


def _channels() -> dict[str, SourceChannel]:
    with session_scope() as s:
        return {c.external_id: c for c in s.scalars(select(SourceChannel))}


def test_add_plex_source_needs_no_address(admin, provider):
    r = admin.post_form("/admin/sources/new", PLEX_SOURCE)
    assert r.status_code == 303
    src = _source()
    assert src.type == "plex" and src.url == plex.CHANNELS_URL
    assert src.username == "" and src.password == ""
    assert src.last_refresh_ok, src.last_refresh_message
    assert src.last_refresh_message == "3 channels in 3 categories (Canada lineup)"
    chans = _channels()
    # Protected, hidden and stream-less channels are left out.
    assert set(chans) == {"ca-news", "ca-comedy", "ca-odd"}
    assert chans["ca-news"].group_title == "News"
    assert chans["ca-comedy"].group_title == "Comedy"
    assert chans["ca-odd"].group_title == "Other"  # a genre Plex didn't name
    assert chans["ca-news"].tvg_id == "ca-news" and chans["ca-news"].num == 0
    assert chans["ca-news"].logo == "https://images.plex.test/ca-news.png"
    assert chans["ca-news"].url == "https://epg.provider.plex.tv/library/parts/ca-news.m3u8"
    assert provider.plex_tokens == ["plex-tok-1"]


def test_stream_url_carries_the_token(admin, provider):
    admin.post_form("/admin/sources/new", PLEX_SOURCE)
    src, ch = _source(), _channels()["ca-news"]
    assert live_url(src, ch) == ch.url + "?X-Plex-Token=plex-tok-1"
    assert plex.stream_url("https://x.test/a.m3u8?b=1", {"plex_token": "t"}) == "https://x.test/a.m3u8?b=1&X-Plex-Token=t"


def test_guide_follows_the_region(admin, provider):
    admin.post_form("/admin/sources/new", PLEX_SOURCE)
    src = _source()
    assert guide_url({"type": "plex", "epg_url": "", "account_info": src.account_info, "url": src.url}) \
        == "https://i.mjh.nz/Plex/ca.xml.gz"


def test_lineup_from_a_country_without_its_own_guide_uses_all(admin, provider):
    provider.plex_region = "BR"
    admin.post_form("/admin/sources/new", PLEX_SOURCE)
    src = _source()
    assert "br-news" in _channels()
    assert src.account_info["plex_region"] == "BR"
    assert src.account_info["playlist_epg_url"] == "https://i.mjh.nz/Plex/all.xml.gz"


def test_token_is_kept_between_refreshes(admin, provider):
    admin.post_form("/admin/sources/new", PLEX_SOURCE)
    source_id = _source().id
    admin.post_form(f"/admin/sources/{source_id}/refresh")
    assert _source().last_refresh_ok
    assert provider.plex_tokens == ["plex-tok-1"]  # no new anonymous user each refresh


def test_refused_token_is_replaced_with_the_same_client_id(admin, provider):
    admin.post_form("/admin/sources/new", PLEX_SOURCE)
    src = _source()
    client_id = src.account_info["plex_client_id"]
    provider.plex_refused.add("plex-tok-1")
    admin.post_form(f"/admin/sources/{src.id}/refresh")
    src = _source()
    assert src.last_refresh_ok, src.last_refresh_message
    assert provider.plex_tokens == ["plex-tok-1", "plex-tok-2"]
    assert src.account_info["plex_client_id"] == client_id
    assert live_url(src, _channels()["ca-news"]).endswith("X-Plex-Token=plex-tok-2")


def test_plex_through_vpn_needs_proxy_mode(admin, provider, monkeypatch):
    from app.admin import routes
    monkeypatch.setattr(routes.vpn, "configured", lambda slot=1: True)
    r = admin.post_form("/admin/sources/new", {**PLEX_SOURCE, "via_vpn": "on"})
    assert "Plex through the VPN needs Proxy mode" in r.text
    with session_scope() as s:
        assert s.scalars(select(Source)).first() is None


def test_source_form_offers_plex(admin, provider):
    r = admin.get("/admin/sources/new")
    assert 'value="plex"' in r.text and 'data-for="plex"' in r.text


def test_adding_a_source_fetches_its_guide_straight_away(admin, provider, monkeypatch):
    from app.admin import routes
    started = []
    monkeypatch.setattr(routes, "_guide_after_add", started.append)
    r = admin.post_form("/admin/sources/new", PLEX_SOURCE)
    assert r.status_code == 303
    assert started == [_source().id]
