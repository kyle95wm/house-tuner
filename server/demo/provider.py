#!/usr/bin/env python3
"""A made-up TV provider for trying House Tuner out: the demo (start.sh) and screenshots.

    python demo/provider.py media             render each channel's video and logo (ffmpeg)
    python demo/provider.py serve [--port N]  serve them as an Xtream provider

Everything here is invented: channel names, logos, programmes. The video is a slow
animated gradient with the channel's name, and its two sound tracks (English, French)
are silent. Add it on the admin page as an Xtream source:

    URL http://<this computer>:<port>   username demo   password demo

The server needs to reach this computer at that address, and whatever shows the logos (TVs,
browsers) needs to reach --logos. The demo serves them from the server itself instead.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
MEDIA = Path(os.environ.get("DEMO_MEDIA") or HERE / "media")  # rendered files (gitignored)
FONTS = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",  # macOS
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",  # Debian, Ubuntu (fonts-dejavu-core)
]
USER = PASSWORD = "demo"
MAX_CONNECTIONS = 4
CATCHUP_DAYS = 3

CATEGORIES = {"1": "News", "2": "Sports", "3": "Movies", "4": "Kids", "5": "Documentaries", "6": "Lifestyle"}

# (id, name, category, colours, catch-up, shows). A show: (title, minutes, description).
CHANNELS = [
    (1, "Harbour News 24", "1", ("0x0b2545", "0x13315c", "0x8da9c4"), True, [
        ("Harbour News at the Hour", 30, "The latest headlines from home and around the world."),
        ("Business Tonight", 30, "Markets, money and the companies making news."),
        ("The Weather Desk", 30, "The forecast for the week ahead, region by region."),
        ("Harbour News Live", 60, "Live coverage and analysis of the day's biggest stories."),
    ]),
    (2, "Metro Today", "1", ("0x3d0c11", "0x7a1c1c", "0xd9a441"), True, [
        ("Metro Live", 60, "News, traffic and weather from around the city."),
        ("City Hall Report", 30, "What the council decided this week, and what it means."),
        ("Metro Today", 60, "The news for the city and the region."),
    ]),
    (3, "Fieldside Sports", "2", ("0x0f3d2e", "0x1e6b4f", "0xa7d49b"), True, [
        ("Matchday Live", 120, "Live football from the national league."),
        ("Fieldside Extra", 60, "Highlights, scores and interviews from every game."),
        ("Classic Matches", 60, "Great games from the archive, in full."),
    ]),
    (4, "Velocity Motor", "2", ("0x1b1b1b", "0x5c2d0c", "0xf08a24"), False, [
        ("Grand Prix Weekend", 120, "Qualifying and race coverage from the circuit."),
        ("Pit Lane", 30, "News and gossip from the paddock."),
        ("Garage Builds", 30, "Three friends restore a classic car in a weekend."),
    ]),
    (5, "Marquee Movies", "3", ("0x2b0f3a", "0x4a1d6b", "0xc77dff"), True, [
        ("The Lighthouse Keeper", 120, "A keeper on a remote island finds a message that changes everything."),
        ("Summer at Pine Lake", 90, "Four cousins spend one last summer at the family cabin."),
        ("Night Train to Vienna", 120, "A detective has one night to find a missing violinist."),
    ]),
    (6, "Classic Reel", "3", ("0x2e2a24", "0x5e5340", "0xd6c7a1"), False, [
        ("The Silver Coast", 90, "A sea captain returns home after twenty years."),
        ("Midnight Waltz", 90, "A dance teacher and a jazz pianist fall for each other."),
        ("Classic Reel Introduces", 30, "The stories behind the films."),
    ]),
    (7, "Doodle Kids", "4", ("0x0a6e8a", "0x2ec4b6", "0xffbf69"), False, [
        ("Paper Planes", 30, "Pip and Otto fold a new plane and fly it somewhere new."),
        ("The Busy Garden", 30, "Life in the vegetable patch, from the worms' point of view."),
        ("Rocket Bakery", 30, "A bakery in space with a very hungry crew."),
    ]),
    (8, "Starlight Junior", "4", ("0x22223b", "0x4a4e69", "0xf2e9e4"), False, [
        ("Bedtime Stories", 30, "Gentle stories to end the day."),
        ("Star Explorers", 30, "Two friends learn about the planets in their cardboard rocket."),
    ]),
    (9, "Planet Lens", "5", ("0x1b4332", "0x40916c", "0xd8f3dc"), True, [
        ("Wild Coasts", 60, "The animals that live where the land meets the sea."),
        ("Mountains From Above", 60, "The world's great ranges, filmed from the air."),
        ("The Hidden Forest", 60, "A year in the life of an ancient woodland."),
    ]),
    (10, "Deep Blue", "5", ("0x03045e", "0x0077b6", "0x90e0ef"), True, [
        ("Ocean Giants", 60, "Following the whales on their longest journey."),
        ("Reef Life", 30, "The busy, colourful world of a coral reef."),
        ("Shipwrecks", 60, "Divers explore wrecks that have lain untouched for a century."),
    ]),
    (11, "Kitchen Table", "6", ("0x6a040f", "0x9d0208", "0xffba08"), False, [
        ("Weeknight Dinners", 30, "Quick, easy meals for busy evenings."),
        ("The Bread Show", 30, "From sourdough to flatbread, baking made simple."),
        ("Market to Plate", 30, "A chef cooks with whatever the market has today."),
    ]),
    (12, "Home & Garden", "6", ("0x283618", "0x606c38", "0xdda15e"), False, [
        ("Garden Rescue", 60, "A tired garden gets a new life in two days."),
        ("Small Spaces", 30, "Clever ideas for the smallest rooms."),
        ("Build It Better", 30, "DIY projects anyone can do in a weekend."),
    ]),
]

EPOCH = int(datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp())  # schedules repeat from here


def slug(name: str) -> str:
    return "".join(c for c in name.lower() if c.isalnum())


def initials(name: str) -> str:
    words = [w for w in name.replace("&", " ").split() if w[0].isalpha()]
    return "".join(w[0] for w in words[:2]).upper()


# ---- media --------------------------------------------------------------------------------


def font() -> str:
    for path in [os.environ.get("DEMO_FONT", ""), *FONTS]:
        if path and Path(path).exists():
            return path
    if shutil.which("fc-match"):
        found = subprocess.run(["fc-match", "-f", "%{file}", "sans:bold"], capture_output=True, text=True).stdout
        if found and Path(found).exists():
            return found
    raise SystemExit("No font found for the channel names: set DEMO_FONT to a .ttf file")


def render() -> None:
    MEDIA.mkdir(parents=True, exist_ok=True)
    fontfile = font()
    for cid, name, _cat, (c0, c1, c2), _cu, _shows in CHANNELS:
        clip, logo = MEDIA / f"{cid}.ts", MEDIA / f"{cid}.png"
        esc = name.replace(":", r"\:").replace("'", r"\'")
        if not clip.exists():
            vf = (f"drawtext=fontfile='{fontfile}':text='{initials(name)}':x=(w-tw)/2:y=(h-th)/2-30:"
                  f"fontsize=260:fontcolor=white@0.10,"
                  f"drawtext=fontfile='{fontfile}':text='{esc}':x=70:y=60:fontsize=40:"
                  f"fontcolor=white@0.85:shadowx=2:shadowy=2:shadowcolor=black@0.5")
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"gradients=s=1280x720:r=25:c0={c0}:c1={c1}:c2={c2}:n=3:speed=0.01:type=radial",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                "-t", "30", "-vf", vf,
                "-map", "0:v", "-map", "1:a", "-map", "2:a",
                "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "main", "-pix_fmt", "yuv420p",
                "-g", "25", "-keyint_min", "25", "-sc_threshold", "0", "-b:v", "700k",
                "-c:a", "aac", "-b:a", "64k",
                "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=fra",
                "-f", "mpegts", str(clip)], check=True)
        if not logo.exists():
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"color=c={c1}:s=320x200",
                "-vf", (f"drawtext=fontfile='{fontfile}':text='{initials(name)}':x=(w-tw)/2:y=(h-th)/2:"
                        f"fontsize=120:fontcolor={c2}"),
                "-frames:v", "1", str(logo)], check=True)
        print(f"{cid:>2} {name}: {clip.stat().st_size // 1024} KB video, logo")


# ---- guide --------------------------------------------------------------------------------


def schedule(cid: int, start: int, end: int):
    """(start, stop, title, desc, season, episode) for one channel, repeating from EPOCH."""
    shows = CHANNELS[cid - 1][5]
    cycle = sum(m for _, m, _ in shows) * 60
    t = EPOCH + (start - EPOCH) // cycle * cycle
    loop = (t - EPOCH) // cycle
    while t < end:
        for i, (title, minutes, desc) in enumerate(shows):
            stop = t + minutes * 60
            if stop > start and t < end:
                yield t, stop, title, desc, 1 + (loop // 30) % 6, 1 + loop % 30
            t = stop
        loop += 1


def xmltv() -> bytes:
    now = int(time.time())
    start, end = now - (CATCHUP_DAYS + 1) * 86400, now + 3 * 86400

    def ts(sec: int) -> str:
        return datetime.fromtimestamp(sec, timezone.utc).strftime("%Y%m%d%H%M%S +0000")

    out = ['<?xml version="1.0" encoding="UTF-8"?><tv generator-info-name="demo">']
    for cid, name, *_ in CHANNELS:
        out.append(f'<channel id="{slug(name)}.demo"><display-name>{escape(name)}</display-name></channel>')
    for cid, name, *_ in CHANNELS:
        for a, b, title, desc, season, ep in schedule(cid, start, end):
            out.append(
                f'<programme start="{ts(a)}" stop="{ts(b)}" channel="{slug(name)}.demo">'
                f"<title>{escape(title)}</title><desc>{escape(desc)}</desc>"
                f'<episode-num system="xmltv_ns">{season - 1}.{ep - 1}.</episode-num></programme>')
    out.append("</tv>")
    return "".join(out).encode()


# ---- provider -------------------------------------------------------------------------------


def create_app(logos: str):
    """The provider. [logos]: where channel logos are fetched from (an address, or a path on
    the server that shows them, like the demo's /files/demo-logos)."""
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.active = active = {"n": 0}
    base = logos.rstrip("/")

    def auth(u: str, p: str) -> None:
        if (u, p) != (USER, PASSWORD):
            raise HTTPException(401)

    @app.get("/player_api.php")
    def player_api(username: str = "", password: str = "", action: str = ""):
        if (username, password) != (USER, PASSWORD):
            return JSONResponse({"user_info": {"auth": 0}})
        if action == "get_live_categories":
            return [{"category_id": k, "category_name": v, "parent_id": 0} for k, v in CATEGORIES.items()]
        if action == "get_live_streams":
            return [{
                "num": cid, "name": name, "stream_type": "live", "stream_id": cid,
                "stream_icon": f"{base}/{cid}.png", "epg_channel_id": f"{slug(name)}.demo",
                "category_id": cat, "tv_archive": int(cu), "tv_archive_duration": CATCHUP_DAYS if cu else 0,
            } for cid, name, cat, _c, cu, _s in CHANNELS]
        return {
            "user_info": {"auth": 1, "username": USER, "status": "Active", "exp_date": "1893456000",
                          "is_trial": "0", "active_cons": str(active["n"]),
                          "max_connections": str(MAX_CONNECTIONS)},
            "server_info": {"url": "demo", "port": "80", "timezone": "UTC"},
        }

    @app.get("/xmltv.php")
    def guide(username: str = "", password: str = ""):
        auth(username, password)
        return Response(xmltv(), media_type="application/xml")

    @app.get("/logos/{cid}.png")
    def logo(cid: int):
        path = MEDIA / f"{cid}.png"
        if not path.exists():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/png")

    async def ffmpeg_stream(args: list[str]):
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error", *args, "-c", "copy",
            "-f", "mpegts", "pipe:1", stdout=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
        active["n"] += 1

        async def body():
            try:
                while chunk := await proc.stdout.read(65536):
                    yield chunk
            finally:
                active["n"] -= 1
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()
        return StreamingResponse(body(), media_type="video/mp2t")

    @app.get("/live/{u}/{p}/{cid}.ts")
    async def live(u: str, p: str, cid: int):
        auth(u, p)
        clip = MEDIA / f"{cid}.ts"
        if not clip.exists():
            raise HTTPException(404)
        if active["n"] >= MAX_CONNECTIONS:
            raise HTTPException(403, "too many connections")
        # ffmpeg paces two sound tracks from one input at half speed: read the clip twice,
        # the second time for the French track only.
        loop = ["-re", "-stream_loop", "-1", "-i", str(clip)]
        return await ffmpeg_stream([*loop, *loop, "-map", "0:v", "-map", "0:a:0", "-map", "1:a:1"])

    @app.get("/timeshift/{u}/{p}/{minutes}/{when}/{cid}.ts")
    async def timeshift(u: str, p: str, minutes: int, when: str, cid: int):
        auth(u, p)
        clip = MEDIA / f"{cid}.ts"
        if not clip.exists() or not CHANNELS[cid - 1][4]:
            raise HTTPException(404)
        loop = ["-re", "-stream_loop", "-1", "-i", str(clip)]
        return await ffmpeg_stream([*loop, *loop, "-map", "0:v", "-map", "0:a:0", "-map", "1:a:1",
                                    "-t", str(minutes * 60)])

    return app


def serve(port: int, logos: str, host: str = "0.0.0.0") -> None:
    import uvicorn

    uvicorn.run(create_app(logos), host=host, port=port, log_level="warning")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("media")
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=9790)
    s.add_argument("--host", default="0.0.0.0", help="the address to listen on")
    s.add_argument("--logos", default="", help="where TVs and browsers fetch logos (default: this provider)")
    args = ap.parse_args()
    if args.cmd == "media":
        render()
    else:
        serve(args.port, args.logos or f"http://127.0.0.1:{args.port}/logos", args.host)
    return 0


if __name__ == "__main__":
    sys.exit(main())
