"""IPv6 is turned off on every exit server by the Doctor itself (the next version).

The owner, 2026-12-06, from a list of leak protections: "IPv6 leak: either switch IPv6 off completely or carry it through the tunnel" - done by hand on the seven exits that had it (a sysctl file, one server at
a time, each one checked from the server and from the panel) - and then: "whenever a new server is added, the Doctor must apply all these changes by itself". This module is that.

What it does. The server facts carry `ipv6_addrs` (how many global IPv6 addresses the server holds, read with every sample). The job `noipv6` (every 15 minutes) looks at the foreign servers and, for one that
  - is enabled and online, and
  - holds a global IPv6 address, and
  - runs a node of a PasarGuard panel (an exit) OR was added in the last three days (a new server has no node yet: the node is made after it), and
  - is not in the setting `noipv6.skip` (server ids or names the owner wants left as they are), and
  - did not fail here in the last 24 hours,
runs the reviewed action `ipv6_off` on it: it writes /etc/sysctl.d/99-nikatel-noipv6.conf (all and default switched off, the loopback left alone, so it survives a reboot), keeps the old addresses and routes in a
file, and then CHECKS - the listening sockets and the xray processes are as many as before and the server still reaches the internet over IPv4 - and puts everything back by itself when a check fails. The job
tells the owner once per server when it changed something, and warns when it had to put it back (it tries again after a day). Two servers at most per run, and a run stops at the first one that did not take it.

Only in the Doctor's modes fix and move (not off) and never while the panel is read-only. It leaves Iran servers alone, and a foreign server that carries no node and is older than three days (a web server, a
test box). Undo: see the comment in the sysctl file the action writes."""
from __future__ import annotations

import time
from collections.abc import Callable

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server
from ..ssh import Node, SSHError, run_action
from . import nodes
from . import settings as st
from .events import emit

log = get_logger("noipv6")

EVERY = 900
YOUNG = 3 * 86400            # a server added this recently is an exit-to-be even before its node is made
RETRY_AFTER = 24 * 3600      # after a failure (put back, not reached, refused) the same server is left alone this long
MAX_PER_RUN = 2


def wanted(s: dict, has_node: bool, now: int, skip=()) -> bool:
    """Pure: should IPv6 be turned off on this server now? `s` = {id, name, role, enabled, online, created_at, facts, extra}."""
    if s.get("role") != "foreign" or not s.get("enabled") or s.get("online") is not True:
        return False

    if s.get("id") in skip or str(s.get("id")) in skip or s.get("name") in skip:
        return False

    v6 = (s.get("facts") or {}).get("ipv6_addrs")

    if isinstance(v6, bool) or not isinstance(v6, int) or v6 <= 0:
        return False                                      # (no reading yet, or none: nothing to turn off)

    if not has_node and now - int(s.get("created_at") or 0) > YOUNG:
        return False

    last = (s.get("extra") or {}).get("noipv6") or {}

    return not (last.get("state") not in (None, "off") and now - int(last.get("at") or 0) < RETRY_AFTER)


def apply(node: Node, runner: Callable[..., str] | None = None) -> str:
    """Run the reviewed action on one server and return the last line it printed: 'IPV6_OFF changed|same|reverted|failed|skipped ...'. Raises what the action raises."""
    out = (runner or run_action)(node, "ipv6_off", {}, timeout=90)
    lines = [x.strip() for x in str(out or "").strip().splitlines() if x.strip()]
    return lines[-1] if lines else ""


def _servers() -> list[dict]:
    with session() as db:
        return [{"id": s.id, "name": s.name, "host": s.host, "ssh_user": s.ssh_user, "ssh_port": s.ssh_port, "role": s.role, "enabled": s.enabled, "online": s.online, "created_at": s.created_at,
                 "facts": dict(s.facts or {}), "extra": dict(s.extra or {})} for s in db.scalars(select(Server).where(Server.role == "foreign").order_by(Server.id))]


def _note(server_id: int, state: str, why: str = "") -> None:
    nodes._set_extra(server_id, noipv6={"state": state, "at": int(time.time()), "why": why[:200]})


def run() -> None:
    """Job (every 15 minutes): see the module text."""
    if jobs.stopping() or get_settings().read_only:
        return

    from . import actions

    if actions.doctor_mode() == "off":
        return

    try:
        from . import pg_nodes

        with_node = set(pg_nodes.placement()[0])
    except Exception:          # a panel that does not answer must not stop the look at the new servers
        log.info("noipv6: the nodes could not be placed - only the new servers are looked at", exc_info=True)
        with_node = set()

    skip = st.get("noipv6").get("skip") or []
    now = int(time.time())
    done = 0

    for s in _servers():
        if done >= MAX_PER_RUN or jobs.stopping():
            return

        if not wanted(s, s["id"] in with_node, now, skip):
            continue

        done += 1

        try:
            out = apply(Node(s["host"], s["ssh_user"], s["ssh_port"]))
        except (SSHError, ValueError) as e:
            _note(s["id"], "unreached", str(e))
            log.info("noipv6: %s: %s", s["name"], str(e)[:160])
            continue

        if out.startswith("IPV6_OFF changed"):
            _note(s["id"], "off")

            with session() as db:
                emit(db, "info", "servers", f"Foreign server {s['name']}: IPv6 is turned off (names and addresses go out over IPv4 only, so nothing of a customer leaves over IPv6). "
                     "The old addresses are kept in /root/nikatel-ipv6-before-*.txt on the server.", s["name"])
        elif out.startswith("IPV6_OFF same"):
            _note(s["id"], "off")
        elif out.startswith("IPV6_OFF skipped"):
            _note(s["id"], "skipped", out)
        else:
            _note(s["id"], "reverted" if out.startswith("IPV6_OFF reverted") else "failed", out)

            with session() as db:
                emit(db, "warn", "servers", f"Foreign server {s['name']}: IPv6 could not be turned off ({out[:160] or 'no answer'}); it was left as it was. The Doctor tries again in a day.", s["name"])

            return          # (one that did not take it: the next server waits for the next run)

    log.info("noipv6: %d server(s) looked at", done)
