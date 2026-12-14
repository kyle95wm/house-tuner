"""Catch-up: the provider's URL for a past programme on a channel that keeps an archive.

Xtream: /timeshift/{user}/{pass}/{minutes}/{YYYY-MM-DD:HH-MM}/{stream}.ts, with the start in
the provider's own time zone (player_api's server_info.timezone; UTC if it never said).

M3U (as Kodi's IPTV Simple and most players read them), by the channel's catchup type:
  default  - catchup-source is the whole URL, with placeholders
  append   - the live URL + catchup-source
  shift    - the live URL + utc={utc}&lutc={lutc}
  flussonic- .../mpegts -> .../timeshift_abs-{utc}.ts, .../index.m3u8 -> .../index-{utc}-{duration}.m3u8
  xc       - an Xtream-style live URL turned into its /timeshift/ form
Placeholders: {utc}/{start}, {utcend}/{end}, {lutc}/{now}/{timestamp}, {duration}, {offset},
{Y} {m} {d} {H} {M} {S} (start, UTC), {duration:60} (divided), {utc:YmdHMS} (formatted);
${...} works the same.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from ..models import Source, SourceChannel
from ..sources.xtream import normalise_base_url
from .urls import live_url

log = logging.getLogger("housetuner.catchup")

MAX_DURATION_S = 6 * 3600


class CatchupError(Exception):
    pass


_warned_zones: set[str] = set()


def _zone(name: str):
    try:
        return ZoneInfo(name) if name else timezone.utc
    except Exception:
        # Catch-up times would be off by the zone's offset: say so (once per name).
        if name not in _warned_zones:
            _warned_zones.add(name)
            log.warning("unknown provider time zone %r: catch-up times are taken as UTC", name)
        return timezone.utc


def _fmt(t: int, spec: str, tz=timezone.utc) -> str:
    dt = datetime.fromtimestamp(t, tz)
    out = []
    for c in spec:
        out.append({"Y": "%Y", "m": "%m", "d": "%d", "H": "%H", "M": "%M", "S": "%S"}.get(c, c))
    return dt.strftime("".join(out))


def fill(template: str, start: int, end: int, now: int) -> str:
    duration = end - start
    times = {"utc": start, "start": start, "utcend": end, "end": end, "lutc": now, "now": now, "timestamp": now}
    template = template.replace("${", "{")

    def sub(m: re.Match) -> str:
        name, arg = m.group(1), m.group(2)
        if name in times:
            return _fmt(times[name], arg) if arg else str(times[name])
        if name == "duration":
            return str(duration // int(arg)) if arg and arg.isdigit() and int(arg) > 0 else str(duration)
        if name == "offset":
            return str(max(0, now - start) // (int(arg) if arg and arg.isdigit() and int(arg) > 0 else 1))
        if name in ("Y", "m", "d", "H", "M", "S") and not arg:
            return _fmt(start, name)
        return m.group(0)

    return re.sub(r"\{([A-Za-z]+)(?::([^}]*))?\}", sub, template)


def _xtream(base: str, user: str, password: str, stream: str, start: int, end: int, tz: str) -> str:
    minutes = max(1, -(-(end - start) // 60))
    when = datetime.fromtimestamp(start, _zone(tz)).strftime("%Y-%m-%d:%H-%M")
    return f"{base}/timeshift/{user}/{password}/{minutes}/{when}/{stream}.ts"


def _join_query(url: str, extra: str) -> str:
    return url + ("&" if "?" in url else "?") + extra


def catchup_url(src: Source, ch: SourceChannel, start: int, end: int, now: int) -> str:
    """The provider's URL for [start, end) on this channel, or CatchupError."""
    if ch.catchup_days <= 0:
        raise CatchupError("This channel doesn't keep past programmes")
    if start >= now:
        raise CatchupError("That programme hasn't started yet")
    if start < now - ch.catchup_days * 86400 - 600:
        raise CatchupError(f"This channel keeps only {ch.catchup_days} days")
    end = min(max(end, start + 60), start + MAX_DURATION_S)

    if src.type == "xtream":
        tz = str((src.account_info or {}).get("timezone") or "")
        return _xtream(normalise_base_url(src.url), src.username, src.password, ch.external_id, start, end, tz)

    live = live_url(src, ch)
    kind = (ch.catchup_type or "").lower()
    template = ch.catchup_source or ""
    if kind in ("default", "") and template:
        return fill(template, start, end, now)
    if kind == "append" and template:
        return live + fill(template, start, end, now)
    if kind in ("shift", "timeshift"):
        return _join_query(live, f"utc={start}&lutc={now}")
    if kind in ("flussonic", "flussonic-hls", "flussonic-ts", "fs"):
        u = urlsplit(live)
        path = u.path
        if path.endswith("/mpegts"):
            path = path[: -len("mpegts")] + f"timeshift_abs-{start}.ts"
        elif m := re.search(r"/(index|video|mono)(\.m3u8|\.ts)$", path):
            path = path[: m.start()] + f"/{m.group(1)}-{start}-{end - start}{m.group(2)}"
        else:
            raise CatchupError("This channel's catch-up URL isn't one House Tuner understands")
        return urlunsplit(u._replace(path=path))
    if kind == "xc":
        u = urlsplit(live)
        parts = [p for p in u.path.split("/") if p]
        if parts and parts[0] == "live":
            parts = parts[1:]
        if len(parts) < 3:
            raise CatchupError("This channel's catch-up URL isn't one House Tuner understands")
        user, password, stream = parts[-3], parts[-2], parts[-1].split(".")[0]
        base = urlunsplit(u._replace(path="", query="", fragment=""))
        return _xtream(base, user, password, stream, start, end, "")
    raise CatchupError("This channel's catch-up type isn't supported")
