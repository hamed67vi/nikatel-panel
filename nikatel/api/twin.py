"""The twin of a foreign server that is off (services/twin.py, 1.69.392): the users of its tunnels are carried on inside Iran to a tunnel of the other server of the same location until it is back."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import current_user
from ..config import get_settings
from ..services import twin

router = APIRouter(tags=["twin"], dependencies=[Depends(current_user)])


class TwinIn(BaseModel):
    on: bool | None = None
    after: int | None = None
    hold_minutes: int | None = None
    other: bool | None = None


@router.get("/twin")
def twin_state():
    """Every tunnel with the tunnel of the other server of its location that would carry its users if its own foreign server went off: `twin`, `ports` (users' port -> the twin's port that leads to the same
    inbound) and `left` (the ports that would stay down); `in_use` when it carries them right now. `on` is the owner's switch, `after` the seconds a tunnel is down with its foreign server off before the
    carry, `hold_minutes` how long the tunnel must be up before its users go back."""
    return {"ok": True, **twin.state()}


@router.put("/twin")
def twin_put(body: TwinIn):
    """The owner's switch and the two times. Off: nobody is carried on; a carry that stands stays until its tunnel is back."""
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")

    try:
        return {"ok": True, **twin.configure(body.on, body.after, body.hold_minutes, body.other)}
    except ValueError as e:
        raise HTTPException(400, str(e))
