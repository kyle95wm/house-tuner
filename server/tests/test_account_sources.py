"""Sources for some accounts only: on their TVs and browsers along with the household's, and
nowhere on anyone else's."""
import sqlite3

from sqlalchemy import select

from app import links, sports
from app.db import init_db, session_scope
from app.lineup import source_ids_for
from app.models import Device, FavGroup, Source, SourceAccount, SourceChannel
from app.streams import remote

from .conftest import XTREAM_SOURCE, csrf_of
from .test_accounts import add_user, login, post
from .test_devices import TV, paired_headers
from .test_lineup import lineup, source
from .test_own_lists import KITCHEN, assign

MINE = {**XTREAM_SOURCE, "name": "Mine", "audience": "accounts"}


def chan(source_name: str, external_id: str = "101") -> int:
    with session_scope() as s:
        return s.scalar(select(SourceChannel.id).join(Source).where(
            Source.name == source_name, SourceChannel.external_id == external_id))


def providers(admin, tv) -> list[str]:
    return [p["name"] for p in lineup(admin, tv)["providers"]]


def setup(admin):
    """Main for the household, Mine only for Kyle; the living room TV is the household's,
    the kitchen TV is Kyle's. Returns (kyle, living, kitchen)."""
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    kyle = add_user(admin, "kyle", "family")
    r = admin.post_form("/admin/sources/new", {**MINE, "account": str(kyle)})
    assert r.status_code == 303
    living = paired_headers(admin)
    kitchen = paired_headers(admin, **KITCHEN)
    assign(admin, KITCHEN["device_id"], kyle, "Kitchen")
    return kyle, living, kitchen


def test_only_their_tvs_get_it_with_the_households(admin, provider):
    _, living, kitchen = setup(admin)
    assert providers(admin, kitchen) == ["Main", "Mine"]
    data = lineup(admin, living)
    assert [p["name"] for p in data["providers"]] == ["Main"]
    assert {c["source_id"] for c in data["channels"]} == {source("Main").id}


def test_others_cant_reach_it_by_id(admin, provider):
    _, living, kitchen = setup(admin)
    mine = chan("Mine")
    r = admin.post("/api/v1/streams/tune", json={"channel_id": mine}, headers=living)
    assert r.status_code == 404
    assert admin.post("/api/v1/streams/tune", json={"channel_id": mine}, headers=kitchen).status_code == 200
    r = admin.post("/api/v1/favourites", json={"name": "X", "source_id": source("Mine").id}, headers=living)
    assert r.status_code == 400
    main = lineup(admin, living)["favourites"][0]["id"]
    assert admin.put(f"/api/v1/favourites/{main}/channels/{mine}", headers=living).status_code == 400
    own = lineup(admin, kitchen)["favourites"][0]["id"]
    assert admin.put(f"/api/v1/favourites/{own}/channels/{mine}", headers=kitchen).status_code == 200
    assert mine in lineup(admin, kitchen)["favourites"][0]["channel_ids"]


def test_guide_only_for_those_who_get_it(admin, provider, monkeypatch):
    from app.api import epg
    from app.epg.store import Prog

    _, living, kitchen = setup(admin)
    mine = chan("Mine")
    with session_scope() as s:
        s.get(SourceChannel, mine).epg_id = "x"
        gsrc = source("Mine").id
    prog = Prog("x", 1, 2**31, "Secret show", "", "", "", "", "")
    monkeypatch.setattr(epg.store, "now_next", lambda sid, g, now: {"x": [prog]} if sid == gsrc else {})
    monkeypatch.setattr(epg.store, "window", lambda sid, g, a, b: {"x": [prog]} if sid == gsrc else {})
    monkeypatch.setattr(epg.store, "search",
                        lambda sid, w, chans, a, b, n, newest_first=False: [prog] if sid == gsrc and not newest_first else [])
    for path in (f"/api/v1/epg/now-next?channels={mine}", f"/api/v1/epg/grid?channels={mine}", "/api/v1/epg/search?q=secret"):
        assert "Secret show" in admin.get(path, headers=kitchen).text
        assert "Secret show" not in admin.get(path, headers=living).text


def test_no_falling_back_to_someone_elses_source(admin, provider):
    """Main is full: Kyle's TV plays the same channel from Mine, the others are told it's full."""
    kyle, living, kitchen = setup(admin)
    with session_scope() as s:
        s.get(Source, source("Main").id).max_streams = 1
        ch = s.get(SourceChannel, chan("Main"))
        assert "Mine" in [c.source.name for c, _ in links.linked(s, ch, sources=source_ids_for(s, kyle))]
        assert links.linked(s, ch, sources=source_ids_for(s, None)) == []
    third = paired_headers(admin, device_id="4f1c2b9e-0000-4000-8000-000000000003", claim_secret="claim-secret-den-tv-0001")
    assert admin.post("/api/v1/streams/tune", json={"channel_id": chan("Main", "102")}, headers=third).status_code == 200
    r = admin.post("/api/v1/streams/tune", json={"channel_id": chan("Main")}, headers=living)
    assert r.status_code == 409
    r = admin.post("/api/v1/streams/tune", json={"channel_id": chan("Main")}, headers=kitchen)
    assert r.status_code == 200 and r.json()["fallback"]["source"] == "Mine"


def test_browsers_follow_their_account(admin, provider):
    setup(admin)
    add_user(admin, "dad", "family")
    for who, names in (("kyle", ["Main", "Mine"]), ("dad", ["Main"])):
        c = login(admin.app, who, "family-pass-1")
        assert [p["name"] for p in c.get("/watch/api/lists").json()["providers"]] == names
        found = c.get("/watch/api/find?q=news").json()["channels"]
        assert {c["provider"] for c in found} == set(names)
        assert c.get(f"/watch/api/channel/{chan('Mine')}").status_code == (200 if who == "kyle" else 404)


def test_sports_lists_are_kept_apart(admin, provider):
    kyle, _, _ = setup(admin)
    with session_scope() as s:
        assert {c.provider for c in sports._channels(s, None)} == {"Main"}
        assert {c.provider for c in sports._channels(s, kyle)} == {"Main", "Mine"}
        sports.games(s, None)
        sports.games(s, kyle)
        assert set(sports._cache) == {source_ids_for(s, None), source_ids_for(s, kyle)}


def test_changing_who_gets_it(admin, provider):
    kyle, living, kitchen = setup(admin)
    sid = source("Mine").id
    page = admin.get("/admin/sources").text
    assert "Only for Kyle" in page
    before = lineup(admin, living)["version"]
    admin.post_form(f"/admin/sources/{sid}/edit", {**MINE, "audience": "household"})
    assert providers(admin, living) == ["Main", "Mine"]
    assert lineup(admin, living)["version"] > before  # the TVs fetch it
    admin.post_form(f"/admin/sources/{sid}/edit", {**MINE, "account": str(kyle)})
    assert providers(admin, living) == ["Main"]
    # Nobody ticked: refused, and nothing changes.
    admin.post_form(f"/admin/sources/{sid}/edit", {**MINE, "name": "Renamed"})
    assert source("Mine").household is False
    r = admin.post_form("/admin/sources/new", {**MINE, "name": "Third"})
    assert r.status_code == 200 and 'value="Third"' in r.text
    with session_scope() as s:
        assert s.scalar(select(Source).where(Source.name == "Third")) is None


def test_deleting_the_account_gives_it_to_nobody(admin, provider):
    kyle, living, kitchen = setup(admin)
    before = lineup(admin, kitchen)["version"]
    admin.post_form(f"/admin/users/{kyle}", {"action": "delete"})
    assert providers(admin, kitchen) == providers(admin, living) == ["Main"]
    assert lineup(admin, kitchen)["version"] > before
    assert "Nobody gets this" in admin.get("/admin/sources").text


def test_only_owners_choose_who_gets_a_source_or_a_persons_tv(admin, provider):
    kyle, living, _ = setup(admin)
    sid = source("Mine").id
    helper = add_user(admin, "helper", "family")
    admin.post_form(f"/admin/users/{helper}", {"action": "save", "name": "Helper", "active": "1",
                                               "perm_sources": "1", "perm_tvs": "1"})
    c = login(admin.app, "helper", "family-pass-1")
    assert "Who gets it" not in c.get(f"/admin/sources/{sid}/edit").text
    post(c, f"/admin/sources/{sid}/edit", {**MINE, "audience": "household"})
    with session_scope() as s:
        assert s.get(Source, sid).household is False
        assert s.scalars(select(SourceAccount.user_id)).all() == [kyle]
    post(c, f"/admin/devices/{TV['device_id']}", {"action": "save", "name": "Living", "priority": "50", "user_id": str(kyle)})
    with session_scope() as s:
        assert s.get(Device, TV["device_id"]).user_id is None
    assert providers(admin, living) == ["Main"]


def test_removing_own_lists_keeps_their_sources(admin, provider):
    kyle, _, kitchen = setup(admin)
    admin.post_form("/admin/favourites/accounts", {"action": "remove", "user_id": str(kyle)})
    assert providers(admin, kitchen) == ["Main", "Mine"]
    with session_scope() as s:
        assert not s.scalars(select(FavGroup).where(FavGroup.user_id == kyle)).all()


def test_household_groups_of_a_source_made_private(admin, provider):
    """They stop showing, aren't copied to someone who doesn't get it, and come back with it."""
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "name": "Mine"})
    sid = source("Mine").id
    admin.post_form("/admin/favourites", {"name": "Golf", "source_id": sid, "kind": "group"})
    kyle, dad = add_user(admin, "kyle", "family"), add_user(admin, "dad", "family")
    living = paired_headers(admin)
    labels = lambda tv: [f["label"] for f in lineup(admin, tv)["favourites"]]  # noqa: E731
    assert "Mine · Golf" in labels(living)
    admin.post_form(f"/admin/sources/{sid}/edit", {**MINE, "account": str(kyle)})
    assert "Mine · Golf" not in labels(living)
    assert "not shown" in admin.get("/admin/favourites").text
    admin.post_form("/admin/favourites/accounts", {"action": "add", "user_id": str(kyle), "start": "copy"})
    admin.post_form("/admin/favourites/accounts", {"action": "add", "user_id": str(dad), "start": "move"})
    with session_scope() as s:
        owners = {g.user_id for g in s.scalars(select(FavGroup).where(FavGroup.name == "Golf"))}
    assert owners == {None, kyle}
    admin.post_form(f"/admin/sources/{sid}/edit", {**MINE, "audience": "household"})
    assert "Mine · Golf" in labels(living)


def test_not_sent_to_a_tv_that_doesnt_get_it(admin, provider, monkeypatch):
    from types import SimpleNamespace

    from app.web import watch

    setup(admin)
    c = login(admin.app, "kyle", "family-pass-1")
    csrf = csrf_of(c, "/admin/account")
    lease = SimpleNamespace(catchup_title="", handed_to="", source_id=source("Mine").id,
                            channel_id=chan("Mine"), channel_name="News")
    monkeypatch.setattr(watch, "_my_lease", lambda lid, v: lease)
    monkeypatch.setattr(remote, "send", lambda *a: True)
    send = lambda tv: c.post("/watch/api/streams/x/send", json={"device_id": tv}, headers={"x-csrf": csrf})  # noqa: E731
    assert send(TV["device_id"]).status_code == 409
    assert send(KITCHEN["device_id"]).status_code == 200


def test_upgrading_keeps_every_source_the_households(tmp_path):
    path = tmp_path / "old.db"
    init_db(f"sqlite:///{path}")
    with session_scope() as s:
        s.add(Source(name="Old", type="m3u", url="http://x"))
    db = sqlite3.connect(path)
    db.execute("DROP TABLE source_accounts")
    db.execute("ALTER TABLE sources DROP COLUMN household")
    db.execute("PRAGMA user_version=16")
    db.commit()
    db.close()
    init_db(f"sqlite:///{path}")
    with session_scope() as s:
        assert s.scalar(select(Source)).household is True
        assert len(source_ids_for(s, None)) == 1
