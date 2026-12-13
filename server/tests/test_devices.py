from sqlalchemy import select

from app.db import session_scope
from app.models import Device

TV = {
    "device_id": "4f1c2b9e-0000-4000-8000-000000000001",
    "claim_secret": "claim-secret-abcdefghijkl",
    "model": "Google TV Streamer",
    "android_version": "14",
    "app_version": "0.1.0",
}


def register(client, **overrides):
    return client.post("/api/v1/devices/register", json={**TV, **overrides})


def approve(admin, name="Living Room", priority="60", device_id=TV["device_id"]):
    return admin.post_form(
        f"/admin/devices/{device_id}", {"action": "approve", "name": name, "priority": priority}
    )


def paired_headers(admin, **tv) -> dict:
    """Register and approve a TV; return its auth headers."""
    register(admin, **tv)
    approve(admin, device_id=tv.get("device_id", TV["device_id"]))
    token = register(admin, **tv).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_pairing_flow(admin):
    r = register(admin)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "pending"
    code = body["pairing_code"]
    assert len(code) == 7 and code[3] == "-"

    # Polling again keeps the same code.
    assert register(admin).json() == body
    # Not usable before approval.
    assert admin.get("/api/v1/lineup").status_code == 401
    # The code shows up in the admin UI.
    assert code in admin.get("/admin/devices").text

    approve(admin)
    r = register(admin).json()
    assert r["status"] == "approved" and r["name"] == "Living Room"
    token = r["token"]
    auth = {"Authorization": f"Bearer {token}", "X-App-Version": "0.1.1"}

    me = admin.get("/api/v1/devices/me", headers=auth).json()
    assert me == {"id": TV["device_id"], "name": "Living Room", "priority": 60}
    with session_scope() as s:
        d = s.get(Device, TV["device_id"])
        assert d.token_pending is None  # handed out once, then cleared
        assert d.app_version == "0.1.1"
        assert d.token_hash and d.token_hash != token


def test_lost_token_goes_back_to_pending(admin):
    headers = paired_headers(admin)
    # The TV calls register again without having stored the token.
    assert register(admin).json()["status"] == "pending"
    assert admin.get("/api/v1/devices/me", headers=headers).status_code == 401


def test_claim_secret_must_match(client):
    register(client)
    assert register(client, claim_secret="someone-else-entirely-xyz").status_code == 403


def test_revoke_and_delete(admin):
    headers = paired_headers(admin)
    assert admin.get("/api/v1/lineup", headers=headers).status_code == 200

    admin.post_form(f"/admin/devices/{TV['device_id']}", {"action": "revoke"})
    assert admin.get("/api/v1/lineup", headers=headers).status_code == 401
    assert register(admin).json() == {"status": "revoked"}

    admin.post_form(f"/admin/devices/{TV['device_id']}", {"action": "delete"})
    assert register(admin).json()["status"] == "pending"


def test_approve_needs_a_name(admin):
    register(admin)
    approve(admin, name="")
    with session_scope() as s:
        assert s.scalars(select(Device)).one().status == "pending"


def test_bad_registration_rejected(client):
    assert register(client, device_id="x").status_code == 422
    assert register(client, device_id="../../etc").status_code == 422


def test_tv_reports_its_own_lan_address(admin):
    headers = paired_headers(admin)
    admin.get("/api/v1/devices/me", headers={**headers, "X-Local-IP": "192.168.1.50"})
    assert "192.168.1.50" in admin.get("/admin/devices").text
    admin.get("/api/v1/devices/me", headers={**headers, "X-Local-IP": "not-an-ip"})
    with session_scope() as s:
        assert s.scalar(select(Device.local_ip)) == ""


def test_upgrading_a_v1_database_adds_local_ip(tmp_path):
    import sqlite3

    from app.db import init_db

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE devices (id VARCHAR(64) PRIMARY KEY, last_ip VARCHAR(64))")
    con.execute("PRAGMA user_version=1")
    con.commit()
    con.close()
    init_db(f"sqlite:///{path}")
    cols = {row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(devices)")}
    assert "local_ip" in cols
