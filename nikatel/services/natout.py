"""The outbounds of the national doors (1.69.454): while Iran is cut off from the world, the doors on some of our Iran servers (the unit nikatel-melidoor, a plain Xray) leave through servers of other sellers that still have
a way abroad. This module shows each of them and lets the owner add, switch off and take away one.

The owner, 2027-01-02, translated: "put Outbound in the Network section, very simple ... I add an outbound and the rest comes by itself; no speed test; show live how much it carries, its volume and whether it is connected;
and above all it switches by itself: when one is cut another takes its place, or it balances the load between them".

How it works, and why nothing here costs volume:
  * the CHOICE is made by the Xray of the door, not by the panel: its observatory asks every outbound every 20 seconds, and its balancer takes the quickest living one (`switch`, leastPing) or every living one in turn
    (`share`, roundRobin). The panel being off or unable to reach Iran changes nothing for the customers. When none lives, the door falls back on our own slow DNS line (the outbounds d-*).
  * the numbers are READ from the same Xray (its metrics page on 127.0.0.1): alive or not, and the bytes each outbound carried. No test is made. The bandwidth shown is what the customers use; `peak` is the most that was seen.
  * an outbound that is added is tried once on the side first (one tiny request); when no door reaches abroad through it, nothing is changed. What belongs to another seller carries our own encrypted line inside.
  * an outbound that is off keeps its settings on the door under the tag z-N (the balancer and the observatory look at e-* only). The links are never kept in the panel nor shown.
  * the doors may be closed from abroad: then they are reached through `way` (a SOCKS address on the panel's own host). Only this module goes that way: it is far too thin for the other jobs (ssh.run_way)."""
from __future__ import annotations

import base64
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from ..db import session
from ..log import get_logger
from ..models import Server
from ..ssh import Node, SSHError, run_action, run_script, run_way
from . import gateway
from . import settings as st
from .events import emit

log = get_logger("natout")
EVERY = 60                 # seconds between two looks of the job (a page that is open looks every LIVE seconds)
LIVE = 4
SUB_EVERY = 600            # seconds between two reads of the volume of a subscription
CUT_LOOKS = 2              # so many looks of the job in a row before a cut is told
TEHRAN = 12600
KEY = re.compile(r"[A-Za-z0-9.:\-]{3,80}:\d{1,5}")
_LOCK = threading.RLock()
_LOOK: dict[int, dict] = {}        # server id -> {at, data, err, bps {key: bits a second}}
_USE: dict | None = None           # what was counted (settings natout.use), kept here between two saves
_BUSY: dict = {}                   # the change that runs now, or how the last one ended
_ON = threading.Event()            # a look is running


# ------------------------------------------------------------------ pure
def flat(ob: dict) -> dict:
    """Pure: an outbound of gateway.outbound_from_uri in the short form the newest Xray wants (address, port and id straight in `settings`; `vnext` and `servers` are gone there)."""
    s = ob["settings"]

    if "vnext" in s:
        v = s["vnext"][0]
        u = {k: x for k, x in v["users"][0].items() if k in ("id", "encryption", "flow", "security")}
        s = {"address": v["address"], "port": v["port"], **u}
    elif "servers" in s:
        s = {k: x for k, x in s["servers"][0].items() if k != "level"}

    return {**ob, "settings": s}


def key_of(ob: dict) -> str:
    return f"{ob['settings']['address']}:{ob['settings']['port']}"


def rates(old: dict | None, new: dict) -> dict[str, float]:
    """Pure: bits a second of every outbound between two looks at one door (the counters start at 0 again when the door restarts)."""
    dt = new["t"] - old["t"] if old else 0

    if dt < 1 or dt > 900:
        return {}

    out = {}

    for k, x in new["outs"].items():
        p = old["outs"].get(k)

        if p:
            a, b = p["down"] + p["up"], x["down"] + x["up"]
            out[k] = max(0, b - a if b >= a else b) * 8 / dt

    return out


def count(use: dict, sid: int, data: dict, day: str) -> None:
    """Pure: the bytes one look adds to what was counted for every outbound (today and altogether)."""
    for k, x in data["outs"].items():
        u = use.setdefault(k, {})
        now = x["down"] + x["up"]
        was = (u.setdefault("raw", {})).get(str(sid), 0)
        d = now - was if now >= was else now
        u["raw"][str(sid)] = now

        if u.get("day") != day:
            u.update(day=day, today=0, peak=0, peak_at=0)

        u["today"] = u.get("today", 0) + d
        u["total"] = u.get("total", 0) + d


def merge(looks: dict[int, dict]) -> dict[str, dict]:
    """Pure: {address: {on, ok True | False | None, seen {server id: ok}, ms, bps}} over every door. `ok` is None while nobody could say."""
    out: dict[str, dict] = {}

    for sid, lk in looks.items():
        for k, x in ((lk.get("data") or {}).get("outs") or {}).items():
            o = out.setdefault(k, {"on": False, "seen": {}, "ms": 0, "bps": 0.0})
            o["on"] = o["on"] or x["on"]
            o["bps"] += (lk.get("bps") or {}).get(k, 0)

            if not lk.get("err"):
                o["seen"][sid] = x["ok"] if x["on"] else None

                if x["ms"]:
                    o["ms"] = min(o["ms"] or x["ms"], x["ms"])

    for o in out.values():
        said = [v for v in o["seen"].values() if v is not None]
        o["ok"] = any(said) if said else None

    return out


def volume(head: str) -> dict | None:
    """Pure: the header `subscription-userinfo` of a subscription -> {used, total, expire}."""
    d = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", str(head or ""))}
    return {"used": d.get("upload", 0) + d.get("download", 0), "total": d.get("total", 0), "expire": d.get("expire", 0)} if d.get("total") else None


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + TEHRAN))


# ------------------------------------------------------------------ the doors
def _doors() -> list[dict]:
    ids = [int(i) for i in st.get("natout").get("servers") or []]

    with session() as db:
        rows = {s.id: s for s in db.query(Server).filter(Server.id.in_(ids))} if ids else {}
        return [{"id": i, "name": rows[i].name, "online": bool(rows[i].online), "node": Node(rows[i].host, rows[i].ssh_user or "root", rows[i].ssh_port or 22)} for i in ids if i in rows]


def _call(door: dict, name: str, params: dict | None = None, action: bool = False, timeout: int = 30) -> dict:
    way = str(st.get("natout").get("way") or "")

    if way and not door["online"]:
        out = run_way(door["node"], way, name, params, action=action, timeout=timeout)
    else:
        out = (run_action if action else run_script)(door["node"], name, params, timeout=timeout)

    m = re.search(r"^NATOUT (\{.*\})\s*$", out, re.MULTILINE)

    if not m:
        raise SSHError("the door gave no answer")

    return json.loads(m.group(1))


def _act(door: dict, timeout: int = 110, **what) -> dict:
    try:
        return _call(door, "natout_do", {"B64": base64.b64encode(json.dumps(what).encode()).decode()}, action=True, timeout=timeout)
    except (SSHError, ValueError) as e:
        return {"err": str(e)[:160]}


def _use() -> dict:
    global _USE

    if _USE is None:
        _USE = dict(st.get("natout").get("use") or {})

    return _USE


def _take(door: dict) -> None:
    sid = door["id"]
    err, data = "", None

    try:
        data = _call(door, "natout_look")
        err = str(data.get("err") or "")
    except (SSHError, ValueError) as e:
        err = str(e)[:160]

    with _LOCK:
        old = _LOOK.get(sid) or {}

        if err or data is None:
            _LOOK[sid] = {**old, "err": err, "bps": {}}
            return

        _LOOK[sid] = {"at": int(time.time()), "data": data, "err": "", "bps": rates(old.get("data"), data)}
        count(_use(), sid, data, _today())


def look() -> None:
    """One look at every door, all at the same moment; a second caller does not start another one."""
    if _ON.is_set():
        return

    _ON.set()

    try:
        doors = _doors()

        if doors:
            with ThreadPoolExecutor(len(doors)) as ex:
                list(ex.map(_take, doors))

        with _LOCK:
            for i in set(_LOOK) - {d["id"] for d in doors}:
                _LOOK.pop(i)

            for k, o in merge(_LOOK).items():
                u = _use().setdefault(k, {})

                if o["bps"] > u.get("peak", 0):
                    u["peak"], u["peak_at"] = round(o["bps"]), int(time.time())
                if o["bps"] > u.get("best", 0):
                    u["best"] = round(o["bps"])
    finally:
        _ON.clear()


def _later(fn, *a) -> None:
    threading.Thread(target=fn, args=a, daemon=True, name="natout").start()


# ------------------------------------------------------------------ what the page shows
def state(fresh: bool = True) -> dict:
    """What the page shows; it never waits for Iran: when the last look is old, a new one starts beside it and the next question of the page gets it."""
    cfg = st.get("natout")
    doors = _doors()
    now = int(time.time())

    with _LOCK:
        newest = max([x.get("at", 0) for x in _LOOK.values()] + [0])

        if fresh and doors and not _ON.is_set() and now - newest >= LIVE and not _BUSY.get("on"):
            _later(look)

        names, use = cfg.get("names") or {}, _use()
        outs = []

        for k, o in merge(_LOOK).items():
            n, u = names.get(k) or {}, use.get(k) or {}
            v = u.get("vol") or ({"used": u.get("total", 0), "total": int(float(n["gb"]) * 1024 ** 3)} if n.get("gb") else None)
            outs.append({"key": k, "no": n.get("no", 0), "name": n.get("name") or "", "on": o["on"], "ok": o["ok"], "ms": o["ms"], "bps": round(o["bps"]), "seen": [{"server": d["name"], "ok": o["seen"].get(d["id"])} for d in doors],
                         "today": u.get("today", 0) if u.get("day") == _today() else 0, "total": u.get("total", 0), "peak": u.get("peak", 0) if u.get("day") == _today() else 0, "best": u.get("best", 0),
                         "volume": {"used": v["used"], "total": v["total"], "expire": v.get("expire", 0)} if v else None, "has_sub": bool(n.get("sub")), "gb": n.get("gb") or 0, "cut_at": u.get("cut_at", 0)})

        good = [x["data"] for x in _LOOK.values() if x.get("data") and not x.get("err")]
        return {"doors": [{"id": d["id"], "name": d["name"], "error": (_LOOK.get(d["id"]) or {}).get("err", ""), "at": (_LOOK.get(d["id"]) or {}).get("at", 0)} for d in doors],
                "outs": sorted(outs, key=lambda o: (o["no"] or 999, o["key"])), "mode": next((g["mode"] for g in good if g["mode"]), cfg.get("mode") or "switch"), "bps": sum(o["bps"] for o in outs),
                "backup": any(g["back"][0] for g in good) if good else None, "at": newest, "now": now, "busy": dict(_BUSY)}


def _number(keys) -> None:
    """Every outbound keeps the number it got first."""
    names = dict(st.get("natout").get("names") or {})
    new = [k for k in keys if k not in names or not names[k].get("no")]

    for k in new:
        names[k] = {**(names.get(k) or {}), "no": max([int(n.get("no") or 0) for n in names.values()] + [0]) + 1}

    if new:
        st.put("natout", {"names": names})


def title(k: str) -> str:
    n = (st.get("natout").get("names") or {}).get(k) or {}
    return n.get("name") or (f"Outbound {n['no']}" if n.get("no") else k)


def _volumes(now: int) -> None:
    for k, n in (st.get("natout").get("names") or {}).items():
        u = _use().setdefault(k, {})

        if not n.get("sub") or now - u.get("vol_try", 0) < SUB_EVERY:
            continue

        u["vol_try"] = now

        try:
            with urllib.request.urlopen(urllib.request.Request(n["sub"], headers={"User-Agent": "v2rayNG/1.10.0"}), timeout=15) as r:      # (http(s) only, checked when it was saved)
                v = volume(r.headers.get("subscription-userinfo", ""))
        except (OSError, ValueError, urllib.error.URLError) as e:
            log.info("the volume of %s could not be read: %s", k, str(e)[:80])
            continue

        if v:
            with _LOCK:
                u["vol"] = {**v, "at": now}


def run() -> None:
    """The job: one look a minute, what was counted is saved, a cut and a return are written into the log."""
    if not st.get("natout").get("servers"):
        return

    look()
    now = int(time.time())

    with _LOCK:
        seen = merge(_LOOK)

    _number(seen)
    _volumes(now)

    for k, o in seen.items():
        u = _use().setdefault(k, {})

        if not o["on"] or o["ok"] is None:
            u["bad"] = 0
            u["cut_at"] = 0 if not o["on"] else u.get("cut_at", 0)
        elif not o["ok"]:
            u["bad"] = u.get("bad", 0) + 1

            if u["bad"] == CUT_LOOKS and not u.get("cut_at"):
                u["cut_at"] = now
                _say("warn", f"{title(k)} ({k}) is cut; the others carry the customers.")
        else:
            u["bad"] = 0

            if u.get("cut_at"):
                u["cut_at"] = 0
                _say("ok", f"{title(k)} ({k}) is connected again.")

    with _LOCK:
        st.put("natout", {"use": json.loads(json.dumps(_use()))})


def _say(level: str, text: str) -> None:
    with session() as db:
        emit(db, level, "tunnels", text)


# ------------------------------------------------------------------ changes
def _start(what: str, fn, *a) -> dict:
    with _LOCK:
        if _BUSY.get("on"):
            raise ValueError("another change is still running")

        _BUSY.clear()
        _BUSY.update(on=True, what=what, error="", at=int(time.time()))

    def go():
        err = ""

        try:
            err = fn(*a) or ""
        except Exception as e:  # noqa: BLE001 - whatever went wrong is said on the page, the next change must be able to start
            log.warning("%s: %s", what, str(e)[:200])
            err = str(e)[:200]

        try:
            look()
        finally:
            with _LOCK:
                _BUSY.update(on=False, error=err, at=int(time.time()))

    _later(go)
    return {"ok": True}


def _need() -> list[dict]:
    doors = _doors()

    if not doors:
        raise ValueError("no door is chosen yet")

    return doors


def _each(doors: list[dict], **what) -> str:
    """The same change on every door, one after the other (one of them always carries the customers while the other restarts). Returns what went wrong, '' = all well."""
    bad = []

    for d in doors:
        r = _act(d, **what)

        if r.get("err"):
            bad.append(f"{d['name']}: {r['err']}")

            if "put back" in r["err"] or "refused" in r["err"]:          # (the change itself is bad, not the way to this door: the other door keeps carrying the customers untouched)
                break

    return " · ".join(bad)


def add(link: str, name: str = "", gb: float = 0, sub: str = "") -> dict:
    doors = _need()
    ob = flat(gateway.outbound_from_uri(link, "x"))
    host = ob["settings"]["address"]

    try:          # (the doors may have no name service while Iran is closed: they get the address itself)
        ob["settings"]["address"] = socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
    except OSError:
        raise ValueError(f"the name {host} has no address") from None

    k, sub = key_of(ob), _sub(sub)
    return _start(f"Adding {name or k}", _add, doors, ob, k, name.strip(), gb, sub)


def _add(doors: list[dict], ob: dict, k: str, name: str, gb: float, sub: str) -> str:
    with ThreadPoolExecutor(len(doors)) as ex:
        tried = list(ex.map(lambda d: _act(d, 80, do="try", out=ob), doors))

    if not any(r.get("ok") for r in tried):
        why = next((r["err"] for r in tried if r.get("err")), "")
        return "Not added: it does not reach abroad from any door" + (f" ({why})" if why else "")

    err = _each(doors, do="add", out=ob)

    if len([x for x in err.split(" · ") if x]) >= len(doors) or (err.startswith(f"{doors[0]['name']}: ") and ("put back" in err or "refused" in err)):          # (no door took it)
        return err

    _number([k])
    _keep(k, name=name or None, gb=gb or None, sub=sub or None)
    _say("info", f"{title(k)} ({k}) was added to the national outbounds.")
    return err


def _sub(link: str) -> str:
    link = str(link or "").strip()

    if link and not re.match(r"^https?://[^\s]+$", link):
        raise ValueError("the subscription link must start with http:// or https://")

    return link


def _known(k: str) -> None:
    """Refuse a key that no door has (nothing is asked of a door for it). While no door has been read yet the key is let through: the door itself answers."""
    with _LOCK:
        m = merge(_LOOK)

    if not KEY.fullmatch(k) or (m and k not in m):
        raise ValueError("no such outbound")


def edit(k: str, name: str | None = None, gb: float | None = None, sub: str | None = None) -> dict:
    _known(k)
    return _keep(k, name, gb, sub)


def _keep(k: str, name: str | None = None, gb: float | None = None, sub: str | None = None) -> dict:
    names = dict(st.get("natout").get("names") or {})
    n = dict(names.get(k) or {})

    if name is not None:
        n["name"] = name.strip()[:40]
    if gb is not None:
        n["gb"] = max(0.0, float(gb))
    if sub is not None:
        n["sub"] = _sub(sub)

        with _LOCK:
            u = _use().setdefault(k, {})
            u["vol_try"] = 0
            u.pop("vol", None)

    names[k] = n
    st.put("natout", {"names": names})
    return {"ok": True}


def _last_one(k: str) -> bool:
    with _LOCK:
        m = merge(_LOOK)

    return bool(m.get(k, {}).get("ok")) and not any(o["ok"] and o["on"] for x, o in m.items() if x != k)


def switch(k: str, on: bool) -> dict:
    doors = _need()

    _known(k)
    if not on and _last_one(k):
        raise ValueError("this is the only connected outbound: add another one first")

    return _start(("Switching on " if on else "Switching off ") + title(k), lambda: _each(doors, do="on" if on else "off", key=k))


def drop(k: str) -> dict:
    doors = _need()

    _known(k)
    if _last_one(k):
        raise ValueError("this is the only connected outbound: add another one first")

    def go() -> str:
        who = title(k)
        err = _each(doors, do="drop", key=k)

        if not err:
            names = dict(st.get("natout").get("names") or {})
            names.pop(k, None)
            st.put("natout", {"names": names})

            with _LOCK:
                _use().pop(k, None)

            _say("info", f"{who} ({k}) was removed from the national outbounds.")

        return err

    return _start(f"Removing {title(k)}", go)


def set_mode(mode: str) -> dict:
    doors = _need()

    def go() -> str:
        err = _each(doors, do=mode)

        if not err:
            st.put("natout", {"mode": mode})
            _say("info", "National outbounds: " + ("the load is shared between the connected ones." if mode == "share" else "the quickest connected one carries the customers."))

        return err

    return _start("Changing the way they are used", go)


def setup(server_ids: list[int], way: str) -> dict:
    """Which Iran servers are the doors, and the SOCKS address they are reached through while they are closed from abroad ('' = none). The doors get their numbers page (one restart) if they do not have it."""
    if way and not re.fullmatch(r"127\.0\.0\.1:\d{2,5}", way):
        raise ValueError("the way in must be an address on this host: 127.0.0.1:port")

    with session() as db:
        have = {s.id for s in db.query(Server).filter(Server.id.in_(server_ids), Server.role == "iran")}

    if set(server_ids) - have:
        raise ValueError("a door must be one of your Iran servers")

    st.put("natout", {"servers": list(dict.fromkeys(server_ids)), "way": way})
    doors = _doors()
    return _start("Preparing the doors", lambda: _each(doors, do="ready")) if doors else {"ok": True}
