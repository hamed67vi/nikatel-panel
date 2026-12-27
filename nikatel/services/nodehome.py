"""The DNS name of a node that runs on an Iran server itself (1.69.413).

The owner, 2026-12-27: "our Iran IP is cut - why did the Doctor do nothing for it?" That config is served by a node of the PasarGuard panel that runs ON an Iran server: its host dials a name on the very port
the node's own inbound listens on, with no tunnel in between. On 2026-12-24 the only tunnel of that server moved to another Iran server. A move of every tunnel of a server takes every record that points at
the server, so the name went along - to a server where another program answers on that port. When the tunnel went back the name was tied to no tunnel and stayed behind, said only inside the story of the
move. No probe config names it, so nothing saw the cut for three days.

A HOME: a host of a PasarGuard panel dials a name on port P (or on no port of its own: then on its inbound's); the inbound of that host listens on P in a core; a node that runs this core has an address,
and that address is an Iran server of this panel. Then the name belongs to that server, whatever its tunnels do. A name that a host dials on any other port as well, or whose inbound runs at two addresses,
is not judged (`homes`, pure).

Two things come of it:
* `failover._records` marks such a record `own` (`at_home`) and no plan lets it follow a move - it is said in the story;
* `look` (every five minutes, with the DNS look of the quality job): a home name whose record points at ANOTHER server of this panel on which no tunnel forwards the port has been carried away. After
  AFTER seconds it is pointed home again - in the Doctor's mode "move", one repair of one name in six hours and six for the whole panel in 24 hours (the rails of `dnsheal`), kept in the Changes box with
  Restore; in any other mode it is said as a warning once in six hours. Never touched: a name behind a CDN, a name with no record of its own, a name that points at an address the panel does not know
  (somebody put it there on purpose), a name that points at a server where a tunnel forwards the port (it is carried on purpose).

`homes` and `strays` are pure and tested. The panels are asked only by `refresh` (three read-only questions each); a panel that does not answer keeps its last reading."""
from __future__ import annotations

import ipaddress
import time

from sqlalchemy import select

from ..db import session
from ..log import get_logger
from ..models import Panel, Server, Tunnel
from .events import emit

log = get_logger("nodehome")
AFTER = 240               # a name must have been seen away from its home for this long before it is touched (two looks: a hand at work on the records is not interrupted)
SAY_GAP = 6 * 3600        # a name the Doctor may not repair is said again after this long while it stays away
_H: dict[str, dict] = {"homes": {}}      # {name: {"ip", "port", "node", "server_id", "server"}} as last read; `failover` reads it and never asks a panel
_LAST: dict[int, dict[str, dict]] = {}      # the last reading of each panel
_SEEN: dict[str, float] = {}
_SAID: dict[str, float] = {}


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def _name(text) -> str:
    return str(text or "").lower().strip().strip(".").removeprefix("*.")


def homes(hosts: list[dict], nodes: list[dict], cores: list[dict]) -> dict[str, dict]:
    """Pure: {name: {"ip", "port", "node"}} - the names that belong to the address of a node, read from the rows of one PasarGuard panel (`/api/hosts`, `/api/nodes`, `/api/cores`). See the top of this
    file. A host that names its own port must name the port its inbound listens on (a host on the port of a TUNNEL has no home); `*.name` counts as `name` (its wildcard is a twin of it)."""
    from . import cfgmap, pg_cores

    listens: dict = {}          # {core id: {inbound tag: port}}

    for x in cores:
        for r in pg_cores.inbound_rows(pg_cores._obj(x.get("config"))):
            port = cfgmap.port_of(r["port"])

            if r["tag"] and port:
                listens.setdefault(x.get("id"), {})[r["tag"]] = port

    runs: dict = {}             # {core id: [(address, node name)]}

    for n in nodes:
        addr = str(n.get("address") or "").strip().lower()

        if _is_ip(addr):
            runs.setdefault(n.get("core_config_id"), []).append((addr, str(n.get("name") or "")))

    seen: dict[str, set[tuple]] = {}
    other: set[str] = set()

    for h in hosts:
        raw, tag = h.get("port"), str(h.get("inbound_tag") or "")
        port = None if raw in (None, "", 0) else cfgmap.port_of(raw)
        own_port = raw in (None, "", 0)
        at = {(a, tags[tag], n) for cid, tags in listens.items() if tag in tags and (own_port or tags[tag] == port) for a, n in runs.get(cid, [])}

        for name in (_name(a) for a in cfgmap._strs(h.get("address"))):
            if at:
                seen.setdefault(name, set()).update(at)
            elif name:
                other.add(name)

    out = {}

    for name, places in seen.items():
        if name in other or len({(p[0], p[1]) for p in places}) != 1:
            continue                                        # (dialled on another port as well, or served at two addresses: it proves nothing)

        ip, port, node = min(places)
        out[name] = {"ip": ip, "port": port, "node": node}

    return out


def strays(known: dict[str, dict], records: list[dict], tunnels: list[dict], servers: list[dict]) -> list[dict]:
    """Pure: the home names whose record was carried away. known: `homes` with "server_id" / "server" (Iran homes only); records: the rows of the DNS copy; tunnels: [{"iran_id", "ports": set}] (every
    tunnel that is switched on); servers (Iran): [{"id", "name", "host"}]. Returns [{"fqdn", "old": [ips], "at": names of the servers it points at, "new", "port", "node", "server_id", "server"}]."""
    by_host = {s["host"]: s for s in servers}
    out = []

    for name, h in sorted(known.items()):
        recs = [r for r in records if str(r.get("type") or "A").upper() == "A" and _name(r.get("fqdn")) == name and "*" not in str(r.get("fqdn"))]

        if not recs or any(r.get("cloud") or r.get("port") for r in recs):
            continue                                        # (no record of its own, or behind a CDN)

        ips = sorted({ip for r in recs for ip in (r.get("ips") or [])})

        if not ips or h["ip"] in ips or any(ip not in by_host for ip in ips):
            continue                                        # (at home, or at an address the panel does not know: not a move's doing)

        there = [by_host[ip] for ip in ips]

        if any(t["iran_id"] == s["id"] and h["port"] in t["ports"] for s in there for t in tunnels):
            continue                                        # (a tunnel there forwards the port: the name is carried on purpose)

        out.append({"fqdn": name, "old": ips, "at": ", ".join(s["name"] for s in there), "new": h["ip"], "port": h["port"], "node": h["node"], "server_id": h["server_id"], "server": h["server"]})

    return out


def at_home(fqdn: str, ip: str) -> bool:
    """Is `ip` the home of this name (as last read)? What `failover._records` asks: nothing is fetched."""
    h = _H["homes"].get(_name(fqdn))
    return bool(h and h["ip"] == ip)


def _panel_ids() -> list[int]:
    with session() as db:
        return [p.id for p in db.scalars(select(Panel).where(Panel.type == "pasarguard", Panel.enabled.is_(True)))]


def _ask(panel_id: int) -> tuple[list[dict], list[dict], list[dict]]:
    """(hosts, nodes, cores) of one PasarGuard panel - three read-only questions. Tests replace this."""
    from . import panels, pg_cores

    c = panels.cred_for(panel_id)
    return (pg_cores._as_list(panels.call(c, "GET", "/api/hosts"), "hosts"), pg_cores._as_list(panels.call(c, "GET", "/api/nodes"), "nodes"),
            pg_cores._as_list(panels.call(c, "GET", "/api/cores"), "cores"))


def refresh() -> dict[str, dict]:
    """The homes on the Iran servers of this panel, read again from every PasarGuard panel that is switched on, and kept for `at_home`. A panel that does not answer keeps its last reading: a move must not
    carry a name away because a panel was busy for a minute. A name two panels place at different addresses is dropped."""
    ids = _panel_ids()

    for gone in [p for p in _LAST if p not in ids]:
        _LAST.pop(gone, None)

    with session() as db:
        iran = {s.host: {"server_id": s.id, "server": s.name} for s in db.scalars(select(Server).where(Server.role == "iran"))}

    out: dict[str, dict] = {}
    clash: set[str] = set()

    for pid in ids:
        try:
            _LAST[pid] = homes(*_ask(pid))
        except (ValueError, RuntimeError) as e:                                  # (PanelError is a RuntimeError)
            log.info("the homes of the nodes of panel %s could not be read (%s): the last reading stands", pid, str(e)[:100])

        for name, h in (_LAST.get(pid) or {}).items():
            if h["ip"] not in iran:
                continue                                    # (a node abroad: its names are the business of the tunnels and of the direct configs)

            if name in out and out[name]["ip"] != h["ip"]:
                clash.add(name)

            out[name] = {**h, **iran[h["ip"]]}

    _H["homes"] = {k: v for k, v in out.items() if k not in clash}
    return _H["homes"]


def _now_strays(known: dict[str, dict]) -> list[dict]:
    from . import dnscache

    with session() as db:
        tunnels = [{"iran_id": t.iran_server_id, "ports": {int(p) for p in (t.forwarded_ports or []) if str(p).isdigit()}} for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True)))]
        servers = [{"id": s.id, "name": s.name, "host": s.host} for s in db.scalars(select(Server).where(Server.role == "iran"))]

    return strays(known, list(dnscache.CACHE.get("rows") or []), tunnels, servers)


def look(now: float | None = None) -> list[str]:
    """Read the homes again, then point home every name that has been away for AFTER seconds (see the top of this file). Returns the names whose repair was started now."""
    from . import autopilot, dnscache, dnsheal, doctor

    now = time.time() if now is None else now
    known = refresh()

    if not known or now - float(dnscache.CACHE.get("at") or 0) > dnsheal.FRESH or autopilot.mass_on():          # (an old copy of the records proves nothing; while a failover runs the records change one after the other)
        return []

    found = {x["fqdn"]: x for x in _now_strays(known)}

    for f in [f for f in _SEEN if f not in found]:
        _SEEN.pop(f, None)
        _SAID.pop(f, None)

    started = []

    for f, x in found.items():
        if now - _SEEN.setdefault(f, now) < AFTER:
            continue

        s = doctor._state()
        s["dns_heal"] = {k: v for k, v in s["dns_heal"].items() if now - int(v) < 7 * 86400}
        why = dnsheal._blocked() or dnsheal._over(s, int(now), [f])

        if why:
            if now - _SAID.get(f, 0) >= SAY_GAP:
                _SAID[f] = now

                with session() as db:
                    emit(db, "warn", "tunnels", f"DNS {f} is the name of the node {x['node']}, which runs on {x['server']} itself ({x['new']}, port {x['port']}), but it points at {', '.join(x['old'])} ({x['at']}), where "
                         f"nothing serves that port: whoever uses this name cannot connect. The Doctor did not change it - {why}. Point it at {x['server']} (Tunnels → CDN).", f)

            continue

        try:
            autopilot._start(f, _fix, x, action="fix", source="auto")
        except ValueError as e:
            log.info("the repair of the name %s was not started: %s", f, str(e)[:100])
            continue

        s["dns_heal"][f] = int(now)
        doctor._save(s)
        _SEEN.pop(f, None)                                  # (the copy of the records may show the old address for a while yet: the wait starts again)
        started.append(f)

    return started


def _fix(aid: int, x: dict) -> None:
    """The story of the repair: say whose name it is and where it points, point it home, check the port, and leave a line in the log."""
    from . import autopilot, dnscache, dnsheal, failover

    autopilot._say(aid, f"{x['fqdn']} is the name of the node {x['node']} of a PasarGuard panel. That node runs on {x['server']} itself and listens there on port {x['port']}; no tunnel carries it. The name points at "
                        f"{', '.join(x['old'])} ({x['at']}) now, where nothing serves that port: whoever uses this name cannot connect.")
    changed = failover.point_names(aid, [x["fqdn"]], x["server_id"], tag="home")
    autopilot._say(aid, dnsheal._reach(x["new"], x["port"]))

    if changed:
        dnscache.stale()                                    # (the copy of the records is read again before the name is judged once more)

    with session() as db:
        if changed:
            emit(db, "warn", "tunnels", f"DNS {x['fqdn']} (the node {x['node']} on {x['server']}) pointed at {', '.join(x['old'])} ({x['at']}), where nothing serves port {x['port']}; the Doctor pointed it at "
                 f"{x['new']} again. The change is in the Changes box with Restore.", x["fqdn"])
        else:
            emit(db, "warn", "tunnels", f"DNS {x['fqdn']} (the node {x['node']} on {x['server']}) was seen pointing at {', '.join(x['old'])} ({x['at']}), where nothing serves port {x['port']}; the Doctor "
                 f"changed no record (its story says why). If the name does not point at {x['new']}, point it by hand (Tunnels → CDN).", x["fqdn"])

    autopilot._say(aid, f"{len(changed)} record(s) changed; each is in the Changes box with Restore. The name is looked at again every five minutes.", done=True, ok=bool(changed))
