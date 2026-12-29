"""Public pages: the landing page and the household guides.

Everything here is fixed text and pictures, readable without signing in. Nothing comes from
the database, so nothing about the providers, the TVs or the accounts can show up here.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.templating import Jinja2Templates

from .. import recordings, standby
from ..admin.routes import STATIC_VERSION
from ..config import get_settings

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE))
templates.env.globals["static_v"] = STATIC_VERSION
templates.env.globals["demo_mode"] = lambda: get_settings().demo

# (slug, title, one-line summary). The order is the order on the guides page.
TV_GUIDES = [
    ("basics", "Watching TV: the basics", "Changing channel, the OK menu, the channel list and recent channels."),
    ("tv-guide", "Finding what's on", "The TV guide: what's on now, later today and the next few days."),
    ("catch-up", "Catch-up, pausing and rewinding", "Watch a programme you missed, or pause live TV and carry on later."),
    ("recordings", "Recording programmes", "Record from the guide or while you watch, and play it back on any TV, phone or computer."),
    ("reminders", "Reminders", "Get a nudge on any TV when a programme is about to start."),
    ("search", "Searching", "Find a programme or channel by typing or by voice."),
    ("sports", "Sports", "Games on now and coming up, and following your teams."),
    ("two-channels", "Watching two channels at once", "Two games side by side, with the sound from the one you choose."),
    ("favourites", "Favourites", "Keep the channels the house watches most at the top of the list."),
    ("captions-audio", "Captions and audio language", "Turn subtitles on or off, or switch to another language."),
    ("night-mode", "Night Mode", "Clearer speech and fewer loud bangs, on the channels you choose."),
    ("busy", "“All streams in use”", "Why a channel sometimes asks before it plays, and what to choose."),
    ("new-tv", "Setting up a new TV", "Installing House Tuner on another TV in the house."),
]
PHONE_GUIDES = [
    ("watch", "Watching on a phone or computer", "Live TV and catch-up in a browser, at home or away, and setting up a device the first time."),
    ("other-apps", "Using TiviMate, UHF and other apps", "Watch the same channels in an app you already like."),
    ("signing-in", "Signing in and your password", "Using the admin page from your phone, and changing your password."),
    ("approve-tv", "Approving a new TV", "Letting a TV in when it shows a pairing code."),
    ("whats-playing", "What's playing and what's been watched", "See which TVs are watching what, stop a stream, and look back."),
]
GUIDES = {slug: (title, summary) for slug, title, summary in TV_GUIDES + PHONE_GUIDES}
ORDER = [g[0] for g in TV_GUIDES + PHONE_GUIDES]

router = APIRouter(include_in_schema=False)


def _hidden(slug: str) -> bool:
    """A guide to something this server doesn't do."""
    return slug == "recordings" and not recordings.on()


def _setup_urls(host: str) -> tuple[str, str]:
    """The /watch setup pages (port 8788) of the main and the backup server. Each has its own
    certificate; the backup's is "" when there's no backup server."""
    st = get_settings()
    here = f"http://{host}:8788/watch"
    other = urlparse(st.primary_url if standby.is_standby() else st.standby_url).hostname
    there = f"http://{other}:8788/watch" if other else ""
    return (there, here) if standby.is_standby() and there else (here, there)


def _render(request: Request, name: str, **ctx):
    host = request.url.hostname or "this-server"
    main_setup, backup_setup = _setup_urls(host)
    return templates.TemplateResponse(
        request, name,
        {"install_url": f"http://{host}:8788/install", "watch_setup_url": main_setup,
         "backup_setup_url": backup_setup, "tv_guides": [g for g in TV_GUIDES if not _hidden(g[0])],
         "phone_guides": [g for g in PHONE_GUIDES if not _hidden(g[0])],
         "recordings_on": recordings.on(), **ctx},
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/")
def landing(request: Request):
    return _render(request, "landing.html")


@router.get("/guides")
def guide_index(request: Request):
    return _render(request, "guides/index.html")


@router.get("/guides/{slug}")
def guide(request: Request, slug: str):
    if slug not in GUIDES or _hidden(slug):  # only the guides listed above; never a path from the address
        raise HTTPException(404)
    i = ORDER.index(slug)
    nxt = next((x for x in ORDER[i + 1:] if not _hidden(x)), None)
    return _render(
        request, f"guides/{slug}.html", slug=slug, title=GUIDES[slug][0],
        next_guide=(nxt, GUIDES[nxt][0]) if nxt else None,
    )
