"""The sports calendar: fetching it, and pairing the guide's games with its fixtures.

sportsdb_sample.json holds real answers from TheSportsDB, cut down to the fields used."""
import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from app import fixtures, fixtures_cli, sports
from app.config import get_settings
from app.db import session_scope
from app.epg import ingest, store
from app.epg.xmltv import Programme
from app.models import Fixture

from .conftest import XTREAM_SOURCE

SAMPLE = json.loads((Path(__file__).parent / "sportsdb_sample.json").read_text())
KEY = "sekrit987"


def at(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


NOW = at("2026-12-26T14:00")


def fx(home, away, start="2026-12-26T15:00", sport="Soccer", league="English Premier League", fid=None):
    return Fixture(id=fid or f"{home}-{away}-{start}", day=start[:10], start=at(start), sport=sport, league=league,
                   league_id="", home=home, away=away, home_id="", away_id="", postponed=False)


def game(a, b, start="2026-12-26T15:00", league="epl", sport="Soccer", heading="", more=(), hours=2):
    airings = [{"start": at(t), "stop": at(t) + hours * 3600, "title": f"{a} v {b}"} for t in (start, *more)]
    return {"id": "g", "teams": [a, b], "title": f"{a} v {b}", "heading": heading, "league": league,
            "league_name": league, "sport": sport, "start": airings[0]["start"], "airings": airings}


def pair(g, *fs):
    r = fixtures.match([g], list(fs))
    return r.matched["g"] if "g" in r.matched else r.missed["g"]


def sample_fixtures():
    return [Fixture(**row) for day, events in SAMPLE.items() for row in fixtures.parse({"events": events}, day)]


# ---- reading the answers -------------------------------------------------------------


def test_reading_a_day():
    rows = {r["home"]: r for r in fixtures.parse({"events": SAMPLE["2026-12-27"]}, "2026-12-27")}
    r = rows["Miami Dolphins"]
    assert (r["away"], r["start"], r["sport"], r["league"], r["postponed"]) == (
        "Los Angeles Chargers", at("2026-12-27T18:00"), "American Football", "NFL", False)
    assert r["id"] and r["home_id"] and r["league_id"] == "4391"
    # Races have no sides.
    assert fixtures.parse({"events": SAMPLE["2026-12-05"]}, "2026-12-05") == []
    assert fixtures.parse({"events": None}, "2026-12-05") == []
    for bad in ([], {}, {"events": "no"}, None):
        with pytest.raises(fixtures.FetchError):
            fixtures.parse(bad, "2026-12-05")


def test_times_are_utc_however_theyre_written():
    e = dict(SAMPLE["2026-12-27"][0])
    want = at("2026-12-27T18:00")
    for ts in ("2026-12-27T18:00:00", "2026-12-27T18:00:00+00:00", "2026-12-27T18:00:00Z", "2026-12-27T13:00:00-05:00"):
        assert fixtures._start({**e, "strTimestamp": ts}) == want
    assert fixtures._start({**e, "strTimestamp": None, "dateEvent": "2026-12-27", "strTime": "18:00:00"}) == want
    assert fixtures._start({**e, "strTimestamp": "", "strTime": None}) is None


# ---- fetching ------------------------------------------------------------------------


@pytest.fixture
def keyed(client, monkeypatch):
    monkeypatch.setenv("SPORTSDB_KEY", KEY)
    get_settings.cache_clear()
    return client


def fetch(answer, now=NOW):
    asked = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "www.thesportsdb.com" and f"/{KEY}/eventsday.php" in req.url.path
        asked.append(req.url.params["d"])
        return answer(req.url.params["d"])

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await fixtures.refresh(c, now)
    try:
        return asyncio.run(go()), asked
    except fixtures.FetchError as e:
        return e, asked


def good(day):
    return httpx.Response(200, json={"events": SAMPLE.get(day)})


def stored():
    with session_scope() as s:
        return {f.id: f for f in fixtures.load(s)}


def test_nothing_is_fetched_without_a_key(client, monkeypatch):
    monkeypatch.setenv("SPORTSDB_KEY", "  ")
    get_settings.cache_clear()
    assert fetch(good) == (0, []) and stored() == {}


def test_fetching_each_day_the_hub_covers(keyed):
    n, asked = fetch(good)
    assert asked == ["2026-12-25", "2026-12-26", "2026-12-27", "2026-12-28"]
    want = sum(1 for d in asked for e in SAMPLE.get(d, []) if e["strHomeTeam"])
    assert n == len(stored()) == want > 0
    assert fetch(good)[0] == n  # again: replaced, not doubled


def test_changes_are_picked_up_and_a_bad_day_keeps_what_it_had(keyed):
    fetch(good)
    before = stored()
    moved, *rest = SAMPLE["2026-12-27"]
    moved = {**moved, "strTimestamp": "2026-12-28T01:00:00", "dateEvent": "2026-12-28", "strPostponed": "yes"}

    def answer(day):
        if day == "2026-12-26":
            return httpx.Response(200, json={"events": None})  # empty: not believed
        return httpx.Response(200, json={"events": {"2026-12-27": rest[1:], "2026-12-28": [moved]}.get(day)})
    fetch(answer)
    after = stored()
    assert after[moved["idEvent"]].start == at("2026-12-28T01:00") and after[moved["idEvent"]].postponed
    assert rest[0]["idEvent"] in before and rest[0]["idEvent"] not in after  # called off
    assert {i for i, f in before.items() if f.day == "2026-12-26"} <= set(after)

    r, _ = fetch(lambda day: httpx.Response(500) if day == "2026-12-26" else good(day))
    assert str(r) == "HTTP 500"
    assert {i for i, f in before.items()} <= set(stored())  # the other days still came

    fetch(lambda d: httpx.Response(200, json={"events": None}), now=NOW + 30 * 86_400)
    assert stored() == {}  # long over


def test_the_key_is_never_in_an_error(keyed, caplog):
    def refuse(_):
        raise httpx.ConnectError(f"https://www.thesportsdb.com/api/v1/json/{KEY}/x")
    with caplog.at_level(logging.INFO):  # as the server logs
        for answer, words in ((refuse, "no answer"), (lambda d: httpx.Response(400), "SPORTSDB_KEY"),
                              (lambda d: httpx.Response(429), "too many"), (lambda d: httpx.Response(200, text="<p>"), "JSON")):
            err, _ = fetch(answer)
            assert isinstance(err, fixtures.FetchError) and words in str(err)
            assert KEY not in str(err) and (err.__context__ is None or err.__suppress_context__)
    ours = [r.getMessage() for r in caplog.records if not r.name.startswith("httpx")]
    assert not any(KEY in m for m in ours)


# ---- matching ------------------------------------------------------------------------


def test_the_same_game_by_other_names():
    f = fx("Newcastle United", "Manchester City")
    assert pair(game("Newcastle United", "Manchester City"), f).fixture is f
    assert pair(game("Man City", "Newcastle"), f).fixture is f  # the other way round, shorter
    nfl = fx("Miami Dolphins", "Los Angeles Chargers", sport="American Football", league="NFL")
    assert pair(game("Chargers", "Dolphins", league="nfl", sport="Football"), nfl).fixture is nfl
    test = fx("South Africa Cricket", "England Cricket", sport="Cricket", league="ICC World Test Championship")
    assert pair(game("South Africa", "England", league="cricket", sport="Cricket"), test).fixture is test
    ncaa = fx("Michigan State", "Ohio State", sport="Basketball", league="NCAA Division I Basketball Mens")
    assert pair(game("Michigan St", "Ohio St", league="ncaab", sport="Basketball"), ncaa).fixture is ncaa


@pytest.mark.parametrize("guide, theirs, sport, league", [
    (("St. John's", "Seton Hall"), ("Seton Hall", "St Johns"), "Basketball", "ncaab"),
    (("ALABAMA STATE", "HAWAI'I"), ("Hawaii", "Alabama State"), "Basketball", "ncaab"),
    (("Golden State Warriors", "LA Clippers"), ("Los Angeles Clippers", "Golden State Warriors"), "Basketball", "nba"),
    (("L.A. Lakers", "NY Knicks"), ("Los Angeles Lakers", "New York Knicks"), "Basketball", "nba"),
    (("Louisiana", "Jax State"), ("Jacksonville State", "Louisiana"), "American Football", "other"),
    (("Texas-San Antonio", "Air Force"), ("Air Force", "UTSA"), "American Football", "ncaaf"),
    (("N Dakota St", "CSU Northridge"), ("Cal State-Northridge", "North Dakota State"), "Basketball", "other"),
    (("Galatasaray", "KK Cibona"), ("Galatasaray SK", "Cibona Zagreb"), "Basketball", "bcl"),
    (("Porto", "Bonn"), ("FC Porto Basketball", "Bonn"), "Basketball", "bcl"),
])
def test_names_guides_write_their_own_way(guide, theirs, sport, league):
    f = fx(*theirs, sport=sport, league="NBA" if league == "nba" else "A league")
    ours = {"Basketball": "Basketball", "American Football": "Football"}[sport]
    assert pair(game(*guide, league=league, sport="" if league == "other" else ours), f).fixture is f


def test_short_places_are_not_changed_in_soccer():
    f = fx("La Equidad", "Millonarios", league="Colombian")
    assert pair(game("La Equidad", "Millonarios", league="soccer"), f).fixture is f
    assert fixtures._words("La Equidad", "Soccer") == ["la", "equidad"]
    # Two sides of one city stay two teams.
    lakers = fx("Los Angeles Lakers", "Utah Jazz", sport="Basketball", league="NBA")
    assert pair(game("LA Clippers", "Utah Jazz", league="nba", sport="Basketball"), lakers) == "no fixture"


def test_different_teams_with_names_alike():
    ncaa = dict(sport="American Football", league="NCAA Division 1 Football")
    g = game("Washington", "Arizona", league="ncaaf", sport="Football")
    assert pair(g, fx("Washington", "Arizona State", **ncaa)) == "no fixture"
    assert pair(g, fx("Eastern Washington", "Arizona", **ncaa)) == "no fixture"
    # The same cities in the NFL and in college.
    college = fx("Washington", "Arizona", **ncaa)
    nfl = fx("Washington Commanders", "Arizona Cardinals", sport="American Football", league="NFL")
    assert pair(g, college, nfl).fixture is college
    assert pair(game("Washington", "Arizona", league="nfl", sport="Football"), college, nfl).fixture is nfl
    assert pair(game("United", "Sunderland"), fx("Leeds United", "Sunderland")) == "no fixture"
    assert pair(game("Rangers", "Kings", league="nhl", sport="Hockey"), fx("Rangers", "Kings Park")) == "no fixture"


def test_womens_and_youth_games_are_their_own():
    men, women = fx("Arsenal", "Chelsea"), fx("Arsenal WFC", "Chelsea FC Women", league="English Womens Super League")
    assert pair(game("Arsenal", "Chelsea"), men, women).fixture is men
    assert pair(game("Arsenal", "Chelsea", league="womens-soccer"), men, women).fixture is women
    assert pair(game("Arsenal Women", "Chelsea Women", league="soccer"), men, women).fixture is women
    assert pair(game("Arsenal", "Chelsea"), women) == "no fixture"
    assert pair(game("Arsenal U21", "Chelsea U21"), men) == "no fixture"


def test_when_it_starts():
    f = fx("Fulham", "Everton")  # 15:00
    ok = lambda t, **k: pair(game("Fulham", "Everton", t, **k), f)  # noqa: E731
    assert not ok("2026-12-26T14:00").repeat  # build-up first
    assert not ok("2026-12-26T15:30").repeat
    assert ok("2026-12-26T21:00").repeat  # that night
    assert not ok("2026-12-26T14:30", more=("2026-12-26T21:00",)).repeat
    assert ok("2026-12-26T10:00") == "wrong time"
    assert ok("2026-12-26T14:00", hours=1) == "wrong time"  # over before it starts
    # The next day's play of a cricket match isn't a repeat.
    test = fx("India", "England", sport="Cricket", league="Tests")
    assert pair(game("India", "England", "2026-12-27T15:00", league="cricket", sport="Cricket"), test) == "wrong time"


def test_a_repeat_is_of_the_same_competition():
    late = "2026-12-28T05:00"
    league = fx("Alajuelense", "Cartaginés", league="Costa-Rica Liga FPD")
    cup = fx("Cartaginés", "Alajuelense", league="CONCACAF Central American Cup")
    showing = game("Cartaginés", "Alajuelense", late, league="soccer", heading="Concacaf Central American Cup Soccer")
    assert pair(showing, league) == "wrong time"
    assert pair(showing, cup).fixture is cup
    assert pair(showing, league, cup).fixture is cup
    # The other way round, and a guide that doesn't say.
    fa = fx("Fulham", "Everton", league="FA Cup")
    assert pair(game("Fulham", "Everton", late, heading="Premier League"), fa) == "wrong time"
    assert pair(game("Fulham", "Everton", late, league="soccer"), fa).repeat
    assert pair(game("Fulham", "Everton", late, heading="Premier League"), fx("Fulham", "Everton")).repeat
    # An NBA Cup game is in the NBA's fixtures.
    nba = fx("Boston Celtics", "New York Knicks", sport="Basketball", league="NBA")
    assert pair(game("Celtics", "Knicks", late, league="nba", sport="Basketball", heading="NBA Cup"), nba).repeat


def test_names_with_and():
    f = fx("Fulham", "Brighton and Hove Albion")
    for name in ("Brighton & Hove Albion", "Brighton", "Brighton and Hove Albion FC"):
        assert pair(game("Fulham", name), f).fixture is f
    m = sports.matchup("Brighton \\u0026 Hove Albion FC @ Fulham")
    assert m.teams == ("Brighton & Hove Albion FC", "Fulham") and pair(game(*m.teams), f).fixture is f
    d = fx("Ebbsfleet United", "Dagenham and Redbridge", league="English National League South")
    assert pair(game("Ebbsfleet", "Dagenham & Redbridge"), d).fixture is d


def test_afc_wimbledon_play_football():
    assert sports.league_of("AFC Wimbledon @ Leicester City") is None
    assert sports.league_of("Wimbledon: Alcaraz v Sinner")[0] == "tennis"


def test_two_games_between_the_same_sides():
    k = dict(sport="Baseball", league="MLB")
    one, two = fx("Boston Red Sox", "New York Yankees", "2026-12-26T18:00", **k), fx("Boston Red Sox", "New York Yankees", "2026-12-27T18:00", **k)
    m = pair(game("Yankees", "Red Sox", "2026-12-26T18:00", league="mlb", sport="Baseball", more=("2026-12-27T18:00",)), one, two)
    assert m.fixture is one and m.others == [two]
    # Two that fit as well as each other: left alone.
    a, b = fx("New York Islanders", "Boston Bruins", sport="Ice Hockey", league="NHL"), fx("New York Rangers", "Boston Bruins", sport="Ice Hockey", league="NHL")
    assert pair(game("New York", "Boston", league="nhl", sport="Hockey"), a, b) == "unsure"


def test_a_game_of_no_known_sport_needs_both_full_names():
    f = fx("Dragons", "Cardiff Rugby", sport="Rugby", league="United Rugby Championship")
    assert pair(game("Dragons", "Cardiff", league="other", sport=""), f) == "no fixture"
    assert pair(game("Dragons", "Cardiff Rugby", league="other", sport=""), f).fixture is f
    assert pair({**game("a", "b"), "teams": []}, f) == "no sides"


def test_the_guide_against_the_sample(admin, provider, capsys, monkeypatch):
    """From a guide's own titles to fixtures, and the report on them."""
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    assert asyncio.run(ingest.refresh_guide(1))[0]

    def show(start, title, hours=3):
        return Programme("sport-x", at(start), at(start) + hours * 3600, title, category="Sports")
    store.build(1, [
        show("2026-12-26T14:30", "Premier League: Fulham v Brighton"),
        show("2026-12-26T19:30", "Live: Premier League - Newcastle v Man City"),
        show("2026-12-27T00:00", "Hockey: Maple Leafs at Canadiens"),
        show("2026-12-27T17:00", "NFL Football - Patriots at Jets", 4),
        show("2026-12-27T17:30", "NFL Football - Bears at Packers", 4),  # not in the sample
        show("2026-12-27T21:00", "Formula 1 - Test Grand Prix"),
    ])
    with session_scope() as s:
        before = json.dumps(sports.build(s, NOW))
        s.add_all(sample_fixtures())
    with session_scope() as s:
        hub = sports.build(s, NOW)
        assert json.dumps(hub) == before  # the hub itself is as it was
        games, fs = hub["games"], fixtures.load(s)
        found = fixtures.match(games, fs)
        text = fixtures_cli.report(games, found, len(fs))
    got = {g["title"]: found.matched[g["id"]].fixture for g in games if g["id"] in found.matched}
    assert {t: (f.home, f.away) for t, f in got.items()} == {
        "Fulham v Brighton": ("Fulham", "Brighton and Hove Albion"),
        "Newcastle v Man City": ("Newcastle United", "Manchester City"),
        "Toronto Maple Leafs at Montreal Canadiens": ("Montreal Canadiens", "Toronto Maple Leafs"),
        "Patriots at Jets": ("New York Jets", "New England Patriots"),
    }
    assert "Matched: 4 of 5 (80%)" in text and "Not compared: 1 " in text
    assert "Bears at Packers" in text.split("Not in the calendar")[1]

    # From the command line.
    monkeypatch.setattr(fixtures_cli.sports, "build", lambda s: hub)
    assert fixtures_cli.main([]) == 0
    assert "Matched: 4 of 5 (80%)" in capsys.readouterr().out
    assert fixtures_cli.main(["fetch"]) == 1 and "SPORTSDB_KEY" in capsys.readouterr().out
    assert fixtures_cli.main(["nonsense"]) == 2
