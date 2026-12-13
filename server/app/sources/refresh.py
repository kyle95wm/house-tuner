"""Pull each source's channel list into source_channels, on schedule or on demand."""

from __future__ import annotations

import asyncio
import logging
import ssl
from dataclasses import dataclass
from datetime import timedelta

import anyio
import httpx
from sqlalchemy import select, update

from ..config import get_settings
from ..db import bump_lineup_version, session_scope
from ..links import link_key
from ..models import Source, SourceCategory, SourceChannel, utcnow
from ..tls import tls_paths
from ..useragents import user_agent_for
from . import plex, pluto
from .m3u import parse_m3u
from .xtream import XtreamClient, XtreamError

log = logging.getLogger("housetuner.refresh")

# Tests swap this for an httpx.ASGITransport pointed at the fake provider.
http_transport: httpx.AsyncBaseTransport | None = None

_locks: dict[int, asyncio.Lock] = {}
CHECK_EVERY_S = 300
# A refresh that would shrink a source of at least SHRINK_MIN_CHANNELS channels to less
# than SHRINK_KEEP of them is held back once: a provider having a bad moment (a half-empty
# list, an expired account answering with a token list) shouldn't empty the TVs. If the
# next refresh says the same, the smaller list is real and is taken.
SHRINK_MIN_CHANNELS = 20
SHRINK_KEEP = 0.2
SHRINK_MESSAGE = "kept the previous channels"


@dataclass
class Fetched:
    categories: list[tuple[str, str]]  # (external_id, name), provider order
    channels: list[dict]  # includes "category_ext": the category's external_id
    account_info: dict


class RefreshError(Exception):
    pass


def _ssl_context() -> ssl.SSLContext:
    """Normal certificate checks, plus our own server certificate, so a source can
    point at a playlist hosted on this server (e.g. /files/test.m3u)."""
    ctx = ssl.create_default_context()
    _key, cert = tls_paths(get_settings().data_dir)
    if cert.exists():
        ctx.load_verify_locations(cafile=str(cert))
    return ctx


def vpn_proxy(slot: int = 1) -> str:
    """gluetun's proxy for VPN [slot] (1 or 2), for sources routed through it. Fails
    closed: never the ISP."""
    settings = get_settings()
    proxy = (settings.vpn2_proxy if slot == 2 else settings.vpn_proxy).strip()
    if not proxy:
        if slot == 2:
            raise RefreshError("this source is set to go through the second VPN, but it isn't set up (see VPN2_PROXY in .env)")
        raise RefreshError("this source is set to go through the VPN, but no VPN is set up (see VPN_PROXY in .env)")
    return proxy


def _client(user_agent: str, via_vpn: int = 0) -> httpx.AsyncClient:
    """[via_vpn]: 0 direct, else the VPN slot (True counts as the main VPN)."""
    return httpx.AsyncClient(
        transport=http_transport,
        proxy=vpn_proxy(int(via_vpn)) if via_vpn else None,
        verify=_ssl_context(),
        headers={"User-Agent": user_agent},
        timeout=httpx.Timeout(60.0, connect=10.0),
        follow_redirects=True,
    )


async def _fetch_m3u(src: dict, ua: str) -> Fetched:
    async with _client(ua, src.get("via_vpn", False)) as client:
        try:
            r = await client.get(src["url"])
        except httpx.HTTPError as e:
            raise RefreshError(f"could not download playlist: {e.__class__.__name__}") from e
    if r.status_code != 200:
        raise RefreshError(f"playlist download returned HTTP {r.status_code}")
    playlist = parse_m3u(r.text)
    if not playlist.entries:
        raise RefreshError("playlist downloaded but contains no channels")
    categories: list[tuple[str, str]] = []
    seen_groups: set[str] = set()
    for e in playlist.entries:
        group = e.group or "Uncategorised"
        if group not in seen_groups:
            seen_groups.add(group)
            categories.append((group, group))
    channels = [
        {
            "external_id": e.external_id,
            "category_ext": e.group or "Uncategorised",
            "name": e.name,
            "num": e.chno,
            "url": e.url,
            "tvg_id": e.tvg_id,
            "logo": e.logo,
            "group_title": e.group,
            "catchup_type": e.catchup_type,
            "catchup_source": e.catchup_source,
            "catchup_days": e.catchup_days,
            # Not stored: the URL-based id earlier versions gave this channel (see _store).
            "legacy_id": e.legacy_id,
        }
        for e in playlist.entries
    ]
    return Fetched(categories, channels, {"playlist_epg_url": playlist.epg_url})


async def _fetch_pluto(src: dict, ua: str) -> Fetched:
    async with _client(ua, src.get("via_vpn", False)) as client:
        try:
            categories, channels, info = await pluto.fetch(
                client, (src.get("account_info") or {}).get("pluto_client_id", ""))
        except pluto.PlutoError as e:
            raise RefreshError(str(e)) from e
    return Fetched(categories, channels, info)


async def _fetch_plex(src: dict, ua: str) -> Fetched:
    async with _client(ua, src.get("via_vpn", False)) as client:
        try:
            categories, channels, info = await plex.fetch(client, src.get("account_info"))
        except plex.PlexError as e:
            raise RefreshError(str(e)) from e
    return Fetched(categories, channels, info)


async def _fetch_xtream(src: dict, ua: str) -> Fetched:
    async with _client(ua, src.get("via_vpn", False)) as client:
        xc = XtreamClient(src["url"], src["username"], src["password"], client)
        try:
            info = await xc.account_info()
            categories = await xc.live_categories()
            live = await xc.live_channels()
        except XtreamError as e:
            raise RefreshError(str(e)) from e
    if not live:
        # Expired or suspended accounts often still answer, with an empty list. Taking it
        # would mark every channel gone; keep them until the provider lists some again.
        raise RefreshError("provider listed no channels (account expired?)")
    names = dict(categories)
    if any(c.category_id not in names for c in live):
        categories.append(("", "Uncategorised"))
        names[""] = "Uncategorised"
    channels = [
        {
            "external_id": c.stream_id,
            "category_ext": c.category_id if c.category_id in names else "",
            "name": c.name,
            "num": c.num,
            "url": "",
            "tvg_id": c.epg_channel_id,
            "logo": c.logo,
            "group_title": names.get(c.category_id, ""),
            "catchup_type": "xtream" if c.tv_archive else "",
            "catchup_source": "",
            "catchup_days": c.tv_archive_days,
        }
        for c in live
    ]
    return Fetched(categories, channels, info)


def _assign_numbers(channels: list[dict]) -> None:
    """Make channel numbers unique within the source (number = num, or position + 1 when
    num is 0; see SourceChannel.number). A playlist can give two entries the same
    tvg-chno, or number some entries and not others so a numbered one lands on an
    unnumbered one's position. The first holder of a number keeps it, provider numbers
    before positions; the others move to the next free number."""
    taken: set[int] = set()
    clashes: list[dict] = []
    for ch in channels:
        if ch["num"] > 0:
            if ch["num"] in taken:
                clashes.append(ch)
            else:
                taken.add(ch["num"])
    for ch in channels:
        if ch["num"] <= 0:
            if ch["position"] + 1 in taken:
                clashes.append(ch)
            else:
                taken.add(ch["position"] + 1)
    clashes.sort(key=lambda c: c["position"])
    for ch in clashes:
        n = max(ch["num"], ch["position"] + 1)
        while n in taken:
            n += 1
        taken.add(n)
        ch["num"] = n


def _store(source_id: int, fetched: Fetched) -> int:
    now = utcnow()
    with session_scope() as s:
        src = s.get(Source, source_id)

        # Channels with a new identity: the first of each external_id, in provider order.
        incoming: list[dict] = []
        seen: set[str] = set()
        for position, ch in enumerate(fetched.channels):
            if ch["external_id"] in seen:
                continue  # providers occasionally list a stream twice
            seen.add(ch["external_id"])
            incoming.append({**ch, "position": position})

        existing = {
            sc.external_id: sc
            for sc in s.scalars(select(SourceChannel).where(SourceChannel.source_id == source_id))
        }
        was_present = sum(1 for sc in existing.values() if sc.present)
        if was_present >= SHRINK_MIN_CHANNELS and len(incoming) < was_present * SHRINK_KEEP:
            held_last_time = src.last_refresh_ok is False and SHRINK_MESSAGE in (src.last_refresh_message or "")
            if not held_last_time:
                raise RefreshError(
                    f"provider listed only {len(incoming)} channels (was {was_present}); {SHRINK_MESSAGE}. "
                    "Refresh again to accept the smaller list."
                )

        # Categories: keep the admin's include/exclude choice across refreshes.
        cats = {
            c.external_id: c
            for c in s.scalars(select(SourceCategory).where(SourceCategory.source_id == source_id))
        }
        first_refresh = not cats
        s.execute(
            update(SourceCategory).where(SourceCategory.source_id == source_id).values(present=False)
        )
        for i, (ext, name) in enumerate(fetched.categories):
            cat = cats.get(ext)
            if cat is None:
                # On the first refresh everything is included; later additions follow the setting.
                cat = SourceCategory(
                    source_id=source_id,
                    external_id=ext,
                    excluded=False if first_refresh else src.new_categories_excluded,
                )
                s.add(cat)
                cats[ext] = cat
            cat.name = name
            cat.sort = i
            cat.present = True
        s.flush()

        # M3U channels used to be known by a hash of their URL; now by tvg-id and name
        # where there is one, so rotating stream tokens don't make new channels. A channel
        # stored under its old id (or one whose URL changed: same tvg-id and name, no longer
        # listed) is re-keyed in place, keeping its database id and so its favourites.
        if src.type == "m3u":
            claimed = {ch["external_id"] for ch in incoming} | {ch.get("legacy_id") for ch in incoming}
            vanished: dict[tuple[str, str], list[SourceChannel]] = {}
            for ext, sc in existing.items():
                if ext not in claimed:
                    vanished.setdefault((sc.tvg_id, sc.name), []).append(sc)
            for ch in incoming:
                if ch["external_id"] in existing:
                    continue
                row = existing.get(ch.get("legacy_id") or "")
                if row is None or row.external_id in seen:
                    # Same tvg-id and name, as long as that pair is unambiguous.
                    candidates = vanished.get((ch["tvg_id"], ch["name"]))
                    row = candidates[0] if candidates and len(candidates) == 1 else None
                    if row is None:
                        continue
                    del vanished[(ch["tvg_id"], ch["name"])]
                del existing[row.external_id]
                row.external_id = ch["external_id"]
                existing[row.external_id] = row
            s.flush()

        _assign_numbers(incoming)
        s.execute(
            update(SourceChannel).where(SourceChannel.source_id == source_id).values(present=False)
        )
        for ch in incoming:
            row = existing.get(ch["external_id"])
            if row is None:
                row = SourceChannel(source_id=source_id, external_id=ch["external_id"])
                s.add(row)
            cat = cats.get(ch["category_ext"])
            row.category_id = cat.id if cat else None
            for k, v in ch.items():
                if k not in ("category_ext", "legacy_id"):
                    setattr(row, k, v)
            row.link_key = link_key(row.name)
            row.present = True
            row.last_seen_at = now

        src.account_info = {**(src.account_info or {}), **fetched.account_info}
        src.last_refresh_at = now
        src.last_refresh_ok = True
        src.last_refresh_message = f"{len(seen)} channels in {len(fetched.categories)} categories"
        info = fetched.account_info
        if region := info.get("pluto_region") or info.get("plex_region"):
            src.last_refresh_message += f" ({pluto.region_name(region)} lineup)"
        bump_lineup_version(s)
        return len(seen)


def _mark_failed(source_id: int, message: str) -> None:
    with session_scope() as s:
        src = s.get(Source, source_id)
        if src is not None:
            src.last_refresh_at = utcnow()
            src.last_refresh_ok = False
            src.last_refresh_message = message


async def refresh_source(source_id: int) -> tuple[bool, str]:
    """Refresh one source. Returns (ok, message). Never raises for provider errors."""
    lock = _locks.setdefault(source_id, asyncio.Lock())
    async with lock:
        with session_scope() as s:
            src = s.get(Source, source_id)
            if src is None:
                return False, "source not found"
            ua = user_agent_for(s, src)
            snapshot = {
                "type": src.type,
                "url": src.url,
                "username": src.username,
                "password": src.password,
                "via_vpn": src.vpn,
                "account_info": dict(src.account_info or {}),
            }
        try:
            if snapshot["type"] == "xtream":
                fetched = await _fetch_xtream(snapshot, ua)
            elif snapshot["type"] == "pluto":
                fetched = await _fetch_pluto(snapshot, ua)
            elif snapshot["type"] == "plex":
                fetched = await _fetch_plex(snapshot, ua)
            else:
                fetched = await _fetch_m3u(snapshot, ua)
            count = await anyio.to_thread.run_sync(_store, source_id, fetched)
        except RefreshError as e:
            log.warning("refresh of source %s failed: %s", source_id, e)
            await anyio.to_thread.run_sync(_mark_failed, source_id, str(e))
            return False, str(e)
        except Exception as e:
            # A reply shaped like nothing we expected: report it on the source rather than
            # failing the admin page's request (or the scheduler) with a traceback.
            log.exception("refresh of source %s failed", source_id)
            message = f"unexpected reply ({e.__class__.__name__})"
            await anyio.to_thread.run_sync(_mark_failed, source_id, message)
            return False, message
        log.info("refreshed source %s: %s channels", source_id, count)
        return True, f"{count} channels"


def _due_source_ids() -> list[int]:
    now = utcnow()
    with session_scope() as s:
        due = []
        for src in s.scalars(select(Source).where(Source.enabled.is_(True))):
            last = src.last_refresh_at
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=now.tzinfo)  # SQLite drops tzinfo
            if last is None or now - last >= timedelta(hours=max(1, src.refresh_hours)):
                due.append(src.id)
            elif src.type == "pluto" and pluto.needs_new_session(src.account_info, now.timestamp()):
                # Pluto's session runs out after ~8 hours; streams need a live one.
                due.append(src.id)
        return due


async def scheduler() -> None:
    """Background task: refresh any enabled source whose refresh interval has passed."""
    while True:
        try:
            due = await anyio.to_thread.run_sync(_due_source_ids)
        except Exception:  # keep the loop alive whatever happens
            log.exception("source refresh scheduler error")
            due = []
        for source_id in due:
            # One source failing must not stop the ones after it.
            try:
                await refresh_source(source_id)
            except Exception:
                log.exception("source refresh scheduler error (source %s)", source_id)
        await asyncio.sleep(CHECK_EVERY_S)
