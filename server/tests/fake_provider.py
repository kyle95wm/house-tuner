"""A fake IPTV provider (Xtream Codes API + M3U) for tests.

Phase 4 extends it to serve streams and enforce the 2-connection limit.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

USERNAME = "alice"
PASSWORD = "secret"


def _default_streams() -> list[dict]:
    return [
        {"stream_id": 101, "name": "News One", "stream_icon": "http://logos.test/n1.png",
         "epg_channel_id": "news1.test", "category_id": "1", "tv_archive": 1, "tv_archive_duration": 7},
        {"stream_id": 102, "name": "News Two", "stream_icon": "", "epg_channel_id": "news2.test",
         "category_id": "1", "tv_archive": 0, "tv_archive_duration": 0},
        {"stream_id": 201, "name": "Sports One", "stream_icon": "", "epg_channel_id": "sports1.test",
         "category_id": "2", "tv_archive": 0, "tv_archive_duration": 0},
    ]


@dataclass
class ProviderState:
    max_connections: int = 2
    active_cons: int = 0
    user_agents: list[str] = field(default_factory=list)
    account_checks: int = 0  # player_api.php calls for user_info (no action)
    categories: list[dict] = field(
        default_factory=lambda: [
            {"category_id": "1", "category_name": "News"},
            {"category_id": "2", "category_name": "Sports"},
        ]
    )
    streams: list[dict] = field(default_factory=_default_streams)
    # Pluto TV: the region the "request comes from", and the client IDs it saw.
    pluto_region: str = "CA"
    pluto_boots: list[str] = field(default_factory=list)
    # Plex: the region, the tokens it gave out, and any it has since stopped accepting.
    plex_region: str = "CA"
    plex_tokens: list[str] = field(default_factory=list)
    plex_refused: set[str] = field(default_factory=set)

    def guide(self) -> bytes:
        import time
        return guide_xml(int(time.time()))


M3U_TEXT = """#EXTM3U url-tvg="http://epg.test/guide.xml.gz" catchup="shift" catchup-days="3"
#EXTINF:-1 tvg-id="kids1.test" tvg-logo="http://logos.test/k1.png" group-title="Kids, Family",Kids One
http://streams.test/kids1.m3u8
#EXTINF:-1 tvg-id="movies1.test" catchup="append" catchup-source="?utc={utc}" group-title="Movies",Movies One
http://streams.test/movies1.m3u8
#EXTVLCOPT:http-user-agent=Something
#EXTINF:-1 tvg-id="",No Group Channel
#EXTGRP:Misc
http://streams.test/misc.ts
"""


def guide_xml(now: int) -> bytes:
    """A small XMLTV guide around [now]: News One by id, Sports One by name only."""
    from datetime import datetime, timezone

    def t(sec: int) -> str:
        return datetime.fromtimestamp(sec, timezone.utc).strftime("%Y%m%d%H%M%S +0000")
    h = now - now % 3600
    progs = []
    for i in range(-30, 30):  # hourly, 30 h back to 30 h ahead
        progs.append(f'<programme start="{t(h + i * 3600)}" stop="{t(h + (i + 1) * 3600)}" channel="news1.test">'
                     f'<title>News at {i}</title><desc>Headlines {i}</desc>'
                     f'<episode-num system="xmltv_ns">0.{i % 9}.</episode-num></programme>')
        progs.append(f'<programme start="{t(h + i * 3600)}" stop="{t(h + (i + 1) * 3600)}" channel="sport-x">'
                     f'<title>Big Match {i}</title></programme>')
    progs.append(f'<programme start="{t(h)}" stop="{t(h + 3600)}" channel="nowhere.test"><title>Unused</title></programme>')
    # Guides sometimes repeat a programme.
    progs.append(f'<programme start="{t(h + 3600)}" stop="{t(h + 7200)}" channel="sport-x"><title>Big Match 1</title></programme>')
    return (
        '<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE tv SYSTEM "xmltv.dtd"><tv>'
        '<channel id="news1.test"><display-name>News One</display-name></channel>'
        '<channel id="sport-x"><display-name>UK: Sports One HD</display-name></channel>'
        '<channel id="nowhere.test"><display-name>Elsewhere</display-name></channel>'
        + "".join(progs) + "</tv>"
    ).encode()


def create_provider(state: ProviderState | None = None) -> tuple[FastAPI, ProviderState]:
    state = state or ProviderState()
    app = FastAPI()

    @app.middleware("http")
    async def record_ua(request: Request, call_next):
        state.user_agents.append(request.headers.get("user-agent", ""))
        return await call_next(request)

    @app.get("/player_api.php")
    def player_api(username: str = "", password: str = "", action: str = ""):
        if username != USERNAME or password != PASSWORD:
            return JSONResponse({"user_info": {"auth": 0}})
        if action == "get_live_categories":
            return state.categories
        if action == "get_live_streams":
            return state.streams
        state.account_checks += 1
        return {
            "user_info": {
                "auth": 1,
                "username": USERNAME,
                "status": "Active",
                "exp_date": "1893456000",
                "is_trial": "0",
                "active_cons": str(state.active_cons),
                "max_connections": str(state.max_connections),
            },
            "server_info": {"url": "provider.test", "port": "80", "timezone": "America/Toronto"},
        }

    @app.get("/xmltv.php")
    def xmltv(username: str = "", password: str = ""):
        if username != USERNAME or password != PASSWORD:
            return PlainTextResponse("no", status_code=401)
        import gzip as _gz
        from fastapi.responses import Response as _R
        return _R(_gz.compress(state.guide()), media_type="application/xml")

    @app.get("/playlist.m3u")
    def playlist():
        return PlainTextResponse(M3U_TEXT)

    @app.get("/broken.m3u")
    def broken():
        return PlainTextResponse("not found", status_code=404)

    @app.get("/v4/start")
    def pluto_boot(clientID: str = ""):
        state.pluto_boots.append(clientID)
        n = len(state.pluto_boots)
        return {
            "sessionToken": f"jwt-{n}",
            "stitcherParams": f"clientID={clientID}&sid=sess-{n}&country={state.pluto_region}",
            "refreshInSec": 28800,
            "servers": {"stitcher": "https://stitcher.pluto.test"},
            "session": {"activeRegion": state.pluto_region},
        }

    def _pluto_auth(request: Request) -> bool:
        return request.headers.get("authorization", "").startswith("Bearer jwt-")

    @app.get("/v2/guide/channels")
    def pluto_channels(request: Request):
        if not _pluto_auth(request):
            return JSONResponse({"error": "no session"}, status_code=401)
        r = state.pluto_region.lower()
        return {"data": [
            {"id": f"{r}news", "name": "Pluto News", "number": 100, "isStitched": True,
             "stitched": {"path": f"/stitch/hls/channel/{r}news/master.m3u8"},
             "images": [{"type": "colorLogoPNG", "url": "https://images.pluto.test/news.png"}]},
            {"id": f"{r}movies", "name": "Pluto Movies", "number": 200, "isStitched": True,
             "stitched": {"path": f"/stitch/hls/channel/{r}movies/master.m3u8"}, "images": []},
            {"id": f"{r}odd", "name": "Uncategorised Thing", "number": 300, "isStitched": True,
             "stitched": {"path": f"/stitch/hls/channel/{r}odd/master.m3u8"}, "images": []},
            {"id": "vodonly", "name": "Not live", "number": 400, "isStitched": False, "images": []},
        ]}

    @app.get("/v2/guide/categories")
    def pluto_categories(request: Request):
        if not _pluto_auth(request):
            return JSONResponse({"error": "no session"}, status_code=401)
        r = state.pluto_region.lower()
        return {"data": [
            {"id": "cat-holiday", "name": "Holiday", "channelIDs": [f"{r}movies"]},
            {"id": "cat-news", "name": "News", "channelIDs": [f"{r}news"]},
            {"id": "cat-movies", "name": "Movies", "channelIDs": [f"{r}movies"]},
        ]}

    @app.post("/api/v2/users/anonymous")
    def plex_token(request: Request):
        if not request.headers.get("x-plex-version") or not request.headers.get("x-plex-client-identifier"):
            return JSONResponse({"errors": [{"code": 1002}]}, status_code=404)
        token = f"plex-tok-{len(state.plex_tokens) + 1}"
        state.plex_tokens.append(token)
        return JSONResponse({"id": 1, "authToken": token, "anonymous": True}, status_code=201)

    def _plex_auth(request: Request) -> bool:
        token = request.headers.get("x-plex-token", "")
        return token in state.plex_tokens and token not in state.plex_refused

    @app.get("/lineups/plex/channels")
    def plex_channels(request: Request):
        if not _plex_auth(request):
            return JSONResponse({"Error": {"statusCode": 401}}, status_code=401)
        r = state.plex_region.lower()

        def ch(cid, title, genre, drm=False, hidden=False, parts=True):
            part = [{"key": f"/library/parts/{cid}.m3u8"}] if parts else []
            return {"id": cid, "title": title, "thumb": f"https://images.plex.test/{cid}.png",
                    "genreRatingKeys": [genre], "hidden": hidden, "vcn": "000",
                    "Media": [{"drm": drm, "protocol": "hls", "Part": part}]}
        return {"MediaContainer": {"title": f"Plex Channels in {state.plex_region}", "Channel": [
            ch(f"{r}-news", "Plex News", "genre_news"),
            ch(f"{r}-comedy", "Plex Comedy", "genre_comedy"),
            ch(f"{r}-odd", "Odd One", "genre_unknown"),
            ch(f"{r}-locked", "Protected", "genre_news", drm=True),
            ch(f"{r}-hidden", "Hidden", "genre_news", hidden=True),
            ch(f"{r}-noparts", "No stream", "genre_news", parts=False),
        ]}}

    @app.get("/")
    def plex_provider(request: Request):
        if not _plex_auth(request):
            return JSONResponse({"Error": {"statusCode": 401}}, status_code=401)
        return {"MediaProvider": {"Feature": [
            {"type": "metadata", "key": "/library/metadata"},
            {"type": "grid", "GridChannelFilter": [
                {"genreRatingKey": "genre_movies", "title": "Movies"},
                {"genreRatingKey": "genre_news", "title": "News"},
                {"genreRatingKey": "genre_comedy", "title": "Comedy"},
            ]},
        ]}}

    return app, state
