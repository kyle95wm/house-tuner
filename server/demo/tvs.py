"""The demo's TVs: pretend TVs that watch the demo's channels (demo/start.sh runs it).

    DATA_DIR=demo/data python -m demo.tvs [--server URL]

Each TV talks to the server the way the TV app does (the same API): it tunes a channel it
likes, reads the stream, sends heartbeats, and after a while changes channel or switches
off. So the admin page has TVs watching things, a stream to stop, and a provider that can
fill up. They listen for "Send to TV" from the web player like the app does. One more TV waits with a pairing code; once it's approved on the Devices page it
starts watching too. The TVs and their tokens come from demo/seed.py (DATA_DIR/demo-tvs.json).
"""
from __future__ import annotations

import argparse
import json
import logging
import random
import threading
import time

import httpx

log = logging.getLogger("demo.tvs")
SERVER_URL = "https://127.0.0.1:8787"


class FakeTV:
    """One TV. [api]: an httpx.Client for the server's TV API (base URL set)."""

    def __init__(self, api: httpx.Client, info: dict, rnd: random.Random | None = None):
        self.api = api
        self.info = info
        self.token = info.get("token", "")
        self.name = info.get("name") or "New TV"
        self.rnd = rnd or random.Random()
        self.stop = threading.Event()  # set to switch it off for good
        self.wake = threading.Event()  # set when a command arrives (Send to TV)
        self.command: dict | None = None

    # ---- the TV app's API ----------------------------------------------------------------

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "X-App-Version": self.info.get("app_version", "")}

    def pair(self) -> str:
        """Register (or ask again). Returns the pairing code while waiting, "" once approved."""
        r = self.api.post("/api/v1/devices/register", json={
            "device_id": self.info["id"], "claim_secret": self.info["claim"],
            "model": self.info.get("model", ""), "android_version": self.info.get("android", ""),
            "app_version": self.info.get("app_version", ""),
        })
        r.raise_for_status()
        body = r.json()
        if body["status"] == "approved":
            self.token, self.name = body["token"], body.get("name") or self.name
            return ""
        if body["status"] == "revoked":
            raise PermissionError("revoked")
        return body["pairing_code"]

    def channels(self) -> list[int]:
        """The channels in the categories this TV likes (any, if none of those are shown)."""
        r = self.api.get("/api/v1/lineup", headers=self._headers())
        r.raise_for_status()
        lineup = r.json()
        likes = set(self.info.get("likes") or [])
        liked = [cid for p in lineup["providers"] for cat in p["categories"] if cat["name"] in likes
                 for cid in cat["channel_ids"]]
        return liked or [c["id"] for c in lineup["channels"]]

    def tune(self, channel_id: int, takeover: str | None = None) -> dict | None:
        """Start a channel: the server's reply, or None when it can't play now (full, down)."""
        body = {"channel_id": channel_id, **({"takeover_lease_id": takeover} if takeover else {})}
        r = self.api.post("/api/v1/streams/tune", json=body, headers=self._headers())
        if r.status_code in (403, 409, 503):
            return None
        r.raise_for_status()
        return r.json()

    def heartbeat(self, lease_id: str) -> str:
        """"ok", "stopped" (stopped or taken over from the admin page or another TV) or "gone"."""
        r = self.api.post(f"/api/v1/streams/{lease_id}/heartbeat", json={}, headers=self._headers())
        if r.status_code == 200:
            return "ok"
        return "stopped" if r.status_code == 410 else "gone"

    def release(self, lease_id: str) -> None:
        self.api.delete(f"/api/v1/streams/{lease_id}", headers=self._headers())

    def listen(self, wait: float = 25) -> dict | None:
        """Wait for a command from the web player ("Send to TV"), as the app does while open."""
        r = self.api.get("/api/v1/devices/listen", params={"wait": wait}, headers=self._headers(),
                         timeout=wait + 15)
        r.raise_for_status()
        cmd = r.json().get("command")
        if cmd and cmd.get("type") == "play":
            self.command = cmd
            self.wake.set()
        return cmd

    def _listening(self) -> None:
        while not self.stop.is_set():
            if not self.token:
                self.stop.wait(5)
                continue
            try:
                self.listen()
            except httpx.HTTPError:
                self.stop.wait(5)

    def _sleep(self, seconds: float) -> bool:
        """Wait; True as soon as it's switched off or a command arrives."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if self.stop.is_set() or self.wake.is_set():
                return True
            time.sleep(min(0.5, left))
        return self.stop.is_set() or self.wake.is_set()

    # ---- watching --------------------------------------------------------------------------

    def watch(self, seconds: float, channel: int | None = None, takeover: str | None = None,
              read_stream: bool = True) -> str:
        """Watch a channel (one it likes, unless given) for up to [seconds], or until switched
        off or a command arrives. Returns how it ended: "done", "stopped", "gone", or "busy"
        when nothing could play."""
        if channel is None:
            choices = self.channels()
            if not choices:
                return "busy"
            channel = self.rnd.choice(choices)
        reply = self.tune(channel, takeover)
        if reply is None:
            return "busy"
        lease = reply["lease_id"]
        reading = threading.Event()
        if read_stream:
            threading.Thread(target=self._read, args=(reply["url"], reply.get("proxied"), reading),
                             daemon=True).start()
        ended, until = "done", time.monotonic() + seconds
        try:
            while time.monotonic() < until:
                if self._sleep(min(reply.get("heartbeat_s", 10), max(0.0, until - time.monotonic()))):
                    break
                ended = self.heartbeat(lease)
                if ended != "ok":
                    break
            else:
                ended = "done"
            if ended in ("ok", "done"):
                self.release(lease)
                ended = "done"
        finally:
            reading.set()
        return ended

    def _read(self, url: str, proxied: bool, done: threading.Event) -> None:
        """Read the stream like a player would (and throw it away), until [done]."""
        headers = self._headers() if proxied else {}
        try:
            with httpx.Client(verify=False, timeout=30) as c, c.stream("GET", url, headers=headers) as r:
                for _ in r.iter_bytes(65536):
                    if done.is_set():
                        return
        except httpx.HTTPError:
            pass

    def run(self) -> None:
        """Watch and switch off, on and off, until stopped. Waits for approval first, and
        again after being revoked (as the app does)."""
        threading.Thread(target=self._listening, daemon=True).start()
        self._sleep(self.rnd.uniform(5, 90))  # not all at once
        while not self.stop.is_set():
            if not self.token:
                try:
                    code = self.pair()
                except (httpx.HTTPError, PermissionError):
                    code = "?"
                if code:
                    self.stop.wait(5)
                else:
                    log.info("%s was approved", self.name)
                continue
            cmd, self.command = self.command, None
            self.wake.clear()
            try:
                if cmd:
                    log.info("%s: playing what %s sent", self.name, cmd.get("from"))
                    ended = self.watch(self.rnd.uniform(4, 12) * 60, cmd["channel_id"], cmd.get("takeover_lease_id"))
                else:
                    ended = self.watch(self.rnd.uniform(4, 12) * 60)
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 401:
                    log.info("%s was revoked", self.name)
                    self.token = ""
                    continue
                ended = "busy"
            except httpx.HTTPError as e:
                log.info("%s: %s", self.name, e)
                ended = "busy"
            # Off for a while; longer after being stopped from the admin page.
            pause = {"done": (1, 6), "busy": (1, 3), "stopped": (5, 10), "gone": (1, 3)}[ended]
            self._sleep(self.rnd.uniform(*pause) * 60)

def main() -> None:
    from app.config import get_settings
    from demo.seed import tvs_file

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", default=SERVER_URL, help="the server's TV address")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    tvs = []
    for info in json.loads(tvs_file(get_settings().data_dir).read_text()):
        # The server's own certificate, made for its TVs: not one this checks.
        api = httpx.Client(base_url=args.server, verify=False, timeout=30)
        tv = FakeTV(api, info)
        threading.Thread(target=tv.run, daemon=True).start()
        tvs.append(tv)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        for tv in tvs:
            tv.stop.set()


if __name__ == "__main__":
    main()
