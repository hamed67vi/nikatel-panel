"""What the CUSTOMERS report on the status page, looked at by the Doctor (1.69.439).

The owner, 2027-01-01: "when five people or more reported a config, let the report go to the Doctor; he looks whether it is slow or cut, and takes the operator and the app into account". The web server of the status page
(services/statuspage.py) keeps the reports: who, which service, cut or slow, over which operator, with which app. When enough people reported one service it writes `ask.state` beside the page - counts only, never a
person - and the next write of the document brings that file back in the same connection (`ssh.ACTIONS["web_put"]`: a line `ASK <base64>`). Here:

  parse    only known shapes pass: the name of a config of this panel, small numbers, short keys;
  look     one speed test of that config on the probe (25 MB down, as a customer would), its tests of the last two hours and its ping against its own week (`userq.config_issue`), whether its tunnel is being repaired now,
           and the colour of the two big mobile operators on the Arvan radar (their data centres, not the phones). When the config is not fine the Doctor's own look at its tunnel starts (`userq._investigate_later`): what he
           does then follows his own rules, nothing is moved or rebuilt because of a report;
  answer   one line per service in `answer.state` beside the page: a code and a few numbers, no server, no tunnel, no address. Neither file is served by the web server.

One look at a time, one per service in half an hour, and the speed test only when the day's budget of tests, the Doctor's mode and the state of the whole system allow it (else the answer comes from what is known)."""
from __future__ import annotations

import base64
import binascii
import json
import re
import threading
import time

from sqlalchemy import select

from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Config, ConfigSample, Tunnel
from .events import emit

log = get_logger("custrep")
FILE = "answer.state"
GAP = 1800                   # a service that was looked at is not looked at again before this many seconds
KEEP = 7200                  # an answer stays in the file this long
MOST = 20                    # services in one question
_LOCK = threading.Lock()
_MEM: dict = {"answers": {}, "busy": False, "written": ""}
OPERATORS = {"mci": "mci", "irancell": "mtn"}          # the radar's key -> the key of the report


def parse(out: str) -> dict[str, dict]:
    """Pure: {service: {"id", "cut", "slow"}} of the line `ASK <base64>` in the answer of the web server; {} for anything that is not exactly that."""
    m = re.search(r"^ASK ([A-Za-z0-9+/=]{4,12000})\s*$", out or "", re.MULTILINE)

    if not m:
        return {}

    try:
        ask = json.loads(base64.b64decode(m[1], validate=True))["ask"]
        rows = {}

        for name, v in list(ask.items())[:MOST]:
            num = {k: v[k] for k in ("id", "cut", "slow")}

            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,39}", name) and all(type(x) is int and 0 <= x < 2**33 for x in num.values()):
                rows[name] = num

        return rows
    except (ValueError, KeyError, TypeError, AttributeError, binascii.Error):
        return {}


def due(asks: dict[str, dict], answers: dict[str, dict], now: int) -> tuple[list[str], dict[str, dict]]:
    """Pure: (the services to look at now, the answers that serve again: the same service was looked at a moment ago, so its new question gets that answer)."""
    todo, again = [], {}

    for name, a in asks.items():
        had = answers.get(name)

        if had and had["id"] == a["id"]:
            continue

        if had and now - had["at"] < GAP:
            again[name] = {**had, "id": a["id"]}
        else:
            todo.append(name)

    return todo, again


def code_of(issue: str, repairing: bool) -> str:
    """Pure: down | repair | slow | weak | ok | unknown, from the issue `userq.config_issue` names."""
    if repairing:
        return "repair"

    return {"down": "down", "slow_speed": "slow", "unstable": "weak", "slow_ping": "weak", "jumpy": "weak", "good": "ok"}.get(issue, "unknown")


def _test(cid: int, status: str) -> bool:
    """One speed test on the probe; False when it may not or could not be made."""
    from . import actions, autopilot, configs, testbudget

    if status != "up" or get_settings().read_only or actions.doctor_mode() == "off" or autopilot.quiet_now() or not testbudget.allow("users"):
        return False

    try:
        configs.speedtest(cid)
        testbudget.spend(configs.SPEEDTEST_BYTES, "customer-report")
        return True
    except (RuntimeError, ValueError, LookupError) as e:
        log.info("the speed test after the reports of customers could not be made: %s", str(e)[:120])
        return False


def look(name: str) -> dict:
    """The Doctor's look at one service: {"k", "down", "usual", "tun" (his look at the tunnel was started), "ops"}."""
    from . import autopilot, radar, userq

    with session() as db:
        c = db.scalars(select(Config).where(Config.name == name, Config.enabled.is_(True))).first()

        if c is None:
            return {"k": "unknown"}

        cid, status = c.id, c.status
        tid = (userq._placement(db)[1].get(name) or {}).get("tunnel")
        t = db.get(Tunnel, tid) if tid else None
        tunnel, built = (t.name, int(t.created_at or 0)) if t is not None else ("", 0)

    tested = _test(cid, status)
    now = int(time.time())

    with session() as db:
        c = db.get(Config, cid)
        samples = [(r[0], bool(r[1]), r[2]) for r in db.execute(select(ConfigSample.ts, ConfigSample.up, ConfigSample.ping_ms).where(ConfigSample.config_id == cid, ConfigSample.ts >= now - userq.RECENT))]
        speed = userq._speed_of(c, now, built)
        issue = userq.config_issue(c.status, now - int(c.status_since or now), userq.config_stats(samples, now, userq._ref_ping(db, c, now)), {**speed, "confirmed": True} if speed and tested else speed)[0]
        down = round(float(c.down_mbps)) if tested and c.down_mbps is not None else None

    k = code_of("down" if c.status == "down" else issue, bool(tunnel) and tunnel in autopilot.repairing_names())

    woken = k in ("slow", "weak", "down") and bool(tid)

    if woken:
        userq._investigate_later(tid)          # his own look at the tunnel; his own rules say what follows

    try:
        ops = {OPERATORS[r["key"]]: r["state"] for r in radar.fetch().get("rows") or [] if r.get("key") in OPERATORS and r.get("state") in ("ok", "warn", "bad")}
    except (OSError, ValueError, KeyError, RuntimeError):          # an outside page: never a reason to give no answer
        ops = {}

    return {"k": k, "down": down, "usual": round(speed["ref"]) if speed and tested else None, "tun": int(woken), "ops": ops}


def _work(names: list[str], asks: dict[str, dict]) -> None:
    try:
        for name in names:
            try:
                r = look(name)
            except Exception:
                log.exception("the look after the reports of customers failed: %s", name)
                r = {"k": "unknown"}

            with _LOCK:
                _MEM["answers"][name] = {"id": asks[name]["id"], "at": int(time.time()), **r}

            if r["k"] != "unknown":
                with session() as db:
                    emit(db, "info", "configs", f"Customers reported {name} on the status page ({asks[name]['cut']} cut, {asks[name]['slow']} slow). The Doctor looked: {r['k']}"
                         + (f", {r['down']} Mb/s" if r.get("down") is not None else "") + ".", name)
    finally:
        with _LOCK:
            _MEM["busy"] = False


def _spawn(names: list[str], asks: dict[str, dict]) -> None:
    threading.Thread(target=_work, args=(names, asks), name="customer-reports", daemon=True).start()


def take(out: str) -> None:
    """What the web server gave back with the last write. Returns at once: the look runs beside."""
    asks, now = parse(out), int(time.time())

    if not asks:
        return

    with _LOCK:
        todo, again = due(asks, _MEM["answers"], now)
        _MEM["answers"].update(again)

        if not todo or _MEM["busy"]:
            return

        _MEM["busy"] = True

    _spawn(todo, asks)


def fresh() -> bytes | None:
    """The answers for the web server, None when it has them already."""
    now = int(time.time())

    with _LOCK:
        _MEM["answers"] = {k: v for k, v in _MEM["answers"].items() if now - v["at"] < KEEP}
        text = json.dumps({"answer": _MEM["answers"]}, separators=(",", ":"), sort_keys=True)
        return None if text == _MEM["written"] or (not _MEM["answers"] and not _MEM["written"]) else text.encode()


def written(data: bytes) -> None:
    with _LOCK:
        _MEM["written"] = data.decode()
