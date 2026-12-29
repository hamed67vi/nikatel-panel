"""The gaming DNS (services/gamedns.py, 1.69.373): its nodes, the names of the games, and the customers with their links and addresses."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..config import get_settings
from ..services import gamedns
from ..ssh import SSHError

router = APIRouter(tags=["gamedns"], dependencies=[Depends(current_user)])


class LimitsIn(BaseModel):
    qps: int | None = Field(None, ge=20, le=2000)                      # DNS questions one address may ask in a second ...
    qpm: int | None = Field(None, ge=200, le=60000)                    # ... and in a minute
    reg_day: int | None = Field(None, ge=0, le=1000)                   # addresses new to him one customer may register in a day (0: no limit)
    day_cap_gb: int | None = Field(None, ge=0, le=100000)              # carried traffic of one customer in a day; past it his games go his own way until tomorrow (0: no cap)
    warn_gb: int | None = Field(None, ge=0, le=100000)                 # said in the Log when a customer carries this much in a day (0: never)
    warn_moves: int | None = Field(None, ge=0, le=1000)                # said in the Log when a customer changes his address this often in a day (0: never)


class ConfIn(BaseModel):
    on: bool | None = None                                             # false: no customer is let in (the nodes keep running)
    names: list[str] | None = Field(None, max_length=2000)             # the names of the games: answered with our address and carried abroad (every name under a listed name too)
    direct: list[str] | None = Field(None, max_length=2000)            # names under a listed name that are left alone (the big downloads)
    upstream: list[str] | None = Field(None, max_length=8)             # the resolvers a node asks for every other name
    always: list[str] | None = Field(None, max_length=8)               # addresses that are always let in (for a test)
    page_host: str | None = Field(None, max_length=253)                # the name of the customers' page ("" = the bare address of the first node)
    page_art: str | None = Field(None, max_length=460)                 # the folder of the pictures behind that page, https and ending with / ("" = none)
    page_art_n: int | None = Field(None, ge=0, le=200)                 # how many are in it: 1.webp ... N.webp, each with a light N-m.webp
    bot_server: int | None = Field(None, ge=0)                         # the server of the panel the shop bot runs on (0: the host of the Shop bot section)
    bot_db: str | None = Field(None, pattern=r"^[A-Za-z0-9_]{1,40}$")   # the name of its database there
    bot: bool | None = None                                            # true: the customers the shop bot sold (its table gdns_subs) are taken in every half minute
    limits: LimitsIn | None = None                                     # what holds misuse back; only the numbers sent are changed


class FrontIn(BaseModel):
    server_id: int = Field(ge=0)                                       # the server abroad the games are reached on directly (0: none, everything through Iran)
    who: Literal["all"] | list[int] = Field(default_factory=list, max_length=1000)          # for everybody, or for these customers
    only: bool = False                                                 # (1.69.426) true: for everybody, and the Iran servers never carry a game - while the front does not answer, games go the customer's own way


class NodeIn(BaseModel):
    server_id: int = Field(ge=1)                                       # an Iran server of the panel
    exit_server_id: int = Field(ge=1)                                  # a foreign server it has a link (GRE) to


class CustomerIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    days: int = Field(30, ge=0, le=3660)                               # 0: no end
    max_ips: int = Field(1, ge=1, le=10)
    note: str = Field("", max_length=200)


class CustomerEdit(BaseModel):
    name: str | None = Field(None, max_length=60)
    add_days: int | None = Field(None, ge=-3660, le=3660)              # a renewal: from the end of what he has, or from now when it ran out
    until: int | None = Field(None, ge=0)
    max_ips: int | None = Field(None, ge=1, le=10)
    off: bool | None = None
    ips: list[str] | None = Field(None, max_length=10)
    note: str | None = Field(None, max_length=200)
    new_key: bool = False                                              # a new link: the old one opens nothing any more
    blocked: bool | None = None                                        # the panel's own switch, also for a customer the shop bot sold: he is let in nowhere while it is set


def _do(fn, *a, **kw):
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")

    try:
        return fn(*a, **kw)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except SSHError as e:
        raise HTTPException(502, str(e))


@router.get("/gamedns")
def gamedns_state():
    """The gaming DNS: the nodes and how they are, the names, the customers with their links, addresses and use."""
    return {"ok": True, **gamedns.state()}


@router.put("/gamedns")
def gamedns_put(body: ConfIn):
    """The switch, the names of the games, the names left alone, the resolvers. The nodes get it within half a minute."""
    return {"ok": True, **_do(gamedns.configure, body.on, body.names, body.direct, body.upstream, body.always, body.bot, body.bot_server, body.bot_db, body.page_host, body.page_art, body.page_art_n, body.limits.model_dump(exclude_none=True) if body.limits else None)}


@router.post("/gamedns/cert")
def gamedns_cert():
    """Ask Let's Encrypt for a certificate of the page's name (the name must point to a node). It takes half a minute beside this call: `cert` of the state says how it went."""
    return {"ok": True, **_do(gamedns.cert_start)}


@router.put("/gamedns/front")
def gamedns_front(body: FrontIn):
    """The way straight abroad (1.69.412): the names of the games are answered with the address of this foreign server for the chosen customers, so only their DNS questions touch Iran."""
    return {"ok": True, **_do(gamedns.set_front, body.server_id, body.who, body.only)}


@router.post("/gamedns/nodes")
def gamedns_node_add(body: NodeIn):
    """Put the gaming DNS on an Iran server, leaving through a foreign server it has a link to (the same call again = install it again)."""
    return {"ok": True, **_do(gamedns.add_node, body.server_id, body.exit_server_id)}


@router.delete("/gamedns/nodes/{server_id}")
def gamedns_node_remove(server_id: int):
    """Take the gaming DNS off an Iran server (and off its exit when no other node leaves through it)."""
    return {"ok": True, **_do(gamedns.remove_node, server_id)}


@router.post("/gamedns/customers")
def gamedns_customer_add(body: CustomerIn):
    """A new customer: returns him with his personal link (the page where he registers the address of his line)."""
    return {"ok": True, "customer": _do(gamedns.add_customer, body.name, body.days, body.max_ips, body.note)}


@router.put("/gamedns/customers/{cid}")
def gamedns_customer_edit(cid: int, body: CustomerEdit):
    """Rename, renew, switch off, change how many addresses he may have, set his addresses by hand, or give him a new link."""
    return {"ok": True, "customer": _do(gamedns.edit_customer, cid, body.name, body.add_days, body.until, body.max_ips, body.off, body.ips, body.note, body.new_key, body.blocked)}


@router.get("/gamedns/customers/{cid}")
def gamedns_customer_use(cid: int, days: int = 30):
    """One customer with his use day by day (bytes carried, DNS questions, connections, held back by a limit, addresses changed), the oldest day first."""
    try:
        return {"ok": True, "customer": gamedns.customer_use(cid, days)}
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.delete("/gamedns/customers/{cid}")
def gamedns_customer_remove(cid: int):
    """Remove a customer: his addresses are not let in any more and his link opens nothing."""
    return {"ok": True, **_do(gamedns.remove_customer, cid)}
