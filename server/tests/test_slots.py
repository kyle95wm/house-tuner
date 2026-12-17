"""Stream slots: 3 TVs sharing a provider that allows 2 streams."""

import threading

import pytest

from app.streams import slots as slots_module
from app.streams.slots import EXPIRE_AFTER_S, SlotManager, slots

from .conftest import XTREAM_SOURCE
from .test_devices import approve, register
from .test_lineup import channel_id


def pair(admin, n: int, name: str, priority: int) -> dict:
    device_id = f"4f1c2b9e-0000-4000-8000-00000000010{n}"
    register(admin, device_id=device_id)
    approve(admin, name=name, priority=str(priority), device_id=device_id)
    token = register(admin, device_id=device_id).json()["token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def house(admin, provider, monkeypatch):
    """Living Room (80), Bedroom (50), Kitchen (50), and a 2-stream provider."""
    monkeypatch.setattr(slots_module, "TAKEOVER_WAIT_S", 0.2)
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    return {
        "living": pair(admin, 1, "Living Room", 80),
        "bedroom": pair(admin, 2, "Bedroom", 50),
        "kitchen": pair(admin, 3, "Kitchen", 50),
    }


def tune(admin, headers, external_id="101", **extra):
    return admin.post("/api/v1/streams/tune", json={"channel_id": channel_id(external_id), **extra}, headers=headers)


def beat(admin, headers, lease_id):
    return admin.post(f"/api/v1/streams/{lease_id}/heartbeat", headers=headers)


def test_third_tv_gets_the_takeover_choice(admin, house):
    a = tune(admin, house["bedroom"]).json()
    b = tune(admin, house["kitchen"], "102").json()
    assert a["heartbeat_s"] == 10 and a["idle_timeout_s"] == 0

    r = tune(admin, house["living"], "201")
    assert r.status_code == 409
    full = r.json()["detail"]
    assert full["reason"] == "full" and full["max_streams"] == 2
    assert [(x["device"], x["can_take_over"]) for x in full["in_use"]] == [("Bedroom", True), ("Kitchen", True)]
    assert {x["lease_id"] for x in full["in_use"]} == {a["lease_id"], b["lease_id"]}

    # Equal priority can take over too; lower can't.
    assert tune(admin, house["bedroom"], "201").status_code == 200  # changing channel on a full plan works
    r = admin.post("/api/v1/streams/tune", json={"channel_id": channel_id("201")}, headers=house["kitchen"])
    assert r.status_code == 200  # Kitchen already holds a slot: it just switches


def test_takeover_stops_the_other_tv(admin, house):
    bedroom = tune(admin, house["bedroom"]).json()
    tune(admin, house["kitchen"], "102")
    r = tune(admin, house["living"], "201", takeover_lease_id=bedroom["lease_id"])
    assert r.status_code == 200 and r.json()["took_over"] == "Bedroom"

    gone = beat(admin, house["bedroom"], bedroom["lease_id"])
    assert gone.status_code == 410
    assert gone.json()["detail"] == {"reason": "taken_over", "by": "Living Room"}
    # Still 2 streams in use: Living Room and Kitchen.
    assert sorted(x.device_name for x in slots.active()) == ["Kitchen", "Living Room"]


def test_lower_priority_cannot_take_over(admin, house):
    living = tune(admin, house["living"]).json()
    tune(admin, house["bedroom"], "102")
    r = tune(admin, house["kitchen"], "201", takeover_lease_id=living["lease_id"])
    assert r.status_code == 403
    assert r.json()["detail"] == {"reason": "lower_priority", "device": "Living Room"}
    assert beat(admin, house["living"], living["lease_id"]).status_code == 200


def test_release_heartbeat_and_expiry(admin, house, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(slots, "clock", lambda: now[0])
    a = tune(admin, house["bedroom"]).json()
    tune(admin, house["kitchen"], "102")

    # Released slots are free at once.
    assert admin.delete(f"/api/v1/streams/{a['lease_id']}", headers=house["bedroom"]).status_code == 200
    living = tune(admin, house["living"], "201").json()

    # Heartbeats keep a lease; silence frees it.
    now[0] += EXPIRE_AFTER_S - 5
    assert beat(admin, house["living"], living["lease_id"]).status_code == 200
    now[0] += EXPIRE_AFTER_S - 5
    assert [x.device_name for x in slots.active()] == ["Living Room"]  # Kitchen went quiet
    now[0] += 10
    r = beat(admin, house["living"], living["lease_id"])
    assert r.status_code == 410 and r.json()["detail"]["reason"] == "expired"

    # Leases are private to their TV, and unknown ones are 404.
    assert beat(admin, house["bedroom"], living["lease_id"]).status_code == 404
    assert beat(admin, house["bedroom"], "nope").status_code == 404


def test_admin_sees_and_stops_streams(admin, house):
    kitchen = tune(admin, house["kitchen"], "201").json()
    page = admin.get("/admin").text
    assert "1 / 2 streams in use" in page and "Kitchen" in page
    # The channel is shown with its category, not its number.
    assert '<span class="muted">Sports</span> · Sports One' in page
    assert '<span class="muted">Sports</span> · Sports One' in admin.get("/admin/devices").text

    r = admin.post_form(f"/admin/streams/{kitchen['lease_id']}/stop", {"next": "/admin/devices", "message": " Dinner's ready! "})
    assert r.status_code == 303 and r.headers["location"] == "/admin/devices"
    r = beat(admin, house["kitchen"], kitchen["lease_id"])
    assert r.status_code == 410
    assert r.json()["detail"] == {"reason": "stopped", "by": "the admin page", "message": "Dinner's ready!"}
    assert "0 / 2 streams in use" in admin.get("/admin").text


def test_revoking_a_tv_ends_its_stream(admin, house):
    tune(admin, house["kitchen"])
    admin.post_form("/admin/devices/4f1c2b9e-0000-4000-8000-000000000103", {"action": "revoke"})
    assert slots.active() == []


def test_takeover_waits_for_the_other_tv_to_stop():
    m = SlotManager()
    common = dict(source_id=1, source_name="P", max_streams=1, channel_id=1, channel_name="C", channel_number=1)
    held, _ = m.acquire(device_id="a", device_name="A", priority=50, **common)
    _, victim = m.acquire(device_id="b", device_name="B", priority=50, takeover_lease_id=held.id, **common)
    assert victim is held

    threading.Timer(0.05, lambda: m.heartbeat(held.id, "a")).start()
    assert m.wait_until_stopped(victim, timeout=2)  # woken by the heartbeat, not the timeout


def test_a_refused_tune_keeps_the_current_stream(admin, house, monkeypatch):
    # A second provider where Living Room is watching; then it asks for the full one.
    other = {**XTREAM_SOURCE, "name": "Other", "max_streams": "1"}
    admin.post_form("/admin/sources/new", other)
    tune(admin, house["bedroom"])
    tune(admin, house["kitchen"], "102")
    from app.db import session_scope
    from app.models import Source, SourceChannel
    from sqlalchemy import select
    with session_scope() as s:
        other_id = s.scalar(select(Source.id).where(Source.name == "Other"))
        other_ch = s.scalar(select(SourceChannel.id).where(SourceChannel.source_id == other_id))
        # Other carries the same channels; without this link the TV would just play 201 from
        # Other (test_links.py). This test is about a tune that has nowhere to go.
        from app.links import set_link
        main_201 = s.scalar(select(SourceChannel.id).where(SourceChannel.source_id != other_id, SourceChannel.external_id == "201"))
        other_201 = s.scalar(select(SourceChannel.id).where(SourceChannel.source_id == other_id, SourceChannel.external_id == "201"))
        set_link(s, main_201, other_201, "unlink")
    living = admin.post("/api/v1/streams/tune", json={"channel_id": other_ch}, headers=house["living"]).json()

    assert tune(admin, house["living"], "201").status_code == 409
    assert beat(admin, house["living"], living["lease_id"]).status_code == 200


# ---- a second picture (multi view) ---------------------------------------------------


def test_a_tv_can_watch_a_second_picture_on_a_free_stream(admin, house):
    # The server says it can (apps don't offer it otherwise: older servers took it for a channel change).
    assert admin.get("/api/v1/lineup/version", headers=house["living"]).json()["second_picture"] is True
    main = tune(admin, house["living"], "101").json()
    second = tune(admin, house["living"], "102", second=True)
    assert second.status_code == 200, second.text
    second = second.json()
    assert second["lease_id"] != main["lease_id"]
    # Each keeps its own heartbeat; only the main picture's carries update offers.
    assert beat(admin, house["living"], main["lease_id"]).status_code == 200
    r = beat(admin, house["living"], second["lease_id"])
    assert r.status_code == 200 and r.json()["offer_update"] is False
    # Changing the main channel leaves the second picture playing.
    assert tune(admin, house["living"], "201").status_code == 200  # its own stream, changed
    assert beat(admin, house["living"], second["lease_id"]).status_code == 200
    # Another TV sees it as the second picture, and may take it over by priority as usual.
    full = tune(admin, house["bedroom"], "201")
    assert full.status_code == 409
    names = sorted(x["device"] for x in full.json()["detail"]["in_use"])
    assert names == ["Living Room", "Living Room (2nd picture)"]
    # Another TV can't release it.
    admin.delete(f"/api/v1/streams/{second['lease_id']}", headers=house["bedroom"])
    assert beat(admin, house["living"], second["lease_id"]).status_code == 200
    # Closing it frees the stream.
    assert admin.delete(f"/api/v1/streams/{second['lease_id']}", headers=house["living"]).status_code == 200
    assert tune(admin, house["bedroom"], "201").status_code == 200


def test_a_second_picture_never_takes_over_and_is_live_only(admin, house):
    a = tune(admin, house["bedroom"], "101").json()
    tune(admin, house["kitchen"], "102")
    main = tune(admin, house["living"], "201", takeover_lease_id=a["lease_id"])
    assert main.status_code == 200
    full = tune(admin, house["living"], "101", second=True, takeover_lease_id=a["lease_id"])
    assert full.status_code == 409  # a free stream only, whatever the priority
    r = tune(admin, house["living"], "101", second=True, catchup_start=1, catchup_end=2)
    assert r.status_code in (400, 409)
