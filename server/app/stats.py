"""Viewing stats: what each TV watched and for how long, and how often a provider was
full. The slot manager collects finished streams in memory; this writes them out every
half minute (and at shutdown), and answers the admin page's questions."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .db import session_scope
from .models import ProviderFullEvent, ViewingSession
from .streams.slots import is_recording, slots

log = logging.getLogger("housetuner.stats")

MIN_SECONDS = 10  # shorter is zapping past a channel, not watching it
KEEP_DAYS = 365
FLUSH_EVERY_S = 30


def flush() -> int:
    """Write finished streams to the database. Returns how many were kept."""
    done, full = slots.drain_stats()
    kept = [x for x in done if x["ended"] - x["started"] >= MIN_SECONDS
            and not is_recording(x["device_id"])]  # nobody was watching
    if not kept and not full:
        return 0
    with session_scope() as s:
        for x in kept:
            s.add(ViewingSession(
                started=x["started"], seconds=int(x["ended"] - x["started"]),
                device_id=x["device_id"], device_name=x["device_name"][:100],
                source_id=x["source_id"], source_name=x["source_name"][:100],
                channel_id=x["channel_id"], channel_name=x["channel_name"][:300],
                catchup=x["catchup"], fallback_from=x["fallback_from"][:100],
                took_over=x["took_over"][:100], ended_reason=x["ended_reason"][:20],
            ))
        for e in full:
            s.add(ProviderFullEvent(at=e["at"], source_id=e["source_id"],
                                    source_name=e["source_name"][:100], device_name=e["device_name"][:100]))
        cutoff = time.time() - KEEP_DAYS * 86400
        s.execute(delete(ViewingSession).where(ViewingSession.started < cutoff))
        s.execute(delete(ProviderFullEvent).where(ProviderFullEvent.at < cutoff))
    return len(kept)


async def run() -> None:
    while True:
        await asyncio.sleep(FLUSH_EVERY_S)
        try:
            await asyncio.to_thread(flush)
        except Exception:  # noqa: BLE001 - stats must never take the server down
            log.exception("Writing viewing stats failed")


def summary(s: Session, days: int, now: float | None = None) -> dict:
    """Totals for the last [days] days, for the admin's Viewing page."""
    now = time.time() if now is None else now
    since = now - days * 86400
    rows = s.scalars(select(ViewingSession).where(ViewingSession.started >= since)).all()

    channels: dict[tuple, dict] = {}
    tvs: dict[str, dict] = {}
    providers: dict[int, dict] = defaultdict(lambda: {"name": "", "seconds": 0, "fallback_in": 0, "takeovers": 0, "full": 0})
    total = 0
    for r in rows:
        total += r.seconds
        c = channels.setdefault(r.channel_id, {"name": r.channel_name, "seconds": 0, "views": 0, "tvs": set()})
        c["seconds"] += r.seconds
        c["views"] += 1
        c["tvs"].add(r.device_name)
        t = tvs.setdefault(r.device_id, {"name": r.device_name, "seconds": 0, "views": 0, "top": defaultdict(int)})
        t["name"] = r.device_name or t["name"]
        t["seconds"] += r.seconds
        t["views"] += 1
        t["top"][r.channel_name] += r.seconds
        p = providers[r.source_id]
        p["name"] = r.source_name or p["name"]
        p["seconds"] += r.seconds
        if r.fallback_from:
            p["fallback_in"] += 1
        if r.took_over:
            p["takeovers"] += 1
    for e in s.scalars(select(ProviderFullEvent).where(ProviderFullEvent.at >= since)).all():
        p = providers[e.source_id]
        p["name"] = p["name"] or e.source_name
        p["full"] += 1

    top_channels = sorted(channels.values(), key=lambda c: -c["seconds"])[:25]
    for c in top_channels:
        c["tvs"] = sorted(c["tvs"])
    tv_list = sorted(tvs.values(), key=lambda t: -t["seconds"])
    for t in tv_list:
        t["top"] = [name for name, _ in sorted(t["top"].items(), key=lambda kv: -kv[1])[:3]]
    recent = s.scalars(select(ViewingSession).order_by(ViewingSession.started.desc()).limit(40)).all()
    first = s.scalar(select(func.min(ViewingSession.started)))
    return {
        "days": days, "total_seconds": total, "sessions": len(rows), "channel_count": len(channels),
        "channels": top_channels, "tvs": tv_list,
        "providers": sorted(providers.values(), key=lambda p: -p["seconds"]),
        "recent": recent, "since_first": first,
    }
