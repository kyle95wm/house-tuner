"""Short videos that say why a channel isn't playing, for other apps (other_apps.py): they
have no other way to show a message. Each is a still picture with silence, made by ffmpeg
when the server starts and kept in memory. Playing one uses no provider connection."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import tempfile
import threading
from collections.abc import AsyncIterator
from pathlib import Path

from .streams import webplay

log = logging.getLogger("housetuner.clips")

SECONDS = 20
AHEAD_S = 4  # sent at once, so the app starts quickly; the rest as fast as it plays

# Heading, then the lines under it.
MESSAGES = {
    "full": ("Every stream is in use", "Try again when someone finishes."),
    "taken_over": ("Someone else is using this stream now", "Try again when they finish."),
    "stopped": ("Stopped from the admin page", "Try again in a minute."),
    "broken": ("This channel isn't working right now", "Try another one, or try again later."),
    "backup": ("This is the backup server", "Use the main one: it's running."),
}

NAME = "House Tuner"
BACKGROUND, HIGHLIGHT, TEXT, MUTED = "0x0e1320", "0xfca311", "0xe6e9ef", "0x8b94a7"

_made: dict[str, bytes | None] = {}
_lock = threading.Lock()


def _command() -> list[str]:
    def text(name: str, size: int, colour: str, y: int) -> str:
        return (f"drawtext=font='DejaVu Sans':textfile={name}.txt:expansion=none:"
                f"fontsize={size}:fontcolor={colour}:x=(w-tw)/2:y={y}")

    picture = ",".join([
        text("name", 30, HIGHLIGHT, 245),
        f"drawbox=x=(iw-80)/2:y=303:w=80:h=4:color={HIGHLIGHT}:t=fill",
        text("heading", 48, TEXT, 345),
        text("line", 32, MUTED, 435),
        "format=yuv420p",
    ])
    return [
        webplay.FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-loglevel", "error", "-threads", "1",
        "-f", "lavfi", "-i", f"color=c={BACKGROUND}:s=1280x720:r=25",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-t", str(SECONDS), "-vf", picture,
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-profile:v", "main", "-g", "50", "-bf", "0",
        "-threads", "1", "-c:a", "aac", "-b:a", "64k", "-f", "mpegts", "clip.ts",
    ]


def _make(name: str) -> bytes | None:
    heading, line = MESSAGES[name]
    try:
        with tempfile.TemporaryDirectory(prefix="housetuner-clip-") as tmp:
            folder = Path(tmp)
            for file, words in (("name", NAME), ("heading", heading), ("line", line)):
                (folder / f"{file}.txt").write_text(words, encoding="utf-8")
            subprocess.run(_command(), cwd=folder, check=True, capture_output=True, timeout=30)
            return (folder / "clip.ts").read_bytes() or None
    except (OSError, subprocess.SubprocessError) as e:
        why = getattr(e, "stderr", None) or b""
        log.warning("couldn't make the %r clip: %s %s", name, e, why.decode(errors="replace")[-300:])
        return None


def get(name: str) -> bytes | None:
    """The clip as MPEG-TS, or None if it can't be made here (the app is then just refused)."""
    with _lock:
        if name not in _made:
            _made[name] = _make(name)
        return _made[name]


def prepare() -> None:
    for name in MESSAGES:
        get(name)


async def paced(data: bytes) -> AsyncIterator[bytes]:
    """The clip about as fast as it plays, so the connection ends when the clip does: an app
    that opens it again straight away has shown it first."""
    step = max(188, len(data) // SECONDS // 188 * 188)  # about a second, in whole packets
    for n, at in enumerate(range(0, len(data), step)):
        if n >= AHEAD_S:
            await asyncio.sleep(1.0)
        yield data[at:at + step]


def playlist(name: str) -> str:
    """The clip for an app that asked for HLS."""
    return (f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:{SECONDS + 1}\n#EXT-X-MEDIA-SEQUENCE:0\n"
            f"#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:{SECONDS}.0,\n/clip/{name}.ts\n#EXT-X-ENDLIST\n")
