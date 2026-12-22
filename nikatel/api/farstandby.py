"""The far standby (services/farstandby.py, 1.69.375): for every tunnel a second tunnel from ANOTHER Iran server, kept idle; when the tunnel is cut its users are carried on to it inside Iran at once."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import current_user
from ..config import get_settings
from ..services import farstandby

router = APIRouter(tags=["farstandby"], dependencies=[Depends(current_user)])


class FarStandbyIn(BaseModel):
    on: bool | None = None
    after: int | None = None
    hold_minutes: int | None = None


@router.get("/farstandby")
def farstandby_state():
    """Every tunnel with its far standby: the other Iran server it sits on, its type and state, whether it carries the users right now and since when, and why one is missing. `on` is the owner's switch,
    `after` the seconds a tunnel is down before the takeover, `hold_minutes` how long the tunnel must be up before its users go back."""
    return {"ok": True, **farstandby.state()}


@router.put("/farstandby")
def farstandby_put(body: FarStandbyIn):
    """The owner's switch and the two times. Off: nothing is built and nothing taken over; the far standbys that carry nobody are removed, one that carries users stays until its tunnel is back."""
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")

    try:
        return {"ok": True, **farstandby.configure(body.on, body.after, body.hold_minutes)}
    except ValueError as e:
        raise HTTPException(400, str(e))
