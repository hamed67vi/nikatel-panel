"""The listening ports of a foreign server's xray are kept out of the kernel's pool of ports for OUTGOING connections (the next version).

Seen on 2026-12-01: the owner renamed a PasarGuard node, the panel restarted its xray, and xray never came back - "listen tcp 0.0.0.0:PORT: bind: address already in use", and the port in the message changed with every
try (1818, 8880, 8680, 50350). Nothing was listening on any of them. What held them were sockets of OUTGOING connections: the kernel tuning of `sysctl_tune` sets `ip_local_port_range = 1024 65535`, so while xray is
down the kernel hands its inbound ports to outgoing connections (the tunnel's pool, a loopback connection that connects to itself, thousands of TIME-WAIT sockets), and a TIME-WAIT socket of such a connection blocks a
bind of that port for a minute. The customers of the dead port kept retrying, so the blocks were renewed as fast as they ran out. Every foreign server has the same range; the others were fine only because their xray had
not restarted for days.

The cure is `net.ipv4.ip_local_reserved_ports`: a port in it is never given to an outgoing connection, whatever the range says. This module

  - reads the ports one node listens on from the core it runs (the inbounds, plus pg-node's own REST and gRPC ports) - `ports_by_address`;
  - writes them into /etc/sysctl.d/99-nikatel-reserved-ports.conf and the running kernel through the reviewed action `reserve_ports` (merged with what is set already, the old value kept once) - `apply`;
  - does that for a foreign server when a tunnel is built on it (`builder._reserve_line`) and, as the job `reserveports` every six hours, for every foreign server that has a node in a PasarGuard panel, so a new
    inbound port or a node added by hand is covered too. It tells the owner (one event per server) only when something had to be changed. Nothing is restarted.

What it does not do: it does not touch an Iran server (their own listening ports have the same latent risk; they are not looked at yet), and it does not free a port that is already taken - a TIME-WAIT socket
on it still runs out by itself within a minute."""
from __future__ import annotations

from collections.abc import Callable, Iterable

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Panel, Server
from ..ssh import Node, SSHError, run_action
from . import panels, pg_cores
from .events import emit

log = get_logger("reserveports")

EVERY = 6 * 3600
PG_PORTS = (62050, 62051)          # pg-node's own REST and gRPC ports: its service restarts too
MAX_RANGE = 1000                   # a range of inbound ports longer than this is not expanded (nobody listens on all of them)


def _ports_of(spec) -> set[int]:
    """The ports of one `port` field of an inbound: an int, "443", "10000-10003" or "80,443"; anything else says nothing."""
    out: set[int] = set()

    if isinstance(spec, bool):
        return out

    if isinstance(spec, int):
        if 1 <= spec <= 65535:
            out.add(spec)

        return out

    if isinstance(spec, str):
        for part in spec.replace(" ", "").split(","):
            first, dash, last = part.partition("-")

            if not first.isdigit() or (dash and not last.isdigit()):
                continue

            lo, hi = int(first), int(last) if dash else int(first)

            if 1 <= lo <= hi <= 65535 and hi - lo < MAX_RANGE:
                out.update(range(lo, hi + 1))

    return out


def inbound_ports(config) -> set[int]:
    """Every port the inbounds of an xray config listen on."""
    out: set[int] = set()

    for ib in (config.get("inbounds") if isinstance(config, dict) else None) or []:
        if isinstance(ib, dict):
            out |= _ports_of(ib.get("port"))

    return out


def compress(ports: Iterable[int]) -> str:
    """'80,443,1818-1820': the form the kernel takes (and the action's parameter)."""
    ps = sorted(set(ports))
    parts: list[str] = []
    i = 0

    while i < len(ps):
        j = i

        while j + 1 < len(ps) and ps[j + 1] == ps[j] + 1:
            j += 1

        parts.append(str(ps[i]) if i == j else f"{ps[i]}-{ps[j]}")
        i = j + 1

    return ",".join(parts)


def _node_rows(c: dict) -> list[dict]:
    raw = panels.call(c, "GET", "/api/nodes")
    items = raw.get("nodes") if isinstance(raw, dict) else raw
    return [n for n in (items if isinstance(items, list) else []) if isinstance(n, dict)]


def ports_by_address(c: dict) -> dict[str, set[int]]:
    """{node address: the ports its xray listens on, and pg-node's own} for one PasarGuard panel. A node whose core could not be read, or has no inbound, is left out: nothing is guessed."""
    cores: dict[int, set[int]] = {}
    out: dict[str, set[int]] = {}

    for n in _node_rows(c):
        addr = str(n.get("address") or "").strip()

        if not addr:
            continue

        try:
            cid = int(n["core_config_id"]) if n.get("core_config_id") is not None else pg_cores.DEFAULT_CORE_ID
        except (TypeError, ValueError):
            cid = pg_cores.DEFAULT_CORE_ID

        if cid not in cores:
            try:
                cores[cid] = inbound_ports(pg_cores._get_core(c, cid)["config"])
            except (panels.PanelError, ValueError, KeyError, TypeError):
                cores[cid] = set()

        if cores[cid]:
            out.setdefault(addr, set()).update(cores[cid] | set(PG_PORTS))

    return out


def ports_for(host: str, extra: Iterable[int] = ()) -> set[int]:
    """What to keep for the foreign server at `host`: the ports of its node when a PasarGuard panel has one there, and `extra` (the foreign ports of the tunnel that is being built)."""
    got = {int(p) for p in extra}

    with session() as db:
        pids = [p.id for p in db.scalars(select(Panel).where(Panel.enabled.is_(True), Panel.type == "pasarguard")) if any(str(n.get("address") or "").strip() == host for n in (p.nodes or []) if isinstance(n, dict))]

    for pid in pids:
        try:
            by = ports_by_address(panels.cred_for(pid))
        except (panels.PanelError, ValueError) as e:
            log.info("reserveports: panel %s not read: %s", pid, str(e)[:120])
            continue

        if host in by:
            got |= by[host]
            break

    return got


def apply(node: Node, ports: Iterable[int], runner: Callable[..., str] | None = None) -> str:
    """Run the reviewed action on one server; the last line it prints ('RESERVED changed|same <ports>'), or '' when there is nothing to keep. Raises what the action raises."""
    ps = sorted({int(p) for p in ports})

    if not ps:
        return ""

    out = (runner or run_action)(node, "reserve_ports", {"PORTS": compress(ps)}, timeout=40)
    lines = [x.strip() for x in str(out or "").strip().splitlines() if x.strip()]
    return lines[-1] if lines else ""


def run() -> None:
    """Job (every six hours): see the module text."""
    if jobs.stopping() or get_settings().read_only:
        return

    with session() as db:
        pids = [p.id for p in db.scalars(select(Panel).where(Panel.enabled.is_(True), Panel.type == "pasarguard"))]

    looked = changed = failed = 0

    for pid in pids:
        try:
            by = ports_by_address(panels.cred_for(pid))
        except (panels.PanelError, ValueError) as e:
            log.info("reserveports: panel %s not read: %s", pid, str(e)[:120])
            continue

        for address, ports in sorted(by.items()):
            if jobs.stopping():
                return

            with session() as db:
                s = db.scalar(select(Server).where(Server.host == address))

                if s is None or s.role != "foreign" or not s.enabled or s.online is False:
                    continue

                node, name = Node(s.host, s.ssh_user, s.ssh_port), s.name

            try:
                out = apply(node, ports)
            except (SSHError, ValueError) as e:
                failed += 1
                log.info("reserveports: %s: %s", name, str(e)[:160])
                continue

            looked += 1

            if out.startswith("RESERVED changed"):
                changed += 1

                with session() as db:
                    emit(db, "info", "servers", f"Foreign server {name}: the {len(ports)} ports its xray and pg-node listen on are now kept out of the kernel's pool for outgoing connections, so an xray restart can no longer fail with "
                         "'address already in use' because an outgoing connection sat on one of them.", name)

    log.info("reserveports: %d servers looked at, %d changed, %d not reached", looked, changed, failed)
