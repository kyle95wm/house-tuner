"""Provider accounts running out: Xtream providers report an expiry date and a status
(refreshed with the channel list), so the admin page can warn before the TVs go dark."""

from __future__ import annotations

import time
from datetime import datetime, timezone

WARN_DAYS = 14


def account_warning(src, now: float | None = None) -> dict | None:
    """{"level": "expired" | "inactive" | "soon", "days", "date", "text"}, or None when fine
    (or the provider doesn't say)."""
    if not src.enabled or src.type != "xtream":
        return None
    info = src.account_info or {}
    now = time.time() if now is None else now
    status = str(info.get("status") or "")
    exp = _expiry_seconds(info.get("exp_date"))
    date = datetime.fromtimestamp(exp, timezone.utc).strftime("%-d %b %Y") if exp else ""
    days = int((exp - now) // 86400) if exp else None
    if exp and exp <= now:
        return {"level": "expired", "days": days, "date": date,
                "text": f"{src.name}'s account expired on {date}. Its channels won't play until it's renewed."}
    if status and status.lower() != "active":
        return {"level": "inactive", "days": days, "date": date,
                "text": f"{src.name} reports its account as “{status}”. Its channels may not play."}
    if exp and days is not None and days < WARN_DAYS:
        when = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"
        trial = " (a trial)" if info.get("is_trial") in (True, 1, "1") else ""
        return {"level": "soon", "days": days, "date": date,
                "text": f"{src.name}'s account{trial} expires {when}, on {date}. Renew it with the provider, then press Refresh on Sources to update the date here."}
    return None


def _expiry_seconds(raw) -> int:
    """exp_date as epoch seconds, or 0 when the provider gives none we can use. Panels send
    it as a number or a string, sometimes with a decimal point ("1893456000.0") and
    sometimes in milliseconds; this is a template global, so it must never raise."""
    try:
        exp = int(float(raw or 0))
    except (TypeError, ValueError, OverflowError):
        return 0
    if exp > 10**11:  # milliseconds (10**11 seconds is the year 5138)
        exp //= 1000
    try:
        datetime.fromtimestamp(exp, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return 0
    return exp if exp > 0 else 0
