"""The outbounds of the national doors (services/natout.py) and the two scripts that run on a door."""
import base64
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from nikatel import ssh
from nikatel.services import gateway, natout

VLESS = "vless://11111111-2222-3333-4444-555555555555@192.0.2.9:443?security=tls&type=tcp&sni=a.example.com&flow=xtls-rprx-vision&encryption=none#x"


def out(tag, host, port, via=""):
    o = {"tag": tag, "protocol": "vless", "settings": {"address": host, "port": port, "id": "SECRET", "encryption": "k"}, "streamSettings": {"network": "tcp"}}

    if via:
        o["streamSettings"]["sockopt"] = {"dialerProxy": via}

    return o


@pytest.fixture
def door(tmp_path):
    """A door in a folder: a made Xray and systemctl, and a metrics page that says which outbounds live."""
    alive = {"e-1", "e-2", "e-3", "d-0"}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            tags = [o["tag"] for o in json.loads((tmp_path / "config.json").read_text())["outbounds"]]
            obs = {t: {"alive": True, "delay": 50, "last_try_time": 1} if t in alive else {"delay": 99999999, "last_try_time": 1} for t in tags if t[:2] in ("e-", "d-")}
            body = json.dumps({"observatory": obs, "stats": {"outbound": {t: {"downlink": 900, "uplink": 100} for t in tags}}}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    at = f"127.0.0.1:{srv.server_port}"
    cfg = {"inbounds": [], "metrics": {"tag": "m", "listen": at}, "outbounds": [out("e-1", "192.0.2.1", 2053), out("d-0", "192.0.2.50", 53), out("e-2", "198.51.100.1", 8097, "x-2"), out("x-2", "192.0.2.2", 443)],
           "observatory": {"subjectSelector": ["e-", "d-"], "probeURL": "http://198.51.100.1:8092/"}, "routing": {"balancers": [{"tag": "a", "selector": ["e-"], "strategy": {"type": "leastPing"}, "fallbackTag": "d-0"}]}}
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    bin_ = tmp_path / "bin"
    bin_.mkdir()

    for p, text in ((tmp_path / "xray", '#!/bin/sh\ncase "$*" in *-test*) grep -q BADOUT "$4" && { echo "bad outbound"; exit 1; }; exit 0;; esac\nexec sleep 30\n'), (bin_ / "systemctl", f'#!/bin/sh\necho "$*" >> {tmp_path}/restarts\n')):
        p.write_text(text)
        p.chmod(0o755)

    def run(script, **what):
        s = (ssh._script_text("natout_look", {}) if script == "look" else ssh.render_action("natout_do", {"B64": base64.b64encode(json.dumps(what).encode()).decode()}))
        s = s.replace("/opt/nikatel-melidoor/", f"{tmp_path}/").replace("127.0.0.1:28590", at).replace("end = time.time() + 40", "end = time.time() + 5").replace("time.sleep(1.5)", "time.sleep(.1)").replace("python3 -", sys.executable + " -")
        r = subprocess.run(["bash", "-s"], check=False, input=s, capture_output=True, text=True, timeout=40, env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"})
        assert "NATOUT " in r.stdout, r.stdout + r.stderr
        assert "SECRET" not in r.stdout
        return json.loads(r.stdout.split("NATOUT ", 1)[1])

    yield type("Door", (), {"run": staticmethod(run), "alive": alive, "cfg": staticmethod(lambda: json.loads((tmp_path / "config.json").read_text())), "restarts": staticmethod(lambda: (tmp_path / "restarts").read_text().count("restart") if (tmp_path / "restarts").exists() else 0)})
    srv.shutdown()


def test_a_look_says_every_outbound_by_its_real_address_alive_and_the_bytes(door):
    door.alive.discard("e-2")
    r = door.run("look")
    assert r["mode"] == "switch" and r["back"] == [1, 1] and set(r["outs"]) == {"192.0.2.1:2053", "192.0.2.2:443"}          # (the one that carries our own line inside is named by the server it goes to)
    assert r["outs"]["192.0.2.1:2053"] == {"on": True, "ok": True, "ms": 50, "down": 900, "up": 100}
    assert r["outs"]["192.0.2.2:443"]["ok"] is False


def test_an_added_outbound_carries_our_line_inside_and_the_rest_of_the_door_stays(door):
    before = door.cfg()
    assert door.run("do", do="add", out=natout.flat(gateway.outbound_from_uri(VLESS, "x"))) == {"ok": True}
    c = door.cfg()
    tags = {o["tag"]: o for o in c["outbounds"]}
    assert tags["e-3"]["settings"]["address"] == "198.51.100.1" and tags["e-3"]["streamSettings"]["sockopt"]["dialerProxy"] == "x-3"
    assert tags["x-3"]["settings"]["address"] == "192.0.2.9" and tags["x-3"]["settings"]["flow"] == "xtls-rprx-vision"
    assert [o for o in c["outbounds"] if o["tag"] not in ("e-3", "x-3")] == before["outbounds"] and c["routing"] == before["routing"] and c["inbounds"] == before["inbounds"]
    door.run("do", do="add", out=natout.flat(gateway.outbound_from_uri(VLESS, "x")))          # (the same one again takes its own place)
    assert sum(o["tag"].startswith("e-") for o in door.cfg()["outbounds"]) == 3


def test_off_keeps_it_on_the_door_on_brings_it_back_and_drop_takes_both_parts(door):
    k = "192.0.2.2:443"
    door.run("do", do="off", key=k)
    assert door.run("look")["outs"][k]["on"] is False and {"z-2", "x-2"} <= {o["tag"] for o in door.cfg()["outbounds"]}
    door.run("do", do="on", key=k)
    assert door.run("look")["outs"][k]["on"] is True
    door.run("do", do="drop", key=k)
    assert {o["tag"] for o in door.cfg()["outbounds"]} == {"e-1", "d-0"}


def test_the_mode_changes_only_the_strategy_and_the_same_mode_restarts_nothing(door):
    door.run("do", do="share")
    assert door.run("look")["mode"] == "share" and door.cfg()["routing"]["balancers"][0]["fallbackTag"] == "d-0"
    n = door.restarts()
    assert door.run("do", do="share")["same"] and door.restarts() == n


def test_a_config_xray_refuses_is_never_put_and_one_that_kills_the_door_goes_back(door):
    before = door.cfg()
    bad = out("x", "192.0.2.77", 443)
    bad["settings"]["id"] = "BADOUT"
    assert "bad outbound" in door.run("do", do="add", out=bad)["err"] and door.cfg() == before and door.restarts() == 0
    door.alive.clear()
    door.alive.add("e-2")          # only e-2 lives: when it is taken away nothing answers any more
    assert "put back" in door.run("do", do="off", key="192.0.2.2:443")["err"] and door.cfg() == before


def test_a_new_outbound_stays_when_nothing_answered_before_it_either(door):
    door.alive.clear()
    assert door.run("do", do="add", out=natout.flat(gateway.outbound_from_uri(VLESS, "x"))) == {"ok": True}
    assert "x-3" in {o["tag"] for o in door.cfg()["outbounds"]}


def test_a_change_ends_the_old_process_at_once_instead_of_waiting_for_its_connections(door, tmp_path):
    door.run("do", do="share")
    said = (tmp_path / "restarts").read_text().splitlines()
    assert said == ["kill -s KILL nikatel-melidoor", "restart nikatel-melidoor"]


def test_rates_and_counting_survive_a_restart_of_the_door():
    a = {"t": 100.0, "outs": {"k:1": {"down": 1000, "up": 0}}}
    b = {"t": 110.0, "outs": {"k:1": {"down": 11000, "up": 0}}}
    c = {"t": 120.0, "outs": {"k:1": {"down": 500, "up": 0}}}
    assert natout.rates(a, b) == {"k:1": 8000.0} and natout.rates(b, c) == {"k:1": 400.0} and natout.rates(None, a) == {} and natout.rates(a, {**b, "t": 5000.0}) == {}
    use = {}
    [natout.count(use, 1, x, "d1") for x in (a, b, c)]
    natout.count(use, 2, a, "d2")
    assert use["k:1"]["total"] == 12500 and use["k:1"]["today"] == 1000 and use["k:1"]["day"] == "d2"


def test_one_door_that_does_not_answer_makes_nothing_cut():
    lk = {"data": {"outs": {"k:1": {"on": True, "ok": False, "ms": 0}}}, "err": "", "bps": {}}
    good = {"data": {"outs": {"k:1": {"on": True, "ok": True, "ms": 90}}}, "err": "", "bps": {"k:1": 5.0}}
    assert natout.merge({1: lk, 2: good})["k:1"]["ok"] is True and natout.merge({1: lk})["k:1"]["ok"] is False
    assert natout.merge({1: {**lk, "err": "no way in"}})["k:1"]["ok"] is None


def test_the_header_of_a_subscription_and_the_short_form_of_every_kind():
    assert natout.volume("upload=1; download=2; total=10; expire=0") == {"used": 3, "total": 10, "expire": 0} and natout.volume("") is None
    f = natout.flat(gateway.outbound_from_uri("trojan://pw@192.0.2.3:443?sni=b.example.com", "x"))
    assert f["settings"] == {"address": "192.0.2.3", "port": 443, "password": "pw"} and natout.key_of(f) == "192.0.2.3:443"
    vm = "vmess://" + base64.b64encode(json.dumps({"add": "192.0.2.4", "port": "80", "id": "i", "net": "tcp"}).encode()).decode()
    assert natout.flat(gateway.outbound_from_uri(vm, "x"))["settings"] == {"address": "192.0.2.4", "port": 80, "id": "i", "security": "auto"}


def test_the_way_in_has_a_connection_of_its_own(monkeypatch, tmp_path):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, b'NATOUT {"t":1,"outs":{}}\n')

    monkeypatch.setattr(ssh.subprocess, "run", run)
    ssh.run_way(ssh.Node("192.0.2.1"), "127.0.0.1:1080", "natout_look")
    text = " ".join(seen["cmd"])
    assert "nc -X 5 -x 127.0.0.1:1080 %h %p" in text and "/w-%C" in text

    with pytest.raises(ValueError):
        ssh.run_way(ssh.Node("192.0.2.1"), "192.0.2.1:1080; id", "natout_look")


@pytest.fixture
def two(monkeypatch):
    """Two doors, the settings in memory; `sent` = what was asked of them."""
    doc = {"servers": [1, 2], "way": "", "mode": "switch", "names": {}, "use": {}}
    said, sent = [], []
    monkeypatch.setattr(natout.st, "get", lambda k: json.loads(json.dumps(doc)))
    monkeypatch.setattr(natout.st, "put", lambda k, v: doc.update(json.loads(json.dumps(v))))
    monkeypatch.setattr(natout, "_doors", lambda: [{"id": i, "name": f"ir{i}", "online": False, "node": None} for i in (1, 2)])
    monkeypatch.setattr(natout, "_say", lambda level, text: said.append((level, text)))
    monkeypatch.setattr(natout, "_later", lambda fn, *a: fn(*a))
    monkeypatch.setattr(natout, "_USE", None)
    monkeypatch.setattr(natout, "_LOOK", {})
    monkeypatch.setattr(natout, "_BUSY", {})
    box = {"ok": {"192.0.2.1:1": True, "192.0.2.2:2": True}, "try": {1: True, 2: False}}

    def call(d, name, params=None, action=False, timeout=30):
        if name == "natout_look":
            return {"t": time.time(), "ready": True, "mode": "switch", "back": [1, 1], "outs": {k: {"on": True, "ok": v, "ms": 9, "down": 0, "up": 0} for k, v in box["ok"].items()}}

        what = json.loads(base64.b64decode(params["B64"]))
        sent.append((d["id"], what["do"]))
        return {"ok": box["try"][d["id"]]} if what["do"] == "try" else {"ok": True}

    monkeypatch.setattr(natout, "_call", call)
    return type("Two", (), {"doc": doc, "said": said, "sent": sent, "box": box})


def test_a_cut_is_told_once_after_two_looks_and_the_return_once(two):
    natout.run()
    two.box["ok"]["192.0.2.1:1"] = False
    [natout.run() for _ in range(4)]
    assert [x[0] for x in two.said] == ["warn"] and "Outbound 1" in two.said[0][1]
    two.box["ok"]["192.0.2.1:1"] = True
    [natout.run() for _ in range(3)]
    assert [x[0] for x in two.said] == ["warn", "ok"]


def test_add_tries_first_and_changes_nothing_when_no_door_gets_through(two):
    natout.add(VLESS, "second")
    assert two.sent == [(1, "try"), (2, "try"), (1, "add"), (2, "add")] and two.doc["names"]["192.0.2.9:443"]["name"] == "second"
    two.sent.clear()
    two.box["try"][1] = False
    natout.add(VLESS)
    assert [w for _, w in two.sent] == ["try", "try"] and natout.state(False)["busy"]["error"].startswith("Not added")


def test_the_only_connected_outbound_cannot_be_switched_off_or_removed(two):
    two.box["ok"]["192.0.2.2:2"] = False
    natout.look()

    for f in (lambda: natout.switch("192.0.2.1:1", False), lambda: natout.drop("192.0.2.1:1")):
        with pytest.raises(ValueError, match="only connected"):
            f()

    natout.drop("192.0.2.2:2")
    assert two.sent == [(1, "drop"), (2, "drop")]


def test_the_subscription_link_never_comes_back(two):
    natout.run()
    natout.edit("192.0.2.1:1", sub="https://sub.example.com/TOKEN", gb=5)
    s = json.dumps(natout.state(False))
    assert "TOKEN" not in s and '"has_sub": true' in s

    with pytest.raises(ValueError):
        natout.edit("192.0.2.1:1", sub="file:///etc/passwd")


def test_a_change_that_one_door_put_back_is_not_tried_on_the_other(two, monkeypatch):
    asked = []
    monkeypatch.setattr(natout, "_act", lambda d, **w: asked.append(d["id"]) or {"err": "nothing answered after the change, so the door was put back as it was"})
    assert "ir1" in natout._each(natout._doors(), do="share") and asked == [1]
    asked.clear()
    monkeypatch.setattr(natout, "_act", lambda d, **w: asked.append(d["id"]) or {"err": "timeout after 110s"})
    natout._each(natout._doors(), do="share")
    assert asked == [1, 2]


def test_a_key_no_door_has_is_refused_and_no_door_is_asked(two):
    natout.look()

    for f in (lambda: natout.switch("192.0.2.9:9", False), lambda: natout.drop("192.0.2.9:9"), lambda: natout.edit("192.0.2.9:9", name="x")):
        with pytest.raises(ValueError, match="no such outbound"):
            f()

    assert two.sent == [] and two.doc["names"] == {}


def test_add_works_when_the_doors_were_already_read_and_says_nothing_was_added_when_no_door_took_it(two, monkeypatch):
    natout.look()
    natout.add(VLESS, "second")
    assert two.doc["names"]["192.0.2.9:443"]["name"] == "second" and not natout.state(False)["busy"]["error"]
    two.doc["names"].clear()
    two.said.clear()
    monkeypatch.setattr(natout, "_each", lambda doors, **w: "ir1: timeout · ir2: timeout")
    natout.add(VLESS, "second")
    assert not two.doc["names"] and not two.said and "ir1" in natout.state(False)["busy"]["error"]
