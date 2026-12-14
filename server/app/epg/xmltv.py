"""Streaming XMLTV parser. Provider guides run to hundreds of MB unpacked, so elements
are read one at a time and dropped as soon as they're handled."""
from __future__ import annotations

import gzip
import logging
import re
from html.entities import name2codepoint
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import BinaryIO

from lxml import etree

log = logging.getLogger("housetuner.epg")


@dataclass
class GuideChannel:
    id: str
    names: list[str] = field(default_factory=list)


@dataclass
class Programme:
    channel: str
    start: int  # epoch seconds
    stop: int
    title: str
    subtitle: str = ""
    description: str = ""
    category: str = ""
    episode: str = ""
    icon: str = ""


_TIME = re.compile(
    r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})?\s*"
    r"(?:([+-])(\d{2}):?(\d{2})?|([A-Za-z]{1,5})\b)?"
)
# Offsets in hours for the zone names guides use instead of +HHMM ("Z", "EST").
_ZONES = {
    "Z": 0, "UTC": 0, "GMT": 0, "UT": 0, "WET": 0,
    "EST": -5, "EDT": -4, "CST": -6, "CDT": -5, "MST": -7, "MDT": -6, "PST": -8, "PDT": -7,
    "AST": -4, "ADT": -3, "NST": -3.5, "NDT": -2.5, "AKST": -9, "AKDT": -8, "HST": -10,
    "BST": 1, "WEST": 1, "CET": 1, "CEST": 2, "MET": 1, "MEST": 2, "EET": 2, "EEST": 3, "MSK": 3,
    "JST": 9, "KST": 9, "AEST": 10, "AEDT": 11, "ACST": 9.5, "ACDT": 10.5, "AWST": 8,
    "NZST": 12, "NZDT": 13,
}
_warned_zones: set[str] = set()


def parse_time(value: str) -> int | None:
    """XMLTV time ('20261209230000 +0000', '+05', 'Z' or a zone name such as 'EST'; with
    no offset, UTC) as epoch seconds."""
    m = _TIME.match(value.strip())
    if not m:
        return None
    y, mo, d, h, mi, s, sign, oh, om, zone = m.groups()
    try:
        t = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s or 0), tzinfo=timezone.utc)
    except ValueError:
        return None
    if sign:
        off = timedelta(hours=int(oh), minutes=int(om or 0))
        t = t - off if sign == "+" else t + off
    elif zone:
        hours = _ZONES.get(zone.upper())
        if hours is None:
            # Read as UTC, but say so once: the guide's times may be out by hours.
            if zone.upper() not in _warned_zones:
                _warned_zones.add(zone.upper())
                log.warning("guide time zone %r not recognised; reading it as UTC", zone)
        else:
            t -= timedelta(hours=hours)
    return int(t.timestamp())


def episode_label(nums: list[tuple[str, str]]) -> str:
    """'S2 E5' from xmltv_ns ('1.4.0/1', zero-based), else the on-screen form."""
    for system, text in nums:
        if system == "xmltv_ns":
            parts = text.split(".")
            def first(p: str) -> int | None:
                p = p.split("/")[0].strip()
                return int(p) + 1 if p.isdigit() else None
            season = first(parts[0]) if parts else None
            ep = first(parts[1]) if len(parts) > 1 else None
            if season and ep:
                return f"S{season} E{ep}"
            if ep:
                return f"E{ep}"
    for system, text in nums:
        if system in ("onscreen", "") and text.strip():
            return text.strip()[:40]
    return ""


def open_guide(f: BinaryIO) -> BinaryIO:
    """The file itself, or a gunzipping view of it. Some servers gzip an already gzipped
    guide (Content-Encoding on top of a .gz file), so unpack as many layers as there are."""
    for _ in range(3):
        head = f.read(2)
        f.seek(0)
        if head != b"\x1f\x8b":
            break
        f = gzip.GzipFile(fileobj=f, mode="rb")
    return _HtmlEntities(f)


# Guides use HTML's named entities (&nbsp;, &eacute;) without declaring them, and the
# parser, which safely never expands declared ones either, would drop the rest of the text
# after one. HTML's become character references; any other name is kept as plain text.
_XML_ENTITIES = (b"amp", b"lt", b"gt", b"quot", b"apos")
_HTML_ENTITIES = {
    name.encode(): f"&#{cp};".encode()
    for name, cp in name2codepoint.items() if name.encode() not in _XML_ENTITIES
}


def _entity(m: re.Match) -> bytes:
    name = m.group(1)
    if name in _XML_ENTITIES:
        return m.group(0)
    return _HTML_ENTITIES.get(name) or b"&amp;" + name + b";"

_ENTITY = re.compile(rb"&([A-Za-z][A-Za-z0-9]{1,15});")


class _HtmlEntities:
    """A read-only view of a guide that writes HTML named entities as character references."""

    def __init__(self, f: BinaryIO):
        self._f = f
        self._held = b""  # an '&...' cut off at the end of the last chunk

    def read(self, size: int = -1) -> bytes:
        n = size if size and size > 0 else 1 << 20
        while True:
            chunk = self._f.read(n)
            data, self._held = self._held + chunk, b""
            if not chunk:
                break  # end of the file: nothing more can complete an entity
            # Hold back a trailing '&name' with no ';' yet: the next chunk finishes it.
            amp = data.rfind(b"&", max(0, len(data) - 17))
            if amp != -1 and b";" not in data[amp:]:
                data, self._held = data[:amp], data[amp:]
            if data:
                break
        if b"&" not in data:
            return data
        return _ENTITY.sub(_entity, data)


def _text(el, tag: str) -> str:
    """The first <tag> child's text (preferring English when there's a choice)."""
    best = None
    for c in el.iterfind(tag):
        if best is None or (c.get("lang") or "").lower().startswith("en"):
            best = c
            if (c.get("lang") or "").lower().startswith("en"):
                break
    return " ".join((best.text or "").split()) if best is not None else ""


def parse(f: BinaryIO, want: Callable[[str], bool] | None = None) -> Iterator[GuideChannel | Programme]:
    """Channels and programmes in file order. [want] filters programmes by channel id
    early, before their details are read."""
    parser = etree.iterparse(
        open_guide(f), events=("end",), tag=("channel", "programme"),
        resolve_entities=False, no_network=True, huge_tree=True, recover=True,
    )
    for _ev, el in parser:
        try:
            if el.tag == "channel":
                cid = (el.get("id") or "").strip()
                if cid:
                    yield GuideChannel(cid, [n for c in el.iterfind("display-name") if (n := " ".join((c.text or "").split()))])
            else:
                cid = (el.get("channel") or "").strip()
                if not cid or (want is not None and not want(cid)):
                    continue
                start = parse_time(el.get("start") or "")
                stop = parse_time(el.get("stop") or "")
                if start is None:
                    continue
                if stop is None or stop <= start:
                    stop = start + 1800
                title = _text(el, "title")
                if not title:
                    continue
                icon = el.find("icon")
                yield Programme(
                    channel=cid, start=start, stop=stop, title=title[:300],
                    subtitle=_text(el, "sub-title")[:300],
                    description=_text(el, "desc")[:2000],
                    category=_text(el, "category")[:100],
                    episode=episode_label([(c.get("system") or "", c.text or "") for c in el.iterfind("episode-num")]),
                    icon=(icon.get("src") or "")[:500] if icon is not None else "",
                )
        finally:
            el.clear(keep_tail=False)
            while el.getprevious() is not None:
                del el.getparent()[0]


_PREFIX = re.compile(r"^\s*[A-Za-z]{2,3}\s*[:|]\s*")
_QUALITY = re.compile(r"\b(fhd|uhd|hd|sd|4k|hevc|h265|raw|1080p?|720p?|50fps|60fps)\b", re.I)


def name_key(name: str) -> str:
    """For matching a channel to a guide channel by name: 'US: SYFY HD' -> 'syfy'."""
    n = _PREFIX.sub("", name)
    n = re.sub(r"[\[(].*?[\])]", " ", n)
    n = _QUALITY.sub(" ", n)
    return re.sub(r"[^a-z0-9]", "", n.lower())
