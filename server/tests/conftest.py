import os
import re
import tempfile

# app.main builds the app at import time, so these must be set before any import.
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="housetuner-test-"))
# Pause-buffer recordings (and the startup clean-up of their folder) stay out of /var/tmp.
os.environ.setdefault("TIMESHIFT_DIR", tempfile.mkdtemp(prefix="housetuner-timeshift-test-"))
os.environ["ADMIN_PASSWORD"] = "test-admin-pw"

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.sources import refresh  # noqa: E402

from .fake_provider import create_provider  # noqa: E402

CSRF_RE = re.compile(r'name="csrf" value="([^"]+)"')


@pytest.fixture(autouse=True)
def _no_guide_after_add(monkeypatch):
    """Adding a source fetches its guide in the background on the test server's event loop,
    holding the guide lock that tests calling refresh_guide() themselves (on another loop)
    would wait on forever. Tests fetch guides when they mean to."""
    from app.admin import routes
    monkeypatch.setattr(routes, "_guide_after_add", lambda source_id: None)


@pytest.fixture(autouse=True)
def _fresh_sports_hub():
    """The sports hub keeps its list in memory: not from one test to the next."""
    from app import badges, scores, sports
    from app.streams import health
    sports.forget()
    badges.forget()
    scores.forget()
    health.forget()


@pytest.fixture(autouse=True)
def _no_other_server(monkeypatch):
    """The setup page fetches the other server's certificate over the network: not in tests
    (they set it up themselves where it matters)."""
    from app import install
    monkeypatch.setattr(install, "_fetch_other_ca", lambda host: None)
    install._other_cache.update(host="", at=0.0, der=None)


@pytest.fixture
def provider():
    app, state = create_provider()
    refresh.http_transport = httpx.ASGITransport(app=app)
    yield state
    refresh.http_transport = None


@pytest.fixture
def client(tmp_path, monkeypatch, provider):
    """A fresh server with an empty database, wired to the fake provider."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    from app.main import create_app
    from app.streams import recplay
    from app.streams.slots import slots
    from app.streams.tv_events import tv_events

    from app import restart

    slots.reset()
    tv_events.reset()
    recplay._watching.clear()
    restart.reset()

    with TestClient(create_app(run_scheduler=False), follow_redirects=False) as c:
        yield c
    get_settings.cache_clear()


def csrf_of(client: TestClient, path: str) -> str:
    r = client.get(path)
    assert r.status_code == 200, (path, r.status_code)
    m = CSRF_RE.search(r.text)
    assert m, f"no csrf token on {path}"
    return m.group(1)


@pytest.fixture
def admin(client):
    """The same client, signed in to the admin UI. admin.post_form() adds the CSRF token."""
    token = csrf_of(client, "/admin/login")
    r = client.post("/admin/login", data={"csrf": token, "username": "admin", "password": "test-admin-pw"})
    assert r.status_code == 303 and r.headers["location"] == "/admin"

    def post_form(path: str, data: dict | None = None, **kw):
        payload = dict(data or {})
        payload["csrf"] = csrf_of(client, "/admin/settings")
        return client.post(path, data=payload, **kw)

    client.post_form = post_form
    return client


XTREAM_SOURCE = {
    "name": "Main",
    "type": "xtream",
    "url": "http://provider.test",
    "username": "alice",
    "password": "secret",
    "mode": "direct",
    "max_streams": "2",
    "user_agent_preset": "vlc",
    "refresh_hours": "24",
    "enabled": "on",
}
