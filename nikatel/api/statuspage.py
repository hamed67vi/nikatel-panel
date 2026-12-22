"""The public status page of the configs (services/statuspage.py, 1.69.369): where it lives, whether it is written, and the document as it is written now."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..config import get_settings
from ..services import statuspage

router = APIRouter(tags=["statuspage"], dependencies=[Depends(current_user)])


class PageIn(BaseModel):
    on: bool | None = None
    server_id: int | None = Field(None, ge=0)                    # the web server the page is written to (a server of the panel, not in Iran)
    dir: str | None = Field(None, max_length=200)                # the folder there, under /var/www
    url: str | None = Field(None, max_length=250)                # the public address of the page (only shown and told; the panel never opens it)
    hide: list[str] | None = Field(None, max_length=20)          # names or patterns of configs that stay off the page


@router.get("/statuspage")
def statuspage_state():
    """The status page: on or off, the web server and folder, the address, the configs left off it, when it was last written and what failed."""
    return {"ok": True, **statuspage.state()}


@router.get("/statuspage/preview")
def statuspage_preview():
    """The document as it would be written now - exactly what the visitors of the page get: names of configs and numbers, nothing else."""
    return {"ok": True, "document": statuspage.collect()}


@router.put("/statuspage")
def statuspage_put(body: PageIn):
    """The owner's switch and the place of the page. OFF until the owner switches it on."""
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")

    try:
        return {"ok": True, **statuspage.configure(body.on, body.server_id, body.dir, body.url, body.hide)}
    except ValueError as e:
        raise HTTPException(400, str(e))
