"""/watch: live TV in a browser, for phones and computers at home.

Signing in uses the admin page's accounts; the "watch" permission lets someone in. Each
browser (per person) is a device of its own on the Devices page (Browsers tab), named after the person and
the browser, with a priority like a TV's, so it takes part in stream limits and takeovers
the same way. Its streams come from app/streams/webplay.py.

Browsers use port 8789, whose certificate is signed by House Tuner Home (see app/tls.py);
http://<server>:8788/watch explains how to install that once, then sends people here.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from pathlib import Path

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer
from urllib.parse import urlparse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, selectinload

from .. import badges, nas, recordings, scores, sports, standby
from ..admin.routes import STATIC_VERSION
from ..api.epg import grid as epg_grid
from ..api.epg import now_next as epg_now_next
from ..auth import Forbidden, csrf_token, current_user
from ..config import get_settings
from ..db import get_session, get_setting, session_scope, set_setting
from ..lineup import (FavouriteError, available, fav_label, has_own_lists, lists_owner, may_manage_lists, ordered_fav_groups,
                      set_membership, source_ids_for, visible_channels_stmt)
from ..models import Device, FavGroup, Recording, Source, SourceChannel, User, utcnow
from ..streams import health, reconcile, recorder, recplay, remote, webplay
from ..api.streams import _relay as relay_for, _relay_failed, ranged
from ..streams.catchup import CatchupError, catchup_url
from ..streams.hls_relay import MPEGURL, RelayError, is_hls_url
from ..streams.watching import others_watching
from ..streams.server_tune import tune_live
from ..streams.slots import HEARTBEAT_S, SECOND_PICTURE, Lease, SourceFull, TakeoverRefused, slots
from ..useragents import user_agent_for
from ..users import audit, can, perms_of

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE))
templates.env.globals["static_v"] = STATIC_VERSION


def _watch_version() -> str:
    h = hashlib.sha256()
    for f in sorted((HERE / "static").glob("*")):
        h.update(f.name.encode()); h.update(f.read_bytes())
    return h.hexdigest()[:10]


templates.env.globals["watch_v"] = _watch_version()

TV_PORT = int(os.environ.get("TV_PORT", "8787"))
COOKIE = "housetuner_watch"
MAX_LIST = 2000

log = logging.getLogger(__name__)
router = APIRouter(prefix="/watch", include_in_schema=False)


# ---- who is watching ---------------------------------------------------------------


def browser_name(ua: str) -> str:
    """"Safari on iPhone", "Chrome on Windows"... from the User-Agent."""
    if "iPhone" in ua:
        where = "iPhone"
    elif "iPad" in ua:
        where = "iPad"
    elif "Android" in ua:
        where = "Android"
    elif "Mac OS X" in ua or "Macintosh" in ua:
        where = "Mac"
    elif "Windows" in ua:
        where = "Windows"
    elif "CrOS" in ua:
        where = "Chromebook"
    elif "Linux" in ua:
        where = "Linux"
    else:
        where = ""
    if "Edg/" in ua or "EdgA/" in ua or "EdgiOS/" in ua:
        what = "Edge"
    elif "Firefox/" in ua or "FxiOS/" in ua:
        what = "Firefox"
    elif "CriOS/" in ua or ("Chrome/" in ua and "Chromium" not in ua):
        what = "Chrome"
    elif "Safari/" in ua:
        what = "Safari"
    else:
        what = "a browser"
    return f"{what} on {where}" if where else what


class Viewer:
    def __init__(self, user: User, device: Device, cookie: str | None, secure: bool):
        self.user = user
        self.device = device
        self.new_cookie = cookie
        self.secure = secure


def _user(request: Request) -> User:
    user = current_user(request)
    if user is None:
        raise HTTPException(401, {"reason": "signed_out"})
    if not can(user, "watch"):
        raise HTTPException(403, {"reason": "no_permission"})
    return user


def viewer(request: Request, s: Session = Depends(get_session)) -> Viewer:
    """The signed-in person and this browser's device (made on first use)."""
    user = _user(request)
    raw = request.cookies.get(COOKIE, "")
    cookie = raw if re.fullmatch(r"[A-Za-z0-9_-]{16,40}", raw) else None
    new = None
    if cookie is None:
        cookie = new = secrets.token_urlsafe(18)
    device_id = f"web-{user.id}-{cookie}"[:64]
    d = s.get(Device, device_id)
    if d is None:
        ua = request.headers.get("user-agent", "")
        # The page asks for several things at once when it opens: whichever comes first makes it.
        s.execute(insert(Device).values(
            id=device_id, claim_hash="", pairing_code="", status="approved", user_id=user.id,
            name=f"{user.display} · {browser_name(ua)}"[:100], priority=50,
            model="Web browser", app_version=browser_name(ua)[:30], approved_at=utcnow(),
        ).on_conflict_do_nothing())
        s.commit()
        d = s.get(Device, device_id)
    if d.status != "approved":
        raise HTTPException(403, {"reason": "revoked"})
    # The page asks often (heartbeats, segments): note it at most once a minute.
    now = utcnow()
    seen = d.last_seen_at.replace(tzinfo=now.tzinfo) if d.last_seen_at and d.last_seen_at.tzinfo is None else d.last_seen_at
    if seen is None or (now - seen).total_seconds() > 60:
        d.last_seen_at = now
        d.last_ip = request.client.host if request.client else ""
    return Viewer(user, d, new, request.url.scheme == "https")


def _check_csrf(request: Request, token: str | None = None) -> None:
    expected = request.session.get("csrf", "")
    got = token or request.headers.get("x-csrf", "")
    if not expected or not hmac.compare_digest(expected, got):
        raise HTTPException(400, {"reason": "csrf"})


def _json(data: dict, v: Viewer, status: int = 200) -> JSONResponse:
    resp = JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})
    if v.new_cookie:
        resp.set_cookie(COOKIE, v.new_cookie, max_age=2 * 365 * 86400, httponly=True, samesite="lax", secure=v.secure)
    return resp


# ---- moving between the main server and the backup -----------------------------------
#
# When the main server stops answering, the page moves to the backup by itself (and back
# again later). The backup can't read the main server's cookies, so the page carries a
# signed "handoff": who is signed in and which browser this is. Both servers sign and check
# it with the same key, kept in the database, which the backup copies from the main server.

HANDOFF_KEY = "web_handoff_key"
HANDOFF_MAX_AGE_S = 24 * 3600


def _handoff_signer(s: Session) -> URLSafeTimedSerializer | None:
    key = get_setting(s, HANDOFF_KEY)
    if not key and not standby.is_standby():
        key = secrets.token_urlsafe(32)
        set_setting(s, HANDOFF_KEY, key)
    return URLSafeTimedSerializer(key, salt="housetuner-watch-handoff") if key else None


def other_server(request: Request) -> str:
    """The other server's /watch origin (main <-> backup), or "" if there isn't one."""
    if forced := os.environ.get("WATCH_OTHER_URL"):  # only for trying it out on one computer
        return forced.rstrip("/")
    st = get_settings()
    host = urlparse(st.primary_url if standby.is_standby() else st.standby_url).hostname
    return f"https://{host}:8789" if host else ""


def handoff_token(s: Session, user: User, cookie: str) -> str:
    signer = _handoff_signer(s)
    return signer.dumps({"u": user.id, "v": user.session_version, "c": cookie}) if signer else ""


# ---- the page ------------------------------------------------------------------------


def show_admin_link(s: Session, user: User) -> bool:
    """Whether the admin pages have anything for [user] beyond the Overview and their own
    account: another permission, or lists of their own to manage."""
    return bool(perms_of(user) - {"watch"}) or has_own_lists(s, user.id)


@router.get("")
def page(request: Request):
    host = request.url.hostname or "localhost"
    if request.url.port == TV_PORT:
        # The TVs' certificate isn't one browsers accept: the setup page explains.
        return RedirectResponse(f"http://{host}:8788/watch", status_code=303)
    user = current_user(request)
    if user is None:
        request.session["next"] = "/watch"
        return RedirectResponse("/admin/login", status_code=303)
    if not can(user, "watch"):
        raise Forbidden(("watch",))
    raw = request.cookies.get(COOKIE, "")
    cookie = raw if re.fullmatch(r"[A-Za-z0-9_-]{16,40}", raw) else secrets.token_urlsafe(18)
    with session_scope() as s:
        token = handoff_token(s, user, cookie)
        admin_link = show_admin_link(s, user)
    resp = templates.TemplateResponse(
        request, "watch.html",
        {"csrf": csrf_token(request), "me": user, "heartbeat_s": HEARTBEAT_S, "admin_link": admin_link,
         "is_standby": standby.is_standby(), "other": other_server(request), "handoff": token,
         "recordings": recordings.on()},
        headers={"Cache-Control": "no-store"},
    )
    if cookie != raw:
        resp.set_cookie(COOKIE, cookie, max_age=2 * 365 * 86400, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https")
    return resp


def _from_other_server(request: Request) -> bool:
    """Whether a handoff was posted by our own pages: the other server's /watch, or this one.
    Browsers always send Origin with a form POST; without one it's not a browser (tests,
    scripts), which a sign-in trick on another site can't use anyway."""
    origin = request.headers.get("origin")
    if origin is None:
        return True
    got = urlparse(origin)
    if not got.hostname:  # "null": a sandboxed page or a no-referrer one
        return False
    if got.hostname == request.url.hostname:
        return True
    other = other_server(request)
    return bool(other) and (got.scheme, got.netloc) == (urlparse(other).scheme, urlparse(other).netloc)


def _confirm_handoff(request: Request, name: str, me: User | None, form) -> Response:
    """Ask before signing in: a handoff from somewhere else could be another site signing
    this browser in to someone else's account (to see what's watched on it)."""
    from markupsafe import escape

    fields = "".join(
        f'<input type="hidden" name="{k}" value="{escape(str(form.get(k, "")))}">' for k in ("token", "play", "why"))
    already = f" You're signed in here as {escape(me.display)} now." if me is not None else ""
    html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>House Tuner</title>
<style>body{{font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem;line-height:1.5}}
button{{font:inherit;padding:.5rem 1rem}}</style></head><body>
<h1>Watch as {escape(name)}?</h1>
<p>A link or page asked to sign this browser in to House Tuner as {escape(name)}.{already}
Only continue if you meant to.</p>
<form method="post" action="/watch/handoff">
<input type="hidden" name="csrf" value="{escape(csrf_token(request))}">
<input type="hidden" name="confirm" value="1">{fields}
<button>Continue as {escape(name)}</button> <a href="/watch">Cancel</a>
</form></body></html>"""
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-store"})


@router.post("/handoff")
async def handoff(request: Request):
    """Arriving from the other server: sign in as the same person, with the same browser
    (so it's the same device, with its name and priority), then open the player."""
    form = await request.form()
    token = str(form.get("token", ""))
    play = str(form.get("play", ""))
    why = str(form.get("why", ""))
    confirmed = str(form.get("confirm", "")) == "1"
    if confirmed:
        _check_csrf(request, str(form.get("csrf", "")))
    with session_scope() as s:
        signer = _handoff_signer(s)
        try:
            data = signer.loads(token, max_age=HANDOFF_MAX_AGE_S) if signer else None
        except BadSignature:
            data = None
        user = s.get(User, data.get("u")) if isinstance(data, dict) else None
        if user is None or not user.active or user.session_version != data.get("v") or not can(user, "watch"):
            # Not good here (e.g. the backup hasn't copied the key yet): sign in by hand.
            request.session["next"] = "/watch"
            return RedirectResponse("/admin/login", status_code=303)
        me = current_user(request)
        if not confirmed and (not _from_other_server(request) or (me is not None and me.id != user.id)):
            return _confirm_handoff(request, user.display, me, form)
        request.session.clear()
        request.session["uid"], request.session["uv"] = user.id, user.session_version
    q = "&".join(f"{k}={v}" for k, v in (("play", play), ("why", why)) if re.fullmatch(r"[a-z0-9]{1,12}", v))
    resp = RedirectResponse("/watch" + (f"?{q}" if q else ""), status_code=303)
    cookie = str(data.get("c", ""))
    if re.fullmatch(r"[A-Za-z0-9_-]{16,40}", cookie):
        resp.set_cookie(COOKIE, cookie, max_age=2 * 365 * 86400, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https")
    return resp


@router.get("/api/handoff")
def fresh_handoff(request: Request, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    """A new handoff for the page to keep (they last a day)."""
    cookie = request.cookies.get(COOKIE, "") or (v.new_cookie or "")
    return _json({"token": handoff_token(s, v.user, cookie), "other": other_server(request)}, v)


@router.get("/api/channel/{channel_id}")
def one_channel(channel_id: int, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    c = s.scalar(visible_channels_stmt(v.device.user_id).where(SourceChannel.id == channel_id).options(selectinload(SourceChannel.source)))
    if c is None:
        raise HTTPException(404, {"reason": "no_such_channel"})
    return _json(_channel_json(c), v)


# ---- lists and channels --------------------------------------------------------------


@router.get("/api/lists")
def lists(v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    counts = dict(s.execute(
        visible_channels_stmt(v.device.user_id).with_only_columns(SourceChannel.category_id, func.count())
        .group_by(SourceChannel.category_id)
    ).all())
    providers = []
    for src in s.scalars(
        select(Source).where(Source.enabled.is_(True), available(v.device.user_id)).options(selectinload(Source.categories))
        .order_by(Source.sort, Source.name)
    ):
        cats = [{"id": c.id, "name": c.name, "count": counts[c.id]}
                for c in src.categories if c.present and not c.excluded and counts.get(c.id)]
        if cats:
            providers.append({"id": src.id, "name": src.name, "categories": cats})
    visible = set(s.scalars(visible_channels_stmt(v.device.user_id).with_only_columns(SourceChannel.id)))
    favourites = []
    for g, label in _fav_lists(s, v):
        n = sum(1 for m in g.members if m.channel_id in visible)
        if n:
            favourites.append({"id": g.id, "label": label, "count": n})
    return _json({"providers": providers, "favourites": favourites,
                  "device": {"name": v.device.name, "priority": v.device.priority}}, v)


def _fav_lists(s: Session, v: Viewer) -> list[tuple[FavGroup, str]]:
    """The lists this browser shows that hold channels, in order, each with its label: a folder's
    groups as "Provider · Folder › Group" (folders themselves hold no channels)."""
    groups = ordered_fav_groups(s, lists_owner(s, v.device))
    sources = source_ids_for(s, v.device.user_id)
    folders = {g.id: g.name for g in groups if g.folder}
    out = []
    for g in groups:
        if (g.source_id is not None and g.source_id not in sources) or g.folder:
            continue
        label = fav_label(g)
        if g.parent_id in folders:
            label = f"{g.source.name} · {folders[g.parent_id]} › {g.name}"
        out.append((g, label))
    return out


# ---- the star: adding the channel being watched to favourites -------------------------
#
# The same lists the page shows (the account's own once it has them, else the household's),
# with the admin page's rule for who may change them: anyone their own, the household's
# with the Favourites permission.


def _visible_channel(s: Session, v: Viewer, channel_id: int) -> SourceChannel:
    c = s.scalar(visible_channels_stmt(v.device.user_id).where(SourceChannel.id == channel_id))
    if c is None:
        raise HTTPException(404, {"reason": "no_such_channel"})
    return c


def _star_lists(s: Session, v: Viewer, c: SourceChannel) -> dict:
    owner = lists_owner(s, v.device)
    lists = [{"id": g.id, "label": label, "on": any(m.channel_id == c.id for m in g.members)}
             for g, label in _fav_lists(s, v) if g.source_id is None or g.source_id == c.source_id]
    if owner is None and not c.source.household:
        lists = []  # only this account gets the channel: the household's lists can't hold it
    return {"editable": may_manage_lists(v.user, owner), "lists": lists}


@router.get("/api/favourites/{channel_id}")
def star(channel_id: int, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    """The lists [channel_id] could go in, ticked where it is already."""
    return _json(_star_lists(s, v, _visible_channel(s, v, channel_id)), v)


class StarIn(BaseModel):
    on: bool


@router.post("/api/favourites/{group_id}/channels/{channel_id}")
def set_star(group_id: int, channel_id: int, body: StarIn, request: Request,
             v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    _check_csrf(request)
    owner = lists_owner(s, v.device)
    g = s.get(FavGroup, group_id)
    if g is None or g.user_id != owner or g.folder:
        raise HTTPException(404, {"reason": "no_such_list"})
    if not may_manage_lists(v.user, owner):
        raise HTTPException(403, {"reason": "no_permission"})
    c = _visible_channel(s, v, channel_id)
    try:
        changed = set_membership(s, g, c.id, body.on)
    except FavouriteError as e:
        raise HTTPException(400, {"reason": "invalid", "message": str(e)}) from e
    if changed:
        from .. import users as accounts
        accounts.audit(s, v.user, f"Group {g.name}: {'added' if body.on else 'removed'} {c.name} (web player)")
    s.flush()
    s.expire_all()  # the lists below, as they are now
    return _json(_star_lists(s, v, c), v)


def _channel_json(c: SourceChannel) -> dict:
    return {"id": c.id, "number": c.number, "name": c.name, "logo": c.logo, "source_id": c.source_id,
            "catchup_days": c.catchup_days}


@router.get("/api/channels")
def channels(
    category: int | None = None, favourites: int | None = None,
    v: Viewer = Depends(viewer), s: Session = Depends(get_session),
):
    if favourites is not None:
        g = s.get(FavGroup, favourites)
        if g is None or g.user_id != lists_owner(s, v.device):
            raise HTTPException(404, {"reason": "no_such_list"})
        order = [m.channel_id for m in g.members]
        found = {c.id: c for c in s.scalars(visible_channels_stmt(v.device.user_id).where(SourceChannel.id.in_(order))
                                            .options(selectinload(SourceChannel.source)))}
        chans = [found[i] for i in order if i in found]
        # A list of one provider's channels says which in its name; the others say it on
        # each channel.
        if g.source_id is None:
            return _json({"channels": [{**_channel_json(c), "provider": c.source.name} for c in chans]}, v)
    elif category is not None:
        chans = s.scalars(
            visible_channels_stmt(v.device.user_id).where(SourceChannel.category_id == category)
            .order_by(SourceChannel.position).limit(MAX_LIST)
        ).all()
    else:
        raise HTTPException(400, {"reason": "no_list"})
    return _json({"channels": [_channel_json(c) for c in chans]}, v)


@router.get("/api/watching")
def watching(v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    """Live channels other devices are watching, for the "On other TVs" list."""
    return _json({"channels": [{**_channel_json(ch), "devices": names}
                               for ch, names in others_watching(s, v.device)]}, v)


@router.get("/api/find")
def find(q: str = Query(..., min_length=1, max_length=60), source: int | None = None,
         v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    """Channels by name or number; [source]: only that provider's (the provider filter)."""
    q = q.strip()
    stmt = visible_channels_stmt(v.device.user_id)
    if source is not None:
        stmt = stmt.where(SourceChannel.source_id == source)
    if q.isdigit():
        # A channel number: the source's first number plus the provider's number or position.
        n, picks = int(q), []
        for src in s.scalars(select(Source).where(Source.enabled.is_(True), available(v.device.user_id))):
            k = n - src.number_start + 1
            if k >= 1:
                picks.append((Source.id == src.id) & (
                    (SourceChannel.num == k) | ((SourceChannel.num <= 0) & (SourceChannel.position == k - 1))))
        if not picks:
            return _json({"channels": []}, v)
        stmt = stmt.where(or_(*picks))
    else:
        for word in q.lower().split()[:5]:
            esc = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            stmt = stmt.where(func.lower(SourceChannel.name).like(f"%{esc}%", escape="\\"))
    chans = sorted(s.scalars(stmt.options(selectinload(SourceChannel.source), selectinload(SourceChannel.category))
                             .limit(200)).all(), key=lambda c: c.number)[:100]
    # Where each one is, as the TVs' search shows it: a name can be in several categories
    # and providers.
    return _json({"channels": [
        {**_channel_json(c), "category": c.category.name if c.category else c.group_title, "provider": c.source.name}
        for c in chans]}, v)


@router.get("/api/now-next")
def now_next(channels: str = Query(...), v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    return _json(epg_now_next(channels, v.device, s), v)


@router.get("/api/grid")
def grid(channels: str = Query(...), start: int | None = None, end: int | None = None,
         v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    """The guide grid's programmes, as the TVs get them (/api/v1/epg/grid)."""
    return _json(epg_grid(channels, start, end, v.device, s), v)


@router.get("/api/sports")
def sports_games(v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    """The sports hub's games, as the TVs get them (/api/v1/sports), with the calendar's team
    names, badges and leagues when there is one. "scores": this server can give live scores."""
    return _json(scores.with_calendar(s, sports.for_owner(s, lists_owner(s, v.device), v.device.user_id)), v)


@router.get("/api/sports/scores")
def sports_scores(v: Viewer = Depends(viewer)):
    """Live scores by event, asked for only by browsers that have them turned on."""
    return _json(scores.current(), v)


@router.get("/api/sports/badges/{name}")
def sports_badge(name: str, v: Viewer = Depends(viewer)):
    path = badges.path_of(name)
    if path is None:
        raise HTTPException(404)
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=31536000, immutable"})


class TeamIn(BaseModel):
    name: str = Field(max_length=100)
    sport: str = Field(default="", max_length=40)


@router.post("/api/sports/teams")
def follow_team(body: TeamIn, request: Request, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    _check_csrf(request)
    try:
        t = sports.follow(s, lists_owner(s, v.device), body.name, body.sport)
    except sports.TeamError as e:
        raise HTTPException(400, {"reason": str(e)}) from None
    return _json({"id": t.id, "name": t.name, "sport": t.sport}, v)


class ChannelReport(BaseModel):
    working: bool


@router.post("/api/sports/channels/{channel_id}")
def channel_report(channel_id: int, body: ChannelReport, request: Request, v: Viewer = Depends(viewer)):
    """A channel showing a game didn't start in this browser (it moved on to another), or did."""
    _check_csrf(request)
    (health.working if body.working else health.failed)(channel_id)
    return _json({"ok": True}, v)


@router.delete("/api/sports/teams/{team_id}")
def unfollow_team(team_id: int, request: Request, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    _check_csrf(request)
    if not sports.unfollow(s, lists_owner(s, v.device), team_id):
        raise HTTPException(404, {"reason": "no_such_team"})
    return _json({"ok": True}, v)


# ---- tuning --------------------------------------------------------------------------


class TuneIn(BaseModel):
    channel_id: int
    takeover_lease_id: str | None = None
    dolby: bool = False  # the browser plays Dolby audio itself (Safari)
    native: bool = False  # the browser's own HLS player (Safari), not hls.js
    # A past programme (catch-up), as the TVs ask for one (api/streams.py).
    catchup_start: int | None = None
    catchup_end: int | None = None
    catchup_title: str = Field("", max_length=200)
    # For the second picture (multi view): a stream of its own beside the main one.
    second: bool = False


def _holder(body: TuneIn, v: Viewer) -> tuple[str, str]:
    """Who the stream is for: the browser, or its second picture (a viewer of its own, so
    changing channel in one picture doesn't stop the other)."""
    name = v.device.name or "A browser"
    if body.second:
        return v.device.id + SECOND_PICTURE, f"{name} (2nd picture)"
    return v.device.id, name


def _lease_holder(lease_id: str, v: Viewer) -> str:
    return slots.holder_for(lease_id, v.device.id)


def _in_use(leases: list[Lease], viewer_priority: int) -> list[dict]:
    from ..api.streams import _in_use as tv_in_use
    return tv_in_use(leases, viewer_priority)


def _tv_can_play(s: Session, tv: Device | None, ch: SourceChannel) -> bool:
    """A TV (not a browser) that has this channel in its lineup."""
    return (tv is not None and tv.status == "approved" and tv.model != WEB_MODEL
            and s.scalar(visible_channels_stmt(tv.user_id).where(SourceChannel.id == ch.id)) is not None)


def _with_tvs(s: Session, ch: SourceChannel, entries: list[dict], leases: list[Lease]) -> list[dict]:
    """Mark the streams whose TV could play [ch] itself ("send_to": its id): it has
    House Tuner open, and changing its channel frees the stream it needs."""
    holders = {x.id: x.device_id for x in leases}
    listening = remote.listening()
    src = ch.source
    for e in entries:
        tv_id = holders[e["lease_id"]]
        if (tv_id in listening and slots.can_switch(src.id, src.max_streams, tv_id)
                and _tv_can_play(s, s.get(Device, tv_id), ch)):
            e["send_to"] = tv_id
    return entries


@router.post("/api/tune")
def tune(body: TuneIn, request: Request, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    _check_csrf(request)
    if standby.is_standby() and standby.primary_up():
        raise HTTPException(503, {"reason": "standby"})
    ch = s.scalar(visible_channels_stmt(v.device.user_id).where(SourceChannel.id == body.channel_id)
                  .options(selectinload(SourceChannel.source)))
    if ch is None:
        raise HTTPException(404, {"reason": "no_such_channel"})
    device = v.device
    holder_id, holder_name = _holder(body, v)
    if body.second:
        body.takeover_lease_id = None  # a second picture only uses a free stream
    if body.catchup_start is not None:
        return _tune_catchup(body, ch, v, s)

    src = ch.source
    try:
        lease, victim, fallback = tune_live(
            s, ch, holder_id=holder_id, holder_name=holder_name, priority=device.priority,
            user_id=device.user_id, takeover_lease_id=body.takeover_lease_id)
    except SourceFull as e:
        slots.note_full(src.id, src.name, holder_name)
        return _json({"reason": "full", "source": src.name,
                      "max_streams": slots.capacity(src.id, src.max_streams) or src.max_streams,
                      "in_use": _with_tvs(s, ch, _in_use(e.in_use, device.priority), e.in_use)}, v, 409)
    except TakeoverRefused as e:
        return _json({"reason": "lower_priority", "device": str(e)}, v, 403)
    except reconcile.ProviderDown as e:
        return _json({"reason": "provider_down", "source": e.source, "message": str(e)}, v, 503)

    if not _relayed(lease):
        # Runs in a worker thread (it uses the database): the stream starts on the event loop.
        anyio.from_thread.run_sync(lambda: webplay.start(lease, dolby_ok=body.dolby, native=body.native))
    return _json({
        "lease_id": lease.id,
        "playlist": f"/watch/api/streams/{lease.id}/index.m3u8",
        "heartbeat_s": HEARTBEAT_S,
        "channel": _channel_json(ch),
        "fallback": fallback,
        "took_over": victim.device_name if victim else None,
    }, v)


def _tune_catchup(body: TuneIn, ch: SourceChannel, v: Viewer, s: Session) -> JSONResponse:
    """A past programme: the server fetches it and converts it (webplay.CatchupStream)."""
    src, device = ch.source, v.device
    holder_id, holder_name = _holder(body, v)
    end = body.catchup_end or body.catchup_start + 3600
    try:
        past = catchup_url(src, ch, body.catchup_start, end, int(time.time()))
    except CatchupError as e:
        return _json({"reason": "catchup", "message": str(e)}, v, 400)
    if src.via_vpn and is_hls_url(past):
        return _json({"reason": "catchup", "message": "Catch-up on this channel isn't available through the VPN yet"}, v, 400)
    title = body.catchup_title or "past programme"
    try:
        reconcile.check_up(src)
        reconcile.before_tune(s, src, device_id=holder_id, channel_id=ch.id)
        lease, victim = slots.acquire(
            device_id=holder_id, device_name=holder_name, priority=device.priority,
            source_id=src.id, source_name=src.name, max_streams=src.max_streams,
            channel_id=ch.id, channel_name=f"{ch.name} (catch-up: {title})", channel_number=ch.number,
            takeover_lease_id=body.takeover_lease_id,
            upstream_url=past, user_agent=user_agent_for(s, src), via_vpn=src.vpn, catchup_title=title,
        )
    except SourceFull as e:
        slots.note_full(src.id, src.name, holder_name)
        return _json({"reason": "full", "source": src.name,
                      "max_streams": slots.capacity(src.id, src.max_streams) or src.max_streams,
                      "in_use": _in_use(e.in_use, device.priority)}, v, 409)
    except TakeoverRefused as e:
        return _json({"reason": "lower_priority", "device": str(e)}, v, 403)
    except reconcile.ProviderDown as e:
        return _json({"reason": "provider_down", "source": e.source, "message": str(e)}, v, 503)
    if victim is not None:
        lease.took_over = victim.device_name
        if not victim.upstream_url:
            slots.wait_until_stopped(victim)  # a TV's own connection: wait until it lets go
    anyio.from_thread.run_sync(lambda: webplay.start_catchup(lease, native=body.native))
    return _json({
        "lease_id": lease.id,
        "playlist": f"/watch/api/streams/{lease.id}/index.m3u8",
        "heartbeat_s": HEARTBEAT_S,
        "channel": _channel_json(ch),
        "catchup": {"title": title, "start": body.catchup_start, "end": end},
        "fallback": None,
        "took_over": victim.device_name if victim else None,
    }, v)


def _relayed(lease: Lease) -> bool:
    """A channel the provider only sends as HLS: relayed as it is, no web stream of ours."""
    return is_hls_url(lease.upstream_url)


def _my_lease(lease_id: str, v: Viewer) -> Lease:
    """This browser's stream, relayed or ours (see [_mine])."""
    lease = slots.get_active(lease_id, _lease_holder(lease_id, v))
    if lease is not None and _relayed(lease):
        return lease
    return _mine(lease_id, v).lease


def _my_relay(lease_id: str, v: Viewer) -> Lease:
    lease = slots.get_active(lease_id, _lease_holder(lease_id, v))
    if lease is None or not _relayed(lease):
        raise HTTPException(404, {"reason": "unknown_lease"})
    return lease


def _mine(lease_id: str, v: Viewer) -> webplay.WebStream:
    lease = slots.get_active(lease_id, _lease_holder(lease_id, v))
    ws = webplay.streams.get(lease_id)
    if ws is None and lease_id in webplay.failed:
        raise HTTPException(502, {"reason": "failed", "message": webplay.failed[lease_id][1]})
    if lease is None or ws is None:
        raise HTTPException(404, {"reason": "unknown_lease"})
    return ws


@router.get("/api/streams/{lease_id}/info")
async def info(lease_id: str, v: Viewer = Depends(viewer)):
    lease = slots.get_active(lease_id, _lease_holder(lease_id, v))
    if lease is not None and _relayed(lease):
        # The provider's own audio tracks: the page lists them from its player.
        return _json({"audio": [], "relayed": True, "converting": False, "error": None}, v)
    ws = _mine(lease_id, v)
    try:
        await asyncio.wait_for(ws.ready.wait(), 15)
    except asyncio.TimeoutError:
        pass
    return _json({"audio": ws.audio(), "converting": ws.converting, "error": ws.error}, v)


class AudioIn(BaseModel):
    pid: int
    dolby: bool = False
    native: bool = False


@router.post("/api/streams/{lease_id}/audio")
async def pick_audio(lease_id: str, body: AudioIn, request: Request, v: Viewer = Depends(viewer)):
    _check_csrf(request)
    ws = _mine(lease_id, v)
    if body.pid not in [a.pid for a in ws.tracks]:
        raise HTTPException(400, {"reason": "no_such_track"})
    webplay.start(ws.lease, audio_pid=body.pid, dolby_ok=body.dolby, native=body.native)
    return _json({"ok": True}, v)


@router.post("/api/streams/{lease_id}/heartbeat")
def heartbeat(lease_id: str, v: Viewer = Depends(viewer)):
    lease = slots.heartbeat(lease_id, _lease_holder(lease_id, v))
    if lease is None:
        return _json({"reason": "unknown_lease"}, v, 404)
    if lease.ended_reason:
        detail = {"reason": lease.ended_reason, "by": lease.ended_by}
        if lease.ended_message:
            detail["message"] = lease.ended_message
        return _json(detail, v, 410)
    if _relayed(lease):
        return _json({"ok": True, "error": None}, v)
    ws = webplay.streams.get(lease_id)
    return _json({"ok": True, "error": ws.error if ws else "stopped"}, v)


class StartedIn(BaseModel):
    ms: int = Field(ge=0, le=600_000)  # from the tap to the first picture, as the page saw it


@router.post("/api/streams/{lease_id}/started")
def started(lease_id: str, body: StartedIn, v: Viewer = Depends(viewer)):
    """The page shows a picture: log how long it took, and where the time went."""
    lease = slots.get_active(lease_id, _lease_holder(lease_id, v))
    if lease is None:
        return _json({"ok": False}, v, 404)
    ws = webplay.streams.get(lease_id)
    if ws is not None and ws.lease is lease:
        log.info("web stream for %s (%s): %s", v.device.name, lease.channel_name, ws.timeline(body.ms))
    else:
        log.info("web stream for %s (%s): picture after %.1fs (relayed)", v.device.name, lease.channel_name, body.ms / 1000)
    return _json({"ok": True}, v)


class StallsIn(BaseModel):
    seconds: int = Field(ge=0, le=3600)  # how long it played for (a minute, or less after a channel change)
    count: int = Field(ge=0, le=1000)
    ms: int = Field(ge=0, le=3_600_000)  # stalled in all
    longest_ms: int = Field(ge=0, le=3_600_000)


@router.post("/api/streams/{lease_id}/stalls")
def stalls(lease_id: str, body: StallsIn, v: Viewer = Depends(viewer)):
    """How the first minute after the picture went: log the stalls (or that there were none)."""
    lease = slots.get(lease_id, _lease_holder(lease_id, v))
    if lease is None:
        return _json({"ok": False}, v, 404)
    if body.count:
        times = "once" if body.count == 1 else f"{body.count} times"
        what = (f"stalled {times} in its first {body.seconds}s: {body.ms / 1000:.1f}s in all"
                + (f", longest {body.longest_ms / 1000:.1f}s" if body.count > 1 else ""))
    else:
        what = f"no stalls in its first {body.seconds}s"
    log.info("web stream for %s (%s): %s", v.device.name, lease.channel_name, what)
    return _json({"ok": True}, v)


# ---- recordings ----------------------------------------------------------------------
#
# Booked and played here by anyone who gets the channel (app/recordings.py has the rules).
# Playing one uses no provider's stream, so there's no lease (streams/recplay.py).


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


@router.get("/api/recordings")
def list_recordings(v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    if not recordings.on():
        return _json({"on": False, "recording": [], "scheduled": [], "done": [], "failed": []}, v)
    return _json({"on": True, **recordings.listing(s, v.user)}, v)


@router.post("/api/recordings")
def record(body: RecordIn, request: Request, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    _check_csrf(request)
    ch = s.scalar(visible_channels_stmt(v.device.user_id).where(SourceChannel.id == body.channel_id)
                  .options(selectinload(SourceChannel.source)))
    if ch is None:
        raise HTTPException(404, {"reason": "no_such_channel"})
    try:
        if body.programme_start is not None:
            r = recordings.book_programme(s, v.user, ch, body.programme_start, body.anyway, body.before_min, body.after_min,
                                          body.from_start)
        elif body.minutes is not None:
            r = recordings.book_minutes(s, v.user, ch, body.minutes, body.anyway)
        else:
            raise recordings.CantBook("Say what to record")
    except recordings.CantBook as e:
        return _json({"reason": "cant", "message": str(e)}, v, 400)
    except recordings.Clash as e:
        return _json({"reason": "clash", "message": str(e)}, v, 409)
    audit(s, v.user, f"Recording booked: {r.title} ({ch.name})")
    return _json({"recording": recordings.info(r, v.user)}, v)


def _recording(s: Session, v: Viewer, rec_id: int) -> Recording:
    r = recordings.get(s, v.user, rec_id) if recordings.on() else None
    if r is None:
        raise HTTPException(404, {"reason": "no_such_recording", "message": "That recording isn't there any more."})
    return r


@router.post("/api/recordings/{rec_id}/times")
def recording_times(rec_id: int, body: TimesIn, request: Request, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    """Start it more or less early, and end it more or less late."""
    _check_csrf(request)
    r = _recording(s, v, rec_id)
    if not recordings.may_stop(v.user, r) and r.state in recordings.ACTIVE:
        raise HTTPException(403, {"reason": "not_yours", "message": f"{r.asked_by or 'Someone else'} asked for this one."})
    try:
        recordings.change_times(s, v.user, r, body.before_min, body.after_min, body.anyway)
    except recordings.CantBook as e:
        return _json({"reason": "cant", "message": str(e)}, v, 400)
    except recordings.Clash as e:
        return _json({"reason": "clash", "message": str(e)}, v, 409)
    audit(s, v.user, f"Recording's times changed: {r.title} ({r.channel_name})")
    return _json({"recording": recordings.info(r, v.user)}, v)


@router.post("/api/recordings/{rec_id}/stop")
def stop_recording(rec_id: int, request: Request, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    """Cancel one that's coming up, or end one being made (what it has is kept)."""
    _check_csrf(request)
    r = _recording(s, v, rec_id)
    if r.state not in recordings.ACTIVE:
        return _json({"ok": True}, v)
    if not recordings.may_stop(v.user, r):
        raise HTTPException(403, {"reason": "not_yours", "message": f"{r.asked_by or 'Someone else'} asked for this one."})
    audit(s, v.user, f"Recording {'cancelled' if r.state == 'scheduled' else 'stopped'}: {r.title} ({r.channel_name})")
    s.commit()  # stop() has a session of its own
    recorder.stop(rec_id, by=v.user.display)
    return _json({"ok": True}, v)


@router.post("/api/recordings/{rec_id}/delete")
def delete_recording(rec_id: int, request: Request, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    _check_csrf(request)
    r = _recording(s, v, rec_id)
    if not recordings.may_delete(v.user, r):
        raise HTTPException(403, {"reason": "no_permission", "message": "Your account can't delete recordings."})
    what = f"Recording deleted: {r.title} ({r.channel_name})"
    if not recordings.delete(s, r):
        raise HTTPException(409, {"reason": "stuck", "message": "The server couldn't delete its file."})
    audit(s, v.user, what)
    return _json({"ok": True}, v)


def _playing(s: Session, v: Viewer, rec_id: int) -> tuple[Path, list, recplay.Tracks, bool]:
    """A recording's file, segments and tracks, and whether it's finished."""
    r = _recording(s, v, rec_id)
    try:
        return recordings.opened(r, v.device.id)
    except recordings.NotThere as e:
        raise HTTPException(e.status, {"reason": "nothing_yet" if e.status == 404 else "nas_off", "message": str(e)}) from e


def _m3u8(text: str) -> Response:
    return Response(text, media_type=MPEGURL, headers={"Cache-Control": "no-store"})


@router.get("/api/recordings/{rec_id}/index.m3u8")
def recording_playlist(rec_id: int, dolby: bool = False, native: bool = False, v: Viewer = Depends(viewer),
                       s: Session = Depends(get_session)):
    path, segs, tracks, finished = _playing(s, v, rec_id)
    if tracks.video == "hevc" and native:
        raise HTTPException(415, {"reason": "hevc", "message": (
            "Safari can't show this channel's recordings. Chrome or Edge on a computer can.")})
    # Safari plays Dolby. In its own player, sound beside the picture (rather than in it) clicks at each segment.
    if recplay.converts(tracks, dolby=dolby or native):
        return _m3u8(recplay.master(tracks))
    return _m3u8(recplay.video_playlist(segs, finished))


@router.get("/api/recordings/{rec_id}/video.m3u8")
def recording_video(rec_id: int, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    _, segs, _, finished = _playing(s, v, rec_id)
    return _m3u8(recplay.video_playlist(segs, finished))


@router.get("/api/recordings/{rec_id}/sound.m3u8")
def recording_sound(rec_id: int, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    _, segs, _, finished = _playing(s, v, rec_id)
    return _m3u8(recplay.sound_playlist(segs, finished))


@router.get("/api/recordings/{rec_id}/video.ts")
async def recording_file(rec_id: int, request: Request, v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    """The file itself: players ask for a segment's range of it."""
    path, _, _, _ = await anyio.to_thread.run_sync(_playing, s, v, rec_id)
    return await nas.video(path, request)


@router.get("/api/recordings/{rec_id}/sound/{n}.aac")
def recording_sound_segment(request: Request, rec_id: int, n: int, v: Viewer = Depends(viewer),
                            s: Session = Depends(get_session)):
    path, segs, _, finished = _playing(s, v, rec_id)
    if not 0 <= n < len(recplay.ready(segs, finished)):
        raise HTTPException(404, {"reason": "no_such_segment"})
    try:
        data = anyio.from_thread.run(recplay.sound, path, segs, n)
    except nas.Unreachable as e:
        raise HTTPException(503, {"reason": "nas_off", "message": str(e)}) from e
    except recplay.CantConvert as e:
        log.warning("recording %s: couldn't convert the sound of segment %s: %s", rec_id, n, e)
        raise HTTPException(502, {"reason": "failed"}) from e
    return ranged(request, data, "audio/aac", {"Cache-Control": "max-age=600", "Content-Encoding": "identity"})


# ---- Send to TV ----------------------------------------------------------------------

WEB_MODEL = "Web browser"


@router.get("/api/tvs")
def tvs(v: Viewer = Depends(viewer), s: Session = Depends(get_session)):
    """The TVs that have House Tuner open now, and what each is playing."""
    ids = remote.listening()
    found = s.scalars(select(Device).where(Device.id.in_(ids), Device.status == "approved")).all() if ids else []
    out = []
    for d in sorted(found, key=lambda d: (d.name or "").lower()):
        if d.model == WEB_MODEL:
            continue
        playing = slots.for_device(d.id)
        out.append({"id": d.id, "name": d.name or "A TV", "playing": playing.channel_name if playing else None,
                    # The channel it was asked for, if it's playing that from another provider.
                    "channel_id": (playing.asked_channel_id or playing.channel_id) if playing else None})
    return _json({"tvs": out}, v)


class SendIn(BaseModel):
    device_id: str = Field(max_length=80)


class PlayOnIn(BaseModel):
    channel_id: int


@router.post("/api/tvs/{device_id}/play")
async def play_on_tv(device_id: str, body: PlayOnIn, request: Request, v: Viewer = Depends(viewer),
                     s: Session = Depends(get_session)):
    """All streams in use: a TV that has one changes to this channel itself, so nothing is
    taken over and nothing plays here. The page watches /api/tvs to see it happen."""
    _check_csrf(request)
    ch = s.scalar(visible_channels_stmt(v.device.user_id).where(SourceChannel.id == body.channel_id))
    if ch is None:
        raise HTTPException(404, {"reason": "no_such_channel"})
    if not _tv_can_play(s, s.get(Device, device_id), ch):
        raise HTTPException(409, {"reason": "not_on_tv", "message": "That TV doesn't get this channel."})
    if not remote.send(device_id, {"type": "play", "channel_id": ch.id, "takeover_lease_id": None,
                                   "from": v.device.name or "a browser"}):
        raise HTTPException(409, {"reason": "not_listening", "message": "That TV isn't open on House Tuner any more."})
    log.info("%s: asking a TV to play %s (all streams in use)", v.device.name, ch.name)
    return _json({"ok": True, "wait_s": remote.COMMAND_TTL_S}, v)


@router.post("/api/streams/{lease_id}/send")
async def send_to_tv(lease_id: str, body: SendIn, request: Request, v: Viewer = Depends(viewer),
                     s: Session = Depends(get_session)):
    """Hand this stream to a TV: it tunes the same channel and takes this stream's slot
    (whatever its priority); this page stops when the TV has it (heartbeat: handed_off)."""
    _check_csrf(request)
    lease = _my_lease(lease_id, v)
    if lease.catchup_title:
        raise HTTPException(409, {"reason": "catchup", "message": "Past programmes can't be sent to a TV yet."})
    tv = s.get(Device, body.device_id)
    if tv is not None and lease.source_id not in source_ids_for(s, tv.user_id):
        raise HTTPException(409, {"reason": "not_on_tv", "message": "That TV doesn't get this channel's provider."})
    if lease.handed_to and lease.handed_to != body.device_id:
        remote.cancel(lease.handed_to, lease_id)
    lease.handed_to = body.device_id
    sent = remote.send(body.device_id, {
        "type": "play",
        "channel_id": lease.channel_id,
        "takeover_lease_id": lease_id,
        "from": v.device.name or "a browser",
    })
    if not sent:
        lease.handed_to = ""
        raise HTTPException(409, {"reason": "not_listening", "message": "That TV isn't open on House Tuner any more."})
    log.info("%s: sending %s to a TV", v.device.name, lease.channel_name)
    return _json({"ok": True}, v)


@router.post("/api/streams/{lease_id}/unsend")
async def unsend(lease_id: str, request: Request, v: Viewer = Depends(viewer)):
    """The TV didn't pick it up in time: keep playing here."""
    _check_csrf(request)
    lease = _my_lease(lease_id, v)
    if lease.handed_to:
        remote.cancel(lease.handed_to, lease_id)
        lease.handed_to = ""
    return _json({"ok": True}, v)


@router.post("/api/streams/{lease_id}/stop")
def stop(lease_id: str, request: Request, csrf: str = "", v: Viewer = Depends(viewer)):
    """Closing the tab (sendBeacon, which can't send headers: the token comes in the URL)."""
    _check_csrf(request, csrf or None)
    slots.release(lease_id, _lease_holder(lease_id, v))
    ws = webplay.streams.get(lease_id)
    if ws is not None and ws.lease.device_id in (v.device.id, v.device.id + SECOND_PICTURE):
        ws.stop()
    return _json({"ok": True}, v)


@router.get("/api/streams/{lease_id}/index.m3u8")
async def playlist(lease_id: str, v: Viewer = Depends(viewer)):
    """The rolling playlist, once a few segments are ready (so playback starts smoothly).
    For a relayed channel: the provider's playlist, its links pointing at hls/ below."""
    lease = slots.get_active(lease_id, _lease_holder(lease_id, v))
    if lease is not None and _relayed(lease):
        try:
            text = await relay_for(lease, lease_id).index(prefix="hls/")
        except RelayError as e:
            raise _relay_failed(e) from e
        return Response(text, media_type=MPEGURL, headers={"Cache-Control": "no-store"})
    deadline = time.monotonic() + 25
    while True:
        ws = _mine(lease_id, v)
        ready = ws.segments_ready()
        if ready >= 1:
            ws.mark("segment 1")
        if ws.ready_to_start():
            ws.mark("playlist")
            break
        if ws.task.done() or ws.error:
            raise HTTPException(502, {"reason": "failed", "message": ws.error or "The stream stopped"})
        if time.monotonic() > deadline:
            log.warning("web stream for %s (%s): no video after 25 s", v.device.name, ws.lease.channel_name)
            raise HTTPException(504, {"reason": "slow", "message": "The channel didn't start in time"})
        await asyncio.sleep(0.1)
    text = ws.master() if ws.direct else ws.start_playlist()
    return Response(text, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})


@router.get("/api/streams/{lease_id}/hls/{rid}")
async def relayed_file(request: Request, lease_id: str, rid: str, v: Viewer = Depends(viewer)):
    """A file of a relayed channel: a variant, audio or subtitle playlist, or a segment."""
    lease = _my_relay(lease_id, v)
    try:
        body, ctype = await relay_for(lease, lease_id).resource(rid, prefix="")
    except RelayError as e:
        raise _relay_failed(e) from e
    if ctype == MPEGURL:
        return Response(body, media_type=ctype, headers={"Cache-Control": "no-store"})
    return ranged(request, body, ctype, {"Cache-Control": "max-age=60", "Content-Encoding": "identity"})


# -- direct mode (see app/streams/webplay.py): the hub's own segments, no ffmpeg ------

def _direct(lease_id: str, v: Viewer) -> webplay.WebStream:
    ws = _mine(lease_id, v)
    if not ws.direct or ws.segmenter is None:
        raise HTTPException(404, {"reason": "no_such_file"})
    return ws


def _direct_part(request: Request, ws: webplay.WebStream, seq: int, part: int) -> Response:
    seg = ws.segmenter.get(seq)
    data = seg.part(part) if seg is not None else None
    if data is None:
        raise HTTPException(404, {"reason": "no_such_segment"})
    return ranged(request, data, "video/mp2t", {"Cache-Control": "max-age=60", "Content-Encoding": "identity"})


@router.get("/api/streams/{lease_id}/v.m3u8")
async def direct_video(lease_id: str, v: Viewer = Depends(viewer)):
    ws = _direct(lease_id, v)
    return Response(webplay.with_start(ws.segmenter.playlist()), media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-store"})


@router.get("/api/streams/{lease_id}/a{n}.m3u8")
async def direct_audio(lease_id: str, n: int, v: Viewer = Depends(viewer)):
    ws = _direct(lease_id, v)
    return Response(webplay.with_start(ws.segmenter.playlist(part=max(1, n))), media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-store"})


@router.get("/api/streams/{lease_id}/seg/{seq}.ts")
async def direct_segment(request: Request, lease_id: str, seq: int, v: Viewer = Depends(viewer)):
    return _direct_part(request, _direct(lease_id, v), seq, 0)


@router.get("/api/streams/{lease_id}/seg/a{n}/{seq}.ts")
async def direct_audio_segment(request: Request, lease_id: str, n: int, seq: int, v: Viewer = Depends(viewer)):
    return _direct_part(request, _direct(lease_id, v), seq, max(1, n))


@router.get("/api/streams/{lease_id}/{name}")
async def segment(lease_id: str, name: str, v: Viewer = Depends(viewer)):
    if not webplay.SEGMENT_RE.match(name):
        raise HTTPException(404)
    ws = _mine(lease_id, v)
    path = ws.dir / name
    if not path.is_file():
        raise HTTPException(404, {"reason": "no_such_segment"})
    # Content-Encoding stops the gzip middleware from squeezing video.
    ctype = "video/mp2t" if name.endswith(".ts") else "video/mp4"
    return FileResponse(path, media_type=ctype, headers={"Cache-Control": "max-age=60", "Content-Encoding": "identity"})
