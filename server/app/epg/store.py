"""Guide storage: one SQLite file per source (DATA_DIR/epg/source-N.db), built whole in a
temporary file and swapped in, so a 12-hourly refresh of hundreds of thousands of
programmes never locks the main database, and TVs read the old guide until the new one
is complete."""
from __future__ import annotations

import os
import uuid
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..config import get_settings
from .xmltv import Programme


def guide_path(source_id: int) -> Path:
    return get_settings().data_dir / "epg" / f"source-{source_id}.db"


def build(
    source_id: int,
    programmes: Iterable[Programme],
    channels: Callable[[], Iterable[tuple[str, str, str]]] | None = None,
    check: Callable[[int], None] | None = None,
) -> int:
    """Write a new guide file from [programmes]; returns how many were stored. [channels],
    called once the programmes are read, lists every guide channel as (id, name, all its
    names): the admin page searches it to point a channel at a guide by hand. [check] is
    given the count before the new file replaces the old one, and raises to keep the old."""
    final = guide_path(source_id)
    final.parent.mkdir(parents=True, exist_ok=True)
    # Unique, so two fetches of the same guide (two processes) never share a file.
    tmp = final.with_name(f"{final.stem}.{uuid.uuid4().hex[:8]}.building")
    db = sqlite3.connect(tmp)
    try:
        db.executescript("""
            PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
            CREATE TABLE p (channel TEXT, start INTEGER, stop INTEGER, title TEXT, subtitle TEXT,
                            description TEXT, category TEXT, episode TEXT, icon TEXT);
            CREATE TABLE ch (id TEXT PRIMARY KEY, name TEXT, names TEXT);
            CREATE TABLE meta (k TEXT PRIMARY KEY, v INTEGER);
        """)
        n = 0
        longest = 0
        batch: list[tuple] = []
        for p in programmes:
            longest = max(longest, p.stop - p.start)
            batch.append((p.channel, p.start, p.stop, p.title, p.subtitle, p.description, p.category, p.episode, p.icon))
            if len(batch) >= 5000:
                db.executemany("INSERT INTO p VALUES (?,?,?,?,?,?,?,?,?)", batch)
                n += len(batch)
                batch.clear()
        if batch:
            db.executemany("INSERT INTO p VALUES (?,?,?,?,?,?,?,?,?)", batch)
            n += len(batch)
        if channels is not None:
            db.executemany("INSERT OR IGNORE INTO ch VALUES (?,?,?)", channels())
        if check is not None:
            check(n)
        db.execute("INSERT INTO meta VALUES ('longest', ?)", (min(longest, MAX_LOOKBACK_S),))
        db.executescript("""
            CREATE INDEX p_channel_start ON p (channel, start);
            CREATE INDEX p_start ON p (start);
        """)
        db.commit()
    except BaseException:
        db.close()
        tmp.unlink(missing_ok=True)
        raise
    db.close()
    os.replace(tmp, final)
    return n


def remove(source_id: int) -> None:
    guide_path(source_id).unlink(missing_ok=True)


@dataclass(frozen=True)
class Prog:
    channel: str
    start: int
    stop: int
    title: str
    subtitle: str
    description: str
    category: str
    episode: str
    icon: str

    def as_json(self, full: bool = True) -> dict:
        d = {"start": self.start, "stop": self.stop, "title": self.title}
        for k in ("subtitle", "episode", "category") + (("description", "icon") if full else ()):
            if v := getattr(self, k):
                d[k] = v
        return d


@contextmanager
def _open(source_id: int) -> Iterator[sqlite3.Connection | None]:
    path = guide_path(source_id)
    if not path.exists():
        yield None
        return
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    try:
        yield db
    finally:
        db.close()


_COLS = "channel, start, stop, title, subtitle, description, category, episode, icon"
# Lookups bound the index scan from below by the longest programme in the guide (24/7
# channels can list day-long blocks), within these limits. Guides stored before that was
# recorded use the old 12 hours.
DEFAULT_LOOKBACK_S = 43_200
MAX_LOOKBACK_S = 8 * 86_400


def _lookback(db: sqlite3.Connection) -> int:
    try:
        row = db.execute("SELECT v FROM meta WHERE k = 'longest'").fetchone()
    except sqlite3.OperationalError:
        return DEFAULT_LOOKBACK_S
    return max(DEFAULT_LOOKBACK_S, min(int(row[0] or 0), MAX_LOOKBACK_S)) if row else DEFAULT_LOOKBACK_S


def window(source_id: int, channels: list[str], start: int, end: int, limit_each: int = 400) -> dict[str, list[Prog]]:
    """Programmes on [channels] overlapping [start, end), by start time."""
    out: dict[str, list[Prog]] = {c: [] for c in channels}
    if not channels:
        return out
    with _open(source_id) as db:
        if db is None:
            return out
        back = _lookback(db)
        for c in channels:
            # Nothing runs longer than [back]: bound the index scan from below.
            rows = db.execute(
                f"SELECT {_COLS} FROM p WHERE channel = ? AND start >= ? AND start < ? AND stop > ? ORDER BY start LIMIT ?",
                (c, start - back, end, start, limit_each),
            ).fetchall()
            out[c] = [Prog(*r) for r in rows]
    return out


def now_next(source_id: int, channels: list[str], now: int) -> dict[str, list[Prog]]:
    """For each channel, what's on at [now] and the programme after it (either may be missing)."""
    out: dict[str, list[Prog]] = {}
    with _open(source_id) as db:
        if db is None:
            return {c: [] for c in channels}
        back = _lookback(db)
        for c in channels:
            rows = db.execute(
                f"SELECT {_COLS} FROM p WHERE channel = ? AND start >= ? AND stop > ? ORDER BY start LIMIT 2",
                (c, now - back, now),
            ).fetchall()
            out[c] = [Prog(*r) for r in rows]
    return out


def search(
    source_id: int, words: list[str], channels: set[str], start: int, end: int, limit: int, newest_first: bool = False
) -> list[Prog]:
    """Programmes whose title contains every word, on [channels], overlapping [start, end)
    (soonest first, or most recent first)."""
    if not words or not channels:
        return []
    with _open(source_id) as db:
        if db is None:
            return []
        where = " AND ".join("title LIKE ? ESCAPE '\\'" for _ in words)
        args = [f"%{w.replace(chr(92), chr(92) * 2).replace('%', chr(92) + '%').replace('_', chr(92) + '_')}%" for w in words]
        rows = db.execute(
            f"SELECT {_COLS} FROM p WHERE {where} AND stop > ? AND start < ? ORDER BY start {'DESC' if newest_first else ''} LIMIT ?",
            (*args, start, end, limit * 20),
        ).fetchall()
    return [p for r in rows if (p := Prog(*r)).channel in channels][:limit]


def _like(word: str) -> str:
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def guide_channels(source_id: int, words: list[str], limit: int = 50) -> list[tuple[str, str, bool]] | None:
    """Guide channels whose names (or id) contain every word, as (id, name, has programmes
    stored). None when this guide has no channel list yet (fetched before lists were kept)."""
    with _open(source_id) as db:
        if db is None:
            return []
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ch'").fetchone() is None:
            return None
        where = " AND ".join("(names LIKE ? ESCAPE '\\' OR id LIKE ? ESCAPE '\\')" for _ in words) or "1"
        args = [a for w in words for a in (_like(w), _like(w))]
        rows = db.execute(f"SELECT id, name FROM ch WHERE {where} ORDER BY length(name), name LIMIT ?", (*args, limit)).fetchall()
        return [(i, n, has_programmes(source_id, i, db)) for i, n in rows]


def guide_channel_name(source_id: int, gid: str) -> str:
    with _open(source_id) as db:
        if db is None or not gid:
            return ""
        try:
            row = db.execute("SELECT name FROM ch WHERE id = ?", (gid,)).fetchone()
        except sqlite3.OperationalError:
            return ""
        return row[0] if row else ""


def has_programmes(source_id: int, gid: str, db: sqlite3.Connection | None = None) -> bool:
    if db is None:
        with _open(source_id) as d:
            return d is not None and has_programmes(source_id, gid, d)
    return db.execute("SELECT 1 FROM p WHERE channel = ? LIMIT 1", (gid,)).fetchone() is not None


def stats(source_id: int) -> tuple[int, int, int | None, int | None]:
    """(programmes, channels, first start, last stop) in the stored guide."""
    with _open(source_id) as db:
        if db is None:
            return 0, 0, None, None
        n, ch, first, last = db.execute("SELECT count(*), count(DISTINCT channel), min(start), max(stop) FROM p").fetchone()
        return n, ch, first, last
