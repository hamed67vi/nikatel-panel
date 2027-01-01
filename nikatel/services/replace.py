"""Replace a server (1.69.355; the owner, 2026-12-16, Persian: "an option here: I press it, give only the IP, choose the server that is to be replaced, and everything moves without trouble - from the tunnels to the rest").

A new machine takes the place of a server of the panel: its tunnels, its PasarGuard node, its DNS records, its SSH keys and its NAME. Until now it was done by hand with five scripts (seven foreign servers in four weeks);
this is the same order, proven there, in one story that the panel runs by itself.

A FOREIGN server, step by step (`STEPS`):
  prepare   the new server is in the list as "<name>-new", the panel's key is on it, it is read, the owner's SSH keys of the old one are copied
  node      a PasarGuard node like the old one's (same core config, same usage coefficient and limits), connected
  secure    Abuse rules and - when the old server has no password login - key-only SSH, before any customer is on it
  ports     every port the tunnels deliver to, and the old server answers on, answers on the new one too: nothing is moved before this is true
  tunnels   without a cut; the first one alone until its users have arrived on the new server, then the others, four at a time (`PHASES`):
              build   a TEMPORARY tunnel N, the same Iran server ⇄ the NEW server, on free ports; every port must really carry a connection
              switch  one NAT redirect on the Iran server (the reviewed action `standby_on`), above the one of a standby that carries the users: NEW connections of the users' ports ride N; a connection that is open is never touched
              drain   wait until the open connections of the old tunnel and of its standby have ended (half an hour at the most; a quarter of an hour when the owner ticked that), then the standby goes: it leads to the old server
              remove  the redirect is put once more (it must stand), the old tunnel goes to the trash
              final   the tunnel is built again under its own name, on its own ports, to the new server - hidden behind the redirect - and proved
              back    the tunnel is looked at once more and the redirect is let go: new connections ride the tunnel itself
              clean   nothing is waited for (1.69.365): N is handed to the job (`_helpers_look`), which removes it and its rules when its open connections have ended - half an hour at the most. The standby
                      mark goes back as it was AT ONCE, the tunnel itself is the Doctor's again, and the replacement goes on with the next step
  dns       the A records of every DNS account, and the hosts of the PasarGuard panels, that name the old address name the new one
  check     every tunnel is up and carries, the node is connected
  finish    the old node and the old server leave the panels, the new server takes the old name
An IRAN server: prepare, then the Doctor's own move of every tunnel with its DNS records (`failover.move_server`), then check and finish.

What makes it safe
  - the customers' path is never taken away before the new one is proved; up to `remove` the old tunnel is untouched, so Stop (or a failure) puts everything back - unless the old tunnel is down and N is up: then the users
    stay on N; after it the users stand on N, whose redirect survives a reboot, and Continue goes on from there;
  - the marks come off when the Iran server of a tunnel dies (`_let_go`, every 30 s): its tunnels are the failover's again; N is nothing a failover could move (`failover._tunnels_of` leaves it out);
  - the job of the standbys leaves a tunnel alone from `switch` to `clean` (`holds`);
  - every phase looks at the world before it acts, so it can run twice; where it stands is in the settings key `replace`, and the job takes it up after a restart of the panel;
  - a tunnel whose turn has come, and N, are marked protected (`replace_guard`), so the Doctor repairs but never moves them, and the tunnel in hand is in the Doctor's list of repairs; one that still waits is the Doctor's as always
    (moved when its Iran server is cut), and the list is read again before every round (`_gather`);
  - `standby.reconcile`, which takes off redirects nobody asked for, knows these (`redirects`);
  - nothing is cancelled at a provider, and the password of the new server is used once and kept nowhere.

A node that is renamed is restarted by the PasarGuard panel (its users drop for a second), so its name goes back at night (`NIGHT`, Tehran), by the job."""
from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from sqlalchemy import select

from .. import jobs, ssh
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Panel, Profile, Server, Tunnel, is_protected, is_standby, is_temp
from ..ssh import Node, SSHError, run_action, run_script
from . import (
    autopilot,
    build_other,
    builder,
    comeback,
    dnsprov,
    dnstunnel,
    failover,
    pg_nodes,
    standby,
    tunnels,
)
from . import settings as st
from .events import emit

log = get_logger("replace")

EVERY = 30
QUIET = 3                    # at most this many open connections count as nobody (three looks in a row)
DRAIN_LIMIT = 1800           # the owner, 2026-11-29: half an hour at the most, then the old tunnel goes even when customers are on it
QUICK_LIMIT = 900            # (1.69.365) ... a quarter of an hour, when the owner ticked that for this replacement (the wait for the OLD tunnel only)
LOOK_EVERY = 20
ARRIVE_WAIT = 150            # seconds the users' new connections have to show up on the temporary tunnel
ARRIVE_MIN = 10              # ... asked only when the old tunnel held at least this many
NODE_WAIT = 1500             # the install of a node (Docker, a few minutes)
PORTS_WAIT = 240             # the core of a node that has just connected needs a moment to listen
UP_WAIT = 180
MOVE_WAIT = 3 * 3600
NIGHT = (4, 7)               # Tehran hours in which a node is renamed
TEHRAN = dt.timezone(dt.timedelta(hours=3, minutes=30))
SAFE_KINDS = ("bp:wss", "bp:wssmux", "bp:tcpmux", "bp:stealth")          # the temporary tunnel: BackPack types, two of them stand side by side between the same two servers (proven by hand on every swap)
TEMP_BASES = (40000, 30000, 50000, 35000, 45000, 55000)

STEPS = {"foreign": ("prepare", "node", "secure", "ports", "tunnels", "dns", "carry", "check", "finish"), "iran": ("prepare", "move", "dns", "check", "finish")}
LABELS = {"prepare": "Prepare the new server", "node": "PasarGuard node", "secure": "Abuse rules and SSH keys", "ports": "The same ports answer", "tunnels": "Tunnels, without a cut", "move": "Tunnels and DNS records",
          "dns": "DNS records and hosts", "carry": "Its own services", "check": "Final check", "finish": "The old one out, the name back"}
PHASES = ("build", "switch", "drain", "remove", "final", "back", "clean", "done")
PHASE_LABELS = {"wait": "waiting for its turn", "build": "building beside the old one", "switch": "handing over new connections", "drain": "waiting for open connections to end", "remove": "removing the old tunnel",
                "final": "building it on its own ports", "back": "giving the ports back", "clean": "removing the helper tunnel", "done": "done", "undo": "putting everything back"}
HELPER_LABEL = "on the new server; its helper tunnel leaves by itself"
REDIRECTED = ("drain", "remove", "final")          # the redirect must stand: the reconcile puts it again when it is gone
TOUCHING = ("switch", "back", "clean", "undo")     # it is being put or taken off: the reconcile leaves it alone
KNOWN_PROGRAMS = {"sshd", "xray", "docker-proxy", "pg-node", "node", "backhaul", "backpack", "paqet", "chisel", "systemd-resolve", "systemd-resolved", "systemd", "nikatel-gw", "dockerd", "containerd", "python3", "dnsmasq", "unbound", "-"}

_IPV4 = re.compile(r"^(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)$")
SIDE_BY_SIDE = 4             # tunnels whose open connections are waited for at the same time
_LOCK = threading.RLock()
_BUILDING = threading.Lock()     # one build at a time: ports, names and the new server's links are never taken twice
_LIVE: set[str] = set()          # the runs a thread of THIS process works on
MAX_RUNS = 4                 # (1.69.427) replacements in hand at the same time: each one logs in to servers, installs a node and builds tunnels - the panel's own machine is small
_CUR = threading.local()     # (1.69.427) the replacement THIS thread works on: `_load` and `_patch` mean that one
_pause = time.sleep              # (a test replaces it)


class Halt(RuntimeError):
    """The replacement cannot go on: the sentence says why. What stands is safe for the customers; Continue tries again from the same place."""


class Stopped(Halt):
    """The owner pressed Stop."""


class Again(Halt):
    """The tunnel on its own ports does not carry while the temporary one is up: the users go back to the temporary one and it is built again."""


class Interrupted(Exception):
    """The panel is shutting down: the run stays "running" and the job takes it up after the start."""


# ------------------------------------------------------------------ pure helpers (tested)
def pairs_of(text: str) -> list[tuple[int, int]]:
    """Pure: "8072,1822:1820" -> [(8072, 8072), (1822, 1820)] - the users' port and the port of the foreign server it goes to."""
    return [(m.listen, m.target or m.listen) for m in builder.parse_ports(text)]


def temp_ports(real: list[int], taken: set[int]) -> dict[int, int]:
    """Pure: a free port for the temporary tunnel per users' port. Also free 20000 below and above it: the panel's standbys shift a port by that. ValueError when none is found."""
    used, out = set(taken) | set(real), {}

    for r in real:
        for base in TEMP_BASES:
            c = base + r % 10000

            if c not in used and 1024 < c < 65000 and c - standby.SHIFT not in used and c + standby.SHIFT not in used:
                out[r] = c
                used.add(c)
                break
        else:
            raise ValueError(f"no free port was found for the temporary tunnel (users' port {r})")

    return out


def temp_kinds(own: str) -> list[str]:
    """Pure: the types the temporary tunnel is tried with, in order."""
    return [*SAFE_KINDS, *([own] if own and own not in SAFE_KINDS else [])]


def final_kinds(own: str, proven: str) -> list[str]:
    """Pure: the types the tunnel itself is tried with: its own, then the one that has just carried the users between the same two servers, then the others."""
    return list(dict.fromkeys(k for k in (own, proven, *SAFE_KINDS) if k))


def build_opts(kind: str, it: dict) -> dict:
    """Pure: the options a tunnel is built with: its own type keeps the options it had; another BackPack type only keeps carrying UDP, when the tunnel did."""
    if kind == it["kind"]:
        return dict(it.get("opts") or {})

    return {"accept_udp": True} if "udp" in str(it.get("protos") or "") and kind.startswith("bp:") else {}


def temp_tunnel_name(name: str, taken: set[str]) -> str:
    """Pure: a free name for the temporary tunnel (15 characters at the most: it is a name of a network card too)."""
    for tail in ("-rp", "-rq", "-rs", "-rt"):
        cand = name[:15 - len(tail)].rstrip("-") + tail

        if cand not in taken:
            return cand

    raise ValueError(f"no free name was found for the temporary tunnel of {name}")


def spare_name(name: str, tail: str, taken: set[str], limit: int = 60) -> str:
    """Pure: "<name>-new" (or "-old"), with a number when it is taken. Names are compared without capitals, as the server list does."""
    low, n = {x.lower() for x in taken}, 1

    while True:
        end = f"-{tail}" + (str(n) if n > 1 else "")
        cand = name[:limit - len(end)] + end

        if cand.lower() not in low:
            return cand

        n += 1


def parse_look(out: str) -> dict:
    """Pure: the answer of the `replace_look` script -> {"keys": [public keys], "odd_keys": n, "ports": {port: program}, "boxes": [container names]}."""
    d: dict = {"keys": [], "odd_keys": 0, "ports": {}, "boxes": []}

    for line in str(out or "").splitlines():
        p = line.split()

        if not p:
            continue

        if p[0] == "KEY" and len(p) >= 3:
            d["keys"].append(" ".join(p[1:4]))
        elif p[0] == "ODD" and len(p) == 2 and p[1].isdigit():
            d["odd_keys"] = int(p[1])
        elif p[0] == "PORT" and len(p) >= 3 and p[1].isdigit():
            d["ports"][int(p[1])] = p[2]
        elif p[0] == "BOX" and len(p) >= 2:
            d["boxes"].append(p[1])

    return d


def clean_key(line: str) -> str:
    """Pure: a public key the way the reviewed action `add_pubkey` takes it ("ssh-ed25519 AAAA... name"), "" when it is not one."""
    p = str(line or "").split()

    if len(p) < 2 or p[0] not in ("ssh-ed25519", "ssh-rsa") or not re.fullmatch(r"[A-Za-z0-9+/=]{20,800}", p[1]):
        return ""

    note = re.sub(r"[^A-Za-z0-9@._-]+", "-", p[2])[:64].strip("-") if len(p) > 2 else ""
    return f"{p[0]} {p[1]}" + (f" {note}" if note else "")


def strangers(look: dict) -> list[str]:
    """Pure: what runs on the old server that the panel does not put there itself - it is told, never copied."""
    boxes = [b for b in look.get("boxes") or [] if not re.search(r"pg-?node|marz", b, re.IGNORECASE)]
    progs = sorted({name for name in (look.get("ports") or {}).values() if name.lower() not in KNOWN_PROGRAMS and not re.match(r"(backhaul|backpack|bp-|paqet|chisel|xray|nikatel)", name, re.IGNORECASE)})
    return [f"container {b}" for b in boxes] + progs


def settled(history: list[int | None], quiet: int = QUIET) -> bool:
    """Pure: three looks in a row found (nearly) nobody. A look that could not be made is not "nobody"."""
    return len(history) >= 3 and all(n is not None and n <= quiet for n in history[-3:])


def progress(run: dict) -> list[dict]:
    """Pure: the steps of a run for the page: {key, label, state: done | now | wait | bad}."""
    steps = STEPS[run["role"]]
    at = steps.index(run["step"]) if run.get("step") in steps else 0
    out = []

    for i, key in enumerate(steps):
        if run["status"] == "done" or i < at:
            state = "done"
        elif i == at:
            state = "now" if run["status"] == "running" else "bad"
        else:
            state = "wait"

        out.append({"key": key, "label": LABELS[key], "state": state})

    return out


# ------------------------------------------------------------------ where a run stands (the settings key `replace`)
def _all(doc: dict | None = None) -> list[dict]:
    """(1.69.427; the owner, 2026-12-29: "let me replace several servers at the same time - their work is done side by side, not in a queue") Every replacement in hand: the one of the slot `run`, as
    since 1.69.355, and the ones started while it was not put away yet (`more`)."""
    doc = st.get("replace") if doc is None else doc
    return [dict(r) for r in [doc.get("run") or {}, *(doc.get("more") or [])] if r]


@contextmanager
def _as(run_id: str):
    """What follows in this thread is about this replacement."""
    was = getattr(_CUR, "id", None)
    _CUR.id = run_id

    try:
        yield
    finally:
        _CUR.id = was


def _load() -> dict:
    """The replacement this thread works on; outside of one (a call of the page for "the" replacement, the job), the first in hand."""
    rows, mine = _all(), getattr(_CUR, "id", None)

    if mine:
        return next((r for r in rows if r.get("id") == mine), {})

    return rows[0] if rows else {}


def _save(run: dict) -> None:
    """Put a replacement back into its place (call it holding `_LOCK`)."""
    doc = st.get("replace")
    first, more = dict(doc.get("run") or {}), [dict(r) for r in doc.get("more") or []]

    if not first or first.get("id") == run.get("id"):
        st.put("replace", {"run": run})
    elif any(r.get("id") == run.get("id") for r in more):
        st.put("replace", {"more": [run if r.get("id") == run.get("id") else r for r in more]})
    else:
        st.put("replace", {"more": [*more, run]})


def _forget(run_id: str) -> None:
    """Take a replacement out of the store; the next one moves up into the first slot (call it holding `_LOCK`)."""
    left = [r for r in _all() if r.get("id") != run_id]
    st.put("replace", {"run": left[0] if left else {}, "more": left[1:]})


def _pick(run_id: str, ok) -> dict:
    """The replacement a call of the page means: the one it names, else the first that fits."""
    rows = _all()

    if run_id:
        return next((r for r in rows if r.get("id") == run_id), {})

    return next((r for r in rows if ok(r)), rows[0] if rows else {})


def _patch(**changes) -> dict:
    with _LOCK:
        run = _load()
        run.update(changes)
        run["updated"] = int(time.time())
        _save(run)
        return run


def _patch_item(old_id: int, **changes) -> dict:
    with _LOCK:
        run = _load()

        for it in run.get("items") or []:
            if it["old_id"] == old_id:
                it.update(changes)
                _save(run)
                return it

    raise Halt("the tunnel is not part of this replacement any more")


def _item(old_id: int) -> dict:
    return next(dict(it) for it in _load()["items"] if it["old_id"] == old_id)


def active() -> bool:
    """A replacement that is running, or that stopped in the middle and was not closed."""
    return any(r.get("status") != "done" for r in _all())


def holds(name: str) -> bool:
    """For the job of the standbys: the users' ports of this tunnel are in the hands of a replacement (a handover to its standby would sit above the redirect, and the standby leads to the old server)."""
    return any(it["name"] == name and it.get("phase") in ("switch", "drain", "remove", "final", "back", "clean") for r in _all(st.peek("replace")) for it in r.get("items") or [])


def _standing(run: dict) -> list[dict]:
    """The tunnels whose users stand on a redirect of this replacement. One whose Iran server is off or gone has no users there: it does not hold the owner up."""
    return [it for it in run.get("items") or [] if it.get("phase") in (*REDIRECTED, *TOUCHING) and not _iran_dead(it)]


def redirects() -> tuple[dict[int, dict[str, dict]], set[str]]:
    """For `standby.reconcile`: ({Iran server id: {temporary tunnel: {"use": {"map", "protos"}, "name"}}} - the redirects that must stand, the names it must leave alone)."""
    wanted: dict[int, dict[str, dict]] = {}
    known: set[str] = set()

    for it in [it for r in _all() for it in r.get("items") or []]:
        if not it.get("map"):
            continue

        if it.get("phase") in REDIRECTED:
            wanted.setdefault(int(it["iran_id"]), {})[it["temp"]] = {"name": it["temp"], "use": {"map": it["map"], "protos": it.get("protos") or "tcp"}}
        elif it.get("phase") in TOUCHING:
            known.add(it["temp"])

    known |= {h["temp"] for h in st.get("replace").get("helpers") or [] if h.get("temp")}          # (1.69.365: a temporary tunnel that empties in the background keeps its parked rule - taking it off would reset what is still open on it)
    return wanted, known


def _say(aid: int, line: str) -> None:
    autopilot._say(aid, line)


def _rest(seconds: float, stoppable: bool = True) -> None:
    """Wait; leave at once when the panel shuts down or - where nothing is half done - when the owner pressed Stop."""
    end = time.time() + seconds

    while True:
        if jobs.stopping():
            raise Interrupted

        if stoppable and _load().get("stop"):
            raise Stopped("stopped by you")

        left = end - time.time()

        if left <= 0:
            return

        _pause(min(5, max(0.01, left)))


# ------------------------------------------------------------------ looks at the world
def _server(server_id: int) -> dict:
    with session() as db:
        s = db.get(Server, int(server_id or 0))

        if s is None:
            return {}

        return {"id": s.id, "name": s.name, "host": s.host, "role": s.role, "ssh_user": s.ssh_user, "ssh_port": s.ssh_port, "enabled": s.enabled, "online": s.online, "provider": s.provider, "created_at": s.created_at,
                "facts": dict(s.facts or {}), "extra": dict(s.extra or {})}


def _iran_dead(it: dict) -> bool:
    """The Iran server of a tunnel is off, or not in the list any more: nothing can be asked of it."""
    s = _server(it["iran_id"])
    return not s or s.get("online") is False


def _node_of(s: dict) -> Node:
    return Node(s["host"], s["ssh_user"], s["ssh_port"])


def _tunnels_on(server_id: int) -> list[dict]:
    """The tunnels of the owner on a server (no standbys, no temporary ones)."""
    with session() as db:
        rows = db.scalars(select(Tunnel).where((Tunnel.iran_server_id == server_id) | (Tunnel.foreign_server_id == server_id)).order_by(Tunnel.name))
        return [{"id": t.id, "name": t.name, "enabled": t.enabled, "state": t.state, "iran_id": t.iran_server_id, "iran": t.iran.name, "iran_on": t.iran.online is not False and t.iran.enabled, "foreign": t.foreign.name,
                 "kind": autopilot.kind_of(t.type, t.transport, t.record or {}), "ports": (t.record or {}).get("port_mapping") or ",".join(str(p) for p in (t.forwarded_ports or [])),
                 "protected": is_protected(t) and not (t.record or {}).get("replace_guard")} for t in rows if not is_standby(t) and not is_temp(t.name) and not (t.record or {}).get("replace_temp")]


def _in_move() -> set[str]:
    """The tunnels (old and new names) a move of the Doctor is in the middle of, or that stand on an Iran server only until their own is back."""
    s = failover._state()
    return {str(n) for e in [*s["finish"], *s["temp"]] for it in e.get("items") or [] for n in (it.get("temp"), it.get("name")) if n}


def _gather() -> set[str]:
    """The list of tunnels of the run as the world is NOW: a tunnel that waits for its turn may have been moved to another Iran server, removed, or built since. Returns the ones the Doctor is moving at this moment."""
    old_id, moving = _load()["old"]["id"], _in_move()
    rows = [t for t in _tunnels_on(old_id) if t["enabled"]]

    with _LOCK:
        keep = [it for it in _load()["items"] if it["phase"] != "wait"]
        known = {it["old_id"] for it in keep}
        fresh = [{"old_id": t["id"], "name": t["name"], "iran": t["iran"], "iran_id": t["iran_id"], "kind": t["kind"], "ports": t["ports"], "phase": "wait"} for t in rows if t["id"] not in known]
        _patch(items=sorted(keep + fresh, key=lambda it: it["name"]))

    return {t["name"] for t in rows if t["id"] not in known and t["name"] in moving}


def _row(tunnel_id: int | None = None, name: str = "") -> dict:
    with session() as db:
        t = db.get(Tunnel, tunnel_id) if tunnel_id else db.scalar(select(Tunnel).where(Tunnel.name == name))
        return {} if t is None else {"id": t.id, "name": t.name, "state": t.state, "iran_id": t.iran_server_id, "foreign_id": t.foreign_server_id, "ports": list(t.forwarded_ports or [])}


def _look(s: dict) -> dict:
    """What is on a server besides what the panel knows: the SSH keys, the programs that listen, the containers. {} when it does not answer."""
    try:
        return parse_look(run_script(_node_of(s), "replace_look", timeout=40))
    except (SSHError, ValueError, RuntimeError) as e:
        log.info("replace: %s could not be looked at: %s", s.get("name"), str(e)[:120])
        return {}


def _listening(s: dict) -> set[int]:
    return set(build_other.parse_simple_facts(run_script(_node_of(s), "simple_facts", timeout=45))["tcp"])


def _own_addresses() -> set[str]:
    """The addresses of the machine the panel runs on."""
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""

    return {"127.0.0.1", "localhost", *out.split()}


def _used_by(s: dict) -> list[str]:
    """What the panel itself runs on this server and this feature does not move: one sentence each (the replacement does not start)."""
    out: list[str] = []
    sid, l2 = s["id"], st.get("l2tp")

    if s["host"] in _own_addresses():
        out.append(f"{s['name']} is the server this panel runs on: it cannot replace itself.")

    if sid in (l2.get("entry_id"), l2.get("exit_id"), l2.get("direct_id")):
        out.append(f"The L2TP product stands on {s['name']}: move L2TP to another server first.")

    probe = st.get("probe")

    if sid == probe.get("server_id") or any(isinstance(w, dict) and w.get("server_id") == sid for w in [*(probe.get("witness") or []), *(probe.get("standby") or [])]):
        out.append(f"The probe of the Configs monitoring runs on {s['name']}: move the probe to another server first.")

    if sid == st.get("bale").get("server_id"):
        out.append(f"The Bale bot runs on {s['name']}: move it first.")

    if any(sid in (r.get("via"), r.get("to")) or s["host"] == r.get("host") for r in (st.get("onward").get("routes") or {}).values()):
        out.append(f"A chained tunnel goes through {s['name']} (onward ports): end it first.")

    ob = st.get("outbound")

    if sid in [*(ob.get("gateways") or []), *(ob.get("foreign") or [])]:
        out.append(f"{s['name']} is part of the Outbound section: take it out there first.")

    if s["host"] and s["host"] == st.get("shopbot").get("host"):
        out.append(f"The shop bot runs on {s['name']}: move it first.")

    with session() as db:
        urls = [(p.name, p.url, int(p.host_server_id or 0)) for p in db.scalars(select(Panel).where(Panel.type == "pasarguard"))]

    for pname, url, hid in urls:
        if hid == sid or s["host"] in str(url or ""):
            out.append(f"The PasarGuard panel {pname} runs on {s['name']}: a panel is not moved by this.")

    return out


def _nodes_on(server_id: int) -> list[dict]:
    return pg_nodes.by_server().get(int(server_id)) or []


# (1.69.445) A small extra node next to the server's own one, named "UPD-...": the emergency config that only lets a subscription update (2027-01-01). Its files are a service of the
# server's own (/etc/nikatel-carry.conf) and the panel reaches it by a DNS name, so it moves with the server and is not a second node to replace.
HELPER_PREFIX = "UPD-"


def _is_helper(node: dict) -> bool:
    return str(node.get("name") or "").startswith(HELPER_PREFIX)


def _hosts_naming(ip: str) -> tuple[list[dict], list[str]]:
    """The hosts of the PasarGuard panels that name this address itself (not a DNS name): ([{panel_id, panel, id, remark, address}], [what could not be read])."""
    from . import panels, pg_hosts

    with session() as db:
        ids = [(p.id, p.name) for p in db.scalars(select(Panel).where(Panel.type == "pasarguard"))]

    out, errors = [], []

    for pid, pname in ids:
        try:
            for h in pg_hosts._all_raw(panels.cred_for(pid)):
                names = pg_hosts._strs(h.get("address"))

                if ip in names:
                    out.append({"panel_id": pid, "panel": pname, "id": int(h["id"]), "remark": str(h.get("remark") or ""), "address": names})
        except (RuntimeError, ValueError, KeyError) as e:
            errors.append(f"{pname}: {str(e)[:120]}")

    return out, errors


def _login(host: str, user: str, port: int) -> tuple[str, str]:
    """Does the panel's key open this address already? ("ok" | "password" | "silent", what ssh said)."""
    ok, text = ssh.fresh_login(Node(host, user, port))

    if ok:
        return "ok", ""

    low = text.lower()

    if "permission denied" in low or "host key verification failed" in low or "identification has changed" in low:
        return "password", text

    return "silent", text


# ------------------------------------------------------------------ the plan
def plan(old_id: int, host: str, ssh_user: str = "root", ssh_port: int = 22) -> dict:
    """What a replacement would do, and what stands in its way. Reads only."""
    from . import lanes, nodes, trident

    old = _server(old_id)

    if not old:
        raise ValueError("choose the server that is to be replaced")

    host = str(host or "").strip()

    if not _IPV4.match(host):
        raise ValueError("type the IPv4 address of the new server, for example 203.0.113.10")

    problems, warnings = _used_by(old), []
    foreign = old["role"] == "foreign"

    if get_settings().read_only:
        problems.append("The panel is read-only: nothing is changed.")

    others = [r for r in _all() if r.get("status") != "done"]          # (1.69.427: several at a time, each with servers of its own)

    for r in others:
        if old["id"] in (r["old"]["id"], r["new"]["id"]) or host in (r["old"]["host"], r["new"]["host"]):
            problems.append(f"The replacement of {r['old']['name']} is not finished, and this server or this address is part of it.")
        elif r["role"] == "iran" and old["role"] == "iran":
            problems.append(f"The Iran server {r['old']['name']} is being replaced: one Iran server at a time (its tunnels are moved by the failover).")

    if len(others) >= MAX_RUNS:
        problems.append(f"{MAX_RUNS} replacements are in hand already: wait until one of them is finished.")

    with session() as db:
        there = db.scalar(select(Server).where(Server.host == host))
        there = {"id": there.id, "name": there.name, "role": there.role} if there is not None else None

    leaving = {x["server_id"] for x in st.get("replace").get("leaving") or []}

    if old["id"] in leaving or (there and there["id"] in leaving):
        problems.append(f"{old['name'] if old['id'] in leaving else there['name']} is the old machine of a replacement that is finished: it leaves the list by itself in a few minutes.")

    if host == old["host"]:
        problems.append("That is the address the server has now: type the address of the new one.")
    elif there and there["role"] != old["role"]:
        problems.append(f"{there['name']} at this address is {'an Iran' if there['role'] == 'iran' else 'a foreign'} server: it cannot take the place of {old['name']}.")
    elif there and _tunnels_on(there["id"]):
        problems.append(f"{there['name']} at this address carries tunnels of its own: choose an empty server.")

    where = {"role": "", "country": ""}
    login = ""

    if host != old["host"]:
        with ThreadPoolExecutor(2) as ex:
            f_where, f_login = ex.submit(nodes.where, host), ex.submit(_login, host, ssh_user, ssh_port)
            where, (login, said) = f_where.result(), f_login.result()

        if not there and where["role"] and where["role"] != old["role"]:
            problems.append(f"This address is in {where['country'] or where['country_code']}, but {old['name']} is {'an Iran' if not foreign else 'a foreign'} server.")

        if login == "silent":
            if foreign:
                problems.append(f"{host} does not answer on SSH port {ssh_port}: " + (said.strip().splitlines() or ["no answer"])[-1][:120])
            else:
                warnings.append(f"{host} does not answer this panel directly; it is tried through another Iran server when the replacement starts.")

    rows = _tunnels_on(old["id"])
    on, off = [t for t in rows if t["enabled"]], [t["name"] for t in rows if not t["enabled"]]
    kept = [t["name"] for t in rows if t["protected"]]
    busy, moving = set(autopilot.repairing_names()), _in_move()

    if kept:
        problems.append(f"The tunnel {', '.join(kept)} is protected: turn its protection off first (the tunnel's menu).")

    for t in on:
        if t["name"] in moving:
            problems.append(f"The Doctor is moving the tunnel {t['name']}, or holds it on another Iran server until its own is back: wait until that ends.")
        elif t["name"] in busy:
            problems.append(f"Another job works on the tunnel {t['name']} now: wait until it ends.")

        if foreign and not t["iran_on"]:
            problems.append(f"The Iran server {t['iran']} of the tunnel {t['name']} is off: its tunnel cannot be moved now.")

        if t["name"] in trident.marks():
            problems.append(f"The Trident of the tunnel {t['name']} shares its ports: turn the Trident off first.")

    if foreign and on and lanes.enabled():
        problems.append("The lanes (two tunnels that share the users' ports) are on: turn them off first, a replacement needs these ports for itself.")

    if off:
        warnings.append(f"Switched-off tunnels are not moved; they go to the trash with the old server: {', '.join(off)}.")

    every = _nodes_on(old["id"])
    helpers = [{"panel_id": n["panel_id"], "id": n["node_id"], "name": n["name"]} for n in every if _is_helper(n)]
    nodes_on = [n for n in every if not _is_helper(n)]
    node = None

    if helpers:
        warnings.append(f"{old['name']} also runs {', '.join(h['name'] for h in helpers)}, a small extra node: it is copied with the server's own services and the panel finds it again by its DNS name.")

    if len(nodes_on) > 1 or any(n["type"] != "pasarguard" for n in nodes_on):
        problems.append(f"{old['name']} carries {', '.join(n['name'] + ' (' + n['type'] + ')' for n in nodes_on)}: only a server with one PasarGuard node can be replaced by this.")
    elif nodes_on:
        node = {"panel_id": nodes_on[0]["panel_id"], "panel": nodes_on[0]["panel"], "id": nodes_on[0]["node_id"], "name": nodes_on[0]["name"], "status": nodes_on[0]["status"]}

        if node["id"] is None:
            problems.append(f"The node {node['name']} could not be read from the panel {node['panel']}: look at the Panel page.")
    elif foreign and on:
        warnings.append(f"{old['name']} carries tunnels but no PasarGuard node: whatever answers behind them must be on the new server already. It is checked before anything is moved.")

    if not foreign:
        why = failover.move_blocked()

        if on and why:
            problems.append(why[0].upper() + why[1:] + ".")

    with ThreadPoolExecutor(8) as ex:
        f_dns, f_hosts, f_look = ex.submit(failover._fetch_records, old["host"]), ex.submit(_hosts_naming, old["host"]), ex.submit(_look, old) if old["online"] is not False else None
        conns = dict(zip([t["id"] for t in on], ex.map(failover._open_conns, [t["id"] for t in on])))
        (recs, dns_error), (hosts, host_errors) = f_dns.result(), f_hosts.result()
        look = f_look.result() if f_look else {}

    if dns_error:
        warnings.append(f"A DNS account did not answer ({dns_error[:160]}): its records are looked at again during the replacement.")

    if host_errors:
        warnings.append(f"The hosts of a panel could not be read ({'; '.join(host_errors)[:160]}): they are looked at again during the replacement.")

    if hosts:
        warnings.append(f"{len(hosts)} host(s) name the address {old['host']} itself: they get the new one, and their users must update the subscription.")

    if old["online"] is False:
        warnings.append(f"{old['name']} is off: its SSH keys cannot be copied, and its users are back as soon as the new tunnels stand.")

    alien = strangers(look)

    if foreign and old["online"] is not False:
        try:
            got = _carry_list(old)
        except (SSHError, ValueError, RuntimeError):
            got = {}

        if got:
            stems = [u.rsplit(".", 1)[0] for u in got["unit"]]
            alien = [a for a in alien if not any(x.startswith(a) or a.startswith(x) for x in stems)]
            warnings.append(f"Its own services go with it: {', '.join(stems)} (they are stopped for the few minutes of the copy).")

    if alien:
        warnings.append(f"These also run on {old['name']} and are NOT copied: {', '.join(alien[:8])}.")

    if look.get("odd_keys"):
        warnings.append(f"{look['odd_keys']} SSH key(s) with special options are not copied: put them on the new server yourself.")

    return {"ok": not problems, "problems": problems, "warnings": warnings, "old": {k: old[k] for k in ("id", "name", "host", "role", "online")},
            "new": {"host": host, "id": there["id"] if there else None, "name": there["name"] if there else "", "needs_password": login != "ok", "country": where.get("country") or ""},
            "tunnels": [{"id": t["id"], "name": t["name"], "iran": t["iran"], "foreign": t["foreign"], "kind": t["kind"], "state": t["state"], "conns": conns.get(t["id"])} for t in on], "off": off, "node": node, "helpers": helpers,
            "dns": [{"fqdn": r["fqdn"], "account": r.get("account_name") or ""} for r in recs], "hosts": [{"panel": h["panel"], "remark": h["remark"]} for h in hosts], "keys": len(look.get("keys") or []),
            "steps": [LABELS[k] for k in STEPS[old["role"]]]}


# ------------------------------------------------------------------ start, stop, continue, close
def start(old_id: int, host: str, password: str = "", ssh_user: str = "root", ssh_port: int = 22, remove_old: bool = True, quick: bool = False) -> dict:
    """The owner pressed Replace: the plan is made again, the new server is put in the list and logged in to (the password is used once), and the story starts. ValueError / RuntimeError with a sentence when it does not."""
    from ..api import servers as api
    from . import nodes, profiles

    p = plan(old_id, host, ssh_user, ssh_port)

    if p["problems"]:
        raise ValueError(p["problems"][0])

    old, made, new_id = _server(old_id), False, p["new"]["id"]
    host, locked = p["new"]["host"], p["new"]["needs_password"]

    if new_id is None and locked:
        try:
            api.drop_known_host(host, ssh_port)          # (no server of ours has this address: a host key that is pinned for it is that of a machine that is gone - it may be all that stands in the way)
            locked = _login(host, ssh_user, ssh_port)[0] != "ok"
        except (OSError, subprocess.TimeoutExpired):
            log.info("replace: the old host key of the address could not be dropped")

    if locked and not password:
        raise ValueError("the panel's key is not on the new server yet: type its SSH password (it is used once and not kept)")

    if new_id is None:
        with session() as db:
            name = spare_name(old["name"], "new", {x.name for x in db.scalars(select(Server))})
            tag = db.scalar(select(Profile.tag).where(Profile.server_id == old["id"])) or ""
            s = Server(name=name, host=host, role=old["role"], ssh_user=ssh_user, ssh_port=ssh_port)
            db.add(s)
            db.flush()
            profiles.ensure_server(db, s, tag)
            emit(db, "info", "servers", f"Server {name} ({old['role']}) added: it is to replace {old['name']}.", name)
            new_id, made = s.id, True

    try:
        if locked:
            nodes.connect(new_id, password)
    except (ValueError, RuntimeError, SSHError):
        if made:          # (nothing was done with it yet: a wrong password leaves no server behind)
            api.delete_server(new_id)

        raise

    new = _server(new_id)
    run_id = f"{old['id']}-{new_id}-{int(time.time())}"
    with _LOCK:
        if any(r.get("status") != "done" and ({old["id"], new_id} & {r["old"]["id"], r["new"]["id"]}) for r in _all()):
            raise ValueError("a replacement with this server has just been started")

        if len([r for r in _all() if r.get("status") != "done"]) >= MAX_RUNS:
            raise ValueError(f"{MAX_RUNS} replacements are in hand already: wait until one of them is finished")

        for r in [r for r in _all() if r.get("status") == "done"]:          # (done, but its window was never closed)
            _archive(r)
            _forget(r["id"])

        _save({"id": run_id, "status": "running", "why": "", "role": old["role"], "old": {k: old[k] for k in ("id", "name", "host")}, "new": {"id": new_id, "name": new["name"], "host": host},
               "remove_old": bool(remove_old), "quick": bool(quick), "step": "prepare", "items": [], "node": p["node"], "helpers": p.get("helpers") or [], "started": int(time.time()), "updated": int(time.time()), "stop": False, "aid": 0})

    with _as(run_id):
        if old["role"] == "foreign":
            _gather()

        with session() as db:
            emit(db, "info", "servers", f"The replacement of {old['name']} ({old['host']}) by {host} has started.", old["name"])

        _launch("manual")

    return {**state(), "id": run_id}


def _launch(source: str) -> int:
    run = _load()

    with _LOCK:
        if run["id"] in _LIVE:
            return int(run.get("aid") or 0)

        _LIVE.add(run["id"])

    try:
        aid = autopilot._start(f"replace {run['old']['name']}"[:60], _work, run["id"], action="replace", source=source)
    except ValueError:
        _LIVE.discard(run["id"])
        raise

    _patch(aid=aid)
    return aid


def stop(run_id: str = "") -> dict:
    """Stop at the next safe place. A tunnel whose old one still stands goes back to it; one that is past that point is finished first."""
    run = _pick(run_id, lambda r: r.get("status") == "running")

    if run.get("status") != "running":
        raise ValueError("no replacement is running")

    with _as(run["id"]):
        _patch(stop=True)

    return state()


WAITING = ("drain", "undo")          # the phases in which open connections are waited for


def skip(run_id: str = "") -> dict:
    """(1.69.365; the owner, 2026-12-22, with a picture of the window: "an optional skip at this stage - when I skip, the tunnel changes at once and we need not wait until the users' earlier connections have ended")
    The waits for open connections that are running NOW end at once: what is still open on an old tunnel is cut when it goes, and reconnects through the new server. Nothing else is skipped - the temporary tunnel must
    be up and the redirect must stand before the old tunnel is removed, as always - and a tunnel whose turn comes later waits as always, until Skip is pressed again."""
    run = _pick(run_id, lambda r: r.get("status") == "running" and any(it.get("phase") in WAITING for it in r.get("items") or []))

    if run.get("status") != "running":
        raise ValueError("no replacement is running")

    if not any(it.get("phase") in WAITING for it in run.get("items") or []):
        raise ValueError("nothing is waiting for open connections right now")

    with _as(run["id"]):
        _patch(skip=int(time.time()))

    return state()


def _skipped(since: int) -> bool:
    """Skip was pressed after this wait began (a press of before is about the waits of then)."""
    return int(_load().get("skip") or 0) > int(since or 0)


def resume(run_id: str = "") -> dict:
    """Continue a replacement that stopped or failed, from where it stands."""
    run = _pick(run_id, lambda r: r.get("status") in ("stopped", "failed"))

    if not run or run.get("status") not in ("stopped", "failed"):
        raise ValueError("there is no stopped replacement to continue")

    if get_settings().read_only:
        raise ValueError("the panel is read-only: nothing is changed")

    with _as(run["id"]):
        _patch(status="running", stop=False, why="")
        _launch("manual")

    return state()


def close(run_id: str = "") -> dict:
    """Put a replacement away (done, or stopped for good). Refused while customers stand on a redirect of it."""
    run = _pick(run_id, lambda r: r.get("status") != "running")

    if run_id and not run:          # (put away in another window already)
        return state()

    if run.get("status") == "running":
        raise ValueError("it is running: stop it first")

    stuck = [it["name"] for it in _standing(run)]

    if stuck:
        raise ValueError(f"the users of {', '.join(stuck)} stand on a temporary tunnel: press Continue first, so it is finished")

    for it in run.get("items") or []:
        if it.get("phase") in (*REDIRECTED, *TOUCHING):          # (its Iran server is off: the helper leaves the list, and the reconcile takes its rules off when the server is back)
            _remove_temp(it)
            _give_standby_back(it)

    with _LOCK:
        _archive(run)

        if run:
            _forget(run["id"])

    return state()


def _archive(run: dict) -> None:
    if not run:
        return

    row = {"at": int(time.time()), "old": run["old"]["name"], "from": run["old"]["host"], "to": run["new"]["host"], "status": run["status"], "why": run.get("why") or "", "secs": int(time.time()) - int(run.get("started") or time.time())}
    st.put("replace", {"history": [*(st.get("replace").get("history") or []), row][-10:]})


def state() -> dict:
    """What the page shows: the run in hand with its steps and tunnels, the last ones, and (1.69.365) the temporary tunnels that still empty in the background."""
    doc = st.get("replace")
    helpers = [dict(h) for h in doc.get("helpers") or []]
    out: dict = {"run": None, "runs": [], "history": list(doc.get("history") or [])[::-1], "late": [{"name": x["name"], "now": x.get("now") or ""} for x in doc.get("late") or []],
                 "helpers": [{"name": h["name"], "temp": h["temp"], "left": h.get("left")} for h in helpers],
                 "leaving": [{"name": x["name"], "was": x["was"], "host": x["host"], "mins": max(0, -(-(int(x["after"]) - int(time.time())) // 60))} for x in doc.get("leaving") or []]}          # (1.69.423)

    for run in _all(doc):
        past = run["status"] not in ("running", "done") and bool(_standing(run))          # (it cannot be given up now: `close` says why)
        mine = {h["temp"]: h for h in helpers}
        row = {"id": run["id"], "status": run["status"], "why": run.get("why") or "", "old": run["old"], "new": run["new"], "role": run["role"], "aid": run.get("aid") or 0, "started": run.get("started"),
                      "stopping": bool(run.get("stop")) and run["status"] == "running", "past": past, "quick": bool(run.get("quick")), "steps": progress(run),
                      "can_skip": run["status"] == "running" and not run.get("stop") and any(it.get("phase") in WAITING for it in run.get("items") or []),
                      "tunnels": [_shown(it, mine.get(it.get("temp") or "") if it.get("phase") == "done" else None) for it in run.get("items") or []]}
        out["runs"].append(row)          # (1.69.427) every replacement in hand; `run` stays the first of them, as before

    out["run"] = out["runs"][0] if out["runs"] else None
    return out


def _shown(it: dict, helper: dict | None) -> dict:
    """One tunnel of a run for the page. `helper`: it is on the new server and its temporary tunnel still empties in the background."""
    return {"name": it["name"], "iran": it["iran"], "phase": it.get("phase"), "label": HELPER_LABEL if helper else PHASE_LABELS.get(it.get("phase") or "wait", ""),
            "left": helper.get("left") if helper else it.get("left"), "helper": bool(helper)}


# ------------------------------------------------------------------ marks: the Doctor keeps its hands off
def _guard(ids: list[int], on: bool) -> None:
    with session() as db:
        for t in db.scalars(select(Tunnel).where(Tunnel.id.in_(ids))):
            rec = dict(t.record or {})

            if on and not rec.get("protected"):
                rec["protected"] = rec["replace_guard"] = True
            elif not on and rec.pop("replace_guard", None):
                rec.pop("protected", None)
            else:
                continue

            t.record = rec


def _flag(tunnel_id: int, **flags) -> None:
    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is not None:
            t.record = {**(t.record or {}), **flags}


class _hold:
    """The tunnel in hand is in the Doctor's list of repairs: no other job restarts, retypes or moves it meanwhile. Waits for a repair that already runs."""

    def __init__(self, aid: int, name: str):
        self.aid, self.name = aid, name

    def __enter__(self):
        for _ in range(180):
            with autopilot._LOCK:
                if self.name not in autopilot._BUSY:
                    autopilot._BUSY[self.name] = self.aid
                    return self

            _rest(5)

        raise Halt(f"another job has been working on {self.name} for a quarter of an hour")

    def __exit__(self, *exc):
        with autopilot._LOCK:
            if autopilot._BUSY.get(self.name) == self.aid:
                autopilot._BUSY.pop(self.name, None)


# ------------------------------------------------------------------ the story
def _work(aid: int, run_id: str) -> None:
    with _as(run_id):
        _work_on(aid, run_id)


def _work_on(aid: int, run_id: str) -> None:
    try:
        _patch(aid=aid)
        run = _load()
        steps = STEPS[run["role"]]
        _say(aid, f"Replacing {run['old']['name']} ({run['old']['host']}) by {run['new']['host']}.")

        for key in steps[steps.index(run["step"]):]:
            _rest(0)
            _patch(step=key)
            _say(aid, f"— {LABELS[key]}")
            _RUN[key](aid)

        run = _patch(status="done", why="")
        mins = max(1, (int(time.time()) - int(run["started"])) // 60)

        with session() as db:
            emit(db, "ok", "servers", f"{run['old']['name']} now runs on {run['new']['host']} (it was {run['old']['host']}): replaced in {mins} minutes.", run["old"]["name"])

        failover._notice(f"✅ {run['old']['name']}: {run['old']['host']} → {run['new']['host']}, replaced in {mins} minutes.")
        autopilot._say(aid, f"Done: {run['old']['name']} runs on {run['new']['host']}. The old machine can be cancelled at its provider.", done=True, ok=True)
    except Interrupted:
        log.info("replace: the panel stops; the replacement goes on after the start")
    except Exception as e:  # noqa: BLE001  the boundary of the story: whatever went wrong, the run is written down as stopped and the marks are taken off
        if jobs.stopping():          # (what failed now failed because the panel stops)
            return

        _ended(aid, e)
    finally:
        with _LOCK:
            _LIVE.discard(run_id)


def _ended(aid: int, e: Exception) -> None:
    by_hand = isinstance(e, Stopped)
    why = str(getattr(e, "detail", "") or e)[:300] or type(e).__name__

    if not isinstance(e, (RuntimeError, ValueError, SSHError)) and not hasattr(e, "detail"):
        log.exception("replace: an unexpected error")
        why = "an unexpected error: " + why

    run = _patch(status="stopped" if by_hand else "failed", why=why, stop=False)
    _guard([it["old_id"] for it in run.get("items") or []], False)

    with session() as db:
        emit(db, "info" if by_hand else "warn", "servers", f"The replacement of {run['old']['name']} {'was stopped' if by_hand else 'stopped'} at “{LABELS[run['step']]}”: {why}", run["old"]["name"])

    on_helper = [it["name"] for it in _standing(run)]
    note = f" The users of {', '.join(on_helper)} ride a temporary tunnel to the new server: the Doctor restarts it but cannot move it, so press Continue soon." if on_helper else ""

    if not by_hand or on_helper:
        failover._notice(f"⚠️ {run['old']['name']}: the replacement {'was stopped' if by_hand else 'stopped'} at “{LABELS[run['step']]}”" + ("." if by_hand else f": {why}.") + note)

    autopilot._say(aid, ("Stopped. " if by_hand else f"Stopped: {why}. ") + "The replacement itself cut nobody; Continue goes on from here." + note, done=True, ok=False)


# ---- prepare
def _prepare(aid: int) -> None:
    from . import onboard

    run = _load()
    new, old = _server(run["new"]["id"]), _server(run["old"]["id"])

    if not new:
        raise Halt("the new server is not in the list any more")

    res = onboard.run(new["id"], ("read", "gre") if _tunnels_on(run["old"]["id"]) else ("read",))          # (1.69.423: a server no tunnel ends on has no link to look at)

    if res.get("read") != "ok":
        raise Halt(f"the new server could not be read ({str(res.get('read') or 'no answer')[:160]})")

    _say(aid, f"{new['name']} answers and is read.")

    for key in ("hardening", "noipv6", "dnsenc"):          # (a server the Doctor leaves alone is left alone under its new machine too)
        skip = list(st.get(key).get("skip") or [])

        if {str(x) for x in skip} & {str(run["old"]["id"]), run["old"]["name"]} and str(new["id"]) not in {str(x) for x in skip}:
            st.put(key, {"skip": [*skip, new["id"]]})

    if old and old["online"] is not False:
        keys = _copy_keys(aid, old, new)
        _patch(keys=keys)


def _copy_keys(aid: int, old: dict, new: dict) -> list[str]:
    from . import nodes

    mine = (nodes._pubkey().split() + ["", ""])[1]
    keys = [k for k in (clean_key(x) for x in _look(old).get("keys") or []) if k and k.split()[1] != mine]

    for k in keys:
        run_action(_node_of(new), "add_pubkey", {"PUB": k}, timeout=30)

    if keys:
        _say(aid, f"{len(keys)} SSH key(s) of {old['name']} are on the new server too.")

    return keys


# ---- node
def _make_node(aid: int) -> None:
    from . import panels

    run = _load()
    n = run.get("node")

    if not n:
        _say(aid, "The old server carries no node: nothing to make.")
        return

    c = panels.cred_for(n["panel_id"])
    new = _server(run["new"]["id"])
    _all, mine, _else = pg_nodes._node_on(c, new)
    raw = pg_nodes._node_raw(c, n["id"])
    old = pg_nodes.public_node(raw)

    if dnstunnel.is_dns_core(c, old["core_config_id"]):          # (1.69.440: the tunnel answers on port 53 - the system's resolver must give it up before the node starts)
        out = run_action(_node_of(new), "dnstun_prep", timeout=90)
        busy = next((x[5:].strip() for x in out.splitlines() if x.startswith("BUSY ")), "")

        if busy and mine is None:
            raise Halt(f"port 53 of the new server is taken ({busy[:80]}): the DNS tunnel needs it")

        _say(aid, "Port 53 is free for the DNS tunnel.")

    if mine is None:
        name = n.get("temp") or spare_name(n["name"], "new", {x["name"] for x in _all}, 40)
        n = {**n, "temp": name}
        _patch(node=n)
        sub = pg_nodes.make_start(c, new["id"], {"name": name, "core_config_id": old["core_config_id"], "usage_coefficient": old["coefficient"]})
        _say(aid, f"Making the node {name} on the new server, with the core config of {n['name']} (a few minutes)…")
        ok, story = _follow(sub, NODE_WAIT)

        if not ok:
            raise Halt(f"the node could not be made: {(story or ['?'])[-1][:200]}")

        _all, mine, _else = pg_nodes._node_on(c, new)

        if mine is None:
            raise Halt("the node was made but the panel does not show it")
    elif mine["core_config_id"] != old["core_config_id"]:
        raise Halt(f"the new server already is the node {mine['name']}, with another core config than {n['name']}: give it the same one first")

    cur = pg_nodes._node_raw(c, mine["id"])
    extra = {k: raw[k] for k in ("data_limit", "data_limit_reset_strategy", "reset_time", "default_timeout", "internal_timeout", "keep_alive", "usage_coefficient") if raw.get(k) is not None and raw.get(k) != cur.get(k)}

    if extra:
        pg_nodes.node_edit(c, mine["id"], extra)
        _say(aid, "The limits of the old node are on it too.")

    last = pg_nodes._wait_connected(c, mine["id"])

    if last.get("status") != "connected":
        raise Halt(f"the new node is not connected ({last.get('status') or '?'}: {last.get('message') or 'no reason given'})")

    _patch(node={**n, "new_id": mine["id"], "temp": mine["name"]})
    _say(aid, f"The node {mine['name']} is connected.")


def _follow(aid: int, limit: int) -> tuple[bool, list[str]]:
    """Wait for another story; a shutdown of the panel ends the wait at once."""
    end = time.time() + limit

    while time.time() < end:
        ok, story = autopilot._wait(aid, 6)

        if story != ["timed out"]:
            return ok, story

        _rest(0, stoppable=False)

    return False, ["timed out"]


# ---- secure
def _secure(aid: int) -> None:
    from . import hardening

    run = _load()
    skip = {str(x) for x in st.get("hardening").get("skip") or []}

    if str(run["new"]["id"]) in skip:
        _say(aid, "The Doctor leaves this server alone (Abuse rules, key-only SSH): nothing is put on it.")
        return

    row = next((s for s in hardening._servers() if s["id"] == run["new"]["id"]), None)

    if row is None:
        raise Halt("the new server is not in the list any more")

    if not row["facts"].get("abuse_rules"):
        st_, why = hardening._do_abuse(row)
        hardening._note(row["id"], "abuse", st_, why)
        _say(aid, "The Abuse rules are on." if st_ == "on" else f"The Abuse rules could not be put on now ({why[:140]}): the Doctor tries again by itself.")


def _keyonly(aid: int) -> None:
    """(1.69.423) The password login goes off as on the old server - at the final check, when the users have been handed over: it is half a minute nobody has to wait for any more."""
    from . import hardening

    run = _load()
    old = _server(run["old"]["id"])

    if str(run["new"]["id"]) in {str(x) for x in st.get("hardening").get("skip") or []} or not run.get("keys") or ((old or {}).get("facts") or {}).get("pwauth") != "no":
        return

    row = next((s for s in hardening._servers() if s["id"] == run["new"]["id"]), None)

    if row is None or row["facts"].get("pwauth") == "no":
        return

    st_, why = hardening._do_keyonly(row, run["keys"])
    hardening._note(row["id"], "keyonly", st_, why)
    _say(aid, "The password login is off, as on the old server: your SSH keys open it." if st_ == "on" else f"The password login stays on for now ({why[:140]}).")


# ---- ports
def _ports(aid: int) -> None:
    run = _load()
    want = {t for it in run["items"] for _, t in pairs_of(it["ports"])}

    if not want:
        _say(aid, "No tunnel delivers to this server: nothing to check.")
        return

    old, new = _server(run["old"]["id"]), _server(run["new"]["id"])
    silent: set[int] = set()
    dead = not old or old["online"] is False

    if not dead:
        try:
            silent = want - _listening(old)
        except (SSHError, ValueError, RuntimeError) as e:
            _say(aid, f"{old['name']} could not be asked which ports answer on it ({str(e)[:100]}): all of them are asked for.")

    need, end, left = want - silent, time.time() + PORTS_WAIT, want

    while need:
        left = need - _listening(new)

        if not left:
            break

        if time.time() > end and dead and left != need:          # (a dead server cannot say which of its ports answered: the ones that answer now are enough to bring its users back)
            silent |= left
            break

        if time.time() > end:
            raise Halt(f"nothing listens on port {', '.join(str(p) for p in sorted(left))} of the new server, but the tunnels deliver to it: give the new node the same inbounds. No tunnel was touched")

        _rest(10)

    _patch(silent=sorted(silent))
    _say(aid, f"{len(want - silent)} port(s) answer on the new server" + (f"; nothing answers on port {', '.join(str(p) for p in sorted(silent))}, " + ("the old server is off and cannot be asked." if dead else "on the old server neither.") if silent else "."))


# ---- tunnels
def _tunnels(aid: int) -> None:
    """The first tunnel goes alone until its users have really arrived on the new server: what is wrong with the new server shows on one tunnel, and nothing else is touched. Then the others follow, a few at a time: they are
    BUILT one after the other (`_BUILDING`), only the long waits for open connections run side by side."""
    end = time.time() + MOVE_WAIT

    while True:
        moving = _gather()
        items = _load()["items"]
        todo = [it for it in items if it["phase"] != "done" and it["name"] not in moving]

        if todo:
            _round(aid, items, todo)
            continue

        if not moving:
            break

        if time.time() > end:
            raise Halt(f"the Doctor has been moving {', '.join(sorted(moving))} for hours: look at Tunnel Doctor → Moves")

        _rest(LOOK_EVERY)          # (a move of the Doctor is finished first: half an hour at the most)

    if not items:
        _say(aid, "No tunnel ends on this server.")


def _round(aid: int, items: list[dict], todo: list[dict]) -> None:
    todo.sort(key=lambda it: -(PHASES.index(it["phase"]) if it["phase"] in PHASES else -1))          # (after a restart or a Continue: what is past its handover first)
    proved, broken = threading.Event(), threading.Event()

    if any(it["phase"] in PHASES and PHASES.index(it["phase"]) > PHASES.index("switch") for it in items):
        proved.set()

    mine = getattr(_CUR, "id", None)

    def work(it: dict, first: bool) -> Exception | None:
        _CUR.id = mine          # (a thread of the pool: it works on the replacement of the thread that called it)

        try:
            while not first and not proved.is_set():
                if broken.is_set():
                    return None

                _rest(1)

            _rest(0, stoppable=it["phase"] in ("wait", "build", "switch", "drain"))          # (Stop was pressed while it waited for a free hand: nothing is begun)

            with _hold(aid, it["name"]):
                _one(aid, it["old_id"], proved)
        except Exception as e:  # noqa: BLE001  one tunnel's trouble is told at the end; the others go on
            if first and not proved.is_set():
                broken.set()

            if not isinstance(e, (Interrupted, Stopped)):
                _say(aid, f"{it['name']}: {str(getattr(e, 'detail', '') or e)[:200]}")

            return e

        return None

    with ThreadPoolExecutor(SIDE_BY_SIDE, thread_name_prefix="replace") as ex:
        ends = [e for e in ex.map(lambda p: work(p[1], p[0] == 0), enumerate(todo)) if e is not None]

    for kind in (Interrupted, Stopped):
        if any(isinstance(e, kind) for e in ends):
            raise next(e for e in ends if isinstance(e, kind))

    if ends:
        left = [it["name"] for it in _load()["items"] if it["phase"] != "done"]
        raise Halt(f"{len(items) - len(left)} of {len(items)} tunnels are on the new server; {', '.join(left)} not yet: {str(getattr(ends[0], 'detail', '') or ends[0])[:200]}")


def _turn(it: dict) -> None:
    """The turn of a tunnel has come: is it still what the list says? From now on the Doctor repairs it but does not move it (until then a tunnel whose Iran server is cut is moved as always)."""
    row, iran = _row(it["old_id"]), _server(it["iran_id"])

    if not row or row["name"] != it["name"] or row["iran_id"] != it["iran_id"]:
        raise Halt("it was changed while it waited for its turn: press Continue")

    if iran.get("online") is False:
        raise Halt(f"its Iran server {iran['name']} is off now")


def _one(aid: int, old_id: int, proved: threading.Event | None = None) -> None:
    """One tunnel through its phases, from the one it is in. `proved` is set when its users have arrived on the new server."""
    it, again = _item(old_id), 0

    if it["phase"] == "undo":          # (a way back that a restart or a server that did not answer cut short is finished first)
        _undo(aid, old_id)
        it = _item(old_id)

    if it["phase"] == "wait":
        _turn(it)
        it = _patch_item(old_id, phase="build", map="", left=None)

    if _old_row(it):
        _guard([old_id], True)          # (after a Continue the marks are put again)

    while it["phase"] != "done":
        phase = it["phase"]

        try:
            _PHASE[phase](aid, it)
        except Interrupted:
            raise
        except Again as e:
            again += 1

            if again > 2:
                raise

            _say(aid, f"{e}: the users go back to the temporary tunnel and it is built again.")
            it = _patch_item(old_id, phase="final")          # (written first: from here on the reconcile puts the redirect too)
            _helper_drop(it.get("temp") or "")          # (a Continue found it in `clean` with its temporary tunnel already handed to the job: the users ride that tunnel again, the job must not take it away)
            _redirect_on(it)
            continue
        except Exception:
            if jobs.stopping():          # (what failed now failed because the panel stops: it goes on after the start)
                raise

            _guard([old_id], False)          # (first of all: when its Iran server died the failover may have it at once)

            if phase in ("build", "switch", "drain") or (phase == "remove" and _old_row(it)):          # the old tunnel still stands: everything goes back to it
                _undo(aid, old_id)

            raise

        it = _patch_item(old_id, phase=PHASES[PHASES.index(phase) + 1])

        if phase == "switch" and proved is not None:
            proved.set()


def _old_row(it: dict) -> dict:
    """The OLD tunnel, {} when it is gone (the id alone does not say it: the table may give the id of a removed row to a new one)."""
    row = _row(it["old_id"])
    return row if row and row["name"] == it["name"] and row["foreign_id"] == _load()["old"]["id"] else {}


def _temp_row(it: dict) -> dict:
    return _row(name=it["temp"]) if it.get("temp") else {}


def _up(tunnel_id: int, tries: int = 1) -> bool:
    """Is the tunnel up right now (checked, not remembered)? `tries`: one that was just built, or whose check met a hiccup, is looked at again after a few seconds."""
    for i in range(tries):
        if i:
            _rest(5, stoppable=False)

        tunnels.check_tunnel(tunnel_id)

        if _row(tunnel_id).get("state") in ("up", "degraded"):
            return True

    return False


def _shut(tunnel_id: int, users: dict[int, int]) -> list[int]:
    """The users' ports of which the tunnel's end refuses a connection (asked on the Iran server itself). `users`: the tunnel's own port -> the users' port."""
    row = _row(tunnel_id)
    out = run_action(_node_of(_server(row["iran_id"])), "ports_carry", {"CHECK": " ".join(str(int(p)) for p in row["ports"])}, timeout=60)
    return sorted(users.get(int(ln.split()[1]), int(ln.split()[1])) for ln in out.splitlines() if ln.startswith(("CLOSED ", "NOCONNECT ")))


def _allowed_shut(it: dict) -> set[int]:
    """The users' ports whose service answers on neither server: a closed connection there is not the tunnel's fault."""
    silent = set(_load().get("silent") or [])
    return {a for a, b in pairs_of(it["ports"]) if b in silent}


def _raise_tunnel(aid: int, name: str, ports: str, users: dict[int, int], it: dict, kinds: list[str]) -> tuple[int, str]:
    """Build tunnel `name` between the item's Iran server and the new server with the first of `kinds` that comes up and carries on every port. (its id, its type); Halt when none does."""
    while not _BUILDING.acquire(timeout=1):
        _rest(0, stoppable=it["phase"] == "build")

    try:
        return _raise_now(aid, name, ports, users, it, kinds)
    finally:
        _BUILDING.release()


def _raise_now(aid: int, name: str, ports: str, users: dict[int, int], it: dict, kinds: list[str]) -> tuple[int, str]:
    new_id, last = _load()["new"]["id"], ""

    for kind in kinds:
        for again in range(2):          # (a busy server makes a build give up after 30 s: that one is worth a second try)
            _rest(0, stoppable=it["phase"] == "build")
            _say(aid, f"{it['name']}: building {kind}…")

            try:
                ok, story = _follow(autopilot._build_kind({"name": name, "ports": ports}, it["iran_id"], new_id, kind, build_opts(kind, it)), 900)
            except (ValueError, RuntimeError, SSHError) as e:
                ok, story = False, [str(e)]

            row = _row(name=name)
            last = (story or ["?"])[-1][:200]

            if ok and row and row["foreign_id"] == new_id:
                bad = sorted(set(_shut(row["id"], users)) - _allowed_shut(it)) if _up(row["id"], 4) else list(users.values())

                if not bad:
                    return row["id"], kind

                last = f"port {', '.join(str(x) for x in bad)} carries nothing"

            if row and row["foreign_id"] == new_id:
                _drop(it, row["id"])

            _say(aid, f"{it['name']}: {kind} did not work ({last}).")

            if "timeout" not in last.lower() or again:
                break

            _rest(20, stoppable=it["phase"] == "build")

    raise Halt(f"{it['name']}: no tunnel type works between {it['iran']} and the new server (the last one said: {last})")


def _sweep_args(tunnel_id: int) -> dict:
    """The action that takes the tunnel's files off its Iran server, with its parameters - read while the row is there (`builder.delete_tunnel` removes the row even when a server did not do it)."""
    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None:
            return {}

        if (t.type or "").lower() in ("backpack", "paqet", "chisel", "xtun"):
            return {"action": "other_remove", "params": build_other.remove_args(t)[0]}

        tr = t.transport or "tcpmux"
        return {"action": "remove_tunnel_files", "params": {"NAME": tunnels.sname(t), "PORT": str(int(t.port or 0)), "TRANSPORT": tr if tr in ("tcp", "tcpmux", "wsmux", "wssmux") else "tcpmux"}}


def _sweep(it: dict, args: dict) -> str:
    """Take a removed tunnel's leftovers off the Iran server: its unit would keep the users' ports, and nothing could be built on them. "" when they are gone, else what the server said."""
    said = ""

    for i in range(4):
        if i:
            _rest(15, stoppable=False)

        try:
            run_action(_node_of(_server(it["iran_id"])), args["action"], args["params"], timeout=90)
            return ""
        except (SSHError, ValueError) as e:
            said = str(e)[:160] or type(e).__name__

    return said


def _left_on_iran(results: list[str]) -> bool:
    return any(r.startswith("Iran: not") for r in results or [])


def _drop(it: dict, tunnel_id: int) -> None:
    """Remove a tunnel this replacement built."""
    _guard([tunnel_id], False)

    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None:
            return

        if (t.record or {}).get("protected") and (t.record or {}).get("replace_temp"):
            t.record = {k: v for k, v in t.record.items() if k != "protected"}

    args = _sweep_args(tunnel_id)

    if _left_on_iran(builder.delete_tunnel(tunnel_id, skip_offline=True)) and not _iran_dead(it) and (said := _sweep(it, args)):
        log.warning("replace: a tunnel of %s was not taken off its Iran server: %s", it["name"], said)


def _ph_build(aid: int, it: dict) -> None:
    pairs = pairs_of(it["ports"])
    row = _temp_row(it)

    if row and not (it.get("map") and it.get("proven") and _up(row["id"], 3)):          # (left by a restart in the middle of the build, before it was proved: not trusted)
        _drop(it, row["id"])
        row = {}

    if not row:
        taken = standby._taken_ports(it["iran_id"]) | _listening(_server(it["iran_id"]))
        snap = autopilot._snapshot(it["old_id"])
        protos = "tcp udp" if (snap["record"].get("opts") or {}).get("accept_udp") else "tcp"
        names = failover._taken_names()

        with _LOCK:          # (the other tunnels of this replacement choose at the same time)
            others = [x for x in _load()["items"] if x["old_id"] != it["old_id"]]
            held = {int(p) for x in others if x["iran_id"] == it["iran_id"] for pair in filter(None, str(x.get("map") or "").split(",")) for p in pair.split(":")}
            temp = temp_ports([a for a, _ in pairs], taken | held)
            name = it.get("temp") or temp_tunnel_name(it["name"], names | {x.get("temp") or "" for x in others})
            it = _patch_item(it["old_id"], temp=name, map=",".join(f"{a}:{temp[a]}" for a, _ in pairs), protos=protos, opts=dict(snap["record"].get("opts") or {}), hand=bool(snap["record"].get("custom_name")))

        standby._mark(name, False, manual=True)          # (the temporary tunnel gets no standby: its build would stand in the way of the next one)
        tid, kind = _raise_tunnel(aid, name, ",".join(f"{temp[a]}={b}" for a, b in pairs), {temp[a]: a for a, _ in pairs}, it, temp_kinds(it["kind"]))
        _flag(tid, protected=True, replace_temp=True)
        _patch_item(it["old_id"], proven=kind)
        _say(aid, f"{it['name']}: a temporary {kind} tunnel to the new server is up and carries on every port; the users are still on the old one.")


def _ph_switch(aid: int, it: dict) -> None:
    """The order matters: the redirect is put ABOVE whatever stands there (the tunnel may be down, with its users on its standby), and only `_ph_drain` takes the standby away, when nobody is on it any more."""
    old, name = _old_row(it), it["name"]
    doc = st.get("standby")

    if "standby_off" not in it:
        it = _patch_item(it["old_id"], standby_off=name in (doc.get("optout") or {}), standby_was=name in (doc.get("marked") or {}))

    n_row = _temp_row(it)

    if not n_row or not _up(n_row["id"], 3):
        raise Halt(f"{name}: the temporary tunnel is not up any more")

    before = _open_on([it["old_id"] if old else 0, _standby_id(name)])
    standby._touch(it["iran_id"])
    _patch_item(it["old_id"], redirect=True)
    _redirect_on(it)
    _patch_item(it["old_id"], switched=int(time.time()), left=before)
    _say(aid, f"{name}: new connections go to the new server now; {before if before is not None else 'the'} open connection(s) stay on the old tunnel until they end by themselves.")

    if (before or 0) >= ARRIVE_MIN:          # the proof from the users' side: they arrive
        end, came = time.time() + ARRIVE_WAIT, None

        while time.time() < end:
            _rest(10)
            came = failover._open_conns(n_row["id"])

            if came:
                break

        if came == 0:
            _patch_item(it["old_id"], mute=True)          # (up, but nobody comes through it: `_undo` does not leave the users there)
            raise Halt(f"{name}: {before} connections were open, but not one new connection came through the new tunnel in {ARRIVE_WAIT} seconds")

        if came:
            _say(aid, f"{name}: {came} connection(s) ride the new server already.")


def _standby_id(name: str) -> int:
    s = standby._view(name)["s"]
    return int(s["id"]) if s else 0


def _open_on(ids: list[int]) -> int | None:
    """The open connections of several tunnels together (0 = no such tunnel); None when one of them cannot be told."""
    got = [failover._open_conns(i) for i in ids if i]
    return None if None in got else sum(got)


def _redirect_on(it: dict) -> None:
    out = run_action(_node_of(_server(it["iran_id"])), "standby_on", {"NAME": it["temp"], "MAP": it["map"], "PROTOS": it["protos"]}, timeout=40)
    m = re.search(rf"STANDBY_ON {re.escape(it['temp'])} (\d+)", out)

    if not m or int(m.group(1)) != len(it["map"].split(",")) * len(it["protos"].split()):
        raise Halt("the Iran server did not take the redirect: " + (out.split("STANDBY_FAIL", 1)[-1].strip() if "STANDBY_FAIL" in out else out.strip())[-160:])


def _limit() -> int:
    """How long the open connections of an old tunnel are waited for: half an hour (the owner, 2026-11-29), or a quarter of an hour when he ticked that for this replacement (2026-12-22)."""
    return QUICK_LIMIT if _load().get("quick") else DRAIN_LIMIT


def _drain(aid: int, it: dict, ids: list[int], since: int, label: str, watch=None, stoppable: bool = True, limit: int = DRAIN_LIMIT) -> None:
    """Wait until the open connections of these tunnels have ended, `limit` seconds from `since` at the most (half an hour). `watch`: a function that gives the row of the tunnel that carries the users meanwhile - Halt when it goes down."""
    seen: list[int | None] = []
    sick = 0

    while True:
        n = _open_on(ids)
        seen.append(n)
        _patch_item(it["old_id"], left=n)

        if settled(seen):
            _say(aid, f"{it['name']}: {label} is empty.")
            return

        if _skipped(since):
            _say(aid, f"{it['name']}: you skipped the wait; {n if n is not None else 'some'} connection(s) were still open on {label}: they reconnect through the new one.")
            return

        if time.time() - since > limit:
            _say(aid, f"{it['name']}: {n if n is not None else 'some'} connection(s) are still open on {label} after {limit // 60} minutes; they reconnect through the new one.")
            return

        if watch:
            if _iran_dead(it):
                raise Halt(f"{it['name']}: its Iran server {it['iran']} is off")

            row = watch()
            sick = 0 if row and (row.get("state") in ("up", "degraded") or _up(row["id"])) else sick + 1

            if sick >= 3:
                raise Halt(f"{it['name']}: the tunnel to the new server went down")

        for _ in range(max(1, LOOK_EVERY // 5)):          # (a look every twenty seconds; a press of Skip is heard within five)
            _rest(5, stoppable=stoppable)

            if _skipped(since):
                break


def _ph_drain(aid: int, it: dict) -> None:
    if not _temp_row(it):
        raise Halt(f"{it['name']}: the temporary tunnel is gone")

    ids = [it["old_id"] if _old_row(it) else 0, _standby_id(it["name"])]

    if any(ids):
        _drain(aid, it, ids, it["switched"], "the old tunnel", watch=lambda: _temp_row(it), limit=_limit())

    if not _carries(it):
        raise Halt(f"{it['name']}: the temporary tunnel is not up, so the old one is not removed")

    _standby_away(it["name"])


def _carries(it: dict) -> bool:
    """The temporary tunnel is up, and the redirect that leads the users to it really stands (a firewall that was flushed, a Continue hours later): it is put once more, which changes nothing when it is there."""
    row = _temp_row(it)

    if not row or not _up(row["id"], 3):
        return False

    _redirect_on(it)
    return True


def _standby_away(name: str) -> None:
    """The standby of the old tunnel leads to the OLD server: it goes, and no new one is built before the tunnel stands on the new server."""
    standby._mark(name, False, manual=True)

    for i in range(30):
        if i:
            _rest(10)

        try:
            standby.let_go(name)
        except (SSHError, ValueError, RuntimeError) as e:          # (its redirect still stands: a plain removal would park a rule above ours - tried again)
            log.info("replace: the handover of %s could not be ended yet: %s", name, str(e)[:120])
            continue

        standby._safe_cleanup(name)

        if standby._view(name)["s"] is None and name not in standby._BUILDS:
            return

    raise Halt(f"the standby of {name} could not be taken away")


def _ph_remove(aid: int, it: dict) -> None:
    if _old_row(it):
        if not _carries(it):
            raise Halt(f"{it['name']}: the temporary tunnel is not up, so the old one is not removed")

        old, args = _server(_load()["old"]["id"]), _sweep_args(it["old_id"])
        _guard([it["old_id"]], False)
        res = builder.delete_tunnel(it["old_id"], trash=True, skip_offline=old.get("online") is False)
        it = _patch_item(it["old_id"], sweep=args if _left_on_iran(res) else None)
        comeback.drop(it["name"])          # (a wish to go back to another type was about the pair that is gone)
        _say(aid, f"{it['name']}: the old tunnel is removed (a copy is in Recently removed). The users are on the new server.")

    if it.get("sweep"):
        said = _sweep(it, it["sweep"])

        if said:
            raise Halt(f"{it['name']}: the old tunnel could not be taken off {it['iran']} and keeps its ports there ({said})")

        _patch_item(it["old_id"], sweep=None)


def _own_ports(it: dict) -> dict[int, int]:
    return {a: a for a, _ in pairs_of(it["ports"])}


def _final_row(it: dict) -> dict:
    """The tunnel under its own name to the new server, when it is up and every port carries; else {}."""
    row = _row(name=it["name"])

    if not row or row["foreign_id"] != _load()["new"]["id"] or not _up(row["id"], 3) or set(_shut(row["id"], _own_ports(it))) - _allowed_shut(it):
        return {}

    return row


def _ph_final(aid: int, it: dict) -> None:
    pairs, row = pairs_of(it["ports"]), _final_row(it)

    if row:
        tid = row["id"]
    else:
        row = _row(name=it["name"])

        if row and (row["foreign_id"] != _load()["new"]["id"] or row["iran_id"] != it["iran_id"]):
            raise Halt(f"the tunnel called {it['name']} stands between other servers now, and it is not up")

        if row:
            _drop(it, row["id"])

        tid, kind = _raise_tunnel(aid, it["name"], ",".join(f"{a}={b}" for a, b in pairs), _own_ports(it), it, final_kinds(it["kind"], it.get("proven") or ""))
        _say(aid, f"{it['name']}: built as {kind} on its own ports, up, and every port carries.")

    if it.get("hand"):
        _flag(tid, custom_name=True)

    _patch_item(it["old_id"], new_id=tid)


def _helper_up(it: dict) -> bool:
    row = _temp_row(it)
    return bool(row) and not _iran_dead(it) and _up(row["id"], 2)


def _ph_back(aid: int, it: dict) -> None:
    if not _final_row(it):          # (hours may have passed since it was built: a Continue, a restart of the panel)
        raise (Again if _helper_up(it) else Halt)(f"{it['name']}: the tunnel on its own ports does not carry")

    standby._rules_off(_node_of(_server(it["iran_id"])), it["temp"], park=True)
    _patch_item(it["old_id"], backed=int(time.time()))
    _say(aid, f"{it['name']}: new connections ride the tunnel itself again.")


def _ph_clean(aid: int, it: dict) -> None:
    """(1.69.365; the owner, 2026-12-22: "see whether the transfer can be made faster") Nothing is waited for here any more. On the first real servers this wait took its whole half hour every time - a busy tunnel always
    holds a few long connections - while the users had been on the new server for a long time. The temporary tunnel is handed to the job (`_helpers_look`): it leaves when its open connections have ended, half an hour at
    the most, exactly as before; the replacement goes on with the DNS records, the check and the name. From here on the tunnel under its own name is an ordinary tunnel of the Doctor, and its standby may be built AT
    ONCE: in the half hour in which nobody of this replacement watches it any more it must not stand without one."""
    row = _temp_row(it)

    if row and not _final_row(it):          # (one more look before it is let go: it fell in the very minute in which it got its ports back)
        raise (Again if _helper_up(it) else Halt)(f"{it['name']}: the tunnel on its own ports does not carry")

    _give_standby_back(it)

    if row:
        _helper_add(it)
        _say(aid, f"{it['name']}: done. Its temporary tunnel leaves by itself when the connections that are open on it have ended, half an hour at the most.")
    else:
        _remove_temp(it)
        _say(aid, f"{it['name']}: done.")

    _patch_item(it["old_id"], left=None)


def _remove_temp(it: dict) -> None:
    if it.get("redirect") and not _iran_dead(it):          # (an Iran server that is off: the reconcile takes the rules off when it is back - nobody asks for them then)
        standby._rules_off(_node_of(_server(it["iran_id"])), it["temp"])

    row = _temp_row(it)

    if row:
        _drop(it, row["id"])

    if it.get("temp"):
        standby.clear_optout(it["temp"])


def _give_standby_back(it: dict) -> None:
    if it.get("standby_off") is False:          # (the owner had not switched it off)
        if it.get("standby_was"):
            standby._mark(it["name"], True)
        else:
            standby.clear_optout(it["name"])          # (the automatic standby may build one)


def _undo(aid: int, old_id: int) -> None:
    """Up to `drain` the old tunnel stands untouched: new connections go back to it, the temporary tunnel is emptied and removed; the tunnel waits for its turn again. ONE exception: the old tunnel is down and the temporary
    one carries - then the users stay where they are (the phase is `drain`) and Continue goes on from there. Halt when the way back could not be finished: Continue does it first."""
    it = _item(old_id)
    dead = _iran_dead(it)
    old_up = not dead and bool(_old_row(it)) and _up(old_id, 2)

    if it.get("redirect") and not old_up and not it.get("mute") and _helper_up(it):
        _patch_item(old_id, phase="drain", switched=it.get("switched") or int(time.time()))
        _say(aid, f"{it['name']}: the old tunnel is down, so its users stay on the temporary tunnel to the new server.")
        return

    it = _patch_item(old_id, phase="undo")

    try:
        row = _temp_row(it)

        if it.get("redirect") and old_up:
            standby._rules_off(_node_of(_server(it["iran_id"])), it["temp"], park=True)
            standby.give_back(it["name"], "the replacement of its server was taken back and the tunnel is up")          # (a handover that still stood is hidden under the rule that was just parked)

            if row and it.get("switched"):
                _say(aid, f"{it['name']}: new connections go back to the old tunnel.")
                _drain(aid, it, [row["id"]], int(time.time()), "the temporary tunnel", stoppable=False)

        if it.get("temp"):          # (the old one is down and nobody is on the temporary one: its rules go at once, and a standby that carried the users before carries them again)
            _remove_temp(it)

        _give_standby_back(it)
        _patch_item(old_id, phase="wait", map="", left=None, switched=0, redirect=False, temp="", proven="", mute=False)
        _say(aid, f"{it['name']}: everything is as it was before.")
    except Interrupted:
        raise
    except (SSHError, ValueError, RuntimeError) as e:
        _say(aid, f"{it['name']}: the way back is not finished ({str(e)[:160]}).")
        raise Halt(f"{it['name']}: the way back is not finished: {str(e)[:160]}") from None


_PHASE = {"build": _ph_build, "switch": _ph_switch, "drain": _ph_drain, "remove": _ph_remove, "final": _ph_final, "back": _ph_back, "clean": _ph_clean}


# ---- an Iran server: the Doctor's own move
def _move(aid: int) -> None:
    run, tries = _load(), 0
    old_id, new_id = run["old"]["id"], run["new"]["id"]
    end = time.time() + MOVE_WAIT

    while True:
        left = [t for t in _tunnels_on(old_id) if t["enabled"]]
        tail = [x for x in failover._state()["finish"] if str(x.get("id") or "").split("-")[0] == str(old_id)]

        if not left and not tail:
            break

        if time.time() > end:
            raise Halt(f"the tunnels {', '.join(t['name'] for t in left)} are still on {run['old']['name']}")

        if tail:          # (the new tunnels stand and the records have followed: the old ones wait for their last users)
            _rest(LOOK_EVERY, stoppable=False)
            continue

        if tries >= 2:
            raise Halt(f"the move of {', '.join(t['name'] for t in left)} did not finish: look at Tunnel Doctor → Moves")

        tries += 1
        sub = failover.move_server(old_id, new_id)
        _patch(move_aid=sub)
        _say(aid, f"The Doctor moves {len(left)} tunnel(s) with their DNS records; the old ones stay until their users have left (half an hour at the most)…")
        _, story = _follow(sub, MOVE_WAIT)

        for line in (story or [])[-3:]:
            _say(aid, line)

    _say(aid, "Every tunnel is on the new server.")


# ---- dns
def _dns(aid: int) -> None:
    from . import panels, pg_hosts

    run = _load()
    old_ip, new_ip = run["old"]["host"], run["new"]["host"]
    recs, err = failover._fetch_records(old_ip) if dnsprov.accounts() else ([], "")

    if err:
        raise Halt(f"a DNS account did not answer ({err[:160]}): its records could not follow")

    failed, logged = [], []

    for r in recs:
        try:
            res = failover._apply_record(r, old_ip, new_ip)
            logged.append({"id": f"{run['id']}:{r['id']}", "at": int(time.time()), "plan_id": run["id"], "server": run["old"]["name"], "target": run["new"]["name"], "account": r["account"], "domain": r["domain"],
                           "record_id": str(r["id"]), "fqdn": r["fqdn"], "old": old_ip, "new": new_ip, "before": res.get("before"), "configs": [], "restored": False, "restored_at": None})
            _say(aid, f"DNS {r['fqdn']} ({r['account_name']}): {old_ip} → {new_ip}")
        except (RuntimeError, ValueError) as e:
            failed.append(f"{r['fqdn']}: {str(e)[:100]}")

    if logged:
        with failover._STATE_LOCK:
            s = failover._state()
            s["dns_log"].extend(logged)
            failover._save(s)

        _patch(dns_until=int(time.time()) + min(DRAIN_LIMIT, max(int(r.get("ttl") or 120) for r in recs) + 300))

    if failed:
        raise Halt("a DNS record did not follow - " + "; ".join(failed)[:240])

    hosts, herr = _hosts_naming(old_ip)

    if herr:
        raise Halt(f"the hosts of a panel could not be read ({'; '.join(herr)[:160]})")

    for h in hosts:
        pg_hosts.host_update(panels.cred_for(h["panel_id"]), h["id"], {"address": list(dict.fromkeys(new_ip if a == old_ip else a for a in h["address"]))})
        _say(aid, f"The host {h['remark']} of {h['panel']} names the new address.")

    if not recs and not hosts and not _load().get("dns_until"):
        _say(aid, "No DNS record and no host names the old address.")

    until = int(_load().get("dns_until") or 0)

    if until > time.time() and _server(run["old"]["id"]).get("online") is not False:          # (1.69.423: said, not waited for - `_finish` leaves the old server in the list until then)
        _say(aid, f"The DNS change needs about {max(1, (until - int(time.time())) // 60)} minute(s) to reach every device; the old server answers meanwhile, and nothing waits for it here.")


# ---- the server's own services
_CARRY_ROOTS = ("/opt/", "/var/lib/", "/usr/local/", "/etc/systemd/system/")
_CARRY_ETC = re.compile(r"^/etc/[A-Za-z0-9._-]*(nikatel|telegram|downloader)[A-Za-z0-9._-]*(/|$)")
_CARRY_NEVER = ("/var/lib/docker", "/var/lib/pg-node", "/opt/pg-node", "/var/lib/marzban", "/opt/marzban")


def parse_carry(out: str) -> dict:
    """Pure: the lines of a server's carry list -> {"package": [...], "user": [...], "path": [...], "unit": [...], "refused": [...]}; {} when it has none. A path outside the places a service of one's
    own lives in (never /root, never the SSH or login files) is refused, not copied."""
    got: dict = {"package": [], "user": [], "path": [], "unit": [], "refused": []}
    rules = {"package": r"[a-z0-9][a-z0-9.+-]{0,63}", "user": r"[a-z_][a-z0-9_-]{0,31}", "unit": r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}\.(service|timer)", "path": r"(/[A-Za-z0-9_@-][A-Za-z0-9._@-]*)+"}

    for line in (out or "").splitlines():
        kind, _, value = line.strip().partition(" ")
        value = value.strip().rstrip("/")

        if kind not in rules:
            continue

        ok = re.fullmatch(rules[kind], value) is not None and not (kind == "user" and value == "root")

        if ok and kind == "path":
            ok = (value.startswith(_CARRY_ROOTS) or _CARRY_ETC.match(value) is not None) and not any(value == x or value.startswith(x + "/") for x in _CARRY_NEVER)

        if ok:
            got[kind].append(value)
        else:
            got["refused"].append(f"{kind} {value[:80]}")

    return got if got["path"] or got["unit"] else {}


def _carry_list(s: dict) -> dict:
    return parse_carry(run_script(_node_of(s), "carry_look", timeout=40))


def _carry_transfer(old: dict, new: dict) -> None:
    """The archive from the old machine to the new one, through this host (kept only for the moment, readable by the panel alone)."""
    with tempfile.TemporaryDirectory(prefix="nk-carry-") as d:
        here = os.path.join(d, "carry.tgz")
        ssh.copy_file(_node_of(old), here, "/root/nikatel-carry.tgz", to_server=False, timeout=900)
        os.chmod(here, 0o600)
        ssh.copy_file(_node_of(new), here, "/root/nikatel-carry.tgz", to_server=True, timeout=900)


def _carry(aid: int) -> None:
    """(1.69.440, the owner: "if I press Replace, everything of it has to move - the YouTube downloader and the rest too") What the old server lists as its own goes to the new one. The services are
    stopped on the old machine for the copy (a bot must never run twice), started on the new one, and switched off on the old one only when they run there; anything that fails starts them again."""
    run = _load()

    if run.get("carried"):
        return

    old, new = _server(run["old"]["id"]), _server(run["new"]["id"])

    if not old or old["online"] is False:
        _say(aid, "The old server does not answer: services of its own (if it had any) could not be copied.")
        return

    got = _carry_list(old)

    if not got:
        _say(aid, "Nothing of its own to take along.")
        return

    if got["refused"]:
        _say(aid, f"Not copied (not a place for a service of one's own): {', '.join(got['refused'][:6])}.")

    units, paths = " ".join(got["unit"]), " ".join([*got["path"], "/etc/nikatel-carry.conf"])
    names = ", ".join(u.rsplit(".", 1)[0] for u in got["unit"]) or "its files"
    _say(aid, f"Taking along: {names} (a few minutes; they are stopped while they move)…")

    try:
        packed = run_action(_node_of(old), "carry_pack", {"PATHS": paths, "UNITS": units}, timeout=600)

        if not any(x.startswith("PACK ") and x.split()[1].isdigit() for x in packed.splitlines()):
            raise Halt("the old server could not pack its own services")

        _carry_transfer(old, new)
        out = run_action(_node_of(new), "carry_unpack", {"PACKAGES": " ".join(got["package"]), "USERS": " ".join(got["user"]), "UNITS": units}, timeout=900)
        dead = [x.split()[1] for x in out.splitlines() if x.startswith("UNIT ") and x.split()[-1] != "active"]

        if "UNPACK done" not in out or dead:
            run_action(_node_of(new), "carry_off", {"UNITS": units}, timeout=120)
            raise Halt(f"on the new server {', '.join(dead) + ' did not start' if dead else 'the copy could not be unpacked'}")
    except Exception:
        run_action(_node_of(old), "carry_back", {"UNITS": units}, timeout=120)
        _say(aid, f"{names} run on {old['name']} again.")
        raise

    run_action(_node_of(old), "carry_off", {"UNITS": " ".join(u for u in got["unit"] if "guard" not in u)}, timeout=120)
    _patch(carried=got["unit"])
    _say(aid, f"{names} run on the new server; on the old one they are switched off.")

    for h in run.get("helpers") or []:
        from . import panels

        try:
            pg_nodes.node_reconnect(panels.cred_for(h["panel_id"]), h["id"])
            _say(aid, f"The node {h['name']} is asked to connect to the new server.")
        except (RuntimeError, ValueError, KeyError) as e:
            _say(aid, f"The node {h['name']} could not be told to reconnect ({str(e)[:100]}): press Reconnect on the Panel page.")


# ---- check
def _check(aid: int) -> None:
    from . import panels

    _keyonly(aid)
    run = _load()
    end = time.time() + UP_WAIT

    while True:
        bad = [t["name"] for t in _tunnels_on(run["new"]["id"]) if t["enabled"] and t["state"] not in ("up", "degraded")]

        if not bad:
            break

        if time.time() > end:
            raise Halt(f"{', '.join(bad)} is not up on the new server")

        _rest(10)

    gone = [it["name"] for it in run["items"] if not _row(name=it["name"])]          # (by name: a tunnel that is finished is the Doctor's again, and a rebuild or another type gives it another id)

    if gone:
        _say(aid, f"{', '.join(gone)} is not in the list any more: somebody removed or renamed it meanwhile.")

    n = run.get("node")

    if n and n.get("new_id"):
        last = pg_nodes._wait_connected(panels.cred_for(n["panel_id"]), n["new_id"], limit=UP_WAIT)

        if last.get("status") != "connected":
            raise Halt(f"the new node is not connected ({last.get('status') or '?'})")

    _say(aid, "Everything runs on the new server.")


# ---- finish
def _finish(aid: int) -> None:
    from ..api import servers as api
    from . import cfgmeter, panels

    run = _load()
    old, new, n = _server(run["old"]["id"]), _server(run["new"]["id"]), run.get("node")
    name = run["old"]["name"]

    if old:
        left = [t["name"] for t in _tunnels_on(old["id"]) if t["enabled"]]

        if left:
            raise Halt(f"the tunnel {', '.join(left)} was built on the old server meanwhile: move or remove it first")

        meter = cfgmeter.get(old["id"])

        if meter["enabled"] and meter["ports"]:
            try:
                cfgmeter.apply(new["id"], meter["ports"])
            except (RuntimeError, ValueError, SSHError) as e:
                _say(aid, f"The config meter could not be put on the new server ({str(e)[:100]}): switch it on in Config stats.")

    until = int(run.get("dns_until") or 0)
    later = bool(run["remove_old"] and old and old["online"] is not False and until > time.time())          # (1.69.423) devices that still hold the old address are on the old server: it leaves when the change has reached them

    if run["remove_old"] and not later:
        if n and not n.get("gone"):
            c = panels.cred_for(n["panel_id"])

            if any(x.get("id") == n["id"] for x in pg_nodes._nodes_raw(c)):
                res = pg_nodes.node_delete(c, n["id"], confirm=True)
                _say(aid, f"The old node {res['deleted']} is out of the panel (saved to a file first).")

            n = {**n, "gone": True}
            _patch(node=n)

        if old:
            api.delete_server(old["id"], tunnels=True)
            _say(aid, f"The old server {old['host']} is out of the list. Nothing was cancelled at its provider; its rent on the Finance page ends today, so type the rent of the new one there.")
    elif old and (old["name"] == name or later):
        spare = old["name"]

        if spare == name:          # (not yet renamed: a Continue after a stop right here finds it under its spare name)
            with session() as db:
                spare = spare_name(name, "old", {x.name for x in db.scalars(select(Server))})

            _rename(old, spare)

        if later:
            _leaving_add({"server_id": old["id"], "name": spare, "was": name, "host": old["host"], "after": until, "node": {"panel_id": n["panel_id"], "id": n["id"], "name": n["name"]} if n and not n.get("gone") else None})
            _say(aid, f"The old server stays in the list as {spare} for {max(1, (until - int(time.time())) // 60)} more minute(s), for the devices that still hold the old address; then it"
                      + (" and its node leave" if n and not n.get("gone") else " leaves") + " by itself. Nothing is cancelled at its provider.")
        else:
            _say(aid, f"The old server stays in the list as {spare}.")

    for key in ("hardening", "noipv6", "dnsenc"):
        skip = list(st.get(key).get("skip") or [])

        if str(run["old"]["id"]) in {str(x) for x in skip}:
            st.put(key, {"skip": [x for x in skip if str(x) != str(run["old"]["id"])]})

    if new["name"] != name:
        _rename(new, name)
        _patch(new={**run["new"], "name": name})
        _say(aid, f"The new server is called {name} now.")

    if n and run["remove_old"] and n.get("temp") and n["temp"] != n["name"]:
        soon = not run.get("items")          # (1.69.430) a server without tunnels: its users have just come over with the address, so the second a new name costs is taken now and not at night
        late = late_add(st.get("replace").get("late") or [], n, soon, int(time.time()))
        st.put("replace", {"late": late})
        final = late[-1]["name"]
        _say(aid, f"The node is called {n['temp']} for a few more minutes: it gets the name {final} back as soon as the old node has left (a second for its users), by itself." if soon
             else f"The node is called {n['temp']} until tonight: a new name restarts a node for a second and this server carries tunnels, so it gets the name {final} back between {NIGHT[0]} and {NIGHT[1]} in the morning, by itself.")


def _rename(s: dict, name: str) -> None:
    from ..api import servers as api

    api._update_server(s["id"], api.ServerIn(name=name, host=s["host"], role=s["role"], ssh_user=s["ssh_user"], ssh_port=s["ssh_port"], enabled=s["enabled"], provider=s["provider"] or ""))


_RUN = {"prepare": _prepare, "node": _make_node, "secure": _secure, "ports": _ports, "tunnels": _tunnels, "move": _move, "dns": _dns, "carry": _carry, "check": _check, "finish": _finish}


# ------------------------------------------------------------------ the temporary tunnels that empty in the background (1.69.365)
_CLEANING = threading.Lock()


def _helper_add(it: dict) -> None:
    """The temporary tunnel of a tunnel that stands on its own ports again: written down for the job, with what it needs to take it away."""
    keep = {k: it.get(k) for k in ("name", "iran", "iran_id", "temp", "map", "protos", "redirect")}
    keep.update(backed=int(it.get("backed") or time.time()), seen=[], left=None, fails=0, unruled=False)

    with _LOCK:
        rows = [dict(h) for h in st.get("replace").get("helpers") or [] if h.get("temp") != keep["temp"]]
        st.put("replace", {"helpers": [*rows, keep]})


def _helper_patch(temp: str, **changes) -> None:
    with _LOCK:
        rows = [dict(h) for h in st.get("replace").get("helpers") or []]

        for h in rows:
            if h.get("temp") == temp:
                h.update(changes)

        st.put("replace", {"helpers": rows})


def _helper_drop(temp: str) -> None:
    with _LOCK:
        rows = [dict(h) for h in st.get("replace").get("helpers") or []]

        if any(h.get("temp") == temp for h in rows):
            st.put("replace", {"helpers": [h for h in rows if h.get("temp") != temp]})


def _helper_one(h: dict) -> None:
    """One look at one temporary tunnel. It goes when nobody is on it (three looks in a row) or when half an hour has passed since it lost the users' ports.
      - One that a run has in hand again (a Continue found the tunnel down and put the users back on it) is not touched.
      - An Iran server that is off says nothing: that is not "nobody", so the half hour is waited for. Then the tunnel goes, and its parked rule - which `standby.reconcile` cannot see - is taken off when the server is
        back; until then the entry stays (a week at the most)."""
    temp = h["temp"]

    if any(it.get("temp") == temp and it.get("phase") != "done" for r in _all() for it in r.get("items") or []):
        return

    srv, row = _server(h["iran_id"]), _temp_row(h)
    off = bool(srv) and srv.get("online") is False
    age = time.time() - int(h.get("backed") or 0)
    n = failover._open_conns(row["id"]) if row and srv and not off else None
    seen = [*(h.get("seen") or []), n][-3:]

    if row and srv and age <= DRAIN_LIMIT and not settled(seen):
        _helper_patch(temp, seen=seen, left=n)
        return

    ruled = bool(h.get("redirect")) and not h.get("unruled") and bool(srv)

    if ruled and not off:          # (first the rules, then the tunnel - as always)
        standby._rules_off(_node_of(srv), temp)
        _helper_patch(temp, unruled=True)
        ruled = False

    if row:
        _drop(h, row["id"])
        why = ("nobody is on it any more" if settled(seen) else "its Iran server is not in the list any more" if not srv else "its Iran server is off" if off
               else f"{n if n is not None else 'some'} connection(s) were still open on it after {DRAIN_LIMIT // 60} minutes; they reconnect through the tunnel itself")

        with session() as db:
            emit(db, "info", "tunnels", f"{h['name']}: the temporary tunnel {temp} of the replacement of its server is removed ({why}).", h["name"])

    standby.clear_optout(temp)

    if ruled and age < 7 * 86400:          # (its Iran server is off: the rule comes off when it is back)
        _helper_patch(temp, seen=[], left=None)
        return

    _helper_drop(temp)


def _helpers_look() -> None:
    """One look at every temporary tunnel that was left to empty by itself. What cannot be taken away now (a server that does not answer) is tried again at the next look; the trouble of one does not hold up the others."""
    for h in [dict(x) for x in st.get("replace").get("helpers") or []]:
        if jobs.stopping():
            return

        try:
            _helper_one(h)
        except Interrupted:
            return
        except Exception as e:          # (one temporary tunnel's trouble: the next one is looked at all the same)
            fails = int(h.get("fails") or 0) + 1
            _helper_patch(h["temp"], fails=fails)

            if isinstance(e, (SSHError, ValueError, RuntimeError, OSError)):
                log.info("replace: the temporary tunnel %s could not be removed yet: %s", h["temp"], str(e)[:160])
            else:
                log.exception("replace: the look at the temporary tunnel %s crashed", h["temp"])

            if fails == 10:
                with session() as db:
                    emit(db, "warn", "tunnels", f"The temporary tunnel {h['temp']} of a replacement could not be removed for five minutes ({str(e)[:120] or type(e).__name__}); it is tried again every half minute.", h["temp"])


def _helpers_kick() -> None:
    """The job's part: a look in a thread of its own (taking a tunnel away needs a minute, and the job does not wait for it); never two at a time."""
    if not st.get("replace").get("helpers") or not _CLEANING.acquire(blocking=False):
        return

    def work() -> None:
        try:
            _helpers_look()
        except Exception:          # (the boundary of the thread)
            log.exception("replace: the look at the temporary tunnels crashed")
        finally:
            _CLEANING.release()

    try:
        threading.Thread(target=work, name="replace-helpers", daemon=True).start()
    except RuntimeError:          # ("can't start new thread" on a host that is out of memory: the lock must not stay taken for ever)
        _CLEANING.release()
        log.warning("replace: the look at the temporary tunnels could not start; tried again in half a minute")


# ------------------------------------------------------------------ the job
# ---- (1.69.423) the old server of a finished replacement: it leaves when the DNS change has reached everybody
LEAVE_TRIES = 20             # looks of the job (ten minutes) in which the old server could not be taken out, before it is left in the list and said
_LEAVING = threading.Lock()


def _leaving_add(x: dict) -> None:
    with _LOCK:
        rows = [dict(v) for v in st.get("replace").get("leaving") or [] if v.get("server_id") != x["server_id"]]
        st.put("replace", {"leaving": [*rows, x]})


def _leaving_set(server_id: int, keep: dict | None) -> None:
    with _LOCK:
        rows = [dict(v) for v in st.get("replace").get("leaving") or []]
        st.put("replace", {"leaving": [keep if v.get("server_id") == server_id else v for v in rows if keep is not None or v.get("server_id") != server_id]})


def _leaving_look(now: float | None = None) -> None:
    """The owner, 2026-12-29: "a server with no tunnel on it, only a direct config, must be replaced fast - not an hour of waiting". A replacement used to stand still for the minutes a DNS change needs to
    reach every device (seven of the ten minutes of a server without tunnels). Now it ends at once and leaves the old server in the list under a spare name; this look of the job takes it and its node out when
    that time is over. A server that got a tunnel meanwhile, or another address, stays; one that cannot be taken out is tried again for ten minutes and then left, in words."""
    from ..api import servers as api
    from . import panels

    now = time.time() if now is None else now
    busy = {x for r in _all() if r.get("status") in ("running", "stopped", "failed") for x in (r["old"]["id"], r["new"]["id"])}

    for x in [dict(v) for v in st.get("replace").get("leaving") or []]:
        if x["after"] > now or x["server_id"] in busy:
            continue

        old = _server(x["server_id"])

        if not old or old["host"] != x["host"]:          # taken out by hand, or it is another machine now
            _leaving_set(x["server_id"], None)
            continue

        left = [t["name"] for t in _tunnels_on(old["id"]) if t["enabled"]]

        if left:
            _leaving_set(x["server_id"], None)

            with session() as db:
                emit(db, "warn", "servers", f"The old server {old['name']} ({x['host']}) stays in the list: the tunnel {', '.join(left)} was built on it meanwhile.", old["name"])

            continue

        try:
            n = x.get("node")

            if n:
                c = panels.cred_for(n["panel_id"])

                if any(r.get("id") == n["id"] for r in pg_nodes._nodes_raw(c)):
                    pg_nodes.node_delete(c, n["id"], confirm=True)

            api.delete_server(old["id"], tunnels=True)
        except Exception as e:  # noqa: BLE001  a panel that does not answer, a server row somebody holds: it is tried again at the next look
            fails = int(x.get("fails") or 0) + 1
            log.info("replace: the old server %s was not taken out (%s of %s): %s", old["name"], fails, LEAVE_TRIES, str(getattr(e, "detail", "") or e)[:160])

            if fails < LEAVE_TRIES:
                _leaving_set(x["server_id"], {**x, "fails": fails})
                continue

            _leaving_set(x["server_id"], None)

            with session() as db:
                emit(db, "warn", "servers", f"The old server {old['name']} ({x['host']}) of {x['was']} could not be taken out of the list ({str(getattr(e, 'detail', '') or e)[:120]}): remove it and its node by hand.", x["was"])

            continue

        _leaving_set(x["server_id"], None)

        with session() as db:
            emit(db, "info", "servers", f"The old server {x['host']} of {x['was']} is out of the list" + (", and its node out of the panel" if x.get("node") else "") + ": the DNS change has reached everybody. Nothing was cancelled at its provider.", x["was"])


def _leaving_kick() -> None:
    """The job's part: in a thread of its own (taking a node and a server out can need a minute); never two at a time."""
    if not any(x["after"] <= time.time() for x in st.get("replace").get("leaving") or []) or not _LEAVING.acquire(blocking=False):
        return

    def work() -> None:
        try:
            _leaving_look()
        except Exception:
            log.exception("replace: the look at the old servers failed")
        finally:
            _LEAVING.release()

    try:
        threading.Thread(target=work, name="replace-leaving", daemon=True).start()
    except RuntimeError:
        _LEAVING.release()


def late_add(late: list[dict], n: dict, soon: bool, now: int) -> list[dict]:
    """Pure (1.69.430): the list of nodes that wait for their name, with the node of this replacement added. `n`: the node of the run (`panel_id`, `new_id`, `name` = the name of the old node, `temp` = the name the new
    one carries now). When the old node was itself still waiting for its name (a server replaced twice in a day: it is called SW-new and waits for SW), the new one waits for THAT name and the old entry goes -
    the owner, 2026-12-29, with a picture of a node called SW-new-new: "why did Sweden become like that?". `soon`: the name is given as soon as it is free, not at night."""
    name, rest = n["name"], []

    for x in late:
        if x["node_id"] == n["new_id"]:
            continue

        if x["panel_id"] == n["panel_id"] and x.get("now") == name:
            name = x["name"]
            continue

        rest.append(x)

    return [*rest, {"panel_id": n["panel_id"], "node_id": n["new_id"], "name": name, "now": n["temp"], "after": int(now), "soon": bool(soon)}]


def _late_names(now: float) -> None:
    """The nodes that wait to get their name back: at night, or (1.69.430, `soon`) as soon as the old node that carries the name has left."""
    from . import panels

    late = list(st.get("replace").get("late") or [])
    night = NIGHT[0] <= dt.datetime.fromtimestamp(now, TEHRAN).hour < NIGHT[1]

    if not late or not (night or any(x.get("soon") for x in late)):
        return

    left = []

    held = {(v["node"]["panel_id"], v["node"]["name"]) for v in st.get("replace").get("leaving") or [] if v.get("node")}

    for x in late:
        if (x["panel_id"], x["name"]) in held or not (night or x.get("soon")):          # (1.69.423: the old node still carries that name for a few minutes)
            left.append(x)
            continue

        try:
            pg_nodes.node_edit(panels.cred_for(x["panel_id"]), x["node_id"], {"name": x["name"]})

            with session() as db:
                emit(db, "info", "servers", f"Node {x['now']} has its name back: {x['name']}.", x["name"])
        except (RuntimeError, ValueError) as e:
            log.info("replace: the node %s was not renamed: %s", x["now"], str(e)[:120])

            if "nothing to change" not in str(e) and now - x["after"] < 4 * 86400:
                left.append(x)

    st.put("replace", {"late": left})


def _let_go() -> None:
    """A tunnel in hand whose Iran server is off or cut from abroad is the failover's again: the mark comes off at once, whatever the replacement is waiting for (it halts by itself, and takes the tunnel back with a Continue)."""
    with session() as db:
        ids = [t.id for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True)))
               if (t.record or {}).get("replace_guard") and t.iran is not None and (t.iran.online is False or failover.is_cut(t.iran) or failover.is_netcut(t.iran))]

    if ids:
        _guard(ids, False)
        log.warning("replace: the Iran server of %s tunnel(s) in hand is cut: they are the failover's again", len(ids))


def run() -> None:
    """Job (every 30 s): take away the temporary tunnels whose open connections have ended (1.69.365); take up a replacement that a restart of the panel cut short; give nodes their names back at night; take off marks nobody holds any more."""
    if jobs.stopping() or get_settings().read_only:
        return

    _helpers_kick()
    _leaving_kick()
    going = [r for r in _all() if r.get("status") == "running"]

    if going:
        _let_go()

    for r in going:
        if r["id"] in _LIVE:
            continue

        log.info("replace: the replacement of %s goes on", r["old"]["name"])

        try:
            with _as(r["id"]):
                _launch("auto")
        except ValueError as e:
            log.info("replace: not taken up now: %s", str(e)[:120])

    if not going:
        with session() as db:
            ids = [t.id for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))) if (t.record or {}).get("replace_guard")]

        if ids:
            _guard(ids, False)

        _late_names(time.time())
