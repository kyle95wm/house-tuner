"""VPN location and reconnect on the admin page (gluetun's control server is faked)."""

import json

import httpx
import pytest

from app import vpn
from app.config import get_settings

SECRET = "PRIVATE-KEY-must-never-leak-0123456789abcd="


class FakeGluetun:
    def __init__(self):
        self.settings = {
            "type": "wireguard",
            "provider": {"name": "surfshark", "server_selection": {"countries": ["canada"], "cities": None}},
            "wireguard": {"private_key": SECRET, "addresses": ["10.0.0.2/32"]},
        }
        self.calls = []

    def handler(self, request: httpx.Request):
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        if request.url.path == "/v1/vpn/settings":
            if request.method == "PUT":
                # Like gluetun: null keeps the current value, a list (even empty) replaces it.
                new = body["provider"]["server_selection"]
                old = self.settings["provider"]["server_selection"]
                for k, v in new.items():
                    if v is not None:
                        old[k] = v
                body["provider"]["server_selection"] = old
                self.settings = body
            return httpx.Response(200, json=self.settings)
        if request.url.path == "/v1/vpn/status":
            return httpx.Response(200, json={"status": "running"})
        if request.url.path == "/v1/publicip/ip":
            return httpx.Response(200, json={"public_ip": "1.2.3.4", "country": "Canada", "city": "Toronto"})
        return httpx.Response(404)


@pytest.fixture
def gluetun(admin, tmp_path, monkeypatch):
    servers = tmp_path / "servers.json"
    servers.write_text(json.dumps({"version": 1, "surfshark": {"servers": [
        {"vpn": "wireguard", "country": "Canada", "city": "Toronto"},
        {"vpn": "wireguard", "country": "Canada", "city": "Montreal"},
        {"vpn": "wireguard", "country": "Canada", "city": "Toronto"},
        {"vpn": "openvpn", "country": "Narnia", "city": "Cair Paravel"},
        {"vpn": "wireguard", "country": "United States", "city": "Buffalo"},
    ]}, "airvpn": {"servers": [{"vpn": "wireguard", "country": "Austria", "city": "Vienna"}]},
        "private internet access": {"servers": [{"vpn": "openvpn", "region": "CA Toronto"}]}}))
    monkeypatch.setenv("VPN_PROXY", "http://gluetun:8888")
    monkeypatch.setenv("VPN_SERVERS_FILE", str(servers))
    get_settings.cache_clear()
    vpn._locations_cache = None
    vpn._kind.clear()
    fake = FakeGluetun()
    vpn.transport = httpx.MockTransport(fake.handler)
    yield fake
    vpn.transport = None
    vpn._kind.clear()
    get_settings.cache_clear()


def test_locations_come_from_the_shared_server_list(gluetun):
    assert vpn.locations() == [("Canada", ["Montreal", "Toronto"]), ("United States", ["Buffalo"])]


def test_the_dashboard_offers_locations_and_reconnect(admin, gluetun):
    page = admin.get("/admin").text
    assert 'value="Canada|Montreal"' in page and 'value="United States|"' in page
    assert "/admin/vpn/reconnect" in page
    assert "Narnia" not in page and "Vienna" not in page
    assert SECRET not in page


def test_changing_the_location_keeps_the_rest_of_the_settings(admin, gluetun):
    r = admin.post_form("/admin/vpn/location", {"location": "Canada|Montreal"})
    assert r.status_code == 303
    sel = gluetun.settings["provider"]["server_selection"]
    assert sel["countries"] == ["Canada"] and sel["cities"] == ["Montreal"]
    assert gluetun.settings["wireguard"]["private_key"] == SECRET  # sent back untouched
    assert vpn.chosen() == ("Canada", "Montreal")
    page = admin.get("/admin").text
    assert "VPN moving to Montreal, Canada" in page and SECRET not in page
    assert 'value="Canada|Montreal" selected' in page

    # Any city in a country.
    admin.post_form("/admin/vpn/location", {"location": "United States|"})
    sel = gluetun.settings["provider"]["server_selection"]
    assert sel["countries"] == ["United States"] and sel["cities"] == []


def test_only_listed_locations_are_accepted(admin, gluetun):
    admin.post_form("/admin/vpn/location", {"location": "Canada|Atlantis"})
    assert "Pick a location from the list" in admin.get("/admin").text
    assert not any(c[0] == "PUT" for c in gluetun.calls)


def test_reconnect_stops_then_starts(admin, gluetun):
    admin.post_form("/admin/vpn/reconnect")
    puts = [(p, b) for m, p, b in gluetun.calls if m == "PUT"]
    assert puts == [("/v1/vpn/status", {"status": "stopped"}), ("/v1/vpn/status", {"status": "running"})]
    assert "VPN reconnecting" in admin.get("/admin").text


def test_the_choice_is_put_back_after_gluetun_restarts(admin, gluetun):
    admin.post_form("/admin/vpn/location", {"location": "Canada|Toronto"})
    # gluetun restarts and starts from .env again
    gluetun.settings["provider"]["server_selection"] = {"countries": ["canada"], "cities": None}
    vpn.keep_location()
    assert gluetun.settings["provider"]["server_selection"]["cities"] == ["Toronto"]
    n = len(gluetun.calls)
    vpn.keep_location()  # already right: nothing changed
    assert not any(m == "PUT" for m, _, _ in gluetun.calls[n:])


def test_no_controls_without_a_vpn(admin):
    page = admin.get("/admin").text
    assert "/admin/vpn/reconnect" not in page
    admin.post_form("/admin/vpn/reconnect")
    assert "No VPN is set up" in admin.get("/admin").text


def test_any_provider_lists_its_own_locations(admin, gluetun):
    gluetun.settings["provider"]["name"] = "airvpn"
    vpn.refresh_kind()
    assert vpn.kind() == ("airvpn", "wireguard")
    assert vpn.locations() == [("Austria", ["Vienna"])]
    page = admin.get("/admin").text
    assert 'value="Austria|Vienna"' in page and 'value="Canada|Toronto"' not in page


def test_locations_follow_the_vpn_type(gluetun):
    gluetun.settings["type"] = "openvpn"
    vpn.refresh_kind()
    assert vpn.locations() == [("Narnia", ["Cair Paravel"])]


def test_a_provider_without_countries_has_no_picker_but_can_reconnect(admin, gluetun):
    gluetun.settings["provider"]["name"] = "private internet access"
    gluetun.settings["type"] = "openvpn"
    vpn.refresh_kind()
    assert vpn.locations() == []
    page = admin.get("/admin").text
    assert "/admin/vpn/reconnect" in page and "No location list yet" in page


def test_a_changed_provider_is_noticed(gluetun):
    assert vpn.kind() == ("surfshark", "wireguard")
    gluetun.settings["provider"]["name"] = "airvpn"  # vpn.env changed, gluetun recreated
    vpn.keep_location()  # the server's minute check
    assert vpn.kind() == ("airvpn", "wireguard")


def test_the_compose_file_names_no_vpn_provider():
    from pathlib import Path
    compose = (Path(__file__).parents[1] / "docker-compose.yml").read_text()
    assert "VPN_SERVICE_PROVIDER" not in compose and "WIREGUARD" not in compose
    assert compose.count("path: vpn.env") == 1 and compose.count("path: vpn2.env") == 1
