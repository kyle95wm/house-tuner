"""Edge cases in the sources (M3U, Xtream, Pluto) and the XMLTV guide: odd provider
replies, unusable guides and channel identity across refreshes."""

import asyncio
import gzip
import io
import logging
import time
import types
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, update

from app.db import session_scope
from app.epg import ingest, store
from app.epg.xmltv import GuideChannel, Programme, parse, parse_time
from app.expiry import account_warning
from app.models import Source, SourceChannel
from app.sources import pluto, refresh, xtream
from app.sources.m3u import parse_m3u, url_id

from . import fake_provider
from .conftest import XTREAM_SOURCE
from .test_slots import pair

M3U_SOURCE = {**XTREAM_SOURCE, "type": "m3u", "url": "http://provider.test/playlist.m3u",
              "username": "", "password": ""}


def _t(sec: int) -> str:
    return datetime.fromtimestamp(sec, timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def _src() -> Source:
    with session_scope() as s:
        return s.get(Source, 1)


def _chans() -> dict[str, SourceChannel]:
    with session_scope() as s:
        return {c.external_id: c for c in s.scalars(select(SourceChannel))}


# --- Sources: replies we didn't expect -------------------------------------------------

def test_xtream_null_user_info_fails_the_refresh_cleanly(admin, provider, monkeypatch):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)

    async def null_info(self, **params):
        return {"user_info": None} if not params else []
    monkeypatch.setattr(xtream.XtreamClient, "_get", null_info)
    ok, msg = asyncio.run(refresh.refresh_source(1))
    assert not ok and "unexpected reply" in msg
    assert _src().last_refresh_ok is False
    assert admin.post_form("/admin/sources/1/refresh").status_code == 303


def test_any_unexpected_error_is_reported_on_the_source(admin, provider, monkeypatch):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)

    async def broken(*_a):
        raise KeyError("surprise")
    monkeypatch.setattr(refresh, "_fetch_xtream", broken)
    ok, msg = asyncio.run(refresh.refresh_source(1))
    assert (ok, msg) == (False, "unexpected reply (KeyError)")
    src = _src()
    assert src.last_refresh_ok is False and src.last_refresh_message == msg


def test_scheduler_carries_on_after_a_broken_source(monkeypatch):
    done: list[int] = []

    async def refresh_one(source_id):
        if source_id == 1:
            raise RuntimeError("boom")
        done.append(source_id)

    async def stop(_s):
        raise asyncio.CancelledError
    monkeypatch.setattr(refresh, "_due_source_ids", lambda: [1, 2, 3])
    monkeypatch.setattr(refresh, "refresh_source", refresh_one)
    monkeypatch.setattr(refresh.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(refresh.scheduler())
    assert done == [2, 3]


def test_pluto_odd_channel_number_counts_as_none():
    assert pluto._number("12a") == 0 and pluto._number(None) == 0 and pluto._number("7") == 7


def test_xtream_empty_channel_list_keeps_the_channels(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    provider.streams = []
    ok, msg = asyncio.run(refresh.refresh_source(1))
    assert not ok and "no channels" in msg
    assert all(c.present for c in _chans().values()) and len(_chans()) == 3


def test_a_much_smaller_list_is_held_back_once(admin, provider):
    provider.streams = [{"stream_id": i, "name": f"Ch {i}", "category_id": "1"} for i in range(1, 31)]
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    provider.streams = provider.streams[:3]
    ok, msg = asyncio.run(refresh.refresh_source(1))
    assert not ok and "only 3 channels (was 30)" in msg
    assert sum(c.present for c in _chans().values()) == 30
    ok, msg = asyncio.run(refresh.refresh_source(1))  # the same again: it's real
    assert ok and sum(c.present for c in _chans().values()) == 3


def test_xtream_null_fields_are_blank_not_none(admin, provider):
    provider.streams = [{"stream_id": 5, "name": None, "category_id": None, "epg_channel_id": None,
                         "stream_icon": None, "num": "3"}]
    provider.categories = [{"category_id": "1", "category_name": None}]
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    ch = _chans()["5"]
    assert (ch.name, ch.tvg_id, ch.logo, ch.num) == ("", "", "", 3)


def test_expiry_dates_in_odd_forms():
    def warn(exp):
        src = types.SimpleNamespace(enabled=True, type="xtream", name="P",
                                    account_info={"status": "Active", "exp_date": exp})
        return account_warning(src, now=1893456000 - 3 * 86400)
    for exp in ("1893456000", "1893456000.0", 1893456000000, 1893456000.0):
        assert warn(exp)["date"] == "1 Jan 2030", exp
    for exp in ("null", None, "Unlimited", -5, "1e30", 10**30):
        assert warn(exp) is None, exp


# --- M3U ---------------------------------------------------------------------------------

def test_m3u_single_quoted_attributes():
    pl = parse_m3u("#EXTM3U x-tvg-url='http://g'\n"
                   "#EXTINF:-1 tvg-id='x' tvg-name='a, b' group-title='G',Name\nhttp://a\n")
    e = pl.entries[0]
    assert (e.tvg_id, e.group, e.name, pl.epg_url) == ("x", "G", "Name", "http://g")


def test_m3u_identity_uses_tvg_id_and_name():
    pl = parse_m3u('#EXTM3U\n#EXTINF:-1 tvg-id="a",A\nhttp://h/a?token=1\n'
                   '#EXTINF:-1 tvg-id="b",B\nhttp://h/b1\n#EXTINF:-1 tvg-id="b",B\nhttp://h/b2\n'
                   '#EXTINF:-1,C\nhttp://h/c\n')
    again = parse_m3u('#EXTM3U\n#EXTINF:-1 tvg-id="a",A\nhttp://other/a?token=2\n')
    a, b1, b2, c = pl.entries
    assert a.external_id == again.entries[0].external_id != url_id(a.url)
    # A shared tvg-id and name (backup streams) keeps both entries apart, by URL.
    assert (b1.external_id, b2.external_id, c.external_id) == (url_id(b1.url), url_id(b2.url), url_id(c.url))


def test_m3u_upgrade_and_rotating_urls_keep_channel_ids(admin, provider, monkeypatch):
    admin.post_form("/admin/sources/new", M3U_SOURCE)
    before = {c.name: c.id for c in _chans().values()}
    # An install from before tvg-id identity: every channel keyed by its URL's hash.
    with session_scope() as s:
        for c in s.scalars(select(SourceChannel)):
            s.execute(update(SourceChannel).where(SourceChannel.id == c.id).values(external_id=url_id(c.url)))
    assert asyncio.run(refresh.refresh_source(1))[0]
    after = _chans()
    assert {c.name: c.id for c in after.values()} == before
    assert all(c.present for c in after.values())
    # Then the provider rotates its stream tokens.
    monkeypatch.setattr(fake_provider, "M3U_TEXT", fake_provider.M3U_TEXT.replace(".m3u8", ".m3u8?token=new")
                        .replace("misc.ts", "misc.ts?token=new"))
    assert asyncio.run(refresh.refresh_source(1))[0]
    rotated = _chans()
    assert {c.name: c.id for c in rotated.values()} == before  # no channel without tvg-id lost either
    assert all(c.present and "token=new" in c.url for c in rotated.values())


def test_m3u_channel_numbers_never_clash(admin, provider, monkeypatch):
    monkeypatch.setattr(fake_provider, "M3U_TEXT", "#EXTM3U\n#EXTINF:-1,A\nhttp://s/a\n#EXTINF:-1,B\nhttp://s/b\n"
                        '#EXTINF:-1 tvg-chno="1",C\nhttp://s/c\n#EXTINF:-1 tvg-chno="1",D\nhttp://s/d\n')
    admin.post_form("/admin/sources/new", M3U_SOURCE)
    with session_scope() as s:
        numbers = {c.name: c.number for c in s.scalars(select(SourceChannel))}
    start = _src().number_start
    assert len(set(numbers.values())) == 4
    assert numbers["C"] == start  # an explicit number is honoured; the rest move up
    assert numbers["B"] == start + 1


# --- XMLTV -------------------------------------------------------------------------------

def test_xmltv_entities_offsets_and_double_gzip(caplog):
    x = ('<?xml version="1.0" encoding="ISO-8859-1"?><tv><programme start="20261210090000 +0000" channel="c">'
         '<title>Tom &amp; Jerry&nbsp;caf\xe9 &eacute;t&eacute; &bogus; end</title></programme></tv>').encode("latin-1")
    assert [p.title for p in parse(io.BytesIO(x))] == ["Tom & Jerry café été &bogus; end"]
    utc = parse_time("20261210090000")
    assert parse_time("20261210090000 +05") == utc - 5 * 3600
    assert parse_time("20261210090000 Z") == utc
    assert parse_time("20261210090000 EST") == utc + 5 * 3600
    with caplog.at_level(logging.WARNING):
        assert parse_time("20261210090000 QQT") == utc
    assert "QQT" in caplog.text
    inner = b'<tv><programme start="20261210090000" channel="a"><title>A</title></programme></tv>'
    assert [p.title for p in parse(io.BytesIO(gzip.compress(gzip.compress(inner))))] == ["A"]


def test_xmltv_parser_yields_interleaved_channels():
    x = (b'<tv><channel id="a"/><programme start="20261210090000" channel="a"><title>A</title></programme>'
         b'<channel id="b"/><programme start="20261210090000" channel="b"><title>B</title></programme></tv>')
    kinds = [type(i) for i in parse(io.BytesIO(x))]
    assert kinds == [GuideChannel, Programme, GuideChannel, Programme]


def test_interleaved_guide_matches_every_channel(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    now = int(time.time())

    def p(c):
        return f'<programme start="{_t(now - 600)}" stop="{_t(now + 600)}" channel="{c}"><title>X</title></programme>'
    provider.guide = lambda: ('<tv><channel id="news1.test"><display-name>News One</display-name></channel>'
                              + p("news1.test") + '<channel id="news2.test"><display-name>News Two</display-name></channel>'
                              + p("news2.test") + '<channel id="sport-x"><display-name>Sports One</display-name></channel>'
                              + p("sport-x") + "</tv>").encode()
    assert asyncio.run(ingest.refresh_guide(1))[0]
    with session_scope() as s:
        assert {c.name: c.epg_id for c in s.scalars(select(SourceChannel))} == {
            "News One": "news1.test", "News Two": "news2.test", "Sports One": "sport-x"}


def test_unusable_guide_keeps_the_previous_one(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    assert asyncio.run(ingest.refresh_guide(1))[0]
    good = store.stats(1)
    with session_scope() as s:
        epg_ids = {c.id: c.epg_id for c in s.scalars(select(SourceChannel))}
    for bad in (b"<html><body>Your account has expired</body></html>",
                gzip.compress(b"<html>nope</html>")):
        provider.guide = lambda bad=bad: bad
        ok, msg = asyncio.run(ingest.refresh_guide(1))
        assert not ok and "kept the previous one" in msg
        assert store.stats(1) == good
        with session_scope() as s:
            assert {c.id: c.epg_id for c in s.scalars(select(SourceChannel))} == epg_ids


def test_truncated_guide_is_held_back_once(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    assert asyncio.run(ingest.refresh_guide(1))[0]
    good = store.stats(1)
    full = fake_provider.guide_xml(int(time.time()))
    cut = full[: full.index(b"<programme", full.index(b"<programme") + 1) + 30]  # one programme, then cut off
    provider.guide = lambda: cut
    ok, msg = asyncio.run(ingest.refresh_guide(1))
    assert not ok and "kept the previous guide" in msg and store.stats(1) == good
    ok, msg = asyncio.run(ingest.refresh_guide(1))  # the same again: taken
    assert ok and store.stats(1)[0] < good[0]


def test_programme_started_over_12_hours_ago_is_on_now(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    tv = pair(admin, 1, "Lounge", 50)
    now = int(time.time())
    provider.guide = lambda: (
        '<tv><channel id="news1.test"><display-name>News One</display-name></channel>'
        f'<programme start="{_t(now - 30 * 3600)}" stop="{_t(now + 11 * 3600)}" channel="news1.test">'
        "<title>Day-long block</title></programme></tv>").encode()
    assert asyncio.run(ingest.refresh_guide(1))[0]
    with session_scope() as s:
        cid = s.scalars(select(SourceChannel).where(SourceChannel.external_id == "101")).one().id
    nn = admin.get(f"/api/v1/epg/now-next?channels={cid}", headers=tv).json()["channels"][str(cid)]
    assert nn[0]["title"] == "Day-long block"
    grid = admin.get(f"/api/v1/epg/grid?channels={cid}", headers=tv).json()
    assert "Day-long block" in str(grid)
