"""Device tokens (TV app) and the admin session (web UI)."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import get_session
from .models import Device, utcnow

# No 0/O/1/I/L, so codes are easy to read off a TV across the room.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_pairing_code(s: Session) -> str:
    while True:
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        if s.scalar(select(Device).where(Device.pairing_code == code)) is None:
            return code


def format_code(code: str) -> str:
    return f"{code[:3]}-{code[3:]}"


def new_token() -> str:
    return secrets.token_urlsafe(32)


def _valid_ip(value: str) -> str:
    """Keep only a well-formed IP address (the TV reports its own LAN address)."""
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return ""


def current_device(
    request: Request,
    authorization: str = Header(default=""),
    x_app_version: str = Header(default=""),
    x_local_ip: str = Header(default=""),
    x_silent_update: str = Header(default=""),
    s: Session = Depends(get_session),
) -> Device:
    """Dependency for TV API routes: a valid bearer token of an approved device."""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, {"reason": "no_token"})
    device = s.scalar(select(Device).where(Device.token_hash == sha256(token)))
    if device is None:
        raise HTTPException(401, {"reason": "unknown_token"})
    if device.status != "approved":
        raise HTTPException(401, {"reason": device.status})
    device.last_seen_at = utcnow()
    device.last_ip = request.client.host if request.client else ""
    if x_app_version:
        device.app_version = x_app_version[:30]
    if x_local_ip:
        device.local_ip = _valid_ip(x_local_ip)
    if x_silent_update:
        device.silent_update = x_silent_update.strip()[:30]
    return device


# ---- admin -------------------------------------------------------------------


class AdminRequired(Exception):
    """Raised for admin pages without a session; main.py redirects to the login page."""


class Forbidden(Exception):
    """Signed in, but without the permission this page or action needs (main.py shows a page)."""

    def __init__(self, perms: tuple[str, ...]):
        super().__init__(perms)
        self.perms = perms


def current_user(request: Request):
    """The signed-in admin user, or None (cached on the request)."""
    from .db import session_scope
    from .models import User

    if "user" in request.state._state:
        return request.state.user
    user = None
    uid = request.session.get("uid")
    if uid:
        with session_scope() as s:
            u = s.get(User, uid)
            if u is not None and u.active and u.session_version == request.session.get("uv"):
                user = u
    request.state.user = user
    return user


def require_admin(request: Request) -> None:
    if current_user(request) is None:
        raise AdminRequired()


def need(*perms: str):
    """Dependency: the signed-in user has at least one of [perms] ('owner' for owners only)."""
    from .users import can

    def check(request: Request) -> None:
        user = current_user(request)
        if user is None:
            raise AdminRequired()
        if not any(can(user, p) for p in perms):
            raise Forbidden(perms)

    return check


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(16)
        request.session["csrf"] = token
    return token


def check_csrf(request: Request, submitted: str) -> None:
    expected = request.session.get("csrf", "")
    if not expected or not hmac.compare_digest(expected, submitted or ""):
        raise HTTPException(400, "Form expired. Go back, reload the page and try again.")
