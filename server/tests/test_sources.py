from sqlalchemy import select

from app.db import session_scope
from app.models import Source, SourceChannel

from .conftest import XTREAM_SOURCE


def _source() -> Source:
    with session_scope() as s:
        return s.scalars(select(Source)).one()


def _channels() -> list[SourceChannel]:
    with session_scope() as s:
        return list(s.scalars(select(SourceChannel).order_by(SourceChannel.external_id)))


def test_add_xtream_source_refreshes_with_vlc_user_agent(admin, provider):
    r = admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    assert r.status_code == 303

    src = _source()
    assert src.last_refresh_ok, src.last_refresh_message
    assert src.last_refresh_message == "3 channels in 2 categories"
    assert src.account_info["max_connections"] == 2
    assert src.account_info["status"] == "Active"

    chans = {c.external_id: c for c in _channels()}
    assert chans["101"].name == "News One"
    assert chans["101"].group_title == "News"
    assert chans["101"].catchup_days == 7
    assert chans["201"].group_title == "Sports"

    assert provider.user_agents, "provider saw no requests"
    assert set(provider.user_agents) == {"VLC/3.0.21 LibVLC/3.0.21"}


def test_custom_and_housetuner_user_agents(admin, provider):
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "user_agent_preset": "custom",
                                           "user_agent_custom": "MyBox/1.0"})
    assert provider.user_agents[-1] == "MyBox/1.0"

    src = _source()
    provider.user_agents.clear()
    admin.post_form(f"/admin/sources/{src.id}/edit", {**XTREAM_SOURCE, "user_agent_preset": "housetuner"})
    admin.post_form(f"/admin/sources/{src.id}/refresh")
    assert provider.user_agents and all(ua.startswith("HouseTuner/") for ua in provider.user_agents)


def test_vlc_user_agent_is_editable_in_settings(admin, provider):
    admin.post_form("/admin/settings", {"ua_vlc": "VLC/3.0.22 LibVLC/3.0.22"})
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    assert set(provider.user_agents) == {"VLC/3.0.22 LibVLC/3.0.22"}


def test_refresh_marks_removed_channels_and_keeps_them(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    src = _source()
    provider.streams = [st for st in provider.streams if st["stream_id"] != 102]
    admin.post_form(f"/admin/sources/{src.id}/refresh")
    present = {c.external_id: c.present for c in _channels()}
    assert present == {"101": True, "102": False, "201": True}


def test_wrong_password_is_reported(admin, provider):
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "password": "nope"})
    src = _source()
    assert src.last_refresh_ok is False
    assert "username or password" in src.last_refresh_message
    assert _channels() == []


def test_edit_with_blank_password_keeps_it(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    src = _source()
    admin.post_form(f"/admin/sources/{src.id}/edit", {**XTREAM_SOURCE, "password": "", "name": "Renamed"})
    src = _source()
    assert (src.name, src.password) == ("Renamed", "secret")


def test_m3u_source(admin, provider):
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "type": "m3u",
                                           "url": "http://provider.test/playlist.m3u",
                                           "username": "", "password": ""})
    src = _source()
    assert src.last_refresh_ok, src.last_refresh_message
    assert src.account_info["playlist_epg_url"] == "http://epg.test/guide.xml.gz"
    assert sorted(c.name for c in _channels()) == ["Kids One", "Movies One", "No Group Channel"]


def test_m3u_http_error_is_reported(admin, provider):
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "type": "m3u",
                                           "url": "http://provider.test/broken.m3u",
                                           "username": "", "password": ""})
    src = _source()
    assert src.last_refresh_ok is False
    assert "HTTP 404" in src.last_refresh_message
