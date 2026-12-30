"""The address of a server was changed at its provider: the panel is told the new one, and everything that knows the old one follows (1.69.436).

The owner, 2026-12-30: "I changed the IP of the server; put something in the menu so that, when the IP of a server has changed, we give the new IP there and it changes it." The Edit form could do a
part of it (the row, the tunnels, the DNS of an Iran server) but nothing said so, it did not look whether the new address is that server at all, and a server without a running tunnel kept its DNS
records on the dead address.

`plan` reads only: is the address free, does it answer the panel's key (an Iran server also through another Iran server), is it the SAME machine (its SSH identity is compared with the one the panel
knows - another machine is "Replace this server…"), and what follows. `start` makes the plan again, writes the new address and runs `follow` in the background: the PasarGuard node, the DNS records,
the hosts that name the address itself, then the tunnels one after the other (their configs carry the address, so each is built again: same name, same ports). `builder.follow_server_host` - the Edit
form - runs the same `follow`."""
from __future__ import annotations

import ipaddress
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from .. import ssh
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Panel, Server, Tunnel, is_protected, is_standby, is_temp
from ..ssh import Node, SSHError, run_script
from . import settings as st
from .events import emit
from .nodes import server_conflict

log = get_logger("newip")
OF_ADDRESS = ("net", "abroad_cut", "iran_filter", "reach_ir", "direct_look", "geo", "spoof")          # what `Server.extra` keeps about the ADDRESS: it says nothing about the new one
BUSY_WAIT = 900               # a tunnel another job works on is waited for, this long at the most
NODE_WAIT = 90                # how long the panel may take to connect to the node at its new address before the story goes on


def _sleep(seconds: float) -> None:      # tests replace it
    time.sleep(seconds)


def is_ipv4(text) -> bool:
    try:
        return ipaddress.ip_address(str(text)).version == 4
    except ValueError:
        return False


# ------------------------------------------------------------------ is it the same machine
def parse_keys(text) -> dict[str, str]:
    """Pure: {key type: key} of the lines `ssh-keygen -F` prints."""
    out = {}

    for ln in str(text or "").splitlines():
        p = ln.split()

        if len(p) >= 3 and not ln.startswith("#"):
            out[p[1]] = p[2]

    return out


def same_machine(old: dict[str, str], new: dict[str, str]) -> bool | None:
    """Pure: two addresses show the same SSH identity (True), another one (False), or there is nothing to compare (None)."""
    both = set(old) & set(new)
    return None if not both else any(old[t] == new[t] for t in both)


def _keys(host: str, port: int) -> dict[str, str]:
    kh = get_settings().known_hosts

    if not kh.exists():
        return {}

    try:
        r = subprocess.run(["ssh-keygen", "-F", host if int(port or 22) == 22 else f"[{host}]:{port}", "-f", str(kh)], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return {}

    return parse_keys(r.stdout)


def _login(node: Node, iran: bool) -> tuple[str, str]:
    """("ok" | "jump" | "password" | "silent", what ssh said). "jump": only through another Iran server."""
    from . import replace

    how, said = replace._login(node.host, node.user, node.port)

    if how == "password" and "permission denied" not in said.lower():          # (an identity of whoever had this address before: no server of the panel has it, so it is forgotten and the login is tried once more)
        from ..api.servers import drop_known_host

        drop_known_host(node.host, node.port)
        how, said = replace._login(node.host, node.user, node.port)

    if how == "silent" and iran and ssh.ensure_via(node):
        return "jump", ""

    return how, said


def _ask(node: Node) -> tuple[dict[str, str], bool | None]:
    """What the machine at the new address says: (its SSH identities, does it reach anything outside Iran - None: not known). The owner's own new IP of 2026-12-31 was open only inside Iran, in both directions: no tunnel can stand on
    such an address, and only the provider can open it."""
    from . import netwatch

    try:
        keys = parse_keys(run_script(node, "host_keys", timeout=30))
        loss = netwatch.parse_loss(run_script(node, "loss_many", {"HOSTS": " ".join(netwatch.ANCHORS)}, timeout=45))
    except (SSHError, ValueError, RuntimeError) as e:
        log.info("new ip: %s could not be asked: %s", node.host, str(e)[:120])
        return {}, None

    seen = [loss[h]["loss"] for h in netwatch.ANCHORS if (loss.get(h) or {}).get("loss") is not None]
    return keys, None if not seen else min(seen) < 100


# ------------------------------------------------------------------ the plan
def _tunnels(server_id: int) -> list[dict]:
    """The running tunnels of the owner on a server (a standby is built again by its own job)."""
    with session() as db:
        rows = db.scalars(select(Tunnel).where((Tunnel.iran_server_id == server_id) | (Tunnel.foreign_server_id == server_id), Tunnel.enabled.is_(True)).order_by(Tunnel.name))
        return [{"id": t.id, "name": t.name, "state": t.state, "protected": is_protected(t)} for t in rows if not is_temp(t.name) and not is_standby(t)]


def _nodes_at(ip: str) -> tuple[list[dict], list[str]]:
    """The nodes of the PasarGuard panels whose address is `ip`: ([{panel_id, panel, id, name}], [what could not be read])."""
    from . import panels, pg_nodes

    with session() as db:
        ids = [(p.id, p.name) for p in db.scalars(select(Panel).where(Panel.type == "pasarguard", Panel.enabled.is_(True)))]

    out, errors = [], []

    for pid, pname in ids:
        try:
            out += [{"panel_id": pid, "panel": pname, "id": int(n["id"]), "name": str(n.get("name") or "")} for n in pg_nodes._nodes_raw(panels.cred_for(pid)) if str(n.get("address") or "").strip() == ip]
        except (RuntimeError, ValueError, KeyError) as e:
            errors.append(f"{pname}: {str(e)[:120]}")

    return out, errors


def _by_hand(s: dict) -> list[str]:
    """What the panel runs on this server that keeps the address in a place of its own, which this does not change."""
    sid, ip, l2, out = s["id"], s["host"], st.get("l2tp"), []

    if sid in (l2.get("entry_id"), l2.get("exit_id"), l2.get("direct_id")):
        out.append("L2TP")

    if any(isinstance(n, dict) and n.get("self") == ip for n in st.get("gamedns").get("nodes") or []) or (st.get("gamedns").get("front") or {}).get("ip") == ip:
        out.append("Gaming DNS")

    if any(ip == r.get("host") for r in (st.get("onward").get("routes") or {}).values()):
        out.append("a chained tunnel (onward ports)")

    if ip and ip == st.get("shopbot").get("host"):
        out.append("the shop bot (Shop bot page)")

    with session() as db:
        out += [f"the panel {p.name} (Panel page)" for p in db.scalars(select(Panel)) if ip in str(p.url or "")]

    return out


def _in_replace(s: dict) -> bool:
    rep = st.get("replace")
    return any(run and run.get("status") != "done" and s["id"] in ((run.get("old") or {}).get("id"), (run.get("new") or {}).get("id")) for run in [rep.get("run") or {}, *(rep.get("more") or [])])


def plan(server_id: int, host: str) -> dict:
    """What giving this server a new address would do, and what stands in its way. Reads only."""
    from . import autopilot, dnsprov, failover, nodes, replace

    host, s = str(host or "").strip(), replace._server(server_id)

    if not s:
        raise ValueError("server not found")

    if not is_ipv4(host):
        raise ValueError("type the new IP as four numbers, like 203.0.113.10")

    iran, problems, warnings = s["role"] == "iran", [], []

    if host == s["host"]:
        raise ValueError(f"{host} is the address the panel has for {s['name']} already")

    with session() as db:
        why = server_conflict(db, s["name"], host, exclude_id=server_id)

    if why:
        raise ValueError(why[0].upper() + why[1:])

    if _in_replace(s):
        problems.append(f"{s['name']} is in a replacement that has not ended: finish it or remove it first.")

    if s["host"] in replace._own_addresses():
        problems.append(f"{s['name']} is the server this panel runs on: its address is changed in the panel's own setup, not here.")

    if f"address {s['name']}" in autopilot._BUSY:
        problems.append(f"The address of {s['name']} is being changed already: wait until that ends.")

    node = Node(host, s["ssh_user"], s["ssh_port"])

    with ThreadPoolExecutor(5) as ex:
        f_login, f_where = ex.submit(_login, node, iran), ex.submit(nodes.where, host)
        f_dns = ex.submit(failover._fetch_records, s["host"]) if dnsprov.accounts() else None
        f_hosts, f_nodes = ex.submit(replace._hosts_naming, s["host"]), ex.submit(_nodes_at, s["host"])
        (how, said), where = f_login.result(), f_where.result()
        recs, dns_error = f_dns.result() if f_dns else ([], "")
        (hosts, host_errors), (pgn, node_errors) = f_hosts.result(), f_nodes.result()

    theirs, abroad = _ask(node) if how in ("ok", "jump") else ({}, None)
    same = same_machine(_keys(s["host"], s["ssh_port"]), theirs or _keys(host, s["ssh_port"])) if how in ("ok", "jump") else None

    if how == "silent":
        problems.append(f"{host} does not answer on SSH port {s['ssh_port']}: " + (said.strip().splitlines() or ["no answer"])[-1][:120] + ". Is the new IP already set on the server?")
    elif how == "password":
        problems.append(f"{host} answers, but it does not accept the panel's key: it is another machine, or it was installed again. Use «Replace this server…» for that.")
    elif same is False:
        problems.append(f"{host} is another machine, not {s['name']}: its SSH identity is a different one. Use «Replace this server…» for that.")
    elif same is None:
        warnings.append(f"The panel has no saved SSH identity of {s['name']} to compare: be sure that {host} is this very server.")

    if iran and abroad is False:
        warnings.append(f"{host} reaches nothing outside Iran: no tunnel can work on it. Ask the provider to open the international traffic of this IP, or for another IP.")

    if how == "jump":
        warnings.append(f"{host} answers only from inside Iran: the panel works with it through another Iran server.")

    if where.get("role") and where["role"] != s["role"]:
        warnings.append(f"This address is listed in {where.get('country') or where.get('country_code')}, but {s['name']} is {'an Iran' if iran else 'a foreign'} server.")

    tuns, moving = _tunnels(server_id), replace._in_move()
    kept = [t["name"] for t in tuns if t["protected"]]

    if kept:
        warnings.append(f"Protected, so not built again: {', '.join(kept)}. It keeps the old address and stays cut until you turn its protection off (the tunnel's menu) and rebuild it.")

    if any(t["name"] in moving for t in tuns):
        warnings.append(f"The Doctor is moving {', '.join(t['name'] for t in tuns if t['name'] in moving)} now: that goes on and is not touched.")

    if dns_error:
        warnings.append(f"A DNS account did not answer ({dns_error[:160]}): look at its records afterwards.")

    if host_errors or node_errors:
        warnings.append(f"A PasarGuard panel could not be read ({'; '.join(host_errors + node_errors)[:160]}).")

    if hosts:
        warnings.append(f"{len(hosts)} host(s) name the old address itself: they get the new one, and their users must update the subscription.")

    if pgn:
        warnings.append("The node starts again at its new address: its users reconnect once.")

    if hand := _by_hand(s):
        warnings.append(f"These also use this address and are not changed here, look at them afterwards: {', '.join(hand)}.")

    return {"ok": not problems, "problems": problems, "warnings": warnings, "server": {k: s[k] for k in ("id", "name", "host", "role")}, "host": host, "same": same,
            "tunnels": [{"name": t["name"], "state": t["state"]} for t in tuns if not t["protected"] and t["name"] not in moving], "nodes": [{"name": n["name"], "panel": n["panel"]} for n in pgn],
            "dns": [{"fqdn": r["fqdn"], "account": r.get("account_name") or ""} for r in recs], "hosts": [{"panel": h["panel"], "remark": h["remark"]} for h in hosts]}


def start(server_id: int, host: str) -> dict:
    """The owner pressed Change IP: the plan is made again, the row gets the new address and the rest follows in the background. {"aid", "name", "host"}."""
    from ..api import servers as api
    from . import replace

    p = plan(server_id, host)

    if not p["ok"]:
        raise ValueError(p["problems"][0])

    s = replace._server(server_id)
    api._update_server(server_id, api.ServerIn(name=s["name"], host=p["host"], role=s["role"], ssh_user=s["ssh_user"], ssh_port=s["ssh_port"], enabled=s["enabled"], provider=s["provider"] or ""), follow=False)
    return {"aid": begin(server_id, s["host"], p["host"]), "name": s["name"], "host": p["host"]}


# ------------------------------------------------------------------ the work
def fresh_row(s: Server) -> None:
    """The row of a server that got a new address: what the panel measured on the old one is forgotten, and "off" was said about an address it no longer has."""
    s.extra = {k: v for k, v in (s.extra or {}).items() if k not in OF_ADDRESS}
    s.online, s.last_error = None, ""


def begin(server_id: int, old: str, new: str) -> int:
    """Start `follow` in the background; the id of its story."""
    from . import autopilot, replace

    s = replace._server(server_id)
    names = [t["name"] for t in _tunnels(server_id)]
    aid = autopilot._start(f"address {s['name']}", lambda a: follow(a, server_id, old, new, names), action="create")

    with session() as db:
        emit(db, "warn", "servers", f"Server {s['name']}: address {old} → {new}; its {len(names)} tunnel(s) are rebuilt on the new address.", s["name"])

    return aid


def _follow_nodes(aid: int, old: str, new: str) -> bool:
    from . import autopilot, panels, pg_nodes

    found, errors = _nodes_at(old)
    good = not errors

    for e in errors:
        autopilot._say(aid, f"The nodes of a panel could not be read - {e}")

    for n in found:
        try:
            c = panels.cred_for(n["panel_id"])
            pg_nodes.node_edit(c, n["id"], {"address": new})
            end, status = time.time() + NODE_WAIT, ""

            while True:
                status = str(pg_nodes._node_raw(c, n["id"]).get("status") or "")

                if status == "connected" or time.time() >= end:
                    break

                _sleep(5)

            good = good and status == "connected"
            autopilot._say(aid, f"Node {n['name']} ({n['panel']}): {old} → {new}, " + ("connected." if status == "connected" else f"but the panel says «{status or 'unknown'}»: look at it on the Panel page."))
        except (RuntimeError, ValueError, KeyError) as e:
            good = False
            autopilot._say(aid, f"Node {n['name']}: its address was not changed: {str(e)[:140]}")

    return good


def _follow_hosts(aid: int, old: str, new: str) -> bool:
    from . import autopilot, panels, pg_hosts, replace

    hosts, errors = replace._hosts_naming(old)
    good = not errors

    for e in errors:
        autopilot._say(aid, f"The hosts of a panel could not be read - {e}")

    for h in hosts:
        try:
            pg_hosts.host_update(panels.cred_for(h["panel_id"]), h["id"], {"address": list(dict.fromkeys(new if a == old else a for a in h["address"]))})
            autopilot._say(aid, f"The host {h['remark']} of {h['panel']} names the new address.")
        except (RuntimeError, ValueError) as e:
            good = False
            autopilot._say(aid, f"The host {h['remark']} was not changed: {str(e)[:140]}")

    return good


def _tunnel_now(name: str, server_id: int) -> int | None:
    """The id this tunnel has NOW on this server (another job may have built it again, or moved it away, since the list was made)."""
    with session() as db:
        t = db.scalar(select(Tunnel).where(Tunnel.name == name, Tunnel.enabled.is_(True)))
        return t.id if t is not None and server_id in (t.iran_server_id, t.foreign_server_id) else None


def follow(aid: int, server_id: int, old: str, new: str, names: list[str]) -> None:
    """Everything that knows the old address gets the new one; the story of it."""
    from . import autopilot, failover, replace
    from .facts import sample_server

    s = replace._server(server_id)
    name, good = s["name"], True
    autopilot._say(aid, f"{name}: the address changed from {old} to {new}. Its {len(names)} tunnel(s) are built again on the new address, one after the other.")

    try:
        sample_server(server_id)          # (the row says at once whether the server answers there)
    except (SSHError, RuntimeError, ValueError) as e:
        autopilot._say(aid, f"{name} could not be read at its new address yet: {str(e)[:120]}")

    if is_ipv4(old) and is_ipv4(new):
        good = _follow_nodes(aid, old, new) and good
        good = failover.follow_ip_change(aid, old, new, name, asked=True) is not None and good
        good = _follow_hosts(aid, old, new) and good

    healed, left = 0, 0

    for tname in names:
        end = time.time() + BUSY_WAIT

        if tname in replace._in_move():
            left += 1
            autopilot._say(aid, f"{tname}: the Doctor is moving it, it is not touched here.")
            continue

        while tname in autopilot.repairing_names() and time.time() < end:
            _sleep(10)

        tid = _tunnel_now(tname, server_id)

        if tid is None:
            left += 1
            autopilot._say(aid, f"{tname}: it is not on this server any more.")
            continue

        try:
            ok, story = autopilot._rebuild_safe(aid, tid, check=False)          # (the flag "off" of this server may be the one before the new address: it is not asked)
            autopilot._say(aid, f"{tname}: " + (story[-1] if story else "no result"))
            healed += 1 if ok else 0
        except (ValueError, RuntimeError, SSHError) as e:
            autopilot._say(aid, f"{tname}: not rebuilt: {str(e)[:160]}")

    todo = len(names) - left
    autopilot._say(aid, f"Done: {healed} of {todo} tunnel(s) run on the new address." + ("" if good else " Something else did not follow: see the lines above."), done=True, ok=healed == todo and good)
