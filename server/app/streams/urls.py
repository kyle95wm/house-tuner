"""Builds the URL a player should open for a channel."""

from __future__ import annotations

from ..models import Source, SourceChannel
from ..sources import plex, pluto
from ..sources.xtream import normalise_base_url


def live_url(src: Source, ch: SourceChannel) -> str:
    if src.type == "xtream":
        # MPEG-TS: zaps faster than HLS and passes cleanly through the proxy.
        base = normalise_base_url(src.url)
        return f"{base}/live/{src.username}/{src.password}/{ch.external_id}.ts"
    if src.type == "pluto":
        return pluto.stream_url(ch.url, src.account_info)
    if src.type == "plex":
        return plex.stream_url(ch.url, src.account_info)
    return ch.url
