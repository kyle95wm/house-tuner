"""Recordings: made by the server, and carried on through whatever the provider does."""

import asyncio
import shutil
import subprocess
import time
from collections import defaultdict

import httpx
import pytest
from sqlalchemy import select

from app.db import session_scope
from app.epg import store
from app.epg.xmltv import Programme
from app.models import Recording, SourceChannel
from app.streams import proxy as proxy_module
from app.streams import reconcile, recorder, timeshift
from app.streams import slots as slots_module
from app.streams.proxy import hub
from app.streams.slots import slots

from .conftest import XTREAM_SOURCE
from .test_links import ch, tune
from .test_proxy import PAT, PMT
from .test_slots import pair
from .test_timeshift import _frame, _wait

GB = 1024 ** 3


class Line:
    """The provider's end of the wire, per login: what each new connection gets.

    Each connection sends a tenth of a second of video every tenth of a second. [plan] is
    what happens to them, in order, the last one for good: a number is an HTTP status, a
    float is how many seconds of video come before the provider hangs up, "silent" sends a
    little and then nothing, "play" plays on. Like a real provider, it refuses a connection
    past [limit], and remembers if it ever had to."""

    def __init__(self, *plan, limit=1):
        self.plan = list(plan) or ["play"]
        self.limit = limit
        self.calls = 0
        self.open = 0
        self.refused = 0

    def answer(self):
        step = self.plan[min(self.calls, len(self.plan) - 1)]
        self.calls += 1
        if self.open >= self.limit:
            self.refused += 1
            return httpx.Response(403)
        if isinstance(step, int):
            return httpx.Response(step)
        self.open += 1
        return httpx.Response(200, headers={"content-type": "video/mp2t"}, stream=_Body(self, step))


class _Body(httpx.AsyncByteStream):
    def __init__(self, line, step):
        self.line, self.step, self.closed = line, step, False

    async def __aiter__(self):
        yield PAT + PMT
        began, pts = time.monotonic(), 900_000
        while True:
            ran = time.monotonic() - began
            if self.step == "silent" and ran > 0.5:
                await asyncio.sleep(60)
            if isinstance(self.step, float) and ran >= self.step:
                return
            yield _frame(pts, True) + _frame(pts + 4500, False) * 12
            pts += 9000
            await asyncio.sleep(0.1)

    async def aclose(self):
        if not self.closed:
            self.closed = True
            self.line.open -= 1


@pytest.fixture
def lines(admin, provider, tmp_path, monkeypatch):
    """Two providers with the same channels, one stream each, and quick timings."""
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path / "rec"))
    from app.config import get_settings
    get_settings.cache_clear()
    for name, value in dict(SEGMENT_S=0.3, SILENT_S=1.5, RETRY_MIN_S=0.1, RETRY_MAX_S=0.4, FULL_RETRY_S=0.3,
                            TICK_S=0.05, GAP_S=0.6, EDGE_S=1.0).items():
        monkeypatch.setattr(recorder, name, value)
    monkeypatch.setattr(timeshift, "_free_bytes", lambda path: 500 * GB)
    monkeypatch.setattr(proxy_module, "GRACE_S", 0.2)
    monkeypatch.setattr(slots_module, "TAKEOVER_WAIT_S", 3.0)
    reconcile.down.clear()
    for name, mode in (("Main", "proxy"), ("Backup", "proxy")):
        admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "name": name, "mode": mode, "max_streams": "1",
                                               "url": f"http://{name.lower()}.test"})
    lines = defaultdict(Line)
    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: lines[r.url.host.split(".")[0]].answer()))
    yield lines
    admin.portal.call(recorder.shutdown)
    reconcile.down.clear()


@pytest.fixture
def rec(admin, lines):
    return Recorder(admin, lines)


class Recorder:
    def __init__(self, admin, lines):
        self.admin, self.lines = admin, lines

    def check(self):
        self.admin.portal.call(recorder.check, recorder.folder())

    def start(self, seconds=60, channel=None, **kw) -> int:
        """Record from now on, for [seconds]."""
        if time.time() % 1 > 0.9:  # it's booked from the second that began: not a whole one ago
            time.sleep(0.15)
        now = int(time.time())
        with session_scope() as s:
            rid = recorder.book(s, s.get(SourceChannel, channel or ch("Main", "101")),
                                start=now, end=now + seconds, **kw).id
        self.check()
        return rid

    def job(self, rid):
        return recorder.jobs[rid]

    def segs(self, rid):
        return self.job(rid).file.segs

    def wait_for(self, rid, n, timeout=8.0):
        """Wait for [n] more segments."""
        want = len(self.segs(rid)) + n
        assert _wait(lambda: len(self.segs(rid)) >= want, timeout), self.job(rid).problem

    def finish(self, rid):
        """Its end time comes."""
        with session_scope() as s:
            s.get(Recording, rid).end = int(time.time())
        self.check()
        return self.ended(rid)

    def ended(self, rid) -> Recording:
        assert _wait(lambda: self.row(rid).state in ("done", "failed")), self.row(rid).state
        return self.row(rid)

    def row(self, rid) -> Recording:
        with session_scope() as s:
            return s.get(Recording, rid)


def check_file(row):
    """The file is whole packets, and every segment in it plays on its own."""
    path = recorder.folder() / row.file
    data, segs = path.read_bytes(), recorder.read_index(path)
    assert len(data) == row.size == sum(x.size for x in segs) and segs
    for x in segs:
        part = data[x.offset:x.offset + x.size]
        assert part[:376] == PAT + PMT and part[376 + 22] == 0x65  # ...then a keyframe
        assert len(part) % 188 == 0
    assert all(b.at_ms >= a.end_ms for a, b in zip(segs, segs[1:]))
    return segs


def test_records_to_the_end_with_nobody_watching(admin, rec, lines):
    rid = rec.start(seconds=3, title="News: at <5>/6")
    rec.wait_for(rid, 2)
    [lease] = slots.active()
    assert lease.device_name == "Recording: News: at <5>/6" and lines["main"].open == 1
    assert "Recording: News: at" in admin.get("/admin").text
    row = rec.ended(rid)
    assert row.state == "done" and not row.cut_short and row.gaps == [] and row.message == ""
    assert row.file.startswith("News at 5 6 - News One - 2") and row.file.endswith(f"[{rid}].ts")
    segs = check_file(row)
    assert not any(x.discontinuity for x in segs) and 1 < sum(x.duration for x in segs) < 4
    # Everything is let go: the stream, and the provider's connection.
    assert slots.active() == [] and _wait(lambda: lines["main"].open == 0) and lines["backup"].calls == 0
    # Nobody watched it.
    from app import stats
    slots.finished = [{**x, "ended": x["started"] + 600} for x in slots.finished]
    assert slots.finished and stats.flush() == 0


def test_a_dropped_stream_is_picked_up_again(rec, lines):
    lines["main"].plan = [1.0, 1.0, 503, 503, "play"]
    rid = rec.start()
    assert _wait(lambda: lines["main"].calls >= 5)
    rec.wait_for(rid, 3)
    row = rec.finish(rid)
    segs = check_file(row)
    assert row.state == "done" and not row.cut_short and lines["backup"].calls == 0
    assert sum(x.discontinuity for x in segs) == 2
    # What had arrived of a segment when the stream dropped is kept.
    assert sum(x.duration for x in segs[:[x.discontinuity for x in segs].index(True)]) > 0.7


def test_it_outlasts_the_proxys_own_retries(rec, lines, monkeypatch):
    """The proxy gives a channel up after 5 drops in a row, which is when players give in."""
    lines["main"].plan = [0.4] * 9 + ["play"]
    lines["backup"].plan = [404]
    rid = rec.start()
    assert _wait(lambda: lines["main"].calls >= 10, 15)
    rec.wait_for(rid, 3)
    row = rec.finish(rid)
    assert row.state == "done" and not row.cut_short
    check_file(row)


def test_a_stream_that_keeps_dropping_moves_to_another_provider(rec, lines):
    lines["main"].plan = [0.4]
    rid = rec.start()
    assert _wait(lambda: lines["backup"].open == 1)
    rec.wait_for(rid, 3)
    assert lines["main"].calls == proxy_module.MAX_DROPS + 1
    check_file(rec.finish(rid))


def test_a_silent_stream_moves_to_another_provider(rec, lines):
    lines["main"].plan = ["silent"]
    rid = rec.start()
    assert _wait(lambda: lines["backup"].open == 1)
    rec.wait_for(rid, 3)
    [lease] = slots.active()  # the first provider's stream is free again
    assert lease.source_name == "Backup" and lease.fallback_from == "Main" and lines["main"].open == 0
    row = rec.finish(rid)
    segs = check_file(row)
    [[a, b]] = row.gaps
    assert 1 <= b - a <= 4 and sum(x.discontinuity for x in segs) == 1


def test_both_providers_down_then_one_comes_back(rec, lines):
    lines["main"].plan = [1.0] + [404] * 12 + ["play"]
    lines["backup"].plan = [404]
    rid = rec.start()
    assert _wait(lambda: lines["backup"].calls >= 2)  # they take turns
    assert _wait(lambda: lines["main"].calls >= 14, 15)
    rec.wait_for(rid, 3)
    assert lines["main"].calls + lines["backup"].calls < 45  # without hammering them
    row = rec.finish(rid)
    assert row.state == "done" and not row.cut_short and len(row.gaps) == 1
    check_file(row)


def test_waits_for_a_free_stream_without_taking_one(admin, rec, lines):
    living, bedroom = pair(admin, 1, "Living Room", 50), pair(admin, 2, "Bedroom", 50)
    a = tune(admin, living, ch("Main", "102")).json()
    b = tune(admin, bedroom, ch("Backup", "201")).json()
    rid = rec.start(seconds=30)
    assert _wait(lambda: rec.job(rid).problem.startswith("Waiting for a free stream"))
    time.sleep(0.5)
    assert {x.id for x in slots.active()} == {a["lease_id"], b["lease_id"]}
    assert recorder.due_soon() == 1  # a restart waits for it
    slots.release(a["lease_id"], _holder(a))
    rec.wait_for(rid, 2)
    assert recorder.due_soon() == 0
    row = rec.finish(rid)
    assert row.state == "done" and not row.cut_short
    assert lines["main"].refused == lines["backup"].refused == 0


def _holder(leased):
    lease = slots.get_active(leased["lease_id"])
    return lease.device_id if lease else ""


def test_starts_on_the_other_provider_when_its_own_is_full(admin, rec, lines):
    tune(admin, pair(admin, 1, "Living Room", 50), ch("Main", "102"))
    rid = rec.start()
    rec.wait_for(rid, 2)
    assert rec.job(rid).lease.source_name == "Backup" and rec.finish(rid).gaps == []




def test_a_tv_can_take_the_stream_and_the_recording_moves_or_ends(admin, rec, lines):
    living, bedroom = pair(admin, 1, "Living Room", 50), pair(admin, 2, "Bedroom", 0)
    rid = rec.start(title="News at 5")
    rec.wait_for(rid, 2)
    # Both hold: the TV wants another channel, which the other provider can't give it either.
    other = tune(admin, bedroom, ch("Backup", "102")).json()
    r = tune(admin, living, ch("Main", "201"))
    assert r.status_code == 409
    [entry] = r.json()["detail"]["in_use"]
    assert entry["device"] == "Recording: News at 5" and entry["can_take_over"]

    slots.release(other["lease_id"], _holder(other))
    r = tune(admin, living, ch("Main", "201"), takeover_lease_id=entry["lease_id"])
    assert r.status_code == 200 and r.json()["took_over"] == "Recording: News at 5"
    assert _wait(lambda: rec.job(rid).lease is not None and rec.job(rid).lease.source_name == "Backup")
    rec.wait_for(rid, 2)
    assert _wait(lambda: lines["main"].open == 0)  # the TV hasn't opened its stream yet

    # Now the other one is wanted too, and there's nowhere left to go.
    lease = rec.job(rid).lease
    r = tune(admin, bedroom, ch("Backup", "201"), takeover_lease_id=lease.id)
    assert r.status_code == 200
    row = rec.ended(rid)
    assert row.state == "done" and row.cut_short and row.message == "Bedroom needed the stream"
    check_file(row)
    assert lines["main"].refused == lines["backup"].refused == 0


def test_a_direct_tv_waits_until_the_recording_has_let_go(admin, rec, lines):
    """The TV opens its own connection, so the recording's must be closed before it's told to."""
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "name": "Solo", "url": "http://solo.test",
                                           "mode": "direct", "max_streams": "1"})
    for name in ("Main", "Backup"):
        with session_scope() as s:
            s.get(SourceChannel, ch(name, "101")).source.enabled = False
    rid = rec.start(channel=ch("Solo", "101"))
    rec.wait_for(rid, 2)
    lease = rec.job(rid).lease
    t = time.monotonic()
    r = tune(admin, pair(admin, 1, "Living Room", 50), ch("Solo", "101"), takeover_lease_id=lease.id)
    assert r.status_code == 200 and time.monotonic() - t < 2
    assert _wait(lambda: lines["solo"].open == 0, 0.5)
    assert rec.ended(rid).message == "Living Room needed the stream"


def test_stopping_and_cancelling(admin, rec, lines):
    rid = rec.start()
    rec.wait_for(rid, 2)
    assert recorder.stop(rid, "Pat")
    rec.check()
    row = rec.ended(rid)
    assert (row.state, row.cut_short, row.message, row.gaps) == ("done", True, "Stopped by Pat", [])
    assert not recorder.stop(rid)

    # From the admin page's Stop button.
    rid = rec.start()
    rec.wait_for(rid, 2)
    admin.post_form(f"/admin/streams/{rec.job(rid).lease.id}/stop", {})
    rec.check()
    assert rec.ended(rid).message == "Stopped by Owner" and slots.active() == []

    # Booked, then cancelled before it began (even once it's getting ready).
    now = int(time.time())
    with session_scope() as s:
        rid = recorder.book(s, s.get(SourceChannel, ch("Main", "101")), start=now + 3, end=now + 60).id
    assert recorder.due_soon() == 1
    rec.check()
    assert recorder.stop(rid)
    rec.check()
    time.sleep(0.3)
    assert rec.row(rid).state == "cancelled" and rec.row(rid).file == ""


def test_carries_on_after_a_restart(admin, rec, lines):
    rid = rec.start()
    rec.wait_for(rid, 3)
    path = rec.job(rid).file.path
    admin.portal.call(recorder.shutdown)
    assert rec.row(rid).state == "recording" and slots.active() == [] and not recorder.jobs
    before = recorder.read_index(path)
    # The power went while a segment was being written.
    with path.open("ab") as f:
        f.write(b"\x47half a segment")
    with recorder.index_path(path).open("a") as f:
        f.write('{"o": 12')
    time.sleep(1.2)
    rec.check()
    rec.wait_for(rid, 2)
    row = rec.finish(rid)
    segs = check_file(row)
    assert segs[:len(before)] == before and segs[len(before)].discontinuity
    assert row.state == "done" and not row.cut_short and len(row.gaps) == 1


def test_the_server_was_off_when_it_ended(rec):
    now = int(time.time())
    with session_scope() as s:
        c = s.get(SourceChannel, ch("Main", "101"))
        rid = recorder.book(s, c, start=now - 60, end=now + 60).id
        s.get(Recording, rid).end = now - 10
    rec.check()
    row = rec.ended(rid)
    assert row.state == "failed" and row.message == "The server was off" and row.gaps == [[now - 60, now - 10]]
    assert row.file == ""


def test_a_full_disk_ends_it_and_keeps_what_there_is(rec, lines, monkeypatch):
    monkeypatch.setattr(recorder, "DISK_CHECK_S", 0.0)
    rid = rec.start()
    rec.wait_for(rid, 2)
    monkeypatch.setattr(timeshift, "_free_bytes", lambda path: 5 * GB)
    row = rec.ended(rid)
    assert row.state == "done" and row.cut_short and row.message == "The server's disk is too full"
    check_file(row)


def test_a_failed_write_costs_only_that_segment(rec, lines, monkeypatch):
    rid = rec.start()
    rec.wait_for(rid, 2)
    f = rec.job(rid).file
    real, failed = f.append, []

    def append(*a):
        if len(failed) < 3:
            failed.append(1)
            f.path.open("ab").write(b"junk")
            raise OSError(5, "Input/output error")
        real(*a)

    monkeypatch.setattr(f, "append", append)
    assert _wait(lambda: len(failed) == 3)
    rec.wait_for(rid, 2)
    row = rec.finish(rid)
    check_file(row)
    assert row.state == "done" and len(row.gaps) == 1


def test_hls_channels_reconnect_and_skip_what_they_have(admin, rec, lines):
    """An HLS channel (Pluto TV, say): segments listed again after reconnecting aren't kept twice."""
    began, down = time.time(), []

    def handler(request):
        if down:
            return httpx.Response(503)
        if request.url.path.endswith(".ts"):
            return httpx.Response(200, content=PAT + PMT + _frame(int(request.url.path[2:-3]) * 45_000, True) * 11)
        n = int((time.time() - began) / 0.5)
        out = f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:{n}\n"
        for i in range(n, n + 6):
            t = began - 3 + i * 0.5
            out += (f"#EXT-X-PROGRAM-DATE-TIME:{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t))}.{int(t % 1 * 1000):03d}Z\n"
                    f"#EXTINF:0.5,\n/s{i}.ts\n")
        return httpx.Response(200, headers={"content-type": "application/vnd.apple.mpegurl"}, text=out)

    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with session_scope() as s:
        c = s.get(SourceChannel, ch("Main", "101"))
        for x in s.scalars(select(SourceChannel).where(SourceChannel.source_id != c.source_id)):
            x.source.enabled = False
        c.source.type, c.url = "m3u", "http://main.test/live.m3u8"
    rid = rec.start()
    rec.wait_for(rid, 2)
    down.append(1)
    assert _wait(lambda: rec.job(rid).problem != "")
    down.clear()
    rec.wait_for(rid, 3, 12)
    row = rec.finish(rid)
    path = recorder.folder() / row.file
    segs, data = recorder.read_index(path), path.read_bytes()
    parts = [data[x.offset:x.offset + x.size] for x in segs]
    assert row.state == "done" and len(set(parts)) == len(parts) >= 5


@pytest.mark.parametrize("said", [True, False])
def test_adverts_whose_clock_starts_over(admin, rec, lines, said, monkeypatch):
    """Each advert's video has a clock of its own, and the first piece of one may be listed
    at a time that has been recorded already. It's kept, and every jump is marked, whether or
    not ([said]) the provider marks it."""
    monkeypatch.setattr(timeshift, "lacks_sound", lambda data: False)  # these pictures aren't real: leave them be
    began = time.time()

    def is_ad(i):
        return i % 6 in (3, 4)

    def handler(request):
        if request.url.path.endswith(".ts"):
            i = int(request.url.path[:-3].split("-")[1])
            pts = (i % 6 - 3) * 45_000 + 900_000 if is_ad(i) else 500_000_000 + i * 45_000
            return httpx.Response(200, content=PAT + PMT + _frame(pts, True) * (10 + i))
        n = int((time.time() - began) / 0.5)
        out = f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:{n}\n"
        for i in range(n, n + 6):
            t = began - 3 + i * 0.5 - (0.4 if i % 6 == 3 else 0)
            if said and i % 6 in (3, 5):
                out += "#EXT-X-DISCONTINUITY\n"
            out += (f"#EXT-X-PROGRAM-DATE-TIME:{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t))}.{int(t % 1 * 1000):03d}Z\n"
                    f"#EXTINF:0.5,\n/ads{said}-{i}.ts\n")
        return httpx.Response(200, headers={"content-type": "application/vnd.apple.mpegurl"}, text=out)

    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with session_scope() as s:
        c = s.get(SourceChannel, ch("Main", "101"))
        c.source.type, c.url = "m3u", f"http://main.test/ads{said}.m3u8"
    rid = rec.start()
    rec.wait_for(rid, 13, 12)
    row = rec.finish(rid)
    path = recorder.folder() / row.file
    segs, data = recorder.read_index(path), path.read_bytes()
    order = [sum(data[o + 1] & 0x1F == 1 and data[o + 2] == 0 for o in range(x.offset, x.offset + x.size, 188)) - 10
             for x in segs]  # which piece each one is, by its picture's packets
    assert order == list(range(order[0], order[0] + len(order)))  # none left out
    assert [x.discontinuity for x in segs[1:]] == [i % 6 in (3, 5) for i in order[1:]]


def test_the_videos_clock_going_round_isnt_a_jump():
    wrap = recorder.PTS_WRAP
    assert not recorder.jumped(wrap - 90_000, 2.0, 90_000) and not recorder.jumped(0, 2.0, 200_000)
    assert recorder.jumped(1_000_000, 2.0, 0) and recorder.jumped(0, 2.0, 400_000) and not recorder.jumped(None, 2.0, 0)


def test_a_format_that_cant_be_recorded_says_so(rec, lines):
    text = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k"\n#EXTINF:2,\n/a.ts\n'
    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=text)))
    with session_scope() as s:
        for name in ("Main", "Backup"):
            c = s.get(SourceChannel, ch(name, "101"))
            c.source.type, c.url = "m3u", f"http://{name}.test/live.m3u8"
    row = rec.ended(rec.start())
    assert row.state == "failed" and "encrypted" in row.message and slots.active() == []


def test_programmes_are_padded_and_follow_the_guide(rec):
    now = int(time.time())
    at = now + 7200

    def guide(*progs):
        store.build(c.guide_source_id, [
            Programme(channel="news1.test", start=a, stop=b, title=t, subtitle="", description="", category="",
                      episode="", icon="") for a, b, t in progs])

    with session_scope() as s:
        c = s.get(SourceChannel, ch("Main", "101"))
        c.epg_id = "news1.test"
        guide((at, at + 3600, "The Final"), (at + 3600, at + 7200, "News"))
        prog = store.window(c.guide_source_id, ["news1.test"], at, at + 60)["news1.test"][0]
        r = recorder.book_programme(s, c, prog, asked_by="Pat")
        assert (r.start, r.end) == (at, at + 3600 + 120)
        assert recorder.follow_guide(s) == 0
        guide((at, at + 1800, "Extra Time"), (at + 1800, at + 6000, "The Final"))
        assert recorder.follow_guide(s) == 1
        assert (r.start, r.end, r.programme_start) == (at + 1800, at + 6000 + 120, at + 1800)
        guide((at, at + 1800, "Something Else"))  # gone: keep to the time we have
        assert recorder.follow_guide(s) == 0 and r.programme_start == at + 1800
        with pytest.raises(ValueError):
            recorder.book(s, c, start=now - 100, end=now - 10)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_real_video_plays_from_the_file_and_the_playlist(tmp_path, rec, lines):
    """A real H.264 stream, dropped and picked up: the file and its playlist both decode."""
    clip = tmp_path / "clip.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=25", "-f", "lavfi",
                    "-i", "anullsrc", "-t", "4", "-c:v", "libx264", "-g", "10", "-bf", "0", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", str(clip)], check=True)
    data, calls = clip.read_bytes(), []

    async def stream(cut):
        step = len(data) // 40 // 188 * 188
        for i in range(0, cut or len(data), step):
            yield data[i:i + step]
            await asyncio.sleep(0.1)
        await asyncio.sleep(0 if cut else 60)

    def handler(request):
        calls.append(1)
        return httpx.Response(200, headers={"content-type": "video/mp2t"},
                              content=stream(len(data) // 2 if len(calls) == 1 else None))

    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rid = rec.start()
    rec.wait_for(rid, 10, 15)
    row = rec.finish(rid)
    path = recorder.folder() / row.file
    segs = recorder.read_index(path)
    assert len(calls) == 2 and sum(x.discontinuity for x in segs) == 1
    pl = path.with_suffix(".m3u8")
    pl.write_text(recorder.playlist(segs, path.name, finished=True))
    for f in (path, pl):
        out = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                              "stream=nb_read_frames", "-of", "csv=p=0", str(f)], capture_output=True, text=True)
        frames = int(out.stdout.split()[0].strip(","))
        assert frames >= sum(x.duration for x in segs) * 25 * 0.8, (f, frames, out.stderr)


def test_the_command_line_books_and_stops(rec, lines, capsys):
    from app import recordings_cli
    assert recordings_cli.main(["channels", "news one"]) == 0
    assert f"{ch('Main', '101')}  News One (Main)" in capsys.readouterr().out
    assert recordings_cli.main(["record", str(ch("Main", "101")), "5"]) == 0
    rec.check()
    [rid] = recorder.jobs
    rec.wait_for(rid, 2)
    assert recordings_cli.main(["stop", str(rid)]) == 0
    rec.check()
    rec.ended(rid)
    recordings_cli.main(["list"])
    assert "done" in capsys.readouterr().out
    assert recordings_cli.main(["record", "x", "5"]) == 2


def test_healthz_tells_a_deploy_about_recordings_to_come(admin, rec, monkeypatch):
    now = int(time.time())
    with session_scope() as s:
        c = s.get(SourceChannel, ch("Main", "101"))
        recorder.book(s, c, start=now + 600, end=now + 1200)
        recorder.book(s, c, start=now + 3600, end=now + 7200)
    d = admin.get("/healthz").json()
    assert d["streams"] == 0 and d["recordings_soon"] == 1
    # The backup has a copy of the bookings, but they aren't its to make.
    monkeypatch.setenv("ROLE", "standby")
    from app.config import get_settings
    get_settings.cache_clear()
    assert recorder.folder() is None and recorder.due_soon() == 0


def test_how_much_stays_free_is_a_setting(monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("RECORDINGS_KEEP_FREE_GB", "20")
    get_settings.cache_clear()
    assert recorder.min_free() == 20 * GB
    monkeypatch.setenv("RECORDINGS_KEEP_FREE_GB", "0")  # never all of it
    get_settings.cache_clear()
    assert recorder.min_free() == GB
    monkeypatch.delenv("RECORDINGS_KEEP_FREE_GB")
    get_settings.cache_clear()
    assert recorder.min_free() == 100 * GB
