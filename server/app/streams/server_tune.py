"""Tuning a live channel the server itself opens, for players that aren't the TV app: the
web player (app/web/watch.py) and other apps (app/other_apps.py). Whatever the source's
mode, these never get the provider's address."""

from __future__ import annotations

from sqlalchemy.orm import Session

from .. import links
from ..lineup import source_ids_for
from ..models import Source, SourceChannel
from ..useragents import user_agent_for
from . import health, reconcile
from .slots import Lease, SourceFull, slots
from .urls import live_url


def tune_live(
    s: Session, ch: SourceChannel, *, holder_id: str, holder_name: str, priority: int, user_id: int | None,
    takeover_lease_id: str | None = None,
) -> tuple[Lease, Lease | None, dict | None]:
    """A lease on [ch], or on the same channel from another provider when this one is full,
    down or not working. Returns (lease, lease taken over or None, fallback or None).
    Raises SourceFull, TakeoverRefused or reconcile.ProviderDown."""

    def acquire(src: Source, c: SourceChannel, name: str):
        # HLS-only channels (Pluto TV, say) go through the same relay as the TVs: the
        # player gets the provider's own playlist, with links pointing back here.
        url = live_url(src, c)
        reconcile.check_up(src)
        reconcile.before_tune(s, src, device_id=holder_id, channel_id=c.id)
        return slots.acquire(
            device_id=holder_id, device_name=holder_name, priority=priority,
            source_id=src.id, source_name=src.name, max_streams=src.max_streams,
            channel_id=c.id, channel_name=name, channel_number=c.number,
            takeover_lease_id=takeover_lease_id,
            # The server opens the provider connection.
            upstream_url=url, user_agent=user_agent_for(s, src), via_vpn=src.vpn,
        )

    src, fallback = ch.source, None
    others = links.linked(s, ch, sources=source_ids_for(s, user_id)) if not takeover_lease_id else []
    # The channel didn't play lately (here or on a TV): the same channel from another provider first.
    skip = health.avoid(ch.id, [a.id for a, _ in others]) or set()
    try:
        if skip:
            raise health.ChannelDown()
        lease, victim = acquire(src, ch, ch.name)
    except (SourceFull, reconcile.ProviderDown, health.ChannelDown) as first:
        if takeover_lease_id:
            raise
        for alt, _why in others:
            if alt.id in skip:
                continue
            try:
                lease, victim = acquire(alt.source, alt, f"{alt.name} (for {ch.name})")
            except (SourceFull, reconcile.ProviderDown):
                continue
            what = f"{ch.name} on {src.name}" if isinstance(first, health.ChannelDown) else src.name
            fallback = {"source": alt.source.name, "from_source": what, "channel": alt.name,
                        "why": "full" if isinstance(first, SourceFull) else "down"}
            break
        else:
            if not isinstance(first, health.ChannelDown):
                raise
            lease, victim = acquire(src, ch, ch.name)  # none of the others: this one (it may be back)
    if fallback:
        lease.fallback_from, lease.asked_channel_id, lease.asked_channel_name = src.name, ch.id, ch.name
    if victim is not None:
        lease.took_over = victim.device_name
    return lease, victim, fallback
