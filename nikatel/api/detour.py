"""The detour (services/detour.py, 1.69.353): the users that still arrive at an Iran server that is cut from abroad are carried on, inside Iran, to the temporary tunnel on a server that has its line."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import current_user
from ..config import get_settings
from ..services import detour
from ..ssh import SSHError

router = APIRouter(tags=["detour"], dependencies=[Depends(current_user)])


class DetourIn(BaseModel):
    on: bool


def _writable() -> None:
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")


@router.get("/detour")
def detour_state():
    """The detours that stand: per cut Iran server its users' ports and where each is carried on to (the healthy Iran server, the tunnel there), since when, and what failed; `on` is the owner's switch."""
    return {"ok": True, **detour.state()}


@router.put("/detour")
def detour_put(body: DetourIn):
    """The owner's switch. Off: no new detour is put and every one that stands is ended by the job within a minute - the careful way, the connections that are open keep running."""
    _writable()
    return {"ok": True, **detour.set_enabled(body.on)}


@router.post("/detour/{server_id}/off")
def detour_off(server_id: int):
    """Let every detoured port of one Iran server go now (new connections stay on the server; the ones that are open keep running)."""
    _writable()

    try:
        return {"ok": True, **detour.take_off(server_id)}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except (RuntimeError, SSHError) as e:
        raise HTTPException(502, str(e)[:300])
