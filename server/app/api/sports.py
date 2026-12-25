"""The sports hub for the TVs: games on now and over the next two days (app/sports.py), and
the teams this TV's household (or account) follows."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import badges, scores, sports
from ..auth import current_device
from ..db import get_session
from ..lineup import lists_owner
from ..models import Device
from ..streams import health

router = APIRouter(prefix="/api/v1/sports", tags=["sports"])


class ChannelIn(BaseModel):
    working: bool


class TeamIn(BaseModel):
    name: str = Field(max_length=100)
    sport: str = Field(default="", max_length=40)


@router.get("")
def games(airings: int | None = Query(None, ge=1, le=50), calendar: bool = False,
          device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    """[airings]: only the best few channels for each game (the TVs ask for 3), the number
    left out in "more"; /games/{id} has them all. [calendar]: with team names, badges and
    leagues from the sports calendar, for apps that show them (0.9.44 on)."""
    owner = lists_owner(s, device)
    if not calendar:
        return sports.for_owner(s, owner, device.user_id, airings)
    data = scores.with_calendar(s, sports.for_owner(s, owner, device.user_id))
    return sports.best_few(data, airings) if airings else data


@router.get("/scores")
def live_scores(device: Device = Depends(current_device)) -> dict:
    """Live scores by event, asked for only by TVs that have them turned on."""
    return scores.current()


@router.get("/badges/{name}")
def badge(name: str, device: Device = Depends(current_device)):
    path = badges.path_of(name)
    if path is None:
        raise HTTPException(404, {"reason": "no_such_badge"})
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=31536000, immutable"})


@router.get("/games/{game_id}")
def one_game(game_id: str, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    g = sports.one_game(s, lists_owner(s, device), device.user_id, game_id)
    if g is None:
        raise HTTPException(404, {"reason": "no_such_game"})
    return g


@router.post("/teams")
def follow(body: TeamIn, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    try:
        t = sports.follow(s, lists_owner(s, device), body.name, body.sport)
    except sports.TeamError as e:
        raise HTTPException(400, {"reason": str(e)}) from None
    return {"id": t.id, "name": t.name, "sport": t.sport}


@router.delete("/teams/{team_id}")
def unfollow(team_id: int, device: Device = Depends(current_device), s: Session = Depends(get_session)) -> dict:
    if not sports.unfollow(s, lists_owner(s, device), team_id):
        raise HTTPException(404, {"reason": "no_such_team"})
    return {"ok": True}


@router.post("/channels/{channel_id}")
def channel_report(channel_id: int, body: ChannelIn, device: Device = Depends(current_device)) -> dict:
    """A channel showing a game didn't start on this TV (it moved on to another), or did."""
    (health.working if body.working else health.failed)(channel_id)
    return {"ok": True}
