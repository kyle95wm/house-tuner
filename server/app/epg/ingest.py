"""Fetch each source's programme guide (XMLTV), match its channels to the lineup and store
the programmes the lineup can use. Every 12 hours, and on demand from the admin page."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import timedelta

import anyio
import httpx
from sqlalchemy import select

from ..db import bump_lineup_version, session_scope
from ..models import Source, SourceChannel, utcnow
from ..sources.refresh import RefreshError, _client
from ..sources.xtream import normalise_base_url
from ..useragents import user_agent_for
from . import store
from .xmltv import GuideChannel, Programme, name_key, parse

log = logging.getLogger("housetuner.epg")

REFRESH_HOURS = 12
RETRY_MINUTES = 30  # after a failed fetch
CHECK_EVERY_S = 600
MAX_BYTES = 1_500_000_000
KEEP_AHEAD_S = 8 * 86_400
KEEP_PAST_MIN_S = 6 * 3600  # without catch-up, keep a little of the past for the guide
KEEP_PAST_MAX_S = 3 * 86_400  # catch-up goes back 3 days at most (decided 2026-12-10)
# A new guide with under this share of the stored one's programmes is held back once (a
# truncated download, a provider having a bad moment); if the next fetch says the same,
# it's taken. A guide with no programmes at all (an HTML error page served as 200) never is.
SHRINK_KEEP = 0.1
SHRINK_MESSAGE = "kept the previous guide"

_locks: dict[int, asyncio.Lock] = {}


def guide_url(src: dict) -> str:
    """The source's guide: set on the admin page, else the playlist's own (url-tvg), else
    Xtream's xmltv.php. Pluto and Plex sources get their region's guide from i.mjh.nz."""
    if src["epg_url"].strip():
        return src["epg_url"].strip()
    if src["type"] in ("m3u", "pluto", "plex"):
        return (src["account_info"] or {}).get("playlist_epg_url", "") or ""
    return f"{normalise_base_url(src['url'])}/xmltv.php"


def _params(src: dict) -> dict | None:
    if src["type"] == "xtream" and not src["epg_url"].strip():
        return {"username": src["username"], "password": src["password"]}
    return None


async def _download(src: dict, ua: str, url: str, dest) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    async with _client(ua, src["via_vpn"]) as client:
        client.timeout = httpx.Timeout(300.0, connect=15.0)
        try:
            async with client.stream("GET", url, params=_params(src)) as r:
                if r.status_code != 200:
                    raise RefreshError(f"guide download returned HTTP {r.status_code}")
                with open(dest, "wb") as f:
                    # Raw bytes: a gzipped guide stays gzipped on disk (the parser unpacks).
                    async for chunk in r.aiter_raw():
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise RefreshError("guide is over 1.5 GB: not stored")
                        f.write(chunk)
        except httpx.HTTPError as e:
            raise RefreshError(f"could not download the guide: {e.__class__.__name__}") from e
    if size == 0:
        raise RefreshError("guide download was empty")
    return size


def _match(source_id: int, dest, accept_shrink: bool = False) -> tuple[int, int, int, int]:
    """Parse the downloaded guide, choose each lineup channel's guide channel, store the
    programmes. Returns (programmes, channels with a guide, lineup channels, guide channels).
    Raises RefreshError, leaving the stored guide alone, when the new one looks unusable.

    Covers this source's channels (except those pointed by hand at another source's guide)
    and any other source's channels pointed by hand at this guide."""
    with session_scope() as s:
        rows = s.execute(
            select(SourceChannel.id, SourceChannel.name, SourceChannel.tvg_id, SourceChannel.epg_override, SourceChannel.catchup_days)
            .where(
                SourceChannel.source_id == source_id, SourceChannel.present.is_(True),
                (SourceChannel.epg_override_source_id.is_(None)) | (SourceChannel.epg_override_source_id == source_id)
                | (SourceChannel.epg_override == ""),
            )
        ).all()
        borrowed = s.execute(
            select(SourceChannel.id, SourceChannel.epg_override, SourceChannel.catchup_days)
            .where(
                SourceChannel.source_id != source_id, SourceChannel.epg_override_source_id == source_id,
                SourceChannel.epg_override != "",
            )
        ).all()
    guide_ids: set[str] = set()
    guide_names: dict[str, list[str]] = {}
    by_name: dict[str, str] = {}
    chosen: dict[int, str] = {}
    past_s: dict[str, int] = {}
    in_file = 0  # programmes in the file, on any channel

    def keep(gid: str, catchup_days: int | None) -> None:
        past_s[gid] = min(KEEP_PAST_MAX_S, max(past_s.get(gid, KEEP_PAST_MIN_S), (catchup_days or 0) * 86_400))

    def resolve() -> None:
        for cid, name, tvg, override, catchup_days in rows:
            gid = override.strip()
            if not gid and tvg and (tvg in guide_ids or not guide_ids):
                gid = tvg
            if not gid:
                gid = by_name.get(name_key(name), "")
            chosen[cid] = gid
            if gid:
                keep(gid, catchup_days)
        for cid, override, catchup_days in borrowed:
            chosen[cid] = override.strip()
            keep(chosen[cid], catchup_days)

    now = int(time.time())

    # Two passes: the channels first, since guides don't always list every <channel>
    # before the first <programme>, then the programmes of the channels the lineup uses.
    def count_only(_gid: str) -> bool:
        nonlocal in_file
        in_file += 1
        return False

    with open(dest, "rb") as f:
        for item in parse(f, count_only):
            if isinstance(item, GuideChannel):
                guide_ids.add(item.id)
                guide_names[item.id] = item.names
                for n in item.names:
                    by_name.setdefault(name_key(n), item.id)
    resolve()

    def programmes():
        with open(dest, "rb") as f:
            for item in parse(f, lambda gid: gid in past_s):
                if isinstance(item, Programme):
                    if item.stop > now - past_s[item.channel] and item.start < now + KEEP_AHEAD_S:
                        yield item

    def channel_list():
        for gid, names in guide_names.items():
            yield gid, (names[0] if names else gid), " | ".join(names)

    before = store.stats(source_id)[0]

    def check(count: int) -> None:
        # Before the new file replaces the old, and before any channel's guide id changes.
        if in_file == 0:
            raise RefreshError("guide had no usable programmes; kept the previous one")
        if before and count < before * SHRINK_KEEP and not accept_shrink:
            raise RefreshError(f"guide had only {count:,} programmes for this lineup (was {before:,}); "
                               f"{SHRINK_MESSAGE}. Refresh it again to accept it.")

    count = store.build(source_id, programmes(), channel_list, check)
    with_guide = {gid for gid in chosen.values() if gid} & set(_channels_with_programmes(source_id))
    own = {r[0] for r in rows}
    with session_scope() as s:
        for row in s.scalars(select(SourceChannel).where(
            (SourceChannel.source_id == source_id) | SourceChannel.id.in_([r[0] for r in borrowed])
        )):
            if row.source_id == source_id and row.epg_override and row.epg_override_source_id not in (None, source_id):
                continue  # pointed at another source's guide: that source's fetch sets it
            gid = chosen.get(row.id, "")
            gid = gid if gid in with_guide else ""
            where = None if row.id in own else source_id
            if row.epg_id != gid or row.epg_source_id != where:
                row.epg_id = gid
                row.epg_source_id = where
        bump_lineup_version(s)
    matched = sum(1 for cid, g in chosen.items() if cid in own and g in with_guide)
    return count, matched, len(own), len(guide_ids)


def _channels_with_programmes(source_id: int) -> list[str]:
    import sqlite3
    db = sqlite3.connect(f"file:{store.guide_path(source_id)}?mode=ro", uri=True)
    try:
        return [r[0] for r in db.execute("SELECT DISTINCT channel FROM p")]
    finally:
        db.close()


def _mark(source_id: int, ok: bool | None, message: str) -> None:
    with session_scope() as s:
        src = s.get(Source, source_id)
        if src is not None:
            src.epg_refreshed_at = utcnow()
            src.epg_ok = ok
            src.epg_message = message


async def refresh_guide(source_id: int) -> tuple[bool, str]:
    """Fetch and store one source's guide. Returns (ok, message); never raises for provider errors."""
    lock = _locks.setdefault(source_id, asyncio.Lock())
    async with lock:
        with session_scope() as s:
            src = s.get(Source, source_id)
            if src is None:
                return False, "source not found"
            ua = user_agent_for(s, src)
            # The last fetch was held back for being much smaller: this one may replace it.
            accept_shrink = src.epg_ok is False and SHRINK_MESSAGE in (src.epg_message or "")
            snap = {
                "type": src.type, "url": src.url, "username": src.username, "password": src.password,
                "epg_url": src.epg_url or "", "account_info": dict(src.account_info or {}), "via_vpn": src.vpn,
            }
        url = guide_url(snap)
        if not url:
            msg = "no guide: this playlist doesn't name one (add a guide URL to the source)"
            await anyio.to_thread.run_sync(_mark, source_id, None, msg)
            return False, msg
        path = store.guide_path(source_id)
        dest = path.with_name(f"{path.stem}.{uuid.uuid4().hex[:8]}.download")
        started = time.monotonic()
        try:
            size = await _download(snap, ua, url, dest)
            count, matched, total, guide_channels = await anyio.to_thread.run_sync(_match, source_id, dest, accept_shrink)
        except RefreshError as e:
            log.warning("guide for source %s failed: %s", source_id, e)
            await anyio.to_thread.run_sync(_mark, source_id, False, str(e))
            return False, str(e)
        except Exception as e:  # a broken file shouldn't take the scheduler down
            log.exception("guide for source %s failed", source_id)
            await anyio.to_thread.run_sync(_mark, source_id, False, f"couldn't read the guide ({e.__class__.__name__})")
            return False, "couldn't read the guide"
        finally:
            dest.unlink(missing_ok=True)
        msg = f"{count:,} programmes for {matched:,} of {total:,} channels"
        await anyio.to_thread.run_sync(_mark, source_id, True, msg)
        log.info("guide for source %s: %s (%.1f MB, %d guide channels, %.0f s)",
                 source_id, msg, size / 1e6, guide_channels, time.monotonic() - started)
        return True, msg


def _due() -> list[int]:
    now = utcnow()
    with session_scope() as s:
        due = []
        for src in s.scalars(select(Source).where(Source.enabled.is_(True))):
            if src.last_refresh_ok is None:
                continue  # wait for its channels first
            last = src.epg_refreshed_at
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=now.tzinfo)
            wait = timedelta(minutes=RETRY_MINUTES) if src.epg_ok is False else timedelta(hours=REFRESH_HOURS)
            if last is None or now - last >= wait:
                due.append(src.id)
        return due


async def scheduler() -> None:
    """Background task: refresh any guide over 12 hours old."""
    await asyncio.sleep(20)  # let start-up settle
    while True:
        try:
            for source_id in await anyio.to_thread.run_sync(_due):
                await refresh_guide(source_id)
        except Exception:
            log.exception("guide scheduler error")
        await asyncio.sleep(CHECK_EVERY_S)
