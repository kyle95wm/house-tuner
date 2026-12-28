"""Finished recordings move to the NAS, and play from there (rclone's part is played by a fake)."""

import json
from urllib.parse import unquote

import httpx
import pytest

from app import nas
from app.config import get_settings
from app.db import session_scope
from app.models import Recording
from app.streams import recorder

from .test_recorder import GB, lines, rec  # noqa: F401 (fixtures)
from .test_tv_recordings import URL, tv


class FakeRclone:
    """rclone's remote control, with a folder in memory for the share."""

    def __init__(self, root):
        self.root = root
        self.files: dict[str, bytes] = {}
        self.error = ""  # what rclone says to everything
        self.off = False
        self.short = 0  # bytes that go missing on the way
        self.free = 500 * GB
        self.jobs: dict[int, str] = {}
        self.during = None  # called while a file is being copied
        self.commands: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.off:
            raise httpx.ConnectError("off")
        path = unquote(request.url.path)
        if request.method == "GET":
            assert path.startswith("/[nas:Media/Recordings]/")
            data = self.files.get(path.removeprefix("/[nas:Media/Recordings]/"))
            if self.error:
                return httpx.Response(500)
            if data is None:
                return httpx.Response(404)
            if "range" not in request.headers:
                return httpx.Response(200, stream=httpx.ByteStream(data), headers={"content-length": str(len(data))})
            a, b = request.headers["range"].removeprefix("bytes=").split("-")
            part = data[int(a):int(b) + 1 if b else None]
            return httpx.Response(206, stream=httpx.ByteStream(part), headers={"content-length": str(len(part)), "content-range": f"bytes {a}-{int(a) + len(part) - 1}/{len(data)}"})
        command, p = path.strip("/"), json.loads(request.content)
        self.commands.append(command)
        if self.error:
            return httpx.Response(500, json={"error": self.error})
        if command == "operations/about":
            return httpx.Response(200, json={"free": self.free})
        if command == "operations/stat":
            data = self.files.get(p["remote"])
            return httpx.Response(200, json={"item": None if data is None else {"Size": len(data)}})
        if command == "operations/deletefile":
            del self.files[p["remote"]]
        if command == "operations/copyfile":
            assert p["srcFs"] == str(self.root) and p["dstFs"] == "nas:Media/Recordings" and p["_async"]
            data = (self.root / p["srcRemote"]).read_bytes()
            self.files[p["dstRemote"]] = data[:len(data) - self.short]
            if self.during:
                self.during()
            self.jobs[len(self.jobs) + 1] = ""
            return httpx.Response(200, json={"jobid": len(self.jobs)})
        if command == "job/status":
            return httpx.Response(200, json={"finished": True, "success": True, "error": ""})
        return httpx.Response(200, json={})


@pytest.fixture
def share(admin, rec, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NAS_URL", "http://nas:5572")
    monkeypatch.setenv("NAS_PATH", "nas:Media/Recordings")
    get_settings.cache_clear()
    fake = FakeRclone(recorder.folder())
    monkeypatch.setattr(nas, "transport", httpx.MockTransport(fake))
    monkeypatch.setattr(nas, "async_transport", httpx.MockTransport(fake))
    monkeypatch.setattr(nas, "state", nas.State())
    yield fake
    get_settings.cache_clear()


def recorded(rec, segments=4):  # noqa: F811
    rid = rec.start(seconds=600)
    rec.wait_for(rid, segments)
    row = rec.finish(rid)
    with session_scope() as s:
        s.get(Recording, rid).filled = True  # as fill.py leaves it
    return rid, recorder.folder() / row.file


def move(admin):
    admin.portal.call(nas.check, recorder.folder())


def test_a_finished_recording_moves_and_still_plays(admin, rec, share):  # noqa: F811
    living = tv(admin, 1, "Living Room", manage_recordings=True)
    rid, path = recorded(rec)
    whole, before = path.read_bytes(), admin.get(f"{URL}/{rid}/index.m3u8", headers=living).text
    move(admin)
    assert not path.exists() and recorder.index_path(path).exists() and rec.row(rid).on_nas
    assert share.files[path.name] == whole and recorder.index_path(path).name in share.files

    assert admin.get(f"{URL}/{rid}/index.m3u8", headers=living).text == before
    r = admin.get(f"{URL}/{rid}/video.ts", headers={**living, "Range": "bytes=188-563"})
    assert r.status_code == 206 and r.content == whole[188:564] and r.headers["content-range"].startswith("bytes 188-563/")
    assert admin.get(f"{URL}/{rid}/video.ts", headers=living).content == whole
    assert nas.state.problem == "" and "moved to the NAS" in admin.get("/admin/recordings").text

    assert admin.delete(f"{URL}/{rid}", headers=living).status_code == 200
    assert share.files == {} and not recorder.index_path(path).exists()


def test_browsers_play_from_the_nas_too(admin, rec, share):  # noqa: F811
    rid, path = recorded(rec)
    whole = path.read_bytes()
    move(admin)
    r = admin.get(f"/watch/api/recordings/{rid}/video.ts", headers={"Range": "bytes=0-187"})
    assert r.status_code == 206 and r.content == whole[:188]


def test_with_the_nas_off_everything_stays_here(admin, rec, share):  # noqa: F811
    living = tv(admin, 1, "Living Room", manage_recordings=True)
    rid, path = recorded(rec)
    share.off = True
    move(admin)
    assert path.exists() and not rec.row(rid).on_nas
    assert "The NAS isn&#39;t answering" in admin.get("/admin/recordings").text
    assert admin.get(f"{URL}/{rid}/index.m3u8", headers=living).status_code == 200
    share.off = False
    move(admin)
    assert not path.exists() and nas.state.problem == ""

    # Off again: what's there can't be played or deleted, and says so.
    share.off = True
    from app.streams import recplay
    recplay._known.clear()
    r = admin.get(f"{URL}/{rid}/index.m3u8", headers=living)
    assert r.status_code == 503 and "NAS isn't answering" in r.json()["detail"]["message"]
    assert admin.get(f"{URL}/{rid}/video.ts", headers=living).status_code == 503
    assert admin.delete(f"{URL}/{rid}", headers=living).status_code != 200
    assert rec.row(rid) is not None and recorder.index_path(path).exists()


def test_a_copy_that_isnt_whole_never_replaces_ours(admin, rec, share):  # noqa: F811
    rid, path = recorded(rec)
    share.short = 188
    move(admin)
    assert path.exists() and not rec.row(rid).on_nas and "complete" in nas.state.problem
    share.short = 0
    move(admin)
    assert not path.exists() and share.files[path.name]


@pytest.mark.parametrize("error, said", [
    ("couldn't connect SMB: response error: The attempted logon is invalid", "didn't accept the login"),
    ("response error: The specified share name cannot be found: STATUS_BAD_NETWORK_NAME", "no share with that name"),
    ("write: There is not enough space on the disk", "is full"),
    ("dial tcp 192.0.2.1:445: i/o timeout", "isn't answering"),
])
def test_what_went_wrong_in_plain_words(admin, rec, share, error, said):  # noqa: F811
    _, path = recorded(rec, 2)
    share.error = error
    move(admin)
    assert path.exists() and said in nas.state.problem


def test_a_full_nas_isnt_filled_to_the_brim(admin, rec, share):  # noqa: F811
    _, path = recorded(rec, 2)
    share.free = 5 * GB
    move(admin)
    assert path.exists() and share.files == {} and "full" in nas.state.problem


def test_deleted_while_it_was_being_copied(admin, rec, share):  # noqa: F811
    rid, path = recorded(rec, 2)

    def gone():
        with session_scope() as s:
            if (row := s.get(Recording, rid)) is not None:
                s.delete(row)

    share.during = gone
    move(admin)
    assert rec.row(rid) is None and share.files == {}


def test_the_server_stopped_before_deleting_its_copy(admin, rec, share):  # noqa: F811
    rid, path = recorded(rec, 2)
    share.files[path.name] = path.read_bytes()
    with session_scope() as s:
        s.get(Recording, rid).on_nas = True
    move(admin)
    assert not path.exists() and share.files[path.name]


def test_only_finished_ones_are_moved(admin, rec, share):  # noqa: F811
    rid = rec.start(seconds=600)
    rec.wait_for(rid, 2)
    move(admin)
    assert share.files == {}
    row = rec.finish(rid)
    move(admin)  # its gaps haven't been looked at yet
    assert share.files == {} and (recorder.folder() / row.file).exists()


def test_without_a_nas_nothing_changes(admin, rec):  # noqa: F811
    assert not nas.on()
    rid, path = recorded(rec, 2)
    assert "NAS" not in admin.get("/admin/recordings").text and path.exists()
