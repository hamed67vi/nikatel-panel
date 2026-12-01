"""The listening ports of a foreign server's xray kept out of the pool for outgoing connections (services/reserveports.py, the next version).

Seen on 2026-12-01: a renamed PasarGuard node could not restart its xray - "bind: address already in use" on a port that nothing listened on - because the wide ephemeral range of the kernel tuning let outgoing
connections (and their TIME-WAIT sockets) sit on the inbound ports while xray was down."""
import inspect
import re

import pytest
from sqlalchemy import select

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Panel, Server
from nikatel.services import builder, panels, pg_cores, reserveports
from nikatel.ssh import Node, SSHError

CORE = {"inbounds": [{"tag": "a", "port": 443}, {"tag": "b", "port": "8680"}, {"tag": "c", "port": "10000-10002"}, {"tag": "d", "port": 1818}, {"tag": "e"}, "junk", {"tag": "f", "port": "x"}, {"tag": "g", "port": 443}]}
PORTS = {443, 8680, 10000, 10001, 10002, 1818}
WITH_PG = PORTS | {62050, 62051}


# ------------------------------------------------------------------ reading ports
def test_the_ports_of_an_inbound_are_read_from_ints_strings_and_ranges():
    assert reserveports.inbound_ports(CORE) == PORTS
    assert reserveports.inbound_ports({}) == set() and reserveports.inbound_ports(None) == set() and reserveports.inbound_ports({"inbounds": "x"}) == set()
    assert reserveports._ports_of("80, 443") == {80, 443} and reserveports._ports_of(True) == set() and reserveports._ports_of(0) == set() and reserveports._ports_of(70000) == set()
    assert reserveports._ports_of("100-90") == set() and reserveports._ports_of("1-") == set() and reserveports._ports_of(None) == set()
    assert reserveports._ports_of("2000-9000") == set()                                  # (a range this long is not expanded: nobody listens on all of it)
    assert len(reserveports._ports_of("2000-2999")) == 1000


def test_the_ports_are_written_in_the_form_the_kernel_takes():
    assert reserveports.compress({80, 443, 1818, 1819, 1820, 1830, 62050, 62051}) == "80,443,1818-1820,1830,62050-62051"
    assert reserveports.compress([]) == "" and reserveports.compress([5, 5, 5]) == "5"
    assert reserveports.compress(reserveports.inbound_ports(CORE)) == "443,1818,8680,10000-10002"


def fake_panel(monkeypatch, nodes, cores):
    calls = []

    def call(c, method, path, **kw):
        calls.append(path)

        if path == "/api/nodes":
            return {"nodes": nodes}

        m = re.fullmatch(r"/api/core/(\d+)", path)

        if m and int(m[1]) in cores:
            return {"id": int(m[1]), "name": "core", "config": cores[int(m[1])]}

        raise panels.PanelError("not found", 404)

    monkeypatch.setattr(panels, "call", call)
    return calls


def test_every_node_gets_the_ports_of_the_core_it_runs_and_the_ones_of_pg_node(monkeypatch):
    other = {"inbounds": [{"port": 2222}]}
    calls = fake_panel(monkeypatch, [{"id": 1, "address": "198.51.100.1", "core_config_id": 1}, {"id": 2, "address": "198.51.100.2"}, {"id": 3, "address": "198.51.100.3", "core_config_id": 7},
                                     {"id": 4, "address": "198.51.100.4", "core_config_id": 9}, {"id": 5, "address": " "}, {"id": 6, "address": "198.51.100.6", "core_config_id": "x"}], {1: CORE, 7: other})
    got = reserveports.ports_by_address({"id": 1})
    assert got["198.51.100.1"] == WITH_PG and got["198.51.100.2"] == WITH_PG and got["198.51.100.6"] == WITH_PG        # (no core id, or an id that is not a number: the first core)
    assert got["198.51.100.3"] == {2222, 62050, 62051}
    assert "198.51.100.4" not in got and len(got) == 4                                                                 # (a core that cannot be read says nothing: that node is left alone)
    assert calls.count("/api/core/1") == 1                                                                            # (a core is read once, however many nodes run it)


def test_a_core_without_inbounds_reserves_nothing(monkeypatch):
    fake_panel(monkeypatch, [{"id": 1, "address": "198.51.100.1"}], {1: {"inbounds": []}})
    assert reserveports.ports_by_address({"id": 1}) == {}


# ------------------------------------------------------------------ the action
def test_the_action_takes_only_a_list_of_ports():
    rule = ssh.ACTIONS["reserve_ports"][1]["PORTS"]
    for good in ("80", "80,443", "80,443,1818-1820,62050-62051", compress_many()):
        assert re.fullmatch(rule, good), good

    for bad in ("", "80;reboot", "80 443", "$(id)", "80,", ",80", "-5", "80,,443", "a", "80\n443", "`id`", "1" * 6):
        assert not re.fullmatch(rule, bad), bad


def compress_many():
    return reserveports.compress(range(2000, 2800, 2))


def test_the_action_script_keeps_the_old_value_once_and_prints_its_verdict():
    text = ssh.ACTIONS["reserve_ports"][0]
    assert "/etc/sysctl.d/99-nikatel-reserved-ports.conf" in text and "ip_local_reserved_ports" in text and "reserved-ports-before.conf" in text
    assert "RESERVED same" in text and "RESERVED changed" in text and "@PORTS@" in text
    assert "systemctl" not in text and "reboot" not in text and "kill" not in text and "service " not in text          # (it only sets the kernel's list: nothing is restarted)


def test_apply_runs_the_action_with_the_ports_and_returns_its_last_line():
    seen = []

    def runner(node, name, params=None, timeout=0):
        seen.append((node.host, name, dict(params), timeout))
        return "noise\nRESERVED changed 80,443\n\n"

    assert reserveports.apply(Node("198.51.100.1"), {443, 80}, runner) == "RESERVED changed 80,443"
    assert seen == [("198.51.100.1", "reserve_ports", {"PORTS": "80,443"}, 40)]
    assert reserveports.apply(Node("198.51.100.1"), [], runner) == "" and len(seen) == 1       # (nothing to keep: no ssh)
    assert reserveports.apply(Node("198.51.100.1"), {5}, lambda *a, **k: "") == ""


# ------------------------------------------------------------------ for a tunnel that is being built
def make_server(name, host, role="foreign", online=True, enabled=True):
    with session() as db:
        db.add(Server(name=name, host=host, role=role, online=online, enabled=enabled))


def make_panel(name, nodes, kind="pasarguard", enabled=True):
    with session() as db:
        p = Panel(name=name, type=kind, url=f"https://{name}.example.test", username="u", secrets={"password": "x"}, status="up", nodes=nodes, enabled=enabled)
        db.add(p)
        db.flush()
        return p.id


def test_a_server_with_a_node_keeps_its_nodes_ports_and_the_tunnels_own(monkeypatch):
    pid = make_panel("p1", [{"id": 1, "address": "198.51.100.1", "name": "N1"}])
    make_panel("mz", [{"id": 1, "address": "198.51.100.1"}], kind="marzban")                      # (a Marzban panel is not read)
    fake_panel(monkeypatch, [{"id": 1, "address": "198.51.100.1", "core_config_id": 1}], {1: CORE})
    monkeypatch.setattr(panels, "cred_for", lambda i: {"id": i})
    assert reserveports.ports_for("198.51.100.1", {8072, 1820}) == WITH_PG | {8072, 1820}
    assert reserveports.ports_for("198.51.100.99", {8072, 1820}) == {8072, 1820}                   # (no node there: only the ports of the tunnel)
    assert pid


def test_a_panel_that_does_not_answer_leaves_the_tunnels_own_ports(monkeypatch):
    make_panel("p1", [{"id": 1, "address": "198.51.100.1"}])
    monkeypatch.setattr(panels, "cred_for", lambda i: {"id": i})

    def down(c, m, p, **kw):
        raise panels.PanelError("down", 502)

    monkeypatch.setattr(panels, "call", down)
    assert reserveports.ports_for("198.51.100.1", {8072}) == {8072}


def test_the_builders_line_never_stops_a_build(monkeypatch):
    make_panel("p1", [{"id": 1, "address": "198.51.100.1"}])
    fake_panel(monkeypatch, [{"id": 1, "address": "198.51.100.1", "core_config_id": 1}], {1: CORE})
    monkeypatch.setattr(panels, "cred_for", lambda i: {"id": i})
    maps = [builder.PortMap(8072), builder.PortMap(1822, 1820)]
    seen = []
    monkeypatch.setattr(builder, "run_action", lambda node, name, params=None, timeout=0: seen.append((name, dict(params))) or "RESERVED changed 1")
    line = builder._reserve_line(Node("198.51.100.1"), maps)
    assert "RESERVED changed 1" in line and seen[0][0] == "reserve_ports"
    assert set(re.sub(r"(\d+)-(\d+)", lambda m: ",".join(str(x) for x in range(int(m[1]), int(m[2]) + 1)), seen[0][1]["PORTS"]).split(",")) == {str(p) for p in WITH_PG | {8072, 1820}}

    def boom(node, name, params=None, timeout=0):
        raise SSHError("timeout after 40s")

    monkeypatch.setattr(builder, "run_action", boom)
    assert "not reserved" in builder._reserve_line(Node("198.51.100.1"), maps) and "timeout" in builder._reserve_line(Node("198.51.100.1"), maps)
    monkeypatch.setattr(builder, "run_action", lambda *a: "x")                                    # (a fake that cannot take the keyword `timeout`)
    assert "not reserved" in builder._reserve_line(Node("198.51.100.1"), maps)                    # (whatever goes wrong, the build goes on)


# ------------------------------------------------------------------ the job
@pytest.fixture
def world(monkeypatch):
    make_panel("p1", [])
    make_server("fr-a", "198.51.100.1")
    make_server("fr-b", "198.51.100.2")
    make_server("ir-c", "203.0.113.3", role="iran")
    make_server("fr-off", "198.51.100.4", online=False)
    make_server("fr-dis", "198.51.100.5", enabled=False)
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(reserveports.jobs, "stopping", lambda: False)                          # (an earlier test's app shutdown leaves the stop flag of the jobs set)
    monkeypatch.setattr(panels, "cred_for", lambda i: {"id": i})
    fake_panel(monkeypatch, [{"id": n, "address": a, "core_config_id": 1} for n, a in enumerate(["198.51.100.1", "198.51.100.2", "203.0.113.3", "198.51.100.4", "198.51.100.5", "192.0.2.77"], 1)], {1: CORE})
    ran = []
    answers = {}

    def action(node, name, params=None, timeout=0):
        ran.append((node.host, name, params["PORTS"]))
        a = answers.get(node.host, "RESERVED changed x")

        if isinstance(a, Exception):
            raise a

        return a

    monkeypatch.setattr(reserveports, "run_action", action)
    return ran, answers


def events():
    with session() as db:
        return [(e.level, e.domain, e.text, e.ref) for e in db.scalars(select(Event))]


def test_the_job_reaches_every_foreign_server_with_a_node_and_nothing_else(world):
    ran, _ = world
    reserveports.run()
    assert sorted(h for h, _, _ in ran) == ["198.51.100.1", "198.51.100.2"]                       # (an Iran server, an offline one, a disabled one and a node without a server are left alone)
    assert {p for _, _, p in ran} == {"443,1818,8680,10000-10002,62050-62051"}


def test_a_change_is_told_once_per_server_and_a_server_that_was_fine_says_nothing(world):
    _, answers = world
    answers["198.51.100.2"] = "RESERVED same 443"
    reserveports.run()
    ev = events()
    assert len(ev) == 1 and ev[0][1] == "servers" and ev[0][3] == "fr-a" and "Foreign server fr-a" in ev[0][2] and "address already in use" in ev[0][2]


def test_a_server_that_cannot_be_reached_does_not_stop_the_next_one(world):
    ran, answers = world
    answers["198.51.100.1"] = SSHError("timeout after 40s")
    reserveports.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1", "198.51.100.2"]
    assert [e[3] for e in events()] == ["fr-b"]


def test_a_read_only_panel_and_a_panel_that_does_not_answer_touch_nothing(world, monkeypatch):
    ran, _ = world
    monkeypatch.setattr(get_settings(), "read_only", True)
    reserveports.run()
    assert ran == []
    monkeypatch.setattr(get_settings(), "read_only", False)

    def down(c, m, p, **kw):
        raise panels.PanelError("down", 502)

    monkeypatch.setattr(panels, "call", down)
    reserveports.run()
    assert ran == [] and events() == []


def test_the_job_is_registered_every_six_hours():
    from nikatel import main
    assert 'jobs.register("reserveports", reserveports.EVERY, reserveports.run)' in inspect.getsource(main) and reserveports.EVERY == 6 * 3600
    assert reserveports.pg_cores is pg_cores
