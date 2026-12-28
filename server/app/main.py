"""House Tuner server entry point."""

import asyncio
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, badges, fixtures, github_releases, nas, scores, standby, stats, tls, users, vpn
from .epg import ingest as epg_ingest
from .web.pages import router as pages_router
from .web.watch import router as watch_router
from .streams import webplay
from .admin.routes import public as admin_public
from .admin.fav_editor import router as fav_editor_router
from .admin.routes import router as admin_router
from .api.devices import router as devices_router
from .api.epg import router as epg_router
from .api.lineup import router as lineup_router
from .api.recordings import router as recordings_router
from .api.sports import router as sports_router
from .api.app_updates import router as app_updates_router
from .streams import fill, reconcile, recorder, recplay, timeshift
from .streams.proxy import hub
from .streams.slots import slots
from .api.streams import router as streams_router
from .auth import AdminRequired, Forbidden
from .config import get_settings
from .db import init_db, session_scope
from .sources import refresh

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs every request URL at INFO, and provider URLs contain the login: keep them out.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("housetuner.main")
_started_at = time.time()


def _session_secret() -> str:
    """Signing key for admin cookies, created once and kept in the data folder."""
    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    path = settings.data_dir / "session.key"
    if not path.exists():
        path.write_text(secrets.token_urlsafe(48))
        path.chmod(0o600)
    return path.read_text().strip()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    users.ensure_first_owner()
    webplay.clean_up()
    timeshift.clean_up()  # pause buffers from before belong to leases that are gone
    from .web.watch import _handoff_signer
    with session_scope() as s:
        _handoff_signer(s)  # the main server makes the key the backup copies
    tasks = [asyncio.create_task(hub.run_sweeper())]
    if app.state.run_scheduler:
        # The backup talks to providers only for streams: its data comes from the main server.
        if not standby.is_standby():
            tasks.append(asyncio.create_task(refresh.scheduler()))
            tasks.append(asyncio.create_task(reconcile.run()))
            tasks.append(asyncio.create_task(epg_ingest.scheduler()))
            tasks.append(asyncio.create_task(recorder.run()))
            tasks.append(asyncio.create_task(fill.run()))
            tasks.append(asyncio.create_task(nas.run()))
            if fixtures.key():
                tasks.append(asyncio.create_task(fixtures.run()))
                tasks.append(asyncio.create_task(badges.run()))
                tasks.append(asyncio.create_task(scores.run()))
        else:
            tasks.append(asyncio.create_task(standby.run()))
        tasks.append(asyncio.create_task(vpn.run()))
        if get_settings().app_releases_repo:
            tasks.append(asyncio.create_task(github_releases.run()))
        tasks.append(asyncio.create_task(stats.run()))
    yield
    for t in tasks:
        t.cancel()
    try:
        stats.flush()  # don't lose the last half minute of viewing on a restart
    except Exception:  # noqa: BLE001
        log.exception("Writing viewing stats at shutdown failed")
    await recorder.shutdown()  # keeps what it has; carries on at the next start
    await hub.aclose()


def create_app(run_scheduler: bool = True) -> FastAPI:
    # No automatic API docs (/docs, /redoc, /openapi.json): they'd list every endpoint to
    # anyone on the network.
    app = FastAPI(title="House Tuner", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.run_scheduler = run_scheduler
    # The lineup can be several MB of JSON with big providers; gzip shrinks it about tenfold.
    app.add_middleware(GZipMiddleware, minimum_size=2048)
    app.add_middleware(
        SessionMiddleware,
        secret_key=_session_secret(),
        session_cookie="housetuner_admin",
        max_age=30 * 24 * 3600,
        same_site="lax",
        https_only=False,  # the server is HTTPS-only; False keeps the test client (plain http) working
    )
    app.mount(
        "/admin/static",
        StaticFiles(directory=str(Path(__file__).parent / "admin" / "static")),
        name="admin-static",
    )
    app.include_router(devices_router)
    app.include_router(lineup_router)
    app.include_router(streams_router)
    app.include_router(app_updates_router)
    app.include_router(epg_router)
    app.include_router(sports_router)
    app.include_router(recordings_router)
    # Small static files the TVs or sources can fetch (e.g. a test playlist), from DATA_DIR/files.
    files_dir = get_settings().data_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/files", StaticFiles(directory=str(files_dir)), name="files")
    app.include_router(admin_public)
    app.include_router(fav_editor_router)
    app.include_router(admin_router)
    # Public pages (the landing page and guides) and their pictures.
    app.include_router(pages_router)
    # Live TV in a browser (port 8789; see app/web/watch.py).
    app.include_router(watch_router)
    app.mount("/watch/static", StaticFiles(directory=str(Path(__file__).parent / "web" / "static")), name="watch-static")
    app.mount("/guides/img", StaticFiles(directory=str(Path(__file__).parent / "web" / "img")), name="guide-img")

    @app.middleware("http")
    async def _audit(request: Request, call_next):
        response = await call_next(request)
        if getattr(request.state, "audit", None):
            from .admin.routes import write_audit
            await asyncio.to_thread(write_audit, request)
        return response

    @app.exception_handler(Forbidden)
    async def _forbidden(request: Request, exc: Forbidden):
        from .admin.routes import render
        from .users import PERMISSIONS
        names = [PERMISSIONS[p][0] if p in PERMISSIONS else "Owner" for p in exc.perms]
        path = request.url.path
        if request.headers.get("x-csrf") or (
            path.startswith("/admin/favourites/") and path.endswith(("/data", "/categories", "/channels"))
        ):
            return JSONResponse({"detail": "You don't have permission for this."}, status_code=403)
        resp = render(request, "forbidden.html", needed=names)
        resp.status_code = 403
        return resp

    @app.exception_handler(AdminRequired)
    async def _to_login(request: Request, _exc: AdminRequired):
        if request.method == "GET":
            request.session["next"] = request.url.path
        return RedirectResponse("/admin/login", status_code=303)

    @app.get("/api/v1/hello")
    def hello() -> dict:
        """How a TV recognises this server while looking for it on the network, before it
        trusts it. Nothing private: the version, which server this is and its check code."""
        return {
            "service": "housetuner",
            "version": __version__,
            "role": "standby" if standby.is_standby() else "primary",
            "check": tls.check_code(get_settings().data_dir),
        }

    @app.get("/healthz")
    def healthz() -> dict:
        """Liveness check used by deploy scripts and by the TV app's diagnostics."""
        return {
            "status": "ok",
            "version": __version__,
            "uptime_s": int(time.time() - _started_at),
            "admin_password_set": bool(get_settings().admin_password),
            "role": "standby" if standby.is_standby() else "primary",
            "streams": len(slots.active()),
            # A deploy waits for these too: recordings about to start, and people watching one.
            "recordings_soon": recorder.due_soon() + recplay.watching(),
            **({"synced_at": standby.sync_status().get("synced_at")} if standby.is_standby() else {}),
        }

    return app


app = create_app()
