"""1.69.367 - a lighter panel: a settings document is parsed once and kept until its row really changes, the polls of every few seconds share one open ssh per server,
and the row of the panel's own server shows its average CPU, not its busiest second."""
import time

import pytest
from sqlalchemy import text

from nikatel import ssh
from nikatel.db import session
from nikatel.models import Setting
from nikatel.services import facts, knowledge, reviewer
from nikatel.services import settings as st
from nikatel.ssh import Node, SSHError

NODE = Node("203.0.113.31")


# ------------------------------------------------------------------ the settings documents
def _count_gets(monkeypatch):
    seen = {"n": 0}
    real = st.get

    def get(key):
        seen["n"] += 1
        return real(key)

    monkeypatch.setattr(st, "get", get)
    return seen


def test_the_database_counts_every_write_of_a_settings_row():
    st.put("standby", {"after_seconds": 7})
    a = st._rev("standby")
    st.put("standby", {"after_seconds": 8})
    b = st._rev("standby")

    with session() as db:          # a write that does not go through put() (a restore, another process) is counted too
        db.get(Setting, "standby").value = {"after_seconds": 9}

    assert a is not None and b == a + 1 and st._rev("standby") == b + 1
    assert st._rev("a key nobody wrote") == 0


def test_a_peeked_document_is_parsed_once_while_nothing_changes(monkeypatch):
    st.put("knowledge", {"pairs": {"1:2": {"kinds": {}}}})
    seen = _count_gets(monkeypatch)
    monkeypatch.setattr(st, "PEEK_TTL", 0.0)          # every peek looks at the revision

    first = st.peek("knowledge")

    for _ in range(50):
        assert st.peek("knowledge") is first

    assert seen["n"] == 1


def test_a_peeked_document_is_read_again_after_a_put_and_after_a_write_from_outside(monkeypatch):
    st.put("standby", {"after_seconds": 7})
    monkeypatch.setattr(st, "PEEK_TTL", 0.0)
    assert st.peek("standby")["after_seconds"] == 7

    st.put("standby", {"after_seconds": 8})
    assert st.peek("standby")["after_seconds"] == 8

    with session() as db:          # not through put(): only the database knows
        row = db.get(Setting, "standby")
        row.value = {**row.value, "after_seconds": 9}

    assert st.peek("standby")["after_seconds"] == 9


def test_inside_the_short_window_the_database_is_not_even_asked(monkeypatch):
    st.put("standby", {"after_seconds": 7})
    st.peek("standby")
    monkeypatch.setattr(st, "_rev", lambda key: pytest.fail("the revision was asked inside the window"))
    assert st.peek("standby")["after_seconds"] == 7


def test_a_database_without_the_counter_keeps_the_old_one_second_rule(monkeypatch):
    st.put("standby", {"after_seconds": 7})

    with session() as db:
        for trg in ("settings_rev_ins", "settings_rev_upd", "settings_rev_del"):
            db.execute(text(f"DROP TRIGGER {trg}"))

        db.execute(text("DROP TABLE settings_rev"))

    st._NO_REV.clear()
    seen = _count_gets(monkeypatch)
    monkeypatch.setattr(st, "PEEK_TTL", 0.0)
    st.peek("standby")
    st.peek("standby")
    assert st._rev("standby") is None and seen["n"] == 2          # nothing is kept past the window when nobody counts the writes
    st._NO_REV.clear()


def test_the_readers_of_the_knowledge_share_one_parse_and_hand_out_copies(monkeypatch):
    st.put("knowledge", {"pairs": {"1:2": {"kinds": {"gre": {"last": {"ok": True, "at": int(time.time())}}}}}, "incidents": [{"pair": "1:2", "cause": "x", "at": int(time.time())}]})
    seen = _count_gets(monkeypatch)
    monkeypatch.setattr(st, "PEEK_TTL", 0.0)

    for _ in range(20):
        p = knowledge.pair(1, 2)
        knowledge.repeats(1, 2)
        knowledge.sibling_kinds(3, 2)
        knowledge.cut_before(1, 2, ("x",))

    assert seen["n"] == 1
    p["kinds"]["gre"]["last"]["ok"] = False          # a caller that changes what it got changes its own copy only
    assert knowledge.pair(1, 2)["kinds"]["gre"]["last"]["ok"] is True
    assert knowledge.pair(9, 9) == {}


def test_a_new_result_is_seen_by_the_readers_at_once():
    st.put("knowledge", {"pairs": {}})
    assert knowledge.pair(1, 2) == {}
    st.put("knowledge", {"pairs": {"1:2": {"kinds": {"gre": {}}}}})
    assert "gre" in knowledge.pair(1, 2)["kinds"]


def test_the_lessons_of_the_reviewer_are_copies(monkeypatch):
    now = int(time.time())
    st.put("reviewer", {"lessons": [{"kind": "avoid_kind", "type": "gre", "iran_id": 1, "foreign_id": 2, "status": "approved", "at": now}]})
    monkeypatch.setattr(reviewer, "in_force", lambda x, now: True)
    got = reviewer.avoided(1, 2, now)
    got["gre"]["type"] = "changed"
    assert list(reviewer.avoided(1, 2, now)) == ["gre"]


# ------------------------------------------------------------------ the light channel
@pytest.fixture
def channel(monkeypatch):
    """A real channel to a local shell in place of ssh; the old way is counted."""
    seen = {"old": 0, "opened": 0}

    def cmd(node):
        seen["opened"] += 1
        return ["bash", "-s"]

    def old(node, script, timeout, jump=None):
        seen["old"] += 1
        seen["timeout"] = timeout
        return "the old way\n"

    monkeypatch.setattr(ssh, "_chan_cmd", cmd)
    monkeypatch.setattr(ssh, "_exec_once", old)
    monkeypatch.setattr(ssh, "_control_stop", lambda node, jump=None: False)
    monkeypatch.setattr(ssh, "_script_text", lambda name, params: name)
    ssh._VIA.clear()
    ssh.light_channels(True)
    yield seen
    ssh.light_channels(False)
    ssh._VIA.clear()


def test_many_polls_use_one_open_process(channel):
    for i in range(30):
        assert ssh.run_light(NODE, f"echo line {i}; echo second") == f"line {i}\nsecond\n"

    assert (channel["old"], channel["opened"]) == (0, 1)


def test_the_output_is_what_the_old_way_gave(channel):
    assert ssh.run_light(NODE, "printf 'no newline at the end'") == "no newline at the end"
    assert ssh.run_light(NODE, "true") == ""
    assert ssh.run_light(NODE, "echo to-stderr >&2; echo out") == "to-stderr\nout\n"
    assert ssh.run_light(NODE, "cat; echo after") == "after\n"          # the script's input is the script itself, as with `bash -s`: it never eats the channel
    assert ssh.run_light(NODE, "for i in 1 2 3; do ( sleep 0.05; echo $i ) & done; wait; echo done").splitlines()[-1] == "done"
    assert channel["old"] == 0


def test_a_script_that_fails_raises_the_same_error_and_the_channel_stays(channel):
    with pytest.raises(SSHError) as e:
        ssh.run_light(NODE, "echo the reason; exit 3")

    assert str(e.value) == "the reason" and e.value.code == 3

    with pytest.raises(SSHError) as e:
        ssh.run_light(NODE, "exit 4")

    assert str(e.value) == "exit 4"
    assert ssh.run_light(NODE, "echo fine") == "fine\n"
    assert (channel["old"], channel["opened"]) == (0, 1)


def test_a_script_with_a_syntax_error_does_not_break_the_channel(channel):
    with pytest.raises(SSHError):
        ssh.run_light(NODE, "if then fi ((")

    assert ssh.run_light(NODE, "echo fine") == "fine\n"
    assert channel["opened"] == 1


def test_a_script_that_runs_out_of_time_raises_a_timeout_and_the_next_poll_gets_a_fresh_channel(channel):
    t0 = time.time()

    with pytest.raises(SSHError) as e:
        ssh.run_light(NODE, "sleep 30", timeout=1)

    assert str(e.value) == "timeout after 1s" and time.time() - t0 < 5
    assert ssh.run_light(NODE, "echo fine") == "fine\n"
    assert (channel["old"], channel["opened"]) == (0, 2)


def test_a_channel_that_died_falls_back_to_the_old_way_once_and_is_opened_again(channel):
    assert ssh.run_light(NODE, "echo one") == "one\n"
    ssh._CHANS[(NODE.host, 22, "root")].proc.kill()
    ssh._CHANS[(NODE.host, 22, "root")].proc.wait()
    assert ssh.run_light(NODE, "echo two") == "two\n"          # (seen dead before use: opened again, nothing lost)
    assert ssh.run_light(NODE, "sleep 1; kill -9 $PPID; sleep 1", timeout=8) == "the old way\n"          # it dies in the middle of a script
    assert 5 <= channel["timeout"] <= 7          # the second that was spent is not given again
    assert ssh.run_light(NODE, "echo three") == "the old way\n"          # a channel that broke is left alone for a while ...
    ssh._CHANS[(NODE.host, 22, "root")].rest = 0.0
    assert ssh.run_light(NODE, "echo four") == "four\n"          # ... and opened again after it
    assert channel["old"] == 2 and channel["opened"] == 3


def test_a_server_that_cannot_be_reached_is_not_tried_at_every_poll(channel, monkeypatch):
    monkeypatch.setattr(ssh, "_chan_cmd", lambda node: (channel.__setitem__("opened", channel["opened"] + 1), ["false"])[1])

    for _ in range(5):
        assert ssh.run_light(NODE, "echo one") == "the old way\n"

    assert channel["opened"] == 1 and channel["old"] == 5


def test_a_late_line_of_an_earlier_script_is_not_part_of_the_next_answer(channel):
    assert ssh.run_light(NODE, "( sleep 0.4; echo LATE ) & echo first") == "first\n"          # (the old way would have waited for the child; its line comes after the mark)
    time.sleep(0.8)
    assert ssh.run_light(NODE, "echo second") == "second\n"


def test_switching_off_while_a_poll_reads_ends_that_poll_cleanly(channel):
    import threading

    got = {}
    t = threading.Thread(target=lambda: got.setdefault("out", ssh.run_light(NODE, "sleep 20", timeout=15)))
    t.start()
    time.sleep(0.5)
    ssh.light_channels(False)
    t.join(5)
    assert not t.is_alive() and got["out"] == "the old way\n"


def test_a_locked_database_does_not_switch_the_counter_off_for_good(monkeypatch):
    from sqlalchemy.exc import OperationalError

    st.put("standby", {"after_seconds": 7})
    real = st.engine
    monkeypatch.setattr(st, "engine", lambda: (_ for _ in ()).throw(OperationalError("SELECT", {}, Exception("database is locked"))))
    assert st._rev("standby") is None
    monkeypatch.setattr(st, "engine", real)
    assert st._rev("standby") is not None


def test_a_busy_channel_sends_the_second_poll_the_old_way(channel):
    assert ssh.run_light(NODE, "echo one") == "one\n"
    c = ssh._CHANS[(NODE.host, 22, "root")]

    with c.lock:
        assert ssh.run_light(NODE, "echo two") == "the old way\n"

    assert ssh.run_light(NODE, "echo three") == "three\n"
    assert (channel["old"], channel["opened"]) == (1, 1)


def test_a_server_reached_through_a_jump_goes_the_old_way(channel):
    ssh._VIA[NODE.host] = (Node("203.0.113.40"), time.time() + 60)
    assert ssh.run_light(NODE, "echo one") == "the old way\n"
    assert (channel["old"], channel["opened"]) == (1, 0)


def test_a_stopped_shared_connection_retires_the_channel(channel):
    assert ssh.run_light(NODE, "echo one") == "one\n"
    ssh._chan_retire(NODE)
    assert ssh.run_light(NODE, "echo two") == "two\n"
    assert (channel["old"], channel["opened"]) == (0, 2)


def test_an_idle_channel_is_closed(channel, monkeypatch):
    assert ssh.run_light(NODE, "echo one") == "one\n"
    proc = ssh._CHANS[(NODE.host, 22, "root")].proc
    monkeypatch.setattr(ssh, "CHANNEL_IDLE", 0)
    ssh._CHANS_SWEPT[0] = 0.0
    ssh._chan_sweep(time.monotonic() + 1)
    assert not ssh._CHANS and proc.poll() is not None


def test_switched_off_nothing_is_opened(channel):
    ssh.light_channels(False)
    assert ssh.run_light(NODE, "echo one") == "the old way\n"
    assert (channel["old"], channel["opened"]) == (1, 0)


def test_outside_the_running_panel_the_channel_is_off():
    assert ssh._CHANNELS_ON is False


# ------------------------------------------------------------------ the CPU of the panel's own server
def test_the_panel_server_shows_its_average_since_the_last_sample(monkeypatch):
    monkeypatch.setitem(facts._OWN, "ip", "198.51.100.5")
    monkeypatch.setitem(facts._OWN, "stat", None)
    reads = iter([(1000.0, 800.0), (3000.0, 2300.0)])
    monkeypatch.setattr(facts, "_own_counters", lambda: next(reads))
    clock = iter([1000.0, 1120.0])
    monkeypatch.setattr(facts.time, "time", lambda: next(clock))

    first = {"cpu": 100.0}
    facts._own_cpu("198.51.100.5", first)
    assert first["cpu"] == 100.0          # nothing to compare with yet: the script's number stays

    second = {"cpu": 100.0}
    facts._own_cpu("198.51.100.5", second)
    assert second["cpu"] == 25.0          # 2000 ticks passed, 1500 of them idle


def test_another_server_keeps_the_number_of_its_script(monkeypatch):
    monkeypatch.setitem(facts._OWN, "ip", "198.51.100.5")
    monkeypatch.setattr(facts, "_own_counters", lambda: pytest.fail("the panel's counters were read for another server"))
    f = {"cpu": 61.0}
    facts._own_cpu("203.0.113.31", f)
    assert f["cpu"] == 61.0
