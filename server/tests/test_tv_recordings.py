"""Recordings on the TVs (api/recordings.py)."""

import time

from app.db import session_scope
from app.models import Device, Source, SourceAccount
from app.streams import recorder, recplay

from .test_accounts import add_user, login
from .test_links import ch
from .test_recorder import lines, rec  # noqa: F401 (fixtures)
from .test_recordings import finished, guide, listed, nobody_watching, web  # noqa: F401
from .test_slots import pair

URL = "/api/v1/recordings"


def tv(admin, n, name, **changes):
    headers = pair(admin, n, name, 50)
    if changes:
        with session_scope() as s:
            d = s.query(Device).filter_by(name=name).one()
            for k, v in changes.items():
                setattr(d, k, v)
    return headers


def test_booking_from_a_tv(admin, rec):  # noqa: F811
    living, bedroom = tv(admin, 1, "Living Room"), tv(admin, 2, "Bedroom")
    assert admin.get("/api/v1/lineup/version", headers=living).json()["recordings"] is True
    now = int(time.time())
    guide("Main", "101", (now - 1200, now + 1800, "On now"), (now + 7200, now + 9000, "The Final"))
    r = admin.post(URL, headers=living, json={"channel_id": ch("Main", "101"), "programme_start": now + 7200})
    assert r.status_code == 200, r.text
    d = r.json()["recording"]
    assert (d["title"], d["asked_by"], d["can_stop"], d["can_delete"]) == ("The Final", "Living Room", True, False)
    r = admin.post(URL, headers=living, json={"channel_id": ch("Main", "101"), "programme_start": now + 7200})
    assert r.status_code == 400 and "already" in r.json()["detail"]["message"]
    assert admin.post(URL, headers=living, json={"channel_id": 999_999, "minutes": 5}).status_code == 404
    assert admin.post(URL, headers=living, json={"channel_id": ch("Main", "101")}).status_code == 400
    # More at once than the provider sends: asked first.
    body = {"channel_id": ch("Main", "102"), "minutes": 180}
    r = admin.post(URL, headers=living, json=body)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "clash" and "“The Final”" in r.json()["detail"]["message"]
    assert admin.post(URL, headers=living, json={**body, "anyway": True}).status_code == 200
    # The household's TVs count as one: any of them can cancel it.
    assert admin.post(f"{URL}/{d['id']}/stop", headers=bedroom).status_code == 200
    assert [x["title"] for x in admin.get(URL, headers=bedroom).json()["scheduled"]] == ["News Two"]
    log = admin.get("/admin").text
    assert "Recording booked: The Final" in log and "Recording cancelled: The Final" in log and "Bedroom" in log


def test_stopping_and_deleting_from_a_tv_needs_its_tick(admin, rec):  # noqa: F811
    add_user(admin, "sis", "viewer")
    sis = login(admin.app, "sis", "family-pass-1")
    living = tv(admin, 1, "Living Room")
    rid = web(sis)(channel_id=ch("Main", "101"), minutes=60).json()["recording"]["id"]
    old = finished(ch("Main", "101"))
    r = admin.post(f"{URL}/{rid}/stop", headers=living)
    assert r.status_code == 403 and "Sis asked for this one" in r.json()["detail"]["message"]
    assert admin.delete(f"{URL}/{old}", headers=living).status_code == 403
    [d] = admin.get(URL, headers=living).json()["done"]
    assert not d["can_delete"] and d["playable"]
    # The tick on the Devices page.
    page = admin.get("/admin/devices").text
    assert 'name="manage_recordings"' in page
    device = pair_id(1)
    save = {"action": "save", "name": "Living Room", "priority": "50", "recordings_box": "1"}
    admin.post_form(f"/admin/devices/{device}", {**save, "manage_recordings": "on"})
    assert admin.delete(f"{URL}/{rid}", headers=living).status_code == 409  # still booked
    assert admin.post(f"{URL}/{rid}/stop", headers=living).status_code == 200
    assert admin.delete(f"{URL}/{old}", headers=living).status_code == 200
    assert not (recorder.folder() / f"Old film [{old}].ts").exists()
    assert admin.delete(f"{URL}/{old}", headers=living).status_code == 404
    # A page without the box leaves it as it was; unticked takes it away.
    admin.post_form(f"/admin/devices/{device}", {k: v for k, v in save.items() if k != "recordings_box"})
    with session_scope() as s:
        assert s.get(Device, device).manage_recordings
    admin.post_form(f"/admin/devices/{device}", save)
    with session_scope() as s:
        assert not s.get(Device, device).manage_recordings


def pair_id(n: int) -> str:
    return f"4f1c2b9e-0000-4000-8000-00000000010{n}"


def test_the_tick_is_only_given_by_someone_who_may_delete_them(admin, rec):  # noqa: F811
    tv(admin, 1, "Living Room")
    uid = add_user(admin, "dad", "viewer")
    admin.post_form(f"/admin/users/{uid}", {"action": "save", "name": "Dad", "active": "1", "perm_watch": "1", "perm_tvs": "1"})
    dad = login(admin.app, "dad", "family-pass-1")
    assert 'name="manage_recordings"' not in dad.get("/admin/devices").text
    from .test_accounts import post
    post(dad, f"/admin/devices/{pair_id(1)}", {"action": "save", "name": "Den", "recordings_box": "1", "manage_recordings": "on"})
    with session_scope() as s:
        d = s.get(Device, pair_id(1))
        assert d.name == "Den" and not d.manage_recordings


def test_a_private_sources_recordings_only_show_on_its_persons_tv(admin, rec):  # noqa: F811
    uid = add_user(admin, "dad", "viewer")
    dads, living = tv(admin, 1, "Dad's TV", user_id=uid), tv(admin, 2, "Living Room", manage_recordings=True)
    with session_scope() as s:
        src = s.query(Source).filter_by(name="Backup").one()
        src.household = False
        s.add(SourceAccount(source_id=src.id, user_id=uid))
    rid = finished(ch("Backup", "101"), "Private film")  # nobody's: its account was deleted
    assert [x["title"] for x in admin.get(URL, headers=dads).json()["done"]] == ["Private film"]
    assert admin.get(URL, headers=living).json()["done"] == []
    assert admin.get(f"{URL}/{rid}/index.m3u8", headers=living).status_code == 404
    assert admin.get(f"{URL}/{rid}/video.ts", headers=living).status_code == 404
    assert admin.delete(f"{URL}/{rid}", headers=living).status_code == 404
    assert admin.post(URL, headers=living, json={"channel_id": ch("Backup", "101"), "minutes": 5}).status_code == 404
    # What Dad's TV asks for is Dad's: his browser can stop it, the household's TVs can't.
    r = admin.post(URL, headers=dads, json={"channel_id": ch("Main", "101"), "minutes": 30}).json()["recording"]
    [d] = listed(login(admin.app, "dad", "family-pass-1"))["scheduled"]
    assert d["id"] == r["id"] and d["can_stop"]


def test_playing_a_recording_on_a_tv(admin, rec, lines):  # noqa: F811
    living = tv(admin, 1, "Living Room")
    rid = rec.start(seconds=600)
    rec.wait_for(rid, 4)
    text = admin.get(f"{URL}/{rid}/index.m3u8", headers=living).text
    assert "TIME-OFFSET=0" in text and "ENDLIST" not in text and "video.ts" in text
    assert recplay.watching() == 1  # a deploy waits
    row = rec.finish(rid)
    text = admin.get(f"{URL}/{rid}/index.m3u8", headers=living).text
    segs = recorder.read_index(recorder.folder() / row.file)
    assert text.count("#EXTINF") == len(segs) and "ENDLIST" in text
    r = admin.get(f"{URL}/{rid}/video.ts", headers={**living, "Range": f"bytes={segs[1].offset}-{segs[1].offset + segs[1].size - 1}"})
    assert r.status_code == 206 and len(r.content) == segs[1].size
    for path in ("", f"/{rid}/index.m3u8", f"/{rid}/video.ts"):
        assert admin.get(URL + path).status_code == 401
    (recorder.folder() / row.file).unlink()
    r = admin.get(f"{URL}/{rid}/index.m3u8", headers=living)
    assert r.status_code == 404 and "gone" in r.json()["detail"]["message"]


def test_a_server_that_doesnt_record(admin, provider):
    living = pair(admin, 1, "Living Room", 50)
    assert admin.get("/api/v1/lineup/version", headers=living).json()["recordings"] is False
    assert admin.get(URL, headers=living).json()["on"] is False
    assert admin.post(f"{URL}/1/stop", headers=living).status_code == 404
    assert 'name="manage_recordings"' not in admin.get("/admin/devices").text


def test_changing_the_times_from_a_tv(admin, rec):  # noqa: F811
    add_user(admin, "sis", "viewer")
    sis = login(admin.app, "sis", "family-pass-1")
    living = tv(admin, 1, "Living Room")
    at = int(time.time()) + 7200
    guide("Main", "101", (at, at + 1800, "The Final"), (at + 18_000, at + 19_800, "Much Later"))
    body = {"channel_id": ch("Main", "101"), "programme_start": at}
    d = admin.post(URL, headers=living, json={**body, "before_min": 5, "after_min": 60}).json()["recording"]
    assert (d["start"], d["end"]) == (at - 300, at + 1800 + 3600) and d["can_change"]
    d = admin.post(f"{URL}/{d['id']}/times", headers=living, json={"before_min": 0, "after_min": 30}).json()["recording"]
    assert (d["start"], d["end"], d["before_min"], d["after_min"]) == (at, at + 3600, 0, 30)
    assert admin.post(f"{URL}/{d['id']}/times", headers=living, json={"before_min": 0, "after_min": 999}).status_code == 422
    # Nothing said (an app from before this): the usual.
    d = admin.post(URL, headers=living, json={**body, "programme_start": at + 18_000}).json()["recording"]
    assert (d["start"], d["end"]) == (at + 18_000, at + 19_800 + 120)
    # Someone else's isn't this TV's to change.
    guide("Backup", "101", (at, at + 1800, "Hers"))
    d = web(sis)(channel_id=ch("Backup", "101"), programme_start=at).json()["recording"]
    r = admin.post(f"{URL}/{d['id']}/times", headers=living, json={"before_min": 0, "after_min": 0})
    assert r.status_code == 403 and "Sis asked for this one" in r.json()["detail"]["message"]


def test_recording_from_the_start_from_a_tv(admin, rec):  # noqa: F811
    living = tv(admin, 1, "Living Room")
    now = int(time.time())
    guide("Main", "101", (now - 1200, now + 1800, "On now"))
    body = {"channel_id": ch("Main", "101"), "programme_start": now - 1200, "from_start": True}
    r = admin.post(URL, headers=living, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["recording"]["start"] == now - 1200 and r.json()["recording"]["late_s"] == 0
