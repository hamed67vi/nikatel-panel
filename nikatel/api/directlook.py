"""The direct look (services/directlook.py, 1.69.419): is the address of a foreign server good from every Iranian network, as the user of a direct config meets it?"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import current_user
from ..config import get_settings
from ..services import directlook

router = APIRouter(tags=["directlook"], dependencies=[Depends(current_user)])


class DirectLookIn(BaseModel):
    on: bool | None = None
    every_hours: int | None = None


@router.get("/directlook")
def directlook_state():
    """`on`: the owner's switch; `every_hours`: how often a server that serves direct configs is looked at; `sni` / `path`: the cover site and the file that is pulled; `rows`: the last look of every
    server ({server, at, level: ok | weak | bad, total: Iranian networks asked, port, bad: [{from, what: none | stall | slow}]})."""
    return {"ok": True, **directlook.state()}


@router.put("/directlook")
def directlook_put(body: DirectLookIn):
    """The owner's switch and the hours. Off: nobody is looked at; the cards keep what the last look said."""
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")

    try:
        return {"ok": True, **directlook.configure(body.on, body.every_hours)}
    except ValueError as e:
        raise HTTPException(400, str(e))
