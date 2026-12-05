"""The reach scout (1.69.331): the way out of a foreign server that is filtered in Iran is known BEFORE its Iran server fails.
(The owner, 2026-12-05, Persian: "for the server that is filtered the Doctor must test on the other Iran servers which methods it can use, so that a tunnel can be built". That day the Iran server of the tunnel to
that foreign server lost its own network; the Doctor found no other Iran server for the tunnel, because every one of them got no ping answer from the foreign server - and nobody had ever asked them anything else.)

  who is looked at      a foreign server that is on, that the daily filter check calls `filtered` or `blocked` in Iran, and that carries a live tunnel (`wanted`).
  the look              once a day per foreign server: `detect.auto_iran` from every Iran server of the tunnel's folder - four pings and, where no ping comes back, ten TCP handshakes on the foreign server's SSH port;
                        (1.69.334) the Iran servers that get neither are pinged by the foreign server itself - where it reaches one, a type the foreign server dials still works (read-only, a few seconds). The OTHER Iran servers that reach it (`reaching`, at most MAX_PAIRS) are told in one event - or that there is none, which means a new foreign server is the only
                        way out. The event comes again only when the answer changes.
  the survey            every pair (one of those Iran servers, the foreign server) the scout did not survey in the last week is surveyed by the night survey's own engine (`knowledge.survey_start`: a temporary tunnel of
                        every type the repair reaches for, a few pings through each, no speed test; nothing stays): one pair a turn, only when no survey, repair or failover runs, only on quiet servers (the night
                        survey's own bar: `knowledge.not_now`), by night as a night survey and by day as a first survey. What it finds is kept in the Doctor's memory of the pair, where a move reads it
                        (`failover._fast_kind` / `_best_kind`), and its end is told by the survey's own event.

Nothing here moves or changes a tunnel. `wanted`, `reaching`, `next_step` and `queue_of` are pure and tested. Settings key `reachscout`: on, seen (foreign server id -> at, reach, queue, done, v, rev: the Iran servers only the foreign server reaches)."""
from __future__ import annotations

import time

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server, Tunnel, is_temp
from . import settings as st
from .events import emit

log = get_logger("reachscout")
EVERY = 600
LOOK_EVERY = 86400          # one look per foreign server a day
LOOK_RETRY = 3600           # a look that could not be made is tried again after this long
PAIR_FRESH = 7 * 86400      # a pair the scout surveyed less than this ago is not queued again
MAX_PAIRS = 3               # the other Iran servers surveyed for one foreign server, at most
LEVELS = ("filtered", "blocked")
STATE_V = 2                 # (1.69.334) a look kept by an older version asked one direction only: it is made again at once


# ------------------------------------------------------------------ pure helpers (tested)
def wanted(servers: list[dict], tunnels: list[dict]) -> dict[int, dict]:
    """Pure: the foreign servers worth a look - on, called filtered or blocked in Iran by the daily filter check, and carrying a live tunnel:
    {foreign id: {"name", "iran": {the Iran servers that carry a tunnel to it}, "tunnels": [their names]}}."""
    out: dict[int, dict] = {}
    foreign = {s["id"]: s for s in servers if s.get("role") == "foreign" and s.get("on") and s.get("level") in LEVELS}

    for t in tunnels:
        f = foreign.get(t["foreign_id"])

        if f is None:
            continue

        w = out.setdefault(f["id"], {"name": f["name"], "iran": set(), "tunnels": []})
        w["iran"].add(t["iran_id"])
        w["tunnels"].append(t["name"])

    return out


def reaching(rows: list[dict], carrying: set[int], limit: int = MAX_PAIRS) -> list[dict]:
    """Pure: the OTHER Iran servers that reach the foreign server (the rows of `detect.auto_iran`, in its order: the best first), at most `limit`."""
    return [r for r in rows if r.get("score", 0) > 0 and r["id"] not in carrying][:limit]


def next_step(want: dict, seen: dict, now: int) -> tuple[str, int]:
    """Pure: what this turn does - ("look", foreign id): the foreign server whose last look is the oldest, when it is LOOK_EVERY old (never looked at = first); ("survey", foreign id): a foreign server with a pair
    still waiting for its survey; ("", 0): nothing."""
    looks = sorted((int(e.get("at") or 0) if e.get("v") == STATE_V else 0, f) for f in want for e in [seen.get(str(f)) or {}])
    due = [f for at, f in looks if now - at >= LOOK_EVERY]

    if due:
        return "look", due[0]

    for f in sorted(want):
        if (seen.get(str(f)) or {}).get("queue"):
            return "survey", f

    return "", 0


def queue_of(reach: list[dict], done: dict, now: int) -> list[int]:
    """Pure: the Iran servers of a look whose pair waits for a survey - the ones the scout did not survey in the last PAIR_FRESH (`done`: Iran server id -> when its survey was started)."""
    return [r["id"] for r in reach if now - int(done.get(str(r["id"])) or 0) >= PAIR_FRESH]


# ------------------------------------------------------------------ the job
def _look(fid: int, w: dict, seen: dict, now: int) -> None:
    from . import detect, folders

    old = seen.get(str(fid)) or {}
    done = {k: v for k, v in (old.get("done") or {}).items() if now - int(v or 0) < PAIR_FRESH}

    try:
        rows = folders.in_pool(detect.auto_iran(fid, ""), min(w["iran"]))          # (the Iran servers of the tunnel's own Servers folder, as every move)
    except (ValueError, RuntimeError) as e:
        log.info("reach scout: %s could not be looked at: %s", w["name"], str(e)[:120])
        seen[str(fid)] = {**old, "at": now - LOOK_EVERY + LOOK_RETRY, "v": STATE_V}
        return

    reach = reaching(rows, w["iran"])
    names = [r["name"] for r in reach]
    seen[str(fid)] = {"at": now, "reach": names, "queue": queue_of(reach, done, now), "done": done, "v": STATE_V, "rev": [r["id"] for r in reach if r.get("reverse_only")]}

    if "reach" in old and old.get("reach") == names:
        return                                         # (the same answer as at the last look: not told again)

    with session() as db:
        if reach:
            emit(db, "info", "tunnels", f"Reach scout: {w['name']} is filtered in Iran, and besides the server that carries its tunnel these Iran servers reach it: "
                 + "; ".join(f"{r['name']} ({r.get('reason', '')})" for r in reach) + ". The tunnel types between them are tested on quiet servers, one pair at a time, so that a move knows what to build.", w["name"])
        else:
            emit(db, "warn", "tunnels", f"Reach scout: {w['name']} is filtered in Iran, no other Iran server reaches it (no ping answer, no TCP handshake on its SSH port) and it reaches none of them either. Its tunnel(s) "
                 f"({', '.join(w['tunnels'])}) have nowhere to move when their Iran server fails: a new foreign server is the way out.", w["name"])


def _survey(fid: int, w: dict, seen: dict, now: int) -> None:
    from . import knowledge, license, testbudget

    if not testbudget.allow("routine", now):
        return

    kd = st.get("knowledge")
    window = knowledge.in_window(now, int(st.get("report").get("tz_offset_minutes", 210)), int(kd["from_hour"]), int(kd["to_hour"]))
    allowed = [k for k in knowledge.READY if license.tunnel_kind_allowed(k)]
    doc = knowledge._doc()
    e = seen[str(fid)]

    for iid in list(e.get("queue") or []):
        pair = doc["pairs"].get(knowledge.pair_key(iid, fid)) or {}
        kinds = knowledge.plan_kinds(pair, allowed, now, frozenset(), knowledge.no_tools_on(doc, iid, fid, now))[0]

        if iid in (e.get("rev") or []):          # (1.69.334: only the foreign server reaches this Iran server - a type the Iran server dials would only fail, a minute each)
            kinds = [k for k in kinds if knowledge.dial_side(k) != "iran"]

        if not kinds or iid in w["iran"]:              # (nothing is due for this pair any more, or it carries a tunnel now: the night survey has it)
            e["queue"] = [x for x in e["queue"] if x != iid]
            continue

        why = knowledge.not_now(iid, fid, now, knowledge.QUIET_MBPS if window else knowledge.COLD_QUIET_MBPS)

        if why:
            log.info("reach scout: the survey of %s:%s waits: %s", iid, fid, why)
            continue

        try:
            knowledge.survey_start(iid, fid, "survey" if window else "survey-cold", kinds)
        except RuntimeError as x:                      # (another tunnel test runs: the next turn)
            log.info("reach scout: the survey of %s:%s not started: %s", iid, fid, str(x)[:120])
            return
        except ValueError as x:                        # (the pair is not fit for it - a server went off: the next pair)
            log.info("reach scout: the survey of %s:%s not started: %s", iid, fid, str(x)[:120])
            continue

        e["queue"] = [x for x in e["queue"] if x != iid]
        e["done"] = {**(e.get("done") or {}), str(iid): now}
        return


def run() -> None:
    """Job (every ten minutes): one look or the start of one survey a turn, and nothing while the panel is read-only, the surveys are switched off, or a repair, a failover or another survey needs the servers."""
    if jobs.stopping() or get_settings().read_only:
        return

    from . import autopilot, knowledge

    d = st.get("reachscout")

    if not d.get("on", True) or not st.get("knowledge").get("on"):
        return

    if autopilot.repairing_names() or autopilot.quiet_now() or knowledge._running():
        return

    now = int(time.time())

    with session() as db:
        servers = [{"id": s.id, "name": s.name, "role": s.role, "on": bool(s.enabled and s.online is not False), "level": ((s.extra or {}).get("iran_filter") or {}).get("level")} for s in db.scalars(select(Server))]
        tunnels = [{"name": t.name, "iran_id": t.iran_server_id, "foreign_id": t.foreign_server_id} for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))) if not is_temp(t.name)]

    want = wanted(servers, tunnels)
    before = d.get("seen") or {}
    seen = {k: dict(v) for k, v in before.items() if k.isdigit() and int(k) in want}          # (a server that is gone, clean again or carries nothing is forgotten)
    what, fid = next_step(want, seen, now)

    if what == "look":
        _look(fid, want[fid], seen, now)
    elif what == "survey":
        _survey(fid, want[fid], seen, now)

    if seen != before:
        st.put("reachscout", {"seen": seen})
