"""The sports hub: games on now and over the next two days, found in the guide and in the
names of channels that carry one game at a time.

Nothing here is set by hand. A programme is a game when its title reads like a matchup
("Bruins at Hurricanes", "Arsenal v Spurs") and something says it's sport: the guide's
category, a league in the title, or the channel's category. Replays, highlights and talk
shows are left out. Channels made for a single event ("NFL 12: Falcons vs Browns (12.13
1:00 PM ET)") carry the time in their name; those count when the guide has nothing for them.

The same game on several channels (or providers) becomes one entry listing each channel.
The channels themselves stay separate: this only groups them for the hub.

Building the list reads every visible channel and two days of every guide, so it's kept
for a few minutes and rebuilt when a guide is refreshed.
"""
from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import get_setting
from .epg import store
from .lineup import all_channels_stmt, source_ids_for, visible_channels_stmt
from .models import FavGroup, FavGroupChannel, FavTeam, Source, SourceCategory, SourceChannel
from .streams import health

log = logging.getLogger(__name__)

AHEAD_S = 48 * 3600
EVENT_LENGTH_S = 3 * 3600  # a channel name gives the start only
CACHE_S = 900
MAX_GAMES = 1500
MAX_AIRINGS = 12  # per game; "more" says how many were left out
# Times in channel names without a zone are US Eastern: that's how providers write them.

# (id, name, sport, pattern). The first that matches wins, so specific ones come first.
LEAGUES: list[tuple[str, str, str, str]] = [
    ("nfl", "NFL", "Football", r"\bNFL\b"),
    ("ncaaf", "College football", "Football", r"\bNCAAF\b|college football"),
    ("cfl", "CFL", "Football", r"\bCFL\b"),
    ("wnba", "WNBA", "Basketball", r"\bWNBA\b"),
    ("nba", "NBA", "Basketball", r"\bNBA\b"),
    ("ncaaw", "Women's college basketball", "Basketball",
     r"\bNCAAW\b|NCAA women.?s basketball|women.?s college basketball"),
    ("ncaab", "College basketball", "Basketball", r"\bNCAAB\b|\bNCAAM\b|NCAA men.?s basketball|college basketball"),
    ("bcl", "Basketball Champions League", "Basketball", r"basketball champions league"),
    ("nhl", "NHL", "Hockey", r"\bNHL\b"),
    ("hockey", "Hockey", "Hockey", r"\bhockey\b|\b(AHL|OHL|WHL|QMJHL|PWHL|KHL)\b"),
    ("mlb", "MLB", "Baseball", r"\bMLB\b|\bbaseball\b"),
    ("epl", "Premier League", "Soccer", r"premier league|\bEPL\b|\bPL \d"),
    ("ucl", "Champions League", "Soccer", r"\bUCL\b|(?<!CAF )(?<!basketball )champions league"),
    ("uel", "Europa League", "Soccer", r"europa (conference )?league|conference league"),
    ("laliga", "La Liga", "Soccer", r"\bla ?liga\b"),
    ("seriea", "Serie A", "Soccer", r"\bserie a\b"),
    ("bundesliga", "Bundesliga", "Soccer", r"bundesliga"),
    ("ligue1", "Ligue 1", "Soccer", r"\bligue 1\b"),
    ("mls", "MLS", "Soccer", r"\bMLS\b"),
    ("womens-soccer", "Women's soccer", "Soccer", r"\bN?WSL\b|women.?s super league|frauen"),
    ("english-cups", "FA Cup & EFL", "Soccer", r"\bFA cup\b|\bEFL\b|carabao"),
    ("soccer", "Soccer", "Soccer",
     r"soccer|futbol|fútbol|\bcopa\b|\bfifa\b|\buefa\b|superliga|eredivisie|liga portugal|liga mx|"
     r"scottish premiership|a-league|\bfootball club\b|ligue 2|coppa italia|copa del rey|\bCAF\b|league (one|two)|league cup|"
     r"sky bet|fanatiz"),
    ("rugby", "Rugby", "Rugby", r"rugby|champions cup|six nations|\bURC\b|\bNRL\b|top 14|\bSVNS\b|sevens"),
    ("afl", "AFL", "Aussie rules", r"\bAFL\b|footy"),
    ("cricket", "Cricket", "Cricket", r"cricket|\bODI\b|\bT20|big bash|\bIPL\b|\b\d(st|nd|rd|th) test\b"),
    ("tennis", "Tennis", "Tennis", r"tennis|\bATP\b|\bWTA\b|(?<!AFC )wimbledon|roland.garros|australian open|davis cup"),
    ("golf", "Golf", "Golf", r"\bgolf\b|\bPGA\b|\bLPGA\b|ryder cup"),
    ("mma", "UFC & MMA", "Fighting", r"\bUFC\b|\bMMA\b|\bPFL\b|bellator"),
    ("boxing", "Boxing", "Fighting", r"boxing"),
    ("f1", "Formula 1", "Motor racing", r"formula (1|one)\b|\bF1\b"),
    ("motor", "Motor racing", "Motor racing", r"nascar|indycar|motogp|grand prix|\bWRC\b|formula e\b"),
    ("darts", "Darts", "Darts", r"\bdarts\b"),
    ("snooker", "Snooker", "Snooker", r"snooker"),
]
_LEAGUES = [(lid, name, sport, re.compile(p, re.I)) for lid, name, sport, p in LEAGUES]
OTHER = ("other", "Other sports", "")
_BY_ID = {lid: (lid, name, sport) for lid, name, sport, _ in LEAGUES} | {"other": OTHER}
# Names that hold another league's ("Canadian Premier League", "Volleyball Champions
# League"): looked for before LEAGUES.
_ALIKE = [(re.compile(p, re.I), _BY_ID[lid]) for lid, p in (
    ("other", r"volleyball|netball|handball|table tennis|softball|\bbowls\b|bundesliga basketball|"
              r"(minor league|high school|college|women.?s pro) baseball"),
    ("rugby", r"rugby league|\bRFL\b"),
    ("cricket", r"(indian|pakistan|caribbean|lanka|bangladesh|nepal) premier league"),
    ("womens-soccer", r"women.?s champions league"),
    ("soccer", r"(canadian|scottish|welsh|irish|russian|ukrainian|egyptian|ghana|south african|saudi) premier league|"
               r"\b(under.?|U-?)(1\d|2[0-3])s? premier league|premier league (2\b|U-?\d\d|cup)"),
)]
NHL = ("nhl", "NHL", "Hockey")

# A guide category or channel category that means sport.
_SPORTY = re.compile(
    r"sport|football|soccer|basketball|hockey|baseball|rugby|cricket|tennis|golf|boxing|wrestling|"
    r"\bmma\b|\bufc\b|racing|motor|darts|snooker|athletics|\bespn|\btsn\b|dazn|fanatiz|bein|"
    r"\bnfl\b|\bnba\b|\bnhl\b|\bmlb\b|ncaa|fubo|\bflo|willow|\bsec\b|big ten|\bacc\b", re.I)
# Not a game being played: replays, highlights, shows about games.
_NOT_A_GAME = re.compile(
    r"highlights?|classics?|all-time|\breview\b|rewind|replay|recap|preview|pre-?game|post-?game|tailgate|"
    r"game ?day|countdown|^ended\b|^upcoming\b|next game|\bHLS?\b|features|on this day|games of the year|\ben 60\b|throwback|from the vault|best of\b|destaques|resumen|resumo|in an hour|no games?\b|no fixtures|no events?\b|encore|condensed|"
    r"\b\d+ in \d+\b|magazine|\bshow\b|\btalk\b|tonight|insider|press conference|\bdraft\b|"
    r"\bretro\b|\barchive\b|\bgreatest\b|\bflashback\b|\btimeless\b|yule log|\b(darts|cricket) gold\b|cricket shorts|"
    r"wonderful world of|golf fix|official film|championship points|\btop (?!14\b)\d+\b|\b\d+ years of\b|\bwrap\b|"
    r"\bmini( ?match\b| ?[-:–])|\bin 60\b|\bS\d+ ?E\d+\b|"
    r"reloaded|stories|documentary|\bin 30\b|(^|: )(19|20)\d\d: ", re.I)
# A sport event that isn't one side against another (a race, a tournament round, a card).
_EVENT = re.compile(
    r"grand prix|\brace\b|qualifying|\bround \d|\bfinal\b|semi-?final|quarter-?final|\b[QS]F\d?\b|"
    r"championship|fight night|prelims|main card|invitational|\bclassic\b|\bday \d\b", re.I)

_MARKS = re.compile(r"[ᴸᶦᵛᵉᴺʷ]+")  # "ᴸᶦᵛᵉ" and "ᴺᵉʷ", as some guides add to titles
_LIVE_MARK = "ᴸᶦᵛᵉ"
_SEP = re.compile(r"\s+(?:(?i:vs\.?|v)|@|at)\s+")
_HEAD_SPLIT = re.compile(r"\s+[-–—|]\s*|\s*:\s+")
_TAIL_SPLIT = re.compile(r"\s+[-–—|•]\s+|:\s|\s\(|,\s|\s+\d{1,2}-\d{1,2}$")

# The language a game is told in, stuck on the first team: "En Español-San Antonio Spurs".
_LANGUAGE = re.compile(r"^(?:en|in) (?:espa[nñ]ol|spanish|fran[cç]ais|french)\b[\s\-–—:|]*", re.I)


@dataclass
class Matchup:
    heading: str  # what comes before: "NHL Hockey", "NFL : Week 14"
    label: str  # "Bruins at Hurricanes"
    teams: tuple[str, ...]  # empty for "A vs B • C vs D" (several games on one channel)


def _clean(text: str) -> str:
    # Some guides leave "&" as it's written in JSON: "Brighton \\u0026 Hove Albion".
    return " ".join(_MARKS.sub(" ", text.replace("\\u0026", "&")).split())


def matchup(text: str, at_ok: bool = True) -> Matchup | None:
    """The two sides of "A v B" in [text], with what comes before it. "at" is only a
    separator when [at_ok] ("News at 10" is not a game)."""
    text = _clean(text)
    for m in _SEP.finditer(text):
        word = m.group(0).strip().lower()
        if word == "at" and not at_ok:
            continue
        before, after = text[: m.start()], text[m.end():]
        parts = _HEAD_SPLIT.split(before)
        a = _LANGUAGE.sub("", parts[-1].strip())
        heading = before[: len(before) - len(parts[-1])].strip(" -–—|:")
        if "•" in after:  # several games: label is the lot
            label = (a + text[m.start(): m.end()] + after).strip()
            return Matchup(heading, label, ())
        b = _TAIL_SPLIT.split(after, maxsplit=1)[0].strip()
        # "#7 LSU", "Jaguars (MNF)" and "Sri Lanka G1" (game 1 of a series): just the team.
        a, b = (" ".join(re.sub(r"^#\d+\s+|\([^)]*\)|\s(?:G|Gm|Game)\s?\d+$", " ", x).split()) for x in (a, b))
        if not (_team_ok(a) and _team_ok(b)):
            continue
        sep = "at" if word in ("at", "@") else "v"
        return Matchup(heading, f"{a} {sep} {b}", (a, b))
    return None


def _team_ok(t: str) -> bool:
    return (2 <= len(t) <= 45 and len(t.split()) <= 6 and not t[0].isdigit() and not t[0].islower()
            and not re.search(r"\d:\d\d|\d\s*[ap]m\b|\bthe world\b|^tb[ad]$", t, re.I))


def league_of(*texts: str) -> tuple[str, str, str] | None:
    for pat, league in _ALIKE:
        if any(t and pat.search(t) for t in texts):
            return league
    for lid, name, sport, pat in _LEAGUES:
        if any(t and pat.search(t) for t in texts):
            return lid, name, sport
    return None


# Guides often list an NHL game as plain "Hockey" ("Hockey: Blues vs Panthers"), so its teams
# say it's the NHL. (places, name): update when a team moves or joins.
_NHL_TEAMS = [
    (("Anaheim",), "Ducks"), (("Boston",), "Bruins"), (("Buffalo",), "Sabres"), (("Calgary",), "Flames"),
    (("Carolina",), "Hurricanes"), (("Chicago",), "Blackhawks"), (("Colorado",), "Avalanche"),
    (("Columbus",), "Blue Jackets"), (("Dallas",), "Stars"), (("Detroit",), "Red Wings"),
    (("Edmonton",), "Oilers"), (("Florida",), "Panthers"), (("Los Angeles", "LA", "L.A."), "Kings"),
    (("Minnesota",), "Wild"), (("Montreal",), "Canadiens"), (("Nashville",), "Predators"),
    (("New Jersey", "NJ"), "Devils"), (("New York", "NY", "N.Y."), "Islanders"),
    (("New York", "NY", "N.Y."), "Rangers"), (("Ottawa",), "Senators"), (("Philadelphia",), "Flyers"),
    (("Pittsburgh",), "Penguins"), (("San Jose",), "Sharks"), (("Seattle",), "Kraken"),
    (("St. Louis", "Saint Louis"), "Blues"), (("Tampa Bay",), "Lightning"), (("Toronto",), "Maple Leafs"),
    (("Utah",), "Mammoth"), (("Vancouver",), "Canucks"), (("Vegas",), "Golden Knights"),
    (("Washington",), "Capitals"), (("Winnipeg",), "Jets"),
]
# Other hockey, where a team can share an NHL team's name (the AHL's Senators and Canucks).
_NOT_NHL = re.compile(r"\b(AHL|ECHL|OHL|WHL|QMJHL|PWHL|KHL|NCAA\w*)\b|college|women|junior", re.I)


def nhl_teams(teams: tuple[str, ...], hockey: bool, *texts: str) -> tuple[str, str] | None:
    """Both sides' full names, if they're NHL teams. A name alone ("Kings", "Panthers") only
    counts when [texts] already say it's [hockey]; otherwise both need their city too."""
    if len(teams) != 2 or any(t and _NOT_NHL.search(t) for t in texts):
        return None
    known = _NHL_FULL | _NHL_SHORT if hockey else _NHL_FULL
    a, b = (known.get(" ".join(_word_list(t))) for t in teams)
    return (a, b) if a and b and a != b else None


_CODE = re.compile(r"^(.*?\d\)?)\s*[:|](\s|$)")


def _lasting_name(name: str) -> str:
    """A channel's name without the event in it: "ESPN+ B 248: 14:00 NFL Network ..." is
    only "ESPN+ B 248". Those names often still give yesterday's event, so they don't say
    what league the guide's programme is."""
    m = _CODE.match(name)
    return m[1] if m else name


# ---- old games -----------------------------------------------------------------------
# Channels fill the day with games from other years. Only what the guide itself says gives
# them away, and a programme marked live is never one of them.

# Seasons by the year they start in: "2016/17", "2025-26", "24/25". Short ones only from 13/14
# on: "11/12" may be a date.
_SEASON = re.compile(r"\b((?:19|20)\d\d)[/-](?:20)?(\d\d)\b(?![/-])|(?<![\d/])(1[3-9]|[2-9]\d)/(\d\d)\b(?!/)")
_YEAR = re.compile(r"(?<![\d/-])(19[3-9]\d|20\d\d)(?![\d/-])")
_AIRED = re.compile(r"\((\d{1,2})/(\d{1,2})/(\d\d)\)")  # "(11/14/26)", the day it was played
_AUS_OPEN = re.compile(r"\bAO(\d\d)\b")  # Tennis+: "AO19 Women's Fourth Round"
# "College Football - 2026: BYU at UCF": the year on its own before the game is a rerun, even
# this year's.
_YEAR_FIRST = re.compile(r"(^|[:–-] )(19|20)\d\d: ")
# Channels showing only old fights and matches.
_LIBRARY = re.compile(r"\bUFC 24/7\b|^UFC$|\bcricket gold\b|\bgone fishing\b", re.I)
# Competitions with months off, with a week or two to spare: (name, from, to) as month * 100
# + day. Outside them, a game is from the season before.
_PLAYED = [(re.compile(p), a, b) for p, a, b in (
    (r"\bNRL\b", 201, 1015), (r"\bAFLW\b", 801, 1215), (r"\bAFL\b", 215, 1010), (r"\bMLB\b", 215, 1115),
    (r"\bMotoGP\b", 215, 1205), (r"^FIFA World Cup 2026\b", 601, 725),
)]


def is_old(text: str, teams: tuple[str, ...], now: int) -> bool:
    """Is a programme called [text] a game from an earlier season? The teams' own names don't
    count ("Sabah 1975")."""
    if _YEAR_FIRST.search(text):
        return True
    for t in teams:
        text = text.replace(t, " ")
    today = datetime.fromtimestamp(now, ZoneInfo("America/New_York"))
    month_day = today.month * 100 + today.day
    for m in _AIRED.finditer(text):
        try:
            played = datetime(2000 + int(m[3]), int(m[1]), int(m[2]), tzinfo=today.tzinfo)
        except ValueError:
            continue
        if today - played > timedelta(days=7):
            return True
    # The latest year named is the one that counts. A season is over by August of its second
    # year; a year on its own by the next March (the 2026 season's finals are in early 2027).
    over = []
    for m in _SEASON.finditer(text):
        first = int(m[1] or 2000 + int(m[3]))
        if (first + 1) % 100 == int(m[2] or m[4]):
            over.append((first + 1, 801))
    over += [(int(y), 1301) for y in _YEAR.findall(_SEASON.sub(" ", text))]
    over += [(2000 + int(y) - (100 if int(y) > 80 else 0), 301) for y in _AUS_OPEN.findall(text)]
    if over:
        year, md = max(over)
        if md > 1300:
            year, md = year + 1, 301
        if (today.year, month_day) >= (year, md):
            return True
    for pat, a, b in _PLAYED:
        if pat.search(text):
            return not a <= month_day <= b
    return False


@dataclass
class Found:
    """One airing of a game (or event), before grouping."""
    channel_id: int
    start: int
    stop: int
    title: str
    heading: str
    label: str
    teams: tuple[str, ...]
    league: tuple[str, str, str]
    live: bool
    from_guide: bool


def classify(title: str, subtitle: str, category: str, channel_category: str, channel_name: str = "",
             now: int | None = None) -> tuple[Matchup, tuple, bool] | None:
    """Is this programme a game? (matchup, league, live) if so. With [now], one from an
    earlier season isn't, unless it's marked live."""
    if _NOT_A_GAME.search(_clean(title)):
        return None
    sporty_cat = bool(category) and bool(_SPORTY.search(category))
    if category and not sporty_cat:
        return None  # the guide says it's something else ("Kings vs. Queens", a series)
    league = league_of(title, subtitle) or (league_of(category) if sporty_cat else None)
    sporty = sporty_cat or league is not None or bool(_SPORTY.search(f"{channel_category} {channel_name}"))
    if not sporty:
        return None
    at_ok = sporty_cat or league is not None
    found = matchup(title, at_ok) or (matchup(subtitle, at_ok) if subtitle else None)
    if found is not None and not found.teams:
        return None  # "BUF vs OTT • LA vs DET": a channel going between games, in codes no other channel uses
    if found is None:
        # A race, a final, a fight card: only with a league named in the title.
        clean = _clean(title)
        if (league_of(title) or OTHER) == OTHER or not _EVENT.search(clean):
            return None
        parts = _HEAD_SPLIT.split(clean, maxsplit=1)
        found = Matchup(parts[0] if len(parts) > 1 else "", parts[-1], ())
    live = _LIVE_MARK in title
    if now is not None and not live and is_old(_clean(f"{title} {subtitle}"), found.teams, now):
        return None
    # The channel says which, when the programme doesn't ("Sky Sports Premier League", "NBA TV").
    league = league or league_of(channel_name) or league_of(channel_category) or OTHER
    if league[0] in ("nhl", "hockey", "other"):
        full = nhl_teams(found.teams, league[0] != "other", title, subtitle, channel_name, channel_category)
        if full:
            # Full names, so "Stars v Jets" here and "Dallas v Winnipeg" elsewhere are one game.
            sep = " at " if " at " in found.label else " v "
            found, league = Matchup(found.heading, sep.join(full), full), NHL
    return found, league, live


# ---- times in channel names ----------------------------------------------------------

_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
# US zones follow daylight saving; "EST" in a name in July still means the clock on the wall.
_NAMED_ZONES = {z: ZoneInfo(name) for zs, name in (
    (("ET", "EST", "EDT"), "America/New_York"), (("CT", "CST", "CDT"), "America/Chicago"),
    (("PT", "PST", "PDT"), "America/Los_Angeles")) for z in zs}
_ZONES = {"GMT": 0, "UTC": 0, "UK": 0, "BST": 1, "CET": 1, "CEST": 2, "AEDT": 11, "AEST": 10}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"


def _named(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.I)


_H = r"(?P<h>\d{1,2}):(?P<mi>\d{2})(?::\d{2})?\s*(?P<ap>[ap]m)?"
_Z = r"(?:\s*\b(?P<z>ET|EST|EDT|PT|PST|PDT|CT|CST|CDT|GMT|UTC|UK|BST|CET|CEST|AEDT|AEST)\b)?"
_NAME_TIMES = [
    # "(2026-12-14 14:18:00)"
    _named(rf"\(?(?P<y>\d{{4}})-(?P<mo>\d{{2}})-(?P<d>\d{{2}})[ T]{_H}{_Z}\)?"),
    # "(12.13 4:05 PM ET)"
    _named(rf"\(?(?P<mo>\d{{1,2}})\.(?P<d>\d{{1,2}})\s+{_H}{_Z}\)?"),
    # "@ 13 Dec 03:00 PM ET"
    _named(rf"@?\s*(?P<d>\d{{1,2}})\s+(?P<mon>{_MON})\s+{_H}{_Z}"),
    # "@ Dec 13 5:00PM ET"
    _named(rf"@?\s*(?P<mon>{_MON})\s+(?P<d>\d{{1,2}})\s+{_H}{_Z}"),
]
# "ESPN+ B 360: 18:00 ESPN+: Utah Tech vs Colorado 12-15" (time after the code, date at the end)
_CODE_TIME = _named(rf"^(?P<code>[^:]*\d[^:]*):\s+{_H}{_Z}\s+(?P<rest>.*?)\s+(?P<mo>\d{{2}})-(?P<d>\d{{2}})$")


def _when(y: int | None, mo: int, d: int, h: int, mi: int, ap: str | None, zone: str | None, now: int) -> int | None:
    if ap:
        h = h % 12 + (12 if ap.lower() == "pm" else 0)
    if not (1 <= mo <= 12 and 1 <= d <= 31 and 0 <= h < 24 and 0 <= mi < 60):
        return None
    z = (zone or "ET").upper()
    tz = _NAMED_ZONES.get(z) or timezone(timedelta(hours=_ZONES.get(z, 0)))
    years = [y] if y else [datetime.fromtimestamp(now).year + k for k in (-1, 0, 1)]
    best = None
    for yy in years:
        try:
            t = datetime(yy, mo, d, h, mi, tzinfo=tz)
        except ValueError:
            continue
        ts = int(t.timestamp())
        if best is None or abs(ts - now) < abs(best - now):
            best = ts
    return best


def name_event(name: str, now: int) -> tuple[int, str] | None:
    """(start, the name without its code and time) for a channel named after one event."""
    m = _CODE_TIME.match(name.strip())
    if m:
        t = _when(None, int(m["mo"]), int(m["d"]), int(m["h"]), int(m["mi"]), m["ap"], m["z"], now)
        return (t, m["rest"]) if t else None
    for pat in _NAME_TIMES:
        m = pat.search(name)
        if not m:
            continue
        mo = _MONTHS[m["mon"][:3].lower()] if "mon" in m.groupdict() and m["mon"] else int(m["mo"])
        y = int(m["y"]) if "y" in m.groupdict() and m["y"] else None
        t = _when(y, mo, int(m["d"]), int(m["h"]), int(m["mi"]), m["ap"], m["z"], now)
        if not t:
            return None
        rest = (name[: m.start()] + " " + name[m.end():]).strip(" @|-")
        # Drop the channel's code: "NCAAB 14: ...", "(Fanatiz 046) | ...", "CA (TSN+ 021) | ...".
        rest = re.sub(r"^.*\|\s*", "", rest) if "|" in rest else re.sub(r"^[^:]*\d[^:]*:\s+", "", rest)
        return t, " ".join(rest.split())
    return None


# ---- grouping ------------------------------------------------------------------------

_DROP_WORDS = {"mnf", "snf", "tnf", "fc", "cf", "sc", "afc", "the", "de", "club", "women", "womens", "w", "u18", "u19", "u21", "u23"}


def _word_list(team: str) -> list[str]:
    t = unicodedata.normalize("NFKD", team).encode("ascii", "ignore").decode().lower()
    words = re.findall(r"[a-z0-9]+", re.sub(r"\(.*?\)", " ", t))
    return [w for w in words if w not in _DROP_WORDS] or words


# The team's name as listed -> its full name.
_NHL_FULL = {" ".join(_word_list(f"{place} {name}")): f"{places[0]} {name}"
             for places, name in _NHL_TEAMS for place in places}
_NHL_SHORT = {" ".join(_word_list(name)): f"{places[0]} {name}" for places, name in _NHL_TEAMS}


def _team_words(team: str) -> frozenset[str]:
    return frozenset(_word_list(team))


def same_team(a: str, b: str) -> bool:
    """"Steelers" and "Pittsburgh Steelers" are the same; "Man City" and "Man Utd" aren't,
    and nor are "Sydney FC" and "Western Sydney Wanderers": a shorter name is the start or
    the end of the longer one."""
    la, lb = _word_list(a), _word_list(b)
    if not la or not lb:
        return False
    if set(la) == set(lb):
        return True
    short, long = (la, lb) if len(la) < len(lb) else (lb, la)
    return long[: len(short)] == short or long[-len(short):] == short


# Words that are a whole team's name in some listings ("United v Sunderland") but only part
# of a followed one ("Manchester United"): alone, they don't count as that team.
_VAGUE = {"united", "city", "town", "athletic", "rovers", "wanderers", "state", "county", "albion", "real", "sporting"}


def follows(team: str, sport: str, game: dict) -> bool:
    """Is a followed [team] (of [sport]) playing in [game]?"""
    if sport and game["sport"] and sport != game["sport"]:
        return False
    # A game whose sport isn't known could be any team from that city: "Toronto" there isn't
    # the Maple Leafs. A shorter name only counts if it's the team's own end ("Maple Leafs").
    unsure = bool(sport) and not game["sport"]
    want = _team_words(team)
    full = _word_list(team)
    for t in game["teams"]:
        words = _team_words(t)
        if words < want and words <= _VAGUE:
            continue
        if unsure and words != want:
            short = _word_list(t)
            if len(short) < len(full) and (len(short) < 2 or full[-len(short):] != short):
                continue
        if same_team(team, t):
            return True
    return False


def same_game(x: Found, y: Found) -> bool:
    """Two sides: the same two teams within the two days are one game (a replay is another
    airing of it). Anything else: the same name starting within 45 minutes."""
    if x.teams and y.teams:
        (a1, b1), (a2, b2) = x.teams[:2], y.teams[:2]
        return (same_team(a1, a2) and same_team(b1, b2)) or (same_team(a1, b2) and same_team(b1, a2))
    if x.teams or y.teams or abs(x.start - y.start) > 45 * 60:
        return False
    return _team_words(x.label) == _team_words(y.label)


@dataclass
class Game:
    first: Found
    airings: list[Found] = field(default_factory=list)


def group(found: list[Found]) -> list[Game]:
    found.sort(key=lambda f: f.start)
    games: list[Game] = []
    by_word: dict[str, list[Game]] = {}  # each word of the first side's name (or the label)
    for f in found:
        words = _team_words(f.teams[0] if f.teams else f.label)
        seen: set[int] = set()
        match = None
        for w in words:
            for g in by_word.get(w, ()):
                if id(g) not in seen:
                    seen.add(id(g))
                    if same_game(g.first, f):
                        match = g
                        break
            if match:
                break
        if match is None and f.teams:  # listed the other way round ("B v A")
            for w in _team_words(f.teams[1]):
                match = next((g for g in by_word.get(w, ()) if same_game(g.first, f)), None)
                if match:
                    break
        if match:
            match.airings.append(f)
            continue
        g = Game(f, [f])
        games.append(g)
        for w in words:
            by_word.setdefault(w, []).append(g)
    return games


# ---- countries -----------------------------------------------------------------------
# Providers start channel and category names with a country ("UK SKY SPORTS", "CA-DAZN B 95",
# "(UK) (Dazn 011)", "IE | Virgin Media"). The household picks the countries whose channels
# come first in each game (Settings).

COUNTRIES = {
    "US": "United States", "CA": "Canada", "UK": "United Kingdom", "IE": "Ireland", "AU": "Australia",
    "NZ": "New Zealand", "ZA": "South Africa", "IN": "India", "INT": "International",
    "FR": "France", "DE": "Germany", "ES": "Spain", "IT": "Italy", "PT": "Portugal", "NL": "Netherlands",
    "BE": "Belgium", "SE": "Sweden", "NO": "Norway", "DK": "Denmark", "PL": "Poland", "GR": "Greece",
    "TR": "Turkey", "AR": "Argentina", "BR": "Brazil", "MX": "Mexico", "LATAM": "Latin America",
    "HK": "Hong Kong", "SG": "Singapore", "MY": "Malaysia", "PH": "Philippines", "TH": "Thailand",
    "AE": "Middle East", "PR": "Puerto Rico", "ID": "Indonesia",
}
DEFAULT_COUNTRIES = "US,CA,UK,IE,AU,NZ"  # English-speaking
_ALIASES = {"GB": "UK", "EN": "UK", "LAT": "LATAM", "ARG": "AR", "USA": "US", "CAN": "CA", "AUS": "AU",
            "UAE": "AE", "MENA": "AE", "ARABIC": "AE", "EU": ""}
_NAMES = {v.lower(): k for k, v in COUNTRIES.items()} | {
    "england": "UK", "scotland": "UK", "wales": "UK", "britain": "UK", "usa": "US", "spain": "ES",
    "turkey": "TR", "germany": "DE", "france": "FR", "italy": "IT", "greece": "GR", "brazil": "BR",
    "arabic": "AE", "puerto rico": "PR"}
# Services that are one country's, when the name doesn't say ("NowHK beIN 2", "Fox Sports 502" on Kayo).
_SERVICES = [(re.compile(p, re.I), c) for p, c in (
    (r"now ?hk", "HK"), (r"\bkayo\b|foxtel", "AU"), (r"\bastro", "MY"), (r"supersport", "ZA"),
    (r"\bTSN\b|sportsnet|\bTVA\b|\bRDS\b|one soccer", "CA"), (r"\bmola\b", "ID"), (r"^(4K: )?hub (premier|sports)", "SG"))]
_LEAD = re.compile(r"^\W*\(?([A-Za-z]{2,6})\)?(?=[\s:|\-)]|$)")


def _code(token: str) -> str | None:
    t = token.upper()
    if t in _ALIASES:
        return _ALIASES[t] or None
    return t if t in COUNTRIES else None


def country_of(name: str, category: str) -> str:
    """The country of a channel, from its name, then its category, or "" when neither says."""
    # "4K: Sky Sport 1 (NZ)": the country after the picture quality, or in brackets.
    name = re.sub(r"^\W*(4K|UHD|HD|FHD)\s*[:|]\s*", "", name or "", flags=re.I)
    for m in re.finditer(r"\(([A-Z]{2,3})\)", name):
        if c := _code(m.group(1)):
            return c
    for text in (name, category):
        m = _LEAD.match(text or "")
        if m and (c := _code(m.group(1))):
            return c
        # "Norway | Sports", "Puerto Rico | ..."
        head = re.split(r"\s*[|:]\s*", text or "", maxsplit=1)[0].strip().lower()
        if head in _NAMES:
            return _NAMES[head]
    for pat, c in _SERVICES:
        if pat.search(name) or pat.search(category or ""):
            return c
    return ""


def _game_id(g: Game) -> str:
    """The same for a game from one rebuild to the next: its sides (or name) and the hour of
    its first airing."""
    f = g.first
    sides = sorted(" ".join(sorted(_team_words(t))) for t in f.teams) or [" ".join(sorted(_team_words(f.label)))]
    return hashlib.sha1(f"{'|'.join(sides)}:{f.start // 3600}".encode()).hexdigest()[:12]


# ---- building the list ---------------------------------------------------------------

_CANDIDATES = (
    "SELECT channel, start, stop, title, subtitle, category FROM p WHERE start < ? AND stop > ? AND ("
    "title LIKE '% v %' OR title LIKE '% vs%' OR title LIKE '% @ %' OR title LIKE '% at %' "
    "OR subtitle LIKE '% v %' OR subtitle LIKE '% vs%' OR subtitle LIKE '% at %' "
    "OR category <> '')"
)


@dataclass
class _Chan:
    id: int
    name: str
    logo: str
    provider: str
    number: int
    category: str
    epg_id: str
    guide_source: int
    country: str = ""


def _channels(s: Session, user_id: int | None = None, everyone: bool = False) -> list[_Chan]:
    """[user_id]'s visible channels, or (for the settings) those on anyone's TVs."""
    rows = s.execute(
        (all_channels_stmt() if everyone else visible_channels_stmt(user_id)).with_only_columns(
            SourceChannel.id, SourceChannel.name, SourceChannel.logo, Source.name, Source.number_start,
            SourceChannel.num, SourceChannel.position, SourceCategory.name, SourceChannel.group_title,
            SourceChannel.epg_id, SourceChannel.epg_source_id, SourceChannel.source_id)
    ).all()
    out = []
    for cid, name, logo, provider, start, num, pos, cat, group_title, epg_id, epg_src, src in rows:
        number = start + (num - 1 if num > 0 else pos)
        category = cat or group_title or ""
        out.append(_Chan(cid, name, logo or "", provider, number, category, epg_id or "", epg_src or src,
                         country_of(name, category)))
    return out


def build(s: Session, now: int | None = None, user_id: int | None = None) -> dict:
    now = int(time.time()) if now is None else now
    end = now + AHEAD_S
    chans = _channels(s, user_id)
    by_id = {c.id: c for c in chans}
    found: list[Found] = []
    with_guide: set[int] = set()  # channels whose guide had programmes in the window

    by_guide: dict[int, dict[str, list[_Chan]]] = {}
    for c in chans:
        if c.epg_id:
            by_guide.setdefault(c.guide_source, {}).setdefault(c.epg_id, []).append(c)
    for source_id, gids in by_guide.items():
        path = store.guide_path(source_id)
        if not path.exists():
            continue
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        try:
            for gid, start, stop, title, sub, cat in db.execute(_CANDIDATES, (end, now)):
                on = gids.get(gid)
                if not on:
                    continue
                for c in on:
                    with_guide.add(c.id)
                hit = classify(title or "", sub or "", cat or "", on[0].category, _lasting_name(on[0].name), now)
                if hit is None:
                    continue
                m, league, live = hit
                # Any of the names: one guide often serves the same channel under several.
                if not live and any(_LIBRARY.search(c.name) for c in on):
                    continue
                for c in on:
                    found.append(Found(c.id, start, stop, _clean(title), m.heading, m.label, m.teams, league, live, True))
        finally:
            db.close()

    for c in chans:
        if c.id in with_guide or not _SEP.search(c.name):
            continue
        ev = name_event(c.name, now)
        if ev is None:
            continue
        start, rest = ev
        if not (now - EVENT_LENGTH_S < start < end):
            continue
        hit = classify(rest, "", "", c.category, c.name)
        if hit is None:
            continue
        m, league, _live = hit
        found.append(Found(c.id, start, start + EVENT_LENGTH_S, rest, m.heading, m.label, m.teams, league, False, False))

    games = []
    for g in group(found):
        # Each channel and time once; on now or soonest first, live before replays.
        airings = sorted(g.airings, key=lambda f: (f.stop <= now, max(f.start, now), not f.live, not f.from_guide,
                                                   by_id[f.channel_id].number))
        seen: set[tuple[int, int]] = set()
        out = []
        for f in airings:
            if (f.channel_id, f.start) in seen:
                continue
            seen.add((f.channel_id, f.start))
            c = by_id[f.channel_id]
            out.append({"channel_id": c.id, "name": c.name, "logo": c.logo, "provider": c.provider,
                        "start": f.start, "stop": f.stop, "title": f.title, "live": f.live,
                        "guide": f.from_guide, "country": c.country})
        league = next((f.league for f in g.airings if f.league[0] != "other"), g.first.league)
        if league[0] == "hockey" and any(f.league == NHL for f in g.airings):
            league = NHL  # one channel only says "Hockey", another says more
        # The fuller name of the two ("Pittsburgh Steelers v Jacksonville Jaguars" over "Steelers v Jaguars").
        best = max(g.airings, key=lambda f: (len(f.teams), len(f.label) if len(f.label) < 70 else 0))
        games.append({
            "id": _game_id(g),
            "league": league[0], "league_name": league[1], "sport": league[2],
            "title": best.label, "teams": list(best.teams),
            "heading": next((f.heading for f in g.airings if f.heading), ""),
            "start": out[0]["start"], "stop": out[0]["stop"],
            "live": any(f.live for f in g.airings), "airings": out[:MAX_AIRINGS],
            "more": max(0, len(out) - MAX_AIRINGS),
        })
    # On now first, then soonest; more channels first when the start is the same.
    games.sort(key=lambda x: (x["start"] > now, x["start"], -len(x["airings"])))
    games = games[:MAX_GAMES]
    counts: dict[str, int] = {}
    for x in games:
        counts[x["league"]] = counts.get(x["league"], 0) + 1
    order = [lid for lid, *_ in LEAGUES] + ["other"]
    names = {lid: name for lid, name, *_ in LEAGUES} | {"other": OTHER[1]}
    leagues = [{"id": lid, "name": names[lid], "count": counts[lid]} for lid in order if lid in counts]
    return {"built": now, "leagues": leagues, "games": games}


# ---- cache ---------------------------------------------------------------------------

_lock = threading.Lock()
# One list for each set of sources somebody gets (lineup.source_ids_for): usually just the
# household's, plus one for each account with a source of its own.
_cache: dict[frozenset[int], dict] = {}


def _guides_key(s: Session, sources: frozenset[int], user_id: int | None) -> tuple:
    """Changes when a guide is refreshed, or channels are excluded or come back."""
    out: list = [s.scalar(select(func.count()).select_from(visible_channels_stmt(user_id).subquery()))]
    for i in sorted(sources):
        p = store.guide_path(i)
        out.append((i, p.stat().st_mtime_ns if p.exists() else 0))
    return tuple(out)


def games(s: Session, user_id: int | None = None) -> dict:
    """The hub's list for [user_id]'s TVs (None: the household's), rebuilt when it's [CACHE_S] old or a guide has changed."""
    sources = source_ids_for(s, user_id)
    key = _guides_key(s, sources, user_id)
    with _lock:
        now = int(time.time())
        for old in [k for k, c in _cache.items() if now - c["at"] > CACHE_S]:
            del _cache[old]
        hit = _cache.get(sources)
        if hit is None or hit["key"] != key:
            t0 = time.monotonic()
            hit = _cache[sources] = {"key": key, "at": now, "data": build(s, now, user_id)}
            log.info("Sports hub: %d games in %.1f s", len(hit["data"]["games"]), time.monotonic() - t0)
        data = hit["data"]
    # Airings that have ended since it was built are dropped, and games left with none.
    games = []
    for g in data["games"]:
        airings = [a for a in g["airings"] if a["stop"] > now]
        if airings:
            games.append(g if len(airings) == len(g["airings"]) else
                         {**g, "airings": airings, "start": airings[0]["start"], "stop": airings[0]["stop"]})
    return {**data, "now": now, "games": games}


def forget() -> None:
    with _lock:
        _cache.clear()


# ---- per viewer: followed teams and favourite channels -------------------------------

MAX_TEAMS = 60


def _owned(stmt, column, owner: int | None):
    return stmt.where(column.is_(None) if owner is None else column == owner)


def teams_of(s: Session, owner: int | None) -> list[FavTeam]:
    return list(s.scalars(_owned(select(FavTeam), FavTeam.user_id, owner).order_by(FavTeam.name)))


def preferred_countries(s: Session) -> set[str]:
    raw = get_setting(s, "sports_countries")
    return {c for c in (raw if raw else DEFAULT_COUNTRIES).split(",") if c}


def only_preferred(s: Session) -> bool:
    return get_setting(s, "sports_only_preferred") == "1"


def league_choices() -> list[tuple[str, str]]:
    """(id, name) of every league the hub knows, "Other sports" last."""
    return [(lid, name) for lid, name, *_ in LEAGUES] + [OTHER[:2]]


def hidden_leagues(s: Session) -> set[str]:
    known = {lid for lid, _ in league_choices()}
    return {x for x in (get_setting(s, "sports_hidden_leagues") or "").split(",") if x in known}


def for_owner(s: Session, owner: int | None, user_id: int | None = None, airings: int | None = None) -> dict:
    """The games on the channels [user_id]'s TVs get (None: the household's), with [owner]'s followed teams' games marked ("mine"), and in each game the
    channels in their favourite lists first ("fav"), then those from the household's
    countries; other countries' channels last ("other"). Channels that didn't play lately
    ("down") go after the rest showing it at the same time. With "only those countries" on,
    games only on other countries' channels are left out, and so are games in leagues the
    household hid; a followed team's games always stay."""
    data = games(s, user_id)
    countries, only, hidden = preferred_countries(s), only_preferred(s), hidden_leagues(s)
    teams = teams_of(s, owner)
    favs = set(s.scalars(_owned(
        select(FavGroupChannel.channel_id).join(FavGroup, FavGroup.id == FavGroupChannel.group_id),
        FavGroup.user_id, owner)))
    soon = data["now"] + 1800
    down = health.down()
    out = []
    for g in data["games"]:
        mine = [t.id for t in teams if follows(t.name, t.sport, g)]
        # Unknown country: between the household's and the others.
        showings = [{**a, "fav": a["channel_id"] in favs, "down": a["channel_id"] in down,
                    "other": bool(a["country"]) and a["country"] not in countries} for a in g["airings"]]
        if not mine and (g["league"] in hidden or (only and all(a["other"] for a in showings))):
            continue
        # On now (or within half an hour) first, as before; within that, favourite channels,
        # then the household's countries. A favourite channel showing it again tomorrow
        # doesn't jump ahead of today. A channel that didn't play lately goes last of those
        # on at the time: a working one first, whatever its country.
        showings = [a for _, a in sorted(enumerate(showings), key=lambda ia: (
            ia[1]["start"] > soon, ia[1]["down"], not ia[1]["fav"], ia[1]["other"], not ia[1]["country"], ia[0]))]
        out.append({**g, "airings": showings, **({"mine": mine} if mine else {})})
    counts: dict[str, int] = {}
    for g in out:
        counts[g["league"]] = counts.get(g["league"], 0) + 1
    leagues = [{**x, "count": counts[x["id"]]} for x in data["leagues"] if x["id"] in counts]
    data = {**data, "games": out, "leagues": leagues,
            "teams": [{"id": t.id, "name": t.name, "sport": t.sport} for t in teams]}
    return best_few(data, airings) if airings else data


def best_few(data: dict, keep: int) -> dict:
    """For the TVs: the best few channels of each game, the rest on request ("more")."""
    return {**data, "games": [
        g if len(g["airings"]) <= keep else
        {**g, "airings": g["airings"][:keep], "more": g["more"] + len(g["airings"]) - keep} for g in data["games"]]}


class TeamError(ValueError):
    pass


def follow(s: Session, owner: int | None, name: str, sport: str = "") -> FavTeam:
    name, sport = " ".join(name.split())[:100], sport.strip()[:40]
    if len(name) < 2:
        raise TeamError("no_name")
    existing = teams_of(s, owner)
    for t in existing:
        if t.sport == sport and _team_words(t.name) == _team_words(name):
            return t
    if len(existing) >= MAX_TEAMS:
        raise TeamError("too_many")
    t = FavTeam(user_id=owner, name=name, sport=sport)
    s.add(t)
    s.flush()
    return t


def unfollow(s: Session, owner: int | None, team_id: int) -> bool:
    t = s.get(FavTeam, team_id)
    if t is None or t.user_id != owner:
        return False
    s.delete(t)
    return True


def countries_found(s: Session) -> list[tuple[str, str, int]]:
    """(code, name, channels) for each country the visible channels come from, most first."""
    counts: dict[str, int] = {}
    for c in _channels(s, everyone=True):
        if c.country:
            counts[c.country] = counts.get(c.country, 0) + 1
    return sorted(((k, COUNTRIES[k], n) for k, n in counts.items()), key=lambda x: -x[2])


def one_game(s: Session, owner: int | None, user_id: int | None, game_id: str) -> dict | None:
    """One game with all its channels, as [for_owner] marks them."""
    return next((g for g in for_owner(s, owner, user_id)["games"] if g["id"] == game_id), None)
