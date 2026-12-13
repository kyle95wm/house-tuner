"""Xtream Codes client (player_api.php)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx


class XtreamError(Exception):
    pass


@dataclass
class XtreamChannel:
    stream_id: str
    name: str
    logo: str
    epg_channel_id: str
    category_id: str
    num: int
    tv_archive: bool
    tv_archive_days: int


def normalise_base_url(url: str) -> str:
    """Accept 'host:port', 'https://host:port/', or a pasted player_api.php URL.

    Without a scheme, HTTPS is assumed so credentials never go out in plain text by accident.
    """
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    for suffix in ("/player_api.php", "/get.php"):
        if suffix in url:
            url = url.split(suffix)[0]
    return url.rstrip("/")


class XtreamClient:
    def __init__(self, base_url: str, username: str, password: str, client: httpx.AsyncClient):
        self.base = normalise_base_url(base_url)
        self.username = username
        self.password = password
        self.client = client

    async def _get(self, **params: str) -> Any:
        query = {"username": self.username, "password": self.password, **params}
        try:
            r = await self.client.get(f"{self.base}/player_api.php", params=query)
        except httpx.HTTPError as e:
            raise XtreamError(f"could not reach provider: {e.__class__.__name__}") from e
        if r.status_code != 200:
            raise XtreamError(f"provider returned HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise XtreamError("provider did not return JSON (wrong URL?)") from e

    async def account_info(self) -> dict[str, Any]:
        """user_info: status, exp_date, max_connections, active_cons, ..."""
        data = await self._get()
        if not isinstance(data, dict) or "user_info" not in data:
            raise XtreamError("unexpected reply from player_api.php")
        info = data["user_info"]
        if not isinstance(info, dict):
            # Some panels answer {"user_info": null} (or a bare string) for a dead account.
            raise XtreamError("unexpected reply from player_api.php (no account details)")
        if str(info.get("auth", "1")) == "0":
            raise XtreamError("provider rejected the username or password")
        server = data.get("server_info")
        if not isinstance(server, dict):
            server = {}
        return {
            "status": info.get("status", ""),
            "exp_date": info.get("exp_date"),
            "max_connections": _int(info.get("max_connections")),
            "active_cons": _int(info.get("active_cons")),
            "is_trial": str(info.get("is_trial", "0")) == "1",
            # Catch-up (timeshift) URLs take the start time in the provider's own zone.
            "timezone": str(server.get("timezone") or ""),
        }

    async def live_categories(self) -> list[tuple[str, str]]:
        """(category_id, name) in the provider's order."""
        cats = await self._get(action="get_live_categories")
        return [
            (str(c.get("category_id")), str(c.get("category_name") or "").strip())
            for c in (cats if isinstance(cats, list) else [])
            if isinstance(c, dict) and c.get("category_id") is not None
        ]

    async def live_channels(self) -> list[XtreamChannel]:
        streams = await self._get(action="get_live_streams")
        if not isinstance(streams, list):
            raise XtreamError("unexpected reply for get_live_streams")
        out: list[XtreamChannel] = []
        for st in streams:
            if not isinstance(st, dict) or st.get("stream_id") is None:
                continue
            archive = str(st.get("tv_archive", "0")) == "1"
            out.append(
                XtreamChannel(
                    stream_id=str(st["stream_id"]),
                    # null fields would otherwise become the text "None"
                    name=str(st.get("name") or "").strip(),
                    logo=str(st.get("stream_icon") or ""),
                    epg_channel_id=str(st.get("epg_channel_id") or ""),
                    category_id=str(st.get("category_id") or ""),
                    num=_int(st.get("num")),
                    tv_archive=archive,
                    tv_archive_days=_int(st.get("tv_archive_duration")) if archive else 0,
                )
            )
        return out

    def xmltv_url(self) -> str:
        return f"{self.base}/xmltv.php?username={self.username}&password={self.password}"


def _int(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        pass
    try:
        return int(float(v))  # "3.0"
    except (TypeError, ValueError, OverflowError):
        return 0
