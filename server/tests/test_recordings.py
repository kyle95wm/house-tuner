"""Recordings as people see them: booking, who may do what, the pages, and playing them."""

import time

import pytest

from app import recordings
from app.db import session_scope
from app.epg import store
from app.epg.xmltv import Programme
from app.models import Recording, Source, SourceAccount, SourceChannel
from app.streams import recorder, recplay
from app.streams.slots import slots

from .conftest import csrf_of
from .test_accounts import add_user, login, post
from .test_links import ch
from .test_recorder import lines, rec  # noqa: F401 (fixtures)


@pytest.fixture(autouse=True)
def nobody_watching():
    yield
    recplay._watching.clear()


def web(c):
    """A signed-in browser's calls to /watch/api/recordings."""
    token = csrf_of(c, "/admin/account")

    def call(path="", **body):
        return c.post(f"/watch/api/recordings{path}", json=body, headers={"X-CSRF": token})
    return call


def listed(c):
    return c.get("/watch/api/recordings").json()


def guide(source, external, *progs):
    with session_scope() as s:
        c = s.get(SourceChannel, ch(source, external))
        c.epg_id = f"{external}.test"
        store.build(c.guide_source_id, [
            Programme(channel=f"{external}.test", start=a, stop=b, title=t, subtitle="", description="", category="",
                      episode="", icon="") for a, b, t in progs])


def finished(channel, title="Old film", user_id=None, data=b"x" * 188) -> int:
    """A recording made earlier, with a (nonsense) file."""
    now = int(time.time())
    with session_scope() as s:
        c = s.get(SourceChannel, channel)
        r = Recording(state="done", channel_id=c.id, channel_name=c.name, source_id=c.source_id, title=title,
                      start=now - 7200, end=now - 3600, seconds=3600, size=len(data), user_id=user_id,
                      gaps=[[now - 5000, now - 4880]])
        s.add(r)
        s.flush()
        r.file = f"{title} [{r.id}].ts"
        f = recorder.RecordingFile(recorder.folder() / r.file)
        f.open()
        f.append(data, 4.0, (now - 7200) * 1000, False)
        return r.id


@pytest.fixture
def sis(admin, rec):  # noqa: F811
    """Someone who can only watch."""
    add_user(admin, "sis", "viewer")
    return login(admin.app, "sis", "family-pass-1")


def test_booking_a_programme_from_the_guide(admin, sis):
    now = int(time.time())
    guide("Main", "101", (now - 1200, now + 1800, "On now"), (now + 7200, now + 9000, "The Final"))
    sis_can = web(sis)
    r = sis_can(channel_id=ch("Main", "101"), programme_start=now + 7200)
    assert r.status_code == 200, r.text
    d = r.json()["recording"]
    assert (d["title"], d["start"], d["end"], d["asked_by"]) == ("The Final", now + 7200, now + 9120, "Sis")
    assert d["can_stop"] and not d["can_delete"] and not d["playable"]
    r = sis_can(channel_id=ch("Main", "101"), programme_start=now + 7200)
    assert r.status_code == 400 and "already" in r.json()["message"]
    assert sis_can(channel_id=ch("Main", "101"), programme_start=now + 999).status_code == 400
    assert sis_can(channel_id=ch("Main", "101")).status_code == 400
    assert sis_can(channel_id=999_999, minutes=5).status_code == 404
    # One that's on now is recorded from now, and says how much had gone.
    d = sis_can(channel_id=ch("Main", "101"), programme_start=now - 1200).json()["recording"]
    assert 0 <= d["start"] - now < 5 and 1195 < d["late_s"] < 1210 and d["missing"] == []
    assert [x["title"] for x in listed(sis)["scheduled"]] == ["On now", "The Final"]
    page = admin.get("/admin/recordings").text
    assert "The Final" in page and "asked for by Sis" in page
    # Cancelled: gone from the list, and it can be booked again.
    rid = listed(sis)["scheduled"][1]["id"]
    assert sis_can(f"/{rid}/stop").status_code == 200
    assert [x["title"] for x in listed(sis)["scheduled"]] == ["On now"]
    assert sis_can(channel_id=ch("Main", "101"), programme_start=now + 7200).status_code == 200
    assert "Recording booked: The Final" in admin.get("/admin").text  # the change log


def test_recording_now_for_a_while(admin, sis, rec, lines):  # noqa: F811
    now = int(time.time())
    guide("Main", "101", (now - 1200, now + 1800, "The Game"))
    d = web(sis)(channel_id=ch("Main", "101"), minutes=60).json()["recording"]
    assert d["title"] == "The Game" and d["end"] - d["start"] == 3600 and d["programme_start"] is None
    assert web(sis)(channel_id=ch("Main", "101"), minutes=30).status_code == 400  # within the first
    rec.check()
    rec.wait_for(d["id"], 3)
    [d] = listed(sis)["recording"]
    assert d["playable"] and d["size"] > 0 and d["problem"] == "" and d["missing"] == []
    # A provider that goes away is said on the page.
    page = admin.get("/admin/recordings").text
    assert "Recording now" in page and "Still trying" not in page
    rec.job(d["id"]).problem = "Main isn't answering"
    assert "Main isn&#39;t answering. Still trying." in admin.get("/admin/recordings").text
    assert web(sis)(f"/{d['id']}/stop").status_code == 200
    rec.check()
    row = rec.ended(d["id"])
    assert row.state == "done" and row.cut_short and row.message == "Stopped by Sis"
    assert "Cut short: Stopped by Sis" in admin.get("/admin/recordings").text


def test_more_at_once_than_the_provider_sends(admin, rec):  # noqa: F811
    now = int(time.time())
    me = web(admin)
    guide("Main", "101", (now + 7200, now + 9000, "The Final"))
    guide("Main", "102", (now + 7200, now + 9000, "The Other Final"), (now + 20_000, now + 21_000, "Later"))
    assert me(channel_id=ch("Main", "101"), minutes=180).status_code == 200
    r = me(channel_id=ch("Main", "102"), programme_start=now + 7200)
    assert r.status_code == 409 and r.json()["reason"] == "clash"
    assert r.json()["message"].startswith("Main sends 1 channel at a time, and “News One” is being recorded then.")
    assert "another provider" in r.json()["message"]  # Backup has it too
    assert len(listed(admin)["scheduled"]) == 1
    assert me(channel_id=ch("Main", "102"), programme_start=now + 20_000).status_code == 200  # not at that time
    assert me(channel_id=ch("Main", "102"), programme_start=now + 7200, anyway=True).status_code == 200
    # The other provider has its own stream.
    assert me(channel_id=ch("Backup", "101"), minutes=30).status_code == 200


def test_whose_recordings_can_be_stopped_and_deleted(admin, sis, rec):  # noqa: F811
    uid = add_user(admin, "dad", "viewer")
    dad = login(admin.app, "dad", "family-pass-1")
    rid = web(sis)(channel_id=ch("Main", "101"), minutes=60).json()["recording"]["id"]
    old = finished(ch("Main", "101"))
    path = recorder.folder() / f"Old film [{old}].ts"
    # Someone else's: seen, not touched.
    [d] = listed(dad)["scheduled"]
    assert not d["can_stop"]
    r = web(dad)(f"/{rid}/stop")
    assert r.status_code == 403 and "Sis asked for this one" in r.text
    assert web(dad)(f"/{old}/delete").status_code == 403 and path.exists()
    assert post(dad, f"/admin/recordings/{old}/delete").status_code == 403
    post(dad, f"/admin/recordings/{rid}/stop")
    assert "Only whoever asked" in dad.get("/admin/recordings").text
    page = dad.get("/admin/recordings").text
    assert "Old film" in page and "/delete" not in page and f"/recordings/{rid}/stop" not in page
    # With the permission, both.
    admin.post_form(f"/admin/users/{uid}", {"action": "save", "name": "Dad", "active": "1", "perm_watch": "1", "perm_recordings": "1"})
    assert web(dad)(f"/{rid}/delete").status_code == 403  # not while it's booked
    assert web(dad)(f"/{rid}/stop").status_code == 200
    assert "2 min missing" in dad.get("/admin/recordings").text
    post(dad, f"/admin/recordings/{old}/delete")
    assert not path.exists() and not recorder.index_path(path).exists()
    assert listed(dad)["done"] == [] and "Deleted Old film" in dad.get("/admin/recordings").text
    assert web(dad)(f"/{old}/delete").status_code == 404


def test_a_private_sources_recordings_stay_with_its_accounts(admin, sis, rec):  # noqa: F811
    uid = add_user(admin, "dad", "viewer")
    dad = login(admin.app, "dad", "family-pass-1")
    with session_scope() as s:
        src = s.query(Source).filter_by(name="Backup").one()
        src.household = False
        s.add(SourceAccount(source_id=src.id, user_id=uid))
    rid = finished(ch("Backup", "101"), "Private film")
    assert [x["title"] for x in listed(dad)["done"]] == ["Private film"]
    assert listed(sis)["done"] == [] and "Private film" not in sis.get("/admin/recordings").text
    assert sis.get(f"/watch/api/recordings/{rid}/index.m3u8").status_code == 404
    assert web(sis)(channel_id=ch("Backup", "101"), minutes=5).status_code == 404
    assert dad.get(f"/watch/api/recordings/{rid}/video.m3u8").status_code == 200
    # Switched off for now: what it recorded is still there.
    with session_scope() as s:
        s.query(Source).filter_by(name="Backup").one().enabled = False
    assert len(listed(dad)["done"]) == 1


def test_stopping_a_recordings_stream_on_the_overview_follows_the_same_rules(admin, sis, rec, lines):  # noqa: F811
    add_user(admin, "dad", "family")  # may stop TVs' streams
    dad = login(admin.app, "dad", "family-pass-1")
    rid = web(sis)(channel_id=ch("Main", "101"), minutes=60).json()["recording"]["id"]
    rec.check()
    rec.wait_for(rid, 1)
    [lease] = slots.active()
    post(dad, f"/admin/streams/{lease.id}/stop")
    assert slots.active() == [lease] and "Only whoever asked" in dad.get("/admin").text
    admin.post_form(f"/admin/streams/{lease.id}/stop", {})
    rec.check()
    assert rec.ended(rid).message.startswith("Stopped by")


def test_playing_a_recording(admin, rec, lines):  # noqa: F811
    rid = rec.start(seconds=600)
    url = f"/watch/api/recordings/{rid}"
    rec.wait_for(rid, 4)
    # While it's being recorded: from the start, growing.
    text = admin.get(f"{url}/index.m3u8").text
    assert "TIME-OFFSET=0" in text and "ENDLIST" not in text and "video.ts" in text
    assert recplay.watching() == 1 and admin.get("/healthz").json()["recordings_soon"] == 1  # a deploy waits
    row = rec.finish(rid)
    text = admin.get(f"{url}/index.m3u8").text
    segs = recorder.read_index(recorder.folder() / row.file)
    assert text.count("#EXTINF") == len(segs) and "ENDLIST" in text
    r = admin.get(f"{url}/video.ts", headers={"Range": f"bytes={segs[1].offset}-{segs[1].offset + segs[1].size - 1}"})
    whole = (recorder.folder() / row.file).read_bytes()
    assert r.status_code == 206 and r.content == whole[segs[1].offset:segs[1].offset + segs[1].size]
    assert admin.get(f"{url}/sound/999.aac").status_code == 404
    admin.get(f"/watch?recording={rid}")
    # The file was removed by hand.
    (recorder.folder() / row.file).unlink()
    r = admin.get(f"{url}/index.m3u8")
    assert r.status_code == 404 and "gone" in r.text


def test_hidden_where_nothing_records(admin, provider):
    assert not recordings.on()
    assert 'id="rec-btn"' not in admin.get("/watch").text and "/admin/recordings" not in admin.get("/admin").text
    assert listed(admin)["on"] is False
    assert admin.get("/admin/recordings").status_code == 303
    assert web(admin)(channel_id=1, minutes=5).status_code == 404


def test_old_failures_drop_off_the_list(admin, rec):  # noqa: F811
    now = int(time.time())
    with session_scope() as s:
        for ago, title in ((3600, "Yesterday's"), (30 * 86400, "Last month's")):
            s.add(Recording(state="failed", title=title, start=now - ago - 60, end=now - ago, message="The server was off",
                            source_id=s.query(Source).first().id))
    assert [x["title"] for x in listed(admin)["failed"]] == ["Yesterday's"]
    assert "The server was off" in admin.get("/admin/recordings").text


def test_starting_early_and_ending_late(admin, sis, rec):  # noqa: F811
    now = int(time.time())
    at = now + 7200
    guide("Main", "101", (now - 1200, now + 1800, "On now"), (at, at + 1800, "The Final"))
    me, sis_can = web(admin), web(sis)
    body = dict(channel_id=ch("Main", "101"), programme_start=at)
    for wrong in (dict(before_min=-1), dict(before_min=61), dict(after_min=241)):
        assert me(**body, **wrong).status_code == 422
    d = me(**body, before_min=15, after_min=90).json()["recording"]
    assert (d["start"], d["end"], d["before_min"], d["after_min"]) == (at - 900, at + 1800 + 5400, 15, 90) and d["can_change"]
    page = admin.get("/admin/recordings").text
    assert "recording 15 min early" in page and "recording 90 min more" in page
    # The guide moves it: still as early and as late.
    guide("Main", "101", (at + 600, at + 2400, "The Final"))
    with session_scope() as s:
        assert recorder.follow_guide(s) == 1
    [d] = listed(admin)["scheduled"]
    assert (d["start"], d["end"]) == (at + 600 - 900, at + 2400 + 5400)
    # Changed later, by whoever asked for it.
    times = f"/{d['id']}/times"
    assert not listed(sis)["scheduled"][0]["can_change"]
    assert sis_can(times, before_min=0, after_min=0).status_code == 403
    d = me(times, before_min=0, after_min=0).json()["recording"]
    assert (d["start"], d["end"], d["before_min"], d["after_min"]) == (at + 600, at + 2400, 0, 0)
    assert me("/999999/times", before_min=0, after_min=0).status_code == 404
    # One for a set time has no programme to be early for.
    guide("Main", "102")
    rid = me(channel_id=ch("Main", "102"), minutes=30).json()["recording"]["id"]
    assert me(f"/{rid}/times", before_min=0, after_min=30).status_code == 400
    assert "Recording&#39;s times changed: The Final" in admin.get("/admin").text


def test_ending_later_while_it_records(admin, rec, lines):  # noqa: F811
    now = int(time.time())
    guide("Main", "101", (now - 1200, now + 1800, "The Game"))
    me = web(admin)
    d = me(channel_id=ch("Main", "101"), programme_start=now - 1200, before_min=30).json()["recording"]
    assert 0 <= d["start"] - now < 5 and d["end"] == now + 1800 + 120
    rec.check()
    rec.wait_for(d["id"], 2)
    started = d["start"]
    d = me(f"/{d['id']}/times", before_min=60, after_min=120).json()["recording"]
    assert (d["start"], d["end"], d["before_min"], d["after_min"]) == (started, now + 1800 + 7200, 30, 120)
    rec.check()
    assert rec.job(d["id"]).end == now + 1800 + 7200  # the recorder has it too
    # Not to a time that has gone: that's stopping it.
    with session_scope() as s:
        s.get(Recording, d["id"]).programme_stop = now - 600
    r = me(f"/{d['id']}/times", before_min=0, after_min=0)
    assert r.status_code == 400 and "stop it" in r.json()["message"]
    assert rec.row(d["id"]).state == "recording"
    rec.finish(d["id"])
    assert me(f"/{d['id']}/times", before_min=0, after_min=60).status_code == 400


def test_longer_than_the_provider_can_send(admin, rec):  # noqa: F811
    at = int(time.time()) + 7200
    guide("Main", "101", (at, at + 1800, "The Final"))
    me = web(admin)
    d = me(channel_id=ch("Main", "101"), programme_start=at).json()["recording"]
    guide("Main", "102", (at + 3600, at + 5400, "The Film"))  # (in place of the other's)
    assert me(channel_id=ch("Main", "102"), programme_start=at + 3600).status_code == 200
    r = me(f"/{d['id']}/times", before_min=2, after_min=60)
    assert r.status_code == 409 and "“The Film”" in r.json()["message"]
    assert me(f"/{d['id']}/times", before_min=2, after_min=15).status_code == 200  # doesn't reach it
    assert me(f"/{d['id']}/times", before_min=2, after_min=60, anyway=True).status_code == 200
    assert me(f"/{d['id']}/times", before_min=0, after_min=30).status_code == 200  # shorter: nothing to ask


def test_recordings_from_before_have_the_usual_times(admin, rec):  # noqa: F811
    from sqlalchemy import text

    from app import db
    rid = finished(ch("Main", "101"))
    with db.get_engine().begin() as c:
        for name in ("pad_before", "pad_after"):
            c.execute(text(f"ALTER TABLE recordings DROP COLUMN {name}"))
        db._migrate(c, 20)
    assert (rec.row(rid).pad_before, rec.row(rid).pad_after) == (120, 600)
