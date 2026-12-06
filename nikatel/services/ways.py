"""Ways (1.69.338): EVERY road the Doctor knows to a foreign server, in one ranking - direct with a type the Iran server dials, direct with a type the foreign server dials, direct over a kernel link, and in
two pieces through every clean foreign server (an onward route, services/onward.py).
(The owner, 2026-12-06, Persian, after the first chained tunnel carried his far server at 85 Mb/s: "it is a very good method if the Doctor knows it - but I want every method, on every route, both the way
there and the way back".)

  a direct way      one row per Iran server of the folder that has a tested type that works to the foreign server: the best one of the pair (`knowledge.ranked`), with who dials it.
  a way in pieces   a MIDDLE foreign server (on, not filtered in Iran) that an Iran server has a tested type to, and that answers the question `onward_ask`: does the far server take a TCP handshake on its
                    service ports from you, in how many ms. Its value is the value of the first piece minus PIECE_COST (one more server that can fail) minus one point per MS_PER_POINT ms of the second
                    piece (at most MS_CAP): the second piece wraps nothing and costs nothing on the wire, only its delay.
  `look`            the ranking of this minute (the middle servers are asked live, at most MAX_VIA of them, four at a time; read-only). GET /api/onward/ways.
  `plan`            the best way in two pieces (or the one that is named): its onward route is put and the `ports` text of its tunnel comes back; POST /api/onward/chain then builds that tunnel as every
                    tunnel is built, with the type that is best for the first piece ("Best of the day").
  the job           once a day per foreign server that is filtered in Iran and carries a live tunnel (the reach scout's own list), one server a turn: the ranking is told in ONE event, and again only when
                    its head changes. Nothing is built or moved by the job.

`parse_ask`, `chain_value`, `pairs_text`, `rank`, `pick` and `tell` are pure and tested. Settings key `ways`: seen (foreign server id -> at, head)."""
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server, Tunnel, is_temp
from ..ssh import Node, SSHError, run_script
from . import settings as st
from .events import emit
from .onward import targets_of

log = get_logger("ways")
EVERY = 600
LOOK_EVERY = 86400          # one ranking per foreign server a day
LOOK_RETRY = 3600           # a ranking that could not be made is tried again after this long
MAX_VIA = 8                 # the middle servers asked for one ranking, at most (the ones with the best first piece)
PIECE_COST = 3.0            # points a way in two pieces loses for its second server
MS_PER_POINT = 20.0         # ... and one point per this many ms of its second piece
MS_CAP = 15.0               # ... at most this many
BETTER_BY = 10.0            # a way in pieces is called better than what carries the server now when it is worth this much more
STANDBY = "-sb"
_IPV4 = re.compile(r"\d{1,3}(\.\d{1,3}){3}")
_ASK = re.compile(r"^ASK (\d+) ok=([01]) ms=(-?\d+)\s*$", re.MULTILINE)
DIAL = {"iran": "the Iran server dials", "foreign": "the foreign server dials", "": "a kernel link"}


# ------------------------------------------------------------------ pure helpers (tested)
def parse_ask(out: str) -> dict[int, int | None]:
    """Pure: the lines of `onward_ask` - {port: ms of the handshake, or None when nothing answered}."""
    return {int(m[1]): (int(m[3]) if m[2] == "1" else None) for m in _ASK.finditer(str(out or ""))}


def chain_value(first: float, ms: float) -> float:
    """Pure: what a way in two pieces is worth - the value of its first piece, minus PIECE_COST, minus a point per MS_PER_POINT ms of the second piece (at most MS_CAP)."""
    return round(max(0.0, float(first) - PIECE_COST - min(MS_CAP, max(0.0, float(ms)) / MS_PER_POINT)), 1)


def pairs_text(tunnels: list[dict]) -> str:
    """Pure: "users' port:far port, ..." of the tunnels that carry a foreign server now ({name, forwarded, record}) - what a way in two pieces must carry. A warm standby (its users' ports are its own) is left out;
    a users' port that two tunnels have counts once."""
    out: dict[int, int] = {}

    for t in tunnels:
        if str(t.get("name") or "").endswith(STANDBY):
            continue

        mapping = str((t.get("record") or {}).get("port_mapping") or "").replace(" ", "")
        parts = [x for x in mapping.split(",") if x] or [str(p) for p in (t.get("forwarded") or [])]

        for part in parts:
            a, sep, b = part.partition(":")

            if a.isdigit() and (not sep or b.isdigit()):
                out.setdefault(int(a), int(b) if sep else int(a))

    return ",".join(f"{p}:{t}" for p, t in sorted(out.items()))


def rank(direct: list[dict], chains: list[dict]) -> list[dict]:
    """Pure: every way, the best first. `direct`: {iran_id, iran, kind, dial, rank, latency_ms, ...}; `chains`: the same for the FIRST piece plus {via_id, via, ms2}. Each row gets `how` ("direct" / "chain"),
    `value` and `ms` (the delay of the whole road). A tie: the direct way first (one server fewer), then the shorter delay."""
    rows = [dict(r, how="direct", value=round(float(r.get("rank") or 0), 1), ms=r.get("latency_ms")) for r in direct]
    rows += [dict(r, how="chain", value=chain_value(r.get("rank") or 0, r["ms2"]), ms=None if r.get("latency_ms") is None else round(float(r["latency_ms"]) + float(r["ms2"]), 1)) for r in chains]
    return sorted(rows, key=lambda r: (-r["value"], r["how"] != "direct", r["ms"] if r["ms"] is not None else 9e9, str(r.get("iran")), str(r.get("via") or "")))


def pick(ways: list[dict], iran_id: int = 0, via_id: int = 0) -> dict | None:
    """Pure: the best way in two pieces (of this Iran server / through this middle server, when one is named)."""
    return next((w for w in ways if w["how"] == "chain" and (not iran_id or w["iran_id"] == iran_id) and (not via_id or w["via_id"] == via_id)), None)


def _words(w: dict, to: str) -> str:
    built = f", built: {w['built']}" if w.get("built") else ""

    if w["how"] == "chain":
        return f"{w['iran']} → {w['via']} → {to} in two pieces ({w['kind']}, {DIAL.get(w.get('dial') or '', '')}, then plain TCP +{int(w['ms2'])} ms; worth {w['value']:g}{built})"

    return f"{w['iran']} → {to} direct ({w['kind']}, {DIAL.get(w.get('dial') or '', '')}; worth {w['value']:g}{', carries it now' if w.get('carries') else ''})"


def tell(to: str, ways: list[dict], limit: int = 4) -> tuple[str, str]:
    """Pure: (the head of the ranking - what decides whether the owner is told again, the sentence)."""
    top = ways[:limit]
    head = "|".join(f"{w['how']}:{w['iran']}:{w.get('via') or ''}:{int(bool(w.get('built')))}" for w in top[:3])

    if not top:
        return head, (f"Ways: the Doctor knows no road to {to} today besides the tunnel that carries it - no Iran server has a tested type that works to it, and no clean foreign server that an Iran server "
                      "has a tested type to answers for it.")

    text = f"Ways: every road the Doctor knows to {to} today, the best first: " + "; ".join(f"({n}) {_words(w, to)}" for n, w in enumerate(top, 1)) + "."
    best = top[0]
    now = max((w["value"] for w in ways if w.get("carries") or w.get("built")), default=None)

    if best["how"] == "chain" and not best.get("built") and (now is None or best["value"] >= now + BETTER_BY):
        text += (f" The road in two pieces through {best['via']} is better than what carries {to} now: POST /api/onward/chain builds it (the second piece wraps nothing, so nothing is added on the wire). "
                 "Nothing is built or moved by itself.")

    return head, text


# ------------------------------------------------------------------ the ranking of this minute
def _row(s, r: dict, dial: str) -> dict:
    return {"iran_id": s.id, "iran": s.name, "kind": r["kind"], "dial": dial, "score": r.get("score"), "rank": round(float(r.get("rank") or 0), 1), "latency_ms": r.get("latency_ms"),
            "down_mbps": r.get("down_mbps"), "measure": r.get("measure"), "at": r.get("at")}


def _ask(m, host: str, ports: list[int]) -> dict[int, int | None]:
    try:
        return parse_ask(run_script(Node(m.host, m.ssh_user, m.ssh_port), "onward_ask", {"HOST": host, "PORTS": " ".join(map(str, ports))}, timeout=40))
    except (SSHError, ValueError, RuntimeError) as e:
        log.info("ways: %s could not be asked: %s", m.name, str(e)[:120])
        return {}


def look(to_id: int, iran_id: int = 0) -> dict:
    """Every way to the foreign server `to_id` (from the Iran server `iran_id`, or from every Iran server of the folder of its tunnels), the best first. The middle servers are asked live; nothing is changed.
    ValueError for a wrong question."""
    from . import folders, knowledge, license, onward
    from .reachscout import LEVELS

    now = int(time.time())

    with session() as db:
        to = db.get(Server, to_id)

        if to is None or to.role != "foreign":
            raise ValueError("ways are asked for a foreign server")

        if not _IPV4.fullmatch(str(to.host or "")):
            raise ValueError(f"{to.name} has no IPv4 address: a road in two pieces points at an address")

        to = SimpleNamespace(id=to.id, name=to.name, host=str(to.host), ssh_port=int(to.ssh_port or 22))
        servers = [SimpleNamespace(id=s.id, name=s.name, host=s.host, ssh_user=s.ssh_user, ssh_port=s.ssh_port, role=s.role, on=bool(s.enabled) and s.online is not False,
                                   level=((s.extra or {}).get("iran_filter") or {}).get("level")) for s in db.scalars(select(Server))]
        tun = [{"name": t.name, "iran_id": t.iran_server_id, "foreign_id": t.foreign_server_id, "forwarded": list(t.forwarded_ports or []), "record": dict(t.record or {})}
               for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))) if not is_temp(t.name)]

    mine = [t for t in tun if t["foreign_id"] == to_id]
    iran = [s for s in servers if s.role == "iran" and s.on]

    if mine:          # (the Iran servers of the folder of its tunnels, as every move)
        pool = {r["id"] for r in folders.in_pool([{"id": s.id} for s in iran], min(t["iran_id"] for t in mine))}
        iran = [s for s in iran if s.id in pool]

    if iran_id:
        iran = [s for s in iran if s.id == iran_id]

    pairs = knowledge._doc()["pairs"]

    def top(i: int, f: int) -> dict | None:
        return next((r for r in knowledge.ranked(pairs.get(knowledge.pair_key(i, f)), now) if license.tunnel_kind_allowed(r["kind"])), None)

    carrying = {t["iran_id"] for t in mine}
    direct = [dict(_row(s, r, knowledge.dial_side(r["kind"])), carries=s.id in carrying) for s in iran for r in [top(s.id, to_id)] if r]
    middles = [m for m in servers if m.role == "foreign" and m.on and m.id != to_id and m.level not in LEVELS and _IPV4.fullmatch(str(m.host or ""))]
    firsts = {m.id: [(s, r) for s in iran for r in [top(s.id, m.id)] if r] for m in middles}
    cand = sorted((m for m in middles if firsts[m.id]), key=lambda m: (-max(float(r.get("rank") or 0) for _s, r in firsts[m.id]), m.name))[:MAX_VIA]
    ports = sorted(set().union(*[targets_of(t["forwarded"], t["record"]) for t in mine if not t["name"].endswith(STANDBY)])) if mine else []
    ask_ports = ports or [to.ssh_port]          # (a server that carries nothing yet: does it answer at all)

    with ThreadPoolExecutor(max_workers=4) as pool_:
        answers = dict(zip([m.id for m in cand], pool_.map(lambda m: _ask(m, to.host, ask_ports), cand), strict=True))

    routes = onward._routes()
    built = {}          # (Iran server, middle server) -> the tunnel that already rides an onward port to this server

    for r in routes.values():
        if int(r.get("to") or 0) == to_id:
            listen = {int(lp) for lp, _t in r.get("ports") or []}

            for t in tun:
                if t["foreign_id"] == int(r["via"]) and listen & targets_of(t["forwarded"], t["record"]):
                    built.setdefault((t["iran_id"], int(r["via"])), t["name"])

    chains, asked = [], []

    for m in cand:
        a = answers.get(m.id) or {}
        ok = bool(a) and all(a.get(p) is not None for p in ask_ports)
        ms2 = max(a[p] for p in ask_ports) if ok else None
        asked.append({"via_id": m.id, "via": m.name, "answers": ok, "ms": ms2})

        if ok:
            chains += [dict(_row(s, r, knowledge.dial_side(r["kind"])), via_id=m.id, via=m.name, ms2=ms2, built=built.get((s.id, m.id), "")) for s, r in firsts[m.id]]

    return {"to_id": to.id, "to": to.name, "ports": pairs_text(mine), "ways": rank(direct, chains), "asked": asked}


def plan(to_id: int, iran_id: int = 0, via_id: int = 0, ports: str = "") -> dict:
    """The best way in two pieces to `to_id` (from this Iran server / through this middle server, when named): its onward route is put on the middle server, and what the tunnel of its first piece must be built
    with comes back ({way, ports, tunnel_ports}). `ports` empty = the ports of the tunnels that carry the server now. ValueError when there is no such way; RuntimeError when the middle server did not take it."""
    from . import onward

    res = look(to_id, iran_id)
    way = pick(res["ways"], iran_id, via_id)

    if way is None:
        raise ValueError(f"the Doctor knows no road in two pieces to {res['to']} today: no clean foreign server that an Iran server has a tested tunnel type to answers for it "
                         f"(asked: {', '.join(a['via'] + (' yes' if a['answers'] else ' no') for a in res['asked']) or 'none'})")

    if way.get("built"):
        raise ValueError(f"that road is built already: {way['built']} ({way['iran']} → {way['via']} → {res['to']})")

    text = str(ports or "").strip() or res["ports"]

    if not text:
        raise ValueError(f"no tunnel carries {res['to']} now: say which ports the road must carry (users' port:far port, ...)")

    put = onward.put(way["via_id"], to_id, text)
    return {"way": way, "to": res["to"], "ports": text, "tunnel_ports": put["tunnel_ports"]}


# ------------------------------------------------------------------ the job
def run() -> None:
    """Job (every ten minutes): the ranking of ONE foreign server that is filtered in Iran and carries a live tunnel, once a day each; told when its head changes. Nothing is built or moved."""
    if jobs.stopping() or get_settings().read_only:
        return

    from . import autopilot, reachscout

    if autopilot.repairing_names() or autopilot.quiet_now():
        return

    now = int(time.time())

    with session() as db:
        servers = [{"id": s.id, "name": s.name, "role": s.role, "on": bool(s.enabled and s.online is not False), "level": ((s.extra or {}).get("iran_filter") or {}).get("level")} for s in db.scalars(select(Server))]
        tunnels = [{"name": t.name, "iran_id": t.iran_server_id, "foreign_id": t.foreign_server_id} for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))) if not is_temp(t.name)]

    want = reachscout.wanted(servers, tunnels)
    before = st.get("ways").get("seen") or {}
    seen = {k: dict(v) for k, v in before.items() if k.isdigit() and int(k) in want}
    due = [f for at, f in sorted((int((seen.get(str(f)) or {}).get("at") or 0), f) for f in want) if now - at >= LOOK_EVERY]

    if due:
        fid = due[0]
        old = seen.get(str(fid)) or {}

        try:
            res = look(fid)
            head, text = tell(res["to"], res["ways"])
            seen[str(fid)] = {"at": now, "head": head}

            if old.get("head") != head:
                with session() as db:
                    emit(db, "info", "tunnels", text, res["to"])
        except (ValueError, RuntimeError, SSHError) as e:
            log.info("ways: %s could not be ranked: %s", want[fid]["name"], str(e)[:120])
            seen[str(fid)] = {**old, "at": now - LOOK_EVERY + LOOK_RETRY}

    if seen != before:
        st.put("ways", {"seen": seen})
