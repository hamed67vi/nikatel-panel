"""What a route does to a NEW TCP connection that crosses it, measured between two of our own servers.

The owner, 2027-01-01: the Doctor must know which restrictions exist now, from our own data before anybody's report. Measured that morning between our servers (controls abroad to
abroad and Iran to Iran passed everything): from some Iran servers a connection whose first bytes look random stopped at the first packet while one that opened like web or TLS went on;
from others EVERY new connection stopped after three exchanges, whatever it opened with. A tunnel type that is one TCP stream across the border cannot live on such a route.

Three connections of each of three openings, ten exchanges each. It only changes the ORDER in which types are tried: every type is still built and checked for data."""

from __future__ import annotations

import random
import re

from ..ssh import Node, SSHError, run_script
from . import linkmodels

FRESH = 6 * 3600            # seconds a measurement of a pair is used for the order of the types
RANDOM_CUT, FREEZE, OPEN = "random_cut", "freeze", "open"
OPENS_RANDOM = ("bp:tcp", "bp:tcpmux", "bp:stealth")                  # one TCP stream whose first bytes are no known protocol
STREAMS = OPENS_RANDOM + ("bp:ws", "bp:wsmux", "bp:wss", "bp:wssmux")          # every type that is a TCP connection across the border (with chisel, xhttp and the carried links)
TEXT = {RANDOM_CUT: "a new TCP connection that starts with unknown bytes is cut after the first packet (one that opens like web or TLS goes on)",
        FREEZE: "every new direct TCP connection stops after a few packets, whatever it opens with",
        OPEN: "new TCP connections keep going"}


def verdict(out: str) -> str:
    """Pure: the answer of `first_connect` ("RES web=10,10,10 tls=... random=...") -> random_cut / freeze / open, "" when it says neither (a port that never connected, an odd mix)."""
    got = {k: [int(x) for x in v.split(",") if x.isdigit()] for k, v in re.findall(r"\b(web|tls|random)=([0-9x,]+)", out or "")}

    if set(got) != {"web", "tls", "random"} or not all(got.values()):
        return ""

    known, unknown = max(got["web"] + got["tls"]), max(got["random"])

    if known >= 8 and unknown <= 1:
        return RANDOM_CUT

    if known <= 6 and unknown <= 6:
        return FREEZE

    return OPEN if known >= 8 and unknown >= 8 else ""


def measure(near: Node, far: Node, far_host: str, run=None) -> str:
    """A listener that stops by itself on the far server, the connections from the near one. "" when it could not be measured."""
    run = run or run_script
    port = str(random.randint(21000, 39000))

    try:
        if "LISTENING" not in run(far, "first_listen", {"PORT": port}, timeout=25):
            return ""

        return verdict(run(near, "first_connect", {"HOST": far_host, "PORT": port}, timeout=45))
    except (SSHError, ValueError):
        return ""


def _stream(kind: str) -> bool:
    return kind in STREAMS or kind.startswith(("chisel", "xr:")) or linkmodels.is_carrier(linkmodels.split_kind(kind)[0])


def reorder(kinds: list[str], found: str) -> tuple[list[str], str]:
    """Pure: (the kinds with those the route would stop put last - none is dropped, the line for the story or "")."""
    stops = _stream if found == FREEZE else (lambda k: k in OPENS_RANDOM) if found == RANDOM_CUT else None
    back = [k for k in kinds if stops(k)] if stops else []

    if not back:
        return kinds, ""

    return [k for k in kinds if k not in back] + back, f"On this route {TEXT[found]}: {', '.join(back)} are tried last."


def fresh(pair: dict | None, now: int) -> str:
    """Pure: the verdict kept for a pair, "" when there is none or it is old."""
    e = (pair or {}).get("first") or {}
    return str(e.get("v") or "") if now - int(e.get("at") or 0) <= FRESH else ""
