"""IPv6 is turned off on every exit server by the Doctor itself (the owner, 2026-12-06: "whenever a new server is added, the Doctor must apply all these changes by itself").

What is tested: the rule (pure) - which server is due and which is left alone; the job - the foreign servers with a node and the new ones are reached, nothing else, two at most per run, one event per change,
a server that did not take it stops the run and is left alone for a day, an unreachable one does not stop the next, a read-only panel and the Doctor off touch nothing; the reviewed action (it is real shell: it
passes `bash -n`, it checks and puts back); the reading in the facts; the job is registered."""
import inspect
import shutil
import subprocess

import pytest
from sqlalchemy import select

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server
from nikatel.services import actions, noipv6, pg_nodes
from nikatel.services.facts import parse_facts
from nikatel.ssh import SSHError

NOW = 1_800_000_000
OK = "IPV6_OFF changed v6=0 listeners=40/40 xray=1/1"
FACTS = "CPU=100 50 200 120\nNET=0 0 1250000 2500000\nMEM=4000000 1000000 2000000 1500000\nDISK=100000000 40000000\nLOAD=0.5 0.4 0.3 4\nUP=86400\nCONN=12\nHOST=fr1 5.15.0\nTOP=xray 37.5\nABUSE=1234\n"


def srv(**kw):
    s = {"id": 1, "name": "fr-a", "role": "foreign", "enabled": True, "online": True, "created_at": NOW - 10 * 86400, "facts": {"ipv6_addrs": 1}, "extra": {}}
    s.update(kw)
    return s


# ------------------------------------------------------------------ the rule (pure)
def test_a_foreign_server_with_a_node_and_an_address_is_due_and_an_old_server_without_a_node_is_not():
    assert noipv6.wanted(srv(), True, NOW) is True
    assert noipv6.wanted(srv(), False, NOW) is False                                          # (a web server, a test box)
    assert noipv6.wanted(srv(created_at=NOW - 3600), False, NOW) is True                      # (a NEW server: its node comes after it)
    assert noipv6.wanted(srv(created_at=NOW - noipv6.YOUNG - 5), False, NOW) is False


def test_everything_else_is_left_alone():
    assert not noipv6.wanted(srv(role="iran"), True, NOW) and not noipv6.wanted(srv(enabled=False), True, NOW)
    assert not noipv6.wanted(srv(online=False), True, NOW) and not noipv6.wanted(srv(online=None), True, NOW)

    for facts in ({}, {"ipv6_addrs": None}, {"ipv6_addrs": 0}, {"ipv6_addrs": True}, {"ipv6_addrs": "3"}):
        assert not noipv6.wanted(srv(facts=facts), True, NOW), facts                          # (no reading yet, none left, or something that is not a count)

    assert not noipv6.wanted(srv(), True, NOW, skip=[1]) and not noipv6.wanted(srv(), True, NOW, skip=["fr-a"])
    assert noipv6.wanted(srv(), True, NOW, skip=[2, "other"])


def test_a_server_that_did_not_take_it_waits_a_day_and_one_that_is_off_but_shows_an_address_again_is_done_again():
    for state in ("reverted", "failed", "unreached"):
        assert not noipv6.wanted(srv(extra={"noipv6": {"state": state, "at": NOW - 3600}}), True, NOW)
        assert noipv6.wanted(srv(extra={"noipv6": {"state": state, "at": NOW - noipv6.RETRY_AFTER - 5}}), True, NOW)

    assert noipv6.wanted(srv(extra={"noipv6": {"state": "off", "at": NOW - 60}}), True, NOW)          # (the file is gone after a rebuild: the reading says so)


# ------------------------------------------------------------------ the job
def _server(name, host, role="foreign", online=True, enabled=True, v6=2, age=10 * 86400):
    import time

    with session() as db:
        s = Server(name=name, host=host, role=role, online=online, enabled=enabled, facts={} if v6 is None else {"ipv6_addrs": v6}, created_at=int(time.time()) - age)
        db.add(s)
        db.flush()
        return s.id


@pytest.fixture
def world(monkeypatch):
    fr_a = _server("fr-a", "198.51.100.1")                                      # a node: due
    _server("fr-b", "198.51.100.2")                                             # old, no node: not
    _server("fr-c", "198.51.100.3", age=3600)                                   # new: due
    _server("ir-d", "203.0.113.4", role="iran")
    _server("fr-off", "198.51.100.5", online=False)
    _server("fr-dis", "198.51.100.6", enabled=False)
    _server("fr-zero", "198.51.100.7", v6=0, age=3600)
    _server("fr-none", "198.51.100.8", v6=None, age=3600)
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(noipv6.jobs, "stopping", lambda: False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "fix")
    monkeypatch.setattr(pg_nodes, "placement", lambda *args, **kw: ({fr_a: [{"name": "n"}]}, []))
    ran, answers = [], {}

    def action(node, name, params=None, timeout=0):
        ran.append((node.host, name, dict(params or {})))
        r = answers.get(node.host, OK)

        if isinstance(r, Exception):
            raise r

        return r

    monkeypatch.setattr(noipv6, "run_action", action)
    return ran, answers


def events():
    with session() as db:
        return [(e.level, e.domain, e.text, e.ref) for e in db.scalars(select(Event))]


def extra_of(name):
    with session() as db:
        return dict(db.scalar(select(Server).where(Server.name == name)).extra or {}).get("noipv6")


def test_the_job_reaches_the_servers_with_a_node_and_the_new_ones_and_nothing_else(world):
    ran, _ = world
    noipv6.run()
    assert [(h, n, p) for h, n, p in ran] == [("198.51.100.1", "ipv6_off", {}), ("198.51.100.3", "ipv6_off", {})]
    ev = events()
    assert [(lv, ref) for lv, _, _, ref in ev] == [("info", "fr-a"), ("info", "fr-c")] and "Foreign server fr-a: IPv6 is turned off" in ev[0][2]
    assert extra_of("fr-a")["state"] == "off" and extra_of("fr-c")["state"] == "off" and extra_of("fr-b") is None


def test_two_servers_at_most_in_one_run_and_the_next_run_takes_the_rest(world):
    ran, _ = world
    _server("fr-e", "198.51.100.9", age=60)
    noipv6.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1", "198.51.100.3"]

    with session() as db:                                                                     # (the next sample of those two says: no address left)
        for s in db.scalars(select(Server).where(Server.name.in_(["fr-a", "fr-c"]))):
            s.facts = {"ipv6_addrs": 0}

    noipv6.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1", "198.51.100.3", "198.51.100.9"]


def test_a_server_that_was_fine_already_says_nothing(world):
    _, answers = world
    answers["198.51.100.1"] = "IPV6_OFF same"
    answers["198.51.100.3"] = "IPV6_OFF skipped this kernel has no IPv6 switch"
    noipv6.run()
    assert events() == [] and extra_of("fr-a")["state"] == "off" and extra_of("fr-c")["state"] == "skipped"


def test_a_server_that_did_not_take_it_warns_stops_the_run_and_is_left_alone_for_a_day(world):
    ran, answers = world
    answers["198.51.100.1"] = "IPV6_OFF reverted listeners=40/38 xray=1/1 https=000"
    noipv6.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1"]                                        # (the next server waits for the next run)
    ev = events()
    assert len(ev) == 1 and ev[0][0] == "warn" and ev[0][3] == "fr-a" and "could not be turned off" in ev[0][2] and "tries again in a day" in ev[0][2]
    assert extra_of("fr-a")["state"] == "reverted" and "https=000" in extra_of("fr-a")["why"]
    noipv6.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1", "198.51.100.3"]                        # (fr-a is not asked again, fr-c goes)


def test_a_server_that_does_not_answer_does_not_stop_the_next_one(world):
    ran, answers = world
    answers["198.51.100.1"] = SSHError("timeout after 90s")
    noipv6.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1", "198.51.100.3"] and extra_of("fr-a")["state"] == "unreached"
    assert [e[3] for e in events()] == ["fr-c"]


def test_the_owners_skip_list_a_read_only_panel_and_the_doctor_off_touch_nothing(world, monkeypatch):
    from nikatel.services import settings as st

    ran, _ = world
    st.put("noipv6", {"skip": ["fr-a", "fr-c"]})
    noipv6.run()
    assert ran == []
    st.put("noipv6", {"skip": []})
    monkeypatch.setattr(get_settings(), "read_only", True)
    noipv6.run()
    assert ran == []
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "off")
    noipv6.run()
    assert ran == [] and events() == []


def test_a_panel_that_does_not_answer_still_lets_the_new_servers_be_done(world, monkeypatch):
    ran, _ = world

    def down(*a, **k):
        raise RuntimeError("the panel does not answer")

    monkeypatch.setattr(pg_nodes, "placement", down)
    noipv6.run()
    assert [h for h, _, _ in ran] == ["198.51.100.3"]                                         # (fr-a needs its node to be known; fr-c is new)


def test_the_job_is_registered_every_fifteen_minutes():
    from nikatel import main

    assert 'jobs.register("noipv6", noipv6.EVERY, noipv6.run)' in inspect.getsource(main) and noipv6.EVERY == 900


# ------------------------------------------------------------------ the reviewed action and the reading
def test_the_action_is_real_shell_that_writes_the_file_checks_and_puts_everything_back():
    text = ssh.render_action("ipv6_off", {})
    assert "/etc/sysctl.d/99-nikatel-noipv6.conf" in text and "net.ipv6.conf.all.disable_ipv6 = 1" in text and "net.ipv6.conf.lo.disable_ipv6 = 0" in text
    assert "IPV6_OFF changed" in text and "IPV6_OFF reverted" in text and "IPV6_OFF same" in text and "/root/nikatel-ipv6-before-" in text
    assert "sysctl -q -w net.ipv6.conf.all.disable_ipv6=" in text                              # (the old values go back when a check fails)

    if shutil.which("bash"):
        r = subprocess.run(["bash", "-n"], input=text, capture_output=True, text=True, check=False)
        assert r.returncode == 0, r.stderr


def test_the_facts_carry_how_many_global_ipv6_addresses_a_server_holds():
    assert parse_facts(FACTS + "V6=16\n")["ipv6_addrs"] == 16 and parse_facts(FACTS + "V6=0\n")["ipv6_addrs"] == 0
    assert parse_facts(FACTS)["ipv6_addrs"] is None and parse_facts(FACTS + "V6=x\n")["ipv6_addrs"] is None               # (a reading that did not say: nothing is guessed)
    assert any('echo "V6=$(ip -6 addr show scope global' in script for script, _ in ssh.SCRIPTS.values())
