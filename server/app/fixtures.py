"""The sports calendar: games from TheSportsDB, and which of the hub's games they are.

Off until SPORTSDB_KEY is set. Every few hours the main server fetches each day the sports
hub covers (one request a day of games, every sport together) into the fixtures table; the
backup gets them with its copy of the database.

[match] then pairs the hub's games (app/sports.py) with fixtures by their two sides, their
sport and when they start. A wrong pairing is worse than none, so anything unsure is left
alone. `python -m app.fixtures_cli` reports how many games have one.

The sports screens (web player and TV app) use the pairs ([for_web]): the calendar's team names, badges
(badges.py) and live scores (scores.py).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import badges, sports
from .config import get_settings
from .db import session_scope
from .models import Fixture

log = logging.getLogger("housetuner.fixtures")

API = "https://www.thesportsdb.com/api/v1/json"
EVERY_S = 3 * 3600
RETRY_S = 15 * 60
FIRST_AFTER_S = 60
BACK_S = 24 * 3600  # games already played, which the guide may be repeating
KEEP_S = 3 * 86_400
DAY_LIMIT = 1500  # the most games the paid key gives for a day

# When it last fetched, and what happened.
status: dict = {"fetched_at": None, "error": ""}


class FetchError(Exception):
    """In words that are safe to log: the key is part of the address, so httpx's own
    messages, which give the address, never are."""


def key() -> str:
    return get_settings().sportsdb_key.strip()


# ---- fetching --------------------------------------------------------------------------


def days(now: int) -> list[str]:
    """The UTC dates the hub's games can fall on."""
    day = datetime.fromtimestamp(now - BACK_S, timezone.utc).date()
    last = datetime.fromtimestamp(now + sports.AHEAD_S, timezone.utc).date()
    out = []
    while day <= last:
        out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def _start(e: dict) -> int | None:
    """When it starts. Their times are UTC, with or without saying so."""
    raw = e.get("strTimestamp") or (f"{e.get('dateEvent')}T{e['strTime']}" if e.get("strTime") else "")
    try:
        t = datetime.fromisoformat(str(raw).strip())
    except ValueError:
        return None
    return int((t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp())


def _text(e: dict, k: str, most: int = 200) -> str:
    return " ".join(str(e.get(k) or "").split())[:most]


def parse(body: object, day: str) -> list[dict]:
    """A day's answer as rows for the table. Races and others without two sides are left
    out, and so is a game without a time."""
    events = body.get("events") if isinstance(body, dict) else None
    if events is None and isinstance(body, dict) and "events" in body:
        return []
    if not isinstance(events, list):
        raise FetchError("the answer wasn't a list of games")
    rows: dict[str, dict] = {}
    for e in events:
        if not isinstance(e, dict):
            continue
        start = _start(e)
        eid, home, away = _text(e, "idEvent", 20), _text(e, "strHomeTeam"), _text(e, "strAwayTeam")
        if not eid or not home or not away or start is None:
            continue
        rows[eid] = dict(
            id=eid, day=day, start=start, sport=_text(e, "strSport", 60),
            league_id=_text(e, "idLeague", 20), league=_text(e, "strLeague"),
            home_id=_text(e, "idHomeTeam", 20), home=home, away_id=_text(e, "idAwayTeam", 20), away=away,
            postponed=_text(e, "strPostponed").lower() == "yes",
            home_badge=_text(e, "strHomeTeamBadge", 300), away_badge=_text(e, "strAwayTeamBadge", 300))
    return list(rows.values())


async def _fetch_day(client: httpx.AsyncClient, day: str) -> list[dict]:
    try:
        r = await client.get(f"{API}/{key()}/eventsday.php", params={"d": day})
    except httpx.HTTPError as e:
        raise FetchError(f"no answer ({type(e).__name__})") from None
    if r.status_code in (400, 401, 403):
        raise FetchError(f"the key was refused (HTTP {r.status_code}): check SPORTSDB_KEY")
    if r.status_code == 429:
        raise FetchError("too many requests for now")
    if r.status_code != 200:
        raise FetchError(f"HTTP {r.status_code}")
    try:
        body = r.json()
    except ValueError:
        raise FetchError("the answer wasn't JSON") from None
    if isinstance(body, dict) and len(body.get("events") or []) >= DAY_LIMIT:
        log.warning("Sports calendar: %s has more games than one answer holds; some are missing", day)
    return parse(body, day)


def save(s: Session, day: str, rows: list[dict]) -> None:
    """Replace a day's games. A game that moved to another day moves with it. An empty day
    changes nothing: with every sport in the world on it, it's their mistake."""
    if not rows:
        return
    s.execute(delete(Fixture).where(Fixture.day == day))
    ids = [r["id"] for r in rows]
    for i in range(0, len(ids), 500):
        s.execute(delete(Fixture).where(Fixture.id.in_(ids[i: i + 500])))
    s.execute(Fixture.__table__.insert(), rows)


async def refresh(client: httpx.AsyncClient | None = None, now: int | None = None) -> int:
    """Fetch every day once. Returns how many games are stored. Days that fail keep what they
    had; the first failure is raised once the others are done."""
    if not key():
        return 0
    now = int(time.time()) if now is None else now
    own = client is None
    client = client or httpx.AsyncClient(timeout=30)
    failed: FetchError | None = None
    try:
        for day in days(now):
            try:
                rows = await _fetch_day(client, day)
            except FetchError as e:
                failed = failed or e
                continue
            with session_scope() as s:
                save(s, day, rows)
    finally:
        if own:
            await client.aclose()
    with session_scope() as s:
        s.execute(delete(Fixture).where(Fixture.start < now - KEEP_S))
        n = s.scalar(select(func.count()).select_from(Fixture)) or 0
    if failed:
        raise failed
    return n


async def run() -> None:
    await asyncio.sleep(FIRST_AFTER_S)
    while True:
        wait = EVERY_S
        try:
            n = await refresh()
            status.update(fetched_at=time.time(), error="")
            log.info("Sports calendar: %d games", n)
            await asyncio.to_thread(_ask_for_badges)
        except FetchError as e:
            status["error"] = str(e)
            log.warning("Couldn't fetch the sports calendar: %s", e)
            wait = RETRY_S
        except Exception as e:  # noqa: BLE001 - keep trying later; no message, it may hold the key
            status["error"] = type(e).__name__
            log.warning("Couldn't fetch the sports calendar (%s)", type(e).__name__)
            wait = RETRY_S
        await asyncio.sleep(wait)


# ---- matching --------------------------------------------------------------------------

# The hub's sports (sports.LEAGUES) by TheSportsDB's names.
_SPORTS = {
    "Football": "American Football", "Basketball": "Basketball", "Hockey": "Ice Hockey", "Baseball": "Baseball",
    "Soccer": "Soccer", "Rugby": "Rugby", "Aussie rules": "Australian Football", "Cricket": "Cricket",
    "Tennis": "Tennis", "Golf": "Golf", "Fighting": "Fighting", "Motor racing": "Motorsport",
    "Darts": "Darts", "Snooker": "Snooker",
}
# A guide's programme starts up to this long before the game does (the build-up), or a little
# after it (a rounded time, or coverage that begins late).
BUILD_UP_S = 90 * 60
LATE_S = 45 * 60

# Leagues whose city names other leagues use too: "Washington v Arizona" is a different game
# in the NFL and in college football.
_ONE_LEAGUE = {"nfl", "cfl", "nba", "wnba", "nhl"}
_COLLEGE = {"ncaaf", "ncaab", "ncaaw"}
_WOMEN = re.compile(r"\bwom[ae]n.?s?\b|\bW\.?F\.?C\b|\bladies\b|\bfemen\w*|\bfemin\w*|\bfrauen\b|\bN?WSL\b|"
                    r"\bWNBA\b|\bNCAAW\b|\bPWHL\b|\(W\)|\sW$", re.I)
_WOMENS_LEAGUES = {"wnba", "ncaaw", "womens-soccer"}
_YOUTH = re.compile(r"\bU-?(1[5-9]|2[0-3])\b|\bunder-?(1[5-9]|2[0-3])s?\b|\byouth\b|\bjunior", re.I)

# What makes a longer name another team, not the same one in full: "Arizona" isn't "Arizona
# State", and "Michigan" isn't "Western Michigan".
_OTHER_AFTER = {"state", "tech", "southern", "northern", "eastern", "western", "central", "international",
                "atlantic", "gulf", "am", "a", "m"}
_OTHER_BEFORE = {"north", "south", "east", "west", "northern", "southern", "eastern", "western", "central"}
# Short names guides use that aren't the start or end of the full one.
_SOCCER_NAMES = {
    "man city": "Manchester City", "man utd": "Manchester United", "man united": "Manchester United",
    "spurs": "Tottenham Hotspur", "wolves": "Wolverhampton Wanderers", "psg": "Paris Saint-Germain",
}

# In every other sport: a place's short form at the start of a name...
_PLACES = {"la": ["los", "angeles"], "ny": ["new", "york"], "nj": ["new", "jersey"], "jax": ["jacksonville"],
           "n": ["north"], "s": ["south"], "e": ["east"]}
# ...and whole names.
_OTHER_NAMES = {"csu northridge": "Cal State Northridge", "csu bakersfield": "Cal State Bakersfield",
                "csu fullerton": "Cal State Fullerton", "texas san antonio": "UTSA"}
_CLUB = {"wfc", "kk", "and"}  # "KK Cibona" is Cibona; "Brighton and Hove Albion" is written with "&" too

# A cup, not a league. Two clubs can meet in both within days, so a repeat has to be the same kind.
_CUP = re.compile(r"\b(super ?)?(cup|copa|coppa|coupe|pokal|ta[cç]a|shield|trophy|libertadores|sudamericana)\b|"
                  r"champions league|europa league|conference league", re.I)
_CUP_SPORTS = {"Soccer", "Rugby"}


@dataclass
class Match:
    """The fixture a hub game is. [repeat]: every showing found starts after it was played.
    [others]: more games between the same two sides that the hub lists as one (a series)."""
    fixture: Fixture
    repeat: bool = False
    others: list[Fixture] = field(default_factory=list)
    # The fixture each live showing is of, by its start and stop. Repeats aren't here.
    live: dict[tuple[int, int], Fixture] = field(default_factory=dict)


@dataclass
class Result:
    matched: dict[str, Match] = field(default_factory=dict)  # by the hub's game id
    # Why the rest weren't, by game id: "no sides", "no fixture", "wrong time" or "unsure".
    missed: dict[str, str] = field(default_factory=dict)


def _words(team: str, sport: str) -> list[str]:
    team = re.sub(r"['\u2018\u2019\u02bb`]", "", team)  # "St. John's" and "St Johns"
    team = re.sub(r"\b([A-Z])\.([A-Z])\.", r"\1\2 ", team)  # "L.A. Clippers"
    words = sports._word_list(team)
    if sport != "Soccer" and len(words) > 1:
        words = _PLACES.get(words[0], words[:1]) + words[1:]
    if full := (_SOCCER_NAMES if sport == "Soccer" else _OTHER_NAMES).get(" ".join(words)):
        words = sports._word_list(full)
    words = words[:1] + ["state" if w == "st" else w for w in words[1:]]  # "Michigan St", not "St. Louis"
    return [w for w in words if w not in _CLUB] or words


def _side(a: list[str], b: list[str]) -> int:
    """Are these the same team? 2: the same words. 1: one is the start or end of the other
    ("Steelers"). 0: no."""
    if not a or not b:
        return 0
    if set(a) == set(b):
        return 2
    short, long = (a, b) if len(a) < len(b) else (b, a)
    n = len(short)
    if n == len(long) or set(short) <= sports._VAGUE:
        return 0
    if long[:n] == short:
        return 0 if long[n] in _OTHER_AFTER else 1
    if long[-n:] == short:
        return 0 if long[-n - 1] in _OTHER_BEFORE else 1
    return 0


@dataclass
class _Entry:
    fixture: Fixture
    home: list[str]
    away: list[str]
    women: bool
    youth: bool
    league: str  # the hub's id, when it's one of _ONE_LEAGUE


def _entry(f: Fixture) -> _Entry:
    league = sports.league_of(f.league)
    text = (f.league, f.home, f.away)
    return _Entry(f, _words(f.home, f.sport), _words(f.away, f.sport), any(_WOMEN.search(t) for t in text),
                  any(_YOUTH.search(t) for t in text), league[0] if league and league[0] in _ONE_LEAGUE else "")


def _sides(e: _Entry, a: list[str], b: list[str]) -> int:
    """How well both sides fit, either way round: 4 when both are exact, 0 when they don't."""
    best = 0
    for x, y in ((_side(a, e.home), _side(b, e.away)), (_side(a, e.away), _side(b, e.home))):
        if x and y:
            best = max(best, x + y)
    return best


def _on_time(airing: dict, f: Fixture) -> bool:
    return airing["start"] - LATE_S <= f.start <= airing["start"] + BUILD_UP_S and f.start < airing["stop"]


def _other_competition(g: dict, f: Fixture) -> bool:
    """Does the guide say a cup when [f] is a league game, or the other way round?"""
    if f.sport not in _CUP_SPORTS:
        return False
    said = [g["heading"], *(a["title"] for a in g["airings"])]
    if any(_CUP.search(t) for t in said):
        return not _CUP.search(f.league)
    named = sports.league_of(*said)
    return bool(_CUP.search(f.league) and named and named[0] not in ("soccer", "rugby", "other"))


def _nearest(airing: dict, found: list[tuple[int, _Entry]]) -> _Entry | None:
    """The one of [found] this airing shows, or None when two different games fit as well."""
    if not found:
        return None
    top = max(fit for fit, _ in found)
    best = sorted((e for fit, e in found if fit == top), key=lambda e: abs(e.fixture.start - airing["start"]))
    if len(best) > 1:
        x, y = best[0], best[1]
        same = {frozenset(x.home), frozenset(x.away)} == {frozenset(y.home), frozenset(y.away)}
        closer = abs(x.fixture.start - airing["start"]) < abs(y.fixture.start - airing["start"])
        if not (same and closer):  # a doubleheader is told apart by the time; anything else can't be
            return None
    return best[0]


def match(games: list[dict], fixtures: list[Fixture]) -> Result:
    """Pair the hub's games (sports.build's "games") with [fixtures]."""
    by_word: dict[str, list[_Entry]] = {}
    for f in fixtures:
        e = _entry(f)
        for w in {*e.home, *e.away}:
            by_word.setdefault(w, []).append(e)

    out = Result()
    for g in games:
        gid, teams, sport = g["id"], g["teams"], g["sport"]
        if len(teams) != 2:
            out.missed[gid] = "no sides"
            continue
        said = [g["title"], g["heading"], *teams, *(a["title"] for a in g["airings"])]
        women = g["league"] in _WOMENS_LEAGUES or any(_WOMEN.search(t) for t in said)
        youth = any(_YOUTH.search(t) for t in said)
        want = _SPORTS.get(sport, "")
        a, b = _words(teams[0], want), _words(teams[1], want)
        near = {id(e): e for w in a for e in by_word.get(w, ())}
        found: list[tuple[int, _Entry]] = []
        for e in near.values():
            if e.women != women or e.youth != youth or (want and e.fixture.sport != want):
                continue
            if g["league"] in _ONE_LEAGUE and e.league != g["league"]:
                continue
            if g["league"] in _COLLEGE and e.league:
                continue
            fit = _sides(e, a, b)
            # With no sport to go by, only the full names of both will do.
            if fit >= (2 if want else 4):
                found.append((fit, e))
        if not found:
            out.missed[gid] = "no fixture"
            continue

        picked: list[Fixture] = []
        live: dict[tuple[int, int], Fixture] = {}
        unsure = False
        for airing in g["airings"]:
            now = [(fit, e) for fit, e in found if _on_time(airing, e.fixture)]
            hit = _nearest(airing, now)
            if hit is None:
                unsure = unsure or bool(now)
                continue
            live[airing["start"], airing["stop"]] = hit.fixture
            if hit.fixture not in picked:
                picked.append(hit.fixture)
        if picked:
            out.matched[gid] = Match(picked[0], others=picked[1:], live=live)
            continue
        if unsure:
            out.missed[gid] = "unsure"
            continue
        # Shown only after it was played. Not cricket: a match goes on for days, so a later
        # programme may be the next day's play.
        first = min(x["start"] for x in g["airings"])
        before = [] if sport == "Cricket" else [
            e for _, e in found if e.fixture.start < first and not _other_competition(g, e.fixture)]
        if len(before) == 1:
            out.matched[gid] = Match(before[0].fixture, repeat=True)
        else:
            out.missed[gid] = "unsure" if before else "wrong time"
    return out


def load(s: Session) -> list[Fixture]:
    return list(s.scalars(select(Fixture).order_by(Fixture.start, Fixture.id)))


# ---- for the sports screens ----------------------------------------------------------------


def _other_way(f: Fixture, a: list[str], b: list[str]) -> bool:
    """Does the hub name the away side first ("Bruins at Hurricanes")?"""
    home, away = _words(f.home, f.sport), _words(f.away, f.sport)
    fit = [x + y if x and y else 0 for x, y in ((_side(a, home), _side(b, away)), (_side(a, away), _side(b, home)))]
    return fit[1] > fit[0]


def for_web(data: dict, stored: list[Fixture], hidden: set[str] = frozenset()) -> tuple[dict, dict]:
    """The hub's list (sports.for_owner) with what the calendar adds to the games it has:

    - "sides": each team's full name and badge (a file name, or ""), in the guide's order;
    - its league, for a game under "Other sports";
    - on a live showing, "event" (the fixture, for its score) and "away_first".

    Also gives when each event's live showings are on, for scores.note. [data] isn't changed."""
    found = match(data["games"], stored).matched
    if not found:
        return data, {}
    games, windows = [], {}
    for g in data["games"]:
        m = found.get(g["id"])
        if m is None:
            games.append(g)
            continue
        f = m.fixture
        want = _SPORTS.get(g["sport"], "")
        a, b = _words(g["teams"][0], want), _words(g["teams"][1], want)
        sides = [{"name": f.home, "badge": badges.get(f.home_id or "", f.home_badge or "")},
                 {"name": f.away, "badge": badges.get(f.away_id or "", f.away_badge or "")}]
        if _other_way(f, a, b):
            sides.reverse()
        airings = []
        for x in g["airings"]:
            if event := m.live.get((x["start"], x["stop"])):
                x = {**x, "event": event.id, "away_first": _other_way(event, a, b)}
                start, stop = windows.get(event.id, (x["start"], x["stop"]))
                windows[event.id] = (min(start, x["start"]), max(stop, x["stop"]))
            airings.append(x)
        g = {**g, "sides": sides, "airings": airings}
        if g["league"] == "other" and f.league:
            known = sports.league_of(f.league)
            if known and known[0] != "other":
                if known[0] in hidden and not g.get("mine"):
                    continue
                g.update(league=known[0], league_name=known[1], sport=known[2])
            else:
                g["league_name"] = f.league
        games.append(g)
    counts: dict[str, int] = {}
    for g in games:
        counts[g["league"]] = counts.get(g["league"], 0) + 1
    leagues = [{"id": lid, "name": name, "count": counts[lid]} for lid, name in sports.league_choices() if lid in counts]
    return {**data, "games": games, "leagues": leagues}, windows


def _ask_for_badges() -> None:
    """Have the household's badges fetched before anybody opens the screen."""
    try:
        with session_scope() as s:
            for_web(sports.games(s), load(s))
    except Exception:  # noqa: BLE001 - only pictures
        log.exception("Looking for team badges failed")
