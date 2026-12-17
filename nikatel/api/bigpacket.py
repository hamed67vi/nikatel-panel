"""Large packets from abroad (services/bigpacket.py, 1.69.360): what every Iran server said, the owner's switch, and a look now."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..config import get_settings
from ..services import bigpacket

router = APIRouter(tags=["bigpacket"], dependencies=[Depends(current_user)])


class BigPacketsIn(BaseModel):
    on: bool | None = None


class BigPacketsLook(BaseModel):
    server_id: int = Field(..., ge=1)          # the Iran server to look at now


def _writable() -> None:
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")


@router.get("/big-packets")
def big_packets_state():
    """Do large packets from abroad reach each Iran server? What the last look said, and the configs that ride it."""
    return {"ok": True, **bigpacket.state()}


@router.put("/big-packets")
def big_packets_put(body: BigPacketsIn):
    """The owner's switch."""
    _writable()
    return {"ok": True, **bigpacket.configure(body.on)}


@router.post("/big-packets/look")
def big_packets_look(body: BigPacketsLook):
    """Look at one Iran server now (a few short connections from the panel to its SSH port; nothing is changed on it)."""
    _writable()

    try:
        return {"ok": True, **bigpacket.look(server_id=body.server_id)}
    except ValueError as e:
        raise HTTPException(400, str(e))
