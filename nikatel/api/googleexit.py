"""The exit of the Google AI sites (services/googleexit.py, 1.69.358): what Google says to it, the owner's switch, and a look now."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..config import get_settings
from ..services import googleexit
from ..ssh import SSHError

router = APIRouter(tags=["googleexit"], dependencies=[Depends(current_user)])


class GoogleExitIn(BaseModel):
    on: bool | None = None
    server_id: int | None = Field(None, ge=0)          # the foreign server that carries the exit; 0 = none


def _writable() -> None:
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")


@router.get("/google-exit")
def google_exit_state():
    """The exit of the Google AI sites: the server, the address it leaves with, what Google said to each address and through each AI config, the last and the next look."""
    return {"ok": True, **googleexit.state()}


@router.put("/google-exit")
def google_exit_put(body: GoogleExitIn):
    """The owner's switch, and the server that carries the exit (0 = none: the job does nothing)."""
    _writable()

    try:
        return {"ok": True, **googleexit.configure(body.on, body.server_id)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/google-exit/look")
def google_exit_look():
    """Ask Google now, with what follows from it (a refused address is changed for an accepted one after the second refusal)."""
    _writable()

    try:
        return {"ok": True, **googleexit.look()}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except (RuntimeError, SSHError) as e:
        raise HTTPException(502, str(e)[:300])
