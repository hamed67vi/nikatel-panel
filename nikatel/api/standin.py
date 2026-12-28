"""The stand-in of a foreign server whose own address cannot be used (services/standin.py, 1.69.418): the names its direct configs dial point at another server until it is fine again."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import current_user
from ..config import get_settings
from ..services import standin

router = APIRouter(tags=["standin"], dependencies=[Depends(current_user)])


class StandinIn(BaseModel):
    on: bool | None = None
    after: int | None = None
    hold_minutes: int | None = None
    avoid: list[str] | None = None


@router.get("/standin")
def standin_state():
    """`on`: the owner's switch; `after`: the seconds a foreign server does not answer before the names of its direct configs are pointed at another server; `hold_minutes`: how long it must be fine before
    they go home; `avoid`: the names of the servers that never stand in for another; `in_use`: the stand-ins that stand now ({server, why: off | filtered, to, at, names})."""
    return {"ok": True, **standin.state()}


@router.put("/standin")
def standin_put(body: StandinIn):
    """The owner's switch, the two times and the `avoid` list. Off: no new stand-in begins; one that stands is still brought home when its server is fine."""
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")

    try:
        return {"ok": True, **standin.configure(body.on, body.after, body.hold_minutes, body.avoid)}
    except ValueError as e:
        raise HTTPException(400, str(e))
