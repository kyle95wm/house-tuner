"""TVs that find the server by themselves: the hello endpoint, the certificate check code the
TV and the admin page both show, and app updates downloaded from GitHub releases."""

import asyncio
import hashlib
import re

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from app import github_releases, releases, tls
from app.config import get_settings

from .test_devices import TV, register


import pytest

from app.api import devices


@pytest.fixture(autouse=True)
def _no_check_codes_from_other_tests():
    devices.seen_checks.clear()
    yield
    devices.seen_checks.clear()


def make_cert():
    data = get_settings().data_dir
    tls.ensure_certificate(data, ["127.0.0.1"], ["localhost"])
    return tls.check_code(data)


def test_check_code_is_the_start_of_the_certificates_sha256(client):
    code = make_cert()
    pem = tls.tls_paths(get_settings().data_dir)[1].read_bytes()
    der = x509.load_pem_x509_certificate(pem).public_bytes(serialization.Encoding.DER)
    h = hashlib.sha256(der).hexdigest().upper()
    assert re.fullmatch(r"[0-9A-F]{4}-[0-9A-F]{4}", code)
    assert code == f"{h[:4]}-{h[4:8]}"


def test_check_code_is_empty_without_a_certificate(client):
    assert tls.check_code(get_settings().data_dir) == ""


def test_hello_needs_no_sign_in_and_says_which_server(client):
    code = make_cert()
    body = client.get("/api/v1/hello").json()
    assert body["service"] == "housetuner" and body["role"] == "primary" and body["check"] == code


def test_admin_page_shows_the_servers_code_and_whether_the_tv_matches(admin):
    code = make_cert()
    register(admin, cert_check=code.lower())
    page = admin.get("/admin/devices").text
    assert f"This server's check code: <strong>{code}</strong>" in page
    assert f"Check code {code} ✓ matches this server" in page

    other = {**TV, "device_id": "4f1c2b9e-0000-4000-8000-000000000002"}
    register(admin, **other, cert_check="0000-0000")
    page = admin.get("/admin/devices").text
    assert "Check code 0000-0000 doesn't match this server's" in page and "Don't approve it" in page


def test_tvs_with_the_certificate_built_in_show_no_check_line(admin):
    make_cert()
    register(admin)
    page = admin.get("/admin/devices").text
    assert "✓ matches this server" not in page and "This server's check code" not in page


# ---- app updates from GitHub ------------------------------------------------------

def github(release: dict | None, apk: bytes = b"apk-bytes", calls: list | None = None):
    def handle(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(req.url))
        if req.url.path.endswith("/releases/latest"):
            return httpx.Response(404) if release is None else httpx.Response(200, json=release)
        if req.url.path.endswith(".apk"):
            return httpx.Response(200, content=apk)
        return httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def release(name="HouseTuner-1.2.0-60.apk", apk=b"apk-bytes", digest=True, size=None):
    asset = {"name": name, "size": len(apk) if size is None else size,
             "browser_download_url": f"https://github.test/dl/{name}"}
    if digest:
        asset["digest"] = "sha256:" + hashlib.sha256(apk).hexdigest()
    return {"tag_name": "v1.2.0", "assets": [{"name": "notes.txt", "size": 1, "browser_download_url": "x"}, asset]}


def check(client):
    return asyncio.run(github_releases.check(client))


def test_github_updates_are_off_without_a_repository(client, monkeypatch):
    monkeypatch.delenv("APP_RELEASES_REPO", raising=False)
    get_settings.cache_clear()
    calls = []
    assert check(github(release(), calls=calls)) == "off" and calls == []


def test_github_downloads_a_newer_apk_where_the_updater_finds_it(client, monkeypatch):
    monkeypatch.setenv("APP_RELEASES_REPO", "owner/repo")
    get_settings.cache_clear()
    calls = []
    assert check(github(release(), calls=calls)) == "downloaded 1.2.0"
    assert calls[0] == "https://api.github.com/repos/owner/repo/releases/latest"
    r = releases.latest()
    assert (r.version_name, r.version_code, r.path.read_bytes()) == ("1.2.0", 60, b"apk-bytes")
    # Already there: nothing downloaded again.
    calls.clear()
    assert check(github(release(), calls=calls)) == "up to date (1.2.0)" and len(calls) == 1


def test_github_apk_that_doesnt_match_its_checksum_is_thrown_away(client, monkeypatch):
    monkeypatch.setenv("APP_RELEASES_REPO", "owner/repo")
    get_settings.cache_clear()
    bad = release(apk=b"what github said")
    try:
        check(github(bad, apk=b"something else entirely"))
        raise AssertionError("should have failed")
    except RuntimeError as e:
        assert "didn't download correctly" in str(e)
    assert releases.latest() is None
    assert not list((get_settings().data_dir / "releases").glob("*"))


def test_github_keeps_the_newest_three_apks(client, monkeypatch):
    monkeypatch.setenv("APP_RELEASES_REPO", "owner/repo")
    get_settings.cache_clear()
    for code in range(60, 65):
        name = f"HouseTuner-1.{code}.0-{code}.apk"
        check(github(release(name=name, apk=name.encode()), apk=name.encode()))
    assert [r.version_code for r in releases.releases()] == [62, 63, 64]


def test_github_without_a_release_or_apk_says_so(client, monkeypatch):
    monkeypatch.setenv("APP_RELEASES_REPO", "owner/repo")
    get_settings.cache_clear()
    for rel, words in ((None, "no published release"), ({"assets": []}, "no APK")):
        try:
            check(github(rel))
            raise AssertionError("should have failed")
        except RuntimeError as e:
            assert words in str(e)


# ---- a newer server on GitHub ------------------------------------------------------

def raw_github(version: str | None, calls: list | None = None):
    def handle(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(req.url))
        if version is None:
            return httpx.Response(404)
        return httpx.Response(200, text=f'__version__ = "{version}"\n')
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def check_server(client):
    return asyncio.run(github_releases.check_server(client))


def test_server_versions_compare_by_their_numbers():
    assert github_releases.newer("2026.12.20.0900", "2026.12.13.1542")
    assert github_releases.newer("2026.12.13.1600", "2026.12.13.1542")
    assert not github_releases.newer("2026.12.13.1542", "2026.12.13.1542")
    assert not github_releases.newer("2026.12.01.0000", "2026.12.13.1542")
    assert not github_releases.newer("", "2026.12.13.1542")


def test_newer_server_check_is_off_without_a_repository(client, monkeypatch):
    monkeypatch.delenv("APP_RELEASES_REPO", raising=False)
    get_settings.cache_clear()
    monkeypatch.setitem(github_releases.status, "server_newest", "2099.01.01.0000")
    calls = []
    assert check_server(raw_github("2099.01.01.0000", calls)) == "off" and calls == []
    assert github_releases.server_update() is None


def test_owners_are_told_about_a_newer_server(admin, monkeypatch):
    monkeypatch.setenv("APP_RELEASES_REPO", "owner/repo")
    get_settings.cache_clear()
    monkeypatch.setattr(github_releases, "__version__", "2026.12.13.1542")
    monkeypatch.setitem(github_releases.status, "server_newest", "")
    calls = []
    assert check_server(raw_github("2026.12.20.0900", calls)) == "newer server 2026.12.20.0900"
    assert calls == ["https://raw.githubusercontent.com/owner/repo/main/server/app/__init__.py"]
    page = admin.get("/admin").text
    assert "A newer server is available" in page
    assert "Version 2026.12.20.0900 is on GitHub; this server is 2026.12.13.1542" in page
    assert "https://github.com/owner/repo/commits/main" in page and "git pull" in page

    # Not for family accounts: they can't update anything.
    from .test_accounts import add_user, login
    add_user(admin, "dad", "family")
    dad = login(admin.app, "dad", "family-pass-1")
    assert "A newer server is available" not in dad.get("/admin").text

    # Up to date: no notice.
    assert check_server(raw_github("2026.12.13.1542")) == "server up to date (2026.12.13.1542)"
    assert "A newer server is available" not in admin.get("/admin").text


def test_a_failed_server_check_leaves_no_notice(admin, monkeypatch):
    monkeypatch.setenv("APP_RELEASES_REPO", "owner/repo")
    get_settings.cache_clear()
    monkeypatch.setitem(github_releases.status, "server_newest", "")
    try:
        check_server(raw_github(None))
        raise AssertionError("expected a failure")
    except httpx.HTTPStatusError:
        pass
    assert "A newer server is available" not in admin.get("/admin").text
