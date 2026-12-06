"""Onward routes (services/onward.py): a middle foreign server carries local ports on to another foreign server, so that a tunnel Iran server ⇄ middle server reaches a server nothing passes to directly."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..config import get_settings
from ..services import onward
from ..ssh import SSHError

router = APIRouter(tags=["onward"], dependencies=[Depends(current_user)])


def _writable() -> None:
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")


class RouteIn(BaseModel):
    via_id: int
    to_id: int
    ports: str = Field(min_length=1, max_length=300)          # "1840:1820,11444:8680": the users' port on the Iran server : the port of the far server


class RouteKey(BaseModel):
    via_id: int
    to_id: int
    force: bool = False


@router.get("/onward")
def onward_state():
    """The onward routes: per route the middle and the far server, its onward ports, what the last look found (does the far server answer, how many connections ride) and the tunnels that ride it."""
    return {"ok": True, **onward.state()}


@router.post("/onward")
def onward_put(body: RouteIn):
    """Make (or widen) the onward route from a middle foreign server to another foreign server for these ports: one socket unit per port on the middle server, carried on inside the kernel (TCP). The answer holds
    `tunnel_ports` - the `ports` text to build the tunnel Iran server ⇄ middle server with (POST /tunnels)."""
    _writable()

    try:
        return {"ok": True, **onward.put(body.via_id, body.to_id, body.ports)}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except (RuntimeError, SSHError) as e:
        raise HTTPException(502, str(e)[:300])


@router.post("/onward/remove")
def onward_remove(body: RouteKey):
    """Take an onward route away (its units leave the middle server). Refused while a tunnel still rides it, unless `force`."""
    _writable()

    try:
        return {"ok": True, **onward.remove(body.via_id, body.to_id, body.force)}
    except ValueError as e:
        raise HTTPException(400, str(e))
