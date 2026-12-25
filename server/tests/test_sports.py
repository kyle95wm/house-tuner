"""The sports hub: games found in the guide and in one-game channels' names, grouped."""
import asyncio
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from app import sports
from app.db import session_scope
from app.epg import ingest, store
from app.epg.xmltv import Programme
from app.models import FavGroup, FavGroupChannel, FavTeam, SourceChannel
from app.streams import health

from .conftest import XTREAM_SOURCE, csrf_of
from .test_lineup import channel_id
from .test_slots import pair

ET = ZoneInfo("America/New_York")


def test_matchups_from_guide_titles():
    m = sports.matchup("NHL Hockey - Boston Bruins at Carolina Hurricanes")
    assert (m.heading, m.label, m.teams) == ("NHL Hockey", "Boston Bruins at Carolina Hurricanes",
                                            ("Boston Bruins", "Carolina Hurricanes"))
    m = sports.matchup("NFL : Week 14: Broncos @ Jets ᴸᶦᵛᵉ")
    assert m.teams == ("Broncos", "Jets") and m.heading == "NFL : Week 14"
    # The language isn't part of the team's name, but "Español" can be.
    for title in ("En Español-San Antonio Spurs vs New York Knicks ᴸᶦᵛᵉ", "NBA: En Español - San Antonio Spurs vs New York Knicks",
                  "En Español San Antonio Spurs vs New York Knicks", "In Spanish: San Antonio Spurs vs New York Knicks"):
        assert sports.matchup(title).teams == ("San Antonio Spurs", "New York Knicks"), title
    assert sports.matchup("Español vs Unión Española").teams == ("Español", "Unión Española")
    m = sports.matchup("Women's Big Bash - Final: Sydney Sixers v Perth Scorchers")
    assert m.teams == ("Sydney Sixers", "Perth Scorchers")
    m = sports.matchup("One-Day International Cricket - 1st ODI: India v Sri Lanka ᴸᶦᵛᵉ")
    assert m.teams == ("India", "Sri Lanka")
    m = sports.matchup("Cricket : New Zealand vs India: 1st Test, Day 4")
    assert m.teams == ("New Zealand", "India")
    assert sports.matchup("NCAA Women`s Basketball: STO vs #7 LSU").teams == ("STO", "LSU")
    assert sports.matchup("Jacksonville Jaguars (MNF) v Pittsburgh Steelers").teams == ("Jacksonville Jaguars", "Pittsburgh Steelers")
    assert sports.matchup("India v Sri Lanka G1").teams == ("India", "Sri Lanka")
    m = sports.matchup("Serie A 2026/27 E72 -Lazio v Roma")
    assert m.teams == ("Lazio", "Roma") and m.heading == "Serie A 2026/27 E72"
    several = sports.matchup("NHL: CGY vs BUF • LA vs DET")
    assert several.teams == () and several.label == "CGY vs BUF • LA vs DET"
    # Not games.
    assert sports.matchup("News 9 @ 5a") is None
    assert sports.matchup("Fox News at Night", at_ok=False) is None
    assert sports.matchup("TBA at TBA") is None
    assert sports.matchup("Next Game: NHL Hockey on 2026-12-15 at 07:00PM EST") is None


def test_which_programmes_are_games():
    game = sports.classify("NHL Hockey - Anaheim Ducks at Toronto Maple Leafs", "", "Sports", "")
    assert game and game[1][0] == "nhl" and game[2] is False
    assert sports.classify("Arsenal vs. Bournemouth ᴸᶦᵛᵉ", "", "", "Sports | Premier League")[2] is True
    # The guide says it's something else, or it's a show about games, or a replay.
    assert sports.classify("Kings vs. Queens - S08E09", "", "Series", "Sports") is None
    assert sports.classify("CBS 19 News at 10", "", "News", "") is None
    assert sports.classify("Premier League Highlights: Arsenal v Spurs", "", "Sports", "") is None
    assert sports.classify("Upcoming: ESPN+: Utah Tech vs Colorado", "", "", "US ESPN+") is None
    assert sports.classify("All-Time Games : 1999: Montreal Expos at New York Yankees", "", "", "Sports") is None
    assert sports.classify("Ipswich v Newcastle Hls", "", "Sports", "") is None
    assert sports.classify("No Game Today", "", "Sports", "") is None
    assert sports.classify("NHL: CGY vs BUF • LA vs DET", "", "", "US ESPN+") is None
    # "v" with nothing saying it's sport: a film, not a game.
    assert sports.classify("Batman v Superman", "", "", "Movies") is None
    # The league from the channel when the title doesn't say.
    assert sports.classify("Manchester City v Chelsea", "", "", "UK", "UK SKY SPORTS PREMIER LEAGUE")[1][0] == "epl"
    # A race or a round without two sides, when a league is named.
    race = sports.classify("Formula 1 - Abu Dhabi Grand Prix ᴸᶦᵛᵉ", "", "Sports", "")
    assert race and race[1][0] == "f1" and race[0].teams == ()
    # Basketball's Champions League isn't soccer's.
    bcl = sports.classify("Basketball Champions League | Cholet vs Hapoel Holon ᴸᶦᵛᵉ", "", "", "")
    assert bcl[1] == ("bcl", "Basketball Champions League", "Basketball") and bcl[0].teams == ("Cholet", "Hapoel Holon")
    assert sports.classify("UEFA Champions League: Arsenal v Bayern", "", "Sports", "")[1][0] == "ucl"
    assert sports.classify("CAF Champions League: MC Alger v Zamalek", "", "Sports", "")[1][0] == "soccer"


def test_leagues_with_names_alike():
    def league(title, category="Sports", channel=""):
        return sports.classify(title, "", category, "", channel)[1][0]

    assert league("Premier League - Brentford v Newcastle United") == "epl"
    assert league("Canadian Premier League Soccer - Forge FC at Atlético Ottawa") == "soccer"
    assert league("Under 18 Premier League - Manchester United U18 v Leicester City U18") == "soccer"
    assert league("Indian Premier League: Mumbai v Chennai") == "cricket"
    assert league("Volleyball Champions League - Marathas vs. Spikers") == "other"
    assert league("UEFA Women's Champions League Soccer - Internazionale vs. Arsenal") == "womens-soccer"
    assert league("League One Volleyball : LOVB Madison at LOVB Atlanta") == "other"
    assert league("Japan Rugby League One - Division 1: D-Rocks v Honda Heat") == "rugby"
    assert league("RFL Women's Super League - Grand Final: Wigan Warriors v York Valkyrie") == "rugby"
    assert league("High School Baseball - Tournament: Damien vs. Honokaai") == "other"
    assert league("MLB Baseball - Rockies at Dodgers") == "mlb"
    assert league("Major League Table Tennis - Atlanta Blazers vs. Portland Paddlers") == "other"
    # The title's sport wins over the channel's.
    assert league("Women's College Volleyball - Louisville vs. Pitt", channel="NFL Network") == "other"
    # Without two sides, a league the hub knows must be named.
    assert sports.classify("Women's College Volleyball : Championship", "", "Sports", "") is None


def test_an_event_in_a_channels_name_is_not_the_channels_league():
    n = sports._lasting_name
    assert n("ESPN+ B 248: 14:00 NFL Network: MNF Playbook 12-22") == "ESPN+ B 248"
    assert n("(TSN+ 021) | LaLiga 2") == "(TSN+ 021)"
    assert n("NFL C 03:") == "NFL C 03"
    for name in ("NHL ANAHEIM DUCKS", "UK SKY SPORTS PREMIER LEAGUE", "4K: Sky Sport 1 (NZ)", "NBA TV", "US UFC 24/7"):
        assert n(name) == name


DEC = int(datetime(2026, 12, 23, 0, 40, tzinfo=ET).timestamp())


def _shown(title, when=DEC, subtitle="", category="Sports"):
    return sports.classify(title, subtitle, category, "Sports", "", when) is not None


def test_old_games_are_left_out():
    for title in (
        "MLB Baseball : 1960 World Series, Game 7: New York Yankees at Pittsburgh Pirates",
        "The Premier League's Greatest Games - 2012: Chelsea v Manchester United",
        "Premier League Archive - Crystal Palace v Liverpool (3-3)",
        "EFL Cup - 2012 Final: Liverpool v Cardiff City",
        "Scottish Premiership Football - 2016/17: Celtic v Rangers",
        "Bundesliga Basketball - 2025-26: Rasta Vechta vs. Bamberg Baskets",
        "Betway Prem 24/25: Pirates v Gallants",
        "Dolphins vs. Patriots | Week 14, 2003",
        "Nadal v Djokovic - London 2015 Round Robin",
        "AO99 Women's Final - Hingis v Mauresmo", "AO26 Men's Third Round - Sinner v Spizzirri",
        "San Diego State vs. #17 Boise State (11/21/26)",
        "College Football - 2026: BYU at UCF",  # this year's, but a rerun
        "NRL - R25 Storm v Panthers", "AFL - Round 6 Sydney v GWS",  # months after their seasons
        "FIFA World Cup 2026 - Final: Spain vs. Argentina",
        "LaLiga Mini - Barcelona vs Real Sociedad", "A-League: Mini Match : Mini Match: Adelaide United V Newcastle Jets",
        "NASCAR vs. Box Office Bombs - S04E13", "Darts Gold - 2012 PDC World Darts Championship: Part v Wade",
    ):
        assert not _shown(title), title
    assert not _shown("Boxing", subtitle="2022: Claressa Shields vs Savannah Marshall")


def test_games_of_now_are_not_taken_for_old_ones():
    for title in (
        "PL 26/27: Man City v Hull", "LALIGA EA SPORTS 2026/2027 MD17 - Sevilla FC vs Racing Club",
        "Top 14 - Stade Français Paris v Stade Toulousain", "World Darts Championship 2026/27",
        "2026 FIBA 3x3 AmeriCup - Men's Final: United States vs. Canada",
        "2027 IIHF World Junior Championship - Pre-Tournament: Canada U20 vs. Sweden U20",
        "Tennis: ATP Rio Open 2026 - Final",
        "Soccer: Sabah 1975 v Pahang", "Serie B - Como 1907 v Palermo",
        "Utah State vs. San Diego State (12/20/26)", "Soccer: Ajax v PSV 12/13",
        "NFL Football - Denver Broncos at Las Vegas Raiders",
    ):
        assert _shown(title), title
    # Marked live, whatever else it says.
    assert _shown("NRL - R25 Storm v Panthers ᴸᶦᵛᵉ") and _shown("Boxing 2025: Shields v Marshall ᴸᶦᵛᵉ")


def test_old_depends_on_the_date():
    at = lambda *a: int(datetime(*a, 12, tzinfo=ET).timestamp())  # noqa: E731
    assert _shown("NRL - R25 Storm v Panthers", at(2027, 8, 20))
    assert _shown("MLB Baseball - Rockies at Dodgers", at(2026, 10, 28))
    assert _shown("AO27 Men's Final - Sinner v Alcaraz", at(2027, 1, 31))
    # Last season's finals in the new year, and a season until its summer.
    assert _shown("College Football 2026 Championship: Texas v Ohio State", at(2027, 1, 18))
    assert not _shown("College Football 2026 Championship: Texas v Ohio State", at(2027, 3, 2))
    assert _shown("PL 26/27: Man City v Hull", at(2027, 5, 20))
    assert not _shown("PL 26/27: Man City v Hull", at(2027, 8, 2))


def test_channels_of_old_fights_are_left_out(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    assert asyncio.run(ingest.refresh_guide(1))[0]
    now = int(time.time())
    with session_scope() as s:
        # The same channel under two names, sharing a guide.
        for c, name in zip(s.query(SourceChannel).order_by(SourceChannel.id).limit(2), ("UFC Channel", "US UFC 24/7")):
            c.name, c.epg_id, c.epg_source_id = name, "fights", None
    store.build(1, [
        Programme("fights", now - 60, now + 3600, "UFC 136: Stipe Miocic vs. Joey Beltran", category="Sports"),
        Programme("fights", now + 3600, now + 7200, "UFC 332: Jones vs. Aspinall ᴸᶦᵛᵉ", category="Sports"),
    ])
    with session_scope() as s:
        assert [g["title"] for g in sports.build(s)["games"]] == ["Jones v Aspinall"]


def test_nhl_games_listed_as_plain_hockey():
    def league(title, subtitle="", category="Sports", channel_category="", channel=""):
        return sports.classify(title, subtitle, category, channel_category, channel)[1][0]

    assert league("Hockey: Blues vs Panthers (Panthers Broadcast)") == "nhl"
    assert league("Hockey: St. Louis Blues vs Montréal Canadiens") == "nhl"
    assert league("NY Rangers at LA Kings", category="Hockey") == "nhl"
    # Both full names are enough, even when nothing says hockey.
    assert league("Dallas Stars vs Winnipeg Jets") == "nhl"
    assert league("Kings vs Panthers") == "other"
    # Other leagues' teams, some with an NHL team's name.
    assert league("Hockey: Belleville Senators vs Abbotsford Canucks") == "hockey"
    assert league("AHL Hockey: Senators vs Canucks") == "hockey"
    assert league("Hockey: Senators vs Canucks", "AHL on TSN") == "hockey"
    assert league("Hockey: Toronto vs Montreal") == "hockey"
    assert league("Hockey: Boston Bruins vs Team Sweden") == "hockey"
    assert league("NFL: New York Jets at Carolina Panthers") == "nfl"


def test_nhl_teams_get_their_full_names():
    m = sports.classify("Hockey: Stars @ Jets", "", "Sports", "")[0]
    assert (m.label, m.teams) == ("Dallas Stars at Winnipeg Jets", ("Dallas Stars", "Winnipeg Jets"))


def test_a_game_is_nhl_when_one_channel_says_so(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    assert asyncio.run(ingest.refresh_guide(1))[0]
    now = int(time.time())
    with session_scope() as s:
        chans = s.query(SourceChannel).order_by(SourceChannel.id).limit(2).all()
        for i, c in enumerate(chans):
            c.epg_id, c.epg_source_id = f"hockey{i}", None
    db = sqlite3.connect(store.guide_path(1))
    for i, title in enumerate(("Hockey: Utah vs Vancouver", "Hockey: Mammoth vs Canucks")):
        db.execute("INSERT INTO p (channel, start, stop, title, subtitle, category) VALUES (?, ?, ?, ?, '', 'Sports')",
                   (f"hockey{i}", now - 60 + i, now + 7200, title))
    db.commit()
    db.close()
    with session_scope() as s:
        game = next(g for g in sports.build(s)["games"] if "Utah" in g["title"])
    assert game["league"] == "nhl" and len(game["airings"]) == 2


def test_times_in_channel_names():
    now = int(datetime(2026, 12, 13, 9, 0, tzinfo=ET).timestamp())
    at = lambda *a: int(datetime(*a, tzinfo=ET).timestamp())  # noqa: E731
    assert sports.name_event("NFL SD 10: Chargers vs. Raiders (12.13 4:05 PM ET)", now) == (at(2026, 12, 13, 16, 5), "Chargers vs. Raiders")
    assert sports.name_event("NCAAB 14: Johnson C. Smith vs. Charlotte @ 13 Dec 03:00 PM ET", now)[0] == at(2026, 12, 13, 15, 0)
    assert sports.name_event("ESPN+ 90: Loyola Marymount vs. Long Beach State @ Dec 13 5:00PM ET", now) == (
        at(2026, 12, 13, 17, 0), "Loyola Marymount vs. Long Beach State")
    assert sports.name_event("(Fanatiz 008) | Porto vs Estrela (2026-12-13 15:30:00)", now) == (at(2026, 12, 13, 15, 30), "Porto vs Estrela")
    assert sports.name_event("ESPN+ B 360: 18:00 ESPN+: Utah Tech vs Colorado 12-15", now) == (
        at(2026, 12, 15, 18, 0), "ESPN+: Utah Tech vs Colorado")
    # Early January, seen in December, is next year.
    assert sports.name_event("PARAMOUNT B 054: 08:50 Torino vs Venezia 01-02", now)[0] == at(2027, 1, 2, 8, 50)
    assert sports.name_event("Sky Sports Main Event", now) is None


def test_same_team():
    assert sports.same_team("Steelers", "Pittsburgh Steelers")
    assert sports.same_team("MNF Steelers", "Pittsburgh Steelers")
    assert sports.same_team("Réal Bamako", "Real Bamako")
    assert not sports.same_team("Manchester City", "Manchester United")
    assert not sports.same_team("Sydney FC", "Western Sydney Wanderers FC")
    assert sports.same_team("Wanderers", "Western Sydney Wanderers")
    assert sports.same_team("Sri Lanka", "Sri Lanka Women")


def _found(channel, start, a, b, live=False):
    return sports.Found(channel, start, start + 3600, f"{a} v {b}", "", f"{a} v {b}", (a, b), ("nfl", "NFL", "Football"), live, True)


def test_grouping():
    games = sports.group([
        _found(1, 1000, "Pittsburgh Steelers", "Jacksonville Jaguars"),
        _found(2, 1900, "Jaguars", "Steelers"),  # the other way round, a little later
        _found(3, 30000, "Steelers", "Jaguars"),  # a replay that night
        _found(4, 1000, "Sheffield Steelers", "Dundee Stars"),
    ])
    assert [len(g.airings) for g in games] == [3, 1]


def _provider_with_event_channel(provider, start: int):
    t = datetime.fromtimestamp(start, ET)
    name = f"NFL 01: Falcons vs. Browns ({t.month}.{t.day} {t.strftime('%I:%M %p')} ET)"
    provider.streams.append({"stream_id": 301, "name": name, "stream_icon": "", "epg_channel_id": "",
                             "category_id": "2", "tv_archive": 0, "tv_archive_duration": 0})
    provider.streams.append({"stream_id": 302, "name": "NFL 02: Old Game vs. Older Game (1.5 1:00 PM ET)",
                             "stream_icon": "", "epg_channel_id": "", "category_id": "2",
                             "tv_archive": 0, "tv_archive_duration": 0})


def test_hub_lists_games_on_now_and_coming_up(admin, provider):
    now = int(time.time())
    kickoff = now - now % 300 + 2 * 3600
    _provider_with_event_channel(provider, kickoff)
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    tv = pair(admin, 1, "Lounge", 50)
    assert asyncio.run(ingest.refresh_guide(1))[0]
    store.build(1, [
        Programme("sport-x", now - 1800, now + 5400, "Six Nations Rugby: England v France ᴸᶦᵛᵉ", category="Sports"),
        Programme("sport-x", kickoff, kickoff + 3 * 3600, "NFL Football - Atlanta Falcons at Cleveland Browns ᴸᶦᵛᵉ",
                  category="Sports"),
        Programme("sport-x", kickoff + 4 * 3600, kickoff + 7 * 3600, "NFL Football - Atlanta Falcons at Cleveland Browns",
                  category="Sports"),
        Programme("sport-x", now + 30 * 3600, now + 31 * 3600, "Premier League Highlights", category="Sports"),
        Programme("sport-x", now + 60 * 3600, now + 62 * 3600, "Arsenal v Chelsea", category="Sports"),  # too far ahead
        Programme("news1.test", now - 600, now + 3000, "News at 10", category="News"),
        Programme("news1.test", now + 3000, now + 6000, "Kings vs. Queens", category="Series"),
    ])

    r = admin.get("/api/v1/sports", headers=tv)
    assert r.status_code == 200
    data = r.json()
    titles = [g["title"] for g in data["games"]]
    assert titles == ["England v France", "Atlanta Falcons at Cleveland Browns"]  # on now first
    rugby, nfl = data["games"]
    assert rugby["league"] == "rugby" and rugby["live"] and rugby["start"] < data["now"]
    # The guide's game and the one-game channel are one entry; the replay is another airing.
    sports_one, event = channel_id("201"), channel_id("301")
    assert [(a["channel_id"], a["start"]) for a in nfl["airings"]] == [
        (sports_one, kickoff), (event, kickoff), (sports_one, kickoff + 4 * 3600)]
    assert nfl["airings"][0]["live"] and not nfl["airings"][2]["live"] and not nfl["airings"][1]["guide"]
    assert nfl["league"] == "nfl" and nfl["heading"] == "NFL Football"
    assert {"id": "nfl", "name": "NFL", "count": 1} in data["leagues"]
    assert "number" not in nfl["airings"][0]  # the TVs show no channel numbers

    # An excluded channel's games go.
    with session_scope() as s:
        s.get(SourceChannel, sports_one).excluded = True
    data = admin.get("/api/v1/sports", headers=tv).json()
    assert [g["title"] for g in data["games"]] == ["Falcons v Browns"]
    assert [a["channel_id"] for a in data["games"][0]["airings"]] == [event]


def test_hub_needs_a_device_and_the_web_player_gets_it_too(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    assert admin.get("/api/v1/sports").status_code == 401
    admin.csrf = csrf_of(admin, "/admin/settings")
    r = admin.get("/watch/api/sports")
    assert r.status_code == 200 and r.json()["games"] == []


def _game(*teams, sport="Hockey"):
    return {"teams": list(teams), "sport": sport}


def test_following_a_team():
    assert sports.follows("Edmonton Oilers", "Hockey", _game("Oilers", "Canadiens"))
    assert sports.follows("Oilers", "Hockey", _game("Montreal Canadiens", "Edmonton Oilers"))
    assert sports.follows("Oilers", "Hockey", _game("Oilers", "Canadiens", sport=""))  # "Other sports"
    assert not sports.follows("New York Rangers", "Hockey", _game("Rangers", "Celtic", sport="Soccer"))
    # "United" alone isn't Manchester United; "Man United" is.
    assert not sports.follows("Manchester United", "Soccer", _game("United", "Sunderland", sport="Soccer"))
    assert sports.follows("Manchester United", "Soccer", _game("Manchester United", "Chelsea", sport="Soccer"))
    assert not sports.follows("Oilers", "Hockey", _game())
    # In a game of an unknown sport, a city alone isn't the team: Toronto FC, the Raptors...
    assert not sports.follows("Toronto Maple Leafs", "Hockey", _game("Toronto", "Shibuya", sport=""))
    assert sports.follows("Toronto Maple Leafs", "Hockey", _game("Maple Leafs", "Wild", sport=""))
    assert sports.follows("Toronto Maple Leafs", "Hockey", _game("Toronto Maple Leafs", "Wild", sport=""))
    assert sports.follows("Toronto Maple Leafs", "Hockey", _game("Toronto", "Minnesota Wild", sport="Hockey"))


def test_followed_teams_and_favourite_channels_come_first(admin, provider):
    now = int(time.time())
    kickoff = now - now % 300 + 2 * 3600
    _provider_with_event_channel(provider, kickoff)
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    tv = pair(admin, 1, "Lounge", 50)
    assert asyncio.run(ingest.refresh_guide(1))[0]
    store.build(1, [
        Programme("sport-x", now - 1800, now + 5400, "Six Nations Rugby: England v France", category="Sports"),
        Programme("sport-x", kickoff, kickoff + 3 * 3600, "NFL Football - Atlanta Falcons at Cleveland Browns",
                  category="Sports"),
    ])
    assert admin.get("/api/v1/sports", headers=tv).json()["teams"] == []

    r = admin.post("/api/v1/sports/teams", json={"name": "Cleveland Browns", "sport": "Football"}, headers=tv)
    assert r.status_code == 200
    team = r.json()["id"]
    # Following it again (or by another listing's spelling) changes nothing.
    assert admin.post("/api/v1/sports/teams", json={"name": "Cleveland  Browns", "sport": "Football"}, headers=tv).json()["id"] == team
    assert admin.post("/api/v1/sports/teams", json={"name": " ", "sport": ""}, headers=tv).status_code == 400

    # The household's favourite channels come first in each game.
    event = channel_id("301")
    with session_scope() as s:
        main = s.query(FavGroup).filter_by(builtin="favourites").one_or_none()
        if main is None:
            main = FavGroup(name="Favourites", builtin="favourites")
            s.add(main)
            s.flush()
        s.add(FavGroupChannel(group_id=main.id, channel_id=event))

    data = admin.get("/api/v1/sports", headers=tv).json()
    assert data["teams"] == [{"id": team, "name": "Cleveland Browns", "sport": "Football"}]
    rugby, nfl = data["games"]
    assert rugby.get("mine") is None and nfl["mine"] == [team]
    assert [(a["channel_id"], a["fav"]) for a in nfl["airings"]] == [(event, True), (channel_id("201"), False)]

    # The web player sees the same, and follows and unfollows the same way.
    admin.csrf = csrf_of(admin, "/admin/settings")
    web = admin.get("/watch/api/sports").json()
    assert web["teams"] == data["teams"] and web["games"][1]["mine"] == [team]
    assert admin.post("/watch/api/sports/teams", json={"name": "France", "sport": "Rugby"}).status_code == 400  # no CSRF
    r = admin.post("/watch/api/sports/teams", json={"name": "France", "sport": "Rugby"}, headers={"X-CSRF": admin.csrf})
    france = r.json()["id"]
    assert admin.get("/api/v1/sports", headers=tv).json()["games"][0]["mine"] == [france]
    assert admin.delete(f"/watch/api/sports/teams/{france}", headers={"X-CSRF": admin.csrf}).status_code == 200

    # Someone else's team can't be removed from here.
    with session_scope() as s:
        theirs = FavTeam(user_id=1, name="Arsenal", sport="Soccer")
        s.add(theirs)
        s.flush()
        theirs_id = theirs.id
    assert admin.delete(f"/api/v1/sports/teams/{theirs_id}", headers=tv).status_code == 404
    assert admin.delete(f"/api/v1/sports/teams/{team}", headers=tv).status_code == 200
    assert admin.get("/api/v1/sports", headers=tv).json()["teams"] == []


def test_channel_countries():
    c = sports.country_of
    assert c("UK SKY SPORTS ACTION", "") == "UK"
    assert c("Sky Sports Football", "UK | Sky Sports") == "UK"
    assert c("Sky Sports Football HD", "IE | Virgin Media") == "IE"
    assert c("(UK) (Dazn 011) | Werder Bremen vs. Frankfurt", "Sports | DAZN UK") == "UK"
    assert c("GB-DAZN B 094: 00:30 UTC NHL.TV", "") == "UK"
    assert c("CA (TSN+ 021) | LaLiga 2", "Sports | TSN+ (2)") == "CA"
    assert c("ESPN+ B 254: 19:30 Hockey", "US ESPN+") == "US"
    assert c("NO: V Sport Golf", "Norway | Sports") == "NO"
    assert c("Something", "Norway | Sports") == "NO"
    assert c("NowHK beIN 2 FHD", "Sports | NowHK") == "HK"
    assert c("Fox Sports 502 League", "Sports | Kayo") == "AU"
    assert c("4K: Sky Sport 1 (NZ)", "4K / UHD") == "NZ"
    assert c("Hub Premier 2 UHD", "Sports") == "SG"
    assert c("Sky Sport Mix", "") == ""
    assert c("NFL SD 10: Chargers vs. Raiders", "Sports | NFL (Low BW)") == ""


def test_household_countries_come_first(admin, provider):
    now = int(time.time())
    kickoff = now - now % 300 + 2 * 3600
    provider.streams.append({"stream_id": 202, "name": "FR BEIN SPORTS 1", "stream_icon": "", "epg_channel_id": "fr1.test",
                             "category_id": "2", "tv_archive": 0, "tv_archive_duration": 0})
    provider.streams.append({"stream_id": 203, "name": "UK SKY SPORTS ACTION", "stream_icon": "",
                             "epg_channel_id": "uk1.test", "category_id": "2", "tv_archive": 0, "tv_archive_duration": 0})
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    tv = pair(admin, 1, "Lounge", 50)
    assert asyncio.run(ingest.refresh_guide(1))[0]
    with session_scope() as s:
        for c in s.query(SourceChannel).filter(SourceChannel.external_id.in_(["202", "203"])):
            c.epg_id = {"202": "fr1.test", "203": "uk1.test"}[c.external_id]
    store.build(1, [
        Programme("fr1.test", kickoff, kickoff + 7200, "Ligue 1 - Lyon v Marseille", category="Sports"),
        Programme("uk1.test", kickoff + 1800, kickoff + 9000, "Ligue 1 - Lyon v Marseille", category="Sports"),
        Programme("fr1.test", kickoff, kickoff + 7200, "Ligue 1 - Nice v Brest", category="Sports"),
    ])
    fr, uk = channel_id("202"), channel_id("203")
    games = admin.get("/api/v1/sports", headers=tv).json()["games"]
    lyon = next(g for g in games if g["title"] == "Lyon v Marseille")
    # The UK channel first though it starts later (neither is on within half an hour).
    assert [(a["channel_id"], a["country"], a["other"]) for a in lyon["airings"]] == [(uk, "UK", False), (fr, "FR", True)]
    assert any(g["title"] == "Nice v Brest" for g in games)

    # Only the household's countries: a game only on French channels goes, unless it's a followed team's.
    page = admin.get("/admin/settings").text
    assert 'value="FR"' in page and 'value="UK" checked' in page
    csrf = csrf_of(admin, "/admin/settings")
    assert admin.post("/admin/settings/sports", data={"csrf": csrf}).status_code in (200, 303)
    with session_scope() as s:
        assert sports.preferred_countries(s) == set(sports.DEFAULT_COUNTRIES.split(","))  # none picked: unchanged
    admin.post("/admin/settings/sports", data={"csrf": csrf, "country": ["US", "UK"], "only": "1"})
    games = admin.get("/api/v1/sports", headers=tv).json()["games"]
    assert [g["title"] for g in games] == ["Lyon v Marseille"]
    admin.post("/api/v1/sports/teams", json={"name": "Nice", "sport": "Soccer"}, headers=tv)
    games = admin.get("/api/v1/sports", headers=tv).json()["games"]
    assert sorted(g["title"] for g in games) == ["Lyon v Marseille", "Nice v Brest"]

    # A hidden league goes from every TV, and from the league buttons, but a followed team's game stays.
    admin.post("/admin/settings/sports", data={"csrf": csrf, "country": ["US", "UK", "FR"], "hide": ["ligue1", "nope"]})
    assert 'value="ligue1" checked' in admin.get("/admin/settings").text
    with session_scope() as s:
        assert sports.hidden_leagues(s) == {"ligue1"}
    data = admin.get("/api/v1/sports", headers=tv).json()
    assert [g["title"] for g in data["games"]] == ["Nice v Brest"]
    assert data["leagues"] == [{"id": "ligue1", "name": "Ligue 1", "count": 1}]
    with session_scope() as s:
        s.query(FavTeam).delete()
    data = admin.get("/api/v1/sports", headers=tv).json()
    assert data["games"] == [] and data["leagues"] == []
    # Shown again.
    admin.post("/admin/settings/sports", data={"csrf": csrf, "country": ["US", "UK", "FR"]})
    assert len(admin.get("/api/v1/sports", headers=tv).json()["games"]) == 2


def test_tvs_get_a_lighter_list_and_one_game_in_full(admin, provider):
    now = int(time.time())
    kickoff = now - now % 300 + 2 * 3600
    _provider_with_event_channel(provider, kickoff)
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    tv = pair(admin, 1, "Lounge", 50)
    assert asyncio.run(ingest.refresh_guide(1))[0]
    store.build(1, [
        Programme("sport-x", kickoff, kickoff + 3 * 3600, "NFL Football - Atlanta Falcons at Cleveland Browns", category="Sports"),
        Programme("sport-x", kickoff + 4 * 3600, kickoff + 7 * 3600, "NFL Football - Atlanta Falcons at Cleveland Browns",
                  category="Sports"),
    ])
    full = admin.get("/api/v1/sports", headers=tv).json()["games"][0]
    assert len(full["airings"]) == 3 and full["more"] == 0 and len(full["id"]) == 12
    light = admin.get("/api/v1/sports?airings=1", headers=tv).json()["games"][0]
    assert light["id"] == full["id"] and len(light["airings"]) == 1 and light["more"] == 2
    one = admin.get(f"/api/v1/sports/games/{full['id']}", headers=tv).json()
    assert one["airings"] == full["airings"]
    assert admin.get("/api/v1/sports/games/nope", headers=tv).status_code == 404
    # The same id after the list is built again.
    sports.forget()
    assert admin.get("/api/v1/sports", headers=tv).json()["games"][0]["id"] == full["id"]


def test_channels_that_didnt_play_go_last(admin, provider):
    now = int(time.time())
    kickoff = now - now % 300 + 2 * 3600
    _provider_with_event_channel(provider, kickoff)
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    tv = pair(admin, 1, "Lounge", 50)
    assert asyncio.run(ingest.refresh_guide(1))[0]
    store.build(1, [
        Programme("sport-x", kickoff, kickoff + 3 * 3600, "NFL Football - Atlanta Falcons at Cleveland Browns", category="Sports"),
        Programme("sport-x", kickoff + 4 * 3600, kickoff + 7 * 3600, "NFL Football - Atlanta Falcons at Cleveland Browns",
                  category="Sports"),
    ])
    first, second, replay = admin.get("/api/v1/sports", headers=tv).json()["games"][0]["airings"]
    assert not any(a["down"] for a in (first, second, replay))

    # A TV says the first didn't start: the other channel on at the time goes ahead of it,
    # but not a replay later on.
    assert admin.post(f"/api/v1/sports/channels/{first['channel_id']}", json={"working": False}, headers=tv).status_code == 200
    got = admin.get("/api/v1/sports", headers=tv).json()["games"][0]["airings"]
    assert [(a["channel_id"], a["start"], a["down"]) for a in got] == [
        (second["channel_id"], second["start"], False), (first["channel_id"], first["start"], True),
        (replay["channel_id"], replay["start"], replay["channel_id"] == first["channel_id"])]

    # It played after all (in a browser): back where it was.
    admin.csrf = csrf_of(admin, "/admin/settings")
    assert admin.post(f"/watch/api/sports/channels/{first['channel_id']}", json={"working": True}).status_code == 400  # no CSRF
    r = admin.post(f"/watch/api/sports/channels/{first['channel_id']}", json={"working": True}, headers={"X-CSRF": admin.csrf})
    assert r.status_code == 200
    assert admin.get("/api/v1/sports", headers=tv).json()["games"][0]["airings"][0]["channel_id"] == first["channel_id"]
    assert admin.post(f"/api/v1/sports/channels/{first['channel_id']}", json={"working": False}).status_code == 401  # no TV


def test_failed_channels_get_another_chance_after_an_hour():
    health.failed(7, now=1000)
    assert health.down(now=1000 + health.DOWN_FOR_S - 1) == {7}
    assert health.down(now=1000 + health.DOWN_FOR_S) == set()
    health.failed(8)
    health.working(8)
    assert health.down() == set()
