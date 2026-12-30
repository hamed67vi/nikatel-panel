"""The automatic choice of the Iran server for a new tunnel (ranked by quality, resources, load and free ports)."""
from __future__ import annotations

import contextlib
import contextvars
import re
import time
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
APART = True              # (1.69.342, the owner, 2026-12-06, after one Iran server went off and took both servers of one location down with it: "the locations that have two servers - their Iran server must be different")
APART_QUALITY = 50        # an Iran server that carries a tunnel of ANOTHER server of the same location (a twin) comes after every server without one whose line to the foreign server has at least this quality


def place(name) -> str:
    """Pure (1.69.342): the location a foreign server is sold as - its name without the number at its end, in capitals (DE1, DE2, de-3 -> DE; TR2 -> TR; NL -> NL). The name, not the country of the address:
    a server sold as Germany may stand in a data centre that the address lists put in another country."""
    s = str(name or "").strip().upper()
    return re.sub(r"[\s_\-]*\d+$", "", s) or s


ROOMY = 70          # (1.69.354) free resources from this much on count as the same: such a server has room, so the one that carries fewer tunnels is the better choice


def rank_key(r: dict) -> tuple:
    """Pure: the order of the Iran servers for a new tunnel - the unusable last; then QUALITY first (ping and loss to the foreign server, in steps of 10 points,
    so that two servers of about the same quality count as equal); inside a step the servers that have ROOM (free resources of ROOMY and more) are equal - below that, steps of 10 points again - and among equals the
    one that CARRIES fewer tunnels comes first (1.69.354, the owner, 2026-12-08: use the quiet servers too - a server with nothing on it stood behind busier ones for a few points of RAM); then more free resources.
    A server whose GRE is not OK is ALWAYS after every server whose GRE is fine, however good its ping and resources are; after that, a server whose tunnel to this
    same foreign server is down or degraded comes after the ones without such a history (that tunnel was cut by something on that path: it must not be picked again first)."""
    q = r.get("quality", 0)
    # (1.69.342) a server that carries a twin (`twin`: a tunnel of another server of the same location) comes after every server without one that has a good line - and before the poor ones: a twin is taken only when no
    # other good server is left. Without a twin in the list the order is exactly what it was (the step of 10 points already puts 50 and more first).
    return (r.get("score", 0) <= 0, bool(r.get("gre_bad")), bool(r.get("prev_cut")), 2 if q < APART_QUALITY else 1 if r.get("twin") else 0, -(q // 10), -(min(r.get("resources", 0), ROOMY) // 10), r.get("carried", 0), -r.get("resources", 0), -r.get("unused", 0), r.get("name", ""))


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


REVERSE_HOW = " as the foreign server sees this Iran server (nothing that starts here is answered: only a tunnel type the foreign server dials)"


def parse_seen_from(out: str) -> dict[str, tuple[float, int]]:
    """Pure (1.69.334): {host: (average ms, loss %)} from the answer of the `loss_many` script ("LOSS host <sent> <received> <average ms, or - when nothing came back>") - only the hosts that answered."""
    res: dict[str, tuple[float, int]] = {}

    for m in re.finditer(r"^LOSS (\S+) (\d+) (\d+) ([\d.]+)\s*$", str(out), flags=re.MULTILINE):
        sent, got = int(m.group(2)), int(m.group(3))

        if sent > 0 and got > 0:
            res[m.group(1)] = (round(float(m.group(4)), 1), round((sent - got) * 100.0 / sent))

    return res


LAME_LOOKS = 3          # (1.69.434) looks of the network job in a row that say "bad" or "down" before an Iran server is no home for a new tunnel (one look is a moment, not a state)
LAME_FRESH = 900        # ... and that look must be this young (the job looks every five minutes)


def lame(last_error: str | None, net: dict | None, now: float) -> str:
    """Pure (1.69.434): '' when this Iran server may be the home of a tunnel that is built or moved NOW, else why not. The owner, 2026-12-30: the Doctor moved a busy tunnel off a server that was filling
    up - onto a server the panel's own host had not been able to connect to for 31 hours and whose network look had said "bad" all that time. It was empty and its ping to the foreign server was good, so
    it ranked first. Three states make a server no home: it is cut from abroad (the pulse's note: the panel's host cannot connect to it although Iran sees it), its own internet is cut
    (`netwatch.is_netcut`), or its network look has said "bad" / "down" for LAME_LOOKS looks in a row and is fresh. "weak" is not among them: such a server carries its tunnels well."""
    from . import netwatch, pulse

    if str(last_error or "").startswith(pulse.IRAN_ONLY):
        return "cut from abroad: the panel's host cannot connect to it"

    net = net or {}

    if netwatch.is_netcut(net, now):
        return "its own internet is cut"

    streak = net.get("streak") or {}

    if streak.get("level") in ("bad", "down") and int(streak.get("n") or 0) >= LAME_LOOKS and now - int(net.get("at") or 0) <= LAME_FRESH:
        return f"its own line abroad has been bad for {int(streak['n'])} looks in a row"

    return ""


def auto_iran(foreign_id: int, ports_text: str = "") -> list[dict]:
    """Rank the Iran servers for a new tunnel to this foreign server: ping quality from each one (loss,
    rtt), free resources, how many tunnels it already carries, and whether the wanted ports are free.
    (1.69.331, the owner, 2026-12-05: a foreign server whose ping is filtered inside Iran carried a working tunnel, and every Iran server - the one that carried it too - was "cannot reach the foreign server", so its tunnel
    had nowhere to move) An Iran server that gets NO ping answer asks ten TCP handshakes of the foreign server's SSH port (the `tcp_ping` script: it only connects): when they answer, the server is ranked by their delay
    and loss and the row says `ping_filtered`.
    (1.69.334, found on the live panel the same evening: that foreign server answers NOTHING an Iran server starts - no handshake either - and its tunnel works because the FOREIGN server dials in) The Iran servers that got
    neither are then looked at from the other side: the foreign server pings them (the `loss_many` script, 20 pings each, read-only). One that answers is ranked by that delay and loss and its row says `reverse_only`:
    a tunnel type the foreign server dials can be built there. Only a server that is reached from neither side is "cannot reach".
    (1.69.342) An Iran server that carries an enabled tunnel of ANOTHER foreign server of the same location (`place`) says `twin` (that tunnel's name) and is ranked after the good servers without one (`rank_key`).
    (1.69.434) An Iran server whose own line abroad is in trouble (`lame`: cut from abroad, its internet cut, or "bad" for three looks) gets no score and is not asked anything: no move, no far standby and no
    new tunnel lands on it; its row says why (`lame`)."""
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
        fnode = Node(f.host, f.ssh_user, f.ssh_port)
        f_on = bool(f.enabled) and f.online is not False          # (a foreign server that is off is not asked anything)
        iran = [(s.id, s.name, Node(s.host, s.ssh_user, s.ssh_port), dict(s.facts or {}), dict((s.extra or {}).get("gre") or {})) for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True), Server.online.is_(True))) if walls.compatible(s.id, foreign_id)]
        load = {}
        prev = {}              # iran server id -> the worst state of ITS tunnel to this foreign server ("down" beats "degraded")
        lame_of = {s.id: why for s in db.scalars(select(Server).where(Server.role == "iran")) if (why := lame(s.last_error, (s.extra or {}).get("net"), time.time()))}          # (1.69.434) Iran server id -> why it is no home for a tunnel now
        gre_down = set()       # Iran servers with a tunnel that is down on its GRE link right now: newer than the last GRE check
        twin: dict[int, str] = {}          # (1.69.342) Iran server id -> its tunnel to ANOTHER foreign server of this location
        places = {s.id: place(s.name) for s in db.scalars(select(Server).where(Server.role == "foreign"))} if APART else {}

        for t in db.scalars(select(Tunnel)):
            if t.enabled and t.foreign_server_id != foreign_id and places.get(t.foreign_server_id, "") == places.get(foreign_id, "-"):
                twin.setdefault(t.iran_server_id, t.name)

            load[t.iran_server_id] = load.get(t.iran_server_id, 0) + 1

            if t.enabled:          # (the tunnels that carry users; a standby is a switched-off row)
                load[("carries", t.iran_server_id)] = load.get(("carries", t.iran_server_id), 0) + 1
            load.setdefault(("ports", t.iran_server_id), set()).update(int(x) for x in (t.forwarded_ports or []) if str(x).isdigit())

            if t.enabled and t.state == "down" and "gre" in (t.last_error or "").lower():
                gre_down.add(t.iran_server_id)

            if t.enabled and t.foreign_server_id == foreign_id and t.state in ("down", "degraded") and prev.get(t.iran_server_id) != "down":
                prev[t.iran_server_id] = t.state

    def rate(row: dict, sid: int, facts: dict, busy: set, avg, loss: int, how: str = "") -> dict:
        """The scores of an Iran server that reaches the foreign server (or is reached by it) with this delay and loss."""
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
                   reason=f"{avg} ms, {loss}% loss" + how + f", {load.get(sid, 0)} tunnels, cpu {facts.get('cpu')}%" + (" · GRE not OK: last choice" if row.get("gre_bad") else "") + (f" · its tunnel to {fname} is {prev[sid]}" if sid in prev else "") + (f" · carries {twin[sid]}, a tunnel of another server of this location: taken only when no other good server is left" if sid in twin else "") + note)
        return row

    def one(item):
        sid, name, node, facts, gre = item
        gre_bad = (bool(gre.get("links")) and not gre.get("ok")) or sid in gre_down       # the last GRE check failed, or a live tunnel of it is cut on the GRE link
        row = {"id": sid, "name": name, "tunnels": load.get(sid, 0), "carried": load.get(("carries", sid), 0), "cpu": facts.get("cpu"), "ram": facts.get("ram"), "load1": facts.get("load1"), "cores": facts.get("cores") or 1,
               "gre_bad": gre_bad, "prev_cut": sid in prev}

        if sid in twin:
            row["twin"] = twin[sid]

        if sid in lame_of:          # (1.69.434: its own line abroad is in trouble - nothing lands on it, and it is not asked to ping anybody)
            row.update(score=0, lame=lame_of[sid], reason=lame_of[sid] + " - no home for a tunnel now")
            return row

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
                row["_ask_foreign"] = f_on          # (1.69.334: nothing that starts here is answered - the foreign server is asked whether IT reaches this server)
                return row

            avg, loss = tcp
            row["ping_filtered"] = True
        else:
            loss = round((tx - rx) * 100.0 / max(tx, 1))

        return rate(row, sid, facts, busy, avg, loss, f" over TCP port {fport} (ping gets no answer on this path)" if row.get("ping_filtered") else "")

    with ThreadPoolExecutor(8) as ex:
        rows = list(ex.map(one, iran))

    ask = [(row, item) for row, item in zip(rows, iran) if row.pop("_ask_foreign", False)]

    for i in range(0, len(ask), 12):          # (1.69.334; the `loss_many` script takes twelve hosts at a time)
        part = ask[i:i + 12]

        try:
            back = parse_seen_from(run_script(fnode, "loss_many", {"HOSTS": " ".join(item[2].host for _, item in part)}, timeout=60))
        except Exception:
            log.info("auto_iran: %s could not be asked which Iran servers it reaches", fname, exc_info=True)
            break

        for row, item in part:
            got = back.get(item[2].host)

            if got is not None:
                row["reverse_only"] = True
                rate(row, item[0], item[3], wanted & load.get(("ports", item[0]), set()), got[0], got[1], REVERSE_HOW)

    return sorted(rows, key=rank_key)
