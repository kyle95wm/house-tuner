"""Plex: free live channels, no account.

Plex gives any visitor an anonymous token, and every stream URL must carry it. As with
Pluto, channels keep their stream address without it, and the token lives in the
source's account_info; live_url() joins the two when a TV asks for a channel. Asking for
a token makes a new anonymous Plex user, so the source keeps its token and only asks for
another when Plex refuses the one it has.

Plex picks the lineup from where the request comes from: from the house that's Canada;
a source routed through the VPN (in proxy mode) gets the lineup of the VPN's country.
"""

from __future__ import annotations

import re
import uuid
from urllib.parse import urlencode

import httpx

TOKEN_URL = "https://clients.plex.tv/api/v2/users/anonymous"
EPG_BASE = "https://epg.provider.plex.tv"
CHANNELS_URL = f"{EPG_BASE}/lineups/plex/channels"
# Guides for each Plex region, keyed by Plex's channel id (our tvg-id). all.xml covers every
# region, for a lineup from a country that has no guide of its own.
GUIDE_URL = "https://i.mjh.nz/Plex/{region}.xml.gz"
GUIDE_REGIONS = {"au", "ca", "es", "fr", "gb", "mx", "nz", "us"}
OTHER = "Other"
# The headers Plex's own web player sends; the token request is refused without a version.
PRODUCT = "Plex Web"
VERSION = "4.145.0"


class PlexError(Exception):
    pass


class _Refused(Exception):
    """Plex refused the token (expired or withdrawn): get a new one and try again."""


def _headers(client_id: str, token: str = "") -> dict[str, str]:
    h = {
        "Accept": "application/json",
        "X-Plex-Product": PRODUCT,
        "X-Plex-Version": VERSION,
        "X-Plex-Client-Identifier": client_id,
    }
    if token:
        h["X-Plex-Token"] = token
    return h


async def _request(client: httpx.AsyncClient, method: str, url: str, what: str, **kw):
    try:
        r = await client.request(method, url, **kw)
    except httpx.HTTPError as e:
        raise PlexError(f"could not reach Plex ({what}): {e.__class__.__name__}") from e
    if r.status_code in (401, 403):
        raise _Refused()
    if r.status_code not in (200, 201):
        raise PlexError(f"Plex {what} returned HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError as e:
        raise PlexError(f"Plex {what} returned something that isn't JSON") from e


async def _new_token(client: httpx.AsyncClient, client_id: str) -> str:
    try:
        j = await _request(client, "POST", TOKEN_URL, "token request", headers=_headers(client_id))
    except _Refused as e:
        raise PlexError("Plex refused to give out a token") from e
    token = j.get("authToken") if isinstance(j, dict) else None
    if not token:
        raise PlexError("Plex didn't give out a token (unexpected answer)")
    return token


async def _genre_names(client: httpx.AsyncClient, headers: dict) -> dict[str, str]:
    """Plex's genre names by key, from the provider description. Not essential: without
    them every channel goes in "Other"."""
    try:
        j = await _request(client, "GET", f"{EPG_BASE}/", "genre list", headers=headers)
    except (PlexError, _Refused):
        return {}
    names: dict[str, str] = {}
    for feature in ((j or {}).get("MediaProvider") or {}).get("Feature") or []:
        if not isinstance(feature, dict):
            continue
        for g in feature.get("GridChannelFilter") or []:
            if isinstance(g, dict) and g.get("genreRatingKey") and (g.get("title") or "").strip():
                names[g["genreRatingKey"]] = g["title"].strip()
    return names


def _region(title: str) -> str:
    """"Plex Channels in CA" -> "CA"."""
    m = re.search(r"\bin ([A-Z]{2})\s*$", title or "")
    return m.group(1) if m else ""


def _part_key(ch: dict) -> str:
    for media in ch.get("Media") or []:
        if not isinstance(media, dict) or media.get("drm"):
            continue  # protected channels can't be played or relayed
        for part in media.get("Part") or []:
            if isinstance(part, dict) and part.get("key"):
                return part["key"]
    return ""


async def fetch(client: httpx.AsyncClient, account_info: dict | None = None) -> tuple[list, list, dict]:
    """Read the lineup, reusing the source's token. Returns (categories, channels,
    account_info) in the shape refresh._store expects."""
    info = account_info or {}
    client_id = info.get("plex_client_id") or str(uuid.uuid4())
    token = info.get("plex_token") or ""
    for attempt in range(2):
        if not token:
            token = await _new_token(client, client_id)
        try:
            lineup = await _request(client, "GET", CHANNELS_URL, "channel list",
                                    headers=_headers(client_id, token))
            break
        except _Refused:
            if attempt:
                raise PlexError("Plex refused a new token for the channel list") from None
            token = ""  # the stored one was withdrawn: get another
    container = (lineup or {}).get("MediaContainer") if isinstance(lineup, dict) else None
    if not isinstance(container, dict):
        raise PlexError("Plex's channel list wasn't in the expected form")
    region = _region(container.get("title") or "")
    names = await _genre_names(client, _headers(client_id, token))

    channels: list[dict] = []
    for ch in container.get("Channel") or []:
        if not isinstance(ch, dict) or not ch.get("id") or ch.get("hidden"):
            continue
        key = _part_key(ch)
        if not key:
            continue
        genre = next((g for g in ch.get("genreRatingKeys") or [] if g in names), OTHER)
        channels.append({
            "external_id": ch["id"],
            "category_ext": genre,
            "name": (ch.get("title") or "").strip() or ch["id"],
            "num": 0,  # Plex has no channel numbers (every one is "000")
            "url": EPG_BASE + key if key.startswith("/") else key,
            "tvg_id": ch["id"],
            "logo": ch.get("thumb") or "",
            "group_title": names.get(genre, OTHER),
            "catchup_type": "",
            "catchup_source": "",
            "catchup_days": 0,
        })
    if not channels:
        raise PlexError("Plex listed no channels it can play")
    # Categories in the order Plex shows them, leaving out ones with no channels here.
    used = {c["category_ext"] for c in channels}
    categories = [(k, n) for k, n in names.items() if k in used]
    if OTHER in used:
        categories.append((OTHER, OTHER))

    guide = region.lower() if region.lower() in GUIDE_REGIONS else "all"
    new_info = {
        "plex_client_id": client_id,
        "plex_token": token,
        "plex_region": region,
        "playlist_epg_url": GUIDE_URL.format(region=guide),
    }
    return categories, channels, new_info


def stream_url(channel_url: str, account_info: dict) -> str:
    """The playable URL: the channel's address plus the source's token."""
    token = (account_info or {}).get("plex_token")
    if not token:
        return channel_url
    sep = "&" if "?" in channel_url else "?"
    return f"{channel_url}{sep}{urlencode({'X-Plex-Token': token})}"
