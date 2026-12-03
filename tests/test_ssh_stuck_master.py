"""A shared ssh connection that hangs is taken out of service, so one stuck connection cannot make a healthy server look down (2026-12-02: a tunnel showed «Iran server down» for 56 minutes while the Iran server was up)."""
import subprocess
from types import SimpleNamespace

import pytest

from nikatel import ssh
from nikatel.ssh import Node, SSHError

HOST, JUMP = "203.0.113.9", "203.0.113.7"


@pytest.fixture(autouse=True)
def _clean():
    ssh._VIA.clear()
    ssh.set_jump_provider(None)
    yield
    ssh._VIA.clear()
    ssh.set_jump_provider(None)


def _fake_run(monkeypatch, script_results, stop_rc=0):
    """`subprocess.run` of ssh.py: the commands that run a script (`bash -s`) take their results from the list in turn (an exception is raised, anything else is returned), `-O stop` answers `stop_rc`."""
    seen = {"stops": [], "scripts": 0}
    results = list(script_results)

    def run(cmd, **kw):
        if "-O" in cmd:
            seen["stops"].append(list(cmd))
            return SimpleNamespace(returncode=stop_rc, stdout=b"Stop request sent.\n" if stop_rc == 0 else b"No such file or directory\n")

        seen["scripts"] += 1
        got = results.pop(0)

        if isinstance(got, BaseException):
            raise got

        return got

    monkeypatch.setattr(ssh.subprocess, "run", run)
    return seen


def _done(text="fine\n", rc=0):
    return SimpleNamespace(returncode=rc, stdout=text.encode())


def test_a_timeout_stops_the_shared_connection_and_marks_the_error(monkeypatch):
    seen = _fake_run(monkeypatch, [subprocess.TimeoutExpired("ssh", 1)])

    with pytest.raises(SSHError) as e:
        ssh._exec_once(Node(HOST), "x", 1)

    assert str(e.value).startswith("timeout after") and e.value.stale is True
    assert len(seen["stops"]) == 1
    cmd = seen["stops"][0]
    assert cmd[0] == "ssh" and cmd[-2:] == ["--", f"root@{HOST}"]
    assert cmd[cmd.index("-O") + 1] == "stop"
    assert any(x.startswith("ControlPath=") and "%C" in x for x in cmd)                    # the socket of THIS server (ssh makes the hash itself)


def test_a_timeout_where_no_connection_was_running_is_not_marked(monkeypatch):
    seen = _fake_run(monkeypatch, [subprocess.TimeoutExpired("ssh", 1)], stop_rc=255)

    with pytest.raises(SSHError) as e:
        ssh._exec_once(Node(HOST), "x", 1)

    assert e.value.stale is False and len(seen["stops"]) == 1


def test_a_lost_connection_stops_it_too_but_a_refused_key_does_not(monkeypatch):
    seen = _fake_run(monkeypatch, [_done("Connection reset by 203.0.113.9 port 22\n", 255)])

    with pytest.raises(SSHError) as e:
        ssh._exec_once(Node(HOST), "x", 5)

    assert "ssh connection lost" in str(e.value) and e.value.stale is True and len(seen["stops"]) == 1
    seen = _fake_run(monkeypatch, [_done("root@203.0.113.9: Permission denied (publickey).\n", 255), _done("Host key verification failed.\n", 255), _done("boom\n", 3)])

    for _ in range(3):
        with pytest.raises(SSHError) as e:
            ssh._exec_once(Node(HOST), "x", 5)

        assert e.value.stale is False

    assert seen["stops"] == []


def test_without_multiplexing_nothing_is_stopped(monkeypatch):
    monkeypatch.setattr(ssh, "get_settings", lambda: SimpleNamespace(ssh_multiplex=False))
    monkeypatch.setattr(ssh.subprocess, "run", lambda *a, **k: pytest.fail("nothing may run"))
    assert ssh._control_stop(Node(HOST), Node(JUMP)) is False


@pytest.mark.parametrize("boom", [FileNotFoundError("ssh"), subprocess.TimeoutExpired("ssh", 8), OSError("denied")])
def test_stopping_never_raises(monkeypatch, boom):
    def run(*a, **k):
        raise boom

    monkeypatch.setattr(ssh.subprocess, "run", run)
    assert ssh._control_stop(Node(HOST)) is False


def test_the_connection_of_a_jump_hop_is_stopped_as_well(monkeypatch):
    seen = _fake_run(monkeypatch, [])
    assert ssh._control_stop(Node(HOST), Node(JUMP)) is True
    assert len(seen["stops"]) == 2
    hop = seen["stops"][1]
    assert hop[-2:] == ["--", f"root@{JUMP}"] and f"ControlPath={ssh._jump_socket(Node(JUMP))}" in hop and hop[hop.index("-O") + 1] == "stop"


def test_the_jump_socket_is_the_one_the_proxy_option_uses():
    jump = Node(JUMP, "root", 2222)
    assert str(ssh._jump_socket(jump)) in ssh._proxy_option(jump)[1] and str(ssh._jump_socket(jump)).endswith("j-203.0.113.7-2222")


def _exec_once_fake(monkeypatch, plan):
    """`_exec_once` of the panel, by the plan: a list of results per call (an SSHError is raised); the calls are recorded as (jump host, timeout)."""
    calls, plan = [], list(plan)

    def once(node, script, timeout, j=None):
        calls.append((j.host if j else None, timeout))
        got = plan.pop(0)

        if isinstance(got, SSHError):
            raise got

        return got

    monkeypatch.setattr(ssh, "_exec_once", once)
    return calls


def _stuck(msg="timeout after 35s"):
    err = SSHError(msg)
    err.stale = True
    return err


def test_a_stuck_connection_is_replaced_and_the_command_runs_on_the_fresh_one_before_any_detour(monkeypatch):
    calls = _exec_once_fake(monkeypatch, [_stuck(), "OK"])
    asked = []
    ssh.set_jump_provider(lambda n: asked.append(n) or [Node(JUMP)])
    assert ssh._exec(Node(HOST), "x", 35) == "OK"
    assert calls == [(None, 35), (None, 35)] and asked == [] and ssh.via_of(HOST) == ""          # no jump asked, none remembered: the server was fine


def test_when_the_fresh_connection_fails_too_the_detour_is_taken_as_before(monkeypatch):
    calls = _exec_once_fake(monkeypatch, [_stuck(), SSHError("timeout after 35s"), "OK"])
    ssh.set_jump_provider(lambda n: [Node(JUMP)])
    assert ssh._exec(Node(HOST), "x", 35) == "OK"
    assert calls == [(None, 35), (None, 35), (JUMP, 35)] and ssh.via_of(HOST) == JUMP


def test_a_timeout_with_no_connection_to_replace_goes_straight_to_the_detour(monkeypatch):
    calls = _exec_once_fake(monkeypatch, [SSHError("timeout after 35s"), "OK"])
    ssh.set_jump_provider(lambda n: [Node(JUMP)])
    assert ssh._exec(Node(HOST), "x", 35) == "OK" and calls == [(None, 35), (JUMP, 35)]


def test_a_script_error_on_the_fresh_connection_is_raised_not_detoured(monkeypatch):
    calls = _exec_once_fake(monkeypatch, [_stuck(), SSHError("exit 1", 1)])
    ssh.set_jump_provider(lambda n: [Node(JUMP)])

    with pytest.raises(SSHError, match="exit 1"):
        ssh._exec(Node(HOST), "x", 35)

    assert calls == [(None, 35), (None, 35)]


def test_without_jump_servers_the_last_error_is_raised(monkeypatch):
    _exec_once_fake(monkeypatch, [_stuck(), _stuck("timeout after 35s")])

    with pytest.raises(SSHError, match="timeout"):
        ssh._exec(Node(HOST), "x", 35)


def test_end_to_end_a_hung_connection_costs_one_time_out_and_the_next_try_works(monkeypatch):
    seen = _fake_run(monkeypatch, [subprocess.TimeoutExpired("ssh", 35), _done("up 67 days\n")])
    assert ssh._exec(Node(HOST), "uptime", 35) == "up 67 days\n"
    assert seen["scripts"] == 2 and len(seen["stops"]) == 1