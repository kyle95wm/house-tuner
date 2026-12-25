"""Other apps (TiviMate, UHF and so on): this server as an "Xtream Codes" provider.

A port of its own, plain HTTP (8790): many of these apps refuse a certificate that isn't
from a public authority. It serves only what's here: no admin page and no TV API.

Each app signs in with a login made on the admin page (Devices, Other apps), never with
someone's account. A login is a Device with the model OTHER_APP, so it takes part in
stream limits, takeovers, "Whose" and viewing stats as a TV does, and is revoked the same
way. One login plays one stream at a time.

    /player_api.php                                  account, categories, channels, short guide
    /xmltv.php                                       the whole guide
    /get.php                                         the same channels as an M3U playlist
    /live/{user}/{password}/{stream}.ts | .m3u8      a channel (also without /live)
    /timeshift/{user}/{password}/{min}/{start}/{stream}.ts   a past programme (catch-up)
    /hls/{lease}/...                                 the files of a stream played as HLS

These apps know nothing of leases. So the server keeps one alive for them: for as long as
the connection is open, or files are being fetched. They can't ask anyone to give up a
stream either: when a provider is full (and no other has the channel), they're refused.
They can't show why, so a refusal is a short video that says it (clips.py), not an error.
Every stream goes through the server, whatever the source's mode, so an app never sees a
provider's address or login.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import re
import time
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timezone
from types import SimpleNamespace
from xml.sax.saxutils import escape, quoteattr

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.gzip import GZipMiddleware

from . import clips, standby
from .api import streams as tv_streams
from .app_logins import OTHER_APP, PORT, password_hash, username_of
from .db import session_scope
from .epg import store
from .lineup import available, fav_label, lists_owner, ordered_fav_groups, visible_channels_stmt
from .models import Device, Source, SourceChannel, utcnow
from .streams import reconcile, webplay
from .streams.catchup import MAX_DURATION_S, CatchupError, catchup_url
from .streams.hls_relay import is_hls_url
from .streams.server_tune import tune_live
from .streams.slots import Lease, SourceFull, TakeoverRefused, slots
from .useragents import user_agent_for
from .web import watch

log = logging.getLogger("housetuner.other_apps")

BEAT_S = 5.0
# A past programme paused by its app just stops reading. After this long it has probably
# gone: its stream is freed.
PAUSED_MAX_S = 600.0
FIRST_BYTES_S = 25.0
# Many of these apps reconnect by themselves when a stream ends. After Stop on the admin page
# the login is refused this long, so they give up instead of starting it again.
STOPPED_S = 60.0
# One that opens the same channel again this soon after being told so is still doing it by
# itself: it stays refused past the minute, or Stop would only have paused it.
RETRY_S = clips.SECONDS + 15.0
# A refusal this soon after a takeover is because of it.
TAKEN_OVER_S = 60.0


class CantPlay(HTTPException):
    """Refused, for a reason there's a clip for."""

    def __init__(self, clip: str, status: int, detail: str):
        super().__init__(status, detail)
        self.clip = clip


# ---- who is asking ----------------------------------------------------------------------


def app_name(user_agent: str) -> str:
    """"TiviMate/5.1.6 (Android 14)" -> "TiviMate/5.1.6"."""
    return (user_agent.split("(")[0].strip().split(" ") or [""])[0][:30]


def _signed_in(s: Session, request: Request, user: str, password: str) -> Device | None:
    d = s.scalar(select(Device).where(
        Device.model == OTHER_APP, Device.status == "approved", Device.pairing_code == user.strip().upper()))
    if d is None or not hmac.compare_digest(d.token_hash or "", password_hash(password.strip())):
        return None
    now = utcnow()
    seen = d.last_seen_at
    if seen is not None and seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    if seen is None or (now - seen).total_seconds() > 60:
        d.last_seen_at = now
        d.last_ip = request.client.host if request.client else ""
        d.app_version = app_name(request.headers.get("user-agent", "")) or d.app_version
    return d


def _need(s: Session, request: Request, user: str, password: str) -> Device:
    d = _signed_in(s, request, user, password)
    if d is None:
        raise HTTPException(403, "Wrong username or password")
    return d


# ---- the lineup, as these apps expect it -----------------------------------------------
#
# In this API a channel is in one category. Favourites come first, as on the TVs, so a
# favourite is listed again there under a number of its own: FAV_STEP for each group.

FAV_STEP = 10_000_000
MAX_ID = 2**31 - 1  # apps keep these in 32 bits
FAV_CATEGORY = 800_000_000
NO_CATEGORY = 900_000_000


def _channel_id(stream: str | int) -> int:
    """The channel behind a stream number, with or without an extension; 0 if it isn't one."""
    digits = str(stream).split(".")[0]
    return int(digits) % FAV_STEP if digits.isascii() and digits.isdigit() and len(digits) < 12 else 0


def _guide_id(c: SourceChannel) -> str:
    """Two providers' guides may use one id for different channels: name the guide too."""
    return f"{c.guide_source_id}.{c.epg_id}" if c.epg_id else ""


def lineup(s: Session, d: Device) -> tuple[list[tuple[int, str]], list[tuple[int, int, SourceChannel]]]:
    """[(category id, name)] and [(stream id, category id, channel)], in the TVs' order."""
    channels = s.scalars(
        visible_channels_stmt(d.user_id)
        .options(selectinload(SourceChannel.source))
        .order_by(Source.sort, Source.name, SourceChannel.position)
    ).all()
    by_id = {c.id: c for c in channels}
    by_category: dict[tuple[int, int | None], list[SourceChannel]] = {}
    for c in channels:
        by_category.setdefault((c.source_id, c.category_id), []).append(c)

    categories: list[tuple[int, str]] = []
    entries: list[tuple[int, int, SourceChannel]] = []
    groups = ordered_fav_groups(s, lists_owner(s, d))
    folders = {g.id: g for g in groups if g.folder}
    for g in groups:
        mine = [by_id[m.channel_id] for m in g.members if m.channel_id in by_id]
        if g.folder or not mine or g.id * FAV_STEP + max(c.id for c in mine) > MAX_ID:
            continue
        folder = folders.get(g.parent_id)
        name = f"{fav_label(folder)} · {g.name}" if folder else fav_label(g)
        cat = FAV_CATEGORY + g.id
        categories.append((cat, name if g.builtin else f"★ {name}"))
        entries += [(g.id * FAV_STEP + c.id, cat, c) for c in mine]

    sources = s.scalars(
        select(Source).where(Source.enabled.is_(True), available(d.user_id))
        .options(selectinload(Source.categories)).order_by(Source.sort, Source.name)
    ).all()
    for src in sources:
        cats: list[tuple[int, int | None, str]] = [(x.id, x.id, x.name) for x in src.categories]
        cats.append((NO_CATEGORY + src.id, None, "Other"))
        for cat, key, name in cats:
            mine = by_category.get((src.id, key))
            if mine:
                categories.append((cat, f"{src.name} · {name}" if len(sources) > 1 else name))
                entries += [(c.id, cat, c) for c in mine]
    return categories, entries


def _logo(c: SourceChannel) -> str:
    return c.logo if c.logo.startswith(("http://", "https://")) else ""


def _stream_json(sid: int, cat: int, c: SourceChannel) -> dict:
    return {
        "num": c.number,
        "name": c.name,
        "stream_type": "live",
        "stream_id": sid,
        "stream_icon": _logo(c),
        "epg_channel_id": _guide_id(c) or None,
        "added": "0",
        "is_adult": "0",
        "category_id": str(cat),
        "category_ids": [cat],
        "custom_sid": "",
        "tv_archive": 1 if c.catchup_days > 0 else 0,
        "direct_source": "",
        "tv_archive_duration": max(0, c.catchup_days),
    }


def _account_json(request: Request, d: Device, password: str) -> dict:
    now = int(time.time())
    created = d.created_at if d.created_at.tzinfo else d.created_at.replace(tzinfo=timezone.utc)
    return {
        "user_info": {
            "username": username_of(d), "password": password, "message": "", "auth": 1, "status": "Active",
            "exp_date": None, "is_trial": "0", "active_cons": "1" if slots.for_device(d.id) else "0",
            "created_at": str(int(created.timestamp())), "max_connections": "1",
            "allowed_output_formats": ["ts", "m3u8"],
        },
        "server_info": {
            "url": request.url.hostname or "", "port": str(request.url.port or 80), "https_port": "",
            "server_protocol": "http", "rtmp_port": "",
            # Catch-up is asked for in this time zone.
            "timezone": "UTC", "timestamp_now": now, "time_now": _when(now),
        },
    }


def _when(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _guide_json(s: Session, d: Device, stream: str, limit: int | None) -> dict:
    """What's on now and next ([limit] programmes), or with None everything there is,
    past programmes the channel keeps included."""
    c = s.scalar(visible_channels_stmt(d.user_id).where(SourceChannel.id == _channel_id(stream)))
    if c is None or not c.epg_id:
        return {"epg_listings": []}
    now = int(time.time())
    start = now if limit else now - max(0, c.catchup_days) * 86_400
    progs = store.window(c.guide_source_id, [c.epg_id], start, now + 14 * 86_400, limit or 5000)[c.epg_id]

    def b64(text: str) -> str:
        return base64.b64encode(text.encode()).decode()

    return {"epg_listings": [
        {
            "id": f"{c.id}{p.start}", "epg_id": str(c.id), "title": b64(p.title), "lang": "",
            "start": _when(p.start), "end": _when(p.stop), "description": b64(p.description),
            "channel_id": _guide_id(c), "start_timestamp": str(p.start), "stop_timestamp": str(p.stop),
            **({} if limit else {
                "now_playing": 1 if p.start <= now < p.stop else 0,
                "has_archive": 1 if c.catchup_days > 0 and p.stop <= now else 0,
            }),
        }
        for p in progs
    ]}


# ---- the endpoints -----------------------------------------------------------------------

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(GZipMiddleware, minimum_size=2048)


def _player_api(request: Request, q: dict[str, str]) -> object:
    with session_scope() as s:
        password = q.get("password", "")
        d = _signed_in(s, request, q.get("username", ""), password)
        if d is None:
            return {"user_info": {"auth": 0}}  # how providers say so
        action = q.get("action", "")
        if action == "get_live_categories":
            return [{"category_id": str(i), "category_name": name, "parent_id": 0} for i, name in lineup(s, d)[0]]
        if action == "get_live_streams":
            only = q.get("category_id", "")
            return [_stream_json(*e) for e in lineup(s, d)[1] if only in ("", "*", str(e[1]))]
        if action == "get_short_epg":
            n = q.get("limit", "")
            return _guide_json(s, d, q.get("stream_id", ""), max(1, min(int(n), 100)) if n.isascii() and n.isdigit() else 4)
        if action == "get_simple_data_table":
            return _guide_json(s, d, q.get("stream_id", ""), None)
        if action in ("get_vod_info", "get_series_info"):
            return {}
        if action and action != "get_account_info":
            return []  # films and series: there are none
        return _account_json(request, d, password)


@app.api_route("/player_api.php", methods=["GET", "POST"])
async def player_api(request: Request):
    q = dict(request.query_params)
    if request.method == "POST":
        q.update({k: v for k, v in (await request.form()).items() if isinstance(v, str)})
    return JSONResponse(await run_in_threadpool(_player_api, request, q), headers={"Cache-Control": "no-store"})


_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")


def _xml(text: str) -> str:
    return escape(_NOT_XML.sub("", text))


def _xmltv(guides: dict[int, dict[str, tuple[str, str, int]]]) -> Iterator[str]:
    """The guide for {source: {guide id: (channel name, logo, days kept)}}."""

    def ident(source_id: int, gid: str) -> str:
        return quoteattr(_NOT_XML.sub("", f"{source_id}.{gid}"))

    def t(sec: int) -> str:
        return datetime.fromtimestamp(sec, timezone.utc).strftime("%Y%m%d%H%M%S +0000")

    yield '<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="House Tuner">\n'
    for source_id, chans in guides.items():
        yield "".join(
            f"<channel id={ident(source_id, gid)}><display-name>{_xml(name)}</display-name>"
            + (f"<icon src={quoteattr(_NOT_XML.sub('', logo))}/>" if logo else "") + "</channel>\n"
            for gid, (name, logo, _) in chans.items())
    now = int(time.time())
    for source_id, chans in guides.items():
        by_days: dict[int, list[str]] = {}
        for gid, (_, _, days) in chans.items():
            by_days.setdefault(days, []).append(gid)
        for days, gids in by_days.items():
            for i in range(0, len(gids), 50):
                found = store.window(source_id, gids[i:i + 50], now - days * 86_400, now + 14 * 86_400, 5000)
                out = []
                for gid, progs in found.items():
                    cid = ident(source_id, gid)
                    for p in progs:
                        out.append(f'<programme start="{t(p.start)}" stop="{t(p.stop)}" channel={cid}><title>{_xml(p.title)}</title>')
                        if p.subtitle:
                            out.append(f"<sub-title>{_xml(p.subtitle)}</sub-title>")
                        if p.description:
                            out.append(f"<desc>{_xml(p.description)}</desc>")
                        if p.category:
                            out.append(f"<category>{_xml(p.category)}</category>")
                        if p.icon:
                            out.append(f"<icon src={quoteattr(_NOT_XML.sub('', p.icon))}/>")
                        if p.episode:
                            out.append(f'<episode-num system="onscreen">{_xml(p.episode)}</episode-num>')
                        out.append("</programme>\n")
                if out:
                    yield "".join(out)
    yield "</tv>\n"


@app.get("/xmltv.php")
def xmltv(request: Request, username: str = "", password: str = ""):
    guides: dict[int, dict[str, tuple[str, str, int]]] = {}
    with session_scope() as s:
        d = _need(s, request, username, password)
        for c in s.scalars(visible_channels_stmt(d.user_id).where(SourceChannel.epg_id != "")):
            chans = guides.setdefault(c.guide_source_id, {})
            name, logo, days = chans.get(c.epg_id, (c.name, _logo(c), 0))
            chans[c.epg_id] = (name, logo, max(days, c.catchup_days))
    return StreamingResponse(_xmltv(guides), media_type="application/xml")


@app.get("/get.php")
def playlist(request: Request, username: str = "", password: str = "", output: str = "ts"):
    """The channels as an M3U playlist, for apps without Xtream Codes."""
    ext = "m3u8" if output in ("m3u8", "hls") else "ts"
    base = str(request.base_url).rstrip("/")

    def attr(text: str) -> str:
        return re.sub(r"[\r\n]+", " ", text).replace('"', "'")

    with session_scope() as s:
        d = _need(s, request, username, password)
        login = f"{username.strip()}/{password.strip()}"
        categories, entries = lineup(s, d)
        names = dict(categories)
        out = [f'#EXTM3U url-tvg="{base}/xmltv.php?username={username.strip()}&password={password.strip()}"']
        for sid, cat, c in entries:
            past = ""
            if c.catchup_days > 0:
                past = (f' catchup="default" catchup-days="{c.catchup_days}" catchup-source="{base}/timeshift/{login}/'
                        f'{{duration:60}}/{{Y}}-{{m}}-{{d}}:{{H}}-{{M}}/{sid}.ts"')
            out.append(f'#EXTINF:-1 tvg-id="{attr(_guide_id(c))}" tvg-name="{attr(c.name)}" tvg-chno="{c.number}" '
                       f'tvg-logo="{attr(_logo(c))}" group-title="{attr(names[cat])}"{past},{attr(c.name)}')
            out.append(f"{base}/live/{login}/{sid}.{ext}")
    return PlainTextResponse("\n".join(out) + "\n", media_type="audio/x-mpegurl")


# ---- playing -------------------------------------------------------------------------------

# What each login plays as HLS: (channel, past programme's start and end) and its lease. An
# app fetches the address it was given again and again: that's one stream, not many.
_playing: dict[str, tuple[tuple, str]] = {}
# After Stop: the channel each login last asked for, and when (see RETRY_S).
_refused: dict[str, tuple[int, float]] = {}
# Leases whose HLS playlist has been served: a failure after that may pass.
_started: set[str] = set()


def _is_stopped(device_id: str, channel: int) -> bool:
    now = slots.clock()
    before, at = _refused.get(device_id, (None, 0.0))
    if slots.stopped_within(device_id, STOPPED_S) or (before == channel and now - at < RETRY_S):
        _refused[device_id] = (channel, now)
        return True
    _refused.pop(device_id, None)
    return False


def _tune(request: Request, user: str, password: str, stream: str, past: tuple[int, int] | None, hls: bool) -> tuple[Lease, bool]:
    """The lease for what an app asked to play, and whether it was playing it already."""
    with session_scope() as s:
        d = _need(s, request, user, password)
        if standby.is_standby() and standby.primary_up():
            raise CantPlay("backup", 503, "This is the backup server, and the main one is running: use that one")
        if _is_stopped(d.id, _channel_id(stream)):
            raise CantPlay("stopped", 403, "Stopped from the admin page. Try again in a minute")
        ch = s.scalar(visible_channels_stmt(d.user_id).where(SourceChannel.id == _channel_id(stream))
                      .options(selectinload(SourceChannel.source)))
        if ch is None:
            raise HTTPException(404, "No such channel")
        what = (ch.id, past)
        if hls and d.id in _playing:
            before, lease_id = _playing[d.id]
            lease = slots.heartbeat(lease_id, d.id)
            if before == what and lease is not None and not lease.ended_reason and lease_id not in webplay.failed:
                return lease, True
        try:
            if past is None:
                lease, _, fallback = tune_live(
                    s, ch, holder_id=d.id, holder_name=d.name, priority=d.priority, user_id=d.user_id)
                if fallback:
                    log.info("%s: %s is %s, playing %s from %s", d.name, fallback["from_source"], fallback["why"],
                             fallback["channel"], fallback["source"])
            else:
                lease = _tune_past(s, d, ch, *past)
        except SourceFull as e:
            slots.note_full(ch.source_id, ch.source.name, d.name)
            log.info("%s: no free stream on %s for %s", d.name, ch.source.name, ch.name)
            why = "taken_over" if slots.taken_over_within(d.id, TAKEN_OVER_S) else "full"
            raise CantPlay(why, 403, f"Every stream on {ch.source.name} is in use") from e
        except TakeoverRefused as e:  # (apps never take over: only if that changes)
            raise CantPlay("full", 403, "In use") from e
        except reconcile.ProviderDown as e:
            raise CantPlay("broken", 503, str(e)) from e
        if hls:
            _playing[d.id] = (what, lease.id)
        else:
            _playing.pop(d.id, None)
        return lease, False


def _tune_past(s: Session, d: Device, ch: SourceChannel, start: int, end: int) -> Lease:
    src = ch.source
    try:
        url = catchup_url(src, ch, start, end, int(time.time()))
    except CatchupError as e:
        raise HTTPException(404, str(e)) from e
    if src.via_vpn and is_hls_url(url):
        raise HTTPException(404, "Catch-up on this channel isn't available through the VPN yet")
    title = "past programme"
    if ch.epg_id:
        # Apps often ask for a few minutes either side: the programme on a little way in.
        on = store.now_next(ch.guide_source_id, [ch.epg_id], start + min(600, (end - start) // 2))[ch.epg_id]
        title = on[0].title if on else title
    reconcile.check_up(src)
    reconcile.before_tune(s, src, device_id=d.id, channel_id=ch.id)
    lease, _ = slots.acquire(
        device_id=d.id, device_name=d.name, priority=d.priority,
        source_id=src.id, source_name=src.name, max_streams=src.max_streams,
        channel_id=ch.id, channel_name=f"{ch.name} (catch-up: {title})", channel_number=ch.number,
        upstream_url=url, user_agent=user_agent_for(s, src), via_vpn=src.vpn, catchup_title=title,
    )
    return lease


def _device(lease: Lease):
    """What the TVs' and the web player's stream code needs to know of who's watching."""
    return SimpleNamespace(id=lease.device_id, name=lease.device_name)


class _Stream(StreamingResponse):
    """One connection, one lease: kept alive while the app takes what's sent, and let go
    when the connection closes, so the next person can have the stream at once. When the
    lease ends first (taken over, stopped, revoked), so does the connection, even if the
    app has paused and isn't reading: the provider's connection goes with it."""

    def __init__(self, lease: Lease, body: AsyncIterator[bytes], status: int = 200, headers: dict | None = None,
                 source: AsyncIterator[bytes] | None = None):
        self.lease = lease
        self.inner = body
        self.source = source  # what [body] reads from, if it's to be closed too
        self.took = time.monotonic()
        super().__init__(self._counted(), status_code=status, media_type="video/mp2t",
                         # Content-Encoding stops the gzip middleware from holding video back.
                         headers={"Cache-Control": "no-store", **(headers or {}), "Content-Encoding": "identity"})

    async def _counted(self):
        async for chunk in self.inner:
            self.took = time.monotonic()
            yield chunk

    async def _until_over(self, sending: asyncio.Task) -> None:
        """Keep the lease alive until everything is sent, the app is gone or the lease ends."""
        # Live, an app that stops reading has gone. A past programme may just be paused.
        patience = PAUSED_MAX_S if self.lease.catchup_title else 30.0
        beat = 0.0
        while not sending.done() and time.monotonic() - self.took < patience:
            if time.monotonic() - beat >= BEAT_S:
                beat = time.monotonic()
                slots.heartbeat(self.lease.id, self.lease.device_id)
            if not slots.is_active(self.lease.id):
                return
            await asyncio.wait({sending}, timeout=1.0)

    async def __call__(self, scope, receive, send) -> None:
        sending = asyncio.create_task(super().__call__(scope, receive, send))
        try:
            await self._until_over(sending)
        finally:
            slots.release(self.lease.id, self.lease.device_id)
            sending.cancel()
            await asyncio.wait({sending})
            for body in (self.body_iterator, self.inner, self.source):
                if body is not None:
                    await body.aclose()
        if not sending.cancelled() and (e := sending.exception()) is not None:
            raise e


def _ffmpeg(url: str, user_agent: str) -> list[str]:
    return [webplay.FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-loglevel", "error",
            *(["-user_agent", user_agent] if user_agent else []),
            "-allowed_extensions", "ALL", "-i", url, "-c", "copy", "-sn", "-dn", "-f", "mpegts", "pipe:1"]


async def _joined_up(lease: Lease, url: str, user_agent: str = "") -> AsyncIterator[bytes]:
    """An HLS channel as one continuous stream, for an app that asked for .ts: such an app
    won't play a playlist it wasn't expecting."""
    p = await asyncio.create_subprocess_exec(
        *_ffmpeg(url, user_agent), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        while slots.is_active(lease.id):
            try:
                chunk = await asyncio.wait_for(p.stdout.read(65536), FIRST_BYTES_S)
            except asyncio.TimeoutError:
                return
            if not chunk:
                return
            yield chunk
    finally:
        if p.returncode is None:
            try:
                p.kill()
            except ProcessLookupError:
                pass
        await p.wait()


async def _joined_stream(lease: Lease, url: str, user_agent: str = "") -> _Stream:
    """The answer, once there's something to send: an app is told when the channel fails,
    instead of being left with an empty stream."""
    source = _joined_up(lease, url, user_agent)
    first = await anext(source, None)
    if first is None:
        raise HTTPException(502, "The provider didn't send this channel")

    async def body():
        yield first
        async for chunk in source:
            yield chunk

    return _Stream(lease, body(), source=source)


_NO_STORE = {"Cache-Control": "no-store", "Content-Encoding": "identity"}


async def _say(e: CantPlay, hls: bool) -> Response:
    """The clip that says why, or the refusal itself if there's no clip."""
    data = await run_in_threadpool(clips.get, e.clip)
    if data is None:
        raise e
    if hls:
        return Response(clips.playlist(e.clip), media_type=watch.MPEGURL, headers=_NO_STORE)
    return StreamingResponse(clips.paced(data), media_type="video/mp2t", headers=_NO_STORE)


async def _play(request: Request, user: str, password: str, stream: str, past: tuple[int, int] | None = None) -> Response:
    if request.method == "HEAD":  # only looking: that doesn't use a stream
        await run_in_threadpool(_check, request, user, password)
        return Response(media_type="video/mp2t")
    hls = stream.lower().endswith(".m3u8")
    try:
        try:
            return await _start(request, user, password, stream, past, hls)
        except CantPlay:
            raise
        except HTTPException as e:
            if e.status_code < 500 or past is not None:
                raise
            raise CantPlay("broken", e.status_code, str(e.detail)) from e
    except CantPlay as e:
        return await _say(e, hls)


async def _start(request: Request, user: str, password: str, stream: str, past: tuple[int, int] | None, hls: bool) -> Response:
    lease, already = await run_in_threadpool(_tune, request, user, password, stream, past, hls)
    if hls:
        if not already:
            if past is not None:
                webplay.start_catchup(lease)
            elif not is_hls_url(lease.upstream_url):
                webplay.start(lease, dolby_ok=True)
        return RedirectResponse(f"/hls/{lease.id}/index.m3u8", 302)
    try:
        if is_hls_url(lease.upstream_url):
            if past is not None:
                return await _joined_stream(lease, lease.upstream_url, lease.user_agent)
            # Through our own /hls below, for the VPN and for segments without sound.
            return await _joined_stream(lease, f"http://127.0.0.1:{PORT}/hls/{lease.id}/index.m3u8")
        if past is not None:
            r = await tv_streams.catchup_stream(lease.id, request, _device(lease))
        else:
            r = await tv_streams.live(lease.id, _device(lease))
        passed = {k: v for k, v in r.headers.items() if k in ("content-length", "content-range", "accept-ranges")}
        return _Stream(lease, r.body_iterator, r.status_code, passed)
    except BaseException:
        slots.release(lease.id, lease.device_id)
        raise


def _check(request: Request, user: str, password: str) -> None:
    with session_scope() as s:
        _need(s, request, user, password)


def _past(start: str, minutes: str) -> tuple[int, int]:
    """(start, end) in epoch seconds from a catch-up address: 2026-12-24:20-00, some apps'
    variations on it, or epoch seconds."""
    parts = re.findall(r"\d+", start)
    try:
        if len(parts) == 1 and len(parts[0]) >= 9:
            begin = int(parts[0])
        else:
            y, mo, d, h, mi, *sec = (int(x) for x in parts)
            begin = int(datetime(y, mo, d, h, mi, sec[0] if sec else 0, tzinfo=timezone.utc).timestamp())
        length = int(float(minutes)) * 60
        if length <= 0:
            raise ValueError
    except (ValueError, OverflowError):
        raise HTTPException(400, "Bad catch-up address") from None
    return begin, begin + min(length, MAX_DURATION_S)


_GET = ["GET", "HEAD"]


@app.api_route("/streaming/timeshift.php", methods=_GET)
async def timeshift_query(request: Request, username: str = "", password: str = "", stream: str = "",
                          start: str = "", duration: str = "60"):
    return await _play(request, username, password, stream, _past(start, duration))


@app.api_route("/timeshift/{user}/{password}/{minutes}/{start}/{stream}", methods=_GET)
async def timeshift(request: Request, user: str, password: str, minutes: str, start: str, stream: str):
    return await _play(request, user, password, stream, _past(start, minutes))


# -- HLS: the web player's own streams (app/web/watch.py), found by lease. The lease's id is
#    long, random and only given to the app that asked, so it stands in for the login here.


def _hls_viewer(lease_id: str):
    lease = slots.get_active(lease_id)
    if lease is None or not lease.device_id.startswith("app-"):
        raise HTTPException(404, "This stream has ended")
    slots.heartbeat(lease_id, lease.device_id)
    return SimpleNamespace(device=_device(lease))


@app.get("/hls/{lease_id}/index.m3u8")
async def hls_index(lease_id: str):
    who = _hls_viewer(lease_id)
    try:
        r = await watch.playlist(lease_id, who)
    except HTTPException as e:
        lease = slots.get_active(lease_id)
        if e.status_code < 500 or lease_id in _started or (lease is not None and lease.catchup_title):
            raise
        slots.release(lease_id, who.device.id)  # it never started: let go, and say so
        return await _say(CantPlay("broken", e.status_code, str(e.detail)), True)
    if lease_id not in _started:
        _started.intersection_update([x.id for x in slots.active()])
        _started.add(lease_id)
    return r


@app.get("/clip/{name}.ts")
async def clip_file(name: str):
    data = await run_in_threadpool(clips.get, name) if name in clips.MESSAGES else None
    if data is None:
        raise HTTPException(404, "No such clip")
    return Response(data, media_type="video/mp2t", headers=_NO_STORE)


@app.get("/hls/{lease_id}/hls/{rid}")
async def hls_relayed(request: Request, lease_id: str, rid: str):
    return await watch.relayed_file(request, lease_id, rid, _hls_viewer(lease_id))


@app.get("/hls/{lease_id}/v.m3u8")
async def hls_video(lease_id: str):
    return await watch.direct_video(lease_id, _hls_viewer(lease_id))


@app.get("/hls/{lease_id}/a{n}.m3u8")
async def hls_audio(lease_id: str, n: int):
    return await watch.direct_audio(lease_id, n, _hls_viewer(lease_id))


@app.get("/hls/{lease_id}/seg/{seq}.ts")
async def hls_segment(request: Request, lease_id: str, seq: int):
    return await watch.direct_segment(request, lease_id, seq, _hls_viewer(lease_id))


@app.get("/hls/{lease_id}/seg/a{n}/{seq}.ts")
async def hls_audio_segment(request: Request, lease_id: str, n: int, seq: int):
    return await watch.direct_audio_segment(request, lease_id, n, seq, _hls_viewer(lease_id))


@app.get("/hls/{lease_id}/{name}")
async def hls_file(lease_id: str, name: str):
    return await watch.segment(lease_id, name, _hls_viewer(lease_id))


# Last: these match nearly any address of three parts.


@app.api_route("/live/{user}/{password}/{stream}", methods=_GET)
async def live(request: Request, user: str, password: str, stream: str):
    return await _play(request, user, password, stream)


@app.api_route("/{user}/{password}/{stream}", methods=_GET)
async def live_short(request: Request, user: str, password: str, stream: str):
    return await _play(request, user, password, stream)
