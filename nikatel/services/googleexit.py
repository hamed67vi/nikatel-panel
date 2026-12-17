"""The exit of the Google AI sites (1.69.358). Google decides by the address a request comes from whether Flow, Gemini, NotebookLM and AI Studio may be used, and an address that carries customers in Iran is taken for Iran after
about a week: on 2026-12-17 only the three newest of eighteen exits were accepted, both WARP exits of the AI configs were refused, and every server WITHOUT customers was accepted. So the AI configs send these sites - and nothing
else - out through a small exit on a server that carries no customers (its own Xray there, `nikatel-gexit`; the core of the nodes has the rule).

(The owner, 2026-12-17: "don't you have an idea to make it permanent?") No address is good for ever, so this job asks and acts:

  the question  the notebook site of Google answers 200 to an address it accepts and sends the others to "location=unsupported", or says 403 - without a sign-in and with next to no bytes (`gexit_look`, from each address of the
                exit's server). Every EVERY seconds; a refusal is asked again after CONFIRM_AFTER, an answer that says nothing (no network) after UNSURE_AFTER.
  the change    the address in use was refused CONFIRM times in a row and another address of the server is accepted: the exit leaves with that one from now on (`gexit_use`: a second or two for the Google AI sites of the AI configs,
                nothing else is touched, no node is restarted). Not more often than SWITCH_GAP. An event and a message to the owner.
  no way left   every address is refused: the owner is told once a day that the exit needs another server or address.
  the service   it is not running: it is started again.
  the whole way the same question THROUGH each AI config, from the server of the probe: the exit is accepted but a config is refused twice in a row -> its node does not carry the rule (it was moved to a node that has not restarted
                since): told once a day, no node is restarted by this job.
  who may use it only the foreign servers of the panel; the list is put again when it changes (a replaced server, a new one).

Settings `googleexit`: `on` (the owner's switch), `server_id` (the server that carries the exit; 0 = there is none and the job does nothing) and what was seen. The pure parts (`verdict`, `parse`, `decide`) carry the decisions."""
from __future__ import annotations

import threading
import time

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Config, Server
from ..ssh import Node, SSHError, run_action, run_script
from . import settings as st
from . import warpwatch
from .events import emit

log = get_logger("googleexit")
JOB_EVERY = 300                  # the job looks at the clock this often ...
EVERY = 3 * 3600                 # ... and asks Google this often while everything is fine
CONFIRM = 2                      # refusals in a row that are believed
CONFIRM_AFTER = 600              # a refusal is asked again after this long
UNSURE_AFTER = 1800              # no clear answer: asked again after this long
SWITCH_GAP = 3600                # at least this long between two changes of the address
TELL_EVERY = 24 * 3600           # the same trouble is told once in this time
WAYS = {"v4": "IPv4", "v6": "IPv6"}
KEPT = ("way", "ask", "refused", "next", "at", "error", "told", "switched_at", "allow", "configs")          # what a look writes back (never the owner's switch or the server)
_LOCK = threading.Lock()


# ------------------------------------------------------------------ pure helpers (tested)
def verdict(code: str, sent_to: str = "") -> str:
    """Pure: what Google said to an address - "ok" (200), "no" (sent to the page for an unsupported place, or 403) or "?" (no answer, or one that says nothing about the place)."""
    if code == "200":
        return "ok"

    if code == "403" or (code in ("301", "302", "303", "307") and "location=unsupported" in sent_to):
        return "no"

    return "?"


def parse(out: str) -> dict:
    """Pure: the answer of `gexit_look` -> {"exit": is there one, "unit", "way", "ask": {way: verdict}}."""
    res: dict = {"exit": False, "unit": "", "way": "", "ask": {}}

    for ln in (out or "").splitlines():
        w = ln.split()

        if len(w) >= 2 and w[0] == "UNIT":
            res["exit"], res["unit"] = True, w[1]
        elif len(w) == 2 and w[0] == "WAY" and w[1] in WAYS:
            res["way"] = w[1]
        elif len(w) >= 3 and w[0] == "ASK":
            res["ask"][w[1]] = verdict(w[2], w[3] if len(w) > 3 else "")

    return res


def decide(look: dict, refused: int, last_switch: int, now: int) -> dict:
    """Pure: what follows from a look. `refused`: the refusals in a row before it. -> {"refused", "next" (when to ask again), "use" (the way to change to, "" = none), "dead" (every address is refused)}."""
    cur = look["ask"].get(look["way"], "?")

    if cur == "ok":
        return {"refused": 0, "next": now + EVERY, "use": "", "dead": False}

    if cur == "?":
        return {"refused": refused, "next": now + UNSURE_AFTER, "use": "", "dead": False}

    n = refused + 1

    if n < CONFIRM:
        return {"refused": n, "next": now + CONFIRM_AFTER, "use": "", "dead": False}

    others = [w for w in WAYS if w != look["way"] and look["ask"].get(w) == "ok"]

    if others and now - last_switch < SWITCH_GAP:
        return {"refused": n, "next": last_switch + SWITCH_GAP, "use": "", "dead": False}

    if others:
        return {"refused": 0, "next": now + CONFIRM_AFTER, "use": others[0], "dead": False}

    unsure = any(look["ask"].get(w, "?") == "?" for w in WAYS if w != look["way"])
    return {"refused": n, "next": now + (UNSURE_AFTER if unsure else EVERY), "use": "", "dead": not unsure}


# ------------------------------------------------------------------ the pieces
def _tell(level: str, text: str, name: str = "") -> None:
    """One event and one message to the owner."""
    from . import failover

    with session() as db:
        emit(db, level, "configs", text, name)

    failover._notice(("✅ " if level == "ok" else "⚠️ ") + text)


def _told(told: dict, key: str, now: int) -> bool:
    """Has this trouble been told within TELL_EVERY? When not, it counts as told now."""
    if now - int(told.get(key) or 0) < TELL_EVERY:
        return True

    told[key] = now
    return False


def _server(server_id) -> tuple[Node, str] | None:
    with session() as db:
        s = db.get(Server, int(server_id or 0))
        return (Node(s.host, s.ssh_user, s.ssh_port), s.name) if s is not None and s.enabled else None


def _allow(node: Node, d: dict) -> None:
    """Only the foreign servers of the panel reach the exit: the list is put again when it is another one than last time."""
    with session() as db:
        ips = " ".join(sorted(set(db.scalars(select(Server.host).where(Server.role == "foreign", Server.enabled.is_(True)))))[:100])

    if ips and ips != d.get("allow") and "failed" not in run_action(node, "gexit_allow", {"IPS": ips}, timeout=60):
        d["allow"] = ips


def _through_configs(d: dict, now: int) -> bool:
    """The question through every AI config that is up, from the server of the probe. Told once a day when a config is refused twice in a row although the exit is accepted. True: one was refused for the first time (ask again soon)."""
    probe = _server(st.get("probe").get("server_id"))

    if probe is None:
        return False

    with session() as db:
        cfgs = [(c.name, int(c.port or 0)) for c in db.scalars(select(Config).where(Config.enabled.is_(True), Config.status == "up")) if warpwatch.is_ai(c.name)]

    before, seen, again = d.get("configs") or {}, {}, False

    for name, port in sorted(cfgs):
        if port < 1000:
            continue

        try:
            got = parse(run_script(probe[0], "gexit_ask", {"PORT": str(port)}, timeout=40))["ask"].get("cfg", "?")
        except (SSHError, RuntimeError, ValueError, OSError) as e:
            log.info("the question through %s could not be asked: %s", name, str(e)[:100])
            got = "?"

        old = int((before.get(name) or {}).get("no") or 0)
        n = {"no": old + 1, "?": old, "ok": 0}[got]
        seen[name] = {"says": got, "no": n, "at": now}
        again = again or (got == "no" and n < CONFIRM)

        if n == 0:
            d["told"].pop(f"cfg:{name}", None)
        elif n >= CONFIRM and not _told(d["told"], f"cfg:{name}", now):
            _tell("warn", f"{name}: Google refuses its AI sites through this config although the exit for them is accepted. The node it runs on now does not carry the rule yet: reconnect that node once (a few seconds for its users).", name)

    d["configs"] = seen
    return again


def _use(node: Node, way: str) -> str:
    """The exit leaves with this address from now on; '' when it does, else why not."""
    out = run_action(node, "gexit_use", {"WAY": way}, timeout=60)
    return "" if f"GEXIT_USE ok {way}" in out else out.strip()[:140] or "no answer"


def look(now: int | None = None) -> dict:
    """One look now, with what follows from it. Returns the state (`state`). RuntimeError with the reason when the server of the exit cannot be asked, ValueError when no server is named."""
    now = int(now or time.time())
    d = dict(st.get("googleexit"))
    d["told"] = dict(d.get("told") or {})
    srv = _server(d.get("server_id"))

    if srv is None:
        raise ValueError("no server carries the exit of the Google AI sites (server_id)")

    node, name = srv

    try:
        _allow(node, d)
        got = parse(run_script(node, "gexit_look", timeout=90))
    except (SSHError, OSError) as e:
        d.update(next=now + UNSURE_AFTER, error=str(e)[:160], at=now)

        if not _told(d["told"], "server", now):
            _tell("warn", f"The exit of the Google AI sites cannot be asked: server {name} does not answer. The other sites of the AI configs do not need it.", name)

        st.put("googleexit", {k: d[k] for k in ("next", "error", "at", "told")})
        raise RuntimeError(d["error"]) from None

    if not got["exit"]:
        st.put("googleexit", {"next": now + EVERY, "error": f"server {name} has no such exit", "at": now})
        raise RuntimeError(f"server {name} has no such exit")

    d["told"].pop("server", None)

    if got["unit"] != "active":
        why = _use(node, got["way"] or "v4")

        if not why or not _told(d["told"], "unit", now):
            _tell("warn", f"The exit of the Google AI sites on {name} was not running: " + (f"it does not start ({why})." if why else "it is started again."), name)

    step = decide(got, int(d.get("refused") or 0), int(d.get("switched_at") or 0), now)
    accepted = got["ask"].get(got["way"]) == "ok"

    if step["use"]:
        why = _use(node, step["use"])

        if why:
            step.update(refused=CONFIRM - 1, next=now + UNSURE_AFTER)
            log.warning("the exit on %s could not be changed to %s: %s", name, step["use"], why)
        else:
            d["switched_at"] = now
            _tell("ok", f"Google refuses the {WAYS[got['way']]} address of the exit for its AI sites (Flow, Gemini, NotebookLM), so the exit on {name} leaves with its {WAYS[step['use']]} address from now on. The AI configs go on working.", name)
            got["way"] = step["use"]
    elif step["dead"] and not _told(d["told"], "dead", now):
        _tell("bad", f"Google refuses every address of the exit for its AI sites on {name}: Flow, Gemini and NotebookLM do not open through the AI configs. It needs another server or address that carries no customers. "
                     "ChatGPT, Claude and the others are not concerned.", name)

    if accepted:
        d["told"].pop("dead", None)

        if _through_configs(d, now):
            step["next"] = now + CONFIRM_AFTER

    d.update(way=got["way"], ask=got["ask"], refused=step["refused"], next=step["next"], at=now, error="")
    st.put("googleexit", {k: d[k] for k in KEPT if d.get(k) is not None})
    return state()


def state() -> dict:
    """What the API shows: the switch, the server, the address in use, what Google said to each address and through each AI config, when it was asked last and when it is asked next."""
    d = st.get("googleexit")
    srv = _server(d.get("server_id"))
    return {"on": bool(d.get("on", True)), "server_id": int(d.get("server_id") or 0), "server": srv[1] if srv else "", "way": d.get("way") or "", "ask": dict(d.get("ask") or {}), "refused": int(d.get("refused") or 0),
            "at": int(d.get("at") or 0), "next": int(d.get("next") or 0), "switched_at": int(d.get("switched_at") or 0), "error": d.get("error") or "",
            "configs": {k: {"says": v.get("says"), "at": v.get("at")} for k, v in (d.get("configs") or {}).items()}}


def configure(on: bool | None = None, server_id: int | None = None) -> dict:
    """The owner's switch and the server that carries the exit (0 = none). A server that is named is left out of the job that turns IPv6 off: its IPv6 address is the second way out."""
    changes: dict = {}

    if on is not None:
        changes["on"] = bool(on)

    if server_id is not None:
        if server_id:
            with session() as db:
                s = db.get(Server, server_id)

                if s is None or s.role != "foreign":
                    raise ValueError("choose a foreign server of the panel")

            skip = list(st.get("noipv6").get("skip") or [])

            if server_id not in skip:
                st.put("noipv6", {"skip": [*skip, server_id]})

        if server_id != int(st.get("googleexit").get("server_id") or 0):
            changes.update(way="", ask={}, refused=0, at=0, switched_at=0, error="", allow="", configs={}, told={})

        changes["server_id"] = server_id

    if changes:
        st.put("googleexit", {**changes, "next": 0})

    return state()


def run(now: int | None = None) -> None:
    """Job: a look when one is due."""
    now = int(now or time.time())
    d = st.get("googleexit")

    if not d.get("on", True) or not d.get("server_id") or now < int(d.get("next") or 0) or get_settings().read_only or jobs.stopping():
        return

    if not _LOCK.acquire(blocking=False):
        return

    try:
        look(now)
    except (RuntimeError, ValueError) as e:
        log.info("the look at the exit of the Google AI sites did not finish: %s", str(e)[:140])
    finally:
        _LOCK.release()
