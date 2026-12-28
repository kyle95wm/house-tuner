"""Web admin: sources, lineup, groups, devices, settings.

Plain HTML forms with POST -> redirect -> GET. Every POST checks a CSRF token.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from urllib.parse import quote

from datetime import datetime, timezone

from markupsafe import Markup
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from .. import __version__, app_logins, github_releases, releases, restart, standby, tls, vpn
from ..api.devices import seen_checks
from ..streams.tv_events import tv_events
from ..epg import ingest as epg_ingest
from ..epg import store as epg_store
from ..streams.proxy import hub
from .. import links, nightmode, recordings, sports, stats
from ..expiry import account_warning
from .. import users as accounts
from ..auth import (
    Forbidden,
    check_csrf,
    csrf_token,
    current_user,
    format_code,
    need,
    new_token,
    require_admin,
    sha256,
)
from ..config import get_settings
from ..db import bump_lineup_version, get_setting, session_scope, set_setting
from ..lineup import (
    FavouriteError,
    accounts_with_lists,
    all_channels_stmt,
    available,
    clear_household_lists,
    create_fav_group,
    ensure_own_lists,
    fav_label,
    has_own_lists,
    has_own_sources,
    lists_owner,
    may_manage_lists,
    remove_own_lists,
    next_number_start,
    number_overlaps,
    number_ranges,
    ordered_fav_groups,
    create_fav_folder,
    delete_fav_group,
    set_fav_parent,
    set_membership,
    source_accounts,
    visible_channels_stmt,
)
from ..models import (
    Device,
    FavGroup,
    FavGroupChannel,
    Source,
    SourceAccount,
    SourceCategory,
    SourceChannel,
    utcnow,
)
from ..sources import plex, pluto
from ..sources.refresh import refresh_source
from ..streams import reconcile, recorder, timeshift
from ..streams.slots import FILLING, is_recording, slots
from ..sources.xtream import normalise_base_url
from ..useragents import PRESETS

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
# "paused 12 min ago" for a TV whose pause buffer is recording (streams/timeshift.py).
templates.env.globals["timeshift_label"] = timeshift.label


def _static_version() -> str:
    """A short fingerprint of the admin's CSS and scripts, added to their links (?v=…) so a
    browser fetches them again after an update instead of using an old cached copy."""
    h = hashlib.sha256()
    for f in sorted((Path(__file__).parent / "static").rglob("*")):
        if f.is_file():
            h.update(f.name.encode()); h.update(f.read_bytes())
    return h.hexdigest()[:10]


STATIC_VERSION = _static_version()
templates.env.globals["static_v"] = STATIC_VERSION
templates.env.globals["app_version"] = __version__
templates.env.globals["demo_mode"] = lambda: get_settings().demo
templates.env.globals["cert_checks"] = seen_checks
templates.env.globals["server_check"] = lambda: tls.check_code(get_settings().data_dir)
templates.env.globals["night_category_on"] = nightmode.category_on
# What a TV reports about updates (devices.silent_update): (level, label, explanation).
templates.env.globals["silent_update_labels"] = {
    "silent": ("ok", "installs silently", "Android 12+, and the app installed its current version itself: no confirmation needed."),
    "shizuku": ("ok", "installs silently (Shizuku)", "Shizuku installs updates without a confirmation."),
    "asks_once": ("warn", "next update asks once", "This version came from Downloader or adb. Press Install once on the TV; later updates are silent."),
    "needs_permission": ("warn", "needs “install unknown apps”", "Allow House Tuner to install apps (the TV asks when you press Install); then one update asks once."),
    "shizuku_stopped": ("warn", "Shizuku stopped", "Shizuku stops when the TV restarts: start it again on the TV for silent updates."),
    "shizuku_not_allowed": ("warn", "Shizuku not allowed", "Shizuku runs, but House Tuner isn't allowed to use it: press Install once on the TV and allow it."),
    "asks": ("muted", "always asks", "Android 11 or older without Shizuku: every update needs someone to press Install."),
}
templates.env.globals["format_code"] = format_code
templates.env.globals["fav_label"] = fav_label
templates.env.globals["app_status"] = releases.app_status
templates.env.globals["tv_events"] = tv_events.recent
templates.env.globals["ua_presets"] = PRESETS
templates.env.globals["is_standby"] = standby.is_standby
templates.env.filters["timestamp"] = lambda ts: (
    datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d") if ts else ""
)



def _for_how_long(ts: float) -> str:
    """'for 3 min', 'for 2 h 05 min': how long ago a wall-clock time was."""
    minutes = max(0, int((datetime.now(timezone.utc).timestamp() - ts) // 60))
    if minutes < 60:
        return f"for {minutes} min"
    return f"for {minutes // 60} h {minutes % 60:02d} min"


templates.env.filters["for_how_long"] = _for_how_long


def _hours(seconds: float) -> str:
    """'45 min', '3 h 20 min', '128 h'."""
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 100 * 60:
        return f"{minutes // 60} h {minutes % 60:02d} min"
    return f"{minutes // 60} h"


templates.env.filters["hours"] = _hours
# How much of a recording is missing: '40 s', '2 min'.
templates.env.filters["length_of"] = lambda seconds: f"{int(seconds)} s" if seconds < 90 else _hours(seconds + 30)
# For '25 min left': part of a minute counts as one, so it never says 0.
templates.env.filters["minutes_up"] = lambda seconds: _hours(seconds + 59)


def _ago(ts: float) -> str:
    """'12 s ago', '4 min ago', '2 h ago', '3 d ago'."""
    s = max(0, int(datetime.now(timezone.utc).timestamp() - ts))
    if s < 60:
        return f"{s} s ago"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86_400:
        return f"{s // 3600} h ago"
    return f"{s // 86_400} d ago"


templates.env.filters["ago"] = _ago
templates.env.globals["account_warning"] = lambda src: account_warning(src)
templates.env.filters["ago_dt"] = lambda dt: _ago((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()) if dt else ""
templates.env.filters["utc_time"] = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _local_time(dt) -> Markup:
    """A stored (UTC) time as <time data-ts>, which mobile.js shows in the viewer's own time zone."""
    if dt is None:
        return Markup("")
    if isinstance(dt, (int, float)):  # epoch seconds
        dt = datetime.fromtimestamp(dt, timezone.utc)
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return Markup('<time data-ts="{}">{}</time>').format(int(dt.timestamp()), dt.strftime("%Y-%m-%d %H:%M UTC"))


templates.env.filters["local_time"] = _local_time

public = APIRouter(prefix="/admin", include_in_schema=False)
router = APIRouter(prefix="/admin", include_in_schema=False, dependencies=[Depends(require_admin)])


def needs(*perms: str):
    return [Depends(need(*perms))]

CHANNEL_PAGE = 1000


# ---- helpers -----------------------------------------------------------------


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    me = current_user(request)
    ctx["me"] = me
    ctx["perms"] = accounts.perms_of(me)
    if me is not None and "favourites" not in ctx["perms"]:
        with session_scope() as s:
            ctx["own_lists"] = has_own_lists(s, me.id)
    ctx["csrf"] = csrf_token(request)
    ctx["vpn_configured"] = vpn.configured()
    ctx["recordings_on"] = recordings.on()
    ctx["vpn2_configured"] = vpn.configured(2)
    ctx["flashes"] = request.session.pop("flash", [])
    ctx["nav"] = name.split(".")[0].split("_")[0]
    return templates.TemplateResponse(request, name, ctx)


def flash(request: Request, message: str, kind: str = "ok") -> None:
    """Show [message] on the next page. Successful changes also go in the audit log."""
    request.session.setdefault("flash", []).append({"kind": kind, "message": message})
    if kind == "ok" and request.method == "POST":
        record(request, message)


def _context(path: str) -> str:
    """What a change was about, from the admin page's address ("Main", "Living Room TV")."""
    m = re.match(r"^/admin/(sources|devices|channels|favourites|users)/(\d+)", path)
    if not m:
        return ""
    kind, ident = m.group(1), int(m.group(2))
    model = {"sources": Source, "devices": Device, "channels": SourceChannel, "favourites": FavGroup}.get(kind)
    with session_scope() as s:
        if kind == "users":
            u = s.get(accounts.User, ident)
            return f"Account {u.username}" if u else ""
        row = s.get(model, ident)
        if row is None:
            return ""
        label = {"sources": "Source", "devices": "TV", "channels": "Channel", "favourites": "Group"}[kind]
        return f"{label} {row.name}"


def record(request: Request, what: str) -> None:
    """Add a line to the audit log, as the signed-in user. Written once the request is done
    (main.py), so it never waits on a database session the page still has open."""
    pending = getattr(request.state, "audit", None)
    if pending is None:
        pending = request.state.audit = []
        request.state.audit_context = _context(request.url.path)
    pending.append(what)


def write_audit(request: Request) -> None:
    pending = getattr(request.state, "audit", None)
    if not pending:
        return
    ctx = request.state.audit_context
    with session_scope() as s:
        for what in pending:
            accounts.audit(s, current_user(request), f"{ctx}: {what}" if ctx else what)


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


async def form_data(request: Request):
    form = await request.form()
    check_csrf(request, str(form.get("csrf", "")))
    return form


def as_int(value, default: int = 0) -> int:
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    # SQLite stores 64-bit integers: anything bigger would fail with a 500. No id or setting
    # comes near this.
    return max(-(2**53), min(2**53, n))


SORT_LIMIT = 10**6  # list positions: plenty of room, and well inside SQLite's integers


def as_sort(value, default: int = 0) -> int:
    return max(-SORT_LIMIT, min(SORT_LIMIT, as_int(value, default)))


def as_bool(value) -> bool:
    return str(value).lower() in ("1", "on", "true", "yes")


# ---- login -------------------------------------------------------------------


@public.get("/login")
def login_page(request: Request):
    return render(request, "login.html", hide_nav=True)


def _sign_in(username: str, password: str) -> tuple[int, int] | None:
    """Check a password (scrypt: ~50 ms of work) and note the sign-in. Run in a thread,
    so a few people signing in at once don't hold up every other page and stream."""
    with session_scope() as s:
        user = accounts.authenticate(s, username, password)
        if user is None:
            return None
        accounts.audit(s, user, "Signed in")
        return user.id, user.session_version


@public.post("/login")
async def login(request: Request):
    form = await form_data(request)
    username = str(form.get("username", "")).strip().lower()[:40]
    password = str(form.get("password", ""))
    ip = request.client.host if request.client else ""
    key, by_ip = f"{ip}|{username}", accounts.ip_key(ip)
    if accounts.throttled(key) or accounts.throttled(by_ip):
        flash(request, "Too many wrong tries. Wait 10 minutes and try again.", "error")
        return back("/admin/login")
    signed_in = await asyncio.to_thread(_sign_in, username, password)
    if signed_in is not None:
        # Back to the page that asked for a sign-in (e.g. /watch), if it's one of ours.
        nxt = str(request.session.get("next") or "")
        request.session.clear()
        request.session["uid"], request.session["uv"] = signed_in
        # Only this username's count: the address's own count stays, or signing in to an
        # account of one's own would reset the limit for trying everyone else's.
        accounts.clear_failures(key)
        return back(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/admin")
    accounts.note_failure(key)
    accounts.note_failure(by_ip)
    flash(request, "Wrong username or password.", "error")
    return back("/admin/login")


@public.post("/logout")
async def logout(request: Request):
    await form_data(request)
    request.session.clear()
    return back("/admin/login")


# ---- dashboard ---------------------------------------------------------------


def _categories(leases) -> dict[int, str]:
    """What's playing is shown with its channel's category, not its number: channel id ->
    the provider's category (or the channel's group, for a channel in none)."""
    if not leases:
        return {}
    with session_scope() as s:
        return {
            cid: name
            for cid, name in s.execute(
                select(SourceChannel.id, func.coalesce(SourceCategory.name, SourceChannel.group_title))
                .outerjoin(SourceCategory, SourceCategory.id == SourceChannel.category_id)
                .where(SourceChannel.id.in_({x.channel_id for x in leases}))
            ).all()
            if name
        }


def _on_now(leases) -> dict[str, dict]:
    """The programme each stream is showing, from the guide: lease id -> its title, how far
    through it is (percent) and the seconds left, and what's up next. Either may be missing;
    "next_in" (seconds) is there when the next one doesn't follow straight on. Catch-up already says what it's playing, and
    a TV that paused live TV is somewhere behind the guide, so neither is listed."""
    leases = [x for x in leases if not x.catchup_title and x.id not in timeshift.recordings]
    if not leases:
        return {}
    now = int(datetime.now(timezone.utc).timestamp())
    with session_scope() as s:
        guides = {
            c.id: (c.guide_source_id, c.epg_id)
            for c in s.scalars(select(SourceChannel).where(
                SourceChannel.id.in_({i for x in leases for i in (x.channel_id, x.asked_channel_id) if i}),
                SourceChannel.epg_id != ""))
        }
    by_source: dict[int, set[str]] = {}
    for source_id, gid in guides.values():
        by_source.setdefault(source_id, set()).add(gid)
    showing = {
        (source_id, gid): progs
        for source_id, gids in by_source.items()
        for gid, progs in epg_store.now_next(source_id, sorted(gids), now).items()
        if progs
    }
    out = {}
    for x in leases:
        # Playing from another provider (its own was full): the channel it asked for may be
        # the one with a guide.
        progs = showing.get(guides.get(x.channel_id)) or showing.get(guides.get(x.asked_channel_id))
        if not progs:
            continue
        d = out[x.id] = {}
        p = progs[0] if progs[0].start <= now else None  # None: a gap in the guide
        if p is not None:
            d |= {"title": p.title, "percent": (now - p.start) * 100 // max(1, p.stop - p.start),
                  "left": p.stop - now}
        if (nxt := next((n for n in progs if n.start > now), None)) is not None:
            d["next"] = nxt.title
            if p is None or nxt.start - p.stop >= 60:
                d["next_in"] = nxt.start - now
    return out




@router.get("")
def dashboard(request: Request):
    with session_scope() as s:
        sources = s.scalars(select(Source).order_by(Source.name)).all()
        counts = dict(
            s.execute(
                select(SourceChannel.source_id, func.count())
                .where(SourceChannel.present.is_(True))
                .group_by(SourceChannel.source_id)
            ).all()
        )
        pending = s.scalars(select(Device).where(Device.status == "pending")).all()
        approved = s.scalar(select(func.count()).where(Device.status == "approved"))
        channels = s.scalar(select(func.count()).select_from(all_channels_stmt().subquery()))
        version = get_setting(s, "lineup_version")
        audit = accounts.recent_audit(s, 25) if accounts.can(current_user(request), "owner") else []
    if "x-live-refresh" not in request.headers and accounts.can(current_user(request), "now_playing"):
        reconcile.overview_opened([x.id for x in sources if x.enabled and x.type == "xtream"])
    leases = slots.active()
    playing = [
        {
            "source": src,
            "leases": (mine := [x for x in leases if x.source_id == src.id]),
            "connections": slots.connections(mine),
            "capacity": slots.capacity(src.id, src.max_streams),
            "external": slots.external.get(src.id, 0),
            "contested": reconcile.contested(src.id),
        }
        for src in sources
        if src.enabled or any(x.source_id == src.id for x in leases)
    ]
    return render(
        request,
        "dashboard.html",
        playing=playing,
        categories=_categories(leases),
        on_now=_on_now(leases),
        vpn_status=vpn.status() if any(x.vpn == 1 for x in sources) or vpn.configured() else None,
        vpn2_status=vpn.status(2) if any(x.vpn == 2 for x in sources) or vpn.configured(2) else None,
        vpn_locations=vpn.locations() if vpn.configured() else [],
        vpn_chosen=vpn.chosen() if vpn.configured() else ("", ""),
        sources=sources,
        counts=counts,
        pending=pending,
        expiry=[w for src in sources if (w := account_warning(src))],
        approved=approved,
        channels=channels,
        lineup_version=version,
        audit=audit,
        server_update=github_releases.server_update() if accounts.can(current_user(request), "owner") else None,
    )




@router.post("/vpn/location", dependencies=needs("vpn"))
async def vpn_location(request: Request):
    """Pick the VPN's country (and city). Stored, so it survives gluetun restarting."""
    form = await form_data(request)
    country, _, city = str(form.get("location", "")).partition("|")
    known = dict(vpn.locations())
    if country not in known or (city and city not in known[country]):
        flash(request, "Pick a location from the list.", "error")
        return back("/admin")
    if err := await asyncio.to_thread(vpn.apply_location, country, city):
        flash(request, err, "error")
        return back("/admin")
    with session_scope() as s:
        set_setting(s, "vpn_country", country)
        set_setting(s, "vpn_city", city)
    where = f"{city}, {country}" if city else country
    flash(request, f"VPN moving to {where}. TVs on VPN sources pause for a few seconds while it reconnects.")
    return back("/admin")


@router.post("/vpn/reconnect", dependencies=needs("vpn"))
async def vpn_reconnect(request: Request):
    form = await form_data(request)
    slot = 2 if str(form.get("slot", "")) == "2" else 1
    name = "Second VPN" if slot == 2 else "VPN"
    if err := await asyncio.to_thread(vpn.reconnect, slot):
        flash(request, err, "error")
    else:
        flash(request, f"{name} reconnecting. TVs on its sources pause for a few seconds.")
    return back("/admin")


@router.post("/streams/{lease_id}/stop", dependencies=needs("stop_streams"))
async def stream_stop(request: Request, lease_id: str):
    form = await form_data(request)
    lease = next((x for x in slots.active() if x.id == lease_id), None)
    if lease is not None and is_recording(lease.device_id) and not lease.device_id.startswith(FILLING):  # someone's recording: the Recordings page's rules
        rec_id = int(lease.device_id.removeprefix(recorder.RECORDING))
        return _stop_recording(request, rec_id, "/admin")
    if slots.stop(lease_id, message=str(form.get("message", ""))):
        what = f"Stopped {lease.device_name}'s stream ({lease.channel_name})" if lease else "Stream stopped"
        if lease and lease.device_id.startswith("app-"):  # another app (other_apps.py)
            flash(request, f"{what}. It can't play anything for a minute, so it doesn't start again by itself.")
        else:
            flash(request, f"{what}. The TV stops within about 10 seconds.")
    else:
        flash(request, "That stream had already ended.")
    target = str(form.get("next", "/admin"))
    return back(target if target.startswith("/admin") else "/admin")


# ---- sources -----------------------------------------------------------------


def _channel_counts(s) -> dict[int, int]:
    return dict(
        s.execute(
            select(SourceChannel.source_id, func.count())
            .where(SourceChannel.present.is_(True))
            .group_by(SourceChannel.source_id)
        ).all()
    )


@router.get("/sources", dependencies=needs("sources", "lineup"))
def sources_list(request: Request):
    with session_scope() as s:
        sources = s.scalars(select(Source).order_by(Source.sort, Source.name)).all()
        counts = _channel_counts(s)
        ranges = number_ranges(s)
        overlaps = number_overlaps(s)
        only_for = source_accounts(s)
    from ..streams.reconcile import down

    return render(request, "sources.html", sources=sources, counts=counts, ranges=ranges, overlaps=overlaps,
                  down=dict(down), only_for=only_for)


@router.get("/sources/new", dependencies=needs("sources"))
def source_new(request: Request):
    return render(request, "source_form.html", source=None, is_new=True, **_audience(request))


@router.get("/sources/{source_id}/edit", dependencies=needs("sources"))
def source_edit(request: Request, source_id: int):
    with session_scope() as s:
        src = s.get(Source, source_id)
        if src is None:
            raise HTTPException(404)
        chosen = {u.id for u in source_accounts(s).get(source_id, [])}
    return render(request, "source_form.html", source=src, is_new=False, **_audience(request, chosen))


def _audience(request: Request, chosen: set[int] | None = None) -> dict:
    """For the source form's "Who gets it" (owners only): every account, and those ticked."""
    if not accounts.can(current_user(request), "owner"):
        return {"people": [], "chosen": set()}
    with session_scope() as s:
        people = s.scalars(select(accounts.User).order_by(accounts.User.name, accounts.User.username)).all()
    return {"people": people, "chosen": chosen or set()}


def _chosen_accounts(form) -> set[int]:
    return {as_int(v) for v in form.getlist("account")}


def _apply_audience(s, src: Source, form) -> str | None:
    """Who gets a source: everyone, or the accounts ticked. Returns an error message, or
    None. Only owners' forms have it (the callers check); without it nothing changes."""
    if "audience" not in form:
        return None
    household = form.get("audience") != "accounts"
    ids = set() if household else set(
        s.scalars(select(accounts.User.id).where(accounts.User.id.in_(_chosen_accounts(form)))))
    if not household and not ids:
        return "Tick at least one account, or choose everyone in the house."
    src.household = household
    s.flush()
    s.execute(delete(SourceAccount).where(SourceAccount.source_id == src.id))
    s.add_all(SourceAccount(source_id=src.id, user_id=i) for i in ids)
    return None


# Free services that need no address or login: the address stored for each.
FREE_SERVICES = {"pluto": pluto.BOOT_URL, "plex": plex.CHANNELS_URL}
SERVICE_NAMES = {"pluto": "Pluto TV", "plex": "Plex"}


def _apply_source_form(src: Source, form, keep_login: bool = False) -> str | None:
    """Copy form fields onto src. Returns an error message, or None. With [keep_login]
    (non-owners editing), the type, address, login and guide address stay as stored."""
    name = str(form.get("name", "")).strip()
    stype = src.type if keep_login else str(form.get("type", ""))
    url = src.url if keep_login else str(form.get("url", "")).strip()
    if not name:
        return "Give the source a name."
    if stype not in ("m3u", "xtream", "pluto", "plex"):
        return "Choose Xtream Codes, M3U, Pluto TV or Plex."
    if stype in FREE_SERVICES and not keep_login:
        url = FREE_SERVICES[stype]  # nothing to enter: no address or login
    if not url:
        return "Enter the playlist URL or Xtream server address."
    src.name = name
    if not keep_login:
        if (err := _apply_login(src, form, stype, url)) is not None:
            return err
    return _apply_settings(src, form)


def _apply_login(src: Source, form, stype: str, url: str) -> str | None:
    src.type = stype
    src.url = normalise_base_url(url) if stype == "xtream" else url
    src.username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    if password or not src.password:
        src.password = password  # blank on edit keeps the stored password
    if stype == "xtream" and not (src.username and src.password):
        return "Xtream Codes sources need a username and password."
    if stype in ("m3u", "pluto", "plex"):
        # An M3U URL carries its own credentials, and Pluto and Plex need none; don't keep stale
        # Xtream ones around.
        src.username = ""
        src.password = ""
    src.epg_url = str(form.get("epg_url", "")).strip()
    return None


def _apply_settings(src: Source, form) -> str | None:
    src.mode = "proxy" if form.get("mode") == "proxy" else "direct"
    # "vpn": "" none, "1" the main VPN, "2" the second. (A plain via_vpn checkbox means 1.)
    choice = str(form.get("vpn", "1" if form.get("via_vpn") else ""))
    src.via_vpn = choice in ("1", "2")
    src.vpn_slot = 2 if choice == "2" else 1
    if src.vpn == 1 and not vpn.configured():
        return "There's no VPN set up on the server yet (see VPN_PROXY in .env), so this source can't use it."
    if src.vpn == 2 and not vpn.configured(2):
        return "The second VPN isn't set up on the server yet (see VPN2_PROXY in .env), so this source can't use it."
    if src.type in FREE_SERVICES and src.via_vpn and src.mode != "proxy":
        # In direct mode the TVs would fetch the streams from the house, not the VPN's country.
        return f"{SERVICE_NAMES[src.type]} through the VPN needs Proxy mode, so the streams come from the VPN's country too."
    src.max_streams = max(1, as_int(form.get("max_streams"), 2))
    preset = str(form.get("user_agent_preset", "vlc"))
    src.user_agent_preset = preset if preset in PRESETS else "vlc"
    src.user_agent_custom = str(form.get("user_agent_custom", "")).strip()
    src.refresh_hours = max(1, as_int(form.get("refresh_hours"), 24))
    src.enabled = as_bool(form.get("enabled"))
    src.new_categories_excluded = form.get("new_categories") == "exclude"
    if form.get("number_start") not in (None, ""):
        src.number_start = max(1, as_int(form.get("number_start"), src.number_start or 1))
    if form.get("sort") not in (None, ""):
        src.sort = as_sort(form.get("sort"), src.sort or 0)
    return None


@router.post("/sources/new", dependencies=needs("sources"))
async def source_create(request: Request):
    form = await form_data(request)
    src = Source(name="", type="m3u", url="", password="", user_agent_custom="")
    with session_scope() as s:
        # Defaults: next position, and channel numbers after every number already in use.
        src.sort = (s.scalar(select(func.max(Source.sort))) or 0) + 1
        src.number_start = next_number_start(s)
    error = _apply_source_form(src, form)
    owner = accounts.can(current_user(request), "owner")
    if not error:
        with session_scope() as s:
            # Who gets it is settled before anything is fetched, so it's never on anyone
            # else's TVs, not even for a moment.
            s.add(src)
            s.flush()
            source_id = src.id
            if owner and (error := _apply_audience(s, src, form)):
                s.rollback()
    if error:
        flash(request, error, "error")
        src.household = form.get("audience") != "accounts"  # the form as it was sent
        return render(request, "source_form.html", source=src, is_new=True,
                      **_audience(request, _chosen_accounts(form)))
    ok, message = await refresh_source(source_id)
    if ok:
        _guide_after_add(source_id)
        message += ". Fetching its guide"
    flash(request, f"Source added. First refresh: {message}", "ok" if ok else "error")
    return back(f"/admin/sources/{source_id}/categories" if ok else "/admin/sources")


@router.post("/sources/{source_id}/edit", dependencies=needs("sources"))
async def source_update(request: Request, source_id: int):
    form = await form_data(request)
    with session_scope() as s:
        src = s.get(Source, source_id)
        if src is None:
            raise HTTPException(404)
        owner = accounts.can(current_user(request), "owner")
        error = _apply_source_form(src, form, keep_login=not owner)
        if owner and not error:
            error = _apply_audience(s, src, form)
        if error:
            s.rollback()
            flash(request, error, "error")
            return back(f"/admin/sources/{source_id}/edit")
        bump_lineup_version(s)
    flash(request, "Source saved.")
    return back("/admin/sources")


@router.post("/sources/{source_id}/refresh", dependencies=needs("sources"))
async def source_refresh(request: Request, source_id: int):
    await form_data(request)
    ok, message = await refresh_source(source_id)
    flash(request, f"Refresh: {message}", "ok" if ok else "error")
    return back("/admin/sources")


_guide_tasks: set[asyncio.Task] = set()


@router.post("/sources/{source_id}/guide", dependencies=needs("sources", "lineup"))
async def source_guide(request: Request, source_id: int):
    """Fetch the programme guide now. A big guide takes a minute, so it runs in the background."""
    await form_data(request)
    _start_guide_fetch(source_id)
    flash(request, "Fetching the guide. A large one takes a minute or two: this page shows the result when it's done.")
    return back("/admin/sources")


@router.post("/sources/{source_id}/delete", dependencies=needs("sources"))
async def source_delete(request: Request, source_id: int):
    form = await form_data(request)
    if not as_bool(form.get("confirm")):
        flash(request, "Tick the confirmation box to delete this source.", "error")
        return back(f"/admin/sources/{source_id}/edit")
    with session_scope() as s:
        src = s.get(Source, source_id)
        if src is not None:
            # Channels elsewhere that borrowed this source's guide go back to automatic.
            for c in s.scalars(select(SourceChannel).where(
                (SourceChannel.epg_override_source_id == source_id) | (SourceChannel.epg_source_id == source_id)
            )):
                if c.epg_override_source_id == source_id:
                    c.epg_override, c.epg_override_source_id = "", None
                if c.epg_source_id == source_id:
                    c.epg_id, c.epg_source_id = "", None
            s.delete(src)
            bump_lineup_version(s)
    epg_store.remove(source_id)
    flash(request, "Source deleted, with its channels and its favourite groups.")
    return back("/admin/sources")


# ---- categories and channels (exclusions) -------------------------------------


@router.get("/sources/{source_id}/categories", dependencies=needs("lineup"))
def source_categories(request: Request, source_id: int):
    with session_scope() as s:
        src = s.get(Source, source_id)
        if src is None:
            raise HTTPException(404)
        cats = s.scalars(
            select(SourceCategory)
            .where(SourceCategory.source_id == source_id, SourceCategory.present.is_(True))
            .order_by(SourceCategory.sort)
        ).all()
        totals = dict(
            s.execute(
                select(SourceChannel.category_id, func.count())
                .where(SourceChannel.source_id == source_id, SourceChannel.present.is_(True))
                .group_by(SourceChannel.category_id)
            ).all()
        )
        excluded = dict(
            s.execute(
                select(SourceChannel.category_id, func.count())
                .where(
                    SourceChannel.source_id == source_id,
                    SourceChannel.present.is_(True),
                    SourceChannel.excluded.is_(True),
                )
                .group_by(SourceChannel.category_id)
            ).all()
        )
    return render(
        request, "categories.html", source=src, cats=cats, totals=totals, excluded=excluded
    )


@router.post("/sources/{source_id}/categories", dependencies=needs("lineup"))
async def source_categories_save(request: Request, source_id: int):
    form = await form_data(request)
    action = form.get("action", "save")
    included = {as_int(v) for v in form.getlist("included")}
    with session_scope() as s:
        src = s.get(Source, source_id)
        if src is None:
            raise HTTPException(404)
        if action == "save":
            src.night_mode = as_bool(form.get("source_night"))
        cats = s.scalars(
            select(SourceCategory).where(
                SourceCategory.source_id == source_id, SourceCategory.present.is_(True)
            )
        ).all()
        for cat in cats:
            if action == "include_all":
                cat.excluded = False
            elif action == "exclude_all":
                cat.excluded = True
            else:
                cat.excluded = cat.id not in included
                if f"night_{cat.id}" in form:
                    cat.night_mode = {"on": True, "off": False}.get(str(form.get(f"night_{cat.id}")))
        bump_lineup_version(s)
        shown = sum(1 for c in cats if not c.excluded)
        night = sum(1 for c in cats if nightmode.category_on(c))
    flash(request, f"Saved. {shown} of {len(cats)} categories are shown on the TVs"
                   + (f", {night} with Night Mode." if night else "."))
    return back(f"/admin/sources/{source_id}/categories")


@router.get("/sources/{source_id}/channels", dependencies=needs("lineup"))
def source_channels(request: Request, source_id: int, category: int | None = None, q: str = "", noguide: int = 0):
    with session_scope() as s:
        src = s.get(Source, source_id)
        if src is None:
            raise HTTPException(404)
        cat = s.get(SourceCategory, category) if category else None
        stmt = (
            select(SourceChannel)
            .options(selectinload(SourceChannel.source), selectinload(SourceChannel.category).selectinload(SourceCategory.source))
            .where(SourceChannel.source_id == source_id, SourceChannel.present.is_(True))
        )
        if cat is not None:
            stmt = stmt.where(SourceChannel.category_id == cat.id)
        if q:
            stmt = stmt.where(SourceChannel.name.ilike(f"%{q}%"))
        if noguide:
            stmt = stmt.where(SourceChannel.epg_id == "", SourceChannel.excluded.is_(False))
        rows = s.scalars(stmt.order_by(SourceChannel.position).limit(CHANNEL_PAGE + 1)).all()
        source_names = dict(s.execute(select(Source.id, Source.name)).all())
    return render(
        request,
        "channels.html",
        source=src,
        cat=cat,
        q=q,
        noguide=noguide,
        source_names=source_names,
        rows=rows[:CHANNEL_PAGE],
        truncated=len(rows) > CHANNEL_PAGE,
    )


@router.post("/sources/{source_id}/channels", dependencies=needs("lineup"))
async def source_channels_save(request: Request, source_id: int):
    """Saves include/exclude for the channels that were shown on the page."""
    form = await form_data(request)
    shown = {as_int(v) for v in form.getlist("shown")}
    included = {as_int(v) for v in form.getlist("included")}
    with session_scope() as s:
        rows = s.scalars(
            select(SourceChannel).where(
                SourceChannel.source_id == source_id, SourceChannel.id.in_(shown)
            )
        ).all()
        for ch in rows:
            ch.excluded = ch.id not in included
            if f"night_{ch.id}" in form:
                ch.night_mode = {"on": True, "off": False}.get(str(form.get(f"night_{ch.id}")))
        bump_lineup_version(s)
    flash(request, f"Saved. {len(included & shown)} of {len(rows)} channels shown on the TVs.")
    return back(str(form.get("return_to") or f"/admin/sources/{source_id}/channels"))


# ---- Night Mode --------------------------------------------------------------------


@router.get("/night-mode", dependencies=needs("lineup"))
def night_mode_page(request: Request):
    with session_scope() as s:
        values = nightmode.params(s)
        srcs = s.scalars(select(Source).where(Source.night_mode.is_(True)).order_by(Source.sort, Source.name)).all()
        cats = s.scalars(
            select(SourceCategory).options(selectinload(SourceCategory.source))
            .where(SourceCategory.present.is_(True), SourceCategory.night_mode.is_not(None))
            .order_by(SourceCategory.source_id, SourceCategory.sort)
        ).all()
        chans = s.scalars(
            select(SourceChannel)
            .options(selectinload(SourceChannel.source), selectinload(SourceChannel.category).selectinload(SourceCategory.source))
            .where(SourceChannel.present.is_(True), SourceChannel.night_mode.is_not(None))
            .order_by(SourceChannel.source_id, SourceChannel.position)
        ).all()
    return render(request, "night_mode.html", controls=nightmode.CONTROLS,
                  values=values, defaults=nightmode.DEFAULTS, srcs=srcs, cats=cats, chans=chans)


@router.post("/night-mode", dependencies=needs("lineup"))
async def night_mode_save(request: Request):
    form = await form_data(request)
    with session_scope() as s:
        if form.get("action") == "reset":
            nightmode.save_params(s, {})
            msg = "Night Mode's compressor and limiter are back to their default values."
        else:
            values = {}
            for c in nightmode.CONTROLS:
                try:
                    values[c.key] = float(str(form.get(c.key, c.default)))
                except ValueError:
                    values[c.key] = c.default
            saved = nightmode.save_params(s, values)
            changed = [f"{c.section.lower()} {c.label.lower()} {c.format(saved[c.key])}"
                       for c in nightmode.CONTROLS if saved[c.key] != c.default]
            msg = "Night Mode saved" + (f" ({', '.join(changed)})." if changed else " with the default values.")
        bump_lineup_version(s)
    flash(request, msg)
    return back("/admin/night-mode")


# ---- a channel's guide (manual override) -----------------------------------------


def _start_guide_fetch(source_id: int) -> None:
    task = asyncio.create_task(epg_ingest.refresh_guide(source_id))
    _guide_tasks.add(task)
    task.add_done_callback(_guide_tasks.discard)


def _guide_after_add(source_id: int) -> None:
    """A new source's guide, fetched straight away rather than at the guide scheduler's
    next round. (Turned off in tests: see conftest.)"""
    _start_guide_fetch(source_id)


@router.get("/channels/{channel_id}/guide", dependencies=needs("lineup"))
def channel_guide(request: Request, channel_id: int, q: str | None = None):
    """Which guide a channel uses, and a search of every source's guide to pick another."""
    with session_scope() as s:
        ch = s.scalar(select(SourceChannel).options(selectinload(SourceChannel.source)).where(SourceChannel.id == channel_id))
        if ch is None:
            raise HTTPException(404)
        sources = s.scalars(select(Source).order_by(Source.sort, Source.id)).all()
        names = {x.id: x.name for x in sources}
    query = ch.name if q is None else q
    words = query.lower().split()[:6]
    results = []
    for src in sources:
        found = epg_store.guide_channels(src.id, words) if words else []
        results.append({"source": src, "channels": found})
    current = None
    if ch.epg_id:
        gsrc = ch.guide_source_id
        nn = epg_store.now_next(gsrc, [ch.epg_id], int(datetime.now(timezone.utc).timestamp())).get(ch.epg_id, [])
        current = {
            "id": ch.epg_id, "source": names.get(gsrc, "?"),
            "name": epg_store.guide_channel_name(gsrc, ch.epg_id) or ch.epg_id, "now_next": nn,
        }
    pending = None
    if ch.epg_override and (ch.epg_id != ch.epg_override or ch.guide_source_id != (ch.epg_override_source_id or ch.source_id)):
        osrc = ch.epg_override_source_id or ch.source_id
        pending = {"id": ch.epg_override, "source": names.get(osrc, "?"),
                   "name": epg_store.guide_channel_name(osrc, ch.epg_override) or ch.epg_override}
    return render(request, "channel_guide.html", ch=ch, q=query, results=results, current=current, pending=pending)


@router.post("/channels/{channel_id}/guide", dependencies=needs("lineup"))
async def channel_guide_save(request: Request, channel_id: int):
    form = await form_data(request)
    action = str(form.get("action", ""))
    fetch: int | None = None
    with session_scope() as s:
        ch = s.get(SourceChannel, channel_id)
        if ch is None:
            raise HTTPException(404)
        if action == "use":
            gsrc = as_int(form.get("source_id"))
            gid = str(form.get("guide_id", "")).strip()[:200]
            if not gid or s.get(Source, gsrc) is None:
                raise HTTPException(400)
            ch.epg_override = gid
            ch.epg_override_source_id = None if gsrc == ch.source_id else gsrc
            if epg_store.has_programmes(gsrc, gid):
                ch.epg_id, ch.epg_source_id = gid, (None if gsrc == ch.source_id else gsrc)
                msg = f"{ch.name} now uses that guide. The TVs show it within a minute."
            else:
                fetch = gsrc
                msg = (f"Saved. Fetching that guide again so it keeps {ch.name}'s programmes: "
                       "a large guide takes a minute or two.")
        elif action == "auto":
            ch.epg_override, ch.epg_override_source_id = "", None
            if ch.tvg_id and epg_store.has_programmes(ch.source_id, ch.tvg_id):
                ch.epg_id, ch.epg_source_id = ch.tvg_id, None
                msg = f"{ch.name} is back to its automatic guide."
            else:
                ch.epg_id, ch.epg_source_id = "", None
                fetch = ch.source_id
                msg = f"{ch.name} is back to automatic. Fetching its provider's guide to match it again."
        else:
            raise HTTPException(400)
        bump_lineup_version(s)
    if fetch is not None:
        _start_guide_fetch(fetch)
    flash(request, msg)
    return back(f"/admin/channels/{channel_id}/guide")


@router.get("/channels/{channel_id}/links", dependencies=needs("lineup"))
def channel_links(request: Request, channel_id: int, q: str = ""):
    """The same channel on other providers: used when this channel's provider is full."""
    with session_scope() as s:
        ch = s.scalar(select(SourceChannel).options(selectinload(SourceChannel.source)).where(SourceChannel.id == channel_id))
        if ch is None:
            raise HTTPException(404)
        linked = links.linked(s, ch, limit=100, sources=None)
        manual = links.manual_links(s, ch.id)
        unlinked = []
        ids = [i for i, k in manual.items() if k == "unlink"]
        if ids:
            unlinked = s.scalars(
                select(SourceChannel).options(selectinload(SourceChannel.source)).where(SourceChannel.id.in_(ids))
            ).all()
        others = s.scalar(select(func.count()).select_from(Source).where(Source.id != ch.source_id, Source.enabled))
        found = []
        if q.strip():
            have = {c.id for c, _ in linked}
            found = [
                c for c in s.scalars(
                    select(SourceChannel)
                    .join(Source, Source.id == SourceChannel.source_id)
                    .options(selectinload(SourceChannel.source), selectinload(SourceChannel.category))
                    .where(
                        SourceChannel.source_id != ch.source_id, SourceChannel.present, Source.enabled,
                        SourceChannel.name.ilike(f"%{q.strip()}%"),
                    )
                    .order_by(Source.sort, SourceChannel.position)
                    .limit(60)
                )
                if c.id not in have
            ]
    return render(request, "channel_links.html", ch=ch, linked=linked, manual=manual, unlinked=unlinked,
                  others=others, q=q, found=found)


@router.post("/channels/{channel_id}/links", dependencies=needs("lineup"))
async def channel_links_save(request: Request, channel_id: int):
    form = await form_data(request)
    action = str(form.get("action", ""))
    with session_scope() as s:
        ch = s.get(SourceChannel, channel_id)
        other = s.scalar(
            select(SourceChannel).options(selectinload(SourceChannel.source))
            .where(SourceChannel.id == as_int(form.get("other_id")))
        )
        if ch is None or other is None or other.source_id == ch.source_id or action not in ("link", "unlink", "auto"):
            raise HTTPException(400)
        links.set_link(s, ch.id, other.id, None if action == "auto" else action)
        where = f"{other.name} on {other.source.name}"
        msg = {
            "link": f"Linked to {where}.",
            "unlink": f"Unlinked from {where}.",
            "auto": f"{where} is back to automatic matching.",
        }[action]
    flash(request, msg)
    return back(f"/admin/channels/{channel_id}/links" + (f"?q={quote(str(form.get('q')))}" if form.get("q") else ""))


# ---- viewing stats ------------------------------------------------------------


@router.get("/viewing", dependencies=needs("now_playing"))
def viewing(request: Request, days: int = 30):
    days = days if days in (1, 7, 30, 90, 365) else 30
    stats.flush()  # include streams that ended in the last half minute
    with session_scope() as s:
        data = stats.summary(s, days)
    return render(request, "viewing.html", st=data, playing=slots.active())


# ---- recordings --------------------------------------------------------------


@router.get("/recordings", dependencies=needs("watch", "recordings"))
def recordings_page(request: Request):
    if not recordings.on():
        return back("/admin")
    with session_scope() as s:
        recs = recordings.listing(s, current_user(request))
    return render(request, "recordings.html", recs=recs, space=recordings.space())


def _stop_recording(request: Request, rec_id: int, then: str) -> RedirectResponse:
    me = current_user(request)
    with session_scope() as s:
        r = recordings.get(s, me, rec_id)
        ok = r is not None and recordings.may_stop(me, r)
        title, booked = (r.title, r.state == "scheduled") if r is not None else ("", False)
        gone = r is None or r.state not in recordings.ACTIVE
    if gone:
        flash(request, "That recording had already ended.", "error")
    elif not ok:
        flash(request, "Only whoever asked for that recording can stop it, or someone with the Recordings permission.", "error")
    else:
        recorder.stop(rec_id, by=me.display)
        flash(request, f"{title} won't be recorded." if booked else f"Stopped recording {title}. What it has so far is kept.")
    return back(then)


@router.post("/recordings/{rec_id}/stop", dependencies=needs("watch", "recordings"))
async def recording_stop(request: Request, rec_id: int):
    await form_data(request)
    return _stop_recording(request, rec_id, "/admin/recordings")


@router.post("/recordings/{rec_id}/delete", dependencies=needs("recordings"))
async def recording_delete(request: Request, rec_id: int):
    await form_data(request)
    me = current_user(request)
    with session_scope() as s:
        r = recordings.get(s, me, rec_id)
        title = r.title if r is not None else ""
        done = r is not None and recordings.may_delete(me, r) and recordings.delete(s, r)
    if done:
        flash(request, f"Deleted {title}.")
    else:
        flash(request, "That recording couldn't be deleted.", "error")
    return back("/admin/recordings")


# ---- favourites --------------------------------------------------------------


def _fav_owner(request: Request, account) -> int | None:
    """The ?account= being managed (None: the household's), if this person may."""
    owner = as_int(account) or None
    if not may_manage_lists(current_user(request), owner):
        raise Forbidden(("favourites",) if owner is None else ("owner",))
    return owner


def _fav_page(owner: int | None) -> str:
    return "/admin/favourites" + (f"?account={owner}" if owner else "")


@router.get("/favourites")
def favourites(request: Request, account: str = ""):
    me = current_user(request)
    if not account and not may_manage_lists(me, None):
        with session_scope() as s:
            if has_own_lists(s, me.id):  # without the Favourites permission: just their own
                return back(f"/admin/favourites?account={me.id}")
    owner = _fav_owner(request, account)
    with session_scope() as s:
        if owner is not None and not has_own_lists(s, owner):
            return back("/admin/favourites")
        groups = ordered_fav_groups(s, owner)
        sources = s.scalars(select(Source).where(available(owner)).order_by(Source.sort, Source.name)).all()
        # A source turned into someone else's: these lists keep its groups, but don't show them.
        not_shown = {g.id for g in groups if g.source_id and g.source_id not in {x.id for x in sources}}
        folders = [g for g in groups if g.folder]
        inside = {g.id: sum(1 for c in groups if c.parent_id == g.id) for g in folders}
        tabs = [u for u in accounts_with_lists(s) if may_manage_lists(me, u.id)]
        person = s.get(accounts.User, owner) if owner else None
        devices = s.scalars(select(Device).where(Device.status == "approved").order_by(Device.name)).all()
        # TVs and browsers showing these lists.
        showing = [d for d in devices if lists_owner(s, d) == owner]
        without = [] if not me.owner else [
            u for u in s.scalars(select(accounts.User).order_by(accounts.User.name, accounts.User.username))
            if u.id not in {x.id for x in tabs}]
    return render(request, "favourites.html", groups=groups, sources=sources, not_shown=not_shown, folders=folders, inside=inside,
                  household=may_manage_lists(me, None), owner=owner, person=person, tabs=tabs, showing=showing, without=without, web_browser=WEB_BROWSER)


def _ensure_own_lists(s, uid: int, copy_household: bool = True) -> bool:
    """ensure_own_lists, safe when two requests give the same account its lists at once:
    the second one's main list clashes with the first's (only one per account), which means
    the account has its lists already. A savepoint keeps the rest of the request's changes."""
    try:
        with s.begin_nested():
            return ensure_own_lists(s, uid, copy_household=copy_household)
    except IntegrityError:
        return False


@router.post("/favourites/accounts", dependencies=needs("owner"))
async def favourite_accounts(request: Request):
    """Give an account its own lists, or take them away (its TVs go back to the household's)."""
    form = await form_data(request)
    uid = as_int(form.get("user_id"))
    me = current_user(request)
    with session_scope() as s:
        user = s.get(accounts.User, uid)
        if user is None:
            raise HTTPException(404)
        mine = me is not None and me.id == user.id
        if form.get("action") == "remove":
            n = remove_own_lists(s, uid)
            if mine:
                flash(request, f"Deleted your own lists ({n}). Your TVs and browsers show the household's again.")
            else:
                flash(request, f"Deleted {user.display}'s own lists ({n}). Their TVs and browsers show the household's again.")
            return back("/admin/favourites")
        start = str(form.get("start", "copy"))  # copy | move | empty
        if not _ensure_own_lists(s, uid, copy_household=start in ("copy", "move")):
            flash(request, "You already have your own lists." if mine else f"{user.display} already has their own lists.", "error")
            return back(f"/admin/favourites?account={uid}")
        if start == "move":
            clear_household_lists(s)
        how = {"copy": ", copied from the household's", "move": ", moved from the household's (now empty)"}.get(start, "")
        if mine:
            flash(request, f"You now have your own lists{how}. Assign your TVs on the Devices page; your browsers use them already.")
        else:
            flash(request, f"{user.display} now has their own lists{how}."
                  " Assign their TVs on the Devices page; their browsers use them already.")
    return back(f"/admin/favourites?account={uid}")


@router.post("/favourites")
async def favourite_create(request: Request):
    form = await form_data(request)
    owner = _fav_owner(request, form.get("account"))
    try:
        with session_scope() as s:
            if owner is not None and not has_own_lists(s, owner):
                raise FavouriteError("That account no longer has its own lists.")
            if form.get("kind") == "folder":
                g = create_fav_folder(s, str(form.get("name", "")), as_int(form.get("source_id")), owner)
            else:
                g = create_fav_group(s, str(form.get("name", "")), as_int(form.get("source_id")), owner)
                folder_id = as_int(form.get("parent_id"))
                if folder_id:
                    set_fav_parent(s, g, folder_id)
            gid = g.id
    except FavouriteError as e:
        flash(request, str(e), "error")
        return back(_fav_page(owner))
    return back(f"/admin/favourites/{gid}")


@router.get("/favourites/{group_id}")
def favourite_edit(request: Request, group_id: int, q: str = ""):
    with session_scope() as s:
        g = s.scalar(
            select(FavGroup)
            .where(FavGroup.id == group_id)
            .options(
                selectinload(FavGroup.source),
                selectinload(FavGroup.members)
                .selectinload(FavGroupChannel.channel)
                .selectinload(SourceChannel.source),
            )
        )
        if g is None:
            raise HTTPException(404)
        _fav_owner(request, g.user_id)
        folders = s.scalars(select(FavGroup).where(FavGroup.folder.is_(True), FavGroup.source_id == g.source_id,
                                                   FavGroup.user_id.is_(None) if g.user_id is None
                                                   else FavGroup.user_id == g.user_id)
                            .order_by(FavGroup.sort, FavGroup.name)).all() if g.source_id else []
        person = s.get(accounts.User, g.user_id) if g.user_id else None
        children = s.scalars(select(FavGroup).where(FavGroup.parent_id == g.id).options(selectinload(FavGroup.members))
                             .order_by(FavGroup.sort, FavGroup.name)).all() if g.folder else []
        if g.folder:
            return render(request, "favourite_folder.html", g=g, children=children, person=person)
        candidates = []
        if q:
            in_group = {m.channel_id for m in g.members}
            stmt = (
                visible_channels_stmt(g.user_id)
                .options(selectinload(SourceChannel.source), selectinload(SourceChannel.category))
                .where(SourceChannel.name.ilike(f"%{q}%"))
            )
            if g.source_id is not None:
                stmt = stmt.where(SourceChannel.source_id == g.source_id)
            candidates = [
                c
                for c in s.scalars(stmt.order_by(Source.sort, SourceChannel.position).limit(60))
                if c.id not in in_group
            ]
    return render(request, "favourite_edit.html", g=g, q=q, candidates=candidates, folders=folders, person=person)


@router.post("/favourites/{group_id}")
async def favourite_update(request: Request, group_id: int):
    form = await form_data(request)
    action = form.get("action", "save")
    with session_scope() as s:
        g = s.scalar(
            select(FavGroup).where(FavGroup.id == group_id).options(selectinload(FavGroup.members))
        )
        if g is None:
            raise HTTPException(404)
        owner = _fav_owner(request, g.user_id)
        members = list(g.members)
        try:
            if action == "save":
                if not g.builtin:
                    g.name = str(form.get("name", "")).strip()[:60] or g.name
                g.sort = as_sort(form.get("sort"), g.sort)
                if "parent_id" in form and not g.folder and not g.builtin:
                    set_fav_parent(s, g, as_int(form.get("parent_id")) or None)
            elif action == "delete":
                if g.builtin:
                    flash(request, "The main Favourites list can't be deleted.", "error")
                    return back(f"/admin/favourites/{group_id}")
                was_folder = g.folder
                delete_fav_group(s, g)
                bump_lineup_version(s)
                flash(request, "Folder deleted; its groups are back at the top." if was_folder else "Favourite group deleted.")
                return back(_fav_page(owner))
            elif action == "add":
                set_membership(s, g, as_int(form.get("channel_id")), True)
            elif action in ("up", "remove"):
                cid = as_int(form.get("channel_id"))
                idx = next((i for i, m in enumerate(members) if m.channel_id == cid), None)
                if idx is not None:
                    if action == "up" and idx > 0:
                        members[idx - 1], members[idx] = members[idx], members[idx - 1]
                    elif action == "remove":
                        s.delete(members.pop(idx))
                    for i, m in enumerate(members):
                        m.sort = i
            bump_lineup_version(s)
        except FavouriteError as e:
            flash(request, str(e), "error")
    q = form.get("q")
    return back(f"/admin/favourites/{group_id}" + (f"?q={q}" if q else ""))


# ---- devices -----------------------------------------------------------------


WEB_BROWSER = "Web browser"  # the model of a /watch browser (see app/web/watch.py)
OTHER_APP = app_logins.OTHER_APP
DEVICE_TABS = {WEB_BROWSER: "browsers", OTHER_APP: "apps"}  # any other model is a TV


def _devices_page(device: Device | None) -> str:
    """The Devices page, on the tab [device] is listed under."""
    tab = DEVICE_TABS.get(device.model) if device is not None else None
    return f"/admin/devices?show={tab}" if tab else "/admin/devices"


# New logins for other apps: device id -> (password, when it was made). Shown to whoever made
# it, on the page they come back to, for NEW_LOGIN_S; only its hash is stored.
_new_logins: dict[str, tuple[str, float]] = {}
NEW_LOGIN_S = 600


def _show_login(request: Request, d: Device, password: str) -> None:
    for old in [k for k, (_, at) in _new_logins.items() if time.monotonic() - at > NEW_LOGIN_S]:
        del _new_logins[old]
    _new_logins[d.id] = (password, time.monotonic())
    request.session["new_login"] = d.id


def _login_to_show(request: Request, rows: list[Device]) -> dict | None:
    found = _new_logins.get(request.session.get("new_login") or "")
    d = next((d for d in rows if d.id == request.session.get("new_login") and d.status == "approved"), None)
    if found is None or d is None or time.monotonic() - found[1] > NEW_LOGIN_S:
        return None
    return {"name": d.name, "username": app_logins.username_of(d), "password": found[0]}


@router.get("/devices", dependencies=needs("tvs"))
def devices(request: Request, show: str = ""):
    """Three tabs: TVs (the app; pairing happens here), browsers watching at /watch, and
    logins for other apps (other_apps.py)."""
    with session_scope() as s:
        rows = s.scalars(select(Device).order_by(Device.status, Device.name, Device.created_at)).all()
        people = s.scalars(select(accounts.User).order_by(accounts.User.name, accounts.User.username)).all()
        with_lists = {u.id for u in accounts_with_lists(s)}
        own_sources: dict[int, list[str]] = {}  # account -> the sources only some accounts get
        for src_id, users in source_accounts(s).items():
            for u in users:
                own_sources.setdefault(u.id, []).append(s.get(Source, src_id).name)
        # What a new person's lists would start as (ensure_own_lists copies the household's).
        household_empty = not any(g.members or not g.builtin for g in ordered_fav_groups(s, None))
    tab = show if show in DEVICE_TABS.values() else "tvs"
    in_tab = [d for d in rows if DEVICE_TABS.get(d.model, "tvs") == tab]
    leases = slots.active()
    return render(
        request,
        "devices.html",
        tab=tab,
        tv_count=sum(1 for d in rows if d.status == "approved" and d.model not in DEVICE_TABS),
        app_count=sum(1 for d in rows if d.status == "approved" and d.model == OTHER_APP),
        apps_address=f"http://{request.url.hostname}:{app_logins.PORT}",
        new_login=_login_to_show(request, rows) if tab == "apps" else None,
        browser_count=sum(1 for d in rows if d.status == "approved" and d.model == WEB_BROWSER),
        pending=[d for d in rows if d.status == "pending"],
        approved=[d for d in in_tab if d.status == "approved"],
        revoked=[d for d in in_tab if d.status == "revoked"],
        watching={x.device_id: x for x in leases},
        categories=_categories(leases),
        people=people,
        names={u.id: u.display for u in people},
        with_lists=with_lists,
        own_sources=own_sources,
        household_empty=household_empty,
    )


def _sign_out_browser_owner(s, d: Device) -> str:
    """A browser is known only by a cookie it keeps itself, so revoking one is undone by
    clearing that cookie: it comes back as a new browser. What does stop it is signing its
    person out, everywhere (their session version, as for a password change). Returns their
    name, or "" if the account is gone."""
    person = s.get(accounts.User, d.user_id) if d.user_id else None
    if person is None:
        return ""
    person.session_version += 1
    return person.display


@router.post("/devices/apps/new", dependencies=needs("tvs"))
async def app_login_new(request: Request):
    """A login for another app (TiviMate, UHF...): see other_apps.py."""
    form = await form_data(request)
    name = str(form.get("name", "")).strip()
    if not name:
        flash(request, "Give the login a name, like TiviMate in the den.", "error")
        return back("/admin/devices?show=apps")
    with session_scope() as s:
        d, password = app_logins.create_login(s, name)
        _show_login(request, d, password)
    flash(request, f"Made a login for {d.name}.")
    return back("/admin/devices?show=apps")


@router.post("/devices/{device_id}", dependencies=needs("tvs"))
async def device_update(request: Request, device_id: str):
    form = await form_data(request)
    action = form.get("action")
    with session_scope() as s:
        d = s.get(Device, device_id)
        if d is None:
            raise HTTPException(404)
        page = _devices_page(d)
        name = str(form.get("name", "")).strip()
        if action == "approve":
            if d.status != "pending":
                flash(request, "That device isn't waiting for approval any more.", "error")
                return back("/admin/devices")
            if not name:
                flash(request, "Give the TV a name, like Living Room.", "error")
                return back("/admin/devices")
            token = new_token()
            d.status = "approved"
            d.name = name
            d.priority = max(0, min(100, as_int(form.get("priority"), 50)))
            d.token_hash = sha256(token)
            d.token_pending = token
            d.approved_at = utcnow()
            flash(request, f"Approved {name}. The TV continues on its own within a few seconds.")
        elif action == "save":
            d.name = name or d.name
            d.priority = max(0, min(100, as_int(form.get("priority"), d.priority)))
            d.auto_update = as_bool(form.get("auto_update"))
            # Only from a page that showed the box, and by someone who may delete them too.
            if "recordings_box" in form and accounts.can(current_user(request), "recordings"):
                d.manage_recordings = as_bool(form.get("manage_recordings"))
            note = ""
            if "user_id" in form and d.model != WEB_BROWSER:  # a browser follows its signed-in account
                uid = as_int(form.get("user_id")) or None
                person = s.get(accounts.User, uid) if uid else None
                if uid and person is None:
                    raise HTTPException(400)
                me = current_user(request)
                if (uid != d.user_id and person is not None and not has_own_lists(s, person.id)
                        and not (accounts.can(me, "owner") or me.id == person.id)):
                    # Assigning a TV here would give the person their own lists, which also moves
                    # their other TVs off the household's: only owners do that for someone else
                    # (Favourites page), as with /admin/favourites/accounts.
                    s.rollback()
                    flash(request, f"{person.display} doesn't have their own lists yet, and only an owner can "
                          "give them some. Nothing was saved.", "error")
                    return back(page)
                if (uid != d.user_id and person is not None and has_own_sources(s, person.id)
                        and not (accounts.can(me, "owner") or me.id == person.id)):
                    # It would also get sources an owner kept for this person.
                    s.rollback()
                    flash(request, f"{person.display} has sources of their own, so only they or an owner can "
                          "give them a TV. Nothing was saved.", "error")
                    return back(page)
                if uid != d.user_id:
                    d.user_id = uid
                    bump_lineup_version(s)
                    mine = me is not None and me.id == person.id if person else False
                    household_empty = not any(g.members or not g.builtin for g in ordered_fav_groups(s, None))
                    if person is None:
                        note = " It shows the household's lists."
                    elif _ensure_own_lists(s, person.id):
                        start = "start empty" if household_empty else "start as a copy of the household's"
                        note = (f" You didn't have your own lists yet: they {start}." if mine
                                else f" {person.display} didn't have their own lists yet: they {start}.")
                    else:
                        note = " It shows your lists." if mine else f" It shows {person.display}'s lists."
                    if person is not None and has_own_sources(s, person.id):
                        note += " It gets your own sources too." if mine else f" It gets {person.display}'s own sources too."
            flash(request, f"Saved {d.name}.{note}")
        elif action == "new_password" and d.model == OTHER_APP and d.status == "approved":
            slots.end_device(d.id)
            _show_login(request, d, app_logins.set_password(d))
            flash(request, f"{d.name} has a new password. The old one has stopped working.")
        elif action == "offer_update":
            releases.offer_update(d.id)
            newest = releases.latest()
            if d.auto_update:
                flash(request, f"{d.name} will install {newest.version_name if newest else 'the update'} by itself as soon as "
                      "nothing is playing, where the TV allows silent installs (Shizuku, or Android 12+ after one in-app update); "
                      "otherwise it offers it as usual.")
            else:
                flash(request, f"{d.name} will offer {newest.version_name if newest else 'the update'} within a minute "
                      "(10 seconds if it's playing). Someone at the TV presses Install now.")
        elif action == "revoke":
            slots.end_device(d.id)
            d.status = "revoked"
            d.token_hash = None
            d.token_pending = None
            if d.model == WEB_BROWSER:
                who = _sign_out_browser_owner(s, d)
                flash(request, f"Revoked {d.name or 'browser'}. " + (
                    f"{who} is signed out on every browser; they can sign in again unless you disable "
                    "their account or take away Watch in a browser." if who else "It can't watch any more."))
            else:
                flash(request, f"Revoked {d.name or 'device'}. It can't use House Tuner any more.")
        elif action == "delete":
            slots.end_device(d.id)
            if d.model == WEB_BROWSER and d.status == "approved":
                _sign_out_browser_owner(s, d)
            s.delete(d)
            flash(request, "Browser removed." if d.model == WEB_BROWSER
                  else "Login removed." if d.model == OTHER_APP
                  else "Device removed. If it opens the app again it gets a new pairing code.")
    return back(page)


# ---- settings ----------------------------------------------------------------


@router.get("/settings", dependencies=needs("owner"))
def settings_page(request: Request):
    with session_scope() as s:
        ua_vlc = get_setting(s, "ua_vlc")
        countries = sports.countries_found(s)
        chosen = sports.preferred_countries(s)
        only = sports.only_preferred(s)
        hidden = sports.hidden_leagues(s)
    backup = None if standby.is_standby() else standby.backup_status()
    return render(
        request, "settings.html", ua_vlc=ua_vlc, data_dir=str(get_settings().data_dir),
        sport_countries=countries, sport_chosen=chosen, sport_only=only,
        sport_leagues=sports.league_choices(), sport_hidden=hidden,
        backup=backup, synced=standby.sync_status() if standby.is_standby() else None,
        restart=restart.status() if restart.supported() else None, playing=restart.playing(),
        max_wait_h=restart.MAX_WAIT_S // 3600,
    )


@router.post("/settings", dependencies=needs("owner"))
async def settings_save(request: Request):
    form = await form_data(request)
    ua = str(form.get("ua_vlc", "")).strip()
    if not ua:
        flash(request, "The VLC user agent can't be empty.", "error")
        return back("/admin/settings")
    with session_scope() as s:
        set_setting(s, "ua_vlc", ua)
    flash(request, "Settings saved.")
    return back("/admin/settings")




@router.post("/settings/sports", dependencies=needs("owner"))
async def sports_settings_save(request: Request):
    form = await form_data(request)
    chosen = [c for c in form.getlist("country") if c in sports.COUNTRIES]
    if not chosen:
        flash(request, "Pick at least one country.", "error")
        return back("/admin/settings")
    with session_scope() as s:
        set_setting(s, "sports_countries", ",".join(chosen))
        set_setting(s, "sports_only_preferred", "1" if as_bool(form.get("only")) else "0")
        known = {lid for lid, _ in sports.league_choices()}
        set_setting(s, "sports_hidden_leagues", ",".join(x for x in form.getlist("hide") if x in known))
    flash(request, "Sports settings saved.")
    return back("/admin/settings")


@router.post("/restart", dependencies=needs("owner"))
async def restart_server(request: Request):
    form = await form_data(request)
    if not restart.supported():
        flash(request, "This server can't restart itself (it isn't running in Docker).", "error")
        return back("/admin/settings")
    which = "backup server" if standby.is_standby() else "server"
    if str(form.get("when", "")) == "now":
        restart.restart_now()
        flash(request, f"Restarting the {which}. This page comes back in about 20 seconds.")
    elif restart.playing() == 0:
        restart.restart_now()
        flash(request, f"Nobody is watching: restarting the {which}. This page comes back in about 20 seconds.")
    else:
        restart.restart_when_idle()
        flash(request, f"The {which} will restart once nobody is watching.")
    return back("/admin/settings")


@router.post("/restart/cancel", dependencies=needs("owner"))
async def restart_cancel(request: Request):
    await form_data(request)
    if restart.cancel():
        flash(request, "Restart cancelled.")
    else:
        flash(request, "There was no restart waiting.")
    return back("/admin/settings")


# ---- accounts ------------------------------------------------------------------------


def _owners_left(s, without: int | None = None) -> int:
    q = select(func.count()).select_from(accounts.User).where(accounts.User.owner.is_(True), accounts.User.active.is_(True))
    if without is not None:
        q = q.where(accounts.User.id != without)
    return s.scalar(q) or 0


def _apply_perms(user, form) -> None:
    user.owner = as_bool(form.get("owner"))
    chosen = [p for p in accounts.PERMISSIONS if as_bool(form.get(f"perm_{p}"))]
    user.permissions = ",".join(chosen)


@router.get("/users", dependencies=needs("owner"))
def users_page(request: Request):
    with session_scope() as s:
        people = s.scalars(select(accounts.User).order_by(accounts.User.owner.desc(), accounts.User.username)).all()
    return render(request, "users.html", people=people, permissions=accounts.PERMISSIONS, presets=accounts.PRESETS)


@router.post("/users", dependencies=needs("owner"))
async def users_create(request: Request):
    form = await form_data(request)
    username = str(form.get("username", "")).strip().lower()
    password = str(form.get("password", ""))
    if not accounts.USERNAME_RE.match(username):
        flash(request, "Usernames are 2 to 40 lower-case letters, digits, dots, dashes or underscores.", "error")
        return back("/admin/users")
    if err := accounts.password_problem(password):
        flash(request, err, "error")
        return back("/admin/users")
    preset = str(form.get("preset", ""))
    password_hash = await asyncio.to_thread(accounts.hash_password, password)  # ~50 ms of scrypt
    with session_scope() as s:
        if s.scalar(select(accounts.User).where(accounts.User.username == username)):
            flash(request, f"There's already an account called {username}.", "error")
            return back("/admin/users")
        # session_version starts random (models.new_session_version).
        user = accounts.User(username=username, name=str(form.get("name", "")).strip()[:80],
                             password_hash=password_hash)
        if preset == "owner":
            user.owner = True
        elif preset in accounts.PRESETS:
            user.permissions = ",".join(accounts.PRESETS[preset][1])
        s.add(user)
        s.flush()
        new_id = user.id
    flash(request, f"Account {username} added ({'owner' if preset == 'owner' else accounts.PRESETS.get(preset, ('no permissions',))[0]}).")
    return back(f"/admin/users/{new_id}")


@router.get("/users/{user_id}", dependencies=needs("owner"))
def user_page(request: Request, user_id: int):
    with session_scope() as s:
        user = s.get(accounts.User, user_id)
        if user is None:
            raise HTTPException(404)
    return render(request, "user_edit.html", person=user, permissions=accounts.PERMISSIONS,
                  person_perms=accounts.perms_of(user) if user.active else set(user.permissions.split(",")))


@router.post("/users/{user_id}", dependencies=needs("owner"))
async def user_save(request: Request, user_id: int):
    form = await form_data(request)
    action = str(form.get("action", "save"))
    me = current_user(request)
    password_hash = ""
    if action == "password":
        password = str(form.get("password", ""))
        if err := accounts.password_problem(password):
            flash(request, err, "error")
            return back(f"/admin/users/{user_id}")
        password_hash = await asyncio.to_thread(accounts.hash_password, password)
    with session_scope() as s:
        user = s.get(accounts.User, user_id)
        if user is None:
            raise HTTPException(404)
        if action == "save":
            was_owner = user.owner and user.active
            user.name = str(form.get("name", "")).strip()[:80]
            _apply_perms(user, form)
            user.active = as_bool(form.get("active"))
            if user.id == me.id and (not user.owner or not user.active):
                s.rollback()
                flash(request, "You can't take away your own owner access or disable yourself.", "error")
                return back(f"/admin/users/{user_id}")
            if was_owner and not (user.owner and user.active) and not _owners_left(s, without=user.id):
                s.rollback()
                flash(request, "Keep at least one active owner.", "error")
                return back(f"/admin/users/{user_id}")
            if not user.active:
                user.session_version += 1  # signs them out
            message = f"Saved {user.username}: " + (
                "disabled" if not user.active else "owner" if user.owner else
                (", ".join(accounts.PERMISSIONS[p][0] for p in user.permissions.split(",") if p) or "no permissions"))
        elif action == "password":
            user.password_hash = password_hash
            user.session_version += 1
            if user.id == me.id:
                request.session["uv"] = user.session_version
            message = ("New password set. You're signed out everywhere else." if user.id == me.id
                       else f"New password set for {user.username}. They're signed out everywhere.")
        elif action == "delete":
            if user.id == me.id:
                flash(request, "You can't delete your own account.", "error")
                return back(f"/admin/users/{user_id}")
            if user.owner and user.active and not _owners_left(s, without=user.id):
                flash(request, "Keep at least one active owner.", "error")
                return back(f"/admin/users/{user_id}")
            message = f"Deleted the account {user.username}."
            only_theirs = [s.get(Source, i).name for i, users in source_accounts(s).items()
                           if [u.id for u in users] == [user.id]]
            if only_theirs:
                message += (f" Nobody gets {', '.join(only_theirs)} now: choose who does, or delete it, "
                            "on the Sources page.")
            bump_lineup_version(s)  # their TVs are the household's now
            # Their browsers go too: a browser is "web-<id>-<cookie>", only ever theirs. (Their
            # TVs stay, showing the household's lists.)
            for d in s.scalars(select(Device).where(Device.user_id == user.id, Device.model == WEB_BROWSER)).all():
                slots.end_device(d.id)
                s.delete(d)
            s.delete(user)
        else:
            raise HTTPException(400)
    flash(request, message)
    return back("/admin/users" if action == "delete" else f"/admin/users/{user_id}")


@router.get("/account")
def account_page(request: Request):
    return render(request, "account.html", my_perms=[accounts.PERMISSIONS[p][0] for p in accounts.PERMISSIONS
                                                     if accounts.can(current_user(request), p)])


@router.post("/account")
async def account_save(request: Request):
    form = await form_data(request)
    me = current_user(request)
    with session_scope() as s:
        stored = s.get(accounts.User, me.id).password_hash
    # scrypt, twice: in a thread, so other pages and streams don't wait on it.
    if not await asyncio.to_thread(accounts.check_password, str(form.get("current", "")), stored):
        flash(request, "Your current password isn't right.", "error")
        return back("/admin/account")
    new = str(form.get("password", ""))
    if new != str(form.get("again", "")):
        flash(request, "The two new passwords don't match.", "error")
        return back("/admin/account")
    if err := accounts.password_problem(new):
        flash(request, err, "error")
        return back("/admin/account")
    password_hash = await asyncio.to_thread(accounts.hash_password, new)
    with session_scope() as s:
        user = s.get(accounts.User, me.id)
        if user.password_hash != stored:  # changed meanwhile (another tab): start again
            flash(request, "Your password was just changed somewhere else. Try again.", "error")
            return back("/admin/account")
        user.password_hash = password_hash
        user.session_version += 1
        request.session["uv"] = user.session_version
    flash(request, "Password changed. Other devices signed in as you are signed out.")
    return back("/admin/account")
