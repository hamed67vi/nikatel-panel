"""The watch of the AI sites (services/aiwatch.py, 1.69.428): what every AI site says through each AI config, the owner's switch, and a look now."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import current_user
from ..config import get_settings
from ..services import aiwatch
from ..ssh import SSHError

router = APIRouter(tags=["aiwatch"], dependencies=[Depends(current_user)])


class AiWatchIn(BaseModel):
    on: bool | None = None


def _writable() -> None:
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")


@router.get("/ai-watch")
def ai_watch_state():
    """The watch of the AI sites: per AI config the address it leaves with and what ChatGPT, Claude, Grok, Gemini and the others said through it, what is believed refused, the last and the next look."""
    return {"ok": True, **aiwatch.state()}


@router.put("/ai-watch")
def ai_watch_put(body: AiWatchIn):
    """The owner's switch."""
    _writable()
    return {"ok": True, **aiwatch.configure(body.on)}


@router.post("/ai-watch/look")
def ai_watch_look():
    """Ask every AI site through every AI config now (about half a minute), with what follows from it; nothing is changed on a server."""
    _writable()

    try:
        return {"ok": True, **aiwatch.look()}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except (RuntimeError, SSHError) as e:
        raise HTTPException(502, str(e)[:300])
