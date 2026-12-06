"""A new foreign server gets the protection of the others by the Doctor itself: Abuse rules and key-only SSH (the next version).

The owner, 2026-12-06, after IPv6 was made automatic (services/noipv6.py): "Abuse rules and key-only SSH on every new server - add this too". It is the standing rule of 2026-11-29 (every new or replacement foreign
server gets the owner's key and key-only SSH, and Abuse-Defender) that was done by hand with two scripts, one server at a time, each one checked.

Two steps, each with the same rule for when it is due. A foreign server is looked at when it is enabled and online, is not in the setting `hardening.skip` (server ids or names), and either runs a node of a PasarGuard
panel (an exit) or was added in the last three days (a new server has no node yet). Then

  abuse    the facts say it holds no Abuse-Defender rule (`abuse_rules` 0): the panel's own install (`nodes.abuse`, the same as the button) runs; 30 seconds later the tunnels that end on the server and were up are
           looked at - when one is not up, or the server does not answer, the rules are taken off again (this is what happened on UR on 2026-11-29: an IPsec tunnel went down under the rules) and the server is left
           alone for a week;
  keyonly  the facts say the server still accepts a password for root (`pwauth` yes): the owner's public keys (setting `hardening.owner_keys`, put in by PUT /api/hardening) are added to authorized_keys, then the
           reviewed action `sshkey_apply` writes a drop-in that sorts before a provider's own file and starts a TEN-MINUTE REVERT TIMER on the server. The panel then checks from OUTSIDE its shared connection that a NEW
           login with its key works and that a password is no longer offered, reads the server, waits 25 seconds and looks at the tunnels; only when all of it holds does `sshkey_confirm` stop the timer. Anything
           else: `sshkey_revert` at once, and if even that cannot reach the server the timer undoes the change by itself. Nothing is done while no owner key is set - the owner would lose his own way in - and
           a server the panel reaches through a jump is left alone.

The job `hardening` (every 15 minutes) does ONE step on ONE server per run, only in the Doctor's modes fix and move and never while the panel is read-only. A step that failed or was put back is not tried again
for a day (a week after a put-back). Each result is kept in the server's `extra.guard`, told in the events, and shown by GET /api/hardening with the IPv6 step of services/noipv6.py.

What it does not do: it leaves Iran servers alone, and a foreign server that carries no node and is older than three days (a web server, a test box)."""
from __future__ import annotations

import re
import time

from sqlalchemy import select

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server, Tunnel
from ..ssh import Node, SSHError, run_action
from . import nodes
from . import settings as st
from .events import emit

log = get_logger("hardening")

EVERY = 900
YOUNG = 3 * 86400
RETRY_AFTER = 24 * 3600
RETRY_REVERTED = 7 * 86400
SETTLE = 30                  # seconds between the change and the look at the tunnels (the Doctor's own rule of 2026-11-29: 15 - 45 s)
KEY_SETTLE = 25
STEPS = ("abuse", "keyonly")
PUB = re.compile(r"^ssh-(ed25519|rsa) [A-Za-z0-9+/=]{20,800}( [A-Za-z0-9@._-]{1,64})?$")          # (the same rule the `add_pubkey` action has)


# ------------------------------------------------------------------ the rule (pure)
def applies(s: dict, has_node: bool, now: int, skip=()) -> bool:
    """Pure: is this server one of the exits the Doctor looks after? `s` = {id, name, role, enabled, online, created_at, ...}."""
    if s.get("role") != "foreign" or not s.get("enabled") or s.get("online") is not True:
        return False

    if str(s.get("id")) in {str(x) for x in skip} or s.get("name") in skip:
        return False

    return has_node or now - int(s.get("created_at") or 0) <= YOUNG


def guard_of(s: dict, step: str) -> dict:
    return dict((((s.get("extra") or {}).get("guard") or {}).get(step)) or {})


def due(step: str, s: dict, now: int) -> bool:
    """Pure: does the reading of this server ask for the step, and is it not on cool-down after a failure? (`applies` is asked separately.)"""
    g = guard_of(s, step)
    wait = RETRY_REVERTED if g.get("state") == "reverted" else RETRY_AFTER

    if g.get("state") in ("failed", "reverted", "unreached", "skipped") and now - int(g.get("at") or 0) < wait:
        return False

    f = s.get("facts") or {}

    if step == "abuse":
        n = f.get("abuse_rules")
        return isinstance(n, int) and not isinstance(n, bool) and n == 0

    if step == "keyonly":
        return f.get("pwauth") == "yes" and s.get("ssh_user") == "root"

    return False


# ------------------------------------------------------------------ what the servers look like now
def _servers() -> list[dict]:
    with session() as db:
        return [{"id": s.id, "name": s.name, "host": s.host, "ssh_user": s.ssh_user, "ssh_port": s.ssh_port, "role": s.role, "enabled": s.enabled, "online": s.online, "created_at": s.created_at,
                 "facts": dict(s.facts or {}), "extra": dict(s.extra or {})} for s in db.scalars(select(Server).where(Server.role == "foreign").order_by(Server.id))]


def _with_node() -> set[int]:
    try:
        from . import pg_nodes

        return set(pg_nodes.placement()[0])
    except Exception:          # a panel that does not answer must not stop the look at the new servers
        log.info("hardening: the nodes could not be placed - only the new servers are looked at", exc_info=True)
        return set()


def _note(server_id: int, step: str, state: str, why: str = "") -> None:
    with session() as db:
        s = db.get(Server, server_id)

        if s is not None:
            d = dict(s.extra or {})
            g = dict(d.get("guard") or {})
            g[step] = {"state": state, "at": int(time.time()), "why": why[:200]}
            d["guard"] = g
            s.extra = d


def _tunnel_states(server_id: int) -> dict[int, str]:
    with session() as db:
        return {t.id: t.state for t in db.scalars(select(Tunnel).where(Tunnel.foreign_server_id == server_id, Tunnel.enabled.is_(True)))}


def _resample(server_id: int) -> bool:
    """Read the server again now; True when it answers."""
    try:
        from . import facts

        facts.sample_server(server_id)
    except Exception:          # the look is a courtesy: a failed read is told by the answer below
        log.info("hardening: the server %s could not be read", server_id, exc_info=True)

    with session() as db:
        s = db.get(Server, server_id)
        return bool(s is not None and s.online)


def _broke(before: dict[int, str], after: dict[int, str]) -> list[int]:
    return [i for i, state in before.items() if state == "up" and after.get(i) != "up"]


def _last(out) -> str:
    lines = [x.strip() for x in str(out or "").strip().splitlines() if x.strip()]
    return lines[-1] if lines else ""


# ------------------------------------------------------------------ the two steps
def _do_abuse(s: dict) -> tuple[str, str]:
    """Install Abuse-Defender through the panel's own install and look at the tunnels afterwards; (state, why)."""
    before = _tunnel_states(s["id"])

    try:
        nodes.abuse(s["id"], "install")
    except (SSHError, RuntimeError, ValueError) as e:
        return "failed", str(e)

    time.sleep(SETTLE)
    online = _resample(s["id"])
    broke = _broke(before, _tunnel_states(s["id"]))

    if broke or not online:
        try:
            nodes.abuse(s["id"], "remove")
        except (SSHError, RuntimeError, ValueError):
            log.warning("hardening: the Abuse rules of %s could not be taken off again", s["name"])

        return "reverted", ("the server did not answer" if not online else f"tunnel(s) {broke} were not up") + " after the rules were put on; the rules were taken off again"

    return "on", ""


def _do_keyonly(s: dict, keys: list[str]) -> tuple[str, str]:
    """The whole protocol of the module text; (state, why)."""
    from .. import ssh

    node = Node(s["host"], s["ssh_user"], s["ssh_port"])

    if ssh._VIA.get(s["host"]):
        return "skipped", "the panel reaches this server through a jump"

    ok, text = ssh.fresh_login(node)

    if not ok:
        return "failed", "a new login with the panel's key does not work now: " + text.strip()[-120:]

    try:
        for k in keys:
            run_action(node, "add_pubkey", {"PUB": k}, timeout=30)

        before = _tunnel_states(s["id"])
        out = _last(run_action(node, "sshkey_apply", {}, timeout=60))
    except (SSHError, ValueError) as e:
        return "unreached", str(e)

    if out.startswith("KEYONLY same"):
        return "on", ""

    if not out.startswith("KEYONLY applied"):
        return ("skipped" if out.startswith("KEYONLY skipped") else "failed"), out

    problems: list[str] = []
    ok, _ = ssh.fresh_login(node)

    if not ok:
        problems.append("a NEW login with the panel's key failed")

    _ok, text = ssh.fresh_login(node, password=True)

    if {"password", "keyboard-interactive"} & set(ssh.auth_methods(text)):
        problems.append("a password is still offered")

    if not _resample(s["id"]):
        problems.append("the panel could not read the server")

    if not problems:
        time.sleep(KEY_SETTLE)
        broke = _broke(before, _tunnel_states(s["id"]))

        if broke:
            problems.append(f"tunnel(s) {broke} were not up")

    if not problems:
        try:
            if "confirmed" in _last(run_action(node, "sshkey_confirm", {}, timeout=30)):
                return "on", ""

            problems.append("the server did not confirm")
        except (SSHError, ValueError) as e:
            problems.append("the revert timer could not be stopped: " + str(e)[:80])

    try:
        run_action(node, "sshkey_revert", {}, timeout=30)
    except (SSHError, ValueError):
        log.warning("hardening: %s could not be asked to put the SSH setting back - its ten-minute timer does it", s["name"])

    return "reverted", "; ".join(problems)


# ------------------------------------------------------------------ the job
def _owner_keys(conf: dict) -> list[str]:
    return [k for k in (conf.get("owner_keys") or []) if isinstance(k, str) and PUB.match(k)]


def run() -> None:
    """Job (every 15 minutes): see the module text. ONE step on ONE server per run."""
    if jobs.stopping() or get_settings().read_only:
        return

    from . import actions

    if actions.doctor_mode() == "off":
        return

    with_node = _with_node()
    conf = st.get("hardening")
    skip = conf.get("skip") or []
    keys = _owner_keys(conf)
    now = int(time.time())

    for s in _servers():
        if jobs.stopping():
            return

        if not applies(s, s["id"] in with_node, now, skip):
            continue

        for step in STEPS:
            if not due(step, s, now):
                continue

            if step == "keyonly" and not keys:
                if guard_of(s, "keyonly").get("state") != "waiting":
                    _note(s["id"], "keyonly", "waiting", "no owner key is set")

                    with session() as db:
                        emit(db, "info", "servers", f"Foreign server {s['name']}: key-only SSH waits for your public key (PUT /api/hardening with owner_keys) - without it you could not log in yourself after the password is turned off.", s["name"])

                continue

            state, why = _do_abuse(s) if step == "abuse" else _do_keyonly(s, keys)
            _note(s["id"], step, state, why)
            what = "Abuse rules" if step == "abuse" else "key-only SSH"

            if state == "on" and step == "keyonly":
                with session() as db:
                    emit(db, "info", "servers", f"Foreign server {s['name']}: the password login is turned off, the panel's key and {len(keys)} of yours open it. The old setting comes back by itself within ten minutes unless the panel confirmed the change.", s["name"])
            elif state in ("failed", "reverted", "unreached"):
                with session() as db:
                    emit(db, "warn", "servers", f"Foreign server {s['name']}: {what} could not be put on ({why[:160] or state}). The Doctor tries again in " + ("a week." if state == "reverted" else "a day."), s["name"])

            log.info("hardening: %s %s -> %s", s["name"], step, state)
            return


# ------------------------------------------------------------------ what the page / API shows, and the settings
def status() -> dict:
    """GET /api/hardening: for every foreign server what is on, what waits and what failed, with the settings."""
    now = int(time.time())
    conf = st.get("hardening")
    skip = conf.get("skip") or []
    ipv6_skip = (st.get("noipv6").get("skip") or [])
    with_node = _with_node()
    rows = []

    for s in _servers():
        f = s["facts"]
        g_ab, g_ko = guard_of(s, "abuse"), guard_of(s, "keyonly")
        v6 = f.get("ipv6_addrs")
        n6 = ((s["extra"].get("noipv6")) or {})
        rows.append({
            "id": s["id"], "name": s["name"], "enabled": s["enabled"], "online": s["online"], "node": s["id"] in with_node,
            "looked_after": applies({**s, "online": True}, s["id"] in with_node, now, skip),
            "ipv6": {"addresses": v6, "state": n6.get("state") or ("off" if v6 == 0 else "on" if isinstance(v6, int) else "unknown"), "why": n6.get("why", "")},
            "abuse": {"rules": f.get("abuse_rules"), "state": g_ab.get("state") or ("on" if (f.get("abuse_rules") or 0) > 0 else "off"), "why": g_ab.get("why", "")},
            "keyonly": {"password_login": f.get("pwauth"), "state": g_ko.get("state") or ("on" if f.get("pwauth") == "no" else "off" if f.get("pwauth") == "yes" else "unknown"), "why": g_ko.get("why", "")},
        })

    return {"servers": rows, **settings_get(), "ipv6_skip": [str(x) for x in ipv6_skip]}


def settings_get() -> dict:
    conf = st.get("hardening")
    return {"skip": [str(x) for x in (conf.get("skip") or [])], "owner_keys": list(conf.get("owner_keys") or [])}


def _names(v, what: str) -> list[str]:
    out = []

    for x in v:
        x = str(x).strip()

        if not x or len(x) > 64 or not re.fullmatch(r"[A-Za-z0-9._ -]+", x):
            raise ValueError(f"{what}: '{x[:30]}' is not a server id or name")

        out.append(x)

    return list(dict.fromkeys(out))


def settings_put(skip=None, owner_keys=None, ipv6_skip=None) -> None:
    """Only what is given changes. Keys must be ssh-ed25519 or ssh-rsa public keys; the lists hold server ids or names."""
    changes = {}

    if skip is not None:
        changes["skip"] = _names(skip, "skip")

    if owner_keys is not None:
        keys = [str(k).strip() for k in owner_keys]
        bad = [k[:30] for k in keys if not PUB.match(k)]

        if bad:
            raise ValueError("owner_keys: not an ssh-ed25519 / ssh-rsa public key on one line: " + ", ".join(bad))

        changes["owner_keys"] = list(dict.fromkeys(keys))

    if changes:
        st.put("hardening", changes)

    if ipv6_skip is not None:
        st.put("noipv6", {"skip": _names(ipv6_skip, "ipv6_skip")})
