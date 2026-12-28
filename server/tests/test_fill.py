"""A finished recording's gaps are filled from the provider's catch-up."""

import asyncio
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.db import session_scope
from app.models import Recording, SourceChannel
from app.streams import fill, recorder, recplay
from app.streams.proxy import TsInspector, hub
from app.streams.recorder import RecordingFile
from app.streams.slots import slots

from .test_links import ch, tune
from .test_proxy import PAT, PMT
from .test_recorder import check_file, lines, rec  # noqa: F401 (fixtures)
from .test_slots import pair
from .test_timeshift import _frame, _wait

ZONE = ZoneInfo("America/Toronto")  # the fake provider's
ARCHIVE_PTS = 50_000_000  # the archive's clock starts here, at the minute asked for


class Archive:
    """The providers' catch-up, by login: ten pictures a second, sent at once."""

    def __init__(self):
        self.asked: list[tuple[str, int, int]] = []  # (provider, start, minutes)
        self.status: dict[str, int] = {}
        self.lasts: float | None = None  # seconds it has, whatever is asked for
        self.slow = 0.0
        self.open = 0
        self.html = False

    def __call__(self, request):
        who = request.url.host.split(".")[0]
        m = re.search(r"/timeshift/[^/]+/[^/]+/(\d+)/([\d:-]+)/", request.url.path)
        if m is None:
            return httpx.Response(200, headers={"content-type": "video/mp2t"}, stream=_Live())
        when = int(datetime.strptime(m[2], "%Y-%m-%d:%H-%M").replace(tzinfo=ZONE).timestamp())
        self.asked.append((who, when, int(m[1])))
        if who in self.status:
            return httpx.Response(self.status[who])
        if self.html:
            return httpx.Response(200, content=b"<html>Not found</html>" * 100)
        return httpx.Response(200, headers={"content-type": "video/mp2t"}, stream=_Past(self, int(m[1]) * 60))


class _Past(httpx.AsyncByteStream):
    def __init__(self, archive, seconds):
        self.archive, self.seconds = archive, min(seconds, archive.lasts or seconds)
        archive.open += 1

    async def __aiter__(self):
        yield PAT + PMT
        for i in range(int(self.seconds * 10)):
            yield _frame(ARCHIVE_PTS + i * 9000, True) + _frame(ARCHIVE_PTS + i * 9000 + 4500, False) * 12
            await asyncio.sleep(self.archive.slow)

    async def aclose(self):
        self.archive.open -= 1


class _Live(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield PAT + PMT
        for i in range(10_000):
            yield _frame(900_000 + i * 9000, True) * 5
            await asyncio.sleep(0.1)


@pytest.fixture
def archive(rec, monkeypatch):  # noqa: F811
    a = Archive()
    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(a))
    monkeypatch.setattr(recorder, "SEGMENT_S", 2.0)
    monkeypatch.setattr(recplay, "_watching", {})
    fill._tries.clear()
    yield a


# Ten minutes ago, twenty seconds past the minute.
def began() -> int:
    return (int(time.time()) - 900) // 60 * 60 + 20


def recording(gaps, start, length=120, channel=None) -> int:
    """A finished recording of two-second segments from [start], without the parts in [gaps]
    (seconds into it)."""
    channel = channel or ch("Main", "101")
    root = recorder.folder()
    root.mkdir(exist_ok=True)
    f = RecordingFile(root / f"Film [{start}].ts")
    was = True
    for t in range(0, length, 2):
        there = not any(a <= t < b for a, b in gaps)
        if there:
            data = PAT + PMT + b"".join(_frame(900_000 + t * 90_000 + i * 9000, True) for i in range(20))
            f.append(data, 2.0, (start + t) * 1000, not was)
        was = there
    with session_scope() as s:
        c = s.get(SourceChannel, channel)
        r = Recording(channel_id=c.id, channel_name=c.name, source_id=c.source_id, title="Film", start=start, end=start + length,
                      state="done", file=f.path.name, size=f.size, seconds=sum(x.duration for x in f.segs),
                      gaps=recorder.find_gaps(f.segs, start, start + length))
        s.add(r)
        s.flush()
        return r.id


def go(admin):
    admin.portal.call(fill.check, recorder.folder())


def leftovers():
    return [p.name for p in recorder.folder().iterdir() if p.suffix not in (".ts", ".index")]


def test_the_missing_part_is_put_in_its_place(admin, rec, archive):  # noqa: F811
    start = began()
    rid = recording([(40, 70)], start)
    assert rec.row(rid).gaps == [[start + 40, start + 70]]
    go(admin)
    assert archive.asked == [("main", start + 40, 2)]
    row = rec.row(rid)
    assert row.gaps == [] and row.filled and abs(row.seconds - 120) <= 2
    segs = check_file(row)
    data = (recorder.folder() / row.file).read_bytes()
    new = [x for x in segs if TsInspector.pes_pts(data[x.offset + 376:x.offset + 564]) >= ARCHIVE_PTS]
    assert sum(x.duration for x in new) == pytest.approx(30, abs=2)
    for x in new:  # each at the time the archive has it
        into = (TsInspector.pes_pts(data[x.offset + 376:x.offset + 564]) - ARCHIVE_PTS) / 90_000
        assert (x.at_ms / 1000 - (start + 40)) == pytest.approx(into, abs=0.1)
    i = segs.index(new[0])
    assert [x.discontinuity for x in segs] == [n in (i, i + len(new)) for n in range(len(segs))]
    assert leftovers() == [] and slots.active() == [] and archive.open == 0
    go(admin)
    assert len(archive.asked) == 1


def test_several_gaps_and_the_beginning_and_end(admin, rec, archive):  # noqa: F811
    start = began()
    rid = recording([(0, 20), (50, 56), (100, 120)], start)
    assert len(rec.row(rid).gaps) == 3
    go(admin)
    row = rec.row(rid)
    assert row.gaps == [] and row.filled and len(archive.asked) == 3
    check_file(row)


def test_another_providers_archive_has_it(admin, rec, archive):  # noqa: F811
    archive.status["main"] = 404
    rid = recording([(40, 60)], began())
    go(admin)
    assert [a[0] for a in archive.asked] == ["main", "backup"]
    assert rec.row(rid).gaps == [] and rec.row(rid).filled


def test_part_of_it_is_better_than_none(admin, rec, archive):  # noqa: F811
    archive.lasts = 11.0
    start = began()
    rid = recording([(40, 70)], start)
    go(admin)
    [[a, b]] = rec.row(rid).gaps
    assert start + 48 <= a <= start + 52 and b == start + 70
    check_file(rec.row(rid))


@pytest.mark.parametrize("how", ["refused", "a web page"])
def test_it_gives_up_after_a_few_tries_and_leaves_the_file_alone(admin, rec, archive, monkeypatch, how):  # noqa: F811
    monkeypatch.setattr(fill, "RETRY_S", 0.0)
    if how == "refused":
        archive.status.update(main=404, backup=500)
    else:
        archive.html = True
    rid = recording([(40, 60)], began())
    before = (recorder.folder() / rec.row(rid).file).read_bytes()
    for n in range(fill.TRIES):
        assert not rec.row(rid).filled
        go(admin)
    row = rec.row(rid)
    assert row.filled and len(row.gaps) == 1 and (recorder.folder() / row.file).read_bytes() == before
    assert len(archive.asked) == 2 * fill.TRIES and leftovers() == [] and slots.active() == []


def test_nothing_to_look_for(admin, rec, archive):  # noqa: F811
    whole = recording([], began())
    no_archive = recording([(40, 60)], began() + 1, channel=ch("Main", "102"))
    just_over = recording([(40, 60)], int(time.time()) - 130)
    long_ago = recording([(40, 60)], int(time.time()) - fill.GIVE_UP_S - 600)
    go(admin)
    assert archive.asked == []
    assert [rec.row(r).filled for r in (whole, no_archive, just_over, long_ago)] == [True, True, False, True]
    assert len(rec.row(no_archive).gaps) == 1


def test_it_waits_for_a_free_stream(admin, rec, archive):  # noqa: F811
    living, bedroom = pair(admin, 1, "Living Room", 50), pair(admin, 2, "Bedroom", 50)
    a = tune(admin, living, ch("Main", "102")).json()
    b = tune(admin, bedroom, ch("Backup", "102")).json()
    rid = recording([(40, 60)], began())
    go(admin)
    assert archive.asked == [] and not rec.row(rid).filled and len(slots.active()) == 2
    for who, lease in ((living, a), (bedroom, b)):
        admin.delete(f"/api/v1/streams/{lease['lease_id']}", headers=who)
    fill._tries.clear()
    go(admin)
    assert rec.row(rid).gaps == []


def test_a_tv_gets_the_stream_without_being_asked(admin, rec, archive, monkeypatch):  # noqa: F811
    monkeypatch.setattr(recorder, "TICK_S", 0.05)
    archive.slow = 0.02
    living = pair(admin, 1, "Living Room", 50)
    rid = recording([(40, 100)], began())
    task = admin.portal.start_task_soon(fill.check, recorder.folder())
    assert _wait(lambda: archive.open == 1)
    [lease] = slots.active()
    assert lease.device_name == "Filling gaps: Film"
    r = tune(admin, living, ch("Main", "102"))
    assert r.status_code == 200 and r.json()["fallback"] is None
    task.result(5)
    assert archive.open == 0 and [x.device_name for x in slots.active()] == ["Living Room"]
    row = rec.row(rid)
    assert not row.filled and row.gaps  # tried again later


def test_nothing_is_swapped_while_someone_watches(admin, rec, archive, monkeypatch):  # noqa: F811
    monkeypatch.setattr(recorder, "TICK_S", 0.05)
    rid = recording([(40, 60)], began())
    path = recorder.folder() / rec.row(rid).file
    before = path.stat().st_size
    recplay.note("someone")
    task = admin.portal.start_task_soon(fill.check, recorder.folder())
    assert _wait(lambda: len(archive.asked) == 1 and not slots.active())
    time.sleep(0.4)
    assert path.stat().st_size == before
    recplay._watching.clear()
    task.result(5)
    assert path.stat().st_size > before and rec.row(rid).gaps == []


def test_a_restart_in_the_middle_of_a_swap(admin, rec, archive, monkeypatch):  # noqa: F811
    rid = recording([(40, 60)], began())
    path = recorder.folder() / rec.row(rid).file
    old = recorder.index_path(path).read_text()
    go(admin)
    data, index = path.read_bytes(), recorder.index_path(path).read_text()
    # The video was swapped, its index not yet.
    recorder.index_path(path).write_text(old)
    path.with_suffix(".index.new").write_text(index)
    fill.recover(recorder.folder())
    assert recorder.index_path(path).read_text() == index and leftovers() == []
    # Neither was: the new ones go.
    path.with_suffix(".index.new").write_text("x")
    path.with_suffix(".ts.new").write_bytes(b"x")
    fill.recover(recorder.folder())
    assert path.read_bytes() == data and recorder.index_path(path).read_text() == index and leftovers() == []


def test_deleted_while_its_gaps_are_filled(admin, rec, archive, monkeypatch):  # noqa: F811
    rid = recording([(40, 60)], began())
    merge = fill.merge

    def gone(*args):
        out = merge(*args)
        with session_scope() as s:
            s.delete(s.get(Recording, rid))
        return out

    monkeypatch.setattr(fill, "merge", gone)
    go(admin)
    assert rec.row(rid) is None and list(recorder.folder().iterdir()) == []


def test_the_page_says_its_being_looked_for(admin, rec, archive):  # noqa: F811
    recording([(40, 60)], began())
    assert "Looking for it in catch-up" in admin.get("/admin/recordings").text
    go(admin)
    assert "Looking for it in catch-up" not in admin.get("/admin/recordings").text
