"""Provider expiry warnings, and viewing stats."""

import time
from types import SimpleNamespace

import pytest

from app import stats
from app.db import session_scope
from app.epg import store
from app.epg.xmltv import Programme
from app.expiry import account_warning
from app.models import Source, SourceChannel, ViewingSession
from app.streams import slots as slots_module
from app.streams import timeshift
from app.streams.slots import slots

from .conftest import XTREAM_SOURCE
from .test_links import ch, tune
from .test_slots import pair

DAY = 86400


def src(**info):
    return SimpleNamespace(name="SS TV", enabled=True, type="xtream", account_info=info)


def test_expiry_warns_two_weeks_ahead():
    now = 1_800_000_000
    assert account_warning(src(status="Active", exp_date=str(now + 30 * DAY)), now) is None
    w = account_warning(src(status="Active", exp_date=str(now + 9 * DAY + 60)), now)
    assert w["level"] == "soon" and w["days"] == 9 and "expires in 9 days" in w["text"]
    assert "tomorrow" in account_warning(src(status="Active", exp_date=str(now + DAY + 5)), now)["text"]
    assert account_warning(src(status="Active", exp_date=str(now - 5)), now)["level"] == "expired"
    assert account_warning(src(status="Banned", exp_date=str(now + 90 * DAY)), now)["level"] == "inactive"
    # Unlimited accounts (no date), M3U sources and disabled ones: nothing to say.
    assert account_warning(src(status="Active", exp_date=None), now) is None
    assert account_warning(SimpleNamespace(name="x", enabled=True, type="m3u", account_info={}), now) is None


def test_overview_shows_the_warning(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    with session_scope() as s:
        source = s.query(Source).one()
        source.account_info = {"status": "Active", "exp_date": str(int(time.time()) + 3 * DAY + 60)}
    assert "Main&#39;s account expires in 3 days" in admin.get("/admin").text or "Main's account expires in 3 days" in admin.get("/admin").text
    assert "expires in 3 days" in admin.get("/admin/sources").text


@pytest.fixture
def two_tvs(admin, provider, monkeypatch):
    monkeypatch.setattr(slots_module, "TAKEOVER_WAIT_S", 0.2)
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "max_streams": "1"})
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "name": "Backup", "max_streams": "1"})
    return pair(admin, 1, "Living Room", 50), pair(admin, 2, "Bedroom", 50), pair(admin, 3, "Kitchen", 50)


def test_now_playing_shows_the_programme_and_time_left(admin, two_tvs, monkeypatch):
    living, bedroom, kitchen = two_tvs
    now = int(time.time())
    main1, main2 = ch("Main", "101"), ch("Main", "102")
    with session_scope() as s:
        for c in s.query(SourceChannel):  # only Main's channels have a guide
            c.epg_id = {main1: "news1.test", main2: "news2.test"}.get(c.id, "")
        main = s.get(SourceChannel, main1).source_id
    store.build(main, [
        Programme("news1.test", now - 1800, now + 5400, "News <at> Ten"),
        Programme("news1.test", now + 5400, now + 9000, "Late Film"),
        Programme("news2.test", now + 600, now + 4200, "Not On Yet"),
    ])
    lease = tune(admin, living, main1).json()["lease_id"]
    tune(admin, bedroom, main1)  # plays from Backup, which has no guide of its own
    page = admin.get("/admin").text
    assert page.count("News &lt;at&gt; Ten") == 2 and page.count("Up next: Late Film</span>") == 2
    assert page.count("width: 25%") == 2 and page.count("1 h 30 min left") == 2

    # Paused live TV: where it's up to isn't known, so no programme.
    monkeypatch.setitem(timeshift.recordings, lease, SimpleNamespace(label=lambda: "paused 3 min ago"))
    page = admin.get("/admin").text
    assert "paused 3 min ago" in page and page.count("News &lt;at&gt; Ten") == 1
    monkeypatch.delitem(timeshift.recordings, lease)

    # A gap in the guide: the next programme is only up next, not on.
    tune(admin, living, main2)
    page = admin.get("/admin").text
    assert "News Two" in page and "Up next: Not On Yet (in 10 min)" in page
    assert page.count('class="bar"') == 1  # just the Bedroom's


def age_leases(seconds: float) -> None:
    """Pretend every playing stream started [seconds] ago."""
    for lease in slots.active():
        lease.started -= seconds


def test_viewing_is_recorded_with_fallbacks_and_full_providers(admin, two_tvs):
    living, bedroom, kitchen = two_tvs
    first = tune(admin, living, ch("Main", "101")).json()
    tune(admin, bedroom, ch("Main", "101"))  # Main is full: plays from Backup
    assert tune(admin, kitchen, ch("Main", "102")).status_code == 409  # both full
    age_leases(600)
    admin.delete(f"/api/v1/streams/{first['lease_id']}", headers=living)
    tune(admin, living, ch("Main", "201"))  # a quick zap: not counted
    tune(admin, living, ch("Main", "102"))
    assert stats.flush() == 1

    with session_scope() as s:
        rows = s.query(ViewingSession).all()
        assert [(r.device_name, r.channel_name, r.source_name) for r in rows] == [("Living Room", "News One", "Main")]
        assert 590 <= rows[0].seconds <= 610

    age_leases(1200)
    for lease in list(slots.active()):
        slots.stop(lease.id)
    stats.flush()
    page = admin.get("/admin/viewing?days=7").text
    assert "News One" in page and "Bedroom" in page and "Living Room" in page
    assert "(Main was full)" in page  # Bedroom's News One came from Backup
    assert "1 time" in page  # Kitchen found both providers full

    # Viewer accounts can see it (Now playing); there's no editing on it anyway.
    with session_scope() as s:
        b = s.query(ViewingSession).filter_by(device_name="Bedroom").one()
        assert (b.channel_name, b.source_name, b.fallback_from) == ("News One", "Backup", "Main")


def test_old_viewing_is_forgotten(admin, provider):
    with session_scope() as s:
        s.add(ViewingSession(started=time.time() - 400 * DAY, seconds=60, device_id="x", device_name="Old",
                             source_id=1, source_name="Main", channel_id=1, channel_name="Gone"))
    slots.finished.append({"device_id": "x", "device_name": "New", "source_id": 1, "source_name": "Main",
                           "channel_id": 1, "channel_name": "Kept", "catchup": False, "fallback_from": "",
                           "took_over": "", "ended_reason": "released", "started": time.time() - 60, "ended": time.time()})
    stats.flush()
    with session_scope() as s:
        assert [r.channel_name for r in s.query(ViewingSession).all()] == ["Kept"]
