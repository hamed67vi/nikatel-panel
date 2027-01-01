"""Tunnel health, read-only.

A tunnel is UP when: the service units on both servers are active, the GRE interface (if the
type has one) is up on the Iran side, and the Iran side can ping the foreign end over it.
DEGRADED: everything runs but the ping is lossy or a forwarded port does not listen.
DOWN: a unit is not active, the interface is missing, or the peer does not answer.

Unit names follow the conventions of the servers (see docs/tunnels.md):
    backhaul : backhaul-iran-<transport>-<port>  /  backhaul-kharej-<transport>-<port>, plus nikatel-gre-<name> on both
    backpack : backpack-<name>  /  backpack-<name>-kharej
    paqet    : paqet-<name> on both
    chisel   : chisel-<name>  /  chisel-<name>-kharej
    xtun     : xtun-<name>  /  xtun-<name>-kharej   (Xray xhttps)
"""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from sqlalchemy import delete, select
from sqlalchemy.orm.exc import DetachedInstanceError

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server, Tunnel, TunnelCheck, is_standby
from ..ssh import Node, SSHError, run_script
from . import folders, linkmodels
from .events import emit

log = get_logger("tunnels")

KEEP_CHECKS_SECONDS = 14 * 86400
GRACE_SECONDS = 180          # a tunnel younger than this is "starting", not "down"
DEGRADED_LOSS = 15.0         # % loss over the GRE link (20 pings) that counts as degraded; the Iran-abroad
                             # paths lose 3-10 % of packets on a normal day, that is not an event
CONFIRM_CHECKS = 2           # up <-> degraded flips need this many consecutive checks that agree
FLAP_WINDOW = 10             # the last checks looked at for flapping
FLAP_BAD = 3                 # this many failed checks in the window: the link flaps - the tunnel is degraded even when this check passed


@dataclass
class Plan:
    iran_units: list[str]
    foreign_units: list[str]
    iface: str = ""
    iran_peer: str = ""       # the foreign end's overlay IP, pinged from Iran
    ports: list[int] = field(default_factory=list)
    ping_iface: str = ""      # a tunnel with no GRE link is still measured (latency, loss, traffic): over its own L3 link when it has one (BackPack Direct) ...
    ping: str = ""            # ... else by ping to the foreign server's address; only measured and shown: the state of the tunnel is never judged by it (see `judge`)
    targets: list[int] = field(default_factory=list)      # the ports the FOREIGN server must have a listener on (where the forwarded ports are delivered): only asked, never part of the state - see `no_service`


def link_of(t: Tunnel) -> tuple[str, str]:
    """(GRE interface, address to ping from the Iran side) of a tunnel. A tunnel found on the servers keeps the interface
    it already had (none when its foreign end has no such link; then the foreign server's own address is pinged, for the latency only)."""
    rec = t.record or {}

    if rec.get("legacy_gre"):
        iface = str(rec.get("legacy_iface") or "")
        peer = t.foreign_tunnel_ip if iface else (t.foreign.host if t.foreign else "")
        return iface, peer if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", peer or "") else ""

    return sname(t), t.foreign_tunnel_ip or ""


def sname(t: Tunnel) -> str:
    """The name the tunnel carries ON THE SERVERS (GRE interface, unit and file names). It is the name it was built with: renaming a tunnel in the panel changes what the operator sees, never what is on the servers."""
    return str((t.record or {}).get("slug") or t.name)


MOVE_YOUNG = 1800          # the new tunnel of a move (<name>-mv / -mw) is the MOVE's business for this long after it was made


def in_move(name: str, now: int | None = None) -> bool:
    """Is this the NEW tunnel of a move that is still running (its name ends in -mv / -mw and it is younger than MOVE_YOUNG)? The move builds it, checks that it carries data, and renames or removes it;
    a repair of it worked on a tunnel that was gone a minute later (38 smart repairs in two weeks of a live panel ended "tunnel not found", one of them swapping the type under the move's feet).
    An old one (a move that died) is repaired like any tunnel."""
    if not str(name).endswith(("-mv", "-mw")):
        return False

    with session() as db:
        made = db.scalar(select(Tunnel.created_at).where(Tunnel.name == name))

    return made is not None and int(now or time.time()) - int(made or 0) < MOVE_YOUNG


def _off_words(role: str, s: Server | None) -> str:
    """The sentence for one server of a pair that cannot carry the tunnel now: it is off (or does not answer), or (1.69.292, an Iran server) it is on but its own network is cut off - it reaches neither the internet nor the foreign
    servers, so nothing built on it can work. "" when it is fine."""
    if s is None or not s.enabled:
        return ""

    if s.online is False:
        return f"{role} server {s.name} is off or does not answer"

    if role == "Iran" and s.online is True:
        from . import netwatch

        if netwatch.is_netcut((s.extra or {}).get("net"), time.time()):
            return f"Iran server {s.name} is on, but its own network is cut off (it reaches neither the internet nor the foreign servers)"

    return ""


def servers_off(t: Tunnel) -> list[str]:
    """Plain sentences for the servers of this tunnel that are off (or do not answer), or an Iran server that is on but cut off in itself. While one is, nothing is done to the tunnel by itself: there is nothing to repair until the server is back."""
    return [w for role, s in (("Iran", t.iran), ("Foreign", t.foreign)) if (w := _off_words(role, s))]


def servers_off_of(iran_id: int, foreign_id: int) -> list[str]:
    """`servers_off` for a pair given by id, read from the database NOW: a repair that began while both servers answered must notice the moment one of them stops (the pulse needs ~8 s), and the tunnel it works on
    may not have a row any more (it is removed while the repair builds it again)."""
    with session() as db:
        return [w for role, sid in (("Iran", iran_id), ("Foreign", foreign_id)) if (w := _off_words(role, db.get(Server, sid)))]


_IPV4 = re.compile(r"\d{1,3}(\.\d{1,3}){3}")


def ping_target(t: Tunnel) -> tuple[str, str]:
    """(interface, address) a tunnel WITHOUT a GRE link is measured over (latency, packet loss, traffic): its own L3 link when it has one (BackPack Direct: the interface bp<N> and the
    other end's inner address), else the foreign server's address (a ping between the two servers). ('', '') when there is nothing to ping. Real tests, 2026-10-16: a BackPack tunnel showed no loss at all,
    because only the GRE tunnels were measured."""
    rec = t.record or {}

    if str(t.transport or "").startswith("l3:") and rec.get("inner_net") and t.foreign_tunnel_ip and _IPV4.fullmatch(str(t.foreign_tunnel_ip)):
        return f"bp{int(rec['inner_net'])}", str(t.foreign_tunnel_ip)

    try:
        host = str(t.foreign.host) if t.foreign is not None else ""
    except (AttributeError, DetachedInstanceError):       # (a tunnel that is not in the database, or whose session is closed: no relation to read)
        host = ""

    return "", host if _IPV4.fullmatch(host) else ""


def plan_for(t: Tunnel) -> Plan:
    plan = _plan_for(t)
    plan.targets = foreign_targets(t)
    return plan


def foreign_targets(t: Tunnel) -> list[int]:
    """The ports on the FOREIGN server that the forwarded ports are delivered to ("8079:8075,443" -> 8075, 443), from the port map the panel wrote when it built the tunnel or changed its ports. Nothing for a tunnel found on
    the servers (no map the panel can trust), for a standby or a strand (they follow their tunnel) and for a map it cannot read: where it does not know, it does not judge."""
    mapping = str((t.record or {}).get("port_mapping") or "")

    if not mapping or is_standby(t):
        return []

    out: list[int] = []

    for item in mapping.split(","):
        m = re.fullmatch(r"\s*(\d{1,5})(?:[:=](\d{1,5}))?\s*", item)

        if m is None:
            return []

        p = int(m.group(2) or m.group(1))

        if not 1 <= p <= 65535:
            return []

        if p not in out:
            out.append(p)

    return out[:60]


def _plan_for(t: Tunnel) -> Plan:
    name, typ, tr, port = sname(t), t.type.lower(), (t.transport or "tcpmux").lower(), int(t.port or 0)
    ports = [int(p) for p in (t.forwarded_ports or []) if str(p).isdigit()]

    if typ == "backhaul" and (t.record or {}).get("legacy_gre"):   # found on the servers: its GRE link is not run by a nikatel-gre unit, so only backhaul, the data path and (when it has one) the link are judged
        iface, peer = link_of(t)
        return Plan([f"backhaul-iran-{tr}-{port}.service"], [f"backhaul-kharej-{tr}-{port}.service"], iface=iface, iran_peer=peer, ports=ports)

    if typ == "backhaul":
        carrier = [f"nikatel-carrier-{name}.service"] if (t.record or {}).get("link") in linkmodels.CARRIER_LINKS else []          # (a link inside a Chisel carrier: the carrier is a unit of both ends, judged like the link unit)
        return Plan([f"backhaul-iran-{tr}-{port}.service", f"nikatel-gre-{name}.service", *carrier],
                    [f"backhaul-kharej-{tr}-{port}.service", f"nikatel-gre-{name}.service", *carrier],
                    iface=name, iran_peer=t.foreign_tunnel_ip or "", ports=ports)

    if typ == "gre":
        return Plan([f"nikatel-gre-{name}.service"], [f"nikatel-gre-{name}.service"], iface=name,
                    iran_peer=t.foreign_tunnel_ip or "", ports=ports)

    p_iface, p_addr = ping_target(t)

    if typ == "paqet":
        return Plan([f"paqet-{name}.service"], [f"paqet-{name}.service"], ports=ports, ping_iface=p_iface, ping=p_addr)

    if typ == "chisel":
        return Plan([f"chisel-{name}.service"], [f"chisel-{name}-kharej.service"], ports=ports, ping_iface=p_iface, ping=p_addr)

    if typ == "xtun":
        return Plan([f"xtun-{name}.service"], [f"xtun-{name}-kharej.service"], ports=ports, ping_iface=p_iface, ping=p_addr)

    return Plan([f"backpack-{name}.service"], [f"backpack-{name}-kharej.service"], ports=ports, ping_iface=p_iface, ping=p_addr)


@dataclass
class Side:
    units: dict[str, str] = field(default_factory=dict)
    iface_state: str = ""
    rx_bytes: int | None = None
    tx_bytes: int | None = None
    rtt_ms: float | None = None
    loss_pct: float | None = None
    listen: dict[int, bool] = field(default_factory=dict)
    target_listen: dict[int, bool] = field(default_factory=dict)      # the foreign side: does anything listen on the port the tunnel delivers to (only the ports that were asked and answered)
    data_port: int = 0          # the forwarded port that was asked for one HTTP answer
    data_code: str = ""          # its answer: an HTTP code, "000" = nothing came back, "" = not asked
    data_ms: float | None = None  # how long that answer took (the latency of the users' path when the ping over the link is blocked)
    now: int = 0
    error: str = ""
    wg_age: int | None = None    # a WireGuard link: seconds since the last handshake (-1 = none yet), None = not a WireGuard link / not asked
    tcpi: tuple | None = None    # (1.69.256) the TCP connections to the peer, read from `ss -ti`: (connections, segments sent again, segments sent, mean rtt ms, max rtt ms); None = none open, or not asked


def parse_side(out: str) -> Side:
    s = Side()

    for line in str(out).splitlines():
        p = line.split()

        if not p:
            continue

        if p[0] == "UNIT" and len(p) >= 3:
            s.units[p[1]] = p[2]
        elif p[0] == "IFACE" and len(p) >= 2:
            s.iface_state = p[2] if len(p) >= 3 and p[2].isalpha() else ""
            nums = [x for x in p[2:] if x.isdigit()]

            if len(nums) >= 2:
                s.rx_bytes, s.tx_bytes = int(nums[0]), int(nums[1])
        elif p[0] == "WGHS" and len(p) >= 2:
            s.wg_age = -1 if p[1] == "never" else int(p[1]) if p[1].isdigit() else None
        elif p[0] == "PEER" and len(p) >= 2:
            # "PEER <ip> [<avg rtt>] [<loss %>]" - the rtt is missing when every ping was lost
            rest = p[2:]

            if len(rest) >= 2:
                s.rtt_ms = float(rest[0])
                s.loss_pct = float(rest[1])
            elif len(rest) == 1 and rest[0].isdigit():
                s.loss_pct = float(rest[0])
            else:
                s.loss_pct = 100.0
        elif p[0] == "LISTEN" and len(p) >= 3:
            s.listen[int(p[1])] = p[2] != "0"
        elif p[0] == "TLISTEN" and len(p) >= 3 and p[1].isdigit():
            s.target_listen[int(p[1])] = p[2] != "0"
        elif p[0] == "DATA" and len(p) >= 3:
            s.data_port, s.data_code = int(p[1]), ("000" if set(p[2]) == {"0"} else p[2])      # curl prints 000 itself when it fails: "000000" and "0" mean the same

            if len(p) >= 4 and s.data_code != "000":
                try:
                    s.data_ms = round(float(p[3]) * 1000, 1)
                except ValueError:
                    s.data_ms = None
        elif p[0] == "TCPI" and len(p) >= 6:
            try:
                s.tcpi = (int(p[1]), int(p[2]), int(p[3]), float(p[4]), float(p[5]))
            except ValueError:
                s.tcpi = None
        elif p[0] == "NOW" and len(p) >= 2:
            s.now = int(p[1])

    return s


TCPI_MIN_SEGS = 200          # fewer segments than this between two checks say nothing about a ratio
RETR_WARN = 2.0              # % of the segments that were sent AGAIN: one or two in a hundred is already a lot for TCP - the path loses packets
TCPI_FRESH = 900             # a reading older than this is not told


def tcp_read(prev: dict | None, cur: tuple | None, now: int) -> dict | None:
    """Pure: the reading of the TCP connections to the peer for the detail of a check - (1.69.256, no traffic: `ss -ti` only reads what the kernel counts). `pct` = the share of the segments that were sent again BETWEEN the previous check and
    this one, when the counters only grew (the same connections, enough segments, the checks close together); None otherwise - a connection that was made again starts its counters at zero, and a ratio over nothing is no ratio."""
    if not cur or cur[0] <= 0:
        return None

    n, retr, segs, rtt, rtt_max = cur
    out = {"n": n, "retr": retr, "segs": segs, "rtt": rtt, "rtt_max": rtt_max, "at": now, "pct": None}
    p = prev or {}

    if p.get("at") and 0 < now - int(p["at"]) <= MAX_RATE_GAP and retr >= int(p.get("retr") or 0) and segs >= int(p.get("segs") or 0) and segs - int(p.get("segs") or 0) >= TCPI_MIN_SEGS:
        out["pct"] = round((retr - int(p.get("retr") or 0)) * 100.0 / (segs - int(p["segs"])), 2)

    return out


def tcp_finding(tcpi: dict | None, now: int) -> dict | None:
    """Pure: the line of the Doctor's findings about the TCP connections of a tunnel, or None (no reading, or an old one). Segments sent again are the proof of a path that LOSES packets (a queue that is too long shows as a long rtt instead)."""
    if not tcpi or not tcpi.get("n") or now - int(tcpi.get("at") or 0) > TCPI_FRESH:
        return None

    pct, since = tcpi.get("pct"), "in the last minute"

    if pct is None and tcpi.get("segs"):
        pct, since = round(int(tcpi.get("retr") or 0) * 100.0 / int(tcpi["segs"]), 2), "since these connections opened"

    if pct is None:
        return None

    many = int(tcpi["n"])
    word = f"{many} TCP connection{'s' if many != 1 else ''} to the peer, RTT {float(tcpi.get('rtt') or 0):.0f} ms (at most {float(tcpi.get('rtt_max') or 0):.0f})"
    bad = pct >= RETR_WARN
    return {"ok": not bad, "text": f"{word}: {pct:g} % of the segments were sent again {since}" + (" - the path loses packets" if bad else "")}


STALE_HANDSHAKE = 300         # a WireGuard link renews its handshake about every two minutes while it is used (and the keepalive every 25 s keeps it used): older than this, there is no session


def wg_note(side: Side) -> str:
    """Pure: the words about the handshake of a WireGuard link that has none or an old one ("" when it is fresh or the link is not WireGuard)."""
    if side.wg_age is None:
        return ""

    if side.wg_age < 0:
        return "; WireGuard has not shaken hands with the other end yet"

    return f"; the last WireGuard handshake was {side.wg_age} s ago (the other end has not answered for that long)" if side.wg_age > STALE_HANDSHAKE else ""


DATA_DOWN_AFTER = 4          # this many failed data probes in a row: the tunnel is down, not just degraded (a minute in the fast lane, which looks at such a tunnel every ~8 s; it was four minutes in the minute cycle)


OFF_ERROR = "the server is off or does not answer"          # what a side says when the pulse already knows its server is off (the pulse needs two misses in a row: ~6 s)


def hard_fault(plan: Plan, iran: Side, foreign: Side) -> str:
    """Pure: the sentence when a unit of either end is not active or the GRE card is not up - a fault that needs no ping, no request through the forwarded port and no look from another server
    to be called down - else "". (Both sides must have answered: the caller has checked `error`.)"""
    for label, side, units in (("Iran", iran, plan.iran_units), ("foreign", foreign, plan.foreign_units)):
        for u in units:
            st = side.units.get(u, "unknown")

            if st != "active":
                return f"{label}: {u} is {st}"

    if plan.iface and iran.iface_state not in ("UP", "UNKNOWN"):
        return f"the GRE interface {plan.iface} is {iran.iface_state or 'missing'} on the Iran server"

    return ""


def own_link(plan: Plan, iran: Side, prev: dict, pinged: bool = False) -> tuple[bool, int]:
    """Pure: (has the other end of the tunnel's OWN inner link proved that it answers, how many looks in a row it has been silent) for a tunnel that is pinged over a link of its own (BackPack Direct: the
    card bp<N>). The owner, 2027-01-01: "the Doctor must solve Azerbaijan, why has he not?" - its link had died, every ping over it was lost for two hours, its users were carried by the far standby, and the
    tunnel stood in the list as "up": the port behind it does not speak HTTP, so there was never an answer whose absence could be noticed, and the pings were only a number. A ping that crosses the inside of
    the tunnel meets no provider that could drop it, so silence there is the tunnel's own.
    The proof: a ping that was answered once (`pinged`: in the stored checks of this build; `link_seen` of the last look), or a card that has sent and never received one byte. `prev`: the detail of the last look."""
    if not plan.ping_iface:
        return False, 0

    silent = iran.loss_pct is not None and iran.loss_pct >= 100
    seen = bool(prev.get("link_seen")) or pinged or iran.rtt_ms is not None or (silent and iran.rx_bytes == 0 and bool(iran.tx_bytes))
    return seen, int(prev.get("link_fails") or 0) + 1 if silent else 0


def pinged_before(db, tunnel_id: int, created_at: int) -> bool:
    """Did a stored check of this build of the tunnel ever have a ping that was answered?"""
    return db.scalar(select(TunnelCheck.id).where(TunnelCheck.tunnel_id == tunnel_id, TunnelCheck.ts >= int(created_at or 0), TunnelCheck.rtt_ms.is_not(None)).limit(1)) is not None


def judge(plan: Plan, iran: Side, foreign: Side, data_seen: bool = False, data_fails: int = 0,
          ext: tuple | None = None, ext_seen: bool = False, ext_fails: int = 0, stalled: str = "", link_seen: bool = False, link_fails: int = 0) -> tuple[str, str]:
    """(state, reason). Pure, so the rules are testable. `data_seen`: this tunnel has answered an HTTP request before (so silence now
    is a fault, not a port that speaks another protocol); `data_fails`: consecutive probes without an answer, this one included.
    `ext`: (http code, ms, vantage name) of the same request made from ANOTHER Iran server - the path the users take; `ext_seen` /
    `ext_fails` like data_seen / data_fails for it. `stalled`: the sentence of a CONFIRMED stall (the last tests of the bandwidth carried no data, services/bandwidth.py): a tunnel that answers every
    check and moves nothing under load is degraded, not up. `link_seen` / `link_fails`: see `own_link`."""
    off = [w for w, side in (("Iran", iran), ("foreign", foreign)) if side.error == OFF_ERROR]

    if off:          # a server that is OFF carries nothing: its tunnel is down at once (it was "unknown", which must repeat twice before it replaces "up" - the tunnel stayed "connected" while Telegram said the server was down)
        return "down", f"the {' and '.join(off)} server is off or does not answer"

    if iran.error and foreign.error:
        return "unknown", f"both servers do not answer ({iran.error})"

    if iran.error:
        return "unknown", f"the Iran server does not answer ({iran.error})"

    if foreign.error:
        return "unknown", f"the foreign server does not answer ({foreign.error})"

    hard = hard_fault(plan, iran, foreign)

    if hard:
        return "down", hard

    # the users' path decides: an HTTP answer through the forwarded port - from another Iran server, or at least on the server itself -
    # proves the tunnel carries data, whatever a ping over the link says (some routes drop ICMP inside GRE while TCP passes)
    local_ok = iran.data_code not in ("", "000")
    ext_code = ext[0] if ext else None
    ext_ok = ext_code is not None and ext_code != "000"
    ext_silent = ext_seen and ext_code == "000"
    linked = bool(plan.iface and plan.iran_peer)
    lossy = linked and iran.loss_pct is not None and DEGRADED_LOSS <= iran.loss_pct < 100
    silent = linked and (iran.loss_pct is None or iran.loss_pct >= 100)

    if ext_ok or (local_ok and not ext_silent):
        if lossy:
            return "degraded", f"{iran.loss_pct:.0f}% loss on the GRE link{wg_note(iran)}"

        return ("degraded", stalled) if stalled else ("up", "")

    if ext_silent and local_ok:
        why = f"port {iran.data_port} answers on the server but not from {ext[2] if ext and len(ext) > 2 and ext[2] else 'another Iran server'}: blocked in front of the server"
        return ("down" if ext_fails >= DATA_DOWN_AFTER else "degraded"), why

    if silent:
        return "down", "no answer from the foreign end over the GRE link" + wg_note(iran)

    if lossy:
        return "degraded", f"{iran.loss_pct:.0f}% loss on the GRE link{wg_note(iran)}"

    if link_seen and link_fails:          # (1.69.441: the tunnel's own inner link is silent and no answer came over the users' path either)
        return ("down" if link_fails >= DATA_DOWN_AFTER else "degraded"), "the other end of the tunnel answers no ping inside it: no data comes back through the tunnel"

    closed = [p for p, ok in iran.listen.items() if not ok]

    if closed:
        return "degraded", "port " + ", ".join(str(p) for p in closed) + " is not listening on the Iran server"

    if data_seen and iran.data_code == "000":   # everything is running and the port listens, yet nothing comes back through the tunnel
        why = f"port {iran.data_port} accepts connections but no data comes back through the tunnel"
        return ("down" if data_fails >= DATA_DOWN_AFTER else "degraded"), why

    return ("degraded", stalled) if stalled else ("up", "")


def ping_verdict(loss_pct: float | None, data_code: str, ext: tuple | None) -> tuple[float | None, bool]:
    """Pure: (the packet loss to keep and show, ping_blocked). The pings only MEASURE the link; the users' path - an HTTP answer through the forwarded port, on the server or from another Iran
    server - is the proof that data passes. Every ping lost while that proof is there means the provider drops ICMP: that is not "100 % of the data is lost" (real case, 2026-10-16: a tunnel that
    carried its users for days stood in the Tunnel Doctor as losing all of its data). Without the proof, or with some of the pings answered, the measured number stays as it is."""
    if loss_pct is None:
        return None, False

    path_ok = data_code not in ("", "000") or (ext is not None and ext[0] != "000")

    if loss_pct >= 100 and path_ok:
        return None, True

    return loss_pct, False


NO_SERVICE_AFTER = 3          # looks in a row that found no listener behind the tunnel, ...
NO_SERVICE_FOR = 90           # ... over at least this many seconds (an Xray that restarts is back in a few seconds; the fast lane looks every ~8 s), before a tunnel is called "connected, no service"


def no_service(prev: dict, targets: list[int], answer: dict[int, bool], now: int) -> dict:
    """Pure: what the look at the foreign server's listeners says about a tunnel that is UP but may lead nowhere (the owner, 2026-10-25: a new tunnel to port 8079 was "connected" while nothing listened on 8079 on the
    foreign server, and its users got 502). `prev`: the last answer of this function (kept in the tunnel's detail); `targets`: the ports it must deliver to; `answer`: {port: something listens} for the ports that were asked
    AND answered this time. The tunnel's state is never changed by it - the tunnel itself is fine. Returns {} when every asked port has a listener, `prev` unchanged when nothing was asked (a quick look, a server that did not
    answer), else {"ports": [no listener], "all": none of the targets has one, "fails": looks in a row, "first": when it began, "confirmed": NO_SERVICE_AFTER looks over NO_SERVICE_FOR seconds, "told": the event was sent}."""
    asked = [p for p in targets if p in answer]

    if not asked:
        return dict(prev)

    missing = [p for p in asked if not answer[p]]

    if not missing:
        return {}

    fails = int(prev.get("fails", 0)) + 1
    first = int(prev.get("first") or now)
    out = {"ports": missing, "all": len(missing) == len(targets), "fails": fails, "first": first, "confirmed": fails >= NO_SERVICE_AFTER and now - first >= NO_SERVICE_FOR}

    if prev.get("told"):
        out["told"] = True

    return out


TCP_REVERSE = frozenset({"bp:tcpmux", "bp:tcp", "bp:stealth", "bp:wss", "bp:wssmux", "bp:ws", "bp:wsmux", "chisel", "chisel:tls"})      # the control port is a TCP port on the IRAN server and the FOREIGN server dials it
TCP_FORWARD = frozenset({"chisel:fwd", "chisel:fwdtls", "xr:xhttps"})                                                                              # the control port is a TCP port on the FOREIGN server and the IRAN server dials it


def tcp_target(kind: str, port: int, iran_host: str, foreign_host: str) -> tuple[str, str, int] | None:
    """Pure: where a tunnel whose ICMP is dropped is "pinged" by TCP handshakes: (the side that makes them, the host it connects to, the port) - the control port of the tunnel, from the server that dials it
    (the foreign server for the reverse kinds, the Iran server for the forward Chisel kinds). None for the kinds whose control port is not a TCP listener (UDP, KCP, QUIC, raw packets) and for a tunnel without a port."""
    if not 1 <= int(port or 0) <= 65535:
        return None

    if kind in TCP_REVERSE and iran_host:
        return "foreign", iran_host, int(port)

    if kind in TCP_FORWARD and foreign_host:
        return "iran", foreign_host, int(port)

    return None


def parse_tping(out: str) -> tuple[float | None, float | None]:
    """Pure: the answer of the `tcp_ping` script ("TPING host:port <sent> <answered> <average ms>") -> (average ms of the handshakes that answered, % of them that did not); (None, None) when the answer is not there."""
    for line in str(out).splitlines():
        p = line.split()

        if len(p) >= 5 and p[0] == "TPING" and p[2].isdigit() and p[3].isdigit() and int(p[2]) > 0:
            sent, ok = int(p[2]), int(p[3])

            try:
                avg = float(p[4])
            except ValueError:
                avg = 0.0

            return (round(avg, 1) if ok else None), round(100.0 - ok * 100.0 / sent, 1)

    return None, None


def tcp_ping(node: Node, host: str, port: int) -> tuple[float | None, float | None]:
    """(% lost, average ms) of ten TCP handshakes from `node` to host:port (about two seconds); (None, None) when it could not be done."""
    try:
        rtt, loss = parse_tping(run_script(node, "tcp_ping", {"HOST": host, "PORT": str(port)}, timeout=20))
    except (SSHError, ValueError) as e:
        log.debug("tcp ping to %s:%s failed: %s", host, port, str(e)[:100])
        return None, None

    return loss, rtt


def settle(old_state: str, judged: str, streak: dict | None) -> tuple[str, dict]:
    """Flapping control: between up and degraded, and into unknown (an ssh hiccup), the judged state
    must repeat CONFIRM_CHECKS times before it replaces the stored one. down applies at once (a
    stopped unit is not noise), and so does the first state of a new tunnel. Pure, so the rule is testable."""
    streak = dict(streak or {})

    if streak.get("state") == judged:
        streak["n"] = int(streak.get("n", 0)) + 1
    else:
        streak = {"state": judged, "n": 1}

    if judged == old_state:
        return old_state, streak

    soft = {"up", "degraded", "unknown"}

    if old_state in soft and judged in soft and judged != "down" and streak["n"] < CONFIRM_CHECKS and old_state != "unknown":
        return old_state, streak

    return judged, streak


def flap(raw: str, recent_ok: list[bool]) -> tuple[str, str]:
    """Pure: a check that passed on a link that failed FLAP_BAD of the last FLAP_WINDOW checks is 'degraded', not 'up'. Users of a
    link that answers only now and then see cuts, and the row must not turn green between two failures."""
    window = (list(recent_ok) + [raw == "up"])[-FLAP_WINDOW:]
    fails = sum(1 for ok in window if not ok)

    if raw == "up" and fails >= FLAP_BAD and not all(window[-3:]):      # three clean checks in a row: whatever happened before is over, the users see no cuts
        switches = sum(1 for i in range(1, len(window)) if window[i] != window[i - 1])

        if switches >= 3:        # on and off again and again
            return "degraded", f"the link flaps: {fails} of the last {len(window)} checks failed, users see cuts"

    # a stretch of loss that is over (this check is clean, the link is not switching on and off) is history, not a fault: the tunnel is up again

    return raw, ""


EXT_FRESH = 240              # seconds an answer from the other Iran server is used for; older ones are ignored
_EXT: dict = {"at": 0, "res": {}, "from": [], "one": {}}      # one: single answers asked right after a repair, (host, port) -> (ts, code, ms, vantage)


def ext_for(key: tuple, now: float, cycle_at: float, cycle: dict, one: dict) -> tuple | None:
    """Pure: the external answer a check uses for one tunnel - the single probe made right after a repair when it is newer than the
    cycle's answer (which may be from before the repair and would call a healed tunnel still down), else the cycle's; None when stale."""
    a = cycle.get(key) if now - cycle_at < EXT_FRESH else None
    b = one.get(key)

    if b and now - b[0] < EXT_FRESH and (a is None or b[0] >= cycle_at):
        return tuple(b[1:])

    return a


def external_probe_one(iran_host: str, port: int, owner_id: int) -> tuple | None:
    """Right after a repair: the same request as external_probe_all for ONE tunnel, from the first other Iran server that answers; the
    answer stands in for the cycle's (older) one in the next checks of this tunnel. None when no vantage could be asked."""
    for sid, name, node in _vantages():
        if sid == owner_id:
            continue

        try:
            out = run_script(node, "reach_many", {"TARGETS": f"{iran_host}:{int(port)}"}, timeout=20)
        except (SSHError, ValueError) as e:
            log.warning("external probe of %s:%s from %s failed: %s", iran_host, port, name, str(e)[:120])
            continue

        got = parse_reach(out).get((iran_host, int(port)))

        if got is None:
            continue

        res = (got[0], got[1], name)
        _EXT.setdefault("one", {})[(iran_host, int(port))] = (int(time.time()), *res)
        return res

    return None


def parse_reach(out: str) -> dict[tuple[str, int], tuple[str, float | None]]:
    """Pure: 'REACH host port code seconds' lines -> {(host, port): (code, ms)}; ms only when something answered."""
    res: dict[tuple[str, int], tuple[str, float | None]] = {}

    for line in str(out).splitlines():
        p = line.split()

        if len(p) >= 4 and p[0] == "REACH" and p[2].isdigit():
            code = "000" if set(p[3]) <= {"0"} else p[3]
            ms = None

            if len(p) >= 5 and code != "000":
                try:
                    ms = round(float(p[4]) * 1000, 1)
                except ValueError:
                    ms = None

            res[(p[1], int(p[2]))] = (code, ms)

    return res


def _vantages() -> list[tuple[int, str, Node]]:
    """Up to two online Iran servers to look from: the probe server first (it sits in Iran like the users), then any other."""
    from . import settings as st

    pid = int(st.get("probe").get("server_id") or 0)

    with session() as db:
        rows = [(s.id, s.name, Node(s.host, s.ssh_user, s.ssh_port)) for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True), Server.online.is_(True)))]

    ok = folders.probers([r[0] for r in rows])          # (1.69.286: a server of a private Servers folder does not look at the fleet's tunnels; the fleet may look at it)
    rows = [r for r in rows if r[0] in ok]
    rows.sort(key=lambda r: 0 if r[0] == pid else 1)
    return rows[:2]


def external_probe_all() -> None:
    """Once per cycle: from one or two other Iran servers, one HTTP request to every tunnel's first forwarded port on its Iran server -
    the path the users take. The answers are kept in _EXT for the checks of this cycle; a server never looks at itself."""
    with session() as db:
        targets: dict[tuple[str, int], set[int]] = {}

        for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))):
            ports = [int(p) for p in (t.forwarded_ports or []) if str(p).isdigit()]

            if ports:
                targets.setdefault((t.iran.host, ports[0]), set()).add(t.iran_server_id)

    if not targets:
        return

    res: dict = {}
    seen_from = []

    for sid, name, node in _vantages():
        mine = [f"{h}:{p}" for (h, p), owners in targets.items() if sid not in owners]

        if not mine:
            continue

        try:
            out = run_script(node, "reach_many", {"TARGETS": " ".join(mine)}, timeout=45)
        except (SSHError, ValueError) as e:
            log.warning("external probe from %s failed: %s", name, str(e)[:120])
            continue

        seen_from.append(name)

        for key, (code, ms) in parse_reach(out).items():
            cur = res.get(key)

            if cur is None or (cur[0] == "000" and code != "000"):      # a vantage that got an answer wins over one that did not
                res[key] = (code, ms, name)

    _EXT["at"], _EXT["res"], _EXT["from"] = int(time.time()), res, seen_from


def _query(node: Node, plan: Plan, is_iran: bool, quick: bool = False) -> Side:
    """One side of a tunnel. `quick`: only the units and the card (a second or two; no ping, no request through the forwarded port)."""
    params = {"UNITS": " ".join(plan.iran_units if is_iran else plan.foreign_units),
              "IFACE": (plan.iface or plan.ping_iface) if is_iran else "",
              "PEER": (plan.iran_peer or plan.ping) if is_iran and not quick else "",
              "PORTS": " ".join(str(p) for p in plan.ports) if is_iran and not quick else "",
              "TARGETS": " ".join(str(p) for p in plan.targets) if not is_iran and not quick else "",
              "QUICK": "1" if quick else ""}

    for attempt in (1, 2):
        try:
            return parse_side(run_script(node, "tunnel_side", params, timeout=35))
        except SSHError as e:
            if e.code == 255 and attempt == 1:       # the connection dropped mid-run: one more try before "unknown"
                time.sleep(3)
                continue

            s = Side()
            s.error = str(e)[:160]
            return s
        except ValueError as e:
            s = Side()
            s.error = str(e)[:160]
            return s

    return Side()


MAX_RATE_GAP = 300           # the counters of two checks further apart than this say nothing about NOW (the panel was off, the tunnel was not checked): no rate


def throughput(prev: dict, now: int | None, rx_bytes: int | None, tx_bytes: int | None) -> tuple[float | None, float | None]:
    """Pure: (download, upload) in Mb/s from the counters of the previous check (`prev`: its detail) and of this one - None when one of them is missing, the checks are over MAX_RATE_GAP apart (an average over
    a gap is not "now") or a counter went back (the card was made again)."""
    if rx_bytes is None or tx_bytes is None or prev.get("rx_bytes") is None or prev.get("tx_bytes") is None or not now or not prev.get("now"):
        return None, None

    dt = now - int(prev["now"])

    if not 5 < dt <= MAX_RATE_GAP or rx_bytes < prev["rx_bytes"] or tx_bytes < prev["tx_bytes"]:
        return None, None

    return round((rx_bytes - prev["rx_bytes"]) * 8 / dt / 1e6, 2), round((tx_bytes - prev["tx_bytes"]) * 8 / dt / 1e6, 2)


_CHECKING: set[int] = set()
_CK_LOCK = threading.Lock()
_GOING: dict[str, list[float]] = {}          # tunnels whose removal runs right now: name -> start times (a rebuild removes a name that is built again at once, so a name can be there twice)
_GOING_LOCK = threading.Lock()
GOING_MAX = 900                              # a removal that never reported back (a crashed thread) must not keep a tunnel quiet for ever


def removal_started(name: str) -> None:
    """A removal of this tunnel begins (services/builder.delete_tunnel). It stops the services on the Iran end FIRST: a check that came a second later read "unit inactive" and called the tunnel down, and the Doctor
    started a repair of a tunnel that was being taken away - the owner, 2026-11-11: a red "Repair of us-a did not help" at the second he removed it (the same ~18 times in five days, one for every removal of
    a live tunnel). A tunnel that is being removed is not judged, not repaired and not announced."""
    with _GOING_LOCK:
        _GOING.setdefault(name, []).append(time.time())


def removal_ended(name: str) -> None:
    with _GOING_LOCK:
        marks = _GOING.get(name) or []

        if marks:
            marks.pop(0)

        if not marks:
            _GOING.pop(name, None)


def being_removed(name: str) -> bool:
    """True while a removal of this tunnel runs (a mark older than GOING_MAX does not count: a removal that crashed must not silence a tunnel for ever)."""
    now = time.time()

    with _GOING_LOCK:
        marks = [m for m in (_GOING.get(name) or []) if now - m < GOING_MAX]

        if marks:
            _GOING[name] = marks
        else:
            _GOING.pop(name, None)

        return bool(marks)
HANDED: set[str] = set()      # the tunnels whose users' ports are on their warm standby right now (services/standby.py keeps it): the same request from another Iran server would be answered by the STANDBY, so such a tunnel
                              # is judged without that look - by its units, its link, its ports and the request on the server itself (which the handover does not redirect)


def check_tunnel(tunnel_id: int, fresh_ext: bool = False, quick: bool = False) -> None:
    """One check of a tunnel. Only one at a time per tunnel (the slow cycle, the fast lane and a repair may all want it: two at once would count one
    failure twice); a second caller waits for the first and then makes its own, so it always sees what happened after it asked.
    `quick` (the sentinel, when a unit or the card shows the fault): the units and the card are read first - a few seconds - and when one is not active the tunnel is down
    at once, without the pings, the request through the port and the look from another server, which take ~15 s on a link that does not answer; when they are all fine the full check follows."""
    for _ in range(120):
        with _CK_LOCK:
            if tunnel_id not in _CHECKING:
                _CHECKING.add(tunnel_id)
                break

        time.sleep(0.5)
    else:
        return

    try:
        _check_tunnel(tunnel_id, fresh_ext, quick)
    finally:
        with _CK_LOCK:
            _CHECKING.discard(tunnel_id)


def _ext_one(iran_host: str, port: int, iran_id: int) -> None:
    try:
        external_probe_one(iran_host, port, iran_id)
    except Exception:
        log.exception("single external probe failed")


def _check_tunnel(tunnel_id: int, fresh_ext: bool = False, quick: bool = False) -> None:
    # (autopilot imports this module: it is imported here, not at the top)
    from . import autopilot

    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None or (not t.enabled and not is_standby(t)):          # (a warm standby is switched off in the list but watched here, quietly)
            return

        tname, sb = t.name, is_standby(t)

        if being_removed(tname):          # its removal has begun: nothing is asked of its servers and nothing is judged (see removal_started)
            return

        plan = plan_for(t)
        iran_node = Node(t.iran.host, t.iran.ssh_user, t.iran.ssh_port)
        foreign_node = Node(t.foreign.host, t.foreign.ssh_user, t.foreign.ssh_port)
        prev = dict(t.detail or {})
        bw = dict((t.record or {}).get("bw") or {})
        iran_host, iran_id, foreign_host = t.iran.host, t.iran_server_id, t.foreign.host
        pinged = bool(plan.ping_iface) and not prev.get("link_seen") and pinged_before(db, t.id, t.created_at)
        iran_off, foreign_off = t.iran.enabled and t.iran.online is False, t.foreign.enabled and t.foreign.online is False
        tcp = tcp_target(autopilot.kind_of(t.type, t.transport, t.record or {}), int(t.port or 0), iran_host, foreign_host)

    def ask(node, is_iran, off, quick_read=False):
        if off:                  # the pulse already knows the server is off: asking it over SSH would only wait for a time-out (10-15 s each, for every tunnel of that server)
            s = Side()
            s.error = OFF_ERROR
            return s

        return _query(node, plan, is_iran, True) if quick_read else _query(node, plan, is_iran)

    iran = foreign = None

    if quick:
        with ThreadPoolExecutor(2) as ex:
            qi, qf = ex.submit(ask, iran_node, True, iran_off, True), ex.submit(ask, foreign_node, False, foreign_off, True)
            iran, foreign = qi.result(), qf.result()

        if not (iran.error or foreign.error) and not hard_fault(plan, iran, foreign):
            iran = foreign = None            # nothing is stopped or down in the units and the card: the full look decides (a server that did not answer, or a stopped unit, is the verdict already)

    if iran is None:
        # the two servers and - at the same time - the look from another Iran server: a link that does not answer costs the longest of them, not the sum
        with ThreadPoolExecutor(3) as ex:
            fi = ex.submit(ask, iran_node, True, iran_off)
            ff = ex.submit(ask, foreign_node, False, foreign_off)
            fe = ex.submit(_ext_one, iran_host, int(plan.ports[0]), iran_id) if fresh_ext and plan.ports and not iran_off else None
            iran, foreign = fi.result(), ff.result()

            if fe is not None:
                fe.result()

    if (iran.error or foreign.error) and jobs.stopping():
        log.info("check name=%s skipped: the panel is restarting", plan.iface or tunnel_id)
        return

    data_seen = bool(prev.get("data_seen")) or iran.data_code not in ("", "000")
    data_fails = int(prev.get("data_fails", 0)) + 1 if iran.data_code == "000" else 0
    # the same request from another Iran server (this cycle's external probe), when there is a fresh one for this port
    ext = ext_for((iran_host, iran.data_port or (plan.ports[0] if plan.ports else 0)), time.time(), _EXT["at"], _EXT["res"], _EXT.get("one") or {})

    if tname in HANDED:
        ext = None            # the users' ports are on the standby: another server's request to them proves the STANDBY, not this tunnel
    ext_seen = bool(prev.get("ext_seen")) or (ext is not None and ext[0] != "000")
    ext_fails = (int(prev.get("ext_fails", 0)) + 1 if ext[0] == "000" else 0) if ext is not None else int(prev.get("ext_fails", 0))

    # (the bandwidth watch imports this module: so this one is imported here, not at the top)
    from . import bandwidth

    link_seen, link_fails = own_link(plan, iran, prev, pinged)
    state, reason = judge(plan, iran, foreign, data_seen, data_fails, ext, ext_seen, ext_fails, stalled=bandwidth.stalled(bw, int(time.time())), link_seen=link_seen, link_fails=link_fails)
    loss, ping_blocked = ping_verdict(iran.loss_pct, iran.data_code, ext)
    ping_over = "link" if plan.iface else "iface" if plan.ping_iface else "servers" if plan.ping else ""      # what the pings crossed: the GRE link, another L3 link, or the open internet between the two servers
    udp = bw.get("loss") or {}

    tcp_rtt = None

    if ping_blocked and udp.get("pct") is not None and int(time.time()) - int(udp.get("at") or 0) <= bandwidth.LOSS_FRESH:
        loss, ping_blocked, ping_over = float(udp["pct"]), False, "udp"          # the provider drops ICMP: the loss of the link is what the UDP packets of the bandwidth test lost (the owner, 2026-10-16: "no ping, but it has bandwidth")
    elif ping_blocked and not plan.iface and tcp is not None and not (iran_off if tcp[0] == "iran" else foreign_off):
        # the provider drops ICMP between the two servers and the users' path works (the owner, 2026-10-17: a working tunnel showed "no ping"): the control port of the tunnel is the one place both servers
        # surely talk through, so the "ping" is ten TCP handshakes to it, made by the server that dials it
        tcp_loss, tcp_rtt = tcp_ping(iran_node if tcp[0] == "iran" else foreign_node, tcp[1], tcp[2])

        if tcp_loss is not None and tcp_loss < 100:
            loss, ping_blocked, ping_over = tcp_loss, False, "tcp"
        else:
            tcp_rtt = None
    now = int(time.time())
    rx, tx = throughput(prev, iran.now, iran.rx_bytes, iran.tx_bytes)      # what crossed the card between two checks
    tcpi = tcp_read(prev.get("tcpi"), iran.tcpi, now)          # (1.69.256: what the open TCP connections to the peer count - a read, no traffic)
    prev_ns = dict(prev.get("no_service") or {})
    ns = no_service(prev_ns, plan.targets, foreign.target_listen, now)      # does anything listen where the tunnel delivers (a look at the foreign server; the state of the tunnel is not touched)

    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None or being_removed(t.name):          # (gone meanwhile, or its removal began while the servers were asked: what they said is the removal's, not a fault)
            return

        old = t.state
        went_bad = False

        if state in ("down", "unknown") and now - t.created_at < GRACE_SECONDS and old == "unknown":
            state = "starting"

        raw = state                  # what this one check found; the stored rows keep this raw signal, never the flap verdict
        recent = [bool(c.ok) for c in db.scalars(select(TunnelCheck).where(TunnelCheck.tunnel_id == t.id, TunnelCheck.ts >= t.created_at + GRACE_SECONDS)
                                                 .order_by(TunnelCheck.id.desc()).limit(FLAP_WINDOW - 1))][::-1]
        state, flap_why = flap(raw, recent)

        if flap_why:
            reason = flap_why

        judged = state
        state, streak = settle(old, judged, prev.get("streak"))

        if state != judged:
            reason = ""          # not confirmed yet: the tunnel keeps its state and its reason

        t.last_check_at = now
        t.last_error = reason[:300] if state != "up" else ""
        # latency: the ping over the link; when that is blocked, how long the users' request took (from the other Iran server, else on the server)
        t.rtt_ms = iran.rtt_ms if iran.rtt_ms is not None else tcp_rtt if tcp_rtt is not None else (ext[1] if ext is not None and ext[1] is not None else iran.data_ms)
        t.rx_mbps, t.tx_mbps = rx, tx
        label = f"{t.name} ({t.iran.name} ⇄ {t.foreign.name})"

        if sb:
            ns = {}                  # a standby is never judged for this: it follows its tunnel
        elif ns.get("confirmed") and state in ("up", "degraded"):
            if not ns.get("told"):
                gone = ", ".join(str(p) for p in ns["ports"])
                emit(db, "warn", "tunnels", f"Tunnel {label} is connected, but it has no service: nothing listens on port {gone} of the foreign server {t.foreign.name}"
                     + ("" if ns["all"] else " (its other ports do answer)") + ". The tunnel itself is fine - the inbound the users reach through it is missing there: add it on that port, or point the tunnel at a port that has one (Ports…).", t.name)
                ns["told"] = True
        elif not ns and prev_ns.get("told"):
            emit(db, "ok", "tunnels", f"Tunnel {label}: something listens on port {', '.join(str(p) for p in prev_ns.get('ports') or [])} of the foreign server again - the service is back.", t.name)

        t.detail = {"iran_units": iran.units, "foreign_units": foreign.units, "iface": iran.iface_state, "no_service": ns or None,
                    "loss_pct": loss, "ping_blocked": ping_blocked, "ping_over": ping_over, "listen": {str(k): v for k, v in iran.listen.items()},
                    "rx_bytes": iran.rx_bytes, "tx_bytes": iran.tx_bytes, "now": iran.now,
                    "iran_error": iran.error, "foreign_error": foreign.error, "streak": streak,
                    "data_seen": data_seen, "data_fails": data_fails, "data_code": iran.data_code, "data_ms": iran.data_ms,
                    "ext": ({"code": ext[0], "ms": ext[1], "from": ext[2]} if ext is not None else None), "ext_seen": ext_seen, "ext_fails": ext_fails, "link_seen": link_seen, "link_fails": link_fails, "tcpi": tcpi}
        if not sb:          # (a standby is looked at every few seconds: its history is not kept, it would only fill the table)
            db.add(TunnelCheck(tunnel_id=t.id, ts=now, ok=raw == "up", rtt_ms=iran.rtt_ms, rx_mbps=rx, tx_mbps=tx, error=reason[:300]))

        if state != old:
            t.state = state
            t.state_since = now
            went_bad = state in ("down", "degraded") and not sb          # a standby that falls is never "a tunnel that was cut": the standby job rebuilds it quietly

            if sb:
                pass              # no event, no alert, no repair: a standby is not in the list, and nobody is told that a spare is being mended
            elif state == "up" and old in ("down", "degraded"):
                emit(db, "ok", "tunnels", f"Tunnel {label} works again.", t.name)
            elif state == "down":
                emit(db, "bad", "tunnels", f"Tunnel {label} is down: {reason}", t.name)
            elif state == "degraded":
                emit(db, "warn", "tunnels", f"Tunnel {label} is degraded: {reason}", t.name)
            elif state == "unknown":
                emit(db, "warn", "tunnels", f"Tunnel {label} cannot be checked: {reason}", t.name)

        log.info("check name=%s state=%s judged=%s loss=%s%s rtt=%s rx=%s tx=%s %s", t.name, state, judged, loss, " (ping blocked)" if ping_blocked else "", iran.rtt_ms, rx, tx, reason)

    if went_bad:
        try:
            jobs.trigger("repair")           # a tunnel was cut: the repair job looks at it now (its grace starts from this moment), not at its next tick
        except KeyError:
            pass                              # not registered (tests)

        try:
            jobs.trigger("standby")          # ... and so does the standby job: if this tunnel has a warm standby, the users' ports are handed to it now (services/standby.py)
        except KeyError:
            pass


# a tunnel that is only DEGRADED for one of these reasons is not "slow, to be watched": nothing passes, or a port is shut. The fast lane looks at it every ~8 s too, so that the checks that make it "down" (DATA_DOWN_AFTER
# failed data probes in a row) come within a minute and not within four
FAST_DEGRADED = ("no data comes back", "blocked in front of the server", "is not listening on the Iran server")


SUSPECT_WITHIN = 150          # a tunnel that is still "up" but whose last check FAILED this recently is checked again in the fast lane (CONFIRM_CHECKS agreeing checks are needed to call it degraded)


SUSPECT_NOW: dict[int, float] = {}          # (1.69.395) tunnel id -> until when the fast lane looks at it although its own last check passed: a config through it just failed a test (`suspect`, called by the quick read of the configs)
HOT_FOR = 45


def suspect(tunnel_id: int, seconds: int = HOT_FOR) -> None:
    """(1.69.395) A config that rides this tunnel just failed its test: the fast lane (every ~8 s) looks at the tunnel now, instead of at its next turn of the slow cycle (up to a minute later)."""
    SUSPECT_NOW[int(tunnel_id)] = time.time() + seconds


def suspected(now: int) -> list[int]:
    """The ids of the tunnels that are "up" in the list but whose newest check failed (within SUSPECT_WITHIN): the first failed check of a tunnel that was fine is not yet a verdict (CONFIRM_CHECKS), and the second
    one used to wait for the next turn of the slow cycle - a whole minute (the owner, 2026-10-21: the tunnel to the US was cut and the panel did not say so for two minutes). They are looked at again after ~8 s instead."""
    with session() as db:
        up = {t.id: int(t.last_check_at or 0) for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True), Tunnel.state == "up"))}

        if not up:
            return []

        newest: dict[int, bool] = {}

        for tid, ok in db.execute(select(TunnelCheck.tunnel_id, TunnelCheck.ok).where(TunnelCheck.tunnel_id.in_(list(up)), TunnelCheck.ts >= now - SUSPECT_WITHIN).order_by(TunnelCheck.id.desc())):
            newest.setdefault(int(tid), bool(ok))

    return [tid for tid, ok in newest.items() if not ok and now - up[tid] >= 6]


def check_unhealthy() -> None:
    """The fast lane (every ~8 s): the tunnels that are not up - down, unknown (a server did not answer), starting - are looked at again at once, each with a fresh
    look from another Iran server, so a tunnel that came back (or a server that came back) is seen in seconds, not at the next turn of the slow cycle. A tunnel that
    is only degraded stays in the slow cycle (its hysteresis counts minutes) unless nothing passes or a port is shut. A tunnel that is "up" but failed its last check is
    confirmed here too (`suspected`): a cut is called after ~10 s from the first failed check, not after two turns of the slow cycle."""
    now = int(time.time())

    with session() as db:
        ids = [t.id for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True), Tunnel.state.in_(("down", "unknown", "starting", "degraded"))))
               if (t.state != "degraded" or any(w in (t.last_error or "") for w in FAST_DEGRADED)) and now - int(t.last_check_at or 0) >= 6]

    ids += [i for i in suspected(now) if i not in ids]
    hot = [i for i, until in list(SUSPECT_NOW.items()) if until > now and i not in ids]

    for i in [i for i, until in list(SUSPECT_NOW.items()) if until <= now]:
        SUSPECT_NOW.pop(i, None)

    if hot:
        with session() as db:
            ids += [t.id for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True), Tunnel.id.in_(hot))) if now - int(t.last_check_at or 0) >= 6]

    if ids:
        with ThreadPoolExecutor(max(1, min(4, len(ids)))) as ex:
            list(ex.map(lambda i: _check_safely(i, fresh_ext=True), ids))


def _check_safely(tunnel_id: int, **kw) -> None:
    """One tunnel must never stop the round of the others: whatever its check raises (an odd record, a damaged answer, a locked database) is logged and the next tunnel is checked."""
    try:
        check_tunnel(tunnel_id, **kw)
    except Exception:  # the boundary of one item
        log.exception("check of tunnel #%s crashed", tunnel_id)


def check_of_servers(server_ids: list[int]) -> None:
    """A server went off or came back (the pulse, every 3 s): EVERY tunnel that ends on it is looked at at once, whatever its state, each with a fresh look from another Iran server. The fast lane looks only at the
    tunnels that are not up; a tunnel of a server that had just gone off was still "up" until the slow cycle (up to a minute) - the owner, 2026-10-20: "it detected very late, show it at once"."""
    from sqlalchemy import or_

    with session() as db:
        ids = [t.id for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True), or_(Tunnel.iran_server_id.in_(server_ids), Tunnel.foreign_server_id.in_(server_ids))))]

    if ids:
        with ThreadPoolExecutor(max(1, min(4, len(ids)))) as ex:
            list(ex.map(lambda i: _check_safely(i, fresh_ext=True), ids))


def check_all() -> None:
    with session() as db:
        ids = list(db.scalars(select(Tunnel.id).where(Tunnel.enabled.is_(True))))

    try:
        external_probe_all()       # the users' path first: one look from another Iran server at every forwarded port
    except Exception:
        log.exception("external probe failed")

    try:
        with ThreadPoolExecutor(max(1, get_settings().ssh_workers)) as ex:      # all the workers: with half of them one turn of 20 tunnels took ~95 s
            list(ex.map(_check_safely, ids))
    finally:          # (the old checks go even when the round broke: a table that is never trimmed grows for ever)
        with session() as db:
            db.execute(delete(TunnelCheck).where(TunnelCheck.ts < int(time.time()) - KEEP_CHECKS_SECONDS))
