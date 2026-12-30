"""Failover of an Iran server: its tunnels move to another Iran server and the DNS records that pointed at it - in whichever
account they live (ArvanCloud, another ArvanCloud, Cloudflare) - are pointed at the new one.

The Doctor (services/doctor.py) decides WHEN (its mode "move": a server off for a minute - `OFF_WAIT`, more when `wait_minutes` says more: TEMPORARY tunnels first, since 1.69.345 -, an exhausted server, the return
after a server came back); this module knows HOW:
  plan_for(server_id)      the dead-server plan  ·  route_plan(tunnel_id)  the plan for a route problem (only suggested, never run
                           by itself: a poor route or packet loss never moves a server)  ·  both: target, tunnels, DNS, problems
  _work(aid, plan)         the move: when the source server is ON the new tunnels are built and checked first, then the DNS, and
                           the old tunnels live on for the TTL + 5 minutes (make before break); when it is OFF the old tunnels are
                           dropped (their files are purged when the server is back) and the new ones built at once
  restore(log_id)          point ONE changed record back at the address it had before (the tunnels are left where they are)
  undo(plan_id)            the same for every record of one failover
  move_plan(server_id) · move_server(server_id, target_id, expect)
                           the "Move the tunnels…" item of an Iran server's menu (1.69.24): every tunnel of it to the best Iran server that has the ROOM (line quality, resources, tunnels
                           on it after the move) and FREE PORTS (its own tunnels there, and what listens - read over SSH), the DNS records of every account follow; the operator sees
                           the plan and confirms, and the plan is made again at the confirm - it runs only if it is still the same

The target is the Iran server that ranks best for every moved tunnel (ping to the foreign server, free resources, how many tunnels
it already carries, free ports). A record that serves a moved tunnel and a staying one would break the staying one, so such tunnels
are moved too (closure). The DNS is touched only after every tunnel moved (a tunnel that another move already took away counts as moved; when a dead server's tunnels moved only in part,
the records that serve nothing but the ones that moved follow, and a record that no longer points at the old server is left alone). Every record re-pointed is written to `dns_log` (account,
old and new address, which server, when), so the panel can list the changes and put any of them back with one click."""
from __future__ import annotations

import fnmatch
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Config, Panel, Server, Tunnel, is_protected
from ..ssh import Node, SSHError, push_probe
from . import arvan, autopilot, dnsprov, folders, needfa, telegram
from . import settings as st
from .events import emit

log = get_logger("failover")
ENABLED = True       # the kill switch of the whole DNS failover (tests flip it); what really decides is the Doctor's mode (services/doctor.py)
TTL_GRACE = 300      # seconds the old tunnel lives on after the DNS changed, on top of the record's TTL (clients that still hold the old address)
TTL_WAIT_MAX = 900
QUIET_LIMIT = 1800   # (1.69.312, the owner, 2026-11-29: "half an hour at the most, then remove the old, troubled tunnel even when customers are on it") the old tunnel of a move lives on this long after the DNS changed (the TTL wait is part of it); it goes as soon as nobody uses it, and when users still hold it at the end it is removed anyway, as long as the new tunnel is up
REASONS = {"down": "the server does not answer",
           "resources": "the server's resources are exhausted",
           "return": "the server is back and healthy",
           "manual": "moved by you",
           "capacity": "its capacity was filling",
           "gre_blocked": "GRE is filtered on its route and no other tunnel type works",
           "route_cut": "the route to the foreign server is cut",
           "lossy_route": "the route loses too many packets and no other tunnel type does better",
           "port_blocked": "the tunnel port is blocked on its route and no other tunnel type works",
           "quality": "its speed dropped, no other tunnel type of its own server does better and another Iran server was proved much faster"}
QUALITY_MIN_SCORE = 70     # (1.69.186, the owner, 2026-11-02: "I gave the Doctor permission to change the IP too - anything it likes, only speed, stability and quality must be high") the Iran server a tunnel is moved to for quality ranks at least this
QUALITY_DELAY = 1.1        # ... answers the foreign server in at most this many times the tunnel's own delay ...
QUALITY_LOSS = 1.0         # ... and loses at most this % of the packets
# (1.69.208, the owner, 2026-11-04: "remove the 90-minute rule - when the server itself is the problem and nothing else cures it, change the server quickly; a config must not stay down": a dropped tunnel is looked at for a move at once)
QUALITY_PORT_LOOKS = 3     # (1.69.307) a move for quality reads the listening ports of at most this many Iran servers (one SSH look each) before it gives up for this turn
QUALITY_GAP = 600          # one such move every ten minutes for the whole panel (it was an hour: the tunnels of an Iran server whose own line is bad waited in a queue, one an hour)


def conf() -> dict:
    return st.get("arvan")


def has_key() -> bool:
    """The DNS can be touched at all: the kill switch is on, the feature is licensed and at least one DNS account is saved."""
    from . import license

    return ENABLED and license.has("failover") and bool(dnsprov.accounts())


def enabled() -> bool:
    """The failover may move tunnels and re-point records by itself: the Doctor is in mode "move"."""
    from . import doctor

    return doctor.can_move()


def _sleep(seconds: float) -> None:      # tests replace it
    time.sleep(seconds)


def _apply_record(r: dict, old_ip: str, new_ip: str) -> dict:
    """Point one record (of any account) at `new_ip` where it pointed at `old_ip`; returns what the provider gave back (`before` for the restore)."""
    prov = dnsprov.provider(r["account"])
    ips = [new_ip if ip == old_ip else ip for ip in (r.get("ips") or [old_ip])]

    if new_ip not in ips:
        ips = [new_ip]

    return prov.update(r["domain"], str(r["id"]), r.get("name") or "@", ips, int(r.get("ttl") or 120), bool(r.get("cloud")))


def follow_ip_change(aid: int, old_ip: str, new_ip: str, server_name: str, asked: bool = False) -> list[dict] | None:
    """A server got a new address: every A record that pointed at the old one follows (written to dns_log, so each can be put back). Only in the Doctor's mode "move", or when the owner `asked` for it himself (Change IP).
    None: a record could not be changed, or an account did not answer."""
    if not asked and not enabled():
        autopilot._say(aid, f"DNS: the Doctor is not in the mode that moves servers - the records that pointed at {old_ip} are NOT changed; point them by hand (Tunnels → CDN).")
        return []

    recs, err = _fetch_records(old_ip) if dnsprov.accounts() else ([], "")

    if err:
        autopilot._say(aid, f"DNS: {err}")

    if not recs:
        autopilot._say(aid, f"DNS: no record pointed at {old_ip}.")
        return None if err else []

    done, rows, bad = [], [], bool(err)
    now = int(time.time())

    for r in recs:
        try:
            res = _apply_record(r, old_ip, new_ip)
            done.append(res)
            rows.append({"id": f"ip-{aid}:{r['id']}", "at": now, "plan_id": f"ip-{aid}", "server": server_name, "target": server_name, "account": r["account"], "domain": r["domain"], "record_id": str(r["id"]),
                         "fqdn": r["fqdn"], "old": old_ip, "new": new_ip, "before": res.get("before"), "configs": [], "restored": False, "restored_at": None})
            autopilot._say(aid, f"DNS {r['fqdn']} ({r['account_name']}): {old_ip} → {new_ip}")
        except (RuntimeError, ValueError) as e:
            autopilot._say(aid, f"DNS {r['fqdn']}: not changed: {str(e)[:140]}")
            bad = True

    if done:
        with _STATE_LOCK:          # (read and written in one piece: the records take seconds, and other jobs write this document meanwhile)
            s_ = _state()
            s_["dns_log"].extend(rows)
            _save(s_)

        _quiet(f"🌐 DNS: {len(done)} record(s) of {server_name} now point at its new address {new_ip}.")

    return None if bad else done


# ------------------------------------------------------------------ the plan
MOVE_MIN_QUALITY = 50     # the "Move the tunnels" button (1.69.24): a server must reach the foreign server at least this well (ping and loss, 0-100 as in detect.auto_iran) ...
MOVE_MIN_RESOURCES = 40   # ... have at least this much CPU / RAM / load room (0-100) ...
MOVE_MAX_TUNNELS = 8      # ... and carry no more than this many tunnels once the moved ones are on it (the ranking spends 12.5 points of "unused" on each: 8 tunnels = none left)


def room_for(c: dict, n: int) -> str:
    """Pure: '' when this ranked Iran server (a row of autopilot.ranking) can take `n` more tunnels, else the sentence that says why not."""
    if c.get("quality", 100) < MOVE_MIN_QUALITY:
        return f"its line to the foreign server is poor (quality {c.get('quality')} of 100, needs {MOVE_MIN_QUALITY})"

    if c.get("resources", 100) < MOVE_MIN_RESOURCES:
        return f"its CPU, RAM and load leave too little room (resources {c.get('resources')} of 100, needs {MOVE_MIN_RESOURCES})"

    have = int(c.get("tunnels") or 0)

    if have + n > MOVE_MAX_TUNNELS:
        return f"it carries {have} tunnels already; {n} more would pass {MOVE_MAX_TUNNELS}"

    return ""


def rank_targets(rankings: dict[int, list[dict]]) -> list[dict]:
    """Pure: {tunnel_id: [candidate servers best first]} -> every server that can carry them ALL, the best total rank first (a tie goes to the one the first tunnel ranks higher)."""
    if not rankings:
        return []

    common = None

    for lst in rankings.values():
        ids = {c["id"] for c in lst}
        common = ids if common is None else common & ids

    if not common:
        return []

    first = next(iter(rankings.values()))

    def total(sid: int) -> tuple[int, int]:
        return sum(next(i for i, c in enumerate(lst) if c["id"] == sid) for lst in rankings.values()), next(i for i, c in enumerate(first) if c["id"] == sid)

    return [next(c for lst in rankings.values() for c in lst if c["id"] == sid) for sid in sorted(common, key=total)]


def pick_target(rankings: dict[int, list[dict]]) -> dict | None:
    """Pure: {tunnel_id: [candidate servers best first]} -> the one server that can carry them all with the best total rank."""
    ranked = rank_targets(rankings)
    return ranked[0] if ranked else None


# ------------------------------------------------------------------ the load spread (1.69.230: the owner, 2026-11-05: "when two or three servers - or half of them - are off at once, start every move together; with only two servers left, balance the load yourself")
RESERVE_COST = 12          # a tunnel that is on its way to an Iran server (a plan that runs now) takes this many points off that server's free resources in the ranking ...
RESERVE_QUALITY = 5        # ... and this many off its line quality (half a step of the ranking), so that the plans of one outage, all started in the same minute, do not pile onto the one server that ranks first
RESERVE_TTL = 1800         # a reservation nobody gave back (a plan that died in the middle) is forgotten after this long
PARALLEL_TUNNELS = 4       # tunnels of one dead server built at the same time
PLAN_THREADS = 6           # dead servers planned at the same time
_RESERVED: dict[str, tuple] = {}      # plan key -> (Iran server the tunnels go to, how many, when, the ports they listen on - 1.69.286; an older entry has no ports): the tunnels that are on their way
_RESERVE_LOCK = threading.Lock()
_STATE_LOCK = threading.RLock()                         # the failover record (seen, tried, history, dns_log) is read, changed and saved by several plans at once


def held(book: dict | None = None) -> dict[int, int]:
    """The tunnels on their way to each Iran server: {server id: how many}."""
    now = time.time()
    out: dict[int, int] = {}

    for tid, n, at, *_ in list((_RESERVED if book is None else book).values()):
        if now - at < RESERVE_TTL:
            out[tid] = out.get(tid, 0) + n

    return out


def with_reserved(rows: list[dict], on_the_way: dict[int, int]) -> list[dict]:
    """Pure: the ranked Iran servers (rows of autopilot.ranking, best first) as they will look once the tunnels on their way have arrived - more tunnels, fewer free resources, a little less quality - ranked again."""
    from .detect import rank_key

    out = []

    for c in rows:
        n = int(on_the_way.get(c["id"], 0))

        if n <= 0 or c.get("score", 0) <= 0:
            out.append(c)
            continue

        res = max(0, int(c.get("resources", 0)) - RESERVE_COST * n)
        quality = max(0, int(c.get("quality", 0)) - RESERVE_QUALITY * n)
        have = int(c.get("tunnels") or 0) + n
        unused = max(0, round(100 - have * 12.5))
        out.append({**c, "tunnels": have, "carried": int(c.get("carried") or 0) + n, "resources": res, "quality": quality, "unused": unused, "score": max(1, round(quality * 0.4 + res * 0.3 + unused * 0.3)), "reserved": n})

    return sorted(out, key=rank_key)


def coming_ports(book: dict | None = None) -> dict[int, set[int]]:
    """(1.69.286) The ports the tunnels on their way will listen on at each Iran server: {server id: {ports}}. A plan of the same minute must not take one of them."""
    now = time.time()
    out: dict[int, set[int]] = {}

    for v in list((_RESERVED if book is None else book).values()):
        if len(v) > 3 and now - v[2] < RESERVE_TTL:
            out.setdefault(v[0], set()).update(int(x) for x in v[3])

    return out


def _plan_ports(p: dict) -> set[int]:
    """(1.69.286) The ports the tunnels of this plan listen on at their Iran server (the panel's own record, `forwarded_ports`): the ports that must be free on the server they move to."""
    ids = [t["id"] for t in p.get("tunnels") or []]

    if not ids:
        return set()

    with session() as db:
        return {int(x) for t in db.scalars(select(Tunnel).where(Tunnel.id.in_(ids))) for x in (t.forwarded_ports or []) if str(x).isdigit()}


def _ports_on(server_id: int) -> set[int]:
    """(1.69.286) The ports the panel's own tunnels forward at this Iran server (a switched-off standby too: it comes up in the place of its tunnel)."""
    with session() as db:
        return {int(x) for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == server_id)) for x in (t.forwarded_ports or []) if str(x).isdigit()}


def pick_free_target(rankings: dict[int, list[dict]], ports: set[int], busy) -> tuple[dict | None, list[tuple[str, list[int]]], bool]:
    """Pure (1.69.286, the owner, 2026-11-18, two of the four failovers of the morning of 2026-11-17 ended "not ok": "port 8072 is already in use on the Iran server"): like `pick_target`, but a server where one of `ports` is
    taken already (`busy(server_id)` gives its taken ports: the panel's own tunnels there and the tunnels on their way) is passed over while another server that can carry all the tunnels has them free.
    Returns (the target, [(name, clashing ports) of the servers passed over], True) - or, when no server has them free, the best ranked one as before, every server that clashed, and False: the build tells the truth then."""
    ranked = rank_targets(rankings)

    if not ranked:
        return None, [], True

    if not ports:
        return ranked[0], [], True

    passed: list[tuple[str, list[int]]] = []

    for c in ranked:
        clash = sorted(ports & busy(c["id"]))

        if not clash:
            return c, passed, True

        passed.append((str(c.get("name") or c["id"]), clash))

    return ranked[0], passed, False


def release(p: dict) -> None:
    """Give back what the plan reserved on its target (once; a plan that reserved nothing is left alone)."""
    key = p.pop("reserved", None)

    if key:
        with _RESERVE_LOCK:
            _RESERVED.pop(key, None)


def assign_target(p: dict, book: dict | None = None) -> dict:
    """Phase two of a dead server's plan, one plan at a time and at once: the target is the server that can carry every tunnel with the best rank AFTER the tunnels already on their way (the other dead servers' plans of this minute)
    are counted, and the plan reserves its own tunnels there. A plan that has its target already (or none to pick from) is left as it is.
    (1.69.286) The ports of the plan's tunnels count too: a server that carries one of them already - a tunnel of the panel, or one on its way from another plan of the same minute - is passed over for the next one
    that can carry them all, and the plan says so (`ports_note`)."""
    rankings = p.pop("_rankings", None)

    if rankings is None:
        return p

    ports = _plan_ports(p)          # (1.69.286: a database read, outside the lock)

    with _RESERVE_LOCK:
        way = held(book)
        coming = coming_ports(book)
        target, passed, free = pick_free_target({tid: with_reserved(lst, way) for tid, lst in rankings.items()}, ports, lambda sid: _ports_on(sid) | coming.get(sid, set())) if rankings else (None, [], True)
        moving = len(p["tunnels"])

        if passed:
            said = "; ".join(f"{n}: port {', '.join(str(x) for x in ps)} is used there already" for n, ps in passed)
            p["ports_note"] = (f"{target['name']} is the target, not a server that ranks higher ({said})." if free else f"no Iran server has these ports free ({said}); {target['name']} stays the target as the best ranked.")

        if target and moving:
            key = f"{p['server_id']}-{time.time_ns()}"
            (_RESERVED if book is None else book)[key] = (target["id"], moving, time.time(), frozenset(ports))

            if book is None:
                p["reserved"] = key

    if target:
        with session() as db:
            row = db.get(Server, target["id"])
            p["target"] = {"id": target["id"], "name": target.get("name"), "ip": row.host if row is not None else None, **({"reverse_only": True} if target.get("reverse_only") else {})}          # (1.69.334: see `_fast_kind`)
    elif moving:
        p["problems"].append("no other Iran server can carry all of these tunnels")

    return p


def closure(move: set[int], recs: list[dict]) -> set[int]:
    """Pure: the tunnels to move once the DNS is kept consistent. A record that serves a moved tunnel and a staying one would
    break the staying one, so it is moved as well - until nothing more is pulled in."""
    move = set(move)
    grew = True

    while grew:
        grew = False

        for r in recs:
            ts = set(r.get("tunnels") or [])

            if ts & move and not ts <= move:
                move |= ts
                grew = True

    return move


def move_groups(ids, recs: list[dict]) -> list[set[int]]:
    """Pure (1.69.331): the tunnels `ids` in the groups that must move TOGETHER - two tunnels that a DNS record ties (a record that serves both would be torn in two) are one group, a tunnel no record ties to another
    is a group of its own. In the order of `ids`."""
    left = list(dict.fromkeys(ids))
    mine = set(left)
    out: list[set[int]] = []

    while left:
        g = (closure({left[0]}, recs) & mine) | {left[0]}
        out.append(g)
        left = [x for x in left if x not in g]

    return out


def split_groups(groups: list[set[int]], rankings: dict[int, list[dict]]) -> tuple[list[set[int]], list[int]]:
    """Pure (1.69.331, the owner, 2026-12-05: an Iran server lost its own network; one of its two tunnels had three Iran servers to go to, the other had none - a foreign server that is filtered in Iran - and so NOTHING moved:
    "fix the Doctor so that it moves it by itself"): what can still move when no Iran server can carry EVERY tunnel of a dead server. A group (`move_groups`) can move when one server is in the ranking of every tunnel of
    it; the groups that can are taken together when one server carries them all, else each group goes its own way. Returns (the sets of tunnels to plan - each gets a target of its own -, the tunnels that stay)."""
    can = [g for g in groups if rank_targets({t: rankings.get(t) or [] for t in g})]
    stay = sorted(t for g in groups if g not in can for t in g)

    if not can:
        return [], stay

    union = set().union(*can)

    if len(can) > 1 and rank_targets({t: rankings.get(t) or [] for t in union}):
        return [union], stay

    return can, stay


def twins(a, b, where: dict) -> bool:
    """Pure (1.69.342): does a tunnel of `a` go to ANOTHER foreign server of the same location as a tunnel of `b`? `where`: {tunnel id: (location, foreign server id)}."""
    return any(where[x][0] == where[y][0] and where[x][1] != where[y][1] for x in a for y in b if x in where and y in where)


def apart_buckets(groups: list[set[int]], where: dict) -> list[list[set[int]]]:
    """Pure (1.69.342, the owner, 2026-12-06: both servers of one location rode one Iran server, it went off and the location was gone - and the Doctor then moved both to one server again: "the locations that have two
    servers - their Iran server must be different"): the groups of a dead server's tunnels (`move_groups`) in buckets that each go to an Iran server of their own - a group joins the first bucket that holds no twin of it
    (`twins`). No twins among them: one bucket, the plan as it always was."""
    out: list[list[set[int]]] = []

    for g in groups:
        for b in out:
            if not any(twins(g, h, where) for h in b):
                b.append(g)
                break
        else:
            out.append([g])

    return out


def _places(ids) -> dict[int, tuple[str, int]]:
    """(1.69.342) {tunnel id: (the location of its foreign server - `detect.place` -, that server's id)}; {} when the rule is off."""
    from . import detect

    if not detect.APART or not ids:
        return {}

    with session() as db:
        return {t.id: (detect.place(t.foreign.name), t.foreign_server_id) for t in db.scalars(select(Tunnel).where(Tunnel.id.in_(list(ids)))) if t.foreign is not None}


def _tunnels_of(server_id: int) -> list[dict]:
    """The tunnels of an Iran server. (1.69.355) The temporary tunnel of a server's replacement is left out: it has no ports of its own, so there is nothing to move - and as a protected one it would keep every DNS record here."""
    with session() as db:
        return [{"id": t.id, "name": t.name, "state": t.state, "ports": {int(x) for x in (t.forwarded_ports or []) if str(x).isdigit()}, "protected": is_protected(t)}
                for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == server_id, Tunnel.enabled.is_(True))) if not (t.record or {}).get("replace_temp")]


def _fetch_records(ip: str) -> tuple[list[dict], str]:
    """The A records of EVERY DNS account (ArvanCloud, other ArvanCloud accounts, Cloudflare) that carry `ip`, each with the account it lives in
    (each record is later changed in its own account). Tests replace this."""
    recs, errors = [], []

    for a in dnsprov.accounts():
        prov = dnsprov.provider_of(a)

        try:
            for d in prov.domains():
                for r in prov.records(d):
                    if r.get("type") == "A" and ip in (r.get("ips") or []):
                        recs.append({"account": a.id, "account_name": a.name, "provider": a.provider, "domain": d, "id": str(r["id"]), "name": r.get("name") or "@", "fqdn": r["fqdn"], "ip": ip,
                                     "ips": list(r.get("ips") or []), "ttl": r.get("ttl"), "cloud": bool(r.get("cloud")), "port": r.get("port")})
        except (RuntimeError, ValueError) as e:
            errors.append(f"{a.name}: {str(e)[:120]}")

    return recs, "; ".join(errors)


_WILD_SNI: dict[int, set[str]] = {}      # (1.69.407) the `*.name` TLS names of the hosts of each PasarGuard panel, as last read: such a host gives every download of a subscription another SNI
_HOSTS_LAST: dict[int, dict[str, set[int]]] = {}      # the last reading of the hosts of each PasarGuard panel: a panel that is down for a minute must not turn a move into a guess


def _hosts_by_name(rows: list[dict]) -> dict[str, set[int]]:
    """Pure: {name: {port}} - the names the hosts of a PasarGuard panel dial and the port each name is dialled on. A host with no port of its own (or a range) says nothing about a tunnel and is skipped;
    a disabled host stays (it may be switched on again, and its record must not be left behind)."""
    from . import cfgmap

    out: dict[str, set[int]] = {}

    for h in rows:
        port = cfgmap.port_of(h.get("port"))

        if port is None:
            continue

        for a in cfgmap._strs(h.get("address")):
            out.setdefault(a.lower(), set()).add(port)

    return out


_HOSTS_ON: dict[int, dict[str, set[int]]] = {}          # (1.69.421) the same per panel, without the hosts that are switched off


def hosts_on() -> dict[str, set[int]] | None:
    """{name: {port}} of the hosts that are switched ON, from the last reading of `_host_ports`; None when nothing was read yet."""
    if not _HOSTS_ON:
        return None

    out: dict[str, set[int]] = {}

    for got in _HOSTS_ON.values():
        for n, ps in got.items():
            out.setdefault(n, set()).update(ps)

    return out


def _host_ports() -> tuple[dict[str, set[int]], str]:
    """{name: {port}} of the hosts of every PasarGuard panel (one read-only question each); the second value says which panel could not be read and had no earlier reading. Tests replace this."""
    from . import cfgmap, panels, pg_cores

    with session() as db:
        found = [(p.id, p.name) for p in db.scalars(select(Panel).where(Panel.type == "pasarguard", Panel.enabled.is_(True)))]

    out: dict[str, set[int]] = {}
    errors = []

    for pid, pname in found:
        try:
            rows = pg_cores._as_list(panels.call(panels.cred_for(pid), "GET", "/api/hosts"), "hosts")
            got = _hosts_by_name(rows)
            _HOSTS_LAST[pid] = got
            _HOSTS_ON[pid] = _hosts_by_name([h for h in rows if isinstance(h, dict) and not h.get("is_disabled")])
            _WILD_SNI[pid] = {s.lower() for h in rows if isinstance(h, dict) for s in cfgmap._strs(h.get("sni")) if s.startswith("*.")}
        except (ValueError, RuntimeError) as e:                                  # (PanelError is a RuntimeError)
            got = _HOSTS_LAST.get(pid)

            if got is None:
                errors.append(f"the hosts of the PasarGuard panel {pname} could not be read ({str(e)[:100]})")
                continue

        for n, ps in got.items():
            out.setdefault(n, set()).update(ps)

    return out, "; ".join(errors)


def _records(ip: str, tunnels: list[dict], hosts: bool = True) -> tuple[list[dict], str]:
    """The records that carry `ip`, each with the configs that use its name and the tunnels (of this server) they go through - by a probe config that names the record, by the origin port of a CDN record,
    and by a host of a PasarGuard panel that dials the name on the port of a tunnel (the owner, 2026-11-03: the US config died after its tunnel moved: its TLS host lives in the panel, not in the probe
    configs, and its record has no origin port, so the record was tied to no tunnel and stayed on the old server). `hosts=False` leaves the panels alone (a whole-server move takes every record anyway).
    (1.69.413) `own`: the record is the name of a node of a PasarGuard panel that runs on this server itself and no tunnel of the server carries it (`nodehome.at_home`, nothing is fetched) - no plan lets
    it follow a move."""
    if not dnsprov.accounts():
        return [], ""

    with session() as db:
        configs = [(c.name, str((c.meta or {}).get("address", "")).lower(), int((c.meta or {}).get("port") or 0)) for c in db.scalars(select(Config))]

    from . import nodehome

    recs, err = _fetch_records(ip)
    dialled: dict[str, set[int]] = {}

    if hosts and recs:
        dialled, herr = _host_ports()
        err = "; ".join(x for x in (err, herr) if x)

    named = {x["fqdn"].lower() for x in recs if "*" not in x["fqdn"]}

    for r in recs:
        mine = [(n, p) for n, a, p in configs if a == r["fqdn"].lower()]
        r["configs"] = [n for n, _ in mine]
        by_config = {t["id"] for t in tunnels if any(p in t["ports"] for _, p in mine)}
        by_port = {t["id"] for t in tunnels if r.get("port") and int(r["port"]) in t["ports"]}       # a CDN record whose origin port is the port of a tunnel belongs to that tunnel (found by the real test: without this a record no probe config names was left on the old server)
        fq = r["fqdn"].lower()
        ports = set().union(*(ps for n, ps in dialled.items() if n == fq or n == "*." + fq or ("*" in fq and n not in named and fnmatch.fnmatchcase(n, fq))))      # (1.69.403: a host that dials `*.name` dials the record `name` - its wildcard is a CNAME of it, or sits on the same address and is tied by itself)        # (a wildcard record serves the names under it that have no record of their own)
        by_host = {t["id"] for t in tunnels if ports & t["ports"]}
        r["tunnels"] = sorted(by_config | by_port | by_host)

        if not r["tunnels"] and nodehome.at_home(fq, ip):          # (1.69.413, the owner, 2026-12-27: the only tunnel of a server moved and took the name of the node that runs on that server along - its config was cut for three days)
            r["own"] = True

    return recs, err


def _live_busy(server_id: int, ports: set[int]) -> list[int]:
    """Which of `ports` something already listens on (TCP) at this Iran server - read-only over SSH. Tests replace it."""
    from ..ssh import Node, run_script
    from . import build_other

    with session() as db:
        s = db.get(Server, server_id)
        node = Node(s.host, s.ssh_user, s.ssh_port)

    return sorted(ports & build_other.parse_simple_facts(run_script(node, "simple_facts", timeout=45))["tcp"])


CUT_STATES = ("down", "degraded")          # a tunnel in one of these carries nothing on any of its ports: a move may leave a port behind that nothing uses (1.69.304)


def config_ports(tunnels: list[dict], recs: list[dict], ip: str) -> dict[int, set[int]]:
    """(1.69.304) {tunnel id: the ports of the tunnel that a probe config dials}: a config that carries the tunnel's name, or whose address is the Iran server itself or a DNS name that points at it (`recs`). A port in this set is
    never left behind by a move: the config behind it would stay down. (A host of a PasarGuard panel that no probe config names is not known here - a cut tunnel serves it with nothing now either.)"""
    names = {str(r.get("fqdn") or "").lower() for r in recs} | {str(ip or "").lower()}
    names.discard("")

    with session() as db:
        configs = [(str(c.tunnel or ""), str((c.meta or {}).get("address", "")).lower(), int((c.meta or {}).get("port") or 0)) for c in db.scalars(select(Config))]

    out: dict[int, set[int]] = {}

    for t in tunnels:
        out[t["id"]] = {port for label, addr, port in configs if port and port in t["ports"] and (label == t["name"] or addr in names)}

    return out


def spare_ports(tunnels: list[dict], used: dict[int, set[int]]) -> dict[int, set[int]]:
    """Pure: {tunnel id: the ports a move may leave behind} - for a CUT tunnel (`CUT_STATES`) the ports no probe config dials; a tunnel that is up leaves nothing behind."""
    return {t["id"]: (set(t["ports"]) - used.get(t["id"], set())) if t.get("state") in CUT_STATES else set() for t in tunnels}


def clash_allowed(row: dict, ports: set[int], spare: set[int]) -> bool:
    """Pure: may this ranking row (`detect.tolerant`: it says the ports of the tunnel that another tunnel takes on that server, `clash`) be a target? Every clashing port must be one the move may leave behind, and at least one
    port of the tunnel must stay. A row with no clash is always allowed."""
    clash = set(row.get("clash") or ())
    return not clash or (clash <= spare and bool(set(ports) - clash))


def drop_for(moving: list[dict], spare: dict[int, set[int]], server_id: int) -> dict[int, list[int]]:
    """{tunnel id: ports left behind} when these tunnels move to this Iran server: the ports a panel tunnel there takes already, if the move may leave them (`spare_ports`) and the tunnel keeps another port."""
    busy = _ports_on(server_id)
    out: dict[int, list[int]] = {}

    for t in moving:
        gone = set(t["ports"]) & busy & spare.get(t["id"], set())

        if gone and set(t["ports"]) - gone:
            out[t["id"]] = sorted(gone)

    return out


def plan_snap(p: dict, tunnel_id: int, snap: dict) -> dict:
    """The snapshot of a tunnel for the build on the target: without the ports the plan leaves behind (`p["drop"]`; the keys are text after the plan went through JSON). Unchanged when nothing is left behind."""
    from . import builder

    drop = p.get("drop") or {}
    gone = drop.get(tunnel_id) or drop.get(str(tunnel_id)) or []

    if not gone:
        return snap

    return {**snap, "ports": builder.without_ports(snap["ports"], gone)}


def _ports_problem(server_id: int, ports: set[int]) -> str:
    """'' when every port of `ports` is free on this Iran server: no tunnel of the panel forwards it there AND nothing listens on it (looked at over SSH); else the sentence that says why not.
    A server that cannot be looked at counts as not usable: a move must not start on a guess."""
    if not ports:
        return ""

    with session() as db:
        used = {}

        for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == server_id)):
            for x in t.forwarded_ports or []:
                if str(x).isdigit() and int(x) in ports:
                    used[int(x)] = t.name

    if used:
        return "port " + ", ".join(f"{p} (tunnel {n})" for p, n in sorted(used.items())) + " is used there"

    try:
        busy = _live_busy(server_id, ports)
    except Exception as e:      # noqa: BLE001 - SSH, a missing script, a bad answer: whatever it was, the port is not proved free
        return f"its listening ports could not be read ({str(e)[:80]})"

    return ("port " + ", ".join(str(p) for p in busy) + " already has a program listening on it") if busy else ""


def plan_ports_problem(p: dict, target_id: int) -> str:
    """(1.69.307, the owner, 2026-11-25: a move for quality was built on an Iran server and refused at the build - "port 8075 is already in use on the Iran server" - because a program of another tunnel listened on it and the panel's own record
    did not say so) '' when every port the tunnels of this plan listen on is free on this Iran server: no tunnel of the panel forwards it there AND nothing listens on it, looked at over SSH (`_ports_problem`). The ports a cut tunnel
    leaves behind (`p["drop"]`, the keys are text after the plan went through JSON) are not asked for. A server that cannot be looked at counts as not usable: a move must not start on a guess."""
    left = {int(x) for ps in (p.get("drop") or {}).values() for x in ps}
    return _ports_problem(target_id, _plan_ports(p) - left)


def _make_plan(server_id: int, move: set[int] | None, reason: str, target_id: int | None = None, strict: bool = False, defer: bool = False, exclude: frozenset = frozenset(), dns: bool = True,
               ranked: dict | None = None, known: tuple | None = None) -> dict:
    """move=None: every tunnel of the server (it is dead). Otherwise the given tunnels, widened so that the DNS stays consistent.
    `target_id`: the Iran server the operator (or the return) chose; else the one that ranks best for every moved tunnel - with the tunnels that are already on their way to a server counted against it (`with_reserved`).
    `defer` (the plans of one outage): the tunnels are ranked but the target is NOT picked - `assign_target` does it, one plan at a time, so that plans made at the same moment do not all choose the same server.
    `exclude`: Iran servers that are not candidates (a simulation of servers that are off); `dns=False`: the DNS accounts are not asked (a simulation).
    `strict` (the "Move the tunnels" button): only a server with room is a target - `room_for` (line quality, resources, tunnels on it after the move) - and every port of the moved tunnels is proved free on it
    (the panel's own tunnels there AND what listens on the server); the plan also lists the best three targets (`candidates`) and the servers left out with the reason (`skipped`).
    `ranked` / `known` (1.69.331, a part of a dead server's plan - `part_plans`): the rankings of the tunnels and the DNS records (with the tunnels each serves) as they were read a moment ago - nothing is pinged or fetched again."""
    with session() as db:
        s = db.get(Server, server_id)

        if s is None or s.role != "iran":
            raise ValueError("choose an Iran server")

        info = {"server_id": s.id, "server": s.name, "ip": s.host}

    tunnels = _tunnels_of(server_id)
    recs, dns_error = known if known is not None else _records(info["ip"], tunnels, hosts=move is not None) if dns else ([], "")       # (a whole-server move takes every record: the panels are not asked)
    all_ids = {t["id"] for t in tunnels}
    fixed = {t["id"] for t in tunnels if t.get("protected")}          # (1.69.221: a protected tunnel stays where it is, whatever the plan - and a DNS record it shares with a moved tunnel is left alone, as one that serves a tunnel that stays)
    asked = (all_ids if move is None else set(move) & all_ids) - fixed
    moved = all_ids - fixed if move is None else closure(asked, recs) - fixed
    whole = moved == all_ids
    kept = [t["name"] for t in tunnels if t["id"] in fixed and (move is None or t["id"] in move)]
    moving = [t for t in tunnels if t["id"] in moved]
    dns = [r for r in recs if not r.get("own") and (whole or (r["tunnels"] and set(r["tunnels"]) <= moved))]          # (1.69.413: the name of a node that runs on this server itself follows no move, not even a move of every tunnel)
    left = [{"fqdn": r["fqdn"], "configs": r["configs"], "tunnels": r["tunnels"], **({"own": True} if r.get("own") else {})} for r in recs if r not in dns and (r.get("own") or not whole)]
    rankings, problems, skipped, candidates = {}, [], {}, []
    ports = set().union(*(t["ports"] for t in moving)) if moving else set()
    spare: dict[int, set[int]] = spare_ports(moving, config_ports(moving, recs, info["ip"])) if move is not None and any(t.get("state") in CUT_STATES for t in moving) else {}          # (1.69.304: a whole-server plan keeps the old rule)

    target = None

    if target_id:
        with session() as db:
            ts = db.get(Server, target_id)

            if ts is None or ts.role != "iran" or not ts.enabled or ts.online is False:
                raise ValueError("the target must be an Iran server that is on")

            if ts.id == server_id:
                raise ValueError("choose another Iran server")

            target = {"id": ts.id, "name": ts.name}

        if not strict and not folders.same_pool(server_id, target["id"]):          # (1.69.286: a plan the panel makes by itself stays in the folder; the strict plan of the Move button judges it by the ranking, which is the folder's)
            raise ValueError(f"{target['name']} is in another Servers folder than {info['server']}: the tunnels are moved only inside their folder")

    if ranked is not None:          # (1.69.331: a part of a dead server's plan - its tunnels were ranked a moment ago for the whole plan)
        rankings = {t["id"]: [r for r in ranked.get(t["id"]) or [] if r["id"] not in exclude] for t in moving}
    elif strict or not target_id:
        def rank_one(t: dict) -> tuple[list[dict] | None, str]:
            from . import detect

            try:
                with detect.tolerant(bool(spare.get(t["id"]))):          # (1.69.304: only a CUT tunnel that has a port to leave behind)
                    rows = autopilot.ranking(t["id"])

                return [r for r in rows if r.get("online", True) is not False and r.get("score", 0) > 0 and r["id"] not in exclude and clash_allowed(r, t["ports"], spare.get(t["id"], set()))], ""
            except (ValueError, RuntimeError) as e:
                return None, f"{t['name']}: {str(e)[:120]}"

        with ThreadPoolExecutor(max(1, min(PARALLEL_TUNNELS, len(moving)))) as ex:          # (every tunnel is ranked by pinging its foreign server from each Iran server: a dead server of four tunnels waited four rounds of that, one after the other)
            for t, (lst, err) in zip(moving, ex.map(rank_one, moving)):
                if lst is None:
                    problems.append(err)
                else:
                    rankings[t["id"]] = lst

    if not strict:
        if not target_id and not defer:
            way = held()
            target = pick_target({tid: with_reserved(lst, way) for tid, lst in rankings.items()}) if rankings else None
    else:                                   # an explicit target (the one the operator confirmed) is judged by the same rules as an automatic one: the world may have changed since the plan was shown
        if len(rankings) < len(moving):
            rankings = {}                   # one tunnel could not be ranked: no server is proved to carry all of them

        way = held()
        rankings = {tid: with_reserved(lst, way) for tid, lst in rankings.items()}

        for lst in rankings.values():
            for c in lst:
                why = room_for(c, len(moving))

                if why:
                    skipped.setdefault(c["id"], {"name": c["name"], "why": why})

        ranked = rank_targets({tid: [c for c in lst if c["id"] not in skipped] for tid, lst in rankings.items()})

        if target:
            if not any(c["id"] == target["id"] for c in ranked):
                problems.append(f"{target['name']}: " + (skipped.get(target["id"]) or {}).get("why", "it is not one of the servers that can carry all of these tunnels"))

            ranked = [c for c in ranked if c["id"] == target["id"]]

        for c in ranked[:5]:
            freed = {x for ps in drop_for(moving, spare, c["id"]).values() for x in ps}          # (the ports a cut tunnel leaves behind there are not asked for) (1.69.350: it was called `left` and overwrote the list of records that stay behind - the story of such a move stopped with "'int' object has no attribute 'get'")
            bad = _ports_problem(c["id"], ports - freed)

            if bad:
                skipped[c["id"]] = {"name": c["name"], "why": bad}
            elif len(candidates) < 3:
                candidates.append(c)

        target = candidates[0] if candidates else None

    drop = drop_for(moving, spare, target["id"]) if target and spare else {}

    if drop:
        names = {t["id"]: t["name"] for t in moving}
        said = "; ".join(f"{names[tid]}: port {', '.join(str(x) for x in ps)}" for tid, ps in sorted(drop.items()))
        ports_note = (f"{target['name']} takes the tunnel without a port that another tunnel there already has ({said}): the tunnel is cut, it carries nothing on any port now, and no probe config dials that port on it. "
                      "The port stays with the other tunnel.")
    else:
        ports_note = ""

    if moving and not target and not defer:
        problems.append("no other Iran server can carry all of these tunnels" + (" (" + "; ".join(f"{v['name']}: {v['why']}" for v in skipped.values())[:300] + ")" if skipped else ""))

    if dns_error:
        problems.append(dns_error)

    new_ip = None

    with session() as db:
        hosts = {x.id: x.host for x in db.scalars(select(Server).where(Server.id.in_([c["id"] for c in candidates] + ([target["id"]] if target else []))))}

    if target:
        new_ip = hosts.get(target["id"])

    out = {**info, "reason": reason, "why": REASONS.get(reason, reason), "whole": whole,
           "tunnels": [{"id": t["id"], "name": t["name"]} for t in moving], "move": sorted(moved),
           "pulled": [t["name"] for t in moving if t["id"] not in asked],
           "target": ({"id": target["id"], "name": target.get("name"), "ip": new_ip} if target else None),
           "dns": [{**{k: v for k, v in r.items() if k != "tunnels"}, "serves": list(r.get("tunnels") or [])} for r in dns], "left_alone": left,
           "dns_error": dns_error, "problems": problems, "made_at": int(time.time())}

    if kept:
        out["protected"] = kept

    if drop:
        out["drop"] = drop
        out["ports_note"] = ports_note

    if defer:
        out["_rankings"] = rankings

    if strict:
        out["candidates"] = [{"id": c["id"], "name": c["name"], "ip": hosts.get(c["id"]), "reason": c.get("reason", ""), "quality": c.get("quality"), "resources": c.get("resources"), "tunnels": c.get("tunnels")} for c in candidates]
        out["skipped"] = list(skipped.values())

    return out


def plan_for(server_id: int) -> dict:
    """What a failover of a dead Iran server would do: every tunnel, every record that carries its address."""
    return _make_plan(server_id, None, "down")


def plan_dead(server_id: int) -> dict:
    """Phase one of the plan of a dead server in an outage (the Doctor makes it for every dead server at the same time): all of `plan_for` except the target, which `assign_target` picks next, one plan at a time."""
    return _make_plan(server_id, None, "down", defer=True, exclude=bad_targets() | avoid_targets(server_id))


def simulate(off_ids: list[int]) -> dict:
    """What the Doctor would do if these Iran servers were all off at the same moment (1.69.230; read-only: nothing is built, no DNS account is asked, nothing is saved). The servers are taken busiest first, as in a real outage, and each plan sees the
    tunnels the plans before it sent to a server (`assign_target`): the answer shows how the load would be spread, which dead server finds no room, and how many tunnels each server that is left would carry at the end.
    (1.69.331) A server whose tunnels cannot all go to one server shows what would still move (`parts`: tunnels -> target) and what would stay (`stay`); it is `stuck` only when nothing of it can move."""
    off = {int(x) for x in off_ids}

    with session() as db:
        iran = {x.id: (x.name, x.online is not False) for x in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True)))}
        load: dict[int, int] = {}

        for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))):
            load[t.iran_server_id] = load.get(t.iran_server_id, 0) + 1

    book: dict = {}
    rows, after = [], {sid: load.get(sid, 0) for sid, (_, on) in iran.items() if on and sid not in off}

    for sid in sorted(off & set(iran), key=lambda x: -load.get(x, 0)):
        if not load.get(sid):
            rows.append({"server": iran[sid][0], "tunnels": [], "target": None, "problems": []})
            continue

        try:
            p = _make_plan(sid, None, "down", defer=True, exclude=frozenset(off), dns=False)
            rk = dict(p.get("_rankings") or {})
            p = assign_target(p, book)
        except (ValueError, RuntimeError) as e:
            rows.append({"server": iran[sid][0], "tunnels": [f"{load[sid]} tunnel(s)"], "target": None, "problems": [str(e)[:160]]})
            continue

        tid = (p.get("target") or {}).get("id")
        row = {"server": iran[sid][0], "tunnels": [t["name"] for t in p["tunnels"]], "target": (p.get("target") or {}).get("name"), "problems": p["problems"]}

        if tid:
            after[tid] = after.get(tid, 0) + len(p["tunnels"])
        elif len(p["tunnels"]) > 1 and any(rk.values()):          # (1.69.331: what `part_plans` would do - without the DNS, so every tunnel is a group of its own)
            names = {t["id"]: t["name"] for t in p["tunnels"]}
            sets, stay = split_groups([{t["id"]} for t in p["tunnels"]], rk)
            row["parts"], row["stay"] = [], [names[x] for x in stay]

            for ids in sets:
                q = assign_target({"server_id": sid, "tunnels": [t for t in p["tunnels"] if t["id"] in ids], "problems": [], "_rankings": {x: rk[x] for x in ids}}, book)

                if q.get("target"):
                    after[q["target"]["id"]] = after.get(q["target"]["id"], 0) + len(ids)
                    row["parts"].append({"tunnels": [names[x] for x in sorted(ids)], "target": q["target"]["name"]})
                else:
                    row["stay"] += [names[x] for x in sorted(ids)]

        rows.append(row)

    return {"off": sorted(iran[x][0] for x in off & set(iran)), "moves": rows, "load_after": {iran[sid][0]: n for sid, n in sorted(after.items())},
            "stuck": [r["server"] for r in rows if r["tunnels"] and not r["target"] and not r.get("parts")]}


def route_plan(tunnel_id: int, cause: str = "route_cut") -> dict:
    """What a failover for a route problem would do: this tunnel and the other broken tunnels of its Iran server, with the records
    that serve only them."""
    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None:
            raise ValueError("tunnel not found")

        sid = t.iran_server_id

    broken = {x["id"] for x in _tunnels_of(sid) if x["state"] != "up"} | {tunnel_id}
    return _make_plan(sid, broken, cause if cause in REASONS else "route_cut")


def move_blocked() -> str:
    """'' when the "Move the tunnels" button may run, else the sentence that says why not (the move changes DNS records, so it needs the failover license and a DNS account)."""
    from . import license

    if not ENABLED:
        return "the DNS failover is switched off"

    if not license.has("failover"):
        return "moving tunnels together with their DNS records needs the failover license (Settings → About → License)"

    if get_settings().read_only:
        return "the panel is read-only"

    if not dnsprov.accounts():
        return "no DNS account is saved (Tunnels → CDN → Add account): the DNS records could not follow the tunnels"

    return ""


def server_of(tunnel_id: int) -> int:
    """The Iran server a tunnel runs on."""
    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None:
            raise ValueError("tunnel not found")

        return t.iran_server_id


def move_plan(server_id: int, target_id: int | None = None, tunnels: list[int] | None = None) -> dict:
    """What the "Move…" button would do (nothing is changed): the tunnels - EVERY tunnel of the Iran server, or only `tunnels` (the one of the tunnel menu, plus the ones that share a DNS record with it) -
    go to the best Iran server that has the room (`room_for`) and free ports, and every DNS record that serves only the moved tunnels - in whichever account - follows. `blocked` says why the button
    cannot run (license, DNS account, read-only), `candidates` are the best targets."""
    p = _make_plan(server_id, set(tunnels) if tunnels else None, "manual", target_id=target_id, strict=True)
    p["blocked"] = move_blocked()
    return p


def move_server(server_id: int, target_id: int, expect: list[int] | None = None, tunnels: list[int] | None = None) -> int:
    """Run the move the operator confirmed: the plan is made again NOW (the world may have changed since the confirm), and it runs only when it is still the same - the same tunnels, the target still
    has room and free ports. The new tunnels are built and checked first, the DNS follows, the old ones go after the TTL (`_work`). Returns the repair story id."""
    why = move_blocked()

    if why:
        raise ValueError(why)

    p = move_plan(server_id, target_id, tunnels)

    if not p["tunnels"]:
        if p.get("protected"):
            raise ValueError(f"{', '.join(p['protected'])} {'is' if len(p['protected']) == 1 else 'are'} protected: never moved. Turn the protection off in the tunnel's menu first")

        raise ValueError(f"{p['server']} carries no tunnel: nothing to move" if not tunnels else f"this tunnel is not an enabled tunnel of {p['server']}: nothing to move")

    if not p["target"]:
        raise ValueError("no Iran server can take these tunnels now: " + "; ".join(p["problems"])[:300])

    if p["dns_error"]:
        raise ValueError(f"a DNS account did not answer or the hosts of a panel could not be read ({p['dns_error'][:200]}): the records could not be matched to the tunnels, so they could not follow them - fix the account (Tunnels → CDN) or the panel and try again")

    if expect is not None and set(expect) != set(p["move"]):
        raise ValueError("the tunnels of this server changed since you looked: look at the plan again")

    p["id"] = f"{server_id}-{int(time.time())}"
    return run_plan(p)


# ------------------------------------------------------------------ state: the pending plans, history, DNS changes, who has been offline since when
def _state() -> dict:
    s = st.get("failover")
    s.setdefault("seen", {})
    s.setdefault("pending", [])
    s.setdefault("history", [])
    s.setdefault("dns_log", [])
    s.setdefault("tried", {})
    s.setdefault("bad", {})
    s.setdefault("avoid", {})
    s.setdefault("finish", [])
    s.setdefault("temp", [])
    return s


def _save(s: dict) -> None:
    st.put("failover", {"seen": s["seen"], "pending": s["pending"], "history": s["history"][-30:], "dns_log": s["dns_log"][-100:], "tried": s.get("tried") or {}, "bad": s.get("bad") or {}, "avoid": s.get("avoid") or {}})


def state() -> dict:
    from . import doctor

    s = _state()
    return {"mode": doctor.mode(), "can_move": doctor.can_move(), "confirm_minutes": off_wait(wait_conf(), False) // 60, "temp_minutes": temp_for() // 60, "pending": s["pending"], "history": list(reversed(s["history"]))[:15],
            "dns_log": list(reversed(s["dns_log"]))[:50]}


def _need_of(text: str) -> str:
    """Pure (1.69.429): the short Persian line (services/needfa.py) of a notice that needs the owner, "" for one that does not - an Iran server that is off with no room for its tunnels, configs that are still down after
    a move and the Doctor's second look, a move the Doctor could not finish ("⚠ Doctor: <server> …"). The moves it finished ("✅ …", "🔶 …") need nothing from him."""
    import re

    m = re.match(r"⚠ Iran server (\S+) .*no healthy Iran server can carry its (\d+) tunnel", text)

    if m:
        return needfa.no_room(m.group(1), int(m.group(2)))

    m = re.match(r"⚠ After the move of (\S+) → .*?still down: (.+?)\. Look at them", text)

    if m:
        return needfa.after_move(m.group(1), len([x for x in m.group(2).split(",") if x.strip()]))

    m = re.match(r"⚠ Doctor: ([^\s:(]+)", text)
    return needfa.move_trouble(m.group(1)) if m else ""


def _notice(text: str) -> None:
    try:
        telegram.notice(text, _need_of(text))
    except Exception:   # a Telegram problem must never stop a failover
        log.warning("failover notice not sent", exc_info=True)


def _quiet(text: str) -> None:
    """What was done with DNS records - by hand in the panel, put back, or moved after an outage - is kept in the DNS log and the Events page, and NOT sent to Telegram: only outages go there (the owner, 2026-10-23:
    sixteen "edit by hand" messages in a row after he moved the records of a domain to a new address)."""
    log.info("DNS change (not sent to Telegram): %s", text[:200])


def _describe(p: dict) -> str:
    names = ", ".join(t["name"] for t in p["tunnels"]) or "no tunnel"
    tgt = p.get("target")
    return (f"move {len(p['tunnels'])} tunnel(s) ({names}) to {tgt['name'] if tgt else '—'} and point {len(p['dns'])} DNS record(s)"
            f" ({', '.join(d['fqdn'] for d in p['dns']) or 'none'}) at {tgt['ip'] if tgt else '—'}")


def _did_something(h: dict) -> bool:
    """A finished failover that moved a tunnel, found one already taken by another move, or ended well. A record without the counts (an old one) is counted as done, as it always was."""
    if "moved" not in h:
        return True

    return bool(h.get("moved") or h.get("gone") or h.get("ok"))


def _left_behind(h: dict) -> bool:
    """(1.69.361, the owner, 2026-12-19: a failover of a dead Iran server moved two of its three tunnels and the third stayed down for six hours: the six hours below stood for the whole server) A failover that moved some tunnels
    but left others on the dead server (a build failed). Those are tried again like a failover that moved nothing: after a minute, on ANOTHER target (`avoid_targets`)."""
    return int(h.get("left") or 0) > 0


RETRY_STEPS = (60, 120, 240, 480, 600)       # (1.69.261) a failover of a dead server that moved NOTHING is tried again after ONE minute - on another target: the one that took nothing is left out (it was six hours of nothing: 2026-11-13) - then after 2, 4, 8 and at most 10 minutes (counted over six hours). The FIRST move of a server that went off waits OFF_WAIT (five minutes since 1.69.342).
BAD_TARGET_TTL = 7200     # an Iran server that took not one tunnel of a failover, or cannot be pushed a file, is not picked as a target for this long
PUSH_OK_TTL = 300         # the answer of the push probe is kept this long (a bad one: PUSH_BAD_TTL)
PUSH_BAD_TTL = 120
PUSH_CHECK = True         # the push probe before a move (tests switch it off: it needs SSH; tests/test_move_resilience.py turns it on with a stub)
_PUSH: dict[int, tuple[bool, str, float]] = {}


def _busy(s: dict, sid: int, now: int) -> bool:
    """A failover of this server that DID something ran in the last 6 hours (or a plan still waits) - unless its tunnels have gone BACK to it since (1.69.230: a server that came back, got its tunnels again and went off a second
    time was not replaced for six hours). A failover that did nothing (1.69.260) holds the next try back for a minute first (RETRY_STEPS: longer after each one that fails again, at most ten minutes) - it never stops trying."""
    if any(p["server_id"] == sid and p.get("reason") != "replace" for p in s["pending"]):
        return True

    mine = [h for h in s["history"] if h["server_id"] == sid and h.get("reason") == "down" and now - h["at"] < 6 * 3600 and not h.get("part") and h.get("temp") != "returned"]          # (1.69.331: a PART that moved leaves tunnels behind: they are looked at again every RETRY_NO_TARGET)
    last = max((h["at"] for h in mine if _did_something(h) and not _left_behind(h)), default=0)
    back = max((h["at"] for h in s["history"] if h.get("reason") == "return" and (h.get("target") or {}).get("id") == sid), default=0)
    fails = [h["at"] for h in mine if not _did_something(h) or _left_behind(h)]
    return bool(last) and back < last or bool(fails) and now - max(fails) < RETRY_STEPS[min(len(fails), len(RETRY_STEPS)) - 1]


def bad_targets(now: float | None = None) -> frozenset:
    """The Iran servers that are not a target now: a failover moved nothing to them lately, or the panel cannot push a file to them."""
    now = time.time() if now is None else now

    with _STATE_LOCK:
        bad = dict(_state().get("bad") or {})

    return frozenset(int(k) for k, v in bad.items() if now - float((v or {}).get("at") or 0) < BAD_TARGET_TTL)


def avoid_targets(server_id: int, now: float | None = None) -> frozenset:
    """(1.69.361) The Iran servers that a failover of THIS dead server built a tunnel on and left another one behind (the build of the rest failed there: for one foreign server GRE is filtered towards it, a port is taken ...):
    the retry for what was left does not pick them again. Kept for BAD_TARGET_TTL; only for this server - the others may still use that target."""
    now = time.time() if now is None else now

    with _STATE_LOCK:
        mine = dict((_state().get("avoid") or {}).get(str(server_id)) or {})

    return frozenset(int(k) for k, at in mine.items() if now - float(at or 0) < BAD_TARGET_TTL)


def mark_avoid(server_id: int, target_id: int, now: float | None = None) -> None:
    with _STATE_LOCK:
        s = _state()
        s.setdefault("avoid", {}).setdefault(str(server_id), {})[str(target_id)] = int(time.time() if now is None else now)
        _save(s)


def clear_avoid(server_id: int) -> None:
    with _STATE_LOCK:
        s = _state()

        if (s.get("avoid") or {}).pop(str(server_id), None) is not None:
            _save(s)


def mark_bad_target(target_id: int, why: str, now: float | None = None) -> None:
    with _STATE_LOCK:
        s = _state()
        s.setdefault("bad", {})[str(target_id)] = {"at": int(time.time() if now is None else now), "why": str(why)[:200]}
        _save(s)


def clear_bad_target(target_id: int) -> None:
    with _STATE_LOCK:
        s = _state()

        if s.get("bad", {}).pop(str(target_id), None) is not None:
            _save(s)


def target_pushable(target_id: int, now: float | None = None) -> tuple[bool, str]:
    """Can the panel push a file to this Iran server? (1.69.260: a build copies binaries there; on 2026-11-13 the server picked for a dead server's tunnels answered every command and stalled every copy, and the
    move failed three times in a row on it.) A 1 MB push through `ssh.push_probe` - direct, then through a jump server; the answer is kept for a few minutes. (True, how) or (False, why)."""
    now = time.time() if now is None else now
    hit = _PUSH.get(target_id)

    if hit is not None and now - hit[2] < (PUSH_OK_TTL if hit[0] else PUSH_BAD_TTL):
        return hit[0], hit[1]

    with session() as db:
        row = db.get(Server, target_id)
        node = Node(row.host, row.ssh_user, row.ssh_port) if row is not None else None

    if node is None:
        return False, "it is not in the list any more"

    try:
        via = push_probe(node)
        res = (True, f"through {via}" if via else "direct")
    except SSHError as e:
        res = (False, f"the panel cannot push a file to it: {str(e)[:100]}")

    _PUSH[target_id] = (res[0], res[1], now)
    return res


def _vet_target(p: dict, sid: int) -> dict:
    """The target of a dead server's plan must take a file (a build puts its binaries there): when it cannot, it is marked, its reservation given back and the plan made again without it - up to three servers."""
    for _ in range(3):
        t = p.get("target")

        if not t or not PUSH_CHECK:
            return p

        ok, why = target_pushable(t["id"])

        if ok:
            return p

        mark_bad_target(t["id"], why)
        release(p)
        log.warning("failover: %s is not a target for %s: %s", t.get("name"), p.get("server"), why)

        with session() as db:
            emit(db, "warn", "actions", f"Doctor: {t.get('name')} cannot take the tunnels of {p.get('server')} ({why}); another Iran server is tried.", p.get("server"))

        try:
            p = assign_target(plan_dead(sid))
        except (ValueError, RuntimeError):
            log.warning("failover: plan again for %s failed", p.get("server"), exc_info=True)
            return {**p, "target": None, "problems": [*p.get("problems", []), f"{t.get('name')}: {why}"]}

        p["problems"] = [*p.get("problems", []), f"{t.get('name')}: {why}"]

    return p


def part_plans(p: dict, rankings: dict[int, list[dict]], sid: int, where: dict | None = None) -> tuple[list[dict], list[dict]]:
    """(1.69.331) No Iran server can carry ALL the tunnels of this dead server (`p`: its whole plan, without a target; `rankings` as `plan_dead` made them): the plans of the parts that CAN move - each one a plan like a route
    plan (its tunnels, the DNS records that serve only them, a target `assign_target` picked and reserved and that takes a file) - and the tunnels that stay, each with the reason: ([plans], [{"id", "name", "why"}]).
    Nothing is pinged again (the rankings of the whole plan are used); the DNS accounts and the hosts of the panels are read once, because here the records must know which tunnel they serve.
    ([], []) when nothing can move or the server has one tunnel only.
    (1.69.342) `where` ({tunnel id: (location, foreign server id)}, given when the server carries tunnels of two servers of one location): the tunnels are parted so that those twins go to different Iran servers
    (`apart_buckets`), and a part does not take the server a twin of it has just been sent to - unless no other server can take it: up on the same server is better than down."""
    names = {t["id"]: t["name"] for t in p.get("tunnels") or []}
    bad = bad_targets() | avoid_targets(sid)
    live = {tid: [c for c in rankings.get(tid) or [] if c["id"] not in bad] for tid in names}

    if len(names) < 2 or not any(live.values()):
        return [], []

    known = _records(p["ip"], _tunnels_of(sid))
    groups = move_groups(list(names), known[0])

    if where:
        sets, stay_ids = [], []

        for bucket in apart_buckets(groups, where):
            got, left = split_groups(bucket, live)
            sets += got
            stay_ids += left

        stay_ids.sort()
    else:
        sets, stay_ids = split_groups(groups, live)

    why = {tid: "no other Iran server reaches its foreign server" if not live[tid] else "no Iran server can take it together with the tunnels that share its DNS record" for tid in stay_ids}
    parts: list[dict] = []
    went: list[tuple[set[int], int]] = []          # (1.69.342) the parts that have a target already: (their tunnels, that Iran server)

    try:
        for ids in sets:
            q: dict = {}
            shun = frozenset(tg for other, tg in went if twins(ids, other, where)) if where else frozenset()

            for avoid in ((shun, frozenset()) if shun else (frozenset(),)):
                for _ in range(3):
                    q = assign_target(_make_plan(sid, set(ids), "down", defer=True, exclude=bad_targets() | avoid_targets(sid) | avoid, ranked=live, known=known))
                    t = q.get("target")

                    if not t or not PUSH_CHECK:
                        break

                    ok, said = target_pushable(t["id"])

                    if ok:
                        break

                    mark_bad_target(t["id"], said)          # (as `_vet_target`: a server that cannot be pushed a file only ever fails the build)
                    release(q)
                    q["target"] = None

                if q.get("target"):
                    break

                release(q)

            if q.get("target") and q.get("tunnels"):
                parts.append(q)
                went.append((set(ids), q["target"]["id"]))
            else:
                release(q)
                why.update({tid: "the Iran server that could take it cannot be used right now" for tid in ids})
    except BaseException:
        for q in parts:
            release(q)

        raise

    return parts, [{"id": tid, "name": names[tid], "why": w} for tid, w in why.items()]


def run_parts(parts: list[dict]) -> int:
    """(1.69.331) Start the parts of a dead server's plan (`part_plans`) as ONE story, one part after the other: one story per server, as for a whole plan, so that the next round cannot plan the same tunnels again while it runs.
    Returns the repair story id."""
    if not parts or any(not q.get("target") for q in parts):
        raise ValueError("there is no replacement server for this plan")

    if len(parts) == 1:
        return run_plan(parts[0])

    autopilot.mass_begin()

    try:
        return autopilot._start(f"failover {parts[0]['server']}", _run_parts, parts, action="move")
    except BaseException:
        autopilot.mass_end()
        raise


def _run_parts(aid: int, parts: list[dict]) -> bool:
    oks: list[bool] = []
    _HOLD.items = held = []                            # (1.69.345) the temporary tunnels of every part are built first; the ten minutes of all of them are watched together afterwards

    try:
        for q in parts:
            try:
                oks.append(bool(_work(aid, q, finish=False)))
            except (ValueError, RuntimeError) as e:
                autopilot._say(aid, f"This part stopped: {str(e)[:200]}")
                oks.append(False)
            finally:
                release(q)

        _HOLD.items = None

        if held:
            oks += _temp_ends(aid, held)

        autopilot._say(aid, "Done." if all(oks) else "Done with problems: look at the lines above.", done=True, ok=all(oks))
        return all(oks)
    finally:
        _HOLD.items = None

        for q in parts:
            release(q)                                 # (whatever happened, the tunnels on their way are not counted any more)

        autopilot.mass_end()


RETRY_NO_TARGET = 120     # a dead server whose tunnels found no target is looked at again after this long (it was ten minutes: with half the servers off, the first plans leave a server with room later)
CUT_WAIT = 60             # (1.69.345, the owner, 2026-12-07: "do not wait five minutes: wait one minute, then build a temporary tunnel" - the time before the TEMPORARY tunnels, see TEMP_FOR; it was 300 for two versions) (1.69.343, the owner, 2026-12-06, asked whether a server that is on but cut off should wait as long as one that is off: "yes, five minutes"; it was 60) an Iran server that is ON but cut off (cut from abroad: the pulse says the panel's host cannot connect to it; or (1.69.292) cut off in itself: see `is_netcut`) whose tunnels are down is replaced after this many seconds - the cut must hold for all of them: a server that is fine again inside the time keeps its tunnels and the clock starts over (until 1.69.342 - the owner, 2026-11-21: "if it is not on again within a minute, move the tunnels - do not test tunnels against a dead server")
CUT_SHARE = 0.5           # ... (the owner, 2026-11-04: "when the routes of the Iran servers are closed the Doctor must replace one quickly - uptime matters to us"; a server that is off waits `server_minutes`)
CUT_WHY = "the server is cut from abroad (it is on, only Iran sees it) and its tunnels are down"
NETCUT_WHY = "the server is on, but its own network is cut off (it reaches neither the internet nor the foreign servers) and its tunnels are down"
NETCUT_FLEET = 3          # (1.69.292) when this many Iran servers are cut off at the same moment, and BLIND_SHARE of them, it is the country's line, not their fault: nothing moves for it
OFF_WAIT = 60             # (1.69.345, the owner, 2026-12-07: one minute again, and the tunnels built then are TEMPORARY - see TEMP_FOR; it was 300 for three versions) (1.69.342, the owner, 2026-12-06, after an Iran server that was off for two minutes had its tunnels moved 79 seconds into it: "when an Iran server goes off the Doctor must wait five minutes at least, then start the move to another Iran server") an Iran server that is OFF (the pulse: two misses in a row, and nobody inside Iran sees it) is replaced after this many seconds AT LEAST. It was 60 since 1.69.215 (the owner, 2026-11-04: "replace it at once"). `server_minutes` of the Doctor's page counts when it asks for MORE.
BLIND_MIN = 4             # when this many servers - and BLIND_SHARE of all of them - are off at the same moment it is the panel's own network, not their fault (`panel_blind`; since 1.69.342 the waiting time is the same five minutes at least either way)
BLIND_SHARE = 0.6
TEMP_FOR = 600            # (1.69.345, the owner, 2026-12-07: "wait one minute, then build a temporary tunnel; if the old tunnel is not back within ten minutes remove the old one, if it is back within ten minutes remove the new one and the old one carries on") the old tunnels of an Iran server that went off are KEPT this long after the cut (`temp_minutes` of the Doctor's settings; 0: moved for good at once, as it was until 1.69.344)
TEMP_HOLD = 60            # ... "back" means: the server is on (not cut off) and every one of those old tunnels has been up again for this long
TEMP_SLACK = 120          # ... a server that is on again when the time is over, its tunnels not yet up for TEMP_HOLD, gets this much longer
TEMP_POLL = 10            # the watch looks this often
_TEMPING: set[str] = set()            # the plans whose temporary tunnels are watched by THIS process: a record nobody watches was cut short by a restart of the panel (`resume_temp`)
_TEMP_UNDO = threading.Lock()
_HOLD = threading.local()             # (`_run_parts`) the parts of one server are built one after the other and their temporary tunnels are watched together afterwards


def is_cut(server) -> bool:
    """An Iran server that is on but cut from abroad: the pulse's note says the panel's host cannot connect to it although somebody inside Iran sees it. Its tunnels that the foreign servers dial into are down."""
    from . import pulse

    return getattr(server, "online", None) is True and str(getattr(server, "last_error", "") or "").startswith(pulse.IRAN_ONLY)


def is_netcut(server) -> bool:
    """(1.69.292) An Iran server that the panel CAN reach (it is on) whose own network is cut off: its latest look (the round of five minutes, or the quick look the first down tunnel earned) says the internet anchors and the foreign
    servers are lost. Its tunnels cannot work through it - the panel's host sees nothing wrong with it, which is why it was not found before."""
    from . import netwatch

    return getattr(server, "online", None) is True and netwatch.is_netcut((getattr(server, "extra", None) or {}).get("net"), time.time())


def panel_blind(total: int, off: int) -> bool:
    """Pure: is the panel itself the one that cannot see? `off` of the `total` servers are off at the same moment - when that is most of them (and at least BLIND_MIN) it is the panel's own network."""
    return total > 0 and off >= BLIND_MIN and off / total >= BLIND_SHARE


def off_wait(configured: int, blind: bool) -> int:
    """Pure: how long an Iran server that is off waits before the Doctor acts for its tunnels: OFF_WAIT (one minute) at least, and the `wait_minutes` of the Doctor's page when that is longer. A server that answers again inside the
    time keeps its tunnels (the clock starts over). `blind` (most servers off at the same moment: the panel's own network) does not change the time."""
    return max(int(configured), OFF_WAIT)


def wait_conf() -> int:
    """(1.69.345) The seconds the Doctor's page asks for before it acts for a dead or cut-off Iran server (`wait_minutes`, one minute when nothing is saved). `server_minutes`, the older field, is no longer read: the
    owner's saved value was from the time it was ignored."""
    try:
        return max(1, int(st.get("repair").get("wait_minutes") or 1)) * 60
    except (TypeError, ValueError):
        return 60


def temp_for() -> int:
    """(1.69.345) The seconds the old tunnels of a dead Iran server are kept, counted from the cut, while temporary tunnels carry the users (`temp_minutes`; 0 = the tunnels are moved for good at once)."""
    try:
        return max(0, int(st.get("repair").get("temp_minutes", TEMP_FOR // 60))) * 60
    except (TypeError, ValueError):
        return TEMP_FOR


# ------------------------------------------------------------------ the job: dead servers (run by the Doctor in mode "move")
_CHECKING = threading.Lock()


FOLLOW_AFTER = 240      # the configs that ride a moved name are looked at this long after its record changed (the TTL is 2 minutes) ...
FOLLOW_AGAIN = 300      # ... and once more after this long when some were still down
_FOLLOW: list[dict] = []
_FOLLOW_LOCK = threading.Lock()


def _follow_later(p: dict, done_dns: list[dict]) -> None:
    """Remember the names a failover moved: `follow_up` looks at the configs behind them."""
    names = [str(d.get("fqdn") or "").lower() for d in done_dns if d.get("fqdn")]

    if names and p.get("target"):
        with _FOLLOW_LOCK:
            _FOLLOW.append({"due": time.time() + FOLLOW_AFTER, "server": p["server"], "target": p["target"]["name"], "names": names, "looks": 0})


def follow_up(now: float | None = None) -> None:
    """The result of a failover (1.69.230, the owner: "the Doctor must always keep its eye on the configs"): some minutes after the DNS records of a dead server moved, the configs whose address is one of those names are looked at -
    how many connect, which do not - and an event says so (Telegram too when some are down). Some still down: one more look later. It changes nothing; a config that stays down is the DNS heal's, the tunnel checks' and the repair's."""
    now = time.time() if now is None else now

    with _FOLLOW_LOCK:
        due = [f for f in _FOLLOW if f["due"] <= now]

        for f in due:
            _FOLLOW.remove(f)

    for f in due:
        with session() as db:
            rows = [(c.name, c.status) for c in db.scalars(select(Config)) if str((c.meta or {}).get("address", "")).lower() in f["names"]]

        if not rows:
            continue                                   # (no config rides these names: nothing to say)

        down = sorted(n for n, status in rows if status == "down")
        text = f"After the move of {f['server']} → {f['target']}: {len(rows) - len(down)} of {len(rows)} configs behind {', '.join(f['names'][:4])}{'…' if len(f['names']) > 4 else ''} connect" + (f"; still down: {', '.join(down[:8])}" if down else "") + "."

        with session() as db:
            emit(db, "warn" if down else "ok", "actions", f"Doctor: {text}", f["server"])

        if down:
            _notice("⚠ " + text + (" The Doctor looks again in 5 minutes." if f["looks"] < 1 else " Look at them: the tunnels, the node and the DNS name."))

            if f["looks"] < 1:
                with _FOLLOW_LOCK:
                    _FOLLOW.append({**f, "looks": f["looks"] + 1, "due": now + FOLLOW_AGAIN})


TIDY_EVERY = 600         # (1.69.243) the names of tunnels that run on another Iran server than the one in their name are put right this often ...
_TIDY_AT = [0.0]


def tidy_names(now: float | None = None) -> list[str]:
    """(1.69.243, the owner, 2026-11-07, tunnels moved to another Iran node that still carried the old node's name: "when a tunnel changes, its name must change too"): a move renames the tunnel it moves (`builder.follow_move`); this
    is the same for the tunnels that were moved before - at most `builder.TIDY_MAX` in a round, never while a failover runs or waits, never in a read-only panel. Returns what it renamed."""
    now = time.time() if now is None else now

    if now - _TIDY_AT[0] < TIDY_EVERY or get_settings().read_only:
        return []

    _TIDY_AT[0] = now

    if autopilot.quiet_now() or _state()["pending"]:
        return []

    from . import builder

    done = builder.tidy_names()

    for line in done:
        log.info("tunnel name put right: %s", line)

    return done


def tick() -> None:
    """The job of its own (every 10 seconds, 1.69.230): the dead servers are looked at without waiting for the Doctor's round of a minute - a server that is off, or on but cut off, is replaced when its waiting time is over (five minutes since 1.69.342 / 1.69.343), not up to a minute after that;
    and the result of a failover that ended is looked at (read-only, whatever the Doctor's mode)."""
    from . import doctor

    try:
        follow_up()
    except Exception:
        log.exception("failover: the look at the configs after a move")

    try:
        tidy_names()
    except (SQLAlchemyError, ValueError, RuntimeError):
        log.exception("failover: the names of the moved tunnels")

    if doctor.mode() == "off" or not doctor.can_move():
        return

    try:
        from . import netwatch

        netwatch.look_suspects()          # (1.69.292: a tunnel that is down earns its Iran server a quick look at its own network - the verdict is there in seconds)
    except Exception:
        log.exception("failover: the quick look at the Iran servers")

    check()


def check() -> None:
    """Every Iran server that has been off for OFF_WAIT seconds (one minute; `wait_minutes` when that is longer) gets its tunnels moved (1.69.345: as TEMPORARY tunnels first, see `_temp_tail`) - ALL of them at the same moment (1.69.230, the owner, 2026-11-05: "two or three servers
    off together, or half of them: after a minute start every move at once, not one by one"): the plans are made at the same time, the targets are picked one plan after the other with the tunnels already on their way counted against a server
    (the load is spread, and with two servers left both carry their share), and every plan runs in a story of its own, its tunnels at the same time too."""
    if not enabled() or get_settings().read_only:
        return

    if not _CHECKING.acquire(blocking=False):
        return                                 # another round is planning right now

    try:
        _check()
    finally:
        _CHECKING.release()


def _check() -> None:
    now = int(time.time())
    configured = wait_conf()
    hold = temp_for()                          # (1.69.345) the old tunnels are kept this long after the cut; 0: moved for good at once

    with session() as db:
        down = {x.id: x.name for x in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True), Server.online.is_(False)))}
        everyone = [x.online for x in db.scalars(select(Server).where(Server.enabled.is_(True)))]
        blind = panel_blind(len(everyone), sum(1 for o in everyone if o is False))
        load, bad = {}, {}

        for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))):
            load[t.iran_server_id] = load.get(t.iran_server_id, 0) + 1

            if t.state != "up":
                bad[t.iran_server_id] = bad.get(t.iran_server_id, 0) + 1

        iran_on = list(db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True), Server.online.is_(True))))
        cut = {x.id: x.name for x in iran_on if is_cut(x) and load.get(x.id) and bad.get(x.id, 0) / load[x.id] >= CUT_SHARE}          # (on, cut from abroad AND its tunnels are down: a server only the panel cannot reach, whose tunnels carry, is left alone)
        netcut = {x.id: x.name for x in iran_on if x.id not in cut and load.get(x.id) and bad.get(x.id, 0) >= 1 and is_netcut(x)}          # (1.69.292: on, and its OWN network is cut off, and a tunnel of it is down)

        if len(netcut) >= NETCUT_FLEET and len(netcut) / max(len(iran_on), 1) >= BLIND_SHARE:
            netcut = {}                    # (most Iran servers are cut together: the line of the country - there is nowhere to move to)

        cut.update(netcut)
        down.update(cut)

    wait = off_wait(configured, blind)
    cut_wait = max(configured, CUT_WAIT)
    due: list[tuple[int, str, int]] = []       # the servers whose waiting time is over, the one with the most tunnels first

    with _STATE_LOCK:
        s = _state()
        temping = {int(x.get("server_id") or 0) for x in s.get("temp") or []}          # (1.69.345) the servers whose temporary tunnels are being watched: their old tunnels are still on them, on purpose
        stale = [sid for sid in s["seen"] if int(sid) not in down]

        for sid in stale:
            s["seen"].pop(sid)                 # it answered again: the clock starts over
            s.setdefault("tried", {}).pop(sid, None)

        changed = bool(stale)                  # a forgotten entry must be saved too, or the next outage would skip the waiting time

        for sid, name in sorted(down.items(), key=lambda kv: -load.get(kv[0], 0)):
            since = s["seen"].setdefault(str(sid), now)
            changed = changed or since == now

            if load.get(sid) and now - since < (cut_wait if sid in cut else wait) + 120 and not _busy(s, sid, now):
                autopilot.mass_note(180)       # (a server that carries tunnels is off: from the first look the Doctor's own affairs wait - surveys, speed tests, sweeps, updates - and the configs come first)

            if now - since < (cut_wait if sid in cut else wait) or _busy(s, sid, now) or not load.get(sid) or now - int(s.setdefault("tried", {}).get(str(sid), 0)) < RETRY_NO_TARGET or sid in temping:
                continue

            due.append((sid, name, since))

        if changed:
            _save(s)

    if not due:
        return

    def plan_one(item: tuple[int, str, int]) -> dict | None:
        try:
            return plan_dead(item[0])
        except (ValueError, RuntimeError):
            log.warning("failover plan for %s failed", item[1], exc_info=True)
            return None

    with ThreadPoolExecutor(max(1, min(PLAN_THREADS, len(due)))) as ex:          # (the slow part - every tunnel's foreign server is pinged from each Iran server - is done for all of them at the same time)
        plans = list(ex.map(plan_one, due))

    for (sid, name, since), p in zip(due, plans):
        if p is None:
            continue

        rk = dict(p.get("_rankings") or {})    # (1.69.331: kept for the parts, when no server can carry everything)
        where = _places([t["id"] for t in p["tunnels"]]) if rk and len(p["tunnels"]) > 1 else {}
        apart = len(apart_buckets([{tid} for tid in sorted(where)], where)) > 1 and f"failover {name}" not in autopilot._BUSY          # (1.69.342) it carried tunnels of two servers of one location: they go to different Iran servers
        parts, stay = [], []

        if apart:
            try:
                parts, stay = part_plans(p, rk, sid, where)
            except Exception:
                log.exception("failover: the tunnels of %s could not be parted", name)

            if len({q["target"]["id"] for q in parts}) < 2:          # (one Iran server only can take them, or a DNS record ties the twins: the plan as a whole, as before - up on one server is better than down)
                for q in parts:
                    release(q)

                parts, stay, apart = [], [], False

        if apart:
            p.pop("_rankings", None)
        else:
            p = assign_target(p)                   # (instant: one plan after the other, so that the second one sees what the first one took)
            p = _vet_target(p, sid)                # (1.69.260: the server that cannot be pushed a file is left out, another one is picked)

        p["id"] = f"{sid}-{now}"
        p["down_since"] = since

        if hold:
            p["temp_until"] = since + hold     # (1.69.345) the tunnels built now are temporary until then

        tnote = (f" The new tunnels are TEMPORARY: the old ones are kept until {_hm(since + hold)} - when the server is back by then they carry on and the temporary ones are removed; when it is not, the old ones are removed." if hold else "")
        lead = f"is cut from abroad (on, but only Iran sees it) and its tunnels have been down for {(now - since) // 60} min" if sid in cut else f"has been off for {(now - since) // 60} min"

        if sid in netcut:
            lead = f"is on, but its own network is cut off (it reaches neither the internet nor the foreign servers) and its tunnels have been down for {(now - since) // 60} min"

        if sid in cut:
            p["why"] = NETCUT_WHY if sid in netcut else CUT_WHY

        with _STATE_LOCK:
            s = _state()
            s.setdefault("tried", {})[str(sid)] = now
            _save(s)

        if not p["target"]:
            if f"failover {name}" in autopilot._BUSY:          # (1.69.331: a story of this server still runs - a part of it is being moved: its end is waited for, and nothing is told twice)
                continue

            if not apart:
                try:
                    parts, stay = part_plans(p, rk, sid)          # (1.69.331: the tunnels that CAN move do not wait for the one that cannot)
                except Exception:
                    log.exception("failover: the parts of %s could not be planned", name)

            if parts:
                for n, q in enumerate(parts, 1):
                    q.update(id=f"{sid}-{now}-{n}", down_since=since, why=p.get("why") or q.get("why"), part=True, **({"temp_until": since + hold} if hold else {}))

                said = "; ".join(f"{x['name']} ({x['why']})" for x in stay)
                moving = sum(len(q["tunnels"]) for q in parts)

                if apart:          # (1.69.342)
                    _notice(f"🔶 Iran server {name} {lead}. It carried tunnels of two servers of one location, so the Doctor sends them to different Iran servers: " + " ".join(_describe(q) + "." for q in parts)
                            + (f" Staying for now: {said}." if said else "") + tnote)
                else:
                    _notice(f"🔶 Iran server {name} {lead}. No Iran server can carry all of its {len(p['tunnels'])} tunnels, so the Doctor moves the ones that can move: " + " ".join(_describe(q) + "." for q in parts)
                            + (f" Staying for now: {said}." if said else "") + tnote)

                with session() as db:
                    if apart:
                        emit(db, "warn", "actions", f"Doctor: {name}: its tunnels to the servers of one location go to different Iran servers ({', '.join(sorted({q['target']['name'] for q in parts}))}); {moving} of {len(p['tunnels'])} move now"
                             + (f", staying: {said}. What stays is looked at again in {RETRY_NO_TARGET // 60} minutes." if said else "."), name)
                    else:
                        emit(db, "warn", "actions", f"Doctor: {name}: no Iran server can take all of its tunnels; {moving} of {len(p['tunnels'])} move now"
                             + (f", staying: {said}" if said else "") + f". What stays is looked at again in {RETRY_NO_TARGET // 60} minutes.", name)

                try:
                    run_parts(parts)                   # (one story for this server, its parts one after the other)
                except Exception:
                    for q in parts:
                        release(q)

                    log.exception("failover of a part of %s could not start", name)

                continue

            _notice(f"⚠ Iran server {name} {lead}, but no healthy Iran server can carry its {len(p['tunnels'])} tunnel(s) right now" + (f" ({'; '.join(p['problems'])})" if p["problems"] else "")
                    + f". The Doctor tries again in {RETRY_NO_TARGET // 60} minutes.")

            with session() as db:
                emit(db, "bad", "actions", f"Doctor: {name} is off, no Iran server can take its tunnels yet; trying again in {RETRY_NO_TARGET // 60} minutes.", name)

            continue

        _notice(f"🔶 Iran server {name} {lead}: " + _describe(p) + "." + (f" Also moved to keep the DNS consistent: {', '.join(p['pulled'])}." if p.get("pulled") else "") + tnote)

        try:
            run_plan(p)                        # (every server in its own story, started now; the story writes the state itself when it is done)
        except Exception:                      # (one server that cannot start must not hold the others back)
            release(p)
            log.exception("failover of %s could not start", name)


# ------------------------------------------------------------------ doing it
def twin_names(name: str, slug: str = "") -> tuple[str, str]:
    """Pure (1.69.311): the two names the new tunnel of a move can take, the one it takes first and the other. A tunnel that was moved before keeps the server-side name it was built with (renaming changes
    only the panel), so it may already be called <name>-mv on the servers: the new one then takes -mw, or the two would share a GRE interface and a unit on the foreign server and the move would break the
    tunnel it replaces (found by the real test of Return now)."""
    base = name[:11] if len(name) > 11 else name
    mv, mw = base + "-mv", base + "-mw"
    return (mw, mv) if str(slug or name).endswith("-mv") else (mv, mw)


def _temp_name(name: str, slug: str = "", taken=()) -> str:
    """The name the new tunnel is built under while the old one still runs (same shape a tunnel name always has). 1.69.311: a name another tunnel holds (its panel name or the name it was built with) is
    not taken - the live panel lost two moves to `UNIQUE constraint failed: tunnels.name` when the new tunnel of an earlier move still stood beside its old one. When both names are held the move says so
    and builds nothing."""
    first, other = twin_names(name, slug)

    for cand in (first, other):
        if cand not in taken:
            return cand

    raise ValueError(f"the new tunnel of an earlier move still runs beside it ({first} and {other} are both in use): remove it or its old one first")


NAME_HOLD = 1800                         # a name that was promised and never given back (a story that died in the middle) is free again after this long
_NAMES: dict[str, float] = {}            # (1.69.350) the names promised to tunnels that are being built right now, by every plan of this process ...
_NAMES_LOCK = threading.Lock()


def reserve_name(name: str, slug: str = "", now: float | None = None) -> str:
    """(1.69.350) The name a new tunnel is built under, promised to this build alone until `free_name`. The plans of one outage run side by side, and the name was chosen minutes before the build (the types are tested
    in between, one test at a time for the whole panel): on 2026-12-07 two servers that went off together each had a tunnel to the same foreign server, both names shortened to the same eleven letters, both plans
    chose "<name>-mv" - and the second build wrote its service over the first one's on both servers. The config behind the first tunnel was dead for fifteen minutes and no restart could cure it."""
    now = time.time() if now is None else now

    with _NAMES_LOCK:
        for k in [k for k, at in _NAMES.items() if now - at > NAME_HOLD]:
            _NAMES.pop(k, None)

        temp = _temp_name(name, slug, _taken_names() | set(_NAMES))
        _NAMES[temp] = now

    return temp


def free_name(temp: str) -> None:
    """The build is over: the tunnel is in the list under that name (and holds it there), or nothing was built."""
    with _NAMES_LOCK:
        _NAMES.pop(temp, None)


def alive_again(tunnel_id: int, hold: int | None = None, now: float | None = None) -> bool:
    """(1.69.350) True when a tunnel that a move was going to REPLACE (its Iran server was off or cut off when the move began) carries its users again: the server is on, not cut off, and the tunnel has been up for
    `hold` seconds. A move waits minutes for its turn at the tests; on 2026-12-07 a server came back in that time and the move still took the working tunnel away to build it elsewhere - a cut of five minutes."""
    hold = TEMP_HOLD if hold is None else hold
    now = time.time() if now is None else now

    with session() as db:
        row = db.get(Tunnel, tunnel_id)

        if row is None or row.iran is None:
            return False

        return row.state == "up" and now - int(row.state_since or now) >= hold and row.iran.online is True and not is_cut(row.iran) and not is_netcut(row.iran)


def _taken_names() -> set[str]:
    """Every name a tunnel holds: the panel name and the name it was built with (its slug), so a new tunnel never shares either."""
    with session() as db:
        rows = db.execute(select(Tunnel.name, Tunnel.record)).all()

    out: set[str] = set()

    for n, rec in rows:
        out.add(str(n))
        slug = (rec or {}).get("slug") if isinstance(rec, dict) else None

        if slug:
            out.add(str(slug))

    return out


def old_wait_left(began: float, now: float, limit: int = QUIET_LIMIT) -> int:
    """Pure (1.69.312): the seconds an old tunnel of a move may still be waited for, counted from the change of the DNS (`began`): the TTL wait and the wait for a quiet moment together are `limit` at the most, and a second
    tunnel of the same move does not get a fresh half hour."""
    return max(0, int(limit - (now - began)))


def _new_is_up(name: str) -> bool:
    """(1.69.312) Is the new tunnel of a move up? The old one is removed after half an hour even when users are on it, but never when the new one is not up: they would have nowhere to go."""
    with session() as db:
        row = db.scalar(select(Tunnel).where(Tunnel.name == name))
        return row is not None and row.state == "up"


NEW_WAIT = 600                # (1.69.390) the old tunnel of a move is not removed while the NEW one is not up: it gets this long to come up ...
NEW_POLL = 15                 # ... looked at this often


def _wait_new(aid: int, temp: str, name: str) -> str:
    """(1.69.390) Before the old tunnel of a move is removed: the state of the new one, after it got up to NEW_WAIT seconds to be "up" ("" when it is not in the list: nothing to wait for).
    Seen 2026-12-23: the users had left the old tunnel, it was removed - 31 seconds after the new one had shown 40 % loss; the new one went down 19 seconds later and the config was cut. The old tunnel costs nothing
    while it waits; the DNS points at the new one already, so nobody is sent to the old one."""
    end, said = _clock() + NEW_WAIT, False

    while True:
        with session() as db:
            row = db.scalar(select(Tunnel).where(Tunnel.name == temp))
            state = str(row.state or "") if row is not None else ""

        if state in ("up", "") or _clock() >= end:
            return state

        if not said:
            autopilot._say(aid, f"{name}: the new tunnel {temp} is {state} now: the old one is not removed until the new one is up (up to {NEW_WAIT // 60} minutes).")
            said = True

        _sleep(NEW_POLL)


# ------------------------------------------------------------------ the end of a move, and a tunnel that mends itself (the next version)
# The owner, 2026-12-02, with a picture of a tunnel and the new tunnel side by side: «why is the tunnel duplicated? if it moved, wasn't the old one deleted?». On 2026-12-01 a tunnel was cut for three seconds, the smart
# repair still went on to the Doctor's own move (the tunnel gave 0 Mb/s only because of those seconds), the new tunnel was built, the DNS followed, and the last step - wait for the users to leave the old tunnel, remove it,
# give the new one its name - was killed by a restart of the panel; nothing ever took it up again, and the sweep of duplicates cannot judge a tunnel without traffic counters. Three things follow.
RECOVER_HOLD = 120            # a tunnel the repair found cut that has been UP again for this long, by itself, is not moved (`recovered_by_itself`)
CUT_CAUSES = ("gre_blocked", "route_cut", "port_blocked")          # the causes of a tunnel that carries nothing; a lossy route is up all the time and is not judged by `recovered_by_itself`
FINISH_KEEP = 12 * 3600       # the unfinished end of a move that is older than this is not taken up by itself any more (it is told about, nothing is removed)
_FINISHING: set[str] = set()  # the plans whose end runs in THIS process: a record that nobody runs is the end of a move that a restart cut short


class Recovered(Exception):
    """The tunnel that the smart repair found cut works again by itself: it is not moved to another Iran server."""


def recovered_by_itself(tunnel_id: int, now: float | None = None) -> bool:
    """Is the tunnel up again, and has it been up for RECOVER_HOLD seconds? A move builds a whole new tunnel, changes the DNS and cuts every user that holds the old address after a while: it is for a tunnel that stays
    cut, not for one that mended itself while the repair was still testing (the move of 2026-12-01 came four minutes after the tunnel was back)."""
    now = float(now if now is not None else time.time())

    with session() as db:
        t = db.get(Tunnel, tunnel_id)
        return t is not None and t.state == "up" and now - int(t.state_since or 0) >= RECOVER_HOLD


_RECHECK = threading.local()          # (the question `quality_move` asks again after its speed tests: set by `move_rung` for the thread that runs it)


def move_rung(aid: int, tunnel_id: int, cause: str, auto: bool = False) -> tuple[bool, str]:
    """The move rung of the smart repair: (healed, the name of the step for the repair's memory). `auto`: the Doctor's own repair, not the owner's click - only that one stops for a tunnel that mended itself, and
    only for a cause of a tunnel that carried nothing (CUT_CAUSES): at the start of the rung, and again in `quality_move` after the speed tests of the types, which take minutes."""
    cut = auto and cause in CUT_CAUSES

    try:
        if cut:
            if recovered_by_itself(tunnel_id):
                autopilot._say(aid, f"The tunnel works again by itself (up for more than {RECOVER_HOLD // 60} minutes): it is not moved to another Iran server.")
                raise Recovered

            _RECHECK.fn = lambda: recovered_by_itself(tunnel_id)

        return bool(after_ladder(aid, tunnel_id, cause)), "move"
    except Recovered:
        return True, "recovered"
    finally:
        _RECHECK.fn = None


def _jsonable(x):
    import json

    return json.loads(json.dumps(x, default=lambda o: sorted(o) if isinstance(o, (set, frozenset)) else str(o)))


def _put_finish(items: list[dict]) -> None:
    """The record of the unfinished ends of moves has a key of its own: `_save` never writes it, so a stale copy of the failover document (restore, follow_ip_change and the others read it, make network calls and
    save it whole) can no longer put an old list over a record that was written meanwhile."""
    st.put("failover", {"finish": items})


def _keep_tail(p: dict, built: list, began: float, dns: list[dict] | None = None) -> None:
    """Write down the end of a move (the old tunnels that are waited for, the new ones that take their names, and the DNS records that still have to follow) so that `resume_finish` can finish it when a restart of the
    panel cuts it short. The next version writes it BEFORE the first record changes: a kill in the middle of the records used to leave a DNS that was half changed and no record at all. It never stops the move."""
    items = [{"old": int(old_id), "temp": temp, "name": snap["name"], "hand": bool((snap.get("record") or {}).get("custom_name"))} for old_id, temp, snap in built]

    try:
        entry = _jsonable({"id": p["id"], "at": int(began), "server": p["server"], "target": p["target"]["name"], "items": items, "dns": list(dns or []), "ip": p.get("ip"), "target_ip": p["target"].get("ip")})

        with _STATE_LOCK:
            _put_finish([x for x in _state()["finish"] if str(x["id"]) != str(p["id"])] + [entry])
    except Exception:
        log.exception("the end of the move %s could not be written down", p.get("server"))

    _FINISHING.add(str(p["id"]))


def _drop_tail_item(plan_id, old_id: int) -> None:
    with _STATE_LOCK:
        keep = []

        for x in _state()["finish"]:
            if str(x["id"]) == str(plan_id):
                x = {**x, "items": [i for i in x.get("items") or [] if int(i["old"]) != int(old_id)]}

            if x.get("items"):
                keep.append(x)

        _put_finish(keep)


def _drop_tail(plan_id) -> None:
    with _STATE_LOCK:
        _put_finish([x for x in _state()["finish"] if str(x["id"]) != str(plan_id)])


def _finish_old(aid: int, server: str, target: str, old_id: int, temp: str, name: str, hand: bool, began: float, errors: list[str]) -> str | None:
    """The end of a move for one tunnel: wait for the users to leave the old tunnel (half an hour from the change of the DNS at the most), remove it into the trash, give the new tunnel the name the old one had.
    Returns the name the new tunnel has now; None when the old one was KEPT because the new one is not up (its users would have nowhere to go)."""
    from . import builder

    if not autopilot._wait_quiet(aid, old_id, old_wait_left(began, time.time()), conns=lambda: _open_conns(old_id)):         # the owner, 2026-10-19: "the old tunnel must not be cut until the new one is in place"; 2026-11-29: "half an hour at the most, then remove it even when customers are on it"
        if not _new_is_up(temp):
            autopilot._say(aid, f"{name}: users still use the old tunnel on {server} {QUIET_LIMIT // 60} minutes after the DNS changed, and the new tunnel {temp} is not up, so the old one is NOT removed (its users would have nowhere to go). "
                           f"Remove it by hand when the new one runs (its menu → Remove tunnel).")
            errors.append(f"{name}: the old tunnel is still in use and the new one is not up, kept")
            return None

        autopilot._say(aid, f"{name}: users still use the old tunnel on {server} {QUIET_LIMIT // 60} minutes after the DNS changed (clients that hold the old address, or a config that has the address itself): it is removed now, "
                       f"as the owner decided - an old tunnel lives on for half an hour at the most. Those users reconnect through the new tunnel {temp}; a copy of the old one is kept in the trash.")

    state = _wait_new(aid, temp, name)

    if state == "down":
        autopilot._say(aid, f"{name}: the new tunnel {temp} is down, so the old one on {server} is NOT removed (its users would have nowhere to go). Both stay in the list: remove one by hand when it is clear which works.")
        errors.append(f"{name}: the new tunnel is down, the old one is kept")
        return None

    if state not in ("up", ""):
        autopilot._say(aid, f"{name}: the new tunnel {temp} is still {state} after {NEW_WAIT // 60} minutes, but it carries: the old one is removed now.")

    try:
        res = builder.delete_tunnel(old_id, trash=True)
        autopilot._say(aid, f"{name}: the old tunnel on {server} removed: " + "; ".join(res))
    except (ValueError, RuntimeError) as e:
        autopilot._say(aid, f"{name}: the old tunnel could not be removed ({str(e)[:120]}); it is still in the list.")

    with session() as db:
        row = db.scalar(select(Tunnel).where(Tunnel.name == temp))

    final = name

    if row is not None:
        try:
            builder.rename_tunnel(row.id, name, custom=hand)          # (the name the old tunnel had; 1.69.243: marked as chosen by hand only when it was)
            final = builder.follow_move(name, hand)                    # (... and a name the panel made follows the tunnel to its new Iran server)

            if final != name:
                autopilot._say(aid, f"{name}: renamed {final} (it runs on {target} now).")
        except ValueError as e:
            autopilot._say(aid, f"{temp}: keeps its name ({str(e)[:100]})")

    return final


def _resume_run(aid: int, entry: dict) -> bool:
    """The story of a move whose end a restart cut short: the same end, with what was written down. Whatever happens the record is dropped (it is not tried again every minute for ever)."""
    key, ok = str(entry["id"]), True

    try:
        autopilot._say(aid, f"The end of the move {entry['server']} → {entry['target']} was cut short by a restart of the panel: it is finished now (the old tunnels are removed when nobody uses them, or half an hour after the DNS changed at the latest).")
        errors: list[str] = []
        recs = list(entry.get("dns") or [])

        if recs and entry.get("ip") and entry.get("target_ip"):          # (the records that had not followed yet: the ones that still point at the old address follow now; one that points elsewhere is left alone)
            plan = {"id": entry["id"], "server": entry["server"], "ip": entry["ip"], "target": {"name": entry["target"], "ip": entry["target_ip"]}, "dns": recs}
            autopilot._say(aid, f"{len(recs)} DNS record(s) of the move are looked at again: the ones that still point at {entry['ip']} follow now.")
            d_, e_, l_ = _apply_dns(aid, plan)
            errors += e_
            _follow_later(plan, d_)

            with _STATE_LOCK:
                s = _state()
                s["dns_log"].extend(l_)
                _save(s)

        for it in list(entry.get("items") or []):
            with session() as db:
                there = db.get(Tunnel, int(it["old"])) is not None

            if not there:
                autopilot._say(aid, f"{it['name']}: the old tunnel is not there any more: nothing to finish.")
            else:
                _finish_old(aid, entry["server"], entry["target"], int(it["old"]), it["temp"], it["name"], bool(it.get("hand")), float(entry["at"]), errors)

            _drop_tail_item(entry["id"], int(it["old"]))

        ok = not errors

        with session() as db:
            emit(db, "ok" if ok else "warn", "actions", f"Doctor: the end of the move {entry['server']} → {entry['target']} (cut short by a restart of the panel) was finished" + (f", {len(errors)} failed" if errors else "") + ".", entry["server"])

        autopilot._say(aid, "Done." if ok else "Done with problems: look at the lines above.", done=True, ok=ok)
    except Exception as e:
        log.exception("the end of the move %s → %s could not be finished", entry.get("server"), entry.get("target"))
        autopilot._say(aid, f"The end of the move could not be finished: {str(e)[:160]}. Look at the tunnels of {entry.get('server')} by hand.", done=True, ok=False)
        ok = False
    finally:
        _drop_tail(entry["id"])
        _FINISHING.discard(key)

    return ok


def resume_finish() -> None:
    """Job (every minute): finish the end of a move that a restart of the panel cut short. A record that no thread of this process runs is such an end; one older than FINISH_KEEP is only told about (the old tunnels
    stay, nothing is removed by a job that does not know what became of the users meanwhile)."""
    from .. import jobs

    if jobs.stopping() or get_settings().read_only:
        return

    now = time.time()

    with _STATE_LOCK:
        s = _state()
        todo = [x for x in s["finish"] if str(x["id"]) not in _FINISHING]
        old = [x for x in todo if now - int(x.get("at") or 0) > FINISH_KEEP]

        if old:
            _put_finish([x for x in s["finish"] if x not in old])

        todo = [x for x in todo if x not in old]

    for x in old:
        with session() as db:
            emit(db, "warn", "actions", f"The end of the move {x.get('server')} → {x.get('target')} was never finished (the panel was restarted in the middle of it) and is too old to be finished by itself: the old tunnel(s) "
                 f"{', '.join(i.get('name', '?') for i in x.get('items') or [])} may still be there next to the new ones - look at the tunnel list.", x.get("server") or "")

    for x in todo:
        key = str(x["id"])
        _FINISHING.add(key)

        try:
            autopilot._start(f"finish move {x['server']}", _resume_run, x, action="move", source="auto")
        except ValueError as e:          # (a story with this label runs already)
            _FINISHING.discard(key)
            log.info("the end of the move %s is not taken up now: %s", x.get("server"), str(e)[:100])

    resume_temp()                          # (1.69.345) ... and the watch of temporary tunnels that a restart cut short


def _leftover(snap: dict, server_id: int) -> dict:
    """What a tunnel left on an Iran server that was off when the tunnel was moved away: enough to purge it when the server is back."""
    rec = snap.get("record") or {}
    other = (snap.get("type") or "").lower() in ("backpack", "paqet", "chisel", "xtun")
    return {"server_id": server_id, "name": snap["name"], "slug": str(rec.get("slug") or snap["name"]), "port": int(rec.get("port") or snap.get("port") or 0), "transport": (snap.get("transport") or "tcpmux"),
            "other": other, "type": snap.get("type") or "", "proto": "udp" if rec.get("udp_carrier") else "tcp"}


PICK_BEST = True     # the type of a moved tunnel is chosen by a test on the new pair (tests switch it off where they do not test that)


def _test_pair(aid: int, snap: dict, target: dict, old: str, first_ok: bool) -> list[dict]:
    """Test the tunnel types between the TARGET Iran server and the foreign server (`autopilot._recommend_now`: delay and loss, the Doctor's order for this pair first). [] when the test could not run."""
    from . import knowledge

    try:
        kinds, _notes = knowledge.plan_for(target["id"], snap["foreign_id"], old, False, True)

        if target.get("reverse_only"):          # (1.69.334: nothing that starts on this Iran server reaches the foreign server - a type the Iran server dials would only fail its test, a minute each)
            kinds = [k for k in kinds if knowledge.dial_side(k) != "iran"]

        kinds = kinds if old in kinds else [old] + kinds
        return autopilot._recommend_now(aid, target["id"], snap["foreign_id"], kinds, first_ok=first_ok)
    except Exception as e:      # noqa: BLE001 - a test that cannot run (another test too long, an SSH error) must not stop the move: the old type is built as before
        autopilot._say(aid, f"The test of the tunnel types on {target['name']} could not run ({str(e)[:120]}): the same type as now is built.")
        return []


def _speed_objections(aid: int, snap: dict, target: dict, old: str, results: list[dict]) -> dict[str, str]:
    """(1.69.303) {type: why} for the tested types that the Doctor's SPEED tests (`knowledge.move_objection`) say are not as fast as the type the tunnel runs now; said in the story. {} when nothing is known or the memory cannot be read."""
    from . import knowledge

    try:
        now = int(time.time())
        origin = knowledge.pair(snap["iran_id"], snap["foreign_id"])
        new = knowledge.pair(target["id"], snap["foreign_id"])
        cousin = knowledge.cousins(target["id"], snap["foreign_id"], now)
    except Exception:      # noqa: BLE001 - what is known that cannot be read must not stop a move: the delay-only choice stays as it was
        return {}

    out = {}

    for r in results:
        kind = r.get("kind")

        if not kind or kind == old or not autopilot.connected(r):
            continue

        why = knowledge.move_objection(old, kind, origin, new, cousin, now)

        if why:
            out[kind] = why

    if out:
        autopilot._say(aid, f"{snap['name']}: a test of delay and loss cannot tell which type is faster; left out by what the Doctor's speed tests know: " + "; ".join(f"{k} ({w})" for k, w in out.items())[:600] + ".")

    return out


def _open_conns(tunnel_id: int) -> int | None:
    """(1.69.303) The connections open on the ports a tunnel forwards, counted on its Iran server; None when they cannot be told (the server did not answer, nothing is forwarded)."""
    from ..ssh import Node, SSHError, run_script

    try:
        with session() as db:
            row = db.get(Tunnel, tunnel_id)

            if row is None or row.iran is None or not row.forwarded_ports:
                return None

            node, ports = Node(row.iran.host, row.iran.ssh_user, row.iran.ssh_port), [int(x) for x in row.forwarded_ports if str(x).isdigit()]

        out = run_script(node, "port_conns", {"PORTS": " ".join(str(p) for p in ports)}, timeout=30)
    except (SSHError, ValueError, RuntimeError, OSError):
        return None

    rows = [ln.split() for ln in out.splitlines() if ln.startswith("S ")]
    return sum(int(x[2]) for x in rows if len(x) == 3 and x[2].isdigit()) if rows else None


def _best_kind(aid: int, snap: dict, target: dict, cache: dict, first_ok: bool = False, prefer: str = "") -> str:
    """The tunnel type to build on the new Iran server (the owner, 2026-10-19: "when it moves, the type stays the same as before unless the better ones do not answer - choose the best type here too"): the types are
    TESTED between the target and the foreign server (once for a pair, the tunnels of the pair share it); the best one that connects is built - but the type it has now stays when nothing beats it clearly
    (`autopilot.choose_better`: a clean line and BETTER_BY points more). When nothing connects the type it has now is built, as before."""
    old = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])

    if prefer:                                                   # (a move made for quality: the type that was SPEED-tested between the target and the foreign server and proved much faster is the one that is built)
        autopilot._say(aid, f"{snap['name']}: {prefer} is built - it gave the speed that proved {target['name']} better in the test before this move.")
        return prefer

    if not PICK_BEST:
        return old

    key = (target["id"], snap["foreign_id"])

    if key not in cache:
        cache[key] = _test_pair(aid, snap, target, old, first_ok)

    results = cache[key]
    cur = next((r for r in results if r.get("kind") == old and autopilot.connected(r)), None)
    objected = _speed_objections(aid, snap, target, old, results)          # (1.69.303: a delay-only score cannot tell a fast type from a slow one: where the Doctor has SPEED tests they decide)
    kept = [r for r in results if r.get("kind") not in objected] or results
    best = autopilot.choose_better(cur.get("score") if cur else None, kept) or (None if cur else autopilot.choose_better(None, kept, cut=True))
    shown = ", ".join(f"{r['kind']} {r.get('score')}" for r in results if autopilot.connected(r)) or "none connected"
    autopilot._say(aid, f"{snap['name']}: tested {len(results)} tunnel type(s) between {target['name']} and {snap['foreign_name']}: {shown}.")

    if best is None:
        autopilot._say(aid, f"{snap['name']}: " + (f"nothing is clearly better than {old}: it stays {old}." if cur else f"no type connected in the test: {old} is built as before."))
        return old

    autopilot._say(aid, f"{snap['name']}: the best type here is {best['kind']} (score {best.get('score')})" + (f", not {old}." if best["kind"] != old else "."))
    return best["kind"]

FAST_KIND = True     # (1.69.262) a dead server's tunnel is built as the type it has, without a test first, when nothing in the Doctor's knowledge puts another type before it


def _reverse_pick(iran_id: int, foreign_id: int, old: str) -> dict | None:
    """(1.69.336) `knowledge.reverse_pick` for the pair of a move; None when the Doctor's memory cannot be read (that must not stop a move: the tunnel's own type is built, as before)."""
    from . import knowledge, license

    try:
        return knowledge.reverse_pick(knowledge.pair(iran_id, foreign_id), old, int(time.time()), license.tunnel_kind_allowed, autopilot.BETTER_BY)
    except Exception:      # noqa: BLE001 - what is known that cannot be read must not stop a move
        return None


CROWD_KIND = True     # (1.69.352) when only a few Iran servers still carry, a tunnel that must be built on one of them is built at once as the lightest type the Doctor has tested on that pair (see `_crowd_kind`)
CROWD_SHARE = 0.4     # "a few": this share of the Iran servers at the most (and never fewer than two count as a crowd), with at least two of them off or cut
CPU_PACKET = ("kcp", "quic", "xdi", "paqet", "pck", "udp")                       # the types that carry the users in packets a program handles one by one: the most CPU for a megabit ...
CPU_CRYPT = ("wss", "tls", "stealth", "xhttps", "ipsec", "wg", "chisel")         # ... the types that encrypt what the users already encrypted: more than a plain stream ...


def cpu_class(kind: str) -> int:
    """Pure (1.69.352): what a tunnel type costs the CPU of a server for every megabit, by its DESIGN (nothing here is measured): 1 = a plain stream the kernel carries in large pieces (tcpmux, tcp, wsmux, a
    kernel link under it), 2 = a stream that is encrypted once more (TLS, IPsec, WireGuard, Chisel), 3 = packets a program handles one by one (KCP, QUIC, paqet, PCK, UDP)."""
    k = str(kind or "").lower()

    if any(m in k for m in CPU_PACKET):
        return 3

    return 2 if any(m in k for m in CPU_CRYPT) else 1


def is_crowd(total: int, carrying: int, share: float = CROWD_SHARE) -> bool:
    """Pure (1.69.352): do a FEW Iran servers carry everybody? `carrying` of the `total` Iran servers are on and have their line; it is a crowd when at least two are missing and those that are left are two, or
    `share` of all of them, at the most (three of ten, the evening of 2026-12-07)."""
    return carrying >= 1 and total - carrying >= 2 and carrying <= max(2, int(total * share))


def crowd_now() -> tuple[bool, int, int]:
    """(is it a crowd, the Iran servers that carry, all of them) - from what the panel knows of every Iran server this minute: on, not cut from abroad, its own network not cut off."""
    with session() as db:
        rows = list(db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True))))
        carrying = sum(1 for s in rows if s.online is True and not is_cut(s) and not is_netcut(s))

    return is_crowd(len(rows), carrying), carrying, len(rows)


def light_pick(rows: list[dict], old: str, allowed=lambda k: True, steady_ok: float = 75.0) -> str:
    """Pure (1.69.352): the type to build in a crowd - of the types the Doctor TESTED on this pair and found good (`knowledge.ranked`, the best first), the one of the lightest class, when that class is lighter than
    the class of the type the tunnel has; among equals the Doctor's own order decides. A type that was unsteady in its tests is not taken. '' = nothing lighter is known to work there: the tunnel keeps its type."""
    mine, best = cpu_class(old), None

    for i, r in enumerate(rows or []):
        k = str(r.get("kind") or "")

        if not k or k == old or not allowed(k) or (r.get("steady") is not None and float(r["steady"]) < steady_ok):
            continue

        c = cpu_class(k)

        if c < mine and (best is None or (c, i) < best[:2]):
            best = (c, i, k)

    return best[2] if best else ""


def _crowd_kind(aid: int, snap: dict, target: dict) -> str:
    """(1.69.352; the owner, 2026-12-08: "suppose all the servers went off and only two are left - I want you to have a very light tunnel ready so that they do not run out of resources when the users pile on
    them") The type to build AT ONCE when only a few Iran servers still carry: the lightest type for the CPU that the Doctor has tested between the target and the foreign server and found good - when it is
    lighter than the type the tunnel has. No test first (a test is a minute for every tunnel, one at a time); a type that does not build falls back to the tests, as with `_fast_kind`. '' = not a crowd, or
    nothing lighter is known to work on that pair (the tunnel is built as before)."""
    if not CROWD_KIND or not FAST_KIND or not PICK_BEST or target.get("reverse_only"):
        return ""

    try:
        crowd, carrying, total = crowd_now()

        if not crowd:
            return ""

        from . import knowledge, license, reviewer

        now = int(time.time())
        old = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])
        p = knowledge.pair(target["id"], snap["foreign_id"])
        bad = set(knowledge.blocked(p, now)) | set(reviewer.avoided(target["id"], snap["foreign_id"], now))
        kind = light_pick(knowledge.ranked(p, now), old, lambda k: k not in bad and license.tunnel_kind_allowed(k), knowledge.STEADY_OK)
    except Exception:
        log.warning("the light type of a crowd could not be chosen", exc_info=True)
        return ""

    if kind:
        autopilot._say(aid, f"{snap['name']}: {kind} is built at once, not {old} - only {carrying} of the {total} Iran servers carry the users now, {kind} costs a server less CPU for every megabit than {old} (by its "
                            f"design), and the Doctor's own tests say it works between {target['name']} and {snap.get('foreign_name') or 'the foreign server'} (no test first).")

    return kind


def _fast_kind(aid: int, snap: dict, target: dict) -> str:
    """The type to build AT ONCE for a tunnel of a server that is off: the type it has now, when the Doctor's own order for the new pair puts that type FIRST (`knowledge.plan_for`: nothing known against it, nothing known
    better). A test of a type is a temporary tunnel of about a minute, one at a time for the whole panel - on 2026-11-13 it was a third of every tunnel's move. '' = test as before (another type comes first, or nothing is known).
    (1.69.334) A target only the foreign server reaches: the tunnel's own type at once when it is one the foreign server dials - (1.69.336) unless the Doctor's last test of that pair says it did not pass there and
    another type that needs no dial from Iran did clearly better (`knowledge.reverse_pick`): then that one."""
    if not FAST_KIND or not PICK_BEST:
        return ""

    from . import knowledge

    old = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])

    if target.get("reverse_only") and knowledge.dial_side(old) == "foreign":          # (1.69.334)
        pick = _reverse_pick(target["id"], snap["foreign_id"], old)

        if pick:          # (1.69.336: the Doctor tested this very pair, the tunnel's own type did not pass there and another type did clearly better)
            was = f"scored {pick['old_score']}" if pick["old_score"] is not None else "did not build"
            autopilot._say(aid, f"{snap['name']}: {pick['kind']} is built at once, not {old} - nothing that starts on {target['name']} reaches {snap.get('foreign_name') or 'the foreign server'}, and in the Doctor's last test "
                                f"of this pair {old} {was} and {pick['kind']} scored {pick['score']} (the server is off: no test first).")
            return pick["kind"]

        autopilot._say(aid, f"{snap['name']}: {old} is built at once - nothing that starts on {target['name']} reaches {snap.get('foreign_name') or 'the foreign server'}, and {old} is a type the foreign server dials, as the tunnel "
                            "runs now (the server is off: no test first).")
        return old

    try:
        kinds, _notes = knowledge.plan_for(target["id"], snap["foreign_id"], old, False, True)
    except Exception:      # noqa: BLE001 - a look at what is known that fails must not stop a move: the test runs as before
        return ""

    if kinds and kinds[0] == old:
        autopilot._say(aid, f"{snap['name']}: {old} is built at once - it comes first in the Doctor's order for {target['name']} and {snap.get('foreign_name') or 'the foreign server'} (the server is off: no test first).")
        return old

    return ""


def _current_ips(d: dict) -> list[str] | None:
    """(1.69.243) What the record points at RIGHT NOW, read from its provider (the plan holds what it pointed at when the plan was made, and another story may have moved it since). None when it cannot be read: then the plan's word stands."""
    try:
        for row in dnsprov.provider(d["account"]).records(d["domain"]):
            if str(row.get("id")) == str(d["id"]):
                return list(row.get("ips") or [])
    except (AttributeError, KeyError, TypeError, ValueError, RuntimeError):           # (a provider that cannot be asked, a fake without `records`: the move must not stop for the look)
        return None

    return None


def _apply_dns(aid: int, p: dict) -> tuple[list[dict], list[str], list[dict]]:
    done, errors, logged = [], [], []

    for d in p["dns"]:
        now_ips = _current_ips(d)

        if now_ips is not None and p["ip"] not in now_ips:       # (1.69.243: the record was moved by another story since this plan was made - a second failover of the same server could point records the first one had already moved at a server that does not carry them)
            autopilot._say(aid, f"DNS {d['fqdn']}: it points at {', '.join(now_ips) or 'nothing'} now, not at {p['ip']} (another move changed it): left alone.")
            continue

        try:
            res = _apply_record(d, p["ip"], p["target"]["ip"])
            done.append({"fqdn": d["fqdn"], "account": d.get("account")})
            logged.append({"id": f"{p['id']}:{d['id']}", "at": int(time.time()), "plan_id": p["id"], "server": p["server"], "target": p["target"]["name"], "account": d.get("account") or "arvan", "domain": d["domain"],
                           "record_id": str(d["id"]), "fqdn": d["fqdn"], "old": p["ip"], "new": p["target"]["ip"], "before": res.get("before"), "configs": d.get("configs", []), "restored": False, "restored_at": None})
            autopilot._say(aid, f"DNS {d['fqdn']} ({d.get('account_name') or d.get('account') or 'ArvanCloud'}): {p['ip']} → {p['target']['ip']}")
        except (RuntimeError, ValueError) as e:
            errors.append(f"{d['fqdn']}: {str(e)[:140]}")
            autopilot._say(aid, f"DNS {d['fqdn']}: not changed: {str(e)[:160]}")

    return done, errors, logged


def _say_left(aid: int, p: dict) -> None:
    """The records that still carry the old server's address after a partial move, and why - said in the story where the operator reads it (the owner, 2026-11-03: a record tied to no tunnel stayed behind and a config died without a word)."""
    for d in p.get("left_alone") or []:
        if not isinstance(d, dict):          # (never again: a line that is not a record must not stop the story after the DNS changed)
            continue

        if d.get("own"):          # (1.69.413)
            autopilot._say(aid, f"DNS {d['fqdn']}: stays at {p['ip']} - it is the name of a node of a PasarGuard panel that runs on {p.get('server') or 'this server'} itself, no tunnel carries it: it never follows a move.")
            continue

        why = "it also serves a tunnel that stays" if d.get("tunnels") else "nothing tells which tunnel it serves"
        autopilot._say(aid, f"DNS {d['fqdn']}: still points at {p['ip']} ({why}) - left alone; if a config uses it, point it by hand (Tunnels → CDN).")


def _not_carrying(aid: int, built: list) -> list[str]:
    """(1.69.208) The new halves of a move are asked, before any DNS record follows them, whether every port they forward really carries a connection (`ports_carry` on the Iran server: a connection that is closed at once found
    nothing at its far end). A tunnel that is up, answers its ping and passes its own checks can still refuse every connection - the Emirates and US configs, 2026-11-04, moved onto a BackPack Direct tunnel whose port lines
    dialled the Iran server itself. Returns "<tunnel>: <port>" for each port that does not; an answer that cannot be had (the server did not answer) is not a no."""
    from ..ssh import Node, SSHError, run_action

    bad: list[str] = []

    for _old, temp, snap in built:
        try:
            with session() as db:
                row = db.scalar(select(Tunnel).where(Tunnel.name == temp))

                if row is None or row.iran is None or not row.forwarded_ports:
                    continue

                node, ports = Node(row.iran.host, row.iran.ssh_user, row.iran.ssh_port), [int(x) for x in row.forwarded_ports]

            out = run_action(node, "ports_carry", {"CHECK": " ".join(str(x) for x in ports)}, timeout=60)
        except (SSHError, ValueError, RuntimeError, OSError) as e:
            autopilot._say(aid, f"{snap['name']}: the ports of the new tunnel could not be tried ({str(e)[:100]}); the move goes on.")
            continue

        shut = [ln.split()[1] for ln in out.splitlines() if ln.startswith(("CLOSED ", "NOCONNECT "))]

        if shut:
            autopilot._say(aid, f"{snap['name']}: the new tunnel is up but port {', '.join(shut)} carries nothing (a connection to it is closed at once): it is NOT used, the DNS is not changed and the old tunnel stays.")
            bad += [f"{snap['name']}: {x}" for x in shut]

    return bad


def _vanished(tunnel_id: int, server_id: int) -> bool:
    """(1.69.243) True when the tunnel is not on this server any more: another story (a return, a second failover of the same server) took it away while this plan was made or waited. Such a tunnel is DONE, not failed."""
    with session() as db:
        row = db.get(Tunnel, tunnel_id)
        return row is None or row.iran_server_id != server_id


def _follows(dns: list[dict], carried: set[int]) -> tuple[list[dict], list[dict]]:
    """Pure (1.69.243): after a move of a dead server in which some tunnels did not move, the records that may follow the ones that did and the records that stay. A record follows only when it is tied to at least one tunnel and EVERY
    tunnel it serves has moved (or is gone); a record tied to nothing, or tied to a tunnel that stays, keeps the old address (the owner, 2026-11-07: two of three tunnels moved, the DNS did not move at all and two configs were down for five hours)."""
    follow, stay = [], []

    for d in dns:
        serves = set(d.get("serves") or [])
        (follow if serves and serves <= carried else stay).append(d)

    return follow, stay


# ------------------------------------------------------------------ temporary tunnels for a server that went off (1.69.345)
# The owner, 2026-12-07 (the day after a server that was off for two minutes had its tunnels moved, and five minutes of waiting had been his first answer): "do not wait five minutes. Wait one minute, then build a
# temporary tunnel. If the old tunnel is not back within ten minutes, remove the old one; if it is back within ten minutes, remove the new one and the old one carries on."
# So a dead (or cut-off) Iran server's tunnels are no longer REPLACED after the waiting time: a new tunnel is built beside each on another Iran server and the DNS follows it, the old tunnel stays as it is (its
# half on the foreign server keeps running), and the choice is made when the server is back or the ten minutes are over. The watch is written down (`temp` of the failover document), so a restart of the panel does
# not lose it (`resume_temp`).
def _hm(ts: float) -> str:
    return time.strftime("%H:%M", time.gmtime(float(ts))) + " UTC"


def _detour(aid: int, p: dict, snap: dict, temp: str) -> None:
    """(1.69.353; the owner, 2026-12-08: "automate that way in the Doctor too") A temporary tunnel carries on the target: when the server it stands in for is ON but cut from abroad, the users that still
    arrive at that server are carried on to the temporary tunnel by the kernel of the cut server (services/detour.py) - they do not wait for the DNS, and a name no plan takes is served too. It ends by
    itself. An extra: nothing that goes wrong here stops the failover."""
    try:
        from . import detour

        line = detour.put_for(p["server_id"], p.get("target") or {}, snap.get("ports"), temp)

        if line:
            autopilot._say(aid, f"{snap['name']}: {line}.")
    except Exception:
        log.warning("the detour of %s could not be asked for", snap.get("name"), exc_info=True)


def _temp_build(snap: dict, temp: str, iran_id: int, kind: str, old_kind: str) -> tuple[bool, list[str]]:
    """Build the temporary tunnel `temp` between the target and the tunnel's foreign server and wait for it; a build the code refuses to start is a build that failed."""
    from ..ssh import SSHError

    try:
        return autopilot._wait(autopilot._build_kind({**snap, "name": temp}, iran_id, snap["foreign_id"], kind, snap["record"].get("opts") if kind == old_kind else None))
    except (ValueError, RuntimeError, SSHError) as e:
        return False, [f"Stopped: {str(e)[:160]}"]


def _temp_remove(aid: int, temp: str, target: str) -> bool:
    from . import builder

    with session() as db:
        row = db.scalar(select(Tunnel).where(Tunnel.name == temp))
        rid = row.id if row is not None else None

    if rid is None:
        return True

    try:
        res = builder.delete_tunnel(rid)
        autopilot._say(aid, f"{temp}: the temporary tunnel on {target} removed: " + "; ".join(res))
        return True
    except (ValueError, RuntimeError) as e:
        autopilot._say(aid, f"{temp}: the temporary tunnel could not be removed ({str(e)[:120]}); it is still in the list.")
        return False


def _put_temp(items: list[dict]) -> None:
    st.put("failover", {"temp": items})          # (a key of its own, like `finish`: `_save` never writes it)


def _temp_keep(p: dict, built: list, lefts: dict, recs: list[dict]) -> dict:
    """Write the watch down: the old tunnels that are kept, the temporary ones beside them, the records that followed, and until when."""
    ttl = max([(int(d.get("ttl") or 0) if int(d.get("ttl") or 0) > 1 else 300) for d in recs] or [0])
    now = int(time.time())
    entry = _jsonable({"id": p["id"], "at": now, "since": int(p.get("down_since") or now), "until": int(p["temp_until"]), "server_id": p["server_id"], "server": p["server"], "ip": p.get("ip"),
                       "target": {k: p["target"].get(k) for k in ("id", "name", "ip")}, "why": p.get("why", ""), "tunnels": [{"id": t["id"], "name": t["name"]} for t in p["tunnels"]],
                       "items": [{"old": int(old_id), "temp": temp, "name": snap["name"], "hand": bool((snap.get("record") or {}).get("custom_name")), "left": lefts.get(old_id)} for old_id, temp, snap in built],
                       "dns": list(recs), "grace": min(TTL_WAIT_MAX, ttl + TTL_GRACE) if recs else 0})

    with _STATE_LOCK:
        _TEMPING.add(str(p["id"]))          # (before the record can be read: `resume_temp` must never take a watch of this process for one that a restart cut short)
        _put_temp([x for x in _state()["temp"] if str(x["id"]) != str(p["id"])] + [entry])

    return entry


def _temp_drop(plan_id) -> None:
    with _STATE_LOCK:
        _put_temp([x for x in _state()["temp"] if str(x["id"]) != str(plan_id)])


def _temp_note(plan_id, **facts) -> None:
    """(1.69.389) Write a fact of the watch into its record, where a restart of the panel finds it. `dns_back`: when the records were sent back to the old server (0: they follow the temporary tunnels)."""
    with _STATE_LOCK:
        items = _state()["temp"]

        for x in items:
            if str(x["id"]) == str(plan_id):
                x.update(facts)

        _put_temp(items)


def _temp_ids(e: dict) -> tuple[str, str, str]:
    """The names under which a watch writes its DNS changes into the log: the plan itself, the records that went to the temporary tunnels AGAIN, and those pointed there before an old tunnel was removed."""
    return str(e["id"]), f"{e['id']}-again", f"{e['id']}-stay"


def _temp_strays(e: dict) -> list[dict]:
    """(1.69.389) The records of a watch that point at the OLD server now: asked of the provider; when it cannot be asked, read from the log (every change this watch made to the record was put back)."""
    with _STATE_LOCK:
        mine = [x for x in _state()["dns_log"] if str(x.get("plan_id")) in _temp_ids(e)]

    out = []

    for d in e.get("dns") or []:
        ips = _current_ips(d)

        if ips is None:
            rows = [x for x in mine if str(x.get("record_id")) == str(d.get("id"))]
            at_old = bool(rows) and all(x.get("restored") for x in rows)
        else:
            at_old = bool(e.get("ip")) and e.get("ip") in ips

        if at_old:
            out.append(d)

    return out


def _temp_mark(plan_id, value: str) -> None:
    """What became of the temporary tunnels of a plan, in its line of the history: "kept" (they are the tunnels now) or "returned" (the old ones carry on; such a line does not count as a failover of the server)."""
    with _STATE_LOCK:
        s = _state()

        for h in s["history"]:
            if str(h.get("id")) == str(plan_id) and h.get("temp"):
                h["temp"] = value

        _save(s)


def _temp_look(e: dict) -> dict:
    """What the watch reads: is the Iran server on (and not cut off), and the state of each old tunnel that is still on it."""
    with session() as db:
        srv = db.get(Server, int(e["server_id"]))
        on = srv is not None and srv.online is True and not is_cut(srv) and not is_netcut(srv)
        olds = []

        for it in e.get("items") or []:
            row = db.get(Tunnel, int(it["old"]))

            if row is not None and row.iran_server_id == int(e["server_id"]):
                olds.append((str(row.state), int(row.state_since or 0)))

    return {"on": on, "olds": olds}


def temp_verdict(look: dict, now: float, until: float, hold: int = TEMP_HOLD, slack: int = TEMP_SLACK) -> str:
    """Pure: "back" - the server is on and EVERY old tunnel has been up for `hold` seconds: they carry on; "over" - the time is over (or no old tunnel is left): the temporary tunnels stay; "wait" - neither yet.
    All or nothing: a DNS record must point at a server that carries every tunnel it serves. A server that is on when the time is over gets `slack` seconds more for its tunnels to come up."""
    olds = look.get("olds") or []

    if not olds:
        return "over"

    if look.get("on") and look.get("on_for", hold) >= hold and all(state == "up" and now - since >= hold for state, since in olds):
        return "back"

    if now < until:
        return "wait"

    return "wait" if look.get("on") and now < until + slack else "over"


def _clock() -> float:      # tests replace it
    return time.time()


def _temp_wait(aid: int, e: dict) -> bool:
    """Watch until the server is back (True) or the time is over (False). The server must have answered for TEMP_HOLD seconds in a row as THIS watch saw it (`on_for`): the state of a tunnel on a server that could not
    be asked may still say "up" from before the cut."""
    on_since = None

    while True:
        now = _clock()
        look = _temp_look(e)
        on_since = (on_since or now) if look["on"] else None
        look["on_for"] = now - on_since if on_since else 0
        verdict = temp_verdict(look, now, float(e["until"]))

        if verdict != "wait":
            return verdict == "back"

        _sleep(TEMP_POLL)


def _temp_back(aid: int, e: dict) -> bool:
    """The server is back inside the time: the DNS goes back, the temporary tunnels are removed once it has settled, the old tunnels carry on as they were."""
    mins = max(1, int(_clock() - int(e.get("since") or e["at"])) // 60)
    resumed = int(e.get("dns_back") or 0)

    if resumed:          # (1.69.389) the records had been sent back before the panel restarted: the watch goes on from THERE - judged anew, a time that is long over would remove the old tunnels the records point at
        autopilot._say(aid, f"The DNS of {e['server']} was sent back to it {max(0, int(_clock() - resumed)) // 60} minute(s) ago, before the panel restarted: the watch goes on from there. When its old tunnel(s) work, the temporary one(s) on {e['target']['name']} are removed; "
                            "when they do not, the records follow the temporary ones again.")
    else:
        autopilot._say(aid, f"{e['server']} is back and its {len(e['items'])} tunnel(s) are up again, {mins} minute(s) after it went off: they carry on. The DNS goes back; the temporary tunnel(s) on {e['target']['name']} are removed once it has settled.")

    with _STATE_LOCK:
        todo = sorted({str(x.get("plan_id")) for x in _state()["dns_log"] if str(x.get("plan_id")) in _temp_ids(e) and not x.get("restored")})

    if not resumed:
        _temp_note(e["id"], dns_back=int(_clock()))          # (written BEFORE the first record goes back: a restart in the middle puts the rest back and goes on)

    try:
        with _TEMP_UNDO:                            # (the parts of one server come back at the same moment: one puts its records back at a time)
            back = [x for pid in todo for x in undo(pid)]    # (no record had followed: nothing to put back)
    except (RuntimeError, ValueError) as ex:
        autopilot._say(aid, f"The DNS could not be put back ({str(ex)[:160]}): nothing is removed. Both the old and the temporary tunnels run; look at the records of {e['server']} under Tunnels → CDN.")

        with session() as db:
            emit(db, "bad", "actions", f"Doctor: {e['server']} is back, but the DNS could not be put back ({str(ex)[:120]}): the temporary tunnels on {e['target']['name']} are kept, look at the records by hand.", e["server"])

        return False

    for x in back:
        autopilot._say(aid, f"DNS {x.get('fqdn')}: {x.get('new')} → {x.get('old')} again")

    grace = int(e.get("grace") or 0) if back else max(0, int(e.get("grace") or 0) - int(_clock() - resumed)) if resumed else 0          # (a watch taken up again waits only what is left of it)

    if grace > 0:
        autopilot._say(aid, f"The temporary tunnels stay for {max(1, grace // 60)} more minute(s) (the records' TTL + 5), so that nobody who still holds their address is cut…")
        _sleep(grace)

    if temp_verdict(_temp_look(e), _clock(), 0, hold=0, slack=0) != "back":          # (it went off again while the DNS settled: the temporary tunnels are what works)
        autopilot._say(aid, f"{e['server']} went off again while the DNS settled: the records go to {e['target']['name']} again and the temporary tunnels stay.")

        _temp_note(e["id"], dns_back=0)          # (the records follow the temporary tunnels again)

        if e.get("dns"):
            _d, _e, logged = _apply_dns(aid, {"id": f"{e['id']}-again", "server": e["server"], "ip": e["ip"], "target": e["target"], "dns": e["dns"]})

            with _STATE_LOCK:
                s = _state()
                s["dns_log"].extend(logged)
                _save(s)

        return _temp_stay(aid, e)

    ok = True

    for it in e["items"]:
        with session() as db:
            row = db.scalar(select(Tunnel).where(Tunnel.name == it["temp"]))
            rid = row.id if row is not None else None

        if rid is not None:
            autopilot._wait_quiet(aid, rid, QUIET_LIMIT, loss_counts=False, conns=lambda rid=rid: _open_conns(rid))          # (the users that still hold the temporary address leave first; half an hour at the most)
            ok = _temp_remove(aid, it["temp"], e["target"]["name"]) and ok

    _temp_mark(e["id"], "returned")

    with session() as db:
        emit(db, "ok" if ok else "warn", "actions", f"Doctor: {e['server']} came back {mins} minute(s) after it went off: its {len(e['items'])} tunnel(s) carry on as they were, the temporary tunnel(s) on {e['target']['name']} "
             + ("were removed" if ok else "could not all be removed") + f", {len(back)} DNS record(s) point at it again.", e["server"])

    _notice(f"{'✅' if ok else '⚠'} Doctor: {e['server']} came back {mins} minute(s) after it went off. Its tunnels carry on as they were; the temporary tunnel(s) on {e['target']['name']} "
            + ("were removed" if ok else "could not all be removed") + f" and {len(back)} DNS record(s) point at {e['server']} again.")
    return ok


def _temp_stay(aid: int, e: dict) -> bool:
    """The server did not come back in time: the temporary tunnels are the tunnels now - the old ones are removed (their files on a server that is still off are purged when it is back) and the new ones take their names."""
    from . import builder, doctor

    with session() as db:
        srv = db.get(Server, int(e["server_id"]))
        src_on = srv is not None and srv.online is True and not is_cut(srv) and not is_netcut(srv)

    mins = max(1, int(_clock() - int(e.get("since") or e["at"])) // 60)
    autopilot._say(aid, f"{e['server']} is not back {mins} minute(s) after it went off: the temporary tunnel(s) on {e['target']['name']} are the tunnels now, the old one(s) are removed.")
    names, leftover, errors = [], [], []
    strays = _temp_strays(e)

    if strays:          # (1.69.389) a record that points at the old server (sent back by a watch that was cut short, or by hand) follows the temporary tunnels BEFORE an old one is removed
        autopilot._say(aid, f"{len(strays)} DNS record(s) of these tunnels point at {e['server']}: they are pointed at {e['target']['name']} before an old tunnel is removed.")
        _done, bad, logged = _apply_dns(aid, {"id": f"{e['id']}-stay", "server": e["server"], "ip": e["ip"], "target": e["target"], "dns": strays})

        with _STATE_LOCK:
            s = _state()
            s["dns_log"].extend(logged)
            _save(s)

        if bad:
            autopilot._say(aid, f"{len(bad)} record(s) could not be pointed at {e['target']['name']}: NO old tunnel is removed. Both the old and the temporary tunnels stay in the list; look at the records of {e['server']} under Tunnels → CDN.")

            with session() as db:
                emit(db, "bad", "actions", f"Doctor: {e['server']} did not come back, but {len(bad)} DNS record(s) could not be pointed at {e['target']['name']}: its old tunnels are kept, look at the records by hand.", e["server"])

            return False

        if src_on and logged and e.get("grace"):
            autopilot._say(aid, f"The old tunnels stay for {max(1, int(e['grace']) // 60)} more minute(s) (the records' TTL + 5), so that nobody who still holds the old address is cut…")
            _sleep(int(e["grace"]))


    for it in e["items"]:
        with session() as db:
            old = db.get(Tunnel, int(it["old"]))
            there = old is not None and old.iran_server_id == int(e["server_id"])
            new = db.scalar(select(Tunnel).where(Tunnel.name == it["temp"]))
            new_id = new.id if new is not None else None

        if new_id is None:
            autopilot._say(aid, f"{it['name']}: its temporary tunnel {it['temp']} is not in the list any more: the old one is left as it is.")
            errors.append(f"{it['name']}: the temporary tunnel is gone")
            continue

        if there and not _new_is_up(it["temp"]):          # (never: the old one removed while the new one does not work)
            autopilot._say(aid, f"{it['name']}: the temporary tunnel {it['temp']} is not up, so the old one is NOT removed. Both stay in the list: remove one by hand when it is clear which works.")
            errors.append(f"{it['name']}: the temporary tunnel is not up, the old one is kept")
            continue

        if there:
            try:
                res = builder.delete_tunnel(int(it["old"]), trash=True, skip_offline=not src_on)
                autopilot._say(aid, f"{it['name']}: the old tunnel on {e['server']} removed: " + "; ".join(res))

                if not src_on and it.get("left"):
                    leftover.append(it["left"])
            except (ValueError, RuntimeError) as ex:
                autopilot._say(aid, f"{it['name']}: the old tunnel could not be removed ({str(ex)[:120]}); it is still in the list beside {it['temp']}.")
                errors.append(f"{it['name']}: the old tunnel could not be removed")
                continue

        final = it["temp"]

        try:
            builder.rename_tunnel(new_id, it["name"], custom=bool(it.get("hand")))
            final = builder.follow_move(it["name"], bool(it.get("hand")))

            if final != it["name"]:
                autopilot._say(aid, f"{it['name']}: renamed {final} (it runs on {e['target']['name']} now).")
        except ValueError as ex:
            autopilot._say(aid, f"{it['temp']}: keeps its name ({str(ex)[:100]})")

        names.append(final)

    ok = not errors
    plan = {"id": e["id"], "reason": "down", "why": e.get("why", ""), "tunnels": e.get("tunnels") or [], "server_id": e["server_id"], "server": e["server"], "ip": e.get("ip"), "target": e["target"], "dns": e.get("dns") or []}

    if names:
        doctor.record_move(plan, names, leftover, ok)          # (the ledger: they return to their server after its healthy hour, as every failover's tunnels do)

    _temp_mark(e["id"], "kept")

    with session() as db:
        emit(db, "ok" if ok else "warn", "actions", f"Doctor: {e['server']} did not come back in {mins} minutes: {len(names)}/{len(e['items'])} temporary tunnel(s) on {e['target']['name']} are the tunnels now, the old ones were removed"
             + (f"; {len(errors)} problem(s): {'; '.join(errors)}" if errors else "") + ".", e["server"])

    _notice(f"{'✅' if ok else '⚠'} Doctor: {e['server']} did not come back in {mins} minutes: its {len(names)} tunnel(s) stay on {e['target']['name']} now and the old ones were removed."
            + (f" Problems: {'; '.join(errors)}" if errors else "") + " Undo: Tunnels → Tunnel Doctor → Moves.")
    return ok


def _temp_end(aid: int, e: dict) -> bool:
    """Watch the temporary tunnels of one plan to their end. When it ends - well or with an error - the record is dropped: nothing is tried again for ever, and when it stopped in the middle both tunnels are still
    there. A process that dies in the middle drops nothing: `resume_temp` takes the watch up."""
    key = str(e["id"])
    _TEMPING.add(key)

    try:
        res = _temp_back(aid, e) if e.get("dns_back") or _temp_wait(aid, e) else _temp_stay(aid, e)          # (`dns_back`: taken up after a restart that fell into the wait for the DNS - see `_temp_back`)
    except Exception as ex:
        log.exception("the temporary tunnels of %s could not be brought to their end", e.get("server"))
        autopilot._say(aid, f"The watch of the temporary tunnels of {e.get('server')} stopped: {str(ex)[:160]}. Nothing more is removed: look at its tunnels by hand (the old ones and the temporary ones may both be in the list).")

        with session() as db:
            emit(db, "bad", "actions", f"Doctor: the watch of the temporary tunnels of {e.get('server')} stopped ({str(ex)[:120]}): look at its tunnels by hand.", str(e.get("server") or ""))

        res = False

    _temp_drop(key)
    _TEMPING.discard(key)
    return res


def _temp_ends(aid: int, entries: list[dict]) -> list[bool]:
    """The ends of several plans of one server (its parts) at the same time: they share the ten minutes."""
    if len(entries) == 1:
        return [_temp_end(aid, entries[0])]

    with ThreadPoolExecutor(len(entries)) as ex:
        return list(ex.map(lambda e: _temp_end(aid, e), entries))


def _temp_tail(aid: int, p: dict, built: list, lefts: dict, gone: list, dns_left: list, early: tuple, finish: bool) -> bool:
    """After the temporary tunnels of a dead server were built (`temp_one`): the records that are left follow, the plan goes into the history, the watch is written down - and run here, unless the plan is a part of
    a server's plans (`_run_parts` runs the watches of all parts together)."""
    release(p)
    total, moved = len(p["tunnels"]), len(built)
    all_done = moved + len(gone) == total
    done_dns, errors, logged = list(early[0]), list(early[1]), list(early[2])

    if built:
        _temp_keep(p, built, lefts, list(p["dns"]))          # (written down BEFORE the records that are left change: a restart of the panel in the middle finds the watch; it is written again below with the records that really followed)

    if all_done:
        follow, stay = list(dns_left), []
    else:
        follow, stay = _follows(dns_left, {int(b[0]) for b in built} | {int(x) for x in gone})
        autopilot._say(aid, f"{moved} of {total} tunnels have a temporary tunnel" + (f" ({len(gone)} more were taken by another move)" if gone else "") + ": only the DNS record(s) that serve nothing but those follow (records must not point at a server that does not carry all of their tunnels).")

    d_, e_, l_ = _apply_dns(aid, {**p, "dns": follow})
    done_dns += d_
    errors += e_
    logged += l_
    _say_left(aid, p if all_done else {**p, "left_alone": [{"fqdn": d["fqdn"], "tunnels": d.get("serves") or []} for d in stay]})
    _follow_later(p, d_)
    ok = all_done and not errors
    other = f" (+{len(gone)} taken by another move)" if gone else ""

    left_n = max(0, total - moved - len(gone))

    if p["tunnels"] and p.get("target"):
        if moved == 0 and len(gone) < total:
            mark_bad_target(p["target"]["id"], "a failover moved not one tunnel to it")
        elif moved:
            clear_bad_target(p["target"]["id"])

            if left_n and p.get("reason", "down") == "down":
                mark_avoid(p["server_id"], p["target"]["id"])          # (1.69.361: what stayed behind is built on ANOTHER server)
            elif not left_n and p.get("reason", "down") == "down":
                clear_avoid(p["server_id"])

    with _STATE_LOCK:
        s = _state()
        s["dns_log"].extend(logged)
        s["pending"] = [x for x in s["pending"] if x["id"] != p["id"]]
        s["history"].append({"id": p["id"], "at": int(time.time()), "server_id": p["server_id"], "server": p["server"], "ip": p["ip"], "reason": p.get("reason", "down"), "target": p["target"],
                             "moved": moved, "gone": len(gone), "tunnels": total, "left": left_n, "dns": done_dns, "errors": errors, "ok": ok, "undone": False, **({"part": True} if p.get("part") else {}),
                             **({"temp": "wait", "until": int(p["temp_until"])} if built else {})})
        _save(s)

    if not built:
        with session() as db:
            emit(db, "ok" if ok else "warn", "actions", f"Doctor: {p['server']} → {p['target']['name']} ({p['why']}): {moved}/{total} temporary tunnels built{other}, {len(done_dns)} DNS record(s) changed" + (f", {len(errors)} failed" if errors else "") + ".", p["server"])

        _notice(f"{'✅' if ok else '⚠'} Doctor: {p['server']} → {p['target']['name']} ({p['why']}): {moved}/{total} temporary tunnels built{other}." + (f" Errors: {'; '.join(errors)}" if errors else ""))

        if finish:
            autopilot._say(aid, "Done." if ok else "Done with problems: look at the lines above.", done=True, ok=ok)

        return ok

    names = {str(d.get("fqdn")) for d in done_dns}
    entry = _temp_keep(p, built, lefts, [d for d in p["dns"] if str(d.get("fqdn")) in names])
    told = (f"{moved}/{total} temporary tunnel(s) built on {p['target']['name']}{other}, {len(done_dns)} DNS record(s) now point at {p['target']['ip']}" + (f", {len(errors)} failed" if errors else "")
            + f". The old tunnels on {p['server']} are kept until {_hm(entry['until'])}: when it is back by then they carry on and the temporary ones are removed; when it is not, the old ones are removed.")
    autopilot._say(aid, told)

    with session() as db:
        emit(db, "warn", "actions", f"Doctor: {p['server']} ({p['why']}): {told}", p["server"])

    _notice(f"🔶 Doctor: {p['server']} ({p['why']}): {told}" + (f" Errors: {'; '.join(errors)}" if errors else ""))
    held = getattr(_HOLD, "items", None)

    if held is not None:                               # (a part of a server's plans: `_run_parts` watches them all together)
        held.append(entry)
        return ok

    res = _temp_end(aid, entry)

    if finish:
        autopilot._say(aid, "Done." if ok and res else "Done with problems: look at the lines above.", done=True, ok=ok and res)

    return ok and res


def _temp_resume(aid: int, entries: list[dict]) -> bool:
    """The story of a watch that a restart of the panel cut short: the same watch, with what was written down."""
    autopilot.mass_begin()

    try:
        e = entries[0]
        autopilot._say(aid, f"The temporary tunnels of {e['server']} on {', '.join(sorted({x['target']['name'] for x in entries}))} were being watched when the panel restarted: the watch goes on (the old tunnels are kept until {_hm(e['until'])}).")
        oks = _temp_ends(aid, entries)
        autopilot._say(aid, "Done." if all(oks) else "Done with problems: look at the lines above.", done=True, ok=all(oks))
        return all(oks)
    finally:
        autopilot.mass_end()


def resume_temp() -> None:
    """Job (with `resume_finish`, every minute): take up the watch of temporary tunnels that no thread of this process runs - a restart of the panel cut it short. One story per Iran server."""
    with _STATE_LOCK:
        todo = [x for x in _state()["temp"] if str(x["id"]) not in _TEMPING]

    groups: dict[str, list[dict]] = {}

    for x in todo:
        groups.setdefault(str(x.get("server")), []).append(x)

    for server, entries in groups.items():
        keys = [str(x["id"]) for x in entries]
        _TEMPING.update(keys)

        try:
            autopilot._start(f"failover {server}", _temp_resume, entries, action="move", source="auto")
        except ValueError as e:          # (a story of this server runs already, or the panel is read-only)
            _TEMPING.difference_update(keys)
            log.info("the watch of the temporary tunnels of %s is not taken up now: %s", server, str(e)[:100])


def _work(aid: int, p: dict, finish: bool = True) -> bool:
    """The move (see `_work_inner`). Whatever ends it - a crash, an exception - the record of its end is no longer run by this process: `resume_finish` may take it up."""
    try:
        return _work_inner(aid, p, finish)
    finally:
        _FINISHING.discard(str(p.get("id")))


def _work_inner(aid: int, p: dict, finish: bool = True) -> bool:
    """Inside story `aid`: move the tunnels, then - when all moved (or are gone: another story took them already) - the DNS. When the source server is on, the new tunnels are
    built and checked FIRST, the DNS changed, the old tunnels kept for the TTL + 5 minutes, and only then removed (nobody is cut).
    When it is off, the old tunnels are dropped at once (their files are purged when it is back), and when only some of them moved the records that serve nothing but those follow.
    Returns True when everything was done."""
    from . import builder, doctor

    with session() as db:
        src = db.get(Server, p["server_id"])
        src_on = src is not None and src.online is True and not is_cut(src) and not is_netcut(src)          # (a server that is cut from abroad cannot be reached to wait for its old tunnels: the failover way, like a dead one)

    temp_mode = not src_on and bool(p.get("temp_until")) and p.get("reason", "down") == "down"          # (1.69.345) a server that went off: TEMPORARY tunnels beside the old ones, which are kept until `temp_until`

    autopilot._say(aid, f"{'Move' if src_on else 'Failover'} of {p['server']} ({p['why']}): {len(p['tunnels'])} tunnel(s) → {p['target']['name']}, {len(p['dns'])} DNS record(s) → {p['target']['ip']}"
                   + (" - the server is on: the new tunnels are built first, the old ones stay until the DNS has settled." if src_on and p["tunnels"] else "")
                   + (f" - the new tunnels are TEMPORARY: the old ones are kept until {_hm(p['temp_until'])}; when the server is back by then they carry on." if temp_mode and p["tunnels"] else ""))

    if p.get("ports_note"):
        autopilot._say(aid, p["ports_note"])

    if p["tunnels"] and PUSH_CHECK:
        ok_push, how = target_pushable(p["target"]["id"])          # (1.69.260: BEFORE anything is touched - a target that cannot be pushed a file only ever fails the build, after the old tunnels were taken off)

        if not ok_push:
            mark_bad_target(p["target"]["id"], how)
            autopilot._say(aid, f"{p['target']['name']} cannot take the tunnels: {how}. Nothing was touched; choose another Iran server" + (" (the Doctor does that by itself)." if p.get("reason") == "down" else "."), done=finish, ok=False)

            with session() as db:
                emit(db, "warn", "actions", f"Doctor: {p['server']} → {p['target']['name']} not started: {how}.", p["server"])

            return False

        autopilot._say(aid, f"{p['target']['name']} takes files from the panel ({how}).")
    moved, moved_names, leftover = 0, [], []
    moved_ids: list[int] = []                         # the tunnels that moved (1.69.243)
    gone: list[int] = []                              # the tunnels that were not on this server any more when their turn came: another story moved them (1.69.243)
    built: list[tuple[int, str, dict]] = []          # (old tunnel id, temp name, snapshot) while both run
    pairs: dict = {}                                  # (target, foreign) -> the test of the tunnel types of that pair
    dns_left = list(p["dns"])                         # (1.69.262) the records not re-pointed yet: a record follows as soon as EVERY tunnel it serves has moved, not after the last tunnel of the server
    early: tuple[list, list, list] = ([], [], [])     # what those early records did: done, errors, logged
    carried: set[int] = set()                         # the tunnels of this server that have moved so far
    dns_lock = threading.Lock()

    def dead_one(t: dict) -> tuple[str, dict | None]:
        """One tunnel of a server that is off: what is left of it there, and its name when it was moved. The tunnels of one server go together (1.69.230: they were built one after the other)."""
        left = None

        if _vanished(t["id"], p["server_id"]):
            autopilot._say(aid, f"{t['name']}: it is not on {p['server']} any more (another move took it): nothing to do for it here.")
            gone.append(t["id"])
            return "", None

        try:
            snap = plan_snap(p, t["id"], autopilot._snapshot(t["id"]))
            kw = {"snap": snap} if p.get("drop") else {}          # (1.69.304: the build must see the port list without the ports left behind; otherwise the call stays as it was)

            with session() as db:
                row = db.get(Tunnel, t["id"])

                if row is not None and row.iran is not None and (row.iran.online is False or is_cut(row.iran) or is_netcut(row.iran)):
                    left = _leftover({**snap, "port": row.port}, p["server_id"])

            fast = _crowd_kind(aid, snap, p["target"]) or _fast_kind(aid, snap, p["target"])          # (1.69.352: in a crowd the lightest type known to work on the new pair comes before the tunnel's own)
            kind = fast or _best_kind(aid, snap, p["target"], pairs, first_ok=True)      # (a dead server: the first type that connects, in the Doctor's order - no time for a full comparison)

            if alive_again(t["id"]):          # (1.69.350: asked AFTER the wait for the tests, right before the old tunnel would be taken away)
                autopilot._say(aid, f"{snap['name']}: it is up again on {p['server']} - the server came back while this move waited for its turn. It is NOT replaced: taking a working tunnel away to build it on "
                                    f"{p['target']['name']} would cut its users. Move it again if you still want it there: with the server on, the new tunnel is built first and nobody is cut.")
                return "", None

            ok = autopilot._replace(aid, t["id"], p["target"]["id"], snap["foreign_id"], kind, f"Failover: {p['why']}.", skip_offline=True, **kw)

            if not ok and fast:                                                  # (1.69.262: the type built without a test did not come up: the types are tested now, as before)
                autopilot._say(aid, f"{snap['name']}: {fast} did not build on {p['target']['name']}: the types are tested now.")
                kind = _best_kind(aid, snap, p["target"], pairs, first_ok=True)
                ok = autopilot._replace(aid, t["id"], p["target"]["id"], snap["foreign_id"], kind, f"Failover: {p['why']}.", skip_offline=True, **kw)

            if ok:
                new = builder.follow_move(snap["name"], bool((snap.get("record") or {}).get("custom_name")))          # (1.69.243: the rebuilt tunnel runs on the new Iran server: a name the panel made follows it)

                if new != snap["name"]:
                    autopilot._say(aid, f"{snap['name']}: renamed {new} (it runs on {p['target']['name']} now).")

                with dns_lock:                                                   # (1.69.262: the records that serve only tunnels that have moved follow NOW - the configs behind them are back after the TTL, not after the slowest tunnel)
                    carried.add(t["id"])
                    follow, stay = _follows(dns_left, carried | set(gone))
                    dns_left[:] = stay

                    if follow:
                        d_, e_, l_ = _apply_dns(aid, {**p, "dns": follow})
                        early[0].extend(d_)
                        early[1].extend(e_)
                        early[2].extend(l_)
                        _follow_later(p, d_)

                return new, left
        except (ValueError, RuntimeError) as e:
            if str(e) == "tunnel not found":                     # (it went between the look above and the snapshot: the same as gone)
                gone.append(t["id"])
                autopilot._say(aid, f"{t['name']}: it is not here any more (another move took it): nothing to do for it.")
            else:
                autopilot._say(aid, f"{t['name']}: not moved: {str(e)[:160]}")
        except Exception as e:      # (one tunnel must not stop the others that are built at the same time)
            log.exception("failover: %s", t["name"])
            autopilot._say(aid, f"{t['name']}: not moved: {str(e)[:160]}")

        return "", left

    lefts: dict[int, dict] = {}                       # (1.69.345) what each old tunnel leaves on its dead server, for the moment it is removed
    reserved: set[str] = set()                        # ... the names taken by the temporary tunnels that are being built right now
    name_lock = threading.Lock()

    def temp_one(t: dict) -> tuple[str, dict | None]:
        """(1.69.345) One tunnel of a server that is off, the temporary way: a new tunnel is built BESIDE it on the target (the old one is not touched - its half on the foreign server keeps running, so it works again the
        moment its Iran server is back), and the records that serve only tunnels that have a temporary one follow at once. Returns the temporary tunnel's name ('' when none was built)."""
        if _vanished(t["id"], p["server_id"]):
            autopilot._say(aid, f"{t['name']}: it is not on {p['server']} any more (another move took it): nothing to do for it here.")
            gone.append(t["id"])
            return "", None

        try:
            snap = plan_snap(p, t["id"], autopilot._snapshot(t["id"]))

            if autopilot.is_protected(snap["record"]):
                autopilot._say(aid, f"{snap['label']} is protected: the Doctor builds no temporary tunnel for it and does not move it.")
                return "", None

            with session() as db:
                row = db.get(Tunnel, t["id"])
                port = int(row.port or 0) if row is not None else 0

            old_kind = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])

            with name_lock:
                temp = reserve_name(snap["name"], str((snap.get("record") or {}).get("slug") or ""))          # (1.69.350: promised by one book for every plan of the process - `reserved` knew only the tunnels of this plan)
                reserved.add(temp)

            try:
                fast = _crowd_kind(aid, snap, p["target"]) or _fast_kind(aid, snap, p["target"])          # (1.69.352: in a crowd the lightest type known to work on the new pair comes before the tunnel's own)
                kind = fast or _best_kind(aid, snap, p["target"], pairs, first_ok=True)
                autopilot._say(aid, f"{snap['name']}: building a temporary {kind} tunnel on {p['target']['name']} as {temp} (the old one on {p['server']} is kept)…")
                ok, story = _temp_build(snap, temp, p["target"]["id"], kind, old_kind)

                if not ok and fast:
                    autopilot._say(aid, f"{snap['name']}: {fast} did not build on {p['target']['name']}: the types are tested now.")
                    kind = _best_kind(aid, snap, p["target"], pairs, first_ok=True)
                    ok, story = _temp_build(snap, temp, p["target"]["id"], kind, old_kind)
            finally:
                free_name(temp)

            if not ok:
                autopilot._say(aid, f"{snap['name']}: the temporary tunnel did not come up ({story[-1][:120] if story else '?'}); nothing changes for it.")
                return "", None

            if _not_carrying(aid, [(t["id"], temp, snap)]):
                _temp_remove(aid, temp, p["target"]["name"])
                return "", None

            with dns_lock:
                built.append((t["id"], temp, snap))
                lefts[t["id"]] = _leftover({**snap, "port": port}, p["server_id"])
                carried.add(t["id"])
                follow, stay = _follows(dns_left, carried | set(gone))
                dns_left[:] = stay

                if follow:
                    d_, e_, l_ = _apply_dns(aid, {**p, "dns": follow})
                    early[0].extend(d_)
                    early[1].extend(e_)
                    early[2].extend(l_)
                    _follow_later(p, d_)

            _detour(aid, p, snap, temp)          # (1.69.353: outside the lock of the records - the cut server is asked through another Iran server, which takes seconds)
            return temp, None
        except (ValueError, RuntimeError) as e:
            if str(e) == "tunnel not found":
                gone.append(t["id"])
                autopilot._say(aid, f"{t['name']}: it is not here any more (another move took it): nothing to do for it.")
            else:
                autopilot._say(aid, f"{t['name']}: no temporary tunnel: {str(e)[:160]}")
        except Exception as e:      # (one tunnel must not stop the others that are built at the same time)
            log.exception("failover (temporary): %s", t["name"])
            autopilot._say(aid, f"{t['name']}: no temporary tunnel: {str(e)[:160]}")

        return "", None

    if not src_on:
        with ThreadPoolExecutor(max(1, min(PARALLEL_TUNNELS, len(p["tunnels"])))) as ex:
            for t, (name, left) in zip(p["tunnels"], ex.map(temp_one if temp_mode else dead_one, p["tunnels"])):
                if left:
                    leftover.append(left)

                if name:
                    moved += 1
                    moved_names.append(name)
                    moved_ids.append(t["id"])

    if temp_mode:
        return _temp_tail(aid, p, built, lefts, gone, dns_left, early, finish)

    for t in p["tunnels"] if src_on else []:
        if _vanished(t["id"], p["server_id"]):
            autopilot._say(aid, f"{t['name']}: it is not on {p['server']} any more (another move took it): nothing to do for it here.")
            gone.append(t["id"])
            continue

        try:
            snap = plan_snap(p, t["id"], autopilot._snapshot(t["id"]))
            kind = old_kind = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])
            temp = reserve_name(snap["name"], str((snap.get("record") or {}).get("slug") or ""))

            try:
                autopilot._say(aid, f"{snap['name']}: building the new {kind} tunnel on {p['target']['name']} as {temp} (the old one keeps running)…")
                prefer = str((p.get("prefer") or {}).get(t["id"]) or "")
                home = p.get("reason") == "return" and not prefer and PICK_BEST          # (1.69.350) a return: the tunnel goes back to the server it ran on an hour ago - it is built there as the type it runs as now, without the five minutes of tests (one at a time for the whole panel) every tunnel of an outage waited for; the types are tested when that type does not build

                if home:
                    autopilot._say(aid, f"{snap['name']}: {old_kind} is built at once, the type it runs as now - it goes back to its own server, the types are not tested again first.")
                else:
                    kind = _best_kind(aid, snap, p["target"], pairs, prefer=prefer)

                ok, story = autopilot._wait(autopilot._build_kind({**snap, "name": temp}, p["target"]["id"], snap["foreign_id"], kind, snap["record"].get("opts") if kind == old_kind else None))

                if not ok and home:
                    autopilot._say(aid, f"{snap['name']}: {old_kind} did not build on {p['target']['name']}: the types are tested now.")
                    kind = _best_kind(aid, snap, p["target"], pairs)
                    ok, story = autopilot._wait(autopilot._build_kind({**snap, "name": temp}, p["target"]["id"], snap["foreign_id"], kind, snap["record"].get("opts") if kind == old_kind else None))
            finally:
                free_name(temp)

            if not ok:
                autopilot._say(aid, f"{snap['name']}: the new tunnel did not come up ({story[-1][:120] if story else '?'}); the old one stays.")
                break

            built.append((t["id"], temp, snap))
            moved += 1
            moved_ids.append(t["id"])
        except (ValueError, RuntimeError) as e:
            if str(e) == "tunnel not found":
                gone.append(t["id"])
                autopilot._say(aid, f"{t['name']}: it is not here any more (another move took it): nothing to do for it.")
            else:
                autopilot._say(aid, f"{t['name']}: not moved: {str(e)[:160]}")

    release(p)                                         # (the tunnels are where they go now: the ranking counts them itself)
    total = len(p["tunnels"])
    all_done = moved + len(gone) == total              # (1.69.243: a tunnel that another story already took away is done, not failed)

    if built and all_done and _not_carrying(aid, built):
        all_done = False                               # (the branch below takes the new halves away again and leaves the DNS alone)

    done_dns, errors, logged = list(early[0]), list(early[1]), list(early[2])

    if not all_done and not src_on:                    # the old tunnels are gone already: the ones that moved are where they go; the records that serve only them follow (1.69.243)
        follow, stay = _follows(dns_left, set(moved_ids) | set(gone))
        autopilot._say(aid, f"{moved} of {total} tunnels moved" + (f" ({len(gone)} more were taken by another move)" if gone else "") + f": only the {len(follow) + len(done_dns)} DNS record(s) that serve nothing but tunnels that moved follow them (records must not point at a server that does not carry all of their tunnels).")
        d_, e_, l_ = _apply_dns(aid, {**p, "dns": follow})
        done_dns += d_
        errors += e_
        logged += l_
        _say_left(aid, {**p, "left_alone": [{"fqdn": d["fqdn"], "tunnels": d.get("serves") or []} for d in stay]})
        _follow_later(p, d_)
    elif not all_done:
        autopilot._say(aid, f"{moved} of {total} tunnels moved: the DNS is NOT changed (records must not point at a server that does not carry all of their tunnels).")

        for _, temp, _ in built:                      # make before break: nothing was broken, so the new halves go again
            with session() as db:
                row = db.scalar(select(Tunnel).where(Tunnel.name == temp))

            if row is not None:
                try:
                    builder.delete_tunnel(row.id)
                    autopilot._say(aid, f"{temp} removed again.")
                except (ValueError, RuntimeError) as e:
                    autopilot._say(aid, f"{temp}: not removed: {str(e)[:120]}")

        moved = 0
        built = []
    else:
        began = time.time()                               # (1.69.312: the half hour an old tunnel may live on is counted from here, the change of the DNS)

        if built:
            _keep_tail(p, built, began, dns_left)         # (the next version: written down before the first record changes, with the records that are still to follow - `resume_finish`)

        d_, e_, l_ = _apply_dns(aid, {**p, "dns": dns_left})          # (what is left: the records that did not follow early - a whole move's records that serve no tunnel, or all of them when the old server was on)
        done_dns += d_
        errors += e_
        logged += l_
        _say_left(aid, p)
        _follow_later(p, d_)

        if built:
            try:
                if done_dns:
                    ttl = max((int(d.get("ttl") or 0) if int(d.get("ttl") or 0) > 1 else 300) for d in p["dns"])
                    grace = min(TTL_WAIT_MAX, ttl + TTL_GRACE)
                    autopilot._say(aid, f"The old tunnels stay for {grace // 60} more minutes (the records' TTL + 5), so that nobody who still holds the old address is cut…")
                    _sleep(grace)

                for old_id, temp, snap in built:
                    final = _finish_old(aid, p["server"], p["target"]["name"], old_id, temp, snap["name"], bool((snap.get("record") or {}).get("custom_name")), began, errors)
                    _drop_tail_item(p["id"], old_id)

                    if final is not None:
                        moved_names.append(final)

                _drop_tail(p["id"])
            finally:
                _FINISHING.discard(str(p["id"]))

    ok = all_done and not errors
    other = f" (+{len(gone)} taken by another move)" if gone else ""

    left_n = max(0, total - moved - len(gone))

    if p["tunnels"] and p.get("target"):
        if moved == 0 and len(gone) < total and p.get("reason") in ("down", "manual", "quality", "resources", "capacity"):
            mark_bad_target(p["target"]["id"], "a failover moved not one tunnel to it")          # (1.69.260: the next try picks another server)
        elif moved:
            clear_bad_target(p["target"]["id"])

            if left_n and p.get("reason") == "down":
                mark_avoid(p["server_id"], p["target"]["id"])          # (1.69.361: what stayed behind is built on ANOTHER server)
            elif not left_n and p.get("reason") == "down":
                clear_avoid(p["server_id"])

    with _STATE_LOCK:                                  # (the plans of an outage end at about the same time: one reads, changes and saves the record at a time)
        s = _state()
        s["dns_log"].extend(logged)
        s["pending"] = [x for x in s["pending"] if x["id"] != p["id"]]
        s["history"].append({"id": p["id"], "at": int(time.time()), "server_id": p["server_id"], "server": p["server"], "ip": p["ip"], "reason": p.get("reason", "down"), "target": p["target"],
                             "moved": moved, "gone": len(gone), "tunnels": total, "left": left_n, "dns": done_dns, "errors": errors, "ok": ok, "undone": False, **({"part": True} if p.get("part") else {})})
        _save(s)

    if p["tunnels"]:
        doctor.record_move(p, moved_names, leftover, ok)

    with session() as db:
        emit(db, "ok" if ok else "warn", "actions", f"Doctor: {p['server']} → {p['target']['name']} ({p['why']}): {moved}/{total} tunnels moved{other}, {len(done_dns)} DNS record(s) changed" + (f", {len(errors)} failed" if errors else "") + ".", p["server"])

    _notice(f"{'✅' if ok else '⚠'} Doctor: {p['server']} → {p['target']['name']} ({p['why']}): {moved}/{total} tunnels moved{other}, {len(done_dns)} DNS record(s) now point at {p['target']['ip']}." + (f" Errors: {'; '.join(errors)}" if errors else "") + " Undo: Tunnels → Tunnel Doctor → Moves.")

    if finish:
        autopilot._say(aid, "Done." if ok else "Done with problems: look at the lines above.", done=True, ok=ok)

    return ok


def run_plan(p: dict) -> int:
    """Start the story in the background: move the tunnels, then the DNS. Returns the repair story id."""
    if not p.get("target"):
        raise ValueError("there is no replacement server for this plan")

    autopilot.mass_begin()                             # (the Doctor's own affairs wait while any failover story runs, and a few minutes after: `autopilot.quiet_now`)

    try:
        return autopilot._start(f"failover {p['server']}", _run, p, action="move")
    except BaseException:
        autopilot.mass_end()
        raise


def _run(aid: int, p: dict) -> bool:
    try:
        return _work(aid, p)
    finally:
        release(p)                                     # (whatever happened, the tunnels on their way are not counted any more)
        autopilot.mass_end()


def _cut_ranking(snap: dict, tunnel_id: int) -> list[dict]:
    """(1.69.304) `autopilot.ranking` for the move of a tunnel: a CUT one (`CUT_STATES`) also sees the servers where only a port that nothing uses is taken - and only those whose clash the move may leave behind
    (`clash_allowed`). A tunnel that is up gets the ranking as it was."""
    from . import detect

    row = snap.get("row") or {}

    if row.get("state") not in CUT_STATES:
        return autopilot.ranking(tunnel_id)

    with detect.tolerant(True):
        rows = autopilot.ranking(tunnel_id)

    if not any(r.get("clash") for r in rows):
        return rows

    with session() as db:
        t = db.get(Tunnel, tunnel_id)
        sid, ip = t.iran_server_id, t.iran.host

    tunnels = [x for x in _tunnels_of(sid) if x["id"] == tunnel_id]
    recs, _ = _records(ip, tunnels, hosts=False)
    keep = spare_ports(tunnels, config_ports(tunnels, recs, ip)).get(tunnel_id, set())
    ports = tunnels[0]["ports"] if tunnels else set()
    return [r for r in rows if clash_allowed(r, ports, keep)]


def quality_pick(ranking: list[dict], rtt: float | None, skip: frozenset = frozenset()) -> dict | None:
    """Pure: the Iran server a tunnel may be moved to by itself for quality - the first row of `autopilot.ranking` (best first) that is on, ranks at least QUALITY_MIN_SCORE, has the room for one more tunnel, did not fail its
    GRE check, has no cut tunnel of its own to this foreign server, answers it with at most QUALITY_LOSS % loss and in at most QUALITY_DELAY times the tunnel's own delay (`rtt`, None = not asked). None when there is none."""
    for c in ranking:
        if c.get("online", True) is False or int(c.get("score") or 0) < QUALITY_MIN_SCORE or c.get("gre_bad") or c.get("prev_cut") or c.get("twin") or room_for(c, 1) or c.get("id") in skip:          # (`twin`, 1.69.342: a move for quality or of a chronic tunnel never puts two servers of one location on one Iran server)          # (`skip`, 1.69.307: the servers already passed over - a port taken there)
            continue

        delay, loss = c.get("rtt_ms"), c.get("loss_pct")

        if delay is None or loss is None or float(loss) > QUALITY_LOSS or (rtt and float(delay) > QUALITY_DELAY * float(rtt)):
            continue

        return c

    return None


def quality_move(aid: int, tunnel_id: int, reason: str, now_mbps: float, rtt: float | None, say, recheck=None) -> bool:
    """(1.69.186) The Doctor moves a tunnel to another Iran server BY ITSELF, for speed and quality (the owner, 2026-11-02: "I gave the Doctor permission to change the IP as well - anything it likes, only speed, stability and quality must
    be high"). Only in the mode "move", and only when it is PROVED: the tunnel dropped (or is cut) and no type of its own server does better; another Iran server ranks well for the foreign server (`quality_pick`) and the plan moves
    this tunnel alone (no other tunnel is pulled along by a shared DNS record); and a SPEED test of the types between that server and the foreign server gives clearly more than the tunnel gives now, on a clean line (`bandwidth.drop_pick`).
    The move is the one that never cuts the users (the new tunnel is built first, the DNS follows, the old one goes when it is quiet) with its rails: three a day for a tunnel, two hours between, and one move for quality an hour for the
    whole panel. The type that gave the speed is the one that is built. True when a move was started."""
    from ..ssh import SSHError
    from . import bandwidth, doctor, knowledge, license

    if not doctor.can_move() or move_blocked() or autopilot.quiet_now():          # (1.69.230: no move for quality while the Doctor moves the tunnels of a dead server)
        return False

    snap = autopilot._snapshot(tunnel_id)

    if is_protected(snap["record"]):
        say(f"No move for quality: {snap['name']} is protected, it is never moved.")
        return False

    now = int(time.time())
    moves = doctor._state()["moves"]
    block = doctor.may_move(snap["name"], moves, now)
    last = max((int(m.get("at") or 0) for m in moves if m.get("reason") == "quality"), default=0)

    if not block and last and now - last < QUALITY_GAP:
        block = f"another tunnel was moved for quality {(now - last) // 60} minutes ago (one every {QUALITY_GAP // 60} minutes)"

    if block:
        say(f"No move for quality now: {block}.")
        return False

    try:
        rows = _cut_ranking(snap, tunnel_id)
    except (ValueError, RuntimeError) as e:
        say(f"No move for quality: the Iran servers could not be ranked ({str(e)[:100]}).")
        return False

    skip: set[int] = set(doctor.left_lately(snap["name"], moves, now))          # (1.69.347: not back to an Iran server it left in the last six hours - no ping-pong between two servers)
    passed: list[str] = []

    for _ in range(QUALITY_PORT_LOOKS):
        cand = quality_pick(rows, rtt, frozenset(skip))

        if cand is None:
            say("No move for quality: no other Iran server reaches the foreign server clearly better and has the room" + (" (" + "; ".join(passed) + ")" if passed else "") + ".")
            return False

        try:
            plan = _make_plan(snap["iran_id"], {tunnel_id}, reason if reason in REASONS else "quality", target_id=cand["id"])
        except (ValueError, RuntimeError) as e:
            say(f"No move for quality to {cand['name']}: {str(e)[:120]}.")
            return False

        if plan["pulled"] or plan["problems"] or not plan["target"]:
            why = ("it would pull " + ", ".join(plan["pulled"]) + " along (they share a DNS record with this tunnel)") if plan["pulled"] else "; ".join(plan["problems"]) or "no plan"
            say(f"No move for quality to {cand['name']}: {why}.")
            return False

        bad = plan_ports_problem(plan, cand["id"])          # (1.69.307: before the speed test and the build - what listens on the target is read from the server itself, not only from the panel's own record)

        if not bad:
            break

        passed.append(f"{cand['name']}: {bad}")
        skip.add(cand["id"])
        say(f"No move for quality to {cand['name']}: {bad}. The next Iran server is looked at.")
    else:
        say("No move for quality: " + "; ".join(passed) + ".")
        return False

    cur = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])
    cannot = knowledge.cannot_try(knowledge.pair(cand["id"], snap["foreign_id"]), now)
    order, _ = knowledge.plan_for(cand["id"], snap["foreign_id"], cur, False, True)
    kinds = [k for k in ([cur] + [x for x in order if x != cur]) if k not in cannot and license.tunnel_kind_allowed(k)][:bandwidth.DROP_TRIES]
    say(f"{snap['name']} runs at {float(now_mbps or 0):.0f} Mb/s and no type of {snap['iran_name']} does better: before moving it the Doctor speed-tests {', '.join(kinds)} between {cand['name']} ({cand.get('rtt_ms')} ms, {cand.get('loss_pct')} % loss) and {snap['foreign_name']}.")

    try:
        results = autopilot._recommend_now(aid, cand["id"], snap["foreign_id"], kinds, measure="full")
    except (ValueError, RuntimeError, SSHError) as e:
        say(f"The speed test could not run ({str(e)[:120]}): nothing is moved.")
        return False

    shown = ", ".join(f"{r['kind']} {float(r['down_mbps']):.0f} Mb/s" for r in results if r.get("down_mbps") is not None) or "none carried data"
    say(f"Tested between {cand['name']} and {snap['foreign_name']}: {shown}.")
    best = bandwidth.drop_pick(results, {}, float(now_mbps or 0), rtt)

    if best is None:
        say(f"No type gives clearly more than {float(now_mbps or 0):.0f} Mb/s there with a clean line: {snap['name']} stays on {snap['iran_name']}.")
        return False

    why = f"{snap['name']} gives {float(now_mbps or 0):.0f} Mb/s on {snap['iran_name']}; {best['kind']} gave {float(best['down_mbps']):.0f} Mb/s between {cand['name']} and {snap['foreign_name']} in a speed test just now, on a clean line"

    again = recheck if recheck is not None else getattr(_RECHECK, "fn", None)

    if again is not None and again():          # (the next version: the speed tests above took minutes - a tunnel that mended itself meanwhile is not moved)
        say(f"{snap['name']} works again by itself: it is not moved to {cand['name']}.")
        raise Recovered

    try:
        doctor.move_now(tunnel_id, cand["id"], "quality", why, prefer=best["kind"])
    except ValueError as e:
        say(f"The move was refused: {str(e)[:140]}.")
        return False

    say(f"The Doctor moves {snap['name']} from {snap['iran_name']} to {cand['name']} as {best['kind']}: {why}. The new tunnel is built first, the DNS follows, the old one goes when it is quiet (Tunnel Doctor → Moves can put the record back).")
    return True


def after_ladder(aid: int, tunnel_id: int, cause: str) -> bool:
    """Called by the smart repair when a route problem survived every step. In the mode "move" the Doctor now moves the tunnel by itself when another Iran server is PROVED much faster (`quality_move`: the owner, 2026-11-02);
    otherwise - or when nothing is proved - a poor route never moves a server by itself: the move is written down as a suggestion (Tunnel Doctor → one click), with the best Iran server for it. Returns True when a move was started."""
    from . import doctor

    if not ENABLED:
        autopilot._say(aid, "The move to another Iran server is switched off: the tunnel stays where it is.")
        return False

    with session() as db:
        t = db.get(Tunnel, tunnel_id)
        fixed = t is not None and is_protected(t)

    if fixed:          # (1.69.220: no move, and no suggestion of one either)
        autopilot._say(aid, "This tunnel is protected: it is never moved by the Doctor, and no move is suggested. Repairs in place (restarts) are all it gets.")
        return False

    try:
        p = route_plan(tunnel_id, cause)
    except (ValueError, RuntimeError) as e:
        autopilot._say(aid, f"No plan for a move: {str(e)[:160]}")
        return False

    if p.get("target") and doctor.mode() == "move" and quality_move(aid, tunnel_id, cause, 0.0, None, lambda line: autopilot._say(aid, line)):
        return True

    extra =(f" Also moved to keep the DNS consistent: {', '.join(p['pulled'])}." if p["pulled"] else "") + (f" Problems: {'; '.join(p['problems'])}." if p["problems"] else "")
    tgt = p.get("target") or {}
    doctor.suggest("route", tunnel_id, next((t["name"] for t in p["tunnels"] if t["id"] == tunnel_id), p.get("old_tunnel") or str(tunnel_id)), p["server_id"], p["server"], tgt.get("id"), tgt.get("name") or "",
                   f"{p['why']}; no tunnel type works on this route" + (f" - {tgt['name']} ranks best for it" if tgt else " - no other Iran server could carry it right now"))

    if tgt:
        autopilot._say(aid, f"Not moved by itself (only in the mode “move”, and only when another Iran server is proved much faster in a speed test). Suggested: {_describe(p)}.{extra} Tunnel Doctor → Suggestions does it with one click.")
    else:
        autopilot._say(aid, "No other Iran server can carry " + (", ".join(t["name"] for t in p["tunnels"]) or "this tunnel") + " right now." + extra)

    return False


def replace_plan(old_tunnel_id: int, new_iran_id: int) -> dict:
    """The DNS part of a manual replacement (Create tunnel on another Iran server, same foreign server and ports): the records that
    serve ONLY the replaced tunnel follow the new Iran server. A record that also serves a tunnel that stays is left alone and listed."""
    with session() as db:
        t = db.get(Tunnel, old_tunnel_id)

        if t is None:
            raise ValueError("tunnel not found")

        old, new = db.get(Server, t.iran_server_id), db.get(Server, new_iran_id)

        if new is None or new.role != "iran":
            raise ValueError("choose an Iran server")

        info = {"server_id": old.id, "server": old.name, "ip": old.host, "old_tunnel": t.name}
        target = {"id": new.id, "name": new.name, "ip": new.host}

    recs, dns_error = _records(info["ip"], _tunnels_of(info["server_id"]))
    dns = [r for r in recs if r["tunnels"] == [old_tunnel_id]]
    left = [{"fqdn": r["fqdn"], "configs": r["configs"], "tunnels": r["tunnels"]} for r in recs if r not in dns and old_tunnel_id in r["tunnels"]]
    now = int(time.time())
    return {**info, "id": f"{info['server_id']}-{now}", "reason": "replace", "why": f"{info['old_tunnel']} was replaced by a tunnel on {target['name']}", "whole": False,
            "tunnels": [], "move": [], "pulled": [], "target": target, "dns": [{k: v for k, v in r.items() if k != "tunnels"} for r in dns], "left_alone": left,
            "dns_error": dns_error, "problems": [dns_error] if dns_error else [], "made_at": now}


def after_replace(aid: int, p: dict, immediate: bool = False) -> None:
    """After a manual replacement built fine: the DNS plan is applied now when the operator ticked it in the Create form (`immediate`)
    or the Doctor is in mode "move"; otherwise it is only told."""
    if not p["dns"]:
        autopilot._say(aid, f"DNS: no CDN record served only {p['old_tunnel']}" + (f" (left alone, they also serve tunnels that stay: {', '.join(d['fqdn'] for d in p['left_alone'])})" if p["left_alone"] else "")
                       + (f"; {p['dns_error']}" if p.get("dns_error") else "") + ".")
        return

    names = ", ".join(d["fqdn"] for d in p["dns"])

    if immediate or enabled():
        autopilot._say(aid, f"DNS ({'as ticked' if immediate else 'automatic'}): {names} → {p['target']['ip']}")
        _work(aid, p, finish=False)
    else:
        autopilot._say(aid, f"DNS: {names} still point at {p['ip']} (change them under Tunnels → CDN, or put the Doctor in the mode that moves servers).")


def _domain_of(fqdn: str, domains: list[str]) -> str:
    """Pure: the registered domain (from the account's list) that `fqdn` belongs to, longest match; '' when none."""
    f = fqdn.lower().strip(".")
    hits = [d for d in domains if f == d.lower() or f.endswith("." + d.lower())]
    return max(hits, key=len) if hits else ""


def point_names(aid: int, names: list[str], iran_id: int, tag: str = "create") -> list[dict]:
    """Point the A records of these names at the Iran server `iran_id` - as asked by the operator (a tick in Create tunnel, or the
    small form on the DNS changes box). The names may live in ANY of the DNS accounts (ArvanCloud, another ArvanCloud, Cloudflare): the account
    whose domain matches the name is used. Every change is written to `dns_log`, so it can be put back with Restore."""
    from . import dnsprov

    with session() as db:
        s = db.get(Server, iran_id)

        if s is None or s.role != "iran":
            raise ValueError("choose an Iran server")

        target = {"id": s.id, "name": s.name, "ip": s.host}
        hosts = {x.host: x.name for x in db.scalars(select(Server))}

    accs = dnsprov.accounts()

    if not accs:
        autopilot._say(aid, "DNS: no DNS account is saved (Tunnels → CDN), the names are not changed.")
        return []

    doms: dict[str, list[str]] = {}

    for a in accs:
        try:
            doms[a.id] = dnsprov.provider_of(a).domains()
        except (RuntimeError, ValueError) as e:
            autopilot._say(aid, f"DNS: {a.name} did not answer: {str(e)[:140]}")
            doms[a.id] = []

    done, fq_done, s_ = [], [], _state()
    now = int(time.time())

    for raw in names:
        fqdn = raw.lower().strip().strip(".")
        best = None

        for a in accs:      # the account whose domain matches the name best (the main ArvanCloud account wins a tie)
            d = _domain_of(fqdn, doms.get(a.id, []))

            if d and (best is None or len(d) > len(best[1])):
                best = (a, d)

        if best is None:
            autopilot._say(aid, f"DNS {fqdn}: not in any domain of your DNS accounts ({', '.join(sorted({d for v in doms.values() for d in v})[:8]) or 'none'})")
            continue

        acc, domain = best
        sub = "@" if fqdn == domain else fqdn[: -len(domain) - 1]

        if acc.id != "arvan":      # another ArvanCloud account or Cloudflare: through the provider, written to the log as a change by hand (Restore puts the old record back)
            prov = dnsprov.provider_of(acc)

            try:
                rows = [r for r in prov.records(domain) if r["type"] == "A" and r["name"] == sub]
            except (RuntimeError, ValueError) as e:
                autopilot._say(aid, f"DNS {fqdn}: {str(e)[:140]}")
                continue

            if not rows:
                autopilot._say(aid, f"DNS {fqdn}: no A record with this name in {domain} ({acc.name}); nothing changed")
                continue

            for r in rows:
                old_ips = list(r.get("ips") or [])

                if old_ips == [target["ip"]]:
                    autopilot._say(aid, f"DNS {fqdn}: already points at {target['ip']}")
                    continue

                try:
                    res = prov.update(domain, r["id"], r["name"], [target["ip"]], int(r.get("ttl") or 120), bool(r.get("cloud")))
                except (RuntimeError, ValueError) as e:
                    autopilot._say(aid, f"DNS {fqdn}: not changed: {str(e)[:140]}")
                    continue

                log_manual("edit", domain, fqdn, str(r["id"]), ", ".join(old_ips), target["ip"], res.get("before"), acc.id)
                done.append(res)
                fq_done.append(fqdn)
                autopilot._say(aid, f"DNS {fqdn} ({acc.name}): {', '.join(old_ips) or '-'} → {target['ip']} ({target['name']})")

            continue

        try:
            recs = [r for r in arvan.records(domain) if str(r.get("type", "")).lower() == "a" and str(r.get("name") or "@") == sub]
        except RuntimeError as e:
            autopilot._say(aid, f"DNS {fqdn}: {str(e)[:140]}")
            continue

        if not recs:
            autopilot._say(aid, f"DNS {fqdn}: no A record with this name in {domain}; nothing changed")
            continue

        for r in recs:
            for old in {str(i.get("ip")) for i in (r.get("value") or []) if isinstance(i, dict) and i.get("ip")}:
                if old == target["ip"]:
                    autopilot._say(aid, f"DNS {fqdn}: already points at {old}")
                    continue

                try:
                    res = arvan.apply(domain, r["id"], old, target["ip"])
                except RuntimeError as e:
                    autopilot._say(aid, f"DNS {fqdn}: not changed: {str(e)[:140]}")
                    continue

                done.append(res)
                fq_done.append(fqdn)
                s_["dns_log"].append({"id": f"{tag}-{aid}:{r['id']}:{old}", "at": now, "plan_id": f"{tag}-{aid}", "server": hosts.get(old, old), "target": target["name"], "domain": domain,
                                      "record_id": str(r["id"]), "fqdn": fqdn, "old": old, "new": target["ip"], "configs": [], "restored": False, "restored_at": None})
                autopilot._say(aid, f"DNS {fqdn}: {old} → {target['ip']} ({target['name']})")

    if done:
        fresh = _state()      # the by-hand entries written meanwhile are kept: only the entries of this run are added to what is stored now
        known = {e.get("id") for e in fresh["dns_log"]}
        fresh["dns_log"].extend(e for e in s_["dns_log"] if e.get("id") not in known)
        _save(fresh)

        with session() as db:
            emit(db, "ok", "actions", f"DNS: {len(done)} record(s) now point at {target['name']} ({target['ip']}): {', '.join(sorted(set(fq_done)))}.", target["name"])

        _quiet(f"🌐 DNS: {len(done)} record(s) now point at {target['name']} ({target['ip']}).")

    return done

def approve(plan_id: str) -> int:
    s = _state()
    p = next((x for x in s["pending"] if x["id"] == plan_id), None)

    if p is None:
        raise ValueError("this plan is no longer pending")

    reason = p.get("reason", "down")        # the world may have changed since the plan was made: plan again, same tunnels

    if reason == "replace":                 # DNS only, for a tunnel that is already gone: run it as it was made
        return run_plan(p)

    fresh = _make_plan(p["server_id"], None if reason == "down" else set(p.get("move") or [t["id"] for t in p["tunnels"]]), reason)
    fresh["id"], fresh["down_since"] = p["id"], p.get("down_since")
    return run_plan(fresh)


def dismiss(plan_id: str) -> None:
    s = _state()
    gone = [x for x in s["pending"] if x["id"] == plan_id]

    if not gone:
        raise ValueError("this plan is no longer pending")

    s["pending"] = [x for x in s["pending"] if x["id"] != plan_id]
    s["history"].append({"id": plan_id, "at": int(time.time()), "server_id": gone[0]["server_id"], "server": gone[0]["server"], "ip": gone[0]["ip"], "reason": gone[0].get("reason", "down"),
                         "target": gone[0].get("target"), "moved": 0, "tunnels": 0, "dns": [], "errors": [], "ok": None, "dismissed": True, "undone": False})
    _save(s)


def log_manual(op: str, domain: str, fqdn: str, record_id: str, old: str, new: str, before: dict | None = None, account: str = "arvan") -> dict:
    """A record made, changed or deleted BY HAND (the operator asked): kept in the DNS log with everything needed to put it back (op: create | edit | delete)."""
    s = _state()
    now = int(time.time())
    e = {"id": f"m-{now}-{len(s['dns_log'])}:{record_id}", "at": now, "plan_id": f"m-{now}-{len(s['dns_log'])}", "op": op, "server": {"create": "made by hand", "edit": "changed by hand", "delete": "deleted by hand"}[op], "target": "",
         "account": account, "domain": domain, "record_id": str(record_id), "fqdn": fqdn, "old": old, "new": new, "before": before, "configs": [], "restored": False, "restored_at": None}
    s["dns_log"].append(e)
    _save(s)
    _quiet(f"🌐 DNS {fqdn}: {op} by hand ({old or '-'} → {new or '-'}).")
    return e


def log_bridge(account: str, domain: str, fqdn: str, record_id: str, old: str, new: str, before: dict | None, server: str) -> dict:
    """The origin port of a record was switched to a forward of the outbound (services/outbound.py): kept with everything needed to put it back (op: bridge). No Telegram notice: the story says it."""
    s = _state()
    now = int(time.time())
    e = {"id": f"b-{now}-{len(s['dns_log'])}:{record_id}", "at": now, "plan_id": f"b-{now}", "op": "bridge", "server": server, "target": "outbound forward", "account": account, "domain": domain, "record_id": str(record_id), "fqdn": fqdn,
         "old": old, "new": new, "before": before, "configs": [], "restored": False, "restored_at": None}
    s["dns_log"].append(e)
    _save(s)
    return e


def restore(log_id: str) -> dict:
    """Put ONE DNS change back: a re-pointed record at the address it had (the tunnels stay where they are); a record made by hand is deleted again, a deleted one is made again,
    a changed one gets its old values back."""
    s = _state()
    e = next((x for x in s["dns_log"] if x["id"] == log_id), None)

    if e is None:
        raise ValueError("this DNS change is not in the list any more")

    if e.get("restored"):
        raise ValueError(f"{e['fqdn']} is already back as it was")

    op = e.get("op")
    prov = dnsprov.provider(e.get("account") or "arvan") if (op or e.get("before")) else None     # an entry from before 1.36 has neither: the plain ArvanCloud call below

    if op == "create":
        prov.delete(e["domain"], e["record_id"])
    elif op == "delete":
        old_id, new_id = e["record_id"], prov.create_from(e["domain"], e.get("before") or {})

        for x in s["dns_log"]:                      # the record has a new id now: the older changes of it that are still open follow it
            if x["domain"] == e["domain"] and x["record_id"] == old_id and not x.get("restored"):
                x["record_id"] = new_id
    elif op == "edit" or e.get("before"):
        prov.put_back(e["domain"], e["record_id"], e.get("before") or {})
    else:
        arvan.apply(e["domain"], e["record_id"], e["new"], e["old"])

    e["restored"], e["restored_at"] = True, int(time.time())

    if op:
        _save(s)

        with session() as db:
            emit(db, "warn", "actions", f"DNS {e['fqdn']}: " + ("the switch to the outbound forward" if op == "bridge" else f"the change by hand ({op})") + " was put back.", e["fqdn"])

        _quiet(f"↩ DNS {e['fqdn']}: " + ("the switch to the outbound forward" if op == "bridge" else f"the change by hand ({op})") + " was put back.")
        return dict(e)

    if not any(x["plan_id"] == e["plan_id"] and not x.get("restored") for x in s["dns_log"]):
        for h in s["history"]:
            if h["id"] == e["plan_id"]:
                h["undone"] = True              # every record of that failover is back

    _save(s)

    with session() as db:
        emit(db, "warn", "actions", f"DNS {e['fqdn']} points at {e['old']} ({e['server']}) again; the tunnels stay on {e['target']}.", e["server"])

    _quiet(f"↩ DNS {e['fqdn']} points at {e['old']} ({e['server']}) again. The tunnels stay on {e['target']}.")
    return dict(e)


def undo(plan_id: str) -> list[dict]:
    """Point every record of a finished failover back at the old address (the tunnels are left where they are)."""
    s = _state()
    todo = [x["id"] for x in s["dns_log"] if x["plan_id"] == plan_id and not x.get("restored")]

    if not todo:
        raise ValueError("nothing to undo for this entry")

    return [restore(i) for i in todo]
