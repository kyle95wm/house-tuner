"""The backup server: it streams only while the main server is down, and takes copies of its data."""

import sqlite3

from app import standby
from app.config import get_settings

from . import test_slots
from .test_slots import tune

house = test_slots.house  # the fixture


def test_health_says_which_server(client):
    body = client.get("/healthz").json()
    assert body["role"] == "primary" and body["streams"] == 0


def test_backup_refuses_streams_while_main_is_up(admin, house, monkeypatch):
    monkeypatch.setenv("ROLE", "standby")
    get_settings.cache_clear()
    monkeypatch.setattr(standby, "primary_up", lambda: True)
    r = tune(admin, house["bedroom"])
    assert r.status_code == 503 and r.json()["detail"]["reason"] == "standby"
    assert admin.get("/healthz").json()["role"] == "standby"

    # Main server down: the backup streams.
    monkeypatch.setattr(standby, "primary_up", lambda: False)
    assert tune(admin, house["bedroom"]).status_code == 200


def test_main_server_streams_whatever_the_backup_setting(admin, house, monkeypatch):
    monkeypatch.setattr(standby, "primary_up", lambda: True)
    assert tune(admin, house["bedroom"]).status_code == 200


def test_snapshot_and_restore(admin, house):
    data = get_settings().data_dir
    (data / "tls").mkdir(exist_ok=True)
    (data / "tls" / "server.crt").write_text("CERT")
    (data / "epg").mkdir(exist_ok=True)
    g = sqlite3.connect(data / "epg" / "source-1.db")
    g.execute("create table t (x)")
    g.execute("insert into t values (42)")
    g.commit()
    g.close()
    standby.snapshot(with_guide=True)
    sync = data / "sync"
    assert (sync / "housetuner.db").exists() and (sync / "epg" / "source-1.db").exists()
    assert (sync / "primary.crt").read_text() == "CERT"

    # The backup (here: this same server, so its live database) loads a copy that has an
    # extra TV, through its own engine.
    from app.db import get_engine

    inc = data / "incoming"
    (inc / "epg").mkdir(parents=True)
    extra = sqlite3.connect(sync / "housetuner.db")
    extra.execute("update devices set name = 'Garage' where name = 'Kitchen'")
    extra.commit()
    extra.close()
    for name in ("housetuner.db", "primary.crt"):
        (inc / name).write_bytes((sync / name).read_bytes())
    (inc / "epg" / "source-1.db").write_bytes((sync / "epg" / "source-1.db").read_bytes())
    (data / "epg" / "source-1.db").unlink()
    standby.restore()
    with get_engine().connect() as c:
        names = {r[0] for r in c.exec_driver_sql("select name from devices")}
    assert "Garage" in names and "Kitchen" not in names
    g = sqlite3.connect(data / "epg" / "source-1.db")
    assert g.execute("select x from t").fetchone() == (42,)
    g.close()
    st = standby.sync_status()
    assert st["synced_at"] and st["guide_synced_at"]
    assert not (inc / "housetuner.db").exists() and not (inc / "epg" / "source-1.db").exists()
    # The server still works on the loaded data.
    assert admin.get("/admin/devices").status_code == 200


def test_settings_shows_the_backup(admin, monkeypatch):
    monkeypatch.setattr(standby, "backup_status", lambda: {"up": True, "url": "https://b:8787", "streams": 1, "synced_at": 1796921731})
    page = admin.get("/admin/settings").text
    assert "Backup server" in page and "https://b:8787" in page and "1 TV on it right now" in page and 'data-ts="1796921731"' in page
    monkeypatch.setattr(standby, "backup_status", lambda: {"up": False, "url": "https://b:8787"})
    assert "isn&#39;t answering" in admin.get("/admin/settings").text or "isn't answering" in admin.get("/admin/settings").text
    monkeypatch.setattr(standby, "backup_status", lambda: None)
    assert "Backup server" not in admin.get("/admin/settings").text


def test_backup_says_so_on_every_admin_page(admin, monkeypatch):
    assert "This is the <strong>backup server</strong>" not in admin.get("/admin").text
    monkeypatch.setenv("ROLE", "standby")
    get_settings.cache_clear()
    assert "This is the <strong>backup server</strong>" in admin.get("/admin").text
    assert "This is the backup." in admin.get("/admin/settings").text
