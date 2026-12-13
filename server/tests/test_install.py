from fastapi.testclient import TestClient

from app.config import get_settings
from app.install import app


def test_install_serves_the_newest_apk(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    c = TestClient(app, follow_redirects=False)
    assert c.get("/install").status_code == 404

    releases = tmp_path / "releases"
    releases.mkdir()
    (releases / "HouseTuner-0.3.0-2.apk").write_bytes(b"old")
    (releases / "HouseTuner-0.4.0-3.apk").write_bytes(b"new")
    (releases / "notes.txt").write_text("ignored")

    r = c.get("/install")
    assert r.status_code == 200 and r.content == b"new"
    assert r.headers["content-type"] == "application/vnd.android.package-archive"
    assert "HouseTuner-0.4.0.apk" in r.headers["content-disposition"]
    assert "0.4.0" in c.get("/").text
    # Nothing else is served on this port.
    assert c.get("/api/v1/lineup").status_code == 307
    assert c.get("/admin").headers["location"] == "/"
    get_settings.cache_clear()


def test_watch_setup_asks_for_both_certificates_when_there_is_a_backup(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("STANDBY_URL", raising=False)
    monkeypatch.delenv("ROLE", raising=False)
    c = TestClient(app, follow_redirects=False)
    one = c.get("/watch").text
    assert "Install both" not in one and "{" + "second}" not in one and "3. <a" in one
    monkeypatch.setenv("STANDBY_URL", "https://192.168.1.30:8787")
    both = c.get("/watch").text
    assert "<b>Install both certificates.</b>" in both
    assert "House Tuner Home (backup server)" in both and 'href="http://192.168.1.30:8788/watch"' in both
    assert "4. <a" in both and 'trusted("192.168.1.30")' in both
    assert not __import__("re").search(r"\{[a-z_]+\}", both.split("<script>")[0])
    # The backup's own page points back at the main server.
    monkeypatch.setenv("ROLE", "standby")
    monkeypatch.setenv("PRIMARY_URL", "https://192.168.1.20:8787")
    back = c.get("/watch").text
    assert "House Tuner Home (main server)" in back and "for the backup server (this page)" in back
