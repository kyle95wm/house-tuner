"""Provider account checks (player_api.php user_info): about as often as a player app makes
them, mostly when they can change something, and with the source's own user agent."""

import time

import pytest

from app.streams import reconcile
from app.streams.slots import slots

from .conftest import XTREAM_SOURCE
from .test_slots import pair, tune


def _clear():
    for d in (reconcile._last_poll, reconcile._last_external, reconcile._confirm_at):
        d.clear()
    reconcile._urgent.clear()
    slots.reset()


@pytest.fixture(autouse=True)
def clean():
    _clear()
    yield
    _clear()


@pytest.fixture
def two_tvs(admin, provider):
    admin.post_form("/admin/sources/new", {
        **XTREAM_SOURCE, "max_streams": "2", "user_agent_preset": "custom", "user_agent_custom": "MyPlayer/1.0",
    })
    tvs = pair(admin, 1, "Living Room", 50), pair(admin, 2, "Bedroom", 50)
    provider.account_checks = 0  # adding the source checked the account once
    provider.user_agents.clear()
    return tvs


def test_a_check_just_before_taking_the_last_stream(admin, provider, two_tvs):
    living, bedroom = two_tvs
    assert tune(admin, living).status_code == 200
    assert provider.account_checks == 0  # a stream to spare: nothing to check
    assert tune(admin, bedroom, "102").status_code == 200
    assert provider.account_checks == 1  # the last one: checked first
    assert provider.user_agents == ["MyPlayer/1.0"]  # the source's own user agent, not VLC's
    # Changing channel again within a minute doesn't check again.
    assert tune(admin, bedroom, "201").status_code == 200
    assert provider.account_checks == 1


def test_an_outside_device_seen_before_a_tune_is_confirmed_soon(admin, provider, two_tvs):
    living, bedroom = two_tvs
    assert tune(admin, living).status_code == 200
    provider.active_cons = 2  # the living room, and a phone app
    assert tune(admin, bedroom, "102").status_code == 200  # one sighting isn't trusted yet
    sid = next(iter(reconcile._last_poll))
    assert reconcile._last_external[sid] == 1 and not slots.external.get(sid)
    # It's checked again half a minute later, not ten minutes later.
    assert 25 < reconcile._confirm_at[sid] - time.monotonic() <= reconcile.CONFIRM_S
    assert reconcile.due_in(sid, busy=True, now=reconcile._confirm_at[sid]) == 0


def test_how_often_accounts_are_checked():
    now = 10_000.0
    reconcile._last_poll[7] = now
    assert reconcile.due_in(7, busy=True, now=now) == 600  # playing, streams to spare
    assert reconcile.due_in(7, busy=False, now=now) == 3600  # nothing playing
    slots.external[7] = 1  # a phone app is on the account
    assert reconcile.due_in(7, busy=True, now=now) == 90  # see it go while we're playing
    assert reconcile.due_in(7, busy=False, now=now) == 600
    reconcile._urgent.add(7)  # the provider just refused a stream
    assert reconcile.due_in(7, busy=False, now=now) == 0


def test_a_failed_check_never_blocks_the_tune(admin, provider, two_tvs, monkeypatch):
    living, bedroom = two_tvs

    async def broken(src, save_later=False):
        raise RuntimeError("provider down")

    monkeypatch.setattr(reconcile, "poll", broken)
    assert tune(admin, living).status_code == 200
    assert tune(admin, bedroom, "102").status_code == 200
