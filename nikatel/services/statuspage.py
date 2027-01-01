"""THE PUBLIC STATUS PAGE of the configs (1.69.369).

(The owner, 2026-12-22: "how can we make a live status page for the v2ray configs that shows their uptime, above all for those who say it cuts in and out?" - and, after the sample: "yes, build it".)

A customer who says "it keeps cutting" cannot be shown the panel. What the panel knows is exactly what answers him: the probe tests every config once a minute THROUGH the config from inside Iran, a
witness on another network confirms a failure, and the answers are in `config_samples`. This module turns them into one small document and puts it on a web server of the owner's, beside a page that
draws it:

  data.js      window.NK_STATUS = {at, tested, eta, hours, start, rev, configs: [{name, up, up24, up72, cells, marks, ms}], incidents: [{name, from, to, min}]}   - written every minute
  index.html   nikatel/statuspage.html as it is                                                                                      - written when it changed (a new version of the panel)
  vazirmatn-arabic.woff2, vazirmatn-latin.woff2   the font of the page (the two files the panel's own pages use)                   - written with the page; the page loads nothing from anywhere else

What goes out is the NAME of a config and numbers, nothing else: no address, no server, no tunnel, no port (`build` takes only names and counts, and a test reads the document for anything else).
The page is never served by the panel itself - the address of the panel stays the owner's.

OFF until the owner switches it on (`configure`): then the job writes over SSH with the reviewed action `web_put`, which takes a path under /var/www and one of the two file names only.
A page that is no longer fed must not stay green: the page itself stops saying "healthy" when its document is older than 15 minutes."""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import math
import re
import time
from pathlib import Path

from sqlalchemy import case, func, select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Config, ConfigSample, RepairCase, Server, Tunnel, TunnelCheck
from ..ssh import Node, SSHError, run_action
from . import custrep
from . import settings as st
from .events import emit

log = get_logger("statuspage")
EVERY = 60                   # the job: one document a minute, as the probe tests once a minute
HOURS = 72                   # the hours the document carries, one cell each
CUT_SECONDS = 300            # (1.69.370; the owner, 2026-12-22: "when it is yellow the customer thinks it is cut - no yellow for the small things he does not notice") a time without ONE passed test from
                             # which it is a cut: its hours red, and a line in the list ...
SHORT_SECONDS = 180          # ... and from which it is a short disturbance: its hours amber. Anything shorter - one or two missed tests, also several of them spread over an hour - is what a customer
                             # does not feel (his open connections go on) and leaves the hour healthy ...
PING_OVER = 3600             # (1.69.371; the owner, 2026-12-22: "show the ping in this part too", and of the two numbers he picked "the real delay of the route") the delay of a service = the
                             # mean round trip over the tunnel it rides, over the checks of this long that answered. It is NOT the time of the config test (a whole new connection: three round trips
                             # and more) - that number is three to six times this one and is what the apps show; the page says so in a line. A service that rides no tunnel of ours has none.
LOW_PCT = 85.0               # ... unless fewer than this share of the tests of the hour passed, however they were spread: that many misses he does feel.
                             # (1.69.369 counted failed tests by their distance in TIME - "five within 150 seconds of each other". The samples are not that regular: two of one round lie seconds apart, the
                             # next round up to two minutes later; every second test failing read as one long cut, and a real one was missed. A run is now what it is: failed tests with no passed one between.)
OPEN_SLACK = 180             # (1.69.374; the owner, 2026-12-22: "once its problem is solved do not show this red any more - yellow when its server is connected again; red only when the whole of that hour
                             # was cut, or when it is cut right now") a cut that is over colours its hours amber, one that still lasts red. It still lasts when no test passed after its last failed one;
                             # when the newest test of a config is not known, a last failed test this near to now is taken as "still failing".
ETA_LATEST = 900             # (1.69.438; the owner, 2027-01-01: "can it be agreed with the Doctor, so that it shows the time until it is back - and when he does not know, say: being looked at") a cut older than
                             # this gets no time: tried on the 51 cuts of seven days, the time given between the 3rd and the 10th minute held for eight of ten, after the 15th minute for one of two.
ETA_FEW = 8                  # fewer cuts that lasted longer than this one has by now: no time either
ETA_SHARE = 0.7              # the time by which this share of them was over
ETA_TIMES = 2                # a time that has passed is renewed once; after that the page says "being looked at"
ETA_MOST = 3600              # never a longer promise than this
PAGE = Path(__file__).resolve().parent.parent / "statuspage.html"
FONTS = {"vazirmatn-arabic.woff2": PAGE.parent / "web" / "fonts" / "vazirmatn-arabic-400-700.woff2", "vazirmatn-latin.woff2": PAGE.parent / "web" / "fonts" / "vazirmatn-latin-400-700.woff2"}          # the name beside the page -> the file of the panel
DIR_RE = r"/var/www/[A-Za-z0-9_-]{1,60}(/[A-Za-z0-9_-]{1,60}){0,3}"
HIDE_RE = r"[A-Za-z0-9*?_. -]{1,40}"
_ETA: dict = {}              # the times given for the cuts that last: config id (or "all") -> {"to": epoch, "n": how many were given}. A time once given stands still: counted anew every minute it would run away
_MEM: dict = {"ok_at": 0, "error": "", "bytes": 0, "configs": 0, "failing": False, "said": False}


# ------------------------------------------------------------------ pure
def conf(v: dict | None) -> dict:
    v = v or {}
    return {"on": bool(v.get("on")), "server_id": int(v.get("server_id") or 0), "dir": str(v.get("dir") or ""), "url": str(v.get("url") or ""),
            "hide": [str(x) for x in (v.get("hide") if isinstance(v.get("hide"), list) else ["Nikatel-bot*"])], "page_rev": str(v.get("page_rev") or "")}


def hidden(name: str, patterns: list[str]) -> bool:
    """Pure: is this config left off the page? (`*` and `?` as in a file name, letters of either case.)"""
    return any(fnmatch.fnmatchcase(name.lower(), p.lower()) for p in patterns)


def felt(first: int, last: int, step: int = EVERY) -> int:
    """Pure: what a customer felt of a run of failed tests - no test passed from the one at `first` to the one at `last`: 0 nothing, 1 a short disturbance, 2 a cut. The run is taken to last from its first
    failed test to a minute after its last one (the next test passed)."""
    secs = int(last) - int(first) + step
    return 2 if secs >= CUT_SECONDS else 1 if secs >= SHORT_SECONDS else 0


def rest(past: list[int], gone: int) -> int | None:
    """Pure: how many seconds a cut that has lasted `gone` seconds will still last, by the lengths of those that are over (`past`); None when too few of them lasted longer than this one has."""
    longer = sorted(d for d in past if d > gone)
    return longer[int(len(longer) * ETA_SHARE)] - gone if len(longer) >= ETA_FEW and gone <= ETA_LATEST else None


def rounded(secs: float) -> int:
    """Pure: up to the next five minutes, above half an hour to the next ten."""
    step = 300 if secs <= 1800 else 600
    return max(1, math.ceil(secs / step)) * step


def expect(memo: dict, key, start: int, now: int, past: list[int], rounds: int = 1) -> int | None:
    """When the cut `key` that began at `start` is expected to be over (epoch), None = not known. `rounds`: how many times the Doctor has to begin anew until all cut tunnels had their turn."""
    had = memo.get(key) or {"to": 0, "n": 0}

    if now < had["to"]:
        return had["to"]

    left = rest(past, now - start) if had["n"] < ETA_TIMES else None

    if left is None or rounded(left * rounds) > ETA_MOST:
        memo[key] = {"to": 0, "n": had["n"]}
        return None

    memo[key] = {"to": now + rounded(left * rounds), "n": had["n"] + 1}
    return memo[key]["to"]


def _pct(n: int, up: int) -> float | None:
    return round(100.0 * up / n, 2) if n else None


def build(now: int, configs: list[tuple[int, str, str]], hourly: dict, day: dict, runs: dict, hide: list[str], hours: int = HOURS, ms: dict | None = None, latest: dict | None = None) -> dict:
    """Pure: the document of the page (`cells`: the share of passed tests of each hour; `marks`: the colour of the hour - 0 healthy, 1 amber: a short disturbance, or a cut that is over, 2 red: not one test
    of the hour passed, or a cut that still lasts. `latest`: config id -> the time of its newest test (to know whether a cut is over). `configs`: (id, name,
    status); `hourly`: config id -> {start of the hour -> (tests, passed)}; `day`: config id -> (tests, passed) of the last 24 hours; `runs`: config id -> [(first, last)], the times of the first and the
    last test of every run of failed tests (no passed test between them); `ms`: config id -> the delay of its route in milliseconds (None or missing: not known). Only names and numbers leave this function."""
    start = (now // 3600 - hours + 1) * 3600
    items, incidents = [], []

    for cid, name, status in configs:
        if hidden(name, hide):
            continue

        mine = hourly.get(cid) or {}
        cells = [(_pct(*mine[h]) if h in mine else None) for h in range(start, start + hours * 3600, 3600)]
        hit: dict = {}          # the start of an hour -> 1 a short disturbance, 2 a cut

        for a, b in sorted(runs.get(cid) or []):
            level = felt(a, b)

            if not level or b < start:
                continue

            newest = (latest or {}).get(cid)
            going = level == 2 and b >= (int(newest) if newest else now - OPEN_SLACK)          # no test passed since its last failed one: the cut is still on
            paint = 2 if going else 1                                                          # (1.69.374) over = amber, however long it was; the list of cuts still tells it

            for h in range(max(a, start) // 3600 * 3600, b // 3600 * 3600 + 1, 3600):
                hit[h] = max(hit.get(h, 0), paint)

            if level == 2:
                incidents.append({"name": name, "from": int(a), "to": int(b) + EVERY, "min": max(1, round((b - a + EVERY) / 60))})

        marks = [None if c is None else 2 if c <= 0 else max(hit.get(h, 0), 1 if c < LOW_PCT else 0) for h, c in zip(range(start, start + hours * 3600, 3600), cells)]          # (an hour without one passed test is red for good)
        n72 = sum(v[0] for h, v in mine.items() if h >= start)
        u72 = sum(v[1] for h, v in mine.items() if h >= start)
        items.append({"name": name, "up": status != "down", "up24": _pct(*(day.get(cid) or (0, 0))), "up72": _pct(n72, u72), "cells": [None if c is None else round(c, 1) for c in cells], "marks": marks,
                      "ms": round(float(ms[cid])) if ms and ms.get(cid) else None})

    incidents.sort(key=lambda x: (-x["from"], x["name"]))
    return {"at": int(now), "hours": hours, "start": start, "configs": items, "incidents": incidents[:200]}


def text_of(doc: dict) -> str:
    return "window.NK_STATUS=" + json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + ";\n"


def page_rev() -> str:
    """The revision of the page and its font as they ship with this version of the panel ('' when the page is not there)."""
    try:
        h = hashlib.sha256(PAGE.read_bytes())
    except OSError:
        return ""

    for name, f in sorted(FONTS.items()):
        try:
            h.update(name.encode() + f.read_bytes())
        except OSError:
            pass

    return h.hexdigest()[:16]


REV_MARK = b"__PAGE_REV__"          # where the page carries its own revision (1.69.372)


def page_bytes() -> bytes:
    """The page as it is written: the template with its own revision in it. The document carries the revision of the page that is current (`rev`); a page that reads another one than its own - one that was
    open while the panel was updated, or one a browser kept (the web server sends no cache rule; the owner, 2026-12-22: "I updated but it does not show the ping") - loads itself again, once, past the cache."""
    return PAGE.read_bytes().replace(REV_MARK, page_rev().encode())


def _now() -> int:
    return int(time.time())


# ------------------------------------------------------------------ what the panel knows
def collect(now: int | None = None, hide: list[str] | None = None) -> dict:
    """The document as it would be written now (three grouped reads of the samples; nothing is asked of a server)."""
    now = int(now or _now())
    hide = conf(st.get("statuspage"))["hide"] if hide is None else hide
    start = (now // 3600 - HOURS + 1) * 3600
    passed = func.sum(case((ConfigSample.up.is_(True), 1), else_=0))
    hour = (ConfigSample.ts - ConfigSample.ts % 3600).label("h")
    hourly: dict = {}
    runs: dict = {}
    # the runs of failed tests, found by the database: every sample gets the number of PASSED tests of its config up to it; failed tests that share that number had no passed test between them
    upto = passed.over(partition_by=ConfigSample.config_id, order_by=(ConfigSample.ts, ConfigSample.id)).label("g")
    seen = select(ConfigSample.config_id.label("c"), ConfigSample.ts.label("ts"), ConfigSample.up.label("up"), upto).where(ConfigSample.ts >= start - 3600, ConfigSample.ts <= now).subquery()          # (an hour more: a run that began before the window)

    with session() as db:
        configs = [(c.id, c.name, c.status) for c in db.scalars(select(Config).where(Config.enabled.is_(True)).order_by(Config.name))]

        for cid, h, n, up in db.execute(select(ConfigSample.config_id, hour, func.count(), passed).where(ConfigSample.ts >= start, ConfigSample.ts <= now).group_by(ConfigSample.config_id, hour)):
            hourly.setdefault(cid, {})[int(h)] = (int(n), int(up or 0))

        day = {cid: (int(n), int(up or 0)) for cid, n, up in db.execute(select(ConfigSample.config_id, func.count(), passed).where(ConfigSample.ts > now - 86400, ConfigSample.ts <= now).group_by(ConfigSample.config_id))}

        for cid, a, b in db.execute(select(seen.c.c, func.min(seen.c.ts), func.max(seen.c.ts)).where(seen.c.up.is_(False)).group_by(seen.c.c, seen.c.g)):
            runs.setdefault(cid, []).append((int(a), int(b)))

        latest = {cid: int(t) for cid, t in db.execute(select(seen.c.c, func.max(seen.c.ts)).group_by(seen.c.c))}          # the newest test of each config: a run that ends there is a cut that still lasts

        # the delay of the route: which tunnel each config rides (the placement the Doctor itself uses; a config that cannot be placed for sure has no number) and the mean round trip of that tunnel
        from . import userq  # (here, not at the top: userq reads half the panel)

        cfgs, place = userq._placement(db)
        rtt = {tid: float(v) for tid, v in db.execute(select(TunnelCheck.tunnel_id, func.avg(TunnelCheck.rtt_ms)).where(TunnelCheck.ts > now - PING_OVER, TunnelCheck.ts <= now, TunnelCheck.ok.is_(True),
                                                                                                                 TunnelCheck.rtt_ms.is_not(None)).group_by(TunnelCheck.tunnel_id)) if v}
        ms = {c.id: rtt.get(place[c.name]["tunnel"]) for c in cfgs if c.name in place}
        past = [int(s) for s in db.scalars(select(RepairCase.secs).where(RepairCase.healed.is_(True), RepairCase.secs >= SHORT_SECONDS))]          # the Doctor's own record: how long his repairs took that healed
        tunnel_names = {tid: name for tid, name in db.execute(select(Tunnel.id, Tunnel.name))}

    doc = build(now, configs, hourly, day, runs, hide, ms=ms, latest=latest)
    doc["rev"] = page_rev()
    doc["ask"] = 1          # (1.69.439) this panel answers the reports of the customers (services/custrep.py)
    shown = [(cid, name, status) for cid, name, status in configs if not hidden(name, hide)]
    tested = max((latest[cid] for cid, _, _ in shown if cid in latest), default=0)

    if tested:          # (1.69.438) the newest test of any service shown: when Iran is cut from abroad no test comes back, every config keeps the state it had, and the page must not go on saying "healthy"
        doc["tested"] = tested

    _times(doc, now, shown, runs, latest, past, {c.name: (place.get(c.name) or {}).get("tunnel") for c in cfgs}, tunnel_names)
    return doc


def _times(doc: dict, now: int, shown: list, runs: dict, latest: dict, past: list[int], rides: dict, tunnel_names: dict) -> None:
    """(1.69.438) The expected end of every cut that lasts (`eta` of its config), and of the whole when half of the services or more are cut (`eta` of the document) - the latter only while the Doctor is
    repairing one of their tunnels. What is not known is not in the document."""
    ended = [b - a + EVERY for cid, _, _ in shown for a, b in runs.get(cid) or [] if b < latest.get(cid, 0) and b - a + EVERY >= SHORT_SECONDS]
    past = past + ended
    began = {cid: a for cid, _, status in shown if status == "down" for a, b in (runs.get(cid) or []) if b >= latest.get(cid, 0)}
    items = {c["name"]: c for c in doc["configs"]}

    for cid, name, _ in shown:
        to = expect(_ETA, cid, began[cid], now, past) if cid in began else None

        if to:
            items[name]["eta"] = to

    for key in [k for k in _ETA if k != "all" and k not in began]:
        del _ETA[key]

    if len(began) < 2 or len(began) * 2 < len(shown):
        _ETA.pop("all", None)
        return

    from . import autopilot  # (here, not at the top: autopilot reads most of the panel)

    cut = {tunnel_names.get(rides.get(name)) for cid, name, _ in shown if cid in began} - {None}

    if cut & set(autopilot.repairing_names()) or (_ETA.get("all") or {}).get("to", 0) > now:
        to = expect(_ETA, "all", sorted(began.values())[len(began) // 2], now, past, math.ceil(max(1, len(cut)) / autopilot.MAX_AUTO_REPAIRS))

        if to:
            doc["eta"] = to


def _server(server_id: int) -> dict | None:
    with session() as db:
        s = db.get(Server, int(server_id)) if server_id else None
        return None if s is None else {"id": s.id, "name": s.name, "host": s.host, "ssh_user": s.ssh_user, "ssh_port": s.ssh_port, "online": bool(s.online), "role": s.role, "enabled": bool(s.enabled)}


def _put(row: dict, path: str, data: bytes) -> str:
    out = run_action(Node(row["host"], row["ssh_user"], row["ssh_port"]), "web_put", {"PATH": path, "B64": base64.b64encode(data).decode()}, timeout=40)

    if "WROTE " not in out:
        raise SSHError("the file was not written: " + out.strip()[-120:])

    return out


def _say(level: str, text: str, ref: str) -> None:
    with session() as db:
        emit(db, level, "configs", text, ref)


def _failed(why: str, ref: str) -> None:
    _MEM["error"] = why[:200]

    if not _MEM["failing"]:          # told once, when it starts
        _MEM["failing"] = True
        _say("warn", f"The status page could not be written: {why[:160]}. The page itself says so to its visitors after 15 minutes.", ref)


# ------------------------------------------------------------------ the job
def run() -> None:
    """Every minute: the document (and, when it changed, the page) to the web server. Nothing when the page is off."""
    if jobs.stopping():
        return

    c = conf(st.get("statuspage"))

    if not c["on"] or get_settings().read_only:
        return

    row = _server(c["server_id"])

    if row is None or not row["enabled"]:
        return _failed("its web server is not among the servers any more", "statuspage")

    if not row["online"]:
        return _failed(f"{row['name']} does not answer", row["name"])

    try:
        rev = page_rev()

        if rev and rev != c["page_rev"]:
            _put(row, c["dir"] + "/index.html", page_bytes())

            for name, f in sorted(FONTS.items()):
                if f.is_file():
                    _put(row, c["dir"] + "/" + name, f.read_bytes())

            st.put("statuspage", {"page_rev": rev})

        doc = collect()
        data = text_of(doc).encode("utf-8")
        custrep.take(_put(row, c["dir"] + "/data.js", data))          # (1.69.439) the write brings back what the customers reported
        answers = custrep.fresh()

        if answers is not None:
            _put(row, c["dir"] + "/" + custrep.FILE, answers)
            custrep.written(answers)
    except (SSHError, ValueError, OSError) as e:
        return _failed(str(e), row["name"])

    was_failing, _MEM["failing"], _MEM["error"] = _MEM["failing"], False, ""
    _MEM.update(ok_at=_now(), bytes=len(data), configs=len(doc["configs"]))

    if was_failing:
        _say("ok", "The status page is written again.", row["name"])
    elif not _MEM["said"]:
        _say("info", f"The status page is published on {row['name']}" + (f": {c['url']}" if c["url"] else "") + f" ({len(doc['configs'])} configs, one document a minute).", row["name"])

    _MEM["said"] = True


# ------------------------------------------------------------------ what the API shows and takes
def state() -> dict:
    c = conf(st.get("statuspage"))
    row = _server(c["server_id"])
    return {**{k: c[k] for k in ("on", "server_id", "dir", "url", "hide")}, "server": row["name"] if row else "", "page_current": bool(c["page_rev"]) and c["page_rev"] == page_rev(),
            "written_at": _MEM["ok_at"], "bytes": _MEM["bytes"], "configs": _MEM["configs"], "error": _MEM["error"], "hours": HOURS}


def configure(on: bool | None = None, server_id: int | None = None, dir: str | None = None, url: str | None = None, hide: list[str] | None = None) -> dict:
    """The owner's switch and where the page lives. ValueError for a place that makes no sense. A new place gets the page again at the next minute."""
    cur = conf(st.get("statuspage"))
    new = {"on": cur["on"] if on is None else bool(on), "server_id": cur["server_id"] if server_id is None else int(server_id), "dir": cur["dir"] if dir is None else str(dir).rstrip("/"),
           "url": cur["url"] if url is None else str(url).strip(), "hide": cur["hide"] if hide is None else [str(x).strip() for x in hide if str(x).strip()]}

    if new["dir"] and not re.fullmatch(DIR_RE, new["dir"]):
        raise ValueError("the folder must be under /var/www, at most four folders deep, with letters, digits, - and _ only (for example /var/www/site/status)")

    if new["url"] and not re.fullmatch(r"https://[A-Za-z0-9.-]{3,120}(/[A-Za-z0-9._~/-]{0,120})?", new["url"]):
        raise ValueError("the address of the page must start with https:// and hold no question mark")

    if len(new["hide"]) > 20 or any(not re.fullmatch(HIDE_RE, p) for p in new["hide"]):
        raise ValueError("hide: at most 20 names or patterns (letters, digits, space, - _ . and the wildcards * ?)")

    if new["server_id"]:
        row = _server(new["server_id"])

        if row is None:
            raise ValueError("there is no server with this id")

        if row["role"] == "iran":
            raise ValueError("the page is served from a server abroad, not from an Iran server")

    if new["on"] and not (new["server_id"] and new["dir"]):
        raise ValueError("to switch the page on, give the web server (server_id) and the folder (dir)")

    if (new["server_id"], new["dir"]) != (cur["server_id"], cur["dir"]):
        new["page_rev"] = ""          # another place: the page goes there too
        _MEM["said"] = False

    st.put("statuspage", new)
    return state()
