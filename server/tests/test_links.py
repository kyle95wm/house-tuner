"""The same channel on another provider: links, and falling back when a provider is full."""

import time

import pytest
from sqlalchemy import select

from app.db import session_scope
from app.links import link_key
from app.models import Source, SourceChannel
from app.streams import slots as slots_module

from .conftest import XTREAM_SOURCE
from .test_slots import pair


def test_link_keys_ignore_tags_but_never_match_numbered_feeds():
    assert link_key("UK SKY ARTS") == link_key("Sky Arts HD") == "sky arts"
    assert link_key("NM | ALBUQUERQUE | NBC 4 KOB") == link_key("NM | Albuquerque | NBC 4 KOB")
    assert link_key("ESPN+") != link_key("ESPN")
    for event in ("NBA 07:", "EVENT 01", "NCAA Baseball 163 :", "Setanta 44 | Offline", "HD"):
        assert link_key(event) == ""


def ch(source: str, external_id: str) -> int:
    with session_scope() as s:
        return s.scalar(
            select(SourceChannel.id).join(Source).where(Source.name == source, SourceChannel.external_id == external_id)
        )


@pytest.fixture
def two_providers(admin, provider, monkeypatch):
    """Main and Backup (the same channels), one stream each, and three TVs."""
    monkeypatch.setattr(slots_module, "TAKEOVER_WAIT_S", 0.2)
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "max_streams": "1"})
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "name": "Backup", "max_streams": "1"})
    return [pair(admin, 1, "Living Room", 50), pair(admin, 2, "Bedroom", 50), pair(admin, 3, "Kitchen", 50)]


def tune(admin, headers, channel_id, **extra):
    return admin.post("/api/v1/streams/tune", json={"channel_id": channel_id, **extra}, headers=headers)


def test_a_full_provider_falls_back_to_the_same_channel_elsewhere(admin, two_providers):
    living, bedroom, kitchen = two_providers
    first = tune(admin, living, ch("Main", "101")).json()
    assert first["fallback"] is None

    r = tune(admin, bedroom, ch("Main", "101"))
    assert r.status_code == 200
    assert r.json()["fallback"] == {"source": "Backup", "from_source": "Main", "channel": "News One", "why": "full"}

    # Both providers full now: the usual takeover choice, about the channel's own provider.
    r = tune(admin, kitchen, ch("Main", "102"))
    assert r.status_code == 409 and r.json()["detail"]["source"] == "Main"
    # Choosing to take over stays on that provider.
    r = tune(admin, kitchen, ch("Main", "102"), takeover_lease_id=first["lease_id"])
    assert r.status_code == 200 and r.json()["fallback"] is None


def test_links_can_be_removed_and_added_by_hand(admin, two_providers):
    living, bedroom, _ = two_providers
    main_news, backup_news, backup_sports = ch("Main", "101"), ch("Backup", "101"), ch("Backup", "201")
    page = admin.get(f"/admin/channels/{main_news}/links").text
    assert "Backup" in page and "same name" in page

    admin.post_form(f"/admin/channels/{main_news}/links", {"action": "unlink", "other_id": str(backup_news)})
    tune(admin, living, main_news)
    assert tune(admin, bedroom, main_news).status_code == 409  # nothing to fall back to

    # A wrong but deliberate link is used, and the page shows it as set by hand.
    admin.post_form(f"/admin/channels/{main_news}/links", {"action": "link", "other_id": str(backup_sports)})
    r = tune(admin, bedroom, main_news)
    assert r.status_code == 200 and r.json()["fallback"]["channel"] == "Sports One"
    assert "linked by hand" in admin.get(f"/admin/channels/{backup_sports}/links").text  # works both ways

    # Same-provider links are refused.
    r = admin.post_form(f"/admin/channels/{main_news}/links", {"action": "link", "other_id": str(ch("Main", "102"))})
    assert r.status_code == 400


def test_catchup_never_falls_back(admin, two_providers):
    living, bedroom, _ = two_providers
    tune(admin, living, ch("Main", "101"))
    start = int(time.time()) // 3600 * 3600 - 7200
    r = tune(admin, bedroom, ch("Main", "101"), catchup_start=start, catchup_end=start + 3600)
    assert r.status_code == 409


def test_family_accounts_cannot_change_links(admin, two_providers):
    admin.post_form("/admin/users", {"username": "kid", "name": "Kid", "password": "kid-password-1", "preset": "viewer"})
    admin.post_form("/admin/logout")
    r = admin.post("/admin/login", data={"csrf": admin.get("/admin/login").text.split('name="csrf" value="')[1].split('"')[0],
                                         "username": "kid", "password": "kid-password-1"})
    assert r.status_code == 303
    assert admin.get(f"/admin/channels/{ch('Main', '101')}/links").status_code == 403


def test_a_provider_that_is_down_fails_fast_or_falls_back(admin, two_providers, monkeypatch):
    from app.streams import reconcile

    monkeypatch.setattr(reconcile, "down", {})
    living, bedroom, _ = two_providers
    main_id = ch_source("Main")
    reconcile.mark_down(main_id, "provider returned HTTP 404")
    assert "Not working since" in admin.get("/admin/sources").text

    # The same channel from a provider that works, straight away.
    r = tune(admin, living, ch("Main", "101"))
    assert r.status_code == 200
    assert r.json()["fallback"] == {"source": "Backup", "from_source": "Main", "channel": "News One", "why": "down"}

    # No other provider with a stream free: an answer now, not a wait for the provider.
    r = tune(admin, bedroom, ch("Main", "102"))
    assert r.status_code == 503
    assert r.json()["detail"] == {"reason": "provider_down", "source": "Main", "message": "Main isn't working right now"}

    # The next account check that works brings it back.
    reconcile.mark_up(main_id)
    assert tune(admin, bedroom, ch("Main", "102")).status_code == 200


def test_a_down_provider_is_checked_every_minute(monkeypatch):
    from app.streams import reconcile

    monkeypatch.setattr(reconcile, "down", {7: {"since": 0, "why": "x"}})
    monkeypatch.setattr(reconcile, "_last_poll", {7: 1000.0})
    assert reconcile.due_in(7, busy=False, now=1030.0) == 30.0
    assert reconcile.due_in(7, busy=False, now=1060.0) <= 0


def ch_source(name: str) -> int:
    with session_scope() as s:
        return s.scalar(select(Source.id).where(Source.name == name))


def test_a_channel_that_isnt_working_plays_from_another_provider(admin, two_providers):
    from app.streams import health
    from app.streams.slots import slots

    from .conftest import csrf_of

    living, bedroom, _ = two_providers
    main_news = ch("Main", "101")
    health.failed(main_news)  # it never sent anything lately (the proxy, or a TV, said so)

    # The same channel from the other provider, named so the TV can say which channel it was.
    r = tune(admin, living, main_news)
    assert r.status_code == 200
    assert r.json()["fallback"] == {"source": "Backup", "from_source": "News One on Main", "channel": "News One", "why": "down"}
    assert slots.get_active(r.json()["lease_id"]).fallback_from == "Main"  # viewing stats name the provider

    # The other provider is full now: the channel itself, then (it may be working again).
    r = tune(admin, bedroom, main_news)
    assert r.status_code == 200 and r.json()["fallback"] is None

    # The web player does the same.
    for lease in slots.active():
        slots.release(lease.id, lease.device_id)
    admin.csrf = csrf_of(admin, "/admin/settings")
    r = admin.post("/watch/api/tune", json={"channel_id": main_news}, headers={"X-CSRF": admin.csrf})
    assert r.status_code == 200, r.text
    assert r.json()["fallback"]["from_source"] == "News One on Main"


def test_which_failed_channels_are_avoided():
    from app.streams import health

    health.failed(1)
    health.failed(2)
    assert health.avoid(1, [2, 3]) == {1, 2}  # 3 may work
    assert health.avoid(1, [2]) is None  # nothing else works: play it
    assert health.avoid(1, []) is None  # nothing linked
    assert health.avoid(3, [1]) is None  # it's fine
    assert health.avoid(1, [3], live=False) is None  # catch-up
