"""Fill a new demo server with made-up things to look at (demo/start.sh runs it).

    DATA_DIR=demo/data python -m demo.seed [--provider URL]

Adds the demo provider (demo/provider.py, which must be running) as a source and fetches
its channels and guide, then adds accounts, TVs in the house, favourites and a week of
viewing. The TVs' tokens go in DATA_DIR/demo-tvs.json for demo/tvs.py, which plays them.
Runs once: a data folder that has been set up is left as it is.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import secrets
import shutil
import time
from pathlib import Path

PROVIDER_URL = "http://127.0.0.1:9790"
DONE_KEY = "demo_seeded"
PASSWORD = "demo"

# (name, permissions preset or "owner")
PEOPLE = [("admin", "Owner", "owner"), ("sam", "Sam", "family"), ("alex", "Alex", "viewer")]

# The TVs in the house: (name, model, Android version, priority, favourite categories).
TVS = [
    ("Living Room", "Google TV Streamer", "14", 60, ["News", "Sports", "Movies", "Documentaries"]),
    ("Bedroom", "Chromecast with Google TV", "12", 50, ["Movies", "Lifestyle", "Documentaries"]),
    ("Kids' Room", "onn. 4K Streaming Box", "12", 40, ["Kids"]),
]
# Waits with a pairing code for the visitor to approve (demo/tvs.py registers it).
PENDING_TV = ("Chromecast HD", "12")

FAVOURITES = ["Harbour News 24", "Fieldside Sports", "Marquee Movies", "Planet Lens", "Doodle Kids"]


def tvs_file(data_dir: Path) -> Path:
    return data_dir / "demo-tvs.json"


def app_version() -> str:
    props = Path(__file__).resolve().parents[2] / "android" / "version.properties"
    try:
        for line in props.read_text().splitlines():
            if line.startswith("versionName="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return "1.0"


def copy_logos(data_dir: Path) -> None:
    from demo.provider import MEDIA

    dest = data_dir / "files" / "demo-logos"
    dest.mkdir(parents=True, exist_ok=True)
    for png in MEDIA.glob("*.png"):
        shutil.copyfile(png, dest / png.name)


async def add_source(provider_url: str) -> int:
    from app.db import session_scope
    from app.epg.ingest import refresh_guide
    from app.models import Source
    from app.sources.refresh import refresh_source

    with session_scope() as s:
        src = Source(name="Demo TV", type="xtream", url=provider_url, username="demo", password="demo",
                     mode="direct", max_streams=4, refresh_hours=24, enabled=True)
        s.add(src)
        s.flush()
        source_id = src.id
    ok, message = await refresh_source(source_id)
    if not ok:
        raise SystemExit(f"Couldn't read the demo provider's channels ({message}). Is it running?")
    ok, message = await refresh_guide(source_id)
    if not ok:
        raise SystemExit(f"Couldn't read the demo provider's guide ({message}).")
    return source_id


def add_people(s) -> dict[str, int]:
    from sqlalchemy import select

    from app.models import User
    from app.users import PRESETS, hash_password

    ids = {}
    for username, name, role in PEOPLE:
        # "admin" may be there already (made from ADMIN_PASSWORD): it gets the demo's password.
        u = s.scalar(select(User).where(User.username == username))
        if u is None:
            u = User(username=username)
            s.add(u)
        u.name, u.password_hash, u.owner = name, hash_password(PASSWORD), role == "owner"
        u.permissions = "" if role == "owner" else ",".join(PRESETS[role][1])
        s.flush()
        ids[username] = u.id
    return ids


def add_tvs(s, data_dir: Path) -> list[dict]:
    from app.auth import new_pairing_code, new_token, sha256
    from app.models import Device, utcnow

    version = app_version()
    tvs = []
    for name, model, android, priority, likes in TVS:
        token, claim = new_token(), secrets.token_urlsafe(24)
        device_id = f"demo-{name.lower().replace(' ', '-').replace(chr(39), '')}"
        s.add(Device(id=device_id, claim_hash=sha256(claim), name=name, status="approved",
                     pairing_code=new_pairing_code(s), token_hash=sha256(token), priority=priority,
                     model=model, android_version=android, app_version=version,
                     approved_at=utcnow(), last_seen_at=utcnow()))
        s.flush()
        tvs.append({"id": device_id, "name": name, "token": token, "claim": claim, "likes": likes})
    pending_model, pending_android = PENDING_TV
    tvs.append({"id": "demo-new-tv", "name": "", "model": pending_model, "android": pending_android,
                "app_version": version, "claim": secrets.token_urlsafe(24), "token": "",
                "likes": ["News", "Sports", "Lifestyle"]})
    tvs_file(data_dir).write_text(json.dumps(tvs, indent=1))
    return tvs


def add_favourites(s, source_id: int) -> None:
    from sqlalchemy import select

    from app.lineup import create_fav_group, set_membership
    from app.models import FavGroup, SourceChannel

    by_name = {c.name: c for c in s.scalars(select(SourceChannel).where(SourceChannel.source_id == source_id))}
    main = s.scalar(select(FavGroup).where(FavGroup.builtin == "favourites"))
    for name in FAVOURITES:
        if name in by_name:
            set_membership(s, main, by_name[name].id, True)
    kids = create_fav_group(s, "Kids", source_id)
    for c in by_name.values():
        if c.category is not None and c.category.name == "Kids":
            set_membership(s, kids, c.id, True)


def add_history(s, source_id: int, tvs: list[dict], seed: int = 7) -> None:
    """A week of made-up viewing for the Viewing page."""
    from sqlalchemy import select

    from app.models import ProviderFullEvent, SourceChannel, ViewingSession

    rnd = random.Random(seed)
    channels = s.scalars(select(SourceChannel).where(SourceChannel.source_id == source_id)).all()
    now = time.time()
    for tv in tvs:
        if not tv["name"]:
            continue
        mine = [c for c in channels if c.category is not None and c.category.name in tv["likes"]] or channels
        for day in range(7, 0, -1):
            # An evening's viewing, and sometimes a morning.
            for start_hour, sessions in ((7, rnd.randint(0, 2)), (18, rnd.randint(1, 4))):
                t = now - day * 86400 + (start_hour - 12) * 3600 + rnd.randint(0, 3600)
                for _ in range(sessions):
                    c = rnd.choice(mine)
                    seconds = rnd.randint(8, 90) * 60
                    catchup = c.catchup_days > 0 and rnd.random() < 0.15
                    s.add(ViewingSession(
                        started=t, seconds=seconds, device_id=tv["id"], device_name=tv["name"],
                        source_id=source_id, source_name="Demo TV", channel_id=c.id,
                        channel_name=f"{c.name} (catch-up)" if catchup else c.name, catchup=catchup,
                        ended_reason="stopped"))
                    t += seconds + rnd.randint(30, 600)
    for day in (5, 2):
        s.add(ProviderFullEvent(at=now - day * 86400 + 3600 * 8, source_id=source_id, source_name="Demo TV",
                                device_name="Bedroom"))


def seed(provider_url: str = PROVIDER_URL) -> bool:
    """Set up the demo's data. False if it had been already."""
    from app.config import get_settings
    from app.db import get_setting, init_db, session_scope, set_setting
    from app.models import Source

    data_dir = get_settings().data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    init_db()
    with session_scope() as s:
        if get_setting(s, DONE_KEY):
            # Started again, perhaps with the provider on another port.
            src = s.get(Source, int(get_setting(s, DONE_KEY)))
            if src is not None:
                src.url = provider_url
            return False
    copy_logos(data_dir)
    source_id = asyncio.run(add_source(provider_url))
    with session_scope() as s:
        add_people(s)
        tvs = add_tvs(s, data_dir)
        add_favourites(s, source_id)
        add_history(s, source_id, tvs)
        set_setting(s, DONE_KEY, str(source_id))  # the demo's source
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", default=PROVIDER_URL, help="the demo provider's address")
    args = ap.parse_args()
    print("Demo set up" if seed(args.provider) else "Demo already set up")


if __name__ == "__main__":
    main()
