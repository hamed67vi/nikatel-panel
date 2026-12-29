"""The speed cap of a crowded Iran server (1.69.352; the owner, 2026-12-08, the night after seven of the ten Iran servers lost their line abroad: "suppose all the servers went off and only two are left - I want
them not to run out of resources when the users pile on them; limit the speeds if it takes that").

An Iran server whose CPU is full serves EVERYBODY badly: every packet waits, the pings climb, the tunnels fall. A few heavy downloads take most of that CPU. So while the CPU of a server stays high, the Doctor holds
every single CONNECTION of a user on it to a number of megabits (12 at first, then 8, 5, 3, 2 while the CPU stays high), and lets go step by step once the server has been calm for ten minutes. Chat, the web and a
video in normal quality stay under the first steps; a download or a speed test feels them. Nobody is cut: a packet over the rate is dropped and the connection slows down by itself, as on any busy line.

How: one chain of its own (NKCAP) in the mangle table of the Iran server, jumped to from POSTROUTING - the packets that leave the server from a users' port, whether a program on the server answered or the kernel
forwarded them. A rule is `-m hashlimit --hashlimit-above <rate> --hashlimit-mode dstip,dstport -j DROP`: one bucket for every address AND port of a user, that is one connection. NOT one bucket per address: the
mobile operators put hundreds of customers behind one address, and a cap per address would crush all of them together. Only the download side is held (that is where the volume is). The chain is replaced in one
iptables-restore transaction. No boot unit: after a reboot the rules are gone = no cap (the safe state) and the next look puts them again if the server is still crowded.

The decision is `step`, pure: the CPU of the samples the panel already keeps of every server (one every two minutes) - HIGH_N samples in a row at `high` or more go one step down, LOW_N in a row at `low` or less go
one step back; between the two nothing moves. A sample of a server that moves less than MIN_MBPS counts as calm (`felt`): its CPU is not full because of its users. Every change is an event and a Telegram message to the owner.

SWITCHED OFF until the owner says otherwise (his word, 2026-12-08, an hour after he asked for it: "the limits only and only when I say - limit nothing for now"). While it is off nothing is put on any
server; the same samples are only COUNTED (`_watch`), so that he is told once when a server is full and can say the word. `PUT /api/speedcap` {"on": true} switches it on, {"on": false} takes every cap off
within a minute."""
from __future__ import annotations

import re
import time
from itertools import pairwise

from sqlalchemy import select

from .. import jobs
from ..db import session
from ..log import get_logger
from ..models import Server, ServerSample, Tunnel
from ..ssh import Node, SSHError, run_action, run_script
from . import needfa, telegram
from . import settings as st
from .events import emit

log = get_logger("speedcap")

EVERY = 60                    # the job
HIGH = 85                     # the CPU (percent) at which a server counts as full ...
LOW = 60                      # ... and at which it counts as calm; between the two nothing moves
HIGH_N = 2                    # samples in a row at `high` or more before the cap goes one step down (the samples are two minutes apart: one busy moment is not a crowd)
LOW_N = 5                     # samples in a row at `low` or less before it goes one step back (ten minutes: a cap that is lifted too early brings the load straight back)
LEVELS = (12, 8, 5, 3, 2)     # megabits per second for ONE connection of a user, step by step
MIN_MBPS = 50.0               # a server that moves less than this (in and out together) is not full BECAUSE OF ITS USERS, whatever its CPU says (a job of its own, a test): a cap would slow them down and give the server nothing
FRESH = 600                   # a sample older than this is not a sample (a server that was not read says nothing about now)
PORT_MAX = 32767              # a users' port above this is left out: up there the kernel takes the source ports of the server's OWN outgoing connections (the carrier of a tunnel must never meet the cap)
GROUP = 15                    # ports in one rule (the limit of `multiport`)
GROUPS_MAX = 40               # rules in the chain at the most
KB_PER_MBIT = 122             # hashlimit counts in units of 1024 bytes a second: one megabit is 122 of them
BURST_SECONDS = 2             # what a connection may take at once before the rate holds it (a page opens at full speed, a long download does not)
RECHECK = 600                 # a cap that stands is read again this often (a reboot takes the rules away; a tunnel that came or went changes the ports)
BACKOFF = 300                 # a server whose rules could not be put is left alone this long
_MEM: dict[str, dict] = {}    # the counters of the servers that have no cap (in memory: after a restart of the panel a server simply has to be full for HIGH_N samples again)
_RE_ON = re.compile(r"SPEEDCAP_ON (\d+) (\d+)")
_RE_OFF = re.compile(r"SPEEDCAP_OFF (\d+) (\d+)")
_RE_LOOK = re.compile(r"SPEEDCAP (\d+) (\d+) (\d+) (\d+)")


# ------------------------------------------------------------------ pure
def conf(v: dict | None) -> dict:
    """Pure: the settings as numbers that can be used - what is missing or makes no sense falls back to the standard."""
    v = v or {}

    try:
        high, low = int(v.get("high") or HIGH), int(v.get("low") or LOW)
    except (TypeError, ValueError):
        high, low = HIGH, LOW

    if not 30 <= low < high <= 99:
        high, low = HIGH, LOW

    try:
        levels = [int(x) for x in (v.get("levels") or LEVELS)]
    except (TypeError, ValueError):
        levels = list(LEVELS)

    if not levels or len(levels) > 8 or any(not 1 <= x <= 1000 for x in levels) or any(b >= a for a, b in pairwise(levels)):
        levels = list(LEVELS)

    return {"on": bool(v.get("on", False)), "high": high, "low": low, "levels": levels}


def step(s: dict | None, cpu: float, c: dict) -> tuple[dict, str]:
    """Pure: one sample of a server's CPU and what it does to the server's cap. `s`: {"level": 0 = no cap, 1.. = the step of `levels`, "hot": samples in a row at `high` or more, "calm": samples in a row at `low` or
    less}. Returns (the new state, "tighter" | "looser" | "")."""
    s = dict(s or {})
    level, hot, calm = int(s.get("level") or 0), int(s.get("hot") or 0), int(s.get("calm") or 0)
    level = max(0, min(level, len(c["levels"])))
    what = ""

    if cpu >= c["high"]:
        hot, calm = hot + 1, 0

        if hot >= HIGH_N and level < len(c["levels"]):
            level, hot, what = level + 1, 0, "tighter"
    elif cpu <= c["low"]:
        hot, calm = 0, calm + 1

        if calm >= LOW_N and level > 0:
            level, calm, what = level - 1, 0, "looser"
    else:
        hot, calm = 0, 0

    s.update({"level": level, "hot": hot, "calm": calm})
    return s, what


def felt(cpu: float, mbps: float | None) -> float:
    """Pure: the CPU as the cap counts it - the CPU of a server that carries its users, and nothing (calm) for a server that hardly moves anything: on 2026-12-03 a server stood at 100 % for a quarter of an hour
    with one megabit on its line."""
    return float(cpu) if mbps is None or float(mbps) >= MIN_MBPS else 0.0


def rate_kb(mbps: int) -> int:
    """Pure: megabits a second in the unit of the rule."""
    return int(mbps) * KB_PER_MBIT


def port_groups(ports) -> tuple[str, list[int]]:
    """Pure: the users' ports as the PORTS of the action ("p,p,...;p,p,..." - one rule per group) and the ports that are left out (above PORT_MAX, or more than the chain holds)."""
    good = sorted({int(p) for p in ports if 1 <= int(p) <= PORT_MAX})
    left = sorted({int(p) for p in ports if int(p) > PORT_MAX})
    keep, more = good[:GROUP * GROUPS_MAX], good[GROUP * GROUPS_MAX:]
    return ";".join(",".join(str(p) for p in keep[i:i + GROUP]) for i in range(0, len(keep), GROUP)), left + more


def rate_of(level: int, c: dict) -> int:
    """Pure: the megabits of a step (0 = no cap)."""
    return int(c["levels"][level - 1]) if 1 <= level <= len(c["levels"]) else 0


# ------------------------------------------------------------------ the server
def _node(row: dict) -> Node:
    return Node(row["host"], row["ssh_user"], row["ssh_port"])


def _ports(server_id: int) -> set[int]:
    """The users' ports of every tunnel on this Iran server (a standby too: it takes the users when its tunnel falls)."""
    with session() as db:
        return {int(x) for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == server_id)) for x in (t.forwarded_ports or []) if str(x).isdigit()}


def _put(row: dict, mbps: int, ports: str) -> None:
    """Put (or replace) the cap. RuntimeError when the server does not say it stands."""
    rate = rate_kb(mbps)
    out = run_action(_node(row), "speedcap_on", {"RATE": str(rate), "BURST": str(rate * BURST_SECONDS), "PORTS": ports}, timeout=40)
    m = _RE_ON.search(out)

    if not m or int(m.group(1)) != rate or int(m.group(2)) != len(ports.split(";")):
        raise RuntimeError(out.split("SPEEDCAP_FAIL", 1)[-1].strip()[:160] if "SPEEDCAP_FAIL" in out else "the server did not say the rules stand: " + out.strip()[-120:])


def _take_off(row: dict) -> int:
    """Take the cap off; the packets it dropped while it stood. RuntimeError when something of it is left."""
    out = run_action(_node(row), "speedcap_off", {}, timeout=40)
    m = _RE_OFF.search(out)

    if not m or int(m.group(1)) != 0:
        raise RuntimeError("the rules were not taken off: " + out.strip()[-120:])

    return int(m.group(2))


def _look(row: dict) -> dict | None:
    """What stands on the server: {"rules", "rate" (the unit of the rule), "jumps", "dropped"}; None when it could not be read."""
    try:
        m = _RE_LOOK.search(run_script(_node(row), "speedcap_look", timeout=20))
    except (SSHError, RuntimeError, ValueError):
        return None

    return {"rules": int(m.group(1)), "rate": int(m.group(2)), "jumps": int(m.group(3)), "dropped": int(m.group(4))} if m else None


def _tell(level: str, text: str, ref: str, need: str = "") -> None:
    with session() as db:
        emit(db, level, "servers", text, ref)

    try:
        telegram.notice(text, need)
    except Exception:
        log.warning("speedcap notice not sent", exc_info=True)


# ------------------------------------------------------------------ one server
def _one(row: dict, s: dict, c: dict, cpus: list[tuple], now: int) -> dict:
    """The new samples of one server, the decision, and the rules on the server when they must change. Returns its new state ({} = nothing to remember)."""
    s = dict(s or {})
    was = int(s.get("applied") or 0)

    for ts, cpu, *rest in cpus:
        s, _what = step(s, felt(cpu, rest[0] if rest else None), c)
        s["ts"], s["cpu"] = int(ts), round(float(cpu), 1)

    if not c["on"]:
        s.update({"level": 0, "hot": 0, "calm": 0})

    want = int(s.get("level") or 0)
    name = row["name"]

    if row["online"] is False or now < int(s.get("retry") or 0):          # (a server that does not answer keeps what it has; so does one whose rules were refused a moment ago)
        return s

    try:
        if want == 0:
            if was:
                dropped = _take_off(row)
                _tell("ok", f"Speed cap: {name} does not need it any more ({s.get('cpu', '?')} % CPU, its users no longer fill it) - the cap is off, every connection runs at full speed. While it stood, {dropped} packets over the rate were dropped.", name)

            return {k: s[k] for k in ("ts", "cpu", "hot", "calm") if k in s}

        mbps = rate_of(want, c)
        ports, left = port_groups(_ports(row["id"]))

        if not ports:
            return s

        due = want != was or ports != s.get("ports") or mbps != int(s.get("rate") or 0)

        if not due and now - int(s.get("checked") or 0) >= RECHECK:
            look = _look(row)
            s["checked"] = now
            due = look is not None and (look["rules"] != len(ports.split(";")) or look["jumps"] != 1 or look["rate"] != rate_kb(mbps))          # (a reboot took the rules away)

        if not due:
            return s

        _put(row, mbps, ports)
        s.update({"applied": want, "rate": mbps, "ports": ports, "checked": now, "fail": "", "retry": 0, "left": left})

        if want != was:
            s["since"] = now
            n = len(c["levels"])

            if was == 0:
                _tell("warn", f"Speed cap: {name} is full ({s.get('cpu', '?')} % CPU in its last looks) - every connection of a user on it is held to {mbps} Mb/s now (step {want} of {n}). Nobody is cut: chat, the web and "
                              f"a video in normal quality stay under it, a download slows down. It is taken off by itself once the server has been calm for ten minutes.", name, needfa.server_full(name, s.get("cpu")))
            elif want > was:
                _tell("warn", f"Speed cap: {name} is still full ({s.get('cpu', '?')} % CPU) - a connection is held to {mbps} Mb/s now (step {want} of {n}).", name)
            else:
                _tell("info", f"Speed cap: {name} has been calm for ten minutes ({s.get('cpu', '?')} % CPU) - a connection may take {mbps} Mb/s again (step {want} of {n}).", name)
    except (SSHError, RuntimeError, ValueError) as e:
        why = str(e)[:160]

        if why != s.get("fail"):
            with session() as db:
                emit(db, "warn", "servers", f"Speed cap: the rules of {name} could not be {'taken off' if want == 0 else 'put'} ({why}); asked again in five minutes.", name)

        s.update({"fail": why, "retry": now + BACKOFF})

    return s


def _watch(row: dict, key: str, c: dict, cpus: list[tuple]) -> None:
    """The cap is switched off (the owner, 2026-12-08: "the limits only and only when I say"): NOTHING is put on the server. Its samples are counted in memory the same way, one step deep, and the owner is
    told ONCE when the server is full - the moment the cap would have gone on - so that he can say the word; nothing more is said until the server has been calm again. When he says it, a server this watch holds
    as full gets the first, mild step within a minute (one step deep on purpose: the deeper steps are only ever reached with the cap really on)."""
    s = dict(_MEM.get(key) or {})
    was = int(s.get("level") or 0)
    one = {**c, "levels": c["levels"][:1]}

    for ts, cpu, *rest in cpus:
        s, _what = step(s, felt(cpu, rest[0] if rest else None), one)
        s["ts"], s["cpu"] = int(ts), round(float(cpu), 1)

    if s:
        _MEM[key] = s

    if was == 0 and int(s.get("level") or 0) == 1:
        _tell("warn", f"Speed cap (switched OFF, nothing is limited): {row['name']} is full - {s.get('cpu', '?')} % CPU in its last looks, with its users on it. The cap acts only on your word: switched on, it would "
                      f"hold every connection on a full server to {c['levels'][0]} Mb/s until the server is calm.", row["name"], needfa.server_full(row["name"], s.get("cpu")))


# ------------------------------------------------------------------ the job
def run() -> None:
    """The job (every minute): the new CPU samples of every Iran server, and the cap of each."""
    if jobs.stopping():
        return

    v = st.get("speedcap")
    c = conf(v)
    servers = dict(v.get("servers") or {})

    idle = not c["on"] and not any(int((s or {}).get("applied") or 0) for s in servers.values())          # (switched off and nothing of it stands anywhere: the servers are only watched)

    if idle and servers:
        st.put("speedcap", {"servers": {}})
        servers = {}

    now = int(time.time())
    out: dict[str, dict] = {}

    with session() as db:
        rows = [{"id": s.id, "name": s.name, "host": s.host, "ssh_user": s.ssh_user, "ssh_port": s.ssh_port, "online": s.online} for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True)))]
        cpus = {}

        for row in rows:
            last = int((servers.get(str(row["id"])) or _MEM.get(str(row["id"])) or {}).get("ts") or 0)
            cpus[row["id"]] = [(x.ts, x.cpu, float(x.rx_mbps or 0) + float(x.tx_mbps or 0)) for x in db.scalars(select(ServerSample).where(ServerSample.server_id == row["id"], ServerSample.ts > max(last, now - FRESH)).order_by(ServerSample.ts))]

    for row in rows:
        key = str(row["id"])

        if idle:
            try:
                _watch(row, key, c, cpus[row["id"]])
            except Exception:
                log.exception("speedcap (watch): %s", row["name"])

            continue

        cur = servers.get(key) or _MEM.get(key) or {}

        try:
            s = _one(row, cur, c, cpus[row["id"]], now)
        except Exception:
            log.exception("speedcap: %s", row["name"])
            s = cur

        if s.get("level") or s.get("applied") or s.get("fail"):          # (what stands on a server, or is wished for it, is kept across a restart of the panel; the bare counters are not)
            out[key] = s
            _MEM.pop(key, None)
        elif s:
            _MEM[key] = s
        else:
            _MEM.pop(key, None)

    if not idle and out != servers:
        st.put("speedcap", {"servers": out})


# ------------------------------------------------------------------ what the API shows and takes
def state() -> dict:
    v = st.get("speedcap")
    c = conf(v)
    servers = v.get("servers") or {}

    with session() as db:
        names = {str(s.id): s.name for s in db.scalars(select(Server).where(Server.role == "iran"))}

    caps = [{"server_id": int(k), "server": names.get(k, k), "step": int(s.get("applied") or 0), "mbps": int(s.get("rate") or 0), "since": int(s.get("since") or 0), "cpu": s.get("cpu"), "ports": s.get("ports") or "",
             "left_out": s.get("left") or [], "fail": s.get("fail") or ""} for k, s in sorted(servers.items(), key=lambda kv: int(kv[0])) if int(s.get("applied") or 0) or s.get("fail")]
    return {**c, "high_samples": HIGH_N, "low_samples": LOW_N, "capped": caps}


def configure(on: bool | None = None, high: int | None = None, low: int | None = None, levels: list[int] | None = None) -> dict:
    """The owner's settings. ValueError for numbers that make no sense. A cap that stands is taken off (or changed) by the job, within a minute."""
    cur = conf(st.get("speedcap"))
    new = {"on": cur["on"] if on is None else bool(on), "high": cur["high"] if high is None else int(high), "low": cur["low"] if low is None else int(low), "levels": cur["levels"] if levels is None else [int(x) for x in levels]}

    if not 30 <= new["low"] < new["high"] <= 99:
        raise ValueError("low must be at least 30, under high, and high at most 99")

    if not new["levels"] or len(new["levels"]) > 8 or any(not 1 <= x <= 1000 for x in new["levels"]) or any(b >= a for a, b in pairwise(new["levels"])):
        raise ValueError("levels: one to eight numbers of megabits, each smaller than the one before")

    st.put("speedcap", new)
    return state()
