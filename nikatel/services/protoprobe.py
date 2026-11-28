"""The IP protocol probe (1.69.312): does a pair of servers carry IP protocol 51 (AH) and 89 (OSPF) RIGHT NOW?

The owner (2026-11-29) looked at another tunnel product that carries its tunnels as raw IP protocols and asked for the ones the panel does not have: AH (protocol 51) and OSPF (protocol 89). A tunnel of such a kind is only
worth building between two servers when the route lets those packets through, and that is cheap to ask: no tunnel, no link, no engine. Both servers listen on a raw socket for the protocol, each sends the other ten
different packets (three bursts, so that a server whose command arrives a few seconds late still hears one) and says how many different ones it heard.

  * only the protocols in PROTOS are asked, and the script refuses every other number: a raw socket on GRE (47), IPIP (4) or ESP (50) would copy every packet of a live tunnel of the pair to the probe;
  * "does not pass" means that fewer than GOOD of the ten arrived: the route drops the protocol, or a firewall of a server does (the probe puts a tagged rule for exactly this peer and protocol into the firewall of the
    server for the run; it cannot lift a provider's filter and cannot tell the two apart). "Unknown" is a server that could not run it (no python3, no raw socket, nothing could be sent);
  * nothing stays on a server: the rule goes in the script's own trap, and `proto_probe_clean` runs after it on both servers in any case;
  * the answers are kept in the setting `protoprobe` (`GET /api/doctor/knowledge/protos`). The Doctor does not read them: this is knowledge for the owner, for the day a tunnel of such a protocol is built.
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server
from ..ssh import Node, SSHError, run_action
from . import builder, linkprobe
from . import settings as st

log = get_logger("protoprobe")
PROTOS = {51: "AH (IP protocol 51)", 89: "OSPF (IP protocol 89)"}
DISTINCT = 10                  # the different packets each server sends (three bursts of them): a server counts how many different ones it heard
GOOD = 6                       # of the ten: a protocol that arrives this many both ways passes (a lossy route still carries a tunnel)
_LOCK = threading.Lock()


def verdict(got_iran: int, got_foreign: int) -> bool:
    """Pure: does the protocol pass - both ends heard GOOD of the ten different packets."""
    return got_iran >= GOOD and got_foreign >= GOOD


def parse(out: str) -> tuple[dict | None, str]:
    """Pure: ({"sent", "failed", "got"}, "") from the answer of the `proto_probe` script, or (None, why it could not run)."""
    text = str(out)
    m = re.search(r"PROTO_PROBE (\d+) sent=(\d+) failed=(\d+) got=(\d+)", text)

    if m:
        return {"sent": int(m.group(2)), "failed": int(m.group(3)), "got": int(m.group(4))}, ""

    if "NOPYTHON" in text:
        return None, "python3 is missing on a server"

    m = re.search(r"NOSOCKET (.{0,80})", text)

    if m:
        return None, "a server refused the raw socket: " + m.group(1).strip()

    return None, "the probe script gave no answer: " + text.strip()[-100:]


def _probe_one(proto: int, tag: str, nodes: tuple[Node, Node], hosts: tuple[str, str]) -> dict:
    """One protocol: the script on both servers at the same time, then always the clean-up on both."""
    iran, foreign = nodes
    ihost, fhost = hosts
    res: dict = {"ok": False, "iran_got": None, "foreign_got": None, "error": "", "secs": 0.0}
    t0 = time.time()

    try:
        oi, of = builder._both(lambda: run_action(iran, "proto_probe", {"PEER": fhost, "PROTO": str(proto), "TAG": tag}, timeout=60), lambda: run_action(foreign, "proto_probe", {"PEER": ihost, "PROTO": str(proto), "TAG": tag}, timeout=60))
        (pi, wi), (pf, wf) = parse(oi), parse(of)

        if pi is None or pf is None:
            res["ok"], res["error"] = None, (wi or wf)[:200]
        elif pi["failed"] >= pi["sent"] or pf["failed"] >= pf["sent"]:
            res["ok"], res["error"] = None, f"a server could not send a single packet of IP protocol {proto} (its firewall or kernel refuses it)"
        else:
            res.update(ok=verdict(pi["got"], pf["got"]), iran_got=pi["got"], foreign_got=pf["got"])

            if not res["ok"]:
                res["error"] = f"of {DISTINCT} different packets of IP protocol {proto}, {pi['got']} reached the Iran end and {pf['got']} the foreign end: the route (or a firewall of a server) drops this protocol"
    except (SSHError, ValueError, RuntimeError) as e:
        res["ok"], res["error"] = None, str(e)[:200]
    finally:
        for node in nodes:
            try:
                run_action(node, "proto_probe_clean", {"TAG": tag}, timeout=40)
            except (SSHError, ValueError):
                log.warning("protocol probe: could not clean up %s on %s", tag, node.host)

        res["secs"] = round(time.time() - t0, 1)

    return res


def probe(iran_id: int, foreign_id: int, protos: list[int] | None = None, record: bool = True) -> dict[int, dict]:
    """The answer of every protocol asked: {51: {"ok": True | False | None, "iran_got", "foreign_got", "error", "secs"}, ...} (None: unknown - a server could not run it). Refused while the panel is read-only;
    one probe of a pair at a time (it shares the lock of the link probe)."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only; set NIKATEL_READ_ONLY=false on the panel server")

    want = list(protos) if protos else list(PROTOS)

    for p in want:
        if p not in PROTOS:
            raise ValueError(f"IP protocol {p} is not asked here (only {', '.join(str(k) for k in PROTOS)}: the others carry the panel's own tunnels)")

    with session() as db:
        i, f = db.get(Server, iran_id), db.get(Server, foreign_id)

        if i is None or f is None or i.role != "iran" or f.role != "foreign":
            raise ValueError("pick an Iran server and a foreign server")

        if not (i.enabled and f.enabled) or i.online is False or f.online is False:
            raise ValueError("both servers must be on")

        nodes = (Node(i.host, i.ssh_user, i.ssh_port), Node(f.host, f.ssh_user, f.ssh_port))
        hosts = (i.host, f.host)

    tags = {p: secrets.token_hex(4) for p in want}

    with linkprobe.lock_for(iran_id, foreign_id), ThreadPoolExecutor(len(want)) as ex:
        futures = {p: ex.submit(_probe_one, p, tags[p], nodes, hosts) for p in want}
        out = {p: fu.result() for p, fu in futures.items()}

    if record:
        now = int(time.time())

        for p, r in out.items():
            if r.get("ok") is not None:
                _keep(iran_id, foreign_id, p, r, now)

    return out


def _keep(iran_id: int, foreign_id: int, proto: int, r: dict, now: int) -> None:
    """Keep one answer under the pair: {"51": {"ok", "at", "iran_got", "foreign_got", "error"}}. Unknown answers (None) are not kept: the last real one stays."""
    key = f"{iran_id}:{foreign_id}"

    with _LOCK:
        pairs = dict(st.get("protoprobe").get("pairs") or {})
        answers = dict(pairs.get(key) or {})
        answers[str(int(proto))] = {"ok": bool(r.get("ok")), "at": now, "iran_got": r.get("iran_got"), "foreign_got": r.get("foreign_got"), "error": "" if r.get("ok") else str(r.get("error") or "")[:200]}
        pairs[key] = answers
        st.put("protoprobe", {"pairs": pairs})


def state() -> dict[str, dict]:
    """What the probe found, by pair: {"<Iran name> -> <foreign name>": {"51": {...}, "89": {...}}} - only for pairs whose two servers still exist."""
    with session() as db:
        names = {s.id: s.name for s in db.scalars(select(Server))}

    out: dict[str, dict] = {}

    for key, answers in (st.peek("protoprobe").get("pairs") or {}).items():
        i, _, f = str(key).partition(":")

        if i.isdigit() and f.isdigit() and int(i) in names and int(f) in names:
            out[f"{names[int(i)]} -> {names[int(f)]}"] = {p: dict(a) for p, a in (answers or {}).items()}

    return out


def summary(res: dict[int, dict]) -> str:
    """Pure: one sentence - what passes, what does not, what is not known."""
    ok = [PROTOS[p] for p, r in res.items() if r.get("ok")]
    no = [PROTOS[p] for p, r in res.items() if r.get("ok") is False]
    unknown = [PROTOS[p] for p, r in res.items() if r.get("ok") is None]
    return "passes: " + (", ".join(ok) or "nothing") + "; does not pass: " + (", ".join(no) or "nothing") + ("; not known: " + ", ".join(unknown) if unknown else "")
