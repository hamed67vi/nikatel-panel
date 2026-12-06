"""Abuse rules and key-only SSH on every new foreign server, by the Doctor (the owner, 2026-12-06: "Abuse rules and key-only SSH on every new server - add this too").

What is tested: the rule (pure) for both steps; the job - one step on one server per run, the cool-downs, nothing while the Doctor is off or the panel is read-only, the wait for the owner's key; the Abuse step
(the tunnels are looked at afterwards and the rules come off when one is down); the key-only protocol step by step with fakes (the new login, the password probe, the tunnels, the confirmation, the put-back in
every failure); the three reviewed actions are real shell (`bash -n`); the login helpers; the reading in the facts; the API and its settings; the job is registered."""
import inspect
import shutil
import subprocess
import time

import pytest
from sqlalchemy import select

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import actions, hardening, nodes, noipv6, pg_nodes
from nikatel.services import settings as st
from nikatel.services.facts import parse_facts
from nikatel.ssh import SSHError

NOW = 1_800_000_000
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItestkeytestkeytestkeytestkey0000 owner@pc"
FACTS = "CPU=100 50 200 120\nNET=0 0 1250000 2500000\nMEM=4000000 1000000 2000000 1500000\nDISK=100000000 40000000\nLOAD=0.5 0.4 0.3 4\nUP=86400\nCONN=12\nHOST=fr1 5.15.0\nTOP=xray 37.5\nABUSE=1234\n"


def srv(**kw):
    s = {"id": 1, "name": "fr-a", "role": "foreign", "enabled": True, "online": True, "ssh_user": "root", "ssh_port": 22, "host": "198.51.100.1", "created_at": NOW - 10 * 86400,
         "facts": {"abuse_rules": 0, "pwauth": "yes"}, "extra": {}}
    s.update(kw)
    return s


# ------------------------------------------------------------------ the rule (pure)
def test_a_foreign_server_with_a_node_or_a_new_one_is_looked_after_and_nothing_else():
    assert hardening.applies(srv(), True, NOW) and not hardening.applies(srv(), False, NOW)
    assert hardening.applies(srv(created_at=NOW - 3600), False, NOW) and not hardening.applies(srv(created_at=NOW - hardening.YOUNG - 5), False, NOW)
    assert not hardening.applies(srv(role="iran"), True, NOW) and not hardening.applies(srv(enabled=False), True, NOW) and not hardening.applies(srv(online=None), True, NOW)
    assert not hardening.applies(srv(), True, NOW, skip=["fr-a"]) and not hardening.applies(srv(), True, NOW, skip=["1"]) and hardening.applies(srv(), True, NOW, skip=["other", "2"])


def test_the_abuse_step_is_due_when_the_server_holds_no_rule_and_the_key_step_when_it_still_takes_a_password():
    assert hardening.due("abuse", srv(), NOW) and not hardening.due("abuse", srv(facts={"abuse_rules": 25}), NOW)

    for facts in ({}, {"abuse_rules": None}, {"abuse_rules": True}, {"abuse_rules": "0"}):
        assert not hardening.due("abuse", srv(facts=facts), NOW), facts

    assert hardening.due("keyonly", srv(), NOW) and not hardening.due("keyonly", srv(facts={"pwauth": "no"}), NOW) and not hardening.due("keyonly", srv(facts={}), NOW)
    assert not hardening.due("keyonly", srv(ssh_user="ubuntu"), NOW)                           # (a login that is not root: nothing to be sure of)
    assert not hardening.due("other", srv(), NOW)


def test_a_step_that_failed_waits_a_day_and_one_that_was_put_back_a_week():
    for state in ("failed", "unreached", "skipped"):
        assert not hardening.due("abuse", srv(extra={"guard": {"abuse": {"state": state, "at": NOW - 3600}}}), NOW)
        assert hardening.due("abuse", srv(extra={"guard": {"abuse": {"state": state, "at": NOW - hardening.RETRY_AFTER - 5}}}), NOW)

    assert not hardening.due("keyonly", srv(extra={"guard": {"keyonly": {"state": "reverted", "at": NOW - 3 * 86400}}}), NOW)
    assert hardening.due("keyonly", srv(extra={"guard": {"keyonly": {"state": "reverted", "at": NOW - hardening.RETRY_REVERTED - 5}}}), NOW)
    assert hardening.due("keyonly", srv(extra={"guard": {"keyonly": {"state": "waiting", "at": NOW - 5}}}), NOW)       # (waiting for a key is no failure)


# ------------------------------------------------------------------ the job
def _server(name, host, role="foreign", online=True, enabled=True, abuse=0, pw="yes", age=10 * 86400, ssh_user="root"):
    with session() as db:
        s = Server(name=name, host=host, role=role, online=online, enabled=enabled, ssh_user=ssh_user, facts={"abuse_rules": abuse, "pwauth": pw}, created_at=int(time.time()) - age)
        db.add(s)
        db.flush()
        return s.id


def _set_facts(name, **facts):
    with session() as db:
        s = db.scalar(select(Server).where(Server.name == name))
        s.facts = {**s.facts, **facts}


def events():
    with session() as db:
        return [(e.level, e.domain, e.text, e.ref) for e in db.scalars(select(Event))]


def guard(name, step):
    with session() as db:
        return (dict(db.scalar(select(Server).where(Server.name == name)).extra or {}).get("guard") or {}).get(step)


@pytest.fixture
def world(monkeypatch):
    fr_a = _server("fr-a", "198.51.100.1")                                      # a node: due for both
    _server("fr-b", "198.51.100.2")                                             # old, no node: not looked after
    _server("fr-c", "198.51.100.3", age=3600, abuse=25)                         # new: only the key step
    _server("ir-d", "203.0.113.4", role="iran")
    _server("fr-off", "198.51.100.5", online=False)
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(hardening.jobs, "stopping", lambda: False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "fix")
    monkeypatch.setattr(pg_nodes, "placement", lambda *a, **k: ({fr_a: [{"name": "n"}]}, []))
    st.put("hardening", {"owner_keys": [KEY]})
    calls, answers = [], {}

    def abuse(s):
        calls.append(("abuse", s["name"]))
        return answers.get(("abuse", s["name"]), ("on", ""))

    def keyonly(s, keys):
        calls.append(("keyonly", s["name"], list(keys)))
        return answers.get(("keyonly", s["name"]), ("on", ""))

    monkeypatch.setattr(hardening, "_do_abuse", abuse)
    monkeypatch.setattr(hardening, "_do_keyonly", keyonly)
    return calls, answers


def test_one_step_on_one_server_per_run_in_the_order_abuse_then_key(world):
    calls, _ = world
    hardening.run()
    assert calls == [("abuse", "fr-a")]
    _set_facts("fr-a", abuse_rules=25)                                                      # (the next sample of the server)
    hardening.run()
    assert calls[-1] == ("keyonly", "fr-a", [KEY])
    _set_facts("fr-a", pwauth="no")
    hardening.run()
    assert calls[-1] == ("keyonly", "fr-c", [KEY]) and len(calls) == 3                      # (the new server: its Abuse rules are there already)
    _set_facts("fr-c", pwauth="no")
    hardening.run()
    assert len(calls) == 3                                                                  # (everything is on: nothing to do)
    assert guard("fr-a", "abuse")["state"] == "on" and guard("fr-a", "keyonly")["state"] == "on"


def test_the_key_step_tells_the_owner_once_and_waits_while_no_key_is_set(world):
    calls, _ = world
    st.put("hardening", {"owner_keys": []})
    _set_facts("fr-a", abuse_rules=25)
    hardening.run()
    hardening.run()
    assert [c[0] for c in calls] == []
    ev = [e for e in events() if "waits for your public key" in e[2]]
    assert len(ev) == 2 and {e[3] for e in ev} == {"fr-a", "fr-c"}                          # (one event per server, not one per run)
    assert guard("fr-a", "keyonly")["state"] == "waiting"
    st.put("hardening", {"owner_keys": [KEY]})
    hardening.run()
    assert calls == [("keyonly", "fr-a", [KEY])]


def test_a_put_back_is_warned_and_left_alone_for_a_week_and_a_failure_for_a_day(world):
    calls, answers = world
    answers[("abuse", "fr-a")] = ("reverted", "tunnel(s) [5] were not up after the rules were put on; the rules were taken off again")
    hardening.run()
    ev = events()
    assert len(ev) == 1 and ev[0][0] == "warn" and "Abuse rules could not be put on" in ev[0][2] and "tries again in a week" in ev[0][2]
    hardening.run()
    assert calls[-1] == ("keyonly", "fr-a", [KEY])                                          # (the abuse step is not asked again: the key step goes)
    answers[("keyonly", "fr-a")] = ("failed", "KEYONLY failed sshd -t refused the file")
    _set_facts("fr-a", pwauth="yes")
    hardening.run()
    assert "tries again in a day" in events()[-1][2] and guard("fr-a", "keyonly")["state"] == "failed"


def test_a_key_only_server_is_told_to_the_owner(world):
    _set_facts("fr-a", abuse_rules=25)
    hardening.run()
    ev = events()
    assert ev[-1][0] == "info" and "the password login is turned off" in ev[-1][2] and "ten minutes" in ev[-1][2]


def test_a_read_only_panel_and_the_doctor_off_touch_nothing(world, monkeypatch):
    calls, _ = world
    monkeypatch.setattr(get_settings(), "read_only", True)
    hardening.run()
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "off")
    hardening.run()
    assert calls == [] and events() == []
    st.put("hardening", {"skip": ["fr-a", "3"]})
    monkeypatch.setattr(actions, "doctor_mode", lambda: "fix")
    hardening.run()
    assert [c[1] for c in calls] == ["fr-c"] or calls == []                                  # (fr-a skipped by name, fr-c by id when it has that id)


# ------------------------------------------------------------------ the Abuse step
@pytest.fixture
def abuse_world(monkeypatch):
    sid = _server("fr-x", "198.51.100.9")

    with session() as db:
        ir = Server(name="ir-x", host="203.0.113.9", role="iran")
        db.add(ir)
        db.flush()
        db.add_all([Tunnel(name="t-up", type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=sid, state="up", enabled=True, forwarded_ports=[8075]),
                    Tunnel(name="t-down", type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=sid, state="down", enabled=True, forwarded_ports=[8076])])

    monkeypatch.setattr(hardening.time, "sleep", lambda s: None)
    log = []
    monkeypatch.setattr(nodes, "abuse", lambda i, action, say=None: log.append(action) or {"installed": action == "install"})
    monkeypatch.setattr(hardening, "_resample", lambda i: True)
    return sid, log


def test_the_abuse_rules_stay_when_the_tunnels_that_were_up_are_still_up(abuse_world):
    sid, log = abuse_world
    assert hardening._do_abuse({"id": sid, "name": "fr-x"}) == ("on", "") and log == ["install"]


def test_the_abuse_rules_come_off_when_a_tunnel_that_was_up_is_not_and_when_the_server_does_not_answer(abuse_world, monkeypatch):
    sid, log = abuse_world
    states = iter([{1: "up", 2: "down"}, {1: "down", 2: "down"}])
    monkeypatch.setattr(hardening, "_tunnel_states", lambda i: next(states))
    state, why = hardening._do_abuse({"id": sid, "name": "fr-x"})
    assert state == "reverted" and "tunnel(s) [1] were not up" in why and log == ["install", "remove"]
    log.clear()
    monkeypatch.setattr(hardening, "_resample", lambda i: False)
    monkeypatch.setattr(hardening, "_tunnel_states", lambda i: {})
    state, why = hardening._do_abuse({"id": sid, "name": "fr-x"})
    assert state == "reverted" and "did not answer" in why and log == ["install", "remove"]


def test_an_install_that_fails_is_a_failure_and_nothing_is_taken_off(abuse_world, monkeypatch):
    sid, log = abuse_world

    def boom(i, action, say=None):
        raise RuntimeError("Abuse-Defender did not finish: no route to github")

    monkeypatch.setattr(nodes, "abuse", boom)
    state, why = hardening._do_abuse({"id": sid, "name": "fr-x"})
    assert state == "failed" and "no route to github" in why and log == []


# ------------------------------------------------------------------ the key-only protocol
@pytest.fixture
def key_world(monkeypatch):
    s = {"id": 5, "name": "fr-k", "host": "198.51.100.50", "ssh_user": "root", "ssh_port": 22}
    ran, logins = [], []
    answers = {"add_pubkey": "ADDED", "sshkey_apply": "...\nKEYONLY applied", "sshkey_confirm": "KEYONLY confirmed", "sshkey_revert": "KEYONLY reverted passwordauthentication yes"}
    monkeypatch.setattr(hardening.time, "sleep", lambda s_: None)
    monkeypatch.setattr(hardening, "_resample", lambda i: True)
    monkeypatch.setattr(hardening, "_tunnel_states", lambda i: {1: "up"})
    monkeypatch.setattr(ssh, "_VIA", {})

    def action(node, name, params=None, timeout=0):
        ran.append(name)
        a = answers[name]

        if isinstance(a, Exception):
            raise a

        return a

    def fresh(node, password=False, timeout=30):
        logins.append("password" if password else "key")
        r = answers.get("login_password" if password else "login_key", (True, "") if not password else (False, "Authentications that can continue: publickey"))

        if isinstance(r, list):
            r = r.pop(0)

        return r

    monkeypatch.setattr(hardening, "run_action", action)
    monkeypatch.setattr(ssh, "fresh_login", fresh)
    return s, ran, logins, answers


def test_a_server_goes_key_only_only_after_every_check_holds_and_the_timer_is_stopped(key_world):
    s, ran, logins, _ = key_world
    assert hardening._do_keyonly(s, [KEY]) == ("on", "")
    assert ran == ["add_pubkey", "sshkey_apply", "sshkey_confirm"] and logins == ["key", "key", "password"]          # (a login before, a NEW one after, the password probe)


def test_a_password_that_is_still_offered_puts_the_old_setting_back_at_once(key_world):
    s, ran, _, answers = key_world
    answers["login_password"] = (False, "Authentications that can continue: publickey,password")
    state, why = hardening._do_keyonly(s, [KEY])
    assert state == "reverted" and "password is still offered" in why and ran == ["add_pubkey", "sshkey_apply", "sshkey_revert"]


def test_a_new_login_that_fails_after_the_change_puts_it_back(key_world):
    s, ran, _, answers = key_world
    answers["login_key"] = [(True, ""), (False, "Permission denied (publickey)")]
    state, why = hardening._do_keyonly(s, [KEY])
    assert state == "reverted" and "NEW login" in why and ran[-1] == "sshkey_revert" and "sshkey_confirm" not in ran


def test_a_tunnel_that_goes_down_or_a_server_that_cannot_be_read_puts_it_back(key_world, monkeypatch):
    s, ran, _, _ = key_world
    states = iter([{1: "up"}, {1: "down"}])
    monkeypatch.setattr(hardening, "_tunnel_states", lambda i: next(states))
    state, why = hardening._do_keyonly(s, [KEY])
    assert state == "reverted" and "tunnel(s) [1] were not up" in why and ran[-1] == "sshkey_revert"
    ran.clear()
    monkeypatch.setattr(hardening, "_resample", lambda i: False)
    monkeypatch.setattr(hardening, "_tunnel_states", lambda i: {1: "up"})
    state, why = hardening._do_keyonly(s, [KEY])
    assert state == "reverted" and "could not read the server" in why and ran[-1] == "sshkey_revert"


def test_a_server_that_does_not_confirm_is_put_back_and_the_timer_is_the_last_resort(key_world):
    s, ran, _, answers = key_world
    answers["sshkey_confirm"] = SSHError("timeout after 30s")
    answers["sshkey_revert"] = SSHError("timeout after 30s")                                # (even the put-back cannot reach it: the ten-minute timer on the server does it)
    state, why = hardening._do_keyonly(s, [KEY])
    assert state == "reverted" and "revert timer could not be stopped" in why and ran[-2:] == ["sshkey_confirm", "sshkey_revert"]


def test_nothing_is_changed_when_the_panel_cannot_log_in_itself_first_or_reaches_the_server_through_a_jump(key_world, monkeypatch):
    s, ran, _, answers = key_world
    answers["login_key"] = (False, "Connection refused")
    state, why = hardening._do_keyonly(s, [KEY])
    assert state == "failed" and "does not work now" in why and ran == []
    answers["login_key"] = (True, "")
    monkeypatch.setattr(ssh, "_VIA", {"198.51.100.50": ("203.0.113.1", time.time() + 100)})
    assert hardening._do_keyonly(s, [KEY]) == ("skipped", "the panel reaches this server through a jump") and ran == []


def test_the_answers_of_the_server_that_are_not_applied_are_kept_as_they_are(key_world):
    s, ran, _, answers = key_world
    answers["sshkey_apply"] = "KEYONLY same"
    assert hardening._do_keyonly(s, [KEY]) == ("on", "") and ran == ["add_pubkey", "sshkey_apply"]
    ran.clear()
    answers["sshkey_apply"] = "KEYONLY skipped no sshd_config.d here"
    assert hardening._do_keyonly(s, [KEY]) == ("skipped", "KEYONLY skipped no sshd_config.d here")
    answers["sshkey_apply"] = "KEYONLY failed sshd -t refused the file"
    assert hardening._do_keyonly(s, [KEY])[0] == "failed"
    answers["sshkey_apply"] = SSHError("timeout after 60s")
    assert hardening._do_keyonly(s, [KEY])[0] == "unreached"


# ------------------------------------------------------------------ the reviewed actions, the login helpers and the reading
def test_the_three_actions_are_real_shell_with_a_revert_timer_a_check_and_a_put_back():
    apply = ssh.render_action("sshkey_apply", {})
    assert "00-0-nikatel-keyonly.conf" in apply and "systemd-run --unit=nikatel-ssh-revert --on-active=600" in apply and "sshd -t" in apply and "KEYONLY applied" in apply
    assert "PasswordAuthentication no" in apply and "PermitRootLogin prohibit-password" in apply and apply.index("systemd-run") < apply.index("PasswordAuthentication no")          # (the timer is set BEFORE the file is written)
    assert "KEYONLY confirmed" in ssh.render_action("sshkey_confirm", {}) and "nikatel-ssh-revert.timer" in ssh.render_action("sshkey_confirm", {})
    assert "KEYONLY reverted" in ssh.render_action("sshkey_revert", {}) and "rm -f" in ssh.render_action("sshkey_revert", {})

    if shutil.which("bash"):
        for name in ("sshkey_apply", "sshkey_confirm", "sshkey_revert"):
            r = subprocess.run(["bash", "-n"], input=ssh.render_action(name, {}), capture_output=True, text=True, check=False)
            assert r.returncode == 0, (name, r.stderr)


def test_the_methods_a_server_still_offers_are_read_from_the_output_of_a_failed_login():
    assert ssh.auth_methods("debug1: Authentications that can continue: publickey,password\nPermission denied") == ["publickey", "password"]
    assert ssh.auth_methods("debug1: Authentications that can continue: publickey,keyboard-interactive\n...\ndebug1: Authentications that can continue: publickey\n") == ["publickey"]
    assert ssh.auth_methods("") == [] and ssh.auth_methods(None) == []


def test_a_fresh_login_does_not_share_the_connection_of_the_panel(monkeypatch):
    seen = []

    class R:
        returncode = 255
        stderr = "debug1: Authentications that can continue: publickey\nPermission denied (publickey)."
        stdout = ""

    monkeypatch.setattr(ssh.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or R())
    ok, text = ssh.fresh_login(ssh.Node("198.51.100.7", "root", 2222), password=True)
    assert ok is False and "Authentications that can continue: publickey" in text
    cmd = seen[0]
    assert "ControlPath=none" in cmd and "ControlMaster=no" in cmd and "BatchMode=yes" in cmd and "PubkeyAuthentication=no" in cmd and "-v" in cmd and cmd[cmd.index("-p") + 1] == "2222" and cmd[-1] == "true"
    ssh.fresh_login(ssh.Node("198.51.100.7", "root", 22))
    assert "-i" in seen[1] and "PubkeyAuthentication=no" not in seen[1] and "ControlPath=none" in seen[1]


def test_the_facts_carry_whether_the_server_takes_a_password():
    assert parse_facts(FACTS + "PWAUTH=yes\n")["pwauth"] == "yes" and parse_facts(FACTS + "PWAUTH=No\n")["pwauth"] == "no"
    assert parse_facts(FACTS)["pwauth"] is None and parse_facts(FACTS + "PWAUTH=\n")["pwauth"] is None and parse_facts(FACTS + "PWAUTH=maybe\n")["pwauth"] is None
    assert any('echo "PWAUTH=$(sshd -T' in script for script, _ in ssh.SCRIPTS.values())


def test_the_ipv6_step_also_takes_a_skip_list_of_ids_written_as_text():
    s = {"id": 3, "name": "fr-q", "role": "foreign", "enabled": True, "online": True, "created_at": NOW, "facts": {"ipv6_addrs": 1}, "extra": {}}
    assert not noipv6.wanted(s, True, NOW, skip=["3"]) and not noipv6.wanted(s, True, NOW, skip=[3]) and noipv6.wanted(s, True, NOW, skip=["4"])


# ------------------------------------------------------------------ the API and the job
def test_the_api_shows_every_foreign_server_and_keeps_the_settings(client):
    _server("fr-a", "198.51.100.1", abuse=25, pw="no")
    _server("ir-d", "203.0.113.4", role="iran")
    r = client.get("/api/hardening")
    assert r.status_code == 200
    d = r.json()
    assert [x["name"] for x in d["servers"]] == ["fr-a"] and d["servers"][0]["abuse"]["state"] == "on" and d["servers"][0]["keyonly"]["state"] == "on" and d["servers"][0]["ipv6"]["state"] == "unknown"
    assert d["skip"] == [] and d["owner_keys"] == [] and d["ipv6_skip"] == []
    r = client.put("/api/hardening", json={"skip": ["fr-a"], "owner_keys": [KEY], "ipv6_skip": ["fr-a", "7"]})
    assert r.status_code == 200 and r.json()["skip"] == ["fr-a"] and r.json()["owner_keys"] == [KEY]
    d = client.get("/api/hardening").json()
    assert d["skip"] == ["fr-a"] and d["ipv6_skip"] == ["fr-a", "7"] and d["servers"][0]["looked_after"] is False
    assert client.put("/api/hardening", json={"skip": []}).json()["owner_keys"] == [KEY]                    # (only what is sent changes)


def test_the_api_refuses_what_is_not_a_public_key_or_a_server_name(client):
    private = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"                                          # (what must never be accepted as an owner key; written in two pieces for the secrets check of the repo)

    for body in ({"owner_keys": ["ssh-ed25519 short"]}, {"owner_keys": [private]}, {"owner_keys": ["ecdsa-sha2-nistp256 AAAAC3NzaC1lZDI1NTE5AAAAItestkeytestkey0000"]}, {"skip": ["a;b"]}, {"ipv6_skip": ["x" * 80]}):
        r = client.put("/api/hardening", json=body)
        assert r.status_code == 400, body

    assert client.get("/api/hardening").json()["owner_keys"] == []


def test_the_job_is_registered_every_fifteen_minutes():
    from nikatel import main

    assert 'jobs.register("hardening", hardening.EVERY, hardening.run)' in inspect.getsource(main) and hardening.EVERY == 900
