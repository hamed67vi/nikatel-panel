"""The speed cap of a crowded Iran server (services/speedcap.py, 1.69.352): what stands, and the owner's switch and numbers."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..config import get_settings
from ..services import speedcap

router = APIRouter(tags=["speedcap"], dependencies=[Depends(current_user)])


class CapIn(BaseModel):
    on: bool | None = None
    high: int | None = Field(None, ge=31, le=99)                # the CPU (percent) at which a server counts as full
    low: int | None = Field(None, ge=30, le=98)                 # ... and at which it counts as calm
    levels: list[int] | None = Field(None, max_length=8)        # megabits per second for one connection of a user, step by step (each smaller than the one before)


@router.get("/speedcap")
def speedcap_state():
    """The speed cap: on or off, the CPU numbers, the steps (megabits per connection), and the Iran servers that carry a cap now (`capped`: the step, the megabits, since when, the last CPU, what failed)."""
    return {"ok": True, **speedcap.state()}


@router.put("/speedcap")
def speedcap_put(body: CapIn):
    """The owner's switch and numbers. The cap is OFF until the owner switches it on; off again: every cap that stands is taken off by the job, within a minute."""
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")

    try:
        return {"ok": True, **speedcap.configure(body.on, body.high, body.low, body.levels)}
    except ValueError as e:
        raise HTTPException(400, str(e))
