"""1.69.398 - the watchdog on an Iran server: the server itself sees that nothing passes through a tunnel and carries its users on to the far standby, in about ten seconds and without the panel.

The owner, 2026-12-24: "every config that is cut must get its standby at once". The script runs here against a fake curl (which ports answer is read from a file) and a fake iptables (a file of rules); the
panel's part runs against fakes of the actions. Nothing touches a server."""
import os
import subprocess
import time

from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server
from nikatel.services import detour, farstandby, replace, standby, telegram, watch
from nikatel.services import settings as st
from nikatel.ssh import ACTIONS

CURL = """#!/bin/sh
url=""; fmt=""
while [ $# -gt 0 ]; do case "$1" in http://*|https://*) url=$1 ;; -w) shift; fmt=$1 ;; -m|-o) shift ;; esac; shift; done
scheme=${url%%://*}; hp=${url#*://}; hp=${hp%%/*}
if grep -qx "$hp $scheme" "$NKT/up" 2>/dev/null; then ok=1; else ok=0; fi
case "$fmt" in *http_code*) if [ $ok = 1 ]; then printf 404; else printf 000; fi ;; *time_appconnect*) if [ $ok = 1 ]; then printf 0.123456; else printf 0.000000; fi ;; esac
[ $ok = 1 ]
"""
IPTABLES = """#!/bin/sh
R="$NKT/rules"; touch "$R"; t=filter
[ "$1" = -w ] && shift
if [ "$1" = -t ]; then t=$2; shift 2; fi
op=$1; shift
case "$op" in
  -S) grep "^$t -A $1 " "$R" | sed "s/^$t //"; exit 0 ;;
  -N) exit 0 ;;
  -C) grep -qxF -- "$t -A $*" "$R" ;;
  -I) ch=$1; shift 2; echo "$t -A $ch $*" >> "$R" ;;
  -A) echo "$t -A $*" >> "$R" ;;
  -D) grep -vxF -- "$t -A $*" "$R" > "$R.t"; mv "$R.t" "$R" ;;
esac
"""
MAP = "8072:203.0.113.9:58072,11425:203.0.113.9:61425"


class Box:
    """A sandbox for the script: `up` lists what answers ("host:port http|https"), `rules` is the firewall."""

    def __init__(self, tmp, conf=f"t1 0 {MAP}\n"):
        self.tmp, self.run_dir = tmp, tmp / "run"
        (tmp / "bin").mkdir()

        for name, body in (("curl", CURL), ("iptables", IPTABLES), ("logger", "#!/bin/sh\nexit 0\n")):
            f = tmp / "bin" / name
            f.write_text(body)
            f.chmod(0o755)

        (tmp / "fwd").write_text("1\n")
        (tmp / "conf").write_text(conf)
        (tmp / "watch.sh").write_text(watch.SCRIPT)
        self.answers("127.0.0.1:8072 http", "127.0.0.1:11425 https", "203.0.113.9:58072 http", "203.0.113.9:61425 https")

    def answers(self, *lines):
        (self.tmp / "up").write_text("".join(x + "\n" for x in lines))

    def go(self, rounds=1, *args, **env):
        e = {**os.environ, "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}", "NKT": str(self.tmp), "NKW_CONF": str(self.tmp / "conf"), "NKW_RUN": str(self.run_dir), "NKW_FWD": str(self.tmp / "fwd"),
             "NKW_EVERY": "0", "NKW_TMO": "1", "NKW_ROUNDS": str(rounds), **env}
        r = subprocess.run(["sh", str(self.tmp / "watch.sh"), *args], env=e, capture_output=True, text=True, timeout=60, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        return self.state()

    def state(self):
        f = self.run_dir / "state"
        return watch.parse_state((f.read_text() if f.exists() else "") + ((self.run_dir / "events").read_text() if (self.run_dir / "events").exists() else ""))

    def rules(self):
        f = self.tmp / "rules"
        return f.read_text() if f.exists() else ""


# ------------------------------------------------------------------ the script on the server
def test_a_tunnel_that_answers_is_left_alone_and_three_failures_carry_its_users_on(tmp_path):
    box = Box(tmp_path)
    s = box.go(2)
    assert s["tunnels"]["t1"] == {"state": "ok", "fails": 0, "held": 0, "port": 8072, "via": ""} and box.rules() == "" and s["events"] == []
    box.answers("203.0.113.9:58072 http", "203.0.113.9:61425 https")                    # nothing passes through the tunnel any more; its far standby answers
    s = box.go(2)
    assert s["tunnels"]["t1"]["state"] == "fail" and s["tunnels"]["t1"]["fails"] == 2 and box.rules() == ""          # two failures: not yet
    s = box.go(1)
    assert s["tunnels"]["t1"]["fails"] == 3 and s["tunnels"]["t1"]["held"] > 0 and [e["kind"] for e in s["events"]] == ["took"] and s["events"][0]["a"] == "3"
    rules = box.rules()
    assert "nat -A NKDET_PRE -p tcp --dport 8072 -m comment --comment nikatel-detour -j DNAT --to-destination 203.0.113.9:58072" in rules          # the detour's own rules, both ports of the tunnel
    assert "nat -A NKDET_PRE -p tcp --dport 11425 -m comment --comment nikatel-detour -j DNAT --to-destination 203.0.113.9:61425" in rules
    assert "nat -A PREROUTING -m comment --comment nikatel-detour -j NKDET_PRE" in rules and "nat -A NKDET_POST -p tcp -d 203.0.113.9 --dport 58072" in rules and "filter -A FORWARD" in rules
    n = len(rules.splitlines())
    s = box.go(3)
    assert len(box.rules().splitlines()) == n and len(s["events"]) == 1                 # it stands: nothing is put twice


def test_the_users_go_back_when_the_tunnel_has_answered_long_enough_and_only_its_own_rules_go(tmp_path):
    box = Box(tmp_path)
    box.go(1)
    box.answers("203.0.113.9:58072 http", "203.0.113.9:61425 https")
    box.go(3)
    assert "--dport 8072" in box.rules()
    with (tmp_path / "rules").open("a") as f:                                           # the panel pointed another port of the server elsewhere meanwhile: not the watchdog's
        f.write("nat -A NKDET_PRE -p tcp --dport 9999 -m comment --comment nikatel-detour -j DNAT --to-destination 203.0.113.77:9999\n")
    box.answers("127.0.0.1:8072 http", "127.0.0.1:11425 https", "203.0.113.9:58072 http", "203.0.113.9:61425 https")
    s = box.go(2)
    assert s["tunnels"]["t1"]["state"] == "ok" and s["tunnels"]["t1"]["held"] > 0 and "--dport 8072" in box.rules()          # it answers again, but not for eleven minutes yet
    s = box.go(1, NKW_HOLD="0")
    assert s["tunnels"]["t1"]["held"] == 0 and [e["kind"] for e in s["events"]] == ["took", "gave"]
    assert "--dport 8072" not in box.rules() and "--dport 11425" not in box.rules() and "--dport 9999" in box.rules()
    assert "nat -A PREROUTING -m comment --comment nikatel-detour -j NKDET_PRE" in box.rules()          # (the jump stays: the connections that are open keep running)


def test_nothing_is_put_when_the_far_standby_does_not_answer_either_or_the_panel_says_hands_off(tmp_path):
    box = Box(tmp_path)
    box.go(1)
    box.answers()                                                                       # the foreign server is off: neither the tunnel nor its far standby answers
    s = box.go(4)
    assert s["tunnels"]["t1"]["fails"] == 4 and s["tunnels"]["t1"]["held"] == 0 and box.rules() == "" and [e["kind"] for e in s["events"]] == ["nopath"]          # said once, not at every round
    (tmp_path / "conf").write_text(f"t1 1 {MAP}\n")
    box.answers("203.0.113.9:58072 http", "203.0.113.9:61425 https")
    s = box.go(4)
    assert s["tunnels"]["t1"]["state"] == "handsoff" and box.rules() == ""              # put on a standby by hand, by a swap or by a replacement: the panel's


def test_a_port_that_speaks_neither_http_nor_tls_is_not_the_one_that_is_asked_and_release_gives_everything_back(tmp_path):
    box = Box(tmp_path, conf="# a comment\nt1 0 1825:203.0.113.9:51825,11425:203.0.113.9:61425\n")
    box.answers("127.0.0.1:11425 https", "203.0.113.9:61425 https")                     # 1825 is Shadowsocks: nothing to ask it
    assert box.go(1)["tunnels"]["t1"] == {"state": "ok", "fails": 0, "held": 0, "port": 11425, "via": ""}
    box.answers("203.0.113.9:61425 https")
    assert box.go(3)["tunnels"]["t1"]["held"] > 0 and "--dport 1825 " in box.rules() and "--dport 11425 " in box.rules()          # every port of the tunnel goes over, also the one that could not be asked
    box.go(1, "release")
    assert "--dport 1825 " not in box.rules() and "--dport 11425 " not in box.rules() and box.state()["events"][-1]["kind"] == "released"
    blind = Box(tmp_path / "b") if (tmp_path / "b").mkdir() is None else None
    blind.answers()
    assert blind.go(2)["tunnels"]["t1"]["state"] == "blind" and blind.rules() == ""     # a tunnel no port of which can be asked is not judged


# ------------------------------------------------------------------ pure
def test_the_list_and_the_state():
    text = watch.conf_text([{"name": "t2", "hold": True, "map": [(8075, "203.0.113.9", 58075)]}, {"name": "t1", "hold": False, "map": [(8072, "203.0.113.9", 58072), (11425, "203.0.113.9", 61425)], "warm": [(8072, 28072), (11425, 31425)]},
                            {"name": "t3", "hold": False, "map": []}])
    assert text.splitlines()[1:] == [f"t1 0 {MAP} 8072:28072,11425:31425", "t2 1 8075:203.0.113.9:58075 -"] and text.startswith("#") and text.endswith("\n")
    got = watch.parse_state("W t1 fail 3 1700000000 8072 far\nW t2 ok 0 0 8075 -\nT 1700000005\nA active\nE 1700000000 t1 took 3 9 203.0.113.9\nE x broken\nnoise\n")
    assert got["active"] == "active" and got["at"] == 1700000005 and got["tunnels"]["t1"] == {"state": "fail", "fails": 3, "held": 1700000000, "port": 8072, "via": "far"}
    assert got["events"] == [{"ts": 1700000000, "tunnel": "t1", "kind": "took", "a": "3", "b": "9", "c": "203.0.113.9"}] and watch.parse_state("") == {"active": "", "at": 0, "tunnels": {}, "events": [], "rounds": {}, "cuts": []}
    assert "nikatel-watch release" in ACTIONS["watch_remove"][0] and "/run/nikatel-watch/state" in ACTIONS["watch_state"][0]


# ------------------------------------------------------------------ the panel's part
class World:
    def __init__(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "read_only", False)
        monkeypatch.setattr(watch.jobs, "stopping", lambda: False)
        self.calls, self.took, self.out = [], [], f"W t1 ok 0 0 8072\nT {int(time.time())}\nA active\n"
        watch._LAST.clear()

        with session() as db:
            a1 = Server(name="abc01", host="203.0.113.5", role="iran", online=True, enabled=True)
            fo = Server(name="fo1", host="198.51.100.1", role="foreign", online=True, enabled=True)
            db.add_all([a1, fo])
            db.flush()
            self.sid, self.fid = a1.id, fo.id

        p = {"name": "t1", "iran_id": self.sid, "iran_name": "abc01", "ports": [8072, 11425], "label": "t1 (abc01 ⇄ fo1)"}
        f = {"name": "t1-fs", "state": "up", "stale": "", "map": {"8072": 58072, "11425": 61425}, "iran_host": "203.0.113.9", "iran_name": "xyz01", "iran_id": 99}
        self.views = {"t1": {"p": p, "f": f}, "t9": {"p": {**p, "name": "t9", "iran_id": 12345}, "f": f}, "t8": {"p": {**p, "name": "t8"}, "f": {**f, "state": "down"}}}
        monkeypatch.setattr(farstandby, "_views", lambda: (self.views, []))
        monkeypatch.setattr(farstandby, "takeover", lambda name, p, f, why, conf: self.took.append((name, why)) or True)
        monkeypatch.setattr(standby, "_view", lambda name: {"s": None})
        monkeypatch.setattr(replace, "holds", lambda name: False)
        monkeypatch.setattr(watch, "run_action", self.act)

    def act(self, node, name, params=None, timeout=90):
        self.calls.append((name, (params or {}).get("PATH") or (params or {}).get("UNIT") or ""))
        return self.out if name == "watch_state" else "OK"


def test_the_watchdog_is_off_until_the_owner_chooses_a_server_and_is_installed_once(monkeypatch):
    w = World(monkeypatch)
    watch.run()
    assert w.calls == []                                                                # off: nothing is asked of any server
    watch.configure(on=True, servers=[w.sid])
    watch.run()
    assert w.calls == [("put_file", watch.CONF_PATH), ("put_file", watch.SCRIPT_PATH), ("put_file", watch.UNIT_PATH), ("unit_enable_restart", "nikatel-watch.service"), ("watch_state", "")]
    watch.run()
    assert w.calls[5:] == [("watch_state", "")]                                         # nothing changed: only the read
    w.views["t1"]["f"]["map"] = {"8072": 58072}
    watch.run()
    assert w.calls[6:] == [("put_file", watch.CONF_PATH), ("watch_state", "")]         # the list changed: the list alone is written, the watchdog reads it at its next round
    s = watch.state()
    row = next(r for r in s["rows"] if r["id"] == w.sid)
    assert s["on"] is True and row["chosen"] and row["installed"] and row["running"] and row["tunnels"]["t1"]["state"] == "ok"
    watch.configure(servers=[])
    watch.run()
    assert w.calls[-1] == ("watch_remove", "") and st.get("watch")["hash"] == {}        # it left the list: the watchdog goes, the ports it held first


def test_a_takeover_the_watchdog_made_is_adopted_by_the_panel_once(monkeypatch):
    w = World(monkeypatch)
    watch.configure(on=True, servers=[w.sid])
    now = int(time.time())
    w.out = f"W t1 fail 3 {now} 8072\nT {now}\nA active\nE {now - 2} t1 took 3 9 203.0.113.9\n"
    watch.run()
    assert len(w.took) == 1 and w.took[0][0] == "t1" and "the watchdog on abc01 saw nothing pass through it 3 times in 9 s" in w.took[0][1]
    watch.run()
    watch.run()
    assert len(w.took) == 1 and st.get("watch")["seen"][str(w.sid)] == now - 2          # told once


def test_the_switch(monkeypatch, client):
    w = World(monkeypatch)
    j = client.get("/api/watch").json()
    assert j["ok"] is True and j["on"] is False and j["servers"] == [] and any(r["name"] == "abc01" for r in j["rows"])
    assert client.put("/api/watch", json={"servers": [w.fid]}).status_code == 400       # a foreign server
    j = client.put("/api/watch", json={"on": True, "servers": [w.sid]}).json()
    assert j["on"] is True and j["servers"] == [w.sid]


# ------------------------------------------------------------------ the second way (1.69.399): the standby of another type on the same server
WARM = "8072:28072,11425:31425"


def test_when_the_far_standby_does_not_answer_the_standby_of_another_type_on_the_same_server_takes_the_users(tmp_path):
    """1.69.399 - the owner: what if the Iran servers lose their line abroad and the panel reaches none of them? A cut of one protocol leaves another one open: the warm standby is another TYPE."""
    box = Box(tmp_path, conf=f"t1 0 {MAP} {WARM}\n")
    box.go(1)
    box.answers("127.0.0.1:28072 http", "127.0.0.1:31425 https")                        # the tunnel and its far standby are both dead; the warm standby of this server answers
    s = box.go(3)
    assert s["tunnels"]["t1"]["held"] > 0 and s["tunnels"]["t1"]["via"] == "warm" and [e["kind"] for e in s["events"]] == ["tookwarm"] and s["events"][0]["c"] == "28072"
    rules = box.rules()
    assert "nat -A NKDET_PRE -p tcp --dport 8072 -m comment --comment nikatel-detour -j REDIRECT --to-ports 28072" in rules
    assert "nat -A NKDET_PRE -p tcp --dport 11425 -m comment --comment nikatel-detour -j REDIRECT --to-ports 31425" in rules and "DNAT" not in rules
    assert "filter -A INPUT -p tcp --dport 28072 -m comment --comment nikatel-watch -j ACCEPT" in rules and "nat -A PREROUTING -m comment --comment nikatel-detour -j NKDET_PRE" in rules
    box.answers("127.0.0.1:28072 http", "127.0.0.1:31425 https", "203.0.113.9:58072 http", "203.0.113.9:61425 https")          # the far standby answers again: it is preferred (another Iran server)
    s = box.go(1)
    assert s["tunnels"]["t1"]["via"] == "warm" and s["tunnels"]["t1"]["fails"] == 4      # asked again only every fifth round
    s = box.go(1)
    assert s["tunnels"]["t1"]["via"] == "far" and [e["kind"] for e in s["events"]] == ["tookwarm", "switched"] and s["events"][1]["c"] == "far"
    rules = box.rules()
    assert "--to-destination 203.0.113.9:58072" in rules and "REDIRECT" not in rules and "nikatel-watch" not in rules          # its own redirect and its accept are gone
    box.answers("127.0.0.1:28072 http", "127.0.0.1:31425 https")                        # ... and when the far standby dies while it carries, the warm one takes them back
    s = box.go(5)
    assert s["tunnels"]["t1"]["via"] == "warm" and s["events"][-1]["kind"] == "switched" and s["events"][-1]["c"] == "warm" and "DNAT" not in box.rules().replace("ctstate DNAT", "")
    box.answers("127.0.0.1:8072 http", "127.0.0.1:11425 https")
    s = box.go(1, NKW_HOLD="0")
    assert s["tunnels"]["t1"]["held"] == 0 and s["tunnels"]["t1"]["via"] == "" and s["events"][-1]["kind"] == "gave" and "--dport 8072 " not in box.rules() and "nikatel-watch" not in box.rules()


def test_nothing_is_put_when_neither_way_answers_and_a_tunnel_without_a_warm_standby_is_as_before(tmp_path):
    box = Box(tmp_path, conf=f"t1 0 {MAP} {WARM}\n")
    box.go(1)
    box.answers()
    s = box.go(4)
    assert s["tunnels"]["t1"]["held"] == 0 and box.rules() == "" and [e["kind"] for e in s["events"]] == ["nopath"]
    old = Box(tmp_path / "o") if (tmp_path / "o").mkdir() is None else None              # a list written before the second way: three fields a line
    old.go(1)
    old.answers("127.0.0.1:28072 http")
    assert old.go(4)["tunnels"]["t1"]["held"] == 0 and old.rules() == ""


def test_the_panel_writes_the_ports_of_the_warm_standby_and_says_what_the_watchdog_did(monkeypatch):
    w = World(monkeypatch)
    told = []
    monkeypatch.setattr(standby, "_view", lambda name: {"p": {"ports": [8072, 11425]}, "s": {"state": "up", "stale": "", "ports": [28072, 31425], "use": None}})
    monkeypatch.setattr(telegram, "send_text", lambda text, require_enabled=True: told.append(text) or (True, ""))
    rows = watch._rows(w.sid, w.views)
    assert rows[0]["warm"] == [(8072, 28072), (11425, 31425)] and watch.conf_text(rows).splitlines()[1] == f"t1 0 {MAP} {WARM}"
    monkeypatch.setattr(standby, "_view", lambda name: {"p": {"ports": [8072, 11425]}, "s": {"state": "down", "stale": "", "ports": [28072, 31425], "use": None}})
    assert watch._rows(w.sid, w.views)[0]["warm"] == [] and watch.conf_text(watch._rows(w.sid, w.views)).splitlines()[1].endswith(" -")          # a warm standby that is not up is no second way
    s = {"id": w.sid, "name": "abc01"}
    watch._told(s, {"ts": 1, "tunnel": "t1", "kind": "tookwarm", "a": "3", "b": "9", "c": "28072"}, w.views)
    assert len(told) == 1 and "its far standby does not answer either" in told[0] and "standby of another type on the same server (port 28072)" in told[0] and w.took == []
    watch._told(s, {"ts": 2, "tunnel": "t1", "kind": "switched", "a": "5", "b": "0", "c": "far"}, w.views)
    watch._told(s, {"ts": 3, "tunnel": "t1", "kind": "nopath", "a": "3", "b": "0", "c": "203.0.113.9"}, w.views)
    assert len(told) == 1                                                               # those two are events only

    with session() as db:
        texts = [e.text for e in db.query(Event).order_by(Event.id) if e.text.startswith("Watchdog on abc01")]

    assert len(texts) == 3 and "far standby on the other Iran server" in texts[1] and "neither its far standby nor its standby of another type answers" in texts[2]


# ------------------------------------------------------------------ what the first real takeover showed (1.69.400)
def test_a_watchdog_whose_rules_were_taken_off_takes_the_users_again_when_the_tunnel_is_still_cut(tmp_path):
    """1.69.400 - 2026-12-24 04:11 Tehran, the first real takeover: the watchdog carried the users on after 13 s, the panel adopted the route and gave the ports back 22 s later (it had never seen the tunnel down) -
    and the watchdog still believed it held them. It looks at its own rules now."""
    box = Box(tmp_path)
    box.go(1)
    box.answers("203.0.113.9:58072 http", "203.0.113.9:61425 https")
    assert box.go(3)["tunnels"]["t1"]["held"] > 0 and "--dport 8072 " in box.rules()
    (tmp_path / "rules").write_text("".join(x + "\n" for x in box.rules().splitlines() if "--dport 8072 " not in x and "--dport 11425 " not in x))          # the panel gave the ports back
    s = box.go(1)
    assert s["tunnels"]["t1"]["held"] > 0 and "--dport 8072 " in box.rules() and [e["kind"] for e in s["events"]] == ["took", "took"]          # still cut: carried on again in the same round
    (tmp_path / "rules").write_text("")
    box.answers("127.0.0.1:8072 http", "127.0.0.1:11425 https", "203.0.113.9:58072 http", "203.0.113.9:61425 https")
    s = box.go(1)
    assert s["tunnels"]["t1"] == {"state": "ok", "fails": 0, "held": 0, "port": 8072, "via": ""} and len(s["events"]) == 2          # the tunnel answers and the rules are gone: it holds nothing, and says so


def test_a_port_the_watchdog_took_stays_for_its_hold_although_the_panel_never_saw_the_tunnel_down():
    """1.69.400 - the detour gave a far standby's port back as soon as the server's own tunnel had been "up" for the hold; a tunnel the panel never saw down has been "up" for hours."""
    now = 100_000
    port = {"host": "203.0.113.9", "port": 58075, "to_id": 7, "tunnel": "t1-fs", "far": True, "hold": 600, "at": now - 30}
    own, there = {8075: ("up", now - 9000)}, {(7, 58075)}
    assert detour.decide({"8075": port}, True, own, there, now) == []                                                   # put half a minute ago: it stays
    assert detour.decide({"8075": {**port, "at": now - 700}}, True, own, there, now) == [(8075, "its own tunnel carries again")]
    assert detour.decide({"8075": {**port, "far": False}}, True, own, there, now) == [(8075, "its own tunnel carries again")]          # a port of the failover's own detour: as before
    assert detour.decide({"8075": {k: v for k, v in port.items() if k != "at"}}, True, own, there, now) == [(8075, "its own tunnel carries again")]          # a route written before this version


# ------------------------------------------------------------------ the meter (1.69.404)
ALL = ("127.0.0.1:8072 http", "127.0.0.1:11425 https", "203.0.113.9:58072 http", "203.0.113.9:61425 https")
FAR = ("203.0.113.9:58072 http", "203.0.113.9:61425 https")


def _cuts(box):
    f = box.run_dir / "runs"
    return watch.parse_state(f.read_text())["cuts"] if f.exists() else []


def test_the_watchdog_counts_its_looks_and_writes_a_cut_down_once_with_what_its_users_felt(tmp_path):
    """1.69.404 - the owner wants 99.99 %: the panel's history holds one test per two minutes; the watchdog looks every three seconds and now keeps count."""
    box = Box(tmp_path)
    s = box.go(4)
    assert s["rounds"] == {"t1": 4} and _cuts(box) == []
    box.answers()                                                                       # nothing passes, and the far standby does not answer either: nobody carries the users
    s = box.go(2)
    assert s["rounds"] == {"t1": 6} and _cuts(box) == [] and (box.run_dir / "t1.fe").read_text() == ""          # the cut is not over: nothing written yet
    (box.run_dir / "t1.first").write_text(str(int(time.time()) - 40))                   # (it began forty seconds ago)
    box.answers(*ALL)
    box.go(3)
    cuts = _cuts(box)
    assert len(cuts) == 1 and cuts[0]["tunnel"] == "t1" and cuts[0]["looks"] == 2 and 40 <= cuts[0]["secs"] <= 45 and cuts[0]["felt"] == cuts[0]["secs"] and cuts[0]["via"] == ""          # all of it was felt
    box.answers(*FAR)                                                                   # cut again; this time the far standby answers: the third failed look takes the users over
    s = box.go(3)
    assert s["tunnels"]["t1"]["held"] > 0 and (box.run_dir / "t1.fe").read_text() != ""
    now = int(time.time())
    (box.run_dir / "t1.first").write_text(str(now - 100))                               # (a cut of a hundred seconds, taken over after ten)
    (box.run_dir / "t1.fe").write_text(str(now - 90))
    box.answers(*ALL)
    s = box.go(2)
    cuts = _cuts(box)
    assert len(cuts) == 2 and cuts[1]["looks"] == 3 and 100 <= cuts[1]["secs"] <= 105 and cuts[1]["felt"] == 10 and cuts[1]["via"] == "far" and s["rounds"] == {"t1": 14}


def test_a_port_the_panel_carries_on_already_is_not_felt_from_the_first_failed_look(tmp_path):
    box = Box(tmp_path)
    box.go(1)
    (tmp_path / "rules").write_text("nat -A NKDET_PRE -p tcp --dport 8072 -m comment --comment nikatel-detour -j DNAT --to-destination 203.0.113.50:18072\n")          # the twin, the far standby put by the panel ...
    box.answers()
    box.go(2)
    assert (box.run_dir / "t1.fe").read_text() == (box.run_dir / "t1.first").read_text() != ""
    box.answers(*ALL)
    box.go(1)
    assert [(c["looks"], c["felt"]) for c in _cuts(box)] == [(2, 0)]


def test_the_panel_adds_the_looks_to_the_hour_keeps_every_cut_once_and_shows_the_shares(monkeypatch, client):
    w = World(monkeypatch)
    watch._ROUNDS.clear()
    watch.configure(on=True, servers=[w.sid])
    now = int(time.time())
    hour = now - now % 3600
    w.out = f"W t1 ok 0 0 8072\nM t1 1000\nT {now}\nA active\n"
    watch.run()                                                                         # the first read after a start of the panel only sets the mark
    assert watch.meter(24)["rows"] == []
    w.out = f"W t1 ok 0 0 8072\nM t1 1600\nT {now}\nA active\nR {now - 500} t1 {now - 470} 9 12 far\nR {now - 300} t1 {now - 296} 1 4 -\nR {now - 200} t1 {now - 190} 3 2 -\nR broken\n"
    watch.run()
    watch.run()                                                                         # the same lines are read every 30 s: nothing twice
    w.out = f"W t1 ok 0 0 8072\nM t1 50\nT {now}\nA active\n"                         # the server was rebooted: it counts from one again
    watch.run()

    with session() as db:
        db.execute(watch._UP_HOUR, [{"t": "t1", "h": hour - 3600, "n": 1200}])          # the hour before, watched in full

    m = watch.meter(24)
    r = m["rows"][0]
    assert r["tunnel"] == "t1" and r["server"] == "abc01" and r["looks"] == 600 + 50 + 1200 and r["cuts"] == 3 and r["blips"] == 1 and r["down_s"] == 44 and r["felt_s"] == 18 and r["longest_s"] == 30
    assert 1.0 <= r["watched_h"] <= 2.0 and 98.0 < r["carried"] < r["served"] < 100.0 and m["served"] == r["served"] and m["cuts"] == 3 and m["tunnels"] == 1
    assert m["longest"][0] == {"tunnel": "t1", "ts": now - 500, "server": "abc01", "secs": 30, "looks": 9, "felt": 12, "via": "far"} and m["longest"][1]["via"] == "panel" and m["longest"][2]["via"] == ""          # felt less than it lasted and the watchdog did not carry: the panel did
    assert watch.meter(1)["rows"][0]["cuts"] == 3 and watch.meter(10_000)["hours"] == watch.KEEP_DAYS * 24
    got = client.get("/api/watch/meter?hours=24").json()
    assert got["ok"] is True and got["rows"][0]["tunnel"] == "t1" and got["open"] == []
    w.out = f"W t1 fail 4 0 8072\nM t1 60\nT {now}\nA active\n"
    watch.run()
    assert watch.meter(24)["open"] == [{"tunnel": "t1", "server": "abc01", "fails": 4, "carried_by": ""}]
    assert "tail -n 120 /run/nikatel-watch/runs" in ACTIONS["watch_state"][0]


# ------------------------------------------------------------------ every Iran server, by itself (1.69.405)
def test_a_new_iran_server_gets_its_watchdog_by_itself_and_a_list_by_hand_ends_that(monkeypatch, client):
    """1.69.405 - the owner, 2026-12-24: "when a new server is added the watchdog must be installed automatically"."""
    w = World(monkeypatch)
    watch.run()
    assert w.calls == []                                                                # the switch is off: nothing, whatever `auto` says
    st.put("watch", {"on": True, "servers": [w.sid]})                                   # a panel from before this version: a list, no `auto` - it holds all its Iran servers
    watch.run()
    assert ("unit_enable_restart", "nikatel-watch.service") in w.calls and list(st.get("watch")["hash"]) == [str(w.sid)]          # the foreign server never
    n = len(w.calls)

    with session() as db:                                                               # the owner adds an Iran server; nobody names it to the watchdog
        new = Server(name="abc02", host="203.0.113.6", role="iran", online=True, enabled=True)
        off = Server(name="abc03", host="203.0.113.8", role="iran", online=True, enabled=False)
        db.add_all([new, off])
        db.flush()
        nid, oid = new.id, off.id

    watch.run()
    assert [c for c in w.calls[n:] if c[0] == "unit_enable_restart"] == [("unit_enable_restart", "nikatel-watch.service")]
    assert sorted(st.get("watch")["hash"]) == sorted([str(w.sid), str(nid)]) and str(oid) not in st.get("watch")["hash"]          # a disabled server is not the panel's to touch

    with session() as db:
        assert any(e.text.startswith("Watchdog installed on abc02") for e in db.query(Event))

    j = client.get("/api/watch").json()
    assert j["auto"] is True and {r["name"]: r["chosen"] for r in j["rows"]} == {"abc01": True, "abc02": True}

    with session() as db:                                                               # the row is gone (deleted, or replaced under a new row): nothing to clean there, nothing remembered
        db.delete(db.get(Server, nid))

    watch.run()
    assert list(st.get("watch")["hash"]) == [str(w.sid)] and ("watch_remove", "") not in w.calls
    j = client.put("/api/watch", json={"servers": []}).json()                           # a list by hand ends `auto` ...
    assert j["auto"] is False and j["servers"] == [] and all(not r["chosen"] for r in j["rows"])
    watch.run()
    assert w.calls[-1] == ("watch_remove", "") and st.get("watch")["hash"] == {}
    j = client.put("/api/watch", json={"auto": True}).json()                            # ... and one word brings every server back
    assert j["auto"] is True and all(r["chosen"] for r in j["rows"])
    watch.run()
    assert list(st.get("watch")["hash"]) == [str(w.sid)]
