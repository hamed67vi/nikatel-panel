"""Onward ports - a chained tunnel (1.69.337; the owner, 2026-12-06: "combine several tunnels if it takes that - and mind that we carry no extra overhead"): a middle foreign server carries local ports on to a far
foreign server inside the kernel, and an ordinary tunnel Iran server ⇄ middle server forwards the users' ports to them."""
import subprocess

import pytest
from sqlalchemy import select

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import onward, reserveports
from nikatel.services import settings as st


def test_the_ports_of_a_route_and_of_its_tunnel():
    assert onward.parse_ports("1840:1820, 11444:8680,8443") == [(1840, 1820), (11444, 8680), (8443, 8443)]

    for bad in ("", "abc", "1840:x", "0:5", "70000", "1840:1820,1840:8680", ",".join(str(1000 + i) for i in range(onward.MAX_PORTS + 1))):
        with pytest.raises(ValueError):
            onward.parse_ports(bad)

    lo = onward.BAND[0]
    listen = onward.allot([1820, 8680], {}, set())
    assert listen == {1820: lo, 8680: lo + 1}
    assert onward.allot([1820, 8680, 443], {1820: lo, 8680: lo + 1}, {lo + 2}) == {1820: lo, 8680: lo + 1, 443: lo + 3}      # what a route has it keeps; another route's port is not taken
    assert onward.allot([1820], {8680: lo}, set()) == {1820: lo + 1}                                                        # (a port the route holds is never given twice)

    with pytest.raises(ValueError):
        onward.allot([1], {}, set(range(onward.BAND[0], onward.BAND[1] + 1)))

    assert onward.tunnel_ports([(1840, 1820), (11444, 8680)], listen) == f"1840:{lo},11444:{lo + 1}"
    assert onward.key_of(5, 9) == "5:9"


def test_what_a_look_says_and_who_rides():
    out = "ONWARD 36000 active=1 target=198.51.100.9:1820 reach=1 conns=14\nnoise\nONWARD 36001 active=0 target=- reach=0 conns=0\n"
    assert onward.parse_look(out) == {36000: {"active": True, "target": "198.51.100.9:1820", "reach": True, "conns": 14}, 36001: {"active": False, "target": "", "reach": False, "conns": 0}}
    assert onward.parse_look("") == {}
    assert onward.targets_of([1840, 11444], {"port_mapping": "1840:36000,11444:36001"}) == {36000, 36001}
    assert onward.targets_of([21840, 443], {"port_mapping": "21840:36000,443"}) == {36000, 443} and onward.targets_of([8443, "x"], {}) == {8443} and onward.targets_of(None, None) == set()
    routes = {"5:9": {"via": 5, "to": 9, "ports": [[36000, 1820], [36001, 8680]]}, "5:8": {"via": 5, "to": 8, "ports": [[36002, 443]]}}
    tunnels = [{"id": 1, "foreign_id": 5, "targets": {36000, 36001}}, {"id": 2, "foreign_id": 5, "targets": {8680}}, {"id": 3, "foreign_id": 6, "targets": {36000}}, {"id": 4, "foreign_id": 5, "targets": {36001, 36002}}]
    assert onward.riders(routes, tunnels, {9: "far", 8: "other"}) == {1: "far", 4: "far, other"}          # the middle server's own tunnel and a tunnel of another server ride nothing
    assert onward.riders({}, tunnels, {}) == {}


def test_the_reviewed_scripts_are_what_they_say():
    on = ssh.render_action("onward_on", {"PORT": "36000", "HOST": "198.51.100.9", "TPORT": "1820"})
    assert "ListenStream=127.0.0.1:$p" in on and "systemd-socket-proxyd" in on and "--connections-max=10000 $h:$t" in on and "p='36000'; h='198.51.100.9'; t='1820'" in on
    assert "0.0.0.0" not in on                                                         # the onward port is never open to the world
    off = ssh.render_action("onward_off", {"PORT": "36000"})
    assert "nikatel-onward-$p" in off and "ONWARD_OFF $p" in off

    for name, bad in (("onward_on", {"PORT": "36000", "HOST": "example.test", "TPORT": "1820"}), ("onward_on", {"PORT": "36000; reboot", "HOST": "198.51.100.9", "TPORT": "1820"}),
                      ("onward_on", {"PORT": "80", "HOST": "198.51.100.9", "TPORT": "1820"}), ("onward_off", {"PORT": "x"})):
        with pytest.raises(ValueError):
            ssh.render_action(name, bad)

    look, rules = ssh.SCRIPTS["onward_look"]
    assert set(rules) == {"PORTS"} and "ONWARD $p active=$a" in look and "systemctl" in look and "rm " not in look and "restart" not in look          # a look changes nothing

    for text in (on, off, look.replace("@PORTS@", "36000 36001")):
        assert subprocess.run(["bash", "-n"], input=text, text=True, capture_output=True, check=False).returncode == 0


def _world():
    with session() as db:
        rows = [Server(name="ir1", host="203.0.113.11", role="iran", online=True), Server(name="mid", host="198.51.100.5", role="foreign", online=True),
                Server(name="far", host="198.51.100.9", role="foreign", online=True), Server(name="other", host="198.51.100.8", role="foreign", online=True)]
        db.add_all(rows)
        db.flush()
        return {r.name: r.id for r in rows}


def _fake(monkeypatch, reach=True, look=None, refuse=()):
    """The middle server: remembers what was put, answers the look from that (or from `look`)."""
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(onward.jobs, "stopping", lambda: False)
    units, calls = {}, []

    def action(node, name, params=None, timeout=0):
        calls.append((name, dict(params or {}), node.host))

        if name == "onward_on":
            port = int(params["PORT"])

            if port in refuse:
                return "ONWARD_FAIL the socket did not start: address already in use"

            tg = f"{params['HOST']}:{params['TPORT']}"
            changed = units.get(port) != tg
            units[port] = tg
            return f"ONWARD_ON {port} {tg} changed={int(changed)} reach={int(reach if isinstance(reach, bool) else reach())}"

        if name == "onward_off":
            units.pop(int(params["PORT"]), None)
            return f"ONWARD_OFF {params['PORT']}"

        raise AssertionError(name)

    def script(node, name, params=None, timeout=0):
        calls.append((name, dict(params or {}), node.host))
        assert name == "onward_look"

        if look is not None:
            return look()

        r = int(reach if isinstance(reach, bool) else reach())
        return "\n".join(f"ONWARD {p} active={int(int(p) in units)} target={units.get(int(p), '-')} reach={r if int(p) in units else 0} conns=3" for p in params["PORTS"].split())

    monkeypatch.setattr(onward, "run_action", action)
    monkeypatch.setattr(onward, "run_script", script)
    monkeypatch.setattr(reserveports, "apply", lambda node, ports, runner=None: calls.append(("reserve", sorted(ports), node.host)) or "RESERVED changed")
    return units, calls


def _events():
    with session() as db:
        return [(e.level, e.text) for e in db.scalars(select(Event).where(Event.text.like("Onward:%")).order_by(Event.id))]


def test_a_route_is_put_on_the_middle_server_and_says_how_to_build_the_tunnel(monkeypatch):
    ids = _world()
    units, calls = _fake(monkeypatch)
    lo = onward.BAND[0]
    got = onward.put(ids["mid"], ids["far"], "1840:1820,11444:8680")
    assert got["tunnel_ports"] == f"1840:{lo},11444:{lo + 1}" and got["via"] == "mid" and got["to"] == "far"
    assert got["ports"] == [{"listen": lo, "target": 1820, "reach": True}, {"listen": lo + 1, "target": 8680, "reach": True}]
    assert units == {lo: "198.51.100.9:1820", lo + 1: "198.51.100.9:8680"}
    assert ("reserve", [lo, lo + 1], "198.51.100.5") in calls and all(c[2] == "198.51.100.5" for c in calls)          # everything happens on the middle server; the far server is never touched
    assert st.get("onward")["routes"][f"{ids['mid']}:{ids['far']}"]["ports"] == [[lo, 1820], [lo + 1, 8680]]
    ev = _events()
    assert len(ev) == 1 and ev[0][0] == "info" and "mid carries 2 port(s) on to far" in ev[0][1] and f"1840:{lo},11444:{lo + 1}" in ev[0][1]

    again = onward.put(ids["mid"], ids["far"], "443")                                  # asking for more adds; what the route had it keeps
    assert again["tunnel_ports"] == f"443:{lo + 2}" and [p["target"] for p in again["ports"]] == [443, 1820, 8680] and units[lo + 2] == "198.51.100.9:443"
    second = onward.put(ids["mid"], ids["other"], "8680")                              # another far server through the same middle server: its own port
    assert second["tunnel_ports"] == f"8680:{lo + 3}" and units[lo + 3] == "198.51.100.8:8680"
    s = onward.state()
    assert [(r["via"], r["to"], len(r["ports"])) for r in s["routes"]] == [("mid", "far", 3), ("mid", "other", 1)] and s["band"] == list(onward.BAND)


def test_what_is_refused(monkeypatch):
    ids = _world()
    _units, _calls = _fake(monkeypatch, refuse={onward.BAND[0]})

    for via, to in ((ids["ir1"], ids["far"]), (ids["mid"], ids["ir1"]), (ids["mid"], ids["mid"]), (999, ids["far"])):
        with pytest.raises(ValueError):
            onward.put(via, to, "8680")

    with pytest.raises(RuntimeError) as e:
        onward.put(ids["mid"], ids["far"], "8680")

    assert "mid did not take the onward port" in str(e.value) and "address already in use" in str(e.value) and st.get("onward")["routes"] == {} and _events() == []

    with session() as db:
        db.get(Server, ids["far"]).host = "far.example.test"

    with pytest.raises(ValueError):
        onward.put(ids["mid"], ids["far"], "8680")                                     # an onward port points at an address

    with session() as db:
        db.get(Server, ids["mid"]).online = False

    with pytest.raises(ValueError):
        onward.put(ids["mid"], ids["other"], "8680")

    with pytest.raises(ValueError):
        onward.remove(ids["mid"], ids["far"])                                          # no such route


def test_a_far_server_that_is_silent_is_told_at_once_when_the_route_is_made(monkeypatch):
    ids = _world()
    _fake(monkeypatch, reach=False)
    got = onward.put(ids["mid"], ids["far"], "8680")
    assert got["ports"][0]["reach"] is False
    ev = _events()
    assert ev[0][0] == "warn" and "far does NOT answer mid on port(s) 8680" in ev[0][1]


def test_the_watch_puts_a_lost_unit_again_follows_a_new_address_and_tells_a_silent_far_server_once(monkeypatch):
    ids = _world()
    answers = {"reach": True}
    units, calls = _fake(monkeypatch, reach=lambda: answers["reach"])
    lo = onward.BAND[0]
    onward.put(ids["mid"], ids["far"], "1840:1820,11444:8680")

    with session() as db:
        db.add(Tunnel(name="mid-ir1", type="backpack", transport="wss", iran_server_id=ids["ir1"], foreign_server_id=ids["mid"], state="up", forwarded_ports=[1840, 11444], record={"port_mapping": f"1840:{lo},11444:{lo + 1}"}))
        db.add(Tunnel(name="mid-ir1-own", type="backpack", transport="wss", iran_server_id=ids["ir1"], foreign_server_id=ids["mid"], state="up", forwarded_ports=[8680], record={"purpose": ["eco"]}))

    n = len(_events())
    onward.run()
    assert len(_events()) == n and st.get("onward")["routes"][f"{ids['mid']}:{ids['far']}"]["look"]["conns"] == 6          # all is well: nothing is told

    with session() as db:
        recs = {t.name: dict(t.record or {}) for t in db.scalars(select(Tunnel))}

    assert recs["mid-ir1"]["onward"] == "far" and "onward" not in recs["mid-ir1-own"] and recs["mid-ir1-own"]["purpose"] == ["eco"]
    assert onward.state()["routes"][0]["tunnels"] == ["mid-ir1"]

    del units[lo]                                                                      # the middle server was built again: a unit is gone
    onward.run()
    assert units[lo] == "198.51.100.9:1820" and "were gone or pointed elsewhere and were put again" in _events()[-1][1]

    with session() as db:
        db.get(Server, ids["far"]).host = "198.51.100.77"                              # the far server was replaced

    onward.run()
    assert units == {lo: "198.51.100.77:1820", lo + 1: "198.51.100.77:8680"} and st.get("onward")["routes"][f"{ids['mid']}:{ids['far']}"]["host"] == "198.51.100.77"
    assert any("has a new address" in t for _l, t in _events())

    n = len(_events())
    answers["reach"] = False
    onward.run()
    assert len(_events()) == n                                                         # one silent look is a blip
    onward.run()
    ev = _events()
    assert len(ev) == n + 1 and ev[-1][0] == "bad" and "far does not answer mid on port(s) 1820, 8680" in ev[-1][1] and "though the tunnel itself is fine" in ev[-1][1]
    onward.run()
    assert len(_events()) == n + 1                                                     # told once
    answers["reach"] = True
    onward.run()
    assert _events()[-1] == ("ok", "Onward: far answers mid again on every onward port.")
    ons = [c for c in calls if c[0] == "onward_on"]
    onward.run()
    assert [c for c in calls if c[0] == "onward_on"] == ons                            # a healthy unit is never put again: nobody's connection is cut by the watch

    with pytest.raises(ValueError) as e:
        onward.remove(ids["mid"], ids["far"])

    assert "mid-ir1" in str(e.value)

    with session() as db:
        db.delete(db.scalar(select(Tunnel).where(Tunnel.name == "mid-ir1")))

    assert onward.remove(ids["mid"], ids["far"]) == {"key": f"{ids['mid']}:{ids['far']}", "left": []} and units == {} and st.get("onward")["routes"] == {}


def test_a_middle_server_that_is_off_or_a_stopping_panel_is_left_alone(monkeypatch):
    ids = _world()
    _units, calls = _fake(monkeypatch)
    onward.put(ids["mid"], ids["far"], "8680")
    n = len(calls)

    with session() as db:
        db.get(Server, ids["mid"]).online = False

    onward.run()
    assert len(calls) == n
    monkeypatch.setattr(onward.jobs, "stopping", lambda: True)
    onward.run()
    assert len(calls) == n


def test_the_api(client, monkeypatch):
    ids = _world()
    _fake(monkeypatch)
    lo = onward.BAND[0]
    r = client.post("/api/onward", json={"via_id": ids["mid"], "to_id": ids["far"], "ports": "1840:1820"})
    assert r.status_code == 200 and r.json()["tunnel_ports"] == f"1840:{lo}"
    j = client.get("/api/onward").json()
    assert j["ok"] is True and j["routes"][0]["via"] == "mid" and j["routes"][0]["ports"] == [{"listen": lo, "target": 1820}]
    assert client.post("/api/onward", json={"via_id": ids["ir1"], "to_id": ids["far"], "ports": "1"}).status_code == 400
    assert client.post("/api/onward/remove", json={"via_id": ids["mid"], "to_id": ids["other"]}).status_code == 400
    assert client.post("/api/onward/remove", json={"via_id": ids["mid"], "to_id": ids["far"]}).json() == {"ok": True, "key": f"{ids['mid']}:{ids['far']}", "left": []}
    monkeypatch.setattr(get_settings(), "read_only", True)
    assert client.post("/api/onward", json={"via_id": ids["mid"], "to_id": ids["far"], "ports": "1"}).status_code == 403
