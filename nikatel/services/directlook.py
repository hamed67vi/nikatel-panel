"""The direct look (1.69.419): is the ADDRESS of a foreign server good from every Iranian network, as the user of a direct config meets it?

The owner, 2026-12-29: "whenever a server has a fault like this one, it must say its fault, so that I know the server must be changed." The fault: one foreign server opened a page from every Iran server
but a download through its address stalled after a few kilobytes from one Iranian network, and a new server answered no TLS hello at all from two others - while ping, the SSH port and the filter check
called both fine. The customers of the direct configs on those networks had a dead config, and nothing on the card said so.

The look. A REALITY inbound hands a visitor it does not know to its cover site. So a plain `curl` that asks the cover site for one of its own files, with the cover's name, at the ADDRESS and REALITY port
of the foreign server, makes the very journey a direct config makes - the TLS hello and a download through that address - with no account, nothing installed and nothing stored. Each Iran server that is
on makes that pull (action `direct_pull`, one target after the other, `secs` seconds each at the most) and it is graded (`grade`): `none` (no answer to the hello), `stall` (it stopped before a
quarter of the file had arrived: 53 KB of 1.27 MB on the day it was found), `slow` (the file came, but under about 2.5 Mbit/s), or fine. First the panel's own host makes the same pull (the control): a server that does not pass it is not judged - its inbound is not there, or its
cover site does not answer, which is no fault of the Iranian networks - and the first REALITY port that passes is the one the Iran servers use.

What counts. An Iran server whose pulls fail toward most servers has a trouble of its own that hour and is left out (`own_fault`). A pair that failed is asked again after ten minutes; a pair that fails
twice in a row counts. The Iran servers are grouped into NETWORKS by their names without the number (`network`: four servers of one provider are one voice, not four), and a network has a finding when at
least half of its servers that were asked count. One network makes the server `weak`, two (or half of the networks asked) make it `bad` (`verdict`): the card says «Bad from Iran n/N» with the networks
and the kind of fault, a `bad` one says «Change IP» as well, and the log says it once when it begins and once when it is over. A server with a finding is never picked as the stand-in of another
(`standin.pick`).

How often: a server that serves direct configs of its own every `every` seconds (six hours), every other node of the panels once a day, a server that is new (or has a new address) at the next turn of
the job. The file is 1.27 MB: about half a gigabyte a day for the whole fleet. `GET /api/directlook` shows the last look of every server; `PUT /api/directlook` is the owner's switch and the hours.

Who is a DIRECT server (1.69.421). The owner, 2026-12-29: "let the servers that are used for direct configs be marked, and only those get the filtered or bad tag - their service is direct and it touched
their configs". `mark` writes `extra.direct` = {names, ports} on every foreign server whose own address a name points at that a switched-on host of a panel dials (`direct_marks`; names behind a CDN do
not count, a name that is away at a stand-in counts for its own server). The card shows the tag «Direct»; «Filtered», «Bad from Iran» and «Change IP» are shown on such servers alone, and the log speaks
of them alone. The other nodes are still looked at once a day: the answer keeps a bad address from becoming a stand-in.

Pure and tested: `ports_of`, `grade`, `network`, `own_fault`, `verdict`, `due`, `direct_marks`."""
from __future__ import annotations

import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from ..db import session
from ..log import get_logger
from ..models import Panel, Server
from ..ssh import Node, SSHError, run_script
from . import settings as st
from .events import emit

log = get_logger("directlook")
EVERY = 60                    # the job
PERIOD = 6 * 3600             # a server that serves direct configs of its own is looked at this often (setting `every`)
PERIOD_OTHER = 24 * 3600      # any other node of the panels
RECHECK = 600                 # a server with a pair that failed for the first time is looked at again after this long
NO_CONTROL = 3600             # a server that did not pass the control from the panel's host is tried again after this long
SECS = 6                      # one pull may take this long
SLOW = 4.0                    # a whole file that took longer than this many seconds is "slow"
OWN_SHARE = 0.6               # an Iran server whose pulls fail toward this share of the servers (three at least) has a trouble of its own
MARK = 600                    # which servers serve direct configs is read again after this long
FINDING = 2                   # failures in a row that make a pair a finding
_MARKED = {"at": 0.0}
WHAT = {"none": "no answer to the TLS hello", "stall": "the download stalls", "slow": "the download is slow"}


# ------------------------------------------------------------------ pure
def ports_of(nodes: list[dict], cores: list[dict], sni: str) -> dict[str, list[int]]:
    """Pure: {address of a node: the ports of the REALITY inbounds over plain TCP of the core it runs whose server names hold `sni`}, read from the rows of one PasarGuard panel."""
    by_core: dict = {}

    for c in cores:
        conf = c.get("config") if isinstance(c.get("config"), dict) else {}
        found = []

        for ib in conf.get("inbounds") or []:
            ss = ib.get("streamSettings") or {}
            names = (ss.get("realitySettings") or {}).get("serverNames") or []

            if ss.get("security") == "reality" and ss.get("network") in (None, "", "tcp", "raw") and sni in names and str(ib.get("port") or "").isdigit():
                found.append(int(ib["port"]))

        by_core[c.get("id")] = sorted(set(found))

    return {str(n.get("address") or "").strip().lower(): by_core.get(n.get("core_config_id")) or [] for n in nodes if str(n.get("address") or "").strip()}


def grade(code: str, got: int, total: float, size: int, slow: float = SLOW) -> str:
    """Pure: what one pull says - "ok", "none" (no answer), "stall" (it stopped before a quarter of the file had arrived) or "slow" (the rest: it moved, but the file was not whole in time, or took
    longer than `slow` seconds)."""
    if str(code) == "000" or got <= 0:
        return "none"

    if got * 4 < size:
        return "stall"

    return "slow" if got < size or total > slow else "ok"


def network(name: str) -> str:
    """Pure: the Iranian network an Iran server stands in, as far as its name tells - the name without the number at its end, in small letters (`detect.place`)."""
    from .detect import place

    return place(name).lower()


def own_fault(results: dict[str, dict[int, str]], share: float = OWN_SHARE) -> set[str]:
    """Pure: the Iran servers whose pulls failed toward `share` of the servers they asked (three at least): their own network is in trouble, what they say is left out. results: {Iran server: {server id: grade}}."""
    out = set()

    for name, rows in results.items():
        bad = sum(1 for g in rows.values() if g != "ok")

        if len(rows) >= 3 and bad >= 3 and bad >= share * len(rows):
            out.add(name)

    return out


def verdict(fails: dict[str, dict], asked: list[str]) -> tuple[str, list[dict], int]:
    """Pure: ("ok" | "weak" | "bad", the findings [{"from": network, "what", "servers"}], the networks asked). fails: {Iran server: {"n": failures in a row, "what"}}; asked: the Iran servers that
    were asked. See the top of this file."""
    nets: dict[str, list[str]] = {}

    for v in asked:
        nets.setdefault(network(v), []).append(v)

    found = []

    for net, members in sorted(nets.items()):
        hit = sorted(v for v in members if int((fails.get(v) or {}).get("n") or 0) >= FINDING)

        if hit and len(hit) * 2 >= len(members):
            kinds = [str(fails[v].get("what") or "stall") for v in hit]
            found.append({"from": net, "what": max(sorted(set(kinds)), key=kinds.count), "servers": hit})

    if not found:
        return "ok", [], len(nets)

    return ("bad" if len(found) >= 2 or len(found) * 2 >= len(nets) else "weak"), found, len(nets)


def due(servers: list[dict], seen: dict[str, dict], now: float, period: int = PERIOD, other: int = PERIOD_OTHER) -> list[int]:
    """Pure: the ids of the servers to look at now. servers: [{"id", "host", "direct": bool}]; seen: {str(id): {"host", "next"}}. A server that was never looked at, or has another address now, is due at once;
    otherwise when its `next` has come (a failed pair or a failed control set it), or its period is over."""
    out = []

    for s in servers:
        row = seen.get(str(s["id"])) or {}

        if row.get("host") != s["host"] or now >= float(row.get("next") or 0) > 0 or now - float(row.get("at") or 0) >= (period if s.get("direct") else other):
            out.append(s["id"])

    return out


def direct_marks(servers: list[dict], records: list[dict], dialled: dict[str, set[int]], use: dict[str, dict]) -> dict[int, dict]:
    """Pure: {server id: {"names": [...], "ports": [...]}} of the servers that serve direct configs of their own. servers: [{"id", "name", "host"}]; records, dialled: as for `standin.direct_names`;
    use: the stand-ins of now ({server name: {"records": [{"fqdn", "ports"}]}}) - a name that is away belongs to the server it left, not to the one that carries it."""
    from . import standin

    away = {str(r.get("fqdn")): name for name, u in use.items() for r in u.get("records") or []}
    out: dict[int, dict] = {}

    for s in servers:
        mine = {n["fqdn"]: set(n["ports"]) for n in standin.direct_names(records, dialled, s["host"], cdn=False) if away.get(n["fqdn"], s["name"]) == s["name"]}

        for r in (use.get(s["name"]) or {}).get("records") or []:
            if not r.get("cloud"):
                mine.setdefault(str(r.get("fqdn")), set(r.get("ports") or ()))

        if mine:
            out[s["id"]] = {"names": sorted(mine), "ports": sorted(set().union(*mine.values()))}

    return out


# ------------------------------------------------------------------ settings
def _conf() -> dict:
    return st.get("directlook")


def period(conf: dict | None = None) -> int:
    try:
        return max(3600, min(7 * 86400, int((conf or _conf()).get("every") or PERIOD)))
    except (TypeError, ValueError):
        return PERIOD


def configure(on: bool | None = None, every_hours: int | None = None) -> dict:
    """The owner's switch and how often a server that serves direct configs is looked at. ValueError for a time out of range."""
    changes: dict = {}

    if on is not None:
        changes["on"] = bool(on)

    if every_hours is not None:
        if not 1 <= int(every_hours) <= 168:
            raise ValueError("a server is looked at every 1 to 168 hours")

        changes["every"] = int(every_hours) * 3600

    if changes:
        st.put("directlook", changes)

    return state()


def state() -> dict:
    conf = _conf()
    rows = []

    with session() as db:
        for s in db.scalars(select(Server).where(Server.role == "foreign").order_by(Server.name)):
            x = (s.extra or {}).get("direct_look")

            if x:
                rows.append({"server": s.name, **x})

    return {"on": bool(conf.get("on", True)), "every_hours": period(conf) // 3600, "sni": conf.get("sni"), "path": conf.get("path"), "rows": rows}


# ------------------------------------------------------------------ what is read and asked
def _ask(panel_id: int) -> tuple[list[dict], list[dict]]:
    """(nodes, cores) of one PasarGuard panel - two read-only questions. Tests replace this."""
    from . import panels, pg_cores

    c = panels.cred_for(panel_id)
    return pg_cores._as_list(panels.call(c, "GET", "/api/nodes"), "nodes"), pg_cores._as_list(panels.call(c, "GET", "/api/cores"), "cores")


def _panel_ids() -> list[int]:
    with session() as db:
        return [p.id for p in db.scalars(select(Panel).where(Panel.type == "pasarguard", Panel.enabled.is_(True)))]


def _ports(sni: str) -> dict[str, list[int]] | None:
    """{address: REALITY ports} over every PasarGuard panel that is switched on; None when one does not answer."""
    out: dict[str, list[int]] = {}

    for pid in _panel_ids():
        try:
            got = ports_of(*_ask(pid), sni)
        except (ValueError, RuntimeError) as e:                                  # (PanelError is a RuntimeError)
            log.info("the nodes and cores of panel %s could not be read (%s): no look now", pid, str(e)[:100])
            return None

        for addr, ports in got.items():
            out.setdefault(addr, ports)

    return out


def _pull_here(ip: str, port: int, sni: str, path: str, size: int, secs: int = SECS) -> tuple[int, float]:
    """The control: the same pull from the panel's own host - (bytes of the answer, seconds). The cover's certificate is checked, so what answers is the cover site itself. Tests replace this."""
    t0, got = time.time(), 0

    try:
        with socket.create_connection((ip, int(port)), timeout=secs) as raw, ssl.create_default_context().wrap_socket(raw, server_hostname=sni) as tls:
            tls.settimeout(secs)
            tls.sendall(f"GET {path} HTTP/1.1\r\nHost: {sni}\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n".encode())

            while got < size and time.time() - t0 < secs:
                chunk = tls.recv(65536)

                if not chunk:
                    break

                got += len(chunk)
    except (OSError, ValueError):
        return got, time.time() - t0

    return got, time.time() - t0


def _pull_from(node: Node, targets: list[str], conf: dict) -> dict[str, tuple[str, int, float]]:
    """One Iran server pulls through every target ("ip:port"), one after the other: {target: (http code, bytes, seconds in all)}. Tests replace this."""
    out = run_script(node, "direct_pull", {"TARGETS": " ".join(targets), "SNI": str(conf.get("sni")), "PATH": str(conf.get("path")), "SECS": str(SECS)}, timeout=30 + SECS * len(targets))
    got: dict[str, tuple[str, int, float]] = {}

    for line in out.splitlines():
        p = line.split()

        if len(p) >= 6 and p[0] == "PULL":
            try:
                got[p[1]] = (p[2], int(float(p[3])), float(p[5]))
            except ValueError:
                continue

    return got


def _iran() -> list[dict]:
    """The Iran servers that can look: switched on, answering, and with an internet of their own that is not cut."""
    with session() as db:
        return [{"id": s.id, "name": s.name, "node": Node(s.host, s.ssh_user, s.ssh_port)} for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True), Server.online.is_(True)))
                if ((s.extra or {}).get("net") or {}).get("level") not in ("down", "bad")]


def _foreign(ports: dict[str, list[int]], now: float) -> list[dict]:
    """The foreign servers that can be looked at: switched on, answering, a node of a panel with a REALITY port for the cover; `direct`: it serves direct configs of its own."""
    from . import standin

    dialled = standin._dialled_on() or {}
    copy = standin._copy(now) if dialled else []
    use = st.get("standin").get("use") or {}
    out = []

    with session() as db:
        for s in db.scalars(select(Server).where(Server.role == "foreign", Server.enabled.is_(True), Server.online.is_(True))):
            if ports.get(s.host):
                mine = direct_marks([{"id": s.id, "name": s.name, "host": s.host}], copy, dialled, use).get(s.id) or {}
                out.append({"id": s.id, "name": s.name, "host": s.host, "ports": ports[s.host], "direct": bool(mine), "dialled": mine.get("ports") or []})

    return out


# ------------------------------------------------------------------ the job
def _say(name: str, was: str, level: str, found: list[dict], asked: int) -> None:
    if level == was:
        return

    if level == "bad" or (level == "ok" and was == "bad"):          # (1.69.429) the address must be changed / is fine again: that needs the owner, so Telegram is told (once in twelve hours for a server)
        try:
            from . import needfa, telegram

            telegram.notice(f"Direct look: {name} needs a new IP - its own address fails from Iran (the tag «Change IP» is on its card)." if level == "bad" else f"Direct look: the address of {name} is fine from Iran again.",
                            needfa.change_ip(name) if level == "bad" else needfa.ip_fine(name), again=43200)
        except Exception:          # (a problem with Telegram must never stop the look)
            log.warning("direct look: the notice was not sent", exc_info=True)

    with session() as db:
        if level == "ok":
            emit(db, "ok", "servers", f"Direct look: the address of {name} is fine from every Iranian network that was asked again.", name)
            return

        what = "; ".join(f"from {f['from']} {WHAT.get(f['what'], f['what'])} ({', '.join(f.get('servers') or [])})" for f in found)
        tail = " This address is not good for direct configs: the server needs a new IP (the tag «Change IP» is on its card)." if level == "bad" else " One network only: it is watched."
        emit(db, "bad" if level == "bad" else "warn", "servers", f"Direct look: a download through the own address of {name}, as a user of a direct config makes it, fails - {what} "
             f"({len(found)} of {asked} Iranian networks, twice in a row).{tail}", name)


def look(ids: list[int], servers: list[dict], conf: dict, now: float) -> dict[str, dict]:
    """Look at these servers now and return the new rows of `seen` (the cards and the log are written here)."""
    seen = dict(conf.get("seen") or {})
    sni, path, size = str(conf.get("sni")), str(conf.get("path")), int(conf.get("size") or 0)
    targets: dict[int, str] = {}

    for s in servers:
        if s["id"] not in ids:
            continue

        port = next((p for p in sorted(s["ports"], key=lambda p: (p not in s.get("dialled", ()), p)) if _pull_here(s["host"], p, sni, path, size)[0] >= size), None)          # (a port its own direct configs are dialled on first)
        old = seen.get(str(s["id"])) or {}

        if port is None:                                    # (no REALITY port passes from the panel's own host: nothing here says anything about Iran)
            seen[str(s["id"])] = {**(old if old.get("host") == s["host"] else {}), "host": s["host"], "next": now + NO_CONTROL, "control": False, "direct": s["direct"]}
            continue

        targets[s["id"]] = f"{s['host']}:{port}"

    if not targets:
        return seen

    from . import folders

    iran = _iran()

    def one(v: dict) -> tuple[str, dict[int, str]]:
        mine = {sid: t for sid, t in targets.items() if v["id"] in folders.probers([v["id"]], t.rsplit(":", 1)[0])}

        if not mine:
            return v["name"], {}

        try:
            got = _pull_from(v["node"], sorted(mine.values()), conf)
        except (SSHError, ValueError) as e:
            log.info("%s could not make the direct look: %s", v["name"], str(e)[:100])
            return v["name"], {}

        return v["name"], {sid: grade(*got[t], size) for sid, t in mine.items() if t in got}

    with ThreadPoolExecutor(3) as ex:
        results = {name: rows for name, rows in ex.map(one, iran) if rows}

    out_of_it = own_fault(results)
    by_name = {s["id"]: s for s in servers}

    for sid, target in targets.items():
        s = by_name[sid]
        old = seen.get(str(sid)) or {}
        fails = dict(old.get("fails") or {}) if old.get("host") == s["host"] else {}
        asked = [v for v, rows in results.items() if sid in rows and v not in out_of_it]

        for v in asked:
            g = results[v][sid]

            if g == "ok":
                fails.pop(v, None)
            else:
                fails[v] = {"n": int((fails.get(v) or {}).get("n") or 0) + 1, "what": g, "at": int(now)}

        if not asked:                                       # (nobody could ask: the last word stands, asked again soon)
            seen[str(sid)] = {**old, "host": s["host"], "next": now + RECHECK, "direct": s["direct"]}
            continue

        fails = {v: f for v, f in fails.items() if v in asked or now - int(f.get("at") or 0) < 2 * PERIOD_OTHER}          # (an Iran server that left the panel does not vote for ever)
        level, found, nets = verdict(fails, asked)
        fresh = any(int(f.get("n") or 0) < FINDING for f in fails.values())
        seen[str(sid)] = {"host": s["host"], "at": int(now), "port": int(target.rsplit(":", 1)[1]), "fails": fails, "level": level, "asked": nets, "next": now + RECHECK if fresh else 0, "control": True, "direct": s["direct"]}
        _card(sid, {"at": int(now), "level": level, "total": nets, "port": int(target.rsplit(":", 1)[1]), "bad": found})

        if s["direct"]:                                     # (1.69.421: a server that only tunnels use has no direct config that could feel it - nothing is said)
            _say(s["name"], str(old.get("level") or "ok") if old.get("host") == s["host"] and old.get("direct", True) else "ok", level, found, nets)

    return seen


def _card(server_id: int, row: dict) -> None:
    with session() as db:
        s = db.get(Server, server_id)

        if s is not None and (s.extra or {}).get("direct_look") != row:
            s.extra = {**(s.extra or {}), "direct_look": row}


def mark(now: float) -> None:
    """Write `extra.direct` of every foreign server, at most every MARK seconds. A panel or a DNS account that does not answer changes nothing: the last marks stand."""
    from . import standin

    if now - _MARKED["at"] < MARK:
        return

    dialled = standin._dialled_on()
    copy = standin._copy(now) if dialled else []

    if not copy:
        return

    _MARKED["at"] = now
    use = st.get("standin").get("use") or {}

    with session() as db:
        rows = list(db.scalars(select(Server).where(Server.role == "foreign")))
        want = direct_marks([{"id": s.id, "name": s.name, "host": s.host} for s in rows], copy, dialled, use)

        for s in rows:
            x = dict(s.extra or {})

            if x.get("direct") == want.get(s.id):
                continue

            if s.id in want:
                x["direct"] = want[s.id]
            else:
                x.pop("direct", None)

            s.extra = x


def run() -> None:
    from . import autopilot

    conf = _conf()

    if not autopilot.mass_on():
        mark(time.time())

    if not conf.get("on", True) or not conf.get("size") or autopilot.mass_on():
        return

    now = time.time()
    seen = conf.get("seen") or {}

    with session() as db:
        rough = [{"id": s.id, "host": s.host, "direct": bool((seen.get(str(s.id)) or {}).get("direct", True))}
                 for s in db.scalars(select(Server).where(Server.role == "foreign", Server.enabled.is_(True), Server.online.is_(True)))]

    if not due(rough, seen, now, period(conf), PERIOD_OTHER):
        return                                              # (the cheap answer: nobody's time has come, no panel and no DNS account is asked)

    ports = _ports(str(conf.get("sni")))

    if ports is None:
        return

    servers = _foreign(ports, now)
    live = {str(s["id"]) for s in servers}
    ids = due(servers, seen, now, period(conf), PERIOD_OTHER)
    new = look(ids, servers, conf, now) if ids else dict(seen)

    for s in rough:                                         # (a server that is no node, or has no REALITY port for the cover, is asked about again after a day, not at every turn)
        if str(s["id"]) not in live:
            new[str(s["id"])] = {"host": s["host"], "at": int(now), "control": False, "direct": False}

    st.put("directlook", {"seen": {k: v for k, v in new.items() if k in {str(s["id"]) for s in rough}}})
