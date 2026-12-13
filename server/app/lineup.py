"""What the TVs see: every included provider channel, plus favourites.

Favourites are the household's, or an account's own: a TV assigned to an account that
has its own lists shows only those (see lists_owner); "owner" below is that account's
user id, or None for the household.

Order on a TV, top to bottom:
  1. Favourites (global, any provider)
  2. Custom favourite groups, each tied to one provider ("Provider A · Sports")
  3. Each provider, in admin order, with its included categories in provider order
"""

from __future__ import annotations

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, selectinload

from . import nightmode
from .db import bump_lineup_version, get_setting
from .models import Device, FavGroup, FavGroupChannel, Source, SourceCategory, SourceChannel, User

HOUSEHOLD_MAIN = "favourites"


class FavouriteError(Exception):
    """A favourites change that isn't allowed; the message is shown to the user."""


def visible_channels_stmt():
    """Channels a TV may see: enabled source, still listed, not excluded, category included."""
    return (
        select(SourceChannel)
        .join(Source, SourceChannel.source_id == Source.id)
        .outerjoin(SourceCategory, SourceChannel.category_id == SourceCategory.id)
        .where(
            Source.enabled.is_(True),
            SourceChannel.present.is_(True),
            SourceChannel.excluded.is_(False),
            (SourceCategory.id.is_(None)) | (SourceCategory.excluded.is_(False)),
        )
    )


def fav_label(g: FavGroup) -> str:
    return f"{g.source.name} · {g.name}" if g.source is not None else g.name


def main_marker(owner: int | None) -> str:
    """The builtin value of an owner's main Favourites list."""
    return HOUSEHOLD_MAIN if owner is None else f"{HOUSEHOLD_MAIN}:{owner}"


def _owned(stmt, owner: int | None):
    return stmt.where(FavGroup.user_id.is_(None) if owner is None else FavGroup.user_id == owner)


def may_manage_lists(user: User | None, owner: int | None) -> bool:
    """In the admin UI: anyone may manage their own lists, the household's need the
    Favourites permission, and owners can manage everyone's."""
    from .users import can

    if user is None or not user.active:
        return False
    if owner is None:
        return can(user, "favourites")
    return user.owner or user.id == owner


def has_own_lists(s: Session, user_id: int | None) -> bool:
    return user_id is not None and s.scalar(select(FavGroup.id).where(FavGroup.builtin == main_marker(user_id))) is not None


def lists_owner(s: Session, device: Device) -> int | None:
    """Whose favourites [device] shows: its account's, once that account has its own."""
    return device.user_id if has_own_lists(s, device.user_id) else None


def accounts_with_lists(s: Session) -> list[User]:
    ids = select(FavGroup.user_id).where(FavGroup.user_id.is_not(None), FavGroup.builtin.is_not(None))
    return list(s.scalars(select(User).where(User.id.in_(ids)).order_by(User.name, User.username)))


def ensure_own_lists(s: Session, user_id: int, copy_household: bool = True) -> bool:
    """Give an account its own lists (its main Favourites list), started as a copy of the
    household's groups, folders and channels unless [copy_household] is off. Returns
    False if it already had them."""
    if has_own_lists(s, user_id):
        return False
    main = FavGroup(name="Favourites", sort=0, builtin=main_marker(user_id), user_id=user_id)
    s.add(main)
    if copy_household:
        copies: dict[int, FavGroup] = {}
        for g in ordered_fav_groups(s, None):
            c = main if g.builtin else FavGroup(
                name=g.name, source_id=g.source_id, sort=g.sort, folder=g.folder, user_id=user_id)
            if c is not main:
                s.add(c)
            copies[g.id] = c
        s.flush()
        for g in ordered_fav_groups(s, None):
            c = copies[g.id]
            if g.parent_id in copies:
                c.parent_id = copies[g.parent_id].id
            for m in g.members:
                s.add(FavGroupChannel(group_id=c.id, channel_id=m.channel_id, sort=m.sort))
    s.flush()
    bump_lineup_version(s)
    return True


def clear_household_lists(s: Session) -> None:
    """Empty the household's lists: every group and folder goes, and the main Favourites
    list is emptied (it always stays). Used to move them to an account."""
    groups = ordered_fav_groups(s, None)
    for g in groups:
        g.parent_id = None
    s.flush()
    for g in groups:
        if g.builtin:
            g.members.clear()
        else:
            s.delete(g)
    bump_lineup_version(s)


def remove_own_lists(s: Session, user_id: int) -> int:
    """Delete an account's own lists; its TVs go back to the household's. Returns how many
    lists went."""
    groups = s.scalars(select(FavGroup).where(FavGroup.user_id == user_id)).all()
    for g in groups:
        g.parent_id = None
    s.flush()
    for g in groups:
        s.delete(g)
    for d in s.scalars(select(Device).where(Device.user_id == user_id, ~Device.id.like("web-%"))):
        d.user_id = None
    bump_lineup_version(s)
    return len(groups)


def ordered_fav_groups(s: Session, owner: int | None = None) -> list[FavGroup]:
    """One owner's lists: Favourites first, then each provider's groups and folders in
    order, each folder followed by the groups in it."""
    groups = s.scalars(
        _owned(select(FavGroup), owner).options(selectinload(FavGroup.source), selectinload(FavGroup.members))
    ).all()

    def key(g: FavGroup):
        return (g.builtin is None, g.source.sort if g.source else 0, g.source.name if g.source else "",
                g.sort, g.name.lower())

    folders = {g.id for g in groups if g.folder}
    inside: dict[int, list[FavGroup]] = {}
    for g in groups:
        if g.parent_id in folders and not g.folder:
            inside.setdefault(g.parent_id, []).append(g)
    out = []
    for g in sorted((g for g in groups if g.folder or g.parent_id not in folders), key=key):
        out.append(g)
        if g.folder:
            out.extend(sorted(inside.get(g.id, []), key=key))
    return out


def create_fav_folder(s: Session, name: str, source_id: int, owner: int | None = None) -> FavGroup:
    g = create_fav_group(s, name, source_id, owner)
    g.folder = True
    return g


def set_fav_parent(s: Session, group: FavGroup, folder_id: int | None) -> None:
    """Put a group in one of its provider's folders, or (None) back at the top."""
    if folder_id is None:
        group.parent_id = None
        return
    folder = s.get(FavGroup, folder_id)
    if folder is None or not folder.folder:
        raise FavouriteError("That folder no longer exists.")
    if group.folder or group.builtin:
        raise FavouriteError("Folders and the main Favourites list can't go in a folder.")
    if folder.source_id != group.source_id or folder.user_id != group.user_id:
        raise FavouriteError("A folder only holds its own provider's groups.")
    group.parent_id = folder.id


def delete_fav_group(s: Session, group: FavGroup) -> None:
    """Delete a group; a folder's groups move back to the top, untouched."""
    if group.folder:
        for child in s.scalars(select(FavGroup).where(FavGroup.parent_id == group.id)):
            child.parent_id = None
    s.delete(group)


def next_fav_sort(s: Session, source_id: int | None, owner: int | None = None) -> int:
    stmt = _owned(select(func.max(FavGroup.sort)), owner)
    stmt = stmt.where(FavGroup.source_id.is_(None) if source_id is None else FavGroup.source_id == source_id)
    return (s.scalar(stmt) or 0) + 1


def create_fav_group(s: Session, name: str, source_id: int, owner: int | None = None) -> FavGroup:
    name = name.strip()
    if not name:
        raise FavouriteError("Give the group a name.")
    if s.get(Source, source_id) is None:
        raise FavouriteError("Choose which provider the group is for.")
    g = FavGroup(name=name[:60], source_id=source_id, sort=next_fav_sort(s, source_id, owner), user_id=owner)
    s.add(g)
    s.flush()
    bump_lineup_version(s)
    return g


def set_membership(s: Session, group: FavGroup, channel_id: int, on: bool) -> bool:
    """Add or remove a channel. Returns True if anything changed."""
    existing = s.get(FavGroupChannel, (group.id, channel_id))
    if on and group.folder:
        raise FavouriteError("A folder holds groups, not channels: add it to one of its groups.")
    if on:
        if existing is not None:
            return False
        ch = s.get(SourceChannel, channel_id)
        if ch is None:
            raise FavouriteError("That channel no longer exists.")
        if group.source_id is not None and ch.source_id != group.source_id:
            raise FavouriteError("This group only holds channels from its own provider.")
        max_sort = s.scalar(
            select(func.max(FavGroupChannel.sort)).where(FavGroupChannel.group_id == group.id)
        )
        s.add(FavGroupChannel(group_id=group.id, channel_id=channel_id, sort=(max_sort or 0) + 1))
    else:
        if existing is None:
            return False
        s.delete(existing)
    bump_lineup_version(s)
    return True


def _swap(items: list, index: int, delta: int) -> bool:
    j = index + delta
    if index < 0 or not 0 <= j < len(items):
        return False
    items[index], items[j] = items[j], items[index]
    for i, item in enumerate(items):
        item.sort = i + 1
    return True


def move_group(s: Session, group: FavGroup, delta: int) -> bool:
    """Move a custom group up (-1) or down (+1) among its provider's groups."""
    if group.builtin:
        return False
    siblings = sorted(
        # Within its folder, or among the provider's top-level groups and folders.
        s.scalars(_owned(select(FavGroup), group.user_id).where(FavGroup.source_id == group.source_id, FavGroup.builtin.is_(None),
                                         FavGroup.parent_id.is_(None) if group.parent_id is None
                                         else FavGroup.parent_id == group.parent_id)).all(),
        key=lambda g: (g.sort, g.name.lower()),
    )
    moved = _swap(siblings, siblings.index(group), delta)
    if moved:
        bump_lineup_version(s)
    return moved


def move_member(s: Session, group: FavGroup, channel_id: int, delta: int) -> bool:
    """Move a channel up (-1) or down (+1) within a favourite group."""
    members = sorted(
        s.scalars(select(FavGroupChannel).where(FavGroupChannel.group_id == group.id)).all(),
        key=lambda m: m.sort,
    )
    index = next((i for i, m in enumerate(members) if m.channel_id == channel_id), -1)
    moved = _swap(members, index, delta)
    if moved:
        bump_lineup_version(s)
    return moved


def number_ranges(s: Session) -> dict[int, tuple[int, int]]:
    """Channel numbers each source uses, as (first, last), from its current channels."""
    offset = case((SourceChannel.num > 0, SourceChannel.num - 1), else_=SourceChannel.position)
    rows = s.execute(
        select(SourceChannel.source_id, func.min(offset), func.max(offset))
        .where(SourceChannel.present.is_(True))
        .group_by(SourceChannel.source_id)
    ).all()
    starts = dict(s.execute(select(Source.id, Source.number_start)).all())
    return {sid: (starts[sid] + lo, starts[sid] + hi) for sid, lo, hi in rows if sid in starts}


def number_overlaps(s: Session) -> dict[int, list[str]]:
    """For each enabled source, the other enabled sources whose channel numbers clash with it."""
    ranges = number_ranges(s)
    enabled = {src.id: src.name for src in s.scalars(select(Source).where(Source.enabled.is_(True)))}
    clashes: dict[int, list[str]] = {}
    for a, (a_lo, a_hi) in ranges.items():
        for b, (b_lo, b_hi) in ranges.items():
            if a != b and a in enabled and b in enabled and a_lo <= b_hi and b_lo <= a_hi:
                clashes.setdefault(a, []).append(enabled[b])
    return clashes


def next_number_start(s: Session) -> int:
    """A start for a new source: the next round thousand after every number in use, plus one."""
    ends = [hi for _, hi in number_ranges(s).values()]
    ends += [start for start in s.scalars(select(Source.number_start))]
    return (max(ends) // 1000 + 1) * 1000 + 1 if ends else 1


def lineup_payload(s: Session, owner: int | None = None) -> dict:
    channels = s.scalars(
        visible_channels_stmt()
        .options(selectinload(SourceChannel.source), selectinload(SourceChannel.category).selectinload(SourceCategory.source))
        .order_by(Source.sort, Source.name, SourceChannel.position)
    ).all()
    visible = {c.id for c in channels}
    by_category: dict[int | None, list[int]] = {}
    for c in channels:
        by_category.setdefault(c.category_id, []).append(c.id)

    providers = []
    for src in s.scalars(
        select(Source)
        .where(Source.enabled.is_(True))
        .options(selectinload(Source.categories))
        .order_by(Source.sort, Source.name)
    ):
        cats = [
            {"id": cat.id, "name": cat.name, "channel_ids": by_category.get(cat.id, [])}
            for cat in src.categories
            if cat.present and not cat.excluded and by_category.get(cat.id)
        ]
        providers.append({"id": src.id, "name": src.name, "categories": cats})

    groups = [g for g in ordered_fav_groups(s, owner) if g.source is None or g.source.enabled]
    folder_ids = {g.id for g in groups if g.folder}

    def ids_of(g: FavGroup) -> list[int]:
        if not g.folder:
            return [m.channel_id for m in g.members if m.channel_id in visible]
        # Apps before folders show a folder as one list: everything in its groups.
        seen: dict[int, None] = {}
        for child in groups:
            if child.parent_id == g.id:
                seen.update((m.channel_id, None) for m in child.members if m.channel_id in visible)
        return list(seen)

    favourites = [
        {
            "id": g.id,
            "name": g.name,
            "label": fav_label(g),
            "source_id": g.source_id,
            "builtin": HOUSEHOLD_MAIN if g.builtin else None,  # the app knows one main list
            "folder": g.folder,
            "parent_id": g.parent_id if g.parent_id in folder_ids else None,
            "channel_ids": ids_of(g),
        }
        for g in groups
    ]

    return {
        "version": int(get_setting(s, "lineup_version") or "1"),
        "favourites": favourites,
        "providers": providers,
        # The compressor and limiter for channels with "night_mode" (nightmode.py).
        "night_mode": nightmode.params(s),
        "channels": [
            {
                "id": c.id,
                "number": c.number,
                "name": c.name,
                "logo": c.logo,
                "epg_id": c.epg_id,  # the guide channel in use ("" if none)
                "catchup_days": c.catchup_days,
                "source_id": c.source_id,
                # Only where it's on: "false" on tens of thousands of channels adds up.
                **({"night_mode": True} if nightmode.is_on(c) else {}),
            }
            for c in channels
        ],
    }
