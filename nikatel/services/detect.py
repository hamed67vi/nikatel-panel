"""The automatic choice of the Iran server for a new tunnel (ranked by quality, resources, load and free ports)."""
from __future__ import annotations

import contextlib
import contextvars
import re
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from ..db import session
from ..log import get_logger
from ..models import Server, Tunnel
from ..ssh import Node, SSHError, run_script
from . import folders
from .nodes import parse_ping

log = get_logger("detect")


# ------------------------------------------------------------------ automatic choice of the Iran server
def rank_key(r: dict) -> tuple:
    """Pure: the order of the Iran servers for a new tunnel - the unusable last; then QUALITY first (ping and loss to the foreign server, in steps of 10 points,
    so that two servers of about the same quality count as equal); inside a step the one with MORE free resources; then the one that carries fewer tunnels.
    A server whose GRE is not OK is ALWAYS after every server whose GRE is fine, however good its ping and resources are; after that, a server whose tunnel to this
    same foreign server is down or degraded comes after the ones without such a history (that tunnel was cut by something on that path: it must not be picked again first)."""
    return (r.get("score", 0) <= 0, bool(r.get("gre_bad")), bool(r.get("prev_cut")), -(r.get("quality", 0) // 10), -r.get("resources", 0), -r.get("unused", 0), r.get("name", ""))


_TOLERANT = contextvars.ContextVar("nikatel_ranking_tolerant", default=False)


@contextlib.contextmanager
def tolerant(on: bool = True):
    """(1.69.304, the owner, 2026-11-24, the Canada tunnel) Inside this block `auto_iran` does not give a server score 0 for a wanted port that another tunnel of the panel takes there: it keeps the score (3 points less per port), says
    `clash` (the ports) and leaves it to the caller to decide whether those ports may be left off. Only the move of a tunnel that is CUT asks for it (`failover._make_plan`, `failover.quality_move`): every port of a cut tunnel
    carries nothing now, so a server that reaches the foreign server and has all but a port free brings back more than none. Every other caller keeps the strict rule. A context variable, not an argument: callers that
    replace `auto_iran` or `autopilot.ranking` need no change."""
    token = _TOLERANT.set(bool(on))

    try:
        yield
    finally:
        _TOLERANT.reset(token)


def parse_tcp_reach(out: str) -> tuple[float, int] | None:
    """Pure (1.69.331): (average ms, loss %) from the answer of the `tcp_ping` script ("TPING host:port <sent> <answered> <average ms>"); None when no handshake was answered, or the answer is not one."""
    m = re.search(r"TPING \S+ (\d+) (\d+) (\d+)", str(out))

    if not m or int(m.group(1)) <= 0 or int(m.group(2)) <= 0:
        return None

    sent, got, avg = (int(x) for x in m.groups())
    return float(avg), round((sent - got) * 100.0 / sent)


def auto_iran(foreign_id: int, ports_text: str = "") -> list[dict]:
    """Rank the Iran servers for a new tunnel to this foreign server: ping quality from each one (loss,
    rtt), free resources, how many tunnels it already carries, and whether the wanted ports are free.
    (1.69.331, the owner, 2026-12-05: a foreign server whose ping is filtered inside Iran carried a working tunnel, and every Iran server - the one that carried it too - was "cannot reach the foreign server", so its tunnel
    had nowhere to move) An Iran server that gets NO ping answer asks ten TCP handshakes of the foreign server's SSH port (the `tcp_ping` script: it only connects): when they answer, the server is ranked by their delay
    and loss and the row says `ping_filtered`; only a server that gets neither is "cannot reach"."""
    from .builder import parse_ports

    wanted = {p.listen for p in parse_ports(ports_text)} if ports_text.strip() else set()
    tol = _TOLERANT.get()          # (read here, in the calling thread: the pings below run in a pool)
    walls = folders.load()          # (1.69.286: a server of a private Servers folder is a candidate only for a foreign server of that folder - and the foreign servers of the fleet have none of those Iran servers to choose from)

    with session() as db:
        f = db.get(Server, foreign_id)

        if f is None or f.role != "foreign":
            raise ValueError("choose a foreign server")

        fhost = f.host
        fname = f.name
        fport = int(f.ssh_port or 22)
        iran = [(s.id, s.name, Node(s.host, s.ssh_user, s.ssh_port), dict(s.facts or {}), dict((s.extra or {}).get("gre") or {})) for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True), Server.online.is_(True))) if walls.compatible(s.id, foreign_id)]
        load = {}
        prev = {}              # iran server id -> the worst state of ITS tunnel to this foreign server ("down" beats "degraded")
        gre_down = set()       # Iran servers with a tunnel that is down on its GRE link right now: newer than the last GRE check

        for t in db.scalars(select(Tunnel)):
            load[t.iran_server_id] = load.get(t.iran_server_id, 0) + 1
            load.setdefault(("ports", t.iran_server_id), set()).update(int(x) for x in (t.forwarded_ports or []) if str(x).isdigit())

            if t.enabled and t.state == "down" and "gre" in (t.last_error or "").lower():
                gre_down.add(t.iran_server_id)

            if t.enabled and t.foreign_server_id == foreign_id and t.state in ("down", "degraded") and prev.get(t.iran_server_id) != "down":
                prev[t.iran_server_id] = t.state

    def one(item):
        sid, name, node, facts, gre = item
        gre_bad = (bool(gre.get("links")) and not gre.get("ok")) or sid in gre_down       # the last GRE check failed, or a live tunnel of it is cut on the GRE link
        row = {"id": sid, "name": name, "tunnels": load.get(sid, 0), "cpu": facts.get("cpu"), "ram": facts.get("ram"), "load1": facts.get("load1"), "cores": facts.get("cores") or 1,
               "gre_bad": gre_bad, "prev_cut": sid in prev}
        busy = wanted & load.get(("ports", sid), set())

        if busy and not tol:
            row.update(score=0, reason="port " + ", ".join(map(str, sorted(busy))) + " already used here")
            return row

        try:
            tx, rx, avg = parse_ping(run_script(node, "ping_host", {"HOST": fhost}, timeout=30))
        except (SSHError, ValueError) as e:
            row.update(score=0, reason="cannot ping: " + str(e)[:60])
            return row

        if rx == 0:
            try:
                tcp = parse_tcp_reach(run_script(node, "tcp_ping", {"HOST": fhost, "PORT": str(fport)}, timeout=20))          # (1.69.331: ping is dropped on this path - or the server is really out of reach)
            except (SSHError, ValueError):
                tcp = None

            if tcp is None:
                row.update(score=0, reason="cannot reach the foreign server", rtt_ms=None, loss_pct=100)
                return row

            avg, loss = tcp
            row["ping_filtered"] = True
        else:
            loss = round((tx - rx) * 100.0 / max(tx, 1))

        q = max(0.0, 100 - loss * 10) * 0.6 + max(0.0, 100 - max(0.0, (avg or 0) - 40) / 2) * 0.4
        r = max(0.0, 100 - (facts.get("cpu") or 0)) * 0.5 + max(0.0, 100 - (facts.get("ram") or 0)) * 0.3 + max(0.0, 100 - min(100, (facts.get("load1") or 0) / (facts.get("cores") or 1) * 50)) * 0.2
        u = max(0.0, 100 - load.get(sid, 0) * 12.5)
        score = round(q * 0.4 + r * 0.3 + u * 0.3)
        note = ""

        if busy:          # (tolerant: the ports are told, the score pays 3 points each)
            score = max(1, score - 3 * len(busy))
            note = " · port " + ", ".join(map(str, sorted(busy))) + " is used here already"
            row["clash"] = sorted(busy)

        row.update(rtt_ms=avg, loss_pct=loss, quality=round(q), resources=round(r), unused=round(u), score=score,
                   reason=f"{avg} ms, {loss}% loss" + (f" over TCP port {fport} (ping gets no answer on this path)" if row.get("ping_filtered") else "") + f", {load.get(sid, 0)} tunnels, cpu {facts.get('cpu')}%" + (" · GRE not OK: last choice" if gre_bad else "") + (f" · its tunnel to {fname} is {prev[sid]}" if sid in prev else "") + note)
        return row

    with ThreadPoolExecutor(8) as ex:
        rows = list(ex.map(one, iran))

    return sorted(rows, key=rank_key)
