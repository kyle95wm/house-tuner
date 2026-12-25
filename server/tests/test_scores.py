"""Badges, team names and live scores on the sports screens (web player and TV app)."""
import asyncio
import time

import httpx
import pytest

from app import badges, fixtures, scores, sports
from app.config import get_settings
from app.db import get_engine, session_scope
from app.models import Fixture

from .test_slots import pair

KEY = "sekrit987"
NOW = 1_800_000_000
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 50
ART = "https://r2.thesportsdb.com/images/media/team/badge/"


@pytest.fixture
def keyed(client, monkeypatch):
    monkeypatch.setenv("SPORTSDB_KEY", KEY)
    get_settings.cache_clear()
    return client


def fx(home="Atlanta Hawks", away="Detroit Pistons", start=NOW, fid="77", sport="Basketball", league="NBA", **k):
    return Fixture(id=fid, day="2027-01-15", start=start, sport=sport, league=league, league_id="", home=home, away=away,
                   home_id="1", away_id="2", home_badge=ART + "h.png", away_badge=ART + "a.png", postponed=True, **k)


def showing(start, hours=3, channel=1):
    return {"channel_id": channel, "start": start, "stop": start + hours * 3600, "title": "x", "live": False, "guide": True}


def game(a="Pistons", b="Hawks", league="nba", sport="Basketball", airings=None, **k):
    airings = airings or [showing(NOW)]
    name = dict(sports.league_choices())[league]
    return {"id": "g", "teams": [a, b], "title": f"{a} at {b}", "heading": "", "league": league, "league_name": name,
            "sport": sport, "start": airings[0]["start"], "stop": airings[0]["stop"], "airings": airings, "more": 0, **k}


def web(*games, stored=None, hidden=frozenset()):
    return fixtures.for_web({"games": list(games), "leagues": [], "teams": []}, stored or [fx()], hidden)


# ---- names, leagues and which showing is live ----------------------------------------


def test_names_go_in_the_guides_order(client):
    data, windows = web(game())
    g = data["games"][0]
    assert [x["name"] for x in g["sides"]] == ["Detroit Pistons", "Atlanta Hawks"]
    assert g["title"] == "Pistons at Hawks" and g["teams"] == ["Pistons", "Hawks"]  # following still goes by these
    assert (g["airings"][0]["event"], g["airings"][0]["away_first"]) == ("77", True)
    assert windows == {"77": (NOW, NOW + 3 * 3600)}
    g = web(game("Hawks", "Pistons"))[0]["games"][0]
    assert [x["name"] for x in g["sides"]] == ["Atlanta Hawks", "Detroit Pistons"] and not g["airings"][0]["away_first"]
    assert "postponed" not in str(data).lower()


def test_a_repeat_has_no_event(client):
    live, again = showing(NOW), showing(NOW + 6 * 3600, channel=2)
    data, windows = web(game(airings=[live, again]))
    assert [x.get("event") for x in data["games"][0]["airings"]] == ["77", None]
    assert windows["77"][1] == live["stop"]
    # Once only the repeat is left: still the team's names, but no event.
    data, windows = web(game(airings=[again]))
    assert data["games"][0]["sides"] and "event" not in data["games"][0]["airings"][0] and windows == {}


def test_unmatched_games_stay_as_they_are(client):
    g = game("Bulls", "Heat")
    data = {"games": [g], "leagues": [], "teams": []}
    assert fixtures.for_web(data, [fx()]) == (data, {})
    assert web(game(), {**g, "id": "h"})[0]["games"][1] == g | {"id": "h"}


def test_other_sports_get_the_calendars_league(client):
    def other(league, hidden=frozenset(), **k):
        g = game("Detroit Pistons", "Atlanta Hawks", "other", "", **k)
        return web(g, stored=[fx(league=league)], hidden=hidden)[0]
    d = other("Adriatic ABA League 2")
    assert (d["games"][0]["league"], d["games"][0]["league_name"]) == ("other", "Adriatic ABA League 2")
    d = other("NBA")
    assert (d["games"][0]["league"], d["games"][0]["sport"]) == ("nba", "Basketball")
    assert d["leagues"] == [{"id": "nba", "name": "NBA", "count": 1}]
    # A league the household hid stays hidden, but not a followed team's game.
    assert other("NBA", {"nba"})["games"] == []
    assert len(other("NBA", {"nba"}, mine=[1])["games"]) == 1


# ---- badges --------------------------------------------------------------------------


def fetch_badges(answer):
    asked = []

    def handler(req):
        asked.append(str(req.url))
        return answer
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await badges.fetch_waiting(c)
    return asyncio.run(go()), asked


def test_badges_are_fetched_once_and_served_from_here(admin):
    assert badges.get("1", ART + "h.png") == ""
    assert fetch_badges(httpx.Response(200, content=PNG)) == (1, [ART + "h.png/tiny"])
    name = badges.get("1", ART + "h.png")
    assert name and not badges._waiting
    r = admin.get(f"/watch/api/sports/badges/{name}")
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"] == "image/png"
    for bad in ("nope.png", "1-0123456789.png", "..%2Fsession.key"):
        assert admin.get(f"/watch/api/sports/badges/{bad}").status_code == 404
    assert badges.get("1", ART + "new.png") == ""  # a new picture is fetched afresh


@pytest.mark.parametrize("answer", [httpx.Response(500), httpx.Response(200, content=b"<html>"),
                                    httpx.Response(200, content=PNG + b"x" * badges.MAX_BYTES)])
def test_a_badge_that_fails_is_left_out(client, answer):
    badges.get("1", ART + "h.png")
    assert fetch_badges(answer)[0] == 0
    assert badges.get("1", ART + "h.png") == "" and not badges._waiting  # not again for hours


def test_badges_only_come_from_the_calendars_site(client):
    for url in ("http://r2.thesportsdb.com/a.png", "https://evil.example/a.png", "https://notthesportsdb.com/a.png", ""):
        assert badges.get("1", url) == ""
    assert badges.get("../x", ART + "h.png") == "" and not badges._waiting


def test_badges_need_signing_in(client):
    assert client.get("/watch/api/sports/badges/1-0123456789.png").status_code != 200
    assert client.get("/watch/api/sports/scores").status_code != 200


# ---- scores --------------------------------------------------------------------------


def row(status="Q3", home="80", away="102", updated="2027-01-15T08:00:00", eid="77"):
    return {"idEvent": eid, "intHomeScore": home, "intAwayScore": away, "strStatus": status, "updated": updated}


def test_reading_scores():
    def one(**k):
        return scores.parse({"livescore": [row(**k)]}).get("77")
    assert one() == {"home": 80, "away": 102, "label": "Quarter 3", "updated": NOW}
    assert one(updated="2027-01-15 08:00:00")["updated"] == NOW
    for status, label in {"HT": "Half-time", "BT": "Break", "P2": "Period 2", "1H": "1st half", "IN7": "Inning 7",
                          "FT": "Final", "AOT": "Final"}.items():
        assert one(status=status)["label"] == label
    for status in ("NS", "PST", "POST", "CANC", "ABD", "SUSP", "", "huh"):
        assert one(status=status) is None
    assert one(home=None) is None and one(away="") is None and one(home="4/120") is None and one(updated="") is None
    assert scores.parse({"livescore": None}) == {}
    for bad in (None, [], {}, {"livescore": "no"}):
        with pytest.raises(fixtures.FetchError):
            scores.parse(bad)


def tick(now, answer=None):
    asked = []

    def handler(req):
        assert str(req.url) == scores.URL and req.headers["x-api-key"] == KEY
        asked.append(1)
        if isinstance(answer, Exception):
            raise answer
        return answer or httpx.Response(200, json={"livescore": [row()]})
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await scores.tick(c, now)
    asyncio.run(go())
    return len(asked)


def test_asks_only_when_a_game_is_on_and_a_browser_wants_scores(keyed):
    assert tick(NOW) == 0
    scores.current(NOW)
    assert tick(NOW) == 0  # nothing on
    scores.note({"77": (NOW + 60, NOW + 7200)}, NOW)
    assert tick(NOW) == 0  # not yet
    assert scores.current(NOW + 60) == {"scores": {}, "waiting": True}
    assert tick(NOW + 60) == 1
    assert scores.current(NOW + 61) == {"scores": {"77": {"home": 80, "away": 102, "label": "Quarter 3"}}, "waiting": False}
    assert tick(NOW + 179) == 0 and tick(NOW + 180) == 1  # every two minutes
    assert tick(NOW + 60 + 600) == 0  # nobody has asked for a while
    scores.current(NOW + 7200)
    assert tick(NOW + 7200) == 0  # over


def test_old_scores_go_and_failures_are_quiet(keyed, caplog):
    scores.note({"77": (NOW, NOW + 7200)}, NOW)
    scores.current(NOW)
    tick(NOW)
    for i, bad in enumerate((httpx.ConnectError(f"no {KEY}"), httpx.Response(500), httpx.Response(200, text="huh"),
                             httpx.Response(200, json=[]))):
        t = NOW + 120 * (i + 1)
        assert scores.current(t)["scores"]  # the last ones stay a while
        assert tick(t, bad) == 1
    assert scores.current(NOW + scores.STALE_S)["scores"] == {}
    assert len([r for r in caplog.records if r.name == "housetuner.scores"]) == 1 and KEY not in caplog.text


def test_a_game_not_on_a_live_showing_has_no_score(keyed):
    scores.note({"78": (NOW, NOW + 7200)}, NOW)
    scores.current(NOW)
    tick(NOW)
    assert scores.current(NOW)["scores"] == {}


# ---- the page's list -----------------------------------------------------------------


def test_the_list_with_and_without_a_key(admin, monkeypatch):
    now = int(time.time())
    listing = {"built": now, "now": now, "leagues": [{"id": "nba", "name": "NBA", "count": 1}], "teams": [],
               "games": [game(airings=[showing(now - 60)])]}
    monkeypatch.setattr(sports, "for_owner", lambda *a, **k: listing)
    with session_scope() as s:
        s.add(fx(start=now))
    assert admin.get("/watch/api/sports").json() == listing  # no key: as it always was
    assert admin.get("/watch/api/sports/scores").json() == {"scores": {}, "waiting": False}
    monkeypatch.setenv("SPORTSDB_KEY", KEY)
    get_settings.cache_clear()
    got = admin.get("/watch/api/sports").json()
    assert got["scores"] is True and got["games"][0]["sides"][0]["name"] == "Detroit Pistons"
    assert admin.get("/watch/api/sports/scores").json()["waiting"] is True
    # Something going wrong with the extras leaves the plain list.
    monkeypatch.setattr(fixtures, "for_web", lambda *a: 1 / 0)
    assert admin.get("/watch/api/sports").json() == listing
    # The backup: none of it.
    monkeypatch.setenv("ROLE", "standby")
    get_settings.cache_clear()
    assert not scores.available()


def test_the_tvs_get_it_when_they_ask(admin, monkeypatch):
    tv = pair(admin, 1, "Lounge", 50)
    now = int(time.time())
    later = [showing(now + (6 + i) * 3600, channel=2 + i) for i in range(4)]
    listing = {"built": now, "now": now, "leagues": [{"id": "nba", "name": "NBA", "count": 1}], "teams": [],
               "games": [game(airings=[showing(now - 60), *later])]}
    real = sports.best_few
    monkeypatch.setattr(sports, "for_owner", lambda s, o, u=None, n=None: real(listing, n) if n else listing)
    with session_scope() as s:
        s.add(fx(start=now))

    def get(path):
        return admin.get(f"/api/v1/sports{path}", headers=tv).json()
    plain = get("?airings=3")
    assert (len(plain["games"][0]["airings"]), plain["games"][0]["more"]) == (3, 2)
    assert get("?airings=3&calendar=1") == plain  # no key
    monkeypatch.setenv("SPORTSDB_KEY", KEY)
    get_settings.cache_clear()
    assert get("?airings=3") == plain  # an older app: as it always was
    got = get("?airings=3&calendar=1")
    g = got["games"][0]
    assert got["scores"] and [x["name"] for x in g["sides"]] == ["Detroit Pistons", "Atlanta Hawks"]
    assert (len(g["airings"]), g["more"], g["airings"][0]["event"]) == (3, 2, "77")
    assert get("/scores") == {"scores": {}, "waiting": True}

    badges.get("1", ART + "h.png")
    fetch_badges(httpx.Response(200, content=PNG))
    name = badges.get("1", ART + "h.png")
    assert admin.get(f"/api/v1/sports/badges/{name}", headers=tv).content == PNG
    assert admin.get("/api/v1/sports/badges/9-0123456789.png", headers=tv).status_code == 404
    for path in (f"/badges/{name}", "/scores"):  # only for the house's TVs
        assert admin.get(f"/api/v1/sports{path}").status_code == 401


def test_an_older_database_gets_the_badge_columns(client):
    from app.db import init_db
    with get_engine().begin() as c:
        c.exec_driver_sql("ALTER TABLE fixtures DROP COLUMN home_badge")
        c.exec_driver_sql("ALTER TABLE fixtures DROP COLUMN away_badge")
        c.exec_driver_sql("INSERT INTO fixtures (id, day, start, sport, league_id, league, home_id, home, away_id, away, postponed)"
                          " VALUES ('1', '2027-01-15', 1, '', '', '', '', 'A', '', 'B', 0)")
        c.exec_driver_sql("PRAGMA user_version=17")
    init_db()
    with session_scope() as s:
        assert [f.home_badge for f in fixtures.load(s)] == [""]
