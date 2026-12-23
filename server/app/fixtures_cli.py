"""How well the sports calendar (app/fixtures.py) fits the guide, from the command line.

    docker exec housetuner python -m app.fixtures_cli           compare what's stored
    docker exec housetuner python -m app.fixtures_cli fetch     fetch the calendar first
    docker exec housetuner python -m app.fixtures_cli all       list every game, not a few

Changes nothing on the TVs."""
from __future__ import annotations

import asyncio
import sys
from collections import Counter
from datetime import datetime, timezone

from . import fixtures, sports
from .db import init_db, session_scope

SHOWN = 15
WHY = {
    "no fixture": "Not in the calendar (or its teams have other names there)",
    "wrong time": "In the calendar, at another time",
    "unsure": "More than one game it could be",
}


def _when(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%a %H:%M")


def report(games: list[dict], found: fixtures.Result, stored: int, every: bool = False) -> str:
    two = [g for g in games if found.missed.get(g["id"]) != "no sides"]
    hit = [g for g in two if g["id"] in found.matched]
    pct = lambda n, of: f"{n} of {of} ({round(100 * n / of)}%)" if of else "0 of 0"  # noqa: E731
    lines = [f"Calendar: {stored} games. Times are UTC.",
             f"Matched: {pct(len(hit), len(two))} games with two sides",
             f"Not compared: {len(games) - len(two)} without two sides (races, tournaments)", "", "By league:"]
    total, ok = Counter(g["league_name"] for g in two), Counter(g["league_name"] for g in hit)
    lines += [f"  {name:28} {pct(ok[name], n)}" for name, n in total.most_common()]

    def listing(title: str, rows: list[str]) -> None:
        if rows:
            shown = rows if every else rows[:SHOWN]
            lines.extend(["", f"{title}: {len(rows)}", *(f"  {r}" for r in shown)])
            if len(rows) > len(shown):
                lines.append(f"  ... and {len(rows) - len(shown)} more")

    def pair(g: dict) -> str:
        m = found.matched[g["id"]]
        f = m.fixture
        notes = [n for n, on in (("repeat", m.repeat), ("postponed", f.postponed),
                                 (f"and {len(m.others)} more between them", bool(m.others))) if on]
        return (f"{_when(g['start'])} {g['title']} [{g['league_name']}] = {_when(f.start)} {f.home} v {f.away} "
                f"[{f.league}]{' (' + ', '.join(notes) + ')' if notes else ''}")

    listing("Matched (check these are right)", [pair(g) for g in hit])
    for why, title in WHY.items():
        listing(title, [f"{_when(g['start'])} {g['title']} [{g['league_name']}]"
                        for g in two if found.missed.get(g["id"]) == why])
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if any(a not in ("fetch", "all") for a in argv):
        print(__doc__)
        return 2
    init_db()
    if "fetch" in argv:
        if not fixtures.key():
            print("SPORTSDB_KEY isn't set in .env.")
            return 1
        try:
            asyncio.run(fixtures.refresh())
        except fixtures.FetchError as e:
            print(f"Couldn't fetch all of the calendar: {e}")
            return 1
    with session_scope() as s:
        stored = fixtures.load(s)
        if not stored:
            print("No calendar stored yet: set SPORTSDB_KEY in .env, then run this with fetch.")
            return 1
        games = sports.build(s)["games"]
        print(report(games, fixtures.match(games, stored), len(stored), "all" in argv))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
