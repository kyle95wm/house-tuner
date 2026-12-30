"""Recordings, as people see them: who may see, book, stop and delete which, what a booking
clashes with, and how each one is going. The admin page, /watch and the TVs' API all use
this; the recording itself is streams/recorder.py.

Everyone who gets a channel may record it, and see and watch what was recorded from its
source. Stopping someone else's recording, and deleting any, needs the "recordings"
permission, or on a TV, its tick on the Devices page. A TV counts as the person whose it is;
the household's TVs count as one, so what one of them asked for another can stop.
"""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import links, nas
from .epg import store
from .lineup import available, source_ids_for
from .models import Device, Recording, Source, SourceChannel, User
from .streams import fill, recorder, recplay
from .streams.recorder import PAD_AFTER_S, PAD_BEFORE_S
from .streams.slots import slots
from .users import can

log = logging.getLogger("housetuner.recordings")

ACTIVE = ("scheduled", "recording")
MAX_HOURS = 12  # recording for a set time
# The most a recording may start before its programme, and end after it, in minutes.
MAX_BEFORE_MIN = 60
MAX_AFTER_MIN = 240
# How long "didn't record" stays listed.
FAILED_FOR_S = 14 * 86400


class CantBook(Exception):
    """Nothing to book: said to whoever asked."""


class Clash(Exception):
    """More at once than the provider sends: ask before booking."""


class NotThere(Exception):
    """Nothing to play: said to whoever asked."""

    def __init__(self, message: str, status: int = 404):
        super().__init__(message)
        self.status = status


Who = User | Device  # someone at a browser, or a TV


def on() -> bool:
    return recorder.folder() is not None


# ---- who may do what ---------------------------------------------------------------------


def account(who: Who) -> int | None:
    """Whose sources they get (None: the household's)."""
    return who.user_id if isinstance(who, Device) else who.id


def name(who: Who) -> str:
    return (who.name or "A TV") if isinstance(who, Device) else who.display


def in_charge(who: Who) -> bool:
    """May stop anyone's recording, and delete them."""
    return bool(who.manage_recordings) if isinstance(who, Device) else can(who, "recordings")


def visible_stmt(who: Who):
    """The recordings [who] may see: those from sources they get (a switched-off one too),
    and their own. One whose source is gone is for whoever may delete it."""
    uid = account(who)
    theirs = [Recording.source_id.in_(select(Source.id).where(available(uid)))]
    if uid is not None:
        theirs.append(Recording.user_id == uid)
    if in_charge(who):
        theirs.append(Recording.source_id.is_(None))
    return select(Recording).where(or_(*theirs))


def get(s: Session, who: Who, rec_id: int) -> Recording | None:
    return s.scalar(visible_stmt(who).where(Recording.id == rec_id))


def may_stop(who: Who, r: Recording) -> bool:
    return r.state in ACTIVE and (r.user_id == account(who) or in_charge(who))


def may_change(who: Who, r: Recording) -> bool:
    """How early it starts and how late it ends: only what follows a programme has those."""
    return r.programme_start is not None and may_stop(who, r)


def may_delete(who: Who, r: Recording) -> bool:
    return r.state not in ACTIVE and in_charge(who)


# ---- booking -----------------------------------------------------------------------------


def clash(s: Session, ch: SourceChannel, start: int, end: int, user_id: int | None = None, but: int | None = None) -> str:
    """What to say when the provider can't send this as well as what's booked already
    (leaving out recording [but]), or ""."""
    src = ch.source
    # What it allows in general: something else using it just now says nothing about later.
    most = min(max(1, src.max_streams), slots.provider_max.get(src.id, 0) or 1_000)
    others = s.scalars(select(Recording).where(
        Recording.state.in_(ACTIVE), Recording.source_id == ch.source_id,
        Recording.start < end, Recording.end > start)).all()
    others = [r for r in others if r.id != but]
    worst: list[Recording] = []
    for t in {start} | {r.start for r in others if r.start > start}:
        then = [r for r in others if r.start <= t < r.end]
        streams = len(then)
        if streams + 1 > most and len(then) > len(worst):
            worst = then
    if not worst:
        return ""
    names = list(dict.fromkeys(f"“{r.title or r.channel_name}”" for r in sorted(worst, key=lambda r: r.start)))
    what = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    elsewhere = links.linked(s, ch, sources=source_ids_for(s, user_id))
    return (f"{src.name} sends {most} channel{'s' if most != 1 else ''} at a time, and {what} "
            f"{'is' if len(names) == 1 else 'are'} being recorded then. "
            + ("This one is recorded from another provider if it has a stream free. If not, it starts late, once one is."
               if elsewhere else "This one starts late, once a stream is free."))


def _booked(s: Session, ch: SourceChannel) -> list[Recording]:
    return list(s.scalars(select(Recording).where(Recording.state.in_(ACTIVE), Recording.channel_id == ch.id)))


def _pad(minutes: int | None, usual: int, most: int) -> int:
    """Minutes asked for (None: the usual) as seconds."""
    return usual if minutes is None else max(0, min(minutes, most)) * 60


def book_programme(s: Session, who: Who, ch: SourceChannel, start: int, anyway: bool = False,
                   before_min: int | None = None, after_min: int | None = None, from_start: bool = False) -> Recording:
    """Record the programme starting at [start], from [before_min] minutes before it to
    [after_min] after; one that's on now, from now on, or [from_start]: what has gone by is
    then added from catch-up once it's over."""
    if not on():
        raise CantBook("This server doesn't record")
    now = int(time.time())
    progs = store.window(ch.guide_source_id, [ch.epg_id], start, start + 1)[ch.epg_id] if ch.epg_id else []
    prog = next((p for p in progs if p.start == start), None)
    if prog is None:
        raise CantBook("That programme isn't in the guide any more")
    if prog.stop <= now:
        raise CantBook("That programme has finished")
    if any(r.programme_start == prog.start for r in _booked(s, ch)):
        raise CantBook("It's being recorded already")
    if from_start and prog.start < now and not fill.can_have(s, ch, account(who), prog.start, now):
        raise CantBook("Its start can't be had from catch-up on this channel. It can be recorded from now on")
    before = _pad(before_min, PAD_BEFORE_S, MAX_BEFORE_MIN)
    after = _pad(after_min, PAD_AFTER_S, MAX_AFTER_MIN)
    if not anyway and (why := clash(s, ch, max(now, prog.start - before), prog.stop + after, account(who))):
        raise Clash(why)
    return recorder.book_programme(s, ch, prog, user_id=account(who), asked_by=name(who), before=before, after=after,
                                   from_start=from_start)


def change_times(s: Session, who: Who, r: Recording, before_min: int, after_min: int, anyway: bool = False) -> None:
    """Start a booked recording more or less early, and end it more or less late. Once it's
    recording, only its end can still change."""
    now = int(time.time())
    if r.state not in ACTIVE or r.end <= now:
        raise CantBook("It has finished recording")
    if r.programme_start is None:
        raise CantBook("It's recording for a set time")
    after = _pad(after_min, PAD_AFTER_S, MAX_AFTER_MIN)
    start, end, before = r.start, r.programme_stop + after, r.pad_before
    # The recorder takes one on a few seconds before its start: too late to move that.
    if r.state == "scheduled" and not r.from_start and r.id not in recorder.jobs:
        before = _pad(before_min, PAD_BEFORE_S, MAX_BEFORE_MIN)
        start = max(now, r.programme_start - before)
    if end <= max(now, start):
        raise CantBook("That time has passed. To end it now, stop it")
    ch = s.get(SourceChannel, r.channel_id) if r.channel_id else None
    more = start < r.start or end > r.end
    if ch is not None and more and not anyway and (why := clash(s, ch, max(now, start), end, r.user_id, but=r.id)):
        raise Clash(why)
    r.start, r.end, r.pad_before, r.pad_after = start, end, before, after


def book_minutes(s: Session, who: Who, ch: SourceChannel, minutes: int, anyway: bool = False) -> Recording:
    """Record from now, for [minutes]. Named after what's on."""
    if not on():
        raise CantBook("This server doesn't record")
    now = int(time.time())
    end = now + max(1, min(minutes, MAX_HOURS * 60)) * 60
    if any(r.start <= now and r.end >= end - 60 for r in _booked(s, ch)):
        raise CantBook("It's being recorded already")
    if not anyway and (why := clash(s, ch, now, end, account(who))):
        raise Clash(why)
    on_now = next((p for p in store.now_next(ch.guide_source_id, [ch.epg_id], now)[ch.epg_id]
                   if p.start <= now < p.stop), None) if ch.epg_id else None
    return recorder.book(s, ch, start=now, end=end, title=on_now.title if on_now else "",
                         user_id=account(who), asked_by=name(who))


def delete(s: Session, r: Recording) -> bool:
    """Delete a finished recording, file and all. False if its file couldn't be (the
    recording stays listed)."""
    root = recorder.folder()
    if r.state in ACTIVE:
        return False
    if r.file:
        if root is None:
            return False
        path = root / r.file
        if path.parent != root:
            return False
        if r.on_nas and not (nas.on() and nas.delete(r.file)):
            return False
        try:
            path.unlink(missing_ok=True)
            recorder.index_path(path).unlink(missing_ok=True)
        except OSError as e:
            log.warning("recording %s: couldn't delete its file: %s", r.id, e)
            return False
    s.delete(r)
    return True


# ---- playing one ---------------------------------------------------------------------------


def opened(r: Recording, device_id: str) -> tuple[Path, list[recorder.Seg], recplay.Tracks, bool]:
    """A recording's file, segments and tracks, and whether it's finished. Blocks."""
    root = recorder.folder()
    if root is None or not r.file or r.state not in ("recording", "done"):
        raise NotThere("There's nothing recorded yet.")
    path = root / r.file
    job = recorder.jobs.get(r.id) if r.state == "recording" else None
    finished = r.state == "done"
    away = r.on_nas and not path.is_file()
    try:
        segs, tracks = recplay.load(path, list(job.file.segs) if job is not None else None, elsewhere=away)
    except nas.Unreachable as e:
        raise NotThere(f"{e}, so this recording can't be played at the moment.", 503) from e
    except OSError:
        segs = []
    if not recplay.ready(segs, finished) or not (away or path.is_file()):
        raise NotThere("The recording's file is gone from the server." if finished else
                       "There's nothing recorded yet. Try again in a moment.")
    recplay.note(device_id)
    return path, segs, tracks, finished


# ---- how they're going -------------------------------------------------------------------


def info(r: Recording, who: Who, now: float | None = None) -> dict:
    """A recording as the pages show it."""
    now = time.time() if now is None else now
    d = {
        "id": r.id, "state": r.state, "title": r.title or r.channel_name, "subtitle": r.subtitle,
        "description": r.description, "channel": r.channel_name, "channel_id": r.channel_id,
        "start": r.start, "end": r.end, "programme_start": r.programme_start, "programme_stop": r.programme_stop,
        # Asked for once it had begun: its beginning isn't there.
        "late_s": max(0, r.start - r.programme_start) if r.programme_start else 0,
        "seconds": r.seconds, "size": r.size, "missing": [list(g) for g in r.gaps or []],
        "cut_short": r.cut_short, "message": r.message, "problem": "", "asked_by": r.asked_by,
        # How early it starts and how late it ends, in minutes.
        "before_min": r.pad_before // 60, "after_min": r.pad_after // 60, "can_change": may_change(who, r),
        "can_stop": may_stop(who, r), "can_delete": may_delete(who, r), "playable": r.state == "done",
        # What's missing is being looked for in catch-up.
        "filling": r.state == "done" and bool(r.gaps) and not r.filled,
    }
    job = recorder.jobs.get(r.id)
    if r.state == "recording" and job is not None:
        segs = list(job.file.segs)
        d.update(seconds=int(sum(x.duration for x in segs)), size=segs[-1].offset + segs[-1].size if segs else 0,
                 missing=recorder.find_gaps(segs, r.start, segs[-1].end_ms / 1000) if segs else [],
                 problem=job.problem, playable=len(segs) > 1)
    # Seconds not there at its beginning: a place in the file moves by this once they are.
    d["lead_s"] = d["missing"][0][1] - r.start if d["missing"] and d["missing"][0][0] == r.start else 0
    # Those are still to come from catch-up, as was asked: not missing (yet).
    d["start_to_come_s"] = d["lead_s"] if r.from_start and (r.state == "recording" or d["filling"]) else 0
    if d["start_to_come_s"]:
        d["missing"] = d["missing"][1:]
    d["missing_s"] = sum(b - a for a, b in d["missing"])
    return d


def listing(s: Session, who: Who) -> dict[str, list[dict]]:
    """Everything [who] may see: being recorded, coming up (soonest first), recorded
    (newest first), and what lately didn't record at all."""
    now = time.time()
    rows = s.scalars(visible_stmt(who).where(Recording.state != "cancelled").order_by(Recording.start)).all()
    out: dict[str, list[dict]] = {"recording": [], "scheduled": [], "done": [], "failed": []}
    for r in rows:
        if r.state == "failed" and r.end < now - FAILED_FOR_S:
            continue
        if r.state in out:
            out[r.state].append(info(r, who, now))
    out["done"].reverse()
    out["failed"].reverse()
    return out


def space() -> dict | None:
    """The recordings' disk: bytes free for more (past what's always kept free)."""
    root = recorder.folder()
    if root is None:
        return None
    while not root.exists() and root != root.parent:
        root = root.parent
    try:
        free = shutil.disk_usage(root).free
    except OSError:
        return None
    return {"free": max(0, free - recorder.min_free()), "nas": nas.state if nas.on() else None}
