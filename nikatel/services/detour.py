"""The detour (1.69.353; the owner, 2026-12-08: "automate that way in the Doctor too" - the way found the night before): the users that still arrive at an Iran server that is CUT FROM ABROAD are carried on,
inside Iran, to the temporary tunnel the Doctor built for them on an Iran server that still has its line.

The evening of 2026-12-07 seven of the ten Iran servers lost their line abroad at the same second while Iran-to-Iran lost nothing. The Doctor builds a temporary tunnel on a healthy Iran server after a minute
and moves the DNS - but a user comes back only when his resolver has the new address, and a name no plan takes never moves. The cut server itself is still reachable for every user, and it still reaches the
healthy server. So, the moment a temporary tunnel carries, the cut server gets one NAT rule per users' port (`detour_on`): a connection that arrives on the port is sent on to the same port of the healthy server
by the kernel (DNAT + MASQUERADE; no program, nothing installed, nothing downloaded). The user is served at once, on the address he already has.

It ends by itself (`decide`, pure): a port goes back to the server's own tunnel when that tunnel has been up for a minute on a server that has its line again, and it is let go when the tunnel it led to is
gone. Ending is done in two steps so that nobody is cut: first only the rule of the port is taken away (new connections stay on the server; the ones that are open keep running through the healthy server), and
the chains go CLEAN_AFTER later. A reboot of the cut server takes the rules away (the safe state: nothing is detoured); the job puts them again while the server is still cut.

Tried by hand first, with the panel's own gateway, on 2026-12-08: a config through a cut-style relay was up at once and no slower than the direct one. What it costs: the bytes cross Iran twice (the cut server
and the healthy one both carry them)."""
from __future__ import annotations

import re
import threading
import time

from sqlalchemy import select

from .. import jobs
from ..db import session
from ..log import get_logger
from ..models import Server, Tunnel
from ..ssh import Node, SSHError, run_action, run_script
from . import settings as st
from . import telegram
from .events import emit

log = get_logger("detour")

EVERY = 30                    # the job
UP_HOLD = 60                  # the server's own tunnel must have been up this long before its port goes back to it
TELL_AFTER = 90               # the owner is told once, this long after the first port (the tunnels of a server get their temporary tunnels one after the other)
CLEAN_AFTER = 2400            # a server with no detoured port left keeps its (empty) chains this long: the connections that are open still run through them - the temporary tunnels live on for the TTL of the records, five minutes and up to half an hour of waiting for their users
RECHECK = 300                 # the rules of a detour that stands are read again this often (a reboot takes them away)
BACKOFF = 120                 # a server whose rules could not be changed is left alone this long
MAX_PORTS = 60                # users' ports of one server at the most
_LOCK = threading.Lock()      # the tunnels of a server are built at the same time: one of them writes the route down at a time
_RE_IP = re.compile(r"^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$")
_RE_ON = re.compile(r"DETOUR_ON (\d+) (\S+)")
_RE_OFF = re.compile(r"DETOUR_OFF (\d+) (\d+)")
_RE_LOOK = re.compile(r"DETOUR (\d+) (\d+) (\S+)")


# ------------------------------------------------------------------ pure
def users_ports(text) -> list[int]:
    """Pure: the users' ports of a tunnel from its ports text ("8072,1822:1820" - the part before a colon is the port the users arrive on)."""
    out = []

    for part in str(text or "").split(","):
        head = part.strip().split(":")[0]

        if head.isdigit() and 1 <= int(head) <= 65535 and int(head) not in out:
            out.append(int(head))

    return out


def map_text(ports: dict) -> str:
    """Pure: the MAP of the action - "<users' port>:<address of the healthy server>:<port there>,..."."""
    return ",".join(f"{int(p)}:{v['host']}:{int(v['port'])}" for p, v in sorted(ports.items(), key=lambda kv: int(kv[0])))


def decide(ports: dict, x_on: bool, own: dict, there: set, now: int, hold: int = UP_HOLD) -> list[tuple[int, str]]:
    """Pure: the detoured ports of a server that must be let go now, each with why. `own`: users' port -> (state, since) of the server's OWN tunnel that forwards it; `there`: the (server id, port) pairs some
    tunnel forwards on the healthy servers. A port goes back when the server has its line (`x_on`) and its own tunnel has been up for `hold` seconds (longer when the port says so: the `hold` of a far standby's
    port, 1.69.375); it is let go when no tunnel forwards the port it led to."""
    out = []

    for p, v in sorted(ports.items(), key=lambda kv: int(kv[0])):
        state, since = own.get(int(p), ("", 0))

        stood = not v.get("far") or now - int(v.get("at") or 0) >= int(v.get("hold") or 0)          # (1.69.400) a far standby's port also STANDS for its hold: the watchdog of the server puts it for a
        #                                                                                               tunnel the panel never saw down - "up" for hours in the panel's books - and it went back 22 s later

        if x_on and state == "up" and stood and now - int(since or 0) >= max(int(hold), int(v.get("hold") or 0)):
            out.append((int(p), "its own tunnel carries again"))
        elif (int(v.get("to_id") or 0), int(v["port"])) not in there:
            out.append((int(p), "the tunnel it led to is gone"))

    return out


def merge(before: dict, after: dict, cur: dict) -> dict:
    """Pure: the routes to store after a look of the job - `after` is what the job made of `before`; `cur` is what is stored NOW (a failover may have written ports down while the servers were asked). A port
    that is in `cur` and was not in `before` is new: it is kept, and its server is not parked. A route the job did not see is kept as it is."""
    out = {}

    for sid in list(dict.fromkeys(list(after) + list(cur))):
        if sid not in before:
            if sid in cur:
                out[sid] = cur[sid]

            continue

        if (cur.get(sid) or {}).get("hand") and not (before[sid] or {}).get("hand"):          # (taken off by hand while the job was asking the servers: the hand wins)
            out[sid] = cur[sid]
            continue

        new = {p: v for p, v in ((cur.get(sid) or {}).get("ports") or {}).items() if p not in ((before[sid] or {}).get("ports") or {})}
        r = after.get(sid)

        if r is None and not new:
            continue

        r = dict(r) if r is not None else {**cur[sid], "ports": {}}

        if new:
            r["ports"] = dict(r.get("ports") or {}) | new
            r["parked_at"] = 0

        out[sid] = r

    return out


# ------------------------------------------------------------------ the settings
def enabled() -> bool:
    return bool(st.get("detour").get("on", True))


def _routes() -> dict:
    return dict(st.get("detour").get("routes") or {})


def _save(routes: dict) -> None:
    st.put("detour", {"routes": routes})


def set_enabled(on: bool) -> dict:
    """The owner's switch. Off: every detour that stands is ended by the job, the careful way, within a minute."""
    st.put("detour", {"on": bool(on)})
    return state()


# ------------------------------------------------------------------ the server
def _tell(level: str, text: str, ref: str) -> None:
    with session() as db:
        emit(db, level, "servers", text, ref)

    try:
        telegram.notice(text)          # (1.69.429: it was looked after; the Log has it)
    except Exception:
        log.warning("detour notice not sent", exc_info=True)


def _on(node: Node, ports: dict) -> list[str]:
    """Put (or change) the rules of these ports. Returns the "address:port" targets that did not answer from the server (their ports were left out). RuntimeError when the server does not say the rules stand."""
    out = run_action(node, "detour_on", {"MAP": map_text(ports)}, timeout=60)
    m = _RE_ON.search(out)

    if not m:
        raise RuntimeError(out.split("DETOUR_FAIL", 1)[-1].strip()[:160] if "DETOUR_FAIL" in out else "the server did not say the rules stand: " + out.strip()[-120:])

    return [] if m.group(2) == "-" else m.group(2).split(",")


def _off(node: Node, ports: list[int], park: bool) -> tuple[int, int]:
    """Let these ports go (`park`: only their rules, the open connections keep running) or take everything of the detour off the server. Returns (port rules left, lines that still name the detour)."""
    out = run_action(node, "detour_off", {"PORTS": ",".join(str(p) for p in ports) if park else "0", "PARK": "1" if park else "0"}, timeout=60)
    m = _RE_OFF.search(out)

    if not m or (not park and int(m.group(2)) != 0):
        raise RuntimeError("the rules were not taken off: " + out.strip()[-120:])

    return int(m.group(1)), int(m.group(2))


def put_for(server_id: int, target: dict, ports_text, tunnel: str) -> str:
    """Called by the failover when a temporary tunnel carries on `target` (an Iran server that has its line) for a tunnel of `server_id`: when that server is on but cut from abroad, its users' ports of the tunnel
    are detoured to the same ports of the target. Returns the line for the story of the failover ('' = nothing to say: switched off, the server is simply off, no port). Never raises."""
    try:
        if not enabled():
            return ""

        from . import failover

        ports = users_ports(ports_text)
        ip = str((target or {}).get("ip") or "")

        with session() as db:
            x = db.get(Server, int(server_id))

            if x is None or x.role != "iran" or x.online is not True or not (failover.is_cut(x) or failover.is_netcut(x)):
                return ""          # (a server that is off cannot be asked, and its users do not reach it either: the DNS is their way)

            name, node = x.name, Node(x.host, x.ssh_user, x.ssh_port)

        if not ports or not _RE_IP.match(ip) or not target.get("id"):
            return ""

        now = int(time.time())
        new = {str(p): {"host": ip, "port": int(p), "to_id": int(target["id"]), "to": str(target.get("name") or ""), "tunnel": str(tunnel), "at": now} for p in ports}
        have = (_routes().get(str(server_id)) or {}).get("ports") or {}

        if len(have | new) > MAX_PORTS:
            return f"the detour of {name} already carries {len(have)} ports: this tunnel's ports are left to the DNS"

        skipped = _on(node, new)          # (outside the lock: the rules of a port are its own, and a server that answers slowly must not hold the other tunnels)
        gone = {x.rsplit(":", 1)[-1] for x in skipped}
        new = {p: v for p, v in new.items() if p not in gone}

        if new:
            with _LOCK:
                routes = _routes()
                r = dict(routes.get(str(server_id)) or {"server": name, "at": now, "ports": {}, "told": False})

                if r.get("far"):          # (1.69.375: the route was opened by a far standby; the server is cut now, so it is the detour of a cut server from here on - the owner is told as for any other)
                    r["far"], r["told"] = False, False

                r.update({"ports": dict(r.get("ports") or {}) | new, "parked_at": 0, "checked": now, "fail": "", "retry": 0, "hand": False})
                routes[str(server_id)] = r
                _save(routes)

        if not new:
            return f"no detour on {name}: {target.get('name')} does not answer it on the port(s) {', '.join(sorted(gone))}"

        return (f"the users that still arrive at {name} on port(s) {', '.join(str(int(p)) for p in sorted(new, key=int))} are carried on to {target.get('name')} inside Iran, at once (the detour) - "
                f"until {name} carries them itself again" + (f"; not for {', '.join(sorted(gone))}: {target.get('name')} does not answer there" if gone else ""))
    except (SSHError, RuntimeError, ValueError) as e:
        log.warning("detour: %s: %s", server_id, e)
        return f"the detour on the cut server could not be put ({str(e)[:140]}): its users come back with the DNS, as before"
    except Exception:
        log.exception("detour: put_for")
        return ""


def put_far(server_id: int, target: dict, pairs: dict, tunnel: str, hold: int) -> tuple[list[int], str]:
    """(1.69.375) Called by the far standby (services/farstandby.py) when a tunnel of `server_id` is down and its far standby `tunnel` on `target` (another Iran server) is up: the users' ports of the tunnel are
    carried on to the far standby's ports there (`pairs`: users' port -> port on the target). Unlike `put_for` the server need not be cut - its tunnel is - but it must answer the panel. A port a detour of the
    failover already carries is left to it. `hold`: the seconds the server's own tunnel must be up before the port goes back. Returns (the users' ports carried on now, why when there is none). Never raises."""
    try:
        if not enabled():
            return [], "the detour is switched off"

        ip = str((target or {}).get("ip") or "")

        with session() as db:
            x = db.get(Server, int(server_id))

            if x is None or x.role != "iran" or x.online is not True:
                return [], "its Iran server does not answer the panel"

            name, node = x.name, Node(x.host, x.ssh_user, x.ssh_port)

        if not pairs or not _RE_IP.match(ip) or not (target or {}).get("id"):
            return [], "the far standby has no address or no port to carry them on to"

        now = int(time.time())
        have = (_routes().get(str(server_id)) or {}).get("ports") or {}
        new = {str(int(p)): {"host": ip, "port": int(q), "to_id": int(target["id"]), "to": str(target.get("name") or ""), "tunnel": str(tunnel), "at": now, "far": True, "hold": int(hold)}
               for p, q in pairs.items() if str(int(p)) not in have or have[str(int(p))].get("far")}

        if not new:
            return [], "a detour of the failover carries its ports already"

        if len(have | new) > MAX_PORTS:
            return [], f"the detour of {name} already carries {len(have)} ports"

        skipped = _on(node, new)
        gone = {s.rsplit(":", 1)[-1] for s in skipped}
        new = {p: v for p, v in new.items() if str(v["port"]) not in gone}

        if not new:
            return [], f"{target.get('name')} does not answer {name} on the port(s) of the far standby"

        with _LOCK:
            routes = _routes()
            r = dict(routes.get(str(server_id)) or {"server": name, "at": now, "ports": {}, "told": True, "far": True})          # (a route the far standby opens: the far standby tells the owner itself)
            r.update({"ports": dict(r.get("ports") or {}) | new, "parked_at": 0, "checked": now, "fail": "", "retry": 0, "hand": False})
            routes[str(server_id)] = r
            _save(routes)

        return sorted(int(p) for p in new), ""
    except (SSHError, RuntimeError, ValueError) as e:
        log.warning("detour: far standby on %s: %s", server_id, e)
        return [], str(e)[:160]
    except Exception:
        log.exception("detour: put_far")
        return [], "the rules could not be put"


def far_all() -> dict[tuple[int, str], list[int]]:
    """(1.69.375) (Iran server id, far standby) -> the users' ports of that server that are carried on to that far standby right now. One read of the routes."""
    out: dict[tuple[int, str], list[int]] = {}

    for sid, r in _routes().items():
        for p, v in (r.get("ports") or {}).items():
            if v.get("far") and v.get("tunnel"):
                out.setdefault((int(sid), str(v["tunnel"])), []).append(int(p))

    return {k: sorted(v) for k, v in out.items()}


def end_far(server_id: int, tunnel: str) -> list[int]:
    """(1.69.375) Let the users' ports of this server that lead to the far standby `tunnel` go now, the careful way (new connections stay on the server; the ones that are open keep running). Returns the
    ports. Raises what the server raises: the caller keeps the far standby then."""
    with _LOCK:
        routes = _routes()
        r = routes.get(str(server_id)) or {}
        ports = sorted(int(p) for p, v in (r.get("ports") or {}).items() if v.get("far") and v.get("tunnel") == tunnel)

        if not ports:
            return []

        with session() as db:
            x = db.get(Server, int(server_id))

            if x is None:
                raise ValueError("server not found")

            node = Node(x.host, x.ssh_user, x.ssh_port)

        _off(node, ports, park=True)
        left = {p: v for p, v in (r.get("ports") or {}).items() if int(p) not in ports}
        routes[str(server_id)] = {**r, "ports": left, **({} if left else {"parked_at": int(time.time())})}
        _save(routes)

    return ports


# ------------------------------------------------------------------ the job
def _one(sid: str, r: dict, x: dict | None, own: dict, there: set, on: bool, now: int) -> dict | None:
    """One server's detour: the ports that go back, the telling, the look, the cleaning. Returns the route (None = nothing of it is left)."""
    r = dict(r)
    ports = dict(r.get("ports") or {})
    name = r.get("server") or sid

    if x is None:          # (the server was deleted or switched off by the owner: there is nobody to ask)
        return None

    if x["online"] is False or now < int(r.get("retry") or 0):
        return r

    node = Node(x["host"], x["ssh_user"], x["ssh_port"])
    r["on_since"] = (int(r.get("on_since") or 0) or now) if x["on"] else 0          # (as THIS job saw it: the state of a tunnel on a server that could not be asked may still say "up" from before the cut)
    steady = bool(x["on"]) and now - r["on_since"] >= UP_HOLD

    try:
        parks = [(p, "the detour was switched off") for p in sorted(int(p) for p in ports)] if not on else decide(ports, steady, own, there, now)

        if parks:
            _off(node, [p for p, _why in parks], park=True)

            for p, _why in parks:
                ports.pop(str(p), None)

            r["ports"] = ports
            whys = sorted({w for _p, w in parks})

            if not ports:
                r["parked_at"] = now

                if r.get("told") and not r.get("far"):          # (a route of the far standbys alone: the far standby says it is over)
                    _tell("ok", f"Detour: {name} no longer sends its users on through another Iran server ({'; '.join(whys)}). The connections that are open keep running until they end.", name)

        if ports and not r.get("told") and now - int(r.get("at") or now) >= TELL_AFTER:
            to = sorted({str(v.get("to") or v.get("host")) for v in ports.values()})
            _tell("warn", f"Detour: {name} is cut from abroad but Iran still reaches it - the users that still arrive at it ({len(ports)} port(s)) are carried on inside Iran to the temporary tunnel(s) on "
                          f"{', '.join(to)}, so they do not wait for the DNS. It ends by itself when {name} carries them again.", name)
            r["told"] = True

        if ports and now - int(r.get("checked") or 0) >= RECHECK:
            r["checked"] = now
            m = _RE_LOOK.search(run_script(node, "detour_look", timeout=20))

            if m and (int(m.group(1)) < len(ports) or int(m.group(2)) < 1) and (not x["on"] or any(v.get("far") for v in ports.values())):          # (a reboot took the rules away and the server is still cut - or its tunnel still is: the ports of a far standby)
                _on(node, ports)

        if not ports and now - int(r.get("parked_at") or now) >= CLEAN_AFTER:
            _off(node, [], park=False)
            return None

        r["fail"] = ""
    except (SSHError, RuntimeError, ValueError) as e:
        why = str(e)[:160]

        if why != r.get("fail"):
            with session() as db:
                emit(db, "warn", "servers", f"Detour: the rules on {name} could not be changed ({why}); asked again in two minutes.", name)

        r.update({"fail": why, "retry": now + BACKOFF})

    if not ports and not r.get("parked_at"):
        r["parked_at"] = now

    return r


def run() -> None:
    """The job (every 30 s): every server that has a detour - the ports that go back to it, the ports that lead nowhere any more, the rules a reboot took away, the chains that are no longer needed."""
    if jobs.stopping():
        return

    routes = _routes()

    if not routes:
        return

    from . import failover

    on, now = enabled(), int(time.time())

    with session() as db:
        srv = {str(s.id): {"host": s.host, "ssh_user": s.ssh_user, "ssh_port": s.ssh_port, "online": s.online, "on": s.online is True and not failover.is_cut(s) and not failover.is_netcut(s)}
               for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True)))}
        own: dict[str, dict] = {}
        there: set = set()

        for t in db.scalars(select(Tunnel)):
            for p in t.forwarded_ports or []:
                if str(p).isdigit():
                    there.add((int(t.iran_server_id or 0), int(p)))

                    if t.enabled and (str(t.iran_server_id) in routes):
                        cur = own.setdefault(str(t.iran_server_id), {}).get(int(p))

                        if cur is None or t.state == "up":
                            own[str(t.iran_server_id)][int(p)] = (str(t.state), int(t.state_since or 0))

    out = {}

    for sid, r in routes.items():          # (the servers are asked outside the lock: one that answers slowly must not hold a failover that wants to write a port down)
        try:
            out[sid] = _one(sid, r, srv.get(sid), own.get(sid) or {}, there, on, now)
        except Exception:
            log.exception("detour: %s", sid)
            out[sid] = r

    with _LOCK:
        cur = _routes()
        _save(merge(routes, out, cur))


# ------------------------------------------------------------------ what the API shows and takes
def state() -> dict:
    routes = _routes()
    rows = [{"server_id": int(sid), "server": r.get("server") or sid, "since": int(r.get("at") or 0), "parked_at": int(r.get("parked_at") or 0), "fail": r.get("fail") or "",
             "ports": [{"port": int(p), "to": v.get("to") or v.get("host"), "to_id": v.get("to_id"), "host": v.get("host"), "to_port": v.get("port"), "tunnel": v.get("tunnel")} for p, v in sorted((r.get("ports") or {}).items(), key=lambda kv: int(kv[0]))]}
            for sid, r in sorted(routes.items(), key=lambda kv: int(kv[0]))]
    return {"on": enabled(), "routes": rows}


def take_off(server_id: int) -> dict:
    """By hand: let every detoured port of a server go now (the careful way: the open connections keep running). ValueError when the server has no detour."""
    with _LOCK:
        routes = _routes()
        r = routes.get(str(server_id))

        if not r:
            raise ValueError("this server has no detour")

        with session() as db:
            x = db.get(Server, int(server_id))

            if x is None:
                raise ValueError("server not found")

            node, name = Node(x.host, x.ssh_user, x.ssh_port), x.name

        ports = sorted(int(p) for p in (r.get("ports") or {}))

        if ports:
            _off(node, ports, park=True)

        routes[str(server_id)] = {**r, "ports": {}, "parked_at": int(time.time()), "fail": "", "retry": 0, "hand": True}
        _save(routes)

    with session() as db:
        emit(db, "info", "servers", f"Detour: {name} no longer sends its users on through another Iran server (taken off by hand).", name)

    return state()
