"""JSON endpoints for the favourites editor: browse a provider's categories and channels,
and add, remove or reorder a group's channels without reloading the page."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .. import users as accounts
from ..auth import check_csrf, current_user, require_admin
from ..db import session_scope
from ..lineup import FavouriteError, available, may_manage_lists, move_member, set_membership, source_ids_for, visible_channels_stmt
from ..models import FavGroup, FavGroupChannel, Source, SourceCategory, SourceChannel

# Signed in is enough here: each group checks who may manage it (may_manage_lists).
router = APIRouter(prefix="/admin/favourites", dependencies=[Depends(require_admin)])

MAX_RESULTS = 600


def _group(s: Session, gid: int, request: Request) -> FavGroup:
    g = s.get(FavGroup, gid)
    if g is None:
        raise HTTPException(404)
    if not may_manage_lists(current_user(request), g.user_id):
        raise HTTPException(403)
    return g


def _channel(c: SourceChannel, in_group: set[int], sources: frozenset[int]) -> dict:
    return {
        "id": c.id,
        "number": c.number,
        "name": c.name,
        "logo": c.logo,
        "category": c.category.name if c.category else "",
        "source": c.source.name,
        "in_group": c.id in in_group,
        "hidden": not c.present or c.excluded or c.source_id not in sources,
    }


def _members(s: Session, g: FavGroup) -> list[dict]:
    rows = s.scalars(
        select(FavGroupChannel)
        .where(FavGroupChannel.group_id == g.id)
        .order_by(FavGroupChannel.sort)
        .options(
            selectinload(FavGroupChannel.channel).selectinload(SourceChannel.source),
            selectinload(FavGroupChannel.channel).selectinload(SourceChannel.category),
        )
    ).all()
    sources = source_ids_for(s, g.user_id)
    return [_channel(m.channel, set(), sources) | {"in_group": True} for m in rows]


def _in_group(s: Session, g: FavGroup) -> set[int]:
    return set(s.scalars(select(FavGroupChannel.channel_id).where(FavGroupChannel.group_id == g.id)))


@router.get("/{gid}/data")
def data(gid: int, request: Request):
    with session_scope() as s:
        g = _group(s, gid, request)
        if g.source_id is not None:
            sources = [s.get(Source, g.source_id)]
        else:
            sources = s.scalars(select(Source).where(Source.enabled.is_(True), available(g.user_id)).order_by(Source.sort, Source.id)).all()
        return {
            "group": {"id": g.id, "source_id": g.source_id},
            "sources": [{"id": x.id, "name": x.name} for x in sources if x is not None],
            "members": _members(s, g),
        }


@router.get("/{gid}/categories")
def categories(gid: int, source_id: int, request: Request):
    with session_scope() as s:
        g = _group(s, gid, request)
        if g.source_id is not None and g.source_id != source_id:
            raise HTTPException(400, "This group only holds channels from its own provider.")
        counts = dict(
            s.execute(
                visible_channels_stmt(g.user_id)
                .with_only_columns(SourceChannel.category_id, func.count())
                .where(SourceChannel.source_id == source_id)
                .group_by(SourceChannel.category_id)
            ).all()
        )
        cats = s.scalars(
            select(SourceCategory)
            .where(SourceCategory.source_id == source_id, SourceCategory.excluded.is_(False), SourceCategory.present.is_(True))
            .order_by(SourceCategory.sort)
        ).all()
        out = [{"id": c.id, "name": c.name, "count": counts.get(c.id, 0)} for c in cats if counts.get(c.id)]
        if counts.get(None):
            out.append({"id": 0, "name": "Uncategorised", "count": counts[None]})
        return out


@router.get("/{gid}/channels")
def channels(gid: int, request: Request, source_id: int | None = None, category_id: int | None = None, q: str = ""):
    with session_scope() as s:
        g = _group(s, gid, request)
        stmt = visible_channels_stmt(g.user_id).options(
            selectinload(SourceChannel.source), selectinload(SourceChannel.category)
        )
        if g.source_id is not None:
            stmt = stmt.where(SourceChannel.source_id == g.source_id)
        elif source_id:
            stmt = stmt.where(SourceChannel.source_id == source_id)
        if category_id is not None:
            stmt = stmt.where(
                SourceChannel.category_id.is_(None) if category_id == 0 else SourceChannel.category_id == category_id
            )
        q = q.strip()
        if q:
            stmt = stmt.where(SourceChannel.name.ilike(f"%{q}%"))
        elif category_id is None:
            return []  # pick a category or type something
        rows = s.scalars(stmt.order_by(Source.sort, SourceChannel.position).limit(MAX_RESULTS)).all()
        in_group, sources = _in_group(s, g), source_ids_for(s, g.user_id)
        return [_channel(c, in_group, sources) for c in rows]


class MembersIn(BaseModel):
    channel_ids: list[int] = Field(max_length=2000)
    on: bool


class MoveIn(BaseModel):
    delta: int = Field(ge=-1, le=1)


def _csrf(request: Request) -> None:
    check_csrf(request, request.headers.get("x-csrf", ""))


@router.post("/{gid}/members")
def members(gid: int, body: MembersIn, request: Request):
    _csrf(request)
    with session_scope() as s:
        g = _group(s, gid, request)
        changed = 0
        try:
            for cid in body.channel_ids:
                changed += set_membership(s, g, cid, body.on)
        except FavouriteError as e:
            raise HTTPException(400, str(e)) from e
        if changed:
            names = [c.name for c in s.scalars(select(SourceChannel).where(SourceChannel.id.in_(body.channel_ids)))]
            shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
            accounts.audit(s, current_user(request), f"Group {g.name}: {'added' if body.on else 'removed'} {shown}")
        s.flush()
        return {"changed": changed, "members": _members(s, g)}


@router.post("/{gid}/members/{cid}/move")
def move(gid: int, cid: int, body: MoveIn, request: Request):
    _csrf(request)
    with session_scope() as s:
        g = _group(s, gid, request)
        move_member(s, g, cid, body.delta)  # bumps the lineup version itself
        s.flush()
        return {"members": _members(s, g)}
