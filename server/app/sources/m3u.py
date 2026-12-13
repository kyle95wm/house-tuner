"""M3U / M3U8 (extended M3U) playlist parser for IPTV playlists."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field

# Values are normally double-quoted, but some playlist tools write tvg-id='x'.
_ATTR_RE = re.compile(r"""([A-Za-z0-9_-]+)=(?:"([^"]*)"|'([^']*)')""")


def _attrs(text: str) -> dict[str, str]:
    return {k: dq or sq for k, dq, sq in _ATTR_RE.findall(text)}


def url_id(url: str) -> str:
    """The identity M3U channels had before tvg-id was used (still used without one)."""
    return hashlib.sha1(url.encode()).hexdigest()[:20]


@dataclass
class M3UEntry:
    name: str
    url: str
    attrs: dict[str, str] = field(default_factory=dict)
    group: str = ""
    # Set by parse_m3u when another entry has the same tvg-id and name (see identity_key).
    shared_identity: bool = False

    @property
    def identity_key(self) -> str:
        """tvg-id plus name, when there is a tvg-id: unlike the URL, it survives providers
        rotating the tokens or host in their stream URLs."""
        return f"{self.tvg_id}\n{self.name}" if self.tvg_id else ""

    @property
    def external_id(self) -> str:
        if self.identity_key and not self.shared_identity:
            return "t" + hashlib.sha1(self.identity_key.encode()).hexdigest()[:19]
        return url_id(self.url)

    @property
    def legacy_id(self) -> str:
        """The URL-based id, which channels stored by earlier versions still carry."""
        return url_id(self.url)

    @property
    def tvg_id(self) -> str:
        return self.attrs.get("tvg-id", "")

    @property
    def chno(self) -> int:
        try:
            return int(self.attrs.get("tvg-chno", "") or 0)
        except ValueError:
            return 0

    @property
    def logo(self) -> str:
        return self.attrs.get("tvg-logo", "")

    @property
    def catchup_type(self) -> str:
        return self.attrs.get("catchup", "") or self.attrs.get("catchup-type", "")

    @property
    def catchup_source(self) -> str:
        return self.attrs.get("catchup-source", "")

    @property
    def catchup_days(self) -> int:
        raw = self.attrs.get("catchup-days", "") or self.attrs.get("tvg-rec", "") or "0"
        try:
            return int(float(raw))
        except ValueError:
            return 0


@dataclass
class M3UPlaylist:
    header_attrs: dict[str, str]
    entries: list[M3UEntry]

    @property
    def epg_url(self) -> str:
        # Some playlists list several EPG URLs separated by commas; use the first.
        raw = self.header_attrs.get("url-tvg") or self.header_attrs.get("x-tvg-url") or ""
        return raw.split(",")[0].strip()


def _split_extinf(line: str) -> tuple[str, str]:
    """Split '#EXTINF:-1 a="b,c",Name' into (attribute text, name).

    The name follows the first comma that is outside a quoted attribute value.
    """
    body = line[len("#EXTINF:"):]
    quote = ""  # the quote character of the attribute value we're inside, if any
    for i, ch in enumerate(body):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'" and i and body[i - 1] == "=":
            quote = ch  # only after '=': an apostrophe elsewhere is just a character
        elif ch == ",":
            return body[:i], body[i + 1:].strip()
    return body, ""


def parse_m3u(text: str) -> M3UPlaylist:
    header: dict[str, str] = {}
    entries: list[M3UEntry] = []
    pending: M3UEntry | None = None
    pending_group = ""

    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            header.update(_attrs(line))
        elif line.startswith("#EXTINF:"):
            attr_text, name = _split_extinf(line)
            attrs = _attrs(attr_text)
            pending = M3UEntry(name=name or attrs.get("tvg-name", ""), url="", attrs=attrs)
            pending_group = ""
        elif line.startswith("#EXTGRP:"):
            pending_group = line[len("#EXTGRP:"):].strip()
        elif line.startswith("#"):
            continue  # #EXTVLCOPT and other directives are not needed
        elif pending is not None:
            pending.url = line
            pending.group = pending.attrs.get("group-title", "") or pending_group
            # Header-level catch-up defaults apply when the entry has none.
            for key in ("catchup", "catchup-source", "catchup-days"):
                if key not in pending.attrs and key in header:
                    pending.attrs[key] = header[key]
            if not pending.name:
                pending.name = pending.url.rsplit("/", 1)[-1]
            entries.append(pending)
            pending = None

    # Two entries with the same tvg-id and name (a backup stream, say) can't share an
    # identity, or one would replace the other: those keep the URL-based one.
    keys = Counter(e.identity_key for e in entries if e.identity_key)
    for e in entries:
        e.shared_identity = keys.get(e.identity_key, 0) > 1
    return M3UPlaylist(header_attrs=header, entries=entries)
