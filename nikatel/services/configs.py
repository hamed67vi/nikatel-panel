"""Configs: mirror of the probe's list with live state, history and events; add / edit / delete through
the probe; subscriptions whose nodes become a group of configs."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
import urllib.parse
from collections import Counter

import httpx
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from ..db import session
from ..log import get_logger
from ..models import Config, ConfigSample, Server, Subscription
from ..ssh import Node, SSHError, run_script
from . import folders, probe, witness
from .events import emit

log = get_logger("configs")
KEEP_SAMPLES_SECONDS = 7 * 86400
_SCHEMES = ("vless://", "vmess://", "trojan://", "ss://")
FOLLOW_EVERY = 300          # the groups are made equal to their subscriptions this often (1.69.221; was every six hours: a config added to the panel waited hours before the probe tested it)
FOLLOW_FULL = 6 * 3600      # a look that finds the subscription and the list as they were is not repeated in full sooner than this (a link edited by hand on the probe is put right at that time)
FOLLOW_SOON = 20            # seconds after a host of a PasarGuard panel is made, changed or deleted in the panel: the groups follow at once
SPEEDTEST_BYTES = 35_000_000          # what one speed test of a config moves: 25 MB down, 10 MB up (probe/manager.py)
DROP_AT_ONCE = 3            # a subscription that suddenly lacks more than max(this, half of the group) is a half-empty answer, not that many hosts gone: nothing is removed


def speedtest(config_id: int) -> str:
    """Run one speed test of a config on the probe's server and read the result: what the probe printed. LookupError: no such config; ValueError: the panel does not know the probe's server; RuntimeError: it failed."""
    from ..ssh import run_action
    from . import settings as st

    with session() as db:
        c = db.get(Config, config_id)

        if c is None:
            raise LookupError("config not found")

        name = c.name
        srv = db.get(Server, int(st.get("probe").get("server_id") or 0))

        if srv is None:
            raise ValueError("tell the panel which server runs the probe (Settings → Probe → server)")

        node = Node(srv.host, srv.ssh_user, srv.ssh_port)

    out = run_action(node, "probe_speed", {"NAME": name}, timeout=200)
    sync()
    return out


# ------------------------------------------------------------------ pure helpers
def parse_health(answer: dict) -> list[dict]:
    """The probe's /api/configs -> one flat dict per config."""
    out = []

    for c in answer.get("configs") or []:
        sp = c.get("speed") or {}
        out.append({"name": str(c.get("name", "")), "slug": str(c.get("slug", "")), "port": int(c.get("port") or 0), "enabled": c.get("enabled", True) is not False,
                    "status": "up" if c.get("status") == "up" else ("down" if c.get("status") else "unknown"), "ping_ms": c.get("ping"),
                    "error": str(c.get("error") or "")[:300], "checked_at": int(c.get("checked_at") or 0),
                    "down_mbps": sp.get("download") if sp.get("ok") else None, "up_mbps": sp.get("upload") if sp.get("ok") else None, "speed_at": str(sp.get("timestamp") or "")})

    return out


FLAP_WINDOW = 2 * 3600    # a config that changes status FLAP_FLIPS times within this window is "unstable": one event says so, then the feed stays calm until it kept one status for the whole window
FLAP_FLIPS = 3
CONFIRM_CHECKS = 2        # a config changes its status only after this many DIFFERENT tests of the probe agree: its test from a data centre is noisy, one SSL timeout is not a dead config
QUICK_READ = 15           # seconds between two quick reads of the probe (the probe tests every config about every 30 s: a status moves ~30-60 s after the config changed, not 2-4 minutes)
SAMPLE_EVERY = 110        # a quick read does not add a history sample unless this many seconds passed since the last one of that config (the history keeps one point per ~2 minutes)


def settle_config(old: str, judged: str, pend: dict | None, seen: int = 0) -> tuple[str, dict]:
    """Flapping control for a config: the stored status moves to `judged` once CONFIRM_CHECKS tests of the probe in a row said so. `seen`: the time of the probe's test
    that was read (reading the same test again counts nothing: the panel reads far more often than the probe tests). A config never judged before takes
    its first status at once. Pure: see test_configs."""
    pend = dict(pend or {})

    if pend.get("status") == judged:
        if not (seen and pend.get("at") == seen):
            pend["n"] = int(pend.get("n", 0)) + 1
    else:
        pend = {"status": judged, "n": 1}

    if seen:
        pend["at"] = seen

    if judged == old or old in ("", "unknown"):
        return judged, pend

    if pend["n"] < CONFIRM_CHECKS:
        return old, pend

    return judged, pend


def link_name(uri: str) -> str:
    """The remark (#fragment or vmess 'ps') of a link, or ''."""
    uri = uri.strip()

    if uri.startswith("vmess://"):
        try:
            import json

            s = uri[8:].replace("-", "+").replace("_", "/")
            return str(json.loads(base64.b64decode(s + "=" * (-len(s) % 4)).decode("utf-8", "replace")).get("ps") or "")
        except (ValueError, UnicodeDecodeError):
            return ""

    return urllib.parse.unquote(uri.split("#", 1)[1]) if "#" in uri else ""


def with_name(uri: str, name: str) -> str:
    """The same link with its remark replaced (so the probe names the config as we want)."""
    uri = uri.strip()

    if uri.startswith("vmess://"):
        try:
            import json

            s = uri[8:].replace("-", "+").replace("_", "/")
            j = json.loads(base64.b64decode(s + "=" * (-len(s) % 4)).decode("utf-8", "replace"))
            j["ps"] = name
            return "vmess://" + base64.b64encode(json.dumps(j, ensure_ascii=False).encode()).decode()
        except (ValueError, UnicodeDecodeError):
            return uri

    return uri.split("#", 1)[0] + "#" + urllib.parse.quote(name)


def with_host(uri: str, host: str) -> str:
    """The same link dialling `host` (the user, the port, the query and the remark stay). A link that cannot be read comes back as it is."""
    uri = uri.strip()

    try:
        if uri.startswith("vmess://"):
            raw, mark, tail = uri[8:].partition("#")
            s = raw.replace("-", "+").replace("_", "/")
            j = json.loads(base64.b64decode(s + "=" * (-len(s) % 4)).decode("utf-8", "replace"))
            j["add"] = host
            return "vmess://" + base64.b64encode(json.dumps(j, ensure_ascii=False).encode()).decode() + mark + tail

        if uri.startswith(("vless://", "trojan://")):
            sp = urllib.parse.urlsplit(uri)
            user, at, hostport = sp.netloc.rpartition("@")
            port = hostport.rsplit(":", 1)[1] if ":" in hostport and not hostport.endswith("]") else ""
            return urllib.parse.urlunsplit(sp._replace(netloc=f"{user}{at}{host}" + (f":{port}" if port else "")))
    except (ValueError, UnicodeDecodeError, AttributeError):
        pass

    return uri


def with_sni(uri: str, sni: str) -> str:
    """The same link asking for the TLS name `sni` (only a link that names one already is changed)."""
    uri = uri.strip()

    try:
        if uri.startswith("vmess://"):
            raw, mark, tail = uri[8:].partition("#")
            s = raw.replace("-", "+").replace("_", "/")
            j = json.loads(base64.b64decode(s + "=" * (-len(s) % 4)).decode("utf-8", "replace"))

            if not j.get("sni"):
                return uri

            j["sni"] = sni
            return "vmess://" + base64.b64encode(json.dumps(j, ensure_ascii=False).encode()).decode() + mark + tail

        if uri.startswith(("vless://", "trojan://")):
            head, mark, tail = uri.partition("#")
            return re.sub(r"([?&]sni=)[^&]*", lambda m: m.group(1) + urllib.parse.quote(sni, safe=""), head, count=1) + mark + tail
    except (ValueError, UnicodeDecodeError):
        pass

    return uri


def clean_name(s: str) -> str:
    """What the probe does with names: letters, digits, space . - _ ; at most 32 chars."""
    s = re.sub(r"[^\w .\-]+", " ", str(s or ""))
    return re.sub(r"\s+", " ", s).strip(" ._-")[:32].strip()


def decode_subscription(body: bytes) -> list[str]:
    """A subscription body (base64 or plain) -> list of config links."""
    text = body.decode("utf-8", "replace").strip()

    if not any(text.startswith(s) for s in _SCHEMES):
        try:
            compact = re.sub(r"\s+", "", text).replace("-", "+").replace("_", "/")
            text = base64.b64decode(compact + "=" * (-len(compact) % 4)).decode("utf-8", "replace")
        except ValueError:
            pass

    return [ln.strip() for ln in text.splitlines() if ln.strip().startswith(_SCHEMES)]


# ------------------------------------------------------------------ what a link says (type, address, port, transport, TLS)
def meta_from_uri(uri: str) -> dict:
    """{'proto','address','port','network','security','sni','host'} from a vless / vmess / trojan / ss link. No secret is kept (`sni` and `host` are the names the config asks for: behind a CDN they name OUR record)."""
    from urllib.parse import parse_qs, urlsplit

    uri = str(uri).strip()
    proto = uri.split("://", 1)[0].lower() if "://" in uri else ""
    m = {"proto": proto, "address": "", "port": 0, "network": "tcp", "security": "none", "sni": "", "host": ""}

    try:
        if proto == "vmess":
            raw = uri[8:].split("#", 1)[0]
            j = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)))
            m.update(address=str(j.get("add", "")), port=int(j.get("port") or 0), network=str(j.get("net") or "tcp"), security="tls" if str(j.get("tls", "")).lower() == "tls" else "none", sni=str(j.get("sni") or ""), host=str(j.get("host") or ""))
        elif proto in ("vless", "trojan"):
            u = urlsplit(uri)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            m.update(address=u.hostname or "", port=u.port or 0, network=q.get("type", "tcp"), security=q.get("security") or ("tls" if proto == "trojan" else "none"), sni=q.get("sni", ""), host=q.get("host", ""))
        elif proto == "ss":
            rest = uri[5:].split("#", 1)[0].split("?", 1)[0]

            if "@" not in rest:
                rest = base64.urlsafe_b64decode(rest + "=" * (-len(rest) % 4)).decode()

            hostport = rest.rsplit("@", 1)[1]
            host, _, port = hostport.rpartition(":")
            m.update(address=host.strip("[]"), port=int(port) if port.isdigit() else 0)
    except (ValueError, IndexError, KeyError, UnicodeError):
        pass

    return m


def assign_groups() -> int:
    """A config without a group whose name starts with a subscription's name ("<group> <node>") belongs to that group."""
    with session() as db:
        groups = sorted({s.name for s in db.scalars(select(Subscription))} | {c.group for c in db.scalars(select(Config)) if c.group}, key=len, reverse=True)
        n = 0

        for c in db.scalars(select(Config).where(Config.group == "")):
            g = next((x for x in groups if x and c.name.startswith(x + " ")), None)

            if g:
                c.group = g
                n += 1

    return n


def fill_meta(limit: int = 20) -> int:
    """Read the link of configs that have no meta yet - or no `sni` / `host` yet (1.69.111) - from the probe and keep the readable facts (the other keys of the meta stay). A few per run."""
    with session() as db:
        names = [c.name for c in db.scalars(select(Config).where(Config.enabled.is_(True)))
                 if not (c.meta or {}).get("proto") or "sni" not in (c.meta or {})][:limit]

    done = 0

    for name in names:
        try:
            meta = meta_from_uri(probe.config_uri(name))
        except (RuntimeError, ValueError):
            continue

        if not meta["proto"]:
            continue

        with session() as db:
            c = db.scalar(select(Config).where(Config.name == name))

            if c is not None:
                c.meta = {**(c.meta or {}), **meta}
                done += 1

    return done


# ------------------------------------------------------------------ sync job
_SYNC_LOCK = threading.Lock()       # one read of the probe at a time (the quick job and the full job both read it)
_SAMPLED: dict[int, int] = {}       # config id -> when its last history sample was written
_HELD = {"at": 0.0}                  # the last time the quick read asked the full job to run (a direct config the probe calls down waits for the reach answer)


def sync() -> None:
    """The full round (every 2 minutes): the probe's answer, the groups and the links, and for the direct TCP configs the probe calls down, the question to the Iran servers."""
    down_tcp: list[str] = []

    try:
        with _SYNC_LOCK:
            down_tcp = _sync()
    finally:
        try:
            assign_groups()
            fill_meta()
        except Exception:
            log.exception("meta fill failed")

    try:
        with session() as db:       # direct configs the probe calls down (read again: their link was only just read into meta)
            down_direct = [c.name for c in db.scalars(select(Config).where(Config.status == "down")) if _direct_tcp(c.meta)]

        if refresh_reach(sorted(set(down_tcp) | set(down_direct))):
            with _SYNC_LOCK:
                _sync(settle=False)      # the answer is there: show it now, not at the next round - as a second look, not as a second read
    except Exception:
        log.exception("reach check failed")


SUSPECT_FRESH = 40          # (1.69.395) a failed read of the probe newer than this puts the tunnel of the config in the fast lane of the tunnel checks ...
SUSPECT_MANY = 6            # ... unless more configs than this failed at once: that is the probe's own path, not a tunnel


def suspect_tunnels(now: int | None = None) -> list[int]:
    """(1.69.395) The tunnels of the configs whose NEWEST test failed (one failed read is not yet a verdict on the config): each is looked at by the fast lane of the tunnel checks now (`tunnels.suspect`), so a cut is
    seen within seconds of the first sign the users' path gives, not at the tunnel's next turn of the slow cycle. Returns their ids."""
    now = int(time.time()) if now is None else now

    with session() as db:
        hot = [c.name for c in db.scalars(select(Config).where(Config.enabled.is_(True)))
               if ((c.meta or {}).get("pend") or {}).get("status") == "down" and now - int(((c.meta or {}).get("pend") or {}).get("at") or 0) <= SUSPECT_FRESH]

        if not hot or len(hot) > SUSPECT_MANY:
            return []

        from . import tunnels, userq

        _cfgs, placed = userq._placement(db)
        ids = sorted({int(placed[n]["tunnel"]) for n in hot if n in placed and placed[n].get("tunnel")})

    for i in ids:
        tunnels.suspect(i)

    return ids


def sync_fast() -> None:
    """The quick read (every QUICK_READ seconds): only the probe's answer and the statuses, nothing that asks a server. A direct TCP config the probe calls down does
    not turn down here before the Iran servers said whether its port opens: the full round is asked to run now."""
    if not _SYNC_LOCK.acquire(blocking=False):
        return

    try:
        held = _sync(fast=True)
    finally:
        _SYNC_LOCK.release()

    try:
        suspect_tunnels()
    except Exception:
        log.exception("the tunnels of the configs that just failed could not be put in the fast lane")

    if held and time.time() - _HELD["at"] >= 20:
        _HELD["at"] = time.time()

        try:
            from .. import jobs

            jobs.trigger("configs")
        except KeyError:
            pass                      # not registered (tests)


REACH_TTL = 300     # seconds a reachability answer is kept
SIBLINGS_PASS = 3   # a direct config whose full test fails while its port opens is called "up on the port alone" only when fewer than this many OTHER direct configs pass the full test in the same read (then the probe's path is the blind one, 1.69.221)


def _direct_tcp(meta: dict | None) -> bool:
    """A config that goes straight to a foreign server over raw TCP (also with Reality). For these "the port opens from Iran" is what tells
    filtered from not filtered: the probe's full proxy test from a data centre fails on paths that work for people."""
    m = meta or {}
    return (m.get("network") == "tcp" or m.get("security") == "reality") and bool(m.get("address")) and bool(m.get("port"))


def refresh_reach(names: list[str]) -> bool:
    """For direct TCP configs the probe calls down: can the first two Iran servers open the port? Kept in meta["reach"] for REACH_TTL seconds."""
    if not names:
        return False

    now = int(time.time())

    with session() as db:
        todo: dict[str, list[int]] = {}

        for c in db.scalars(select(Config).where(Config.name.in_(names))):
            m = c.meta or {}

            if _direct_tcp(m) and now - int((m.get("reach") or {}).get("at", 0)) >= REACH_TTL:
                todo.setdefault(f"{m['address']}:{m['port']}", []).append(c.id)

        rows = [(s.id, Node(s.host, s.ssh_user, s.ssh_port)) for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True)).order_by(Server.id))]

    allowed = folders.probers([i for i, _ in rows])          # (1.69.286: the two vantages are servers of the fleet - not one of a private Servers folder)
    vantage = [n for i, n in rows if i in allowed][:2]

    if not todo or not vantage:
        return False

    answers: dict[str, tuple[bool, int | None]] = {}      # host:port -> (opens, fastest connect time in ms)
    targets = list(todo)

    for i in range(0, len(targets), 40):
        for node in vantage:
            try:
                out = run_script(node, "tcp_reach", {"TARGETS": " ".join(targets[i:i + 40])}, timeout=40)
            except (SSHError, ValueError):
                continue

            for ln in out.splitlines():
                p = ln.split()

                if len(p) >= 3 and p[0] == "REACH":
                    ok, ms = p[2] == "1", (int(p[3]) if len(p) > 3 and p[3].isdigit() else 0) or None
                    was_ok, was_ms = answers.get(p[1], (False, None))
                    answers[p[1]] = (was_ok or ok, min(x for x in (was_ms, ms if ok else None) if x) if (was_ms or (ok and ms)) else None)

    changed = False

    with session() as db:
        for hp, ids in todo.items():
            if hp not in answers:
                continue

            for cid in ids:
                c = db.get(Config, cid)

                if c is not None:
                    c.meta = {**(c.meta or {}), "reach": {"ok": answers[hp][0], "ms": answers[hp][1], "at": now}}
                    changed = True

    return changed


GROUP_EVENTS = 4          # this many configs that change status in ONE read are one event, not one each (1.68.1: fourteen configs fell together with one error - one cause, one line)


def _tell_changes(db, fell: list[tuple[str, str]], rose: list[str]) -> None:
    """The events of one read: a few configs that changed are told one by one; GROUP_EVENTS or more at once are ONE event with the error most of them share."""
    if len(fell) < GROUP_EVENTS:
        for name, why in fell:
            emit(db, "bad", "configs", f"Config {name} is not working: {why}", name)
    else:
        why, n = Counter(w for _, w in fell).most_common(1)[0]
        shared = (f", all with the same error: {why}" if n == len(fell) else f", {n} of them with the same error: {why}") if n >= 2 and n >= 0.7 * len(fell) else ""
        names = ", ".join(name for name, _ in fell[:8]) + (f", … (+{len(fell) - 8})" if len(fell) > 8 else "")
        emit(db, "bad", "configs", f"{len(fell)} configs are not working at the same moment{shared}. One cause is likely (the probe's own path to its test address), not {len(fell)} faults: {names}", "")

    if len(rose) < GROUP_EVENTS:
        for name in rose:
            emit(db, "ok", "configs", f"Config {name} works again.", name)
    else:
        emit(db, "ok", "configs", f"{len(rose)} configs work again: " + ", ".join(rose[:8]) + (f", … (+{len(rose) - 8})" if len(rose) > 8 else ""), "")


def _sync(settle: bool = True, fast: bool = False) -> list[str]:
    """One read of the probe into the statuses. Returns the direct TCP configs the probe calls down; with `fast` (the quick job) the ones that were HELD: the probe
    says down, there is no fresh answer from the Iran servers about their port yet, so their status is not moved to down here (the full round asks, and decides)."""
    with _PLOCK:
        pending = set(_PENDING)

    standin = False

    try:
        rows = [r for r in parse_health(probe.health()) if r["name"] not in pending]
        _standin_over()
    except RuntimeError as e:
        rows = _standin_rows(pending, str(e))          # (1.69.409) no probe answers: the second vantage is read in its place, so the panel is not blind and the history has no hole
        standin = bool(rows)

        if not rows:
            log.warning("sync skipped: %s", e)

            with session() as db:
                emit_once_probe_down(db, str(e))

            return []

    copy = standin or probe.on_standby()          # (1.69.410) the list that was read is a copy the panel itself keeps (a witness, a standby probe): it adds and removes nothing
    now = int(time.time())
    second = witness.read() if not standin and any(r["status"] == "down" for r in rows) else {}          # the witnesses (a second probe on another network) are asked only while something is down
    down_tcp: list[str] = []
    held: list[str] = []
    fell: list[tuple[str, str]] = []          # (name, why) of the configs that went down in this read: told together below
    rose: list[str] = []

    with session() as db:
        by_name = {c.name: c for c in db.scalars(select(Config))}
        seen = set()
        direct_pass = sum(1 for r in rows if r["status"] == "up" and r["name"] in by_name and _direct_tcp(by_name[r["name"]].meta))          # the direct configs whose FULL test passes in this read

        for r in rows:
            c = by_name.get(r["name"])

            if c is None and copy:
                continue

            if c is None:
                c = Config(name=r["name"], created_at=now)
                db.add(c)
                db.flush()
                emit(db, "info", "configs", f"Config {r['name']} appeared on the probe.", r["name"])

            seen.add(r["name"])
            meta = dict(c.meta or {})
            overridden = False
            hold = False

            if _direct_tcp(meta):          # direct TCP: down only when the port really does not open from Iran
                reach = meta.get("reach") or {}
                fresh = now - int(reach.get("at", 0)) < REACH_TTL * 6

                if r["status"] == "down":
                    down_tcp.append(c.name)

                    if reach.get("ok") and fresh and direct_pass >= SIBLINGS_PASS:          # the probe's path works for the other direct configs: this one's own fault (a foreign server whose DNS or internet is dead looked like this on 2026-11-04) is not hidden behind its open port
                        r = {**r, "error": f"the port opens from Iran, but the full test through it fails while {direct_pass} other direct configs pass it: the server behind this port does not carry traffic (its DNS or its internet)"}
                    elif reach.get("ok") and fresh:
                        r = {**r, "status": "up", "ping_ms": reach.get("ms"), "error": "the port opens from Iran (the delay is the connect time); the probe's full proxy test does not pass from a data centre"}
                        overridden = True
                    elif reach.get("ok") is False and fresh:
                        r = {**r, "error": "the port does not open from Iran: the address is filtered or its server is off"}
                    elif fast:
                        hold = True        # no fresh answer from Iran yet: the quick read does not call it down
                elif r["status"] == "up" and reach:
                    meta.pop("reach", None)

            rescued = None if overridden else witness.rescue(r, second.get(r["name"]), now)          # the main probe says down, a second vantage gets through: its own network is what fails

            if rescued:
                r, overridden = rescued, True
                meta["witness"] = {"by": second[r["name"]]["by"], "at": now}
            else:
                meta.pop("witness", None)

            if standin:
                meta["standin"] = {"by": r.get("by", ""), "at": now}
            else:
                meta.pop("standin", None)

            old = c.status
            probe_test = int(r["checked_at"] or 0) or now // 30 * 30          # (a probe that sends no time of its test: one test per 30 s is assumed)

            if settle:
                status, meta["pend"] = settle_config(old, r["status"], meta.get("pend"), probe_test)

                if hold and status == "down" and old != "down":
                    status = old
                    held.append(c.name)
            else:                            # the second look of one round (after a reachability answer): only a measured override moves the status; nothing is counted twice
                status = r["status"] if overridden else old

            c.slug, c.port, c.enabled = r["slug"], r["port"], r["enabled"]
            c.ping_ms, c.checked_at = r["ping_ms"], r["checked_at"] or now

            if status == r["status"]:           # the reason of a read that did not move the status is not shown: one lost test is not a dead config
                c.last_error = r["error"]

            if r["down_mbps"] is not None:
                if r["speed_at"] and r["speed_at"] != c.speed_at:           # a NEW speed test of the probe: its number joins the history the Doctor compares the next one with (services/userq.py)
                    meta["speed_hist"] = [*(meta.get("speed_hist") or []), [now, r["down_mbps"], r["up_mbps"]]][-30:]

                c.down_mbps, c.up_mbps, c.speed_at = r["down_mbps"], r["up_mbps"], r["speed_at"]

            if status != old:
                c.status, c.status_since = status, now
                flips = [t for t in meta.get("flips") or [] if now - t < FLAP_WINDOW] + ([now] if old not in ("", "unknown") else [])      # the first status of a new config is not a flip
                meta["flips"] = flips[-20:]
                quiet = int(meta.get("quiet_until") or 0)
                why = r["error"] or "the probe gets no answer through it"

                if now < quiet:
                    meta["quiet_until"] = now + FLAP_WINDOW          # still flipping: the quiet lasts until it kept one status for the whole window
                elif len(flips) >= FLAP_FLIPS:
                    meta["quiet_until"] = now + FLAP_WINDOW
                    emit(db, "warn", "configs", f"Config {c.name} is unstable: {len(flips)} changes in the last {FLAP_WINDOW // 3600} hours ({why}). No more events for it until it keeps one status for {FLAP_WINDOW // 3600} hours.", c.name)
                elif status == "down":
                    fell.append((c.name, why))
                elif status == "up" and old == "down":
                    rose.append(c.name)

            c.meta = meta

            if settle and (not fast or now - _SAMPLED.get(c.id, 0) >= SAMPLE_EVERY):
                _SAMPLED[c.id] = now
                db.add(ConfigSample(config_id=c.id, ts=now, up=r["status"] == "up", ping_ms=r["ping_ms"]))

        for name, c in by_name.items():
            if name not in seen and not copy:          # a copy's list: a config it does not name is not gone
                emit(db, "warn", "configs", f"Config {name} is gone from the probe; removed from the list.", name)
                db.delete(c)

        _tell_changes(db, fell, rose)
        db.flush()

        if not fast:
            db.execute(delete(ConfigSample).where(ConfigSample.ts < now - KEEP_SAMPLES_SECONDS))

    if not fast:
        log.info("sync ok configs=%s up=%s", len(rows), sum(1 for r in rows if r["status"] == "up"))

    return held if fast else down_tcp


_PROBE_DOWN = {"at": 0}
_STANDIN = {"by": ""}          # (1.69.409) the witness that is read in place of the probes right now ("" = none): said once when it starts and once when it is over


def _standin_rows(pending: set[str], why: str) -> list[dict]:
    """No probe answers: what the second vantage says about the configs the panel has (`witness.standin`), or [] - then the read is skipped like before."""
    with session() as db:
        known = {c.name for c in db.scalars(select(Config))} - pending

    rows = witness.standin(witness.read(), known, int(time.time()))
    by = rows[0].get("by", "witness") if rows else ""

    if by and _STANDIN["by"] != by:
        with session() as db:
            emit(db, "warn", "probe", f"{why.capitalize()}. The configs are tested from {by}, the second vantage, until it is back: only the tests it passes are written, nothing is added or removed.", "")

    _STANDIN["by"] = by
    return rows


def _standin_over() -> None:
    if _STANDIN["by"]:
        log.info("the probe answers again: %s no longer stands in", _STANDIN["by"])

        with session() as db:
            emit(db, "ok", "probe", f"The probe answers again; {_STANDIN['by']} no longer stands in for it.", "")

        _STANDIN["by"] = ""


def emit_once_probe_down(db, why: str) -> None:
    now = int(time.time())

    if now - _PROBE_DOWN["at"] > 1800:
        _PROBE_DOWN["at"] = now
        emit(db, "bad", "probe", f"The probe does not answer: {why}", "")


# ------------------------------------------------------------------ changes through the probe
def add(uri: str, name: str = "", group: str = "") -> str:
    uri = uri.strip()

    if not uri.startswith(_SCHEMES):
        raise ValueError("paste a vless://, vmess://, trojan:// or ss:// link")

    wait_for_deletes()

    wanted = clean_name(name or link_name(uri))

    if not wanted:
        raise ValueError("give the config a name")

    with session() as db:
        if db.scalar(select(Config).where(Config.name == wanted)):
            raise ValueError(f"a config named {wanted} exists")

    probe.add_config(with_name(uri, wanted))

    with session() as db:
        c = Config(name=wanted, group=group[:64], status="unknown", status_since=int(time.time()), meta=meta_from_uri(uri))
        db.add(c)
        emit(db, "info", "configs", f"Config {wanted} added" + (f" to group {group}" if group else "") + ".", wanted)

    return wanted


def update(name: str, uri: str = "", new_name: str = "", group: str | None = None, tunnel: str | None = None, cdn_port: str | None = None) -> None:
    with session() as db:
        c = db.scalar(select(Config).where(Config.name == name))

        if c is None:
            raise ValueError("config not found")

    new_clean = clean_name(new_name) if new_name else ""

    if uri or (new_clean and new_clean != name):
        if uri and not uri.strip().startswith(_SCHEMES):
            raise ValueError("this is not a config link")

        probe.update_config(name, with_name(uri, new_clean or name) if uri else "", new_clean)

    with session() as db:
        c = db.scalar(select(Config).where(Config.name == name))

        if new_clean and new_clean != name:
            c.name = new_clean

        if uri:
            c.meta = meta_from_uri(uri)

        if group is not None:
            c.group = group[:64]

        if tunnel is not None:
            c.tunnel = tunnel[:80]

        if cdn_port is not None:
            c.cdn_port = cdn_port[:8]

        emit(db, "info", "configs", f"Config {name} changed" + (f" (now {new_clean})" if new_clean and new_clean != name else "") + ".", c.name)


def remove(name: str) -> None:
    probe.delete_config(name)

    with session() as db:
        c = db.scalar(select(Config).where(Config.name == name))

        if c is not None:
            db.delete(c)

        emit(db, "warn", "configs", f"Config {name} deleted from the probe.", name)


_PENDING: set[str] = set()      # names being deleted on the probe right now: the sync must not bring them back meanwhile
_PLOCK = threading.Lock()


def wait_for_deletes(limit: float = 120.0) -> None:
    """A delete told to the probe in the background must be finished before anything is added again (the probe would still hold the old config
    and refuse the new one as "already exists")."""
    end = time.monotonic() + limit

    while time.monotonic() < end:
        with _PLOCK:
            if not _PENDING:
                return

        time.sleep(0.4)


def _spawn(fn, *args) -> None:
    threading.Thread(target=fn, args=args, daemon=True).start()


def remove_fast(names: list[str]) -> dict:
    """Delete configs at once for the user: the rows (and their samples) go from the panel in this call, the probe is told in the
    background with ONE bulk call (the probe needs seconds per config to restart its services). If the probe refuses, a warning
    event says so and the config comes back with the next sync."""
    names = [n for n in dict.fromkeys(names) if n]

    if not names:
        return {"deleted": 0}

    with session() as db:
        rows = list(db.scalars(select(Config).where(Config.name.in_(names))))

        for c in rows:
            db.delete(c)

        emit(db, "warn", "configs", f"Config {rows[0].name} deleted." if len(rows) == 1 else f"{len(rows)} configs deleted.", rows[0].name if len(rows) == 1 else "")

    with _PLOCK:
        _PENDING.update(names)

    _spawn(_probe_delete, names)
    return {"deleted": len(rows)}


def _probe_delete(names: list[str]) -> None:
    try:
        failed = {n: why for n, why in probe.delete_many(names).items() if why is not None}
    except RuntimeError as e:
        failed = {n: str(e)[:100] for n in names}
    finally:
        with _PLOCK:
            _PENDING.difference_update(names)

    if failed:
        first = next(iter(failed))

        with session() as db:
            emit(db, "bad", "configs", f"{len(failed)} configs could not be deleted on the probe (for example {first}: {failed[first]}); they come back with the next sync.", first)

# ------------------------------------------------------------------ subscriptions
def is_info_node(name: str) -> bool:
    """Pure: the first line of a panel's subscription is the usage of the user ("nikatel-test-nikatel-bot 3.95 GB", "... 366 D"), a vmess link to nowhere: it is no config and its name changes with every use.
    The panel's own test user (`panels.TEST_USER_PREFIX`) is the one it can be sure about."""
    return str(name or "").lower().startswith("nikatel-test-")


def fetch_subscription(url: str) -> list[dict]:
    """Download and decode; returns [{name, uri, proto}] - nothing is added yet."""
    if not re.match(r"^https?://", url or ""):
        raise ValueError("the subscription link must start with http:// or https://")

    from .. import netguard

    try:
        for _ in range(6):          # (the redirects are followed here, not by httpx: every address on the way is looked at - a public link that redirects to 127.0.0.1 is the same look inside)
            netguard.check_public_url(url)
            r = httpx.get(url, timeout=40, follow_redirects=False, headers={"User-Agent": "v2rayN/6.0"})
            where = getattr(r, "headers", {}).get("location") if getattr(r, "is_redirect", False) else None

            if not where:
                break

            url = urllib.parse.urljoin(url, where)
        else:
            raise RuntimeError("the subscription link redirects too many times")
    except httpx.HTTPError as e:
        raise RuntimeError(f"could not download the subscription: {str(e)[:80]}")

    if r.status_code >= 400:
        raise RuntimeError(f"the subscription answered HTTP {r.status_code}")

    links = decode_subscription(r.content)

    if not links:
        raise RuntimeError("no vless / vmess / trojan / ss links in this subscription")

    nodes = [{"name": clean_name(link_name(u)) or f"node{i + 1}", "uri": u, "proto": u.split("://", 1)[0]} for i, u in enumerate(links)]
    return [n for n in nodes if not is_info_node(n["name"])]


def endpoint_sig(meta: dict | None) -> tuple | None:
    """What makes two configs the same node for the probe: protocol, address, port, transport and security (the user id and the name do not count)."""
    m = meta or {}

    if not m.get("address"):
        return None

    return tuple(str(m.get(k) or "") for k in ("proto", "address", "port", "network", "security"))


def _alt_name(group: str, node: str) -> str:
    return clean_name(f"{group} {node}")


def import_subscription(name: str, url: str, picks: list[str] | None = None, prefix: str = "") -> dict:
    """Add the chosen nodes (or, with picks=None, every node the operator did not untick) as configs of group `name`. Existing names are skipped.
    With `prefix` every config is named `<prefix> <node>` so a panel's test nodes never clash with hand-added ones. A node whose name the probe
    already holds under another config (the probe compares names without punctuation: "Turkey-2" is "Turkey 2") is added as "<group> <node>"."""
    name = clean_name(name)

    if not name:
        raise ValueError("give the group a name")

    wait_for_deletes()
    nodes = fetch_subscription(url)
    added, skipped, failed = [], [], []

    with session() as db:
        rows_now = list(db.scalars(select(Config)))
        existing = {c.name for c in rows_now}
        ungrouped = {c.name for c in rows_now if not c.group}      # on the probe already, but in no group yet (the sync job registered them first)
        sub = db.scalar(select(Subscription).where(Subscription.name == name)) or Subscription(name=name, url=url)
        sub.url = url
        excluded = set(sub.excluded or [])
        db.add(sub)

    todo, regroup, final = [], [], {}       # final: node name -> the name of its config
    by_name = {c.name: c for c in rows_now}

    for n in nodes:
        if picks is not None and n["name"] not in picks:
            continue

        if picks is None and n["name"] in excluded:
            continue

        full = clean_name(f"{prefix} {n['name']}" if prefix else n["name"])
        orig = clean_name(n["name"])
        twin = by_name.get(orig) if prefix and orig != full else None      # the probe already tests this node under its own name (the prefix only keeps a panel's test nodes apart from hand-added ones)
        sig = endpoint_sig(meta_from_uri(n["uri"]))

        if twin is not None and sig and endpoint_sig(twin.meta) == sig and full not in existing:      # the same name and the same endpoint: a second copy would only double the list
            skipped.append(twin.name)
            final[n["name"]] = twin.name
            continue

        if full in existing:
            skipped.append(full)
            final[n["name"]] = full

            if full in ungrouped:
                regroup.append(full)

            continue

        alt = _alt_name(name, n["name"])

        if alt in existing and alt != full:      # an earlier import already had to use the longer name
            skipped.append(alt)
            final[n["name"]] = alt

            if alt in ungrouped:
                regroup.append(alt)

            continue

        todo.append((n["name"], full, n["uri"]))

    def add_batch(items: list[tuple[str, str, str]]) -> dict[str, str | None]:
        try:
            return probe.add_many([{"uri": with_name(uri, cname), "name": cname} for _node, cname, uri in items])
        except RuntimeError as e:
            return {cname: str(e)[:60] for _node, cname, _uri in items}

    if todo:   # one call for all of them: the probe restarts its services once, not once per config
        res = add_batch(todo)
        clash = [(node, _alt_name(name, node), uri) for node, cname, uri in todo if "already exists" in str(res.get(cname) or "") and _alt_name(name, node) != cname]

        if clash:
            res.update(add_batch(clash))

        names_of = {node: cname for node, cname, _uri in todo}
        names_of.update({node: alt for node, alt, _uri in clash})

        for node, cname, uri in todo:
            use = names_of[node]
            why = res.get(use, "no answer for this one")

            if why:
                failed.append(f"{use}: {str(why)[:60]}")
                continue

            regroup.append(use)            # the sync job may have registered it a moment ago without a group: it joins this one

            try:
                with session() as db:
                    if db.scalar(select(Config).where(Config.name == use)) is None:
                        db.add(Config(name=use, group=name, status="unknown", status_since=int(time.time()), meta=meta_from_uri(uri)))
            except IntegrityError:          # registered by the sync job in the same instant: the regroup below puts it in the group
                pass

            added.append(use)
            final[node] = use
            existing.add(use)

    if regroup:
        with session() as db:
            for c in db.scalars(select(Config).where(Config.name.in_(regroup), Config.group == "")):
                c.group = name

    with session() as db:
        sub = db.scalar(select(Subscription).where(Subscription.name == name))
        mine = {c.name for c in rows_now if c.group == name} | set(added) | set(regroup)      # the configs of this group, old and new

        def cfg_of(n: dict) -> str | None:
            for c in (final.get(n["name"]), clean_name(f"{prefix} {n['name']}" if prefix else n["name"]), _alt_name(name, n["name"])):
                if c and c in mine:
                    return c

            return None

        order = [x for x in dict.fromkeys(cfg_of(n) for n in nodes) if x]      # the order of the WHOLE subscription, not only of the nodes picked this time
        sub.nodes = order + [x for x in (sub.nodes or []) if x not in order] if picks is not None else order
        sub.last_import = int(time.time())
        emit(db, "info", "configs", f"Subscription {name}: {len(added)} configs added, {len(skipped)} already there, {len(failed)} failed.", name)

    return {"added": added, "skipped": skipped, "failed": failed}


def _link_key(uri: str) -> tuple:
    """A link without its name: two links with the same key are the same config."""
    from urllib.parse import parse_qs, urlsplit

    try:
        sp = urlsplit(uri.strip())

        if sp.scheme == "vmess":
            raw = uri.strip()[8:].split("#", 1)[0]
            j = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)))
            j.pop("ps", None)
            return ("vmess", tuple(sorted((k, str(v)) for k, v in j.items())))

        return (sp.scheme, sp.username, sp.hostname, sp.port, tuple(sorted((k, v[0]) for k, v in parse_qs(sp.query).items())))
    except (ValueError, UnicodeError):
        return (uri,)


_SUB_SIG: dict[str, tuple[str, float]] = {}      # group -> (what its last complete look saw, when)
_FOLLOW_AT = [0.0]                                # when the groups are to follow at once (0 = nobody asked)
_TOLD_GONE: dict[str, float] = {}


def follow_soon(delay: int = FOLLOW_SOON) -> None:
    """A host of a PasarGuard panel was made, changed or deleted: the groups follow their subscriptions `delay` seconds from now (the job `subscriptions-soon` does it). Calls in a row are one run."""
    if not _FOLLOW_AT[0]:
        _FOLLOW_AT[0] = time.time() + delay


def follow_due() -> None:
    """Job (every 10 s): runs the follow that `follow_soon` asked for, once its moment has come."""
    at = _FOLLOW_AT[0]

    if not at or time.time() < at:
        return

    _FOLLOW_AT[0] = 0.0
    sync_all_subscriptions()


def _sub_sig(name: str, nodes: list[dict], excluded: set[str]) -> str:
    """What a look at a group saw: the nodes of its subscription with their links, the unticked ones, every config the probe holds and the group's own list. Equal twice = nothing to do."""
    with session() as db:
        held = sorted(db.scalars(select(Config.name)))
        sub = db.scalar(select(Subscription).where(Subscription.name == name))
        known = sorted(sub.nodes or []) if sub is not None else []

    return hashlib.sha1(json.dumps([sorted((n["name"], n["uri"]) for n in nodes), sorted(excluded), held, known]).encode(), usedforsecurity=False).hexdigest()


def sync_all_subscriptions() -> None:
    """Job (every FOLLOW_EVERY seconds, 1.69.221; every six hours before): every group that has a saved subscription link follows it again - a config the owner adds to the subscription is under the probe's eyes within minutes
    (at once after a host is changed in the panel, `follow_soon`), one that left is forgotten. A look that finds nothing changed costs one download and writes nothing.
    Without it the Configs monitoring was a snapshot of the day the link was pasted (10-11): twenty configs of the real subscription were never watched."""
    from .. import jobs

    with session() as db:
        names = [s.name for s in db.scalars(select(Subscription)) if s.url]

    for n in names:
        if jobs.stopping():
            return

        try:
            sync_subscription(n)
        except (ValueError, RuntimeError) as e:
            log.warning("subscription %s could not be followed: %s", n, str(e)[:120])


def settle_links(nodes: list[dict], watched: dict[str, str], wild: set[str] | None, snis: dict[str, str] | None = None) -> list[dict]:
    """Pure (1.69.403; the owner, 2026-12-24: "every update of the subscription brings a random subdomain, and the old names go on working"). A host whose address is `*.name` gives
    every download another first label; the config the probe holds must not change with it (its name is what the DNS records, the moves and the Doctor know). So a downloaded link
    whose address is one label under a wildcard host, while the watched address is that `name` itself or another label under it, comes back with the watched address.
    nodes: [{name, uri, ...}] as downloaded; watched: {node name: the address the probe holds now}; wild: the `*.name` addresses of the hosts of the panels - None when they could
    not be read: then only a link that gained exactly one label in front of the watched address is held.
    (1.69.407) The same for the TLS name: a host whose SNI is `*.name` gives every download another one; `snis` = {node name: the SNI the probe holds now} keeps it (with no host list: a name under the same parent)."""
    out = []

    for n in nodes:
        old = str(watched.get(n["name"]) or "").lower().strip(".")
        new = str(meta_from_uri(n["uri"]).get("address") or "").lower().strip(".")

        if old and new and old != new:
            label, _, rest = new.partition(".")
            held = bool(label and rest) and (rest == old if wild is None else ("*." + rest) in wild and (old == rest or old.partition(".")[2] == rest))

            if held:
                n = {**n, "uri": with_host(n["uri"], old)}

        old = str((snis or {}).get(n["name"]) or "").lower().strip(".")
        new = str(meta_from_uri(n["uri"]).get("sni") or "").lower().strip(".")

        if old and new and old != new:
            label, _, rest = new.partition(".")

            if label and rest and old.partition(".")[2] == rest and (wild is None or ("*." + rest) in wild):
                n = {**n, "uri": with_sni(n["uri"], old)}

        out.append(n)

    return out


def _wild_hosts() -> set[str] | None:
    """The `*.name` addresses of the hosts of every PasarGuard panel (one read-only question each, the last reading when a panel is silent); None when nothing could be read. Tests replace this."""
    from . import failover

    names, err = failover._host_ports()
    return None if (err and not names) else {n for n in [*names, *(s for v in failover._WILD_SNI.values() for s in v)] if n.startswith("*.") and "*" not in n[2:]}


def _settled(name: str, nodes: list[dict]) -> list[dict]:
    """The downloaded nodes of group `name`, each with the address its config is watched on when only the random label of a wildcard host differs (`settle_links`). The panels are asked only when a link differs at all."""
    with session() as db:
        rows = list(db.scalars(select(Config).where(Config.group == name)))
        addr = {c.name: str((c.meta or {}).get("address") or "").lower() for c in rows}
        sni = {c.name: str((c.meta or {}).get("sni") or "").lower() for c in rows}

    watched, snis = {}, {}

    for n in nodes:
        cn = next((c for c in (clean_name(n["name"]), _alt_name(name, n["name"])) if c in addr), None)
        m = meta_from_uri(n["uri"]) if cn else {}

        if cn and addr[cn] and addr[cn] != str(m.get("address") or "").lower():
            watched[n["name"]] = addr[cn]

        if cn and sni[cn] and m.get("sni") and sni[cn] != str(m.get("sni")).lower():
            snis[n["name"]] = sni[cn]

    return settle_links(nodes, watched, _wild_hosts(), snis) if (watched or snis) else nodes


def sync_subscription(name: str, force: bool = False) -> dict:
    """Make the group equal to its subscription: nodes that are new are added, nodes whose link changed get the new link, nodes that left the subscription
    or that the operator unticked are removed. The list then follows the order of the subscription.
    `force` (the operator's own button) does the whole look even when the last one saw exactly the same; the job does not repeat a look that found nothing to change (FOLLOW_FULL)."""
    with session() as db:
        sub = db.scalar(select(Subscription).where(Subscription.name == name))

        if sub is None or not sub.url:
            raise ValueError("no saved link for this group: paste the subscription link first")

        url, excluded, known = sub.url, set(sub.excluded or []), list(sub.nodes or [])

    wait_for_deletes()
    nodes = _settled(name, fetch_subscription(url))          # (1.69.403: the random first label of a wildcard host is not a change)
    node_names = {n["name"] for n in nodes}
    total = len(nodes) - len(excluded & node_names)
    seen = _SUB_SIG.get(name)

    if not force and seen is not None and seen[0] == _sub_sig(name, nodes, excluded) and time.time() - seen[1] < FOLLOW_FULL:
        return {"added": [], "updated": [], "removed": 0, "failed": [], "total": total, "same": True}

    with session() as db:
        mine = {c.name: c for c in db.scalars(select(Config).where(Config.group == name))}
        have = {c.name: c.id for c in mine.values()}

    def config_of(node: str) -> str | None:
        for cand in (clean_name(node), _alt_name(name, node)):
            if cand in have:
                return cand

        return None

    # 1. gone: imported earlier, no longer in the subscription - or unticked
    gone = [cn for cn in known if cn in have and not any(config_of(n) == cn for n in node_names - excluded)]

    missing = [cn for cn in gone if not any(config_of(n) == cn for n in node_names)]          # (not the unticked ones: those are the operator's own choice)
    held_back: list[str] = []

    if len(missing) > max(DROP_AT_ONCE, len(known) // 2) and not force:          # the job runs every few minutes now: a panel that answers half-empty for a moment must not empty the list
        held_back = list(missing)

        if time.time() - _TOLD_GONE.get(name, 0) > 24 * 3600:
            _TOLD_GONE[name] = time.time()

            with session() as db:
                emit(db, "warn", "configs", f"Group {name}: its subscription lacks {len(missing)} of its {len(known)} nodes now. They are not removed (a half-empty answer is likelier than that many hosts gone); press Sync on the group if that is what you meant.", name)

        gone = [cn for cn in gone if cn not in missing]

    removed = remove_fast(gone)["deleted"] if gone else 0
    # 2. changed links
    changes = []

    for n in nodes:
        cn = config_of(n["name"])

        if cn and n["name"] not in excluded and cn not in gone:
            try:
                if _link_key(probe.config_uri(cn)) != _link_key(n["uri"]):
                    changes.append({"name": cn, "uri": with_name(n["uri"], cn)})
            except RuntimeError:
                continue

    updated, failed = [], []

    if changes:
        try:
            res = probe.update_many(changes)
        except RuntimeError as e:
            res = {c["name"]: str(e)[:60] for c in changes}

        for c in changes:
            if res.get(c["name"]):
                failed.append(f"{c['name']}: {res[c['name']]}")
            else:
                updated.append(c["name"])

        if updated:
            with session() as db:
                for c in db.scalars(select(Config).where(Config.name.in_(updated))):
                    uri = next(n["uri"] for n in nodes if config_of(n["name"]) == c.name)
                    c.meta = meta_from_uri(uri)

    # 3. new nodes, in one call; then the order of the subscription
    imp = import_subscription(name, url)
    failed += imp["failed"]

    if held_back:          # (import_subscription writes the order of the nodes it saw: those held back keep their place in the group's list, so a later, real removal is still seen)
        with session() as db:
            sub = db.scalar(select(Subscription).where(Subscription.name == name))
            sub.nodes = list(dict.fromkeys([*(sub.nodes or []), *held_back]))

    if imp["added"] or updated or removed:          # (1.69.215: the job runs every few hours - a look that changed nothing writes nothing)
        with session() as db:
            emit(db, "info", "configs", f"Group {name} follows its subscription: {len(imp['added'])} added, {len(updated)} updated, {removed} removed.", name)

    if not failed:          # a complete look: the next one that sees the same stops after the download
        _SUB_SIG[name] = (_sub_sig(name, nodes, excluded), time.time())
    else:
        _SUB_SIG.pop(name, None)

    return {"added": imp["added"], "updated": updated, "removed": removed, "failed": failed, "total": total}
