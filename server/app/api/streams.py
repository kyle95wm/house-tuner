"""Tuning: a TV asks for a channel, gets a lease on one of the provider's stream slots
and a URL to play, then keeps the lease alive with heartbeats.

    POST   /api/v1/streams/tune                 {channel_id, takeover_lease_id?}
        200 {lease_id, url, user_agent, heartbeat_s, idle_timeout_s}
        409 {reason: "full", source, max_streams, in_use: [...]}
        403 {reason: "lower_priority", device}
    POST   /api/v1/streams/{lease_id}/heartbeat
        200 {ok}   410 {reason: taken_over|stopped|expired, by, message?}   404 unknown lease
    DELETE /api/v1/streams/{lease_id}
    GET    /api/v1/streams/{lease_id}/live.ts   proxy mode: the stream itself (see streams/proxy.py)
    POST   /api/v1/streams/{lease_id}/pause     start the pause buffer (see streams/timeshift.py)
        200 {recording, max_s, started_at_ms}   409 {reason: cant_record, message}
    GET    /api/v1/streams/{lease_id}/shift/index.m3u8   the recording since the pause
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

import httpx

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, selectinload

from .. import releases, standby
from ..auth import current_device
from ..db import get_session
from .. import links
from ..lineup import source_ids_for, visible_channels_stmt
from ..models import Device, SourceChannel
from ..streams.hls_relay import MPEGURL, RelayError, is_hls_url
from ..streams.proxy import UpstreamFailed, hub
from ..streams import health, reconcile, timeshift
from ..streams.slots import HEARTBEAT_S, SECOND_PICTURE, Lease, SourceFull, TakeoverRefused, slots
from ..streams.tv_events import tv_events
from ..streams.watching import others_watching
from ..streams.catchup import CatchupError, catchup_url
from ..streams.urls import live_url
from ..useragents import user_agent_for

log = logging.getLogger("housetuner.streams")
router = APIRouter(prefix="/api/v1/streams", tags=["streams"])



class TuneIn(BaseModel):
    channel_id: int
    replace_lease_id: str | None = None  # accepted for older apps; a TV's old lease is always released
    takeover_lease_id: str | None = None
    # Catch-up: play this past programme (epoch seconds) instead of live.
    catchup_start: int | None = None
    catchup_end: int | None = None
    catchup_title: str = Field("", max_length=200)
    # A second picture beside the main one (multi view): a viewer of its own, live only,
    # on a free stream only.
    second: bool = False


def _in_use(leases: list[Lease], viewer_priority: int) -> list[dict]:
    """What's using a full provider: one entry per connection."""
    return [{**x.public(viewer_priority=viewer_priority), "channel_id": x.channel_id} for x in leases]


@router.get("/watching")
def watching(device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    """Live channels other devices are watching, for the "On other TVs" group."""
    return {"channels": [{"id": ch.id, "devices": names} for ch, names in others_watching(s, device)]}


@router.post("/tune")
def tune(
    body: TuneIn, request: Request, device: Device = Depends(current_device), s: Session = Depends(get_session)
) -> dict:
    ch = s.scalar(
        visible_channels_stmt(device.user_id)
        .where(SourceChannel.id == body.channel_id)
        .options(selectinload(SourceChannel.source))
    )
    if ch is None:
        raise HTTPException(404, {"reason": "no_such_channel"})
    # The backup streams only while the main server is down (each server only knows its
    # own streams, so both streaming could go over a provider's limit). The app then
    # switches back to the main server.
    if standby.is_standby() and standby.primary_up():
        raise HTTPException(503, {"reason": "standby"})
    src = ch.source
    catchup = body.catchup_start is not None
    holder_id, holder_name = device.id, device.name or "A TV"
    if body.second:
        if catchup:
            raise HTTPException(400, {"reason": "catchup", "message": "A second picture plays live TV only"})
        body.takeover_lease_id = None
        holder_id, holder_name = device.id + SECOND_PICTURE, f"{holder_name} (2nd picture)"
    if catchup:
        try:
            past = catchup_url(src, ch, body.catchup_start, body.catchup_end or body.catchup_start + 3600, int(time.time()))
        except CatchupError as e:
            raise HTTPException(400, {"reason": "catchup", "message": str(e)}) from e
        if src.via_vpn and is_hls_url(past):
            raise HTTPException(400, {"reason": "catchup", "message": "Catch-up on this channel isn't available through the VPN yet"})
    proxied = src.mode == "proxy"
    # Catch-up has its own connection: passed through the server when the provider must
    # see the server (proxy mode, VPN), else the TV opens it directly.
    through_server = catchup and (src.via_vpn or (proxied and not is_hls_url(past)))
    upstream = (past if through_server else "") if catchup else (live_url(src, ch) if proxied else "")
    # HLS-only channels are relayed as HLS.
    hls_relay = proxied and not catchup and is_hls_url(upstream)
    if catchup:
        proxied = False
    ua = user_agent_for(s, src)

    def acquire(src, ch, proxied: bool, upstream: str, hls_relay: bool, ua: str, channel_name: str):
        reconcile.check_up(src)
        reconcile.before_tune(s, src, device_id=holder_id, channel_id=ch.id)
        return slots.acquire(
            device_id=holder_id,
            device_name=holder_name,
            priority=device.priority,
            source_id=src.id,
            source_name=src.name,
            max_streams=src.max_streams,
            channel_id=ch.id,
            channel_name=channel_name,
            channel_number=ch.number,
            takeover_lease_id=body.takeover_lease_id,
            upstream_url=upstream,
            user_agent=ua,
            via_vpn=src.vpn,
            catchup_title=(body.catchup_title or "past programme") if catchup else "",
        )

    fallback = None
    asked_id, asked_name, asked_src = ch.id, ch.name, src.name
    others = (links.linked(s, ch, sources=source_ids_for(s, device.user_id))
              if not catchup and not body.takeover_lease_id else [])
    # The channel didn't play lately (on any TV): the same channel from another provider first.
    skip = health.avoid(ch.id, [a.id for a, _ in others]) or set()
    try:
        try:
            if skip:
                raise health.ChannelDown()
            lease, victim = acquire(
                src, ch, proxied, upstream, hls_relay, ua,
                f"{ch.name} (catch-up: {body.catchup_title or 'past programme'})" if catchup else ch.name,
            )
        except (SourceFull, reconcile.ProviderDown, health.ChannelDown) as full:
            # Live, and not a deliberate takeover: before asking anyone to give up a stream
            # (or saying the provider is down), play the same channel from another provider
            # that has one free.
            if catchup or body.takeover_lease_id:
                raise full
            for alt, _why in others:
                if alt.id in skip:
                    continue
                a_src = alt.source
                a_proxied = a_src.mode == "proxy"
                a_upstream = live_url(a_src, alt) if a_proxied else ""
                a_hls = a_proxied and is_hls_url(a_upstream)
                a_ua = user_agent_for(s, a_src)
                try:
                    lease, victim = acquire(a_src, alt, a_proxied, a_upstream, a_hls, a_ua, f"{alt.name} (for {ch.name})")
                except (SourceFull, reconcile.ProviderDown):
                    continue
                why = "full" if isinstance(full, SourceFull) else "down"
                # A channel that isn't working (not its whole provider): named, so the TVs say
                # "US SYFY EAST on SS TV isn't working".
                what = f"{ch.name} on {src.name}" if isinstance(full, health.ChannelDown) else src.name
                fallback = {"source": a_src.name, "from_source": what, "channel": alt.name, "why": why}
                log.info("%s: %s is %s, playing %s from %s", device.name, what, why, alt.name, a_src.name)
                src, ch, proxied, upstream, hls_relay, ua = a_src, alt, a_proxied, a_upstream, a_hls, a_ua
                break
            else:
                if not isinstance(full, health.ChannelDown):
                    raise full
                # None of the others could be had: this one, then (it may be back).
                lease, victim = acquire(src, ch, proxied, upstream, hls_relay, ua, ch.name)
    except SourceFull as e:
        slots.note_full(src.id, src.name, holder_name)
        raise HTTPException(
            409,
            {
                "reason": "full",
                "source": src.name,
                "max_streams": slots.capacity(src.id, src.max_streams) or src.max_streams,
                "in_use": _in_use(e.in_use, device.priority),
                "external": slots.external.get(src.id, 0),
            },
        ) from e
    except TakeoverRefused as e:
        raise HTTPException(403, {"reason": "lower_priority", "device": str(e)}) from e
    except reconcile.ProviderDown as e:
        raise HTTPException(503, {"reason": "provider_down", "source": e.source, "message": str(e)}) from e

    if fallback:
        lease.fallback_from, lease.asked_channel_id, lease.asked_channel_name = asked_src, asked_id, asked_name
    handoff = victim is not None and victim.handed_to == device.id
    if handoff:
        victim = None  # sent here: not a takeover (and nothing to wait for: it's ours now)
    if victim is not None:
        lease.took_over = victim.device_name
    # A catch-up the TV opened itself (not through the server) only stops when that TV does.
    direct_victim = victim is not None and not victim.upstream_url
    if victim is not None and (not proxied or direct_victim):
        # Don't hand out the URL until the other TV has stopped, so the provider never
        # sees more connections than it allows. (Through the proxy the server cuts it off.)
        slots.wait_until_stopped(victim)

    base = str(request.base_url).rstrip("/") + f"/api/v1/streams/{lease.id}"
    if catchup:
        url = f"{base}/catchup.ts" if through_server else past
    elif hls_relay:
        url = f"{base}/hls/index.m3u8"
    elif proxied:
        url = f"{base}/live.ts"
    else:
        url = live_url(src, ch)
    return {
        "lease_id": lease.id,
        "url": url,
        # True when [url] is on this server (the TV adds its token and trusts our certificate).
        "proxied": proxied or (catchup and through_server),
        "user_agent": ua,
        "heartbeat_s": HEARTBEAT_S,
        # "Are you still watching?" was removed: 0 tells apps before 0.8.7 never to ask.
        "idle_timeout_s": 0,
        "took_over": victim.device_name if victim else None,
        "catchup": catchup,
        # Played from another provider because this channel's was full (links.py).
        "fallback": fallback,
    }


class EventIn(BaseModel):
    seq: int
    t: int | None = None  # the TV's clock, ms
    text: str = Field("", max_length=1000)


def record_events(device: Device, events: list[EventIn], device_time_ms: int | None = None) -> None:
    skew = device_time_ms - int(time.time() * 1000) if device_time_ms else None
    tv_events.add(device.id, device.name or device.id, [(e.seq, e.t, e.text) for e in events[:100]], skew)


class EventsIn(BaseModel):
    device_time_ms: int | None = None
    events: list[EventIn] = []


@router.post("/events")
def post_events(body: EventsIn, device: Device = Depends(current_device)) -> dict:
    """Events from a TV that isn't playing anything (so has no heartbeat to carry them)."""
    record_events(device, body.events, body.device_time_ms)
    return {"ok": True}


class BeatIn(BaseModel):
    device_time_ms: int | None = None  # the TV's clock when it sent this
    events: list[EventIn] | None = None  # 0.7.8+


@router.post("/{lease_id}/heartbeat")
def heartbeat(lease_id: str, body: BeatIn | None = None, device: Device = Depends(current_device)) -> dict:
    lease = slots.heartbeat(lease_id, slots.holder_for(lease_id, device.id))
    if body is not None and body.events:
        record_events(device, body.events, body.device_time_ms)
    if lease is None:
        raise HTTPException(404, {"reason": "unknown_lease"})
    if lease.ended_reason:
        detail = {"reason": lease.ended_reason, "by": lease.ended_by}
        if lease.ended_message:
            detail["message"] = lease.ended_message
        raise HTTPException(410, detail)
    # The main picture's heartbeat carries the offer (a second picture's answer isn't read for it).
    second = lease.device_id != device.id
    return {"ok": True, "offer_update": not second and releases.take_offer(device.id)}


@router.delete("/{lease_id}")
def release(lease_id: str, device: Device = Depends(current_device)) -> dict:
    slots.release(lease_id, slots.holder_for(lease_id, device.id))
    return {"ok": True}


@router.get("/{lease_id}/catchup.ts")
async def catchup_stream(lease_id: str, request: Request, device: Device = Depends(current_device)):
    """A past programme, passed through (with seeking where the provider allows it)."""
    lease = slots.get_active(lease_id, slots.holder_for(lease_id, device.id))
    if lease is None or not lease.catchup_title or not lease.upstream_url:
        raise HTTPException(404, {"reason": "unknown_lease"})
    try:
        client = hub.client_for(lease.via_vpn)
    except UpstreamFailed as e:
        raise HTTPException(502, {"reason": "provider_failed", "message": str(e)}) from e
    # This is a connection of its own, which the hub doesn't count: first let go of TVs
    # whose leases have ended (this TV's live channel before, say) and of lingering
    # channels, so the provider never sees more connections than it allows.
    hub.drop_viewers(lambda lid: not slots.is_active(lid), "ended")
    others = sum(1 for x in slots.active(lease.source_id) if (x.catchup_title or not x.upstream_url) and x.id != lease.id)
    hub.make_room(lease.source_id, slots.capacity(lease.source_id, lease.max_streams) - others, keep=None)
    # Uncompressed: the length and ranges passed on are the provider's own.
    headers = {"Accept-Encoding": "identity", **({"User-Agent": lease.user_agent} if lease.user_agent else {})}
    if rng := request.headers.get("range"):
        headers["Range"] = rng
    try:
        up = await client.send(client.build_request("GET", lease.upstream_url, headers=headers), stream=True)
    except httpx.HTTPError as e:
        raise HTTPException(502, {"reason": "provider_failed", "message": type(e).__name__}) from e
    if up.status_code >= 400:
        await up.aclose()
        log.warning("catch-up refused by %s: HTTP %s", lease.source_name, up.status_code)
        raise HTTPException(502, {"reason": "provider_failed", "message": f"The provider said HTTP {up.status_code}"})
    passed = {k: up.headers[k] for k in ("content-length", "content-range") if k in up.headers}
    if "content-length" in up.headers:
        passed["accept-ranges"] = "bytes"  # (some providers send a malformed value)

    async def body():
        checked = time.monotonic()
        try:
            async for chunk in up.aiter_bytes():
                yield chunk
                if time.monotonic() - checked >= 1.0:
                    checked = time.monotonic()
                    if not slots.is_active(lease_id):
                        # Moved on: free the provider connection now. The declared length
                        # rules out ending the response early, and the TV hangs up anyway.
                        await up.aclose()
                        await asyncio.sleep(60)
                        return
        finally:
            await up.aclose()

    return StreamingResponse(body(), status_code=up.status_code, media_type="video/mp2t", headers=passed)


@router.get("/{lease_id}/live.ts")
async def live(lease_id: str, device: Device = Depends(current_device)):
    """Proxy mode: stream a channel to a TV through the server."""
    lease = slots.get_active(lease_id, slots.holder_for(lease_id, device.id))
    if lease is None or not lease.upstream_url or lease.catchup_title:
        raise HTTPException(404, {"reason": "unknown_lease"})
    # Its old connection (a player reconnecting), and TVs whose leases just ended (switched
    # channel, taken over, stopped), let go first so their slots are free for this one.
    hub.drop_viewers(lambda lid: lid == lease_id or not slots.is_active(lid), "ended")
    try:
        up, viewer = await hub.join(
            key=(lease.source_id, lease.channel_id, lease.id),
            url=lease.upstream_url,
            user_agent=lease.user_agent,
            max_streams=slots.capacity(lease.source_id, lease.max_streams) or 1,
            lease_id=lease_id,
            source_name=lease.source_name,
            channel_name=lease.channel_name,
            via_vpn=lease.via_vpn,
        )
    except UpstreamFailed as e:
        raise HTTPException(502, {"reason": "provider_failed", "message": str(e)}) from e

    async def body():
        checked = time.monotonic()
        try:
            while True:
                if viewer.chunks:
                    yield viewer.take()
                elif viewer.closed:
                    return
                else:
                    viewer.wake.clear()
                    try:
                        await asyncio.wait_for(viewer.wake.wait(), 1.0)
                    except asyncio.TimeoutError:
                        pass
                if time.monotonic() - checked >= 1.0:
                    checked = time.monotonic()
                    if not slots.is_active(lease_id):
                        return  # switched channel, taken over or stopped
        finally:
            up.detach(viewer)

    return StreamingResponse(
        body(),
        media_type="video/mp2t",
        # Content-Encoding stops the gzip middleware from buffering video.
        headers={"Cache-Control": "no-store", "Content-Encoding": "identity"},
    )




def _m3u8(text: str) -> Response:
    return Response(text, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})




def ranged(request: Request, data: bytes, media_type: str, headers: dict) -> Response:
    """[data], or the part a Range header asks for (206). Players resume a segment they
    stopped loading (after a seek or stall) with a Range request: answering with the whole
    file again would glue its start onto what they already have."""
    headers = {**headers, "Accept-Ranges": "bytes"}
    spec = request.headers.get("range", "")
    m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", spec)
    if not m or (m.group(1) == "" and m.group(2) == ""):
        return Response(data, media_type=media_type, headers=headers)
    size = len(data)
    if m.group(1) == "":  # the last N bytes
        start, end = max(0, size - int(m.group(2))), size - 1
    else:
        start = int(m.group(1))
        end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    if start >= size or start > end:
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
    return Response(
        data[start:end + 1], status_code=206, media_type=media_type,
        headers={**headers, "Content-Range": f"bytes {start}-{end}/{size}"},
    )




# -- HLS passthrough: proxied channels the provider only offers as HLS ----------------


def _relay_lease(lease_id: str, device: Device) -> Lease:
    lease = slots.get_active(lease_id, slots.holder_for(lease_id, device.id))
    if lease is None or lease.catchup_title or not is_hls_url(lease.upstream_url):
        raise HTTPException(404, {"reason": "unknown_lease"})
    return lease


def _relay(lease: Lease, lease_id: str):
    hub.drop_viewers(lambda lid: lid != lease_id and not slots.is_active(lid), "ended")
    return hub.relay(
        key=(lease.source_id, lease.channel_id, lease.id),
        url=lease.upstream_url,
        user_agent=lease.user_agent,
        max_streams=slots.capacity(lease.source_id, lease.max_streams) or 1,
        lease_id=lease_id,
        source_name=lease.source_name,
        channel_name=lease.channel_name,
        via_vpn=lease.via_vpn,
    )


def _relay_failed(e: RelayError) -> HTTPException:
    if e.status == 404 and str(e) == "unknown file":
        return HTTPException(404, {"reason": "no_such_file"})
    return HTTPException(502, {"reason": "provider_failed", "message": str(e)})


@router.get("/{lease_id}/hls/index.m3u8")
async def relay_index(lease_id: str, device: Device = Depends(current_device)):
    """The provider's playlist, with every link pointing back here. Fetching any of this
    channel's files keeps this TV on it."""
    lease = _relay_lease(lease_id, device)
    try:
        text = await _relay(lease, lease_id).index(prefix="")
    except RelayError as e:
        raise _relay_failed(e) from e
    return Response(text, media_type=MPEGURL, headers={"Cache-Control": "no-store"})


@router.get("/{lease_id}/hls/{rid}")
async def relay_file(request: Request, lease_id: str, rid: str, device: Device = Depends(current_device)):
    lease = _relay_lease(lease_id, device)
    try:
        body, ctype = await _relay(lease, lease_id).resource(rid, prefix="", lease_id=lease_id)
    except RelayError as e:
        raise _relay_failed(e) from e
    if ctype == MPEGURL:
        return Response(body, media_type=ctype, headers={"Cache-Control": "no-store"})
    return ranged(request, body, ctype, {"Cache-Control": "max-age=60", "Content-Encoding": "identity"})


# -- pause buffer (time-shift): see streams/timeshift.py ----------------------------------


def _cant_record(message: str) -> HTTPException:
    return HTTPException(409, {"reason": "cant_record", "message": message})


class PauseIn(BaseModel):
    # Where the TV's picture was when it paused (wall clock, ms). Without it, the recording
    # starts timeshift.PREROLL_S before now.
    at_ms: int | None = None


@router.post("/{lease_id}/pause")
async def pause(lease_id: str, body: PauseIn | None = None, device: Device = Depends(current_device)) -> dict:
    """The TV paused a live channel: record it from (a little before) now, for
    /shift/index.m3u8 to play when the TV carries on. Calling it again while recording
    changes nothing."""
    at_ms = body.at_ms if body is not None else None
    lease = slots.get_active(lease_id, slots.holder_for(lease_id, device.id))
    if lease is None:
        raise HTTPException(404, {"reason": "unknown_lease"})
    rec = timeshift.get(lease_id)
    if rec is not None:
        return rec.response()
    if lease.catchup_title:
        raise _cant_record("A past programme can already be paused and rewound")
    if not lease.upstream_url:
        raise _cant_record("Pausing live TV needs this provider in proxy mode")
    key = (lease.source_id, lease.channel_id, lease.id)
    try:
        if is_hls_url(lease.upstream_url):
            rec = await timeshift.start_hls(lease, _relay(lease, lease_id), at_ms)
        else:
            up = hub.upstreams.get(key)
            if up is None or up.task.done():
                # The TV's own connection has gone (and the channel with it): open it again.
                # This lease already holds the channel's slot, so this is no extra stream.
                up, viewer = await hub.join(
                    key=key, url=lease.upstream_url, user_agent=lease.user_agent,
                    max_streams=slots.capacity(lease.source_id, lease.max_streams) or 1,
                    lease_id=lease_id, source_name=lease.source_name, channel_name=lease.channel_name,
                    via_vpn=lease.via_vpn,
                )
                try:
                    rec = await timeshift.start_ts(lease, up, at_ms)
                finally:
                    up.detach(viewer)
            else:
                rec = await timeshift.start_ts(lease, up, at_ms)
    except timeshift.CantRecord as e:
        raise _cant_record(str(e)) from e
    except UpstreamFailed as e:
        raise _cant_record(f"The channel stopped: {e}") from e
    if not slots.is_active(lease_id):
        rec.stop()  # the lease ended while we were starting
        raise HTTPException(404, {"reason": "unknown_lease"})
    return rec.response()


def _recording(lease_id: str, device: Device) -> timeshift.Recording:
    if slots.get_active(lease_id, slots.holder_for(lease_id, device.id)) is None:
        raise HTTPException(404, {"reason": "unknown_lease"})
    rec = timeshift.get(lease_id)
    if rec is None:
        raise HTTPException(404, {"reason": "not_recording"})
    return rec


@router.get("/{lease_id}/shift/index.m3u8")
async def shift_playlist(lease_id: str, device: Device = Depends(current_device)):
    """The recording so far. Just after the pause, waits for its first segment."""
    rec = _recording(lease_id, device)
    if not rec.segs and not rec.finished:
        try:
            await asyncio.wait_for(rec.ready.wait(), timeshift.FIRST_SEGMENT_WAIT_S)
        except asyncio.TimeoutError:
            pass  # an empty playlist (no ENDLIST): the player asks again
    return _m3u8(rec.playlist())


@router.get("/{lease_id}/shift/seg/{seq}.ts")
async def shift_segment(request: Request, lease_id: str, seq: int, device: Device = Depends(current_device)):
    rec = _recording(lease_id, device)
    if not rec.has(seq):
        raise HTTPException(404, {"reason": "no_such_segment"})
    try:
        data = await asyncio.to_thread(rec.path(seq).read_bytes)
    except OSError:
        raise HTTPException(404, {"reason": "no_such_segment"}) from None  # trimmed meanwhile
    return ranged(request, data, "video/mp2t", {"Cache-Control": "max-age=3600", "Content-Encoding": "identity"})
