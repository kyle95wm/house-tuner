"""What other devices are watching live: the "On other TVs" group on the TVs and /watch.

One entry per channel, oldest first, with the names of the devices on it. Catch-up and the
asking device's own stream are left out. A fallback stream (its provider was full) is
listed under the channel actually playing; if that channel is hidden from the TVs, under
the channel the device asked for instead.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from ..lineup import visible_channels_stmt
from ..models import Device, Source, SourceChannel
from .slots import is_recording, owner_device, slots


def others_watching(s: Session, device: Device) -> list[tuple[SourceChannel, list[str]]]:
    # This device's own pictures aren't someone else's (a browser's second picture included).
    leases = [x for x in slots.active() if owner_device(x.device_id) != device.id and not x.catchup_title
              and not is_recording(x.device_id)]
    if not leases:
        return []
    wanted = {i for x in leases for i in (x.channel_id, x.asked_channel_id) if i}
    visible = {c.id: c for c in s.scalars(
        visible_channels_stmt(device.user_id).where(SourceChannel.id.in_(wanted)))}
    out: dict[int, tuple[SourceChannel, list[str]]] = {}
    for x in leases:  # oldest first
        ch = visible.get(x.channel_id) or visible.get(x.asked_channel_id)
        if ch is None:
            continue
        names = out.setdefault(ch.id, (ch, []))[1]
        if x.device_name not in names:
            names.append(x.device_name)
    return list(out.values())
