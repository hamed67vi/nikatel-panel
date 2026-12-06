"""Onward ports - a CHAINED tunnel (1.69.337; the owner, 2026-12-06, Persian: "test all the tunnels so that the Canada server can be tunnelled to that Iran server with high quality - combine several tunnels if it
takes that - and mind that we carry no extra overhead").

That day nothing passed between the Iran server and the foreign server, in either direction: eight kernel links, two raw IP protocols and seven tunnel types were tried. The same Iran server reached three clean
foreign servers in Europe at about 800 Mb/s, and from Europe the far server answered in 99 ms without loss. So the road exists in two pieces, and the second piece needs no tunnel at all: between two foreign
servers nothing is filtered.

  what it is       a MIDDLE foreign server listens on 127.0.0.1:<onward port> and carries every TCP connection on to <the far server>:<its port>. An ordinary tunnel Iran server ⇄ middle server forwards the users'
                   ports to those onward ports (its `ports` text: "1840:36000,11444:36001"), so the users of the Iran server's port reach the service of the far server. The tunnel is a tunnel like any other:
                   the Doctor repairs, moves and re-types it and gives it a standby as always - whatever is built between the same two servers with the same ports rides the same onward ports.
  no overhead      the carrier is systemd's own `systemd-socket-proxyd`, started by a socket unit: nothing is installed, the bytes are moved inside the kernel (splice), nothing is wrapped a second time. Per onward
                   port one `nikatel-onward-<port>.socket` + `.service` on the middle server (the reviewed actions `onward_on` / `onward_off`, the read-only look `onward_look`). TCP only.
  the ports        BAND on the middle server, one per port of the far server, kept per route "<middle id>:<far id>" in the settings key `onward` and kept out of the kernel's pool of outgoing ports
                   (`reserveports.apply`). A route never loses a port by itself: asking for more ports adds to it.
  the watch        the job `onward`, every five minutes: every route is looked at (is the socket there, does it point at the far server's address of today, does the far server answer on the port, how many
                   connections ride). A unit that is gone or points at an old address is put again (a far server whose address changed is followed); a far server that does not answer on CONFIRM looks in a
                   row is told once - the tunnel itself is fine then, and no repair of the tunnel would help - and told again when it answers. The tunnels that ride an onward port get `onward: <far server>`
                   in their record: the Tunnels page writes "→ <far server>" on the row.

What it does not do (yet): choose the middle server by itself, change it when it dies, or carry UDP. `parse_ports`, `allot`, `tunnel_ports`, `parse_look`, `targets_of` and `riders` are pure and tested."""
from __future__ import annotations

import re
import threading
import time
from types import SimpleNamespace

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server, Tunnel, is_temp
from ..ssh import Node, SSHError, run_action, run_script
from . import settings as st
from .events import emit

log = get_logger("onward")
EVERY = 300
BAND = (36000, 36999)       # the onward ports of a middle server (127.0.0.1 only)
MAX_PORTS = 20              # the ports of one route, at most
CONFIRM = 2                 # looks in a row that find the far server silent before the owner is told
_IPV4 = re.compile(r"\d{1,3}(\.\d{1,3}){3}")
_LOOK = re.compile(r"^ONWARD (\d+) active=([01]) target=(\S+) reach=([01]) conns=(\d+)\s*$", re.MULTILINE)
_LOCK = threading.Lock()


# ------------------------------------------------------------------ pure helpers (tested)
def key_of(via_id: int, to_id: int) -> str:
    return f"{int(via_id)}:{int(to_id)}"


def parse_ports(text: str) -> list[tuple[int, int]]:
    """Pure: "1840:1820,11444:8680" - the users' port on the Iran server : the port of the far server ("8443" alone = the same number on both) - as [(1840, 1820), (11444, 8680)]. ValueError with a sentence."""
    out: list[tuple[int, int]] = []
    seen: set[int] = set()

    for part in str(text or "").replace(" ", "").split(","):
        if not part:
            continue

        a, sep, b = part.partition(":")

        if not a.isdigit() or (sep and not b.isdigit()):
            raise ValueError(f"a port is a number, or users' port:far port - not {part[:20]!r}")

        p, t = int(a), int(b) if sep else int(a)

        if not (1 <= p <= 65535 and 1 <= t <= 65535):
            raise ValueError(f"a port is between 1 and 65535 - not {part[:20]}")

        if p in seen:
            raise ValueError(f"the users' port {p} is listed twice")

        seen.add(p)
        out.append((p, t))

    if not out:
        raise ValueError("give at least one port")

    if len(out) > MAX_PORTS:
        raise ValueError(f"one route carries {MAX_PORTS} ports at most")

    return out


def allot(targets: list[int], have: dict[int, int], taken: set[int]) -> dict[int, int]:
    """Pure: {port of the far server: its onward port on the middle server} - the one the route has already (`have`), else the first of BAND that no route of that middle server uses (`taken`)."""
    out = {int(t): int(have[t]) for t in targets if t in have}
    used = {int(p) for p in taken} | {int(p) for p in have.values()}
    free = (p for p in range(BAND[0], BAND[1] + 1) if p not in used)

    for t in targets:
        if t in out:
            continue

        p = next(free, None)

        if p is None:
            raise ValueError("no onward port is free on this server any more")

        out[int(t)] = p

    return out


def tunnel_ports(pairs: list[tuple[int, int]], listen: dict[int, int]) -> str:
    """Pure: the `ports` text of the tunnel Iran server ⇄ middle server - every users' port forwarded to the onward port of its far port: "1840:36000,11444:36001"."""
    return ",".join(f"{p}:{listen[t]}" for p, t in pairs)


def parse_look(out: str) -> dict[int, dict]:
    """Pure: the lines of `onward_look` - {onward port: {"active", "target" ("" when the unit is gone), "reach", "conns"}}."""
    return {int(m[1]): {"active": m[2] == "1", "target": "" if m[3] == "-" else m[3], "reach": m[4] == "1", "conns": int(m[5])} for m in _LOOK.finditer(str(out or ""))}


def targets_of(forwarded, record: dict | None) -> set[int]:
    """Pure: the ports on the FOREIGN side that the users' ports of a tunnel end on - the second numbers of its `port_mapping` ("1840:36000"); a port without one ends on the same number."""
    out: set[int] = set()

    for part in str((record or {}).get("port_mapping") or "").replace(" ", "").split(","):
        a, sep, b = part.partition(":")

        if a.isdigit():
            out.add(int(b) if sep and b.isdigit() else int(a))

    return out or {int(p) for p in (forwarded or []) if str(p).isdigit()}


def riders(routes: dict, tunnels: list[dict], names: dict[int, str]) -> dict[int, str]:
    """Pure: {tunnel id: the far server(s) it carries its users on to} - the tunnels that end on a middle server and forward a port to one of its onward ports. `tunnels`: {id, foreign_id, targets}."""
    by_via: dict[int, dict[int, str]] = {}

    for r in (routes or {}).values():
        for lp, _t in r.get("ports") or []:
            by_via.setdefault(int(r["via"]), {})[int(lp)] = names.get(int(r["to"])) or f"server {r['to']}"

    out: dict[int, str] = {}

    for t in tunnels:
        hit = sorted({name for port, name in (by_via.get(t["foreign_id"]) or {}).items() if port in t["targets"]})

        if hit:
            out[t["id"]] = ", ".join(hit)

    return out


def hops(routes: dict) -> dict[tuple[int, int], tuple[int, int]]:
    """Pure (1.69.339): {(middle server id, onward port): (far server id, port of the far server)} - where a port that a tunnel forwards to on a middle server really ends."""
    return {(int(r["via"]), int(lp)): (int(r["to"]), int(t)) for r in (routes or {}).values() for lp, t in r.get("ports") or []}


# ------------------------------------------------------------------ the routes
def _routes() -> dict:
    return {k: dict(v) for k, v in (st.get("onward").get("routes") or {}).items()}


def _pair(db, via_id: int, to_id: int) -> tuple[Server, Server]:
    via, to = db.get(Server, via_id), db.get(Server, to_id)

    if via is None or via.role != "foreign" or to is None or to.role != "foreign" or via_id == to_id:
        raise ValueError("an onward route goes from one foreign server (the middle one) to ANOTHER foreign server")

    return via, to


def _on(node: Node, port: int, host: str, target: int) -> tuple[bool, bool]:
    """Put one onward port; (did the unit change, does the far server answer). RuntimeError with the server's own words when it could not be put."""
    out = run_action(node, "onward_on", {"PORT": str(port), "HOST": host, "TPORT": str(target)}, timeout=60)
    m = re.search(rf"ONWARD_ON {port} \S+ changed=([01]) reach=([01])", out)

    if not m:
        raise RuntimeError((out.strip().splitlines() or ["no answer"])[-1][:200])

    return m[1] == "1", m[2] == "1"


def state() -> dict:
    """The onward routes: per route the middle and the far server, its ports, what the last look found and the tunnels that ride it."""
    routes = _routes()

    with session() as db:
        names = {s.id: s.name for s in db.scalars(select(Server))}
        tun = [{"name": t.name, "foreign_id": t.foreign_server_id, "targets": targets_of(t.forwarded_ports, t.record)} for t in db.scalars(select(Tunnel)) if not is_temp(t.name)]

    out = []

    for key, r in sorted(routes.items()):
        ports = {int(lp) for lp, _t in r.get("ports") or []}
        out.append({"key": key, "via_id": r["via"], "via": names.get(r["via"]), "to_id": r["to"], "to": names.get(r["to"]), "ports": [{"listen": int(lp), "target": int(t)} for lp, t in r.get("ports") or []],
                    "at": r.get("at"), "look": r.get("look") or {}, "tunnels": sorted(t["name"] for t in tun if t["foreign_id"] == r["via"] and ports & t["targets"])})

    return {"routes": out, "band": list(BAND)}


def put(via_id: int, to_id: int, ports: str) -> dict:
    """Make (or widen) the onward route middle server -> far server for these ports and put its units on the middle server. Returns the route and `tunnel_ports`: the `ports` text to build the tunnel
    Iran server ⇄ middle server with. ValueError for a wrong question, RuntimeError when the middle server did not take a unit (what was put before stays)."""
    pairs = parse_ports(ports)

    with _LOCK:
        with session() as db:
            via, to = _pair(db, via_id, to_id)

            if not (via.enabled and to.enabled) or via.online is False:
                raise ValueError("both servers must be on, and the middle server must answer the panel")

            if not _IPV4.fullmatch(str(to.host or "")):
                raise ValueError(f"{to.name} has no IPv4 address: an onward port points at an address")

            node, host, vname, tname = Node(via.host, via.ssh_user, via.ssh_port), str(to.host), via.name, to.name

        routes, key = _routes(), key_of(via_id, to_id)
        old = routes.get(key) or {}
        have = {int(t): int(lp) for lp, t in old.get("ports") or []}
        taken = {int(lp) for k, r in routes.items() if int(r.get("via") or 0) == via_id and k != key for lp, _t in r.get("ports") or []}
        listen = allot(sorted({t for _p, t in pairs} | set(have)), have, taken)
        reach = {}

        for t, lp in sorted(listen.items()):
            try:
                _changed, reach[t] = _on(node, lp, host, t)
            except SSHError as e:
                raise RuntimeError(f"{vname} did not take the onward port {lp}: {str(e)[:160]}") from e
            except RuntimeError as e:
                raise RuntimeError(f"{vname} did not take the onward port {lp}: {e}") from e

        try:
            from . import reserveports

            reserveports.apply(node, listen.values())          # (an outgoing connection that takes an onward port would stop its socket from coming back after a restart)
        except (SSHError, ValueError, RuntimeError) as e:
            log.info("onward: the ports of %s could not be kept out of the outgoing pool: %s", vname, str(e)[:120])

        now = int(time.time())
        silent = sorted(t for t, ok in reach.items() if not ok)
        routes[key] = {"via": via_id, "to": to_id, "host": host, "ports": sorted([lp, t] for t, lp in listen.items()), "at": now, "look": {"at": now, "n": 0, "dead": silent, "conns": int((old.get("look") or {}).get("conns") or 0)}}
        st.put("onward", {"routes": routes})

    with session() as db:
        emit(db, "warn" if silent else "info", "tunnels", f"Onward: {vname} carries {len(listen)} port(s) on to {tname} (" + ", ".join(f"127.0.0.1:{lp} → {t}" for t, lp in sorted(listen.items())) + "), inside the kernel, "
             "nothing wrapped again. A tunnel from an Iran server to " + vname + f" with the ports {tunnel_ports(pairs, listen)} reaches {tname}."
             + (f" {tname} does NOT answer {vname} on port(s) {', '.join(map(str, silent))} right now." if silent else ""), vname)

    return {"key": key, "via": vname, "to": tname, "ports": [{"listen": lp, "target": t, "reach": reach[t]} for t, lp in sorted(listen.items())], "tunnel_ports": tunnel_ports(pairs, listen)}


def remove(via_id: int, to_id: int, force: bool = False) -> dict:
    """Take an onward route away: its units leave the middle server (when it answers) and the route is forgotten. Refused while a tunnel still rides it, unless `force`."""
    with _LOCK:
        routes, key = _routes(), key_of(via_id, to_id)
        r = routes.get(key)

        if r is None:
            raise ValueError("there is no such onward route")

        ports = {int(lp) for lp, _t in r.get("ports") or []}

        with session() as db:
            via = db.get(Server, via_id)
            ride = sorted(t.name for t in db.scalars(select(Tunnel).where(Tunnel.foreign_server_id == via_id)) if not is_temp(t.name) and ports & targets_of(t.forwarded_ports, t.record))
            node, vname = (Node(via.host, via.ssh_user, via.ssh_port), via.name) if via is not None else (None, f"server {via_id}")

        if ride and not force:
            raise ValueError(f"tunnel(s) still ride this route: {', '.join(ride)} - remove them first")

        left = []

        for lp in sorted(ports):
            try:
                if node is None or f"ONWARD_OFF {lp}" not in run_action(node, "onward_off", {"PORT": str(lp)}, timeout=40):
                    left.append(lp)
            except (SSHError, ValueError):
                left.append(lp)

        del routes[key]
        st.put("onward", {"routes": routes})

    with session() as db:
        emit(db, "warn" if left else "info", "tunnels", f"Onward: the route through {vname} was removed ({len(ports)} port(s))"
             + (f"; the unit(s) of port(s) {', '.join(map(str, left))} could not be taken off the server (nikatel-onward-<port>.socket and .service): it did not answer." if left else "."), vname)

    return {"key": key, "left": left}


# ------------------------------------------------------------------ the job
def _label(routes: dict) -> int:
    """Write `onward` (the far server) into the record of every tunnel that rides an onward port, and take it away where it no longer does; how many rows changed."""
    n = 0

    with session() as db:
        names = {s.id: s.name for s in db.scalars(select(Server))}
        rows = list(db.scalars(select(Tunnel)))
        want = riders(routes, [{"id": t.id, "foreign_id": t.foreign_server_id, "targets": targets_of(t.forwarded_ports, t.record)} for t in rows], names)

        for t in rows:
            rec = dict(t.record or {})

            if rec.get("onward") == want.get(t.id):
                continue

            rec.pop("onward", None)

            if want.get(t.id):
                rec["onward"] = want[t.id]

            t.record = rec
            n += 1

    return n


def _look_route(r: dict, via, to, now: int) -> list[tuple[str, str]]:
    """One look at one route (changes `r`); the events to tell: [(level, text)]. `via` / `to`: anything with name, host, ssh_user, ssh_port."""
    tell: list[tuple[str, str]] = []
    node = Node(via.host, via.ssh_user, via.ssh_port)
    ports = [(int(lp), int(t)) for lp, t in r.get("ports") or []]

    if _IPV4.fullmatch(str(to.host or "")) and to.host != r.get("host"):
        tell.append(("info", f"Onward: {to.name} has a new address: the onward port(s) on {via.name} follow it."))
        r["host"] = str(to.host)

    seen = parse_look(run_script(node, "onward_look", {"PORTS": " ".join(str(lp) for lp, _t in ports)}, timeout=40))
    lost = [(lp, t) for lp, t in ports if not (seen.get(lp) or {}).get("active") or seen[lp].get("target") != f"{r['host']}:{t}"]

    if lost and not get_settings().read_only:
        put_again, failed = [], []

        for lp, t in lost:
            try:
                _c, ok = _on(node, lp, r["host"], t)
                seen[lp] = {"active": True, "target": f"{r['host']}:{t}", "reach": ok, "conns": 0}
                put_again.append(lp)
            except (SSHError, ValueError, RuntimeError) as e:
                failed.append(f"{lp} ({str(e)[:80]})")

        if put_again:
            tell.append(("warn", f"Onward: the onward port(s) {', '.join(map(str, put_again))} on {via.name} were gone or pointed elsewhere and were put again (they carry on to {to.name})."))

        if failed:
            tell.append(("bad", f"Onward: {via.name} does not take the onward port(s) {', '.join(failed)}: what rides them to {to.name} is down."))

    look = r.get("look") or {}
    dead = sorted(t for lp, t in ports if (seen.get(lp) or {}).get("active") and not seen[lp]["reach"])
    n = int(look.get("n") or 0) + 1 if dead else 0

    if dead and n == CONFIRM:
        tell.append(("bad", f"Onward: {to.name} does not answer {via.name} on port(s) {', '.join(map(str, dead))}. The users of the tunnel(s) that end on {via.name} for {to.name} get nothing, though the tunnel itself is fine - look at {to.name} (its service, its firewall), not at the tunnel."))
    elif not dead and int(look.get("n") or 0) >= CONFIRM:
        tell.append(("ok", f"Onward: {to.name} answers {via.name} again on every onward port."))

    r["look"] = {"at": now, "n": n, "dead": dead, "conns": sum(int((seen.get(lp) or {}).get("conns") or 0) for lp, _t in ports)}
    return tell


def run() -> None:
    """Job (every five minutes): see the module text. A middle server that is off or does not answer is left for the next turn (its tunnels are the Doctor's business)."""
    if jobs.stopping():
        return

    with _LOCK:
        routes = _routes()
        before = {k: dict(v) for k, v in routes.items()}
        tell: list[tuple[str, str, str]] = []
        now = int(time.time())

        with session() as db:
            servers = {s.id: SimpleNamespace(name=s.name, host=s.host, ssh_user=s.ssh_user, ssh_port=s.ssh_port, on=bool(s.enabled) and s.online is not False) for s in db.scalars(select(Server))}

        for r in routes.values():          # (no database session is held while a server is asked)
            via, to = servers.get(int(r["via"])), servers.get(int(r["to"]))

            if via is None or to is None or not via.on:
                continue

            try:
                tell += [(lvl, text, via.name) for lvl, text in _look_route(r, via, to, now)]
            except (SSHError, ValueError) as e:
                log.info("onward: %s could not be looked at: %s", via.name, str(e)[:120])

        if routes != before:
            st.put("onward", {"routes": routes})

    if tell:
        with session() as db:
            for lvl, text, ref in tell:
                emit(db, lvl, "tunnels", text, ref)

    if _label(routes):
        log.info("onward: the tunnels that ride an onward port were labelled")
