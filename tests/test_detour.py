"""1.69.353 - the detour: the users that still arrive at an Iran server that is cut from abroad are carried on, inside Iran, to the temporary tunnel on a server that has its line.

The owner, 2026-12-08: "automate that way in the Doctor too" - the way found the night before (the evening of 2026-12-07 seven of the ten Iran servers lost their line abroad while Iran-to-Iran lost nothing).
The failover asks for the detour the moment a temporary tunnel carries (`failover._detour` -> `detour.put_for`); the job lets a port go when the server's own tunnel carries again or the tunnel it led to is
gone, and cleans the chains later. Nothing here touches a server: the actions, the look and Telegram are fakes (the real rules are tried between network namespaces by the kit, not here)."""
import os
import subprocess
import time

import pytest

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import autopilot, detour, failover, pulse
from nikatel.services import settings as st


# ------------------------------------------------------------------ pure
def test_the_users_ports_of_a_tunnel_and_the_map_of_the_action():
    assert detour.users_ports("8072,1822:1820, 11422:8680,8072,x,0,70000") == [8072, 1822, 11422]
    assert detour.users_ports("") == [] and detour.users_ports(None) == [] and detour.users_ports(8072) == [8072]
    ports = {"8072": {"host": "203.0.113.9", "port": 8072}, "1822": {"host": "203.0.113.8", "port": 1822}}
    assert detour.map_text(ports) == "1822:203.0.113.8:1822,8072:203.0.113.9:8072"


def test_a_port_goes_back_when_the_own_tunnel_carries_again_and_is_let_go_when_its_target_is_gone():
    ports = {"8072": {"host": "203.0.113.9", "port": 8072, "to_id": 9}, "1822": {"host": "203.0.113.9", "port": 1822, "to_id": 9}}
    there = {(9, 8072), (9, 1822)}
    now = 10_000
    d = detour.decide
    assert d(ports, False, {8072: ("up", now - 900)}, there, now) == []                                   # the server is still cut: a state from before the cut says nothing
    assert d(ports, True, {8072: ("down", now - 900), 1822: ("up", now - 20)}, there, now) == []          # back, but its tunnels are not up for a minute yet
    assert d(ports, True, {8072: ("up", now - 61), 1822: ("up", now - 20)}, there, now) == [(8072, "its own tunnel carries again")]
    assert d(ports, False, {}, {(9, 8072)}, now) == [(1822, "the tunnel it led to is gone")]
    assert d(ports, True, {}, there, now) == []                                                           # back with no tunnel of its own on those ports (they stayed on the other server): the detour is what serves a name that still points here
    assert d({}, True, {}, set(), now) == []


def test_ports_a_failover_wrote_down_while_the_job_asked_the_servers_are_not_lost():
    a = {"server": "ir-a", "ports": {"1": {"port": 1}}, "parked_at": 0}
    m = detour.merge
    assert m({"5": a}, {"5": {**a, "fail": "x"}}, {"5": a}) == {"5": {**a, "fail": "x"}}
    cur = {"5": {**a, "ports": {"1": {"port": 1}, "2": {"port": 2}}}, "6": {"server": "ir-b", "ports": {"3": {"port": 3}}}}
    out = m({"5": a}, {"5": {**a, "ports": {}, "parked_at": 77}}, cur)
    assert out["5"]["ports"] == {"2": {"port": 2}} and out["5"]["parked_at"] == 0          # the job let port 1 go; port 2 came in meanwhile: kept, and the server is not parked
    assert out["6"] == cur["6"]                                                            # a server the job did not see
    assert m({"5": a}, {"5": None}, {"5": a}) == {}                                        # cleaned
    assert m({"5": a}, {"5": None}, cur)["5"]["ports"] == {"2": {"port": 2}}              # ... unless a port came in at that moment
    hand = {**a, "ports": {}, "hand": True, "parked_at": 5}
    assert m({"5": a}, {"5": a}, {"5": hand}) == {"5": hand}                               # taken off by hand while the job asked: the hand wins


# ------------------------------------------------------------------ the actions
def test_the_actions_take_only_ports_and_addresses():
    text = ssh.render_action("detour_on", {"MAP": "8072:203.0.113.9:8072,1822:203.0.113.9:1822"})
    assert "-j DNAT --to-destination" in text and "-j MASQUERADE" in text and "NKDET_PRE" in text and "ip_forward" in text and "/dev/tcp/" in text and "map='8072:203.0.113.9:8072,1822:203.0.113.9:1822'" in text

    for bad in ("", "8072", "8072:203.0.113.9", "8072:example.com:80", "8072:203.0.113.9:80;reboot", "8072:203.0.113.9:80 -j ACCEPT", "8072:$(id):80", "8072:2001:db8::1:80"):
        with pytest.raises(ValueError):
            ssh.render_action("detour_on", {"MAP": bad})

    assert "NKDET" in ssh.render_action("detour_off", {"PORTS": "8072,1822", "PARK": "1"}) and ssh.render_action("detour_off", {"PORTS": "0", "PARK": "0"})

    for bad in ({"PORTS": "", "PARK": "1"}, {"PORTS": "8072;id", "PARK": "1"}, {"PORTS": "8072", "PARK": "2"}, {"PORTS": "08", "PARK": "1"}):
        with pytest.raises(ValueError):
            ssh.render_action("detour_off", bad)

    assert "detour_look" in ssh.SCRIPTS


def test_the_scripts_ask_for_the_right_rules_and_skip_a_target_that_does_not_answer(tmp_path):
    """The rendered scripts, run by bash against a stand-in for iptables that keeps the rules in files. The target of port 1822 answers (a listener of this test), the one of port 8072 does not."""
    import socket

    box = tmp_path / "bin"
    box.mkdir()
    (box / "sysctl").write_text("#!/bin/sh\nexit 0\n")
    (box / "iptables").write_text(r'''#!/bin/sh
echo "IPT $*" >> "$BOX/log"
t=filter; [ "$1" = "-w" ] && shift; [ "$1" = "-t" ] && { t=$2; shift 2; }
op=$1; ch=$2; shift 2 2>/dev/null
f="$BOX/$t.$ch"
case "$op" in
  -N) [ -f "$f" ] && exit 1; : > "$f";;
  -S) if [ -n "$ch" ]; then [ -f "$f" ] && sed "s/^/-A $ch /" "$f"; else for x in "$BOX/$t".*; do [ -f "$x" ] && sed "s/^/-A ${x##*.} /" "$x"; done; fi;;
  -C) [ -f "$f" ] && grep -qxF -- "$*" "$f";;
  -A) echo "$*" >> "$f";;
  -I) shift; { echo "$*"; cat "$f" 2>/dev/null; } > "$f.n"; mv "$f.n" "$f";;
  -D) grep -vxF -- "$*" "$f" > "$f.n"; mv "$f.n" "$f";;
  -F) [ -f "$f" ] && : > "$f";;
  -X) rm -f "$f";;
esac
''')

    for f in box.iterdir():
        f.chmod(0o755)

    for base in ("nat.PREROUTING", "nat.POSTROUTING", "filter.FORWARD"):
        (box / base).write_text("")

    env = {**os.environ, "PATH": f"{box}:{os.environ['PATH']}", "BOX": str(box)}

    def run(text):
        return subprocess.run(["bash", "-c", text], env=env, capture_output=True, text=True, timeout=30, check=False).stdout

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    live = srv.getsockname()[1]
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    gone = dead.getsockname()[1]
    dead.close()

    try:
        out = run(ssh.render_action("detour_on", {"MAP": f"1822:127.0.0.1:{live},8072:127.0.0.1:{gone}"}))
        assert detour._RE_ON.search(out).groups() == ("1", f"127.0.0.1:{gone}"), out
        pre = (box / "nat.NKDET_PRE").read_text()
        assert pre.strip() == f"-p tcp --dport 1822 -m comment --comment nikatel-detour -j DNAT --to-destination 127.0.0.1:{live}"          # the port whose target does not answer gets NO rule
        assert "--ctstate DNAT" in (box / "nat.NKDET_POST").read_text() and "MASQUERADE" in (box / "nat.NKDET_POST").read_text()
        assert (box / "nat.PREROUTING").read_text().strip() == "-m comment --comment nikatel-detour -j NKDET_PRE" and "NKDET_FWD" in (box / "filter.FORWARD").read_text()
        assert detour._RE_LOOK.search(run(ssh.SCRIPTS["detour_look"][0])).groups() == ("1", "1", "1822")
        run(ssh.render_action("detour_on", {"MAP": f"1822:127.0.0.1:{live},2052:127.0.0.1:{live}"}))
        assert (box / "nat.PREROUTING").read_text().count("NKDET_PRE") == 1 and (box / "nat.NKDET_PRE").read_text().count("DNAT") == 2          # put again: nothing twice
        out = run(ssh.render_action("detour_off", {"PORTS": "1822", "PARK": "1"}))
        assert detour._RE_OFF.search(out).group(1) == "1" and "--dport 2052" in (box / "nat.NKDET_PRE").read_text() and "NKDET_PRE" in (box / "nat.PREROUTING").read_text()      # parked: the jump and the other port stay
        out = run(ssh.render_action("detour_off", {"PORTS": "0", "PARK": "0"}))
        assert detour._RE_OFF.search(out).groups() == ("0", "0") and not (box / "nat.NKDET_PRE").exists() and (box / "nat.PREROUTING").read_text() == ""
    finally:
        srv.close()


# ------------------------------------------------------------------ the failover asks, the job ends it
class World:
    """ir-x is ON but cut from abroad and carries t1 (ports 8072, 1822) and t2 (2052), both down; ir-h has its line; ir-off is simply off."""

    def __init__(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "read_only", False)
        monkeypatch.setattr(detour.jobs, "stopping", lambda: False)          # (an earlier test that shut the app down leaves the flag set)
        self.calls, self.told, self.rules, self.fail, self.skip = [], [], {}, "", []

        with session() as db:
            x = Server(name="ir-x", host="203.0.113.5", role="iran", online=True, last_error=pulse.IRAN_ONLY + " (seen from Iran)")
            h = Server(name="ir-h", host="203.0.113.9", role="iran", online=True)
            off = Server(name="ir-off", host="203.0.113.7", role="iran", online=False)
            fo = Server(name="fo1", host="198.51.100.1", role="foreign", online=True)
            db.add_all([x, h, off, fo])
            db.flush()
            now = int(time.time())
            db.add_all([Tunnel(name="t1", type="backhaul", transport="tcpmux", iran_server_id=x.id, foreign_server_id=fo.id, state="down", state_since=now - 90, forwarded_ports=[8072, 1822]),
                        Tunnel(name="t2", type="backhaul", transport="tcpmux", iran_server_id=x.id, foreign_server_id=fo.id, state="down", state_since=now - 90, forwarded_ports=[2052])])
            db.flush()
            self.ids = {s.name: s.id for s in (x, h, off, fo)}

        self.target = {"id": self.ids["ir-h"], "name": "ir-h", "ip": "203.0.113.9"}
        monkeypatch.setattr(detour, "run_action", self.act)
        monkeypatch.setattr(detour, "run_script", self.look)
        monkeypatch.setattr(detour.telegram, "send_text", lambda text, require_enabled=True: self.told.append(text) or (True, ""))

    def act(self, node, name, params=None, timeout=90):
        self.calls.append((node.host, name, dict(params or {})))

        if self.fail:
            return f"DETOUR_FAIL {self.fail}"

        mine = self.rules.setdefault(node.host, set())

        if name == "detour_on":
            for e in params["MAP"].split(","):
                p, h, q = e.split(":")

                if f"{h}:{q}" not in self.skip:
                    mine.add(int(p))

            return f"DETOUR_ON {len(mine)} {','.join(self.skip) or '-'}"

        if params["PARK"] == "1":
            mine -= {int(p) for p in params["PORTS"].split(",")}
            return f"DETOUR_OFF {len(mine)} 3"

        self.rules.pop(node.host, None)
        return "DETOUR_OFF 0 0"

    def look(self, node, name, params=None, timeout=40):
        mine = self.rules.get(node.host)
        return f"DETOUR {len(mine)} 1 x" if mine else "DETOUR 0 0 -"

    def twin(self, name, ports):
        with session() as db:
            db.add(Tunnel(name=name, type="backhaul", transport="tcpmux", iran_server_id=self.ids["ir-h"], foreign_server_id=self.ids["fo1"], state="up", state_since=int(time.time()), forwarded_ports=ports))

    def route(self, name="ir-x"):
        return (st.get("detour")["routes"] or {}).get(str(self.ids[name])) or {}

    def age(self, **back):
        """Move times of the route into the past (`at=100` makes it 100 seconds older)."""
        key = str(self.ids["ir-x"])
        r = dict(self.route())
        r.update({k: int(r.get(k) or time.time()) - v for k, v in back.items()})
        st.put("detour", {"routes": {key: r}})

    def events(self):
        with session() as db:
            return [e.text for e in db.query(Event).order_by(Event.id) if e.text.startswith("Detour")]


def test_a_cut_server_gets_the_detour_and_a_server_that_is_off_does_not(monkeypatch):
    w = World(monkeypatch)
    w.twin("t1-mv", [8072, 1822])
    line = detour.put_for(w.ids["ir-x"], w.target, "8072,1822", "t1-mv")
    assert w.calls == [("203.0.113.5", "detour_on", {"MAP": "1822:203.0.113.9:1822,8072:203.0.113.9:8072"})]
    assert "ir-x on port(s) 1822, 8072 are carried on to ir-h inside Iran" in line and "until ir-x carries them itself again" in line
    r = w.route()
    assert sorted(r["ports"]) == ["1822", "8072"] and r["ports"]["8072"] == {"host": "203.0.113.9", "port": 8072, "to_id": w.ids["ir-h"], "to": "ir-h", "tunnel": "t1-mv", "at": r["ports"]["8072"]["at"]}
    assert detour.put_for(w.ids["ir-off"], w.target, "9000", "t9-mv") == "" and len(w.calls) == 1          # simply off: nobody reaches it, the DNS is the way
    assert detour.put_for(w.ids["ir-h"], w.target, "9000", "t9-mv") == "" and len(w.calls) == 1            # a server that has its line
    assert detour.put_for(w.ids["ir-x"], {**w.target, "ip": "ir-h.example"}, "9000", "t9-mv") == ""       # no address to send them to
    assert detour.put_for(w.ids["ir-x"], w.target, "", "t9-mv") == "" and len(w.calls) == 1
    w.skip = ["203.0.113.9:2052"]
    line = detour.put_for(w.ids["ir-x"], w.target, "2052", "t2-mv")
    assert "no detour on ir-x" in line and "2052" in line and sorted(w.route()["ports"]) == ["1822", "8072"]          # the target does not answer the cut server on that port: no rule, nothing written down
    w.skip, w.fail = [], "this server has no iptables"
    line = detour.put_for(w.ids["ir-x"], w.target, "2052", "t2-mv")
    assert "could not be put (this server has no iptables)" in line and "as before" in line
    w.fail = ""
    detour.set_enabled(False)
    n = len(w.calls)
    assert detour.put_for(w.ids["ir-x"], w.target, "2052", "t2-mv") == "" and len(w.calls) == n
    j = detour.state()
    assert j["on"] is False and j["routes"][0]["server"] == "ir-x" and [p["port"] for p in j["routes"][0]["ports"]] == [1822, 8072] and j["routes"][0]["ports"][0]["to"] == "ir-h"


def test_the_owner_is_told_once_and_the_ports_go_back_when_the_own_tunnels_carry_again(monkeypatch):
    w = World(monkeypatch)
    w.twin("t1-mv", [8072, 1822])
    w.twin("t2-mv", [2052])
    detour.put_for(w.ids["ir-x"], w.target, "8072,1822", "t1-mv")
    detour.put_for(w.ids["ir-x"], w.target, "2052", "t2-mv")
    detour.run()
    assert w.told == [] and len(w.calls) == 2                                              # the tunnels of a server get their temporary tunnels one after the other: told a little later, once
    w.age(at=100)
    detour.run()
    detour.run()
    assert len(w.told) == 1 and "ir-x is cut from abroad but Iran still reaches it" in w.told[0] and "3 port(s)" in w.told[0] and "ir-h" in w.told[0] and w.events() == w.told

    with session() as db:                                                                  # the line is back; t1 comes up, t2 not yet
        db.get(Server, w.ids["ir-x"]).last_error = ""
        t1 = db.query(Tunnel).filter_by(name="t1").one()
        t1.state, t1.state_since = "up", int(time.time()) - 300

    detour.run()
    assert len(w.calls) == 2                                                               # the job has seen the server back for a moment only: a state from before the cut is not trusted
    w.age(on_since=70)
    detour.run()
    assert w.calls[-1] == ("203.0.113.5", "detour_off", {"PORTS": "1822,8072", "PARK": "1"}) and sorted(w.route()["ports"]) == ["2052"] and len(w.told) == 1

    with session() as db:
        t2 = db.query(Tunnel).filter_by(name="t2").one()
        t2.state, t2.state_since = "up", int(time.time()) - 300

    detour.run()
    assert w.calls[-1][2] == {"PORTS": "2052", "PARK": "1"} and w.route()["ports"] == {} and w.route()["parked_at"] > 0
    assert len(w.told) == 2 and "ir-x no longer sends its users on" in w.told[1] and "its own tunnel carries again" in w.told[1]
    n = len(w.calls)
    detour.run()
    assert len(w.calls) == n                                                               # parked: the chains stay for the connections that are open ...
    w.age(parked_at=detour.CLEAN_AFTER + 5)
    detour.run()
    assert w.calls[-1][2] == {"PORTS": "0", "PARK": "0"} and st.get("detour")["routes"] == {} and w.rules == {}          # ... and go later


def test_a_port_whose_target_is_gone_is_let_go_and_a_reboot_puts_the_rules_again(monkeypatch):
    w = World(monkeypatch)
    w.twin("t1-mv", [8072, 1822])
    detour.put_for(w.ids["ir-x"], w.target, "8072,1822", "t1-mv")
    detour.put_for(w.ids["ir-x"], w.target, "2052", "t2-mv")                               # (its temporary tunnel is not there: removed again a moment later)
    detour.run()
    assert w.calls[-1][2] == {"PORTS": "2052", "PARK": "1"} and sorted(w.route()["ports"]) == ["1822", "8072"]
    w.rules.clear()                                                                        # (a reboot of the cut server)
    n = len(w.calls)
    detour.run()
    assert len(w.calls) == n                                                               # not read every half minute
    w.age(checked=detour.RECHECK + 5)
    detour.run()
    assert w.calls[-1] == ("203.0.113.5", "detour_on", {"MAP": "1822:203.0.113.9:1822,8072:203.0.113.9:8072"}) and w.rules["203.0.113.5"] == {1822, 8072}
    w.fail = "the kernel did not take the rule"
    w.age(checked=detour.RECHECK + 5)
    w.rules.clear()
    detour.run()
    assert "did not take the rule" in w.route()["fail"] and w.route()["retry"] > time.time() and sum("could not be changed" in e for e in w.events()) == 1
    w.fail = ""

    with session() as db:                                                                  # the owner deletes the cut server: nobody is left to ask
        db.get(Server, w.ids["ir-x"]).enabled = False

    detour.run()
    assert st.get("detour")["routes"] == {}


def test_the_switch_and_the_hand_end_a_detour_the_careful_way(monkeypatch, client):
    w = World(monkeypatch)
    w.twin("t1-mv", [8072, 1822])
    detour.put_for(w.ids["ir-x"], w.target, "8072,1822", "t1-mv")
    j = client.get("/api/detour").json()
    assert j["ok"] is True and j["on"] is True and j["routes"][0]["server"] == "ir-x"
    assert client.post(f"/api/detour/{w.ids['ir-h']}/off").status_code == 400
    j = client.post(f"/api/detour/{w.ids['ir-x']}/off").json()
    assert w.calls[-1][2] == {"PORTS": "1822,8072", "PARK": "1"} and j["routes"][0]["ports"] == [] and w.route()["hand"] is True
    detour.put_for(w.ids["ir-x"], w.target, "8072", "t1-mv")
    assert sorted(w.route()["ports"]) == ["8072"] and w.route()["hand"] is False
    assert client.put("/api/detour", json={"on": False}).json()["on"] is False
    detour.run()
    assert w.calls[-1][2] == {"PORTS": "8072", "PARK": "1"} and w.route()["ports"] == {}
    monkeypatch.setattr(get_settings(), "read_only", True)
    assert client.put("/api/detour", json={"on": True}).status_code == 403 and client.post(f"/api/detour/{w.ids['ir-x']}/off").status_code == 403


def test_the_failover_asks_for_the_detour_when_a_temporary_tunnel_carries(monkeypatch):
    w = World(monkeypatch)
    said, asked = [], []
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: said.append(line))
    p = {"server_id": w.ids["ir-x"], "server": "ir-x", "target": w.target}
    failover._detour(7, p, {"name": "t1", "ports": "8072,1822:1820"}, "t1-mv")
    assert w.calls == [("203.0.113.5", "detour_on", {"MAP": "1822:203.0.113.9:1822,8072:203.0.113.9:8072"})] and said and said[0].startswith("t1: the users that still arrive at ir-x")
    monkeypatch.setattr(detour, "put_for", lambda *a: asked.append(a) or 1 / 0)          # whatever goes wrong with the detour does not stop the failover
    failover._detour(7, p, {"name": "t1", "ports": "8072"}, "t1-mv")
    assert len(asked) == 1 and len(said) == 1


def test_the_temporary_tunnels_of_a_cut_server_get_their_detour(monkeypatch):
    from test_temp_tunnel import World as TempWorld

    failover._TEMPING.clear()
    failover._HOLD.items = None
    tw = TempWorld(monkeypatch)
    asked = []
    monkeypatch.setattr(failover, "_detour", lambda aid, p, snap, temp: asked.append((p["server_id"], p["target"]["id"], snap["name"], temp)))
    assert failover._work(7, tw.plan()) is True
    assert sorted(a[2] for a in asked) == ["t1", "t2", "t3"] and {a[0] for a in asked} == {tw.ids["ir1"]} and {a[1] for a in asked} == {tw.ids["ir2"]} and all(a[3] and a[3] != a[2] for a in asked)
    failover._TEMPING.clear()
    failover._HOLD.items = None


def test_a_port_carried_to_another_tunnel_goes_home_to_whatever_tunnel_forwards_it_again_also_one_to_a_new_foreign_server(monkeypatch):
    """1.69.402 - the owner, 2026-12-24: "whenever the server of that location is back, or replaced, the Doctor itself must fix the locations". The way home hangs on the users' PORT of the Iran server, not
    on the name of the tunnel or on its foreign server: a tunnel to the server that REPLACED the dead one takes its users back like the old one would."""
    w = World(monkeypatch)
    now = int(time.time())

    with session() as db:
        db.get(Server, w.ids["ir-x"]).last_error = ""                                                    # the Iran server is fine: the FOREIGN server of t1 is off

    w.twin("elsewhere", [9072, 9822])
    assert detour.put_far(w.ids["ir-x"], w.target, {8072: 9072, 1822: 9822}, "elsewhere", 600) == ([1822, 8072], "")
    detour.run()
    assert sorted(w.route()["ports"]) == ["1822", "8072"]                                                # t1 is down: its users stay where they are carried

    with session() as db:                                                                                # the owner replaces the server: the old tunnel goes, a tunnel to the NEW server forwards the same ports
        new = Server(name="fo-new", host="198.51.100.9", role="foreign", online=True)
        db.add(new)
        db.flush()
        db.delete(db.query(Tunnel).filter_by(name="t1").one())
        db.add(Tunnel(name="t1-again", type="backhaul", transport="tcpmux", iran_server_id=w.ids["ir-x"], foreign_server_id=new.id, state="up", state_since=now - 200, forwarded_ports=[8072, 1822]))

    key = str(w.ids["ir-x"])
    r = w.route()
    st.put("detour", {"routes": {key: {**r, "on_since": now - 5000, "ports": {p: {**v, "at": now - 5000} for p, v in r["ports"].items()}}}})
    detour.run()
    assert sorted(w.route()["ports"]) == ["1822", "8072"]                                                # up for 200 seconds: the hold of the carry is ten minutes

    with session() as db:
        db.query(Tunnel).filter_by(name="t1-again").one().state_since = now - 700

    detour.run()
    assert w.calls[-1] == ("203.0.113.5", "detour_off", {"PORTS": "1822,8072", "PARK": "1"}) and w.route()["ports"] == {}
