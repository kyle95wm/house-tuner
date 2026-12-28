"""Recordings from the server's command line, until there are pages for them.

    docker exec housetuner python -m app.recordings_cli list
    docker exec housetuner python -m app.recordings_cli channels sportsnet     (finds ids)
    docker exec housetuner python -m app.recordings_cli record <channel id> <minutes>
    docker exec housetuner python -m app.recordings_cli stop <recording id>

The running server starts and stops them within a few seconds."""
from __future__ import annotations

import sys
import time

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from .db import init_db, session_scope
from .lineup import visible_channels_stmt
from .models import Recording, SourceChannel
from .streams import recorder


def _when(t: int) -> str:
    return time.strftime("%d %b %H:%M", time.localtime(t))


def _list(s) -> None:
    for r in s.scalars(select(Recording).order_by(Recording.start)):
        print(f"{r.id:4}  {r.state:9}  {_when(r.start)} to {_when(r.end)}  {r.title} ({r.channel_name})")
        if r.state in ("done", "failed"):
            print(f"      {r.seconds // 60} min, {r.size / 1e9:.2f} GB  {r.file}")
        if r.message:
            print(f"      {r.message}")
        for a, b in r.gaps or []:
            print(f"      missing {b - a} s at {time.strftime('%H:%M:%S', time.localtime(a))}")


def main(argv: list[str]) -> int:
    wanted = {"list": 0, "channels": 1, "record": 2, "stop": 1}
    if not argv or len(argv) - 1 != wanted.get(argv[0]) or (
            argv[0] in ("record", "stop") and not all(a.isdigit() for a in argv[1:])):
        print(__doc__)
        return 2
    if recorder.folder() is None:
        print("This server doesn't record: RECORDINGS_DIR isn't set.")
        return 1
    init_db()
    if argv[0] == "stop":
        ok = recorder.stop(int(argv[1]))
        print("Stopping." if ok else "No recording with that number is booked or being made.")
        return 0 if ok else 1
    with session_scope() as s:
        if argv[0] == "list":
            _list(s)
            return 0
        channels = visible_channels_stmt(None).options(selectinload(SourceChannel.source))
        if argv[0] == "channels":
            for c in s.scalars(channels.where(SourceChannel.name.icontains(argv[1], autoescape=True)).limit(50)):
                print(f"{c.id:7}  {c.name} ({c.source.name})")
            return 0
        ch = s.scalar(channels.where(SourceChannel.id == int(argv[1])))
        minutes = int(argv[2])
        if ch is None or not minutes:
            print("No channel with that number." if ch is None else "How many minutes?")
            return 1
        now = int(time.time())
        row = recorder.book(s, ch, start=now, end=now + minutes * 60, asked_by="the server's command line")
        print(f"Recording {row.id}: {ch.name} on {ch.source.name}, until {_when(row.end)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
