"""(1.69.310, the owner, 2026-11-28) The Doctor acts for suffering users within minutes: the test budget has a level "users" that a day full of surveys does not close; the change of type for suffering users waits 20 minutes (cause in the
tunnel) or an hour (the tunnel looks healthy) instead of three hours, takes a standby that is READY first when the line loses packets, and also acts on the causes in the tunnel; a lossy repair gives the ready standby the first try;
a tunnel whose users suffer is measured every few hours, not every ten days."""
import pytest
from test_doctor_scenarios import CLEAN, repair
from test_retype_for_users import NOW, _ux, _world, calm  # noqa: F401  (the fixture and the world of 1.69.288's tests: the tunnel `t1` runs as `tcpmux`)

from nikatel.services import (
    autopilot,
    bandwidth,
    knowledge,
    license,
    standby,
    swap,
    testbudget,
    userq,
)

H = 3600
_REAL_ALLOW = testbudget.allow
SB = {"id": 99, "name": "t1-sb", "kind": "bpd:pck", "state": "up", "stale": "", "use": None}


# ------------------------------------------------------------------ the budget
def test_the_users_level_of_the_budget_is_not_closed_by_a_day_full_of_surveys(monkeypatch):
    monkeypatch.setattr(testbudget, "share", lambda now=None: 1.58)
    assert not testbudget.allow("urgent") and not testbudget.allow("routine") and testbudget.allow("users") and testbudget.allow("cut")
    monkeypatch.setattr(testbudget, "share", lambda now=None: testbudget.USERS_SHARE)
    assert not testbudget.allow("users") and testbudget.allow("cut")


# ------------------------------------------------------------------ the pure rules
def test_the_wait_depends_on_where_the_cause_is():
    for code in ("tunnel_loss", "tunnel_slow", "tunnel_delay"):
        assert userq.swap_after(code) == userq.UX_TUNNEL_AFTER

    assert userq.swap_after("beyond") == userq.UX_BEYOND_AFTER
    assert all(userq.swap_after(c) is None for c in ("tunnel_down", "no_service", "iran_busy", "foreign_busy", "foreign_dns", "", "something_new"))          # (no type cures a busy server or a dead name lookup)
    assert userq.UX_TUNNEL_AFTER < userq.UX_BEYOND_AFTER < userq.UX_SWAP_AFTER


def test_swap_wanted_takes_the_wait_of_the_cause_and_keeps_the_old_default():
    f = userq.swap_wanted
    assert f(_ux(since=NOW - 25 * 60), NOW, ["poor"], userq.UX_TUNNEL_AFTER) == ""
    assert "under 20 minutes" in f(_ux(since=NOW - 10 * 60), NOW, ["poor"], userq.UX_TUNNEL_AFTER)
    assert "under 1 hour" in f(_ux(since=NOW - 30 * 60), NOW, ["poor"], userq.UX_BEYOND_AFTER)
    assert "under 3 hours" in f(_ux(since=NOW - 30 * 60), NOW, ["poor"])                              # (no `after`: as before)
    assert "many tunnels" in f(_ux(since=NOW - 25 * 60), NOW, ["poor", "bad", "good", "good"], userq.UX_TUNNEL_AFTER)          # (the fleet rule is kept)


def test_the_candidate_for_suffering_users_comes_from_the_ready_standby_first_when_the_cause_is_in_the_tunnel():
    f = userq.users_candidate
    proven = {"kind": "wssmux", "down_mbps": 120.0, "steady": 80}
    assert f("tcpmux", SB, None, proven, True, 75)[1] == "standby" and f("tcpmux", SB, None, proven, True, 75)[0]["kind"] == "bpd:pck"
    assert f("tcpmux", SB, None, proven, False, 75) == (proven, "faster")                              # (the tunnel looks healthy: the known faster type, as before)
    assert f("tcpmux", SB, None, None, False, 75)[1] == "standby"
    assert f("tcpmux", None, None, None, True, 75) == (None, "") and f("tcpmux", SB, None, None, True, 75, allowed=lambda k: False) == (None, "")

    for bad in ({**SB, "state": "mending"}, {**SB, "stale": "it no longer fits"}, {**SB, "use": {"at": 1}}, {**SB, "kind": "tcpmux"}, {**SB, "kind": ""}):          # (not up, stale, carries users, the type that runs now)
        assert f("tcpmux", bad, None, None, True, 75) == (None, "")

    assert f("tcpmux", SB, 40, None, True, 75) == (None, "") and f("tcpmux", SB, 75, None, True, 75)[1] == "standby"            # (the memory calls it UNSTEADY / steady enough)
    assert f("tcpmux", SB, 40, proven, True, 75) == (proven, "faster")                                  # (an unsteady standby is passed over for the proven type)


def test_the_story_says_what_the_doctor_does_next():
    ux = _ux(since=NOW - 5 * 60)
    assert "15 minutes from now" in userq.next_step("tunnel_loss", ux, NOW) and "ready standby first" in userq.next_step("tunnel_loss", ux, NOW)
    assert "55 minutes from now" in userq.next_step("beyond", ux, NOW)
    assert "at its next round" in userq.next_step("tunnel_slow", _ux(since=NOW - H), NOW)
    assert "does not cure" in userq.next_step("foreign_busy", ux, NOW) and "does not try one" in userq.next_step("foreign_dns", ux, NOW)


def test_a_ready_standby_goes_first_in_a_lossy_repair_unless_it_cannot():
    f = autopilot.standby_kind_for_lossy
    assert f(SB, "tcpmux", None) == "bpd:pck" and f(SB, "tcpmux", knowledge.STEADY_OK) == "bpd:pck"
    assert f(None, "tcpmux", None) == "" and f({}, "tcpmux", None) == ""
    assert f(SB, "bpd:pck", None) == ""                                                                  # (it is the type that runs now)
    assert f(SB, "tcpmux", knowledge.STEADY_OK - 1) == ""                                                # (the memory calls it UNSTEADY)
    assert f(SB, "tcpmux", None, allowed=lambda k: False) == ""                                          # (the licence)

    for bad in ({**SB, "state": "mending"}, {**SB, "stale": "x"}, {**SB, "use": {"at": 1}}):
        assert f(bad, "tcpmux", None) == ""


def test_a_tunnel_whose_users_suffer_is_measured_every_few_hours_not_every_ten_days():
    nxt = NOW + 9 * 86400
    ux = {"grade": "poor", "since": NOW - 30 * 60}
    assert bandwidth.users_due(ux, NOW - 5 * H, nxt, NOW) == (NOW - 5 * H + bandwidth.USERS_MEASURE_EVERY, True)          # (tested 5 hours ago: due)
    assert bandwidth.users_due(ux, NOW - H, nxt, NOW)[0] > NOW                                           # (tested an hour ago: not yet)
    assert bandwidth.users_due({**ux, "grade": "bad"}, NOW - 5 * H, nxt, NOW)[1] is True
    assert bandwidth.users_due({"grade": "good", "since": NOW - 5 * H}, NOW - 5 * H, nxt, NOW) == (nxt, False)
    assert bandwidth.users_due({"grade": "poor", "since": NOW - 60}, NOW - 5 * H, nxt, NOW) == (nxt, False)              # (younger than USERS_MEASURE_AFTER: a bad moment)
    assert bandwidth.users_due({"grade": "poor"}, NOW - 5 * H, nxt, NOW) == (nxt, False)


# ------------------------------------------------------------------ the job
def _loss(monkeypatch, loss=12.0):
    f = userq._facts(0)
    monkeypatch.setattr(userq, "_facts", lambda tid: {**f, "loss": loss})


@pytest.fixture
def ready(calm, monkeypatch):  # noqa: F811
    """`calm` plus a standby that is ready (bpd:pck) and every type allowed."""
    monkeypatch.setattr(userq, "_ready_standby", lambda name: SB)
    monkeypatch.setattr(license, "tunnel_kind_allowed", lambda k: True)
    return calm


def test_a_line_that_loses_packets_goes_to_the_ready_standby_after_twenty_minutes(ready, monkeypatch):
    started = ready
    _world(since=NOW - 25 * 60)
    _loss(monkeypatch)
    assert userq.retype_for_users(NOW) == ["t1"]
    (label, fn, args, kw), = started
    assert label == "t1" and fn == "_run_retype" and args[1:3] == ("bpd:pck", "tcpmux") and args[4] is True and args[5] is False
    assert args[6] is None and args[7] == {"score": None, "loss": 12.0} and kw == {"action": "autopilot", "source": "auto"}          # (judged by its own delay and loss, as the repair of a lossy tunnel does)
    assert "puts the cause in the tunnel" in args[3] and "standby (bpd:pck) is already built" in args[3] and "for 25 minutes" in args[3]


def test_nothing_is_done_before_the_wait_of_the_cause_has_passed(ready, monkeypatch):
    started = ready
    _world(since=NOW - 15 * 60)
    _loss(monkeypatch)
    assert userq.retype_for_users(NOW) == [] and started == []                                           # (a line that loses packets: 20 minutes)
    assert userq.retype_for_users(NOW + 6 * 60) == ["t1"]                                                # (21 minutes of suffering: now)


def test_a_healthy_looking_tunnel_waits_an_hour_and_then_takes_the_known_faster_type_before_the_standby(ready):
    started = ready
    _world(since=NOW - 30 * 60)
    assert userq.retype_for_users(NOW) == [] and started == []                                           # (it was three hours; an hour now)
    assert userq.retype_for_users(NOW + 40 * 60) == ["t1"]
    assert started[0][2][1] == "wssmux" and started[0][2][6] is None and started[0][2][7] is None        # (the faster type of the memory first, asked for its speed as before)


def test_a_healthy_looking_tunnel_with_no_faster_type_known_tries_the_ready_standby_judged_by_what_it_carries(ready, monkeypatch):
    started = ready
    monkeypatch.setattr(bandwidth, "_faster_row", lambda snap, cur, f, now: (None, []))
    _world(since=NOW - 70 * 60)
    assert userq.retype_for_users(NOW) == ["t1"]
    args = started[0][2]
    assert args[1] == "bpd:pck" and args[6] == 0.0 and args[7] is None and "while the tunnel itself is healthy" in args[3]          # (no speed gain over a number that hides the fault; no loss proof)


def test_the_day_s_budget_does_not_hold_suffering_users_up_to_three_times_the_budget(ready, monkeypatch):
    started = ready
    _world(since=NOW - 25 * 60)
    _loss(monkeypatch)
    monkeypatch.setattr(testbudget, "allow", _REAL_ALLOW)
    monkeypatch.setattr(testbudget, "share", lambda now=None: 1.58)                                      # (the day the owner saw: 158 %)
    assert userq.retype_for_users(NOW) == ["t1"]
    monkeypatch.setattr(userq, "_UX_TRIED", {})
    started.clear()
    monkeypatch.setattr(testbudget, "share", lambda now=None: 3.2)
    assert userq.retype_for_users(NOW) == [] and started == []


def test_a_cause_no_type_cures_is_left_alone(ready, monkeypatch):
    started = ready
    _world(since=NOW - 5 * H)
    f = userq._facts(0)
    monkeypatch.setattr(userq, "_facts", lambda tid: {**f, "foreign": {"name": "fi1", "cpu": 92}})
    assert userq.retype_for_users(NOW) == [] and started == []                                           # (a busy foreign server: no type of the tunnel cures it)
    monkeypatch.setattr(userq, "_facts", lambda tid: {**f, "dns_ms": 4000})
    assert userq.retype_for_users(NOW) == [] and started == []                                           # (a dead name lookup)


def test_a_tunnel_with_a_cause_in_it_is_tried_again_after_two_hours_not_six(ready, monkeypatch):
    started = ready
    _world(since=NOW - 25 * 60)
    _loss(monkeypatch)
    assert userq.retype_for_users(NOW) == ["t1"] and userq.retype_for_users(NOW + 600) == [] and len(started) == 1
    assert userq.retype_for_users(NOW + userq.UX_TUNNEL_GAP + 1) == ["t1"]                               # (the rails of the swap itself - once in 24 hours - are the Doctor's own and stay)


# ------------------------------------------------------------------ the whole repair of a lossy route (the scripted fleet of test_doctor_scenarios)
def _with_standby(monkeypatch, s=SB):
    monkeypatch.setattr(standby, "_view", lambda name: {"p": None, "s": s})
    monkeypatch.setattr(license, "tunnel_kind_allowed", lambda k: True)


def test_a_busy_lossy_tunnel_with_a_ready_standby_goes_to_it_first_and_no_type_is_tested(monkeypatch):
    _with_standby(monkeypatch)
    r = repair(monkeypatch, cause="lossy_route", candidates=(CLEAN,), busy=True)
    assert r.healed and r.path == ["switch+"] and r.tried[-1]["kind"] == "bpd:pck"
    assert r.calls[-1] == "beside:bpd:pck" and not any(c.startswith("test:") for c in r.calls) and "move" not in r.calls and "quiet?" not in r.calls        # (no test of the types, no cut, no move)
    assert r.lossy == {"score": None, "loss": None} and r.said_has("standby that is ready (bpd:pck)")


@pytest.mark.parametrize("outcome", [swap.REJECTED, swap.CANNOT])
def test_a_standby_that_does_not_take_over_falls_through_to_the_usual_test_of_the_types(monkeypatch, outcome):
    _with_standby(monkeypatch)
    r = repair(monkeypatch, cause="lossy_route", candidates=(CLEAN,), busy=True, beside=outcome)
    beside = [c for c in r.calls if c.startswith(("beside:", "test:"))]
    assert beside[0] == "beside:bpd:pck" and beside[1].startswith("test:") and beside[2] == "beside:tcp"                  # (the standby first, then the six types, then the best of them beside, as before)
    assert r.said_has("The ready standby did not take over")


def test_a_ready_standby_does_not_go_first_when_it_cannot(monkeypatch):
    _with_standby(monkeypatch, {**SB, "kind": "tcpmux"})                                                                # (it is the type that runs now)
    r = repair(monkeypatch, cause="lossy_route", candidates=(CLEAN,), busy=True)
    assert r.calls[-1] == "beside:tcp" and any(c.startswith("test:") for c in r.calls) and not r.said_has("standby that is ready")

    _with_standby(monkeypatch, {**SB, "state": "mending"})
    r = repair(monkeypatch, cause="lossy_route", candidates=(CLEAN,), busy=True)
    assert r.calls[-1] == "beside:tcp" and not r.said_has("standby that is ready")

    _with_standby(monkeypatch)
    r = repair(monkeypatch, cause="lossy_route", candidates=(CLEAN,), busy=True, steady=knowledge.STEADY_OK - 1)         # (the memory calls it UNSTEADY)
    assert "beside:bpd:pck" not in r.calls


def test_a_tunnel_that_carries_nobody_keeps_the_old_way_even_with_a_ready_standby(monkeypatch):
    _with_standby(monkeypatch)
    r = repair(monkeypatch, cause="lossy_route", candidates=(CLEAN,), replace=True)
    assert r.healed and r.calls[-2:] == ["quiet?", "replace:tcp"] and not any(c.startswith("beside:") for c in r.calls)


# ------------------------------------------------------------------ 1.69.449: nobody gets through a tunnel that looks healthy
def test_a_tunnel_nobody_gets_through_is_told_from_one_that_only_has_a_bad_config():
    """1.69.449 - 2027-01-01: a config was down for 105 minutes while its tunnel passed every check; the Doctor waited for the grade, then 20 minutes, then an hour."""
    f, now = userq.users_cut_off, NOW
    t = {"state": "up", "state_since": now - 5000}
    c = {"name": "C1", "status": "down", "status_since": now - 200, "checked_at": now - 20}
    assert f(t, [c], 1, 20, now) == "" and f(t, [c, {**c, "name": "C2"}], 2, 20, now) == ""
    assert "answers" in f(t, [c, {**c, "name": "C2", "status": "up"}], 1, 20, now)                 # one config gets through: the tunnel carries, that config has a reason of its own
    assert "under three minutes" in f(t, [{**c, "status_since": now - 100}], 1, 20, now)
    assert "not tested lately" in f(t, [{**c, "checked_at": now - 900}], 1, 20, now)               # the probe itself is silent
    assert "not up" in f({"state": "down", "state_since": now - 500}, [c], 1, 20, now) and "not up" in f({"state": "degraded", "state_since": now - 500}, [c], 1, 20, now)
    assert "not up" in f({"state": "up", "state_since": now - 20}, [c], 1, 20, now)                # it only just came back
    assert "no config" in f(t, [], 0, 20, now)
    assert "many configs" in f(t, [c], 8, 20, now) and f(t, [c], 6, 20, now) == "" and f(t, [c], 2, 2, now) == ""          # a wide trouble is not the type of one tunnel; under three configs no share is judged


def _cut_world(monkeypatch, status="down", since=NOW - 240, others=6):
    from nikatel.db import session
    from nikatel.models import Config, Tunnel

    ids = _world(grade="good")

    with session() as db:
        db.get(Tunnel, ids["t1"]).state_since = NOW - 5000
        db.add(Config(name="C1", tunnel="t1", status=status, status_since=since, checked_at=NOW - 20))

        for i in range(others):
            db.add(Config(name=f"O{i}", tunnel="", status="up", status_since=NOW - 9000, checked_at=NOW - 20))

    monkeypatch.setattr(userq.jobs, "stopping", lambda: False)
    monkeypatch.setattr(userq, "_CUT_TRIED", {})
    monkeypatch.setattr(autopilot, "repairing_names", list)
    monkeypatch.setattr(swap, "_RUNNING", set())
    return ids


def test_a_cut_config_on_a_healthy_looking_tunnel_gets_the_ready_standby_after_three_minutes(ready, monkeypatch):
    started = ready
    _cut_world(monkeypatch)
    assert userq.cut_lane(NOW) == ["t1"]
    (label, fn, args, kw), = started
    assert label == "t1" and fn == "_run_retype" and args[1:3] == ("bpd:pck", "tcpmux") and args[4] is True and args[5] is False
    assert args[6] == 0.0 and args[7] is None and kw == {"action": "autopilot", "source": "auto"}          # judged by what it carries, not by a speed gain
    assert "Nobody gets through t1" in args[3] and "(C1) has been down for 4 minutes" in args[3] and "standby (bpd:pck) is already built" in args[3]
    assert userq.cut_lane(NOW + 600) == [] and len(started) == 1                                   # once an hour per tunnel
    assert userq.cut_lane(NOW + userq.CUT_GAP + 1) == [] and len(started) == 1                      # (by then the config's tests are old: the probe must say it again)


@pytest.mark.parametrize("case", ["young", "answers", "no_standby", "same_kind", "standby_used", "handed", "repairing", "swapping", "protected", "off", "read_only", "storm", "wide"])
def test_the_cut_lane_leaves_everything_else_alone(ready, monkeypatch, case):
    from nikatel.config import get_settings
    from nikatel.db import session
    from nikatel.models import Config, Tunnel
    from nikatel.services import actions
    from nikatel.services import tunnels as tun

    started = ready
    ids = _cut_world(monkeypatch, since=NOW - (60 if case == "young" else 240), status="up" if case == "answers" else "down")
    monkeypatch.setattr(tun, "HANDED", {"t1"} if case == "handed" else set())

    if case == "no_standby":
        monkeypatch.setattr(userq, "_ready_standby", lambda name: None)
    elif case == "same_kind":
        monkeypatch.setattr(userq, "_ready_standby", lambda name: {**SB, "kind": "tcpmux"})
    elif case == "standby_used":
        monkeypatch.setattr(userq, "_ready_standby", lambda name: {**SB, "use": {"since": 1}})
    elif case == "repairing":
        monkeypatch.setattr(autopilot, "repairing_names", lambda: ["t1"])
    elif case == "swapping":
        monkeypatch.setattr(swap, "_RUNNING", {"t1"})
    elif case == "protected":
        with session() as db:
            t = db.get(Tunnel, ids["t1"])
            t.record = {**(t.record or {}), "protected": True}
    elif case == "off":
        monkeypatch.setattr(actions, "doctor_mode", lambda: "off")
    elif case == "read_only":
        monkeypatch.setattr(get_settings(), "read_only", True)
    elif case == "storm":
        monkeypatch.setattr(autopilot, "quiet_now", lambda: True)
    elif case == "wide":
        with session() as db:
            for c in db.query(Config).filter(Config.name.like("O%")).limit(4):
                c.status = "down"

    assert userq.cut_lane(NOW) == [] and started == []
