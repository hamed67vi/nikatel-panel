"""Tunnel test: before you commit to a pair of servers, build a temporary tunnel between them, measure
it (latency, jitter, loss over GRE; real download speed through a forwarded port) and remove it again.
Nothing stays on the servers; the result is kept in action_log."""
from __future__ import annotations

import contextlib
import contextvars
import re
import threading
import time

from sqlalchemy import select

from ..db import session
from ..log import get_logger, known_stop_or_crash
from ..models import ActionLog, Server, Tunnel
from ..ssh import Node, SSHError, run_action, run_script
from . import builder, linkmodels
from .tunnels import link_of

log = get_logger("tunnel-test")
TEST_PORT = 39400          # forwarded port used by the speed test (listen on Iran, sink on foreign)


def jitter_from_pings(out: str) -> tuple[float | None, float | None, float | None]:
    """(avg ms, jitter ms, loss %) from `ping` output with per-packet times."""
    times = [float(x) for x in re.findall(r"time=([\d.]+)", str(out))]
    m = re.search(r"(\d+) packets transmitted, (\d+) received", str(out))
    loss = round(100.0 - int(m.group(2)) * 100.0 / int(m.group(1)), 1) if m and int(m.group(1)) else None

    if not times:
        return None, None, loss

    avg = sum(times) / len(times)
    jitter = sum(abs(t - avg) for t in times) / len(times)
    return round(avg, 1), round(jitter, 1), loss


def score(avg: float | None, jitter: float | None, loss: float | None, mbps: float | None) -> int:
    """0-100, what the USER gets: speed and ping first, then loss and jitter (`userscore`)."""
    from .userscore import user_score

    return user_score({"latency_ms": avg, "jitter_ms": jitter, "loss_pct": loss, "down_mbps": mbps})


def quality(tunnel_id: int, speed: bool = True) -> dict:
    """Latency / jitter / loss over the GRE link of an EXISTING tunnel (30 pings from the Iran side) and a
    score. The speed is not measured here: that needs the temporary tunnel of the pair test, or a dedicated
    test port. Stored in the tunnel record and shown in the list. A tunnel with a test door is measured
    through the door, speed included - `speed=False` asks it pings only (the quality job of every half hour,
    1.69.226: no data is moved, the last speed stays in the window; the bandwidth job measures the speed)."""
    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None:
            raise ValueError("tunnel not found")

        has_door = bool((t.record or {}).get("test_port") and (t.secrets or {}).get("test_key"))

        iface, peer = link_of(t)

        if not has_door and (not peer or t.type not in ("backhaul", "gre")):
            raise ValueError("this tunnel has no GRE link or test door to measure")

        node, name = Node(t.iran.host, t.iran.ssh_user, t.iran.ssh_port), t.name

    if has_door:   # BackPack / Paqet / Chisel: through the real tunnel, speed included (or pings only)
        from . import build_other

        return build_other.quality(tunnel_id, secs=4 if speed else 0)

    out = run_script(node, "gre_pings", {"IFACE": iface, "PEER": peer}, timeout=45)
    avg, jit, loss = jitter_from_pings(out)

    if not iface and (loss is None or loss >= 100):   # no GRE link of its own: the ping goes to the foreign server's public address, and that may simply ignore ping
        raise ValueError("the foreign server does not answer ping from the Iran server (ICMP is filtered); this tunnel has no GRE link to measure, its data path is checked by the health check instead")
    q = {"latency_ms": avg, "jitter_ms": jit, "loss_pct": loss, "score": score(avg, jit, loss, None), "at": int(time.time())}

    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is not None:
            rec = dict(t.record or {})
            rec["quality"] = q
            t.record = rec

    return {"name": name, **q}


def quality_all_start(source: str = "manual") -> int:
    """The quality of every tunnel (10 s of pings each; the Iran servers in parallel, the tunnels of one server one after the other) as an action. Read only."""
    from . import autopilot

    def work(aid: int) -> None:
        out = quality_all()

        for r in out:
            _say(aid, f"{r.get(chr(110) + chr(97) + chr(109) + chr(101), r.get(chr(105) + chr(100)))}: " + (("error: " + r["error"]) if r.get("error") else f"score {r.get(chr(115) + chr(99) + chr(111) + chr(114) + chr(101))}/100"))

        good = sum(1 for r in out if not r.get("error"))
        _say(aid, f"Measured {good} of {len(out)} tunnel" + ("s" if len(out) != 1 else "") + ".", done=True, ok=good == len(out))

    return autopilot._start("quality of all tunnels", work, action="quality", source=source, allow_read_only=True)


QUALITY_WORKERS = 6        # Iran servers measured at once (1.69.291)


def lanes_by_server(rows: list[tuple[int, int]]) -> list[list[int]]:
    """Pure: [(tunnel id, Iran server id)] -> one lane of tunnel ids per Iran server, in the order the servers and the tunnels were first seen. The tunnels of ONE Iran server are measured one after the other (a small
    server is never asked for two measurements at once), the servers in parallel."""
    lanes: dict[int, list[int]] = {}

    for tid, sid in rows:
        lanes.setdefault(sid, []).append(tid)

    return list(lanes.values())


def quality_all(speed: bool = True) -> list[dict]:
    """Every tunnel; `speed=False` = pings only through the doors (the job). (1.69.291, the owner: «a complete parallelization of the Doctor's tests») The job took 156 seconds one tunnel after the other: now every Iran server
    is a lane (its tunnels one after the other, `lanes_by_server`) and up to QUALITY_WORKERS lanes run at once; the answer keeps the order of the tunnels."""
    from concurrent.futures import ThreadPoolExecutor

    with session() as db:
        rows = [(t.id, t.iran_server_id) for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True)))]

    def one(tid: int) -> dict:
        try:
            return quality(tid, speed=speed)
        except (ValueError, RuntimeError, SSHError) as e:          # (1.69.274: a tunnel that carries nothing right now is a result, not a failed job)
            return {"id": tid, "error": str(e)[:120]}

    def lane(ids: list[int]) -> list[tuple[int, dict]]:
        return [(tid, one(tid)) for tid in ids]

    lanes = lanes_by_server(rows)
    done: dict[int, dict] = {}

    if lanes:
        with ThreadPoolExecutor(max(1, min(QUALITY_WORKERS, len(lanes)))) as ex:
            for part in ex.map(lane, lanes):
                done.update(part)

    return [done[tid] for tid, _sid in rows if tid in done]


LOSS_HIGH = 10.0           # % packet loss users feel (video stalls, slow pages)
LOSS_SOME = 3.0


def loss_level(loss: float | None) -> str:
    """Pure: how bad a packet loss is for the users. Shown only - nothing is repaired because of it."""
    if loss is None:
        return ""

    return "high" if loss >= LOSS_HIGH else "some" if loss >= LOSS_SOME else ""


def full_check() -> dict:
    """One button for everything: every tunnel is checked for real (are both sides up, does data pass), then its packet loss and
    latency are measured; the answer lists up / degraded / down and flags a loss that users will feel. Display only."""
    from concurrent.futures import ThreadPoolExecutor

    from . import actions

    states = {r["id"]: r for r in actions.health_all()}

    with session() as db:
        info = {t.id: (t.iran.name, t.foreign.name, dict(t.detail or {})) for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True)))}

    def one(tid: int) -> dict:
        try:
            return quality(tid)
        except (ValueError, SSHError) as e:
            return {"error": str(e)[:120]}

    with ThreadPoolExecutor(6) as ex:
        measured = dict(zip(info, ex.map(one, list(info))))

    rows = []

    for tid, (iran, foreign, det) in info.items():
        q, st_ = measured.get(tid, {}), states.get(tid, {})
        loss = q.get("loss_pct") if q.get("loss_pct") is not None else det.get("loss_pct")
        rows.append({"id": tid, "name": st_.get("name", str(tid)), "iran": iran, "foreign": foreign, "state": st_.get("state", "unknown"), "why": st_.get("why", ""),
                     "latency_ms": q.get("latency_ms"), "jitter_ms": q.get("jitter_ms"), "loss_pct": loss, "loss": loss_level(loss), "measured": "error" not in q})

    order = {"down": 0, "unknown": 1, "degraded": 2, "up": 3}
    rows.sort(key=lambda r: (order.get(r["state"], 1), -(r["loss_pct"] or 0), r["name"]))
    return {"rows": rows, **{k: sum(1 for r in rows if r["state"] == k) for k in order}, "high_loss": sum(1 for r in rows if r["loss"] == "high"), "some_loss": sum(1 for r in rows if r["loss"] == "some")}


def purge_stale() -> None:
    """Job hook (every 10 minutes): a temporary test tunnel older than 40 minutes belongs to a test that is gone (the panel restarted in the middle of it):
    it is removed from both servers, so that nothing hidden is left behind."""
    from ..models import is_temp

    if any(not j["done"] for j in _COMPARE.values()):
        return

    with session() as db:
        old = [t.id for t in db.scalars(select(Tunnel)) if is_temp(t.name) and time.time() - (t.created_at or 0) > 2400]

    for tid in old:
        try:
            builder.delete_tunnel(tid)
            log.info("removed a stale temporary test tunnel (#%s)", tid)
        except (ValueError, SSHError) as e:
            log.warning("stale temporary tunnel #%s not removed: %s", tid, str(e)[:100])


def purge_leftovers(iran_id: int, foreign_id: int) -> None:
    """Before a test: whatever an earlier test that was cut short (a restart of the panel) left on the two servers is removed, so the test port is free again."""
    with session() as db:
        nodes = [Node(s.host, s.ssh_user, s.ssh_port) for s in (db.get(Server, iran_id), db.get(Server, foreign_id)) if s is not None]

    for node in nodes:
        try:
            out = run_action(node, "purge_test_leftovers", {"TESTPORT": str(TEST_PORT)}, timeout=60)

            if "PURGED 0" not in out:
                log.info("test leftovers removed on %s: %s", node.host, out.strip()[-40:])
        except (SSHError, ValueError) as e:
            log.warning("could not purge test leftovers on %s: %s", node.host, e)


PULL_CAPPED = (4, 96_000_000)          # (1.69.318) the pull of a Backhaul pair test the Doctor asks for by itself: seconds and bytes at the most (by hand: curl for 12 s, as before)
_PULL: contextvars.ContextVar[tuple] = contextvars.ContextVar("pair_pull", default=(False, "pair-test"))
PULL_OF: dict[int, tuple] = {}          # test action id -> (capped?, the name its volume is counted under)


@contextlib.contextmanager
def pull_mode(capped: bool, what: str = "pair-test"):
    """(1.69.318) Inside the block a Backhaul pair test that is started (`start`) pulls for PULL_CAPPED at the most when `capped`, and its volume is counted under `what`. Every Backhaul pair test pulled one connection for
    12 seconds with no limit of bytes - 51 pulls and 6 GB in one day, up to 683 MB a pull - and none of it was counted in the day's volume of the tests."""
    token = _PULL.set((bool(capped), str(what)))

    try:
        yield
    finally:
        _PULL.reset(token)


def start(iran_id: int, foreign_id: int, transport: str = "tcpmux", link: str = "gre", install_wg: bool = False) -> int:
    """Validate and start; returns the action id of the test (the build has its own id in the story). `link`: what Backhaul runs over (gre, fou, wg); `install_wg`: the owner asked for this test, so
    wireguard-tools may be installed on a server that lacks it."""
    purge_leftovers(iran_id, foreign_id)

    with session() as db:
        names = {t.name for t in db.scalars(select(Tunnel))}

    n = 1

    while f"test-{n}" in names:
        n += 1

    name = f"test-{n}"
    build_aid = builder.start_build(iran_id, foreign_id, str(TEST_PORT), transport, forced_name=name, opts={"link": link, **({"install_wg": True} if install_wg and link in builder.NEEDS_WG_TOOL else {})} if link != "gre" else None)          # (a WireGuard link, carried or not: wireguard-tools may be installed when the OWNER started the test)

    with session() as db:
        entry = ActionLog(ref=name, action="tunnel_test", source="manual", story=[f"Temporary {transport if link == 'gre' else link + ':' + transport} tunnel {name} is being built (build #{build_aid})…"])
        db.add(entry)
        db.flush()
        aid = entry.id

    BUILD_OF[aid] = build_aid

    PULL_OF[aid] = _PULL.get()
    threading.Thread(target=_worker, args=(aid, build_aid, name, iran_id, foreign_id), name=f"tunnel-test-{name}", daemon=True).start()
    return aid


def _say(aid: int, line: str, done: bool | None = None, ok: bool | None = None) -> None:
    with session() as db:
        e = db.get(ActionLog, aid)

        if e is None:
            return

        e.story = list(e.story or []) + [line]

        if done:
            e.ok = ok
            e.finished_at = int(time.time())

    log.info("tunnel test #%s: %s", aid, line)


def _worker(aid: int, build_aid: int, name: str, iran_id: int = 0, foreign_id: int = 0) -> None:
    """Measure, then remove, then mark the test as done - so 'done' always means 'nothing is left behind'."""
    ok: bool | None = False
    verdict = ""

    try:
        ok, verdict = _run(aid, build_aid, name)
    except Exception as e:  # noqa: BLE001  thread boundary: known_stop_or_crash logs it
        known_stop_or_crash(log, "tunnel test", aid, e)
        verdict = f"Stopped: {str(e)[:160]}"
        ok = False
    finally:
        _safe_cleanup(aid, name, iran_id, foreign_id)
        _say(aid, verdict or "Finished.", done=True, ok=ok)


def _safe_cleanup(aid: int, name: str, iran_id: int = 0, foreign_id: int = 0) -> None:
    """`_cleanup`, whatever it raises: the story of the test must always be closed after it (an entry left open stays "running" on the page for ever)."""
    try:
        _cleanup(aid, name, iran_id, foreign_id)
    except Exception:  # thread boundary
        log.exception("tunnel test #%s: the cleanup crashed", aid)


def _cleanup(aid: int, name: str, iran_id: int = 0, foreign_id: int = 0) -> None:
    """Remove the temporary tunnel: the one with the test's name and - should the builder have given it another name - any tunnel
    of the pair that forwards only the test port."""
    with session() as db:
        ids = [t.id for t in db.scalars(select(Tunnel).where(Tunnel.name == name))]

        if iran_id and foreign_id:
            ids += [t.id for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == iran_id, Tunnel.foreign_server_id == foreign_id))
                    if t.id not in ids and [int(x) for x in (t.forwarded_ports or []) if str(x).isdigit()] == [TEST_PORT]]

    for tid in ids:
        try:
            res = builder.delete_tunnel(tid)
            _say(aid, "Removed the temporary tunnel: " + "; ".join(res))
        except (ValueError, SSHError) as e:
            _say(aid, f"Could not remove the temporary tunnel cleanly: {e}")


def _run(aid: int, build_aid: int, name: str) -> tuple[bool, str]:
    # wait for the build
    seen = 0

    for _ in range(200):
        time.sleep(3)

        with session() as db:
            b = db.get(ActionLog, build_aid)
            lines, fin, bok = (list(b.story or []), bool(b.finished_at), b.ok) if b is not None else ([], False, None)

        for ln in lines[seen:]:               # the steps of the build, as they happen: the operator sees what the test is doing
            _say(aid, ln)

        seen = len(lines)

        if fin:
            ok, story = bok, lines
            break
    else:
        raise RuntimeError("the build took too long")

    if not ok:
        return False, "Build failed: " + (story[-1] if story else "unknown reason")

    if build_aid in builder.CANCEL:
        return False, "Stopped by you."

    from . import testbudget

    _say(aid, "Built; measuring…")

    with session() as db:
        t = db.scalar(select(Tunnel).where(Tunnel.name == name))
        iran, foreign = Node(t.iran.host, t.iran.ssh_user, t.iran.ssh_port), Node(t.foreign.host, t.foreign.ssh_user, t.foreign.ssh_port)
        peer = t.foreign_tunnel_ip

    out = run_script(iran, "gre_pings", {"IFACE": name, "PEER": peer}, timeout=45)
    avg, jitter, loss = jitter_from_pings(out)
    _say(aid, f"GRE: latency {avg} ms, jitter {jitter} ms, loss {loss}% (30 pings)")

    mbps = None

    if build_aid in builder.CANCEL:
        return False, "Stopped by you."

    try:
        run_action(foreign, "speed_sink", {"PORT": str(TEST_PORT)})
        time.sleep(1)
        capped, what = PULL_OF.pop(aid, (False, "pair-test"))

        if capped:          # (1.69.318: the Doctor's own test - four seconds and 96 MB at the most)
            pulled = run_script(iran, "speed_pull_capped", {"PORT": str(TEST_PORT), "SECS": str(PULL_CAPPED[0]), "BYTES": str(PULL_CAPPED[1])}, timeout=40).strip()
        else:
            pulled = run_script(iran, "speed_pull", {"PORT": str(TEST_PORT)}, timeout=40).strip()

        m = re.search(r"SPEED=([\d.]+)", pulled)
        size = re.search(r"SIZE=(\d+)", pulled)
        testbudget.spend(int(size.group(1)) if size else 0, what)          # (the pull is test traffic too: it was never counted)
        _say(aid, "Pull: " + " ".join(pulled.split())[:220])              # bytes, seconds, who was on the socket: a number that is too good to be true can be checked

        if m and float(m.group(1)) > 0:
            mbps = round(float(m.group(1)) * 8 / 1e6, 1)
    except (SSHError, ValueError) as e:
        _say(aid, f"Speed test skipped: {e}")

    _say(aid, f"Download through the tunnel (foreign → Iran): {mbps if mbps is not None else 'not measured'} Mbps")
    sc = score(avg, jitter, loss, mbps)
    RESULTS[aid] = {"latency_ms": avg, "jitter_ms": jitter, "loss_pct": loss, "down_mbps": mbps, "score": sc}
    verdict = "excellent" if sc >= 75 else "usable" if sc >= 50 else "poor"
    return sc >= 50, f"Score {sc}/100 — {verdict}. Everything temporary was removed."


# ------------------------------------------------------------------ compare several transports, one after the other
RESULTS: dict[int, dict] = {}
BUILD_OF: dict[int, int] = {}   # test action id -> its build id (what Stop cancels)
# key, label, note, group, ticked by default
KINDS = [
    ("tcpmux", "Backhaul · TCP Mux", "over GRE, many users over few connections (recommended)", "Backhaul over GRE", True),
    ("tcp", "Backhaul · TCP", "over GRE, plain TCP, one connection per user", "Backhaul over GRE", True),
    ("wsmux", "Backhaul · WebSocket Mux", "over GRE, clear-text WebSocket, multiplexed", "Backhaul over GRE", False),
    ("wssmux", "Backhaul · WebSocket TLS Mux", "over GRE, TLS WebSocket, multiplexed", "Backhaul over GRE", False),
    ("wg:tcpmux", "Backhaul · TCP Mux over WireGuard", "an encrypted UDP link: passes where GRE is filtered, the kernel carries it", "Backhaul over another link", True),
    ("wg:tcp", "Backhaul · TCP over WireGuard", "an encrypted UDP link, plain TCP, one connection per user", "Backhaul over another link", False),
    ("fou:tcpmux", "Backhaul · TCP Mux over GRE-in-UDP (FOU)", "GRE inside one UDP port: passes where protocol 47 is filtered, not encrypted", "Backhaul over another link", False),
    ("gue:tcpmux", "Backhaul · TCP Mux over GRE-in-UDP (GUE)", "GRE inside one UDP port with the GUE header (another UDP shape than FOU), not encrypted", "Backhaul over another link", False),
    ("ipip:tcpmux", "Backhaul · TCP Mux over IPIP", "IP-in-IP (protocol 4): the lightest link, one per pair of servers, not encrypted", "Backhaul over another link", False),
    ("ipipfou:tcpmux", "Backhaul · TCP Mux over IPIP-in-UDP (FOU)", "IP-in-IP inside one UDP port, one per pair of servers, not encrypted", "Backhaul over another link", False),
    ("ipipgue:tcpmux", "Backhaul · TCP Mux over IPIP-in-UDP (GUE)", "IP-in-IP inside one UDP port with the GUE header, one per pair of servers, not encrypted", "Backhaul over another link", False),
    ("ipsec:tcpmux", "Backhaul · TCP Mux over IPsec (ESP)", "ESP (protocol 50), encrypted with AES-GCM, keys made by the panel", "Backhaul over another link", False),
    ("ipsecnat:tcpmux", "Backhaul · TCP Mux over IPsec in UDP (NAT-T)", "ESP inside one UDP port, encrypted with AES-GCM, keys made by the panel", "Backhaul over another link", False),
    ("l2tpv3:tcpmux", "Backhaul · TCP Mux over L2TPv3", "a static L2TPv3 pseudowire (protocol 115): passes a route that drops TCP / UDP / ICMP but lets GRE, ESP and L2TPv3 through (C-Tunnel); not encrypted", "Backhaul over another link", False),
    ("gretap:tcpmux", "Backhaul · TCP Mux over GRE-TAP", "ethernet over GRE (protocol 47): like GRE but an L2 pseudowire (C-Tunnel); not encrypted", "Backhaul over another link", False),
    ("vxlan:tcpmux", "Backhaul · TCP Mux over VXLAN", "ethernet over one UDP port (4789, VXLAN; C-Tunnel); not encrypted", "Backhaul over another link", False),
    ("geneve:tcpmux", "Backhaul · TCP Mux over Geneve", "ethernet over one UDP port (6081, Geneve; C-Tunnel); not encrypted", "Backhaul over another link", False),
    ("bp:tcpmux", "BackPack · TCP Mux", "many users over few connections", "BackPack", True),
    ("bp:tcp", "BackPack · TCP", "plain TCP", "BackPack", True),
    ("bp:stealth", "BackPack · TCP + Stealth", "looks like random bytes", "BackPack", True),
    ("bp:wss", "BackPack · WebSocket TLS", "TLS + decoy page", "BackPack", False),
    ("bp:wssmux", "BackPack · WebSocket TLS Mux", "TLS WebSocket, multiplexed", "BackPack", True),
    ("bp:ws", "BackPack · WebSocket", "clear-text WebSocket", "BackPack", False),
    ("bp:wsmux", "BackPack · WebSocket Mux", "clear-text, multiplexed", "BackPack", False),
    ("bp:kcp", "BackPack · UDP + KCP", "UDP must be open", "BackPack", False),
    ("bp:quic", "BackPack · UDP + QUIC", "UDP must be open", "BackPack", False),
    ("bp:pck", "BackPack · TCP + PCK", "raw TCP segments (root)", "BackPack", False),
    ("bp:xdi", "BackPack · xDi (ICMP)", "slow, last resort", "BackPack", False),
    ("bpd:udp", "BackPack Direct · UDP", "Iran dials, UDP", "BackPack Direct", True),
    ("bpd:quic", "BackPack Direct · QUIC", "Iran dials, QUIC", "BackPack Direct", False),
    ("bpd:pck", "BackPack Direct · PCK", "Iran dials, looks like TCP (root)", "BackPack Direct", True),
    ("bpd:xdi", "BackPack Direct · xDi (ICMP)", "Iran dials, inside ping (root)", "BackPack Direct", False),
    ("paqet", "Paqet · KCP raw sockets", "needs raw sockets", "Paqet", True),
    ("chisel", "Chisel · WebSocket", "HTTP WebSocket, one inbound port", "Chisel", True),
    ("chisel:tls", "Chisel · TLS WebSocket", "TLS WebSocket, one inbound port", "Chisel", False),
    ("chisel:fwd", "Chisel · forward WebSocket", "the Iran server dials: a customer's download is fast", "Chisel", True),
    ("chisel:fwdtls", "Chisel · forward TLS WebSocket", "the Iran server dials, TLS", "Chisel", False),
    ("xr:xhttps", "Xray · xhttps", "the Iran server dials: one long HTTPS POST per connection, no WebSocket, TLS with a pinned certificate", "Xray", False),
]
# Every Backhaul transport over every link model (the owner, 2026-10-20: "test the kinds of GRE with the Backhaul tunnel"): the list above has the models with TCP Mux (the one the Doctor uses) and WireGuard with TCP; the rest of the
# 9 x 4 grid is made here, so that the pair test (Compare, the API) can build and measure any of them. The night survey keeps its own short list (knowledge.READY): these kinds are tested when the owner asks.
_TRANSPORT_LABEL = {"tcp": ("TCP", "plain TCP, one connection per user"), "wsmux": ("WS Mux", "clear-text WebSocket, many users over few connections"), "wssmux": ("WSS Mux", "TLS WebSocket, many users over few connections")}
_HAVE = {k[0] for k in KINDS}
GRID_ONLY: set[str] = set()          # the kinds only the grid adds: the Doctor's standard order (knowledge.PRIOR) does not name them, a repair of a cut tunnel never walks the whole grid

for _link in linkmodels.LINKS + linkmodels.L2_LINKS:          # the nine plain models and the four L2 carriers (C-Tunnel): every Backhaul transport over each is a kind the pair test can build and measure
    if _link == "gre":
        continue

    for _tr, (_label, _note) in _TRANSPORT_LABEL.items():
        if f"{_link}:{_tr}" not in _HAVE:
            GRID_ONLY.add(f"{_link}:{_tr}")
            KINDS.append((f"{_link}:{_tr}", f"Backhaul · {_label} over {linkmodels.TITLE[_link]}", _note, "Backhaul over another link", False))

# The WireGuard links CARRIED inside Chisel (1.69.41): for the pair where raw GRE, ESP and every UDP port are filtered. Never in the Doctor's standard order (the slowest way); the owner tests them here and builds them from Create tunnel,
# and the Doctor tries them as the last resort of a cut when the link probe sees one pass (`autopilot._carrier_last_resort`).
_CARRIER_NOTE = {"wgchisel": "WireGuard inside a Chisel TLS WebSocket (one TCP port, the foreign server dials), for a route that filters GRE, ESP and UDP", "wgchiselfwd": "WireGuard inside a Chisel TLS WebSocket (one TCP port, the Iran server dials), for a route that filters GRE, ESP and UDP"}
_TRANSPORT_LABEL_ALL = {"tcpmux": ("TCP Mux", ""), **{k: (v[0], v[1]) for k, v in _TRANSPORT_LABEL.items()}}

for _link in linkmodels.CARRIER_LINKS:
    for _tr, (_label, _note) in _TRANSPORT_LABEL_ALL.items():
        GRID_ONLY.add(f"{_link}:{_tr}")
        KINDS.append((f"{_link}:{_tr}", f"Backhaul · {_label} over {linkmodels.NAMES[_link]}", _CARRIER_NOTE[_link] + (f"; {_note}" if _note else ""), "Backhaul over another link", False))

KIND_KEYS = {k[0] for k in KINDS}
_COMPARE: dict[str, dict] = {}
_COMPARE_LOCK = threading.Lock()


def kind_link(kind: str) -> str:
    """The link a Backhaul kind runs over: "gre" (the bare keys) or one of the other eight models of services/linkmodels.py ("wg", "fou", "gue", "ipip", "ipipfou", "ipipgue", "ipsec", "ipsecnat")."""
    link, _ = linkmodels.split_kind(kind)
    return link if link and link != "gre" else "gre"


def build_args(key: str) -> tuple[str, str, dict]:
    """A pair-test kind -> what a Create tunnel build takes: (the engine kind of the form, the transport, the options): "fou:tcpmux" -> ("backhaul", "tcpmux", {"link": "fou"}), "bp:wssmux" -> ("backpack", "wssmux", {}).
    The same turn of a key into a build that the API makes for the automatic type (a WireGuard link: the owner asked, the tools may be installed)."""
    kind, transport = kind_parts(key)
    link = kind_link(key)
    opts: dict = {}

    if kind == "backhaul" and link != "gre":
        opts["link"] = link

        if link == "wg":
            opts["install_wg"] = True

    return kind, transport, opts


def buildable_kinds() -> list[tuple]:
    """(1.69.295) `KINDS` without the ones the cores of today cannot run (`license.RETIRED_KINDS`): what the menus offer. The table itself keeps them - a row that still names one has its label."""
    from . import license

    return [k for k in KINDS if k[0] not in license.RETIRED_KINDS]


def kind_parts(kind: str) -> tuple[str, str]:
    """A test kind -> (builder kind, transport). Backhaul transports keep their bare key; "wg:tcpmux", "fou:tcpmux", "ipsec:tcp" ... are Backhaul over another link (`kind_link`)."""
    if kind in ("tcpmux", "tcp", "wsmux", "wssmux"):
        return "backhaul", kind

    if kind_link(kind) != "gre":
        return "backhaul", kind.split(":", 1)[1]

    if kind.startswith("bp:"):
        return "backpack", kind[3:]

    if kind.startswith("bpd:"):
        return "backpack_direct", kind[4:]

    if kind == "paqet":
        return "paqet", "kcp"

    if kind.startswith("xr:"):
        return "xray", kind[3:]

    return "chisel", {"chisel:tls": "wss", "chisel:fwd": "fws", "chisel:fwdtls": "fwss"}.get(kind, "ws")


CAPPED_SOURCES = ("survey-verify",)       # (1.69.282) the pair speed tests the Doctor asks for by itself: a stream stops by BYTES too (build_other.PAIR_STREAM_CAP). A test the owner asks for - Compare, Test now, the Smart test - and the tests of a repair are never capped.


def start_other(iran_id: int, foreign_id: int, kind: str, measure: str = "full", capped: bool = False) -> int:
    """A temporary BackPack / Paqet / Chisel tunnel: built (which measures it), then removed. Returns the test's action id. `capped`: its speed test stops a stream by bytes too (1.69.282)."""
    purge_leftovers(iran_id, foreign_id)
    from . import build_other

    k, tr = kind_parts(kind)

    with session() as db:
        names = {t.name for t in db.scalars(select(Tunnel))}

    n = 1

    while f"test-{n}" in names:
        n += 1

    name = f"test-{n}"
    build_aid = build_other.start_build(iran_id, foreign_id, str(TEST_PORT), k, tr, {}, forced_name=name, measure=measure, **({"capped": True} if capped else {}))

    with session() as db:
        entry = ActionLog(ref=name, action="tunnel_test", source="manual", story=[f"Temporary {kind} tunnel {name} is being built (build #{build_aid})…"])
        db.add(entry)
        db.flush()
        aid = entry.id

    BUILD_OF[aid] = build_aid

    threading.Thread(target=_other_worker, args=(aid, build_aid, name, iran_id, foreign_id), name=f"tunnel-test-{name}", daemon=True).start()
    return aid


def _other_worker(aid: int, build_aid: int, name: str, iran_id: int = 0, foreign_id: int = 0) -> None:
    ok: bool | None = False
    verdict = ""

    try:
        seen = 0

        for _ in range(200):
            time.sleep(3)

            with session() as db:
                b = db.get(ActionLog, build_aid)
                lines, fin, bok = (list(b.story or []), bool(b.finished_at), b.ok) if b is not None else ([], False, None)

            for ln in lines[seen:]:
                _say(aid, ln)

            seen = len(lines)

            if fin:
                ok, story = bok, lines
                break
        else:
            raise RuntimeError("the build took too long")

        if not ok:
            verdict = "Build failed: " + (story[-1] if story else "unknown reason")
        else:
            with session() as db:
                t = db.scalar(select(Tunnel).where(Tunnel.name == name))
                q = dict((t.record or {}).get("quality") or {}) if t else {}

            sc = int(q.get("score") or 0)
            RESULTS[aid] = {"latency_ms": q.get("latency_ms"), "jitter_ms": q.get("jitter_ms"), "loss_pct": q.get("loss_pct"), "down_mbps": q.get("down_mbps"), "up_mbps": q.get("up_mbps"), "down1_mbps": q.get("down1_mbps"), "up1_mbps": q.get("up1_mbps"), "wire_ratio": q.get("wire_ratio"), "loaded_ms": q.get("loaded_ms"), "score": sc}
            _say(aid, f"Built and measured: {q.get('latency_ms')} ms, jitter {q.get('jitter_ms')} ms, loss {q.get('loss_pct')}%, ↓{q.get('down_mbps')} ↑{q.get('up_mbps')} Mb/s" + (f", one connection ↓{q['down1_mbps']} ↑{q.get('up1_mbps')}" if q.get("down1_mbps") is not None else "") + (f", {q['loaded_ms']} ms under load" if q.get("loaded_ms") is not None else ""))
            ok = sc >= 50
            verdict = f"Score {sc}/100 — {'excellent' if sc >= 75 else 'usable' if sc >= 50 else 'poor'}. Everything temporary was removed."
    except Exception as e:  # noqa: BLE001  thread boundary: known_stop_or_crash logs it
        known_stop_or_crash(log, "tunnel test", aid, e)
        verdict, ok = f"Stopped: {str(e)[:160]}", False
    finally:
        _safe_cleanup(aid, name, iran_id, foreign_id)
        _say(aid, verdict or "Finished.", done=True, ok=ok)


def tools_missing(lines) -> bool:
    """Pure: does the story of a build say it stopped because a server has no wireguard-tools? Such a kind was NOT TESTED - it says nothing about the route (the Doctor remembers it as "not tested: tools missing", never as "blocked")."""
    return any("wireguard-tools is not installed" in str(ln) for ln in list(lines or [])[-6:])


def tools_side(lines) -> str:
    """Pure: WHICH server the build named as lacking wireguard-tools - "iran", "foreign" or "" when the story does not say. The Doctor then keeps every pair of that server from spending a build on a WireGuard
    kind (`knowledge.no_tools_on`): it used to learn it again on every pair, for every WireGuard kind, every day."""
    for ln in reversed(list(lines or [])[-6:]):
        m = re.search(r"\b(Iran|Foreign) server [^:]{1,80}: wireguard-tools is not installed", str(ln))

        if m:
            return m.group(1).lower()

    return ""


UNFIT_MARKS = ("has no python3", "the SSH user is not root", "(x86_64 only)", "(x86_64 and aarch64 only)")          # (the old wording stays: a story saved before ARM was supported still reads as it did)


def server_unfit(lines) -> bool:
    """Pure: does the story of a build say it stopped because a SERVER cannot run the type at all - no python3 for the test door, not root, a machine that is neither x86_64 nor aarch64 (BackPack, Paqet, Chisel)? Every type of that engine fails the same way
    on that server, so such a kind was NOT TESTED: it says nothing about the route (the Doctor remembers it as "could not be tried", never as "blocked")."""
    return any(m in str(ln) for ln in list(lines or [])[-6:] for m in UNFIT_MARKS)


def explain_failure(kind: str, error: str) -> str:
    """Pure: a failed kind in plain words. What the real tests showed on Iranian routes: clear-text WebSocket and QUIC are filtered while their TLS / plain-UDP cousins pass."""
    e = str(error or "")

    if not e:
        return e

    if kind in ("bp:ws", "bp:wsmux") and "no data" in e:
        return e + " — clear-text WebSocket is usually filtered on Iranian routes; use the TLS variant (wss / wssmux)."

    if "quic" in kind:
        return e + " — QUIC is blocked on most Iranian routes; use UDP (BackPack Direct · UDP) or KCP instead."

    return e


def compare_start(iran_id: int, foreign_id: int, kinds: list[str], measure: str = "full", source: str = "manual", install_wg: bool = False) -> str:
    """Build the kinds one after the other and measure each. `install_wg`: the OWNER started this (the Compare form, a test in Create tunnel, Test now): a WireGuard kind may install wireguard-tools on a
    server that lacks it. The Doctor's own tests and the night survey never do."""
    from . import build_other, license

    kinds = [k for k in kinds if k in {k_[0] for k_ in KINDS}] or ["tcpmux"]
    allowed = [k for k in kinds if license.tunnel_kind_allowed(k)]

    if not allowed and any(k in license.RETIRED_KINDS for k in kinds):          # (1.69.295) only kinds BackPack 2 cannot run were asked for: said plainly (the licence is not the reason)
        raise ValueError(", ".join(k for k in kinds if k in license.RETIRED_KINDS) + ": " + license.RETIRED_WHY)

    if not allowed:
        license.require("tunnels")

    kinds = allowed

    with _COMPARE_LOCK:              # (the check and the entry are one step: two repairs that ask in the same moment used to both pass the check and run two tests on the same test port, or share one id)
        if any(not j["done"] for j in _COMPARE.values()):
            raise RuntimeError("another tunnel test is still running")

        jid = f"cmp{int(time.time())}"

        while jid in _COMPARE:
            jid += "x"

        job = {"id": jid, "iran_id": iran_id, "foreign_id": foreign_id, "measure": measure, "source": source, "kinds": kinds, "results": [], "current": "", "current_aid": None, "done": False, "stop": False, "started": int(time.time()),
               "install_wg": bool(install_wg), "capped": source in CAPPED_SOURCES or build_other.automatic_now()}
        _COMPARE[jid] = job

        for old in [k for k, v in _COMPARE.items() if v["done"] and time.time() - v["started"] > 7200]:
            _COMPARE.pop(old, None)

    try:
        threading.Thread(target=_compare_worker, args=(job,), name=f"tunnel-compare-{jid}", daemon=True).start()
    except BaseException:
        job["done"] = True                  # (no worker will ever end this job: it must not keep "another tunnel test is still running" true for ever)
        raise

    return jid


def _compare_worker(job: dict) -> None:
    try:
        for kind in job["kinds"]:
            if job["stop"]:
                break

            job["current"] = kind

            try:
                with pull_mode(bool(job.get("capped")) or job.get("source") in ("survey", "survey-cold", "survey-verify"), "pair-survey" if str(job.get("source") or "").startswith("survey") else "pair-test"):
                    aid = start(job["iran_id"], job["foreign_id"], kind_parts(kind)[1], kind_link(kind), bool(job.get("install_wg"))) if kind_parts(kind)[0] == "backhaul" else start_other(job["iran_id"], job["foreign_id"], kind, job.get("measure", "full"), **({"capped": True} if job.get("capped") else {}))
            except (ValueError, RuntimeError, OverflowError) as e:          # (an id the database cannot hold killed this thread: the comparison stayed "running" for ever)
                job["results"].append({"kind": kind, "ok": False, "error": str(e)[:160]})
                continue

            job["current_aid"] = aid

            for _ in range(400):
                time.sleep(3)

                if job["stop"]:
                    builder.CANCEL.add(BUILD_OF.get(aid, -1))

                with session() as db:
                    e = db.get(ActionLog, aid)

                    if e is not None and e.finished_at:
                        ok, story = bool(e.ok), list(e.story or [])
                        break
            else:
                ok, story = False, ["the test took too long"]

            builder.CANCEL.discard(BUILD_OF.pop(aid, -1))

            if job["stop"] and aid not in RESULTS:           # cancelled half way: no row for it
                continue

            r = dict(RESULTS.get(aid) or {})
            r.update(kind=kind, ok=ok, aid=aid, verdict=story[-1] if story else "", error="" if ok or r.get("score") is not None else explain_failure(kind, (story[-1] if story else "no result")[:160]))   # a failed build says why
            if not ok and tools_missing(story):
                r["skipped"] = "tools"
                r["tools_side"] = tools_side(story)
                r["error"] = "not tested: wireguard-tools is not installed on a server (Servers -> the server's menu -> Install -> WireGuard tools)"
            elif not ok and server_unfit(story):
                r["skipped"] = "server"                      # (a server that cannot run the engine: every type of it fails the same way - not tested, not blocked)

            job["results"].append(r)

            try:
                from . import knowledge

                knowledge.record(job["iran_id"], job["foreign_id"], r, job.get("measure", "full"))       # (every pair test teaches the Doctor what works between these two servers)
            except Exception:
                log.exception("the result of %s could not be kept in the Doctor's knowledge", kind)
    finally:
        job["current"], job["current_aid"], job["done"] = "", None, True


def compare_status(jid: str) -> dict:
    job = _COMPARE.get(jid)

    if job is None:
        raise ValueError("unknown test")

    story: list = []

    if job["current_aid"]:
        with session() as db:
            e = db.get(ActionLog, job["current_aid"])
            story = list(e.story or []) if e else []

    return {k: v for k, v in job.items() if k != "stop"} | {"story": story, "stopping": job["stop"] and not job["done"]}


def compare_stop(jid: str) -> None:
    job = _COMPARE.get(jid)

    if job is None:
        raise ValueError("unknown test")

    job["stop"] = True
    aid = job.get("current_aid")

    if aid in BUILD_OF:
        builder.CANCEL.add(BUILD_OF[aid])      # the running build stops at its next step and removes what it made
