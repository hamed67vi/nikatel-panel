"""The DNS name of a node that runs on an Iran server itself stays with that server (the owner, 2026-12-27: the Iran-exit config was cut for three days - the only tunnel of its server moved away and took
the name along, and nothing watched it)."""
import time

import pytest
import test_move_host_links as mh
from test_failover import FakeProv

from nikatel.services import autopilot, dnscache, dnsheal, doctor, failover, nodehome

HOME, AWAY, ABROAD = "203.0.113.5", "203.0.113.9", "203.0.113.50"
CORES = [{"id": 1, "config": {"inbounds": [{"tag": "tls 8072", "port": 8072, "protocol": "vless"}, {"tag": "ws 8680", "port": 8680, "protocol": "vless"}]}},
         {"id": 9, "config": {"inbounds": [{"tag": "exit 443", "port": 443, "protocol": "vless"}]}}]
NODES = [{"id": 3, "name": "TR", "address": ABROAD, "core_config_id": 1}, {"id": 59, "name": "IR", "address": HOME, "core_config_id": 9}]
EXIT = {"ip": HOME, "port": 443, "node": "IR"}
KNOWN = {"exit.example.test": {**EXIT, "server_id": 1, "server": "ir1"}}
SERVERS = [{"id": 1, "name": "ir1", "host": HOME}, {"id": 2, "name": "ir2", "host": AWAY}]


def _host(name, port, tag):
    return {"address": [name], "port": port, "inbound_tag": tag}


def _r(name, ips, **kw):
    return {"type": "A", "fqdn": name, "ips": ips, "cloud": False, "port": None, **kw}


@pytest.fixture(autouse=True)
def _world(monkeypatch):
    monkeypatch.setattr(failover, "ENABLED", True)
    monkeypatch.setattr(failover.dnsprov, "accounts", lambda: [object()])
    monkeypatch.setattr(failover.dnsprov, "provider", lambda acc: FakeProv(acc))
    monkeypatch.setattr(doctor, "mode", lambda: "move")
    monkeypatch.setattr(doctor, "can_move", lambda: True)
    monkeypatch.setattr(autopilot, "mass_on", lambda: False)
    monkeypatch.setattr(nodehome, "_panel_ids", lambda: [1])
    monkeypatch.setattr(nodehome, "_ask", lambda pid: ([_host("exit.example.test", 443, "exit 443"), _host("tr.example.test", 8072, "tls 8072")], NODES, CORES))
    monkeypatch.setitem(nodehome._H, "homes", {})
    monkeypatch.setitem(dnscache.CACHE, "at", time.time())
    monkeypatch.setitem(dnscache.CACHE, "rows", [_r("exit.example.test", [AWAY])])

    for d in (nodehome._LAST, nodehome._SEEN, nodehome._SAID, failover._HOSTS_LAST):
        d.clear()

    s = doctor._state()
    s["dns_heal"] = {}
    doctor._save(s)
    FakeProv.calls = []


def _started(monkeypatch):
    started = []
    monkeypatch.setattr(autopilot, "_start", lambda label, fn, *a, **kw: started.append((label, fn, a, kw)) or 5)
    return started


def test_a_name_dialled_on_the_port_its_own_inbound_listens_on_belongs_to_the_address_of_the_node():
    hosts = [_host("exit.example.test", 443, "exit 443"),                    # the node's own port
             _host("*.wild.example.test", None, "exit 443"),                 # no port of its own: the inbound's; the wildcard is a twin of its name
             _host("tr.example.test", 8072, "tls 8072"),                     # the same port at both ends of a tunnel: a home at the node abroad (never an Iran home)
             _host("tun.example.test", 11422, "ws 8680"),                    # the port of a tunnel: no home
             _host("both.example.test", 443, "exit 443"), _host("both.example.test", 11422, "ws 8680"),          # dialled on another port as well
             _host("range.example.test", "1000-2000", "exit 443"), _host("gone.example.test", 443, "no such tag")]
    assert nodehome.homes(hosts, NODES, CORES) == {"exit.example.test": EXIT, "wild.example.test": EXIT, "tr.example.test": {"ip": ABROAD, "port": 8072, "node": "TR"}}


def test_an_inbound_that_runs_at_two_addresses_or_at_a_name_gives_no_home():
    hosts = [_host("exit.example.test", 443, "exit 443")]
    assert nodehome.homes(hosts, [*NODES, {"id": 60, "name": "IR2", "address": AWAY, "core_config_id": 9}], CORES) == {}
    assert nodehome.homes(hosts, [{"id": 59, "name": "IR", "address": "node.example.test", "core_config_id": 9}], CORES) == {}
    assert nodehome.homes(hosts, NODES, [{"id": 9, "config": "not a config"}]) == {}


@pytest.mark.parametrize("rows,tunnels,found", [
    ([_r("exit.example.test", [AWAY])], [], True),                                           # carried away to another server of the panel
    ([_r("exit.example.test", [AWAY])], [{"iran_id": 1, "ports": {443}}], True),             # (a tunnel at HOME says nothing about the other server)
    ([_r("exit.example.test", [HOME])], [], False),                                          # at home
    ([_r("exit.example.test", [HOME, AWAY])], [], False),                                    # at home among others: not a move's doing
    ([_r("exit.example.test", [AWAY], cloud=True)], [], False),                              # behind a CDN
    ([_r("exit.example.test", ["198.51.100.7"])], [], False),                                # an address the panel does not know
    ([_r("exit.example.test", [AWAY])], [{"iran_id": 2, "ports": {443}}], False),            # a tunnel there forwards the port: carried on purpose
    ([_r("*.exit.example.test", [AWAY])], [], False),                                        # only a wildcard: no record of its own
    ([_r("exit.example.test", [AWAY], type="TXT")], [], False)])
def test_a_home_name_counts_as_carried_away_only_when_it_points_at_another_server_of_the_panel_that_has_nothing_on_the_port(rows, tunnels, found):
    got = nodehome.strays(KNOWN, rows, tunnels, SERVERS)
    assert [(x["fqdn"], x["old"], x["at"], x["new"], x["server_id"]) for x in got] == ([("exit.example.test", [AWAY], "ir2", HOME, 1)] if found else [])


def test_only_the_homes_on_an_iran_server_are_kept_and_a_panel_that_does_not_answer_keeps_its_last_reading(monkeypatch):
    ids = mh._servers()
    assert nodehome.refresh() == {"exit.example.test": {**EXIT, "server_id": ids["ir1"], "server": "ir1"}}
    assert nodehome.at_home("EXIT.example.test.", HOME) and nodehome.at_home("*.exit.example.test", HOME)
    assert not nodehome.at_home("exit.example.test", AWAY) and not nodehome.at_home("tr.example.test", ABROAD) and not nodehome.at_home("", HOME)

    def down(pid):
        raise RuntimeError("timed out")

    monkeypatch.setattr(nodehome, "_ask", down)
    assert nodehome.refresh() == {"exit.example.test": {**EXIT, "server_id": ids["ir1"], "server": "ir1"}}
    monkeypatch.setattr(nodehome, "_panel_ids", list)                                    # (the panel was removed: what it said is forgotten)
    assert nodehome.refresh() == {} and nodehome._LAST == {}


def test_a_move_of_every_tunnel_of_the_server_leaves_the_name_of_its_own_node_behind(monkeypatch):
    """The real case: the only tunnel of the server moved, and the plan took the name of the node along."""
    ids = mh._servers()
    monkeypatch.setattr(failover, "_fetch_records", lambda ip: ([mh._rec("cf1", "tls-us"), mh._rec("cf1", "exit")], ""))
    nodehome.refresh()
    p = failover._make_plan(ids["ir1"], None, "down", target_id=ids["ir2"])
    assert p["whole"] is True and [d["fqdn"] for d in p["dns"]] == ["tls-us.example.test"]
    assert [(d["fqdn"], d["tunnels"], d.get("own")) for d in p["left_alone"]] == [("exit.example.test", [], True)]


def test_without_a_home_a_whole_move_takes_every_record_as_before(monkeypatch):
    ids = mh._servers()
    monkeypatch.setattr(failover, "_fetch_records", lambda ip: ([mh._rec("cf1", "tls-us"), mh._rec("cf1", "exit")], ""))
    p = failover._make_plan(ids["ir1"], None, "down", target_id=ids["ir2"])
    assert p["whole"] is True and len(p["dns"]) == 2 and p["left_alone"] == []


def test_a_name_that_a_tunnel_of_the_server_carries_follows_the_tunnel_as_before(monkeypatch):
    ids = mh._servers()
    monkeypatch.setattr(failover, "_fetch_records", lambda ip: ([mh._rec("arvan", "exit", port=8079)], ""))          # (a CDN record whose origin port is a port of the tunnel `us`)
    nodehome.refresh()
    recs, _ = failover._records(HOME, failover._tunnels_of(ids["ir1"]), hosts=False)
    assert recs[0]["tunnels"] == [ids["us"]] and not recs[0].get("own")


def test_the_story_of_the_move_says_that_the_name_of_the_node_stays(monkeypatch):
    said = []
    monkeypatch.setattr(autopilot, "_say", lambda aid, text, **kw: said.append(text))
    failover._say_left(1, {"ip": HOME, "server": "ir1", "left_alone": [{"fqdn": "exit.example.test", "tunnels": [], "own": True}, {"fqdn": "b.example.test", "tunnels": []}]})
    assert len(said) == 2 and "exit.example.test" in said[0] and "never follows a move" in said[0] and "ir1" in said[0] and "nothing tells which tunnel" in said[1]


def test_a_name_that_was_carried_away_is_pointed_home_at_the_second_look_and_remembered(monkeypatch):
    ids = mh._servers()
    started = _started(monkeypatch)
    t0 = time.time()
    assert nodehome.look(t0) == [] and started == []                                    # (seen for the first time: a hand may be at work on the records)
    assert nodehome.look(t0 + nodehome.AFTER + 1) == ["exit.example.test"]
    label, fn, args, kw = started[0]
    assert label == "exit.example.test" and fn is nodehome._fix and kw == {"action": "fix", "source": "auto"}
    assert (args[0]["old"], args[0]["at"], args[0]["new"], args[0]["server_id"], args[0]["port"], args[0]["node"]) == ([AWAY], "ir2", HOME, ids["ir1"], 443, "IR")
    assert "exit.example.test" in doctor._state()["dns_heal"]
    assert nodehome.look(t0 + 2 * nodehome.AFTER + 2) == [] and nodehome.look(t0 + 3 * nodehome.AFTER + 3) == [] and len(started) == 1          # (still away: once in six hours, the rest is said)


def test_a_name_that_is_at_home_is_never_touched(monkeypatch):
    mh._servers()
    started = _started(monkeypatch)
    monkeypatch.setitem(dnscache.CACHE, "rows", [_r("exit.example.test", [HOME])])
    t0 = time.time()
    assert nodehome.look(t0) == [] and nodehome.look(t0 + 600) == [] and started == [] and nodehome._SEEN == {}


def test_in_a_mode_that_may_not_change_the_dns_the_name_is_only_said_once_in_six_hours(monkeypatch):
    mh._servers()
    started, told = _started(monkeypatch), []
    monkeypatch.setattr(doctor, "mode", lambda: "fix")
    monkeypatch.setattr(nodehome, "emit", lambda db, level, domain, text, ref="": told.append((level, text)))
    t0 = time.time()

    for dt in (0, 300, 600):
        assert nodehome.look(t0 + dt) == []

    assert started == [] and len(told) == 1 and told[0][0] == "warn" and "exit.example.test" in told[0][1] and "ir2" in told[0][1] and "mode 'fix'" in told[0][1]


def test_an_old_copy_of_the_records_or_a_failover_in_progress_judges_nothing(monkeypatch):
    mh._servers()
    started = _started(monkeypatch)
    t0 = time.time()
    monkeypatch.setitem(dnscache.CACHE, "at", t0 - 5000)
    assert nodehome.look(t0) == [] and nodehome.look(t0 + 300) == []
    monkeypatch.setitem(dnscache.CACHE, "at", t0)
    monkeypatch.setattr(autopilot, "mass_on", lambda: True)
    assert nodehome.look(t0 + 300) == [] and nodehome.look(t0 + 700) == [] and started == [] and nodehome._SEEN == {}
    assert nodehome.at_home("exit.example.test", HOME)                                   # (the homes are read all the same: a move must know them)


def test_the_story_points_the_name_home_checks_the_port_and_leaves_a_line_in_the_log(monkeypatch):
    said, calls, told = [], [], []
    monkeypatch.setattr(autopilot, "_say", lambda aid, text, **kw: said.append((text, kw)))
    monkeypatch.setattr(failover, "point_names", lambda aid, names, iran_id, tag="create": calls.append((names, iran_id, tag)) or [{"before": {}}])
    monkeypatch.setattr(dnsheal, "_reach", lambda ip, port: f"reach {ip}:{port}")
    monkeypatch.setattr(nodehome, "emit", lambda db, level, domain, text, ref="": told.append((level, text)))
    x = {"fqdn": "exit.example.test", "old": [AWAY], "at": "ir2", "new": HOME, "port": 443, "node": "IR", "server_id": 1, "server": "ir1"}
    nodehome._fix(7, x)
    assert calls == [(["exit.example.test"], 1, "home")] and said[1][0] == f"reach {HOME}:443" and said[-1][1] == {"done": True, "ok": True}
    assert len(told) == 1 and told[0][0] == "warn" and "again" in told[0][1] and dnscache.CACHE["at"] == 1.0          # (the copy of the records is read again)
    monkeypatch.setattr(failover, "point_names", lambda aid, names, iran_id, tag="create": [])
    nodehome._fix(8, x)
    assert said[-1][1] == {"done": True, "ok": False} and "changed no record" in told[1][1]


def test_the_five_minute_look_of_the_quality_job_reads_the_homes(monkeypatch):
    mh._servers()
    monkeypatch.setattr(dnsheal, "_dialled", dict)
    dnsheal.look({})
    assert nodehome.at_home("exit.example.test", HOME)


# ------------------------------------------------------------------ 1.69.453: the address itself is asked
@pytest.fixture(autouse=True)
def _no_answer(monkeypatch):
    """No test asks a real address: an address serves only when a test says so."""
    monkeypatch.setattr(nodehome, "serves", lambda ip, port, sni: None)


def test_an_address_serves_when_most_of_the_requests_bring_data_back():
    assert nodehome.verdict(4) is True and nodehome.verdict(3) is True and nodehome.verdict(2) is None and nodehome.verdict(1) is False and nodehome.verdict(0) is False


def test_a_name_that_is_served_where_it_points_stays_and_the_address_is_remembered(monkeypatch):
    """1.69.453 - 2027-01-01: the users of the node were carried by hand through another Iran server, and the Doctor pointed the name home, to a server that was closed toward abroad."""
    mh._servers()
    started, t0 = _started(monkeypatch), time.time()
    monkeypatch.setattr(nodehome, "serves", lambda ip, port, sni: ip == AWAY)
    assert nodehome.look(t0) == [] and nodehome.look(t0 + nodehome.AFTER + 1) == [] and started == [] and nodehome._SEEN == {}
    assert nodehome.st.get("nodehome")["relay"] == {"exit.example.test": [AWAY]}

    monkeypatch.setitem(dnscache.CACHE, "rows", [_r("exit.example.test", [HOME])])          # somebody points it home while home is closed: back to the relay after two looks
    monkeypatch.setitem(dnscache.CACHE, "at", t0 + 1000)
    assert nodehome.look(t0 + 1000) == [] and nodehome.look(t0 + 1000 + nodehome.AFTER + 1) == ["exit.example.test"]
    label, fn, args, _kw = started[0]
    assert label == "exit.example.test" and fn is nodehome._fix and args[0]["relay"] is True and args[0]["new"] == AWAY and args[0]["old"] == [HOME]


@pytest.mark.parametrize("home,away", [(True, True), (None, True), (False, False), (False, None)])
def test_a_name_at_home_goes_to_the_relay_only_when_home_is_closed_and_the_relay_serves(monkeypatch, home, away):
    mh._servers()
    started, t0 = _started(monkeypatch), time.time()
    nodehome.st.put("nodehome", {"relay": {"exit.example.test": [AWAY]}})
    monkeypatch.setitem(dnscache.CACHE, "rows", [_r("exit.example.test", [HOME])])
    monkeypatch.setattr(nodehome, "serves", lambda ip, port, sni: home if ip == HOME else away)
    assert nodehome.look(t0) == [] and nodehome.look(t0 + nodehome.AFTER + 1) == [] and started == []


def test_the_story_of_the_way_to_the_relay(monkeypatch):
    said, told, calls = [], [], []
    monkeypatch.setattr(autopilot, "_say", lambda aid, text, **kw: said.append((text, kw)))
    monkeypatch.setattr(failover, "point_names", lambda aid, names, iran_id, tag="create": calls.append((names, iran_id, tag)) or [{"before": {}}])
    monkeypatch.setattr(nodehome, "emit", lambda db, level, domain, text, ref="": told.append((level, text)))
    nodehome._fix(5, {"fqdn": "exit.example.test", "old": [HOME], "at": "a", "new": AWAY, "port": 443, "node": "N", "server_id": 7, "server": "b", "relay": True})
    assert calls == [(["exit.example.test"], 7, "home")] and "bring no data back" in said[0][0] and said[-1][1] == {"done": True, "ok": True}
    assert len(told) == 1 and "the Doctor pointed the name at b" in told[0][1]


def test_a_relay_that_closes_gives_the_name_to_the_next_relay_that_serves(monkeypatch):
    """1.69.453 - the owner, 2027-01-02: "a lasting way with several servers"."""
    from nikatel.db import session
    from nikatel.models import Server

    mh._servers()

    with session() as db:
        db.add(Server(name="third", host="203.0.113.77", role="iran", online=True))

    started, t0, ok = _started(monkeypatch), time.time(), {"203.0.113.77"}
    nodehome.set_relays("exit.example.test", [AWAY, "203.0.113.78", "203.0.113.77"])          # (.78 is no server of the panel: never used)
    monkeypatch.setattr(nodehome, "serves", lambda ip, port, sni: ip in ok)
    assert nodehome.look(t0) == [] and nodehome.look(t0 + nodehome.AFTER + 1) == ["exit.example.test"]
    row = started[0][2][0]
    assert row["relay"] is True and row["old"] == [AWAY] and row["new"] == "203.0.113.77" and row["server"] == "third"

    monkeypatch.setitem(dnscache.CACHE, "rows", [_r("exit.example.test", ["203.0.113.77"])])          # it serves there: it stays, and that relay is first in the list now
    assert nodehome.look(t0 + 300) == [] and nodehome._relays()["exit.example.test"] == ["203.0.113.77", AWAY, "203.0.113.78"]
