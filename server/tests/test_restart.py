"""The Restart button on the Settings page: the server stops itself and Docker starts it again."""

import time

import pytest

from app import restart
from app.streams.slots import slots
from .conftest import csrf_of
from .test_accounts import add_user, login


@pytest.fixture
def stops(admin, monkeypatch):
    """Restart is offered (as in Docker) and stopping is recorded instead of done."""
    monkeypatch.setenv("RESTART_SUPPORTED", "1")
    monkeypatch.setattr(restart, "GRACE_S", 0.0)
    monkeypatch.setattr(restart, "CHECK_EVERY_S", 0.02)
    calls = []
    monkeypatch.setattr(restart, "stopper", lambda: calls.append(time.time()))
    yield calls
    restart.reset()


def wait_for(cond, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def play(device="TV1"):
    slots.acquire(device_id=device, device_name=device, priority=50, source_id=1, source_name="S",
                  max_streams=2, channel_id=10, channel_name="Ten", channel_number=10)


def test_not_offered_outside_docker(admin, monkeypatch):
    monkeypatch.delenv("RESTART_SUPPORTED", raising=False)
    monkeypatch.setattr(restart.os.path, "exists", lambda p: False)
    assert "/admin/restart" not in admin.get("/admin/settings").text
    r = admin.post_form("/admin/restart", {"when": "now"})
    assert r.status_code == 303
    assert "restart itself" in admin.get("/admin/settings").text
    assert not restart.requested


def test_restart_now_stops_the_server(admin, stops):
    page = admin.get("/admin/settings").text
    assert "Restart when nobody is watching" in page and "Restart now" in page
    assert "confirm(" not in page  # nobody watching: no need to ask
    assert "<title>Settings" in page and page.count('id="restart"') == 1
    play()
    assert "confirm('Restart now? 1 playing will stop.')" in admin.get("/admin/settings").text
    r = admin.post_form("/admin/restart", {"when": "now"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/settings"
    assert wait_for(lambda: stops)
    assert restart.requested
    page = admin.get("/admin/settings").text
    assert "Restarting the server" in page and "Restarting…" in page


def test_when_idle_with_nobody_watching_restarts_straight_away(admin, stops):
    admin.post_form("/admin/restart", {"when": "idle"})
    assert wait_for(lambda: stops)
    assert "Nobody is watching: restarting" in admin.get("/admin/settings").text


def test_when_idle_waits_for_the_last_stream_to_end(admin, stops):
    play()
    admin.post_form("/admin/restart", {"when": "idle"})
    time.sleep(0.15)
    assert not stops
    page = admin.get("/admin/settings").text
    assert "will restart once nobody is watching" in page
    assert "Waiting to restart" in page and "1 playing right now" in page
    slots.reset()  # everyone stops watching
    assert wait_for(lambda: stops)


def test_a_waiting_restart_can_be_cancelled(admin, stops):
    play()
    admin.post_form("/admin/restart", {"when": "idle"})
    admin.post_form("/admin/restart/cancel")
    assert "Restart cancelled" in admin.get("/admin/settings").text
    slots.reset()
    time.sleep(0.15)
    assert not stops and not restart.requested
    admin.post_form("/admin/restart/cancel")
    assert "no restart waiting" in admin.get("/admin/settings").text


def test_gives_up_after_waiting_too_long(admin, stops, monkeypatch):
    monkeypatch.setattr(restart, "MAX_WAIT_S", 0.1)
    play()
    admin.post_form("/admin/restart", {"when": "idle"})
    assert wait_for(lambda: restart.status()["gave_up_at"])
    assert not stops
    assert "gave up" in admin.get("/admin/settings").text


def test_only_owners_can_restart(admin, stops):
    add_user(admin, "mum", "family")
    family = login(admin.app, "mum", "family-pass-1")
    assert "/admin/restart" not in family.get("/admin").text
    r = family.post("/admin/restart", data={"csrf": csrf_of(family, "/admin/account"), "when": "now"})
    assert r.status_code in (303, 403)
    time.sleep(0.1)
    assert not stops and not restart.requested
