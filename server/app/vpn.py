"""The VPN (gluetun): status, location and reconnect, for the admin page.

Any provider gluetun supports works: which one, and WireGuard or OpenVPN, is read from
gluetun's own settings, and the location picker lists that provider's servers.

gluetun's control server is only on the Docker network; it answers quickly or not at all.
Its settings include the WireGuard private key: they're only ever read to change the
server choice and sent straight back, never logged, stored or shown.

A location chosen here is stored in our settings (vpn_country, vpn_city) and applied to
gluetun while it runs. gluetun forgets it when it restarts (it starts from .env again),
so run() puts it back.

A second VPN (gluetun2, slot 2) can run beside it with its own key or login, for sources
that need another country at the same time. Its country is set where its VPN settings
are; the dashboard shows its status and can reconnect it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os

import httpx

from .config import get_settings
from .db import get_setting, session_scope

log = logging.getLogger("housetuner.vpn")
transport: httpx.BaseTransport | None = None  # tests
# What gluetun says it runs: {"provider": "surfshark", "type": "wireguard"} (main VPN).
_kind: dict[str, str] = {}
_locations_cache: tuple[float, str, str, list] | None = None


def _client(timeout: float = 1.5) -> httpx.Client:
    return httpx.Client(timeout=timeout, transport=transport)


def _base(slot: int = 1) -> str:
    s = get_settings()
    return (s.vpn2_control if slot == 2 else s.vpn_control).rstrip("/")


def configured(slot: int = 1) -> bool:
    s = get_settings()
    return bool((s.vpn2_proxy if slot == 2 else s.vpn_proxy).strip())


def _note_kind(settings: dict) -> None:
    provider = settings.get("provider") or {}
    _kind["provider"] = str(provider.get("name") or "").lower()
    _kind["type"] = str(settings.get("type") or (provider.get("server_selection") or {}).get("vpn") or "").lower()


def refresh_kind() -> None:
    """Ask gluetun which provider and type it runs (they change when its settings do)."""
    if not configured():
        return
    try:
        with _client() as c:
            _note_kind(c.get(f"{_base()}/v1/vpn/settings").json())
    except (httpx.HTTPError, ValueError):
        pass


def kind() -> tuple[str, str]:
    """(provider, type) of the main VPN, e.g. ("mullvad", "wireguard"); ("", "") if unknown."""
    if "provider" not in _kind:
        refresh_kind()
    return _kind.get("provider", ""), _kind.get("type", "")


def status(slot: int = 1) -> dict:
    """{configured, running, ip, country, city, error}. Never raises."""
    out = {"configured": configured(slot), "running": False, "ip": "", "country": "", "city": "", "error": ""}
    if not out["configured"]:
        return out
    base = _base(slot)
    try:
        with _client() as c:
            st = c.get(f"{base}/v1/vpn/status").json()
            out["running"] = st.get("status") == "running"
            if out["running"]:
                ip = c.get(f"{base}/v1/publicip/ip").json()
                out.update(ip=ip.get("public_ip", ""), country=ip.get("country", ""), city=ip.get("city", ""))
    except (httpx.HTTPError, ValueError) as e:
        out["error"] = f"can't reach the VPN container ({e.__class__.__name__})"
    return out


def locations() -> list[tuple[str, list[str]]]:
    """[(country, [cities])] the main VPN's provider has servers in (for its VPN type), from
    gluetun's server list. Empty when unknown, or for a provider that lists regions instead
    of countries (then there's no location picker)."""
    global _locations_cache
    provider, vpn_type = kind()
    if not provider:
        return []
    path = get_settings().vpn_servers_file
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return []
    if _locations_cache and _locations_cache[:3] == (mtime, provider, vpn_type):
        return _locations_cache[3]
    try:
        with open(path, encoding="utf-8") as f:
            servers = json.load(f).get(provider, {}).get("servers", [])
    except (OSError, ValueError):
        return []
    found: dict[str, set[str]] = {}
    for x in servers:
        if (not vpn_type or x.get("vpn") == vpn_type) and x.get("country"):
            found.setdefault(x["country"], set()).update([x["city"]] if x.get("city") else [])
    out = [(c, sorted(found[c])) for c in sorted(found)]
    _locations_cache = (mtime, provider, vpn_type, out)
    return out


def chosen() -> tuple[str, str]:
    """The location picked on the admin page: (country, city); ("", "") = as in .env."""
    with session_scope() as s:
        return get_setting(s, "vpn_country"), get_setting(s, "vpn_city")


def _selection(settings: dict) -> tuple[str, str]:
    sel = settings.get("provider", {}).get("server_selection", {})
    countries, cities = sel.get("countries") or [], sel.get("cities") or []
    return (countries[0] if len(countries) == 1 else ""), (cities[0] if len(cities) == 1 else "")


def _same(a: tuple[str, str], b: tuple[str, str]) -> bool:
    return a[0].lower() == b[0].lower() and a[1].lower() == b[1].lower()


def apply_location(country: str, city: str = "") -> str:
    """Point gluetun at [country] (and [city], if given). gluetun reconnects to a server
    there. Returns an error message, or "" when done."""
    if not configured():
        return "No VPN is set up on the server."
    base = _base()
    try:
        with _client(timeout=10) as c:
            settings = c.get(f"{base}/v1/vpn/settings").json()
            _note_kind(settings)
            if _same(_selection(settings), (country, city)):
                return ""
            sel = settings.setdefault("provider", {}).setdefault("server_selection", {})
            sel["countries"] = [country]
            # An empty list clears the city; gluetun reads null as "keep the current one".
            sel["cities"] = [city] if city else []
            r = c.put(f"{base}/v1/vpn/settings", json=settings)
            if r.status_code >= 400:
                # gluetun's message, not the settings (they hold the private key)
                return f"The VPN refused the change: {r.text.strip()[:200]}"
    except (httpx.HTTPError, ValueError) as e:
        return f"Can't reach the VPN container ({e.__class__.__name__})."
    return ""


def reconnect(slot: int = 1) -> str:
    """Disconnect and connect again (gluetun picks a server in the same location)."""
    if not configured(slot):
        return "No VPN is set up on the server." if slot == 1 else "The second VPN isn't set up on the server."
    base = _base(slot)
    try:
        with _client(timeout=15) as c:
            for state in ("stopped", "running"):
                r = c.put(f"{base}/v1/vpn/status", json={"status": state})
                if r.status_code >= 400:
                    return f"The VPN refused to {'stop' if state == 'stopped' else 'start'}: {r.text.strip()[:200]}"
    except httpx.HTTPError as e:
        return f"Can't reach the VPN container ({e.__class__.__name__})."
    return ""


def keep_location() -> None:
    """If gluetun restarted with its own location, put the admin's choice back."""
    country, city = chosen()
    if not country or not configured():
        refresh_kind()
        return
    try:
        with _client() as c:
            settings = c.get(f"{_base()}/v1/vpn/settings").json()
        _note_kind(settings)
        current = _selection(settings)
    except (httpx.HTTPError, ValueError):
        return
    if not _same(current, (country, city)):
        log.info("VPN: putting the location back to %s", ", ".join(x for x in (city, country) if x))
        if err := apply_location(country, city):
            log.warning("VPN: %s", err)


async def run(every_s: float = 60) -> None:
    while True:
        await asyncio.sleep(every_s)
        try:
            await asyncio.to_thread(keep_location)
        except Exception:  # noqa: BLE001 - keep checking
            log.exception("VPN location check failed")
