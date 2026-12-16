"""The Doctor leaves a good tunnel alone and changes a bad one fast (1.69.356, the owner, 2026-12-16). One tunnel was changed four times in an afternoon, there and back, for ONE speed test of noon that had measured another tunnel;
then, when it really crawled at 8 Mb/s, nothing was done, because the type that gave 1000 Mb/s on the pair was called unsteady (94, 1018, 966: every test passed) and its standby was of its own type."""
import time
from datetime import datetime, timezone

import pytest

from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Config, Server, Tunnel
from nikatel.services import (
    actions,
    autopilot,
    bandwidth,
    configs,
    dnscache,
    doctor,
    duel,
    knowledge,
    standby,
    swap,
    testbudget,
    userq,
)

NOW = 1_800_000_000
H = 3600


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def config(now, *last, down=None):
    """A config that usually gives 90 Mb/s; `last`: its latest tests [(seconds ago, Mb/s)], the last one is the newest."""
    hist = [[now - 6 * 86400 + i, v, 10.0] for i, v in enumerate((90.0, 92.0, 88.0, 91.0, 90.0, 90.0))] + [[now - ago, v, 10.0] for ago, v in last]
    return Config(name="c1", down_mbps=last[-1][1] if down is None else down, up_mbps=5.0, speed_at=iso(now - last[-1][0]), meta={"speed_hist": hist})


# ------------------------------------------------------------------ a speed test of a config
def test_a_speed_test_from_before_the_tunnel_was_built_says_nothing_about_it():
    c = config(NOW, (5 * H, 11.0), (4 * H, 10.0))
    assert userq._speed_of(c, NOW)["confirmed"] is True and userq._speed_of(c, NOW, NOW - 6 * H)["confirmed"] is True
    assert userq._speed_of(c, NOW, NOW - 3 * H) is None                                                     # (the tunnel was built an hour after the test: it measured another tunnel)
    assert userq._speed_of(c, NOW, NOW - 4 * H - 600)["confirmed"] is False                                 # (only the second test is of this tunnel)


def test_one_slow_speed_test_is_not_believed_two_in_a_row_are():
    good = {"n": 60, "up_share": 1.0, "ping": 100.0, "ref": 100.0}
    once, twice = userq._speed_of(config(NOW, (600, 10.0)), NOW), userq._speed_of(config(NOW, (1800, 12.0), (600, 10.0)), NOW)
    assert userq.speed_low(once) and once["confirmed"] is False and userq.config_issue("up", 9999, good, once) == ("good", "")
    assert userq.config_issue("up", 9999, good, twice) == ("slow_speed", "speed 10 Mb/s (usually 90)")
    assert userq._speed_of(config(NOW, (1800, 12.0), (600, 85.0)), NOW)["confirmed"] is True and not userq.speed_low(userq._speed_of(config(NOW, (1800, 12.0), (600, 85.0)), NOW))      # (the second one was fine: nothing is wrong)
    assert userq._speed_of(config(NOW, (20 * H, 12.0), (600, 10.0)), NOW)["confirmed"] is False             # (yesterday's slow test confirms nothing)


def test_only_a_fresh_slow_test_without_a_second_one_is_asked_again_and_not_in_a_loop():
    low, sure, fine = {"down": 10.0, "ref": 90.0, "age": 600, "confirmed": False}, {"down": 10.0, "ref": 90.0, "age": 600, "confirmed": True}, {"down": 80.0, "ref": 90.0, "age": 600, "confirmed": False}
    due = userq.ask_due
    assert due([(1, "a", None), (2, "b", fine), (3, "c", sure), (4, "d", low), (5, "e", low)], {}, NOW) == (4, "d")
    assert due([(4, "d", low), (5, "e", low)], {4: NOW - 60}, NOW) == (5, "e") and due([(4, "d", low)], {4: NOW - 60}, NOW) is None
    assert due([(4, "d", low)], {4: NOW - userq.SPEED_ASK_GAP}, NOW) == (4, "d")
    assert due([(4, "d", {**low, "age": 13 * H})], {}, NOW) is None                                         # (an old test is not worth a new one)


def world(speeds, built_ago=H, record=None):
    """One tunnel on port 80 built `built_ago` seconds ago and the config c1 that rides it, with its latest speed tests."""
    now = int(time.time())

    with session() as db:
        ir, fr = Server(name="ir1", host="203.0.113.10", role="iran", online=True), Server(name="fi1", host="203.0.113.50", role="foreign", online=True)
        db.add_all([ir, fr])
        db.flush()
        t = Tunnel(name="t1", type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=fr.id, state="up", forwarded_ports=[80], record=record or {}, created_at=now - built_ago)
        c = config(now, *speeds)
        c.status, c.status_since, c.enabled = "up", now - 86400, True
        c.meta = {**c.meta, "address": "203.0.113.10", "port": 80}
        db.add_all([t, c])
        db.flush()
        return t.id, c.id, ir.id, fr.id


@pytest.fixture
def probe_world(monkeypatch):
    asked, spent = [], []
    monkeypatch.setitem(dnscache.CACHE, "rows", [])
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "fix")
    monkeypatch.setattr(autopilot, "quiet_now", lambda: False)
    monkeypatch.setattr(testbudget, "allow", lambda level="routine", now=None: True)
    monkeypatch.setattr(testbudget, "spend", lambda n, what="probe", now=None: spent.append((n, what)))
    monkeypatch.setattr(configs, "speedtest", lambda cid: asked.append(cid) or "ok")
    monkeypatch.setattr(userq, "_ASKED", {})
    monkeypatch.setattr(userq.threading, "Thread", lambda target, **k: type("T", (), {"start": lambda self: target()})())
    return asked, spent


def test_the_probe_is_asked_once_more_and_the_test_is_counted(probe_world):
    asked, spent = probe_world
    _, cid, _, _ = world([(600, 10.0)])
    now = int(time.time())
    assert userq._ask_again(now) == "c1" and asked == [cid] and spent == [(configs.SPEEDTEST_BYTES, "config-speed")]
    assert userq._ask_again(now + 300) == "" and len(asked) == 1                                            # (not at every round)


def test_the_probe_is_not_asked_for_a_test_of_another_tunnel_or_when_the_doctor_is_off(probe_world, monkeypatch):
    asked, _ = probe_world
    world([(2 * H, 10.0)], built_ago=H)
    now = int(time.time())
    assert userq._ask_again(now) == "" and userq.read_all(now).popitem()[1]["bad"] == []                    # (the slow test is of the tunnel that was there before)
    with session() as db:
        db.query(Tunnel).one().created_at = now - 3 * H

    monkeypatch.setattr(actions, "doctor_mode", lambda: "off")
    assert userq._ask_again(now) == ""
    monkeypatch.setattr(actions, "doctor_mode", lambda: "fix")
    monkeypatch.setattr(testbudget, "allow", lambda level="routine", now=None: False)
    assert userq._ask_again(now) == "" and asked == []
    monkeypatch.setattr(testbudget, "allow", lambda level="routine", now=None: True)
    assert userq._ask_again(now) == "c1"


# ------------------------------------------------------------------ suffering users
def test_a_crawling_tunnel_is_the_cause_and_not_called_healthy():
    f = {"state": "up", "bw_state": "slow", "bw_text": "8 Mb/s", "n_bad": 1, "known": 1, "iran": {"cpu": 5}, "foreign": {"cpu": 5}, "loss": 0.0}
    code, text = userq.explain_users(f)
    assert code == "tunnel_slow" and "very slow (8 Mb/s)" in text and userq.swap_after(code) == userq.UX_TUNNEL_AFTER
    assert userq.explain_users({**f, "bw_state": "ok"})[0] == "beyond"


@pytest.fixture
def suffering(monkeypatch):
    started, facts = [], {"name": "t1", "state": "up", "now": 900.0, "live": 0, "iran": {"name": "ir1", "cpu": 7}, "foreign": {"name": "fi1", "cpu": 9}, "loss": 0.0, "rtt": 93.0, "rtt_ref": 93.0, "dns_ms": None,
                          "no_service": [], "bw_state": "ok", "bw_text": "900 Mb/s", "n_bad": 1, "known": 1}
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "fix")
    monkeypatch.setattr(doctor, "mode", lambda: "fix")
    monkeypatch.setattr(autopilot, "quiet_now", lambda: False)
    monkeypatch.setattr(swap, "at_once", lambda: 0)
    monkeypatch.setattr(testbudget, "allow", lambda level="routine", now=None: True)
    monkeypatch.setattr(autopilot, "_snapshot", lambda tid: {"id": tid, "name": "t1", "type": "backhaul", "transport": "tcpmux", "record": {}, "iran_id": 1, "foreign_id": 2})
    monkeypatch.setattr(userq, "_facts", lambda tid: facts)
    monkeypatch.setattr(userq, "_ready_standby", lambda name: {"state": "up", "kind": "bpd:pck"})
    monkeypatch.setattr(bandwidth, "_faster_row", lambda snap, cur, f, now: (None, []))
    monkeypatch.setattr(autopilot, "_start", lambda label, fn, *a, **k: started.append(a[1]) or 1)
    monkeypatch.setattr(userq, "_UX_TRIED", {})
    return started, facts


def grade(g, since):
    return {"ux": {"grade": g, "since": since, "at": int(time.time()), "known": 1, "bad": [{"config": "c1", "issue": "slow_ping", "text": "ping 900 ms (usually 300)"}]}}


def test_a_healthy_tunnel_is_changed_once_for_slow_users_and_not_there_and_back(suffering, monkeypatch):
    started, facts = suffering
    now = int(time.time())
    world([(600, 90.0)], record=grade("poor", now - 5 * H))
    monkeypatch.setattr(doctor, "_state", lambda: {"retype_done": {"t1": now - 4 * H}, "retype_log": {"t1": [now - 4 * H]}})
    assert userq.retype_for_users(now) == [] and started == []                                              # (another type was tried four hours ago and they are still slow: it is not the type)
    facts["bw_state"] = "slow"
    assert userq.retype_for_users(now) == ["t1"] and started == ["bpd:pck"]                                 # (now the tunnel itself crawls: changed, four hours after the last change)


def test_a_healthy_tunnel_that_nobody_gets_through_is_not_held_for_a_day(suffering, monkeypatch):
    started, _ = suffering
    now = int(time.time())
    world([(600, 90.0)], record=grade("bad", now - 5 * H))
    monkeypatch.setattr(doctor, "_state", lambda: {"retype_done": {"t1": now - 4 * H}, "retype_log": {"t1": [now - 4 * H]}})
    assert userq.retype_for_users(now) == ["t1"] and started == ["bpd:pck"]
    assert userq.beyond_hold("beyond", {"grade": "poor"}) and not userq.beyond_hold("beyond", {"grade": "bad"}) and not userq.beyond_hold("tunnel_slow", {"grade": "poor"})


# ------------------------------------------------------------------ the memory of the pair
def entry(*tests, now=NOW):
    """The kept full tests of a type, the newest last: Mb/s, or None for one that failed."""
    hist = [{"at": now - (len(tests) - i) * H, "ok": d is not None, "m": "full", "down": d or 0.0, "lat": 90.0, "loss": 0.0} for i, d in enumerate(tests)]
    return {"last": {"ok": hist[-1]["ok"], "measured": True, "at": hist[-1]["at"], "measure": "full", "score": 70, "error": ""},
            "full": {"score": 70, "latency_ms": 90.0, "jitter_ms": 1.0, "loss_pct": 0.0, "down_mbps": hist[-1]["down"], "up_mbps": None, "at": hist[-1]["at"]}, "hist": hist}


def test_a_type_whose_worst_test_is_still_far_better_saves_a_crawling_tunnel():
    e = entry(93.5, 1017.6, 966.3)
    assert knowledge.stability(e, NOW)["pct"] < knowledge.STEADY_OK and knowledge.floor_of(e, NOW) == 93.5
    assert knowledge.floor_of(entry(93.5, None, 966.3), NOW) is None and knowledge.floor_of(entry(900.0, 966.3), NOW) is None      # (one failed; only two tests)
    row, = knowledge.faster_kinds({"kinds": {"tcpmux": e}}, NOW, "bpd:pck", 7.8)
    assert row["steady"] < knowledge.STEADY_OK and knowledge.dependable(row)
    row, = knowledge.faster_kinds({"kinds": {"tcpmux": entry(22.0, 1017.6, 966.3)}}, NOW, "bpd:pck", 7.8)
    assert not knowledge.dependable(row)                                                                    # (its worst test was no better than three times the crawl: not enough to rely on)
    assert not knowledge.dependable({"steady": None}) and knowledge.dependable({"steady": 80})


def test_the_look_at_a_crawling_tunnel_takes_that_type(monkeypatch):
    monkeypatch.setattr(knowledge, "pair", lambda i, f: {"kinds": {"tcpmux": entry(93.5, 1017.6, 966.3)}})
    row, rows = bandwidth._faster_row({"iran_id": 1, "foreign_id": 2}, "bpd:pck", {"now": 7.8, "live": 0}, NOW)
    assert row["kind"] == "tcpmux" and len(rows) == 1


def test_a_standby_of_the_tunnels_own_type_is_replaced_even_by_a_type_whose_numbers_differ(monkeypatch):
    pair = {"kinds": {"tcpmux": entry(93.5, 1017.6, 966.3), "tcp": entry(300.0, None, 280.0)}}
    better = lambda mine, kinds=("tcp", "tcpmux"), p=pair: standby.better_carrier(list(kinds), "bpd:pck", mine, p, NOW)
    assert better("bpd:pck") == "tcpmux"                                                                    # (tcp failed one of its tests: not taken)
    assert better("bpd:pck", p={"kinds": {"tcp": entry(300.0, None, 280.0)}}) == ""                          # (nothing that passed everything: a standby of the own type still saves the tunnel from a crashed service)
    assert better("bpd:xdi") == ""                                                                          # (another type on the same carrier: the rule of 1.69.326 stays)


# ------------------------------------------------------------------ a good tunnel is left alone
def test_what_a_good_tunnel_is():
    good = knowledge.good_enough
    assert good("", {"grade": "good"}, 0.0, [730.0, 700.0]) and good("", None, None, [None, 250.0])
    assert not good("it is slow", {"grade": "good"}, 0.0, [730.0]) and not good("", {"grade": "fair"}, 0.0, [730.0]) and not good("", {}, 2.0, [730.0])
    assert not good("", {}, 0.0, [730.0, 60.0]) and not good("", {}, 0.0, [None])                            # (the lowest number decides; no number: not called good)


@pytest.mark.parametrize("now_gives, moved", [(730.0, False), (90.0, True)])
def test_a_faster_type_moves_a_weak_tunnel_and_not_a_good_one(suffering, monkeypatch, now_gives, moved):
    started, _ = suffering
    now = int(time.time())
    tid, _, ir, fr = world([(600, 90.0)], record={"bw": {"down": now_gives, "state": "ok"}})
    snap = {"id": tid, "name": "t1", "type": "backhaul", "transport": "tcpmux", "record": {}, "iran_id": ir, "foreign_id": fr, "iran_name": "ir1", "foreign_name": "fi1"}
    monkeypatch.setattr(autopilot, "_snapshot", lambda t: snap)
    monkeypatch.setattr(knowledge, "pair", lambda i, f: {"kinds": {"tcpmux": entry(*[now_gives] * 3, now=now), "tcp": entry(1500.0, 1500.0, 1500.0, now=now)}})
    monkeypatch.setattr(bandwidth, "_UPGRADE_AT", {})
    monkeypatch.setattr(bandwidth, "_cuts_lately", lambda t, n, hours=24: 0)
    bandwidth._upgrade_check(tid)
    assert started == (["tcp"] if moved else [])


def test_a_good_tunnel_gets_no_duel(monkeypatch):
    now = int(time.time())
    tid, _, ir, fr = world([(600, 90.0)], record={"bw": {"down": 730.0, "state": "ok"}})
    old = now - 10 * H
    views = {"t1": {"p": {"id": tid, "off": False, "kind": "tcpmux", "state_since": old, "iran_id": ir, "foreign_id": fr},
                    "s": {"id": 99, "state": "up", "use": None, "stale": "", "parked": False, "kind": "bp:tcpmux", "state_since": old, "lane": {}}}}
    monkeypatch.setattr(standby, "_views", lambda names: views)
    monkeypatch.setattr(knowledge, "pair", lambda i, f: {})
    assert duel._candidates(now) == []

    with session() as db:
        db.get(Tunnel, tid).record = {"bw": {"down": 90.0, "state": "ok"}}

    assert [c["name"] for c in duel._candidates(now)] == ["t1"]
