"""The kernel's TCP memory of a server: when closed connections fill it up to its limit EVERY connection of the server is slowed, and the Doctor cures it by itself (1.69.451).

Seen on 2027-01-02: a config was slow for hours on three Iran servers, one after the other. The Doctor changed types and moved the tunnel; nothing helped, because it looked at the line. On the foreign server the program of
the tunnel had kept 117 connections open after both sides were done with them, with what they had last received: 200 MB, where the connections in use held 2 MB. `ss` does not list such a connection. Above the pressure mark
of `net.ipv4.tcp_mem` the kernel keeps every receive window tiny, so one connection of the server got 0.3 MB/s where it got 60 MB/s a second after the limit was raised. CPU, RAM, loss and ping all looked healthy. A server
with little RAM has the lowest marks.

What it does. The server facts carry `tcp_mem` ({used, low, press, max} in pages, read with every sample). The job `tcpmem` (every five minutes) looks at the servers whose count is near the pressure mark and asks the
server itself (`tcpmem_read`) what its visible connections hold, in every network namespace, and which service keeps closed ones. `plan` decides:

  held     most of the count belongs to closed connections: the limits are raised by that much and half of it again (`tcpmem_raise`: the running kernel only, no restart, no connection is touched, nothing on disk);
  real     the connections in use do hold it: nothing is changed;
  full     there is no RAM for a higher limit: it is raised as far as that, and the tunnel whose service keeps the connections is built again on another Iran server without a cut (`userq._move_for_users`) - the old program ends
           and the kernel gets all of it back. When no tunnel keeps them, or nothing may be moved, the owner is told which service needs a restart.

`hold` is asked by the rule that changes the type or the Iran server of a tunnel whose users suffer: while one of its two servers waits for this cure, or was cured a moment ago, the tunnel is left alone."""
from __future__ import annotations

import time
from collections.abc import Callable

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server, Tunnel
from ..ssh import Node, SSHError, run_action
from . import nodes
from .events import emit

log = get_logger("tcpmem")

EVERY = 300
NEAR = 0.8                   # the count is this share of the pressure mark: the server is asked
HELD_SHARE = 0.5             # the connections in use hold less than this share of the count: closed ones hold the rest
GROW = 1.5                   # the limits are raised by what the closed ones hold, times this (it grows under load)
RAM_SHARE = 0.5              # the highest limit never passes this share of the RAM ...
FREE_SHARE = 0.5             # ... and never takes more than this share of the RAM that is available now
RETRY_AFTER = 3600           # a server whose count is real, or that could not be asked, is asked again after this long
HOLD = 20 * 60               # after a cure the tunnels of the server are left alone this long: the users' tests need it to show the difference


def near(facts: dict | None) -> bool:
    """Pure: is the count of this server near (or over) its pressure mark?"""
    m = (facts or {}).get("tcp_mem")
    return isinstance(m, dict) and int(m.get("press") or 0) > 0 and int(m.get("used") or 0) >= NEAR * int(m["press"])


def parse(out: str) -> dict:
    """Pure: the line of `tcpmem_read` ('TCPMEM used=.. real=.. sockets=.. now=a,b,c base=a,b,c ram=.. avail=.. holder=<unit>:<n>', all in pages) as numbers; `holder` is the service that keeps the most closed
    connections ('' when it is not known) and `closed` how many. ValueError when it does not say everything."""
    line = next((x.strip() for x in reversed(str(out or "").splitlines()) if x.strip().startswith("TCPMEM ")), "")
    kv = dict(p.split("=", 1) for p in line.split()[1:] if "=" in p)

    try:
        r = {k: int(kv[k]) for k in ("used", "real", "sockets", "ram", "avail")}
        r["now"], r["base"] = (tuple(int(x) for x in kv[k].split(",")) for k in ("now", "base"))
    except (KeyError, ValueError) as e:
        raise ValueError(f"the server did not say its TCP memory ({str(out or '')[-80:]!r})") from e

    if len(r["now"]) != 3 or len(r["base"]) != 3 or min(r["now"] + r["base"]) <= 0 or r["ram"] <= 0:
        raise ValueError("the TCP memory limits of the server make no sense")

    unit, _, n = kv.get("holder", "").rpartition(":")
    r["holder"], r["closed"] = (unit, int(n)) if unit and n.isdigit() else ("", 0)
    return r


def plan(r: dict) -> tuple[str, tuple[int, int, int] | None]:
    """Pure: ('fine' | 'real' | 'held' | 'full', the new limits or None). See the module text. The limits are never lowered."""
    if r["used"] < NEAR * r["now"][1]:
        return "fine", None

    if r["sockets"] <= 0 or r["real"] >= HELD_SHARE * r["used"]:          # (no socket at all was read: `ss` said nothing, and nothing is guessed)
        return "real", None

    closed = r["used"] - r["real"]
    low, press, top = (int(b + GROW * closed) for b in r["base"])
    ceiling = int(min(RAM_SHARE * r["ram"], r["used"] + FREE_SHARE * r["avail"]))
    what = "held"

    if top > ceiling:
        what, cut = "full", ceiling / top
        low, press, top = int(low * cut), int(press * cut), ceiling

    if press <= r["now"][1] or top <= r["now"][2]:
        return what, None

    return what, (max(low, r["now"][0]), press, top)


def _last(out) -> str:
    lines = [x.strip() for x in str(out or "").strip().splitlines() if x.strip()]
    return lines[-1] if lines else ""


def cure(node: Node, runner: Callable[..., str] | None = None) -> dict:
    """Ask one server and raise its limits when closed connections fill it: {what, used, real, limits, raised}. Raises what the actions raise."""
    run_ = runner or run_action
    r = parse(run_(node, "tcpmem_read", {}, timeout=40))
    what, limits = plan(r)
    raised = False

    if limits:
        raised = _last(run_(node, "tcpmem_raise", {"LOW": str(limits[0]), "PRESS": str(limits[1]), "MAX": str(limits[2])}, timeout=30)).startswith("TCPMEM raised")

    return {"what": what, "used": r["used"], "real": r["real"], "limits": limits, "raised": raised, "holder": r["holder"], "closed": r["closed"]}


def wanted(s: dict, now: int) -> bool:
    """Pure: is this server asked now? `s` = {enabled, online, facts, extra}."""
    if not s.get("enabled") or s.get("online") is not True or not near(s.get("facts")):
        return False

    last = (s.get("extra") or {}).get("tcpmem") or {}
    return last.get("what") in (None, "fine", "held") or now - int(last.get("at") or 0) >= RETRY_AFTER


def hold(server_ids, now: int | None = None) -> str:
    """Why a tunnel between these servers is not changed now: the name of the server whose TCP memory is full of closed connections or was cured a moment ago, '' when there is none."""
    now = int(now or time.time())

    with session() as db:
        for s in db.scalars(select(Server).where(Server.id.in_([int(x) for x in server_ids if x]))):
            last = dict((s.extra or {}).get("tcpmem") or {})

            if last.get("what") in ("held", "full") and last.get("raised") and now - int(last.get("at") or 0) < HOLD:
                return s.name

            if near(s.facts) and last.get("what") not in ("real", "full", "unreached", "failed"):
                return s.name

    return ""


def _mb(pages: int) -> int:
    return round(pages * 4096 / 1e6)


def keeper(server_id: int, unit: str) -> tuple[int, str] | None:
    """(id, name) of the tunnel whose service on this server is `unit`; None when it is no tunnel of the panel."""
    with session() as db:
        for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))):
            d = t.detail or {}

            if unit and ((t.foreign_server_id == server_id and unit in (d.get("foreign_units") or {})) or (t.iran_server_id == server_id and unit in (d.get("iran_units") or {}))):
                return t.id, t.name

    return None


def release(server_id: int, server: str, unit: str, closed: int) -> bool:
    """The tunnel whose service keeps the closed connections is built again on another Iran server without a cut, so the old program ends. False when it is no tunnel, or nothing may be moved now."""
    from . import autopilot, doctor, userq

    t = keeper(server_id, unit)

    if t is None or not doctor.can_move() or autopilot.quiet_now():
        return False

    try:
        f = userq._facts(t[0])
        autopilot._start(t[1], userq._move_for_users, t[0], f"The program of {t[1]} on {server} keeps {closed} closed connections and their memory, which slows every connection of that server, and the limit cannot go higher. The tunnel is "
                         "built again on another Iran server without a cut: the old program ends and gives the memory back.", float(f.get("now") or 0), f.get("rtt"), True, action="autopilot", source="auto")
    except ValueError as e:
        log.info("tcpmem: the move of %s not started: %s", t[1], str(e)[:120])
        return False

    return True


def run() -> None:
    """Job (every five minutes): see the module text."""
    from . import actions

    if jobs.stopping() or get_settings().read_only or actions.doctor_mode() not in ("fix", "move"):
        return

    now = int(time.time())

    with session() as db:
        rows = [{"id": s.id, "name": s.name, "node": Node(s.host, s.ssh_user, s.ssh_port), "enabled": s.enabled, "online": s.online, "facts": dict(s.facts or {}), "extra": dict(s.extra or {})}
                for s in db.scalars(select(Server).order_by(Server.id))]

    for s in rows:
        if jobs.stopping():
            return

        if not wanted(s, now):
            continue

        try:
            got = cure(s["node"])
        except (SSHError, ValueError) as e:
            nodes._set_extra(s["id"], tcpmem={"what": "unreached", "at": now})
            log.info("tcpmem: %s: %s", s["name"], str(e)[:160])
            continue

        what = got["what"] if got["raised"] or not got["limits"] else "failed"
        nodes._set_extra(s["id"], tcpmem={"what": what, "at": now, "used": got["used"], "real": got["real"], "raised": got["raised"], "holder": got["holder"]})
        log.info("tcpmem: %s: %s (%d MB in all, %d MB in connections in use, limits %s, %s keeps %d closed ones)", s["name"], what, _mb(got["used"]), _mb(got["real"]), got["limits"], got["holder"] or "nobody known", got["closed"])

        if what in ("fine", "real"):
            continue

        by = f" ({got['holder']} keeps {got['closed']} of them)" if got["holder"] else ""
        told = f"Server {s['name']}: closed connections hold {_mb(got['used'] - got['real'])} MB of its TCP memory{by}, the ones in use {_mb(got['real'])} MB. Over the limit every connection of the server is slowed down. "
        level = "warn"

        if what == "held":
            if not got["raised"]:
                continue

            text, level = told + "The limit was raised without a restart: the connections get their speed back.", "info"
        elif what == "failed":
            text = told + "The limit could not be raised."
        elif release(s["id"], s["name"], got["holder"], got["closed"]):
            text, level = told + "The limit is as high as its RAM allows, so the tunnel is built again on another Iran server without a cut, which frees the memory.", "info"
        else:
            text = told + f"The limit is as high as its RAM allows: {got['holder'] or 'the server'} needs a restart at a quiet hour."

        with session() as db:
            emit(db, level, "servers", text, s["name"])
