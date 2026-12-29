"""The twin of a foreign server that is OFF (1.69.392): the users of its tunnels are carried on, inside Iran, to a tunnel of the OTHER server of the same location until it is back.

The owner, 2026-12-23, after a look at a week of cuts: on 2026-12-20 a foreign server went off and its two configs were down for four hours, until he replaced the server by hand - while the other server of the
same location stood beside it with a tunnel that was fine. Nothing inside Iran cures a foreign server that is off: the standby of the same Iran server, the far standby on another one and the temporary tunnels
of a failover all end at the same dead server.

What it does. Every node of the panel runs the same inbounds for the same users, so a user of one server is served by another one as well; what differs is the address the user dials. When a tunnel has been
DOWN for `after` seconds (two minutes) AND its foreign server does not answer the panel, the users' ports of the tunnel are carried on - on the tunnel's own Iran server - to the ports of a tunnel of the TWIN:
a server of the same location (`detect.place`: the name without its number), whose tunnel is up on another Iran server. A port is carried only to a port that leads to the SAME port on the foreign server
(`pairs_for`): 11422:8680 of one goes to 11421:8680 of the other; a port whose inbound the twin's tunnel does not carry stays down. The rules are the detour's (`detour.put_far`, the far standby's way): the
address the customer has stays, nothing waits for the DNS, and the detour's job gives every port back when the tunnel has been up again for `hold` seconds (ten minutes).

What it does not do. A tunnel whose foreign server still answers the panel is not its business (a route that is cut is the far standby's and the failover's), nor one whose Iran server is off (the DNS
failover's), nor a protected tunnel. A twin whose tunnel is young, down or on the same Iran server is not used. The users leave through the address of the twin while it lasts.

Pure and tested: `foreign_map`, `pairs_for`, `pick_twin`, `decide`. `GET /api/twin` shows for every tunnel which twin would carry it and which ports; `PUT /api/twin` is the owner's switch and the two times."""
from __future__ import annotations

import threading
import time

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Tunnel, is_protected, is_standby, is_temp
from ..ssh import SSHError
from . import settings as st
from .events import emit

log = get_logger("twin")
EVERY = 20                    # the job
AFTER = 120                   # seconds a tunnel is DOWN, its foreign server off, before its users are carried on to the twin (setting `after`; the checks need a minute to be sure a server is off)
HOLD = 600                    # the tunnel must have been UP this long before its users go back (setting `hold`; the detour's job does it)
TWIN_UP = 120                 # the twin's tunnel must have been up this long
RETRY = 60                    # a carry that could not be put is tried again after this long
CARRIER_DOWN = 60             # (1.69.402) the tunnel that carries the users of another one is down this long: another tunnel takes them
GONE_AFTER = 900              # (1.69.402) a carry whose tunnel is not on its Iran server any more (deleted, moved) is taken off after this long
_GONE: dict[str, float] = {}
_LOCK = threading.Lock()
_RETRY: dict[str, float] = {}
_NOTE: dict[str, str] = {}


# ------------------------------------------------------------------ pure
def foreign_map(mapping) -> dict[int, int]:
    """Pure: users' port -> the port on the foreign server it leads to ("8072,1822:1820,11422:8680" -> {8072: 8072, 1822: 1820, 11422: 8680}); what is not a port is left out."""
    out: dict[int, int] = {}

    for part in str(mapping or "").replace(" ", "").split(","):
        a, _, b = part.partition(":")

        if a.isdigit() and (not b or b.isdigit()):
            out[int(a)] = int(b or a)

    return out


def pairs_for(mine, theirs) -> dict[int, int]:
    """Pure: users' port of a tunnel -> the users' port of ANOTHER tunnel that leads to the same port on the foreign server (the same inbound of the node). A port with no such partner is not in it."""
    back: dict[int, int] = {}

    for p, f in sorted(foreign_map(theirs).items()):
        back.setdefault(f, p)

    return {p: back[f] for p, f in sorted(foreign_map(mine).items()) if f in back}


def pick_twin(p: dict, tunnels: list[dict], now: int, up_for: int = TWIN_UP, other: bool = False) -> tuple[dict, dict[int, int]] | None:
    """Pure: the tunnel that can carry the users of `p` and the ports it takes - a tunnel to ANOTHER foreign server, up for `up_for` seconds, its two servers answering, on another Iran server, that shares
    at least one port of the foreign side. A server of the SAME location first (of several: the most ports, then the name). `other` (1.69.401, the owner's yes): when the location has no second server, a
    server of ANOTHER location - the most ports, then one whose own users are fine, then the one that answers fastest from Iran (the nearest), then the name; the users leave through that country meanwhile. None when there is none."""
    same, away = None, None

    for t in tunnels:
        if t["id"] == p["id"] or not p.get("place") or t["foreign_id"] == p["foreign_id"] or t["iran_id"] == p["iran_id"]:
            continue

        if t["state"] != "up" or now - int(t.get("state_since") or now) < up_for or not t.get("iran_online") or not t.get("foreign_online") or t.get("protected"):
            continue

        pairs = pairs_for(p["mapping"], t["mapping"])

        if not pairs:
            continue

        if t.get("place") == p["place"]:
            if same is None or (-len(pairs), t["name"]) < (-len(same[1]), same[0]["name"]):
                same = (t, pairs)
        elif other and (away is None or (-len(pairs), bool(t.get("weak")), float(t.get("rtt") or 9999), t["name"]) < (-len(away[1]), bool(away[0].get("weak")), float(away[0].get("rtt") or 9999), away[0]["name"])):
            away = (t, pairs)

    return same or away


def repick(p: dict, u: dict, tunnels: list[dict], now: int, other: bool = False) -> tuple[dict, dict[int, int], str] | None:
    """Pure (1.69.402; the owner, 2026-12-24: "when the server of that location is back, or replaced, the Doctor must put the locations right itself"). The users of `p` ride the tunnel `u["twin"]`: is
    there a tunnel that should carry them INSTEAD, now? Yes when the one that carries them is gone or has been down for CARRIER_DOWN seconds, and when they left through ANOTHER location while a server of
    their OWN location can take them now (a second server that came back, a new one). Never between two equals, never for the short drain of an update, never while the tunnel itself is up again (the way
    home is the detour's: the users' port goes back to whatever tunnel forwards it on that Iran server once that has been up for the hold - the same server, or the one that replaced it).
    -> (the tunnel, the ports, why) or None."""
    if p["state"] == "up" or u.get("quiet"):
        return None

    found = pick_twin(p, tunnels, now, other=other)

    if not found or found[0]["name"] == u.get("twin"):
        return None

    cur = next((t for t in tunnels if t["name"] == u.get("twin")), None)

    if cur is None or (cur["state"] == "down" and now - int(cur.get("state_since") or now) >= CARRIER_DOWN):
        return found[0], found[1], f"{u.get('twin')}, which carried its users, is " + ("gone" if cur is None else "down itself")

    if u.get("away") and found[0].get("place") == p.get("place"):
        return found[0], found[1], f"a server of its own location ({p['place']}) can take its users now"

    return None


def orphan(name: str, u: dict, tunnels: list[dict]) -> bool:
    """Pure (1.69.402): nothing on the Iran server of this carry can ever take its ports back - no tunnel of that name there and none that forwards one of its ports (the tunnel was deleted, or moved to
    another Iran server with its DNS records: the users dial that server now and the rules here carry nobody)."""
    sid, ports = int(u.get("server_id") or 0), {int(x) for x in u.get("ports") or []}
    return not any(t["iran_id"] == sid and (t["name"] == name or ports & set(foreign_map(t["mapping"]))) for t in tunnels)


def decide(p: dict, twin: dict | None, *, now: int, on: bool, auto: bool, routed: bool = False, retry_at: float = 0, after: int = AFTER) -> tuple[str, str]:
    """Pure: what to do for one tunnel now - (carry | hold | wait, why). `routed`: its users ride the twin's tunnel already."""
    if routed:
        return "hold", "its users ride the tunnel of its twin"

    if not on:
        return "wait", "the twin is switched off"

    if not auto:
        return "wait", "the Doctor is off or the panel is read-only"

    if p.get("protected"):
        return "wait", "the tunnel is protected"

    down_for = now - int(p.get("state_since") or now) if p["state"] == "down" else 0

    if down_for < after:
        return "wait", "the tunnel is not down" if p["state"] != "down" else f"down for {down_for} s only"

    if not p.get("foreign_off"):
        return "wait", "its foreign server answers the panel: this cut is not a server that is off"

    if not p.get("iran_online"):
        return "wait", "its Iran server does not answer the panel (the failover's work)"

    if twin is None:
        return "wait", "no other server of its location has a tunnel that is up and shares a port with it"

    if now < retry_at:
        return "wait", "the carry is tried again in a moment"

    return "carry", f"down for {down_for} s, {p.get('foreign_name')} does not answer"


# ------------------------------------------------------------------ settings
def _conf() -> dict:
    return st.get("twin")


def after_seconds(conf: dict | None = None) -> int:
    try:
        return max(30, min(1800, int((conf or _conf()).get("after") or AFTER)))
    except (TypeError, ValueError):
        return AFTER


def hold_seconds(conf: dict | None = None) -> int:
    try:
        return max(60, min(7200, int((conf or _conf()).get("hold") or HOLD)))
    except (TypeError, ValueError):
        return HOLD


def other_ok(conf: dict | None = None) -> bool:
    """(1.69.401) May the users of a location that has ONE server go on to a server of another location while theirs is off? The owner's yes of 2026-12-24; `PUT /api/twin {"other": false}` takes it back."""
    return bool((conf or _conf()).get("other", True))


def configure(on: bool | None = None, after: int | None = None, hold_minutes: int | None = None, other: bool | None = None) -> dict:
    """The owner's switch and the two times. ValueError for a time out of range."""
    changes: dict = {}

    if on is not None:
        changes["on"] = bool(on)

    if other is not None:
        changes["other"] = bool(other)

    if after is not None:
        if not 30 <= int(after) <= 1800:
            raise ValueError("the wait before the users are carried on is 30 to 1800 seconds")

        changes["after"] = int(after)

    if hold_minutes is not None:
        if not 1 <= int(hold_minutes) <= 120:
            raise ValueError("the time the tunnel must hold before the way back is 1 to 120 minutes")

        changes["hold"] = int(hold_minutes) * 60

    if changes:
        st.put("twin", changes)

    return state()


def _set_use(name: str, data: dict | None) -> None:
    with _LOCK:
        use = dict(_conf().get("use") or {})

        if data:
            use[name] = data
        else:
            use.pop(name, None)

        st.put("twin", {"use": use})


def hosts_now() -> set[int]:
    """The Iran servers that carry the users of a twin right now (the Doctor does not call such a server crowded for it: `farstandby.hosts_now` adds them)."""
    return {int(u["to_id"]) for u in (_conf().get("use") or {}).values() if u.get("to_id")}


# ------------------------------------------------------------------ the panel now
def _view(t: Tunnel) -> dict:
    from . import detect

    rec = t.record or {}
    ports = [int(x) for x in (t.forwarded_ports or []) if str(x).isdigit()]
    return {"id": t.id, "name": t.name, "state": str(t.state or ""), "state_since": int(t.state_since or 0), "iran_id": t.iran_server_id, "foreign_id": t.foreign_server_id,
            "iran_name": t.iran.name, "iran_host": t.iran.host, "foreign_name": t.foreign.name, "place": detect.place(t.foreign.name), "mapping": rec.get("port_mapping") or ",".join(str(x) for x in ports),
            "iran_online": t.iran.online is True and t.iran.enabled is not False, "foreign_online": t.foreign.online is True and t.foreign.enabled is not False, "foreign_off": t.foreign.online is False,
            "protected": is_protected(t), "rtt": float(t.rtt_ms or 9999), "weak": ((t.record or {}).get("ux") or {}).get("grade") in ("poor", "bad"), "label": f"{t.name} ({t.iran.name} ⇄ {t.foreign.name})"}


def _views() -> list[dict]:
    with session() as db:
        return [_view(t) for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True)).order_by(Tunnel.name))
                if not is_standby(t) and not is_temp(t.name) and t.iran is not None and t.foreign is not None]


def _tell(level: str, text: str, ref: str) -> None:
    with session() as db:
        emit(db, level, "tunnels", text, ref)

    try:
        from . import telegram

        telegram.notice(text)          # (1.69.429: it was looked after; the Log has it)
    except Exception:
        log.warning("twin notice not sent", exc_info=True)


# ------------------------------------------------------------------ the carry and its end
def carry(p: dict, twin: dict, pairs: dict[int, int], why: str, conf: dict, hold: int | None = None, quiet: bool = False, move: str = "", head: str = "") -> bool:
    """Carry the users of the tunnel on to the tunnel of its twin: the detour's rules on the tunnel's own Iran server. True when at least one port is carried. `hold` / `quiet` (1.69.401): the drain of a
    node that is being updated holds them for a few minutes only and is an event, not a notice."""
    from . import detour, tunnels

    name, hold = p["name"], int(hold or hold_seconds(conf))
    away = twin.get("place") != p.get("place")
    ports, bad = detour.put_far(p["iran_id"], {"id": twin["iran_id"], "name": twin["iran_name"], "ip": twin["iran_host"]}, pairs, twin["name"], hold)

    if not ports:
        _RETRY[name] = time.time() + RETRY

        if _NOTE.get(name) != bad:
            _NOTE[name] = bad

            with session() as db:
                emit(db, "warn", "tunnels", f"Twin: the users of {p['label']} could not be carried on to {twin['name']} on {twin['iran_name']} ({bad}); tried again in a minute.", name)

        return False

    now = int(time.time())
    left = sorted(set(foreign_map(p["mapping"])) - set(ports))
    tunnels.HANDED.add(name)
    _NOTE.pop(name, None)
    _set_use(name, {"at": now, "server_id": p["iran_id"], "server": p["iran_name"], "twin": twin["name"], "to": twin["iran_name"], "to_id": twin["iran_id"], "foreign": p["foreign_name"],
                    "by": twin["foreign_name"], "ports": ports, "left": left, "away": away, "quiet": quiet})
    text = (f"Twin: {p['label']} " + (head if head else f"is drained ({why})" if quiet else f"is still cut and {move}" if move else f"is cut ({why})") + f" - its users (port{'s' if len(ports) > 1 else ''} {', '.join(str(x) for x in ports)}) are carried on inside Iran to {twin['name']} "
            f"({twin['iran_name']} ⇄ {twin['foreign_name']}), " + (f"a server of ANOTHER location ({twin.get('place')}): {p['place']} has no second server, so they leave through {twin.get('place')} meanwhile." if away
                                                                 else f"the other server of {p['place']}.")
            + (f" Port{'s' if len(left) > 1 else ''} {', '.join(str(x) for x in left)} lead{'' if len(left) > 1 else 's'} to an inbound that tunnel does not carry and stay{'' if len(left) > 1 else 's'} down." if left else "")
            + f" They go back by themselves when {name} has been up for {max(1, hold // 60)} minutes.")

    if quiet:
        with session() as db:
            emit(db, "info", "tunnels", text, name)

        return True

    _tell("warn", text, name)
    return True


DRAIN_HOLD = 180              # (1.69.401) a node that is updated: its users' NEW connections ride another server for this long after the tunnel is fine again


def drain(server_id: int, why: str) -> list[str]:
    """(1.69.401) A foreign server is about to restart its node (the nightly update: "its users drop for 10-20 s"): the NEW connections of the tunnels that end on it are carried on to another server first,
    for DRAIN_HOLD seconds - a user who is dropped by the restart connects again at once instead of failing until the node is back. The connections that are open on the node end with it, as before.
    Quiet (events, no notice). Returns the tunnels that were carried; nothing when the twin is switched off, the Doctor is off, or no other tunnel can take them. Never raises."""
    try:
        from . import actions, detour

        conf = _conf()

        if not conf.get("on", True) or actions.doctor_mode() == "off" or get_settings().read_only:
            return []

        views, now, use, far_now, done = _views(), int(time.time()), conf.get("use") or {}, detour.far_all(), []

        for p in views:
            if p["foreign_id"] != int(server_id) or p["state"] != "up" or p["protected"] or not p["iran_online"] or p["name"] in use:
                continue

            found = pick_twin(p, views, now, other=other_ok(conf))

            if found and not any(k[0] == p["iran_id"] for k in far_now) and carry(p, found[0], found[1], why, conf, hold=DRAIN_HOLD, quiet=True):
                done.append(p["name"])

        return done
    except Exception:
        log.exception("twin: the drain of server %s", server_id)
        return []


def _ended(conf: dict, views: list[dict] | None = None) -> None:
    """The carries that are over (the detour's job let their ports go, or another route took them): told once. And (1.69.402) the carry whose tunnel is not on its Iran server any more: its rules are taken
    off after GONE_AFTER seconds (not while a replacement runs: it deletes the tunnel and builds it again under its own name)."""
    from . import detour, replace, tunnels

    far_now = detour.far_all()

    for name, u in list((conf.get("use") or {}).items()):
        key = (int(u.get("server_id") or 0), str(u.get("twin") or ""))
        gone = False

        if far_now.get(key):
            tunnels.HANDED.add(name)          # (also after a restart of the panel)

            if views is None or not orphan(name, u, views) or replace.active():
                _GONE.pop(name, None)
                continue

            if time.time() - _GONE.setdefault(name, time.time()) < GONE_AFTER:
                continue

            try:
                detour.end_far(*key)
            except (SSHError, ValueError, RuntimeError) as e:
                log.warning("twin: the rules of %s on %s could not be taken off: %s", name, u.get("server"), str(e)[:120])
                continue

            gone = True

        _GONE.pop(name, None)
        _set_use(name, None)

        if gone:
            tunnels.HANDED.discard(name)

            with session() as db:
                emit(db, "info", "tunnels", f"Twin: {name} is not on {u.get('server')} any more (deleted, or moved to another server): the rules that carried its users on to {u.get('twin')} ({u.get('by')}) are off.", name)

            continue

        other = False

        try:
            from . import standby

            s = standby._view(name)["s"]
            other = bool(s and s.get("use")) or name in (st.get("farstandby").get("use") or {})
        except Exception:
            log.exception("twin: the standbys of %s could not be read", name)

        if not other:
            tunnels.HANDED.discard(name)

        mins = max(1, (int(time.time()) - int(u.get("at") or time.time())) // 60)
        text = f"Twin: the users of {name} are off {u.get('twin')} ({u.get('by')}) again after {mins} minute{'s' if mins != 1 else ''}. The connections that are open keep running until they end."

        if u.get("quiet"):
            with session() as db:
                emit(db, "info", "tunnels", text, name)
        else:
            _tell("ok", text, name)


def run() -> None:
    """The job (every 20 s): every tunnel that is down with its foreign server off - the twin that can carry it, the carry - and the carries that are over."""
    if jobs.stopping():
        return

    from . import actions, detour

    conf = _conf()
    on, auto = bool(conf.get("on", True)), actions.doctor_mode() != "off" and not get_settings().read_only
    use, now = conf.get("use") or {}, int(time.time())
    views = _views()

    if use or any(p["state"] == "down" for p in views):
        far_now = detour.far_all()

        for p in views:
            name = p["name"]
            u = use.get(name)
            routed = bool(u and far_now.get((int(u.get("server_id") or 0), str(u.get("twin") or ""))))

            if routed and u.get("quiet") and p["state"] == "down":          # (1.69.404) a short quiet carry - the drain of an update, the ride of one AI port - does not stand in the way of the real one
                routed = False

            if p["state"] != "down" and not routed:
                _NOTE.pop(name, None)
                _RETRY.pop(name, None)
                continue

            try:
                if routed and on and auto and now >= _RETRY.get(name, 0):          # (1.69.402) a carry that stands is looked at again: a better tunnel takes the users - their own location first
                    better = repick(p, u, views, now, other_ok(conf))

                    if better:
                        carry(p, better[0], better[1], "", conf, move=better[2])
                        continue

                found = None if routed else pick_twin(p, views, now, other=other_ok(conf))
                act, why = decide(p, found[0] if found else None, now=now, on=on, auto=auto, routed=routed, retry_at=_RETRY.get(name, 0), after=after_seconds(conf))

                if act == "carry":
                    carry(p, found[0], found[1], why, conf)
                elif act == "wait":
                    _NOTE.setdefault(name, why)
            except Exception:
                log.exception("twin: %s", name)

    try:
        _ended(_conf(), views)
    except Exception:
        log.exception("twin: the end of the turn")


# ------------------------------------------------------------------ what the API shows
def state() -> dict:
    """Every tunnel with the twin that would carry it now (and which ports), the carries that stand, the switch and the two times."""
    conf = _conf()
    views, now, use = _views(), int(time.time()), conf.get("use") or {}
    rows = []

    for p in views:
        found = pick_twin(p, views, now, other=other_ok(conf))
        left = sorted(set(foreign_map(p["mapping"])) - set(found[1])) if found else []
        rows.append({"tunnel": p["name"], "state": p["state"], "server": p["iran_name"], "foreign": p["foreign_name"], "place": p["place"], "foreign_off": bool(p["foreign_off"]),
                     "twin": found[0]["name"] if found else "", "twin_server": found[0]["iran_name"] if found else "", "twin_foreign": found[0]["foreign_name"] if found else "",
                     "away": bool(found and found[0].get("place") != p["place"]),
                     "ports": {str(a): b for a, b in found[1].items()} if found else {}, "left": left, "protected": bool(p["protected"]), "in_use": use.get(p["name"]), "note": _NOTE.get(p["name"], "")})

    return {"on": bool(conf.get("on", True)), "other": other_ok(conf), "after": after_seconds(conf), "hold_minutes": hold_seconds(conf) // 60, "tunnels": len(rows), "with_twin": sum(1 for r in rows if r["twin"]),
            "in_use": sum(1 for r in rows if r["in_use"]), "rows": rows}
