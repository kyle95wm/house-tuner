"""The public landing page: help for the household, nothing about the setup."""

import re

from fastapi.testclient import TestClient

from app import install

from .conftest import XTREAM_SOURCE
from .test_slots import pair


def test_landing_is_public_and_says_nothing_private(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    pair(admin, 1, "Living Room", 50)
    admin.post_form("/admin/logout")

    r = admin.get("/", follow_redirects=False)
    assert r.status_code == 200 and "Set up a TV" in r.text and 'href="/admin"' in r.text
    assert ":8788/install" in r.text
    for private in ("Main", "alice", "secret", "provider.test", "Living Room", "News One", "csrf"):
        assert private not in r.text, private
    assert "<form" not in r.text


def test_the_install_address_cannot_inject_markup(admin):
    r = admin.get("/", headers={"host": '"><script>x</script>'})
    assert "<script>x" not in r.text


def test_api_docs_are_not_published(admin):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert admin.get(path).status_code == 404, path
    assert admin.get("/healthz").status_code == 200


def test_install_port_links_to_the_guide():
    page = TestClient(install.app).get("/", headers={"host": "192.168.1.20:8788"}).text
    assert 'href="https://192.168.1.20:8789/"' in page


GUIDE_SLUGS = [
    "basics", "tv-guide", "catch-up", "reminders", "search", "favourites", "captions-audio", "busy",
    "new-tv", "signing-in", "approve-tv", "whats-playing", "sports", "watch", "two-channels", "night-mode", "other-apps",
]


def test_every_guide_opens_without_signing_in_and_its_pictures_exist(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    pair(admin, 1, "Living Room", 50)
    admin.post_form("/admin/logout")
    index = admin.get("/guides")
    assert index.status_code == 200
    for slug in GUIDE_SLUGS:
        assert f'href="/guides/{slug}"' in index.text, slug
        page = admin.get(f"/guides/{slug}", follow_redirects=False)
        assert page.status_code == 200, slug
        for private in ("Living Room", "alice", "secret", "provider.test", "csrf", "<form"):
            assert private not in page.text, (slug, private)
        for img in re.findall(r'src="(/guides/img/[^"]+)"', page.text):
            assert admin.get(img).status_code == 200, (slug, img)


def test_the_recordings_guide_shows_only_where_the_server_records(admin, tmp_path, monkeypatch):
    from app.config import get_settings
    assert admin.get("/guides/recordings").status_code == 404 and "/guides/recordings" not in admin.get("/guides").text
    assert "/guides/recordings" not in admin.get("/guides/watch").text
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path))
    get_settings.cache_clear()
    assert "red dot" in admin.get("/guides/recordings").text and "/guides/recordings" in admin.get("/guides").text
    assert "/guides/recordings" in admin.get("/guides/watch").text and "/guides/recordings" in admin.get("/guides/busy").text


def test_only_listed_guides_are_served(admin):
    for path in ("/guides/nope", "/guides/_guide", "/guides/..%2Flanding", "/guides/_macros"):
        assert admin.get(path).status_code == 404, path


def test_admin_scripts_carry_a_version_so_updates_are_not_cached(admin):
    page = admin.get("/admin/login").text
    assert re.search(r'/admin/static/mobile\.js\?v=[0-9a-f]{10}"', page)


def test_phone_guide_asks_for_both_certificates_when_there_is_a_backup(client, monkeypatch):
    from app.config import get_settings

    one = client.get("/guides/watch").text
    assert "(backup server)" not in one and "8788/watch" in one
    monkeypatch.setenv("STANDBY_URL", "https://192.168.1.30:8787")
    get_settings.cache_clear()
    both = client.get("/guides/watch").text
    assert "gives you <strong>both</strong>" in both and "one download with both certificates" in both
    assert 'href="http://testserver:8788/watch"' in both and "192.168.1.30:8788" not in both  # one page
    assert "House Tuner Home (main server)" in both and "House Tuner Home (backup server)" in both
    get_settings.cache_clear()
