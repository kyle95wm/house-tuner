"""User agent presets for requests to providers.

The same string is used by the server (playlists, EPG, account checks, proxied
streams) and, in direct mode, handed to the TV for its own stream requests, so a
provider sees one consistent client either way.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from . import __version__
from .db import get_setting
from .models import Source

PRESETS = {
    "vlc": "VLC",
    "housetuner": "House Tuner",
    "custom": "Custom",
}


def user_agent_for(s: Session, source: Source) -> str:
    preset = source.user_agent_preset or "vlc"
    if preset == "custom" and source.user_agent_custom.strip():
        return source.user_agent_custom.strip()
    if preset == "housetuner":
        return f"HouseTuner/{__version__}"
    return get_setting(s, "ua_vlc")
