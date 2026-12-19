"""The same channel on another provider: used to fall back when a channel's provider has
no free stream.

Channels are linked automatically when they share a guide channel (epg_id) or a name
once country prefixes and quality tags are dropped ("UK SKY ARTS" = "Sky Arts HD").
Numbered event feeds ("NBA 07", "EVENT 01") never link by name: the same name shows a
different game on each provider. Links set by hand (ChannelLink) add or remove one.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session, selectinload

from .models import ChannelLink, Source, SourceChannel

_BRACKETS = re.compile(r"\(.*?\)|\[.*?\]")
# Country prefixes some providers put in front of every name ("US ABC EAST", "UK | ...").
_PREFIX = re.compile(r"^\s*(us|usa|uk|ca|cdn|ca-fr)(\s*[:|]\s*|\s+)")
_JUNK = re.compile(r"[^a-z0-9+&]+")
_QUALITY = {"hd", "fhd", "uhd", "4k", "sd", "hevc", "h265", "h264", "1080p", "720p", "50fps", "60fps"}


def link_key(name: str) -> str:
    """The name boiled down for matching, or "" when it shouldn't be matched by name."""
    n = _BRACKETS.sub(" ", (name or "").lower())
    if "offline" in n:
        return ""
    n = _PREFIX.sub("", n)
    tokens = [t for t in _JUNK.sub(" ", n).split() if t not in _QUALITY]
    if not tokens or tokens[-1].isdigit():
        return ""  # nothing left, or a numbered feed ("NBA 07:", "EVENT 01")
    key = " ".join(tokens)
    return key[:200] if len(key) >= 3 else ""


def _pair(a: int, b: int) -> tuple[int, int]:
    return (a, b) if a < b else (b, a)


WHY = {0: "linked by hand", 1: "same name and guide", 2: "same name", 3: "same guide"}


def linked(s: Session, ch: SourceChannel, limit: int = 20, *, sources: frozenset[int] | None) -> list[tuple[SourceChannel, str]]:
    """The same channel on other enabled providers, closest match first: linked by hand,
    then same name and guide, same name, same guide. Hidden channels count (a category
    hidden on the TVs still streams fine). [sources]: only on these (what the viewer gets,
    lineup.source_ids_for); None for the admin pages: on any."""
    manual = s.execute(
        select(ChannelLink.a_id, ChannelLink.b_id, ChannelLink.kind).where(
            or_(ChannelLink.a_id == ch.id, ChannelLink.b_id == ch.id)
        )
    ).all()
    added = {b if a == ch.id else a for a, b, kind in manual if kind == "link"}
    removed = {b if a == ch.id else a for a, b, kind in manual if kind == "unlink"}

    conds = []
    if ch.link_key:
        conds.append(SourceChannel.link_key == ch.link_key)
    if ch.epg_id:
        conds.append(SourceChannel.epg_id == ch.epg_id)
    if added:
        conds.append(SourceChannel.id.in_(added))
    if not conds:
        return []
    among = [] if sources is None else [SourceChannel.source_id.in_(sources)]
    rows = s.scalars(
        select(SourceChannel)
        .join(Source, Source.id == SourceChannel.source_id)
        .where(
            Source.enabled,
            SourceChannel.present,
            SourceChannel.source_id != ch.source_id,
            or_(*conds),
            *among,
        )
        .options(selectinload(SourceChannel.source))
        .limit(200)
    ).all()

    ranked = []
    for c in rows:
        if c.id in removed:
            continue
        same_name = bool(ch.link_key) and c.link_key == ch.link_key
        same_guide = bool(ch.epg_id) and c.epg_id == ch.epg_id
        rank = 0 if c.id in added else 1 if same_name and same_guide else 2 if same_name else 3
        # Within a kind of match, the closest name first ("TBS" before "CAR: TBS").
        likeness = SequenceMatcher(None, ch.link_key or ch.name.lower(), c.link_key or c.name.lower()).ratio()
        ranked.append((rank, -round(likeness, 2), c.source.sort, c.position, c))
    ranked.sort(key=lambda r: r[:4])
    return [(r[4], WHY[r[0]]) for r in ranked[:limit]]


def set_link(s: Session, a: int, b: int, kind: str | None) -> None:
    """Link ("link"), unlink ("unlink"), or go back to automatic (None) for two channels."""
    a, b = _pair(a, b)
    s.execute(delete(ChannelLink).where(ChannelLink.a_id == a, ChannelLink.b_id == b))
    if kind is not None:
        s.add(ChannelLink(a_id=a, b_id=b, kind=kind))


def manual_links(s: Session, ch_id: int) -> dict[int, str]:
    """Other channel id -> "link" | "unlink", for links set by hand on this channel."""
    rows = s.execute(
        select(ChannelLink.a_id, ChannelLink.b_id, ChannelLink.kind).where(
            or_(ChannelLink.a_id == ch_id, ChannelLink.b_id == ch_id)
        )
    ).all()
    return {(b if a == ch_id else a): kind for a, b, kind in rows}
