"""Phase 8: admin accounts with permissions, hidden provider logins and the change log."""
from fastapi.testclient import TestClient

from app import users
from app.db import session_scope
from app.models import Source, User

from .conftest import XTREAM_SOURCE, csrf_of


def login(app, username: str, password: str) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    r = c.post("/admin/login", data={"csrf": csrf_of(c, "/admin/login"), "username": username, "password": password})
    assert r.status_code == 303 and r.headers["location"] == "/admin", r.headers
    return c


def post(c: TestClient, path: str, data: dict | None = None):
    return c.post(path, data={"csrf": csrf_of(c, "/admin/account"), **(data or {})})


def add_user(admin, username: str, preset: str, password: str = "family-pass-1") -> int:
    r = admin.post_form("/admin/users", {"username": username, "name": username.title(), "password": password, "preset": preset})
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/users/"), r.headers
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_the_old_admin_password_becomes_the_first_owner(admin):
    with session_scope() as s:
        owner = s.query(User).one()
        assert (owner.username, owner.owner) == ("admin", True)
        assert owner.password_hash.startswith("scrypt$") and "test-admin-pw" not in owner.password_hash
    assert users.check_password("test-admin-pw", owner.password_hash)
    assert not users.check_password("wrong", owner.password_hash)
    page = admin.get("/admin").text
    assert "Accounts" in page and "Settings" in page and "Recent changes" in page and "Signed in" in page


def test_wrong_passwords_are_refused_then_throttled(client):
    for _ in range(5):
        r = client.post("/admin/login", data={"csrf": csrf_of(client, "/admin/login"), "username": "admin", "password": "nope"})
        assert r.headers["location"] == "/admin/login"
    assert "Wrong username or password" in client.get("/admin/login").text
    # Even the right password waits now.
    r = client.post("/admin/login", data={"csrf": csrf_of(client, "/admin/login"), "username": "admin", "password": "test-admin-pw"})
    assert r.headers["location"] == "/admin/login"
    assert "Too many wrong tries" in client.get("/admin/login").text
    users._tries.clear()


def test_family_can_do_family_things_only(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    add_user(admin, "dad", "family")
    dad = login(admin.app, "dad", "family-pass-1")

    home = dad.get("/admin").text
    assert "Favourites" in home and "Now playing" in home
    assert "/admin/sources" not in home and "/admin/devices" not in home and "/admin/users" not in home
    assert "Recent changes" not in home  # the change log is for owners
    assert dad.get("/admin/favourites").status_code == 200
    assert dad.get("/admin/favourites/1/data").status_code == 200
    for path in ("/admin/sources", "/admin/sources/1/edit", "/admin/sources/1/categories", "/admin/devices",
                 "/admin/settings", "/admin/users"):
        r = dad.get(path)
        assert r.status_code == 403 and "Not allowed" in r.text, path
    assert post(dad, "/admin/sources/1/delete", {"confirm": "on"}).status_code == 403
    assert post(dad, "/admin/users", {"username": "kid", "password": "x" * 10, "preset": "owner"}).status_code == 403
    with session_scope() as s:
        assert s.get(Source, 1) is not None and s.query(User).count() == 2

    # Viewer: Now playing only; the favourites editor's data calls are refused as JSON.
    add_user(admin, "guest", "viewer")
    guest = login(admin.app, "guest", "family-pass-1")
    assert guest.get("/admin/favourites").status_code == 403
    r = guest.get("/admin/favourites/1/data")
    assert r.status_code == 403 and r.json()["detail"]
    assert "Stop</button>" not in guest.get("/admin").text


def test_only_owners_see_or_change_provider_logins(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    uid = add_user(admin, "helper", "viewer")
    admin.post_form(f"/admin/users/{uid}", {"action": "save", "name": "Helper", "active": "1",
                                             "perm_sources": "1", "perm_lineup": "1"})
    helper = login(admin.app, "helper", "family-pass-1")
    page = helper.get("/admin/sources/1/edit").text
    assert "provider.test" not in page and "alice" not in page and 'name="password"' not in page
    r = post(helper, "/admin/sources/1/edit", {**XTREAM_SOURCE, "name": "Renamed", "url": "http://evil.test",
                                                "username": "mallory", "password": "x", "max_streams": "3"})
    assert r.status_code == 303
    with session_scope() as s:
        src = s.get(Source, 1)
        assert (src.name, src.max_streams, src.username, src.password) == ("Renamed", 3, "alice", "secret")
        assert "provider.test" in src.url
    assert "provider.test" in admin.get("/admin/sources/1/edit").text  # owners still see it
    log = admin.get("/admin").text
    assert "Helper" in log and "Source Renamed: Source saved." in log


def test_owner_safeguards_and_signing_out_everywhere(admin, provider):
    me = 1
    r = admin.post_form(f"/admin/users/{me}", {"action": "save", "name": "Kyle", "active": "1"})  # owner unticked
    assert "can&#39;t take away your own owner access" in admin.get(r.headers["location"]).text
    admin.post_form(f"/admin/users/{me}", {"action": "delete"})
    with session_scope() as s:
        assert s.get(User, me).owner and s.query(User).count() == 1

    uid = add_user(admin, "dad", "family")
    dad = login(admin.app, "dad", "family-pass-1")
    assert dad.get("/admin/favourites").status_code == 200
    admin.post_form(f"/admin/users/{uid}", {"action": "password", "password": "another-pass"})
    assert dad.get("/admin/favourites").headers["location"] == "/admin/login"  # signed out
    dad = login(admin.app, "dad", "another-pass")

    # Changing your own password: the current one is needed, and you stay signed in.
    r = post(dad, "/admin/account", {"current": "wrong", "password": "brand-new-pw", "again": "brand-new-pw"})
    assert "isn&#39;t right" in dad.get("/admin/account").text
    post(dad, "/admin/account", {"current": "another-pass", "password": "brand-new-pw", "again": "brand-new-pw"})
    assert dad.get("/admin/favourites").status_code == 200
    login(admin.app, "dad", "brand-new-pw")

    # Disabled accounts are signed out and can't sign back in.
    admin.post_form(f"/admin/users/{uid}", {"action": "save", "name": "Dad"})  # "Can sign in" unticked
    assert dad.get("/admin/favourites").status_code == 303
    r = dad.post("/admin/login", data={"csrf": csrf_of(dad, "/admin/login"), "username": "dad", "password": "brand-new-pw"})
    assert r.headers["location"] == "/admin/login"

    admin.post_form(f"/admin/users/{uid}", {"action": "delete"})
    with session_scope() as s:
        assert s.get(User, uid) is None
    log = admin.get("/admin").text
    assert "Deleted the account dad" in log and "New password set for dad" in log


def test_password_reset_from_the_command_line(admin, monkeypatch, capsys):
    from app import users_cli
    answers = iter(["reset-pass-9", "reset-pass-9"])
    monkeypatch.setattr(users_cli.getpass, "getpass", lambda prompt="": next(answers))
    assert users_cli.main(["set-password", "admin"]) == 0
    login(admin.app, "admin", "reset-pass-9")
    assert admin.get("/admin/favourites").headers["location"] == "/admin/login"  # old session signed out
    assert users_cli.main(["list"]) == 0 and "admin" in capsys.readouterr().out
