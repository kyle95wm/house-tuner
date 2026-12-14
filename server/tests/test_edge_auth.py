"""Edge cases in accounts, sign-in, browsers and app updates (each one was a real bug)."""

import logging
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import releases
from app import users as accounts
from app.config import get_settings
from app.db import session_scope
from app.models import Device, FavGroup, User

from .conftest import XTREAM_SOURCE, csrf_of
from .test_accounts import add_user, login, post
from .test_watch import _page_token, started, web, wtune  # noqa: F401


@pytest.fixture(autouse=True)
def fresh_tries():
    accounts._tries.clear()
    yield
    accounts._tries.clear()


# ---- a deleted account's id ------------------------------------------------------------


def test_a_deleted_accounts_cookie_never_signs_in_as_the_next_account(admin):
    uid = add_user(admin, "bob", "viewer", "bob-password-1")
    bob = login(admin.app, "bob", "bob-password-1")
    assert admin.post_form(f"/admin/users/{uid}", {"action": "delete"}).status_code == 303
    carol = add_user(admin, "carol", "owner", "carol-password-1")
    assert carol > uid  # ids are never handed on (AUTOINCREMENT)
    assert bob.get("/admin/users").status_code == 303  # signed out, not Carol
    with session_scope() as s:
        # Random from the start, so even a reused id wouldn't match an old cookie.
        assert s.get(User, carol).session_version != 1


def test_a_deleted_accounts_handoff_is_refused(web):
    uid = add_user(web, "bob", "viewer", "bob-password-1")
    bob = login(web.app, "bob", "bob-password-1")
    token = _page_token(bob)
    web.post_form(f"/admin/users/{uid}", {"action": "delete"})
    add_user(web, "carol", "owner", "carol-password-1")
    fresh = TestClient(web.app, follow_redirects=False)
    r = fresh.post("/watch/handoff", data={"token": token})
    assert r.headers["location"] == "/admin/login"
    assert fresh.get("/admin/users").status_code == 303


def test_deleting_an_account_removes_its_browsers(web):
    uid = add_user(web, "bob", "viewer", "bob-password-1")
    bob = login(web.app, "bob", "bob-password-1")
    bob.csrf = csrf_of(bob, "/admin/account")
    assert wtune(bob).status_code == 200
    with session_scope() as s:
        tv = Device(id="tv-bbbbbbbb", claim_hash="x", pairing_code="", status="approved", name="TV", user_id=uid)
        s.add(tv)
    web.post_form(f"/admin/users/{uid}", {"action": "delete"})
    with session_scope() as s:
        assert s.query(Device).filter(Device.id.like(f"web-{uid}-%")).count() == 0
        assert s.get(Device, "tv-bbbbbbbb").user_id is None  # TVs stay, on the household's lists


# ---- revoking a browser ----------------------------------------------------------------


def test_revoking_a_browser_signs_its_person_out_so_a_new_cookie_cant_undo_it(web):
    uid = add_user(web, "bob", "viewer", "bob-password-1")
    bob = login(web.app, "bob", "bob-password-1")
    bob.csrf = csrf_of(bob, "/admin/account")
    assert wtune(bob).status_code == 200
    with session_scope() as s:
        device_id = s.query(Device).filter(Device.user_id == uid).one().id
    r = web.post_form(f"/admin/devices/{device_id}", {"action": "revoke"})
    assert r.status_code == 303
    assert "signed out on every browser" in web.get(r.headers["location"]).text
    bob.cookies.delete("housetuner_watch")
    assert wtune(bob).status_code == 401  # must sign in again (or be disabled to stay out)


# ---- Devices permission and someone else's lists ---------------------------------------


def test_a_devices_admin_cant_give_someone_else_their_own_lists(admin, provider):
    tid = add_user(admin, "tech", "viewer", "tech-password-1")
    admin.post_form(f"/admin/users/{tid}", {"action": "save", "name": "Tech", "active": "on", "perm_tvs": "on"})
    vid = add_user(admin, "victim", "viewer", "victim-pass-1")
    tech = login(admin.app, "tech", "tech-password-1")
    with session_scope() as s:
        s.add(Device(id="tv-aaaaaaaa", claim_hash="x", pairing_code="", status="approved", name="TV"))
    r = post(tech, "/admin/devices/tv-aaaaaaaa", {"action": "save", "name": "Renamed", "priority": "50", "user_id": str(vid)})
    assert r.status_code == 303
    assert "only an owner can give them some" in tech.get(r.headers["location"]).text
    with session_scope() as s:
        assert s.query(FavGroup).filter(FavGroup.user_id == vid).count() == 0
        d = s.get(Device, "tv-aaaaaaaa")
        assert (d.user_id, d.name) == (None, "TV")  # nothing saved
    # Their own TV, for themselves: fine. And an owner may do it for anyone.
    post(tech, "/admin/devices/tv-aaaaaaaa", {"action": "save", "name": "TV", "priority": "50", "user_id": str(tid)})
    admin.post_form("/admin/devices/tv-aaaaaaaa", {"action": "save", "name": "TV", "priority": "50", "user_id": str(vid)})
    with session_scope() as s:
        assert s.query(FavGroup).filter(FavGroup.user_id == tid).count() >= 1
        assert s.query(FavGroup).filter(FavGroup.user_id == vid).count() >= 1
        assert s.get(Device, "tv-aaaaaaaa").user_id == vid


def test_giving_lists_twice_at_once_is_not_an_error(admin, monkeypatch):
    from app import lineup

    vid = add_user(admin, "victim", "viewer", "victim-pass-1")
    assert admin.post_form("/admin/favourites/accounts", {"user_id": str(vid), "start": "copy"}).status_code == 303
    # The second request checked before the first one's lists were saved.
    monkeypatch.setattr(lineup, "has_own_lists", lambda s, uid: False)
    with session_scope() as s:
        s.add(Device(id="tv-cccccccc", claim_hash="x", pairing_code="", status="approved", name="TV"))
    r = admin.post_form("/admin/devices/tv-cccccccc", {"action": "save", "name": "TV", "priority": "50", "user_id": str(vid)})
    assert r.status_code == 303
    with session_scope() as s:
        assert s.get(Device, "tv-cccccccc").user_id == vid  # the rest of the change stays
        assert s.query(FavGroup).filter(FavGroup.user_id == vid, FavGroup.builtin.isnot(None)).count() == 1


# ---- signing in --------------------------------------------------------------------------


def _try(c, username, password="wrong-password"):
    return c.post("/admin/login", data={"csrf": csrf_of(c, "/admin/login"), "username": username, "password": password})


def test_one_address_trying_many_usernames_is_slowed_down(client):
    for i in range(accounts.MAX_TRIES_PER_IP):
        _try(client, f"user{i}")
    r = _try(client, "admin", "test-admin-pw")  # even the right password, for now
    assert r.headers["location"] == "/admin/login"
    assert "Too many wrong tries" in client.get("/admin/login").text


def test_a_few_wrong_tries_from_a_shared_address_dont_lock_others_out(client):
    for _ in range(accounts.MAX_TRIES):
        _try(client, "someone")
    assert _try(client, "admin", "test-admin-pw").headers["location"] == "/admin"


def test_old_tries_are_forgotten(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(accounts.time, "monotonic", lambda: now[0])
    for i in range(50):
        accounts.note_failure(f"1.2.3.4|user{i}")
    now[0] += accounts.WINDOW_S + 1
    accounts.note_failure("5.6.7.8|x")
    assert list(accounts._tries) == ["5.6.7.8|x"]


def test_passwords_are_checked_off_the_event_loop(client, monkeypatch):
    import asyncio

    from app.admin import routes

    ran = []
    real = asyncio.to_thread

    async def spy(fn, *a, **kw):
        ran.append(fn.__name__)
        return await real(fn, *a, **kw)

    monkeypatch.setattr(routes.asyncio, "to_thread", spy)
    assert _try(client, "admin", "test-admin-pw").headers["location"] == "/admin"
    assert ran == ["_sign_in"]


# ---- app updates -----------------------------------------------------------------------


def test_two_apks_with_one_version_code_serve_the_same_file(client, caplog):
    folder = get_settings().data_dir / "releases"
    folder.mkdir(parents=True, exist_ok=True)
    old, new = folder / "HouseTuner-0.9.14a-44.apk", folder / "HouseTuner-0.9.14-44.apk"
    old.write_bytes(b"old build")
    new.write_bytes(b"new build!!")
    os.utime(old, (1_000_000, 1_000_000))  # the name sorting last is the older file
    with caplog.at_level(logging.WARNING, logger="app.releases"):
        assert releases.latest().path == new
    assert releases.by_code(44).path == new
    assert "same versionCode 44" in caplog.text


# ---- the Favourites page -----------------------------------------------------------------


def test_a_huge_list_position_is_kept_in_range(admin):
    with session_scope() as s:
        gid = s.query(FavGroup).filter(FavGroup.builtin == "favourites").one().id
    r = admin.post_form(f"/admin/favourites/{gid}", {"action": "save", "sort": "9" * 30})
    assert r.status_code == 303
    with session_scope() as s:
        assert s.get(FavGroup, gid).sort == 10**6


# ---- /watch handoff from another site ----------------------------------------------------


def test_a_handoff_from_another_site_asks_first(web):
    uid = add_user(web, "bob", "viewer", "bob-password-1")
    bob = login(web.app, "bob", "bob-password-1")
    token = _page_token(bob)
    victim = TestClient(web.app, follow_redirects=False)
    r = victim.post("/watch/handoff", data={"token": token}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 200 and "Watch as Bob?" in r.text
    assert victim.get("/watch/api/lists").status_code == 401  # not signed in yet
    csrf = csrf_of(victim, "/admin/login")
    r = victim.post("/watch/handoff", data={"token": token, "confirm": "1", "csrf": csrf})
    assert r.status_code == 303 and r.headers["location"] == "/watch"
    with session_scope() as s:
        assert s.get(User, uid) is not None
    assert victim.get("/watch/api/lists").status_code == 200
    # Confirming needs this site's own form.
    r = TestClient(web.app, follow_redirects=False).post("/watch/handoff", data={"token": token, "confirm": "1"})
    assert r.status_code == 400


def test_a_handoff_for_someone_else_asks_before_switching(web):
    add_user(web, "bob", "viewer", "bob-password-1")
    bob = login(web.app, "bob", "bob-password-1")
    r = web.post("/watch/handoff", data={"token": _page_token(bob)})  # web is signed in as admin
    assert r.status_code == 200 and "signed in here as Owner" in r.text
    assert web.get("/admin/users").status_code == 200  # still the owner until they confirm


def test_a_handoff_from_the_other_server_goes_straight_in(web, monkeypatch):
    monkeypatch.setenv("STANDBY_URL", "https://192.168.1.30:8787")
    get_settings.cache_clear()
    token = _page_token(web)
    other = TestClient(web.app, follow_redirects=False)
    r = other.post("/watch/handoff", data={"token": token}, headers={"Origin": "https://192.168.1.30:8789"})
    assert r.status_code == 303 and r.headers["location"] == "/watch"
    get_settings.cache_clear()


# ---- upgrading a database whose users table could reuse ids ------------------------------


def test_upgrade_rebuilds_users_with_autoincrement_and_keeps_everything(tmp_path):
    from app.db import init_db

    path = tmp_path / "housetuner.db"
    init_db(f"sqlite:///{path}")
    con = sqlite3.connect(path)
    con.execute("PRAGMA foreign_keys=OFF")
    # As made before v17: no AUTOINCREMENT.
    con.executescript("""
        CREATE TABLE users_old (id INTEGER NOT NULL, username VARCHAR(40) NOT NULL, name VARCHAR(80) NOT NULL,
            password_hash VARCHAR(300) NOT NULL, owner BOOLEAN NOT NULL, permissions VARCHAR(300) NOT NULL,
            active BOOLEAN NOT NULL, session_version INTEGER NOT NULL, created_at DATETIME NOT NULL,
            last_login_at DATETIME, PRIMARY KEY (id), UNIQUE (username));
        DROP TABLE users;
        ALTER TABLE users_old RENAME TO users;
        DELETE FROM sqlite_sequence WHERE name = 'users';
    """)
    con.execute("INSERT INTO users VALUES (1, 'admin', '', 'x', 1, '', 1, 3, '2026-01-01 00:00:00', NULL)")
    con.execute("INSERT INTO users VALUES (2, 'carol', '', 'x', 0, 'watch', 1, 1, '2026-06-01 00:00:00', NULL)")
    # Account 2 used to be Bob (deleted): his audit entries are older than Carol's account,
    # and his browser was left behind. An account 7 existed once too.
    con.execute("INSERT INTO audit_log (at, user_id, username, what) VALUES ('2026-02-01 00:00:00', 2, 'Bob', 'Signed in')")
    con.execute("INSERT INTO audit_log (at, user_id, username, what) VALUES ('2026-03-01 00:00:00', 7, 'Dan', 'Signed in')")
    con.execute("INSERT INTO devices (id, claim_hash, pairing_code, status, name, priority, model, app_version, created_at, "
                "auto_update, silent_update, local_ip, android_version, last_ip) VALUES ('web-2-bobsbrowsercookie00', '', '', "
                "'approved', 'Bob · Safari', 50, 'Web browser', '', '2026-02-01 00:00:00', 0, '', '', '', '')")
    con.execute("INSERT INTO devices (id, claim_hash, pairing_code, status, name, priority, model, app_version, created_at, "
                "auto_update, silent_update, local_ip, android_version, last_ip, user_id) VALUES ('tv-1', '', '', 'approved', "
                "'TV', 50, 'Shield', '', '2026-02-01 00:00:00', 0, '', '', '', '', 1)")
    con.execute("INSERT INTO fav_groups (name, sort, builtin, user_id, folder) VALUES ('Favourites', 0, 'favourites:1', 1, 0)")
    con.execute("PRAGMA user_version=16")
    con.commit()
    con.close()

    init_db(f"sqlite:///{path}")
    con = sqlite3.connect(path)
    assert "AUTOINCREMENT" in con.execute("SELECT sql FROM sqlite_master WHERE name = 'users'").fetchone()[0]
    assert con.execute("SELECT id, username FROM users ORDER BY id").fetchall() == [(1, "admin"), (2, "carol")]
    versions = dict(con.execute("SELECT id, session_version FROM users").fetchall())
    assert versions[1] == 3 and versions[2] != 1  # only the reused id is signed out
    assert con.execute("SELECT user_id FROM devices WHERE id = 'tv-1'").fetchone() == (1,)  # not unassigned
    assert con.execute("SELECT COUNT(*) FROM fav_groups WHERE user_id = 1").fetchone() == (1,)  # not deleted
    assert con.execute("SELECT COUNT(*) FROM devices WHERE id LIKE 'web-%'").fetchone() == (0,)
    con.close()
    from app.db import get_engine

    with get_engine().connect() as c:  # the rebuild's connection went back to the pool
        assert all(c.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1 for _ in range(3))
    with session_scope() as s:
        s.add(User(username="erin", password_hash="x"))
    with session_scope() as s:
        assert s.query(User).filter(User.username == "erin").one().id == 8  # after every id used
    init_db(f"sqlite:///{path}")  # and again: nothing to do
