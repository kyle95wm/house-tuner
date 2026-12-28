"""Moving finished recordings to the NAS (a network share), and playing them from there.

rclone does the talking to the share, in a small container of its own ("nas" in
docker-compose.override.yml), so a NAS that's off or slow can't hold up live TV. It's asked
over its remote control (rclone rcd) to copy a finished recording; this then checks that all
of it arrived, notes in the database that it's there, and only then deletes the Mac's copy.
The index stays here (it's tiny), so the list and the playlists don't need the NAS.
Everything works the same without one, or with it off: recordings stay here until it's back.

NAS_URL is rclone's address, and NAS_PATH the folder as rclone names it ("nas:Media/Recordings").
Empty, there's no NAS.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import select, update

from .config import get_settings
from .db import session_scope
from .models import Recording
from .streams import recorder

log = logging.getLogger("housetuner.nas")

CHECK_EVERY_S = 60.0
ASK_EVERY_S = 2.0
# A copy that hasn't moved on for this long has failed.
STUCK_S = 180.0
# Left free on the share.
MIN_FREE_BYTES = 20 * 1024 ** 3
TIMEOUT = httpx.Timeout(30.0, connect=5.0)


class Unreachable(OSError):
    """The share can't be used just now. Says why, in a few plain words."""


@dataclass
class State:
    problem: str = ""  # why nothing can be moved or played at the moment
    free: int = 0
    moving: str = ""  # the title of the one being copied now
    share: float = 0.0  # ...and how much of it is there (0 to 1)


state = State()
transport: httpx.BaseTransport | None = None  # the tests'
async_transport: httpx.AsyncBaseTransport | None = None


def url() -> str:
    return get_settings().nas_url.strip().rstrip("/")


def where() -> str:
    return get_settings().nas_path.strip().rstrip("/")


def on() -> bool:
    return bool(url() and where()) and recorder.folder() is not None


def _file(name: str) -> str:
    return f"{url()}/{quote(f'[{where()}]', safe='')}/{quote(name, safe='')}"


def _plain(error: str) -> str:
    """What rclone said, for people."""
    e = error.lower()
    log.warning("the NAS: %s", error[:300])
    if any(w in e for w in ("logon", "access denied", "access is denied", "password", "account", "permission")):
        return "The NAS didn't accept the login"
    if "bad network name" in e or "bad_network_name" in e:
        return "There's no share with that name on the NAS"
    if "space" in e or "disk full" in e or "disk_full" in e:
        return "The NAS is full"
    return "The NAS isn't answering"


def _call(method: str, address: str, **kw) -> httpx.Response:
    """Blocks: call it in a worker thread."""
    try:
        with httpx.Client(timeout=TIMEOUT, transport=transport) as c:
            return c.request(method, address, **kw)
    except httpx.HTTPError as e:
        raise Unreachable("The NAS isn't answering") from e


def _rc(command: str, **params) -> dict:
    """One of rclone's remote control commands (https://rclone.org/rc/). Blocks."""
    r = _call("POST", f"{url()}/{command}", json=params)
    try:
        answer = r.json()
    except ValueError:
        answer = {}
    if r.status_code != 200:
        raise Unreachable(_plain(str(answer.get("error") or f"HTTP {r.status_code}")))
    return answer


# ---- playing ------------------------------------------------------------------------------


def read(name: str, offset: int, size: int) -> bytes:
    """Part of a recording there. Blocks. Raises Unreachable."""
    r = _call("GET", _file(name), headers={"Range": f"bytes={offset}-{offset + size - 1}"})
    if r.status_code >= 500:
        raise Unreachable("The NAS isn't answering")
    return r.content if r.status_code == 206 else b""


def there(name: str) -> int | None:
    """Its size there, or None. Blocks. Raises Unreachable."""
    item = _rc("operations/stat", fs=where(), remote=name).get("item")
    return int(item["Size"]) if item else None


async def video(path: Path, request: Request) -> Response:
    """A recording's file for a player, from wherever it is: it asks for ranges of it."""
    # (Not kept by the browser: hours of video, and it's still growing while it's being made.)
    headers = {"Cache-Control": "no-store", "Content-Encoding": "identity"}
    if path.is_file() or not on():
        return FileResponse(path, media_type="video/mp2t", headers=headers)
    client = httpx.AsyncClient(timeout=TIMEOUT, transport=async_transport)
    ask = {"Range": request.headers["range"]} if "range" in request.headers else {}
    try:
        r = await client.send(client.build_request("GET", _file(path.name), headers=ask), stream=True)
    except httpx.HTTPError as e:
        await client.aclose()
        raise HTTPException(503, {"reason": "nas_off", "message": "The NAS isn't answering"}) from e

    async def body():
        try:
            async for part in r.aiter_raw():
                yield part
        finally:
            await r.aclose()
            await client.aclose()

    if r.status_code not in (200, 206):
        await r.aclose()
        await client.aclose()
        if r.status_code == 416:
            return Response(status_code=416, headers={"Content-Range": r.headers.get("content-range", "")})
        raise HTTPException(404 if r.status_code == 404 else 503, {"reason": "nas_off", "message": "The NAS isn't answering"})
    for h in ("content-length", "content-range", "accept-ranges"):
        if h in r.headers:
            headers[h] = r.headers[h]
    return StreamingResponse(body(), r.status_code, headers=headers, media_type="video/mp2t")


def delete(name: str) -> bool:
    """Delete a recording there, and its index. Blocks. False if it couldn't be."""
    try:
        for n in (name, recorder.index_path(Path(name)).name):
            if there(n) is not None:
                _rc("operations/deletefile", fs=where(), remote=n)
        return True
    except Unreachable:
        return False


# ---- moving --------------------------------------------------------------------------------


def _waiting() -> list[tuple[int, str, str]]:
    with session_scope() as s:
        rows = s.scalars(select(Recording).where(
            Recording.state == "done", Recording.file != "", Recording.on_nas.is_(False),
            Recording.filled.is_(True)).order_by(Recording.end)).all()
        return [(r.id, r.file, r.title or r.channel_name) for r in rows]


def _tidy(root: Path) -> None:
    """Files that are on the NAS, but whose copy here wasn't deleted (the server stopped in
    between)."""
    with session_scope() as s:
        names = s.scalars(select(Recording.file).where(Recording.on_nas.is_(True), Recording.file != "")).all()
    for path in (root / n for n in names):
        if path.is_file() and there(path.name) == path.stat().st_size:
            path.unlink(missing_ok=True)


def _moved(rec_id: int, path: Path) -> bool:
    """It's all there: say so, then delete ours (in that order, so stopping in between leaves
    two copies, never none). False if the recording was deleted meanwhile."""
    with session_scope() as s:
        row = s.get(Recording, rec_id)
        if row is None:
            return False
        ours = path.stat().st_size if path.is_file() else row.size
    if there(path.name) != ours:
        raise Unreachable("The copy on the NAS isn't complete")
    with session_scope() as s:
        if not s.execute(update(Recording).where(Recording.id == rec_id, Recording.file == path.name)
                         .values(on_nas=True)).rowcount:
            return False
    path.unlink(missing_ok=True)
    return True


async def _copy(root: Path, name: str) -> None:
    """Copy one file there. Raises Unreachable if it can't be. (rclone writes it under
    another name until it's complete, and checks its size.)"""
    group = f"recordings-{time.time_ns()}"  # to ask how far this one is
    job = (await asyncio.to_thread(_rc, "operations/copyfile", srcFs=str(root), srcRemote=name, dstFs=where(), dstRemote=name,
                                   _async=True, _group=group))["jobid"]
    loop = asyncio.get_running_loop()
    last, since = -1, loop.time()
    while True:
        j = await asyncio.to_thread(_rc, "job/status", jobid=job)
        if j.get("finished"):
            if not j.get("success"):
                raise Unreachable(_plain(str(j.get("error"))))
            return
        stats = await asyncio.to_thread(_rc, "core/stats", group=group)
        done, total = stats.get("bytes") or 0, stats.get("totalBytes") or 0
        state.share = min(1.0, done / total) if total else 0.0
        if done != last:
            last, since = done, loop.time()
        elif loop.time() - since > STUCK_S:
            await asyncio.to_thread(_rc, "job/stop", jobid=job)
            raise Unreachable("The copy to the NAS got stuck")
        await asyncio.sleep(ASK_EVERY_S)


async def check(root: Path) -> None:
    """Move everything that's waiting. Stops at the first problem, until next time."""
    try:
        about = await asyncio.to_thread(_rc, "operations/about", fs=where())
        state.free = int(about.get("free") or 0)
        await asyncio.to_thread(_tidy, root)
        for rec_id, name, title in await asyncio.to_thread(_waiting):
            path = root / name
            if not path.is_file():
                continue  # removed by hand
            if state.free - path.stat().st_size < MIN_FREE_BYTES:
                raise Unreachable("The NAS is full")
            state.moving, state.share = title, 0.0
            await _copy(root, recorder.index_path(path).name)
            await _copy(root, name)
            if not await asyncio.to_thread(_moved, rec_id, path):
                await asyncio.to_thread(delete, name)  # deleted while it was being copied
                continue
            state.free -= (await asyncio.to_thread(there, name)) or 0
            log.info("recording %s (%s): moved to the NAS", rec_id, title)
        state.problem = ""
    except Unreachable as e:
        if state.problem != str(e):
            log.warning("recordings stay on this computer for now: %s", e)
        state.problem = str(e)
    finally:
        state.moving, state.share = "", 0.0


async def run() -> None:
    while on():
        try:
            await check(recorder.folder())
        except Exception:  # noqa: BLE001 - keep going
            log.exception("moving recordings to the NAS")
        await asyncio.sleep(CHECK_EVERY_S)
