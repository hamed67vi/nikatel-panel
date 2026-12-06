"""Onward routes (services/onward.py): a middle foreign server carries local ports on to another foreign server, so that a tunnel Iran server ⇄ middle server reaches a server nothing passes to directly."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..config import get_settings
from ..services import onward, ways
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


class ChainIn(BaseModel):
    to_id: int
    iran_id: int = Field(0, ge=0)                               # 0 = the Iran server of the best way
    via_id: int = Field(0, ge=0)                                # 0 = the middle server of the best way
    ports: str = Field("", max_length=300)                      # "" = the ports of the tunnels that carry the far server now


@router.get("/onward/ways")
def onward_ways(to_id: int, iran_id: int = 0):
    """Every road the Doctor knows to a foreign server, the best first (1.69.338, services/ways.py): direct with the best tested type of each Iran server (and who dials it: the Iran server, the foreign server,
    or a kernel link) and in two pieces through every clean foreign server that answers for it (asked live, read-only). `ports`: what a road in two pieces would carry."""
    try:
        return {"ok": True, **ways.look(to_id, iran_id)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/onward/chain", status_code=202)
def onward_chain(body: ChainIn):
    """Build the best road in two pieces to a foreign server (or the one through the named middle server / from the named Iran server): its onward route is put, then the tunnel Iran server ⇄ middle server is
    built as every tunnel is, with the type that is best for that pair today. The answer is the build's (its action `id`) plus the `way` and its `tunnel_ports`."""
    _writable()

    try:
        p = ways.plan(body.to_id, body.iran_id, body.via_id, body.ports)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except (RuntimeError, SSHError) as e:
        raise HTTPException(502, str(e)[:300])

    from . import tunnels as tunnels_api

    r = tunnels_api.build(tunnels_api.BuildIn(iran_id=p["way"]["iran_id"], foreign_id=p["way"]["via_id"], ports=p["tunnel_ports"], kind="auto", transport=""))
    return {**(r if isinstance(r, dict) else {}), "ok": True, "way": p["way"], "ports": p["ports"], "tunnel_ports": p["tunnel_ports"]}
