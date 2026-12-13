"""Published APKs: DATA_DIR/releases/HouseTuner-<name>-<code>.apk (see build-apk.sh --publish).

Served to new TVs by the plain-HTTP install page, and to paired TVs by the in-app updater.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .config import get_settings

log = logging.getLogger(__name__)

APK_RE = re.compile(r"HouseTuner-(?P<name>[\w.]+)-(?P<code>\d+)\.apk$")


@dataclass(frozen=True)
class Release:
    path: Path
    version_name: str
    version_code: int

    @property
    def size(self) -> int:
        return self.path.stat().st_size

    @property
    def sha256(self) -> str:
        st = self.path.stat()
        return _sha256(str(self.path), st.st_size, st.st_mtime)


@lru_cache(maxsize=16)
def _sha256(path: str, size: int, mtime: float) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def releases() -> list[Release]:
    """Published APKs, oldest version first. Two files with the same versionCode (a rebuild
    published under another name) are both listed, the newer file last: latest() and
    by_code() both pick that one, so a TV never gets one file's checksum and the other's bytes."""
    folder = get_settings().data_dir / "releases"
    found = []
    for p in folder.glob("HouseTuner-*.apk") if folder.is_dir() else []:
        m = APK_RE.search(p.name)
        if m:
            try:
                mtime = p.stat().st_mtime
            except OSError:  # removed while we looked
                continue
            found.append((int(m["code"]), mtime, p.name, Release(p, m["name"], int(m["code"]))))
    found.sort(key=lambda x: x[:3])
    _warn_duplicates([r for *_, r in found])
    return [r for *_, r in found]


_warned: set[tuple[str, ...]] = set()


def _warn_duplicates(rs: list[Release]) -> None:
    by_code: dict[int, list[str]] = {}
    for r in rs:
        by_code.setdefault(r.version_code, []).append(r.path.name)
    for code, names in by_code.items():
        if len(names) > 1 and tuple(names) not in _warned:
            _warned.add(tuple(names))
            log.warning("Releases with the same versionCode %d: %s. Serving the newest file, %s; "
                        "remove the others.", code, ", ".join(names), names[-1])


def by_code(code: int) -> Release | None:
    """The APK served for [code]: the newest file if there are several (as latest())."""
    return next((r for r in reversed(releases()) if r.version_code == code), None)


# TVs the admin asked to show the update dialog (in memory: an offer is only worth
# making while the server is up). Delivered once, with the TV's next heartbeat or poll.
_offers: set[str] = set()


def offer_update(device_id: str) -> None:
    _offers.add(device_id)


def take_offer(device_id: str) -> bool:
    if device_id in _offers:
        _offers.discard(device_id)
        return True
    return False


def parse_app_version(text: str) -> tuple[str, int | None]:
    """A TV's X-App-Version: "0.6.0 (8)" (newer apps) or just "0.6.0"."""
    m = re.match(r"\s*([\w.]+)(?:\s*\((\d+)\))?", text or "")
    if not m:
        return "", None
    return m[1], int(m[2]) if m[2] else None


def _name_key(name: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in name.split("."))


def app_status(text: str) -> dict:
    """How a TV's app compares with the newest published version, for the admin page."""
    name, code = parse_app_version(text)
    newest = latest()
    if not name:
        return {"name": "", "code": None, "state": "unknown"}
    if newest is None:
        state = "unknown"
    elif code is not None:
        state = "current" if code >= newest.version_code else "behind"
    else:
        state = "current" if _name_key(name) >= _name_key(newest.version_name) else "behind"
    return {"name": name, "code": code, "state": state, "newest": newest.version_name if newest else ""}


def latest() -> Release | None:
    rs = releases()
    return rs[-1] if rs else None
