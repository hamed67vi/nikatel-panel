"""DNS is encrypted on every exit server by the Doctor itself, and the Doctor knows what to do when it hits a problem (the next version).

The owner, 2026-12-07, after the DNS / IPv6 leak list: "encrypt DNS - but the Doctor must know what to do when it hits a problem, it must be able to do everything itself". What leaked: the exit's Xray asks the
plain resolvers 1.1.1.1 and 8.8.8.8 first (its DoH servers come after them), so the names a customer opens went out in the clear from the exit, readable by the hosting provider on the way.

What is put on a server (the reviewed action `dnsenc`, three modes, one recipe, proved by hand on DE2 (Ubuntu) and SG (Debian) before this version):
  - unbound, listening on 127.0.0.1:53 only, forwarding every question over TLS (port 853) to 1.1.1.1 / 1.0.0.1 / 8.8.8.8 / 8.8.4.4 - the ones that answer from that server;
  - an iptables redirect in the nat OUTPUT chain NK_DNSENC that sends the plain questions to those four addresses to unbound instead (unbound's own are exempt). Nothing is restarted - not Xray, not a tunnel - so no
    customer is cut, the owner's rule "a user must never feel a cut";
  - a small guard service (nikatel-dnsenc-guard) that keeps the redirect ON only while unbound is healthy: two bad looks in a row (4 s) or three bad tries of the encrypted upstream (30 s) take the redirect OFF
    and DNS is plain again, exactly as before - fail-open, never a server without DNS; it puts the redirect back after 20 s of good looks; three openings in an hour make it stay open and say "blocked".
After the change the action checks the redirect from the server (the canary name is answered by unbound through the redirect, a real name resolves, the listening sockets and xray processes are as many as before,
https still works) and takes everything out again by itself when a check fails.

The job `dnsenc` (every 15 minutes) reads the facts line `dnsenc` (on / open / down / blocked / none) of the foreign servers that are exits (carry a node, or were added in the last three days), not in the setting
`dnsenc.skip`:
  none     -> apply (ONE server per run; a run stops at the first one that did not take it, and no other server is started for six hours after a failure or a put-back);
  open     -> the guard turned the redirect off and it stayed off ten minutes (the second look): HEAL - restart unbound and the guard, test the whole way;
  down / blocked -> heal at once;
  on       -> nothing, except when the recipe has a newer revision than the one on the server: the same action again (it says "same" when nothing differs).
Escalation: a heal that failed twice in a row, or a third heal inside a day, means the problem is not a hiccup: the action `dnsenc remove` takes everything out (plain DNS as before), a warning says so, and the
server is left alone for a week. A server whose port 853 is closed (AZ at the time of writing) is marked `blocked` and asked again after a week. Results are kept in the server's `extra.dnsenc`, told in the events
and shown by GET /api/dnsenc.

Only in the Doctor's modes fix and move (not off), never while the panel is read-only, never on an Iran server. Undo by hand: the comment in /etc/unbound/unbound.conf.d/nikatel-dnsenc.conf on the server."""
from __future__ import annotations

import hashlib
import time

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server
from ..ssh import Node, SSHError, render_action, run_action
from . import settings as st
from .events import emit
from .hardening import (
    _broke,
    _last,
    _names,
    _resample,
    _servers,
    _tunnel_states,
    _with_node,
    applies,
)

log = get_logger("dnsenc")

EVERY = 900
READINGS = ("on", "open", "down", "blocked", "none")
RETRY = {"failed": 86400, "unreached": 86400, "skipped": 86400, "reverted": 7 * 86400, "blocked": 7 * 86400, "removed": 7 * 86400}      # how long a server is left alone after each of these
PAUSE_AFTER_FAIL = 6 * 3600       # after a failure or a put-back on one server no OTHER server is started this long
HEAL_AFTER = 600                  # the redirect has been off this long (seen twice, 15 minutes apart): heal
HEALS_PER_DAY = 3                 # the third heal inside a day: the problem is not a hiccup - take it out
SETTLE = 30                       # seconds between the change and the look at the tunnels (the Doctor's rule of 2026-11-29: 15 - 45 s)
MAX_HEAL = 2                      # heals / removals per run
TIMEOUT = {"apply": 300, "heal": 150, "remove": 120}


# ------------------------------------------------------------------ the rule (pure)
def reading(s: dict) -> str | None:
    r = (s.get("facts") or {}).get("dnsenc")
    return r if r in READINGS else None


def note_of(s: dict) -> dict:
    return dict((s.get("extra") or {}).get("dnsenc") or {})


def cooling(n: dict, now: int) -> bool:
    """Pure: did something go wrong here lately, so the server is left alone for the time of that kind of trouble?"""
    wait = RETRY.get(n.get("state"), 0)
    return bool(wait) and now - int(n.get("at") or 0) < wait


def plan(s: dict, has_node: bool, now: int, skip=(), want_rev: str = "") -> str | None:
    """Pure: what is to be done with this server now - 'apply', 'heal', 'remove', 'watch' (note that the redirect is off, look again) or None. `s` = {id, name, role, enabled, online, created_at, facts, extra}."""
    if not applies(s, has_node, now, skip):
        return None

    r = reading(s)

    if r is None:
        return None                                       # (no reading yet - an older sample, or the server did not say)

    n = note_of(s)

    if r == "none":
        return None if cooling(n, now) else "apply"

    if r == "on":
        return "apply" if want_rev and n.get("rev") != want_rev and not cooling(n, now) else None

    heals = [t for t in (n.get("heals") or []) if isinstance(t, int) and now - t < 86400]

    if int(n.get("heal_fails") or 0) >= 2 or len(heals) >= HEALS_PER_DAY:
        return "remove"

    if r == "open":
        since = int(n.get("open_since") or 0)

        if not since:
            return "watch"

        return "heal" if now - since >= HEAL_AFTER else None

    return "heal"                                         # down / blocked


def paused(servers: list[dict], now: int) -> bool:
    """Pure: did a server fail or have to put everything back lately? Then nothing new is started on another one."""
    return any(note_of(s).get("state") in ("failed", "reverted") and now - int(note_of(s).get("at") or 0) < PAUSE_AFTER_FAIL for s in servers)


def rev() -> str:
    """The revision of the recipe: a server that has an older one gets the action again (it answers 'same' when nothing differs)."""
    return hashlib.sha1(render_action("dnsenc", {"MODE": "apply"}).encode()).hexdigest()[:8]


def _word(out: str) -> str:
    p = str(out or "").split()
    return p[1] if len(p) > 1 and p[0] == "DNSENC" else ""


# ------------------------------------------------------------------ one server
def _note(server_id: int, state: str | None = None, why: str = "", **more) -> None:
    """Keep what the Doctor knows about the server in `extra.dnsenc` (only what is given changes; None takes a field out)."""
    with session() as db:
        s = db.get(Server, server_id)

        if s is None:
            return

        d = dict(s.extra or {})
        n = dict(d.get("dnsenc") or {})

        if state is not None:
            n.update(state=state, at=int(time.time()), why=why[:200])

        n.update(more)
        d["dnsenc"] = {k: v for k, v in n.items() if v is not None}
        s.extra = d


def _act(s: dict, mode: str) -> str:
    return _last(run_action(Node(s["host"], s["ssh_user"], s["ssh_port"]), "dnsenc", {"MODE": mode}, timeout=TIMEOUT[mode]))


def _apply(s: dict) -> tuple[str, str]:
    """(state, why): on / blocked / skipped / failed / reverted / unreached."""
    before = _tunnel_states(s["id"])

    try:
        out = _act(s, "apply")
    except (SSHError, ValueError) as e:
        return "unreached", str(e)

    w = _word(out)

    if w == "same":
        return "on", out

    if w == "applied":
        time.sleep(SETTLE)
        online = _resample(s["id"])
        broke = _broke(before, _tunnel_states(s["id"]))

        if online and not broke:
            return "on", out

        try:
            _act(s, "remove")
        except (SSHError, ValueError):
            log.warning("dnsenc: %s could not be asked to take the encrypted DNS out again", s["name"])

        return "reverted", ("the server did not answer" if not online else f"tunnel(s) {broke} were not up") + " after the change; it was taken out again"

    if w in ("blocked", "skipped"):
        return w, out

    return ("reverted" if w == "reverted" else "failed"), out


def _heal(s: dict) -> tuple[str, str]:
    try:
        out = _act(s, "heal")
    except (SSHError, ValueError) as e:
        return "unreached", str(e)

    w = _word(out)

    if w in ("healed", "applied", "same"):
        return "on", out

    return ("skipped" if w == "skipped" else "failed"), out


def _remove(s: dict) -> tuple[str, str]:
    try:
        out = _act(s, "remove")
    except (SSHError, ValueError) as e:
        return "unreached", str(e)

    return ("removed", out) if _word(out) in ("removed", "same") else ("failed", out)


# ------------------------------------------------------------------ the job
def _say(level: str, name: str, text: str) -> None:
    with session() as db:
        emit(db, level, "servers", text, name)


def run() -> None:
    """Job (every 15 minutes): see the module text. Heals and removals first (they bring a protection back or take a trouble away), then ONE apply."""
    if jobs.stopping() or get_settings().read_only:
        return

    from . import actions

    if actions.doctor_mode() == "off":
        return

    conf = st.get("dnsenc")

    if conf.get("enabled") is False:
        return

    skip = conf.get("skip") or []
    now = int(time.time())
    want = rev()
    with_node = _with_node()
    servers = _servers()
    fixes: list[tuple[str, dict]] = []
    starts: list[dict] = []

    for s in servers:
        p = plan(s, s["id"] in with_node, now, skip, want)
        n = note_of(s)

        if p == "watch":
            _note(s["id"], open_since=now)
        elif p in ("heal", "remove"):
            fixes.append((p, s))
        elif p == "apply":
            starts.append(s)
        elif reading(s) == "on" and n.get("open_since"):
            _note(s["id"], open_since=None)

    for p, s in fixes[:MAX_HEAL]:
        if jobs.stopping():
            return

        n = note_of(s)
        heals = [t for t in (n.get("heals") or []) if isinstance(t, int) and now - t < 86400]

        if p == "remove":
            state, why = _remove(s)
            _note(s["id"], state, why, heals=[], heal_fails=0, open_since=None)
            _say("warn", s["name"], f"Foreign server {s['name']}: encrypted DNS kept failing here, so the Doctor took it out again - DNS is plain as before ({why[:140] or state}). It tries again in a week.")
            log.info("dnsenc: %s removed -> %s", s["name"], state)
            continue

        state, why = _heal(s)

        if state == "on":
            _note(s["id"], "on", "", heals=[*heals, now], heal_fails=0, open_since=None, rev=want)
            _say("info", s["name"], f"Foreign server {s['name']}: encrypted DNS had fallen back to plain DNS (its guard opened the redirect); the Doctor healed it and it is on again.")
        elif state == "unreached":
            _note(s["id"], state, why, heals=heals)
        else:
            _note(s["id"], state, why, heals=[*heals, now], heal_fails=int(n.get("heal_fails") or 0) + 1)
            _say("warn", s["name"], f"Foreign server {s['name']}: encrypted DNS is not healthy and the heal did not work ({why[:140] or state}). DNS is plain meanwhile, nothing is cut. The Doctor tries again; after a second failure it takes the encrypted DNS out.")

        log.info("dnsenc: %s heal -> %s", s["name"], state)

    if not starts or paused(_servers(), now) or jobs.stopping():              # (read again: a heal that just failed pauses the start of another server)
        return

    s = starts[0]
    state, why = _apply(s)
    _note(s["id"], state, why, rev=want if state == "on" else None, heals=[], heal_fails=0, open_since=None)

    if state == "on" and why.startswith("DNSENC applied"):
        _say("info", s["name"], f"Foreign server {s['name']}: DNS is encrypted now - unbound sends every question over TLS to Cloudflare and Google, and the plain questions of Xray to 1.1.1.1 / 8.8.8.8 are answered by it. "
             "Nothing was restarted and no customer was cut. If it is ever not healthy the server falls back to plain DNS by itself, and the Doctor heals it.")
    elif state == "blocked":
        _say("info", s["name"], f"Foreign server {s['name']}: DNS stays plain - port 853 (DNS over TLS) is closed from this server. The Doctor asks again in a week.")
    elif state in ("failed", "reverted", "unreached"):
        _say("warn", s["name"], f"Foreign server {s['name']}: DNS could not be encrypted ({why[:160] or state}); it was left as it was. The Doctor tries again in " + ("a week." if state == "reverted" else "a day."))

    log.info("dnsenc: %s apply -> %s", s["name"], state)


# ------------------------------------------------------------------ what the API shows, and the settings
def status() -> dict:
    """GET /api/dnsenc: per foreign server what the facts say and what the Doctor did, with the settings."""
    now = int(time.time())
    conf = st.get("dnsenc")
    skip = conf.get("skip") or []
    with_node = _with_node()
    want = rev()
    rows = []

    for s in _servers():
        n = note_of(s)
        r = reading(s)
        rows.append({
            "id": s["id"], "name": s["name"], "enabled": s["enabled"], "online": s["online"], "node": s["id"] in with_node,
            "looked_after": applies({**s, "online": True}, s["id"] in with_node, now, skip),
            "dns": r or "unknown", "state": n.get("state") or ("on" if r == "on" else "plain" if r == "none" else "unknown"), "why": n.get("why", ""),
            "at": n.get("at"), "heals_today": len([t for t in (n.get("heals") or []) if isinstance(t, int) and now - t < 86400]), "recipe_current": n.get("rev") == want if r == "on" else None,
        })

    return {"servers": rows, **settings_get()}


def settings_get() -> dict:
    conf = st.get("dnsenc")
    return {"enabled": conf.get("enabled") is not False, "skip": [str(x) for x in (conf.get("skip") or [])]}


def settings_put(skip=None, enabled=None) -> None:
    """Only what is given changes: `skip` = server ids or names the Doctor leaves alone, `enabled` = the whole job on or off."""
    changes = {}

    if skip is not None:
        changes["skip"] = _names(skip, "skip")

    if enabled is not None:
        changes["enabled"] = bool(enabled)

    if changes:
        st.put("dnsenc", changes)
