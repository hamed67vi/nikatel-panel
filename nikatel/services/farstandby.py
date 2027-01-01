"""The FAR STANDBY of a tunnel (1.69.375; the owner, 2026-12-23: "the Doctor must always have a standby path from ANOTHER Iran server that takes the place of the tunnel the moment it is cut, until the tunnel
is fine again and its Iran server is stable").

The night before, one Iran server lost half of its packets toward abroad for ten minutes. The warm standby of its tunnel (services/standby.py) sits between the SAME two servers - it is the cure for a
filtered tunnel type, and it was as sick as the tunnel. The repair restarted the tunnel twice and built it again, on the same server; the users waited until the line healed by itself.

  what it is      a real tunnel named `<name>-fs`, from ANOTHER Iran server to the same foreign server, built BEFORE the cut and kept idle, on shifted ports (the users' port P is 50000 + P there). Its row is
                  switched off and hidden as a standby's is (`record.far_of` = the name of the tunnel, `record.far_map` = users' port -> its port): nothing lists, counts, alerts on or repairs it; this job looks
                  at it once a minute. One per tunnel, beside the warm standby - that one stays the first answer to a cut (two seconds, nothing crosses Iran twice).
  the server      the best Iran server for that foreign server (`detect.auto_iran`: the line to the foreign server, free resources) that is on and has its line, holds no tunnel to a twin of the foreign
                  server, has the room - an Iran server of ANOTHER provider first (two servers of one provider often fall together), then the one that holds the fewest far standbys.
  the takeover    when the tunnel has been DOWN for `after` seconds (20), its warm standby does not carry the users, and the far standby is up (looked at again first): the Iran server of the tunnel gets the
                  kernel rules of the detour (services/detour.py, `detour.put_far`) - a connection that arrives on a users' port is sent on, inside Iran, to the far standby's port on the other server. About
                  two seconds, nothing waits for the DNS, the address the customer has stays. It needs the Iran server to answer the panel and the users: a server that is OFF is the DNS failover's work.
                  (1.69.377) The same while the warm standby DOES hold the users but is no cure (`line_sick`, `users_down`): the look at the Iran server's own line says it is disturbed - the warm standby
                  rides that same line -, or a config of the tunnel was tested on the warm standby and is still down, or the warm standby itself is not up. The tunnel need not say "down" for it (the
                  repair may be building it again). The detour's rules stand above the warm standby's redirect, so every new connection goes to the far standby.
  the way back    by the detour's own job: a port goes back when the tunnel has been UP for `hold` seconds (600) on a server that has its line; open connections keep running through the other server until
                  they end. While it stands the tunnel is judged by what IT carries (`tunnels.HANDED`), and the Doctor's repair of the tunnel goes on as always. The server that carries the guests
                  is not called crowded by the Doctor meanwhile (`hosts_now`, read by doctor.saturated_servers): that load is not its own, and moving its own tunnels away for it would be a second cut.
  a dead end      (1.69.448; 2027-01-01: the users of a tunnel stayed on a far standby that carried nothing for twenty minutes, ten of them while their own tunnel was up and healthy again) a far
                  standby is looked at while it carries the users too (every CHECK_FAST). It is no cure (`far_dead`, `users_cut`) when its own look finds it not up or gets no data through it, or when
                  every config of the tunnel that was tested after the takeover is down. Then the users do not wait out the hold: their ports go back at once when the tunnel itself has been up for
                  HOME_AFTER seconds, or - while the tunnel is still cut - when the far standby has been not up for DEAD_AFTER and the standby of the tunnel's own server is up (that one takes them at its
                  next turn). No new takeover onto it for NOCURE_WAIT. And there is no takeover onto a far standby whose last look got no data through it (`doubt`): the warm standby is asked instead
                  (`ready`), and the far one is looked at again every CHECK_DOUBT. A far standby that carries keeps the users for the whole hold, as before.
  the rails       built one at a time, at most one every BUILD_EVERY, only while the tunnel is up, nothing while the panel is read-only, the Doctor is off, in a storm, on a busy server; a failed build waits
                  2, 4, 8 ... 60 minutes and the type is left out for a while; a far standby that stays sick for SICK_AFTER is built again; one that no longer fits (the tunnel moved, its ports changed) is
                  removed and built anew - never while it carries users, except when that has lasted STALE_HOLD.

Limits: the bytes of a takeover cross Iran twice (both servers carry them); a foreign server that is off has no far standby to speak of; the twenty seconds are counted from the moment the CHECK calls the
tunnel down. The pure helpers (`far_name`, `provider`, `pick_server`, `far_ports`, `stale`, `line_sick`, `users_down`, `far_dead`, `users_cut`, `decide`) carry the decisions and are tested."""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import ActionLog, Server, Tunnel, is_protected, is_standby, is_temp
from ..ssh import SSHError
from . import settings as st
from .events import emit

log = get_logger("farstandby")

EVERY = 5                     # the job (1.69.395: five seconds, it was fifteen - a takeover waits for a turn of the job)
SUFFIX = "-fs"
SHIFTS = (50000, 45000, 35000)        # the users' port P is the first of these + P that is free on the other Iran server (the warm standby uses 20000, the strands of a Trident 30000 and 40000)
AFTER = 5                     # seconds a tunnel is DOWN before its users are carried on to the far standby (setting `after`; 1.69.395: five, it was twenty - the far standby comes FIRST now, the warm one waits for it)
HARD = ("no data comes back", "is not listening on the Iran server")          # (1.69.395) a tunnel that is DEGRADED for one of these carries nothing: its users go over without waiting for the checks that call it "down"
HOLD = 600                    # the tunnel must have been UP this long before its users go back (setting `hold`; the owner: "until its Iran server is stable")
BUILD_EVERY = 300             # one far standby is built at most this often
YOUNG = 900                   # a tunnel younger than this gets none yet (the temporary tunnel of a move is renamed or removed within minutes)
CHECK_EVERY = 60              # a far standby is looked at this often ...
CHECK_FAST = 15               # ... and this often while its tunnel is not up
FRESH = 30                    # a look older than this is made again before a takeover
SICK_AFTER = 900              # a far standby that is not up for this long while its tunnel is fine is built again (as another type)
KIND_SKIP = 6 * 3600          # a type (or a server) whose build failed or that stayed sick is not chosen again for this long
MISSING_GRACE = 1800          # a far standby whose tunnel is gone this long goes too (a rename is followed at once: `renamed`)
STALE_HOLD = 1800             # a far standby that no longer fits its tunnel but still carries users is kept this long
TAKE_RETRY = 60               # a takeover that could not be put is tried again after this long
NET_FRESH = 420               # (1.69.377) a look at the Iran server's own line older than this says nothing about now (the round of five minutes, and the quick looks a down tunnel earns)
NET_DOMESTIC_MAX = 10.0       # ... and a server that loses this % toward the other Iran servers cannot send its users on to one of them either
USERS_AFTER = 20              # a config tested this long after the warm standby took the users was tested ON the warm standby
CHECK_DOUBT = 10              # (1.69.448) a far standby whose last look got no data through it is looked at again this soon
HOME_AFTER = 20               # (1.69.448) the tunnel must have been UP this long before its users leave a far standby that carries nothing (the hold is for a far standby that carries)
DEAD_AFTER = 30               # (1.69.448) a far standby that carries the users of a tunnel that is still cut and has been not up this long: the standby of the tunnel's own server is what is left
NOCURE_WAIT = 600             # (1.69.448) no new takeover onto a far standby the users were taken off for carrying nothing, for this long
MIN_QUALITY, MIN_RESOURCES = 50, 40       # the other Iran server reaches the foreign server at least this well and has this much room (0-100, the rows of `detect.auto_iran`)
TRIES = 3                     # servers tried for one build
WEAK_SPAN = 1200              # (1.69.450) the loss of an idle far standby is judged over this long ...
WEAK_LOOKS = 10               # ... by at least this many looks ...
WEAK_LOSS = 8.0               # ... and from this average (%) on it is weak: the users would go from one bad line to another
WEAK_ASK = 1800               # a better server for a weak one is looked for at most this often
WEAK_CLEAN = 1.0              # the other server must lose at most this % toward the foreign server
GUEST_GRACE = 1800            # an Iran server that carried the users of another server's tunnel is not called crowded by the Doctor for this long after they left (its samples of that time are not its own load)
NOBUILD_WAIT = 1800           # a tunnel no other Iran server could take a far standby of is asked again after this long
_LOCK = threading.Lock()
_NOBUILD: dict[str, float] = {}
_BUILDS: dict[str, dict] = {}             # tunnel name -> {aid, far, kind, server_id, at}: the build that runs
_CHECKED: dict[int, float] = {}
_RETRY: dict[str, float] = {}
_MISSING: dict[str, int] = {}
_NOTE: dict[str, str] = {}
_STATE = {"built_at": 0.0}


# ------------------------------------------------------------------ pure
_LOSS: dict[int, list[tuple[float, float]]] = {}      # far standby id -> (when, the loss of that look)
_WEAK_ASKED: dict[str, float] = {}


def weak(looks: list[tuple[float, float]], now: float) -> float | None:
    """Pure (1.69.450, the owner, 2027-01-02: «زاپاسش ... مشکل داره، خب سرور عوض شه» - a far standby lost 15-30 % of its packets for a whole evening and was "up" all the time): the average loss of a far standby
    that is weak, None for one that is not (or that was not looked at often enough)."""
    last = [x for at, x in looks if now - at <= WEAK_SPAN]
    avg = sum(last) / len(last) if last else 0.0
    return round(avg, 1) if len(last) >= WEAK_LOOKS and avg >= WEAK_LOSS else None


def far_name(base: str, taken: set[str]) -> str:
    """`<base>-fs` in at most 15 characters (a tunnel name may be the name of a network card), unique among `taken`."""
    stem = str(base)[:12].rstrip("-") or "t"
    name, n = stem + SUFFIX, 2

    while name in taken:
        suf = f"{SUFFIX}{n}"
        name = stem[:15 - len(suf)].rstrip("-") + suf
        n += 1

    return name


def provider(name: str) -> str:
    """The provider of a server as its name tells it: the name without the number at its end ("abc02" and "abc-5" -> "abc")."""
    return re.sub(r"[\W_]*\d+[\W_]*$", "", str(name or "").strip().lower())


def pick_server(rows: list[dict], home: str, load: dict, skip: frozenset | set = frozenset()) -> dict | None:
    """The Iran server a far standby is built on. `rows`: the ranking of the Iran servers for the tunnel's foreign server, best first (`_ranking`: its own server is not in it); `home`: the name of the tunnel's own Iran server; `load`: server id -> the far
    standbys it already holds; `skip`: the servers that are cut, were tried or failed lately. A server that is off, has a cut tunnel of its own to this foreign server, would hold two servers of one location
    (`twin`), reaches the foreign server poorly or has no room is never taken. Of the rest: another provider than `home` first, then the fewest far standbys, then the rank."""
    ok = []

    for i, c in enumerate(rows or []):
        if c.get("id") in skip or c.get("online", True) is False or c.get("prev_cut") or c.get("twin") or float(c.get("score", 1) or 0) <= 0:
            continue

        if float(c.get("quality") or 0) < MIN_QUALITY or float(c.get("resources") or 0) < MIN_RESOURCES:          # (a row that was not measured has neither)
            continue

        ok.append((provider(c.get("name")) == provider(home), int(load.get(c.get("id"), 0)), i, c))

    return min(ok, key=lambda x: x[:3])[3] if ok else None


def far_ports(mapping: str, taken: set[int], shift_mapping, shifts: tuple = SHIFTS) -> tuple[str, dict[int, int]]:
    """The ports of a far standby on its Iran server: the tunnel's mapping shifted by the first of `shifts` that meets nothing in `taken` (`shift_mapping` = standby.shift_mapping). ValueError with the last reason."""
    why = "no shift to try"

    for s in shifts:
        try:
            return shift_mapping(mapping, taken, s)
        except ValueError as e:
            why = str(e)

    raise ValueError(why)


def stale(p: dict, f: dict) -> str:
    """Why a far standby no longer fits its tunnel ('' = it does)."""
    if f["foreign_id"] != p["foreign_id"]:
        return "the tunnel goes to another foreign server now"

    if f["iran_id"] == p["iran_id"]:
        return "the tunnel runs on the far standby's own Iran server now"

    if sorted(int(k) for k in (f.get("map") or {})) != sorted(int(x) for x in p["ports"]):
        return "the forwarded ports of the tunnel changed"

    return ""


def line_sick(net: dict | None, now: int, name: str = "its Iran server") -> str:
    """(1.69.377) Pure: why the last look at an Iran server's own line (`extra["net"]`, services/netwatch.py) says that a warm standby on that server is no cure ('' = it does not say so): the newest look
    is "bad" or "down", it is young enough to act on, and the other Iran servers are still reached - the users are sent on to one of them."""
    if not net or now - int(net.get("at") or 0) > NET_FRESH:
        return ""

    if (net.get("now") or net.get("level")) not in ("bad", "down"):
        return ""

    home = net.get("domestic")

    if home is not None and float(home) >= NET_DOMESTIC_MAX:
        return ""

    lost = [f"{float(net[k]):g} % toward {what}" for k, what in (("anchor", "the internet"), ("foreign", "the foreign servers")) if net.get(k) is not None]
    return f"the own line of {name} is disturbed" + (f" (it loses {', '.join(lost)})" if lost else "")


def users_down(configs: list[dict], held_since: int, after: int = USERS_AFTER) -> str:
    """(1.69.377) Pure: why the configs that ride a tunnel say its warm standby is no cure ('' = they do not): one of them ([{name, status, checked_at}]) is down by a test made after the warm standby
    took the users (`held_since`) - a test from before the handover says nothing about the warm standby."""
    bad = sorted(str(c.get("name")) for c in configs if c.get("status") == "down" and int(c.get("checked_at") or 0) >= int(held_since) + after)

    if not bad:
        return ""

    return f"{', '.join(bad[:3])}{' and others' if len(bad) > 3 else ''} {'do' if len(bad) > 1 else 'does'} not answer through it"


def hard_cut(p: dict, now: int, after: int = AFTER) -> str:
    """Pure (1.69.395): '' unless the tunnel has been DEGRADED for `after` seconds because nothing passes through it (`HARD`) - then the sentence. The checks call such a tunnel "down" only after four failed data
    probes in a row (half a minute in the fast lane); its users are cut from the first one. A tunnel that only loses packets still carries; one that is "blocked in front of the server" cannot be helped by a rule
    ON that server."""
    err = str(p.get("last_error") or "")

    if p.get("state") != "degraded" or now - int(p.get("state_since") or now) < after or not any(w in err for w in HARD):
        return ""

    return f"nothing passes through it ({err[:120]})"


def far_dead(f: dict) -> str:
    """(1.69.448) Pure: why the last look at a far standby says that it carries nothing ('' = it does not say so): it is not up, or it is still called up but no data came back through it at that look
    (`doubt`: the checks call a tunnel "degraded" only after two such looks and "down" after four - its users are cut from the first)."""
    if f.get("state") != "up":
        return f"its far standby is {f.get('state') or 'unknown'}"

    if f.get("doubt"):
        return "no data came back through its far standby at the last look"

    return ""


def users_cut(configs: list[dict], since: int, after: int = USERS_AFTER) -> str:
    """(1.69.448) Pure: why the configs that ride a tunnel say that the far standby which carries its users is no cure ('' = they do not): of the configs ([{name, status, checked_at}]) that were tested
    after the takeover (`since`), EVERY one is down. One config that answers through it proves the way: a config that is down for a reason of its own must not end a takeover that works."""
    tested = [c for c in configs if int(c.get("checked_at") or 0) >= int(since) + after]
    bad = sorted(str(c.get("name")) for c in tested if c.get("status") == "down")

    if not tested or len(bad) < len(tested):
        return ""

    return f"{', '.join(bad[:3])}{' and others' if len(bad) > 3 else ''} {'do' if len(bad) > 1 else 'does'} not answer through it"


def decide(p: dict, f: dict | None, *, now: int, on: bool, auto: bool, routed: bool = False, routed_since: int = 0, standby_carries: bool = False, building: bool = False, calm: bool = True,
           wait_until: int = 0, built_at: float = 0, retry_at: float = 0, after: int = AFTER, every: int = BUILD_EVERY, held_since: int = 0, sick: str = "", hard: str = "", theirs: bool = False,
           dead: str = "", warm_up: bool = False) -> tuple[str, str]:
    """What to do for one tunnel now: (build | takeover | home | drop | rebuild | hold | wait, why). `p`: the tunnel, `f`: its far standby (None = none); `routed`: its users are carried by the far standby now
    (since `routed_since`); `standby_carries`: the warm standby of the same server holds the users and is up; `calm`: no storm, no failover; `wait_until`: the wait after a failed build;
    `held_since`: when the warm standby took the users (0 = it does not hold them); `sick`: why the warm standby that carries them is no cure ('' = nothing says so); `dead` (1.69.448): why the far standby
    that carries them is no cure ('' = nothing says so); `warm_up`: the standby of the tunnel's own server is up. "home": the users' ports leave the far standby now."""
    if f is not None and f.get("stale"):
        if routed and now - int(routed_since or now) < STALE_HOLD:
            return "hold", "its far standby no longer fits it but still carries its users"

        return "drop", f["stale"]

    if routed:
        if dead and auto and p.get("iran_online"):          # (1.69.448) it carries nothing: the hold is for a far standby that serves the users, not for one that cuts them
            if p["state"] == "up" and now - int(p.get("state_since") or now) >= HOME_AFTER:
                return "home", f"{dead}, and the tunnel itself carries again"

            if p["state"] != "up" and warm_up and f["state"] != "up" and now - max(int(f.get("state_since") or now), int(routed_since or 0)) >= DEAD_AFTER:
                return "home", f"{dead}, and the standby of the tunnel's own server is up"

        return "hold", "its users are carried by its far standby"

    if not on:
        return ("drop", "the far standbys are switched off") if f is not None else ("wait", "switched off")

    if f is None:
        if not auto:
            return "wait", "the Doctor is off or the panel is read-only"

        if building:
            return "wait", "its far standby is being built"

        if p["state"] != "up":
            return "wait", f"the tunnel is {p['state']}: a far standby is built when it is up"

        if now - int(p.get("created_at") or 0) < YOUNG:
            return "wait", "the tunnel is new"

        if not calm:
            return "wait", "several servers are off, many tunnels are down or a failover is running"

        if now < wait_until:
            return "wait", "its last build failed: tried again later"

        if now - built_at < every:
            return "wait", "the far standbys are built one after the other"

        return "build", ""

    down_for = now - int(p.get("state_since") or now) if p["state"] == "down" else 0
    held_for = now - int(held_since) if held_since else 0
    cut = ""

    # (1.69.395, the owner, 2026-12-24: "every config that is cut must get its standby AT ONCE ... and the standby must be from another Iran server") The far standby comes FIRST: the warm standby of the
    # same server no longer has the first word (1.69.375) and need not be proven "no cure" (1.69.377) - whenever the tunnel is cut, or carries nothing, or its users stand on the standby of the same server,
    # they go on to the other Iran server. `theirs`: a handover the owner made by the button, or of the swap beside the tunnel, is left to them.
    if theirs and p["state"] != "up":
        return "wait", "its users were put on the standby of the same server by hand or by a swap: that is theirs"

    if down_for >= after:
        cut = f"down for {down_for} s"
    elif hard:
        cut = hard
    elif p["state"] != "up" and held_for >= after:
        cut = "its users stand on the standby of the same Iran server" + (f" - {sick}" if sick else "" if standby_carries else ", which is not up")

    if cut:
        if not auto:
            return "wait", "the Doctor is off or the panel is read-only"

        if not p.get("iran_online"):
            return "wait", "its Iran server does not answer the panel: the DNS failover is the way of a server that is off"

        if f["state"] != "up":
            return "wait", f"its far standby is {f['state']}"

        if f.get("doubt"):          # (1.69.448) still called up, but nothing came back through it a moment ago: the users are not sent into it
            return "wait", "no data came back through its far standby at the last look"

        if now < retry_at:
            return "wait", "the takeover could not be put a moment ago"

        return "takeover", cut

    if f["state"] != "up" and p["state"] == "up" and auto and not building and now - int(f.get("state_since") or now) >= SICK_AFTER:
        return "rebuild", f"it has been {f['state']} for {(now - int(f.get('state_since') or now)) // 60} minutes while the tunnel is fine"

    return "wait", ""


# ------------------------------------------------------------------ the settings
def _conf() -> dict:
    return st.get("farstandby")


def enabled() -> bool:
    return bool(_conf().get("on", True))


def after_seconds(conf: dict | None = None) -> int:
    try:
        return max(5, min(600, int((conf or _conf()).get("after") or AFTER)))
    except (TypeError, ValueError):
        return AFTER


def hold_seconds(conf: dict | None = None) -> int:
    try:
        return max(60, min(7200, int((conf or _conf()).get("hold") or HOLD)))
    except (TypeError, ValueError):
        return HOLD


def configure(on: bool | None = None, after: int | None = None, hold_minutes: int | None = None) -> dict:
    """The owner's switch and the two times. ValueError for a time out of range."""
    changes: dict = {}

    if on is not None:
        changes["on"] = bool(on)

    if after is not None:
        if not 5 <= int(after) <= 600:
            raise ValueError("the wait before a takeover is 5 to 600 seconds")

        changes["after"] = int(after)
        changes["fast"] = True          # (the owner chose it: the move from the old twenty seconds to five leaves it alone)

    if hold_minutes is not None:
        if not 1 <= int(hold_minutes) <= 120:
            raise ValueError("the time the tunnel must hold before the way back is 1 to 120 minutes")

        changes["hold"] = int(hold_minutes) * 60

    if changes:
        st.put("farstandby", changes)

    return state()


def _failed(name: str) -> dict:
    return dict((_conf().get("failed") or {}).get(name) or {})


def _set_failed(name: str, data: dict | None) -> None:
    with _LOCK:
        failed = dict(_conf().get("failed") or {})

        if data:
            failed[name] = data
        else:
            failed.pop(name, None)

        st.put("farstandby", {"failed": failed})


def _recent(d: dict | None, now: int) -> set:
    return {k for k, at in (d or {}).items() if now - int(at or 0) < KIND_SKIP}


def _set_use(name: str, data: dict | None) -> None:
    with _LOCK:
        use = dict(_conf().get("use") or {})

        if data:
            use[name] = data
        else:
            use.pop(name, None)

        st.put("farstandby", {"use": use})


def hosts_now(now: int | None = None) -> set[int]:
    """The Iran servers that carry the users of another server's tunnel right now, or did until GUEST_GRACE ago (the target of a far standby that took over)."""
    now = now or int(time.time())
    conf = _conf()
    from . import twin

    # (1.69.392) the server that carries the users of a twin is a host too
    return {int(u["to_id"]) for u in (conf.get("use") or {}).values() if u.get("to_id")} | {int(k) for k, until in (conf.get("hosted") or {}).items() if int(until or 0) > now} | twin.hosts_now()


def renamed(old: str, new: str) -> None:
    """A tunnel was renamed (standby.renamed moves `far_of` of the row): what is kept by name follows."""
    with _LOCK:
        d, changes = _conf(), {}

        for key in ("failed", "use"):
            if old in (d.get(key) or {}):
                v = dict(d[key])
                v[new] = v.pop(old)
                changes[key] = v

        if changes:
            st.put("farstandby", changes)

    if old in _BUILDS:
        _BUILDS[new] = _BUILDS.pop(old)


# ------------------------------------------------------------------ what the job reads
def _pview(t: Tunnel) -> dict:
    from . import autopilot

    rec = t.record or {}
    ports = [int(x) for x in (t.forwarded_ports or []) if str(x).isdigit()]
    return {"id": t.id, "name": t.name, "state": t.state, "state_since": int(t.state_since or 0), "created_at": int(t.created_at or 0), "iran_id": t.iran_server_id, "foreign_id": t.foreign_server_id,
            "kind": autopilot.kind_of(t.type, t.transport, rec), "mapping": rec.get("port_mapping") or ",".join(str(x) for x in ports), "ports": ports, "iran_name": t.iran.name, "iran_host": t.iran.host,
            "iran_online": t.iran.online is True and t.iran.enabled is not False, "last_error": str(t.last_error or ""), "label": f"{t.name} ({t.iran.name} ⇄ {t.foreign.name})"}


def _fview(t: Tunnel) -> dict:
    from . import autopilot

    rec = t.record or {}
    fmap = {}

    for k, v in (rec.get("far_map") or {}).items():
        if str(k).isdigit() and str(v).isdigit():
            fmap[int(k)] = int(v)

    return {"id": t.id, "name": t.name, "of": str(rec.get("far_of") or ""), "state": t.state, "state_since": int(t.state_since or 0), "last_check_at": int(t.last_check_at or 0), "created_at": int(t.created_at or 0),
            "iran_id": t.iran_server_id, "foreign_id": t.foreign_server_id, "kind": autopilot.kind_of(t.type, t.transport, rec), "map": fmap, "iran_name": t.iran.name, "iran_host": t.iran.host,
            "off": any(s is not None and s.online is False for s in (t.iran, t.foreign)), "stale": "", "doubt": _doubt(t.detail)}


def _doubt(detail) -> bool:
    """(1.69.448) Did the last look at this tunnel get no data through it (`detail.data_fails`, services/tunnels.py)? The row may still say "up": one such look is not enough to call it degraded."""
    try:
        return int((detail or {}).get("data_fails") or 0) > 0
    except (TypeError, ValueError, AttributeError):
        return False


def _views() -> tuple[dict[str, dict], list[dict]]:
    """({tunnel name: {"p": the tunnel, "f": its far standby or None}}, the far standbys that stand for no tunnel of the list) as plain data."""
    with session() as db:
        out = {t.name: {"p": _pview(t), "f": None} for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True)).order_by(Tunnel.name))
               if not is_standby(t) and not is_temp(t.name) and not is_protected(t) and (t.forwarded_ports or [])}
        loose = []

        for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(False)).order_by(Tunnel.id)):
            if not (t.record or {}).get("far_of"):
                continue

            f = _fview(t)
            v = out.get(f["of"])

            if v is not None and v["f"] is None:
                f["stale"] = stale(v["p"], f)
                v["f"] = f
            else:
                loose.append(f)

    return out, loose


def _refresh(f: dict) -> dict:
    with session() as db:
        t = db.get(Tunnel, f["id"])

        if t is None:
            return f

        return {**f, "state": t.state, "state_since": int(t.state_since or 0), "last_check_at": int(t.last_check_at or 0), "doubt": _doubt(t.detail), "loss": (t.detail or {}).get("loss_pct")}


def _look(f: dict, every: int) -> dict:
    """One look at the far standby when its last is older than `every` (the tunnels' own check: quiet for a hidden row)."""
    if time.time() - max(_CHECKED.get(f["id"], 0), f["created_at"]) < every:          # (a far standby that was just built was just proved by its build)
        return f

    from . import tunnels

    _CHECKED[f["id"]] = time.time()
    tunnels.check_tunnel(f["id"])
    f = _refresh(f)

    if f.get("loss") is not None:
        at = time.time()
        _LOSS[f["id"]] = [x for x in _LOSS.get(f["id"], []) if at - x[0] <= WEAK_SPAN] + [(at, float(f["loss"]))]

    return f


def _better_server(name: str, p: dict, f: dict, now: float) -> str:
    """The name of an Iran server that could carry the far standby of this tunnel on a CLEAN line while the one it stands on loses packets, '' when there is none. It asks the servers, so at most once in WEAK_ASK."""
    if now - _WEAK_ASKED.get(name, 0) < WEAK_ASK:
        return ""

    _WEAK_ASKED[name] = now
    load, cut = _load()
    skip = set(cut) | {int(k) for k in _recent(_failed(name).get("servers"), int(now))} | {p["iran_id"], f["iran_id"]}
    rows = [r for r in _ranking(p) if r.get("loss_pct") is not None and float(r["loss_pct"]) <= WEAK_CLEAN]
    return str((pick_server(rows, p["iran_name"], load, frozenset(skip)) or {}).get("name") or "")


def _tell(level: str, text: str, ref: str) -> None:
    with session() as db:
        emit(db, level, "tunnels", text, ref)

    try:
        from . import telegram

        telegram.notice(text)          # (1.69.429: it was looked after; the Log has it)
    except Exception:
        log.warning("far standby notice not sent", exc_info=True)


# ------------------------------------------------------------------ the build
def _load() -> tuple[dict[int, int], set[int]]:
    """(Iran server id -> the far standbys it holds, the Iran servers that are cut from abroad or whose own network is cut)."""
    from . import failover

    with session() as db:
        load: dict[int, int] = {}

        for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(False))):
            if (t.record or {}).get("far_of"):
                load[t.iran_server_id] = load.get(t.iran_server_id, 0) + 1

        cut = {s.id for s in db.scalars(select(Server).where(Server.role == "iran")) if s.enabled is False or s.online is not True or failover.is_cut(s) or failover.is_netcut(s)}

    for b in _BUILDS.values():
        load[b["server_id"]] = load.get(b["server_id"], 0) + 1

    return load, cut


def _ranking(p: dict) -> list[dict]:
    """The Iran servers that could carry a tunnel to this tunnel's foreign server, best first, within its folder and without its own server. `detect.auto_iran` is asked with NO wanted port: a far standby takes
    shifted ports, so a users' port that is taken on the other server is no clash (with the ports, such a server comes back unmeasured)."""
    from . import detect, folders

    return [r for r in folders.in_pool(detect.auto_iran(p["foreign_id"], ""), p["iran_id"]) if r["id"] != p["iran_id"]]


def build(name: str, p: dict) -> int:
    """Start the build of the far standby of tunnel `name` on the best other Iran server, as a build action (its id). ValueError with the reason when none can be built now."""
    from . import (
        build_other,
        builder,
        knowledge,
        license,
        standby,
        tunnel_test,
        weather,
    )

    if get_settings().read_only:
        raise ValueError("the panel is read-only: nothing is built")

    now = int(time.time())
    fail = _failed(name)
    skip_kinds = _recent(fail.get("kinds"), now)
    rows = _ranking(p)
    load, cut = _load()
    skip = set(cut) | {int(k) for k in _recent(fail.get("servers"), now)} | {p["iran_id"]}
    why = "no other Iran server can carry it now (off, cut, poor line to the foreign server, no room, or a twin of the foreign server is on it)"

    with session() as db:
        taken_names = {t.name for t in db.scalars(select(Tunnel))}

    for _ in range(TRIES):
        c = pick_server(rows, p["iran_name"], load, skip)

        if c is None:
            break

        skip.add(c["id"])
        busy = standby._busy_reason(c["id"], p["foreign_id"])

        if busy:
            why = busy
            continue

        try:
            ports_text, mapping = far_ports(p["mapping"], standby._taken_ports(c["id"]), standby.shift_mapping)
        except ValueError as e:
            why = f"{c.get('name')}: {e}"
            continue

        pair = knowledge.pair(c["id"], p["foreign_id"])
        kinds, _lines = knowledge.plan_for(c["id"], p["foreign_id"], p["kind"], False, False, now=now)
        kind, note = standby.choose_kind(kinds, p["kind"], pair, now, allowed=license.tunnel_kind_allowed, skip=skip_kinds, blocked_families=weather.blocked_families(c["id"], p["foreign_id"], now))

        if not kind:
            why = f"{c.get('name')}: {note}"
            continue

        fname = far_name(name, taken_names)
        k, tr = tunnel_test.kind_parts(kind)
        extra = {"far_map": {str(a): int(b) for a, b in mapping.items()}}

        if k == "backhaul":
            opts = {} if tunnel_test.kind_link(kind) == "gre" else {"link": tunnel_test.kind_link(kind)}          # (an automatic build never installs a package: the Doctor's rule)
            aid = builder.start_build(c["id"], p["foreign_id"], ports_text, tr, forced_name=fname, opts=opts, standby_of=name, hidden_key="far_of", extra_record=extra)
        else:
            aid = build_other.start_build(c["id"], p["foreign_id"], ports_text, k, tr, {}, forced_name=fname, measure="latency", standby_of=name, hidden_key="far_of", extra_record=extra)

        with _LOCK:
            _BUILDS[name] = {"aid": aid, "far": fname, "kind": kind, "server_id": c["id"], "server": str(c.get("name") or ""), "at": now}

        _STATE["built_at"] = time.time()
        _NOTE.pop(name, None)
        log.info("far standby: building %s for %s on %s (%s)", fname, name, c.get("name"), note)
        return aid

    raise ValueError(why)


def _collect() -> None:
    """The builds that ended: a good one clears the failures and is announced, a bad one is counted (its type and its server are left out for a while)."""
    from . import standby

    for name, b in list(_BUILDS.items()):
        with session() as db:
            e = db.get(ActionLog, b["aid"])
            done, ok, last = (bool(e.finished_at), bool(e.ok), (list(e.story or []) or [""])[-1]) if e is not None else (True, False, "the build is gone")

        if not done:
            if time.time() - b["at"] > 1800:
                with _LOCK:
                    _BUILDS.pop(name, None)

            continue

        with _LOCK:
            _BUILDS.pop(name, None)

        now = int(time.time())
        f = _failed(name)

        if ok:
            kinds = {k: at for k, at in (f.get("kinds") or {}).items() if now - int(at) < KIND_SKIP}          # (a type that stayed sick is remembered: a good build of ANOTHER type does not make it chosen again)
            _set_failed(name, {"kinds": kinds} if kinds else None)

            with session() as db:
                emit(db, "ok", "tunnels", f"Far standby of {name} is ready: {b['far']} ({b['kind']}) on {b['server']} - if the tunnel is cut, its users are carried on to it inside Iran at once.", name)

            continue

        n = int(f.get("n") or 0) + 1
        _set_failed(name, {"n": n, "at": now, "why": str(last)[:200], "kinds": {**(f.get("kinds") or {}), b["kind"]: now}, "servers": {**(f.get("servers") or {}), str(b["server_id"]): now}})
        log.info("far standby: the build of %s for %s failed (%s): next try in %s s", b["far"], name, str(last)[:120], standby.retry_wait(n))

        if n in (1, 5):
            with session() as db:
                emit(db, "info", "tunnels", f"Far standby of {name}: {b['far']} ({b['kind']}) could not be built on {b['server']} ({str(last)[:120]}); tried again with another type or server, "
                                            f"the wait grows from {standby.retry_wait(n) // 60} minutes.", name)


def remove(f: dict, far_now: dict | None = None) -> list[str]:
    """Take a far standby away from both servers. Users it still carries (it no longer fits its tunnel and that has lasted STALE_HOLD) are let go the careful way first: new connections stay on their own
    server, open ones run on until the tunnel is gone. A server that does not take the rules off raises, and the far standby stays for now."""
    from . import builder, detour

    for (sid, tname) in list(detour.far_all() if far_now is None else far_now):
        if tname == f["name"]:
            detour.end_far(sid, tname)

    _CHECKED.pop(f["id"], None)
    return builder.delete_tunnel(f["id"], skip_offline=bool(f.get("off")))


# ------------------------------------------------------------------ the takeover
def ready(name: str) -> bool:
    """(1.69.395) Can the far standby of this tunnel take its users right now - switched on, up, data came back through it at its last look (1.69.448), and no takeover that failed a moment ago? The warm
    standby of the same server asks this before it takes them itself (`standby._step`): the far standby comes first."""
    if not enabled() or time.time() < _RETRY.get(name, 0):
        return False

    with session() as db:
        for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(False), Tunnel.state == "up")):
            if (t.record or {}).get("far_of") == name:
                return not _doubt(t.detail)

    return False


def takeover(name: str, p: dict, f: dict, why: str, conf: dict) -> bool:
    """Carry the users of the tunnel on to its far standby: the detour rules on the tunnel's own Iran server. True when at least one port is carried."""
    from . import detour, tunnels

    if not f["map"]:
        _NOTE[name] = "its far standby has no port map"
        return False

    hold = hold_seconds(conf)
    ports, bad = detour.put_far(p["iran_id"], {"id": f["iran_id"], "name": f["iran_name"], "ip": f["iran_host"]}, f["map"], f["name"], hold)

    if not ports:
        _RETRY[name] = time.time() + TAKE_RETRY

        if _NOTE.get(name) != bad:
            _NOTE[name] = bad

            with session() as db:
                emit(db, "warn", "tunnels", f"Far standby: the users of {p['label']} could not be carried on to {f['name']} on {f['iran_name']} ({bad}); tried again in a minute.", name)

        return False

    now = int(time.time())
    tunnels.HANDED.add(name)
    _NOTE.pop(name, None)
    _set_use(name, {"at": now, "server_id": p["iran_id"], "server": p["iran_name"], "far": f["name"], "to": f["iran_name"], "to_id": f["iran_id"], "ports": ports})
    _tell("warn", f"Far standby: {p['label']} is cut ({why}) - its users (port{'s' if len(ports) > 1 else ''} {', '.join(str(x) for x in ports)}) are carried on inside Iran to its far standby "
                  f"{f['name']} ({f['kind']}) on {f['iran_name']}, at once. They go back by themselves when the tunnel has been up for {hold // 60} minutes.", name)
    return True


def _over(name: str, u: dict) -> int:
    """The books of a takeover that is over: its note goes, the server that carried the guests keeps its grace, and the tunnel is judged by every look again (unless its warm standby holds the users).
    Returns the minutes it lasted."""
    from . import standby, tunnels

    _set_use(name, None)

    if u.get("to_id"):
        with _LOCK:
            now = int(time.time())
            hosted = {k: v for k, v in (_conf().get("hosted") or {}).items() if int(v or 0) > now}
            st.put("farstandby", {"hosted": {**hosted, str(int(u["to_id"])): now + GUEST_GRACE}})

    try:
        s = standby._view(name)["s"]
    except Exception:
        log.exception("far standby: the warm standby of %s could not be read", name)
        s = None

    if not (s and s.get("use")):
        tunnels.HANDED.discard(name)

    return max(1, (int(time.time()) - int(u.get("at") or time.time())) // 60)


def go_home(name: str, p: dict, f: dict, why: str, use: dict) -> bool:
    """(1.69.448) The far standby carries nothing: the users' ports leave it now, the careful way (new connections stay on the tunnel's own server - its tunnel, or the standby there at its next turn; the
    ones that are open keep running), and no takeover is made onto it for NOCURE_WAIT. True when a port went back. Raises what the server raises: the route stands then and the next turn asks again."""
    from . import detour

    ports = detour.end_far(p["iran_id"], f["name"])
    _RETRY[name] = time.time() + NOCURE_WAIT

    if not ports:
        return False

    mins = _over(name, use or {"at": int(time.time())})
    _NOTE[name] = f"its far standby carried nothing ({why[:160]})"
    _tell("warn", f"Far standby: {f['name']} on {f['iran_name']} did not carry the users of {p['label']} ({why}) - their port{'s' if len(ports) > 1 else ''} {', '.join(str(x) for x in ports)} "
                  f"left it after {mins} minute{'s' if mins != 1 else ''}, without waiting for the hold. No new takeover onto it for {NOCURE_WAIT // 60} minutes; the connections that are open keep "
                  "running until they end.", name)
    return True


def _ended(conf: dict) -> None:
    """The takeovers that are over (the detour's job let their ports go): told once, and the tunnel is judged by every look again."""
    from . import detour, tunnels

    far_now = detour.far_all()

    for name, u in list((conf.get("use") or {}).items()):
        if far_now.get((int(u.get("server_id") or 0), str(u.get("far") or ""))):
            tunnels.HANDED.add(name)          # (also after a restart of the panel)
            continue

        mins = _over(name, u)
        _tell("ok", f"Far standby: the users of {name} are on their own tunnel again after {mins} minute{'s' if mins != 1 else ''} on {u.get('far')} ({u.get('to')}). "
                    "The connections that are open keep running until they end.", name)


def _no_cure(p: dict, held_since: int, now: int) -> str:
    """(1.69.377) Why the warm standby that carries the users of this tunnel is no cure ('' = nothing says so): the look at the Iran server's own line first, then the configs that ride the tunnel."""
    try:
        with session() as db:
            srv = db.get(Server, p["iran_id"])
            why = line_sick((srv.extra or {}).get("net") if srv is not None else None, now, p["iran_name"])

            if why:
                return why

            return users_down(_riders(db, p), held_since)
    except Exception:
        log.exception("far standby: the look at what the users of %s get", p["name"])
        return ""


def _riders(db, p: dict) -> list[dict]:
    """The configs that ride this tunnel: [{name, status, checked_at}] (`userq._placement`)."""
    from . import userq

    cfgs, placed = userq._placement(db)
    return [{"name": c.name, "status": c.status, "checked_at": int(c.checked_at or 0)} for c in cfgs if (placed.get(c.name) or {}).get("tunnel") == p["id"]]


def _far_no_cure(p: dict, f: dict, since: int, now: int) -> str:
    """(1.69.448) Why the far standby that carries the users of this tunnel is no cure ('' = nothing says so): its own look first; then, only when the tunnel itself has been up for HOME_AFTER (the one
    case in which it matters), the configs that ride the tunnel - every one of them that was tested after the takeover is down."""
    why = far_dead(f)

    if why or p["state"] != "up" or now - int(p.get("state_since") or now) < HOME_AFTER:
        return why

    try:
        with session() as db:
            return users_cut(_riders(db, p), since)
    except Exception:
        log.exception("far standby: the look at what the users of %s get through %s", p["name"], f["name"])
        return ""


def _warm_up(name: str) -> bool:
    """(1.69.448) Is the standby of the tunnel's own server there and up?"""
    from . import standby

    try:
        s = standby._view(name)["s"]
        return bool(s and s.get("state") == "up" and not s.get("stale"))
    except Exception:
        log.exception("far standby: the warm standby of %s could not be read", name)
        return False


# ------------------------------------------------------------------ the job
def _step(name: str, v: dict, conf: dict, env: dict) -> None:
    from . import detour, replace, standby

    p, f = v["p"], v["f"]

    if replace.holds(name):          # (the server of this tunnel is being replaced and its users' ports lead to the new one)
        return

    now = int(time.time())
    use = (conf.get("use") or {}).get(name) or {}
    routed = bool(f is not None and env["far"].get((p["iran_id"], f["name"])))

    if use and int(use.get("server_id") or 0) != p["iran_id"] and now - int(use.get("at") or now) >= STALE_HOLD and env["far"].get((int(use["server_id"]), str(use.get("far") or ""))):
        detour.end_far(int(use["server_id"]), str(use["far"]))          # (the tunnel was moved to another Iran server while its users were carried from the old one: that has lasted long enough)
    cut = p["state"] == "down" and now - p["state_since"] >= env["after"]
    carries, held_since, sick, theirs = False, 0, "", False
    hard = hard_cut(p, now, env["after"])

    if p["state"] != "up" and f is not None and not routed:
        held: dict = {}

        try:
            s = standby._view(name)["s"]
            held = dict((s or {}).get("use") or {})
            held_since = (int(held.get("since") or held.get("at") or 0) or 1) if held else 0          # (a handover that does not say when it was made is an old one)
            carries = bool(held and s.get("state") == "up")
            theirs = bool(held.get("manual") or held.get("by"))
        except Exception:
            log.exception("far standby: the warm standby of %s could not be read", name)

        if carries and now - held_since >= env["after"] and not f["stale"] and env["on"] and env["auto"] and not held.get("manual") and not held.get("by"):
            sick = _no_cure(p, held_since, now)          # (a handover the owner made by the button, or the swap beside the tunnel, is theirs: nobody takes it from them)

    dead, warm_up = "", False

    if f is not None and not f["stale"] and not routed:
        every = FRESH if cut or sick or hard or held_since else CHECK_FAST if p["state"] != "up" else CHECK_EVERY
        f = _look(f, min(every, CHECK_DOUBT) if f.get("doubt") else every)
    elif f is not None and not f["stale"] and env["auto"]:          # (1.69.448) it carries the users: it is looked at all the more - until now nobody asked it anything from the takeover to the way back
        f = _look(f, CHECK_DOUBT if f.get("doubt") else CHECK_FAST)
        dead = _far_no_cure(p, f, int(use.get("at") or now), now)
        warm_up = bool(dead) and p["state"] != "up" and _warm_up(name)

    b = _BUILDS.get(name)

    if b is not None and p["state"] == "down":
        from . import builder

        builder.CANCEL.add(b["aid"])          # (the tunnel is cut: the foreign server is the repair's, the build of the far standby gives it up)

    fail = dict((conf.get("failed") or {}).get(name) or {})
    wait_until = max(int(fail.get("at") or 0) + standby.retry_wait(int(fail.get("n") or 0)) if fail.get("n") else 0, int(_NOBUILD.get(name, 0)))
    act, why = decide(p, f, now=now, on=env["on"], auto=env["auto"], routed=routed, routed_since=int(use.get("at") or 0), standby_carries=carries, building=name in _BUILDS,
                      calm=env["calm"]() if f is None and p["state"] == "up" else True, wait_until=wait_until, built_at=_STATE["built_at"], retry_at=_RETRY.get(name, 0), after=env["after"],
                      held_since=held_since, sick=sick, hard=hard, theirs=theirs, dead=dead, warm_up=warm_up)

    if act == "wait" and not why and f is not None and not routed and f["state"] == "up" and p["state"] == "up" and env["auto"] and name not in _BUILDS and not _BUILDS:
        bad = weak(_LOSS.get(f["id"], []), time.time())          # (1.69.450) "up" is not enough for a spare: it must be able to carry the users when it is needed
        other = _better_server(name, p, f, time.time()) if bad is not None and env["calm"]() else ""

        if other:
            _LOSS.pop(f["id"], None)
            _set_failed(name, {**fail, "servers": {**(fail.get("servers") or {}), str(f["iran_id"]): now}})
            log.info("far standby: %s of %s loses %s %% on %s: built again on another Iran server (%s is clean)", f["name"], name, bad, f["iran_name"], other)
            act, why = "drop", f"it loses {bad:g} % of its packets on {f['iran_name']} and {other} has a clean line"

    if act == "takeover":
        takeover(name, p, f, why, conf)
    elif act == "home":
        go_home(name, p, f, why, use)
    elif act == "build":
        with env["lock"]:          # (the names are worked on by a few threads: one build is started per turn of the job)
            if time.time() - _STATE["built_at"] >= BUILD_EVERY and not _BUILDS:
                try:
                    build(name, p)
                except ValueError as e:
                    _NOTE[name] = str(e)
                    _NOBUILD[name] = time.time() + NOBUILD_WAIT          # (nothing was built: this tunnel is asked again later, and the next tunnel gets its turn at the next look)
    elif act in ("drop", "rebuild") and f is not None:
        if act == "rebuild":
            _set_failed(name, {**fail, "kinds": {**(fail.get("kinds") or {}), f["kind"]: now}})
            log.info("far standby: %s of %s stayed sick (%s): built again as another type", f["name"], name, why)

        log.info("far standby: %s of %s is removed (%s)", f["name"], name, why)
        remove(f, env["far"])
    elif why and act == "wait":
        _NOTE[name] = why


def _safe_step(args) -> None:
    name = args[0]

    try:
        _step(*args)
    except (ValueError, RuntimeError, SSHError) as e:
        log.warning("far standby: %s: %s", name, str(e)[:200])
    except Exception:
        log.exception("far standby: %s", name)


def _loose(loose: list[dict], now: int, far_now: dict) -> None:
    """The far standbys that stand for no tunnel of the list: gone with their tunnel after MISSING_GRACE (a tunnel that is being moved has no row under its name for a moment), a second one of a tunnel at once."""
    seen = set()

    for f in loose:
        seen.add(f["name"])
        since = _MISSING.setdefault(f["name"], now)

        if now - since < MISSING_GRACE:
            continue

        if any(tname == f["name"] for _sid, tname in far_now) and now - since < MISSING_GRACE + STALE_HOLD:
            continue

        _MISSING.pop(f["name"], None)
        log.info("far standby: %s stands for no tunnel (%s): removed", f["name"], f["of"])

        try:
            remove(f, far_now)
        except (ValueError, RuntimeError, SSHError) as e:
            log.warning("far standby: %s could not be removed: %s", f["name"], str(e)[:160])

    for k in list(_MISSING):
        if k not in seen:
            _MISSING.pop(k, None)


def run() -> None:
    """The job (every 15 s): the builds that ended, then every tunnel of the list - the look at its far standby, the takeover, the build of the one that is missing - and the takeovers that are over."""
    if jobs.stopping():
        return

    from . import actions, autopilot, detour

    conf = _conf()

    if int(conf.get("after") or 0) == 20 and not conf.get("fast"):          # (1.69.395) the twenty seconds of 1.69.375, never changed by the owner: five now
        st.put("farstandby", {"after": AFTER, "fast": True})
        conf = _conf()

    _collect()
    views, loose = _views()
    calm: dict = {}

    def is_calm() -> bool:
        if "v" not in calm:
            try:
                calm["v"] = not autopilot.quiet_now() and not autopilot.storm_now()
            except Exception:
                log.exception("far standby: the look at the whole system")
                calm["v"] = False

        return calm["v"]

    env = {"on": bool(conf.get("on", True)), "auto": actions.doctor_mode() != "off" and not get_settings().read_only, "after": after_seconds(conf), "calm": is_calm, "lock": threading.Lock(),
           "far": detour.far_all()}          # (one read of the detour's routes for the whole turn)

    if views:
        with ThreadPoolExecutor(min(3, len(views))) as ex:
            list(ex.map(_safe_step, [(name, v, conf, env) for name, v in sorted(views.items())]))

    try:
        _loose(loose, int(time.time()), env["far"])
        _ended(_conf())
    except Exception:
        log.exception("far standby: the end of the turn")


# ------------------------------------------------------------------ what the API shows
def state() -> dict:
    from . import detour

    conf = _conf()
    views, loose = _views()
    use = conf.get("use") or {}
    far_now = detour.far_all()
    rows = []

    for name, v in sorted(views.items()):
        p, f = v["p"], v["f"]
        b = _BUILDS.get(name)
        rows.append({"tunnel": name, "tunnel_id": p["id"], "tunnel_state": p["state"], "server": p["iran_name"],
                     "far": f["name"] if f else (b or {}).get("far") or "", "far_server": f["iran_name"] if f else (b or {}).get("server") or "", "far_kind": f["kind"] if f else (b or {}).get("kind") or "",
                     "far_state": f["state"] if f else ("building" if b else "none"), "stale": f["stale"] if f else "",
                     "in_use": bool(f and far_now.get((p["iran_id"], f["name"]))), "since": int((use.get(name) or {}).get("at") or 0), "note": _NOTE.get(name, "") if not (f and f["state"] == "up") else ""})

    ready = sum(1 for r in rows if r["far_state"] == "up" and not r["stale"])
    return {"on": bool(conf.get("on", True)), "after": after_seconds(conf), "hold_minutes": hold_seconds(conf) // 60, "tunnels": len(rows), "ready": ready, "in_use": sum(1 for r in rows if r["in_use"]),
            "rows": rows, "loose": [{"far": f["name"], "of": f["of"], "server": f["iran_name"], "state": f["state"]} for f in loose]}
