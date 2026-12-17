"""Large packets from abroad (1.69.360). On 2026-12-17 the configs through two Iran servers loaded nothing outside Iran: the way to them dropped every packet above 1476 bytes and sent no word of it back, while the servers
asked for 1500. A connection and a small TLS handshake went through, the first real data did not. The probe of the panel stands inside Iran, where all was well, so nothing was said. The same look found two more servers
that lose only the full 1500. (The owner: "add it".)

The panel itself stands abroad, so it asks every Iran server what a user abroad would find out:
  small    a few hundred bytes on the server's SSH port, after an SSH greeting: are they taken? (no: the line or the port has another trouble, and nothing is said)
  big      TRIES new connections, each writes enough to fill whole packets of the size the two ends agreed on (the server's own answer to "how large may a packet be"): is every byte taken within WAIT seconds? A lost
           packet is not sent again in smaller pieces that soon, so it shows as not taken.
  lost     not one of the big ones was taken while the small one was. Then smaller sizes are tried (SIZES), to say what still passes.
Nothing is written to the server and nothing is changed on it: the panel tells (once when it starts, once when it ends), shows a small tag next to the server's name, and leaves the cure to the owner.

Settings `bigpacket`: `on` (the owner's switch) and what was seen per server. The pure parts (`judge`, `decide`, `words`) carry the decisions."""
from __future__ import annotations

import os
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server, Tunnel
from . import settings as st
from .events import emit

log = get_logger("bigpacket")
JOB_EVERY = 600                  # the job looks at the clock this often ...
EVERY = 6 * 3600                 # ... and at a server this often while its answer is clear
CONFIRM = 2                      # looks in a row that say "lost" before it is believed
CONFIRM_AFTER = 600              # the second of them comes this long after the first
UNSURE_AFTER = 1800              # no clear answer: asked again after this long
TRIES = 3                        # big writes per look
WAIT = 2.5                       # seconds: a packet that fits is acknowledged within a round trip or two; the kernel sends a lost one in smaller pieces only after about 4 s
CONNECT = 8
SIZES = (1492, 1476, 1400)       # tried, the largest first, to say what still passes
OVERHEAD = 52                    # IPv4 header 20 + TCP header 20 + the timestamp option 12
GREETING = b"SSH-2.0-nikatel-look\r\n"          # (a filter on the way may drop anything else on this port)
SMALL = 400
THREADS = 4
_LOCK = threading.Lock()


# ------------------------------------------------------------------ pure helpers (tested)
def judge(taken: list) -> str:
    """Pure: what some writes of one size said (True taken, False not taken, None no connection). "ok": most were taken; "lost": not one was; "?": anything else."""
    if sum(1 for t in taken if t is True) * 2 > len(taken):
        return "ok"

    if taken and all(t is False for t in taken):
        return "lost"

    return "?"


def decide(before: dict, says: str, now: int) -> dict:
    """Pure: the state of one server after a look. -> {"says", "bad" (looks in a row that said lost), "told" (when the owner was told, 0 = not), "next" (when to look again), "event": "lost" | "back" | ""}.
    A look that says nothing ("?") keeps what was known."""
    bad, told = int(before.get("bad") or 0), int(before.get("told") or 0)

    if says == "lost":
        bad += 1
        tell = bad >= CONFIRM and not told
        return {"says": says, "bad": bad, "told": now if tell else told, "next": now + (CONFIRM_AFTER if bad < CONFIRM else EVERY), "event": "lost" if tell else ""}

    if says == "ok":
        return {"says": says, "bad": 0, "told": 0, "next": now + EVERY, "event": "back" if told else ""}

    return {"says": before.get("says") or "?", "bad": bad, "told": told, "next": now + UNSURE_AFTER, "event": ""}


def words(name: str, size: int, passes: int, configs: list[str]) -> str:
    """Pure: what the owner is told about a server that loses the large packets."""
    still = f", packets of {passes} bytes still arrive" if passes else ""
    there = f"Configs on it: {', '.join(configs)}." if configs else "No config rides it now."
    return (f"{name}: large packets from abroad are lost on the way to this Iran server (packets of {size} bytes do not arrive{still}). Its configs can fail for users outside Iran while they work inside it, so the "
            f"config tests stay green. {there} The cure is to keep the TCP segments of that server small (MSS 1436). Nothing was changed.")


# ------------------------------------------------------------------ the wire
def taken(sock) -> int:
    """The bytes of this connection the other end has acknowledged (Linux TCP_INFO, tcpi_bytes_acked)."""
    return struct.unpack_from("Q", sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 192), 120)[0]


def push(host: str, port: int, small: bool = False, packet: int = 0) -> tuple[bool | None, int]:
    """One new connection: write, and did the other end take every byte within WAIT? `packet`: keep the packets this small (0 = as large as the two ends agree).
    -> (True / False / None = no connection, the size in bytes of a full packet of this connection)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if packet:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, packet - 40)

            s.settimeout(CONNECT)
            s.connect((host, port))
            seg = s.getsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG)
            n = SMALL if small else 3 * min(seg, 1460)
            s.sendall(GREETING + os.urandom(n - len(GREETING)))
            end = time.monotonic() + WAIT

            while True:
                if taken(s) >= n:
                    return True, seg + OVERHEAD

                if time.monotonic() >= end:
                    return False, seg + OVERHEAD

                time.sleep(0.05)
    except OSError:
        return None, 0


def look_at(host: str, port: int) -> dict:
    """The look at one server -> {"says": "ok" | "lost" | "?", "size": a full packet in bytes, "passes": the largest of SIZES that still arrives (0 = none found, or nothing is lost)}."""
    res = {"says": "?", "size": 0, "passes": 0}

    if push(host, port, small=True)[0] is not True:
        return res

    got = [push(host, port) for _ in range(TRIES)]
    res.update(says=judge([g[0] for g in got]), size=max(g[1] for g in got))

    if res["says"] == "lost":
        for size in SIZES:
            if size < res["size"] and judge([push(host, port, packet=size)[0] for _ in range(TRIES)]) == "ok":
                res["passes"] = size
                break

    return res


# ------------------------------------------------------------------ the pieces
def targets() -> list[dict]:
    """The Iran servers that are looked at (the enabled ones), each with the configs that ride its tunnels."""
    from . import userq

    with session() as db:
        cfgs, placed = userq._placement(db)
        iran = {t.id: t.iran_server_id for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True)))}
        names: dict[int, list[str]] = {}

        for c in cfgs:
            p = placed.get(c.name)

            if p and p["tunnel"] in iran:
                names.setdefault(iran[p["tunnel"]], []).append(c.name)

        return [{"id": s.id, "name": s.name, "host": s.host, "port": s.ssh_port or 22, "configs": sorted(names.get(s.id, []))}
                for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True)).order_by(Server.id))]


def _tag(server_id: int, entry: dict, now: int) -> None:
    """The small tag next to the server's name while it loses large packets (another tag of the server stays)."""
    with session() as db:
        s = db.get(Server, server_id)

        if s is None:
            return

        extra = dict(s.extra or {})
        have = (extra.get("health") or {}).get("code")

        if entry.get("told") and have in (None, "bigpacket"):
            still = f", {entry['passes']} bytes arrive" if entry.get("passes") else ""
            extra["health"] = {"code": "bigpacket", "short": "large packets lost", "since": int(entry["told"]), "at": now,
                               "text": f"packets of {entry.get('size')} bytes from abroad do not arrive{still}: its configs can fail outside Iran"}
        elif not entry.get("told") and have == "bigpacket":
            extra.pop("health")
        else:
            return

        s.extra = extra


def _tell(level: str, told: list[tuple[str, str]]) -> None:
    """One event per server, and ONE message to the owner for all of them."""
    from . import failover

    if not told:
        return

    with session() as db:
        for name, text in told:
            emit(db, level, "servers", text, name)

    failover._notice("\n\n".join(("✅ " if level == "ok" else "⚠️ ") + text for _, text in told))


def look(now: int | None = None, server_id: int | None = None) -> dict:
    """Look at the servers that are due (`server_id`: at that one, due or not), with what follows from it. Returns the state (`state`). ValueError when the named server is not an enabled Iran server."""
    now = int(now or time.time())
    seen = dict(st.get("bigpacket").get("servers") or {})
    every = targets()

    if server_id is None:
        due = [t for t in every if now >= int((seen.get(str(t["id"])) or {}).get("next") or 0)]
    else:
        due = [t for t in every if t["id"] == server_id]

        if not due:
            raise ValueError("choose an enabled Iran server of the panel")

    if not due:
        return state()

    with ThreadPoolExecutor(THREADS) as pool:
        got = list(pool.map(lambda t: look_at(t["host"], t["port"]), due))

    lost, back = [], []

    for t, res in zip(due, got):
        before = seen.get(str(t["id"])) or {}
        step = decide(before, res["says"], now)
        entry = {k: step[k] for k in ("says", "bad", "told", "next")}
        entry.update(at=now, size=res["size"] or int(before.get("size") or 0),
                     passes={"lost": res["passes"], "ok": 0}.get(res["says"], int(before.get("passes") or 0)))
        seen[str(t["id"])] = entry

        if step["event"] == "lost":
            lost.append((t["name"], words(t["name"], entry["size"], entry["passes"], t["configs"])))
        elif step["event"] == "back":
            back.append((t["name"], f"{t['name']}: large packets from abroad arrive again."))

        _tag(t["id"], entry, now)

    ids = {str(t["id"]) for t in every}
    st.put("bigpacket", {"servers": {k: v for k, v in seen.items() if k in ids}})          # (a server that is gone or switched off is forgotten)
    _tell("warn", lost)
    _tell("ok", back)
    return state()


def state() -> dict:
    """What the API shows: the switch, and every Iran server with what the last look at it said."""
    d = st.get("bigpacket")
    seen = d.get("servers") or {}
    rows = []

    for t in targets():
        e = seen.get(str(t["id"])) or {}
        rows.append({"id": t["id"], "name": t["name"], "says": e.get("says") or "", "size": int(e.get("size") or 0), "passes": int(e.get("passes") or 0), "confirmed": bool(e.get("told")),
                     "at": int(e.get("at") or 0), "next": int(e.get("next") or 0), "configs": t["configs"]})

    return {"on": bool(d.get("on", True)), "servers": rows}


def configure(on: bool | None = None) -> dict:
    """The owner's switch."""
    if on is not None:
        st.put("bigpacket", {"on": bool(on)})

    return state()


def run(now: int | None = None) -> None:
    """Job: look at the servers that are due."""
    if not st.get("bigpacket").get("on", True) or get_settings().read_only or jobs.stopping():
        return

    if not _LOCK.acquire(blocking=False):
        return

    try:
        look(now)
    finally:
        _LOCK.release()
