"""Pluto TV: free channels, no account.

Pluto hands out an anonymous session (a JWT) that expires after about 8 hours, and every
stream URL must carry it. So we don't store full stream URLs: each channel keeps its
stitcher address, and the session (token and parameters) lives in the source's
account_info, renewed by the refresh scheduler before it runs out. live_url() joins
the two when a TV asks for a channel.

Pluto picks the lineup from where the request comes from. From the house that's
Canada; a source routed through the VPN gets the lineup of the VPN's country.
"""

from __future__ import annotations

import time
import uuid
from urllib.parse import urlencode

import httpx

BOOT_URL = "https://boot.pluto.tv/v4/start"
CHANNELS_URL = "https://service-channels.clusters.pluto.tv/v2/guide/channels"
CATEGORIES_URL = "https://service-channels.clusters.pluto.tv/v2/guide/categories"
# Guides for each Pluto region, keyed by Pluto's channel id (our tvg-id).
GUIDE_URL = "https://i.mjh.nz/PlutoTV/{region}.xml.gz"
GUIDE_REGIONS = {"ar", "br", "ca", "cl", "de", "dk", "es", "fr", "gb", "it", "mx", "no", "se", "us"}
# Renew the session when less than this is left on it.
RENEW_BEFORE_S = 2 * 3600
DEFAULT_SESSION_S = 8 * 3600
OTHER = "Other"


class PlutoError(Exception):
    pass


def _boot_params(client_id: str) -> dict[str, str]:
    return {
        "appName": "web",
        "appVersion": "9",
        "deviceVersion": "1",
        "deviceModel": "web",
        "deviceMake": "chrome",
        "deviceType": "web",
        "clientID": client_id,
        "clientModelNumber": "1.0.0",
        "serverSideAds": "false",
    }


async def _get_json(client: httpx.AsyncClient, url: str, what: str, **kw):
    try:
        r = await client.get(url, **kw)
    except httpx.HTTPError as e:
        raise PlutoError(f"could not reach Pluto TV ({what}): {e.__class__.__name__}") from e
    if r.status_code != 200:
        raise PlutoError(f"Pluto TV {what} returned HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError as e:
        raise PlutoError(f"Pluto TV {what} returned something that isn't JSON") from e


def _number(value) -> int:
    """Pluto's channel number; anything odd ("12a", null) counts as none."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _logo(images: list[dict]) -> str:
    by_type = {i.get("type"): i.get("url", "") for i in images or [] if isinstance(i, dict)}
    return by_type.get("colorLogoPNG") or by_type.get("solidLogoPNG") or ""


async def fetch(client: httpx.AsyncClient, client_id: str = "") -> tuple[list, list, dict]:
    """Start a session and read the lineup. Returns (categories, channels, account_info)
    in the shape refresh._store expects."""
    client_id = client_id or str(uuid.uuid4())
    boot = await _get_json(client, BOOT_URL, "session start", params=_boot_params(client_id))
    if not isinstance(boot, dict):
        raise PlutoError("Pluto TV didn't start a session (unexpected answer)")
    token = boot.get("sessionToken") or ""
    params = boot.get("stitcherParams") or ""
    stitcher = ((boot.get("servers") or {}).get("stitcher") or "").rstrip("/")
    if not (token and params and stitcher):
        raise PlutoError("Pluto TV didn't start a session (no token in its answer)")
    region = ((boot.get("session") or {}).get("activeRegion") or "").upper()
    try:
        lasts = int(boot.get("refreshInSec") or DEFAULT_SESSION_S)
    except (TypeError, ValueError):
        lasts = DEFAULT_SESSION_S

    auth = {"Authorization": f"Bearer {token}"}
    chans = await _get_json(client, CHANNELS_URL, "channel list", headers=auth,
                            params={"offset": "0", "limit": "1000", "sort": "number:asc"})
    cats = await _get_json(client, CATEGORIES_URL, "category list", headers=auth)
    if not isinstance(chans, dict) or not isinstance(cats, dict):
        raise PlutoError("Pluto TV's channel or category list wasn't in the expected form")

    # A channel can be in several Pluto categories. Promotions ("New on Pluto TV", seasonal
    # ones) come first and genres after, so it goes in the last one listing it.
    category_of: dict[str, str] = {}
    categories: list[tuple[str, str]] = []
    for c in cats.get("data") or []:
        if not isinstance(c, dict):
            continue
        cid, name = c.get("id"), (c.get("name") or "").strip()
        if not cid or not name:
            continue
        categories.append((cid, name))
        for ch_id in c.get("channelIDs") or []:
            category_of[ch_id] = cid
    names = dict(categories)

    channels: list[dict] = []
    for ch in chans.get("data") or []:
        if not isinstance(ch, dict):
            continue
        path = (ch.get("stitched") or {}).get("path") or ""
        if not ch.get("id") or not ch.get("isStitched", True) or not path:
            continue
        cat = category_of.get(ch["id"], OTHER)
        channels.append({
            "external_id": ch["id"],
            "category_ext": cat,
            "name": (ch.get("name") or "").strip() or ch["id"],
            "num": _number(ch.get("number")),
            "url": f"{stitcher}/v2{path}",
            "tvg_id": ch["id"],
            "logo": _logo(ch.get("images")),
            "group_title": names.get(cat, OTHER),
            "catchup_type": "",
            "catchup_source": "",
            "catchup_days": 0,
        })
    if not channels:
        raise PlutoError("Pluto TV started a session but listed no channels")
    if any(c["category_ext"] == OTHER for c in channels):
        categories.append((OTHER, OTHER))
    # Leave out Pluto categories that ended up empty (every channel went to an earlier one).
    used = {c["category_ext"] for c in channels}
    categories = [c for c in categories if c[0] in used]

    info = {
        "pluto_client_id": client_id,
        "pluto_jwt": token,
        "pluto_params": params,
        "pluto_expires": int(time.time()) + lasts,
        "pluto_region": region,
        "playlist_epg_url": GUIDE_URL.format(region=region.lower()) if region.lower() in GUIDE_REGIONS else "",
    }
    return categories, channels, info


def stream_url(channel_url: str, account_info: dict) -> str:
    """The playable URL: the channel's stitcher address plus the current session."""
    info = account_info or {}
    if not info.get("pluto_jwt"):
        return channel_url
    query = info.get("pluto_params", "")
    extra = urlencode({"jwt": info["pluto_jwt"], "masterJWTPassthrough": "true"})
    return f"{channel_url}?{query}&{extra}" if query else f"{channel_url}?{extra}"


def needs_new_session(account_info: dict, now: float | None = None) -> bool:
    expires = (account_info or {}).get("pluto_expires") or 0
    return (expires - (now or time.time())) < RENEW_BEFORE_S


REGION_NAMES = {
    "CA": "Canada", "US": "United States", "GB": "United Kingdom", "MX": "Mexico",
    "BR": "Brazil", "AR": "Argentina", "CL": "Chile", "DE": "Germany", "AT": "Austria",
    "CH": "Switzerland", "ES": "Spain", "FR": "France", "IT": "Italy", "DK": "Denmark",
    "NO": "Norway", "SE": "Sweden", "AU": "Australia",
}


def region_name(code: str) -> str:
    return REGION_NAMES.get(code, code)
