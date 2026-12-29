"""The stand-in of a foreign server whose own address cannot be used (1.69.418): the names its direct configs dial point at another server until it is back.

The owner, 2026-12-28: "tell the Doctor: when an address is filtered, put another in its place for the time being; when the address of a server must be changed, say it with a tag on its card; and when a
server is switched off, another server takes its place until its problem is solved." That day a foreign server was off for hours. The users of its TUNNELS had been carried on by the twin within minutes;
the config that dials the server ITSELF (a direct config: no Iran server in between) stayed dead until its record was pointed at another server by hand.

What it does. Every node of a core runs the same inbounds for the same users, so a direct config of one server is served by another server of the same core as well; what differs is the address its name
points at. A foreign server NEEDS a stand-in when it has not answered the panel for `after` seconds (three minutes) while its PasarGuard node is not connected either, or when the filter check calls its
address filtered / blocked in Iran - on a FRESH verdict: the daily check calls a server that is switched off "blocked" as well, so a verdict older than half an hour is taken again first, and a server that
comes back from being off is checked again before it is called filtered. Its NAMES are the A records that point at its address and that a host of a PasarGuard panel dials (`direct_names`; for a filtered address only the names without a CDN:
a CDN reaches the server whatever Iran filters). They are pointed at the STAND-IN (`pick`): a foreign server that is on, not filtered, whose node is connected and runs the same core of the same panel, and
that serves direct names of its own already, is not on the owner's `avoid` list and has no finding of the direct look (1.69.419: `extra.direct_look`, an address that is bad from an Iranian network) - of the same location first, then of the same country, then the one that carries the fewest others and has the lowest CPU. A name moves only when the stand-in
answers on every port the hosts dial it on (a TCP connection from the panel's host).

The way back (`way_back`): the server is switched on in the panel, answers, is not filtered and its node is connected, for `hold` seconds (ten minutes) - then the records that still point at the stand-in
go to the address the server has NOW (a new IP after «Replace server» or an edit of the address: the server is found by its name), and a record somebody changed by hand meanwhile is left. A stand-in that
goes off or is filtered itself is replaced by the next one.

Rails: only in the Doctor's mode "move" (`dnsheal._blocked`), never during a failover of several servers or while the server is being replaced, PER_DAY stand-ins of one server in 24 hours; every change is
in the Changes box (dns_log) with Restore, and in a story of the Doctor. The cards: `extra.stand_in` on the server that is away ({to, why, at, names}) and `extra.stands_for` on the one that carries it.

Pure and tested: `needing`, `direct_names`, `pick`, `way_back`. `GET /api/standin` shows what stands now; `PUT /api/standin` is the owner's switch and the two times."""
from __future__ import annotations

import socket
import threading
import time

from sqlalchemy import select

from ..db import session
from ..log import get_logger
from ..models import Panel, Server
from . import settings as st
from .events import emit

log = get_logger("standin")
EVERY = 30                    # the job
AFTER = 180                   # seconds a foreign server does not answer before its names get a stand-in (setting `after`)
HOLD = 600                    # the server must have been fine this long before its names go home (setting `hold`)
PER_DAY = 4                   # stand-ins of one server in 24 hours: a server that flaps more keeps what it has and is said
SAY_GAP = 6 * 3600            # what the Doctor may not or cannot do is said again after this long
NODES_TTL = 60                # the nodes of the panels are asked again after this long
EMPTY_TTL = 600               # a server with no direct name is asked about again after this long
BUSY_FOR = 300                # a story that was started for a server is given this long before another one may start
CHECK_GAP = 1800              # the filter check of one server is taken again by this job at most this often, and a verdict younger than this is fresh
FRESH = 900                   # the copy of the DNS records (who serves direct names of its own) may be this old
LEVELS = ("filtered", "blocked")
_SEEN: dict[int, float] = {}          # server id -> when it was first seen not answering
_BACK: dict[str, float] = {}          # server name -> when it was first seen fine again
_SAID: dict[str, float] = {}
_EMPTY: dict[int, float] = {}
_BUSY: dict[str, float] = {}
_CHECKED: dict[int, float] = {}
_NODES: dict = {"at": 0.0, "rows": {}}
_LOCK = threading.Lock()


# ------------------------------------------------------------------ pure
def needing(servers: list[dict], seen: dict[int, float], now: float, after: int = AFTER) -> dict[int, str]:
    """Pure but for `seen`, which it keeps: {server id: "off" | "filtered"} - the foreign servers that are switched on in the panel and whose own address cannot be used: no answer for `after` seconds, or
    an address the filter check calls filtered / blocked. servers: [{"id", "role", "enabled", "online", "level"}]."""
    out: dict[int, str] = {}
    silent = set()

    for s in servers:
        if s.get("role") != "foreign" or not s.get("enabled"):
            continue

        if s.get("online") is False:
            silent.add(s["id"])

            if now - seen.setdefault(s["id"], now) >= after:
                out[s["id"]] = "off"
        elif s.get("online") and s.get("level") in LEVELS:
            out[s["id"]] = "filtered"

    for gone in [i for i in seen if i not in silent]:
        seen.pop(gone)

    return out


def direct_names(records: list[dict], dialled: dict[str, set[int]], ip: str, cdn: bool = True) -> list[dict]:
    """Pure: the records that are the names of the direct configs of the server at `ip` - an A record that points at this address alone and whose name a host of a PasarGuard panel dials (`*.name` as well).
    records: the rows of the DNS copy or of `failover._fetch_records`; dialled: {name: {ports}} (`failover._host_ports`); cdn=False leaves the names behind a CDN out.
    Returns [{"account", "domain", "id", "name", "fqdn", "ttl", "cloud", "ports"}] by name."""
    out = []

    for r in records:
        ips = list(r.get("ips") or [])

        if str(r.get("type") or "A").upper() != "A" or ips != [ip]:
            continue                                        # (a record with several addresses is somebody's own arrangement: left)

        fq = str(r.get("fqdn") or "").lower().strip(".")
        ports = set(dialled.get(fq) or ()) | (set() if fq.startswith("*.") else set(dialled.get("*." + fq) or ()))
        behind = bool(r.get("cloud") or r.get("port"))

        if not fq or not ports or (behind and not cdn):
            continue

        out.append({"account": r.get("account"), "domain": r.get("domain"), "id": str(r.get("id")), "name": r.get("name") or "@", "fqdn": fq, "ttl": r.get("ttl"), "cloud": bool(r.get("cloud")), "ports": sorted(ports)})

    return sorted(out, key=lambda x: (x["fqdn"], x["id"]))


def pick(s: dict, servers: list[dict], needs: dict[int, str], nodes: dict[str, dict], serving: dict[int, int], carried: dict[int, int], skip: tuple = ()) -> dict | None:
    """Pure: the server that stands in for `s`, or None. servers: [{"id", "name", "host", "role", "enabled", "online", "level", "place", "country", "cpu"}]; nodes: {address: {"panel", "core", "ok"}};
    serving: {server id: direct names of its own}; carried: {server id: servers it stands in for now}; skip: server ids that are not asked. See the top of this file for the conditions and the order."""
    mine = nodes.get(s["host"])

    if not mine:
        return None                                         # (not a node of a panel: nobody knows which server runs the same inbounds)

    good = []

    for t in servers:
        n = nodes.get(t["host"]) or {}
        usable = t.get("role") == "foreign" and t.get("enabled") and t.get("online") is True and t.get("level") not in LEVELS and t["id"] not in needs and t["id"] != s["id"] and t["id"] not in skip and t.get("look") not in ("weak", "bad")

        if usable and n.get("ok") and (n.get("panel"), n.get("core")) == (mine.get("panel"), mine.get("core")) and serving.get(t["id"]):
            good.append(t)

    if not good:
        return None

    return min(good, key=lambda t: (t.get("place") != s.get("place"), not s.get("country") or t.get("country") != s.get("country"), carried.get(t["id"], 0), float(t.get("cpu") or 0), str(t.get("name"))))


def way_back(home: dict | None, needs: dict[int, str], node_ok: bool | None = True) -> str:
    """Pure: '' when the names may go home now, else why they stay. home: the server as it is now (found by its name), None when the panel has no such server; node_ok: None = not asked yet."""
    if home is None:
        return "the panel has no server of this name any more"

    if not home.get("enabled"):
        return "the server is switched off in the panel"

    if needs.get(home["id"]) == "filtered" or home.get("level") in LEVELS:
        return "its address is filtered in Iran"

    if home["id"] in needs or home.get("online") is not True:
        return "the server does not answer"

    return "" if node_ok or node_ok is None else "its PasarGuard node is not connected"


# ------------------------------------------------------------------ settings
def _conf() -> dict:
    return st.get("standin")


def after_seconds(conf: dict | None = None) -> int:
    try:
        return max(60, min(3600, int((conf or _conf()).get("after") or AFTER)))
    except (TypeError, ValueError):
        return AFTER


def hold_seconds(conf: dict | None = None) -> int:
    try:
        return max(60, min(7200, int((conf or _conf()).get("hold") or HOLD)))
    except (TypeError, ValueError):
        return HOLD


def configure(on: bool | None = None, after: int | None = None, hold_minutes: int | None = None, avoid: list[str] | None = None) -> dict:
    """The owner's switch, the two times and the servers that never stand in for another (`avoid`: their names). ValueError for a time out of range."""
    changes: dict = {}

    if avoid is not None:
        changes["avoid"] = sorted({str(a).strip() for a in avoid if str(a).strip()})

    if on is not None:
        changes["on"] = bool(on)

    if after is not None:
        if not 60 <= int(after) <= 3600:
            raise ValueError("the wait before a server that does not answer gets a stand-in is 60 to 3600 seconds")

        changes["after"] = int(after)

    if hold_minutes is not None:
        if not 1 <= int(hold_minutes) <= 120:
            raise ValueError("the time the server must be fine before its names go home is 1 to 120 minutes")

        changes["hold"] = int(hold_minutes) * 60

    if changes:
        st.put("standin", changes)

    return state()


def state() -> dict:
    conf = _conf()
    use = conf.get("use") or {}
    return {"on": bool(conf.get("on", True)), "after": after_seconds(conf), "hold_minutes": hold_seconds(conf) // 60, "avoid": list(conf.get("avoid") or []),
            "in_use": [{"server": u.get("server"), "why": u.get("why"), "to": u.get("to"), "at": u.get("at"), "names": [r["fqdn"] for r in u.get("records") or []]} for u in use.values()]}


def _set_use(name: str, data: dict | None) -> None:
    with _LOCK:
        use = dict(_conf().get("use") or {})

        if data:
            use[name] = data
        else:
            use.pop(name, None)

        st.put("standin", {"use": use})


def _started(name: str, now: float) -> None:
    with _LOCK:
        starts = {k: [t for t in v if now - t < 86400] for k, v in (_conf().get("starts") or {}).items()}
        starts.setdefault(name, []).append(int(now))
        st.put("standin", {"starts": {k: v for k, v in starts.items() if v}})


# ------------------------------------------------------------------ what is read
def _servers() -> list[dict]:
    from . import detect

    out = []

    with session() as db:
        for s in db.scalars(select(Server).where(Server.role == "foreign")):
            f = (s.extra or {}).get("iran_filter") or {}
            mine = f.get("host") in (None, s.host)          # (a verdict that was made for another address of this server says nothing about the address it has now)
            out.append({"id": s.id, "name": s.name, "host": s.host, "role": s.role, "enabled": bool(s.enabled), "online": s.online, "level": f.get("level") if mine else None, "stamped": bool(f.get("host")), "checked": int(f.get("checked_at") or 0),
                        "cpu": (s.facts or {}).get("cpu"), "country": str(s.country or "").upper(), "place": detect.place(s.name), "look": ((s.extra or {}).get("direct_look") or {}).get("level")})

    return out


def _nodes(now: float) -> dict[str, dict] | None:
    """{address: {"panel", "core", "ok", "name"}} of the nodes of every PasarGuard panel that is switched on (one read-only question each, kept for NODES_TTL); None when a panel does not answer."""
    if now - float(_NODES["at"]) < NODES_TTL:
        return _NODES["rows"]

    from . import panels, pg_cores

    with session() as db:
        pids = [p.id for p in db.scalars(select(Panel).where(Panel.type == "pasarguard", Panel.enabled.is_(True)))]

    rows: dict[str, dict] = {}

    for pid in pids:
        try:
            got = pg_cores._as_list(panels.call(panels.cred_for(pid), "GET", "/api/nodes"), "nodes")
        except (ValueError, RuntimeError) as e:                                  # (PanelError is a RuntimeError)
            log.info("the nodes of panel %s could not be read (%s): nothing is decided now", pid, str(e)[:100])
            return None

        for n in got:
            addr = str(n.get("address") or "").strip().lower()

            if addr:
                rows.setdefault(addr, {"panel": pid, "core": n.get("core_config_id"), "ok": str(n.get("status") or "") == "connected", "name": str(n.get("name") or "")})

    _NODES.update(at=now, rows=rows)
    return rows


def _dialled() -> dict[str, set[int]] | None:
    from . import failover

    got, err = failover._host_ports()

    if err:
        log.info("%s: nothing is decided now", err[:160])
        return None

    return got


def _dialled_on() -> dict[str, set[int]] | None:
    """(1.69.421) `_dialled` without the hosts that are switched off: the names customers really have."""
    from . import failover

    got = _dialled()

    if got is None:
        return None

    on = failover.hosts_on()
    return got if on is None else on


def _copy(now: float) -> list[dict]:
    """The panel's copy of the DNS records, read again when it is old or was never read."""
    from . import dnscache

    if now - float(dnscache.CACHE.get("at") or 0) > FRESH:
        dnscache.read_all()

    return list(dnscache.CACHE.get("rows") or [])


def _opens(ip: str, port: int, timeout: float = 4.0) -> bool:
    """Does a TCP connection open from the panel's host? Tests replace this."""
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _answers(ip: str, names: list[dict]) -> tuple[list[dict], list[dict]]:
    """(the names whose every port opens on `ip`, the others)."""
    opened = {p: _opens(ip, p) for p in sorted({p for n in names for p in n["ports"]})}
    good = [n for n in names if all(opened[p] for p in n["ports"])]
    return good, [n for n in names if n not in good]


def _first_that_answers(s: dict, names: list[dict], servers: list[dict], needs: dict[int, str], nodes: dict[str, dict], serving: dict[int, int], carried: dict[int, int],
                        skip: tuple = ()) -> tuple[dict | None, list[dict], list[dict], list[str]]:
    """(the stand-in, the names it answers for, the names it does not, the servers that were asked and answered for none): the best server by `pick` that answers on the ports of at least one name."""
    passed, asked = list(skip), []

    while True:
        t = pick(s, servers, needs, nodes, serving, carried, skip=tuple(passed))

        if t is None:
            return None, [], names, asked

        good, left = _answers(t["host"], names)

        if good:
            return t, good, left, asked

        passed.append(t["id"])
        asked.append(str(t["name"]))


def _avoided(conf: dict, servers: list[dict]) -> tuple:
    names = set(conf.get("avoid") or [])
    return tuple(s["id"] for s in servers if s["name"] in names)


def _tell(key: str, level: str, text: str, ref: str, now: float, gap: int = SAY_GAP) -> None:
    if now - _SAID.get(key, 0) < gap:
        return

    _SAID[key] = now

    with session() as db:
        emit(db, level, "servers", text, ref)


def _stop(s: dict, conf: dict, now: float) -> str:
    """'' when the Doctor may point the names of this server now, else the sentence that says why not."""
    from . import autopilot, dnsheal

    why = dnsheal._blocked()

    if why:
        return why

    if autopilot.mass_on():
        return "a failover of several servers is running"

    rep = st.get("replace")

    if any(run and s["host"] in ((run.get("old") or {}).get("host"), (run.get("new") or {}).get("host")) for run in [rep.get("run") or {}, *(rep.get("more") or [])]):          # (1.69.427: several at a time)
        return "the server is being replaced"

    if len([t for t in (conf.get("starts") or {}).get(s["name"], []) if now - t < 86400]) >= PER_DAY:
        return f"{PER_DAY} stand-ins were started for it in the last 24 hours"

    return ""


def _marks() -> None:
    """The cards: `extra.stand_in` on a server whose names are away, `extra.stands_for` on the one that carries them. Written only when something changed."""
    use = _conf().get("use") or {}

    with session() as db:
        for s in db.scalars(select(Server).where(Server.role == "foreign")):
            u = use.get(s.name)
            want = {"stand_in": {"to": u["to"], "why": u["why"], "at": u["at"], "names": [r["fqdn"] for r in u.get("records") or []]} if u else None,
                    "stands_for": sorted(v["server"] for v in use.values() if v.get("to_id") == s.id) or None}
            x = dict(s.extra or {})

            if all(x.get(k) == v for k, v in want.items()):
                continue

            for k, v in want.items():
                if v is None:
                    x.pop(k, None)
                else:
                    x[k] = v

            s.extra = x


# ------------------------------------------------------------------ the changes
def _point(aid: int, recs: list[dict], old_ip: str, new_ip: str, server: str, target: str) -> list[dict]:
    """Point these records at `new_ip` where they point at `old_ip`; every change goes to the Changes box. Returns the records that were changed."""
    from . import autopilot, dnscache, failover

    done, logged = [], []
    plan = f"standin-{int(time.time())}"

    for r in recs:
        try:
            res = failover._apply_record({**r, "ips": [old_ip]}, old_ip, new_ip)
        except (RuntimeError, ValueError) as e:
            autopilot._say(aid, f"DNS {r['fqdn']}: not changed: {str(e)[:140]}")
            continue

        if res.get("after"):
            dnscache.wrote(r["account"], r["domain"], r["id"], res["after"])

        logged.append({"id": f"{plan}:{r['id']}", "at": int(time.time()), "plan_id": plan, "server": server, "target": target, "account": r["account"], "domain": r["domain"], "record_id": r["id"],
                       "fqdn": r["fqdn"], "old": old_ip, "new": new_ip, "before": res.get("before"), "configs": [], "restored": False, "restored_at": None})
        done.append(r)
        autopilot._say(aid, f"DNS {r['fqdn']}: {old_ip} → {new_ip} ({target})")

    if logged:
        with failover._STATE_LOCK:
            s = failover._state()
            s["dns_log"].extend(logged)
            failover._save(s)

        dnscache.stale()

    return done


def _go(aid: int, s: dict, t: dict, why: str, names: list[dict], left: list[dict]) -> None:
    """The story of a stand-in that begins."""
    from . import autopilot

    cause = "does not answer" if why == "off" else "has an address that is filtered in Iran"
    autopilot._say(aid, f"{s['name']} ({s['host']}) {cause}. {len(names)} name(s) that the hosts of the PasarGuard panels dial point at it, so whoever uses those configs cannot connect. {t['name']} "
                        f"({t['host']}) runs the same inbounds for the same users and answers on their ports: the names point at it until {s['name']} is fine again.")

    for n in left:
        autopilot._say(aid, f"DNS {n['fqdn']}: left as it is - {t['name']} does not answer on every port it is dialled on ({', '.join(str(p) for p in n['ports'])}).")

    done = _point(aid, names, s["host"], t["host"], s["name"], t["name"])

    if done:
        _set_use(s["name"], {"server_id": s["id"], "server": s["name"], "home_ip": s["host"], "why": why, "to_id": t["id"], "to": t["name"], "to_ip": t["host"], "at": int(time.time()), "records": done})
        _marks()

    tail = " Its address must be changed: the tag «Change IP» is on its card (Servers → Replace server gives it a new machine; the names follow by themselves)." if why == "filtered" else ""

    if why == "filtered":          # (1.69.429) that needs the owner: Telegram is told (once in twelve hours for a server; a server that is off is told by the alerts themselves)
        try:
            from . import needfa, telegram

            telegram.notice(f"Stand-in: the address of {s['name']} is filtered in Iran - it needs a new IP (the tag «Change IP» is on its card).", needfa.change_ip(s["name"]), again=43200)
        except Exception:
            log.warning("stand-in: the notice was not sent", exc_info=True)

    with session() as db:
        if done:
            emit(db, "warn", "servers", f"Stand-in: {s['name']} {cause}; the names of its direct configs ({', '.join(r['fqdn'] for r in done)}) point at {t['name']} until it is fine again. The users "
                 f"leave through {t['name']} meanwhile. Each change is in the Changes box with Restore.{tail}", s["name"])
        else:
            emit(db, "warn", "servers", f"Stand-in: {s['name']} {cause} and its direct configs are down, but no record could be pointed at {t['name']} (the story says why).{tail}", s["name"])

    autopilot._say(aid, f"{len(done)} record(s) changed. The server is looked at every {EVERY} seconds; its names go home when it has been fine for {hold_seconds() // 60} minutes.", done=True, ok=bool(done))


def _home(aid: int, u: dict, home: dict) -> None:
    """The story of the way back: the records that still point at the stand-in go to the address the server has now."""
    from . import autopilot, failover

    autopilot._say(aid, f"{home['name']} answers again{'' if home['host'] == u.get('home_ip') else ' at its new address ' + home['host']}, is not filtered and its node is connected: the names of its "
                        f"direct configs leave {u['to']} and point at it again.")
    there, err = failover._fetch_records(u["to_ip"])
    by = {(r["account"], r["domain"], str(r["id"])): r for r in there}
    mine = [r for r in u.get("records") or [] if (r["account"], r["domain"], str(r["id"])) in by]
    away = [r for r in u.get("records") or [] if r not in mine]

    if err and away:
        autopilot._say(aid, f"A DNS account did not answer ({err[:140]}): the way back is tried again at the next look.", done=True, ok=False)
        return

    for r in away:
        autopilot._say(aid, f"DNS {r['fqdn']}: it does not point at {u['to']} any more (somebody changed it): left as it is.")

    done = _point(aid, mine, u["to_ip"], home["host"], u["to"], home["name"])
    failed = [r for r in mine if r not in done]
    _set_use(u["server"], {**u, "records": failed} if failed else None)
    _marks()

    with session() as db:
        if failed:
            emit(db, "warn", "servers", f"Stand-in: {home['name']} is fine again, but {len(failed)} of its names could not be pointed home from {u['to']} (the story says why); tried again at the next look.", home["name"])
        else:
            emit(db, "ok", "servers", f"Stand-in over: {home['name']} is fine again; the names of its direct configs point at it again ({u['to']} carried them for "
                 f"{max(1, (int(time.time()) - int(u.get('at') or 0)) // 60)} minutes).", home["name"])

    autopilot._say(aid, f"{len(done)} record(s) changed; each is in the Changes box with Restore.", done=True, ok=not failed)


def _next(aid: int, u: dict, t: dict, names: list[dict]) -> None:
    """The story of a stand-in that cannot carry on: the names go on to the next one."""
    from . import autopilot

    autopilot._say(aid, f"{u['to']} carried the direct configs of {u['server']} and cannot do it any more (it does not answer, is filtered or is switched off). {t['name']} ({t['host']}) takes them.")
    done = _point(aid, names, u["to_ip"], t["host"], u["to"], t["name"])
    kept = [r for r in u.get("records") or [] if r not in done]

    if done:
        _set_use(u["server"], {**u, "to_id": t["id"], "to": t["name"], "to_ip": t["host"], "records": done})
        _marks()

        with session() as db:
            emit(db, "warn", "servers", f"Stand-in: {u['to']} cannot carry the direct configs of {u['server']} any more; {t['name']} takes them"
                 + (f" ({len(kept)} name(s) stayed behind: the story says why)." if kept else "."), u["server"])

    autopilot._say(aid, f"{len(done)} record(s) changed.", done=True, ok=bool(done))


def _launch(key: str, label: str, fn, *args, now: float) -> bool:
    from . import autopilot

    if now - _BUSY.get(key, 0) < BUSY_FOR:
        return False

    try:
        autopilot._start(label, fn, *args, action="fix", source="auto")
    except ValueError as e:
        log.info("%s was not started: %s", label, str(e)[:100])
        return False

    _BUSY[key] = now
    return True


# ------------------------------------------------------------------ the job
def _begin(s: dict, why: str, servers: list[dict], needs: dict[int, str], conf: dict, now: float) -> None:
    from . import failover

    if now - _EMPTY.get(s["id"], 0) < EMPTY_TTL or now - _BUSY.get(s["name"], 0) < BUSY_FOR:
        return

    nodes, dialled = _nodes(now), _dialled()

    if nodes is None or dialled is None:
        return

    if why == "off" and (nodes.get(s["host"]) or {}).get("ok"):
        return                                              # (its node is connected to the PasarGuard panel: the server is on, only the panel's own way to it is cut)

    copy = _copy(now)

    if not nodes.get(s["host"]) or not direct_names(copy, dialled, s["host"], cdn=why == "off"):
        _EMPTY[s["id"]] = now                               # (no node of a panel, or no host dials a name of this server: nothing to do, asked again later)
        return

    if why == "filtered" and now - int(s.get("checked") or 0) > CHECK_GAP:
        _recheck(s, now)                                    # (an old verdict - it may have been made while the server was off: taken again, judged at the next look)
        return

    recs, _err = failover._fetch_records(s["host"])         # (read from the DNS accounts at the moment of the change)
    names = direct_names(recs, dialled, s["host"], cdn=why == "off")

    if not names:
        return

    what = "does not answer" if why == "off" else "is filtered in Iran"
    stop = _stop(s, conf, now)

    if stop:
        _tell(f"stop:{s['name']}", "warn", f"Stand-in: {s['name']} {what} and {len(names)} name(s) of its direct configs point at it, but the Doctor did not point them at another server - {stop}.", s["name"], now)
        return

    serving = {t["id"]: len(direct_names(copy, dialled, t["host"], cdn=False)) for t in servers}
    carried: dict[int, int] = {}

    for u in (conf.get("use") or {}).values():
        carried[int(u.get("to_id") or 0)] = carried.get(int(u.get("to_id") or 0), 0) + 1

    t, good, left, asked = _first_that_answers(s, names, servers, needs, nodes, serving, carried, skip=_avoided(conf, servers))

    if t is None and not asked:
        _tell(f"none:{s['name']}", "warn", f"Stand-in: {s['name']} {what} and {len(names)} name(s) of its direct configs point at it, but no other server can carry them (it must be on, not filtered, a "
              "connected node of the same core, and serve direct configs of its own).", s["name"], now)
        return

    if t is None:
        _tell(f"ports:{s['name']}", "warn", f"Stand-in: {s['name']} {what}, but no server that could carry its direct configs ({', '.join(asked)}) answers on the ports they are dialled on: no name was "
              "changed.", s["name"], now)
        return

    if _launch(s["name"], f"stand-in {s['name']}", _go, s, t, why, good, left, now=now):
        _started(s["name"], now)


def _recheck(home: dict, now: float) -> None:
    """The filter check of this server is taken again (at most once in CHECK_GAP): its verdict is old, was made while the server was off, or was made for another address of it."""
    from ..ssh import SSHError
    from . import nodes as nodes_service

    if now - _CHECKED.get(home["id"], 0) < CHECK_GAP:
        return

    _CHECKED[home["id"]] = now

    try:
        nodes_service.filter_check(home["id"], wait=20)
    except (SSHError, RuntimeError, ValueError) as e:
        log.info("the filter check of %s could not be taken again: %s", home["name"], str(e)[:100])


def _doubt(u: dict, home: dict, now: float) -> None:
    """The server answers and its verdict says filtered. A stand-in that began because the server was OFF has a verdict that was made while it was off (a server that is off is "blocked" to the check), and a
    server that got a new address may carry the verdict of the old one: the check is taken again. A fresh verdict that still says filtered turns the reason of the stand-in into "filtered"."""
    moved = home["host"] != u.get("home_ip") and not home.get("stamped")

    if u.get("why") != "off" and not moved:
        return

    if moved or now - int(home.get("checked") or 0) > CHECK_GAP:
        _recheck(home, now)
    else:
        _set_use(u["server"], {**u, "why": "filtered"})


def _ended(conf: dict, servers: list[dict], needs: dict[int, str], now: float) -> None:
    """Every stand-in that stands: the way back when its server is fine, another stand-in when this one cannot carry on."""
    by_name = {s["name"]: s for s in servers}
    by_id = {s["id"]: s for s in servers}
    hold = hold_seconds(conf)

    for name, u in list((conf.get("use") or {}).items()):
        home = by_name.get(name)
        stay = way_back(home, needs, None)

        if not stay:
            nodes = _nodes(now)

            if nodes is None:
                continue

            stay = way_back(home, needs, bool((nodes.get(home["host"]) or {}).get("ok")))

        if not stay and not all(_opens(home["host"], p) for p in sorted({p for r in u.get("records") or [] for p in r.get("ports") or []})):
            stay = "it does not answer on every port its direct configs are dialled on yet"

        if not stay:
            if now - _BACK.setdefault(name, now) >= hold and _launch(name, f"stand-in {name}: home", _home, u, home, now=now):
                _BACK.pop(name, None)

            continue

        _BACK.pop(name, None)

        if home is None:
            _tell(f"gone:{name}", "warn", f"Stand-in: the names of the direct configs of {name} point at {u.get('to')}, and the panel has no server called {name} any more. Point them where they belong "
                  "(Tunnels → CDN); the Doctor leaves them.", name, now)
            continue

        if home.get("online") and home.get("level") in LEVELS:
            _doubt(u, home, now)

        t = by_id.get(int(u.get("to_id") or 0))

        if t is not None and t.get("enabled") and t["id"] not in needs and t.get("online") is not False:
            continue                                        # (the stand-in carries on)

        _move_on(u, home, servers, needs, conf, now)


def _move_on(u: dict, home: dict, servers: list[dict], needs: dict[int, str], conf: dict, now: float) -> None:
    name = u["server"]
    nodes, dialled = _nodes(now), _dialled()

    if nodes is None or dialled is None or _stop(home, {**conf, "starts": {}}, now):
        return

    copy = _copy(now)
    serving = {t["id"]: len(direct_names(copy, dialled, t["host"], cdn=False)) for t in servers}
    node_of = {**nodes, home["host"]: nodes.get(home["host"]) or nodes.get(str(u.get("home_ip"))) or nodes.get(str(u.get("to_ip"))) or {}}
    t, good, _left, _asked = _first_that_answers(home, list(u.get("records") or []), servers, needs, node_of, serving, {}, skip=(int(u.get("to_id") or 0), *_avoided(conf, servers)))

    if t is None:
        _tell(f"next:{name}", "warn", f"Stand-in: {u.get('to')} cannot carry the direct configs of {name} any more and no other server can take them.", name, now)
        return

    _launch(name, f"stand-in {name}: next", _next, u, t, good, now=now)


def run() -> None:
    conf = _conf()
    now = time.time()
    servers = _servers()
    needs = needing(servers, _SEEN, now, after_seconds(conf))

    if conf.get("use"):
        try:
            _ended(conf, servers, needs, now)
            _marks()
        except Exception:
            log.exception("the look at the stand-ins that stand failed")

    if not conf.get("on", True) or not needs:
        return

    held = set(_conf().get("use") or {})

    for s in servers:
        if s["id"] not in needs or s["name"] in held:
            continue

        try:
            _begin(s, needs[s["id"]], servers, needs, conf, now)
        except Exception:
            log.exception("the stand-in of %s could not be looked at", s["name"])
