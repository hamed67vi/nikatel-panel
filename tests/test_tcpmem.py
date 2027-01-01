"""Closed connections that a program keeps fill the TCP memory of a server and slow every connection; the Doctor sees it and cures it (2027-01-02: a config slow for hours on three Iran servers).

What is tested: the reading in the facts; the rule (pure) - held by closed connections, really used, no RAM for more; the job - only servers near the mark are asked, one event per cure, a server that says nothing is left alone; the
users' rule waits for the cure instead of changing the tunnel; the reviewed actions are real shell and take numbers only."""
import inspect
import shutil
import subprocess

import pytest
from sqlalchemy import select

from nikatel import main, ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import actions, autopilot, doctor, tcpmem, userq
from nikatel.services.facts import parse_facts
from nikatel.ssh import SSHError

NOW = 1_800_000_000
FACTS = "CPU=100 50 200 120\nNET=0 0 1250000 2500000\nMEM=4000000 1000000 2000000 1500000\nDISK=100000000 40000000\nLOAD=0.5 0.4 0.3 4\nUP=86400\nCONN=12\nHOST=fr1 5.15.0\nTOP=xray 37.5\nABUSE=1234\n"
STUCK = "TCPMEM used=33155 real=520 sockets=780 now=22188,29585,44376 base=22188,29585,44376 ram=503000 avail=190000 holder=backpack-a-kharej.service:117"


def _mem(used=33155):
    return {"tcp_mem": {"used": used, "low": 22188, "press": 29585, "max": 44376}}


def test_the_facts_carry_the_count_and_its_limits():
    assert parse_facts(FACTS + "TCPM=33155 22188 29585 44376\n")["tcp_mem"] == {"used": 33155, "low": 22188, "press": 29585, "max": 44376}

    for bad in ("", "TCPM=\n", "TCPM=5 6\n", "TCPM=a b c d\n"):
        assert parse_facts(FACTS + bad)["tcp_mem"] is None, bad

    assert "TCPM=" in inspect.getsource(ssh)


def test_near_the_mark():
    assert tcpmem.near(_mem()) and tcpmem.near(_mem(23700)) and not tcpmem.near(_mem(20000))
    assert not tcpmem.near({}) and not tcpmem.near(None) and not tcpmem.near({"tcp_mem": None}) and not tcpmem.near({"tcp_mem": {"used": 5, "press": 0}})


def test_closed_connections_raise_the_limits_by_what_they_hold():
    what, limits = tcpmem.plan(tcpmem.parse("noise\n" + STUCK))
    assert what == "held" and limits == (22188 + 48952, 29585 + 48952, 44376 + 48952)
    assert limits[1] * tcpmem.NEAR > 33155                                                       # (and the server is no longer near its mark)


def test_what_is_really_used_or_fine_or_unknown_is_left_alone():
    r = tcpmem.parse(STUCK)
    assert tcpmem.plan({**r, "used": 9000}) == ("fine", None)
    assert tcpmem.plan({**r, "real": 20000}) == ("real", None)
    assert tcpmem.plan({**r, "sockets": 0, "real": 0}) == ("real", None)                         # (`ss` said nothing: nothing is guessed)


def test_the_limits_never_pass_the_ram_there_is_and_are_never_lowered():
    r = tcpmem.parse(STUCK)
    what, limits = tcpmem.plan({**r, "used": 200000, "avail": 400000})
    assert what == "full" and limits[2] == 251500 and limits[0] < limits[1] < limits[2]
    assert tcpmem.plan({**r, "used": 240000, "avail": 400000, "now": (200000, 240000, 251500)}) == ("full", None)
    assert tcpmem.plan({**r, "avail": 60000})[1][2] == 63155                                     # (little RAM is free: half of it at most)
    assert r["holder"] == "backpack-a-kharej.service" and r["closed"] == 117 and tcpmem.parse(STUCK.split(" holder=")[0] + " holder=")["holder"] == ""


def test_an_answer_that_does_not_say_everything_is_an_error():
    for bad in ("", "TCPMEM used=1", STUCK.replace("now=22188,29585,44376", "now=1,2"), STUCK.replace("ram=503000", "ram=0"), STUCK.replace("avail=190000", ""), STUCK.replace("real=520", "real=x")):
        with pytest.raises(ValueError):
            tcpmem.parse(bad)


# ------------------------------------------------------------------ the job
def _server(name, host, role="foreign", online=True, used=33155, extra=None):
    with session() as db:
        s = Server(name=name, host=host, role=role, online=online, enabled=True, facts=_mem(used), extra=extra or {})
        db.add(s)
        db.flush()
        return s.id


@pytest.fixture
def ran(monkeypatch):
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(tcpmem.jobs, "stopping", lambda: False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "move")
    seen, answers = [], {}

    def action(node, name, params=None, timeout=0):
        seen.append((node.host, name, dict(params or {})))
        r = answers.get((node.host, name), STUCK if name == "tcpmem_read" else "TCPMEM raised 71140 78537 93328")

        if isinstance(r, Exception):
            raise r

        return r

    monkeypatch.setattr(tcpmem, "run_action", action)
    return seen, answers


def _extra(sid):
    with session() as db:
        return dict((db.get(Server, sid).extra or {}).get("tcpmem") or {})


def _events():
    with session() as db:
        return [(e.level, e.text) for e in db.scalars(select(Event)) if "TCP memory" in e.text]


def test_only_a_server_near_its_mark_is_asked_and_cured_and_told_once(ran):
    seen, _ = ran
    a = _server("fr-a", "198.51.100.1")
    _server("fr-b", "198.51.100.2", used=300)
    _server("ir-c", "203.0.113.3", role="iran", online=False)
    tcpmem.run()
    assert seen == [("198.51.100.1", "tcpmem_read", {}), ("198.51.100.1", "tcpmem_raise", {"LOW": "71140", "PRESS": "78537", "MAX": "93328"})]
    assert _extra(a)["what"] == "held" and _extra(a)["raised"] is True
    assert len(_events()) == 1 and _events()[0][0] == "info" and "without a restart" in _events()[0][1]


def test_a_count_that_is_real_or_a_server_that_does_not_answer_is_left_alone_for_an_hour(ran):
    seen, answers = ran
    a, b = _server("fr-a", "198.51.100.1"), _server("fr-b", "198.51.100.2")
    answers[("198.51.100.1", "tcpmem_read")] = STUCK.replace("real=520", "real=30000")
    answers[("198.51.100.2", "tcpmem_read")] = SSHError("no answer")
    tcpmem.run()
    tcpmem.run()
    assert [n for _, n, _ in seen] == ["tcpmem_read", "tcpmem_read"] and _events() == []
    assert _extra(a)["what"] == "real" and _extra(b)["what"] == "unreached"


def test_a_limit_the_kernel_refused_is_told(ran):
    _, answers = ran
    a = _server("fr-a", "198.51.100.1")
    answers[("198.51.100.1", "tcpmem_raise")] = "TCPMEM failed"
    tcpmem.run()
    assert _extra(a)["what"] == "failed" and _events()[0][0] == "warn"


def _tunnel(foreign_id, unit="backpack-a-kharej.service"):
    with session() as db:
        ir = Server(name="ir1", host="203.0.113.10", role="iran", online=True)
        db.add(ir)
        db.flush()
        t = Tunnel(name="t1", type="backpack", transport="l3:pck", iran_server_id=ir.id, foreign_server_id=foreign_id, state="up", forwarded_ports=[8000], record={}, detail={"foreign_units": {unit: "active"}})
        db.add(t)
        db.flush()
        return t.id


@pytest.mark.parametrize("may", [True, False])
def test_no_ram_for_a_higher_limit_builds_the_tunnel_again_elsewhere_or_tells_which_service(ran, monkeypatch, may):
    _, answers = ran
    a = _server("fr-a", "198.51.100.1")
    tid = _tunnel(a)
    answers[("198.51.100.1", "tcpmem_read")] = STUCK.replace("used=33155", "used=200000")
    started = []
    monkeypatch.setattr(doctor, "can_move", lambda: may)
    monkeypatch.setattr(autopilot, "quiet_now", lambda: False)
    monkeypatch.setattr(userq, "_facts", lambda t: {"now": 60.0, "rtt": 200.0})
    monkeypatch.setattr(autopilot, "_start", lambda name, fn, *args, **kw: started.append((name, fn, args)))
    tcpmem.run()
    assert _extra(a)["what"] == "full"

    if may:
        assert [(n, f, x[0], x[-1]) for n, f, x in started] == [("t1", userq._move_for_users, tid, True)] and "117 closed" in started[0][2][1]
        assert _events()[0][0] == "info" and "without a cut" in _events()[0][1]
    else:
        assert started == [] and _events()[0][0] == "warn" and "backpack-a-kharej.service needs a restart" in _events()[0][1]


def test_a_service_that_is_no_tunnel_is_not_moved():
    a = _server("fr-a", "198.51.100.1")
    _tunnel(a)
    assert tcpmem.keeper(a, "pg-node.service") is None and tcpmem.keeper(a, "") is None and tcpmem.keeper(a, "backpack-a-kharej.service")[1] == "t1"


def test_nothing_is_touched_when_the_doctor_may_not_act(ran, monkeypatch):
    seen, _ = ran
    _server("fr-a", "198.51.100.1")

    for mode in ("off", "watch"):
        monkeypatch.setattr(actions, "doctor_mode", lambda m=mode: m)
        tcpmem.run()

    monkeypatch.setattr(actions, "doctor_mode", lambda: "move")
    monkeypatch.setattr(get_settings(), "read_only", True)
    tcpmem.run()
    assert seen == []


# ------------------------------------------------------------------ the users' rule
def test_the_tunnel_is_left_alone_while_a_server_waits_for_the_cure_or_was_just_cured():
    a = _server("fr-a", "198.51.100.1")
    b = _server("fr-b", "198.51.100.2", used=300)
    c = _server("fr-c", "198.51.100.3", used=300, extra={"tcpmem": {"what": "held", "raised": True, "at": NOW - 60}})
    d = _server("fr-d", "198.51.100.4", extra={"tcpmem": {"what": "real", "raised": False, "at": NOW - 60}})
    assert tcpmem.hold([b, a], NOW) == "fr-a" and tcpmem.hold([c], NOW) == "fr-c"
    assert tcpmem.hold([b, None], NOW) == "" and tcpmem.hold([d], NOW) == "" and tcpmem.hold([c], NOW + tcpmem.HOLD) == ""
    assert "tcpmem.hold(" in inspect.getsource(userq.retype_for_users)
    assert 'jobs.register("tcpmem"' in inspect.getsource(main)


# ------------------------------------------------------------------ the actions
def test_the_actions_are_valid_shell_and_take_numbers_only():
    assert all(set(ssh.ACTIONS[a][1]) == p for a, p in (("tcpmem_read", set()), ("tcpmem_raise", {"LOW", "PRESS", "MAX"})))
    good = {"LOW": "71140", "PRESS": "78537", "MAX": "93328"}

    with pytest.raises(ValueError):
        ssh.render_action("tcpmem_raise", {**good, "MAX": "1; reboot"})

    if shutil.which("bash"):
        for text in (ssh.render_action("tcpmem_read", {}), ssh.render_action("tcpmem_raise", good)):
            assert subprocess.run(["bash", "-n"], input=text, text=True, capture_output=True, check=False).returncode == 0
