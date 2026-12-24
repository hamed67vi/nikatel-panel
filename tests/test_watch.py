"""1.69.398 - the watchdog on an Iran server: the server itself sees that nothing passes through a tunnel and carries its users on to the far standby, in about ten seconds and without the panel.

The owner, 2026-12-24: "every config that is cut must get its standby at once". The script runs here against a fake curl (which ports answer is read from a file) and a fake iptables (a file of rules); the
panel's part runs against fakes of the actions. Nothing touches a server."""
import os
import subprocess
import time

from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Server
from nikatel.services import farstandby, replace, standby, watch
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
    assert s["tunnels"]["t1"] == {"state": "ok", "fails": 0, "held": 0, "port": 8072} and box.rules() == "" and s["events"] == []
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
    assert s["tunnels"]["t1"]["fails"] == 4 and s["tunnels"]["t1"]["held"] == 0 and box.rules() == "" and [e["kind"] for e in s["events"]] == ["fardead"]          # said once, not at every round
    (tmp_path / "conf").write_text(f"t1 1 {MAP}\n")
    box.answers("203.0.113.9:58072 http", "203.0.113.9:61425 https")
    s = box.go(4)
    assert s["tunnels"]["t1"]["state"] == "handsoff" and box.rules() == ""              # put on a standby by hand, by a swap or by a replacement: the panel's


def test_a_port_that_speaks_neither_http_nor_tls_is_not_the_one_that_is_asked_and_release_gives_everything_back(tmp_path):
    box = Box(tmp_path, conf="# a comment\nt1 0 1825:203.0.113.9:51825,11425:203.0.113.9:61425\n")
    box.answers("127.0.0.1:11425 https", "203.0.113.9:61425 https")                     # 1825 is Shadowsocks: nothing to ask it
    assert box.go(1)["tunnels"]["t1"] == {"state": "ok", "fails": 0, "held": 0, "port": 11425}
    box.answers("203.0.113.9:61425 https")
    assert box.go(3)["tunnels"]["t1"]["held"] > 0 and "--dport 1825 " in box.rules() and "--dport 11425 " in box.rules()          # every port of the tunnel goes over, also the one that could not be asked
    box.go(1, "release")
    assert "--dport 1825 " not in box.rules() and "--dport 11425 " not in box.rules() and box.state()["events"][-1]["kind"] == "released"
    blind = Box(tmp_path / "b") if (tmp_path / "b").mkdir() is None else None
    blind.answers()
    assert blind.go(2)["tunnels"]["t1"]["state"] == "blind" and blind.rules() == ""     # a tunnel no port of which can be asked is not judged


# ------------------------------------------------------------------ pure
def test_the_list_and_the_state():
    text = watch.conf_text([{"name": "t2", "hold": True, "map": [(8075, "203.0.113.9", 58075)]}, {"name": "t1", "hold": False, "map": [(8072, "203.0.113.9", 58072), (11425, "203.0.113.9", 61425)]},
                            {"name": "t3", "hold": False, "map": []}])
    assert text.splitlines()[1:] == [f"t1 0 {MAP}", "t2 1 8075:203.0.113.9:58075"] and text.startswith("#") and text.endswith("\n")
    got = watch.parse_state("W t1 fail 3 1700000000 8072\nW t2 ok 0 0 8075\nT 1700000005\nA active\nE 1700000000 t1 took 3 9 203.0.113.9\nE x broken\nnoise\n")
    assert got["active"] == "active" and got["at"] == 1700000005 and got["tunnels"]["t1"] == {"state": "fail", "fails": 3, "held": 1700000000, "port": 8072}
    assert got["events"] == [{"ts": 1700000000, "tunnel": "t1", "kind": "took", "a": "3", "b": "9", "c": "203.0.113.9"}] and watch.parse_state("") == {"active": "", "at": 0, "tunnels": {}, "events": []}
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
