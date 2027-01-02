from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..auth import current_user
from ..services import natout

router = APIRouter(tags=["natout"], dependencies=[Depends(current_user)])


def _wrap(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


class OutIn(BaseModel):
    link: str = Field(min_length=8, max_length=6000)
    name: str = Field("", max_length=40)
    gb: float = Field(0, ge=0, le=1_000_000)
    sub: str = Field("", max_length=1000)


class OutPatch(BaseModel):
    key: str = Field(min_length=5, max_length=90)
    on: bool | None = None
    name: str | None = Field(None, max_length=40)
    gb: float | None = Field(None, ge=0, le=1_000_000)
    sub: str | None = Field(None, max_length=1000)


class ModeIn(BaseModel):
    mode: str = Field(pattern=r"^(switch|share)$")


class SetupIn(BaseModel):
    server_ids: list[int] = Field(max_length=10)
    way: str = Field("", max_length=40)


@router.get("/natout")
def get_state():
    """The outbounds of the national doors: connected or cut, what each carries now, its volume (the links never come back)."""
    return natout.state()


@router.post("/natout/outs", status_code=202)
def add_out(body: OutIn):
    """Add an outbound by its link: it is tried first, then put on every door."""
    return _wrap(natout.add, body.link, body.name, body.gb, body.sub)


@router.patch("/natout/outs", status_code=202)
def patch_out(body: OutPatch):
    """Switch an outbound on or off, or change its name and its volume."""
    if body.on is not None:
        return _wrap(natout.switch, body.key, body.on)

    return _wrap(natout.edit, body.key, body.name, body.gb, body.sub)


@router.delete("/natout/outs", status_code=202)
def drop_out(key: str = Query(min_length=5, max_length=90)):
    """Take an outbound off every door."""
    return _wrap(natout.drop, key)


@router.put("/natout/mode", status_code=202)
def put_mode(body: ModeIn):
    """switch = the quickest connected outbound carries everybody; share = the connected ones share the load."""
    return _wrap(natout.set_mode, body.mode)


@router.put("/natout/setup", status_code=202)
def put_setup(body: SetupIn):
    """Which Iran servers are the doors, and how they are reached while they are closed from abroad."""
    return _wrap(natout.setup, body.server_ids, body.way)
