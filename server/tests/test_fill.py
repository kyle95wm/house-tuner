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
from .test_recordings import guide, listed, web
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
        self.breaks = False  # the connection drops there, rather than ending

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
        if self.archive.breaks:
            raise httpx.ReadError("dropped")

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


def test_a_programme_recorded_from_its_start(admin, rec, archive):  # noqa: F811
    """Asked for partway through: recorded from then on, and the rest comes from catch-up."""
    now = int(time.time())
    start = now - 130
    guide("Main", "101", (start, now + 1800, "The Game"))
    me = web(admin)
    d = me(channel_id=ch("Main", "101"), programme_start=start, from_start=True).json()["recording"]
    assert d["start"] == start and d["late_s"] == 0 and d["end"] == now + 1800 + 120
    # Changing when it ends leaves its start alone, even before the recorder has taken it on.
    d = me(f"/{d['id']}/times", before_min=0, after_min=5).json()["recording"]
    assert (d["start"], d["end"]) == (start, now + 1800 + 300)
    rec.check()
    rec.wait_for(d["id"], 2)
    [d] = listed(admin)["recording"]
    # Still to come, not missing.
    assert 110 <= d["start_to_come_s"] <= 140 and d["lead_s"] == d["start_to_come_s"]
    assert d["missing"] == [] and d["missing_s"] == 0 and d["playable"]
    assert "comes from catch-up once it ends" in admin.get("/admin/recordings").text
    row = rec.finish(d["id"])
    assert row.gaps[0][0] == start and not row.filled
    [d] = listed(admin)["done"]
    assert d["start_to_come_s"] > 0 and d["missing"] == [] and d["filling"]
    before = d["seconds"]
    with session_scope() as s:
        s.get(Recording, row.id).end -= fill.SETTLE_S  # a few minutes later
    go(admin)
    assert archive.asked[0][:2] == ("main", start // 60 * 60)
    row = rec.row(row.id)
    assert row.filled and row.seconds >= before + 105
    # All there, but for up to half a segment at the join (less than counts as a gap outside these tests).
    assert sum(b - a for a, b in row.gaps) <= 1
    assert abs(check_file(row)[0].at_ms / 1000 - start) <= 3
    [d] = listed(admin)["done"]
    assert d["lead_s"] == d["start_to_come_s"] == 0 and d["missing_s"] <= 1


def test_a_start_that_cant_be_had_is_missing(admin, rec, archive, monkeypatch):  # noqa: F811
    monkeypatch.setattr(fill, "TRIES", 1)
    archive.status.update(main=404, backup=404)
    start = began()
    rid = recording([(0, 60)], start)
    with session_scope() as s:
        s.get(Recording, rid).from_start = True
    assert listed(admin)["done"][0]["start_to_come_s"] == 60
    go(admin)
    [d] = listed(admin)["done"]
    assert d["start_to_come_s"] == 0 and d["lead_s"] == 60 and d["missing"] == [[start, start + 60]]


def test_from_the_start_needs_catch_up(admin, rec, archive):  # noqa: F811
    now = int(time.time())
    guide("Main", "101", (now - 600, now + 1800, "The Game"), (now + 7200, now + 9000, "The Final"))
    with session_scope() as s:
        for c in s.query(SourceChannel):
            c.catchup_days = 0
    me = web(admin)
    body = dict(channel_id=ch("Main", "101"), programme_start=now - 600)
    r = me(**body, from_start=True)
    assert r.status_code == 400 and "from now on" in r.json()["message"]
    assert me(**body).json()["recording"]["late_s"] >= 600
    # One still to come has its start anyway.
    d = me(channel_id=ch("Main", "101"), programme_start=now + 7200, from_start=True).json()["recording"]
    assert d["start"] == now + 7200 and not rec.row(d["id"]).from_start


def test_recordings_from_before_werent_wanted_from_their_start(admin, rec, archive):  # noqa: F811
    from sqlalchemy import text

    from app import db
    rid = recording([], began())
    with db.get_engine().begin() as c:
        c.execute(text("ALTER TABLE recordings DROP COLUMN from_start"))
        db._migrate(c, 21)
    assert rec.row(rid).from_start is False


@pytest.mark.parametrize("breaks", [False, True])
def test_an_archive_that_stops_early_is_asked_for_the_rest(admin, rec, archive, monkeypatch, breaks):  # noqa: F811
    """As a programme's start may, being long: what came is kept, and only the rest asked for."""
    monkeypatch.setattr(fill, "RETRY_S", 0.0)
    archive.lasts, archive.breaks = 90.0, breaks
    start = began()  # (20 s past the minute)
    rid = recording([(0, 400)], start, length=420)
    seen = []
    for _ in range(20):
        go(admin)
        row = rec.row(rid)
        seen.append(row.seconds)
        if row.filled:
            break
    assert row.filled and sum(b - a for a, b in row.gaps) <= 3
    assert len(seen) > 1 and seen == sorted(seen)  # more each time
    segs = check_file(row)
    assert abs(row.seconds - 420) <= 6  # nothing twice
    assert all(b.at_ms - a.end_ms > -1500 for a, b in zip(segs, segs[1:]))
    assert leftovers() == [] and slots.active() == [] and archive.open == 0
