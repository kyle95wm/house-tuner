import asyncio
import io
import time

from app.db import session_scope
from app.epg import ingest, store
from app.epg.xmltv import episode_label, name_key, parse, parse_time
from app.models import Source, SourceChannel

from .conftest import XTREAM_SOURCE
from .test_slots import pair


def test_xmltv_basics():
    assert parse_time("20261210100000 +0100") == parse_time("20261210090000") == parse_time("20261210090000 +0000")
    assert parse_time("202612100900 -0500") == parse_time("20261210140000")
    assert parse_time("junk") is None
    assert episode_label([("xmltv_ns", "1.4.0/1")]) == "S2 E5"
    assert episode_label([("xmltv_ns", ".11."), ("onscreen", "S9")]) == "E12"
    assert episode_label([("onscreen", "Ep. 3")]) == "Ep. 3"
    assert name_key("US: SYFY HD") == name_key("Syfy (East)") == "syfy"
    # Entities aren't expanded (no billion laughs), and the file isn't fetched from anywhere.
    bomb = b'<?xml version="1.0"?><!DOCTYPE tv [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;">]>' \
           b'<tv><programme start="20261210090000" channel="c"><title>&b;</title></programme></tv>'
    items = list(parse(io.BytesIO(bomb)))
    assert len(items) <= 1 and all("aaaaaaaaaaaaaaaaaaaa" not in getattr(i, "title", "") for i in items)


def _setup(admin):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    tv = pair(admin, 1, "Lounge", 50)
    ok, msg = asyncio.run(ingest.refresh_guide(1))
    assert ok, msg
    with session_scope() as s:
        ids = {c.name: c.id for c in s.query(SourceChannel)}
    return tv, ids


def test_guide_matches_and_serves_now_next(admin, provider):
    tv, ids = _setup(admin)
    with session_scope() as s:
        src = s.get(Source, 1)
        assert src.epg_ok and src.epg_message.endswith("programmes for 2 of 3 channels")
        epg = {c.name: c.epg_id for c in s.query(SourceChannel)}
    assert epg == {"News One": "news1.test", "News Two": "", "Sports One": "sport-x"}  # by id, none, by name
    n, chans, _first, _last = store.stats(1)
    assert chans == 2 and n > 0  # the unused guide channel isn't stored

    lineup = admin.get("/api/v1/lineup", headers=tv).json()
    assert {c["name"]: c["epg_id"] for c in lineup["channels"]}["Sports One"] == "sport-x"

    q = ",".join(str(i) for i in ids.values())
    r = admin.get(f"/api/v1/epg/now-next?channels={q}", headers=tv).json()
    news = r["channels"][str(ids["News One"])]
    assert news[0]["title"] == "News at 0" and news[1]["title"] == "News at 1"
    assert news[0]["start"] <= r["now"] < news[0]["stop"] and news[0]["description"] == "Headlines 0"
    assert news[0]["episode"] == "S1 E1"
    assert str(ids["News Two"]) not in r["channels"]
    assert r["channels"][str(ids["Sports One"])][0]["title"] == "Big Match 0"


def test_guide_grid_and_search(admin, provider):
    tv, ids = _setup(admin)
    now = int(time.time())
    h = now - now % 3600
    g = admin.get(f"/api/v1/epg/grid?channels={ids['News One']}&start={h - 3600}&end={h + 2 * 3600}", headers=tv).json()
    assert [p["title"] for p in g["channels"][str(ids["News One"])]] == ["News at -1", "News at 0", "News at 1"]
    # Catch-up (7 days) keeps the past; without catch-up, only the last 6 hours.
    g = admin.get(f"/api/v1/epg/grid?channels={ids['News One']},{ids['Sports One']}&start={h - 20 * 3600}&end={h - 19 * 3600}", headers=tv).json()
    assert g["channels"][str(ids["News One"])][0]["title"] == "News at -20"
    assert g["channels"][str(ids["Sports One"])] == []
    assert admin.get(f"/api/v1/epg/grid?channels=1&start={h}&end={h + 30 * 3600}", headers=tv).status_code == 400

    found = admin.get("/api/v1/epg/search?q=big match", headers=tv).json()["results"]
    assert found[0]["title"] == "Big Match 0" and found[0]["channel_id"] == ids["Sports One"]
    assert all(r["stop"] > now for r in found)  # Sports One keeps no archive: nothing past
    assert len({(r["channel_id"], r["start"]) for r in found}) == len(found)  # the repeat comes once
    news = admin.get("/api/v1/epg/search?q=news at", headers=tv).json()["results"]
    upcoming = [r for r in news if not r.get("catchup")]
    past = [r for r in news if r.get("catchup")]
    assert upcoming[0]["title"] == "News at 0" and all(r["stop"] > now for r in upcoming)
    # News One keeps 7 days: past programmes come after, most recent first.
    assert past[0]["title"] == "News at -1" and past[1]["title"] == "News at -2"
    assert all(r["stop"] <= now for r in past)
    assert admin.get("/api/v1/epg/search?q=100%", headers=tv).json()["results"] == []
    # An excluded channel's programmes aren't found.
    with session_scope() as s:
        s.get(SourceChannel, ids["Sports One"]).excluded = True
    assert admin.get("/api/v1/epg/search?q=big match", headers=tv).json()["results"] == []


def test_guide_failure_keeps_the_old_guide(admin, provider):
    tv, ids = _setup(admin)
    with session_scope() as s:
        s.get(Source, 1).password = "wrong"
    ok, msg = asyncio.run(ingest.refresh_guide(1))
    assert not ok and "401" in msg
    r = admin.get(f"/api/v1/epg/now-next?channels={ids['News One']}", headers=tv).json()
    assert r["channels"][str(ids["News One"])][0]["title"] == "News at 0"
    assert "✗ guide download returned HTTP 401" in admin.get("/admin/sources").text
    # Deleting the source deletes its guide.
    admin.post_form("/admin/sources/1/delete", {"confirm": "on"})
    assert not store.guide_path(1).exists()


def test_search_ranks_whole_words_first():
    from app.api.epg import relevance
    assert relevance("The Office", ["office"]) == 0
    assert relevance("Office Hours", ["office"]) == 1
    assert relevance("Officer Friendly - S01E24", ["office"]) == 2


def test_guide_override_can_borrow_another_sources_guide(admin, provider, monkeypatch):
    from app.admin import routes
    tv, ids = _setup(admin)
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "name": "Backup", "number_start": "1001"})
    with session_scope() as s:
        b2 = s.query(SourceChannel).filter_by(source_id=2, name="News Two").one().id
    fetched = []
    monkeypatch.setattr(routes, "_start_guide_fetch", fetched.append)

    # The admin page searches every source's guide (Backup has none yet).
    page = admin.get(f"/admin/channels/{b2}/guide?q=elsewhere").text
    assert "nowhere.test" in page and "Main's guide" in page

    # Not stored yet (no channel used it), so Main's guide is fetched again to keep it.
    admin.post_form(f"/admin/channels/{b2}/guide", {"action": "use", "source_id": "1", "guide_id": "nowhere.test"})
    assert fetched == [1]
    assert asyncio.run(ingest.refresh_guide(1))[0]
    with session_scope() as s:
        c = s.get(SourceChannel, b2)
        assert (c.epg_id, c.epg_source_id, c.epg_override_source_id) == ("nowhere.test", 1, 1)
    r = admin.get(f"/api/v1/epg/now-next?channels={b2}", headers=tv).json()
    assert r["channels"][str(b2)][0]["title"] == "Unused"
    # Backup's own guide fetch leaves the borrowed guide alone.
    assert asyncio.run(ingest.refresh_guide(2))[0]
    with session_scope() as s:
        assert s.get(SourceChannel, b2).epg_id == "nowhere.test"

    # A guide channel already stored takes effect at once, no fetch.
    admin.post_form(f"/admin/channels/{ids['News Two']}/guide", {"action": "use", "source_id": "1", "guide_id": "sport-x"})
    assert fetched == [1]
    with session_scope() as s:
        c = s.get(SourceChannel, ids["News Two"])
        assert (c.epg_id, c.epg_source_id, c.epg_override_source_id) == ("sport-x", None, None)
    assert asyncio.run(ingest.refresh_guide(1))[0]  # and a fetch keeps it
    with session_scope() as s:
        assert s.get(SourceChannel, ids["News Two"]).epg_id == "sport-x"

    # Back to automatic: News Two has no tvg-id, so its provider's guide is matched again.
    admin.post_form(f"/admin/channels/{b2}/guide", {"action": "auto"})
    assert fetched == [1, 2]
    with session_scope() as s:
        c = s.get(SourceChannel, b2)
        assert (c.epg_id, c.epg_override, c.epg_source_id) == ("", "", None)

    # Deleting Main sends channels that borrowed its guide back to automatic.
    admin.post_form(f"/admin/channels/{b2}/guide", {"action": "use", "source_id": "1", "guide_id": "news1.test"})
    admin.post_form("/admin/sources/1/delete", {"confirm": "on"})
    with session_scope() as s:
        c = s.get(SourceChannel, b2)
        assert (c.epg_id, c.epg_override, c.epg_source_id, c.epg_override_source_id) == ("", "", None, None)


def test_the_web_player_gets_the_same_guide_grid(admin, provider):
    _, ids = _setup(admin)  # the admin client is signed in, like a browser
    now = int(time.time())
    h = now - now % 3600
    g = admin.get(f"/watch/api/grid?channels={ids['News One']},{ids['News Two']}&start={h - 3600}&end={h + 2 * 3600}").json()
    assert [p["title"] for p in g["channels"][str(ids["News One"])]] == ["News at -1", "News at 0", "News at 1"]
    assert str(ids["News Two"]) not in g["channels"]  # no guide for it
    assert g["start"] == h - 3600 and g["now"] >= now
    assert admin.get(f"/watch/api/grid?channels=1&start={h}&end={h + 30 * 3600}").status_code == 400
