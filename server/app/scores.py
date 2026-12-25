"""Live scores for the sports screens (web player and TV app), from TheSportsDB's live feed.

One request covers every sport. It's made at most every two minutes, and only while a
browser or TV showing scores has asked lately and a game matched to the calendar (fixtures.py) is
on. Scores run a minute or two behind. One the feed has stopped updating is dropped, so a
game that's over doesn't look live, and so is anything whose state isn't understood.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone

import httpx

from sqlalchemy.orm import Session

from . import fixtures, sports, standby

log = logging.getLogger("housetuner.scores")

URL = "https://www.thesportsdb.com/api/v2/json/livescore/all"
TICK_S = 3
EVERY_S = 120
WANTED_S = 180  # browsers ask every minute
STALE_S = 10 * 60

_wanted_at = 0.0
_tried_at = 0.0
_failing = False
_on: dict[str, tuple[int, int]] = {}  # fixture id -> when its live showings start and stop
_scores: dict[str, dict] = {}  # fixture id -> home, away, label, updated

_LABELS = {
    "HT": "Half-time", "BT": "Break", "OT": "Overtime", "ET": "Extra time", "PT": "Penalties", "P": "Penalties",
    "1H": "1st half", "2H": "2nd half", "LIVE": "",
    "FT": "Final", "AOT": "Final", "AET": "Final", "AP": "Final", "PEN": "Final",
}


def available() -> bool:
    return bool(fixtures.key()) and not standby.is_standby()


def label_of(status: str) -> str | None:
    """The feed's state in words, or None for one without a score to show (not started,
    postponed, abandoned) or that isn't known."""
    s = status.strip().upper()
    if s in _LABELS:
        return _LABELS[s]
    if m := re.fullmatch(r"Q([1-4])", s):
        return f"Quarter {m[1]}"
    if m := re.fullmatch(r"P([1-3])", s):
        return f"Period {m[1]}"
    if m := re.fullmatch(r"IN(\d{1,2})", s):
        return f"Inning {m[1]}"
    return None


def _number(v: object) -> int | None:
    t = str(v if v is not None else "").strip()
    return int(t) if re.fullmatch(r"\d{1,3}", t) else None


def parse(body: object) -> dict[str, dict]:
    rows = body.get("livescore") if isinstance(body, dict) else None
    if rows is None and isinstance(body, dict) and "livescore" in body:
        return {}
    if not isinstance(rows, list):
        raise fixtures.FetchError("the answer wasn't a list of scores")
    out: dict[str, dict] = {}
    for x in rows:
        if not isinstance(x, dict):
            continue
        home, away = _number(x.get("intHomeScore")), _number(x.get("intAwayScore"))
        label = label_of(str(x.get("strStatus") or ""))
        try:
            t = datetime.fromisoformat(str(x.get("updated") or ""))
        except ValueError:
            continue
        if home is None or away is None or label is None or not x.get("idEvent"):
            continue
        updated = (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()
        out[str(x["idEvent"])] = {"home": home, "away": away, "label": label, "updated": updated}
    return out


def note(windows: dict[str, tuple[int, int]], now: float | None = None) -> None:
    """The live showings in a list just given to a browser: when their scores are worth having."""
    now = time.time() if now is None else now
    for fid in [f for f, (_, stop) in list(_on.items()) if stop <= now]:  # list: other threads add to it
        _on.pop(fid, None)
    for fid, (start, stop) in windows.items():
        a, b = _on.get(fid, (start, stop))
        _on[fid] = (min(a, start), max(b, stop))


def with_calendar(s: Session, data: dict) -> dict:
    """The hub's list (sports.for_owner) with the calendar's team names, badges and leagues
    when there is one, and "scores": this server can give live scores."""
    if not available():
        return data
    try:
        out, windows = fixtures.for_web(data, fixtures.load(s), sports.hidden_leagues(s))
        note(windows)
        return {**out, "scores": True}
    except Exception:  # noqa: BLE001 - extras: the list works without them
        log.exception("Adding the sports calendar to the games failed")
        return data


def _now_on(now: float) -> set[str]:
    return {fid for fid, (start, stop) in list(_on.items()) if start <= now < stop}


def current(now: float | None = None) -> dict:
    """For a browser or TV with scores on. Asking keeps them coming. "waiting": the first ones are
    on their way."""
    global _wanted_at
    if not available():
        return {"scores": {}, "waiting": False}
    now = time.time() if now is None else now
    _wanted_at = now
    on = _now_on(now)
    return {"scores": {fid: {k: x[k] for k in ("home", "away", "label")}
                       for fid, x in _scores.items() if fid in on and now - x["updated"] < STALE_S},
            "waiting": bool(on) and now - _tried_at >= EVERY_S}


async def tick(client: httpx.AsyncClient, now: float | None = None) -> bool:
    """Fetch the scores if it's time to. Says whether it asked."""
    global _tried_at, _scores, _failing
    now = time.time() if now is None else now
    if not available() or now - _wanted_at > WANTED_S or now - _tried_at < EVERY_S or not _now_on(now):
        return False
    _tried_at = now
    # The key goes in a header, but errors are still told by type only, like the calendar's.
    try:
        r = await client.get(URL, headers={"X-API-KEY": fixtures.key()})
        if r.status_code != 200:
            raise fixtures.FetchError(f"HTTP {r.status_code}")
        _scores = parse(r.json())
        _failing = False
    except Exception as e:  # noqa: BLE001 - the last scores stay until they're too old
        if not _failing:
            log.warning("Couldn't fetch live scores: %s", e if isinstance(e, fixtures.FetchError) else type(e).__name__)
        _failing = True
    return True


async def run() -> None:
    async with httpx.AsyncClient(timeout=15) as client:
        while True:
            await asyncio.sleep(TICK_S)
            await tick(client)


def forget() -> None:
    global _wanted_at, _tried_at, _scores, _failing
    _wanted_at = _tried_at = 0.0
    _scores, _failing = {}, False
    _on.clear()
