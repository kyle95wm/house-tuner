from .conftest import XTREAM_SOURCE
from .test_devices import paired_headers
from .test_lineup import M3U_SOURCE, category, channel_id, source


def test_tune_xtream_channel_gives_ts_url_and_user_agent(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = paired_headers(admin)
    r = admin.post("/api/v1/streams/tune", json={"channel_id": channel_id("101")}, headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["url"] == "http://provider.test/live/alice/secret/101.ts"
    assert body["user_agent"] == "VLC/3.0.21 LibVLC/3.0.21"


def test_tune_m3u_channel_uses_playlist_url(admin, provider):
    admin.post_form("/admin/sources/new", M3U_SOURCE)
    headers = paired_headers(admin)
    from app.db import session_scope
    from app.models import SourceChannel
    from sqlalchemy import select
    with session_scope() as s:
        kids = s.scalar(select(SourceChannel.id).where(SourceChannel.name == "Kids One"))
    body = admin.post("/api/v1/streams/tune", json={"channel_id": kids}, headers=headers).json()
    assert body["url"] == "http://streams.test/kids1.m3u8"


def test_tune_refuses_hidden_channels_and_strangers(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = paired_headers(admin)
    admin.post_form(f"/admin/sources/{source('Main').id}/categories",
                    {"action": "save", "included": [str(category("News").id)]})
    sports = channel_id("201")
    assert admin.post("/api/v1/streams/tune", json={"channel_id": sports}, headers=headers).status_code == 404
    assert admin.post("/api/v1/streams/tune", json={"channel_id": sports}).status_code == 401
