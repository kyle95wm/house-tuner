"""HLS passthrough for proxied sources whose channels are HLS (an .m3u8 playlist of
short segments) rather than one continuous MPEG-TS stream.

The server fetches the provider's playlists and segments and passes them on to the TV.
Playlists are rewritten so every link points back at this server: TVs never see the
provider's address or login. Concurrent requests for the same file wait for one
fetch; segments are kept in memory for a minute (SEGMENT_TTL_S), within a
total of CACHE_BYTES across all channels.

Segments with video but no sound (Pluto TV's ads, some of them) get a silent sound track
added (see add_silence): a TV's player that loses the sound track partway through a
stream doesn't find it again afterwards, so the programme after the ads stayed silent.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import posixpath
import time
from collections import OrderedDict
from urllib.parse import urljoin, urlsplit

import httpx

from . import health

log = logging.getLogger("housetuner.hls")

PLAYLIST_TTL_S = 1.0
SEGMENT_TTL_S = 60.0
CACHE_BYTES = 256 * 1024 * 1024
MAX_IDS = 2000
URI_ATTR = re.compile(r'URI="([^"]*)"')
MPEGURL = "application/vnd.apple.mpegurl"


# MPEG-TS stream types (ISO 13818-1 and the usual private ones).
TS_VIDEO = {0x01, 0x02, 0x10, 0x1B, 0x24, 0x42, 0xEA}
TS_SOUND = {0x03, 0x04, 0x0F, 0x11, 0x1C, 0x2D, 0x80, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x8A,
            0x06}  # 0x06: private data, often AC-3 or E-AC-3: counted as sound to be safe


def ts_stream_types(body: bytes) -> set[int] | None:
    """The stream types in an MPEG-TS segment's first programme, or None if it isn't
    readable MPEG-TS (encrypted, say)."""
    if len(body) < 188 * 2 or body[0] != 0x47 or body[188] != 0x47:
        return None

    def section(pid_wanted: int) -> bytes | None:
        for i in range(0, min(len(body), 188 * 400) - 187, 188):
            pkt = body[i:i + 188]
            if pkt[0] != 0x47 or not pkt[1] & 0x40:  # not the start of a section
                continue
            if ((pkt[1] & 0x1F) << 8 | pkt[2]) != pid_wanted:
                continue
            pos = 4
            if pkt[3] & 0x20:  # adaptation field
                pos += 1 + pkt[4]
            if pos >= 188:
                continue
            pos += 1 + pkt[pos]  # pointer field
            return pkt[pos:]
        return None

    pat = section(0)
    if not pat or len(pat) < 12:
        return None
    pmt_pid = None
    end = min(len(pat), 3 + ((pat[1] & 0x0F) << 8 | pat[2]) - 4)
    for j in range(8, end - 3, 4):
        if (pat[j] << 8 | pat[j + 1]) != 0:  # programme 0 is the network PID
            pmt_pid = (pat[j + 2] & 0x1F) << 8 | pat[j + 3]
            break
    pmt = section(pmt_pid) if pmt_pid is not None else None
    if not pmt or len(pmt) < 12:
        return None
    end = min(len(pmt), 3 + ((pmt[1] & 0x0F) << 8 | pmt[2]) - 4)
    j = 12 + ((pmt[10] & 0x0F) << 8 | pmt[11])
    types = set()
    while j + 5 <= end:
        types.add(pmt[j])
        j += 5 + ((pmt[j + 3] & 0x0F) << 8 | pmt[j + 4])
    return types


def lacks_sound(body: bytes) -> bool:
    types = ts_stream_types(body)
    return bool(types) and bool(types & TS_VIDEO) and not types & TS_SOUND


def _kill(proc) -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        pass  # it had already finished


async def _run(args: list[str], data: bytes) -> bytes:
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), timeout=10)
    except asyncio.TimeoutError:
        _kill(proc)
        raise RuntimeError("timed out") from None
    except BaseException:
        _kill(proc)  # cancelled (the TV hung up): don't leave ffmpeg running
        raise
    if proc.returncode != 0:
        raise RuntimeError(err.decode("utf-8", "replace").strip()[-300:])
    return out


async def add_silence(body: bytes) -> bytes:
    """A video-only segment with a silent stereo AAC track (48 kHz, as Pluto TV's
    programmes have) lined up with its video; the video and other streams are copied
    unchanged, timestamps included."""
    probe = (await _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                         "packet=pts_time,duration_time", "-of", "csv=p=0", "-f", "mpegts", "-i", "pipe:0"], body)).decode()
    times = []
    for line in probe.split():
        pts, dur = (line.split(",") + ["", ""])[:2]
        try:
            times.append((float(pts), float(dur) if dur not in ("", "N/A") else 0.0))
        except ValueError:
            continue
    if not times:
        raise RuntimeError("no video timestamps")
    start = min(p for p, _ in times)
    duration = max(p + d for p, d in times) - start
    return await _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-copyts", "-f", "mpegts", "-i", "pipe:0",
                       "-itsoffset", f"{start:.6f}", "-f", "lavfi", "-t", f"{duration:.6f}",
                       "-i", "anullsrc=r=48000:cl=stereo", "-map", "0", "-map", "1:a", "-c", "copy",
                       "-c:a", "aac", "-b:a", "32k", "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1"], body)


class RelayError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


BOM = b"\xef\xbb\xbf"


def _m3u_body(body: bytes) -> bytes:
    """[body] without the leading whitespace and UTF-8 byte order mark some providers send."""
    body = body.lstrip()
    if body.startswith(BOM):
        body = body[len(BOM):].lstrip()
    return body


def _is_m3u(body: bytes) -> bool:
    """Is this a playlist? (A BOM in front still counts: otherwise the playlist would be
    passed on unrewritten, provider links and login included.)"""
    return _m3u_body(body)[:7] == b"#EXTM3U"


def is_hls_url(url: str) -> bool:
    return ".m3u8" in url.lower().split("?")[0] or "type=m3u8" in url.lower()


class _Cache:
    """Fetched files by URL, with in-flight sharing and a total size limit."""

    def __init__(self):
        self.items: OrderedDict[str, tuple[float, bytes, str, str]] = OrderedDict()  # url -> (expires, body, ctype, final url)
        self.size = 0
        self.inflight: dict[str, asyncio.Future] = {}

    def get(self, url: str):
        item = self.items.get(url)
        if item is None:
            return None
        if item[0] < time.monotonic():
            self._drop(url)
            return None
        self.items.move_to_end(url)
        return item

    def put(self, url: str, ttl: float, body: bytes, ctype: str, final: str) -> None:
        if url in self.items:
            self._drop(url)
        self.items[url] = (time.monotonic() + ttl, body, ctype, final)
        self.size += len(body)
        while self.size > CACHE_BYTES and self.items:
            self._drop(next(iter(self.items)))

    def _drop(self, url: str) -> None:
        item = self.items.pop(url, None)
        if item:
            self.size -= len(item[1])


cache = _Cache()


class HlsRelay:
    """One stream's HLS, relayed for the TV (and its pause buffer)."""

    def __init__(self, key: tuple[int, int], url: str, user_agent: str, client: httpx.AsyncClient,
                 source_name: str = "", channel_name: str = "", ids: OrderedDict[str, str] | None = None):
        self.key = key
        self.url = url
        self.user_agent = user_agent
        self.client = client
        self.source_name = source_name
        self.channel_name = channel_name
        # id -> provider URL, only ones we've handed out; the newest MAX_IDS (a live
        # playlist keeps adding segments, so old ones are forgotten). Passed in by the hub
        # when a relay is reopened after a pause, so the links the TV already has still work.
        self.ids: OrderedDict[str, str] = OrderedDict() if ids is None else ids
        # Every lease that has used this relay (the hub keeps [ids] while one is still tuned).
        self.leases: set[str] = set()
        self.hls: dict[str, float] = {}  # lease id -> last request (monotonic)
        # Per TV: the media playlist it fetched last (a provider URL), so a pause buffer
        # (timeshift.py) records the variant that TV was playing.
        self.variant_of: dict[str, str] = {}
        # Leases whose pause buffer is recording this channel: it isn't idle meanwhile.
        self.recording: set[str] = set()
        self.idle_since: float | None = None
        self.opened_at = time.time()

    # -- the same bookkeeping as an Upstream, so the hub can treat both alike
    @property
    def lingering(self) -> bool:
        return not self.hls and not self.recording

    @property
    def viewers(self) -> set:
        return set()

    def touch(self, lease_id: str) -> None:
        self.hls[lease_id] = time.monotonic()
        self.leases.add(lease_id)
        self.idle_since = None

    def drop_hls(self, lease_id: str) -> None:
        if self.hls.pop(lease_id, None) is not None:
            self._check_idle()

    def _check_idle(self) -> None:
        if self.lingering and self.idle_since is None:
            self.idle_since = time.monotonic()

    def add_recording(self, lease_id: str) -> None:
        self.recording.add(lease_id)
        self.leases.add(lease_id)
        self.idle_since = None

    def drop_recording(self, lease_id: str) -> None:
        if lease_id in self.recording:
            self.recording.discard(lease_id)
            self._check_idle()

    def forget_others(self, leases: set[str]) -> None:
        """Drop what's remembered about TVs no longer on this channel."""
        for lid in [x for x in self.variant_of if x not in leases]:
            del self.variant_of[lid]

    def close(self, reason: str = "closed") -> None:
        self.hls.clear()

    def public(self) -> dict:
        return {"source": self.source_name, "channel": self.channel_name, "viewers": len(self.hls),
                "since": int(self.opened_at), "mbps": None, "lingering": self.lingering,
                "recording": len(self.recording)}

    # -- fetching
    def _id(self, url: str) -> str:
        """A short name for a provider URL, keeping its extension (.ts, .m3u8, .key ...)
        so the player can tell what it is."""
        ext = posixpath.splitext(urlsplit(url).path)[1].lower()
        i = hashlib.sha1(url.encode()).hexdigest()[:20] + (ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext) else "")
        self.ids[i] = url
        self.ids.move_to_end(i)
        while len(self.ids) > MAX_IDS:
            self.ids.popitem(last=False)
        return i

    async def _fetch(self, url: str, playlist: bool) -> tuple[bytes, str, str]:
        hit = cache.get(url)
        if hit:
            return hit[1], hit[2], hit[3]
        fut = cache.inflight.get(url)
        if fut is None:
            fut = asyncio.get_running_loop().create_future()
            cache.inflight[url] = fut
            try:
                r = await self.client.get(url, headers={"User-Agent": self.user_agent, "Accept": "*/*"})
                if r.status_code != 200:
                    raise RelayError(f"the provider said HTTP {r.status_code}", r.status_code)
                body, ctype = r.content, r.headers.get("content-type", "")
                is_pl = playlist or _is_m3u(body)
                cache.put(url, PLAYLIST_TTL_S if is_pl else SEGMENT_TTL_S, body, ctype, str(r.url))
                fut.set_result((body, ctype, str(r.url)))
            except httpx.HTTPError as e:
                fut.set_exception(RelayError(f"could not reach the provider ({e.__class__.__name__})"))
            except Exception as e:  # noqa: BLE001 - passed on to everyone waiting
                fut.set_exception(e)
            except BaseException:
                # Cancelled (the request that started the fetch hung up): any other request
                # waiting for this file would otherwise wait forever. It gets an error and retries.
                fut.set_exception(RelayError("cancelled"))
                fut.exception()  # (nobody else may be waiting: don't log it as unhandled)
                raise
            finally:
                cache.inflight.pop(url, None)
        return await asyncio.shield(fut)

    def rewrite(self, text: str, base: str, prefix: str) -> str:
        """Point every link in a playlist at this server ([prefix] + id)."""
        out = []
        for line in text.splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                out.append(prefix + self._id(urljoin(base, s)))
            elif s.startswith("#") and 'URI="' in s:
                out.append(URI_ATTR.sub(lambda m: f'URI="{prefix}{self._id(urljoin(base, m.group(1)))}"', line))
            else:
                out.append(line)
        return "\n".join(out) + "\n"

    async def index(self, prefix: str) -> str:
        try:
            body, _, final = await self._fetch(self.url, playlist=True)
            if not _is_m3u(body):
                raise RelayError("the provider didn't send an HLS playlist", 415)
        except RelayError as e:
            # This channel isn't working (not a full or refusing provider): another provider's
            # copy of it is tried first for a while (health.py).
            if e.status not in (401, 403, 429, 458) and str(e) != "cancelled":
                health.failed(self.key[1])
            raise
        health.working(self.key[1])
        return self.rewrite(_m3u_body(body).decode("utf-8", "replace"), final, prefix)

    async def resource(self, rid: str, prefix: str, lease_id: str | None = None) -> tuple[bytes, str]:
        url = self.ids.get(rid)
        if url is None:
            # Not one we know (its links were forgotten, say): fetching the main playlist
            # again names its variant playlists afresh.
            try:
                await self.index(prefix)
            except RelayError:
                pass
            url = self.ids.get(rid)
        if url is None:
            raise RelayError("unknown file", 404)
        body, ctype, final = await self._fetch(url, playlist=False)
        if _is_m3u(body):
            if lease_id is not None and b"#EXTINF" in body:
                self.variant_of[lease_id] = url  # a media playlist (not a list of variants)
            return self.rewrite(_m3u_body(body).decode("utf-8", "replace"), final, prefix).encode(), MPEGURL
        if lacks_sound(body):
            body = await self._with_silence(url, body)
        return body, ctype or "video/mp2t"

    async def _with_silence(self, url: str, body: bytes) -> bytes:
        """[body] with a silent sound track, made once per segment and shared."""
        key = "silence:" + url
        hit = cache.get(key)
        if hit:
            return hit[1]
        fut = cache.inflight.get(key)
        if fut is None:
            fut = asyncio.get_running_loop().create_future()
            cache.inflight[key] = fut
            try:
                try:
                    fixed = await add_silence(body)
                    if lacks_sound(fixed) or ts_stream_types(fixed) is None:
                        raise RuntimeError("no sound track in the result")
                except Exception as e:  # noqa: BLE001 - the segment as it came is better than none
                    log.warning("%s: couldn't add sound to a silent segment: %s", self.channel_name or "HLS", e)
                    fixed = body
                cache.put(key, SEGMENT_TTL_S, fixed, "video/mp2t", url)
                fut.set_result(fixed)
            except BaseException:
                # Cancelled (the request hung up): any other request waiting gets the segment as it came.
                if not fut.done():
                    fut.set_result(body)
                raise
            finally:
                # Always, or the next request for this segment would wait on it forever.
                cache.inflight.pop(key, None)
        return await asyncio.shield(fut)
