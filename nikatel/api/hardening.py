from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..services import hardening

router = APIRouter(tags=["hardening"], dependencies=[Depends(current_user)])


class HardeningIn(BaseModel):
    skip: list[str] | None = Field(None, max_length=100)           # server ids or names the Doctor leaves alone for Abuse rules and key-only SSH
    ipv6_skip: list[str] | None = Field(None, max_length=100)      # ... and for turning IPv6 off
    owner_keys: list[str] | None = Field(None, max_length=20)      # the owner's public keys, put on a server before its password login is turned off


@router.get("/hardening")
def get_hardening():
    """What the Doctor does by itself on every new foreign server (IPv6 off, Abuse rules, key-only SSH): per server what is on, what waits or failed, with the skip lists and the owner's keys."""
    return {"ok": True, **hardening.status()}


@router.put("/hardening")
def put_hardening(body: HardeningIn):
    """Set the servers the Doctor leaves alone (`skip`, `ipv6_skip`: ids or names) and the owner's public keys (ssh-ed25519 / ssh-rsa); only what is sent changes."""
    try:
        hardening.settings_put(body.skip, body.owner_keys, body.ipv6_skip)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None

    return {"ok": True, **hardening.settings_get()}
