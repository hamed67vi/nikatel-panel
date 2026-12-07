from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..services import dnsenc

router = APIRouter(tags=["dnsenc"], dependencies=[Depends(current_user)])


class DnsencIn(BaseModel):
    skip: list[str] | None = Field(None, max_length=100)      # server ids or names the Doctor leaves alone for encrypted DNS
    enabled: bool | None = None                                 # the whole job on / off


@router.get("/dnsenc")
def get_dnsenc():
    """Encrypted DNS on the exit servers, by the Doctor: per foreign server what the last reading says (on / open / down / blocked / none), what the Doctor did and why, with the settings."""
    return {"ok": True, **dnsenc.status()}


@router.put("/dnsenc")
def put_dnsenc(body: DnsencIn):
    """Set the servers the Doctor leaves alone (`skip`: ids or names) and the whole job on or off (`enabled`); only what is sent changes."""
    try:
        dnsenc.settings_put(body.skip, body.enabled)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None

    return {"ok": True, **dnsenc.settings_get()}
