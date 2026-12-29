"""The watch of the AI sites (1.69.428). The owner, 2026-12-29, after a customer could open Gemini but not Antigravity through an AI config: "build a lasting check of these routes - Grok, ChatGPT, Claude, Gemini, all of them -
so that no AI gives us trouble; it must run by itself, and when a route has a problem either the route is changed or we are told, so that we put a new address".

What `googleexit` does for the one question Google answers about its exit, this job does for every AI site and THROUGH each AI config, the way a customer reaches it:

  the question  `ai_ask` on the server of the probe, through the local port the probe keeps for the config: one small request per site (`SITES`), all at the same moment. An answer is "no" when the site says so itself -
                it sends the visitor to a page for an unsupported place, its answer carries such a sentence, or it says 451 - and, for a site that answers a plain 200 to everybody, when it says 403 without a
                browser check. "?" is no answer at all; everything else is "ok" (a browser check, a 401 of an API without a key: the site is reached and does not refuse the place).
  believed      after CONFIRM refusals in a row (asked again after CONFIRM_AFTER), so one bad answer says nothing.
  told          once a day per config, in one message: which sites refuse it, the address the config leaves with, and - asked from the server of the Google AI exit, which carries no customers - whether that
                clean exit is accepted for them (then the names can be sent through it) or is refused too (then it needs another address). And once when all of them work again.
  not done      nothing is changed by this job: no core, no node, no exit. Changing the address of the Google AI exit stays with `googleexit`.

Settings `aiwatch`: `on` (the owner's switch) and what was seen. The pure parts (`verdict`, `parse`, `count`, `advice`) carry the decisions."""
from __future__ import annotations

import threading
import time

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Config, Server
from ..ssh import Node, SSHError, run_script
from . import settings as st
from . import warpwatch
from .events import emit

log = get_logger("aiwatch")
JOB_EVERY = 300                  # the job looks at the clock this often ...
EVERY = 3 * 3600                 # ... and asks the sites this often while everything is fine
CONFIRM = 2                      # refusals in a row that are believed
CONFIRM_AFTER = 600              # a refusal is asked again after this long
TELL_EVERY = 24 * 3600           # the same trouble is told once in this time
# key (as `ai_ask` prints it), the name the owner reads, strict: the site answers a plain 200 to everybody, so a 403 without a browser check is a refusal
SITES = (("google", "Google AI (Gemini, NotebookLM, Flow)", True), ("gemini", "Gemini", True), ("antigravity", "Antigravity", True), ("aistudio", "AI Studio", False),
         ("chatgpt", "ChatGPT", True), ("openai", "OpenAI (place check)", True), ("openai-api", "OpenAI API", False), ("sora", "Sora", False),
         ("claude", "Claude", False), ("claude-api", "Claude API", False), ("grok", "Grok", True), ("xai-api", "xAI API", False),
         ("copilot", "Copilot", False), ("perplexity", "Perplexity", False), ("meta", "Meta AI", False), ("mistral", "Mistral", False), ("deepseek", "DeepSeek", False),
         ("cursor", "Cursor", False), ("github-copilot", "GitHub Copilot", False), ("midjourney", "Midjourney", False), ("elevenlabs", "ElevenLabs", False), ("huggingface", "Hugging Face", False))
LABEL = {k: lab for k, lab, _ in SITES}
STRICT = {k for k, _, s in SITES if s}
GOOGLE = {"google", "gemini", "antigravity", "aistudio"}          # these leave through the Google AI exit, not with the address of the config
KEPT = ("next", "at", "error", "told", "configs", "clean")
_LOCK = threading.Lock()


# ------------------------------------------------------------------ pure helpers (tested)
def verdict(key: str, code: str, check: str = "-", mark: str = "-", sent_to: str = "-") -> str:
    """Pure: what a site said through a route - "ok", "no" (it refuses the place) or "?" (no answer, or a broken one)."""
    code, to = str(code or ""), str(sent_to or "").lower()

    if not code.isdigit() or code == "000":
        return "?"

    if code == "451" or mark not in ("-", "") or any(w in to for w in ("unsupported", "unavailable", "not-available", "notavailable")):
        return "no"

    if code[0] == "5":
        return "?"

    if key in STRICT and code == "403" and check != "challenge":
        return "no"

    return "ok"


def parse(out: str) -> dict:
    """Pure: the answer of `ai_ask` -> {"exit": "<address> <country>" or "", "sites": {key: verdict}} (only the keys of `SITES`)."""
    res: dict = {"exit": "", "sites": {}}

    for ln in (out or "").splitlines():
        w = ln.split()

        if len(w) >= 2 and w[0] == "EXIT":
            res["exit"] = " ".join(w[1:3])[:60]
        elif len(w) >= 3 and w[0] == "AI" and w[1] in LABEL:
            res["sites"][w[1]] = verdict(w[1], w[2], *(w[3:6] + ["-"] * 3)[:3])

    return res


def count(before: dict, sites: dict) -> dict:
    """Pure: the refusals in a row of every site after this look. `before`: {key: {"says", "no"}} of the last look. A "?" keeps the count (no answer neither clears nor adds)."""
    out = {}

    for k, says in sites.items():
        old = int((before.get(k) or {}).get("no") or 0)
        out[k] = {"says": says, "no": {"no": old + 1, "?": old, "ok": 0}[says]}

    return out


def advice(keys: list[str], clean: dict | None, clean_name: str) -> str:
    """Pure: what to do about the sites a config is refused for. `clean`: what the same sites said to the server of the Google AI exit (None: not asked)."""
    said = []
    goog, rest = [k for k in keys if k in GOOGLE], [k for k in keys if k not in GOOGLE]

    if goog:
        said.append("The Google ones leave through the exit of the Google AI sites: when that exit is accepted, the node of this config does not carry the rule or a name is missing from it.")

    if rest and clean is not None:
        fine, bad = [LABEL[k] for k in rest if clean.get(k) == "ok"], [LABEL[k] for k in rest if clean.get(k) == "no"]

        if fine:
            said.append(f"{', '.join(fine)}: accepted from {clean_name}, the server of the clean exit - the names can be sent through it.")

        if bad:
            said.append(f"{', '.join(bad)}: refused from {clean_name} too - it needs another address.")
    elif rest:
        said.append("The address this config leaves with is refused: it needs another exit address.")

    return " ".join(said)


# ------------------------------------------------------------------ the pieces
def _tell(level: str, text: str, name: str = "") -> None:
    """One event and one message to the owner."""
    from . import failover

    with session() as db:
        emit(db, level, "configs", text, name)

    failover._notice(("✅ " if level == "ok" else "⚠️ ") + text)


def _server(server_id) -> tuple[Node, str] | None:
    with session() as db:
        s = db.get(Server, int(server_id or 0))
        return (Node(s.host, s.ssh_user, s.ssh_port), s.name) if s is not None and s.enabled else None


def _ask(node: Node, port: int) -> dict:
    return parse(run_script(node, "ai_ask", {"PORT": str(port)}, timeout=90))


def look(now: int | None = None) -> dict:
    """One look now through every AI config that is up, with what follows from it. Returns the state (`state`). ValueError when the probe has no server, RuntimeError when that server cannot be asked."""
    now = int(now or time.time())
    d = dict(st.get("aiwatch"))
    told, before = dict(d.get("told") or {}), d.get("configs") or {}
    probe = _server(st.get("probe").get("server_id"))

    if probe is None:
        raise ValueError("the probe runs on no server: the AI sites are asked from it")

    with session() as db:
        cfgs = sorted((c.name, int(c.port or 0)) for c in db.scalars(select(Config).where(Config.enabled.is_(True), Config.status == "up")) if warpwatch.is_ai(c.name) and int(c.port or 0) >= 1000)

    seen, again, clean, failed = {}, False, None, ""

    for name, port in cfgs:
        try:
            got = _ask(probe[0], port)
        except (SSHError, RuntimeError, ValueError, OSError) as e:
            failed = str(e)[:160]
            log.info("the AI sites could not be asked through %s: %s", name, failed)
            continue

        old = before.get(name) or {}
        sites = count(old.get("sites") or {}, got["sites"])
        seen[name] = {"exit": got["exit"], "at": now, "sites": sites}
        bad = sorted(k for k, v in sites.items() if v["no"] >= CONFIRM)
        again = again or any(0 < v["no"] < CONFIRM for v in sites.values())
        key = f"cfg:{name}"

        if bad and (now - int((told.get(key) or {}).get("at") or 0) >= TELL_EVERY or sorted((told.get(key) or {}).get("keys") or []) != bad):
            if clean is None and [k for k in bad if k not in GOOGLE]:
                clean = _clean()

            told[key] = {"at": now, "keys": bad}
            _tell("warn", f"{name}: {', '.join(LABEL[k] for k in bad)} refuse{'s' if len(bad) == 1 else ''} this route" + (f" (it leaves with {got['exit']})" if got["exit"] else "") + ". "
                          + advice(bad, clean[1] if clean else None, clean[0] if clean else ""), name)
        elif not bad and key in told and all(v["says"] == "ok" for v in sites.values()):
            told.pop(key)
            _tell("ok", f"{name}: every AI site answers through this route again.", name)

    if cfgs and not seen:
        st.put("aiwatch", {"next": now + CONFIRM_AFTER * 3, "at": now, "error": failed or "no AI config could be asked"})
        raise RuntimeError(failed or "no AI config could be asked")

    for name, v in before.items():          # a config that is down for an hour keeps what was seen last, so its count is not lost; after two days it is forgotten
        if name not in seen and now - int((v or {}).get("at") or 0) < 2 * 86400:
            seen[name] = v

    d.update(configs=seen, told=told, at=now, error="", next=now + (CONFIRM_AFTER if again else EVERY), clean=(clean[1] if clean else d.get("clean") or {}))
    st.put("aiwatch", {k: d[k] for k in KEPT if d.get(k) is not None})
    return state()


def _clean() -> tuple[str, dict] | None:
    """The same sites asked straight from the server of the Google AI exit (it carries no customers): (its name, {key: verdict}), or None when there is none or it does not answer."""
    srv = _server(st.get("googleexit").get("server_id"))

    if srv is None:
        return None

    try:
        return srv[1], _ask(srv[0], 0)["sites"]
    except (SSHError, RuntimeError, ValueError, OSError) as e:
        log.info("the AI sites could not be asked from %s: %s", srv[1], str(e)[:120])
        return None


def state() -> dict:
    """What the API shows: the switch, the sites, and per AI config the address it leaves with and what every site said; `refused` lists what is believed refused now."""
    d = st.get("aiwatch")
    cfgs = {n: {"exit": v.get("exit") or "", "at": int(v.get("at") or 0), "sites": {k: s.get("says") for k, s in (v.get("sites") or {}).items()}} for n, v in (d.get("configs") or {}).items()}
    refused = [{"config": n, "site": k, "name": LABEL.get(k, k)} for n, v in sorted((d.get("configs") or {}).items()) for k, s in sorted((v.get("sites") or {}).items()) if int(s.get("no") or 0) >= CONFIRM]
    return {"on": bool(d.get("on", True)), "at": int(d.get("at") or 0), "next": int(d.get("next") or 0), "error": d.get("error") or "", "sites": [{"key": k, "name": lab} for k, lab, _ in SITES],
            "configs": cfgs, "refused": refused}


def configure(on: bool | None = None) -> dict:
    """The owner's switch; switching it on asks at the next round."""
    if on is not None:
        st.put("aiwatch", {"on": bool(on), "next": 0})

    return state()


def run(now: int | None = None) -> None:
    """Job: a look when one is due."""
    now = int(now or time.time())
    d = st.get("aiwatch")

    if not d.get("on", True) or now < int(d.get("next") or 0) or get_settings().read_only or jobs.stopping():
        return

    if not _LOCK.acquire(blocking=False):
        return

    try:
        look(now)
    except (RuntimeError, ValueError) as e:
        log.info("the look at the AI sites did not finish: %s", str(e)[:140])
    finally:
        _LOCK.release()
