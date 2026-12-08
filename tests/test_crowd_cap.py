"""1.69.352 - a few Iran servers carry everybody: the speed cap and the light tunnel type.

The owner, 2026-12-08, the night after seven of the ten Iran servers lost their line abroad: "suppose all the servers went off and only two are left - I want you to have a very light tunnel ready so that they
do not run out of resources when the users pile on them; limit the speeds if it takes that". An Iran server whose CPU stays full holds every connection of a user to a number of megabits, step by step, and lets go
when it is calm (services/speedcap.py); a tunnel that is built on one of the few servers that still carry is built at once as the lightest type the Doctor has tested on that pair (failover._crowd_kind).
Nothing here touches a server: the actions, the look and Telegram are fakes."""
import os
import subprocess
import time

import pytest

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, ServerSample, Tunnel
from nikatel.services import autopilot, failover, knowledge, speedcap
from nikatel.services import settings as st

C = speedcap.conf({})


# ------------------------------------------------------------------ pure: the decision
def test_two_full_samples_go_one_step_down_and_five_calm_ones_one_step_back():
    assert C == {"on": False, "high": 85, "low": 60, "levels": [12, 8, 5, 3, 2]} and st.DEFAULTS["speedcap"]["on"] is False          # (OFF until the owner says otherwise)
    s, seen = {}, []

    for cpu in (90, 70, 90, 86, 99, 95, 97, 96):          # one busy sample is not a crowd; a sample between the two lines starts the count again
        s, what = speedcap.step(s, cpu, C)
        seen.append((s["level"], what))

    assert seen == [(0, ""), (0, ""), (0, ""), (1, "tighter"), (1, ""), (2, "tighter"), (2, ""), (3, "tighter")]

    for _ in range(20):
        s, what = speedcap.step(s, 99, C)

    assert s["level"] == 5 and speedcap.rate_of(5, C) == 2 and what == ""          # the last step: it never goes under two megabits
    seen = []

    for cpu in (50, 50, 50, 50, 70, 50, 50, 50, 50, 60):          # ten calm minutes in a row, not four
        s, what = speedcap.step(s, cpu, C)
        seen.append(s["level"])

    assert seen == [5, 5, 5, 5, 5, 5, 5, 5, 5, 4] and what == "looser"

    for _ in range(40):
        s, _what = speedcap.step(s, 10, C)

    assert s["level"] == 0 and speedcap.rate_of(0, C) == 0
    assert speedcap.step({"level": 9}, 70, C)[0]["level"] == 5          # (a step the settings no longer have)


def test_the_settings_fall_back_to_the_standard_when_they_make_no_sense():
    assert speedcap.conf({"on": False, "high": 90, "low": 50, "levels": [20, 10]}) == {"on": False, "high": 90, "low": 50, "levels": [20, 10]}

    for bad in ({"high": 50, "low": 60}, {"high": 100}, {"low": 10}, {"levels": [5, 8]}, {"levels": [0]}, {"levels": "x"}, {"high": "x"}, {"levels": list(range(20, 0, -1))}):
        c = speedcap.conf(bad)
        assert (c["high"], c["low"]) == (85, 60) or c["levels"] == [12, 8, 5, 3, 2], bad
        assert c["low"] < c["high"] and c["levels"] == sorted(c["levels"], reverse=True)


def test_a_server_that_moves_nothing_is_not_full_because_of_its_users():
    assert speedcap.felt(100, 1.2) == 0.0 and speedcap.felt(100, 49.9) == 0.0          # 2026-12-03: 100 % CPU for a quarter of an hour with one megabit on the line
    assert speedcap.felt(93.5, 50) == 93.5 and speedcap.felt(93.5, 280) == 93.5 and speedcap.felt(93.5, None) == 93.5


def test_the_rate_and_the_ports_of_the_rule():
    assert speedcap.rate_kb(12) == 1464 and speedcap.rate_kb(2) == 244          # (units of 1024 bytes a second)
    assert speedcap.port_groups([8072, 1822, 1822, 40000, 11422]) == ("1822,8072,11422", [40000])          # a port up where the kernel takes the server's own source ports is left out
    text, left = speedcap.port_groups(range(1000, 1040))
    assert [len(g.split(",")) for g in text.split(";")] == [15, 15, 10] and left == []
    assert speedcap.port_groups([]) == ("", [])
    text, left = speedcap.port_groups(range(1, 700))
    assert len(text.split(";")) == speedcap.GROUPS_MAX and len(left) == 699 - 15 * speedcap.GROUPS_MAX


# ------------------------------------------------------------------ the action
def test_the_action_takes_only_numbers_and_writes_one_rule_per_group():
    good = {"RATE": "1464", "BURST": "2928", "PORTS": "1822,8072;11422"}
    text = ssh.render_action("speedcap_on", good)
    assert "--hashlimit-mode dstip,dstport" in text and "-j DROP" in text and "iptables-restore --noflush" in text and "mangle" in text and "POSTROUTING" in text
    assert "rate='1464'" in text and "groups='1822,8072;11422'" in text and "@" not in text.replace("$@", "")

    for key, bad in (("RATE", "0"), ("RATE", "12; reboot"), ("RATE", ""), ("BURST", "x"), ("PORTS", "1822,"), ("PORTS", "22 -j ACCEPT"), ("PORTS", ""), ("PORTS", ",".join(["1"] * 16))):
        with pytest.raises(ValueError):
            ssh.render_action("speedcap_on", {**good, key: bad})

    assert "NKCAP" in ssh.render_action("speedcap_off", {}) and "speedcap_look" in ssh.SCRIPTS


def test_the_script_puts_the_chain_in_one_transaction_and_takes_it_off_again(tmp_path):
    """The rendered scripts, run by bash against stand-ins for iptables and iptables-restore that only write down what they are asked."""
    box = tmp_path / "bin"
    box.mkdir()
    (box / "iptables-restore").write_text('#!/bin/sh\n[ "$1" = "--help" ] && { echo "usage --wait"; exit 0; }\necho "RESTORE $*" >> "$BOX/log"\ncat > "$BOX/in"\ngrep "^-A" "$BOX/in" > "$BOX/chain"\n')
    (box / "iptables").write_text('''#!/bin/sh
echo "IPT $*" >> "$BOX/log"
case "$*" in
  *"-S NKCAP"*) cat "$BOX/chain" 2>/dev/null;;
  *"-S POSTROUTING"*) [ -f "$BOX/jump" ] && echo "-A POSTROUTING -m comment --comment nikatel-speedcap -j NKCAP";;
  *"-C POSTROUTING"*) [ -f "$BOX/jump" ]; exit $?;;
  *"-A POSTROUTING"*) touch "$BOX/jump";;
  *"-D POSTROUTING"*) rm -f "$BOX/jump";;
  *"-nvxL NKCAP"*) echo "Chain NKCAP"; echo "pkts bytes target"; echo "40 60000 DROP tcp"; echo "2 3000 DROP tcp";;
  *"-X NKCAP"*) rm -f "$BOX/chain";;
  *"-t mangle -S") [ -f "$BOX/chain" ] && cat "$BOX/chain"; [ -f "$BOX/jump" ] && echo "-A POSTROUTING -j NKCAP";;
esac
exit 0
''')

    for f in box.iterdir():
        f.chmod(0o755)

    env = {**os.environ, "PATH": f"{box}:{os.environ['PATH']}", "BOX": str(box)}

    def run(text):
        return subprocess.run(["bash", "-c", text], env=env, capture_output=True, text=True, timeout=20, check=False).stdout

    out = run(ssh.render_action("speedcap_on", {"RATE": "1464", "BURST": "2928", "PORTS": "1822,8072;11422"}))
    assert speedcap._RE_ON.search(out).groups() == ("1464", "2"), out
    sent = (box / "in").read_text()
    assert sent.startswith("*mangle\n:NKCAP - [0:0]\n-F NKCAP\n") and sent.rstrip().endswith("COMMIT") and sent.count("-A NKCAP") == 2
    assert "-A NKCAP -p tcp -m multiport --sports 1822,8072 -m hashlimit --hashlimit-above 1464kb/s --hashlimit-burst 2928kb --hashlimit-mode dstip,dstport --hashlimit-name nkcap1464" in sent
    assert "--sports 11422 " in sent and (box / "jump").exists()
    assert speedcap._RE_LOOK.search(run(ssh.SCRIPTS["speedcap_look"][0])).groups() == ("2", "1464", "1", "42")
    run(ssh.render_action("speedcap_on", {"RATE": "976", "BURST": "1952", "PORTS": "1822"}))
    assert (box / "log").read_text().count("-A POSTROUTING") == 1 and (box / "in").read_text().count("-A NKCAP") == 1          # a new rate: the chain is replaced, the jump is not put twice
    out = run(ssh.render_action("speedcap_off", {}))
    assert speedcap._RE_OFF.search(out).groups() == ("0", "42") and not (box / "jump").exists() and not (box / "chain").exists()


# ------------------------------------------------------------------ the job
class World:
    """ir-a carries t1 and t2 (ports 1822, 8072, 11422 and one up at 40000), ir-b carries t3, ir-c nothing. `cpu(name, value)` writes the next sample of a server."""

    def __init__(self, monkeypatch, on=True):
        monkeypatch.setattr(get_settings(), "read_only", False)
        monkeypatch.setattr(speedcap.jobs, "stopping", lambda: False)          # (an earlier test that shut the app down leaves the flag set)
        speedcap._MEM.clear()

        if on:
            st.put("speedcap", {"on": True})          # (the owner said the word)

        self.calls, self.told, self.rules, self.fail, self.n = [], [], {}, "", 0
        self.base = int(time.time()) - 500

        with session() as db:
            irs = [Server(name=f"ir-{c}", host=f"203.0.113.{i}", role="iran", online=True) for i, c in enumerate("abc", 5)]
            fo = Server(name="fo1", host="198.51.100.1", role="foreign", online=True)
            db.add_all(irs + [fo])
            db.flush()
            db.add_all([Tunnel(name="t1", type="backhaul", transport="tcpmux", iran_server_id=irs[0].id, foreign_server_id=fo.id, state="up", forwarded_ports=[8072, 1822]),
                        Tunnel(name="t2", type="backhaul", transport="tcpmux", iran_server_id=irs[0].id, foreign_server_id=fo.id, state="up", forwarded_ports=[11422, 40000]),
                        Tunnel(name="t3", type="backhaul", transport="tcpmux", iran_server_id=irs[1].id, foreign_server_id=fo.id, state="up", forwarded_ports=[2052])])
            db.flush()
            self.ids = {s.name: s.id for s in irs}
            self.host = {s.name: s.host for s in irs}

        monkeypatch.setattr(speedcap, "run_action", self.act)
        monkeypatch.setattr(speedcap, "run_script", self.look)
        monkeypatch.setattr(speedcap.telegram, "send_text", lambda text, require_enabled=True: self.told.append(text) or (True, ""))

    def act(self, node, name, params=None, timeout=90):
        self.calls.append((node.host, name, dict(params or {})))

        if self.fail:
            return f"SPEEDCAP_FAIL {self.fail}"

        if name == "speedcap_on":
            self.rules[node.host] = (int(params["RATE"]), len(params["PORTS"].split(";")))
            return f"SPEEDCAP_ON {params['RATE']} {len(params['PORTS'].split(';'))}"

        self.rules.pop(node.host, None)
        return "SPEEDCAP_OFF 0 321"

    def look(self, node, name, params=None, timeout=40):
        assert name == "speedcap_look"
        r = self.rules.get(node.host)
        return f"SPEEDCAP {r[1]} {r[0]} 1 7" if r else "SPEEDCAP 0 0 0 0"

    def cpu(self, name, *values, mbps=100.0):
        """Each value is one sample and one look of the job."""
        for v in values:
            self.n += 1

            with session() as db:
                db.add(ServerSample(server_id=self.ids[name], ts=self.base + self.n, cpu=float(v), ram=40.0, disk=30.0, load1=1.0, rx_mbps=mbps * 0.1, tx_mbps=mbps * 0.9, conn=5000))

            speedcap.run()

    def of(self, name):
        return (st.get("speedcap")["servers"] or {}).get(str(self.ids[name])) or {}

    def events(self):
        with session() as db:
            return [e.text for e in db.query(Event).order_by(Event.id) if e.text.startswith("Speed cap")]


def test_switched_off_nothing_is_limited_and_the_owner_is_told_once(monkeypatch):
    """The owner, 2026-12-08: "the limits only and only when I say - limit nothing for now"."""
    w = World(monkeypatch, on=False)
    assert speedcap.state()["on"] is False
    w.cpu("ir-a", 95, 96, 97, 99, 99, 99, 99, 99)
    assert w.calls == [] and st.get("speedcap")["servers"] == {}                                                # full for a quarter of an hour: nothing is put on it
    assert len(w.told) == 1 and "switched OFF, nothing is limited" in w.told[0] and "ir-a is full" in w.told[0] and "only on your word" in w.told[0]
    w.cpu("ir-a", 40, 40, 40, 40, 40, 40)
    w.cpu("ir-a", 95, 96)
    assert w.calls == [] and len(w.told) == 2                                                                   # calm, then full again: told again, still nothing put
    w.cpu("ir-a", 100, 100, 100, mbps=1.0)
    w.cpu("ir-b", 95)
    assert w.calls == [] and len(w.told) == 2
    speedcap.configure(on=True)                                                                                 # the word
    speedcap.run()
    assert len(w.calls) == 1 and w.calls[0][:2] == (w.host["ir-a"], "speedcap_on") and w.calls[0][2]["RATE"] == "1464"          # the server the watch holds as full: the first, mild step within a minute ...
    assert w.of("ir-a")["applied"] == 1 and w.of("ir-b") == {}                                                  # ... never a deeper one, and one hot sample is not "full"
    speedcap.configure(on=False)
    speedcap.run()
    assert w.calls[-1][1] == "speedcap_off" and st.get("speedcap")["servers"] == {} and w.rules == {}


def test_a_full_server_gets_the_cap_step_by_step_and_loses_it_when_it_is_calm(monkeypatch):
    w = World(monkeypatch)
    w.cpu("ir-a", 92)
    w.cpu("ir-b", 30)
    assert w.calls == [] and st.get("speedcap")["servers"] == {}                                                # one full sample: nothing yet, and nothing is written down
    w.cpu("ir-a", 95)
    assert w.calls == [(w.host["ir-a"], "speedcap_on", {"RATE": "1464", "BURST": "2928", "PORTS": "1822,8072,11422"})]          # twelve megabits a connection, on the users' ports of ITS tunnels only
    s = w.of("ir-a")
    assert s["applied"] == 1 and s["rate"] == 12 and s["left"] == [40000] and s["since"] > 0
    assert len(w.told) == 1 and "ir-a is full" in w.told[0] and "12 Mb/s" in w.told[0] and "Nobody is cut" in w.told[0] and w.events() == w.told
    speedcap.run()
    speedcap.run()
    assert len(w.calls) == 1                                                                                    # a look without a new sample changes nothing
    w.cpu("ir-a", 99, 99)
    assert w.calls[-1][2]["RATE"] == "976" and w.of("ir-a")["applied"] == 2 and "8 Mb/s" in w.told[-1] and "still full" in w.told[-1]
    w.cpu("ir-a", 70, 70, 70)
    assert len(w.calls) == 2                                                                                    # between the two lines: it stays as it is
    w.cpu("ir-a", 40, 40, 40, 40)
    assert len(w.calls) == 2
    w.cpu("ir-a", 40)
    assert w.calls[-1][2]["RATE"] == "1464" and w.of("ir-a")["applied"] == 1 and "calm for ten minutes" in w.told[-1]
    w.cpu("ir-a", 40, 40, 40, 40, 40)
    assert w.calls[-1][:2] == (w.host["ir-a"], "speedcap_off") and w.of("ir-a") == {} and w.rules == {}
    assert "the cap is off" in w.told[-1] and "321 packets" in w.told[-1] and len(w.told) == 4
    assert all(h == w.host["ir-a"] for h, _n, _p in w.calls)                                                    # the calm servers were never touched


def test_a_full_cpu_without_traffic_is_not_capped_and_ends_a_cap_that_stands(monkeypatch):
    w = World(monkeypatch)
    w.cpu("ir-a", 100, 100, 100, 100, 100, 100, mbps=1.0)
    assert w.calls == [] and w.told == [] and st.get("speedcap")["servers"] == {}          # its users are not what fills the CPU: a cap would only slow them down
    w.cpu("ir-a", 95, 95)
    assert len(w.calls) == 1 and w.of("ir-a")["applied"] == 1
    w.cpu("ir-a", 100, 100, 100, 100, 100, mbps=3.0)                                        # the users have left and the CPU is still full: the cap goes, as for a calm server
    assert w.calls[-1][1] == "speedcap_off" and w.of("ir-a") == {} and "100.0 % CPU" in w.told[-1]


def test_a_tunnel_that_comes_or_a_reboot_puts_the_rules_again(monkeypatch):
    w = World(monkeypatch)
    w.cpu("ir-a", 90, 90)
    assert len(w.calls) == 1

    with session() as db:
        fo = db.query(Server).filter_by(role="foreign").one()
        db.add(Tunnel(name="t9", type="backhaul", transport="tcpmux", iran_server_id=w.ids["ir-a"], foreign_server_id=fo.id, state="up", forwarded_ports=[2096]))

    speedcap.run()
    assert w.calls[-1][2] == {"RATE": "1464", "BURST": "2928", "PORTS": "1822,2096,8072,11422"} and len(w.told) == 1          # a tunnel moved onto it: its port is under the cap too, and nobody is told twice
    w.rules.clear()                                                                                                             # (a reboot)
    speedcap.run()
    assert len(w.calls) == 2                                                                                                    # not read every minute
    key = str(w.ids["ir-a"])
    st.put("speedcap", {"servers": {key: {**w.of("ir-a"), "checked": int(time.time()) - speedcap.RECHECK - 5}}})
    speedcap.run()
    assert len(w.calls) == 3 and w.calls[-1][1] == "speedcap_on" and w.rules and len(w.told) == 1


def test_rules_that_are_refused_are_told_once_and_asked_again_later(monkeypatch):
    w = World(monkeypatch)
    w.fail = "the kernel did not take the rules: No chain/target/match by that name"
    w.cpu("ir-a", 90, 90)
    s = w.of("ir-a")
    assert s["level"] == 1 and not s.get("applied") and "No chain/target/match" in s["fail"] and s["retry"] > time.time() and w.told == []
    w.cpu("ir-a", 90, 90)
    assert len(w.calls) == 1                                                                                    # left alone for five minutes
    w.fail = ""
    st.put("speedcap", {"servers": {str(w.ids["ir-a"]): {**w.of("ir-a"), "retry": 0}}})
    speedcap.run()
    assert w.of("ir-a")["applied"] == w.of("ir-a")["level"] >= 1 and w.of("ir-a")["fail"] == "" and len(w.told) == 1
    assert sum("could not be put" in e for e in w.events()) == 1
    j = speedcap.state()
    assert j["capped"][0]["server"] == "ir-a" and j["capped"][0]["step"] >= 1 and j["capped"][0]["left_out"] == [40000]


def test_a_server_that_does_not_answer_keeps_what_it_has_and_the_switch_takes_every_cap_off(monkeypatch):
    w = World(monkeypatch)
    w.cpu("ir-a", 90, 90)
    w.cpu("ir-b", 90, 90)
    assert sorted(w.rules) == sorted([w.host["ir-a"], w.host["ir-b"]]) and w.calls[-1][2]["PORTS"] == "2052"

    with session() as db:
        db.get(Server, w.ids["ir-b"]).online = False

    speedcap.configure(on=False)
    speedcap.run()
    assert w.host["ir-a"] not in w.rules and w.of("ir-a") == {} and w.of("ir-b")["applied"] == 1                # the one that is off is not asked ...

    with session() as db:
        db.get(Server, w.ids["ir-b"]).online = True

    speedcap.run()
    assert w.rules == {} and st.get("speedcap")["servers"] == {}                                                # ... until it answers
    n = len(w.calls)
    w.cpu("ir-a", 99, 99, 99)
    assert len(w.calls) == n                                                                                    # off is off

    with session() as db:
        db.add(ServerSample(server_id=w.ids["ir-c"], ts=int(time.time()) - speedcap.FRESH - 60, cpu=99.0, ram=1.0, disk=1.0, load1=1.0, rx_mbps=1.0, tx_mbps=1.0, conn=1))
        db.add(ServerSample(server_id=w.ids["ir-c"], ts=int(time.time()) - speedcap.FRESH - 30, cpu=99.0, ram=1.0, disk=1.0, load1=1.0, rx_mbps=1.0, tx_mbps=1.0, conn=1))

    speedcap.configure(on=True)
    speedcap.run()
    assert len(w.calls) == n + 1 and w.calls[-1][:2] == (w.host["ir-a"], "speedcap_on")                         # switched on again: ir-a IS full, its fresh samples count ...
    assert w.host["ir-c"] not in [h for h, _n, _p in w.calls]                                                   # ... samples of long ago say nothing about now


def test_the_api(client, monkeypatch):
    World(monkeypatch, on=False)
    j = client.get("/api/speedcap").json()
    assert j["ok"] is True and j["on"] is False and (j["high"], j["low"], j["levels"], j["capped"]) == (85, 60, [12, 8, 5, 3, 2], [])
    j = client.put("/api/speedcap", json={"high": 90, "levels": [10, 4]}).json()
    assert (j["on"], j["high"], j["low"], j["levels"]) == (False, 90, 60, [10, 4])
    assert client.put("/api/speedcap", json={"on": True}).json()["on"] is True and st.get("speedcap")["high"] == 90
    assert client.put("/api/speedcap", json={"on": False}).json()["on"] is False
    assert client.put("/api/speedcap", json={"levels": [4, 10]}).status_code == 400
    assert client.put("/api/speedcap", json={"low": 95}).status_code == 400
    assert client.put("/api/speedcap", json={"high": 120}).status_code in (400, 422)
    monkeypatch.setattr(get_settings(), "read_only", True)
    assert client.put("/api/speedcap", json={"on": True}).status_code == 403


# ------------------------------------------------------------------ the light type of a crowd
def test_what_a_type_costs_the_cpu_by_its_design():
    cls = failover.cpu_class
    assert [cls(k) for k in ("tcpmux", "tcp", "wsmux", "bp:tcpmux", "bp:ws", "ipip:tcpmux", "fou:tcpmux")] == [1] * 7
    assert [cls(k) for k in ("wssmux", "bp:wss", "bp:stealth", "chisel:tls", "chisel:fwd", "xr:xhttps", "ipsec:tcpmux", "wg:tcpmux")] == [2] * 8
    assert [cls(k) for k in ("bp:kcp", "bp:quic", "paqet", "bpd:pck", "bpd:udp", "bp:xdi")] == [3] * 6
    assert cls("") == 1 and cls(None) == 1


def test_a_crowd_is_a_few_servers_that_carry_with_two_or_more_gone():
    c = failover.is_crowd
    assert c(10, 3) and c(10, 4) and c(10, 2) and c(10, 1)          # the evening of 2026-12-07: three of ten
    assert not c(10, 5) and not c(10, 9) and not c(10, 10)
    assert c(4, 2) and c(3, 1) and not c(3, 2) and not c(2, 1) and not c(2, 2)          # one server off is an ordinary failover
    assert not c(10, 0) and not c(0, 0)          # nobody carries: there is nothing to build on


def test_the_lightest_type_that_was_tested_good_on_the_pair():
    rows = [{"kind": "bpd:pck", "steady": 100}, {"kind": "bp:wssmux", "steady": 100}, {"kind": "wsmux", "steady": None}, {"kind": "tcpmux", "steady": 100}, {"kind": "bp:tcpmux", "steady": 40}]
    pick = failover.light_pick
    assert pick(rows, "bpd:pck") == "wsmux"                                              # the lightest class; among equals the Doctor's own order (an untested steadiness is not held against a type)
    assert pick(rows, "bp:kcp", lambda k: k != "wsmux") == "tcpmux"                      # (a type that may not be built here)
    assert pick(rows[:2], "bpd:pck") == "bp:wssmux"                                      # nothing plain is known to work: one class lighter is still lighter
    assert pick(rows, "tcpmux") == "" and pick(rows, "bp:tcpmux") == ""                  # the tunnel is as light as it gets: it keeps its type
    assert pick(rows[:2], "bp:wss") == "" and pick([], "paqet") == "" and pick(None, "paqet") == ""
    assert pick([{"kind": "tcpmux", "steady": 40}], "paqet") == ""                       # a type that was unsteady in its tests is not what a crowd is put on


def _fleet(off: int, cut_names=()):
    """Five Iran servers, the last `off` of them off, and one foreign server; the names in `cut_names` are on but cut from abroad."""
    from nikatel.services import pulse

    with session() as db:
        irs = [Server(name=f"ir-{c}", host=f"203.0.113.{i}", role="iran", online=i - 5 < 5 - off) for i, c in enumerate("abcde", 5)]
        fo = Server(name="fo1", host="198.51.100.1", role="foreign", online=True)
        db.add_all(irs + [fo])
        db.flush()

        for s in irs:
            if s.name in cut_names:
                s.last_error = pulse.IRAN_ONLY + ": only Iran sees it"

        return {s.name: s.id for s in irs} | {"fo1": fo.id}


def test_the_crowd_is_counted_from_the_servers_that_are_on_and_have_their_line():
    ids = _fleet(off=1)
    assert failover.crowd_now() == (False, 4, 5)

    with session() as db:
        db.get(Server, ids["ir-a"]).last_error = __import__("nikatel.services.pulse", fromlist=["x"]).IRAN_ONLY + ": cut"
        db.get(Server, ids["ir-b"]).enabled = False

    assert failover.crowd_now() == (True, 2, 4)          # one off, one cut from abroad, one switched off by the owner (it is not counted at all): two carry


def test_in_a_crowd_the_light_type_is_built_at_once_and_only_then(monkeypatch):
    ids = _fleet(off=3)
    said = []
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: said.append(line))
    monkeypatch.setattr(failover, "PICK_BEST", True)          # (the other tests switch the choice of a type off)
    monkeypatch.setattr(failover, "FAST_KIND", True)
    rows = [{"kind": "bpd:pck", "steady": 100}, {"kind": "bp:wssmux", "steady": 100}, {"kind": "tcpmux", "steady": 100}]
    monkeypatch.setattr(knowledge, "ranked", lambda pair, now, include_poor=False: rows)
    monkeypatch.setattr(knowledge, "blocked", lambda pair, now: [])
    snap = {"name": "t1", "type": "backpack", "transport": "pck", "record": {}, "foreign_id": ids["fo1"], "foreign_name": "fo1"}
    old = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])
    target = {"id": ids["ir-a"], "name": "ir-a"}
    want = failover.light_pick(rows, old, lambda k: True)
    assert failover.crowd_now() == (True, 2, 5)
    kind = failover._crowd_kind(7, snap, target)
    assert old == "bp:pck" and want == "tcpmux" and kind == "tcpmux" and "tcpmux is built at once, not bp:pck" in said[-1] and "only 2 of the 5 Iran servers" in said[-1] and "no test first" in said[-1]
    monkeypatch.setattr(knowledge, "blocked", lambda pair, now: ["tcpmux", "bp:wssmux"])          # what failed on this pair lately is not what a crowd is put on
    assert failover._crowd_kind(7, snap, target) == ""
    monkeypatch.setattr(knowledge, "blocked", lambda pair, now: [])
    assert failover._crowd_kind(7, snap, {**target, "reverse_only": True}) == ""                 # a target only the foreign server reaches: the older rule decides
    monkeypatch.setattr(failover, "CROWD_KIND", False)
    assert failover._crowd_kind(7, snap, target) == ""
    monkeypatch.setattr(failover, "CROWD_KIND", True)
    monkeypatch.setattr(failover, "PICK_BEST", False)
    assert failover._crowd_kind(7, snap, target) == ""
    monkeypatch.setattr(failover, "PICK_BEST", True)
    monkeypatch.setattr(knowledge, "ranked", lambda pair, now, include_poor=False: 1 / 0)         # a look at what is known that breaks must not stop a move
    assert failover._crowd_kind(7, snap, target) == ""

    with session() as db:
        for s in db.query(Server).filter_by(role="iran"):
            s.online = True

    monkeypatch.setattr(knowledge, "ranked", lambda pair, now, include_poor=False: rows)
    assert failover.crowd_now() == (False, 5, 5) and failover._crowd_kind(7, snap, target) == ""  # everybody carries: no crowd, the type is chosen as before


def test_the_temporary_tunnel_of_a_crowd_is_the_light_type_and_a_build_that_fails_falls_back_to_the_tests(monkeypatch):
    from test_temp_tunnel import World as TempWorld

    failover._TEMPING.clear()
    failover._HOLD.items = None
    w = TempWorld(monkeypatch)
    built, order = [], []
    real = w.build

    def build(snap, iran_id, foreign_id, kind, opts=None):
        built.append((snap["name"], kind))
        return real(snap, iran_id, foreign_id, kind, opts)

    monkeypatch.setattr(autopilot, "_build_kind", build)
    monkeypatch.setattr(failover, "_crowd_kind", lambda aid, snap, target: order.append("crowd") or "wsmux")
    monkeypatch.setattr(failover, "_fast_kind", lambda aid, snap, target: order.append("fast") or "")
    p = w.plan()
    assert failover._work(7, p) is True
    assert len(built) == 3 and {k for _n, k in built} == {"wsmux"} and "fast" not in order          # the crowd's type comes first; the tunnel's own type is not even asked for
    failover._TEMPING.clear()
    failover._HOLD.items = None
