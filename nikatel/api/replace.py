"""Replace a server (services/replace.py): a new machine takes the place of a server of the panel - its tunnels, its PasarGuard node, its DNS records and its name - without a cut."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..config import get_settings
from ..services import replace
from ..ssh import SSHError

router = APIRouter(tags=["replace"], dependencies=[Depends(current_user)])


class PlanIn(BaseModel):
    old_id: int
    host: str = Field(min_length=7, max_length=64)
    ssh_user: str = Field("root", pattern=r"^[a-z_][a-z0-9_-]{0,31}$")
    ssh_port: int = Field(22, ge=1, le=65535)


class StartIn(PlanIn):
    password: str = Field("", max_length=200)          # the SSH password of the new server: used once to put the panel's key on it, kept nowhere
    remove_old: bool = True
    quick: bool = False          # (1.69.365) the open connections of an old tunnel are waited for a quarter of an hour, not half an hour


def _do(fn, *args, **kw):
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")

    try:
        return {"ok": True, **fn(*args, **kw)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except (RuntimeError, SSHError) as e:
        raise HTTPException(502, str(e)[:300]) from None


@router.get("/replace")
def replace_state():
    """The replacement in hand (`run`: its steps, its tunnels with the phase each is in, why it stopped) or null, the last ten, the nodes that wait for the night to get their name back.
    `runs` (1.69.427): every replacement in hand - several run at the same time, each with servers of its own; `run` is the first of them.
    `helpers` (1.69.365): the temporary tunnels of tunnels that are on the new server already and still wait for their open connections to end (`left`)."""
    return {"ok": True, **replace.state()}


@router.post("/replace/plan")
def replace_plan(body: PlanIn):
    """What replacing a server by a new address would do: the tunnels (with their open connections), the PasarGuard node, the DNS records, the hosts and the SSH keys that move, `problems` (it does not start) and `warnings`.
    Reads only; `new.needs_password` says whether the panel's key is on the new server already."""
    try:
        return {**replace.plan(body.old_id, body.host, body.ssh_user, body.ssh_port)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/replace/start")
def replace_start(body: StartIn):
    """Start the replacement: the plan is made again and refused with its first problem; the new server is added (as "<name>-new") and logged in to; the rest runs in the background (GET /replace). `remove_old`: at the very
    end the old node and the old server leave the panels and the new one takes the name. `quick`: an old tunnel goes a quarter of an hour after the handover, not half an hour, when connections are still open on it."""
    return _do(replace.start, body.old_id, body.host, body.password, body.ssh_user, body.ssh_port, body.remove_old, body.quick)


@router.post("/replace/stop")
def replace_stop(id: str = ""):
    """Stop at the next safe place: a tunnel whose old one still stands goes back to it; one past that point is finished first. `id` (1.69.427): which replacement, of `runs`; without it the first that runs."""
    return _do(replace.stop, id)


@router.post("/replace/skip")
def replace_skip(id: str = ""):
    """(1.69.365) End the waits for open connections that are running now (`run.can_skip`): what is still open on an old tunnel is cut when it goes and reconnects through the new server. A tunnel whose turn comes later
    waits as always."""
    return _do(replace.skip, id)


@router.post("/replace/continue")
def replace_continue(id: str = ""):
    """Continue a replacement that stopped or failed, from where it stands."""
    return _do(replace.resume, id)


@router.post("/replace/close")
def replace_close(id: str = ""):
    """Put a finished or stopped replacement away. Refused while customers stand on one of its temporary tunnels."""
    return _do(replace.close, id)
