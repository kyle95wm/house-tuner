"""Lineup and favourites for the TV app: the household's, or its account's own (see lineup.py)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import recordings, releases
from ..auth import current_device
from ..db import bump_lineup_version, get_session, get_setting
from ..lineup import (
    FavouriteError,
    create_fav_group,
    delete_fav_group,
    lineup_payload,
    lists_owner,
    move_group,
    move_member,
    set_membership,
)
from ..models import Device, FavGroup

router = APIRouter(prefix="/api/v1", tags=["lineup"], dependencies=[Depends(current_device)])


def _version(s: Session) -> dict:
    return {"version": int(get_setting(s, "lineup_version") or "1")}


def _group(s: Session, group_id: int, device: Device) -> FavGroup:
    """One of the lists this TV shows; anyone else's is "not found"."""
    g = s.get(FavGroup, group_id)
    if g is None or g.user_id != lists_owner(s, device):
        raise HTTPException(404, {"reason": "no_such_group"})
    return g


@router.get("/lineup")
def get_lineup(device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    return lineup_payload(s, lists_owner(s, device), device.user_id)


@router.get("/lineup/version")
def get_lineup_version(device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    """Cheap poll: TVs refetch /lineup only when this number changes. Also carries an
    update offer from the admin page, and what this server can do for the app."""
    # second_picture: tune accepts "second" (multi view). Older servers would have taken it
    # for a channel change and stopped the main picture, so apps only offer it when this says so.
    # recordings: this server records (api/recordings.py).
    return {**_version(s), "offer_update": releases.take_offer(device.id), "second_picture": True, "recordings": recordings.on()}




class NewGroupIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    source_id: int


class RenameIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class MoveIn(BaseModel):
    delta: int = Field(ge=-1, le=1)


@router.post("/favourites")
def create_group(body: NewGroupIn, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    try:
        g = create_fav_group(s, body.name, body.source_id, lists_owner(s, device))
    except FavouriteError as e:
        raise HTTPException(400, {"reason": "invalid", "message": str(e)}) from e
    return {"id": g.id, **_version(s)}


@router.patch("/favourites/{group_id}")
def rename_group(group_id: int, body: RenameIn, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    g = _group(s, group_id, device)
    if g.builtin:
        raise HTTPException(403, {"reason": "builtin_group"})
    g.name = body.name.strip()
    bump_lineup_version(s)
    return _version(s)


@router.delete("/favourites/{group_id}")
def delete_group(group_id: int, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    g = _group(s, group_id, device)
    if g.builtin:
        raise HTTPException(403, {"reason": "builtin_group"})
    delete_fav_group(s, g)
    bump_lineup_version(s)
    return _version(s)


@router.post("/favourites/{group_id}/move")
def move_fav_group(group_id: int, body: MoveIn, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    move_group(s, _group(s, group_id, device), body.delta)
    return _version(s)


@router.post("/favourites/{group_id}/channels/{channel_id}/move")
def move_fav_channel(group_id: int, channel_id: int, body: MoveIn, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    move_member(s, _group(s, group_id, device), channel_id, body.delta)
    return _version(s)


@router.put("/favourites/{group_id}/channels/{channel_id}")
def add_channel(group_id: int, channel_id: int, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    try:
        set_membership(s, _group(s, group_id, device), channel_id, True)
    except FavouriteError as e:
        raise HTTPException(400, {"reason": "invalid", "message": str(e)}) from e
    return _version(s)


@router.delete("/favourites/{group_id}/channels/{channel_id}")
def remove_channel(group_id: int, channel_id: int, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    set_membership(s, _group(s, group_id, device), channel_id, False)
    return _version(s)
