"""Logins for other apps, like TiviMate (see other_apps.py). Each is a Device with the model
OTHER_APP: its pairing code is the username, and its token_hash is the password's."""

from __future__ import annotations

import hashlib
import os
import secrets

from sqlalchemy.orm import Session

from .auth import new_pairing_code
from .models import Device, utcnow

OTHER_APP = "Other app"  # Device.model of these logins
PORT = int(os.environ.get("OTHER_APPS_PORT") or "8790")

_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # easy to type with a remote


def password_hash(password: str) -> str:
    # The prefix (never in a TV's token_hash) keeps it from working as a TV's token.
    return "xc:" + hashlib.sha256(password.encode()).hexdigest()[:61]


def set_password(d: Device) -> str:
    """Give a login a new password, and return it (only its hash is kept)."""
    password = "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(12))
    d.token_hash = password_hash(password)
    return password


def create_login(s: Session, name: str) -> tuple[Device, str]:
    d = Device(id=f"app-{secrets.token_hex(12)}", claim_hash="", pairing_code=new_pairing_code(s), status="approved",
               name=name[:100], priority=50, model=OTHER_APP, approved_at=utcnow())
    password = set_password(d)
    s.add(d)
    s.flush()
    return d, password


def username_of(d: Device) -> str:
    return d.pairing_code.lower()
