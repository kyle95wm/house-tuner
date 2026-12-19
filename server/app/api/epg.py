"""Programme guide for the TVs: now/next, a time window for the grid, and title search."""
from __future__ import annotations

import re
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..auth import current_device
from ..db import get_session
from ..epg import store
from ..lineup import visible_channels_stmt
from ..models import Device, SourceChannel

router = APIRouter(prefix="/api/v1/epg", tags=["epg"], dependencies=[Depends(current_device)])

MAX_CHANNELS = 500
MAX_GRID_CHANNELS = 150
MAX_GRID_S = 26 * 3600


def _ids(raw: str, limit: int) -> list[int]:
    try:
        ids = [int(x) for x in raw.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(400, {"reason": "bad_channels"}) from None
    if len(ids) > limit:
        raise HTTPException(400, {"reason": "too_many_channels", "max": limit})
    return ids


def _guide_channels(s: Session, ids: list[int], user_id: int | None) -> dict[int, list[tuple[int, str]]]:
    """[user_id]'s visible channels among [ids] that have a guide, as {source_id: [(channel id, guide id)]}."""
    out: dict[int, list[tuple[int, str]]] = {}
    if not ids:
        return out
    for c in s.scalars(visible_channels_stmt(user_id).where(SourceChannel.id.in_(ids), SourceChannel.epg_id != "")):
        out.setdefault(c.guide_source_id, []).append((c.id, c.epg_id))
    return out


@router.get("/now-next")
def now_next(channels: str = Query(...), device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    """What's on now and next on each channel (channels without a guide are left out)."""
    now = int(time.time())
    result: dict[str, list[dict]] = {}
    for source_id, pairs in _guide_channels(s, _ids(channels, MAX_CHANNELS), device.user_id).items():
        found = store.now_next(source_id, sorted({g for _, g in pairs}), now)
        for cid, gid in pairs:
            progs = found.get(gid) or []
            if progs:
                result[str(cid)] = [p.as_json() for p in progs]
    return {"now": now, "channels": result}


@router.get("/grid")
def grid(
    channels: str = Query(...),
    start: int | None = None,
    end: int | None = None,
    device: Device = Depends(current_device),
    s: Session = Depends(get_session),
) -> dict:
    """Programmes overlapping [start, end) (epoch seconds; default the next 3 hours)."""
    now = int(time.time())
    start = start if start is not None else now - now % 1800
    end = end if end is not None else start + 3 * 3600
    if end <= start or end - start > MAX_GRID_S:
        raise HTTPException(400, {"reason": "bad_window", "max_s": MAX_GRID_S})
    result: dict[str, list[dict]] = {}
    for source_id, pairs in _guide_channels(s, _ids(channels, MAX_GRID_CHANNELS), device.user_id).items():
        found = store.window(source_id, sorted({g for _, g in pairs}), start, end)
        for cid, gid in pairs:
            result[str(cid)] = [p.as_json() for p in found.get(gid) or []]
    return {"now": now, "start": start, "end": end, "channels": result}


def relevance(title: str, words: list[str]) -> int:
    """0: the title is the query; 1: every word matches whole words; 2: only parts of words."""
    t = title.lower()
    if t == " ".join(words) or t == "the " + " ".join(words):
        return 0
    tokens = set(re.findall(r"\w+", t))
    return 1 if all(w in tokens for w in words) else 2


@router.get("/search")
def search(q: str = Query(..., min_length=2, max_length=100), limit: int = 40,
           device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    """Programmes whose title has every word of [q]: on now, then the next two days (soonest
    first), then past ones that can still be watched (catch-up, most recent first). Each
    comes once, on the lowest-numbered visible channel showing it (for past ones, that
    keeps it)."""
    now = int(time.time())
    words = q.lower().split()[:6]
    limit = max(1, min(limit, 100))
    by_source: dict[int, dict[str, SourceChannel]] = {}
    archive: dict[int, dict[str, SourceChannel]] = {}  # channels keeping past programmes
    for c in s.scalars(visible_channels_stmt(device.user_id).where(SourceChannel.epg_id != "")):
        for pick, ok in ((by_source, True), (archive, c.catchup_days > 0)):
            best = pick.setdefault(c.guide_source_id, {})
            if ok and (c.epg_id not in best or c.number < best[c.epg_id].number):
                best[c.epg_id] = c
    results = []
    for source_id, chans in by_source.items():
        for p in store.search(source_id, words, set(chans), now, now + 2 * 86_400, limit):
            results.append({"channel_id": chans[p.channel].id, **p.as_json()})
    # On now first, then soonest; within each, the best matches first.
    results.sort(key=lambda r: (r["start"] > now, relevance(r["title"], words), r["start"]))
    past = []
    for source_id, chans in archive.items():
        if not chans:
            continue
        for p in store.search(source_id, words, set(chans), now - 3 * 86_400, now, limit, newest_first=True):
            c = chans[p.channel]
            if p.stop <= now and p.start >= now - c.catchup_days * 86_400:
                past.append({"channel_id": c.id, "catchup": True, **p.as_json()})
    past.sort(key=lambda r: (relevance(r["title"], words), -r["start"]))
    # Guides sometimes list a programme twice: once per channel and start is enough.
    seen: set[tuple[int, int]] = set()
    out = []
    for r in results[:limit] + past[: max(10, limit // 2)]:
        if (r["channel_id"], r["start"]) not in seen:
            seen.add((r["channel_id"], r["start"]))
            out.append(r)
    return {"now": now, "results": out}
