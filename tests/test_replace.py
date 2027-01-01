"""Replace a server (1.69.355; services/replace.py): a new machine takes the place of a server of the panel. The owner, 2026-12-16: give only the IP, choose the server, and everything moves without trouble.

The world of these tests is a small model of the two sides: tunnels are rows, the redirects of an Iran server are a dict, a build makes a row. What is proved: the customers' path is never taken away before the new one
carries, a failure or a Stop puts everything back, and a restart of the panel at any phase loses nothing."""
import os
import re
import shutil
import subprocess
import threading
import time as real_time
from pathlib import Path

import pytest
from sqlalchemy import select

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import (
    autopilot,
    builder,
    failover,
    hardening,
    nodes,
    onboard,
    pg_nodes,
    replace,
    standby,
    tunnels,
)
from nikatel.services import settings as st

WEB = Path(replace.__file__).parent.parent / "web"
OLD, NEW = "203.0.113.50", "203.0.113.60"
KICK = replace._helpers_kick          # (the real one: the world of these tests looks at the temporary tunnels itself, in its own thread)


# ------------------------------------------------------------------ the pure helpers
def test_the_ports_of_a_tunnel_and_the_ports_of_its_temporary_one():
    assert replace.pairs_of("8072,1822=1820") == [(8072, 8072), (1822, 1820)]
    assert replace.temp_ports([8072, 443], set()) == {8072: 48072, 443: 40443}
    got = replace.temp_ports([8072], {48072, 18072})          # taken; and 38072 - 20000 is a standby's port of another tunnel
    assert got[8072] not in (48072, 38072, 8072) and got[8072] % 10000 in (8072, 3072)
    a = replace.temp_ports([8072, 18072], set())
    assert len(set(a.values())) == 2

    with pytest.raises(ValueError, match="no free port"):
        replace.temp_ports([8072], {b + 8072 for b in replace.TEMP_BASES})


def test_the_types_that_are_tried_and_the_names():
    assert replace.temp_kinds("tcpmux")[0] == "bp:wss" and replace.temp_kinds("tcpmux")[-1] == "tcpmux"
    assert replace.final_kinds("tcpmux", "bp:wssmux")[:2] == ["tcpmux", "bp:wssmux"] and len(set(replace.final_kinds("bp:wss", "bp:wss"))) == len(replace.final_kinds("bp:wss", "bp:wss"))
    assert replace.temp_tunnel_name("de1-mobile02", set()) == "de1-mobile02-rp" and replace.temp_tunnel_name("de1-mobile0222", {"de1-mobile02-rp"}) == "de1-mobile02-rq"
    assert len(replace.temp_tunnel_name("a" * 15, set())) == 15
    assert replace.spare_name("DE1", "new", {"de1-NEW"}) == "DE1-new2"
    assert replace.build_opts("tcpmux", {"kind": "tcpmux", "opts": {"mux_con": 8}}) == {"mux_con": 8} and replace.build_opts("bp:wss", {"kind": "tcpmux", "opts": {"mux_con": 8}}) == {}
    assert replace.build_opts("bp:wss", {"kind": "bp:tcp", "protos": "tcp udp"}) == {"accept_udp": True}


def test_what_the_look_at_a_server_says():
    look = replace.parse_look("KEY ssh-ed25519 AAAAC3NzaC1lZDI1 hamed pc\nODD 1\nPORT 22 sshd\nPORT 8443 nginx\nPORT 1820 xray\nBOX shop-db mysql:8\nBOX pg-node x\n")
    assert look["keys"] == ["ssh-ed25519 AAAAC3NzaC1lZDI1 hamed"] and look["odd_keys"] == 1 and look["ports"][8443] == "nginx"
    assert replace.strangers(look) == ["container shop-db", "nginx"]
    assert replace.clean_key("ssh-ed25519 " + "A" * 40 + " me@pc;rm") == "ssh-ed25519 " + "A" * 40 + " me@pc-rm" and replace.clean_key("ecdsa x y") == ""
    assert replace.settled([9, 3, 0, 1]) and not replace.settled([0, 0]) and not replace.settled([0, None, 0])


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_the_look_script_reads_the_keys_and_changes_nothing(tmp_path):
    (tmp_path / ".ssh").mkdir()
    f = tmp_path / ".ssh" / "authorized_keys"
    f.write_text("# mine\nssh-ed25519 " + "B" * 60 + " pc\n\ncommand=\"x\" ssh-rsa " + "C" * 60 + " cron\n", encoding="utf-8")
    body = ssh.SCRIPTS["replace_look"][0]
    out = subprocess.run(["bash", "-c", body], env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, text=True, timeout=30, check=False).stdout
    look = replace.parse_look(out)
    assert look["keys"] == ["ssh-ed25519 " + "B" * 60 + " pc"] and look["odd_keys"] == 1
    assert not re.search(r"\brm\b|\bsed -i\b|\btee\b|>>|> ?[\"$/]", body.replace("2>/dev/null", "").replace(">/dev/null 2>&1", ""))


# ------------------------------------------------------------------ the small world
class World:
    """The Iran servers' redirects, the open connections, and what was built and removed, in order."""

    def __init__(self, monkeypatch):
        self.log: list[tuple] = []
        self.nat: dict[str, dict[str, str]] = {}          # Iran host -> {name of the redirect: "on" | "parked"}, the top of the chain first
        self.cuts: list[tuple] = []          # the moments at which new connections of a tunnel's users led to nothing
        self.stuck: set[str] = set()          # tunnels that an Iran server does not take away at the first try
        self.shut: set[str] = set()          # tunnels that are up and carry nothing
        self.bad_kinds: set[tuple[str, str]] = set()          # (tunnel name, kind) that do not come up
        self.arrive = True
        self.old_conns = 12
        self.late = 0          # connections that stay open on a temporary tunnel after it lost the users' ports
        self.listen = {OLD: {22, 8072, 1820}, NEW: {22, 8072, 1820}}
        self.res: dict[int, tuple[bool, list[str]]] = {}
        self.dns = [{"account": "a", "account_name": "Arvan", "provider": "arvan", "domain": "example.test", "id": "r1", "name": "x", "fqdn": "x.example.test", "ip": OLD, "ips": [OLD], "ttl": 120, "cloud": False, "port": None}]
        self.hook = None
        self.mu = threading.RLock()
        self.clock = threading.local()
        self.own = real_time.time
        m = monkeypatch
        get_settings().read_only = False
        m.setattr(replace.jobs, "stopping", lambda: False)          # (an earlier test that shut the app down leaves the flag set)
        m.setattr(replace, "time", self)
        m.setattr(replace, "_pause", self.pause)
        m.setattr(replace, "_launch", lambda source: self.log.append(("launch", source)) or 7)
        m.setattr(replace, "_helpers_kick", lambda: None)          # (the job starts no thread here: `go` looks at the temporary tunnels itself)
        m.setattr(replace, "_leaving_kick", lambda: None)
        m.setattr(replace, "run_action", self.action)
        m.setattr(standby, "run_action", self.action)
        m.setattr(replace, "run_script", self.script)
        m.setattr(standby, "run_script", self.script)
        m.setattr(autopilot, "_build_kind", self.build)
        m.setattr(autopilot, "_wait", lambda aid, limit=900: self.res[aid])
        m.setattr(tunnels, "check_tunnel", lambda tid: None)
        m.setattr(builder, "delete_tunnel", self.delete)
        m.setattr(failover, "_open_conns", self.conns)
        m.setattr(failover, "_notice", lambda text: self.log.append(("notice", text)))
        m.setattr(failover, "_fetch_records", lambda ip: ([dict(r) for r in self.dns if r["ip"] == ip], ""))
        m.setattr(failover, "_apply_record", self.record)
        m.setattr(replace.dnsprov, "accounts", lambda: ["a"])
        m.setattr(ssh, "fresh_login", lambda node: (True, ""))
        m.setattr(nodes, "where", lambda host: {"role": "foreign", "country": "Germany", "country_code": "DE"})
        m.setattr(nodes, "_pubkey", lambda: "ssh-ed25519 " + "P" * 40 + " panel")
        m.setattr(onboard, "run", lambda sid, steps: {"read": "ok", "gre": "ok"})
        m.setattr(hardening, "_do_abuse", lambda s: ("on", ""))
        m.setattr(replace, "_own_addresses", lambda: {"127.0.0.1"})
        m.setattr(pg_nodes, "by_server", dict)
        m.setattr(replace.dnstunnel, "is_dns_core", lambda c, cid: getattr(self, "dns_core", False))

    # ---- the clock of services/replace.py: every thread has its own, so a worker that waits does not make another one's limit pass
    def time(self):
        return 1_800_000_000 + getattr(self.clock, "t", 0.0)

    def pause(self, secs):
        self.clock.t = getattr(self.clock, "t", 0.0) + secs
        real_time.sleep(0.0005)

    # ---- the servers
    def action(self, node, name, params=None, timeout=0):
        p = params or {}

        with self.mu:
            nat = self.nat.setdefault(node.host, {})

            if name == "standby_on":
                if nat.get(p["NAME"]) != "on":          # (-C || -I PREROUTING 1: one that stands keeps its place, a new one goes to the top)
                    self.nat[node.host] = {p["NAME"]: "on", **{k: v for k, v in nat.items() if k != p["NAME"]}}

                self.log.append(("on", p["NAME"], p["MAP"]))
                self.look(node.host)
                return f"STANDBY_ON {p['NAME']} {len(p['MAP'].split(',')) * len(p['PROTOS'].split())}"

            if name == "standby_off":
                if p["PARK"] == "1" and p["NAME"] in nat:          # (a RETURN at the top: it hides whatever stands below it)
                    self.nat[node.host] = {p["NAME"]: "parked", **{k: v for k, v in nat.items() if k != p["NAME"]}}
                else:
                    nat.pop(p["NAME"], None)

                self.log.append(("park" if p["PARK"] == "1" else "off", p["NAME"]))
                self.look(node.host)
                return f"STANDBY_OFF {p['NAME']} 0"

            if name == "ports_carry":
                with session() as db:
                    dead = {int(x) for t in db.scalars(select(Tunnel)) if t.name in self.shut and t.iran.host == node.host for x in t.forwarded_ports}

                return "".join(f"{'CLOSED' if int(x) in dead else 'CARRIES'} {x}\n" for x in p["CHECK"].split())

            if name in ("other_remove", "remove_tunnel_files"):
                self.log.append(("sweep", p["NAME"]))

                if p["NAME"] in self.stuck:
                    raise ssh.SSHError("Connection timed out")

                return "ok"

            if name == "add_pubkey":
                self.log.append(("key", node.host, p["PUB"]))
                return "ok"

            if name == "dnstun_prep":
                self.log.append(("dnsprep", node.host))
                return "BUSY \n"

            if name.startswith("carry_"):          # (1.69.440: the server's own services)
                self.log.append((name, node.host, p.get("UNITS", "")))

                if name == "carry_pack":
                    return "PACK 4096\n"

                if name == "carry_unpack":
                    state = getattr(self, "carried_state", "active")
                    return "".join(f"UNIT {u} {state}\n" for u in p["UNITS"].split()) + "UNPACK done\n"

                return "ok"

        raise AssertionError(name)

    def script(self, node, name, params=None, timeout=0):
        if name == "simple_facts":
            return "LISTEN=" + " ".join(str(x) for x in self.listen.get(node.host, {22}))

        if name == "replace_look":
            return "KEY ssh-ed25519 " + "B" * 40 + " pc\nKEY ssh-ed25519 " + "P" * 40 + " panel\nODD 0\nPORT 22 sshd\n"

        if name == "carry_look":
            return getattr(self, "carry", {}).get(node.host, "CARRY none\n")

        if name == "standby_list":
            return "\n".join(self.nat.get(node.host, {}))

        raise AssertionError(name)

    def build(self, snap, iran_id, foreign_id, kind, opts=None):
        if self.hook:
            self.hook(snap["name"])

        with self.mu:
            aid = 1000 + len(self.res)
            bad = (snap["name"], kind) in self.bad_kinds or (snap["name"], "*") in self.bad_kinds
            self.res[aid] = (not bad, ["it does not come up"] if bad else ["built"])
            self.log.append(("build", snap["name"], kind, snap["ports"], foreign_id))

            if not bad:
                with session() as db:
                    assert db.scalar(select(Tunnel).where(Tunnel.name == snap["name"])) is None, "a name is never used twice"
                    ports = [a for a, _ in replace.pairs_of(snap["ports"])]
                    used = {int(x) for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == iran_id)) for x in t.forwarded_ports}
                    assert not used & set(ports), "a port is never used twice on one Iran server"
                    db.add(Tunnel(name=snap["name"], type="backhaul", transport=kind, iran_server_id=iran_id, foreign_server_id=foreign_id, state="up", forwarded_ports=ports, record={"port_mapping": snap["ports"]}))

            return aid

    def delete(self, tid, keep_record=False, trash=False, skip_offline=False):
        with self.mu, session() as db:
            t = db.get(Tunnel, tid)
            assert not (t.record or {}).get("protected"), f"{t.name} is protected"
            self.log.append(("delete", t.name, t.foreign.host))
            name, host = t.name, t.iran.host
            db.delete(t)
            db.flush()

        self.look(host)
        return [f"Iran: not removed (timeout) {name}", "foreign: removed"] if name in self.stuck else ["Iran: removed", "foreign: removed"]

    def way(self, host, t):
        """The tunnel that gets a new connection of the users of tunnel `t`: the first rule of the chain that is about it decides."""
        for n, s in self.nat.get(host, {}).items():
            if n in (f"{t}-rp", f"{t}-sb"):
                return n if s == "on" else t

        return t

    def look(self, host):
        with self.mu, session() as db:
            for t in ("de1-ir1", "de1-ir2"):
                if not any(host == x.iran.host for x in db.scalars(select(Tunnel).where(Tunnel.name.in_((t, f"{t}-rp", f"{t}-sb"))))):
                    continue

                row = db.scalar(select(Tunnel).where(Tunnel.name == self.way(host, t)))

                if row is None or row.state != "up":
                    self.cuts.append((t, self.way(host, t), list(self.log[-2:])))

    def conns(self, tid):
        """The users: twelve on an old tunnel, which leave by themselves once new connections go elsewhere; five arrive on a helper whose redirect stands."""
        with session() as db:
            t = db.get(Tunnel, tid)

            if t is None:
                return None

            name, host, iran, state = t.name, t.foreign.host, t.iran.host, t.state

        nat = self.nat.get(iran, {})

        if state != "up":
            return 0

        if name.endswith("-sb"):          # (eight on a standby that has the ports, nobody on one that waits)
            n = getattr(self.clock, f"c{tid}", 8 if nat.get(name) else 0)
            setattr(self.clock, f"c{tid}", n if self.way(iran, name[:-3]) == name else max(0, n - 3))
            return n

        if name.endswith("-rp"):
            return 5 if self.arrive and nat.get(name) == "on" else self.late if nat.get(name) == "parked" else 0

        if host != OLD or nat.get(f"{name}-rp") != "on":
            return self.old_conns if host == OLD else 4

        n = getattr(self.clock, f"c{tid}", self.old_conns)
        setattr(self.clock, f"c{tid}", max(0, n - 6))
        return n

    def record(self, r, old, new):
        self.log.append(("dns", r["fqdn"], new))

        for x in self.dns:
            if x["id"] == r["id"]:
                x.update(ip=new, ips=[new])

        return {"before": {"ip": old}}

    # ---- what the tests ask
    def at(self, *start):
        return next(i for i, e in enumerate(self.log) if e[:len(start)] == start)

    def go(self, helpers=True, leave=True):
        """The story, and then - as the job does every half minute - the looks at the temporary tunnels that were left to empty by themselves."""
        replace._work(7, replace._load()["id"])

        for _ in range(4 if helpers else 0):
            replace._helpers_look()

        if leave:          # (1.69.423) ... and, minutes later, the look that takes the old server out when the DNS change has reached everybody
            replace._leaving_look(self.time() + 3600)

        return replace._load()


@pytest.fixture
def world(monkeypatch):
    w = World(monkeypatch)
    yield w
    get_settings().read_only = True
    autopilot._BUSY.clear()


def _rows():
    with session() as db:
        i1, i2 = Server(name="ir1", host="203.0.113.5", role="iran", online=True), Server(name="ir2", host="203.0.113.9", role="iran", online=True)
        f1, f2 = Server(name="DE1", host=OLD, role="foreign", online=True), Server(name="FR", host="203.0.113.70", role="foreign", online=True)
        db.add_all([i1, i2, f1, f2])
        db.flush()
        a = Tunnel(name="de1-ir1", type="backhaul", transport="tcpmux", iran_server_id=i1.id, foreign_server_id=f1.id, state="up", forwarded_ports=[8072], record={"port_mapping": "8072", "custom_name": True})
        b = Tunnel(name="de1-ir2", type="backhaul", transport="tcpmux", iran_server_id=i2.id, foreign_server_id=f1.id, state="up", forwarded_ports=[1822], record={"port_mapping": "1822=1820"})
        c = Tunnel(name="fr-ir1", type="backhaul", transport="tcpmux", iran_server_id=i1.id, foreign_server_id=f2.id, state="up", forwarded_ports=[9001], record={"port_mapping": "9001"})
        db.add_all([a, b, c])
        db.flush()
        return {"ir1": i1.id, "ir2": i2.id, "de1": f1.id, "fr": f2.id, "a": a.id, "b": b.id}


def _standby_of(world, ids):
    """de1-ir1 is down and its users ride its standby (to the OLD server), as on an evening when its type is filtered."""
    with session() as db:
        db.get(Tunnel, ids["a"]).state = "down"
        s = Tunnel(name="de1-ir1-sb", type="chisel", transport="", iran_server_id=ids["ir1"], foreign_server_id=ids["de1"], state="up", enabled=False, forwarded_ports=[28072],
                   record={"standby_of": "de1-ir1", "port_mapping": "28072:8072", "kind": "chisel", "use": {"since": 1, "map": "8072:28072", "protos": "tcp", "move": "", "iran_id": ids["ir1"]}})
        db.add(s)

    world.nat["203.0.113.5"] = {"de1-ir1-sb": "on"}
    st.put("standby", {"marked": {"de1-ir1": {"since": 1}}, "touched": [ids["ir1"]]})


def _state(name, state):
    with session() as db:
        db.scalar(select(Tunnel).where(Tunnel.name == name)).state = state


def _tunnels():
    with session() as db:
        return {t.name: (t.foreign.host, list(t.forwarded_ports), dict(t.record or {})) for t in db.scalars(select(Tunnel))}


def _servers():
    with session() as db:
        return {s.name: s.host for s in db.scalars(select(Server))}


# ------------------------------------------------------------------ the plan
def test_the_plan_says_what_moves_and_changes_nothing(world):
    ids = _rows()
    p = replace.plan(ids["de1"], NEW)
    assert p["ok"] and not p["problems"] and [t["name"] for t in p["tunnels"]] == ["de1-ir1", "de1-ir2"] and p["tunnels"][0]["conns"] == 12
    assert p["dns"] == [{"fqdn": "x.example.test", "account": "Arvan"}] and p["keys"] == 2 and not p["new"]["needs_password"]
    assert any("no PasarGuard node" in w for w in p["warnings"])
    assert world.log == [] and not replace.state()["run"] and len(_servers()) == 4


def test_what_stands_in_the_way_is_said_before_anything_starts(world, monkeypatch):
    ids = _rows()

    def why(host=NEW):
        return " ".join(replace.plan(ids["de1"], host)["problems"])

    assert "address the server has now" in why(OLD)
    assert "carries tunnels of its own" in why("203.0.113.70")
    assert "an Iran server: it cannot take the place" in why("203.0.113.5")

    with pytest.raises(ValueError, match="IPv4"):
        replace.plan(ids["de1"], "new.example.test")

    st.put("l2tp", {"exit_id": ids["de1"]})
    assert "L2TP" in why()
    st.put("l2tp", {"exit_id": None})

    with session() as db:
        db.get(Tunnel, ids["a"]).record = {"port_mapping": "8072", "protected": True}

    assert "is protected" in why()

    with session() as db:
        db.get(Tunnel, ids["a"]).record = {"port_mapping": "8072"}
        db.get(Server, ids["ir2"]).online = False

    assert "ir2 of the tunnel de1-ir2 is off" in why()
    monkeypatch.setattr(ssh, "fresh_login", lambda node: (False, "ssh: connect to host x port 22: Connection timed out"))
    assert "does not answer on SSH port 22" in why()
    monkeypatch.setattr(ssh, "fresh_login", lambda node: (False, "root@x: Permission denied (publickey,password)."))
    assert replace.plan(ids["de1"], NEW)["new"]["needs_password"] is True
    monkeypatch.setattr(replace, "_own_addresses", lambda: {OLD})
    assert "this panel runs on" in why()


def test_a_wrong_password_leaves_no_server_behind(world, monkeypatch):
    from nikatel.api import servers as api

    ids = _rows()
    monkeypatch.setattr(ssh, "fresh_login", lambda node: (False, "Permission denied"))
    monkeypatch.setattr(api, "drop_known_host", lambda host, port: None)

    with pytest.raises(ValueError, match="type its SSH password"):
        replace.start(ids["de1"], NEW)

    def wrong(sid, password):
        raise RuntimeError("wrong user or password")

    monkeypatch.setattr(nodes, "connect", wrong)

    with pytest.raises(RuntimeError, match="wrong user or password"):
        replace.start(ids["de1"], NEW, "nope")

    assert set(_servers()) == {"ir1", "ir2", "DE1", "FR"} and replace.state()["run"] is None


# ------------------------------------------------------------------ the whole way
def test_a_foreign_server_is_replaced_and_its_customers_always_have_a_way(world):
    ids = _rows()
    st.put("standby", {"optout": {"de1-ir2": 5}})          # (the owner had switched the standby of this one off)
    out = replace.start(ids["de1"], NEW)
    assert out["run"]["status"] == "running" and _servers()["DE1-new"] == NEW and world.log == [("launch", "manual")]
    run = world.go()
    assert run["status"] == "done", run["why"]
    assert _servers() == {"ir1": "203.0.113.5", "ir2": "203.0.113.9", "FR": "203.0.113.70", "DE1": NEW}          # the new machine has the name, the old one is gone
    rows = _tunnels()
    assert set(rows) == {"de1-ir1", "de1-ir2", "fr-ir1"}
    assert rows["de1-ir1"][:2] == (NEW, [8072]) and rows["de1-ir2"][:2] == (NEW, [1822]) and replace.pairs_of(rows["de1-ir2"][2]["port_mapping"]) == [(1822, 1820)]
    assert rows["de1-ir1"][2].get("custom_name") and not any(k in rec for _, _, rec in rows.values() for k in ("protected", "replace_guard", "replace_temp"))

    for t, tmp in (("de1-ir1", "de1-ir1-rp"), ("de1-ir2", "de1-ir2-rp")):
        order = [world.at("build", tmp), world.at("on", tmp), world.at("delete", t), world.at("build", t), world.at("park", tmp), world.at("off", tmp), world.at("delete", tmp)]
        assert order == sorted(order), world.log          # helper up -> redirect -> old one away -> its own ports again -> redirect let go -> helper away

    assert not any(world.nat.values()) and world.cuts == []
    assert world.at("park", "de1-ir2-rp") < world.at("dns", "x.example.test", NEW) < world.at("delete", "de1-ir2-rp") and ("key", NEW, "ssh-ed25519 " + "B" * 40 + " pc") in world.log
    assert not any(e[0] == "key" and "P" * 40 in e[2] for e in world.log)          # (the panel's own key is there already)
    assert set(st.get("standby")["optout"]) == {"de1-ir2"}          # what the owner had switched off stays off; the helpers leave no mark
    assert autopilot._BUSY == {} and failover._state()["dns_log"][-1]["new"] == NEW
    replace.close()
    assert replace.state()["run"] is None and replace.state()["history"][0]["to"] == NEW


def test_the_first_tunnel_goes_alone_until_its_users_have_arrived(world):
    ids = _rows()
    world.arrive = False          # nobody comes through the new server
    replace.start(ids["de1"], NEW)
    run = world.go()
    assert run["status"] == "failed" and "not one new connection came" in run["why"]
    assert not any(e[0] == "build" and e[1].startswith("de1-ir2") for e in world.log)          # the second one was never touched
    rows = _tunnels()
    assert rows["de1-ir1"][0] == OLD and rows["de1-ir2"][0] == OLD and not any(n.endswith("-rp") for n in rows) and world.nat["203.0.113.5"] == {}
    assert not any(e[0] == "delete" and not e[1].endswith("-rp") for e in world.log) and _servers()["DE1"] == OLD
    assert not any(rec.get("protected") for _, _, rec in rows.values()) and [i["phase"] for i in run["items"]] == ["wait", "wait"]
    world.arrive = True
    replace.resume()
    assert world.go()["status"] == "done" and _servers()["DE1"] == NEW


def test_stop_while_the_old_tunnel_still_stands_puts_it_back(world, monkeypatch):
    ids = _rows()
    replace.start(ids["de1"], NEW)
    real = replace._ph_drain

    def on_drain(aid, it):
        if not replace._load().get("stop"):
            replace.stop()

        real(aid, it)

    monkeypatch.setitem(replace._PHASE, "drain", on_drain)
    run = world.go()
    assert run["status"] == "stopped" and "stopped by you" in run["why"] and not run["stop"]
    rows = _tunnels()
    assert set(rows) == {"de1-ir1", "de1-ir2", "fr-ir1"} and rows["de1-ir1"][0] == OLD and not any(world.nat.values()) and world.cuts == []
    replace.close()
    assert replace.state()["run"] is None and replace.state()["history"][0]["status"] == "stopped" and _servers()["DE1-new"] == NEW          # (both servers stay in the list)


@pytest.mark.parametrize("phase", ["build", "switch", "drain", "remove", "final", "back", "clean"])
def test_a_restart_of_the_panel_in_any_phase_loses_nothing(world, monkeypatch, phase):
    """The panel goes away right AFTER the work of the phase was done but before it was written down: the phase runs again after the start."""
    ids = _rows()
    replace.start(ids["de1"], NEW)
    real, done = replace._PHASE[phase], []

    def cut(aid, it):
        real(aid, it)

        if not done:
            done.append(it["name"])
            raise replace.Interrupted

    monkeypatch.setitem(replace._PHASE, phase, cut)
    run = world.go()
    assert run["status"] == "running" and done
    launched = []
    monkeypatch.setattr(replace, "_launch", launched.append)
    replace.run()
    assert launched == ["auto"]          # the job takes it up
    assert world.go()["status"] == "done", replace._load()["why"]
    rows = _tunnels()
    assert set(rows) == {"de1-ir1", "de1-ir2", "fr-ir1"} and rows["de1-ir1"][:2] == (NEW, [8072]) and rows["de1-ir2"][:2] == (NEW, [1822]) and not any(world.nat.values()) and world.cuts == []


def test_when_the_tunnel_cannot_be_built_again_the_users_stay_on_the_helper_and_continue_finishes_it(world):
    ids = _rows()
    world.bad_kinds = {("de1-ir1", "*")}
    replace.start(ids["de1"], NEW)
    run = world.go()
    assert run["status"] == "failed" and "1 of 2 tunnels are on the new server; de1-ir1 not yet" in run["why"]          # the other one was finished all the same
    assert world.nat["203.0.113.5"] == {"de1-ir1-rp": "on"} and _tunnels()["de1-ir1-rp"][0] == NEW and _servers()["DE1"] == OLD
    wanted, _ = replace.redirects()
    assert wanted == {ids["ir1"]: {"de1-ir1-rp": {"name": "de1-ir1-rp", "use": {"map": "8072:48072", "protos": "tcp"}}}}

    with pytest.raises(ValueError, match="stand on a temporary tunnel"):
        replace.close()

    world.bad_kinds = {("de1-ir1", "tcpmux")}          # its own type does not pass, the one that carried the users does
    replace.resume()
    assert world.go()["status"] == "done"
    assert _tunnels()["de1-ir1"][0] == NEW and ("build", "de1-ir1", "bp:wss", "8072=8072", replace._load()["new"]["id"]) in world.log


def test_no_tunnel_is_touched_when_the_new_server_does_not_answer_on_a_port(world):
    ids = _rows()
    world.listen[NEW] = {22, 8072}
    replace.start(ids["de1"], NEW)
    run = world.go()
    assert run["status"] == "failed" and "port 1820 of the new server" in run["why"] and run["step"] == "ports"
    assert not any(e[0] in ("build", "on", "delete") for e in world.log)
    world.listen[OLD] = {22, 8072}          # (a port that is dead on the old one too does not hold it back)
    replace.resume()
    assert world.go()["status"] == "done"


def test_a_server_that_is_off_is_replaced_too(world):
    ids = _rows()

    with session() as db:
        db.get(Server, ids["de1"]).online = False

    world.old_conns = 0
    replace.start(ids["de1"], NEW)
    assert world.go()["status"] == "done" and _servers()["DE1"] == NEW


def test_the_doctor_repairs_but_never_moves_them_meanwhile(world):
    ids = _rows()
    seen = []

    def look(name):
        if name == "de1-ir1-rp":
            with session() as db:
                seen.append((autopilot._BUSY.get("de1-ir1"), (db.get(Tunnel, ids["a"]).record or {}).get("protected"), (db.get(Tunnel, ids["b"]).record or {}).get("replace_guard")))

    world.hook = look
    replace.start(ids["de1"], NEW)
    assert world.go()["status"] == "done" and seen == [(7, True, None)]          # (the one that still waits for its turn is the Doctor's as always: moved when its Iran server is cut)
    assert "de1-ir1" not in autopilot._BUSY
    autopilot._BUSY["replace DE1"] = 7          # (the story of the replacement itself is not "a tunnel that is being repaired")
    assert "replace DE1" not in autopilot.repairing_names() and "DE1" not in autopilot.repairing_names()


def test_a_tunnel_that_was_moved_while_it_waited_is_taken_where_it_is_now(world):
    ids = _rows()

    def moved(name):
        if name == "de1-ir1-rp" and not any(e[0] == "moved" for e in world.log):          # the Doctor moves the second one to ir1 while the first one is in hand: another row, another Iran server
            world.log.append(("moved",))

            with session() as db:
                db.delete(db.get(Tunnel, ids["b"]))
                db.flush()
                db.add(Tunnel(name="de1-ir2", type="backhaul", transport="tcpmux", iran_server_id=ids["ir1"], foreign_server_id=ids["de1"], state="up", forwarded_ports=[1822], record={"port_mapping": "1822=1820"}))

    world.hook = moved
    replace.start(ids["de1"], NEW)
    run = world.go()

    if run["status"] == "failed":          # (its turn had come with the old list in hand: said, and Continue takes it from where it is)
        assert "press Continue" in run["why"]
        replace.resume()
        run = world.go()

    assert run["status"] == "done", run["why"]
    with session() as db:
        t = db.scalar(select(Tunnel).where(Tunnel.name == "de1-ir2"))
        assert t.foreign.host == NEW and t.iran_server_id == ids["ir1"] and t.forwarded_ports == [1822]


def test_a_tunnel_the_doctor_is_moving_is_not_touched(world):
    ids = _rows()
    st.put("failover", {"finish": [{"id": "x-1", "items": [{"old": 5, "temp": "de1-ir2-mv", "name": "de1-ir2"}]}]})
    assert "The Doctor is moving the tunnel de1-ir2" in " ".join(replace.plan(ids["de1"], NEW)["problems"])
    st.put("failover", {"finish": []})
    st.put("onward", {"routes": {"1:2": {"via": ids["fr"], "to": ids["de1"], "host": OLD}}})
    assert "onward ports" in " ".join(replace.plan(ids["de1"], NEW)["problems"])


def test_the_reconcile_of_the_standbys_knows_the_redirects_of_a_replacement(world, monkeypatch):
    ids = _rows()
    monkeypatch.setattr(standby, "parse_list", lambda out: {n: {} for n in out.split()})
    st.put("standby", {"touched": [ids["ir1"]]})
    item = {"old_id": ids["a"], "name": "de1-ir1", "iran": "ir1", "iran_id": ids["ir1"], "temp": "de1-ir1-rp", "map": "8072:48072", "protos": "tcp"}
    st.put("replace", {"run": {"id": "x", "status": "running", "role": "foreign", "items": [{**item, "phase": "drain"}]}})
    standby.reconcile()
    assert world.nat["203.0.113.5"] == {"de1-ir1-rp": "on"}          # gone from the server: put again
    world.log.clear()
    standby.reconcile()
    assert world.log == []          # it stands and it is wanted
    st.put("replace", {"run": {"id": "x", "status": "running", "role": "foreign", "items": [{**item, "phase": "clean"}]}})
    standby.reconcile()
    assert world.log == []          # parked rules keep open connections alive: not taken off under them
    st.put("replace", {"run": {}})
    standby.reconcile()
    assert world.log == [("off", "de1-ir1-rp")]


def test_users_who_ride_the_standby_of_a_tunnel_that_is_down_are_never_cut(world):
    """(the review before the release) The standby was taken away BEFORE the redirect was put: its users fell back on the dead tunnel until the rest was done."""
    ids = _rows()
    _standby_of(world, ids)
    replace.start(ids["de1"], NEW)
    assert world.go()["status"] == "done", replace._load()["why"]
    assert world.cuts == [] and world.at("on", "de1-ir1-rp") < world.at("off", "de1-ir1-sb") < world.at("delete", "de1-ir1-sb") < world.at("delete", "de1-ir1")
    assert not any(e == ("park", "de1-ir1-sb") for e in world.log)          # (a parked rule would sit above the redirect and send them to the dead tunnel)
    assert set(_tunnels()) == {"de1-ir1", "de1-ir2", "fr-ir1"} and not any(world.nat.values())
    assert "de1-ir1" in st.get("standby")["marked"] and not st.get("standby")["optout"]          # it had a standby: it gets one again


def test_a_stop_does_not_send_users_back_to_a_tunnel_that_is_down(world, monkeypatch):
    ids = _rows()
    _standby_of(world, ids)
    replace.start(ids["de1"], NEW)
    real, once = replace._ph_drain, []

    def on_drain(aid, it):
        if not once:
            once.append(1)
            replace.stop()

        real(aid, it)

    monkeypatch.setitem(replace._PHASE, "drain", on_drain)
    run = world.go()
    assert run["status"] == "stopped" and run["items"][0]["phase"] == "drain" and world.way("203.0.113.5", "de1-ir1") == "de1-ir1-rp" and world.cuts == []
    assert any(e[0] == "notice" and "press Continue soon" in e[1] for e in world.log) and replace.state()["run"]["past"] is True and standby_hands_off()

    with pytest.raises(ValueError, match="stand on a temporary tunnel"):
        replace.close()

    replace.resume()
    assert world.go()["status"] == "done" and world.cuts == []


def standby_hands_off():
    return replace.holds("de1-ir1") and not replace.holds("de1-ir2") and not replace.holds("fr-ir1")


def test_when_nobody_arrives_the_users_of_the_standby_have_it_back(world, monkeypatch):
    ids = _rows()
    _standby_of(world, ids)
    world.arrive = False
    real = world.conns
    monkeypatch.setattr(failover, "_open_conns", lambda tid: 14 if tid == ids["a"] else real(tid))          # (busy enough to be asked for the proof)
    replace.start(ids["de1"], NEW)
    run = world.go()
    assert run["status"] == "failed" and "not one new connection" in run["why"] and run["items"][0]["phase"] == "wait"
    assert world.nat["203.0.113.5"] == {"de1-ir1-sb": "on"} and world.cuts == [] and set(_tunnels()) == {"de1-ir1", "de1-ir1-sb", "de1-ir2", "fr-ir1"}
    assert "de1-ir1" in st.get("standby")["marked"]


def test_a_tunnel_whose_iran_server_dies_is_the_failovers_again_at_once(world, monkeypatch):
    ids = _rows()
    replace.start(ids["de1"], NEW)
    seen = []

    def dies(aid, it):
        with session() as db:
            db.get(Server, it["iran_id"]).online = False

        assert _tunnels()[it["name"]][2].get("protected")
        replace._LIVE.add(replace._load()["id"])
        replace.run()          # the job: it does not wait for the worker, which may hang on the dead server for minutes
        replace._LIVE.clear()
        seen.append(_tunnels()[it["name"]][2].get("protected"))
        seen.append([t["name"] for t in failover._tunnels_of(it["iran_id"])])          # the helper is nothing to move, and it must not hold the DNS records back
        raise replace.Halt("the Iran server does not answer")

    monkeypatch.setitem(replace._PHASE, "drain", dies)
    run = world.go()
    assert run["status"] == "failed" and seen[:2] == [None, ["de1-ir1", "fr-ir1"]], seen
    assert run["items"][0]["phase"] == "wait" and "de1-ir1-rp" not in _tunnels() and not any(e[0] in ("off", "park") for e in world.log)          # put back without asking the dead server anything
    assert not any(rec.get("protected") for _, _, rec in _tunnels().values())
    assert world.nat["203.0.113.5"] == {"de1-ir1-rp": "on"} and replace.redirects() == ({}, set())          # the rules go when the server is back: nobody asks for them (`standby.reconcile`)
    replace.close()
    assert replace.state()["run"] is None


def test_the_redirect_is_put_once_more_before_the_old_tunnel_goes(world, monkeypatch):
    ids = _rows()
    replace.start(ids["de1"], NEW)
    real = replace._ph_remove

    def flushed(aid, it):
        if it["name"] == "de1-ir1":          # somebody flushed the firewall of ITS Iran server (the turn of the other tunnel, in another thread, must not flush it in the middle of this removal)
            world.nat["203.0.113.5"] = {}

        real(aid, it)

    monkeypatch.setitem(replace._PHASE, "remove", flushed)
    assert world.go()["status"] == "done" and world.cuts == []


@pytest.mark.parametrize("phase", ["back", "clean"])
def test_a_tunnel_that_falls_on_its_own_ports_is_built_again_behind_the_redirect(world, monkeypatch, phase):
    ids = _rows()
    replace.start(ids["de1"], NEW)
    real, once = replace._PHASE[phase], []

    def falls(aid, it):
        if it["name"] == "de1-ir1" and not once:
            once.append(1)
            _state("de1-ir1", "down")

        real(aid, it)

    monkeypatch.setitem(replace._PHASE, phase, falls)
    assert world.go()["status"] == "done", replace._load()["why"]
    assert [e[1] for e in world.log if e[0] == "build"].count("de1-ir1") == 2 and _tunnels()["de1-ir1"][0] == NEW and not any(world.nat.values())
    assert world.cuts == []          # (the way back to the temporary tunnel comes before anything is removed)


def test_a_tunnel_that_is_up_but_carries_nothing_does_not_get_the_users(world):
    ids = _rows()
    world.shut = {"de1-ir1"}
    replace.start(ids["de1"], NEW)
    run = world.go()
    assert run["status"] == "failed" and "carries nothing" in run["why"] and world.way("203.0.113.5", "de1-ir1") == "de1-ir1-rp" and world.cuts == []


def test_what_an_iran_server_did_not_take_away_is_taken_away_before_anything_is_built_on_its_ports(world):
    ids = _rows()
    world.stuck = {"de1-ir1"}
    replace.start(ids["de1"], NEW)
    run = world.go()
    assert run["status"] == "failed" and "keeps its ports there" in run["why"] and run["items"][0]["phase"] == "remove" and run["items"][0]["sweep"]["action"] == "remove_tunnel_files"
    assert not any(e[:2] == ("build", "de1-ir1") for e in world.log) and world.way("203.0.113.5", "de1-ir1") == "de1-ir1-rp"
    world.stuck = set()
    replace.resume()
    assert world.go()["status"] == "done" and world.log.count(("sweep", "de1-ir1")) == 5 and world.cuts == []


def test_a_finished_tunnel_that_got_another_id_meanwhile_is_not_missed(world, monkeypatch):
    ids = _rows()
    replace.start(ids["de1"], NEW)
    real = replace._check

    def swapped(aid):          # the Doctor gave it another type while the others were in hand: another row with the same name
        with session() as db:
            t = db.scalar(select(Tunnel).where(Tunnel.name == "de1-ir1"))
            row = {"name": t.name, "type": "backhaul", "transport": "wssmux", "iran_server_id": t.iran_server_id, "foreign_server_id": t.foreign_server_id, "state": "up", "forwarded_ports": list(t.forwarded_ports), "record": dict(t.record or {})}
            db.delete(t)
            db.flush()
            db.add(Tunnel(id=900, **row))

        real(aid)

    monkeypatch.setitem(replace._RUN, "check", swapped)
    assert world.go()["status"] == "done", replace._load()["why"]


def test_the_reconcile_asks_what_is_wanted_after_it_has_read_the_server(world, monkeypatch):
    """The round over all servers takes minutes: with the answer of its beginning it put a redirect again that had just been let go."""
    ids = _rows()
    monkeypatch.setattr(standby, "parse_list", lambda out: {n: {} for n in out.split()})
    st.put("standby", {"touched": [ids["ir1"]]})
    item = {"old_id": ids["a"], "name": "de1-ir1", "iran": "ir1", "iran_id": ids["ir1"], "temp": "de1-ir1-rp", "map": "8072:48072", "protos": "tcp"}
    st.put("replace", {"run": {"id": "x", "status": "running", "role": "foreign", "items": [{**item, "phase": "final"}]}})

    def read(node, name, params=None, timeout=0):
        st.put("replace", {"run": {"id": "x", "status": "running", "role": "foreign", "items": [{**item, "phase": "back"}]}})          # it goes on while the server is being read
        return ""

    monkeypatch.setattr(standby, "run_script", read)
    standby.reconcile()
    assert world.log == []
    _standby_of(world, ids)          # and the standby of a tunnel in hand: its redirect is gone from the server on purpose, or still stands under ours
    world.nat["203.0.113.5"] = {}
    standby.reconcile()
    assert world.log == []
    st.put("replace", {"run": {}})
    monkeypatch.setattr(standby, "run_script", lambda node, name, params=None, timeout=0: "")
    standby.reconcile()
    assert world.log == [("on", "de1-ir1-sb", "8072:28072")]          # (nobody has it in hand: a handover whose redirect is gone is put again, as always)


def test_the_smart_repair_of_other_tunnels_goes_on_during_a_replacement():
    autopilot._BUSY.clear()

    try:
        autopilot._BUSY.update({"replace DE1": 7, "a": 7, "b": 7, "c": 7, "d": 7})
        assert autopilot.repairs_now() == 0
        autopilot._BUSY["e"] = 8
        assert autopilot.repairs_now() == 1
    finally:
        autopilot._BUSY.clear()


def test_a_finished_run_that_was_never_closed_is_in_the_history(world):
    ids = _rows()
    replace.start(ids["de1"], NEW)
    assert world.go()["status"] == "done" and replace.state()["history"] == []
    replace.start(ids["fr"], "203.0.113.99")
    assert [h["to"] for h in replace.state()["history"]] == [NEW] and replace.state()["run"]["old"]["name"] == "FR"


def test_the_node_goes_with_its_server_and_gets_its_name_back_at_night(world, monkeypatch):
    world.dns_core = True          # (1.69.440: a node that carries a DNS tunnel: port 53 is freed on the new server before the node is made)
    from nikatel.services import panels

    ids = _rows()
    all_nodes = {5: {"id": 5, "name": "DE1", "address": OLD, "status": "connected", "core_config_id": 3, "usage_coefficient": 0.5, "data_limit": 0, "keep_alive": 60}}
    edits = []
    monkeypatch.setattr(panels, "cred_for", lambda pid: {"id": pid})
    monkeypatch.setattr(pg_nodes, "by_server", lambda: {ids["de1"]: [{"panel_id": 1, "panel": "Main", "type": "pasarguard", "node_id": 5, "name": "DE1", "status": "connected"}]})
    monkeypatch.setattr(pg_nodes, "public_node", lambda raw: {**raw, "coefficient": raw["usage_coefficient"]})
    monkeypatch.setattr(pg_nodes, "_node_raw", lambda c, nid: dict(all_nodes[nid]))
    monkeypatch.setattr(pg_nodes, "_nodes_raw", lambda c: [dict(n) for n in all_nodes.values()])
    monkeypatch.setattr(pg_nodes, "_node_on", lambda c, s: (list(all_nodes.values()), next((pg_nodes.public_node(n) for n in all_nodes.values() if n["address"] == s["host"]), None), []))
    monkeypatch.setattr(pg_nodes, "_wait_connected", lambda c, nid, limit=None: {"status": "connected"})

    def make(c, sid, opts):
        all_nodes[9] = {"id": 9, "name": opts["name"], "address": NEW, "status": "connected", "core_config_id": opts["core_config_id"], "usage_coefficient": opts["usage_coefficient"], "data_limit": 0, "keep_alive": 30}
        world.res[500] = (True, ["connected"])
        return 500

    def edit(c, nid, ch):
        edits.append((nid, ch))
        all_nodes[nid].update(ch)

    monkeypatch.setattr(pg_nodes, "make_start", make)
    monkeypatch.setattr(pg_nodes, "node_edit", edit)
    monkeypatch.setattr(pg_nodes, "node_delete", lambda c, nid, confirm: {"deleted": all_nodes.pop(nid)["name"]})
    replace.start(ids["de1"], NEW)
    assert world.go()["status"] == "done", replace._load()["why"]
    assert list(all_nodes) == [9] and all_nodes[9]["core_config_id"] == 3 and all_nodes[9]["usage_coefficient"] == 0.5 and edits == [(9, {"keep_alive": 60})]
    assert all_nodes[9]["name"] == "DE1-new" and replace.state()["late"] == [{"name": "DE1", "now": "DE1-new"}]
    day = 1_800_000_000 // 86400 * 86400
    replace._late_names(day + 8 * 3600)          # 11:30 in Tehran
    assert all_nodes[9]["name"] == "DE1-new"          # a new name restarts the node: not while customers are on it
    replace._late_names(day + 86400 + 3600)          # 04:30 in Tehran
    assert all_nodes[9]["name"] == "DE1" and replace.state()["late"] == []
    assert ("dnsprep", NEW) in world.log


def test_a_small_extra_node_does_not_stand_in_the_way_of_a_replacement(world, monkeypatch):
    ids = _rows()
    main = {"panel_id": 1, "panel": "Main", "type": "pasarguard", "node_id": 5, "name": "DE1", "status": "connected"}
    extra = {**main, "node_id": 6, "name": "UPD-DE1"}
    monkeypatch.setattr(pg_nodes, "by_server", lambda: {ids["de1"]: [main, extra]})
    p = replace.plan(ids["de1"], NEW)
    assert p["node"]["id"] == 5 and p["helpers"] == [{"panel_id": 1, "id": 6, "name": "UPD-DE1"}]
    assert not [x for x in p["problems"] if "only a server with one" in x] and [w for w in p["warnings"] if "UPD-DE1" in w]
    monkeypatch.setattr(pg_nodes, "by_server", lambda: {ids["de1"]: [main, {**extra, "name": "DE1-b"}]})
    assert [x for x in replace.plan(ids["de1"], NEW)["problems"] if "only a server with one" in x]


def test_an_iran_server_is_replaced_by_the_doctors_own_move(world, monkeypatch):
    ids = _rows()
    moved = []
    monkeypatch.setattr(nodes, "where", lambda host: {"role": "iran", "country": "Iran", "country_code": "IR"})
    monkeypatch.setattr(failover, "move_blocked", lambda: "")
    new_ip = "203.0.113.11"
    world.dns = []

    def move(old, new, expect=None, tunnels=None):
        moved.append((old, new))

        with session() as db:
            for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == old)):
                t.iran_server_id = new

        world.res[600] = (True, ["moved"])
        return 600

    monkeypatch.setattr(failover, "move_server", move)
    p = replace.plan(ids["ir1"], new_ip)
    assert p["ok"] and [t["name"] for t in p["tunnels"]] == ["de1-ir1", "fr-ir1"], p["problems"]
    out = replace.start(ids["ir1"], new_ip)
    assert [s["key"] for s in out["run"]["steps"]] == ["prepare", "move", "dns", "check", "finish"]
    assert world.go()["status"] == "done", replace._load()["why"]
    assert len(moved) == 1 and _servers()["ir1"] == new_ip and len(_servers()) == 4


OWN = "package ffmpeg\nuser botuser\npath /opt/my-bot\nunit my-bot.service\n"


def test_the_servers_own_services_go_with_it(world, monkeypatch):
    moved = []
    monkeypatch.setattr(replace, "_carry_transfer", lambda old, new: moved.append((old["host"], new["host"])))
    world.carry = {OLD: OWN}
    ids = _rows()
    assert "my-bot" in " ".join(replace.plan(ids["de1"], NEW)["warnings"])
    replace.start(ids["de1"], NEW)
    assert world.go()["status"] == "done"
    steps = [(e[0], e[1]) for e in world.log if str(e[0]).startswith("carry_")]
    assert moved == [(OLD, NEW)] and steps == [("carry_pack", OLD), ("carry_unpack", NEW), ("carry_off", OLD)]


def test_the_small_extra_node_is_asked_to_connect_after_the_copy(world, monkeypatch):
    from nikatel.services import panels

    asked = []
    monkeypatch.setattr(replace, "_carry_transfer", lambda old, new: None)
    monkeypatch.setattr(panels, "cred_for", lambda pid: {"id": pid})
    monkeypatch.setattr(pg_nodes, "node_reconnect", lambda c, nid: asked.append((c["id"], nid)))
    world.carry = {OLD: OWN}
    ids = _rows()
    extra = {"panel_id": 1, "panel": "Main", "type": "pasarguard", "node_id": 6, "name": "UPD-DE1", "status": "connected"}
    monkeypatch.setattr(pg_nodes, "by_server", lambda: {ids["de1"]: [extra]})
    replace.start(ids["de1"], NEW)
    assert world.go()["status"] == "done", replace._load()["why"]
    assert asked == [(1, 6)]


def test_own_services_that_do_not_start_there_run_on_the_old_server_again(world, monkeypatch):
    monkeypatch.setattr(replace, "_carry_transfer", lambda old, new: None)
    world.carry, world.carried_state = {OLD: OWN}, "failed"
    ids = _rows()
    replace.start(ids["de1"], NEW)
    run = world.go()
    assert run["status"] == "failed" and "did not start" in run["why"]
    steps = [(e[0], e[1]) for e in world.log if str(e[0]).startswith("carry_")]
    assert steps == [("carry_pack", OLD), ("carry_unpack", NEW), ("carry_off", NEW), ("carry_back", OLD)]


def test_the_old_server_can_stay_in_the_list(world):
    ids = _rows()
    replace.start(ids["de1"], NEW, remove_old=False)
    assert world.go()["status"] == "done"
    assert _servers()["DE1"] == NEW and _servers()["DE1-old"] == OLD


def test_a_machine_is_in_one_replacement_only_and_marks_nobody_holds_are_taken_off(world):
    ids = _rows()
    replace.start(ids["de1"], NEW)
    assert replace.plan(ids["fr"], "203.0.113.99")["problems"] == []          # (1.69.427: another server may be replaced at the same time)
    assert "part of it" in " ".join(replace.plan(ids["fr"], NEW)["problems"])          # ... but not with a machine that is in hand

    with pytest.raises(ValueError, match="part of it"):
        replace.start(ids["fr"], NEW)

    with pytest.raises(ValueError, match="stop it first"):
        replace.close()

    st.put("replace", {"run": {}})
    replace._guard([ids["a"]], True)
    assert _tunnels()["de1-ir1"][2].get("protected")
    replace.run()
    assert not _tunnels()["de1-ir1"][2].get("protected")


def test_the_replacement_does_not_wait_for_its_temporary_tunnels(world):
    """1.69.365 (the owner, 2026-12-22: "see whether the transfer can be made faster"): on the real servers the wait for the temporary tunnel took its whole half hour every time, long after the users were on the new
    server. The story ends without it; the job takes the temporary tunnel away when its open connections have ended."""
    ids = _rows()
    world.late = 40
    replace.start(ids["de1"], NEW)
    run = world.go(helpers=False)
    assert run["status"] == "done" and _servers()["DE1"] == NEW and "DE1-new" not in _servers()          # the old server is out and the name is back: nothing was waited for
    rows = _tunnels()
    assert {"de1-ir1-rp", "de1-ir2-rp"} <= set(rows) and rows["de1-ir1"][0] == NEW and rows["de1-ir2"][0] == NEW
    assert world.nat["203.0.113.5"] == {"de1-ir1-rp": "parked"} and not any(e[0] == "delete" and e[1].endswith("-rp") for e in world.log) and world.cuts == []
    s = replace.state()
    assert sorted(h["temp"] for h in s["helpers"]) == ["de1-ir1-rp", "de1-ir2-rp"]
    assert all(t["phase"] == "done" and t["helper"] and t["label"] == replace.HELPER_LABEL for t in s["run"]["tunnels"])
    assert replace.redirects() == ({}, {"de1-ir1-rp", "de1-ir2-rp"})          # the reconcile of the standbys leaves their parked rules alone
    assert not replace.holds("de1-ir1") and autopilot._BUSY == {}          # the tunnel itself is an ordinary tunnel of the Doctor again
    assert set(st.get("standby")["optout"]) == {"de1-ir1-rp", "de1-ir2-rp"}          # its standby may be built at once: nobody of the replacement watches the tunnel any more (only the temporary tunnels get none)
    replace.close()
    assert replace.state()["run"] is None and len(replace.state()["helpers"]) == 2          # the window is put away, the next replacement may start; the temporary tunnels are not forgotten
    world.clock.t = 0

    for _ in range(5):
        replace._helpers_look()

    assert [h["left"] for h in replace.state()["helpers"]] == [40, 40] and {"de1-ir1-rp", "de1-ir2-rp"} <= set(_tunnels())          # connections are open on them: they stay
    world.late = 2

    for _ in range(3):          # (nobody: three looks in a row)
        replace._helpers_look()

    rows = _tunnels()
    assert replace.state()["helpers"] == [] and set(rows) == {"de1-ir1", "de1-ir2", "fr-ir1"} and not any(world.nat.values()) and world.cuts == []
    assert not any(k in rec for _, _, rec in rows.values() for k in ("protected", "replace_guard", "replace_temp")) and st.get("standby")["optout"] == {}
    assert world.at("park", "de1-ir1-rp") < world.at("off", "de1-ir1-rp") < world.at("delete", "de1-ir1-rp")


def test_a_busy_temporary_tunnel_goes_after_half_an_hour_and_an_iran_server_that_is_off_is_not_nobody(world):
    """Review of 1.69.365: an Iran server whose `online` flag fell for one look says nothing - the connections on the temporary tunnel are not reset for it. And a parked rule, which the reconcile of the standbys cannot
    see, is not forgotten on a server that was off when its tunnel went."""
    ids = _rows()
    world.late = 40
    replace.start(ids["de1"], NEW)
    assert world.go(helpers=False)["status"] == "done"
    world.clock.t = 0
    replace._helpers_look()
    assert len(replace.state()["helpers"]) == 2

    with session() as db:
        db.get(Server, ids["ir2"]).online = False

    for _ in range(4):
        replace._helpers_look()

    assert len(replace.state()["helpers"]) == 2 and "de1-ir2-rp" in _tunnels()          # off is not "nobody": the half hour is waited for
    world.clock.t = replace.DRAIN_LIMIT + 4000
    replace._helpers_look()
    assert [h["temp"] for h in replace.state()["helpers"]] == ["de1-ir2-rp"] and not any(n.endswith("-rp") for n in _tunnels())          # both tunnels are gone ...
    assert ("off", "de1-ir1-rp") in world.log and not world.nat["203.0.113.5"] and world.nat["203.0.113.9"] == {"de1-ir2-rp": "parked"}          # ... the rule on the server that is off waits
    replace._helpers_look()
    assert len(replace.state()["helpers"]) == 1

    with session() as db:
        db.get(Server, ids["ir2"]).online = True

    replace._helpers_look()
    assert replace.state()["helpers"] == [] and not any(world.nat.values()) and st.get("standby")["optout"] == {}


def test_a_temporary_tunnel_that_a_run_has_in_hand_again_is_not_taken_away(world, monkeypatch):
    """Review of 1.69.365: the panel died between "handed to the job" and "done"; the Continue finds the tunnel down and puts the users back on the temporary tunnel - which the job would have removed half an hour after
    the first hand-over, under them."""
    ids = _rows()
    world.late = 40
    replace.start(ids["de1"], NEW)
    real, once = replace._PHASE["clean"], []

    def dies(aid, it):
        real(aid, it)

        if it["name"] == "de1-ir1" and not once:
            once.append(1)
            raise replace.Interrupted

    monkeypatch.setitem(replace._PHASE, "clean", dies)
    assert world.go(helpers=False)["status"] == "running" and once
    assert "de1-ir1-rp" in [h["temp"] for h in replace.state()["helpers"]] and replace._item(ids["a"])["phase"] == "clean"
    world.clock.t = replace.DRAIN_LIMIT + 4000

    for _ in range(3):
        replace._helpers_look()

    assert "de1-ir1-rp" in _tunnels() and world.nat["203.0.113.5"] == {"de1-ir1-rp": "parked"}          # the run still has it: not touched, however late it is
    world.bad_kinds = {("de1-ir1", "*")}          # ... and now the tunnel is down and cannot be built again
    _state("de1-ir1", "down")
    run = world.go(helpers=False)
    assert run["status"] == "failed" and world.nat["203.0.113.5"] == {"de1-ir1-rp": "on"}          # the users ride the temporary tunnel again
    assert "de1-ir1-rp" not in [h["temp"] for h in replace.state()["helpers"]]

    for _ in range(3):
        replace._helpers_look()

    assert _tunnels()["de1-ir1-rp"][0] == NEW and world.nat["203.0.113.5"] == {"de1-ir1-rp": "on"} and world.cuts == []


def test_the_trouble_of_one_temporary_tunnel_does_not_hold_up_the_others(world, monkeypatch):
    ids = _rows()
    replace.start(ids["de1"], NEW)
    assert world.go(helpers=False)["status"] == "done"
    world.clock.t = replace.DRAIN_LIMIT + 4000
    real = replace._helper_one

    def odd(h):
        if h["temp"] == "de1-ir1-rp":
            raise KeyError("an odd record")

        real(h)

    monkeypatch.setattr(replace, "_helper_one", odd)
    replace._helpers_look()
    assert [(h["temp"], h["fails"]) for h in st.get("replace")["helpers"]] == [("de1-ir1-rp", 1)] and "de1-ir2-rp" not in _tunnels()


def test_a_look_that_cannot_start_does_not_keep_the_lock(world, monkeypatch):
    class NoThread:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    st.put("replace", {"helpers": [{"name": "x", "temp": "x-rp"}]})
    monkeypatch.setattr(replace, "_helpers_kick", KICK)
    monkeypatch.setattr(replace.threading, "Thread", NoThread)
    replace.run()
    assert not replace._CLEANING.locked()
    st.put("replace", {"helpers": []})


def test_what_cannot_be_taken_away_now_is_tried_again(world, monkeypatch):
    ids = _rows()
    replace.start(ids["de1"], NEW)
    assert world.go(helpers=False)["status"] == "done"
    world.clock.t = replace.DRAIN_LIMIT + 4000
    real = standby._rules_off

    def silent(node, name, park=False):
        raise ssh.SSHError("Connection timed out")

    monkeypatch.setattr(standby, "_rules_off", silent)
    replace._helpers_look()
    assert sorted((h["temp"], h["fails"]) for h in st.get("replace")["helpers"]) == [("de1-ir1-rp", 1), ("de1-ir2-rp", 1)] and {"de1-ir1-rp", "de1-ir2-rp"} <= set(_tunnels())
    monkeypatch.setattr(standby, "_rules_off", real)
    replace._helpers_look()
    assert replace.state()["helpers"] == [] and not any(n.endswith("-rp") for n in _tunnels())


@pytest.mark.parametrize("quick, minutes", [(False, 30), (True, 15)])
def test_an_old_tunnel_that_never_empties_goes_after_half_an_hour_or_after_the_quarter_the_owner_ticked(world, monkeypatch, quick, minutes):
    """The owner's rule of 2026-11-29 is half an hour at the most. A quarter of an hour is his own tick in the window, for one replacement (2026-12-22)."""
    ids = _rows()
    said = []
    monkeypatch.setattr(replace, "_say", lambda aid, line: said.append(line))
    world.old_conns = 100_000
    replace.start(ids["de1"], NEW, quick=quick)
    assert replace.state()["run"]["quick"] is quick and world.go()["status"] == "done"
    assert sum(f"on the old tunnel after {minutes} minutes" in s for s in said) == 2, said
    assert world.cuts == [] and _tunnels()["de1-ir1"][0] == NEW


def test_skip_ends_the_wait_that_runs_now_and_nothing_else(world, monkeypatch):
    """The owner (2026-12-22): "an optional skip at this stage: the tunnel changes at once, without waiting until the users' earlier connections have ended"."""
    ids = _rows()

    with session() as db:          # (one tunnel: what is pressed and what waits is in one thread, on one clock)
        db.delete(db.get(Tunnel, ids["b"]))

    said, real = [], replace._PHASE["drain"]
    monkeypatch.setattr(replace, "_say", lambda aid, line: said.append(line))
    world.old_conns = 100_000          # an old tunnel that never empties
    replace.start(ids["de1"], NEW)

    with pytest.raises(ValueError, match="nothing is waiting"):
        replace.skip()          # nothing waits yet

    def press(aid, it):
        assert replace.state()["run"]["can_skip"]
        replace.skip()
        real(aid, it)

    monkeypatch.setitem(replace._PHASE, "drain", press)
    assert not replace.state()["run"]["can_skip"]
    run = world.go()
    assert run["status"] == "done", run["why"]
    assert sum("you skipped the wait" in s for s in said) == 1 and not any("minutes; they reconnect" in s for s in said), said
    order = [world.at("on", "de1-ir1-rp"), world.at("delete", "de1-ir1"), world.at("build", "de1-ir1"), world.at("park", "de1-ir1-rp")]
    assert order == sorted(order) and world.cuts == [] and _tunnels()["de1-ir1"][0] == NEW          # the old one goes only behind the redirect, as always
    assert not replace.state()["run"]["can_skip"]

    with pytest.raises(ValueError, match="no replacement is running"):
        replace.skip()


def test_a_press_of_skip_is_about_the_waits_of_that_moment(world):
    st.put("replace", {"run": {"id": "x", "status": "running", "skip": 1_000}})
    assert replace._skipped(999) and not replace._skipped(1_000) and not replace._skipped(1_001)          # a tunnel that is handed over after the press waits as always
    st.put("replace", {"run": {}})
    assert not replace._skipped(0)


def test_the_job_looks_at_the_temporary_tunnels_in_a_thread_of_its_own_and_never_twice_at_a_time(world, monkeypatch):
    calls, gate = [], threading.Event()

    def slow():
        calls.append(1)
        gate.wait(5)

    monkeypatch.setattr(replace, "_helpers_kick", KICK)
    monkeypatch.setattr(replace, "_helpers_look", slow)
    replace.run()
    assert calls == []          # nothing waits: no thread
    st.put("replace", {"helpers": [{"name": "x", "temp": "x-rp"}]})
    replace.run()
    replace.run()

    for _ in range(200):
        if calls:
            break

        real_time.sleep(0.01)

    real_time.sleep(0.05)
    assert calls == [1]
    gate.set()

    for _ in range(500):
        if not replace._CLEANING.locked():
            break

        real_time.sleep(0.01)

    assert not replace._CLEANING.locked()
    st.put("replace", {"helpers": []})


# ------------------------------------------------------------------ the API and the page
def test_the_api(client):
    assert client.get("/api/replace").json()["run"] is None
    assert client.post("/api/replace/plan", json={"old_id": 99, "host": NEW}).status_code == 400
    assert client.post("/api/replace/start", json={"old_id": 99, "host": NEW}).status_code == 403          # the panel is read-only
    assert client.post("/api/replace/plan", json={"old_id": 1, "host": NEW, "ssh_user": "a b"}).status_code == 422
    assert client.post("/api/replace/start", json={"old_id": 99, "host": NEW, "quick": "perhaps"}).status_code == 422 and client.get("/api/replace").json()["helpers"] == []
    get_settings().read_only = False

    try:
        assert client.post("/api/replace/stop").status_code == 400 and client.post("/api/replace/continue").status_code == 400 and client.post("/api/replace/skip").status_code == 400
    finally:
        get_settings().read_only = True

    client.cookies.clear()
    assert client.get("/api/replace").status_code == 401


def test_the_button_stands_beside_add_server_and_in_the_menu_of_a_server():
    lab, js, css, html = ((WEB / n).read_text(encoding="utf-8") for n in ("lab.js", "replace.js", "lab.css", "index.html"))
    bar = lab[lab.index('return `<div class="lab-root">'):]
    assert bar.index("srvReplaceBtn()") < bar.index('class="pri sm lab-add"') and 'labIt("Replace this server…"' in lab
    assert html.index("/static/replace.js") < html.index("/static/lab.js") and "lab-rep" in css and ".rp-win" in css
    assert "|replace$)/" in (WEB / "app.js").read_text(encoding="utf-8")          # the poll of the window is not cancelled when the page changes (a cancelled read never answers: the button froze)
    assert "Replace server" in js and "needs_password" in js and "nothing is cancelled at its provider" in js

    from nikatel import main

    assert "replace.js" in main._STAMPED


def test_a_minimised_replace_window_has_one_chip_that_says_where_the_replacement_is_now():
    """The owner (2026-12-22, with a picture of three "Replacing TR2" chips at the bottom of the page): the button of the bar opens a NEW window each time, so every minimise made one more chip."""
    app, js = ((WEB / n).read_text(encoding="utf-8") for n in ("app.js", "replace.js"))
    put = app[app.index("window.minModal = () => {"):app.index("window.dockOpen = id => {")]
    assert 'const key = ov.querySelector(".rp-win") ? "rp" : "";' in put
    assert put.index("if (key) dock.items = dock.items.filter(x => x.key !== key);") < put.index("dock.items.push({id: ++dock.n, title, ov, key});")          # the chip before it goes, then the new one
    back = app[app.index("window.dockOpen = id => {"):app.index("window.dockDrop = id =>")]
    assert back.index("if (live && live.open()) { dockRender(); return; }") < back.index('m.appendChild(it.ov);') and "if (live && live.back) live.back();" in back          # opened from what the panel says now, not from the copy
    assert "window.dockDropKey = key =>" in back and "window.dockHas = key =>" in back
    assert "const live = it.key && DOCK_LIVE[it.key], said = live && live.status();\n  if (said) return said;" in app          # the chip says how far it is NOW
    assert "(window.DOCK_LIVE = window.DOCK_LIVE || {}).rp = {" in js and 'if (window.dockDropKey) dockDropKey("rp");' in js and 'dockHas("rp") ? 5000 : 15000' in js
    assert "if (!RP.run || RP.view !== \"run\") return false; openRun(); look(); return true; }" in js
    assert app.index("/* ---- the task dock") < app.index("const DOCK_LIVE = window.DOCK_LIVE = window.DOCK_LIVE || {};")


def test_the_window_has_the_tick_for_a_quarter_of_an_hour_and_shows_the_helper_that_still_empties():
    js = (WEB / "replace.js").read_text(encoding="utf-8")
    assert '<input type="checkbox" name="quick"${quick() ? " checked" : ""}>' in js and 'quick: !!d.get("quick")' in js and 'localStorage.setItem("nk.rpquick"' in js
    assert "${n && !iran ? `<label class=\"chk rp-tick\"><input type=\"checkbox\" name=\"quick\"" in js          # only where open connections are waited for: a foreign server with tunnels
    assert "t.left != null && (t.helper ||" in js and "r.tunnels.some(t => t.helper)" in js and "one to two hours" in js and "three quarters of an hour" in js
    assert 'r.can_skip ? btn("srvReplaceSkip()", "Skip the wait")' in js and 'await act("skip")' in js and js.index("srvReplaceSkip()") < js.index('btn("srvReplaceStop()", "Stop", "danger")')          # the owner's Skip, beside Stop, only while something waits



# ------------------------------------------------------------------ 1.69.423: nothing waits for the DNS change; the old server leaves by itself
def _bare(name="DE9"):
    """A foreign server no tunnel ends on: it only answers direct configs, by its DNS names."""
    with session() as db:
        f = Server(name=name, host=OLD, role="foreign", online=True)
        db.add(f)
        db.flush()
        return f.id


def _said(word):
    with session() as db:
        return [(e.level, e.text) for e in db.scalars(select(Event).order_by(Event.id)) if word in e.text]


def test_a_server_without_tunnels_is_replaced_without_any_wait_and_the_old_one_leaves_later(world, monkeypatch):
    steps = []
    monkeypatch.setattr(onboard, "run", lambda sid, s: steps.append(s) or {"read": "ok"})
    old = _bare()
    replace.start(old, NEW)
    t0 = world.time()
    run = world.go(leave=False)
    assert run["status"] == "done", run["why"]
    assert world.time() - t0 < 60          # (it stood still for the seven minutes of the DNS change)
    assert steps == [("read",)]          # no tunnel, no link to look at
    assert _servers() == {"DE9": NEW, "DE9-old": OLD} and world.dns[0]["ip"] == NEW          # the name is the new machine's at once; the old one answers the devices that still hold its address
    assert replace.state()["leaving"] == [{"name": "DE9-old", "was": "DE9", "host": OLD, "mins": 7}] and replace.state()["run"]["status"] == "done"
    replace._leaving_look()
    assert "DE9-old" in _servers()          # not before the change has reached everybody
    assert replace.close()["run"] is None and len(replace.state()["leaving"]) == 1          # the window is put away, the next replacement may start: the old server is not forgotten
    world.pause(425)
    replace._leaving_look()
    assert _servers() == {"DE9": NEW} and replace.state()["leaving"] == []
    assert [lv for lv, _ in _said("is out of the list")] == ["info"]


def test_with_tunnels_the_old_server_leaves_later_too_and_its_node_with_it(world, monkeypatch):
    from nikatel.services import panels

    ids = _rows()
    all_nodes = {5: {"id": 5, "name": "DE1", "address": OLD, "status": "connected", "core_config_id": 3, "usage_coefficient": 0.5, "data_limit": 0, "keep_alive": 60}}
    monkeypatch.setattr(panels, "cred_for", lambda pid: {"id": pid})
    monkeypatch.setattr(pg_nodes, "by_server", lambda: {ids["de1"]: [{"panel_id": 1, "panel": "Main", "type": "pasarguard", "node_id": 5, "name": "DE1", "status": "connected"}]})
    monkeypatch.setattr(pg_nodes, "public_node", lambda raw: {**raw, "coefficient": raw["usage_coefficient"]})
    monkeypatch.setattr(pg_nodes, "_node_raw", lambda c, nid: dict(all_nodes[nid]))
    monkeypatch.setattr(pg_nodes, "_nodes_raw", lambda c: [dict(n) for n in all_nodes.values()])
    monkeypatch.setattr(pg_nodes, "_node_on", lambda c, s: (list(all_nodes.values()), next((pg_nodes.public_node(n) for n in all_nodes.values() if n["address"] == s["host"]), None), []))
    monkeypatch.setattr(pg_nodes, "_wait_connected", lambda c, nid, limit=None: {"status": "connected"})

    def make(c, sid, opts):
        all_nodes[9] = {"id": 9, "name": opts["name"], "address": NEW, "status": "connected", "core_config_id": opts["core_config_id"], "usage_coefficient": opts["usage_coefficient"], "data_limit": 0, "keep_alive": 60}
        world.res[500] = (True, ["connected"])
        return 500

    monkeypatch.setattr(pg_nodes, "make_start", make)
    monkeypatch.setattr(pg_nodes, "node_edit", lambda c, nid, ch: all_nodes[nid].update(ch))
    monkeypatch.setattr(pg_nodes, "node_delete", lambda c, nid, confirm: {"deleted": all_nodes.pop(nid)["name"]})
    replace.start(ids["de1"], NEW)
    assert world.go(leave=False)["status"] == "done", replace._load()["why"]
    assert _servers()["DE1"] == NEW and _servers()["DE1-old"] == OLD and sorted(all_nodes) == [5, 9]          # the old node still answers the devices that hold the old address
    assert not [t for t in _tunnels() if "old" in t] and {"de1-ir1", "de1-ir2"} <= set(_tunnels())
    day = 1_800_000_000 // 86400 * 86400
    replace._late_names(day + 86400 + 3600)          # 04:30 in Tehran, while the old node still carries the name
    assert all_nodes[9]["name"] == "DE1-new" and len(replace.state()["late"]) == 1
    replace._leaving_look(world.time() + 3600)
    assert sorted(all_nodes) == [9] and "DE1-old" not in _servers() and replace.state()["leaving"] == []
    replace._late_names(day + 86400 + 3600)
    assert all_nodes[9]["name"] == "DE1" and replace.state()["late"] == []


def test_an_old_server_that_got_a_tunnel_or_cannot_be_taken_out_stays_and_says_so(world, monkeypatch):
    from nikatel.api import servers as api

    old = _bare()
    replace.start(old, NEW)
    assert world.go(leave=False)["status"] == "done"
    real, calls = api.delete_server, []

    def broken(sid, tunnels=False):
        calls.append(sid)
        raise RuntimeError("the database is busy")

    monkeypatch.setattr(api, "delete_server", broken)

    for _ in range(replace.LEAVE_TRIES - 1):
        replace._leaving_look(world.time() + 3600)

    assert len(calls) == replace.LEAVE_TRIES - 1 and replace.state()["leaving"][0]["name"] == "DE9-old" and not _said("could not be taken out")
    replace._leaving_look(world.time() + 3600)
    assert replace.state()["leaving"] == [] and "DE9-old" in _servers() and [lv for lv, _ in _said("could not be taken out")] == ["warn"]          # said once, then left alone
    monkeypatch.setattr(api, "delete_server", real)

    with session() as db:
        ir = Server(name="ir7", host="203.0.113.7", role="iran", online=True)
        db.add(ir)
        db.flush()
        db.add(Tunnel(name="de9-ir7", type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=old, state="up", forwarded_ports=[7001], record={"port_mapping": "7001"}))

    st.put("replace", {"leaving": [{"server_id": old, "name": "DE9-old", "was": "DE9", "host": OLD, "after": 0, "node": None}]})
    replace._leaving_look()
    assert replace.state()["leaving"] == [] and "DE9-old" in _servers() and "de9-ir7" in _tunnels() and [lv for lv, _ in _said("was built on it meanwhile")] == ["warn"]


def test_a_leaving_server_is_no_part_of_another_replacement_and_a_kept_one_does_not_leave(world):
    old = _bare()
    replace.start(old, NEW, remove_old=False)
    assert world.go(leave=False)["status"] == "done"
    assert _servers() == {"DE9": NEW, "DE9-old": OLD} and replace.state()["leaving"] == []          # the owner keeps it: nothing takes it out
    replace.close()
    st.put("replace", {"leaving": [{"server_id": old, "name": "DE9-old", "was": "DE9", "host": OLD, "after": int(world.time()) + 300, "node": None}]})
    p = replace.plan(old, "203.0.113.61")
    assert not p["ok"] and "leaves the list by itself" in p["problems"][0]

    with session() as db:
        new_id = db.scalar(select(Server.id).where(Server.name == "DE9"))

    p = replace.plan(new_id, OLD)
    assert not p["ok"] and any("leaves the list by itself" in x for x in p["problems"])
    st.put("replace", {"leaving": []})


def test_a_server_that_is_off_goes_at_once_as_before(world):
    old = _bare()

    with session() as db:
        db.get(Server, old).online = False

    replace.start(old, NEW)
    assert world.go(leave=False)["status"] == "done" and _servers() == {"DE9": NEW} and replace.state()["leaving"] == []


def test_the_window_says_that_the_old_server_leaves_by_itself():
    js = (WEB / "replace.js").read_text(encoding="utf-8")
    assert "leaving: d.leaving || []" in js and "(RP.leaving || []).find(v => v.host === r.old.host)" in js and "then it leaves by itself." in js and "${gone(r)}" in js


# ------------------------------------------------------------------ 1.69.427: several servers are replaced at the same time
NEW2 = "203.0.113.61"


def _both(world, ids):
    world.listen.update({"203.0.113.70": {22, 9001}, NEW2: {22, 9001}})
    a = replace.start(ids["de1"], NEW)["id"]
    b = replace.start(ids["fr"], NEW2)["id"]
    return a, b


def test_two_servers_are_replaced_side_by_side_each_with_its_own_story(world):
    ids = _rows()
    a, b = _both(world, ids)
    assert a != b and [r["old"]["name"] for r in replace.state()["runs"]] == ["DE1", "FR"] and replace.state()["run"]["id"] == a
    assert [e for e in world.log if e[0] == "launch"] == [("launch", "manual"), ("launch", "manual")]
    errs = []

    def one(aid, rid):
        try:
            replace._work(aid, rid)
        except Exception as e:  # noqa: BLE001  told below
            errs.append(e)

    ts = [threading.Thread(target=one, args=(7, a)), threading.Thread(target=one, args=(8, b))]

    for t in ts:
        t.start()

    for t in ts:
        t.join(60)

    assert not errs and not any(t.is_alive() for t in ts)
    assert {r["old"]["name"]: r["status"] for r in replace.state()["runs"]} == {"DE1": "done", "FR": "done"}, [r["why"] for r in replace.state()["runs"]]

    for _ in range(4):
        replace._helpers_look()

    replace._leaving_look(world.time() + 3600)
    assert world.cuts == [] and _servers() == {"ir1": "203.0.113.5", "ir2": "203.0.113.9", "DE1": NEW, "FR": NEW2}
    rows = _tunnels()
    assert {n: v[0] for n, v in rows.items()} == {"de1-ir1": NEW, "de1-ir2": NEW, "fr-ir1": NEW2} and not any(world.nat.values())          # every tunnel on its own new server, nothing left behind
    assert rows["de1-ir1"][1] == [8072] and rows["fr-ir1"][1] == [9001]
    builds = [e for e in world.log if e[0] == "build"]
    assert len({(e[1], e[3]) for e in builds}) == len(builds)          # built one after the other: no name and no port was taken twice
    assert replace.close(a)["run"]["id"] == b and replace.close(b)["run"] is None          # the next one moves up into the first place
    assert sorted(h["old"] for h in replace.state()["history"]) == ["DE1", "FR"]


def test_each_replacement_is_stopped_continued_and_put_away_by_itself(world):
    ids = _rows()
    a, b = _both(world, ids)
    assert replace.stop(b)["runs"][1]["stopping"] and not replace.state()["runs"][0]["stopping"]          # Stop means the one it names

    with pytest.raises(replace.Stopped), replace._as(b):
        replace._rest(0)

    with replace._as(a):
        replace._rest(0)          # the other one goes on

    with replace._as(b):
        replace._ended(8, replace.Stopped("stopped by you"))

    assert [r["status"] for r in replace.state()["runs"]] == ["running", "stopped"] and replace.active()

    with pytest.raises(ValueError, match="stop it first"):
        replace.close(a)

    assert [r["id"] for r in replace.close(b)["runs"]] == [a] and replace.close(b)["runs"][0]["id"] == a          # put away once; a second press changes nothing
    c = replace.start(ids["fr"], NEW2)["id"]          # ... and its server can be replaced anew
    assert replace.resume.__defaults__ == ("",) and [r["id"] for r in replace.state()["runs"]] == [a, c]
    world.log.clear()
    replace.run()          # after a restart of the panel the job takes up EVERY one that was running
    assert world.log == [("launch", "auto"), ("launch", "auto")]
    assert replace.holds("de1-ir1") is False and replace._load()["id"] == a

    with replace._as(c):
        assert replace._load()["old"]["name"] == "FR" and replace._patch(why="x")["id"] == c

    assert [r["why"] for r in replace.state()["runs"]] == ["", "x"]


def test_what_stands_in_the_way_of_one_more(world, monkeypatch):
    ids = _rows()

    with session() as db:
        db.add_all([Server(name="ir3", host="203.0.113.11", role="iran", online=True), Server(name="NL", host="203.0.113.80", role="foreign", online=True)])

    _both(world, ids)

    with session() as db:
        new_de = db.scalar(select(Server.id).where(Server.name == "DE1-new"))
        nl = db.scalar(select(Server.id).where(Server.name == "NL"))

    said = lambda old, host: " ".join(replace.plan(old, host)["problems"])
    assert "part of it" in said(ids["de1"], "203.0.113.90") and "part of it" in said(new_de, "203.0.113.90") and "part of it" in said(nl, NEW2)
    assert replace.plan(nl, "203.0.113.90")["problems"] == []
    monkeypatch.setattr(replace, "MAX_RUNS", 2)
    assert "2 replacements are in hand already" in said(nl, "203.0.113.90")

    with pytest.raises(ValueError, match="in hand already"):
        replace.start(nl, "203.0.113.90")

    monkeypatch.setattr(replace, "MAX_RUNS", 4)
    st.put("replace", {"more": [{**replace._all()[1], "role": "iran"}]})
    assert "one Iran server at a time" in said(ids["ir2"], "203.0.113.12") and "one Iran server at a time" not in said(nl, "203.0.113.90")


def test_the_redirects_and_the_marks_of_every_replacement_count(world):
    item = {"old_id": 1, "name": "t1", "iran": "ir1", "iran_id": 5, "temp": "t1-rp", "map": "8072:40072", "protos": "tcp"}
    st.put("replace", {"run": {"id": "x", "status": "running", "role": "foreign", "old": {"id": 1, "name": "A", "host": "h1"}, "new": {"id": 2, "name": "A-new", "host": "h2"}, "items": []},
                       "more": [{"id": "y", "status": "running", "role": "foreign", "old": {"id": 3, "name": "B", "host": "h3"}, "new": {"id": 4, "name": "B-new", "host": "h4"}, "items": [{**item, "phase": "drain"}]}]})
    assert replace.holds("t1") and replace.redirects()[0] == {5: {"t1-rp": {"name": "t1-rp", "use": {"map": "8072:40072", "protos": "tcp"}}}}
    from nikatel.services import standin

    src = Path(standin.__file__).read_text(encoding="utf-8")
    assert 'for run in [rep.get("run") or {}, *(rep.get("more") or [])]' in src          # a server of ANY replacement in hand gets no stand-in meanwhile
    st.put("replace", {"run": {}, "more": []})
    assert not replace.holds("t1") and not replace.active()


def test_the_api_names_the_replacement(world, client):
    ids = _rows()
    a, b = _both(world, ids)
    get_settings().read_only = False
    out = client.post("/api/replace/stop", params={"id": b}).json()
    assert [x["stopping"] for x in out["runs"]] == [False, True] and out["run"]["id"] == a
    assert client.post("/api/replace/close", params={"id": a}).status_code == 400          # it runs
    assert client.post("/api/replace/stop", params={"id": "nobody"}).status_code == 400 and client.post("/api/replace/continue", params={"id": a}).status_code == 400
    assert [x["id"] for x in client.get("/api/replace").json()["runs"]] == [a, b]


def test_the_window_lists_the_replacements_in_hand_and_every_button_names_its_own():
    js, css = (WEB / "replace.js").read_text(encoding="utf-8"), (WEB / "lab.css").read_text(encoding="utf-8")
    assert "RP.runs = d.runs || (d.run ? [d.run] : []);" in js and "const pick = () => RP.runs.find(r => r.id === RP.cur) || inHand()[0] || RP.runs[0] || null;" in js
    assert '"/api/replace/" + what + "?id=" + encodeURIComponent(RP.cur || "")' in js          # Stop, Skip, Continue and OK mean the replacement the window shows
    assert "take(d); RP.form.host = \"\"; openRun(d.id); refresh();" in js          # the window of the one that was just started
    assert "if (!id && all.length === 1) { openRun(all[0].id); return; }" in js and "if (!id && all.length > 1) { drawList(); return; }" in js and "if (mine) { openRun(mine.id); return; }" in js
    assert 'onclick="srvReplaceOpen(\'${esc(r.id)}\')"' in js and 'onclick="srvReplaceNew()">Replace another server</button>' in js and 'btn("srvReplaceNew()", "Replace another server")' in js
    assert "<b>${all.length} servers</b>" in js and "`${all.length} replacements · ${going} running`" in js          # the button of the bar and the chip count them
    assert "if (RP.runs.length) drawList(); else closeModal();" in js and "if (RP.runs.some(r => r.status === \"running\")) RP.timer" in js
    assert ".rp-pick { cursor: pointer; }" in css and "#rp-list { display: grid; gap: 12px; }" in css and ".rp-tr.bad > span { color: #ff6b8b; }" in css


def test_a_replacement_that_stopped_can_be_removed_from_the_list_without_opening_it():
    """1.69.430 - the owner, 2026-12-29: two rows "It stopped" and nothing to remove them with. The row has its own Remove; it is the close the window inside already had."""
    js, css = ((WEB / n).read_text(encoding="utf-8") for n in ("replace.js", "lab.css"))
    row = js[js.index("const listHtml"):js.index("These replacements work at the same time")]
    assert "srvReplaceDrop('${esc(r.id)}')" in row and "event.stopPropagation()" in row and 'run ? "<i></i>"' in row          # (a running one has no such button, and the click does not open the row)
    drop = js[js.index("window.srvReplaceDrop"):js.index("window.srvReplaceClose")]
    assert '"/api/replace/close?id=" + encodeURIComponent(id)' in drop and 'r.status === "running"' in drop and "gconfirm(" in drop and 'r.status !== "done"' in drop
    assert ".rp-tr.rp-pick > .rp-drop" in css


def test_putting_one_failed_replacement_away_leaves_the_other_one_alone(monkeypatch):
    replace.st.put("replace", {"run": {"id": "a", "status": "failed", "items": [], "role": "foreign", "old": {"id": 1, "name": "x"}, "new": {"id": 2, "host": "192.0.2.2"}},
                               "more": [{"id": "b", "status": "failed", "items": [], "role": "foreign", "old": {"id": 3, "name": "y"}, "new": {"id": 4, "host": "192.0.2.4"}}]})
    monkeypatch.setattr(replace, "_archive", lambda run: None)
    assert [r["id"] for r in replace._all()] == ["a", "b"]
    replace.close("b")
    assert [r["id"] for r in replace._all()] == ["a"]
    replace.close("a")
    assert replace._all() == []


def test_a_node_replaced_twice_in_a_day_waits_for_the_real_name_not_for_the_spare_one():
    """1.69.430 - the owner, 2026-12-29, a picture of a node called SW-new-new: the second replacement took the spare name of the first for the name."""
    first = replace.late_add([], {"panel_id": 1, "new_id": 75, "name": "SW", "temp": "SW-new"}, False, 100)
    assert first == [{"panel_id": 1, "node_id": 75, "name": "SW", "now": "SW-new", "after": 100, "soon": False}]
    second = replace.late_add([*first, {"panel_id": 1, "node_id": 74, "name": "TR3", "now": "TR3-new", "after": 90}], {"panel_id": 1, "new_id": 80, "name": "SW-new", "temp": "SW-new-new"}, True, 200)
    assert second == [{"panel_id": 1, "node_id": 74, "name": "TR3", "now": "TR3-new", "after": 90}, {"panel_id": 1, "node_id": 80, "name": "SW", "now": "SW-new-new", "after": 200, "soon": True}]
    assert replace.late_add(second, {"panel_id": 1, "new_id": 80, "name": "SW", "temp": "SW-new"}, True, 300)[-1]["name"] == "SW" and len(replace.late_add(second, {"panel_id": 1, "new_id": 80, "name": "SW", "temp": "SW-new"}, True, 300)) == 2


def test_a_server_without_tunnels_gets_its_node_name_back_at_once_and_one_with_tunnels_at_night(monkeypatch):
    from nikatel.services import panels as panels_mod

    done = []
    monkeypatch.setattr(panels_mod, "cred_for", lambda pid: {"id": pid})
    monkeypatch.setattr(replace.pg_nodes, "node_edit", lambda c, node_id, changes: done.append((node_id, changes["name"])))
    noon = 1_800_000_000 - (1_800_000_000 + 12600) % 86400 + 12 * 3600          # 12:00 in Tehran
    replace.st.put("replace", {"late": [{"panel_id": 1, "node_id": 78, "name": "NL2", "now": "NL2-new", "after": noon, "soon": True}, {"panel_id": 1, "node_id": 74, "name": "TR3", "now": "TR3-new", "after": noon, "soon": False},
                                        {"panel_id": 1, "node_id": 79, "name": "DE2", "now": "DE2-new", "after": noon, "soon": True}],
                               "leaving": [{"server_id": 9, "name": "DE2-old", "was": "DE2", "host": "192.0.2.9", "after": noon + 300, "node": {"panel_id": 1, "id": 71, "name": "DE2"}}]})
    replace._late_names(noon)
    assert done == [(78, "NL2")] and [x["node_id"] for x in replace.st.get("replace")["late"]] == [74, 79]          # (TR3 waits for the night, DE2 for its old node to leave)
    replace.st.put("replace", {"leaving": []})
    replace._late_names(noon + 600)
    assert done == [(78, "NL2"), (79, "DE2")] and [x["node_id"] for x in replace.st.get("replace")["late"]] == [74]
    replace._late_names(noon + 16 * 3600 + 1800)                                             # 04:30 in Tehran
    assert done[-1] == (74, "TR3") and replace.st.get("replace")["late"] == []


def test_the_node_install_reads_the_package_lists_first():
    """1.69.430 - a server five minutes old: "Failed to install jq with apt-get" stopped a real replacement on 2026-12-29."""
    text = next(v[0] for v in ssh.ACTIONS.values() if "pg-node.sh" in v[0] and "--api-key" in v[0])
    assert "apt-get update" in text and text.index("apt-get update") < text.index("pg-node.sh -o pg-node.sh") and "|| true" in text[text.index("apt-get update"):text.index("pg-node.sh -o pg-node.sh")]

