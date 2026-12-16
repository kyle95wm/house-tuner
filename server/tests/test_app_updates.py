import hashlib

from app.config import get_settings

from .test_devices import paired_headers


def test_tvs_get_the_newest_published_apk(admin):
    headers = paired_headers(admin)
    assert admin.get("/api/v1/app/latest", headers=headers).status_code == 204

    releases = get_settings().data_dir / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    (releases / "HouseTuner-0.4.0-4.apk").write_bytes(b"four")
    (releases / "HouseTuner-0.5.0-5.apk").write_bytes(b"five!")

    r = admin.get("/api/v1/app/latest", headers=headers)
    assert r.json() == {
        "version_code": 5,
        "version_name": "0.5.0",
        "size": 5,
        "sha256": hashlib.sha256(b"five!").hexdigest(),
        "url": "/api/v1/app/apk/5",
        "auto_install": False,
    }
    apk = admin.get("/api/v1/app/apk/5", headers=headers)
    assert apk.content == b"five!"
    assert admin.get("/api/v1/app/apk/9", headers=headers).status_code == 404
    # Paired TVs only.
    assert admin.get("/api/v1/app/latest").status_code == 401
    assert admin.get("/api/v1/app/apk/5").status_code == 401


def test_the_tvs_page_shows_whether_each_tv_is_up_to_date(admin):
    from app.releases import app_status

    releases = get_settings().data_dir / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    (releases / "HouseTuner-0.6.0-8.apk").write_bytes(b"x")
    assert app_status("0.6.0 (8)")["state"] == "current"
    assert app_status("0.5.1 (7)")["state"] == "behind"
    assert app_status("0.5.1")["state"] == "behind"  # older apps send only the name
    assert app_status("0.6.0")["state"] == "current"
    assert app_status("")["state"] == "unknown"

    headers = paired_headers(admin)
    admin.get("/api/v1/devices/me", headers={**headers, "X-App-Version": "0.5.1"})
    assert "0.6.0 available" in admin.get("/admin/devices").text
    admin.get("/api/v1/devices/me", headers={**headers, "X-App-Version": "0.6.0 (8)"})
    page = admin.get("/admin/devices").text
    assert "up to date" in page and "(8)" in page


def test_the_admin_can_offer_an_update_to_a_tv(admin):
    from app.models import Device
    from app.db import session_scope
    from sqlalchemy import select

    releases = get_settings().data_dir / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    (releases / "HouseTuner-0.6.0-8.apk").write_bytes(b"x")
    headers = paired_headers(admin)
    admin.get("/api/v1/devices/me", headers={**headers, "X-App-Version": "0.5.1"})
    assert admin.get("/api/v1/lineup/version", headers=headers).json()["offer_update"] is False
    assert "Offer update" in admin.get("/admin/devices").text

    with session_scope() as s:
        device_id = s.scalar(select(Device.id).where(Device.status == "approved"))
    r = admin.post_form(f"/admin/devices/{device_id}", {"action": "offer_update"})
    assert r.status_code == 303
    # Delivered once.
    assert admin.get("/api/v1/lineup/version", headers=headers).json()["offer_update"] is True
    assert admin.get("/api/v1/lineup/version", headers=headers).json()["offer_update"] is False


def test_a_tv_can_be_set_to_update_itself(admin):
    from app.db import session_scope
    from app.models import Device
    from sqlalchemy import select

    releases = get_settings().data_dir / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    (releases / "HouseTuner-0.6.0-8.apk").write_bytes(b"x")
    headers = paired_headers(admin)
    with session_scope() as s:
        d = s.scalar(select(Device).where(Device.status == "approved"))
        device_id, name = d.id, d.name
    assert 'name="auto_update"' in admin.get("/admin/devices").text
    admin.post_form(f"/admin/devices/{device_id}", {"action": "save", "name": name, "priority": "50", "auto_update": "on"})
    assert admin.get("/api/v1/app/latest", headers=headers).json()["auto_install"] is True
    r = admin.post_form(f"/admin/devices/{device_id}", {"action": "offer_update"}, follow_redirects=True)
    assert "by itself" in r.text
    # Unticked (a checkbox sends nothing): off again.
    admin.post_form(f"/admin/devices/{device_id}", {"action": "save", "name": name, "priority": "50"})
    assert admin.get("/api/v1/app/latest", headers=headers).json()["auto_install"] is False


def test_tv_reports_whether_it_can_update_silently(admin):
    headers = paired_headers(admin)
    admin.get("/api/v1/devices/me", headers=headers)
    assert "not reported yet" in admin.get("/admin/devices").text
    admin.get("/api/v1/devices/me", headers={**headers, "X-Silent-Update": "asks_once"})
    assert "next update asks once" in admin.get("/admin/devices").text
    # Calls without the header (an older app) leave the last report as it was.
    admin.get("/api/v1/devices/me", headers=headers)
    assert "next update asks once" in admin.get("/admin/devices").text
    admin.get("/api/v1/devices/me", headers={**headers, "X-Silent-Update": "silent"})
    assert "installs silently" in admin.get("/admin/devices").text


def test_another_app_is_not_offered_this_servers_apk(admin):
    from app.api.app_updates import PACKAGE

    headers = paired_headers(admin)
    releases = get_settings().data_dir / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    (releases / "HouseTuner-0.5.0-5.apk").write_bytes(b"five!")
    assert admin.get("/api/v1/app/latest", headers={**headers, "X-App-Package": PACKAGE}).status_code == 200
    assert admin.get("/api/v1/app/latest", headers=headers).status_code == 200  # older apps send none
    assert admin.get("/api/v1/app/latest", headers={**headers, "X-App-Package": "some.other.app"}).status_code == 204
