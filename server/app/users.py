"""Admin accounts: password hashing, permissions and the audit log.

Each person signs in with their own username and password. Owners can do everything;
everyone else has a set of permissions, checked on every admin page and form action."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import session_scope
from .models import AuditEntry, User, utcnow

# key: (label, what it covers). Owners have all of these plus accounts and settings.
PERMISSIONS: dict[str, tuple[str, str]] = {
    "watch": ("Watch in a browser", "Watch live TV on a phone or computer at home (/watch)"),
    "favourites": ("Favourites", "Create, rename, reorder and delete the household's favourite groups and their channels. Not needed for someone's own lists: they can always manage those"),
    "now_playing": ("Now playing", "See what each TV is watching"),
    "stop_streams": ("Stop streams", "Stop a TV's stream, with a message"),
    "recordings": ("Recordings", "Delete recordings, and stop someone else's. Not needed to record, watch recordings or stop your own"),
    "vpn": ("VPN", "Change the VPN's country and city, and reconnect it"),
    "lineup": ("Lineup", "Show or hide categories and channels, and pick channels' guides"),
    "tvs": ("Devices", "Approve pairing codes, rename TVs and browsers, set priority and updates, revoke"),
    "sources": ("Sources", "Add, edit, refresh and delete sources (logins stay hidden: owners only)"),
}

PRESETS: dict[str, tuple[str, list[str]]] = {
    "family": ("Family", ["watch", "favourites", "now_playing", "stop_streams", "vpn"]),
    "viewer": ("Viewer", ["watch", "now_playing"]),
}

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,39}$")
MIN_PASSWORD = 8
FIRST_OWNER = "admin"

# scrypt: N=2^15, r=8, p=1 (about 32 MB and ~50 ms per check).
_N, _R, _P = 2**15, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, maxmem=64 * 1024 * 1024)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, want = stored.split("$")
        if kind != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                            maxmem=64 * 1024 * 1024)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), want)


_DUMMY = None


def _burn_time(password: str) -> None:
    """Same work as a real check, so a wrong username takes as long as a wrong password."""
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password(secrets.token_hex(8))
    check_password(password, _DUMMY)


def perms_of(user: User | None) -> set[str]:
    if user is None or not user.active:
        return set()
    if user.owner:
        return set(PERMISSIONS) | {"owner"}
    return {p for p in user.permissions.split(",") if p in PERMISSIONS}


def can(user: User | None, perm: str) -> bool:
    return perm in perms_of(user)


def password_problem(password: str) -> str | None:
    if len(password) < MIN_PASSWORD:
        return f"Passwords need at least {MIN_PASSWORD} characters."
    if len(password) > 200:
        return "That password is too long."
    return None


def ensure_first_owner() -> None:
    """On upgrade from the single admin password: make it the first owner's password
    (username 'admin'). Also a way back in if every owner was removed or disabled."""
    password = get_settings().admin_password
    with session_scope() as s:
        if s.scalar(select(func.count()).select_from(User).where(User.owner.is_(True), User.active.is_(True))):
            return
        if not password:
            return
        user = s.scalar(select(User).where(User.username == FIRST_OWNER))
        if user is None:
            s.add(User(username=FIRST_OWNER, name="Owner", password_hash=hash_password(password), owner=True))
        else:
            user.owner, user.active = True, True
            user.password_hash = hash_password(password)
            user.session_version += 1
        s.add(AuditEntry(username="server", what=f"Owner account '{FIRST_OWNER}' set up from ADMIN_PASSWORD"))


# ---- sign-in throttling ---------------------------------------------------------------

@dataclass
class _Tries:
    count: int = 0
    first: float = 0.0


_tries: dict[str, _Tries] = {}
MAX_TRIES = 5  # per address and username
# Per address, whatever the username: stops one address trying a few passwords on every
# account. Well above what a household sharing one address gets wrong in 10 minutes, and
# anyone there able to reach it could already lock each username out with 5 tries.
MAX_TRIES_PER_IP = 20
WINDOW_S = 600
_MAX_KEYS = 10_000  # so a flood of usernames can't grow _tries without end


def ip_key(ip: str) -> str:
    return f"ip:{ip}"


def throttled(key: str) -> bool:
    t = _tries.get(key)
    limit = MAX_TRIES_PER_IP if key.startswith("ip:") else MAX_TRIES
    return bool(t and t.count >= limit and time.monotonic() - t.first < WINDOW_S)


def _prune(now: float) -> None:
    for key in [k for k, t in _tries.items() if now - t.first >= WINDOW_S]:
        del _tries[key]
    if len(_tries) > _MAX_KEYS:  # all still counting: the oldest go first
        for key in sorted(_tries, key=lambda k: _tries[k].first)[: len(_tries) - _MAX_KEYS]:
            del _tries[key]


def note_failure(key: str) -> None:
    now = time.monotonic()
    _prune(now)
    t = _tries.get(key)
    if t is None:
        _tries[key] = _Tries(1, now)
    else:
        t.count += 1


def clear_failures(key: str) -> None:
    _tries.pop(key, None)


def authenticate(s: Session, username: str, password: str) -> User | None:
    user = s.scalar(select(User).where(User.username == username.strip().lower()))
    if user is None or not user.active:
        _burn_time(password)
        return None
    if not check_password(password, user.password_hash):
        return None
    user.last_login_at = utcnow()
    return user


# ---- audit log ------------------------------------------------------------------------

KEEP_AUDIT = 2000


def audit(s: Session, user: User | None, what: str, by: str = "") -> None:
    """[by]: who did it, when that's not an account (a TV)."""
    s.add(AuditEntry(user_id=user.id if user else None, username=user.display if user else by, what=what[:500]))
    n = s.scalar(select(func.count()).select_from(AuditEntry)) or 0
    if n > KEEP_AUDIT + 100:
        cutoff = s.scalar(select(AuditEntry.id).order_by(AuditEntry.id.desc()).offset(KEEP_AUDIT).limit(1))
        if cutoff:
            s.execute(delete(AuditEntry).where(AuditEntry.id <= cutoff))


def recent_audit(s: Session, limit: int = 30) -> list[AuditEntry]:
    return list(s.scalars(select(AuditEntry).order_by(AuditEntry.id.desc()).limit(limit)))
