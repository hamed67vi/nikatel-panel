"""DNS is encrypted on every exit server by the Doctor itself, and the Doctor knows what to do when it hits a problem (the owner, 2026-12-07: "encrypt DNS - but the Doctor must know what to do when it hits a problem,
it must be able to do everything itself").

What is tested: the rule (pure) - which server gets what (apply, heal, remove, watch, nothing), the cool-downs, the escalation; the job - one apply per run, heals before it, a run that stops at the first failure and
the six-hour pause after it, the heal that fails twice and turns into a removal, the put-back when a tunnel is down after the change, one event per change, nothing while the Doctor is off / the panel is read-only /
the setting says so; the reviewed action is real shell for all three modes (`bash -n`) and its guard is real Python that is run here (the decision of when to take the redirect off and put it back on, the DNS
client against a fake resolver); the reading in the facts; the API and its settings; the job is registered."""
import inspect
import shutil
import socket
import struct
import subprocess
import threading
import types

import pytest
from sqlalchemy import select

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server
from nikatel.services import actions, dnsenc, pg_nodes
from nikatel.services import settings as st
from nikatel.services.facts import parse_facts
from nikatel.ssh import SSHError

NOW = 1_800_000_000
FACTS = "CPU=100 50 200 120\nNET=0 0 1250000 2500000\nMEM=4000000 1000000 2000000 1500000\nDISK=100000000 40000000\nLOAD=0.5 0.4 0.3 4\nUP=86400\nCONN=12\nHOST=fr1 5.15.0\nTOP=xray 37.5\nABUSE=1234\n"
APPLIED = "DNSENC applied upstreams=4 threads=1 lat_ms=40 listeners=40/41 xray=1/1"


def srv(**kw):
    s = {"id": 1, "name": "fr-a", "role": "foreign", "enabled": True, "online": True, "ssh_user": "root", "ssh_port": 22, "host": "198.51.100.1", "created_at": NOW - 10 * 86400,
         "facts": {"dnsenc": "none"}, "extra": {}}
    s.update(kw)
    return s


def with_note(**note):
    return {"dnsenc": note}


# ------------------------------------------------------------------ the rule (pure)
def test_a_server_with_no_encrypted_dns_gets_it_and_one_that_has_it_gets_nothing():
    assert dnsenc.plan(srv(), True, NOW) == "apply"
    assert dnsenc.plan(srv(facts={"dnsenc": "on"}), True, NOW) is None
    assert dnsenc.plan(srv(), False, NOW) is None                                              # (a web server, a test box)
    assert dnsenc.plan(srv(created_at=NOW - 3600), False, NOW) == "apply"                      # (a NEW server: its node comes after it)


def test_a_server_that_is_not_looked_after_or_has_no_reading_is_left_alone():
    assert dnsenc.plan(srv(role="iran"), True, NOW) is None and dnsenc.plan(srv(enabled=False), True, NOW) is None
    assert dnsenc.plan(srv(online=False), True, NOW) is None and dnsenc.plan(srv(), True, NOW, skip=["fr-a"]) is None and dnsenc.plan(srv(), True, NOW, skip=["1"]) is None

    for facts in ({}, {"dnsenc": None}, {"dnsenc": "maybe"}, {"dnsenc": True}):
        assert dnsenc.plan(srv(facts=facts), True, NOW) is None, facts                          # (no reading yet, or one that says nothing true: nothing is guessed)


def test_a_server_that_went_wrong_waits_the_time_of_that_kind_of_trouble():
    for state, wait in (("failed", 86400), ("unreached", 86400), ("skipped", 86400), ("reverted", 7 * 86400), ("blocked", 7 * 86400), ("removed", 7 * 86400)):
        assert dnsenc.plan(srv(extra=with_note(state=state, at=NOW - wait + 60)), True, NOW) is None, state
        assert dnsenc.plan(srv(extra=with_note(state=state, at=NOW - wait - 60)), True, NOW) == "apply", state

    assert dnsenc.plan(srv(extra=with_note(state="on", at=NOW - 60)), True, NOW) == "apply"      # (it was on, the server is plain again: rebuilt, or taken out by hand)


def test_a_newer_recipe_is_put_on_a_server_that_runs_an_older_one():
    assert dnsenc.plan(srv(facts={"dnsenc": "on"}, extra=with_note(state="on", rev="aaaa1111")), True, NOW, want_rev="bbbb2222") == "apply"
    assert dnsenc.plan(srv(facts={"dnsenc": "on"}, extra=with_note(state="on", rev="bbbb2222")), True, NOW, want_rev="bbbb2222") is None
    assert dnsenc.plan(srv(facts={"dnsenc": "on"}), True, NOW, want_rev="bbbb2222") == "apply"          # (done by hand before the Doctor knew it: the action answers "same" and the revision is kept)
    assert dnsenc.plan(srv(facts={"dnsenc": "on"}, extra=with_note(state="failed", at=NOW - 60)), True, NOW, want_rev="bbbb2222") is None


def test_a_redirect_that_is_off_is_watched_first_then_healed_and_down_or_blocked_is_healed_at_once():
    assert dnsenc.plan(srv(facts={"dnsenc": "open"}), True, NOW) == "watch"                     # (the guard opens it for a moment on a hiccup: look again before touching anything)
    assert dnsenc.plan(srv(facts={"dnsenc": "open"}, extra=with_note(open_since=NOW - 100)), True, NOW) is None
    assert dnsenc.plan(srv(facts={"dnsenc": "open"}, extra=with_note(open_since=NOW - 900)), True, NOW) == "heal"
    assert dnsenc.plan(srv(facts={"dnsenc": "down"}), True, NOW) == "heal" and dnsenc.plan(srv(facts={"dnsenc": "blocked"}), True, NOW) == "heal"


def test_a_heal_that_failed_twice_or_a_third_heal_in_a_day_turns_into_a_removal():
    assert dnsenc.plan(srv(facts={"dnsenc": "down"}, extra=with_note(heal_fails=1)), True, NOW) == "heal"
    assert dnsenc.plan(srv(facts={"dnsenc": "down"}, extra=with_note(heal_fails=2)), True, NOW) == "remove"
    assert dnsenc.plan(srv(facts={"dnsenc": "blocked"}, extra=with_note(heals=[NOW - 3 * 3600, NOW - 2 * 3600, NOW - 3600])), True, NOW) == "remove"
    assert dnsenc.plan(srv(facts={"dnsenc": "blocked"}, extra=with_note(heals=[NOW - 90000, NOW - 2 * 3600, NOW - 3600])), True, NOW) == "heal"      # (the old one is older than a day)


def test_nothing_new_starts_for_six_hours_after_a_failure_or_a_put_back_anywhere():
    bad = srv(id=2, extra=with_note(state="reverted", at=NOW - 3600))
    assert dnsenc.paused([srv(), bad], NOW) and not dnsenc.paused([srv(), srv(id=3, extra=with_note(state="blocked", at=NOW - 60))], NOW)
    assert not dnsenc.paused([srv(id=2, extra=with_note(state="failed", at=NOW - dnsenc.PAUSE_AFTER_FAIL - 5))], NOW)


# ------------------------------------------------------------------ the job
def _server(name, host, role="foreign", online=True, enabled=True, dns="none", age=10 * 86400, extra=None):
    import time

    with session() as db:
        s = Server(name=name, host=host, role=role, online=online, enabled=enabled, facts={} if dns is None else {"dnsenc": dns}, extra=extra or {}, created_at=int(time.time()) - age)
        db.add(s)
        db.flush()
        return s.id


@pytest.fixture
def world(monkeypatch):
    fr_a = _server("fr-a", "198.51.100.1")                                       # a node, no encryption: due
    _server("fr-b", "198.51.100.2")                                              # old, no node: not
    _server("fr-c", "198.51.100.3", age=3600)                                    # new: due (after fr-a)
    _server("ir-d", "203.0.113.4", role="iran")
    _server("fr-off", "198.51.100.5", online=False)
    _server("fr-on", "198.51.100.6", dns="on", age=3600, extra={"dnsenc": {"state": "on", "rev": "rev00001"}})            # (on, with the current recipe: nothing to do)
    _server("fr-none", "198.51.100.8", dns=None, age=3600)
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(dnsenc.jobs, "stopping", lambda: False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "fix")
    monkeypatch.setattr(pg_nodes, "placement", lambda *args, **kw: ({fr_a: [{"name": "n"}]}, []))
    monkeypatch.setattr(dnsenc.time, "sleep", lambda s: None)
    monkeypatch.setattr(dnsenc, "rev", lambda: "rev00001")
    monkeypatch.setattr(dnsenc, "_resample", lambda server_id: True)
    ran, answers = [], {}

    def action(node, name, params=None, timeout=0):
        mode = (params or {}).get("MODE")
        ran.append((node.host, name, mode))
        r = answers.get((node.host, mode), answers.get(node.host, APPLIED if mode == "apply" else "DNSENC healed lat_ms=9" if mode == "heal" else "DNSENC removed plain DNS as before"))

        if isinstance(r, Exception):
            raise r

        return r

    monkeypatch.setattr(dnsenc, "run_action", action)
    return ran, answers


def events():
    with session() as db:
        return [(e.level, e.domain, e.text, e.ref) for e in db.scalars(select(Event))]


def extra_of(name):
    with session() as db:
        return dict(db.scalar(select(Server).where(Server.name == name)).extra or {}).get("dnsenc")


def set_facts(name, dns):
    with session() as db:
        s = db.scalar(select(Server).where(Server.name == name))
        s.facts = {"dnsenc": dns}


def test_the_job_encrypts_one_server_per_run_and_the_next_run_takes_the_next(world):
    ran, _ = world
    dnsenc.run()
    assert ran == [("198.51.100.1", "dnsenc", "apply")]
    ev = events()
    assert [(lv, ref) for lv, _, _, ref in ev] == [("info", "fr-a")] and "DNS is encrypted now" in ev[0][2] and "no customer was cut" in ev[0][2]
    assert extra_of("fr-a")["state"] == "on" and extra_of("fr-a")["rev"] == "rev00001" and extra_of("fr-c") is None
    set_facts("fr-a", "on")
    dnsenc.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1", "198.51.100.3"]


def test_a_server_that_was_done_already_says_nothing_but_keeps_the_revision(world):
    _, answers = world
    answers["198.51.100.1"] = "DNSENC same lat_ms=7"
    dnsenc.run()
    assert events() == [] and extra_of("fr-a")["state"] == "on" and extra_of("fr-a")["rev"] == "rev00001"


def test_a_server_whose_port_853_is_closed_stays_plain_and_is_asked_again_in_a_week(world):
    ran, answers = world
    answers["198.51.100.1"] = "DNSENC blocked port 853 (DNS over TLS) is closed from this server"
    dnsenc.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1"] and extra_of("fr-a")["state"] == "blocked"
    ev = events()
    assert len(ev) == 1 and ev[0][0] == "info" and "DNS stays plain" in ev[0][2] and "in a week" in ev[0][2]
    dnsenc.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1", "198.51.100.3"]                          # (blocked is not a failure: the next server goes, fr-a is not asked again)


def test_a_server_that_did_not_take_it_warns_pauses_everything_else_and_waits(world):
    ran, answers = world
    answers["198.51.100.1"] = "DNSENC reverted a check failed after the redirect went on: listeners=40/38 xray=1/1 https=000"
    dnsenc.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1"]
    ev = events()
    assert len(ev) == 1 and ev[0][0] == "warn" and ev[0][3] == "fr-a" and "could not be encrypted" in ev[0][2] and "in a week" in ev[0][2]
    assert extra_of("fr-a")["state"] == "reverted" and "https=000" in extra_of("fr-a")["why"]
    dnsenc.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1"]                                          # (six hours of quiet: fr-c does not start either)


def test_a_server_that_does_not_answer_is_noted_and_does_not_pause_the_others(world):
    ran, answers = world
    answers["198.51.100.1"] = SSHError("timeout after 300s")
    dnsenc.run()
    assert extra_of("fr-a")["state"] == "unreached" and [e[0] for e in events()] == ["warn"]
    dnsenc.run()
    assert [h for h, _, _ in ran] == ["198.51.100.1", "198.51.100.3"]


def test_a_tunnel_that_is_down_after_the_change_takes_the_encryption_out_again(world, monkeypatch):
    ran, _ = world
    states = iter([{7: "up"}, {7: "down"}])
    monkeypatch.setattr(dnsenc, "_tunnel_states", lambda server_id: next(states))
    dnsenc.run()
    assert ran == [("198.51.100.1", "dnsenc", "apply"), ("198.51.100.1", "dnsenc", "remove")]
    assert extra_of("fr-a")["state"] == "reverted" and "tunnel(s) [7] were not up" in extra_of("fr-a")["why"] and events()[0][0] == "warn"


def test_a_server_the_panel_cannot_read_after_the_change_is_put_back_too(world, monkeypatch):
    ran, _ = world
    monkeypatch.setattr(dnsenc, "_resample", lambda server_id: False)
    dnsenc.run()
    assert [m for _, _, m in ran] == ["apply", "remove"] and extra_of("fr-a")["state"] == "reverted" and "did not answer" in extra_of("fr-a")["why"]


def test_a_redirect_that_is_off_is_noted_first_and_healed_on_the_next_look(world):
    ran, _ = world
    set_facts("fr-a", "open")
    dnsenc.run()
    assert [(h, m) for h, _, m in ran if m != "apply"] == [] and extra_of("fr-a")["open_since"] > 0
    assert [m for _, _, m in ran] == ["apply"]                                                 # (fr-c, a new one, is started: only fr-a is on a hiccup)
    with session() as db:
        s = db.scalar(select(Server).where(Server.name == "fr-a"))
        s.extra = {"dnsenc": {**s.extra["dnsenc"], "open_since": s.extra["dnsenc"]["open_since"] - 1000}}
    dnsenc.run()
    assert ("198.51.100.1", "dnsenc", "heal") in ran
    assert extra_of("fr-a")["state"] == "on" and "open_since" not in extra_of("fr-a") and len(extra_of("fr-a")["heals"]) == 1
    assert any("had fallen back to plain DNS" in e[2] and e[0] == "info" for e in events())


def test_a_heal_that_fails_warns_and_pauses_the_start_of_others_and_the_second_failure_takes_the_encryption_out(world):
    ran, answers = world
    set_facts("fr-a", "down")
    answers[("198.51.100.1", "heal")] = "DNSENC failed unbound does not answer after a restart"
    dnsenc.run()
    assert ran[0] == ("198.51.100.1", "dnsenc", "heal")
    assert extra_of("fr-a")["state"] == "failed" and extra_of("fr-a")["heal_fails"] == 1
    ev = events()
    assert ev[0][0] == "warn" and "the heal did not work" in ev[0][2] and "second failure" in ev[0][2]
    assert [m for _, _, m in ran] == ["heal"]                                                  # (a failed heal pauses the start of another server)
    dnsenc.run()
    assert extra_of("fr-a")["heal_fails"] == 2
    dnsenc.run()
    assert ("198.51.100.1", "dnsenc", "remove") in ran
    assert extra_of("fr-a")["state"] == "removed" and extra_of("fr-a")["heals"] == [] and extra_of("fr-a")["heal_fails"] == 0
    assert any(e[0] == "warn" and "took it out again" in e[2] and "in a week" in e[2] for e in events())
    set_facts("fr-a", "none")
    ran.clear()
    dnsenc.run()
    assert ("198.51.100.1", "dnsenc", "apply") not in ran                                      # (a week of quiet after a removal)


def test_a_server_that_is_on_again_loses_its_open_mark(world):
    with session() as db:
        s = db.scalar(select(Server).where(Server.name == "fr-on"))
        s.extra = {"dnsenc": {"state": "on", "rev": "rev00001", "open_since": NOW}}

    dnsenc.run()
    assert "open_since" not in extra_of("fr-on")


def test_the_owners_skip_list_the_off_switch_a_read_only_panel_and_the_doctor_off_touch_nothing(world, monkeypatch):
    ran, _ = world
    st.put("dnsenc", {"skip": ["fr-a", "fr-c"]})
    dnsenc.run()
    assert ran == []
    st.put("dnsenc", {"skip": [], "enabled": False})
    dnsenc.run()
    assert ran == []
    st.put("dnsenc", {"enabled": True})
    monkeypatch.setattr(get_settings(), "read_only", True)
    dnsenc.run()
    assert ran == []
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "off")
    dnsenc.run()
    assert ran == [] and events() == []


def test_a_panel_that_does_not_answer_still_lets_the_new_servers_be_done(world, monkeypatch):
    ran, _ = world

    def down(*a, **k):
        raise RuntimeError("the panel does not answer")

    monkeypatch.setattr(pg_nodes, "placement", down)
    dnsenc.run()
    assert [h for h, _, _ in ran] == ["198.51.100.3"]                                          # (fr-a needs its node to be known; fr-c is new)


def test_the_job_is_registered_every_fifteen_minutes():
    from nikatel import main

    assert 'jobs.register("dnsenc", dnsenc.EVERY, dnsenc.run)' in inspect.getsource(main) and dnsenc.EVERY == 900


# ------------------------------------------------------------------ the reviewed action and the reading
def _guard_text():
    text = ssh.render_action("dnsenc", {"MODE": "apply"})
    return text.split("<<'__NK_GUARD__'\n", 1)[1].split("\n__NK_GUARD__", 1)[0]


def test_the_action_is_real_shell_in_three_modes_and_refuses_any_other():
    for mode in ("apply", "heal", "remove"):
        text = ssh.render_action("dnsenc", {"MODE": mode})
        assert f"MODE='{mode}'" in text and "@MODE@" not in text and "@@GUARD@@" not in text

        if shutil.which("bash"):
            r = subprocess.run(["bash", "-n"], input=text, capture_output=True, text=True, check=False)
            assert r.returncode == 0, (mode, r.stderr)

    for bad in ("", "apply; id", "reset", "APPLY"):
        with pytest.raises(ValueError):
            ssh.render_action("dnsenc", {"MODE": bad})


def test_the_action_does_the_whole_recipe_checks_it_and_takes_it_out_again_when_a_check_fails():
    text = ssh.render_action("dnsenc", {"MODE": "apply"})

    for needle in ('say applied "', 'say same "', "giveup reverted", 'say blocked "', 'say skipped "', "giveup failed", 'say healed "', 'say removed "', 'echo "DNSENC $*"',
                   "--no-install-recommends", "forward-tls-upstream: yes", "interface: 127.0.0.1", "unbound-checkconf", "NK_DNSENC", "--uid-owner",
                   "systemctl disable --now nikatel-dnsenc-guard", "apt-get purge", "pgrep -cx xray", "MemAvailable", "NTPSynchronized", "/dev/tcp/$ip/853", "flock -n 9",
                   "root-auto-trust-anchor-file.conf", "serve-expired: yes", "module-config: \"iterator\"", "main </dev/null", "NEEDRESTART_SUSPEND=1"):
        assert needle in text, needle

    assert "giveup reverted" in text and "giveup failed" in text and 'do_remove purge' in text                    # (every failure path takes everything out again)
    assert text.count("main </dev/null") == 1 and text.rstrip().endswith("main </dev/null")                      # (the whole script is read before anything runs: apt cannot swallow the rest of it from stdin)


def test_the_reading_in_the_facts_says_on_open_down_blocked_or_none():
    for word in ("on", "open", "down", "blocked", "none"):
        assert parse_facts(FACTS + f"DNSENC={word}\n")["dnsenc"] == word

    assert parse_facts(FACTS)["dnsenc"] is None and parse_facts(FACTS + "DNSENC=maybe\n")["dnsenc"] is None            # (a reading that did not say: nothing is guessed)
    facts_script = next(script for script, _ in ssh.SCRIPTS.values() if 'echo "V6=$(ip -6 addr show scope global' in script)

    for needle in ("DNSENC=on", "DNSENC=open", "DNSENC=down", "DNSENC=blocked", "DNSENC=none", "nikatel-dnsenc.conf", "NK_DNSENC", "state=blocked"):
        assert needle in facts_script, needle

    if shutil.which("bash"):
        r = subprocess.run(["bash", "-n"], input=facts_script, capture_output=True, text=True, check=False)
        assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------ the guard (real Python, run here)
@pytest.fixture
def guard(monkeypatch):
    mod = types.ModuleType("nk_dnsenc_guard")
    mod.__dict__["__name__"] = "nk_dnsenc_guard"
    exec(compile(_guard_text(), "nikatel-dnsenc-guard", "exec"), mod.__dict__)      # noqa: S102 (the guard is the very text the action puts on a server; the test runs it here)
    return mod


def test_the_guard_opens_fast_when_unbound_dies_and_closes_only_after_a_calm_twenty_seconds(guard):
    m = guard.Machine(0, closed=True)
    assert m.feed(True, None, 1) is None and m.feed(False, None, 2) is None and m.feed(False, None, 3) == "open" and m.word() == "open"

    for i in range(9):
        assert m.feed(True, None, 4 + i) is None                                                  # (ten good looks and two good upstream tries are needed)

    assert m.feed(True, True, 20) is None
    assert m.feed(True, True, 22) == "close" and m.word() == "on"


def test_the_guard_opens_when_the_encrypted_upstream_dies_even_while_unbound_answers_its_canary(guard):
    m = guard.Machine(0, closed=True)
    assert m.feed(True, False, 1) is None and m.feed(True, False, 2) is None and m.feed(True, False, 3) == "open"
    assert m.feed(True, True, 4) is None and m.up_fail == 0 and m.ok_run == 1


def test_the_guard_that_opened_three_times_in_an_hour_stays_open_says_blocked_and_keeps_trying_to_bring_unbound_back(guard):
    m = guard.Machine(0, closed=True)
    t = 0

    for k in range(3):
        t += 10
        m.feed(False, None, t)
        assert m.feed(False, None, t + 1) == "open"

        if k < 2:
            m.closed, m.local_fail = True, 0

    assert m.blocked and m.word() == "blocked"

    for i in range(30):
        assert m.feed(True, True, 100 + i) is None                                                # (blocked never closes by itself: the Doctor heals or removes)

    assert m.feed(False, None, 200) == "restart"


def test_the_guard_forgets_an_opening_after_an_hour(guard):
    m = guard.Machine(0, closed=True)
    m.feed(False, None, 1)
    assert m.feed(False, None, 2) == "open"
    m.closed, m.local_fail = True, 0
    m.feed(False, None, guard.FLAP_WINDOW + 10)
    assert m.feed(False, None, guard.FLAP_WINDOW + 11) == "open" and not m.blocked and len(m.opens) == 1


def _fake_resolver(replies):
    """A UDP resolver on a high loopback port that answers `count` questions with what `replies(packet)` says: (rcode, [ips])."""
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.settimeout(5)

    def serve():
        try:
            while True:
                pkt, addr = srv_sock.recvfrom(512)
                rcode, ips = replies(pkt)
                head = pkt[:2] + struct.pack(">HHHHH", 0x8180 | rcode, 1, len(ips), 0, 0)
                ans = b"".join(b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + bytes(int(x) for x in ip.split(".")) for ip in ips)
                srv_sock.sendto(head + pkt[12:] + ans, addr)
        except OSError:
            return

    threading.Thread(target=serve, daemon=True).start()
    return srv_sock


def test_the_guard_asks_a_resolver_and_tells_the_canary_from_a_real_answer(guard):
    fake = _fake_resolver(lambda pkt: (0, ["127.0.0.77"]) if b"canary" in pkt else (3, []))

    try:
        guard.DNS_PORT = fake.getsockname()[1]
        ok, text = guard.probe("local")
        assert ok and text.startswith("local ok")
        ok, text = guard.probe("up")
        assert ok and text.startswith("up ok")                                                    # (a name that does not exist - NXDOMAIN - is a good answer from the upstream)
        r = guard.ask("127.0.0.1", "example.com", 2.0)
        assert r is not None and r[0] == 3 and r[1] == []
    finally:
        fake.close()


def test_the_guard_calls_a_resolver_that_says_something_else_or_nothing_bad(guard):
    fake = _fake_resolver(lambda pkt: (0, ["192.0.2.9"]) if b"canary" in pkt else (2, []))        # (a real resolver answers the canary with something else; SERVFAIL for the upstream)

    try:
        guard.DNS_PORT = fake.getsockname()[1]
        assert guard.probe("local")[0] is False and guard.probe("up")[0] is False
    finally:
        fake.close()

    guard.DNS_PORT = 9                                                                           # (nobody listens: refused at once)
    assert guard.probe("local")[0] is False and guard.ask("127.0.0.1", "example.com", 0.3) is None


def test_the_guard_ignores_an_answer_that_is_not_to_its_question(guard):
    tid, pkt = guard._query("example.com")
    assert guard.parse(b"\x00" * 5, tid) is None and guard.parse(struct.pack(">HHHHHH", tid ^ 1, 0x8180, 0, 0, 0, 0), tid) is None and guard.parse(pkt, tid) is None      # (too short, another id, a question not an answer)
    assert guard.parse(struct.pack(">HHHHHH", tid, 0x8183, 0, 0, 0, 0), tid) == (3, [])


def test_the_guard_puts_the_redirect_on_in_one_chain_of_its_own_and_takes_it_off_whole(guard, monkeypatch):
    calls = []

    class R:
        returncode = 0
        stdout = stderr = ""

    def fake_run(cmd, **kw):
        assert cmd[:5] == ["iptables", "-w", "5", "-t", "nat"], cmd
        calls.append(list(cmd[5:]))
        r = R()
        r.returncode = 1 if cmd[5:8] == ["-C", "OUTPUT", "-j"] else 0                           # (the jump is not there yet)
        return r

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    assert guard.redirect_on() is True
    flat = [" ".join(c) for c in calls]
    assert any(c.startswith("-N NK_DNSENC") for c in flat) and any("--uid-owner" in c and c.endswith("-j RETURN") for c in flat)
    assert sum(1 for c in flat if "REDIRECT --to-ports 53" in c) == 8 and flat[-1] == "-I OUTPUT 1 -j NK_DNSENC"          # (4 resolvers x udp/tcp; the jump goes in LAST, when the chain is whole)
    calls.clear()
    guard.redirect_off()
    assert any(c[:3] == ["-D", "OUTPUT", "-j"] for c in calls) and any(c[:2] == ["-F", "NK_DNSENC"] for c in calls) and any(c[:2] == ["-X", "NK_DNSENC"] for c in calls)


# ------------------------------------------------------------------ the API
def _api_server(name, host, dns, role="foreign"):
    with session() as db:
        db.add(Server(name=name, host=host, role=role, online=True, enabled=True, facts={"dnsenc": dns} if dns else {}, created_at=1))


def test_the_api_shows_every_foreign_server_and_keeps_the_settings(client):
    _api_server("fr-a", "198.51.100.1", "on")
    _api_server("fr-bb", "198.51.100.2", "none")
    _api_server("ir-d", "203.0.113.4", "on", role="iran")
    d = client.get("/api/dnsenc").json()
    assert [x["name"] for x in d["servers"]] == ["fr-a", "fr-bb"] and d["servers"][0]["dns"] == "on" and d["servers"][0]["state"] == "on" and d["servers"][1]["state"] == "plain"
    assert d["enabled"] is True and d["skip"] == []
    r = client.put("/api/dnsenc", json={"skip": ["fr-a"], "enabled": False})
    assert r.status_code == 200 and r.json()["skip"] == ["fr-a"] and r.json()["enabled"] is False
    assert client.put("/api/dnsenc", json={"skip": []}).json()["enabled"] is False                  # (only what is sent changes)
    assert client.put("/api/dnsenc", json={"skip": ["a;b"]}).status_code == 400


def test_the_settings_default_is_on_with_nobody_skipped():
    assert st.get("dnsenc") == {"skip": [], "enabled": True} and dnsenc.settings_get() == {"enabled": True, "skip": []}
