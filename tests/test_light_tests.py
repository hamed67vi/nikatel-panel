"""The Doctor's own tests move far less (the owner, 2026-11-30: "see what eats this much volume; make the Doctor's tests very lean; a speed test only when it is needed; the same things must not be tested again and again").
The log of one day said where 129 GB went: the look into a tunnel nobody uses ran 174 times (it is meant to come once in three hours) with two full speed tests each, a drop that lasts was measured every 20 minutes for
ever, a tunnel its users prove was measured every minute, and two repairs asked a speed test for a score made of the delay and the loss.

What is tested: the look is not repeated after an interrupted silence or a restart of the panel, and waits six hours after a clean look; the light look asks the pings and a small pull, the full measurement only when
it is needed; the small pull (two connections, a few MB, its own name in the day's volume, never a bandwidth sample); the watch of a drop backs off and a stall keeps its 20 minutes; the users bring the watch forward;
no test every minute for a tunnel that is only "learning"; the job's door test stops by bytes and a test by hand does not; the two repairs ask the pings only."""
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from sqlalchemy import select

from nikatel import jobs, ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import ActionLog, Server, Tunnel
from nikatel.services import (
    actions,
    autopilot,
    bandwidth,
    comeback,
    knowledge,
    livebw,
    testbudget,
    tunnel_test,
    tunnels,
)
from nikatel.services import build_other as bo
from nikatel.services import settings as st
from nikatel.services.builder import parse_ports

N = iter(range(20, 119))


def _tunnel(tag, record=None, secrets=None, typ="backhaul", transport="tcpmux", inner=""):
    n = next(N)

    with session() as db:
        i, f = Server(name=f"ir-{tag}", host=f"203.0.113.{n}", role="iran", online=True), Server(name=f"fo-{tag}", host=f"198.51.100.{n}", role="foreign", online=True)
        db.add_all([i, f])
        db.flush()
        t = Tunnel(name=f"t-{tag}", type=typ, transport=transport, iran_server_id=i.id, foreign_server_id=f.id, state="up", enabled=True, forwarded_ports=[8075], record=record or {}, secrets=secrets or {},
                   detail={"data_fails": 0, "ext": {"code": "404", "ms": 41.0, "from": "x"}, "loss_pct": 0.0}, rtt_ms=41.0, foreign_tunnel_ip=inner or None)
        db.add(t)
        db.flush()
        return t.id, f"203.0.113.{n}"


def _wire(monkeypatch, tid):
    calls = {"quality": [], "measure": [], "proof": [], "fixed": []}
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "fix")
    monkeypatch.setattr(livebw, "view", lambda: {str(tid): {"down": 0.0, "up": 0.0, "age": 3}})
    monkeypatch.setattr(tunnels, "check_tunnel", lambda i, fresh_ext=False, quick=False: None)
    monkeypatch.setattr(tunnel_test, "quality", lambda i, speed=True: calls["quality"].append(speed) or {"latency_ms": 41.0, "jitter_ms": 0.5, "loss_pct": 0.0})
    monkeypatch.setattr(bandwidth, "measure", lambda i: calls["measure"].append(i) or ({"down": 500.0, "state": "ok"}, ""))
    monkeypatch.setattr(bandwidth, "_investigate_later", lambda i: None)
    monkeypatch.setattr(autopilot, "smart_fix_start", lambda i, level="switch", source="manual": calls["fixed"].append(i) or 7)
    monkeypatch.setattr(bandwidth, "_usual_ping", lambda i: 40.0)
    bandwidth._ZERO.clear()
    bandwidth._ZERO[tid] = {"since": int(time.time()) - 400}
    return calls


# ------------------------------------------------------------------ the look is remembered
def test_an_interrupted_silence_or_a_restart_does_not_bring_the_look_back_before_its_gap():
    step = bandwidth.zero_step
    e, look = step(None, 10_000, 0.0, True, last=9_400)                    # a NEW silence (the entry was dropped: the users came for a minute, or the panel restarted) - the record says: looked ten minutes ago
    assert look is False and e == {"since": 10_000}
    e, look = step(e, 10_300, 0.0, True, last=9_400)                       # five minutes of silence again: before 1.69.318 this was the next look
    assert look is False and "looked" not in e
    e, look = step(e, 9_400 + bandwidth.ZERO_GAP, 0.0, True, last=9_400)
    assert look is True and e["looked"] == 9_400 + bandwidth.ZERO_GAP
    e, look = step({"since": 0}, 1_000 + bandwidth.ZERO_GAP, 0.0, True, last=1_000, gap=bandwidth.ZERO_CALM)          # the last look found nothing wrong: six hours, not three
    assert look is False
    e, look = step(e, 1_000 + bandwidth.ZERO_CALM, 0.0, True, last=1_000, gap=bandwidth.ZERO_CALM)
    assert look is True and (bandwidth.ZERO_GAP, bandwidth.ZERO_CALM) == (3 * 3600, 6 * 3600)


def test_the_look_into_a_silent_tunnel_asks_no_speed_test_when_a_small_pull_moves_data_and_is_not_repeated_after_a_restart(monkeypatch):
    tid, _ = _tunnel("l1", record={"bw": {"down": 869.0, "state": "ok", "at": int(time.time()) - 7200}})
    calls = _wire(monkeypatch, tid)
    monkeypatch.setattr(bandwidth, "_proof", lambda i: calls["proof"].append(i) or 150.0)
    bandwidth._zero_watch()
    assert calls["quality"] == [False] and calls["proof"] == [tid] and calls["measure"] == [] and calls["fixed"] == []          # the pings and the small pull: no speed test at all

    with session() as db:
        rec = db.get(Tunnel, tid).record

    note = rec["silent"]["note"]
    assert rec["zero"]["clean"] is True and abs(rec["zero"]["at"] - time.time()) < 30 and rec["silent"]["bad"] is False and rec["silent"]["carries"] == 869.0
    assert "The Doctor checked it (ping 41 ms" in note and "a small pull moved data (150 Mb/s over a few MB), its last speed test gave 869 Mb/s" in note and "nothing is wrong with the tunnel" in note
    bandwidth._ZERO.clear()                                                # the panel restarts: the memory of the watch is empty, the silence is counted again ...
    bandwidth._ZERO[tid] = {"since": int(time.time()) - 400}
    bandwidth._zero_watch()
    assert calls["quality"] == [False] and calls["proof"] == [tid]         # ... and the record of the tunnel holds the look back

    with session() as db:
        t = db.get(Tunnel, tid)
        t.record = {**t.record, "zero": {"at": int(time.time()) - bandwidth.ZERO_GAP - 60, "clean": True}}          # three hours after a CLEAN look: not yet

    bandwidth._ZERO[tid] = {"since": int(time.time()) - 400}
    bandwidth._zero_watch()
    assert calls["proof"] == [tid]

    with session() as db:
        t = db.get(Tunnel, tid)
        t.record = {**t.record, "zero": {"at": int(time.time()) - bandwidth.ZERO_CALM - 60, "clean": True}}          # six hours: looked into again

    bandwidth._ZERO[tid] = {"since": int(time.time()) - 400}
    bandwidth._zero_watch()
    assert calls["proof"] == [tid, tid] and calls["measure"] == []


@pytest.mark.parametrize("proof, bw", [(3.0, {"down": 869.0, "state": "ok"}), (None, {"down": 869.0, "state": "ok"}), (150.0, {}), (150.0, {"down": 12.0, "state": "drop"})])
def test_the_full_measurement_is_asked_only_when_it_is_needed(monkeypatch, proof, bw):
    """The small pull moved too little, could not be asked, the tunnel has no number yet, or it is in a drop already."""
    tid, _ = _tunnel(f"l2-{next(N)}", record={"bw": bw} if bw else {})
    calls = _wire(monkeypatch, tid)
    seen = []
    monkeypatch.setattr(bandwidth, "_proof", lambda i: proof)
    monkeypatch.setattr(bandwidth, "measure", lambda i: seen.append(bo._DOOR_CAP.get()) or ({"down": 500.0, "state": "ok"}, ""))
    bandwidth._zero_watch()
    assert calls["quality"] == [False] and seen == [True]                  # one full measurement, with the cap of the Doctor's own tests

    with session() as db:
        rec = db.get(Tunnel, tid).record

    assert "The Doctor checked it fully (ping 41 ms, 0.0 % lost, it carries 500 Mb/s" in rec["silent"]["note"] and rec["zero"]["clean"] is True


def test_a_look_that_fails_half_way_still_counts_and_a_look_that_finds_a_problem_comes_again_after_three_hours(monkeypatch):
    tid, _ = _tunnel("l3", record={"bw": {"down": 300.0, "state": "ok"}})
    calls = _wire(monkeypatch, tid)
    monkeypatch.setattr(bandwidth, "_proof", lambda i: None)
    monkeypatch.setattr(bandwidth, "measure", lambda i: (_ for _ in ()).throw(ValueError("a server of this tunnel is busy right now")))
    bandwidth._zero_watch()

    with session() as db:
        z = db.get(Tunnel, tid).record["zero"]

    assert z["clean"] is False and abs(z["at"] - time.time()) < 30         # (the look counts from its start: it is not asked again five minutes later)
    monkeypatch.setattr(tunnel_test, "quality", lambda i, speed=True: {"latency_ms": 180.0, "jitter_ms": 9.0, "loss_pct": 14.0})
    monkeypatch.setattr(bandwidth, "_proof", lambda i: 200.0)

    with session() as db:
        t = db.get(Tunnel, tid)
        t.record = {**t.record, "zero": {"at": int(time.time()) - bandwidth.ZERO_GAP - 60, "clean": False}}

    bandwidth._ZERO[tid] = {"since": int(time.time()) - 400}
    bandwidth._zero_watch()

    with session() as db:
        rec = db.get(Tunnel, tid).record

    assert calls["fixed"] == [tid] and rec["zero"]["clean"] is False and rec["silent"]["bad"] is True          # 14 % lost: fixed, and the next look waits three hours (not six)


# ------------------------------------------------------------------ the small pull
def test_the_small_pull_goes_through_the_door_with_two_connections_a_few_megabytes_and_its_own_name(monkeypatch):
    tid, host = _tunnel("l4", record={"test_port": 39601, "bw": {"down": 300.0, "state": "ok"}}, secrets={"test_key": "abcd"}, typ="backpack", transport="wss")
    seen = []

    def probe(iran, port, key, secs=0, streams=8, pings=3, to=1.2, cap=None):
        seen.append((iran.host, port, key, secs, streams, pings, cap, testbudget.purpose_now()))
        return {"down_mbps": 88.0, "latency_ms": 40.0}

    monkeypatch.setattr(bo, "_probe", probe)
    assert bandwidth._proof(tid) == 88.0
    assert seen == [(host, 39601, "abcd", bandwidth.PROOF_SECS, 2, 1, bandwidth.PROOF_BYTES, "silent-look")] and bandwidth.PROOF_BYTES == (4_000_000, 1_000_000) and bandwidth.PROOF_SECS == 2

    with session() as db:
        assert db.get(Tunnel, tid).record["bw"] == {"down": 300.0, "state": "ok"}          # (never a sample of the bandwidth: a short pull reads low on a fast line)

    monkeypatch.setattr(bo, "_probe", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("the test door did not answer")))
    assert bandwidth._proof(tid) is None                                   # (no answer: the full measurement decides)
    monkeypatch.setattr(bo, "_probe", lambda *a, **k: {"error": "timeout", "down_mbps": None})
    assert bandwidth._proof(tid) is None


def test_the_small_pull_over_a_gre_link_uses_the_sink_of_the_bandwidth_job_and_is_none_without_one(monkeypatch):
    tid, host = _tunnel("l5", record={"bw": {"down": 120.0, "state": "ok"}}, secrets={"bw_key": "k1k1k1k1"}, inner="10.9.9.2")
    asked = []

    def run_script(node, name, params=None, timeout=40):
        asked.append((node.host, name, dict(params or {}), testbudget.purpose_now()))
        return 'NKPROBE {"down_mbps": 64.5, "latency_ms": 30.0}\n'

    monkeypatch.setattr(bandwidth, "run_script", run_script)
    assert bandwidth._proof(tid) == 64.5
    node, name, params, what = asked[0]
    assert (node, name, what) == (host, "probe_run", "silent-look") and params["HOST"] == "10.9.9.2" and params["BYTES"] == "4000000" and params["STREAMS"] == "2" and params["SECS"] == "2" and params["KEY"] == "k1k1k1k1"
    assert params["PORT"] == str(bandwidth.LINK_PORT) and params["DIR"] == "d" and params["UDPN"] == "0"
    other, _ = _tunnel("l5b", inner="10.9.9.6")                             # (never measured: no sink on the foreign server yet)
    assert bandwidth._proof(other) is None and len(asked) == 1


# ------------------------------------------------------------------ the watch of a drop
def test_the_watch_of_a_drop_backs_off_and_a_stall_keeps_its_twenty_minutes():
    w = bandwidth.watch_after
    assert w(1000, 1000) == bandwidth.WATCH_AFTER == 1200 and w(1000, 1000 + 3599) == 1200 and w(1000, 1000 + 3600) == 3600 and w(1000, 1000 + 6 * 3600 - 1) == 3600 and w(1000, 1000 + 6 * 3600) == 3 * 3600
    assert w(1000, 1000 + 86400, 0.2) == 1200 and w(None, 5000) == 1200 and w(1000, 1000 + 86400, 30.0) == 3 * 3600
    now = int(time.time())
    hist = [[now - 86400 + i, 100.0, None] for i in range(6)]

    def after(age, down):
        bw = {"m": bandwidth.METHOD, "how": "link", "hist": [list(x) for x in hist], "drop": {"since": now - age, "from": 100.0, "now": 30.0}}
        new, change = bandwidth.add_sample(bw, now, down, None, "link")
        assert new["state"] == "drop" and change == ""
        return new["next_at"] - now

    assert after(600, 30.0) == 1200 and after(2 * 3600, 30.0) == 3600 and after(7 * 3600, 30.0) == 3 * 3600 and after(7 * 3600, 0.1) == 1200          # (the last: nothing moves - looked at every 20 minutes as before)
    fresh, change = bandwidth.add_sample({"m": bandwidth.METHOD, "how": "link", "hist": [list(x) for x in hist], "suspect": True}, now, 30.0, None, "link")
    assert change == "drop" and fresh["next_at"] == now + 1200             # a NEW drop: the first hour is watched as before
    slow = {"m": bandwidth.METHOD, "how": "link", "hist": [], "slow": {"since": now - 8 * 3600, "now": 9.0}}
    assert bandwidth.add_sample(slow, now, 9.0, None, "link")[0]["next_at"] == now + 3 * 3600


def _door(tag, bw):
    return _tunnel(tag, record={"test_port": 39610, "bw": bw}, secrets={"test_key": "abcd"}, typ="backpack", transport="wss")[0]


def test_the_users_bring_the_watch_of_an_old_drop_forward_when_they_carry_the_usual_level_again(monkeypatch):
    now = int(time.time())
    tid = _door("l6", {"state": "drop", "down": 30.0, "at": now - 4000, "next_at": now + 6800, "ref": 100.0, "drop": {"since": now - 30000, "from": 100.0, "now": 30.0}})
    peak = {"v": 50.0}
    monkeypatch.setattr(bandwidth, "_live_peak", lambda i, n: peak["v"])
    assert tid not in bandwidth._due(now)                                  # the users carry half: the watch waits for its three hours
    peak["v"] = 85.0
    assert tid in bandwidth._due(now)                                      # 80 % of the usual level, an hour after the last test: measured now
    young = _door("l6b", {"state": "drop", "down": 30.0, "at": now - 1500, "next_at": now + 2100, "ref": 100.0, "drop": {"since": now - 9000, "from": 100.0, "now": 30.0}})
    assert young not in bandwidth._due(now)                                # (never sooner than an hour after the last test: the same answer is not asked for every 20 minutes)
    slow = _door("l6c", {"state": "slow", "down": 9.0, "at": now - 4000, "next_at": now + 6800, "slow": {"since": now - 30000, "now": 9.0}})
    peak["v"] = 31.0
    assert slow not in bandwidth._due(now)
    peak["v"] = 33.0
    assert slow in bandwidth._due(now)                                     # a very slow one: when the users carry 32 Mb/s


def test_a_tunnel_that_is_only_learning_is_not_measured_every_minute(monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(bandwidth, "_live_peak", lambda i, n: None)
    proved = _door("l7", {"state": "learning", "down": 8.0, "at": now - 120, "next_at": now + 86400, "suspect": False})          # the little test read 8 Mb/s while the users carried more: "learning", nothing to confirm
    waits = _door("l7b", {"state": "learning", "down": 8.0, "at": now - 120, "next_at": now + 86400, "suspect": True})           # the first very slow sample: its second one comes after a minute
    assert waits in bandwidth._due(now) and proved not in bandwidth._due(now)


# ------------------------------------------------------------------ the cap of the job's door tests
def test_the_jobs_door_test_stops_a_stream_by_bytes_and_a_test_by_hand_does_not(monkeypatch):
    tid, _ = _tunnel("l8", record={"test_port": 39602}, secrets={"test_key": "abcd"}, typ="backpack", transport="wss")
    caps = []
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(bo, "run_action", lambda *a, **k: "SINK_OK")
    monkeypatch.setattr(bo, "_probe", lambda iran, port, key, secs=0, streams=8, pings=3, to=1.2, cap=None: caps.append((secs, cap)) or {"latency_ms": 40.0, "jitter_ms": 1.0, "loss_pct": 0.0, "down_mbps": 300.0, "up_mbps": 200.0})
    monkeypatch.setattr(bandwidth, "note_quality", lambda i, q: None)
    monkeypatch.setattr(knowledge, "note_quality", lambda i, q: None)
    bo.quality(tid, secs=4)                                                # by hand

    with bo.capped_door():                                                 # the bandwidth job, the look into a silent tunnel
        bo.quality(tid, secs=4)
        bo.quality(tid, secs=0)                                            # (the pings move nothing: no cap to give)

    bo.quality(tid, secs=4)
    assert caps == [(4, None), (4, bo.PAIR_STREAM_CAP), (0, None), (4, None)] and bo.PAIR_STREAM_CAP == (24_000_000, 20_000_000)


def test_the_bandwidth_job_measures_inside_the_cap(monkeypatch):
    seen = []
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(jobs, "stopping", lambda: False)
    monkeypatch.setattr(autopilot, "quiet_now", lambda: False)
    monkeypatch.setattr(bandwidth, "_zero_watch", lambda: None)
    monkeypatch.setattr(bandwidth, "_due", lambda now: [7])
    monkeypatch.setattr(testbudget, "allow", lambda level="routine", now=None: True)
    monkeypatch.setattr(bandwidth, "_no_sample", lambda i: False)
    monkeypatch.setattr(bandwidth, "_server_busy_for", lambda i, now: False)
    monkeypatch.setattr(bandwidth, "_upgrade_check", lambda i: None)
    monkeypatch.setattr(bandwidth, "measure", lambda i: seen.append((i, bo._DOOR_CAP.get())) or ({"down": 200.0, "ref": 210.0, "state": "ok"}, ""))
    bandwidth.run()
    assert seen == [(7, True)] and bo._DOOR_CAP.get() is False


# ------------------------------------------------------------------ the two repairs
def test_the_two_repairs_that_read_the_delay_and_the_loss_ask_the_pings_only(monkeypatch):
    got = []
    monkeypatch.setattr(tunnel_test, "quality", lambda tid, speed=True: got.append(speed) or {"latency_ms": 50.0, "jitter_ms": 2.0, "loss_pct": 0.0})
    assert comeback._score_of(7) == tunnel_test.score(50.0, 2.0, 0.0, None) and got == [False]
    src = Path(autopilot.__file__).read_text(encoding="utf-8")
    assert "q = tunnel_test.quality(tunnel_id, speed=False)" in src and "tunnel_test.quality(tunnel_id)\n" not in src


# ------------------------------------------------------------------ the Doctor's own builds and pair tests
def _pair(tag):
    n = next(N)

    with session() as db:
        i, f = Server(name=f"ir-{tag}", host=f"203.0.113.{n}", role="iran", online=True), Server(name=f"fo-{tag}", host=f"198.51.100.{n}", role="foreign", online=True)
        db.add_all([i, f])
        db.flush()
        return i.id, f.id


def test_a_pair_test_the_doctor_starts_is_capped_and_one_by_hand_is_not(monkeypatch):
    monkeypatch.setattr(tunnel_test, "_compare_worker", lambda job: None)
    tunnel_test._COMPARE.clear()
    by_hand = tunnel_test.compare_start(1, 2, ["tcpmux"])
    assert tunnel_test._COMPARE[by_hand]["capped"] is False
    tunnel_test._COMPARE.clear()

    with bo.automatic():
        own = tunnel_test.compare_start(1, 2, ["tcpmux"])

    assert tunnel_test._COMPARE[own]["capped"] is True and bo.automatic_now() is False
    tunnel_test._COMPARE.clear()


def test_a_build_the_doctor_starts_is_capped_and_one_by_hand_is_not(monkeypatch):
    built = []
    ir, fo = _pair("b1")
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(bo.threading, "Thread", lambda *a, **k: built.append(k["args"][0]) or type("T", (), {"start": lambda self: None})())
    bo.start_build(ir, fo, "8072", "chisel", "ws")                         # Create tunnel, by hand
    bo._BUILDING.clear()

    with bo.automatic():                                                   # a repair, a change of type, a move
        bo.start_build(ir, fo, "8072", "chisel", "ws")

    bo._BUILDING.clear()
    assert [b.capped for b in built] == [False, True]
    src = Path(autopilot.__file__).read_text(encoding="utf-8")
    assert src.count("with build_other.automatic():") == 3                 # the build of `_build_kind` and the two pair tests of a repair


def test_the_speed_test_of_a_build_is_the_first_bandwidth_sample_and_a_flow_that_has_just_built_does_not_measure_again(monkeypatch):
    ir, fo = _pair("b2")

    with session() as db:
        i, f = db.get(Server, ir), db.get(Server, fo)
        db.expunge(i)
        db.expunge(f)

    facts = {"units": [], "tcp": set(), "udp": set(), "ufw": False, "root": True, "python": True, "arch": "x86_64", "ips": []}
    monkeypatch.setattr(bo, "_node", lambda s: s.host)
    monkeypatch.setattr(bo, "_preflight", lambda b, i_, f_: (dict(facts), dict(facts)))
    monkeypatch.setattr(bo.engines, "ensure_on_node", lambda n, e: False)
    monkeypatch.setattr(bo, "_install_sink", lambda b, f_, k, bind="": None)
    monkeypatch.setattr(bo, "run_action", lambda n, a, p=None, timeout=0: f"PIN={'ab' * 32}\n" if a == "xtun_prepare" else "")
    monkeypatch.setattr(bo, "_put", lambda n, path, text, mode: None)
    monkeypatch.setattr(bo, "_start", lambda n, label, unit, b: None)
    monkeypatch.setattr(bo, "_wait_for_data", lambda b, i_, k, hint, log_node, log_unit, why=None: None)
    monkeypatch.setattr(bo, "_measure", lambda b, i_, k: b.quality.update({"latency_ms": 40.0, "jitter_ms": 1.0, "loss_pct": 0.0, "down_mbps": 310.0, "up_mbps": 120.0, "down1_mbps": 200.0, "score": 80}))
    monkeypatch.setattr(bo, "check_tunnel", lambda tid: None)
    monkeypatch.setattr(bo, "_say", lambda aid, line, done=None, ok=None: None)
    bo._build(bo.Build(aid=1, kind="xray", iran=i, foreign=f, ports=parse_ports("443=2096"), transport="xhttps", name="", opts={}))

    with session() as db:
        t = db.scalar(select(Tunnel).where(Tunnel.type == "xtun"))
        tid, bw = t.id, dict(t.record["bw"])

    assert bw["down"] == 310.0 and bw["how"] == "door" and bandwidth._no_sample(tid) is False          # the row has its number: the bandwidth job does not ask the same test again a minute later
    monkeypatch.setattr(bandwidth, "measure", lambda i_: (_ for _ in ()).throw(AssertionError("measured again")))
    assert bandwidth.measure_or_recent(tid)[0]["down"] == 310.0                                        # a swap or a move that has just built it uses that number

    with session() as db:
        t = db.get(Tunnel, tid)
        t.record = {**t.record, "bw": {**t.record["bw"], "at": int(time.time()) - bandwidth.FRESH_REUSE - 5}}

    monkeypatch.setattr(bandwidth, "measure", lambda i_: ({"down": 99.0}, ""))
    assert bandwidth.measure_or_recent(tid)[0]["down"] == 99.0 and bandwidth.measure_or_recent(None)[0]["down"] == 99.0          # (an older number, or no row: measured)


# ------------------------------------------------------------------ the pull of a Backhaul pair test
def test_the_pull_of_a_backhaul_pair_test_is_short_for_the_doctors_own_test_and_always_counted(monkeypatch):
    ir, fo = _pair("p1")

    with session() as db:
        db.add(Tunnel(name="test-71", type="backhaul", transport="tcpmux", iran_server_id=ir, foreign_server_id=fo, state="up", enabled=False, forwarded_ports=[39400], record={}, secrets={}, foreign_tunnel_ip="10.8.8.2"))
        build = ActionLog(ref="test-71", action="build", source="manual", story=["built"], ok=True, finished_at=int(time.time()))
        db.add(build)
        db.flush()
        build_id = build.id

    asked = []

    def run_script(node, name, params=None, timeout=40):
        asked.append((name, dict(params or {})))
        return "" if name == "gre_pings" else "SPEED=12000000 SIZE=48000000 TIME=4.000 CODE=200\nWHO x"

    monkeypatch.setattr(tunnel_test.time, "sleep", lambda s: None)
    monkeypatch.setattr(tunnel_test, "_say", lambda *a, **k: None)
    monkeypatch.setattr(tunnel_test, "run_action", lambda node, name, params=None, timeout=90: "started")
    monkeypatch.setattr(tunnel_test, "run_script", run_script)
    before = dict(st.get("testbudget").get("by") or {})
    tunnel_test.PULL_OF[901] = (True, "pair-survey")                       # a survey, or a repair of the Doctor
    tunnel_test._run(901, build_id, "test-71")
    assert asked[-1] == ("speed_pull_capped", {"PORT": str(tunnel_test.TEST_PORT), "SECS": "4", "BYTES": "96000000"}) and tunnel_test.RESULTS[901]["down_mbps"] == 96.0 and 901 not in tunnel_test.PULL_OF
    tunnel_test._run(902, build_id, "test-71")                             # by hand: the 12 seconds of before
    assert asked[-1] == ("speed_pull", {"PORT": str(tunnel_test.TEST_PORT)})
    by = st.get("testbudget")["by"]
    assert by["pair-survey"] - before.get("pair-survey", 0) == 48_000_000 and by["pair-test"] - before.get("pair-test", 0) == 48_000_000          # both are counted in the day's volume (neither was)

    with tunnel_test.pull_mode(True, "pair-test"):
        assert tunnel_test._PULL.get() == (True, "pair-test")

    assert tunnel_test._PULL.get() == (False, "pair-test") and tunnel_test.PULL_CAPPED == (4, 96_000_000)


def test_the_capped_pull_script_stops_by_bytes_and_by_seconds_against_a_real_local_sink():
    text = ssh._script_text("speed_pull_capped", {"PORT": "39400", "SECS": "4", "BYTES": "96000000"})
    code = text.split("<<'__NK_PY__'\n", 1)[1].split("\n__NK_PY__", 1)[0]

    with pytest.raises(ValueError):
        ssh._script_text("speed_pull_capped", {"PORT": "39400", "SECS": "4", "BYTES": "1e9"})

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]

    def sink(slow):
        c, _ = srv.accept()
        c.recv(2048)
        c.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n")
        z = b"\0" * 65536

        try:
            while True:
                c.sendall(z)

                if slow:
                    time.sleep(0.05)
        except OSError:
            pass
        finally:
            c.close()

    def pull(secs, cap, slow=False):
        threading.Thread(target=sink, args=(slow,), daemon=True).start()
        out = subprocess.run([sys.executable, "-", str(port), str(secs), str(cap)], input=code, capture_output=True, text=True, timeout=30, check=False).stdout
        m = re.search(r"SPEED=(\d+) SIZE=(\d+) TIME=([\d.]+) CODE=(\d+)", out)
        assert m, out
        return int(m.group(2)), float(m.group(3)), m.group(4)

    size, took, http = pull(5, 3_000_000)
    assert 3_000_000 <= size < 3_600_000 and took < 4 and http == "200"    # stopped by BYTES (the sink never ends)
    size, took, http = pull(1, 10**9, slow=True)
    assert size < 10**9 and 0.9 <= took < 3 and http == "200"              # stopped by SECONDS
    srv.close()
