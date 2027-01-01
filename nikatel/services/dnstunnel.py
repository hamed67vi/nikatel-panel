"""DNS-tunnel servers (1.69.440). The owner, 2027-01-01: "tag it among my servers ... and if they run into trouble, mark it so that I know the server has a problem".

A server is one when a PasarGuard node on it runs a core with an `xdns` finalmask inbound (an emergency config that works over DNS alone). Nothing is typed in: the core says so, and a server that
takes the node over (Replace server) is tagged by itself. Every few minutes three things are asked: is the node connected, does a public resolver abroad get an answer through the delegation of the
zone, and does a resolver the phones use get one from inside Iran. Two looks in a row must agree before the card changes to a fault. Read-only: nothing on any server is changed here."""
from __future__ import annotations

import random
import socket
import struct
import time

from sqlalchemy import select

from ..db import session
from ..log import get_logger
from ..models import Panel, Server
from ..ssh import Node, SSHError, run_script
from . import panels, pg_nodes, telegram
from .events import emit

log = get_logger("dnstunnel")

EVERY = 300
NEED_LOOKS = 2                          # looks in a row that must fail before a fault is shown
ABROAD = ("8.8.8.8", "1.1.1.1")
IRAN_ASKED = 2                          # Iran servers that are asked per look


def zones_of(config: dict) -> list[str]:
    """Pure: the domains the xdns inbounds of a core answer for (empty: the core carries no DNS tunnel)."""
    out: list[str] = []

    for ib in (config or {}).get("inbounds") or []:
        mask = ((ib or {}).get("streamSettings") or {}).get("finalmask") or {}

        for m in mask.get("udp") or []:
            if (m or {}).get("type") != "xdns":
                continue

            s = m.get("settings") or {}

            for d in [*(s.get("domains") or []), *([s["domain"]] if s.get("domain") else [])]:
                names = d.get("names") or [d.get("name")] if isinstance(d, dict) else [d]
                out += [str(n).strip(". ").lower() for n in names if n]

    return list(dict.fromkeys(out))


def resolvers_of(hosts: list[dict], tags: set[str]) -> list[str]:
    """Pure: the resolvers the configs of these inbounds give the phones, as `address[:port]`."""
    out: list[str] = []

    for h in hosts:
        if h.get("inbound_tag") not in tags:
            continue

        for m in ((h.get("final_mask_settings") or {}).get("udp") or []):
            for r in ((m or {}).get("settings") or {}).get("resolvers") or []:
                for a in (r or {}).get("addrs") or []:
                    at = str(a).split("://")[-1]

                    if all(c in "0123456789.:" for c in at):
                        out.append(at.removesuffix(":53"))

    return list(dict.fromkeys(out))


def question(name: str, ident: int) -> bytes:
    """Pure: a DNS TXT question."""
    labels = b"".join(bytes([len(p)]) + p.encode() for p in name.split("."))
    return struct.pack(">HHHHHH", ident, 0x0100, 1, 0, 0, 0) + labels + b"\0" + struct.pack(">HH", 16, 1)


def answered(reply: bytes, ident: int) -> bool:
    """Pure: did the tunnel's own server answer? It says NOERROR with no authority section; a zone that is not delegated to it is answered by the parent (with its SOA) or with a failure."""
    return len(reply) >= 12 and reply[:2] == struct.pack(">H", ident) and reply[3] & 15 == 0 and reply[8:10] == b"\0\0"


def ask_abroad(zone: str, resolvers: tuple[str, ...] = ABROAD) -> bool:
    """A random name of the zone, through a public resolver from this host. (Tests replace this.)"""
    for res in (*resolvers, *resolvers):
        ident = random.randrange(65536)

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(5)

            try:
                s.sendto(question(f"p{random.randrange(10 ** 10):010d}.{zone}", ident), (res, 53))

                if answered(s.recv(2048), ident):
                    return True
            except OSError:
                continue

    return False


def ask_iran(zone: str, resolvers: list[str]) -> bool | None:
    """The same from inside Iran, through the resolvers the phones are given: True = one of them answers somewhere, False = none anywhere, None = no Iran server could be asked."""
    with session() as db:
        rows = [(s.host, s.ssh_user, s.ssh_port) for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True), Server.online.is_(True)))]

    random.shuffle(rows)
    asked = 0

    for host, user, port in rows:
        if asked >= IRAN_ASKED:
            break

        try:
            out = run_script(Node(host, user, port), "dnstun_ask", {"ZONE": zone, "RES": " ".join(resolvers[:4])}, timeout=90)
        except (SSHError, ValueError) as e:
            log.info("dnstunnel: an Iran server could not be asked: %s", str(e)[:120])
            continue

        lines = [x.split() for x in out.splitlines() if x.startswith("DNSASK ")]

        if any(x[-1] == "ok" for x in lines):
            return True

        if any(x[-1] == "fail" for x in lines):
            asked += 1

    return False if asked else None


def is_dns_core(c: dict, core_id: int | None) -> bool:
    if not core_id:
        return False

    r = panels.call(c, "GET", f"/api/core/{int(core_id)}")
    return bool(zones_of((r or {}).get("config") or {})) if isinstance(r, dict) else False


def found() -> tuple[dict[int, dict], bool]:
    """({server id: {node, status, zones, resolvers}} of every server that carries a DNS tunnel, did every panel answer)."""
    with session() as db:
        ids = [p.id for p in db.scalars(select(Panel).where(Panel.type == "pasarguard"))]

    out: dict[int, dict] = {}
    whole = True

    for pid in ids:
        try:
            c = panels.cred_for(pid)
            rows = [pg_nodes.public_node(n) for n in pg_nodes._nodes_raw(c)]
            cores: dict[int, dict] = {}

            for cid in {r["core_config_id"] for r in rows if r["core_config_id"]}:
                core = panels.call(c, "GET", f"/api/core/{cid}")
                config = (core or {}).get("config") or {}
                zones = zones_of(config)

                if zones:
                    cores[cid] = {"zones": zones, "tags": {str(i.get("tag")) for i in config.get("inbounds") or []}}

            mine = [r for r in rows if r["core_config_id"] in cores and r["status"] != "disabled"]

            if not mine:
                continue

            listed = panels.call(c, "GET", "/api/hosts")
            hosts = listed.get("hosts", []) if isinstance(listed, dict) else listed or []
            servers = pg_nodes._servers()
            names = pg_nodes.names_to_resolve(mine, servers)
            pairs, _free = pg_nodes.match_servers(mine, servers, pg_nodes.resolve_names(names) if names else {})

            for row, pair in zip(mine, pairs):
                if pair["server"] is not None:
                    core = cores[row["core_config_id"]]
                    out[pair["server"]["id"]] = {"node": row["name"], "status": row["status"], "zones": core["zones"], "resolvers": resolvers_of(hosts, core["tags"]) or list(ABROAD)}
        except (RuntimeError, ValueError, KeyError) as e:
            whole = False
            log.info("dnstunnel: a panel could not be read: %s", str(e)[:160])

    return out, whole


def verdict(info: dict) -> tuple[str, str]:
    """(level, why): ok | down | blocked."""
    if info["status"] != "connected":
        return "down", f"its node {info['node']} is {info['status'] or 'not answering'}"

    for zone in info["zones"]:
        if not ask_abroad(zone):
            return "down", f"{zone} gets no answer through public resolvers"

    for zone in info["zones"]:
        if ask_iran(zone, info["resolvers"]) is False:
            return "blocked", f"{zone} gets no answer from inside Iran through the resolvers of its configs"

    return "ok", ""


def step(old: dict, level: str, why: str, now: int) -> dict:
    """Pure: the next state of a card. A fault is shown only after NEED_LOOKS failed looks in a row; one good look clears it."""
    shown = old.get("level") or "ok"
    fails = 0 if level == "ok" else int(old.get("fails") or 0) + 1
    new = level if level == "ok" or fails >= NEED_LOOKS else shown
    return {"level": new, "why": why if new != "ok" else "", "fails": fails, "at": now, "since": int(old.get("since") or now) if new == shown else now}


def run() -> None:
    nodes, whole = found()
    now = int(time.time())
    looks = {sid: verdict(info) for sid, info in nodes.items()}
    told: list[tuple[str, str]] = []

    with session() as db:
        for s in db.scalars(select(Server).where(Server.role == "foreign")):
            x = dict(s.extra or {})
            old = x.get("dnstun") or {}

            if s.id in nodes:
                row = step(old, *looks[s.id], now)
                x["dnstun"] = {"zones": nodes[s.id]["zones"], "node": nodes[s.id]["node"], **row}

                if row["level"] != (old.get("level") or "ok"):
                    if row["level"] == "ok":
                        emit(db, "ok", "servers", f"The DNS tunnel of {s.name} answers again.", s.name)
                    else:
                        emit(db, "bad", "servers", f"The DNS tunnel of {s.name} has a problem: {row['why']}.", s.name)
                        told.append((s.name, row["level"]))
            elif old and whole:
                x.pop("dnstun", None)
            else:
                continue

            s.extra = x

    for name, level in told:
        line = "از داخل ایران جواب نمی‌دهد" if level == "blocked" else "جواب نمی‌دهد"
        telegram.notice(f"The DNS tunnel of {name} has a problem (see its card).", need=f"⚠️ {name}: تونل DNS اضطراری {line}")
