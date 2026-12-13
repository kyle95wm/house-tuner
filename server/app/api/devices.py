"""TV pairing: register, show a code, wait for approval in the admin UI."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..auth import current_device, format_code, new_pairing_code, sha256
from ..db import get_session, session_scope
from ..streams import remote
from ..models import Device, utcnow

router = APIRouter(prefix="/api/v1/devices", tags=["devices"])


class RegisterIn(BaseModel):
    device_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9-]+$")
    claim_secret: str = Field(min_length=16, max_length=128)
    model: str = Field(default="", max_length=100)
    android_version: str = Field(default="", max_length=20)
    app_version: str = Field(default="", max_length=30)
    # The check code of the certificate the TV was given, when it found this server by
    # itself (see tls.check_code). Empty for TVs built with the certificate inside.
    cert_check: str = Field(default="", max_length=12)


# Check codes pending TVs reported, by device ID, for the admin page (in memory: they're
# only needed while a TV waits for approval, and it reports again every few seconds).
seen_checks: dict[str, str] = {}


@router.post("/register")
def register(body: RegisterIn, s: Session = Depends(get_session)) -> dict:
    """Called on first launch and then polled every few seconds until approved.

    Replies:
      {"status": "pending",  "pairing_code": "K7Q-2M4"}
      {"status": "approved", "token": "...", "name": "Living Room"}   (token sent once)
      {"status": "revoked"}
    If an approved TV calls again without having a token (app data lost, or the
    reply was lost), it goes back to pending with a new code to approve again.
    """
    device = s.get(Device, body.device_id)
    if device is None:
        device = Device(
            id=body.device_id,
            claim_hash=sha256(body.claim_secret),
            pairing_code=new_pairing_code(s),
            status="pending",
        )
        s.add(device)
    elif device.claim_hash != sha256(body.claim_secret):
        raise HTTPException(403, {"reason": "claim_mismatch"})

    device.model = body.model
    device.android_version = body.android_version
    device.app_version = body.app_version
    device.last_seen_at = utcnow()
    if body.cert_check:
        seen_checks[device.id] = body.cert_check.upper()

    if device.status == "revoked":
        return {"status": "revoked"}
    if device.status == "approved":
        if device.token_pending:
            token, device.token_pending = device.token_pending, None
            return {"status": "approved", "token": token, "name": device.name}
        device.status = "pending"
        device.token_hash = None
        device.pairing_code = new_pairing_code(s)
    return {"status": "pending", "pairing_code": format_code(device.pairing_code)}


@router.get("/me")
def me(device: Device = Depends(current_device)) -> dict:
    return {"id": device.id, "name": device.name, "priority": device.priority}


@router.get("/listen")
async def listen(
    request: Request,
    authorization: str = Header(default=""),
    x_app_version: str = Header(default=""),
    x_local_ip: str = Header(default=""),
    wait: float = remote.LISTEN_WAIT_S,
) -> dict:
    """Send to TV: held open up to 25 s while House Tuner is open on the TV.

    Replies {"command": null} (ask again) or {"command": {"type": "play", "channel_id",
    "takeover_lease_id", "from"}}: play that channel, taking over that stream.
    """

    def who() -> str:
        # Its own short session: nothing of the database stays open while this waits.
        with session_scope() as s:
            return current_device(request, authorization, x_app_version, x_local_ip, x_silent_update="", s=s).id

    device_id = await run_in_threadpool(who)
    return {"command": await remote.listen(device_id, max(0.0, min(wait, remote.LISTEN_WAIT_S)))}
