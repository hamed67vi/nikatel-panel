"""The watchdog on an Iran server (services/watch.py, 1.69.398): the server itself sees that nothing passes through a tunnel and carries its users on to the far standby, in seconds and without the panel."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import current_user
from ..config import get_settings
from ..services import watch

router = APIRouter(tags=["watch"], dependencies=[Depends(current_user)])


class WatchIn(BaseModel):
    on: bool | None = None
    servers: list[int] | None = None
    auto: bool | None = None


@router.get("/watch")
def watch_state():
    """Every Iran server: whether the owner chose it for the watchdog, whether it is installed and running, and what it last said of each tunnel (`ok`, `fail` with the count, `handsoff`, `blind`; `held` = since
    when it carries the users on to the far standby itself), with its last events."""
    return {"ok": True, **watch.state()}


@router.get("/watch/meter")
def watch_meter(hours: int = 24):
    """(1.69.404) What the watchdogs measured in the last `hours` (up to 35 days): for every tunnel the cuts, the seconds it did not carry and the seconds its users felt, and both as a share of the watched
    time to three decimals (`carried`, `served`); the twenty longest cuts; the tunnels that fail right now."""
    return {"ok": True, **watch.meter(hours)}


@router.put("/watch")
def watch_put(body: WatchIn):
    """The owner's switch and the Iran servers the watchdog runs on: `auto` true (the default, 1.69.405) = every enabled Iran server, also one that is added later; `servers` = a list by hand, which ends
    `auto`. It is installed at the next turn of the job (30 s); a server that leaves the list loses it, and the ports it held go back first."""
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")

    try:
        return {"ok": True, **watch.configure(body.on, body.servers, body.auto)}
    except ValueError as e:
        raise HTTPException(400, str(e))
