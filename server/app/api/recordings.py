"""Recordings on the TVs: list, book, stop, delete and play them. Who may do what is in
app/recordings.py, the same as in a browser.

    GET    /api/v1/recordings                    {on, recording, scheduled, done, failed}
    POST   /api/v1/recordings                    {channel_id, programme_start | minutes, anyway}
                                                 409 {reason: clash, message}: ask, then send anyway
                                                 (with programme_start: before_min, after_min and
                                                 from_start too)
    POST   /api/v1/recordings/{id}/times         {before_min, after_min, anyway}: start earlier, end later
    POST   /api/v1/recordings/{id}/stop          cancel one coming up, or end one being made
    DELETE /api/v1/recordings/{id}
    GET    /api/v1/recordings/{id}/index.m3u8    play it: byte ranges of video.ts beside it

Playing one uses no provider's stream, so there's no lease and no heartbeat.
"""

from __future__ import annotations

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import nas, recordings
from ..auth import current_device
from ..db import get_session
from ..lineup import visible_channels_stmt
from ..models import Device, Recording, SourceChannel
from ..streams import recorder, recplay
from ..users import audit

router = APIRouter(prefix="/api/v1/recordings", tags=["recordings"], dependencies=[Depends(current_device)])


class RecordIn(BaseModel):
    channel_id: int
    programme_start: int | None = None  # a programme from the guide...
    minutes: int | None = Field(None, ge=1, le=recordings.MAX_HOURS * 60)  # ...or from now, for this long
    # How many minutes before the programme it starts, and after it ends (None: the usual).
    before_min: int | None = Field(None, ge=0, le=recordings.MAX_BEFORE_MIN)
    after_min: int | None = Field(None, ge=0, le=recordings.MAX_AFTER_MIN)
    # A programme that has begun: its start too, from catch-up once the recording is over.
    from_start: bool = False
    anyway: bool = False  # said yes to recording more at once than the provider sends


class TimesIn(BaseModel):
    before_min: int = Field(ge=0, le=recordings.MAX_BEFORE_MIN)
    after_min: int = Field(ge=0, le=recordings.MAX_AFTER_MIN)
    anyway: bool = False


def _get(s: Session, device: Device, rec_id: int) -> Recording:
    r = recordings.get(s, device, rec_id) if recordings.on() else None
    if r is None:
        raise HTTPException(404, {"reason": "no_such_recording", "message": "That recording isn't there any more"})
    return r


@router.get("")
def listing(device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    if not recordings.on():
        return {"on": False, "recording": [], "scheduled": [], "done": [], "failed": []}
    return {"on": True, **recordings.listing(s, device)}


@router.post("")
def record(body: RecordIn, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    ch = s.scalar(visible_channels_stmt(device.user_id).where(SourceChannel.id == body.channel_id))
    if ch is None:
        raise HTTPException(404, {"reason": "no_such_channel", "message": "That channel isn't there any more"})
    try:
        if body.programme_start is not None:
            r = recordings.book_programme(s, device, ch, body.programme_start, body.anyway, body.before_min, body.after_min,
                                          body.from_start)
        elif body.minutes is not None:
            r = recordings.book_minutes(s, device, ch, body.minutes, body.anyway)
        else:
            raise recordings.CantBook("Say what to record")
    except recordings.CantBook as e:
        raise HTTPException(400, {"reason": "cant", "message": str(e)}) from e
    except recordings.Clash as e:
        raise HTTPException(409, {"reason": "clash", "message": str(e)}) from e
    audit(s, None, f"Recording booked: {r.title} ({ch.name})", by=recordings.name(device))
    return {"recording": recordings.info(r, device)}


@router.post("/{rec_id}/times")
def times(rec_id: int, body: TimesIn, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    r = _get(s, device, rec_id)
    if not recordings.may_stop(device, r) and r.state in recordings.ACTIVE:
        raise HTTPException(403, {"reason": "not_yours", "message": (
            f"{r.asked_by or 'Someone else'} asked for this one, so it can't be changed from this TV")})
    try:
        recordings.change_times(s, device, r, body.before_min, body.after_min, body.anyway)
    except recordings.CantBook as e:
        raise HTTPException(400, {"reason": "cant", "message": str(e)}) from e
    except recordings.Clash as e:
        raise HTTPException(409, {"reason": "clash", "message": str(e)}) from e
    audit(s, None, f"Recording's times changed: {r.title} ({r.channel_name})", by=recordings.name(device))
    return {"recording": recordings.info(r, device)}


@router.post("/{rec_id}/stop")
def stop(rec_id: int, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    r = _get(s, device, rec_id)
    if r.state not in recordings.ACTIVE:
        return {"ok": True}
    if not recordings.may_stop(device, r):
        raise HTTPException(403, {"reason": "not_yours", "message": (
            f"{r.asked_by or 'Someone else'} asked for this one, so it can't be stopped from this TV")})
    by = recordings.name(device)
    audit(s, None, f"Recording {'cancelled' if r.state == 'scheduled' else 'stopped'}: {r.title} ({r.channel_name})", by=by)
    s.commit()  # stop() has a session of its own
    recorder.stop(rec_id, by=by)
    return {"ok": True}


@router.delete("/{rec_id}")
def delete(rec_id: int, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    r = _get(s, device, rec_id)
    if r.state in recordings.ACTIVE:
        raise HTTPException(409, {"reason": "active", "message": "It's still being recorded"})
    if not recordings.may_delete(device, r):
        raise HTTPException(403, {"reason": "no_permission", "message": "This TV can't delete recordings"})
    what = f"Recording deleted: {r.title} ({r.channel_name})"
    if not recordings.delete(s, r):
        raise HTTPException(409, {"reason": "stuck", "message": "The server couldn't delete its file"})
    audit(s, None, what, by=recordings.name(device))
    return {"ok": True}


def _open(s: Session, device: Device, rec_id: int):
    try:
        return recordings.opened(_get(s, device, rec_id), device.id)
    except recordings.NotThere as e:
        raise HTTPException(e.status, {"reason": "nothing_yet" if e.status == 404 else "nas_off", "message": str(e)}) from e


@router.get("/{rec_id}/index.m3u8")
def playlist(rec_id: int, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> Response:
    """As it was sent, Dolby and all: the TVs play it like the channel itself."""
    _, segs, _, finished = _open(s, device, rec_id)
    return Response(recplay.video_playlist(segs, finished), media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-store"})


@router.get("/{rec_id}/video.ts")
async def video(rec_id: int, request: Request, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> Response:
    """The file itself: players ask for a segment's range of it."""
    path, _, _, _ = await anyio.to_thread.run_sync(_open, s, device, rec_id)
    return await nas.video(path, request)
