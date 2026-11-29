"""TRIDENT: one tunnel carried by SEVERAL tunnels of different kinds between the same two servers, the users' NEW connections spread between them by live quality (the owner, 2026-10-23: "64 tunnel types can be built in
the panel - combine them into a strong multi-layer tunnel that gives the best connection in every condition - our own method"; docs/trident.md).

  what it is         a MODE of an existing tunnel (the owner marks it, like the standby). The tunnel is strand 0; its warm standby (services/standby.py) is strand 1; one more tunnel of a third kind, built beside them on
                     its own shifted ports (+30000), is strand 2. They are real tunnels, hidden from every list in the way a standby is (`record.strand_of`). The kinds are chosen to NOT SHARE A FATE: another path
                     (GRE / UDP / TCP / ICMP / ESP / IPIP), another side that dials, another disguise (`traits`, `pick_kind`) - one filter on the route must not cut two strands.
  how it shares      on the Iran server ONE chain of the NAT table (ssh.py `trident_set`): `-m statistic --mode random --probability p -j REDIRECT --to-ports <shifted>` for each strand, p the chance GIVEN that the rules above did not
                     take the connection (`chain_probs`); what no rule takes goes to the tunnel. The chain is replaced in ONE iptables-restore transaction (all or nothing; proved with 58 plan changes under load: not one connection
                     failed or went where it must not), the jumps to it never leave while the trident stands (an empty NAT chain resets the connections it translated). The NAT table sees only the first packet of a flow and conntrack
                     keeps what it decided: a connection that is open is NEVER touched. The share of a strand that falls is lost for its own connections only (a third, not all); the next ones go to the others.
  the weights        from what each strand shows NOW (`target_weights`): its capacity (the light test, `bandwidth.measure`) times a quality factor from its loss, its delay against the best one and how steady its kind has been
                     (`knowledge.stability`); a floor (a healthy strand keeps a few percent so it stays warm and measured) and a ceiling (no strand carries more than 70 %, 90 % when only two are left). A strand that
                     comes back, or is new, is let in by steps (`RAMP`: 10, 25, 50 %, then its own weight, one step per `RAMP_STEP`). A strand that is down gets nothing AT ONCE. Small drifts are ignored (`should_apply`).
  the stall look     (1.69.226) a connection that hangs for 3 - 7 s is not seen by the checks (delay and loss are pings): every minute STALL_N small requests go from the Iran server to 127.0.0.1:<port> of every strand
                     (ssh.py `strand_probe`, read-only; a local request never passes the NAT chain, so each port measures its own strand); the last five looks are pooled and a strand that stalls loses its share
                     (`stall_factor`: free under 1 %, half at 2 %, a fifth at 5 % or when its p95 passes 3 s, the floor only from 10 %).
  the safety net     while the Trident is not active (not yet applied, or its job stands still for a minute: `owns`) the standby hands the users' ports over exactly as before. The Trident never touches DNS, never
                     removes the tunnel and does nothing in the Doctor's mode *off*. Switching it off parks it: all new connections go to the tunnel, the open ones stay where they are until they end.

The pure helpers (`traits`, `pick_kind`, `quality`, `target_weights`, `advance`, `should_apply`, `chain_probs`, `plan_text`, `parse_list`) carry the decisions and are tested."""
from __future__ import annotations

import copy
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import ActionLog, Server, Tunnel, is_temp
from ..ssh import SSHError, run_action, run_script
from . import (
    actions,
    autopilot,
    bandwidth,
    build_other,
    builder,
    folders,
    knowledge,
    lanes,
    license,
    overhead,
    standby,
    tunnel_test,
    tunnels,
    weather,
)
from . import settings as st
from .events import emit

log = get_logger("trident")

STRAND_SHIFT = 30000           # the users' port P is 30000 + P on the Iran server for the extra strand (the standby has 20000)
TICK = 5                       # the job runs this often
CHECK_EVERY = 10               # the extra strand is looked at this often (the standby has its own look every 15 s)
USABLE_AFTER = 30              # a strand that has been up this long gets a share (it settled)
RAMP = (0.10, 0.25, 0.50, 1.0)          # the most a strand may carry on each step of its way in: stage 0, 1, 2, 3 (3 = no limit but the ceiling)
RAMP_STEP = 120                # seconds a strand stays on one step while it is healthy
FLOOR = 0.05                   # the least a usable strand gets (it stays warm and measured)
CEIL_MANY = 0.70               # the most one strand carries when three are usable ...
CEIL_TWO = 0.90                # ... and when two are
LOSS_FREE = 1.0                # a loss under this (percent) costs a strand nothing
LOSS_SCALE = 3.0               # every 3 points over it halve the quality (1 / (1 + over / 3))
RTT_SLACK = 40.0               # a strand 40 ms slower than the best one has about half its quality factor from delay ... (best + 40) / (rtt + 40)
STAB_UNKNOWN = 0.85            # a kind whose stability is not proven yet counts this much (`knowledge.STEADY_UNKNOWN`)
MTU_GOOD = 1400                # a strand whose packets can carry this many bytes (or more) loses nothing to its overhead; under it the quality falls with the MTU (never under half) - the light strand wins a tie (the owner, 2026-10-24: "stable in every condition and still a light tunnel")
CAP_DEFAULT = 100.0            # the capacity (Mb/s) of a strand nobody measured and no strand did: only the quality factors decide
ADJUST_SMALL = 0.08            # a drift of this many points (a share of 1) ...
ADJUST_EVERY = 600             # ... is applied at most this often
ADJUST_BIG = 0.25              # a drift of this many points is applied at once, but not more often than ...
ADJUST_BIG_EVERY = 60          # ... this
CAP_FRESH = 6 * 3600           # a measured capacity of a strand is used this long
CAP_RETRY = 1800               # a strand that could not be measured is left alone this long
BUILD_WAIT = 1800              # a build that has not finished by now is given up
BUILD_RETRY = 30               # a strand that cannot be planned or started now (the reason is in the window) is tried again after this
UNHEALTHY_AFTER = 45           # an extra strand that is not up this long gets its units restarted ...
REBUILD_AFTER = 300            # ... and is built again after this long
RESTART_EVERY = 300
ALIVE_FOR = 60                 # the Trident "owns" the users' ports only while its job answered in the last minute (else the standby's handover is free again)
RECONCILE_EVERY = 120
PARK_CLEAN_EVERY = 180
KIND_SKIP = 6 * 3600           # a kind whose build failed as a strand is not chosen again for this long
RENEW_AFTER = 2 * 3600         # an extra strand whose family has been under pressure or blocked on the route this long, while another family is open, is built again as a kind of that family ...
RENEW_EVERY = 6 * 3600         # ... at most this often per tunnel
MISSING_GRACE = 3 * 3600       # a marked tunnel whose row is gone this long is not coming back
MAX_PLAN = 1199                # the entries of one trident_set plan (ssh.py allows 1200)
RELAY_SHIFT = 40000            # the relay strand: the users' port P is 40000 + P on the Iran server AND the relay's local port on the second foreign server is 40000 + the tunnel's target port
RELAY_AFTER = 60               # no strand usable this long (the foreign server's address is cut), or the weather says the address is cut: a relay strand through ANOTHER foreign server is built
RELAY_KEEP = 1800              # the relay strand stays this long after the tunnel's own strands carry again (a filter that lifts for a minute is no reason to tear a road down)
RELAY_EVERY = 900              # the relay unit on the second foreign server is put again (idempotent) this often while the relay strand stands ...
RELAY_RETRY = 60               # ... and this often while it could not be put (the second server did not answer, the targets did not answer from there)
ROLES = ("tunnel", "standby", "strand", "relay")
LEAN_DEFAULT = True            # the lean Trident (1.69.197; the owner, 2026-11-05: "the least overhead in the tunnel we have, save on the traffic cost of the Iran servers"): the best strand carries nearly everything, the
                               # others stay small canaries, a kind that puts more bytes on the line gets less, and a strand's capacity is measured once a day. Off with the setting `trident.lean` = false (`set_lean`).
CEIL_LEAN = 0.94               # the most one strand carries while lean (two or three usable) ...
FLOOR_LEAN = 0.03              # ... and the least a usable strand gets (warm and measured by its own few connections; a strand that fell still gets 0)
CAP_FRESH_LEAN = 24 * 3600     # a measured capacity of a strand is used this long while lean (the light test moves up to 120 MB through the Iran server each time; the users' traffic says the rest)
LOSS_LOOKS = 3                 # the loss the weights see is the least of a strand's last 3 checks: one lost ping of 20 is 5 %, which halved a share and gave it back a minute later (the live US tunnel, 2026-11-04: 137 rewrites of the plan in a day)
STALL_EVERY = 60               # the STALL LOOK (1.69.226; the owner, 2026-11-05: "check whether the tunnels we build with this method have پرش [stalls]"): this often, per Trident, STALL_N small GETs from the Iran server
                               # to 127.0.0.1:<port> of every strand that is up (ssh.py `strand_probe`, read-only, in a thread): a connection that hangs for 3 - 7 s is not seen by the 10 s check (its delay and loss are pings)
STALL_N = 8                    # requests per strand per look (6 s each at most, 0.1 s apart; the services answer a plain GET with a short refusal: under 20 KB a look)
STALL_LOOKS = 5                # the last 5 looks of a strand (40 answers) are pooled: the share of answers that took over 1.5 s, and the p95 (`stall_of`)
STALL_MIN = 16                 # answers before the factor counts (two looks): one slow answer of the first look would otherwise bench a strand for five minutes
STALL_CURVE = ((1.0, 1.0), (2.0, 0.5), (5.0, 0.2), (10.0, 0.0))     # the factor by the share of stalled answers (percent): free under 1 %, half at 2 %, a fifth at 5 %, the floor only from 10 % (`stall_factor`)
SLOW_CURVE = ((1.0, 1.0), (3.0, 0.2))                               # ... and by the p95 of the answers (seconds): free under 1 s, a fifth from 3 s
_LOCK = threading.Lock()
_LOCKS: dict[str, threading.RLock] = {}
_BUILDS: dict[str, dict] = {}          # tunnel name -> {"aid", "name", "kind", "at"} the extra strand being built
_NOTE: dict[str, str] = {}             # tunnel name -> why nothing is happening (shown in the window)
_ALIVE: dict[str, float] = {}          # tunnel name -> when its step last finished without a crash
_CHECKED: dict[int, float] = {}
_RESTARTED: dict[int, float] = {}
_MEASURING: set[int] = set()
_MISSING: dict[str, int] = {}
_RETIRED: dict[str, tuple] = {}        # old tunnel name -> (id of the Iran server it stood on): rules left by a rename, taken off by the job
_RETRY_AT: dict[str, float] = {}       # tunnel name -> no new try to build its extra strand before this time
_FORCE: set[str] = set()               # tunnels whose plan is put at the next turn whatever the weights did (the owner's Rebalance, rules that are not what the panel put)
_CHECKING: set[int] = set()            # strands being looked at right now (the look runs in a thread: the conductor never waits for ssh)
_REMOVING: set[str] = set()            # tunnels whose extra strand is being removed right now
_STATE: dict = {"init": False, "reconciled": 0.0, "cleaned": 0.0}
_LOSS: dict[int, tuple[int, deque]] = {}       # strand row id -> (when the row was created, (time of the check, loss) of its last LOSS_LOOKS checks) (`smooth_loss`; a row id reused by a rebuilt strand starts a new history)
_STALL: dict[int, tuple[int, deque]] = {}      # strand row id -> (when the row was created, its last STALL_LOOKS stall looks {"at", "n", "ok", "stalls", "p95", "max"}) (`stall_of`; a rebuilt strand starts anew)
_STALL_AT: dict[str, float] = {}               # tunnel name -> when its last stall look started
_STALLING: set[str] = set()                    # tunnels whose stall look runs right now (in a thread)


# ------------------------------------------------------------------ pure helpers (tested)
_BP_L4 = {"tcpmux": "tcp", "tcp": "tcp", "stealth": "tcp", "ws": "tcp", "wsmux": "tcp", "wss": "tcp", "wssmux": "tcp", "pck": "tcp-raw", "kcp": "udp", "quic": "udp", "xdi": "icmp"}
_BPD_L4 = {"udp": "udp", "quic": "udp", "pck": "tcp-raw", "xdi": "icmp"}
_FAMILY = {"tcp": "tcp", "tcp-raw": "tcp", "udp": "udp", "icmp": "icmp"}
_LINK_FAMILY = {"wg": "udp", "fou": "udp", "gue": "udp", "ipipfou": "udp", "ipipgue": "udp", "ipsecnat": "udp", "ipip": "ipip", "ipsec": "esp",
                "gretap": "gre", "vxlan": "udp", "geneve": "udp", "l2tpv3": "l2tp"}      # the C-Tunnel L2 carriers: GRE-TAP falls to a protocol-47 filter like GRE, VXLAN / Geneve to a UDP filter, L2TPv3 (protocol 115) to its own (it survives when the others are filtered)
# What a packet-carrying kind adds to every packet (bytes: the outer IP header and what the carrier puts on it); a kind that rides a TCP STREAM adds none to the packets (TCP cuts them to size by itself). The owner, 2026-10-24: the premium
# Backhaul of a friend shows MTU 1320 for its raw-packet mode against 1500 for TCP: the MTU of a strand is part of how good it is.
_OVER_LINK = {"ipip": 20, "ipipfou": 48, "ipipgue": 56, "fou": 28, "gue": 36, "ipsec": 56, "ipsecnat": 64, "wg": 60, "l2tpv3": 42, "vxlan": 50, "geneve": 50, "gretap": 38}
_OVER_L4 = {"tcp": 0, "tcp-raw": 40, "udp": 28, "icmp": 52}
_ENC_LINKS = ("wg", "ipsec", "ipsecnat", "wgchisel", "wgchiselfwd")


def traits(kind: str) -> dict:
    """What a filter on the route sees of a tunnel kind: `family` (what must pass between the two servers: gre · ipip · esp · udp · tcp · icmp - two kinds of one family fall to the same filter), `l4` (the packets: tcp ·
    tcp-raw · udp · icmp), `dial` (which server opens the connection: iran · foreign - a route that is filtered one way only cuts one of them) and `tls` (it looks like HTTPS). A guess from the name of the kind, made once
    and tested; a kind nobody knows counts as plain TCP dialled by the foreign server. Also `enc` (an observer on the route cannot read it: TLS, WireGuard, IPsec, QUIC) and `over` (bytes it adds to every packet; 0 for a kind that rides a TCP stream)."""
    t = _traits(kind)
    head, _, tail = str(kind).partition(":")
    t["enc"] = bool(t["tls"] or head in _ENC_LINKS or tail == "quic")                 # (what an observer on the route cannot read: TLS, WireGuard, IPsec, QUIC; plain GRE / IPIP / TCP / ICMP kinds are not)

    if kind in knowledge.GRE_KINDS:
        t["over"] = 24
    elif head in _OVER_LINK:
        t["over"] = _OVER_LINK[head]
    elif head in ("wgchisel", "wgchiselfwd"):
        t["over"] = 80                                                            # (WireGuard inside a TCP stream: the carrier link of the Chisel cuts its MTU)
    else:
        t["over"] = _OVER_L4.get(t["l4"], 0)

    return t


def wire_overhead(kind: str) -> float:
    """Pure: the bytes a strand of this kind puts on the Iran server's line for every byte of the users' data, as a fraction (0.06 = 6 % more) - the Doctor's own model of what every type costs on the wire
    (services/overhead.py, 1.69.223: headers, mux and TLS framing, KCP's parity and resends: plain Backhaul / BackPack / Chisel 1.04 - 1.13, Paqet 1.4, BackPack KCP 1.6, xDi 1.9), the same table the Doctor
    ranks the types by; what an Iran server bills per TB is about the users' bytes times (1 + this)."""
    return round(max(0.0, float(overhead.model_cost(kind)) - 1.0), 3)


def smooth_loss(hist: deque, at: int, loss) -> float | None:
    """Pure: the loss the weights see - the least of the strand's last LOSS_LOOKS checks (`hist` holds (time of the check, loss); a new check is a new time). A loss that stands shows in every check and is seen
    whole; one lost ping in twenty (5 %) is noise. A check without a loss (the ping is blocked) leaves the history alone and gives None (nothing known)."""
    if loss is None:
        return None

    if not hist or hist[-1][0] != at:
        hist.append((int(at), float(loss)))
    else:
        hist[-1] = (int(at), float(loss))

    return min(x for _, x in hist)


_PROBE_RE = re.compile(r"^STRAND (\d+) n=(\d+) ok=(\d+) stalls=(\d+) p95=(\d+(?:\.\d+)?) max=(\d+(?:\.\d+)?)", re.MULTILINE)


def parse_probe(out: str) -> dict[int, dict]:
    """Pure: the lines of ssh.py `strand_probe` ("STRAND <port> n=8 ok=8 stalls=1 p95=1.800 max=4.100 ...") as {port: {"n", "ok", "stalls", "p95", "max"}}; a line that is not understood is left out."""
    return {int(m.group(1)): {"n": int(m.group(2)), "ok": int(m.group(3)), "stalls": int(m.group(4)), "p95": float(m.group(5)), "max": float(m.group(6))} for m in _PROBE_RE.finditer(out or "")}


def stall_of(looks) -> tuple[float | None, float | None, int]:
    """Pure: (the share of stalled answers in percent, the p95 in seconds, the answers counted) over the last looks of a strand. A look in which nothing answered and nothing stalled (the port refused at once: the
    strand's own check says it is down) counts for nothing; the p95 is the median of the looks' p95 (a strand that is slow is slow in every look, one bad look is its stalls). (None, None, 0) when nothing is known."""
    runs = [r for r in looks if int(r.get("ok") or 0) + int(r.get("stalls") or 0) > 0 and int(r.get("n") or 0) > 0]

    if not runs:
        return None, None, 0

    n = sum(int(r["n"]) for r in runs)
    p95s = sorted(float(r["p95"]) for r in runs)
    return round(100.0 * sum(int(r["stalls"]) for r in runs) / n, 1), p95s[len(p95s) // 2], n


def _curve(x: float, pts: tuple) -> float:
    """A straight line through `pts` ((x, y) with x rising), flat outside them."""
    if x <= pts[0][0]:
        return pts[0][1]

    for (x0, y0), (x1, y1) in pairwise(pts):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)

    return pts[-1][1]


def stall_factor(stalls: float | None, p95: float | None) -> float:
    """Pure: what a strand's stalls cost it in the weights (0 - 1): 1.0 while it stalls under 1 % of its answers (STALL_CURVE) and answers within 1.0 s at p95 (SLOW_CURVE), 0.5 at 2 %, 0.2 at 5 % or a p95 over 3 s,
    and 0 from 10 % - the strand is held at the floor only (warm and measured, carrying almost nothing). The lower of the two; a number that is not known costs nothing."""
    f = 1.0 if stalls is None else _curve(float(stalls), STALL_CURVE)

    if p95 is not None:
        f = min(f, _curve(float(p95), SLOW_CURVE))

    return round(max(0.0, min(1.0, f)), 3)


def mtu_of(kind: str, recorded: int | None = None) -> int:
    """The bytes a strand's packets can carry: the MTU its build measured and recorded (Backhaul keeps it in its record), else 1500 less what its kind adds to every packet (`traits`)."""
    try:
        if recorded and int(recorded) > 0:
            return int(recorded)
    except (TypeError, ValueError):
        pass

    return 1500 - int(traits(kind)["over"])


def _traits(kind: str) -> dict:
    head, _, tail = str(kind).partition(":")

    if kind in knowledge.GRE_KINDS:
        return {"family": "gre", "l4": "tcp", "dial": "foreign", "tls": kind == "wssmux"}

    if head in ("wgchisel", "wgchiselfwd"):                     # WireGuard carried inside a Chisel TLS WebSocket: it is TCP on one port
        return {"family": "tcp", "l4": "tcp", "dial": "iran" if head == "wgchiselfwd" else "foreign", "tls": True}

    if head in _LINK_FAMILY:                                    # Backhaul over another link: what must pass is the link
        return {"family": _LINK_FAMILY[head], "l4": "tcp", "dial": "foreign", "tls": tail.endswith("wssmux")}

    if head == "bp":
        l4 = _BP_L4.get(tail, "tcp")
        return {"family": _FAMILY[l4], "l4": l4, "dial": "foreign", "tls": tail in ("wss", "wssmux")}

    if head == "bpd":
        l4 = _BPD_L4.get(tail, "udp")
        return {"family": _FAMILY[l4], "l4": l4, "dial": "iran", "tls": False}

    if head == "paqet":
        return {"family": "tcp", "l4": "tcp-raw", "dial": "iran", "tls": False}

    if head == "chisel":
        return {"family": "tcp", "l4": "tcp", "dial": "iran" if tail.startswith("fwd") else "foreign", "tls": "tls" in tail}

    if head == "xr":                                            # Xray xhttps: one long HTTPS POST per connection inside TLS, the Iran server dials
        return {"family": "tcp", "l4": "tcp", "dial": "iran", "tls": True}

    return {"family": "tcp", "l4": "tcp", "dial": "foreign", "tls": False}


def clash(kind: str, chosen: list[str]) -> tuple[int, int, int]:
    """How much `kind` shares its fate with the kinds already chosen: (same family, same side that dials, same packets) - smaller is better, the family counts first."""
    t = traits(kind)
    others = [traits(c) for c in chosen]
    return (sum(t["family"] == o["family"] for o in others), sum(t["dial"] == o["dial"] for o in others), sum(t["l4"] == o["l4"] for o in others))


def pick_kind(kinds: list[str], chosen: list[str], pair: dict | None, now: int, allowed=lambda k: True, skip: frozenset | set = frozenset(), states: dict | None = None) -> tuple[str, str]:
    """(the kind of the next strand, the sentence that says why) - ('', why not) when none can be. `kinds`: the Doctor's candidates for this pair, best first (`knowledge.plan_for`); `chosen`: the kinds the tunnel
    and its other strands already have. Left out: those, what failed on this pair lately, what the licence does not allow and what a strand build failed with lately (`skip`). Chosen: a kind whose family is not
    BLOCKED on the route today (`states`: the weather, {family: open | pressure | blocked}; a blocked family only when nothing else is left), then the kind that shares the least fate with the chosen ones (another
    family first, then another side that dials, then other packets), a family under pressure after one that is open; among those a kind known to connect on this pair before one nobody tried; then the order of `kinds`."""
    bad = set(knowledge.blocked(pair, now))
    pool = [k for k in kinds if k not in chosen and k not in bad and k not in skip and allowed(k)]

    if not pool:
        return "", "no other tunnel type is left for a strand (every one is taken, failed on this pair lately, is not allowed by the licence or failed as a strand)"

    known = {r["kind"] for r in knowledge.ranked(pair, now, include_poor=True)}
    wx = states or {}
    best = min(enumerate(pool), key=lambda it: (wx.get(traits(it[1])["family"]) == "blocked", clash(it[1], chosen), wx.get(traits(it[1])["family"]) == "pressure", it[1] not in known, not traits(it[1])["enc"], traits(it[1])["over"], it[0]))[1]          # (a tie goes to what is known, then to what is encrypted, then to the lighter one, then to the Doctor's order)
    c = clash(best, chosen)
    state = wx.get(traits(best)["family"])
    note = ("known to connect on this pair" if best in known else "not tested on this pair yet") + (", another family than the others (a filter that cuts one does not cut this)" if c[0] == 0 else ", the same family as another strand (nothing better was left)")
    note += f"; its family is {'under pressure' if state == 'pressure' else 'blocked'} on this route today" if state in ("pressure", "blocked") else ""
    return best, f"{best}: {note}"


def mtu_factor(mtu: int | None) -> float:
    """1 for a strand whose packets carry MTU_GOOD bytes or more (or whose MTU is not known); under it the MTU over MTU_GOOD, never under a half: a fat header costs a fragment on every full packet."""
    if mtu is None:
        return 1.0

    return max(0.5, min(1.0, float(mtu) / MTU_GOOD))


def quality(loss: float | None, rtt: float | None, best_rtt: float | None, stab: float | None, mtu: int | None = None) -> float:
    """0 - 1: how good a strand is NOW. Loss: free up to LOSS_FREE percent, then every LOSS_SCALE points halve it. Delay: (best + 40) / (this + 40) against the best strand. Stability of the kind: its proven
    stability (0 - 1), or STAB_UNKNOWN when it was tested too few times. MTU: `mtu_factor`. A number that is not known costs nothing."""
    q = 1.0

    if loss is not None:
        q /= 1.0 + max(0.0, float(loss) - LOSS_FREE) / LOSS_SCALE

    if rtt is not None and best_rtt is not None:
        q *= (float(best_rtt) + RTT_SLACK) / (float(rtt) + RTT_SLACK)

    q *= STAB_UNKNOWN if stab is None else max(0.3, min(1.0, float(stab)))
    q *= mtu_factor(mtu)
    return max(0.01, min(1.0, q))


def target_weights(items: list[dict], lean: bool = False) -> list[float]:
    """The share of each strand of the users' NEW connections, summing to 1 (all 0 when none is usable). `items`: one per strand in order (index 0 = the tunnel), each {"usable", "cap" (Mb/s or None),
    "rtt", "loss", "stab", "stage", "overhead" (what its kind puts on the wire, `wire_overhead`; 0 when not given), "stall" (`stall_factor` of its stall looks; 1 when not given)}. A strand gets its capacity x
    quality x stall / (1 + overhead) as a share; then it is held inside [floor, ceiling] where the ceiling is the lower of the global ceiling and the step of its way in (`RAMP`). When the ceilings cannot add up
    to 1 (everybody is on the first steps) the strands that are fully in take the rest. `lean`: the ceiling is CEIL_LEAN and the floor FLOOR_LEAN - the best strand carries nearly everything, the others stay
    small (the owner, 2026-11-05: the least overhead)."""
    n = len(items)
    use = [i for i in range(n) if items[i].get("usable")]
    w = [0.0] * n

    if not use:
        return w

    if len(use) == 1:
        w[use[0]] = 1.0
        return w

    caps = sorted(float(items[i]["cap"]) for i in use if items[i].get("cap"))
    default = caps[len(caps) // 2] if caps else CAP_DEFAULT
    rtts = [float(items[i]["rtt"]) for i in use if items[i].get("rtt") is not None]
    best = min(rtts) if rtts else None
    raw = {i: float(items[i].get("cap") or default) * quality(items[i].get("loss"), items[i].get("rtt"), best, items[i].get("stab"), items[i].get("mtu")) * float(items[i].get("wx") or 1.0) * _stall_w(items[i])
          / (1.0 + max(0.0, float(items[i].get("overhead") or 0.0))) for i in use}      # wx: the weather of the strand's family on the route (services/weather.py) - 1 when nothing is known; overhead: a kind that puts 30 % more bytes on the line carries 23 % less, all else equal; stall: what its stall looks cost it (0 = the floor only)
    top = CEIL_LEAN if lean else (CEIL_TWO if len(use) == 2 else CEIL_MANY)
    ceil = {i: min(top, RAMP[max(0, min(3, int(items[i].get("stage", 3))))]) for i in use}
    floor = {i: min(FLOOR_LEAN if lean else FLOOR, ceil[i]) for i in use}

    if sum(ceil.values()) < 1.0:                                        # everybody is on the first steps: the ones that are fully in may take more than the ceiling
        for i in use:
            if int(items[i].get("stage", 3)) >= 3:
                ceil[i] = 1.0

    # still under 1: the ceilings are lifted ONE AT A TIME, the strand that has been in the longest first (the highest step, then the earliest step time), until they add up - never all at once: on the real pair
    # (2026-10-23) a tunnel that had just come back took 56 % in the same second as two strands of one minute, because all three were on step 0 and every ceiling went
    for i in sorted(use, key=lambda j: (-int(items[j].get("stage", 0)), int(items[j].get("stage_at") or 0))):
        if sum(ceil.values()) >= 1.0:
            break

        ceil[i] = 1.0

    free, fixed, room = set(use), {}, 1.0

    for _ in range(len(use) + 2):
        total = sum(raw[i] for i in free)
        share = {i: (room * raw[i] / total if total > 0 else room / len(free)) for i in free}
        over = {i for i in free if share[i] > ceil[i] + 1e-12}
        under = {i for i in free if share[i] < floor[i] - 1e-12}

        if not over and not under:
            break

        for i in over:                                                  # (the ceilings first: a strand held down gives its share to the others, who may then hit their own ceiling)
            fixed[i] = ceil[i]

        if not over:
            for i in under:
                fixed[i] = floor[i]

        for i in list(fixed):
            free.discard(i)

        room = 1.0 - sum(fixed.values())

        if not free:
            break

    result = dict(fixed)

    for i in free:
        total = sum(raw[j] for j in free)
        result[i] = room * raw[i] / total if total > 0 else room / len(free)

    s = sum(result.values())

    for i in use:
        w[i] = result[i] / s if s > 0 else 1.0 / len(use)

    return w


def _stall_w(item: dict) -> float:
    """The stall factor of an item in the weights: 1 when the item has none (every strand before 1.69.226, a strand with no stall look yet)."""
    v = item.get("stall")
    return 1.0 if v is None else max(0.0, min(1.0, float(v)))


def advance(stage: int, usable: bool, up_for: float, in_stage_for: float) -> int:
    """The step of a strand's way in after one more look: a strand that is not usable goes back to step 0; a usable one moves up one step when it has been healthy on its step for RAMP_STEP seconds."""
    if not usable:
        return 0

    if stage < 3 and in_stage_for >= RAMP_STEP and up_for >= USABLE_AFTER:
        return stage + 1

    return stage


def should_apply(prev: list[float] | None, new: list[float], now: float, applied_at: float, urgent: bool) -> bool:
    """Whether the rules on the server are rewritten now. At once: nothing stands yet, or something changed that cannot wait (a strand fell or came back, a step of the way in). A drift of ADJUST_BIG points
    after ADJUST_BIG_EVERY seconds, a drift of ADJUST_SMALL points after ADJUST_EVERY seconds; smaller drifts are left (a rule is rewritten in one transaction, but the shares should not dance)."""
    if prev is None or len(prev) != len(new) or urgent:
        return True

    drift = max(abs(a - b) for a, b in zip(prev, new))
    age = now - applied_at

    return (drift >= ADJUST_BIG and age >= ADJUST_BIG_EVERY) or (drift >= ADJUST_SMALL and age >= ADJUST_EVERY)


def chain_probs(weights: list[float]) -> list[float]:
    """The chance of each rule of the chain GIVEN that the rules above it did not take the connection. `weights`: the share of each strand in the order of the rules (the tunnel is not among them: what no
    rule takes goes to it). 0.3 and 0.3 -> 0.3 and 0.42857 (0.3 / 0.7); a rule that must take everything that reaches it is 1."""
    out, left = [], 1.0

    for x in weights:
        x = max(0.0, float(x))

        if x <= 0 or left <= 1e-9:
            out.append(0.0)
            continue

        p = min(1.0, x / left)
        out.append(1.0 if p >= 0.999999995 else p)
        left -= x

    return out


def prob_text(p: float) -> str:
    """'1' for a rule with no statistic match, else the kernel's text '0.xxxxxxxx'."""
    if p >= 0.999999995:
        return "1"

    return f"{max(p, 0.0):.8f}"


def plan_text(users_ports: list[int], strand_ports: list[list[int]], probs: list[float], protos: list[str]) -> str:
    """The `trident_set` plan: '<proto>:<users' port>:<shifted port>:<probability>' for every protocol, every users' port and every strand with a chance above 0, the rules of one port in the order of the strands.
    ValueError when a strand has not the ports of the tunnel or the plan would be too long."""
    out = []

    for proto in protos:
        for j, port in enumerate(users_ports):
            for ports, p in zip(strand_ports, probs):
                if p <= 0:
                    continue

                if len(ports) != len(users_ports):
                    raise ValueError("a strand does not forward the ports of the tunnel")

                t = prob_text(p)

                if t == "0.00000000":
                    continue

                out.append(f"{proto}:{int(port)}:{int(ports[j])}:{t}")

    if len(out) > MAX_PLAN:
        raise ValueError("the tunnel forwards too many ports to share")

    return ",".join(out)


def parse_list(out: str) -> dict[str, dict]:
    """The answer of the `trident_list` script -> {name: {"rules": [(proto, users' port, shifted port, probability)], "jumps": [(proto, users' port, chain, shadowed)]}}."""
    res: dict[str, dict] = {}

    for line in str(out).splitlines():
        p = line.split()

        if len(p) == 6 and p[0] == "TRULE" and p[3].isdigit() and p[4].isdigit():
            try:
                res.setdefault(p[1], {"rules": [], "jumps": []})["rules"].append((p[2], int(p[3]), int(p[4]), float(p[5])))
            except ValueError:
                continue
        elif len(p) == 6 and p[0] == "TJUMP" and p[3].isdigit() and p[5].isdigit():
            res.setdefault(p[1], {"rules": [], "jumps": []})["jumps"].append((p[2], int(p[3]), p[4], int(p[5])))

    return res


def same_plan(have: list[tuple], plan: str) -> bool:
    """Whether the rules read from the server are the plan (the same rules, in the same order, the same chances within a millionth)."""
    want = []

    for e in [x for x in plan.split(",") if x]:
        proto, port, to, prob = e.split(":")
        want.append((proto, int(port), int(to), 1.0 if prob == "1" else float(prob)))

    if len(want) != len(have):
        return False

    return all(a[:3] == b[:3] and abs(a[3] - b[3]) < 1e-6 for a, b in zip(sorted(want, key=lambda x: x[:3]), sorted(have, key=lambda x: x[:3])))


def strand_name(base: str, taken: set[str]) -> str:
    """The name of the extra strand: the standby's rule (`<base>-sb`, `-sb2` ... in at most 15 characters), so it is the first free one after the standby's."""
    return standby.standby_name(base, taken)


def relay_name(base: str, taken: set[str]) -> str:
    """The name of the relay strand: `<base>-rl`, `-rl2` ... in at most 15 characters, unique among `taken`."""
    stem = (str(base)[:11].rstrip("-") or "t") + "-rl"
    name, n = stem, 2

    while name in taken:
        name, n = f"{stem}{n}", n + 1

    return name


# ------------------------------------------------------------------ the mark, who owns the users' ports
def _doc() -> dict:
    return st.get("trident")


def _view() -> dict:
    """The document for READING (settings.peek: parsed once a second and shared; the list of tunnels asks for the marks and the record of every tunnel and a parse is 11 ms). Never change it: the readers below hand out a copy of their slice."""
    return st.peek("trident")


def marks() -> dict:
    return copy.deepcopy(_view().get("tunnels") or {})


def lean_on() -> bool:
    """The lean Trident (LEAN_DEFAULT) unless the setting `trident.lean` says false."""
    v = _doc().get("lean")
    return LEAN_DEFAULT if v is None else bool(v)


def set_lean(on: bool) -> dict:
    """The owner's switch: lean on or off for every Trident; the plans are put again at the next turn."""
    with _LOCK:
        st.put("trident", {"lean": bool(on)})

    _FORCE.update(marks())
    wake()
    return {"lean": lean_on()}


def _applied(name: str) -> dict:
    return copy.deepcopy((_view().get("applied") or {}).get(name) or {})


def _set_applied(name: str, data: dict | None) -> None:
    with _LOCK:
        d = _doc()
        cur = dict(d.get("applied") or {})

        if data is None:
            cur.pop(name, None)
        else:
            cur[name] = data

        st.put("trident", {"applied": cur})


def _merge_applied(name: str, changes: dict, cap: tuple[str, dict] | None = None) -> dict:
    """Change some fields of the record of `name` in one read-modify-write under the lock (the job and the speed-test threads write it: neither may lose the other's fields). `cap`: (strand index, entry) to put in `caps`."""
    with _LOCK:
        cur = dict(_doc().get("applied") or {})
        rec = dict(cur.get(name) or {})
        rec.update(changes)

        if cap is not None:
            caps = dict(rec.get("caps") or {})
            caps[cap[0]] = cap[1]
            rec["caps"] = caps

        cur[name] = rec
        st.put("trident", {"applied": cur})
        return rec


def owns(name: str) -> bool:
    """Whether the Trident of tunnel `name` is the writer of the NAT chain of its users' ports right now: marked, rules put at least once, and its job answered in the last minute. While this is False the standby's
    handover and the lanes work as if there were no Trident (a Trident whose job stands still must not leave a cut tunnel without its safety net)."""
    return time.time() - _ALIVE.get(name, 0.0) < ALIVE_FOR and name in marks() and bool(_applied(name).get("at"))


def _lock(name: str) -> threading.RLock:
    with _LOCK:
        return _LOCKS.setdefault(name, threading.RLock())


def _touch(server_id: int) -> None:
    with _LOCK:
        d = _doc()
        t = [int(x) for x in d.get("touched") or []]

        if server_id not in t:
            st.put("trident", {"touched": t + [server_id]})


def _failed(name: str) -> dict:
    return copy.deepcopy((_view().get("failed") or {}).get(name) or {})


def _set_failed(name: str, data: dict | None) -> None:
    with _LOCK:
        cur = dict(_doc().get("failed") or {})

        if data is None:
            cur.pop(name, None)
        else:
            cur[name] = data

        st.put("trident", {"failed": cur})


# ------------------------------------------------------------------ what the job reads
def _node(host: str, user: str, port: int):
    return standby._node(host, user, port)


def strand_row(db, name: str) -> Tunnel | None:
    return next((t for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(False))) if (t.record or {}).get("strand_of") == name and not (t.record or {}).get("relay")), None)


def relay_row(db, name: str) -> Tunnel | None:
    """The relay strand of a tunnel: a hidden tunnel from the same Iran server to ANOTHER foreign server (`record.relay = {"to": the tunnel's foreign server, "ports": [[local port on it, the tunnel's target port], ...]}`)."""
    return next((t for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(False))) if (t.record or {}).get("strand_of") == name and (t.record or {}).get("relay")), None)


def relay_mapping(text: str, taken: set[int]) -> tuple[str, list[tuple[int, int, int]]]:
    """Pure: ('40443:42096,40080:40080', [(443, 40443, 2096), (80, 40080, 80)]) - the users' port P becomes RELAY_SHIFT + P on the Iran server, and the tunnel's target port T becomes RELAY_SHIFT + T on the second foreign server
    (its local relay port: the tunnel's own target port there would collide with that server's own services). ValueError when a port cannot be shifted or is taken on the Iran server."""
    _, mapping = standby.shift_mapping(text, taken, RELAY_SHIFT)
    out, triples = [], []

    for m in builder.parse_ports(text):
        listen = mapping[m.listen]
        target = m.target or m.listen
        local = standby.shifted(target, RELAY_SHIFT)

        if local is None:
            raise ValueError(f"port {target} cannot be shifted for a relay")

        out.append(f"{listen}:{local}")
        triples.append((m.listen, listen, target))

    return ",".join(out), triples


def relay_spec(triples: list[tuple[int, int, int]], to_host: str) -> str:
    """Pure: the SPEC of the relay unit on the second foreign server: '<local port>:<the tunnel's foreign address>:<target port>,...'."""
    return ",".join(f"{standby.shifted(t, RELAY_SHIFT)}:{to_host}:{t}" for _, _, t in triples)


def _stale(t: Tunnel, p: dict | None) -> str:
    """Why an extra strand no longer fits its tunnel ('' = it does): other servers, other ports. A relay strand runs to ANOTHER foreign server on purpose: only its Iran server and its ports are compared."""
    if p is None:
        return ""

    rec = t.record or {}
    relay = bool(rec.get("relay"))

    if t.iran_server_id != p["iran_id"] or (not relay and t.foreign_server_id != p["foreign_id"]):
        return "the tunnel runs between other servers now"

    if relay and int((rec.get("relay") or {}).get("to") or 0) != int(p["foreign_id"]):
        return "the tunnel's foreign server changed"

    try:
        want = standby.norm_ports(relay_mapping(p["mapping"], set())[0] if relay else standby.shift_mapping(p["mapping"], set(), STRAND_SHIFT)[0])
        have = standby.norm_ports(rec.get("port_mapping") or "")
    except ValueError:
        return "the ports of the tunnel cannot be shifted"

    return "" if want == have else "the forwarded ports of the tunnel changed"


def _xview(t: Tunnel, p: dict | None) -> dict:
    """A tunnel or a strand as plain data for the conductor: state, delay, loss, kind, ports."""
    rec = t.record or {}
    return {"id": t.id, "name": t.name, "state": t.state, "state_since": int(t.state_since or 0), "last_check_at": int(t.last_check_at or 0), "kind": autopilot.kind_of(t.type, t.transport, rec),
            "ports": [int(x) for x in (t.forwarded_ports or []) if str(x).isdigit()], "udp": bool((rec.get("opts") or {}).get("accept_udp")), "rtt": t.rtt_ms,
            "loss": (t.detail or {}).get("loss_pct"), "last_error": t.last_error or "", "iran_id": t.iran_server_id, "foreign_id": t.foreign_server_id, "created_at": int(t.created_at or 0),
            "stale": _stale(t, p) if rec.get("strand_of") else "", "iran": (t.iran.host, t.iran.ssh_user, t.iran.ssh_port), "iran_off": t.iran.enabled is not False and t.iran.online is False,
            "bw": dict(rec.get("bw") or {}), "mtu": rec.get("mtu"), "relay": dict(rec.get("relay") or {}), "foreign": (t.foreign.host, t.foreign.ssh_user, t.foreign.ssh_port), "foreign_name": t.foreign.name,
            "foreign_off": t.foreign.enabled is not False and t.foreign.online is False}


def _read(name: str) -> dict:
    """{"p": the tunnel, "s1": its standby, "s2": the extra strand, "s3": the relay strand (through another foreign server), "sb": the standby view of services/standby.py} as plain data (None where there is no such row)."""
    v = standby._view(name)
    p, sb = v["p"], v["s"]

    with session() as db:
        t0 = db.scalars(select(Tunnel).where(Tunnel.name == name)).first()
        px = _xview(t0, None) if t0 is not None and p is not None else None
        r1 = standby_row_by_id(db, sb["id"]) if sb is not None else None
        s1 = _xview(r1, p) if r1 is not None else None
        r2 = strand_row(db, name)
        s2 = _xview(r2, p) if r2 is not None else None
        r3 = relay_row(db, name)
        s3 = _xview(r3, p) if r3 is not None else None

    if px is not None and p is not None:
        px.update({"mapping": p["mapping"], "ports": p["ports"], "off": p["off"]})

    if s1 is not None and sb is not None:
        s1.update({"stale": sb["stale"], "use": sb["use"], "parked": sb["parked"]})

    return {"p": px, "pv": p, "s1": s1, "s2": s2, "s3": s3, "sb": sb}


def _rows_of(v: dict) -> tuple:
    return (v.get("p"), v.get("s1"), v.get("s2"), v.get("s3"))


def standby_row_by_id(db, tid: int) -> Tunnel | None:
    return db.get(Tunnel, tid)


def _taken_ports(iran_id: int) -> set[int]:
    return standby._taken_ports(iran_id, "")


# ------------------------------------------------------------------ the extra strand: plan, build, mend, remove
def build_plan(name: str, kind: str = "") -> dict:
    """What the extra strand would be: its name, kind and ports - or ValueError with the reason there is none (nothing is built)."""
    v = _read(name)
    p, s1 = v["p"], v["s1"]

    if p is None:
        raise ValueError("tunnel not found")

    if not p["ports"]:
        raise ValueError("this tunnel forwards no port, so there is nothing to share")

    why = standby._busy_reason(p["iran_id"], p["foreign_id"])

    if why:
        raise ValueError(why)

    now = int(time.time())
    ports_text, mapping = standby.shift_mapping(p["mapping"], _taken_ports(p["iran_id"]), STRAND_SHIFT)
    chosen = [p["kind"]] + ([s1["kind"]] if s1 else [])

    if kind:
        if kind in chosen or not license.tunnel_kind_allowed(kind):
            raise ValueError(f"{kind} cannot be the extra strand here")

        k, note = kind, f"{kind}: asked for"
    else:
        pair = knowledge.pair(p["iran_id"], p["foreign_id"])
        kinds, _ = knowledge.plan_for(p["iran_id"], p["foreign_id"], p["kind"], False, False, now=now)
        skip = {x for x, at in (_failed(name).get("kinds") or {}).items() if now - int(at) < KIND_SKIP}
        k, note = pick_kind(kinds, chosen, pair, now, allowed=license.tunnel_kind_allowed, skip=skip, states=weather.states_for(p["iran_id"], p["foreign_id"]))

        if not k:
            raise ValueError(note)

    with session() as db:
        taken = {t.name for t in db.scalars(select(Tunnel))}

    return {"name": strand_name(name, taken), "kind": k, "note": note, "ports": ports_text, "mapping": mapping}


def build_strand(name: str, kind: str = "") -> int:
    """Start the build of the extra strand of tunnel `name`: a real tunnel of the chosen kind on the shifted ports (+30000), hidden like a standby, as a build action (its id). ValueError with the reason when it
    must not be built now."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only: nothing is built")

    v = _read(name)
    p, s1 = v["p"], v["s1"]

    if p is None:
        raise ValueError("tunnel not found")

    if v["s2"] is not None:
        raise ValueError("this tunnel already has its extra strand")

    if name in _BUILDS:
        raise ValueError("its extra strand is being built")

    if s1 is None or s1["state"] != "up":
        raise ValueError("the extra strand is built after the standby is up")

    if p["state"] != "up":
        raise ValueError(f"the tunnel is {p['state']}: a strand is built when it is up")

    if name in autopilot.repairing_names():
        raise ValueError("a repair works on this tunnel: the strand is built after it")

    if autopilot.quiet_now():
        raise ValueError("several servers are off, many tunnels are down or a failover is running: nothing is built now")

    plan = build_plan(name, kind)
    k, tr = tunnel_test.kind_parts(plan["kind"])
    iran_id, foreign_id = p["iran_id"], p["foreign_id"]

    if k == "backhaul":
        opts = {} if tunnel_test.kind_link(plan["kind"]) == "gre" else {"link": tunnel_test.kind_link(plan["kind"])}          # (an automatic build never installs a package: the Doctor's rule)
        aid = builder.start_build(iran_id, foreign_id, plan["ports"], tr, forced_name=plan["name"], opts=opts, standby_of=name, hidden_key="strand_of")
    else:
        aid = build_other.start_build(iran_id, foreign_id, plan["ports"], k, tr, {}, forced_name=plan["name"], measure="latency", standby_of=name, hidden_key="strand_of")

    with _LOCK:
        _BUILDS[name] = {"aid": aid, "name": plan["name"], "kind": plan["kind"], "at": int(time.time())}

    _NOTE.pop(name, None)
    log.info("trident: building the extra strand %s for %s (%s)", plan["name"], name, plan["note"])
    return aid


def _collect() -> None:
    """The strand builds that ended: a good one clears the failures, a bad one is counted (and its kind is not chosen again for a while)."""
    for name, b in list(_BUILDS.items()):
        with session() as db:
            e = db.get(ActionLog, b["aid"])
            done, ok, last = (bool(e.finished_at), bool(e.ok), (list(e.story or []) or [""])[-1]) if e is not None else (True, False, "the build is gone")

        if not done:
            if time.time() - b["at"] > BUILD_WAIT:
                with _LOCK:
                    _BUILDS.pop(name, None)

            continue

        with _LOCK:
            _BUILDS.pop(name, None)

        if ok:
            _set_failed(name, None)
            continue

        f = _failed(name)
        kinds = dict(f.get("kinds") or {})
        kinds[b["kind"]] = int(time.time())
        n = int(f.get("n") or 0) + 1
        _set_failed(name, {"n": n, "at": int(time.time()), "why": str(last)[:200], "kinds": kinds})
        log.info("trident: the build of %s for %s failed (%s): next try in %s s", b["name"], name, str(last)[:120], standby.retry_wait(n))


def remove_strand(name: str) -> list[str]:
    """Take the extra strand away: its share is already 0 (the caller parked or changed the plan), then the tunnel itself from both servers."""
    with _lock(name):
        with session() as db:
            t = strand_row(db, name)

            if t is None:
                return []

            tid = t.id
            off = any(srv is not None and srv.online is False for srv in (t.iran, t.foreign))

        return builder.delete_tunnel(tid, skip_offline=off)


# ------------------------------------------------------------------ the relay strand: through ANOTHER foreign server when the tunnel's foreign address is cut
def relay_due(usable: list[bool], states: dict, all_down_since: int, now: int, has_relay: bool) -> str:
    """Pure: why a relay strand is due now ('' = not): the tunnel's foreign address is cut for the ordinary families (`weather.address_cut`), or no strand at all has been usable for RELAY_AFTER - and no relay stands yet.
    (The owner, 2026-11-03: "if the Iran server's address is reachable and the foreign address is filtered, it must still answer".)"""
    if has_relay:
        return ""

    if weather.address_cut(states):
        return "the foreign server's address is filtered on this route (tcp, icmp and udp are all blocked)"

    if not any(usable) and all_down_since and now - all_down_since >= RELAY_AFTER:
        return f"no strand has carried for {now - all_down_since} s"

    return ""


def relay_keep(usable_own: list[bool], own_up_since: int, now: int, states: dict | None = None) -> bool:
    """Pure: does the relay strand stay - yes while the weather still says the foreign address is cut; else until the tunnel's OWN strands have carried again for RELAY_KEEP (counted from the later of: they came back,
    the relay stood)."""
    if states is not None and weather.address_cut(states):
        return True

    return not (any(usable_own) and own_up_since and now - own_up_since >= RELAY_KEEP)


def relay_target(iran_id: int, foreign_id: int, now: int | None = None) -> tuple[int, str]:
    """(the id of the SECOND foreign server, why) - the foreign server this Iran server reaches best right now: one with an UP tunnel from this Iran server (the surest sign), the most open families in its weather, the
    lowest delay; never the tunnel's own foreign server, never one that is off. (0, why not) when there is none."""
    now = now or int(time.time())
    cands: dict[int, dict] = {}
    walls = folders.load()          # (1.69.286: the strand goes through a foreign server this Iran server may be paired with - not one of a private Servers folder of someone else)

    with session() as db:
        servers = {s.id: s for s in db.scalars(select(Server)) if s.role == "foreign" and s.enabled and s.online is not False and s.id != foreign_id and walls.compatible(iran_id, s.id)}

        for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == iran_id)):
            if t.foreign_server_id in servers and not is_temp(t.name) and t.state in ("up", "degraded") and not (t.record or {}).get("relay"):
                c = cands.setdefault(t.foreign_server_id, {"up": 0, "rtt": None})
                c["up"] += 1

                if t.rtt_ms is not None and (c["rtt"] is None or float(t.rtt_ms) < c["rtt"]):
                    c["rtt"] = float(t.rtt_ms)

        for sid in servers:
            cands.setdefault(sid, {"up": 0, "rtt": None})

        names = {sid: s.name for sid, s in servers.items()}

    if not cands:
        return 0, "no other foreign server is on"

    def key(sid: int):
        c = cands[sid]
        wx = weather.weather_of(iran_id, sid)
        return (c["up"] == 0, -sum(1 for e in wx.values() if e.get("state") == "open"), sum(1 for e in wx.values() if e.get("state") == "blocked"), c["rtt"] if c["rtt"] is not None else 9999.0, sid)

    best = min(cands, key=key)
    c = cands[best]

    if c["up"] == 0 and not weather.open_families(iran_id, best):
        return 0, "no other foreign server is known to be reachable from this Iran server now (no tunnel of it is up, nothing open in the weather)"

    return best, f"{names[best]}: {c['up']} tunnel(s) up from this Iran server" + (f", {c['rtt']:.0f} ms" if c["rtt"] is not None else "") + (", open families: " + ", ".join(sorted(weather.open_families(iran_id, best))) if weather.open_families(iran_id, best) else "")


def relay_plan(name: str) -> dict:
    """What the relay strand would be: `via` the second foreign server (the strand's own foreign end), `to` / `to_host` the tunnel's foreign server (where the unit carries the connections on to), its name, kind and
    ports - or ValueError with the reason there is none."""
    v = _read(name)
    p = v["p"]

    if p is None:
        raise ValueError("tunnel not found")

    if not p["ports"]:
        raise ValueError("this tunnel forwards no port, so there is nothing to relay")

    now = int(time.time())
    to_id, why_to = relay_target(p["iran_id"], p["foreign_id"], now)

    if not to_id:
        raise ValueError(why_to)

    why = standby._busy_reason(p["iran_id"], to_id)

    if why:
        raise ValueError(why)

    ports_text, triples = relay_mapping(p["mapping"], _taken_ports(p["iran_id"]))
    pair = knowledge.pair(p["iran_id"], to_id)
    kinds, _ = knowledge.plan_for(p["iran_id"], to_id, "", False, False, now=now)
    skip = {x for x, at in (_failed(name + "#relay").get("kinds") or {}).items() if now - int(at) < KIND_SKIP}
    k, note = pick_kind(kinds, [], pair, now, allowed=license.tunnel_kind_allowed, skip=skip, states=weather.states_for(p["iran_id"], to_id))

    if not k:
        raise ValueError(note)

    with session() as db:
        taken = {t.name for t in db.scalars(select(Tunnel))}
        to_host = (db.get(Server, p["foreign_id"]) or Server(host="")).host

    return {"name": relay_name(name, taken), "kind": k, "note": f"through {why_to}; {note}", "ports": ports_text, "triples": triples, "via": to_id, "to": int(p["foreign_id"]), "to_host": to_host}


def build_relay(name: str) -> int:
    """Start the build of the relay strand: a real tunnel from the Iran server to the second foreign server on the relay ports, hidden like a strand, `record.relay` naming the tunnel's foreign server and the ports the
    relay unit must forward (put by `_ensure_relay` when the strand is up). ValueError with the reason when it must not be built now."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only: nothing is built")

    v = _read(name)
    p = v["p"]
    key = name + "#relay"

    if p is None:
        raise ValueError("tunnel not found")

    if v["s3"] is not None:
        raise ValueError("this tunnel already has its relay strand")

    if key in _BUILDS:
        raise ValueError("its relay strand is being built")

    if p.get("iran_off"):
        raise ValueError("the Iran server is off: a relay is built when it is on")

    if p.get("foreign_off"):
        raise ValueError("the foreign server itself is off (the panel cannot reach it either): a relay through another server would not reach it")

    if autopilot.quiet_now():
        raise ValueError("several servers are off, many tunnels are down or a failover is running: nothing is built now")

    plan = relay_plan(name)
    k, tr = tunnel_test.kind_parts(plan["kind"])
    relay = {"to": int(plan["to"]), "to_host": plan["to_host"], "ports": [[standby.shifted(t, RELAY_SHIFT), t] for _, _, t in plan["triples"]]}          # (the tunnel's foreign server: where the unit carries on to)

    if k == "backhaul":
        opts = {} if tunnel_test.kind_link(plan["kind"]) == "gre" else {"link": tunnel_test.kind_link(plan["kind"])}
        aid = builder.start_build(p["iran_id"], plan["via"], plan["ports"], tr, forced_name=plan["name"], opts=opts, standby_of=name, hidden_key="strand_of", extra_record={"relay": relay})
    else:
        aid = build_other.start_build(p["iran_id"], plan["via"], plan["ports"], k, tr, {}, forced_name=plan["name"], measure="latency", standby_of=name, hidden_key="strand_of", extra_record={"relay": relay})

    with _LOCK:
        _BUILDS[key] = {"aid": aid, "name": plan["name"], "kind": plan["kind"], "at": int(time.time())}

    log.info("trident: building the relay strand %s for %s (%s)", plan["name"], name, plan["note"])

    with session() as db:
        emit(db, "warn", "tunnels", f"Trident of {name}: the foreign server's address looks filtered from its Iran server - a relay strand ({plan['kind']}) is being built {plan['note'].split(';')[0]}.", name)

    return aid


def _ensure_relay(name: str, s3: dict, applied: dict, now: int) -> None:
    """The relay unit on the second foreign server: put (idempotent) when the relay strand is up and it was not put in the last RELAY_EVERY (or never)."""
    if s3["state"] not in ("up", "degraded") or s3.get("foreign_off"):
        return

    r = s3.get("relay") or {}
    age = now - int(applied.get("relay_at") or 0)

    if applied.get("relay_at") and age < (RELAY_EVERY if applied.get("relay_ok") else RELAY_RETRY):
        return

    spec = ",".join(f"{int(lp)}:{r.get('to_host')}:{int(t)}" for lp, t in (r.get("ports") or []))

    try:
        out = run_action(_node(*s3["foreign"]), "relay_on", {"NAME": name, "SPEC": spec}, timeout=60)
    except (SSHError, ValueError) as e:
        _merge_applied(name, {"relay_at": now, "relay_ok": False, "relay_why": str(e)[:120]})
        return

    m = re.search(rf"RELAY_ON {re.escape(name)} (\d+) (\d+)/(\d+)", out)
    ok, why = (True, "") if m else (False, out.strip()[-120:])

    if m and int(m.group(2)) == 0 and int(m.group(3)) > 0:
        ok, why = False, f"the tunnel's foreign server does not answer on its service ports from {s3.get('foreign_name')}: the relay cannot carry (a firewall there keeps the ports to the tunnel?)"

    _merge_applied(name, {"relay_at": now, "relay_ok": ok, "relay_why": why, "relay_reach": m.group(2) + "/" + m.group(3) if m else ""})

    if not ok:
        _note(name, f"the relay strand stands but does not carry: {why}")
        log.warning("trident: the relay unit of %s on %s: %s", name, s3.get("foreign_name"), why)


def remove_relay(name: str) -> list[str]:
    """Take the relay strand away: the relay unit on the second foreign server first (when that server answers), then the tunnel itself from both servers."""
    with _lock(name):
        with session() as db:
            t = relay_row(db, name)

            if t is None:
                return []

            tid = t.id
            node = _node(t.foreign.host, t.foreign.ssh_user, t.foreign.ssh_port) if t.foreign is not None and t.foreign.online is not False else None
            off = any(srv is not None and srv.online is False for srv in (t.iran, t.foreign))

        if node is not None:
            try:
                run_action(node, "relay_off", {"NAME": name}, timeout=40)
            except (SSHError, ValueError) as e:
                log.warning("trident: the relay unit of %s could not be taken off: %s", name, str(e)[:120])

        _merge_applied(name, {"relay_at": 0, "relay_ok": False, "relay_retire": 0, "relay_seen": 0, "relay_why": "", "relay_reach": ""})
        return builder.delete_tunnel(tid, skip_offline=off)


def _remove_relay_async(name: str, why: str) -> None:
    key = name + "#relay"

    with _LOCK:
        if key in _REMOVING:
            return

        _REMOVING.add(key)

    def work():
        try:
            log.info("trident: the relay strand of %s is removed (%s)", name, why)
            remove_relay(name)
        except (ValueError, RuntimeError, SSHError) as e:
            log.warning("trident: the relay strand of %s could not be removed yet: %s", name, str(e)[:120])
        except Exception:
            log.exception("trident: removing the relay strand of %s crashed", name)
        finally:
            with _LOCK:
                _REMOVING.discard(key)

    threading.Thread(target=work, name=f"trident-remove-relay-{name}", daemon=True).start()


def _relay_step(name: str, v: dict, items: list, applied: dict, now: int) -> None:
    """The relay strand's own turn: built when the tunnel's foreign address is cut (or nothing has carried for a minute) and another foreign server is reachable; its unit put when it is up; removed after the tunnel's own
    strands have carried again for RELAY_KEEP; mended like a strand meanwhile."""
    p, s3 = v["p"], v["s3"]
    key = name + "#relay"
    own = [bool(it and it["usable"]) for it in items[:3]]
    all_down_since = int(applied.get("all_down_since") or 0)
    own_up_since = int(applied.get("own_up_since") or 0)

    if any(own):
        changes = {"all_down_since": 0, **({"own_up_since": now} if not own_up_since else {})}
    else:
        changes = {"own_up_since": 0, **({"all_down_since": now} if not all_down_since else {})}

    if changes != {k: applied.get(k) for k in changes}:
        _merge_applied(name, changes)
        applied = {**applied, **changes}

    states = weather.weather_of(p["iran_id"], p["foreign_id"])

    if s3 is None:
        why = relay_due(own, states, int(applied.get("all_down_since") or 0), now, False)

        if why and key not in _BUILDS and now >= int(_failed(key).get("at") or 0) + standby.retry_wait(int(_failed(key).get("n") or 0)) and time.time() >= _RETRY_AT.get(key, 0.0):
            try:
                build_relay(name)
            except ValueError as e:
                _note(name, f"a relay strand is due ({why}) but cannot be built: {str(e)[:100]}")
                _RETRY_AT[key] = time.time() + BUILD_RETRY

        return

    if not applied.get("relay_seen"):
        applied = _merge_applied(name, {"relay_seen": now})          # (the relay strand stands from now: the own strands' way back is counted from here at the earliest)

    if s3["stale"] and key not in _REMOVING:
        _remove_relay_async(name, s3["stale"])                       # (its share is already 0: a stale strand is not usable)
        return

    back_since = max(int(applied.get("own_up_since") or 0), int(applied.get("relay_seen") or 0)) if applied.get("own_up_since") else 0

    if not relay_keep(own, back_since, now, states) and key not in _REMOVING:
        if not applied.get("relay_retire"):
            _merge_applied(name, {"relay_retire": now, "relay_ok": False})          # its share goes first (the next turn's plan leaves it out), the strand itself a turn later
            return

        if now - int(applied["relay_retire"]) >= TICK:
            _remove_relay_async(name, f"the tunnel's own strands have carried again for {(now - back_since) // 60} min")

        return

    if applied.get("relay_retire"):
        _merge_applied(name, {"relay_retire": 0})          # (the own strands fell again before the relay went: it stays)

    if time.time() - _CHECKED.get(s3["id"], 0) >= CHECK_EVERY:
        _CHECKED[s3["id"]] = time.time()
        _check_async(s3["id"])

    _ensure_relay(name, s3, applied, now)

    if s3["state"] in ("up", "degraded") or key in _REMOVING:
        return

    sick = now - int(s3["state_since"] or now)

    if sick >= REBUILD_AFTER and not p.get("off"):
        _remove_relay_async(name, f"it has not been up for {sick} s: it is built again")
    elif sick >= UNHEALTHY_AFTER and time.time() - _RESTARTED.get(s3["id"], 0) >= RESTART_EVERY:
        _RESTARTED[s3["id"]] = time.time()
        threading.Thread(target=_restart_strand, args=({"id": s3["id"], "name": s3["name"]},), name=f"trident-restart-{s3['name']}", daemon=True).start()


def _restart_strand(s: dict) -> None:
    standby._restart(s)


# ------------------------------------------------------------------ the rules on the Iran server
def _act(node, action: str, params: dict) -> str:
    return run_action(node, action, params, timeout=40)


def _put(node, name: str, plan: str) -> int:
    out = _act(node, "trident_set", {"NAME": name, "PLAN": plan})
    m = re.search(rf"TRIDENT_SET {re.escape(name)} (\d+)", out)
    want = len([x for x in plan.split(",") if x])

    if not m or int(m.group(1)) != want:
        raise RuntimeError("the trident was not put: " + (out.split("TRIDENT_FAIL", 1)[-1].strip() if "TRIDENT_FAIL" in out else out.strip()[-160:]))

    return want


def _off(node, name: str, park: int) -> tuple[int, int, int]:
    """trident_off: (redirects left, rules of the tag left, connections on the shifted ports). RuntimeError when the answer is not understood."""
    out = _act(node, "trident_off", {"NAME": name, "PARK": str(park)})
    m = re.search(rf"TRIDENT_OFF {re.escape(name)} (\d+) (\d+) (\d+)", out)

    if not m:
        raise RuntimeError("the trident rules were not taken off: " + out.strip()[-160:])

    return int(m.group(1)), int(m.group(2)), int(m.group(3))


# ------------------------------------------------------------------ the conductor
def _stab_of(pair: dict | None, kind: str, now: int) -> float | None:
    e = ((pair or {}).get("kinds") or {}).get(kind)
    s = knowledge.stability(e, now)
    return None if s is None else s["pct"] / 100.0


def _cap_of(item: dict, applied: dict, now: int) -> float | None:
    """The capacity (Mb/s) of a strand: the tunnel's usual level of its own light test; a strand's own measurement kept in the trident's record."""
    if item["idx"] == 0:
        return lanes.cap_of(item.get("bw"), now)

    c = (applied.get("caps") or {}).get(str(item["idx"])) or {}

    if c.get("v") and c.get("kind") == item["kind"] and now - int(c.get("at") or 0) < (CAP_FRESH_LEAN if lean_on() else CAP_FRESH):
        return float(c["v"])

    return None


def _measure_async(name: str, item: dict) -> None:
    """One light test of a strand (two connections, 3 s): its capacity, kept for CAP_FRESH. In a thread - the job never waits for a speed test."""
    sid = item["id"]

    with _LOCK:
        if sid in _MEASURING:
            return

        _MEASURING.add(sid)

    def work():
        idx = str(item["idx"])

        try:
            bw, _ = bandwidth.measure(sid)
            down = float(bw.get("down") or 0)

            if down > 0:
                _merge_applied(name, {}, (idx, {"v": round(down, 1), "at": int(time.time()), "kind": item["kind"]}))
            else:
                _merge_applied(name, {}, (idx, {"v": 0, "at": 0, "kind": item["kind"], "fail_at": int(time.time())}))
        except (ValueError, RuntimeError, SSHError) as e:
            _merge_applied(name, {}, (idx, {"v": 0, "at": 0, "kind": item["kind"], "fail_at": int(time.time()), "why": str(e)[:120]}))
        except Exception:
            log.exception("trident: measuring %s crashed", item.get("name"))
        finally:
            with _LOCK:
                _MEASURING.discard(sid)

    threading.Thread(target=work, name=f"trident-measure-{item['name']}", daemon=True).start()


def _items(name: str, v: dict, applied: dict, now: int) -> list[dict]:
    """The strands as the conductor reads them: index 0 the tunnel, 1 its standby, 2 the extra strand (an item with no row is None)."""
    ref = v["p"] or v.get("ref")
    pair = knowledge.pair(ref["iran_id"], ref["foreign_id"]) if ref else None
    stages = list(applied.get("stages") or [3, 0, 0, 0])
    since = list(applied.get("stage_at") or [now, now, now, now])
    out = []

    was = list(applied.get("usable") or [])

    for idx, row in enumerate(_rows_of(v)):
        if row is None:
            out.append(None)
            continue

        up_for = now - int(row["state_since"] or now) if row["state"] in ("up", "degraded") else 0
        before = bool(was[idx]) if idx < len(was) else False
        usable = row["state"] in ("up", "degraded") and not row.get("stale") and (up_for >= USABLE_AFTER or before)          # (a strand that had a share keeps it through a change of its own state up <-> degraded; one that was down has to settle first)

        if idx == 1 and (row.get("use") or {}):
            usable = False                     # a handover of the standby stands: the standby job gives it back first

        stage = int(stages[idx]) if idx < len(stages) else 0
        stage_at = int(since[idx]) if idx < len(since) else now

        if usable and not before:              # it enters now: the tunnel the first time the trident looks at it is fully in; a strand, or the tunnel after it was down, starts on the first step
            stage, stage_at = (3 if idx == 0 and not was else 0), now

        if idx == 3 and not (applied.get("relay_ok") and row["state"] in ("up", "degraded")):
            usable = False                     # the relay strand carries only once its relay unit stands on the second foreign server

        with _LOCK:
            born, ent = int(row.get("created_at") or 0), _LOSS.get(int(row["id"]))

            if ent is None or ent[0] != born:
                ent = (born, deque(maxlen=LOSS_LOOKS))
                _LOSS[int(row["id"])] = ent

            loss = smooth_loss(ent[1], int(row.get("last_check_at") or 0), row["loss"])          # (the least of the last checks: one lost ping is not a worse strand)
            sl = _STALL.get(int(row["id"]))
            stalls, p95, n_st = stall_of(sl[1]) if sl is not None and sl[0] == born else (None, None, 0)          # (the stall looks of this row, pooled; a rebuilt strand under the same id starts anew)

        item = {"idx": idx, "id": row["id"], "name": row["name"], "kind": row["kind"], "state": row["state"], "up_for": up_for, "usable": usable, "rtt": row["rtt"], "loss": loss, "overhead": wire_overhead(row["kind"]),
                "ports": row["ports"], "udp": False if idx == 3 else row["udp"], "bw": row.get("bw"), "stab": _stab_of(pair, row["kind"], now), "mtu": mtu_of(row["kind"], row.get("mtu")), "stage": stage, "stage_at": stage_at, "iran": row["iran"], "last_error": row["last_error"],
                "born": born, "stall": stall_factor(stalls, p95) if n_st >= STALL_MIN else 1.0, "stall_pct": stalls, "stall_p95": p95}          # stall: the factor of its stall looks once STALL_MIN answers are in (`stall_factor`)
        item["cap"] = _cap_of(item, applied, now)
        item["wx"], item["wx_word"] = weather.factor_for(row["iran_id"], row["foreign_id"], row["kind"], now)          # the weather of its family on the route: 1.0 and "" when nothing is known (a relay strand: the route to the second foreign server)
        out.append(item)

    return out


def _protos(items: list[dict | None]) -> list[str]:
    """tcp always; udp too when every usable strand carries UDP (a UDP flow that is shared must find its answer on the strand that took it)."""
    live = [i for i in items if i is not None and i.get("usable")]
    return ["tcp"] + (["udp"] if live and all(i["udp"] for i in live) else [])


def _plan_for(p: dict, items: list[dict | None], weights: list[float]) -> str:
    """The plan for the weights: the strands 1 and 2 are the rules (in that order), the tunnel gets what they do not take."""
    rules = [(i, weights[k + 1]) for k, i in enumerate(items[1:])]
    probs = chain_probs([w if i is not None else 0.0 for i, w in rules])
    live = [(i, pr) for (i, _), pr in zip(rules, probs) if i is not None and pr > 0]

    if not live:
        return ""

    return plan_text(p["ports"], [i["ports"] for i, _ in live], [pr for _, pr in live], _protos(list(items)))


def _note(name: str, text: str) -> None:
    _NOTE[name] = text


def _apply(name: str, v: dict, items: list[dict], weights: list[float], now: int, why: str) -> dict | None:
    """Put the plan (or park the trident when no strand has a share) and keep what stands. RuntimeError when the server did not take it; what stood before stays then. None: there is nothing to put and nothing
    was ever put (the tunnel alone carries everything: the server is not touched)."""
    p = v["p"] or v["ref"]                  # (ref: the ports and the Iran server remembered while the tunnel's row is missing, see `_gone_share`)
    iran = _node(*p["iran"])
    plan = _plan_for(p, items, weights)
    prev = _applied(name)

    if not plan and not prev.get("at"):
        return None

    if plan:
        n = _put(iran, name, plan)
        state = "active"
    else:
        _off(iran, name, 1)
        n, state = 0, "idle"

    rec = _merge_applied(name, {"w": _trim(items, [round(x, 4) for x in weights]), "usable": _trim(items, [bool(i and i["usable"]) for i in items]), "stages": _trim(items, [(i or {}).get("stage", 0) for i in items]),
                                "stage_at": _trim(items, [(i or {}).get("stage_at", now) for i in items]), "plan": plan, "at": now, "iran_id": p["iran_id"], "ports": list(p["ports"]), "state": state, "rules": n,
                                "why": why[:160], "parked": not plan, "off": False})
    _touch(p["iran_id"])

    if plan:
        tunnels.HANDED.add(name)            # (a request from another Iran server to the users' port may be answered by a strand: the tunnel is judged by what IT carries)
    else:
        tunnels.HANDED.discard(name)

    return rec


def _words(items: list[dict], weights: list[float]) -> str:
    return ", ".join(f"{(i['kind'] if i else '-')} {round(100 * w)} %" for i, w in zip(items, weights) if i is not None)


def _trim(items: list, values: list) -> list:
    """`values` cut after the last strand that has a row (the relay strand is the fourth: a tunnel without one keeps its lists of three, as before)."""
    n = max([i + 1 for i, it in enumerate(items) if it is not None] or [1])
    return list(values)[:max(n, 3)]


def _step(name: str) -> None:
    now = int(time.time())
    mk = marks().get(name)

    if mk is None:
        return

    v = _read(name)
    p = v["p"]

    if p is None:
        since = _MISSING.setdefault(name, now)

        if now - since > MISSING_GRACE:
            _MISSING.pop(name, None)
            forget(name)
        elif actions.doctor_mode() != "off" and not get_settings().read_only:
            try:
                _gone_share(name, v, now)
            except (SSHError, ValueError, RuntimeError) as e:
                _note(name, f"the Trident could not move the share of the tunnel being rebuilt: {str(e)[:100]}")

        _ALIVE[name] = time.time()
        return

    _MISSING.pop(name, None)
    auto = actions.doctor_mode() != "off" and not get_settings().read_only

    if not auto:
        _note(name, "the Doctor is off (or the panel is read-only): the Trident does nothing by itself")
        _ALIVE[name] = time.time()
        return

    s1, s2 = v["s1"], v["s2"]
    iran_off = bool(p.get("off"))

    if s1 is None:
        if name not in standby._marks():
            standby._mark(name, True)            # (the standby is strand 1: it is built by the standby job)
            standby.wake()

        _note(name, "waiting for the standby (strand 1) to be built")

    if s1 is not None and s2 is None and name not in _BUILDS:
        f = _failed(name)
        wait_until = int(f.get("at") or 0) + standby.retry_wait(int(f.get("n") or 0)) if f.get("n") else 0

        if now >= wait_until and time.time() >= _RETRY_AT.get(name, 0.0) and s1["state"] == "up" and p["state"] == "up" and not iran_off:
            try:
                build_strand(name)
            except ValueError as e:
                _note(name, str(e))
                _RETRY_AT[name] = time.time() + BUILD_RETRY          # (the reason is looked at again in half a minute, not at every turn)

    if s2 is not None and not s2["stale"] and time.time() - _CHECKED.get(s2["id"], 0) >= CHECK_EVERY:
        _CHECKED[s2["id"]] = time.time()
        _check_async(s2["id"])                 # (the look takes seconds: its answer is read at the next turn)

    applied = _applied(name)

    if applied.get("state") == "active":
        tunnels.HANDED.add(name)                 # (a give-back of the standby takes it off the set; while a plan stands the tunnel is judged by what IT carries)

    items = _items(name, v, applied, now)

    for it in items:                           # the capacity of a strand nobody measured yet: one light test, in a thread, only while everything is calm
        if it is not None and it["idx"] > 0 and it["usable"] and it["cap"] is None and p["state"] == "up" and not autopilot.storm_now() and name not in autopilot.repairing_names():
            c = (applied.get("caps") or {}).get(str(it["idx"])) or {}

            if now - int(c.get("fail_at") or 0) >= CAP_RETRY:
                _measure_async(name, it)

    if sum(1 for it in items if it is not None and it["usable"]) >= 2 and time.time() - _STALL_AT.get(name, 0.0) >= STALL_EVERY and not iran_off and not autopilot.storm_now() and name not in autopilot.repairing_names():
        _STALL_AT[name] = time.time()          # the stall look: STALL_N small requests to every strand that is up, made on the Iran server, in a thread; what it finds is read by `_items` at the next turns
        _stall_async(name, p, [it for it in items if it is not None and it["state"] in ("up", "degraded") and it["ports"]])

    for it in items:                           # the way in: a step up after RAMP_STEP, back to 0 when the strand is not usable
        if it is None:
            continue

        new = advance(it["stage"], it["usable"], it["up_for"], now - it["stage_at"])

        if new != it["stage"]:
            it["stage"], it["stage_at"] = new, now
        elif not it["usable"]:
            it["stage_at"] = now

    weights = target_weights([({"usable": False} if it is None else it) for it in items], lean=lean_on())
    prev_w = applied.get("w")
    prev_usable = applied.get("usable")
    prev_stages = applied.get("stages")
    usable_now = _trim(items, [bool(i and i["usable"]) for i in items])
    stages_now = _trim(items, [(i or {}).get("stage", 0) for i in items])
    forced = name in _FORCE
    urgent = prev_usable != usable_now or prev_stages != stages_now or forced

    if prev_w is not None and len(prev_w) != len(_trim(items, weights)):
        prev_w = None

    if prev_w is not None:
        prev_w = list(prev_w) + [0.0] * (len(weights) - len(prev_w))

    sh = _shadowed_note(v)

    if sh:
        _note(name, sh)
        _mend_strand(name, p, s2, now)
        _ALIVE[name] = time.time()
        return

    if should_apply(prev_w, weights, now, int(applied.get("at") or 0), urgent):
        try:
            rec = _apply(name, v, items, weights, now, _words(items, weights))
        except (SSHError, ValueError, RuntimeError) as e:
            _note(name, f"the Trident could not be put: {str(e)[:120]}")
            log.warning("trident: %s could not be put: %s", name, str(e)[:160])
            _ALIVE[name] = time.time()
            return

        _FORCE.discard(name)

        if rec is not None:
            _told(name, items, prev_usable, usable_now, weights)
            _NOTE.pop(name, None)
            log.info("trident: %s -> %s (%s)", name, rec["state"], rec["why"])
    elif not (_NOTE.get(name) or "").startswith(("the Trident could not", "waiting for", "the extra strand", "a handover", "the relay strand", "a relay strand")) and applied.get("at"):
        _NOTE.pop(name, None)

    _mend_strand(name, p, s2, now)          # (last: a strand that is to be removed has had its share taken away by the plan above)
    _renew_if_due(name, v, applied, now)

    try:
        _relay_step(name, v, items, _applied(name), now)
    except (SSHError, ValueError, RuntimeError) as e:
        log.warning("trident: the relay step of %s: %s", name, str(e)[:160])

    _ALIVE[name] = time.time()


def renew_due(fam: str, states: dict[str, dict], used: set[str], renewed_at: int, now: int) -> str:
    """Pure: the open family an extra strand of family `fam` should be built again from ('' = leave it): its family has been under pressure or blocked on the route for RENEW_AFTER, another family that no other strand
    uses is open, and the last renewal is older than RENEW_EVERY. `states`: the weather of the route {family: {"state", "since"}}."""
    e = states.get(fam) or {}

    if e.get("state") not in ("pressure", "blocked") or now - int(e.get("since") or now) < RENEW_AFTER or now - int(renewed_at or 0) < RENEW_EVERY:
        return ""

    open_fams = sorted(f for f, x in states.items() if x.get("state") == "open" and f not in used and f != fam)
    return open_fams[0] if open_fams else ""


def _renew_if_due(name: str, v: dict, applied: dict, now: int) -> None:
    """The extra strand is built again as a kind of an open family when its own family has been bad on the route for hours (`renew_due`); the normal build path picks the kind (pick_kind reads the weather)."""
    p, s1, s2 = v["p"], v["s1"], v["s2"]

    if s2 is None or name in _REMOVING or s2["state"] not in ("up", "degraded") or p is None:
        return

    states = weather.weather_of(p["iran_id"], p["foreign_id"])
    fam = weather.family_of_kind(s2["kind"])
    used = {weather.family_of_kind(p["kind"])} | ({weather.family_of_kind(s1["kind"])} if s1 else set())
    to = renew_due(fam, states, used, int(applied.get("renewed_at") or 0), now)

    if not to:
        return

    since = int((states.get(fam) or {}).get("since") or now)
    _merge_applied(name, {"renewed_at": now})
    _remove_async(name, f"its family {fam} has been {states[fam]['state']} on this route for {max(1, (now - since) // 3600)} h while {to} is open: built again as another kind")


def _gone_share(name: str, v: dict, now: int) -> None:
    """The row of the tunnel is missing - the Doctor is rebuilding it (the old one is removed, the new one is not recorded yet; about a minute or two): the share the tunnel had goes to the strands at once, so
    that a rebuild of a tunnel that was still up cuts nothing. Needs what the last plan remembered (the users' ports) and a strand that is usable."""
    a = _applied(name)
    rows = [r for r in (v["s1"], v["s2"], v.get("s3")) if r is not None]
    w = list(a.get("w") or [])

    if not a.get("at") or not a.get("ports") or not rows or not w or float(w[0]) <= 0 or a.get("state") != "active":
        return

    ref = {"ports": [int(x) for x in a["ports"]], "iran": rows[0]["iran"], "iran_id": rows[0]["iran_id"], "foreign_id": rows[0]["foreign_id"]}
    vv = {**v, "ref": ref}
    items = _items(name, vv, a, now)

    if not any(it is not None and it["usable"] for it in items):
        return

    for it in items:
        if it is not None and it["idx"] > 0 and not it["usable"]:
            it["stage"], it["stage_at"] = 0, now

    weights = target_weights([({"usable": False} if it is None else it) for it in items], lean=lean_on())

    if should_apply(_trim(items, list(a.get("w") or []) + [0.0] * 4), weights, now, int(a.get("at") or 0), True):
        rec = _apply(name, vv, items, weights, now, "the tunnel is being rebuilt: " + _words(items, weights))

        if rec is not None:
            log.info("trident: %s is being rebuilt: its share went to the strands (%s)", name, rec["why"])


def _check_async(sid: int) -> None:
    with _LOCK:
        if sid in _CHECKING:
            return

        _CHECKING.add(sid)

    def work():
        try:
            tunnels.check_tunnel(sid)
        except Exception:
            log.exception("trident: the look at a strand crashed")
        finally:
            with _LOCK:
                _CHECKING.discard(sid)

    threading.Thread(target=work, name=f"trident-check-{sid}", daemon=True).start()


def _stall_look(name: str, node, probes: list[tuple[int, int, int]]) -> dict[int, dict]:
    """One stall look of a Trident: the reviewed read-only script `strand_probe` on the Iran server - STALL_N small GETs to 127.0.0.1:<port> for the first port of every strand given as (row id, created_at, port) -
    and what it said kept in memory per strand (`_STALL`, the last STALL_LOOKS looks). Returns {row id: the parsed line}. A request made ON the server never passes the Trident's NAT chain (it stands in
    PREROUTING): every port measures its own strand alone, the users' port the tunnel itself. SSHError / ValueError when the server did not answer or said nothing the panel understands."""
    if not probes:
        return {}

    out = run_script(node, "strand_probe", {"PORTS": " ".join(str(port) for _, _, port in probes), "N": str(STALL_N)}, timeout=STALL_N * 7 + 15)
    got = parse_probe(out)

    if not got:
        raise ValueError("the stall look answered nothing the panel understands: " + out.strip().replace("\n", " | ")[-120:])

    now, seen = int(time.time()), {}

    with _LOCK:
        for rid, born, port in probes:
            r = got.get(int(port))

            if r is None:
                continue

            ent = _STALL.get(int(rid))

            if ent is None or ent[0] != int(born):
                ent = (int(born), deque(maxlen=STALL_LOOKS))
                _STALL[int(rid)] = ent

            ent[1].append({"at": now, **r})
            seen[int(rid)] = r

    log.debug("trident: the stall look of %s: %s", name, " ".join(f"{port}={r['stalls']}/{r['n']}" for port, r in sorted(got.items())))
    return seen


def _stall_async(name: str, p: dict, items: list[dict]) -> None:
    """The stall look in a thread (the conductor never waits for ssh): `_stall_look` with the first port of every strand that is up. One look per tunnel at a time; a look that fails is logged and left - the next one is in STALL_EVERY."""
    probes = [(int(it["id"]), int(it.get("born") or 0), int(it["ports"][0])) for it in items if it.get("ports")]

    if not probes:
        return

    with _LOCK:
        if name in _STALLING:
            return

        _STALLING.add(name)

    def work():
        try:
            _stall_look(name, _node(*p["iran"]), probes)
        except (SSHError, ValueError, RuntimeError) as e:
            log.info("trident: the stall look of %s did not answer: %s", name, str(e)[:120])
        except Exception:
            log.exception("trident: the stall look of %s crashed", name)
        finally:
            with _LOCK:
                _STALLING.discard(name)

    threading.Thread(target=work, name=f"trident-stall-{name}", daemon=True).start()


def _shadowed_note(v: dict) -> str:
    sb = v.get("sb") or {}

    if (sb.get("use") or None):
        return "a handover of the standby stands: the Trident waits until the users' ports go back to the tunnel"

    return ""


def _told(name: str, items: list[dict | None], prev_usable, usable_now, weights) -> None:
    """One sentence in the events when a strand fell or came back."""
    if prev_usable is None:
        return

    try:
        with session() as db:
            for idx, (was, now_) in enumerate(zip(prev_usable, usable_now)):
                it = items[idx] if idx < len(items) else None

                if it is None or was == now_:
                    continue

                if was and not now_:
                    emit(db, "warn", "tunnels", f"Trident of {name}: {it['kind']} ({it['name']}) fell - its share went to the other strands.", name)
                elif now_ and not was:
                    emit(db, "ok", "tunnels", f"Trident of {name}: {it['kind']} ({it['name']}) is back - it is let in by steps ({round(100 * weights[idx])} % now).", name)
    except Exception:
        log.exception("trident: event")


def _remove_async(name: str, why: str) -> None:
    with _LOCK:
        if name in _REMOVING:
            return

        _REMOVING.add(name)

    def work():
        try:
            log.info("trident: the strand of %s is removed (%s)", name, why)
            remove_strand(name)
        except (ValueError, RuntimeError, SSHError) as e:
            log.warning("trident: the strand of %s could not be removed yet: %s", name, str(e)[:120])
        except Exception:
            log.exception("trident: removing the strand of %s crashed", name)
        finally:
            with _LOCK:
                _REMOVING.discard(name)

    threading.Thread(target=work, name=f"trident-remove-{name}", daemon=True).start()


def _mend_strand(name: str, p: dict, s2: dict | None, now: int) -> None:
    """The extra strand is not up: its units are restarted after UNHEALTHY_AFTER, it is built again after REBUILD_AFTER - quietly, only while the tunnel is up and nothing repairs it (as the standby)."""
    if s2 is None or name in _REMOVING:
        return

    if s2["stale"] and p["state"] == "up":
        _remove_async(name, s2["stale"])
        return

    if s2["state"] in ("up", "degraded"):
        return

    healthy = p["state"] == "up" and name not in autopilot.repairing_names() and not autopilot.storm_now()
    sick = now - int(s2["state_since"] or now)

    if not healthy:
        return

    if sick >= REBUILD_AFTER:
        _remove_async(name, f"it has not been up for {sick} s: it is built again")
    elif sick >= UNHEALTHY_AFTER and time.time() - _RESTARTED.get(s2["id"], 0) >= RESTART_EVERY:
        _RESTARTED[s2["id"]] = time.time()
        threading.Thread(target=_restart_strand, args=({"id": s2["id"], "name": s2["name"]},), name=f"trident-restart-{s2['name']}", daemon=True).start()


# ------------------------------------------------------------------ the owner's switch, the way out
def switch(tunnel_id: int, on: bool, manual: bool = True) -> dict:
    """Mark a tunnel for a Trident (its standby and its extra strand are built, the plan is put when they are up) or take the mark away (the trident is parked: every new connection goes to the tunnel)."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only: nothing is built or changed")

    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None:
            raise ValueError("tunnel not found")

        if is_temp(t.name) or (t.record or {}).get("standby_of") or (t.record or {}).get("strand_of"):
            raise ValueError("a temporary or a hidden tunnel has no Trident")

        name, ports = t.name, t.forwarded_ports or []

    if on:
        if not ports:
            raise ValueError("this tunnel forwards no port, so there is nothing to share")

        v = standby._view(name)
        sb = v["s"]

        if sb is not None and sb["use"]:
            raise ValueError("the users' ports are on the standby now (a handover): turn the Trident on after they went back")

        st_lane = lanes.status(name)

        if st_lane and st_lane.get("state") in ("sharing", "paused"):
            try:
                lanes.stop(name, "the Trident takes over")
            except (ValueError, RuntimeError, SSHError) as e:
                raise ValueError(f"the lane of this tunnel could not be stopped first: {str(e)[:100]}")

        with _LOCK:
            d = _doc()
            cur = dict(d.get("tunnels") or {})
            cur[name] = {"on": True, "since": int(time.time()), "manual": bool(manual)}
            st.put("trident", {"tunnels": cur})

        if name not in standby._marks():
            standby._mark(name, True)

        _NOTE[name] = "the Trident starts when the standby and the extra strand are up"
        wake()
        standby.wake()
    else:
        with _LOCK:
            cur = dict(_doc().get("tunnels") or {})
            cur.pop(name, None)
            st.put("trident", {"tunnels": cur})

        threading.Thread(target=_safe_release, args=(name,), name=f"trident-off-{name}", daemon=True).start()

    return status(name)


def release(name: str, hard: bool = False) -> None:
    """The trident ends: the chain is emptied (PARK=1: every new connection goes to the tunnel, the jumps stay so the open connections keep their translation); later the job takes the parked rules off when no
    connection is left on the shifted ports (PARK=2). `hard`: everything at once (the tunnel is removed)."""
    a = _applied(name)

    if not a.get("at"):
        tunnels.HANDED.discard(name)
        return

    with session() as db:
        t = db.scalars(select(Tunnel).where(Tunnel.name == name)).first()
        node = _node(t.iran.host, t.iran.ssh_user, t.iran.ssh_port) if t is not None else None

    if node is None:
        with session() as db:
            srv = db.get(Server, int(a.get("iran_id") or 0))
            node = _node(srv.host, srv.ssh_user, srv.ssh_port) if srv is not None else None

    if node is not None:
        _off(node, name, 0 if hard else 1)

    tunnels.HANDED.discard(name)

    if hard:
        _set_applied(name, None)
    else:
        _set_applied(name, {**a, "state": "parked", "parked_at": int(time.time()), "plan": "", "w": None, "parked": True, "off": True})


def _safe_release(name: str) -> None:
    try:
        release(name)
        remove_strand(name)
        remove_relay(name)
        _NOTE.pop(name, None)
    except (ValueError, RuntimeError, SSHError) as e:
        log.warning("trident: %s could not be switched off yet: %s", name, str(e)[:160])
    except Exception:
        log.exception("trident: switching %s off crashed", name)


def forget(name: str) -> None:
    """The owner removed the tunnel (or its row has been gone for hours): the mark, the extra strand and the rules go (in the background)."""
    with _LOCK:
        cur = dict(_doc().get("tunnels") or {})
        was = name in cur
        cur.pop(name, None)

        if was:
            st.put("trident", {"tunnels": cur})

    if was or _applied(name) or strand_exists(name):
        threading.Thread(target=_forget_work, args=(name,), name=f"trident-forget-{name}", daemon=True).start()


def strand_exists(name: str) -> bool:
    with session() as db:
        return strand_row(db, name) is not None or relay_row(db, name) is not None


def _forget_work(name: str) -> None:
    try:
        for key in (name, name + "#relay"):
            if key in _BUILDS:
                builder.CANCEL.add(_BUILDS[key]["aid"])

        try:
            release(name, hard=True)
        except (ValueError, RuntimeError, SSHError) as e:
            log.warning("trident: the rules of %s could not be taken off now: %s", name, str(e)[:120])

        remove_strand(name)
        remove_relay(name)
        _set_failed(name, None)
        _set_failed(name + "#relay", None)
        _NOTE.pop(name, None)
    except Exception:
        log.exception("trident: forgetting %s crashed", name)


def renamed(old: str, new: str) -> None:
    """A tunnel was renamed: its mark, record and failures follow the new name; the rules on the Iran server carry the OLD name, so they are parked and taken off by the job, and the new name starts its own chain."""
    with _LOCK:
        d = _doc()
        changes = {}

        for key in ("tunnels", "applied", "failed"):
            cur = dict(d.get(key) or {})

            if old in cur:
                cur[new] = cur.pop(old)
                changes[key] = cur

        if changes:
            st.put("trident", changes)

    for suffix in ("", "#relay"):
        if old + suffix in _BUILDS:
            _BUILDS[new + suffix] = _BUILDS.pop(old + suffix)

    with _LOCK:
        cur = dict(_doc().get("failed") or {})

        if old + "#relay" in cur:
            cur[new + "#relay"] = cur.pop(old + "#relay")
            st.put("trident", {"failed": cur})

    a = (changes.get("applied") or {}).get(new)

    if a and a.get("at"):
        sid = int(a.get("iran_id") or 0)
        _RETIRED[old] = (sid,)
        _set_applied(new, {**a, "at": 0, "w": None, "plan": "", "state": "waiting"})

        def park_old():
            with session() as db:
                srv = db.get(Server, sid)
                node = _node(srv.host, srv.ssh_user, srv.ssh_port) if srv is not None and srv.enabled and srv.online is not False else None

            if node is not None:
                try:
                    _off(node, old, 1)               # (at once: the new name puts its own chain, and the old chain must not share the share again)
                except (SSHError, ValueError, RuntimeError) as e:
                    log.warning("trident: the old rules of %s could not be parked yet: %s", old, str(e)[:120])

        threading.Thread(target=park_old, name=f"trident-retire-{old}", daemon=True).start()

    # (tunnels.HANDED follows the new name in standby.renamed, which calls this)
    relay_node = None

    with session() as db:
        for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(False))):
            if (t.record or {}).get("strand_of") == old:
                t.record = {**(t.record or {}), "strand_of": new}

                if (t.record or {}).get("relay") and t.foreign is not None and t.foreign.online is not False:
                    relay_node = _node(t.foreign.host, t.foreign.ssh_user, t.foreign.ssh_port)

    if relay_node is not None:                 # the relay unit on the second foreign server carries the OLD name: it goes, and the job puts it again under the new one
        _merge_applied(new, {"relay_at": 0, "relay_ok": False})

        def off_old():
            try:
                run_action(relay_node, "relay_off", {"NAME": old}, timeout=40)
            except (SSHError, ValueError) as e:
                log.warning("trident: the old relay unit of %s could not be taken off: %s", old, str(e)[:120])

        threading.Thread(target=off_old, name=f"trident-relay-retire-{old}", daemon=True).start()


# ------------------------------------------------------------------ what the tunnel window shows
def _state_of(name: str, marked: bool, v: dict | None, now: int) -> tuple[str, str]:
    a = _applied(name)

    if not marked:
        if a.get("parked") and a.get("at"):
            return "winding_down", "switched off: all new connections go to the tunnel, the rest is taken off when the open ones end"

        return "off", ""

    if name in _BUILDS:
        return "building", f"the extra strand ({_BUILDS[name]['kind']}) is being built"

    if name + "#relay" in _BUILDS:
        return "active" if a.get("state") == "active" else "building", f"a relay strand ({_BUILDS[name + '#relay']['kind']}) through another foreign server is being built: the foreign server's address looks filtered"

    if a.get("state") == "active":
        return "active", ""

    if a.get("state") == "idle":
        return "idle", _NOTE.get(name) or "no strand is usable: everything goes to the tunnel"

    f = _failed(name)

    if f.get("n") and now < int(f.get("at") or 0) + standby.retry_wait(int(f["n"])):
        return "failed", f"the last strand build failed ({f.get('why', '')}); the next try is in {int(f['at']) + standby.retry_wait(int(f['n'])) - now} s"

    return "waiting", _NOTE.get(name) or "the Trident starts when the standby and the extra strand are up"


def status(name: str) -> dict:
    """What the tunnel window shows: on, state (off · waiting · building · active · idle · failed · winding_down), why, and one row per strand {role, kind, name, state, weight, step, capacity, delay, loss, stalls}."""
    now = int(time.time())
    marked = name in marks()
    a = _applied(name)
    state, why = _state_of(name, marked, None, now)
    strands = []
    v: dict = {}

    if marked or a.get("at"):
        try:
            v = _read(name)
            items = _items(name, v, a, now) if v["p"] is not None else []
        except Exception:
            log.exception("trident: the strands of %s could not be read", name)
            items = []

        w = list(a.get("w") or [])

        for it in items:
            if it is None:
                continue

            strands.append({"idx": it["idx"], "role": ROLES[it["idx"]], "kind": it["kind"], "name": it["name"], "state": it["state"], "usable": it["usable"],
                            "weight": round(100 * float(w[it["idx"]])) if it["idx"] < len(w) else None, "step": it["stage"], "capacity": it["cap"], "delay": it["rtt"], "loss": it["loss"], "weather": it.get("wx_word", ""),
                            "mtu": it["mtu"], "enc": traits(it["kind"])["enc"], "overhead": round(100 * float(it.get("overhead") or 0.0)),          # overhead: percent more bytes on the Iran server's line than the users' data (`wire_overhead`)
                            "stalls": it.get("stall_pct"), "stall_p95": it.get("stall_p95")})          # stalls: percent of the panel's own small requests to the strand that took over 1.5 s in its last looks (None before the first look)

        if state == "active" and not why and v.get("p"):
            why = weather.words(v["p"]["iran_id"], v["p"]["foreign_id"], now)          # (the only place the weather shows: a few words under the bar, e.g. "udp blocked on this route for 2 h")

    return {"on": marked, "state": state, "why": why, "since": int((marks().get(name) or {}).get("since") or 0), "strands": strands, "applied_at": int(a.get("at") or 0), "lean": lean_on()}


def summaries(names: list[str]) -> dict[str, dict]:
    """{tunnel name: what the list and the window show of its Trident}: on, state, why - and, for a tunnel that has a Trident, the share of each strand (`weights`) and the strands themselves (`strands`)."""
    marks_ = marks()
    out = {}

    for n in names:
        state, why = _state_of(n, n in marks_, None, int(time.time()))
        out[n] = {"on": n in marks_, "state": state, "why": why}

        if n in marks_:
            a = _applied(n)

            if a.get("w"):
                out[n]["weights"] = [round(100 * float(x)) for x in a["w"]]

            full = status(n)
            out[n]["strands"] = full["strands"]
            out[n]["why"] = out[n]["why"] or full["why"]

    return out


def rebalance(name: str) -> dict:
    """Work the weights out again now and put them (the owner's button): ignores the wait between small drifts."""
    if name not in marks():
        raise ValueError("this tunnel has no Trident")

    _FORCE.add(name)                # (the next turn of the job puts the plan whatever the weights did)
    wake()
    return status(name)


def wake() -> None:
    try:
        jobs.trigger("trident")
    except KeyError:
        pass                      # not registered (tests)


# ------------------------------------------------------------------ the job
def _init_once() -> None:
    """After a start of the panel: the tunnels whose ports are shared by a trident are known again (they are judged by what they carry)."""
    if _STATE["init"]:
        return

    for n, a in ((_doc().get("applied") or {}).items()):
        if a.get("state") == "active" and n in marks():
            tunnels.HANDED.add(n)

    _STATE["init"] = True


def _safe_step(name: str) -> None:
    try:
        _step(name)
    except (SSHError, ValueError, RuntimeError) as e:
        _note(name, f"the Trident stopped: {str(e)[:120]}")
        log.warning("trident: %s: %s", name, str(e)[:160])
    except Exception:
        log.exception("trident: %s crashed", name)


def reconcile() -> None:
    """Every two minutes: what stands on the Iran servers against what the panel believes. A trident nobody asked for is parked; one whose rules are gone (a flushed firewall, a reboot) is put again at the next turn."""
    d = _doc()
    ids = [int(x) for x in d.get("touched") or []]

    if not ids:
        return

    with session() as db:
        servers ={s.id: _node(s.host, s.ssh_user, s.ssh_port) for s in db.scalars(select(Server).where(Server.id.in_(ids), Server.enabled.is_(True), Server.online.is_(True)))}

    mk = marks()
    ap = dict(d.get("applied") or {})

    for sid, node in servers.items():
        try:
            have = parse_list(run_script(node, "trident_list", timeout=20))
        except (SSHError, ValueError) as e:
            log.info("trident: the rules of a server could not be read: %s", str(e)[:100])
            continue

        for n, h in have.items():
            if n not in mk and h["rules"]:
                log.warning("trident: rules of %s stand on a server and nobody asked for them: parked", n)

                try:
                    _off(node, n, 1)
                except (SSHError, ValueError, RuntimeError) as e:
                    log.warning("trident: could not park them: %s", str(e)[:120])

        for n, a in ap.items():
            if n in mk and int(a.get("iran_id") or 0) == sid and a.get("plan") and not same_plan((have.get(n) or {}).get("rules", []), a["plan"]):
                log.warning("trident: the rules of %s are not what the panel put: they are put again", n)
                _FORCE.add(n)
                wake()


def _clean_parked() -> None:
    """The parked rules of a trident that was switched off (or renamed) go when no connection is left on the shifted ports (PARK=2)."""
    d = _doc()
    mk = marks()

    for n, a in list((d.get("applied") or {}).items()):
        if n in mk or not a.get("parked") or not a.get("off"):
            continue

        with session() as db:
            srv = db.get(Server, int(a.get("iran_id") or 0))
            node = _node(srv.host, srv.ssh_user, srv.ssh_port) if srv is not None and srv.enabled and srv.online is not False else None

        if node is None:
            continue

        try:
            left = _off(node, n, 2)
        except (SSHError, ValueError, RuntimeError) as e:
            log.info("trident: parked rules of %s: %s", n, str(e)[:100])
            continue

        if left[1] == 0:
            _set_applied(n, None)

    for old, (sid,) in list(_RETIRED.items()):
        with session() as db:
            srv = db.get(Server, sid)
            node = _node(srv.host, srv.ssh_user, srv.ssh_port) if srv is not None and srv.enabled and srv.online is not False else None

        if node is None:
            continue

        try:
            _off(node, old, 1)
            left = _off(node, old, 2)
        except (SSHError, ValueError, RuntimeError):
            continue

        if left[1] == 0:
            _RETIRED.pop(old, None)


def run() -> None:
    """The job (every 5 s): the marked tunnels, one turn each - the builds that ended, the look at the extra strand, the weights, the plan; every two minutes the rules on the servers are compared with the record."""
    if jobs.stopping():
        return

    _init_once()
    _collect()
    names = sorted(marks())

    if names:
        with ThreadPoolExecutor(min(4, len(names))) as ex:
            list(ex.map(_safe_step, names))

    if time.time() - _STATE["reconciled"] >= RECONCILE_EVERY:
        _STATE["reconciled"] = time.time()

        try:
            reconcile()
        except Exception:
            log.exception("trident: reconcile")

    if time.time() - _STATE["cleaned"] >= PARK_CLEAN_EVERY:
        _STATE["cleaned"] = time.time()

        try:
            _clean_parked()
        except Exception:
            log.exception("trident: cleaning the parked rules")
