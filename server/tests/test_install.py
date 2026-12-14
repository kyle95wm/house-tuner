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


def _home_ca(tmp_path, role: str) -> bytes:
    """A home certificate (DER) as the main or backup server makes it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from app.tls import ensure_web_certificate, home_ca_name, web_paths
    d = tmp_path / role
    ensure_web_certificate(d, ["192.168.1.30"], ["localhost"], ca_name=home_ca_name(role))
    pem = web_paths(d)["ca_crt"].read_bytes()
    return x509.load_pem_x509_certificate(pem).public_bytes(serialization.Encoding.DER)


def test_watch_setup_offers_both_certificates_on_one_page(tmp_path, monkeypatch):
    import plistlib
    import re
    from app import install
    from app.tls import ensure_web_certificate
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("STANDBY_URL", raising=False)
    monkeypatch.delenv("ROLE", raising=False)
    ensure_web_certificate(tmp_path, ["192.168.1.20"], ["localhost"])
    c = TestClient(app, follow_redirects=False)
    placeholders = re.compile(r"\{[a-z_]+\}")

    # No backup: one certificate, steps for each kind of device.
    one = c.get("/watch").text
    assert "backup" not in one.split("<script>")[0] and not placeholders.search(one.split("<script>")[0])
    for device in ("ios", "android", "mac", "windows"):
        assert f'data-device="{device}"' in one
    assert "Download the certificate" in one and "other-home.crt" not in one
    profile = plistlib.loads(c.get("/watch/home.mobileconfig").content)
    assert [p["PayloadDisplayName"] for p in profile["PayloadContent"]] == ["House Tuner Home (main server)"]
    assert c.get("/watch/other-home.crt").status_code == 404

    # A backup that answers: both downloads here, and one profile holding both.
    backup = _home_ca(tmp_path, "standby")
    asked = []
    monkeypatch.setattr(install, "_fetch_other_ca", lambda host: asked.append(host) or backup)
    monkeypatch.setenv("STANDBY_URL", "https://192.168.1.30:8787")
    both = c.get("/watch").text
    assert asked == ["192.168.1.30"]
    assert "Download both certificates" in both and 'href="/watch/other-home.crt"' in both
    assert "turn on both <b>House Tuner Home (main server)</b> and <b>House Tuner Home (backup server)</b>" in both
    assert "Do this for both files." in both and "8788/watch" not in both.split("<script>")[0]
    assert 'trusted("192.168.1.30")' in both and not placeholders.search(both.split("<script>")[0])
    r = c.get("/watch/other-home.crt")
    assert r.content == backup and 'filename="House Tuner Home (backup server).crt"' in r.headers["content-disposition"]
    r = c.get("/watch/home.mobileconfig")
    assert r.headers["content-type"] == "application/x-apple-aspen-config"
    profile = plistlib.loads(r.content)
    certs = profile["PayloadContent"]
    assert [p["PayloadDisplayName"] for p in certs] == ["House Tuner Home (main server)", "House Tuner Home (backup server)"]
    assert all(p["PayloadType"] == "com.apple.security.root" for p in certs) and certs[1]["PayloadContent"] == backup
    assert len({p["PayloadUUID"] for p in certs} | {profile["PayloadUUID"]}) == 3
    assert plistlib.loads(c.get("/watch/home.mobileconfig").content)["PayloadUUID"] == profile["PayloadUUID"]
    assert asked == ["192.168.1.30"]  # kept, not fetched for every request

    # A backup that's down, or sends something else: this one now, the other's page later.
    for sent in (None, b"not a certificate", _home_ca(tmp_path, "primary")):
        install._other_cache.update(host="", at=0.0, der=None)
        monkeypatch.setattr(install, "_fetch_other_ca", lambda host, sent=sent: sent)
        down = c.get("/watch").text
        assert "isn't answering right now" in down and 'href="http://192.168.1.30:8788/watch"' in down
        assert "other-home.crt" not in down and c.get("/watch/other-home.crt").status_code == 404
        assert len(plistlib.loads(c.get("/watch/home.mobileconfig").content)["PayloadContent"]) == 1

    # The backup's own page offers the main server's.
    install._other_cache.update(host="", at=0.0, der=None)
    main = _home_ca(tmp_path, "primary")
    monkeypatch.setattr(install, "_fetch_other_ca", lambda host: main)
    monkeypatch.setenv("ROLE", "standby")
    monkeypatch.setenv("PRIMARY_URL", "https://192.168.1.20:8787")
    back = c.get("/watch").text
    assert "<b>House Tuner Home (main server)</b> for the main server." in back
    assert "for the backup server (this page)" in back
