"""The leftovers of a move (the next version; the owner, 2026-12-02, with a picture of a tunnel and the new tunnel side by side: «why is the tunnel duplicated? if it moved, wasn't the old one deleted?»).

What happened on 2026-12-01: a tunnel was cut for three seconds, the smart repair still went on to the Doctor's own move, the new tunnel was built and the DNS followed - and the last step of the move (wait for the users, remove
the old tunnel, give the new one its name) was killed by a restart of the panel. Nothing took it up again, and the sweep of duplicates cannot judge a tunnel without traffic counters. Three fixes:
  1. the end of a move is written down while it waits and a job finishes it after a restart;
  2. a tunnel without counters is proved quiet by the connections open on its ports;
  3. a tunnel the repair found cut that is up again by itself is not moved."""
import time

import pytest
from sqlalchemy import select
from test_failover import _dns_world, _quality_world, _servers_and_tunnels
from test_janitor import HOUR, OLD, row
from test_move_server import _ranking, _row, _tunnel_move_fakes

from nikatel import jobs
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Tunnel, TunnelCheck
from nikatel.services import autopilot, builder, failover, janitor
from nikatel.services import settings as st

NOW = 1_800_000_000


def names():
    with session() as db:
        return sorted(t.name for t in db.scalars(select(Tunnel)))


def events():
    with session() as db:
        return [(e.level, e.domain, e.text, e.ref) for e in db.scalars(select(Event))]


# ------------------------------------------------------------------ 3. a tunnel that mended itself is not moved
def set_state(tid, state, since):
    with session() as db:
        t = db.get(Tunnel, tid)
        t.state, t.state_since = state, since


def test_a_tunnel_is_recovered_when_it_has_been_up_for_two_minutes():
    ids = _servers_and_tunnels()
    set_state(ids["t2"], "up", NOW - 300)
    assert failover.recovered_by_itself(ids["t2"], NOW)
    set_state(ids["t2"], "up", NOW - 30)
    assert not failover.recovered_by_itself(ids["t2"], NOW)                                  # (up for half a minute: it may drop again)
    set_state(ids["t2"], "up", NOW - failover.RECOVER_HOLD)
    assert failover.recovered_by_itself(ids["t2"], NOW)
    set_state(ids["t2"], "down", NOW - 3000)
    assert not failover.recovered_by_itself(ids["t2"], NOW)
    set_state(ids["t2"], "degraded", NOW - 3000)
    assert not failover.recovered_by_itself(ids["t2"], NOW)
    assert not failover.recovered_by_itself(99999, NOW)                                      # (a tunnel that is not there)


def test_the_doctors_own_repair_of_a_cut_tunnel_that_mended_itself_does_not_move_it(monkeypatch):
    ids = _servers_and_tunnels()
    said = []
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: said.append(line))
    st.put("repair", {"mode": "move"})
    set_state(ids["t2"], "up", NOW - 600)
    monkeypatch.setattr(failover.time, "time", lambda: NOW)
    monkeypatch.setattr(failover, "route_plan", lambda tid, cause: (_ for _ in ()).throw(AssertionError("no plan must be asked for a tunnel that works")))

    for cause in failover.CUT_CAUSES:
        assert failover.move_rung(1, ids["t2"], cause, auto=True) == (True, "recovered")             # (the repair counts it as healed, under a step of its own)

    assert any("works again by itself" in s for s in said) and getattr(failover._RECHECK, "fn", None) is None


def test_a_lossy_route_the_owners_click_and_a_tunnel_that_is_still_down_are_not_stopped(monkeypatch):
    ids = _servers_and_tunnels()
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: None)
    st.put("repair", {"mode": "move"})
    asked = []
    monkeypatch.setattr(failover, "route_plan", lambda tid, cause: asked.append(cause) or (_ for _ in ()).throw(ValueError("no plan")))
    set_state(ids["t2"], "up", NOW - 600)
    monkeypatch.setattr(failover.time, "time", lambda: NOW)
    assert failover.move_rung(1, ids["t2"], "lossy_route", auto=True) == (False, "move")                # (up all the time by nature: judged by the repair as before)
    assert failover.move_rung(1, ids["t2"], "route_cut", auto=False) == (False, "move")                 # (the owner's own click is never stopped)
    set_state(ids["t2"], "down", NOW - 600)
    assert failover.move_rung(1, ids["t2"], "route_cut", auto=True) == (False, "move")                  # (still down)
    assert asked == ["lossy_route", "route_cut", "route_cut"] and getattr(failover._RECHECK, "fn", None) is None


def test_the_move_for_quality_asks_again_after_its_speed_tests(monkeypatch):
    """The tests of the types between the target and the foreign server take minutes: the tunnel may have mended itself meanwhile."""
    ids, said, started, tested = _quality_world(monkeypatch)
    with pytest.raises(failover.Recovered):
        failover.quality_move(1, ids["t2"], "route_cut", 0.0, None, said.append, recheck=lambda: True)

    assert len(tested) == 1 and started == [] and any("works again by itself" in s and "ir2" in s for s in said)           # (the tests were made, nothing was moved)
    assert failover.quality_move(1, ids["t2"], "route_cut", 0.0, None, said.append, recheck=lambda: False) is True and len(started) == 1
    assert failover.quality_move(1, ids["t2"], "quality", 30.0, 120.0, said.append) is True and len(started) == 2        # (no recheck: the move for quality of an up tunnel is as before)
    failover._RECHECK.fn = lambda: True                                                                                   # (the question that `move_rung` leaves for the thread that runs the rung)

    try:
        with pytest.raises(failover.Recovered):
            failover.quality_move(1, ids["t2"], "route_cut", 0.0, None, said.append)
    finally:
        failover._RECHECK.fn = None

    assert len(started) == 2


# ------------------------------------------------------------------ 1. the end of a move
def pair(new_state="up"):
    ids = _servers_and_tunnels()

    with session() as db:
        new = Tunnel(name="t2-mv", type="backhaul", transport="tcpmux", iran_server_id=ids["ir2"], foreign_server_id=ids["fi1"], state=new_state, forwarded_ports=[8075])
        db.add(new)
        db.flush()
        return ids, new.id


def fakes(monkeypatch, quiet=True):
    said, ev = [], []
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: said.append(line))
    monkeypatch.setattr(autopilot, "_wait_quiet", lambda aid, tid, limit=1800, **k: ev.append(("quiet", tid, round(limit, -1))) or quiet)

    def delete(tid, keep_record=False, trash=False, skip_offline=False):
        with session() as db:
            t = db.get(Tunnel, tid)
            ev.append(("delete", t.name, trash))
            db.delete(t)

        return ["Iran: removed", "foreign: removed"]

    monkeypatch.setattr(builder, "delete_tunnel", delete)
    return said, ev


def test_the_end_of_a_move_removes_the_quiet_old_tunnel_and_gives_the_new_one_its_name(monkeypatch):
    ids, new_id = pair()
    _, ev = fakes(monkeypatch)
    errors = []
    began = time.time() - 60
    assert failover._finish_old(1, "ir1", "ir2", ids["t2"], "t2-mv", "t2", False, began, errors) == "t2" and errors == []
    assert ("delete", "t2", True) in ev and ev[0][0] == "quiet" and ev[0][2] <= failover.QUIET_LIMIT          # (the wait is what is left of the half hour)

    with session() as db:
        assert db.get(Tunnel, new_id).name == "t2"


def test_an_old_tunnel_that_is_still_used_goes_after_half_an_hour_when_the_new_one_is_up(monkeypatch):
    ids, _ = pair()
    said, ev = fakes(monkeypatch, quiet=False)
    errors = []
    assert failover._finish_old(1, "ir1", "ir2", ids["t2"], "t2-mv", "t2", False, time.time() - 3600, errors) == "t2" and errors == []
    assert ("delete", "t2", True) in ev and any("it is removed now" in s and "half an hour" in s for s in said)


def test_an_old_tunnel_that_is_still_used_stays_when_the_new_one_is_not_up(monkeypatch):
    ids, _ = pair(new_state="down")
    said, ev = fakes(monkeypatch, quiet=False)
    errors = []
    assert failover._finish_old(1, "ir1", "ir2", ids["t2"], "t2-mv", "t2", False, time.time() - 3600, errors) is None
    assert len(errors) == 1 and not [e for e in ev if e[0] == "delete"] and any("NOT removed" in s for s in said) and names() == ["t1", "t2", "t2-mv", "t3"]


def move_world(monkeypatch, quiet):
    ids = _servers_and_tunnels()
    _dns_world(monkeypatch)
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(jobs, "stopping", lambda: False)
    _ranking(monkeypatch, [_row(ids["ir2"], "ir2")])
    ev, said = [], []
    _tunnel_move_fakes(monkeypatch, ev, said, quiet)
    failover._FINISHING.clear()
    return ids, ev, said


def move_t2(client, ids):
    return client.post(f"/api/failover/move-tunnel/{ids['t2']}", json={"target_id": ids["ir2"], "tunnels": [ids["t2"]]})


def test_the_end_of_a_move_is_written_down_while_it_waits_and_gone_when_it_is_over(client, monkeypatch):
    ids, ev, _ = move_world(monkeypatch, [True])
    seen = []
    monkeypatch.setattr(failover, "_sleep", lambda secs: seen.append([dict(x) for x in st.get("failover")["finish"]]))
    assert move_t2(client, ids).status_code == 202
    assert len(seen) == 1 and len(seen[0]) == 1
    rec = seen[0][0]
    assert rec["server"] == "ir1" and rec["target"] == "ir2" and [(i["name"], i["temp"], i["old"]) for i in rec["items"]] == [("t2", "t2-mv", ids["t2"])]
    assert st.get("failover")["finish"] == [] and failover._FINISHING == set()
    assert [e for e in ev if e[0] == "delete"] == [("delete", "t2", True)]


def test_a_move_cut_short_by_a_restart_is_finished_by_the_job(client, monkeypatch):
    ids, ev, said = move_world(monkeypatch, [True])

    def die(secs):
        raise RuntimeError("the panel was restarted")

    monkeypatch.setattr(failover, "_sleep", die)
    assert move_t2(client, ids).status_code == 500                       # (the thread dies in the middle of the wait, as a restart would kill it)
    assert len(st.get("failover")["finish"]) == 1 and not [e for e in ev if e[0] == "delete"] and names() == ["t1", "t2", "t2-mv", "t3"]       # (both tunnels stand: the picture of 2026-12-02)
    failover._FINISHING.clear()          # (the new process knows nothing of the old one)
    failover.resume_finish()
    assert [e for e in ev if e[0] == "delete"] == [("delete", "t2", True)] and names() == ["t1", "t2", "t3"]            # (the old one is gone, the new one carries its name)
    assert st.get("failover")["finish"] == [] and failover._FINISHING == set()
    assert any("cut short by a restart" in s for s in said) and any(e[1] == "actions" and "was finished" in e[2] and e[0] == "ok" for e in events())


def entry(plan_id="a", at=None, old=999):
    return {"id": plan_id, "at": int(at if at is not None else time.time() - 100), "server": "ir1", "target": "ir2", "items": [{"old": old, "temp": "x-mv", "name": "x", "hand": False}]}


def job_world(monkeypatch):
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(jobs, "stopping", lambda: False)
    failover._FINISHING.clear()
    started = []
    monkeypatch.setattr(autopilot, "_start", lambda label, fn, *a, **kw: started.append((label, kw)) or fn(1, *a) or 1)
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: None)
    return started


def test_the_job_leaves_alone_the_end_of_a_move_that_this_process_runs(monkeypatch):
    started = job_world(monkeypatch)
    st.put("failover", {"finish": [entry()]})
    failover._FINISHING.add("a")
    failover.resume_finish()
    assert started == [] and len(st.get("failover")["finish"]) == 1


def test_the_job_takes_up_a_record_nobody_runs_and_drops_it_when_its_old_tunnel_is_gone(monkeypatch):
    started = job_world(monkeypatch)
    st.put("failover", {"finish": [entry()]})
    failover.resume_finish()
    assert started == [("finish move ir1", {"action": "move", "source": "auto"})] and st.get("failover")["finish"] == [] and failover._FINISHING == set()


def test_the_job_only_tells_about_an_end_that_is_too_old_and_touches_nothing(monkeypatch):
    started = job_world(monkeypatch)
    st.put("failover", {"finish": [entry(at=time.time() - failover.FINISH_KEEP - 60)]})
    failover.resume_finish()
    assert started == [] and st.get("failover")["finish"] == []
    ev = [e for e in events() if e[0] == "warn" and "never finished" in e[2]]
    assert len(ev) == 1 and "x" in ev[0][2] and ev[0][3] == "ir1"


def test_an_end_that_cannot_be_finished_is_told_and_dropped_not_tried_every_minute(monkeypatch):
    started = job_world(monkeypatch)
    ids = _servers_and_tunnels()
    st.put("failover", {"finish": [entry(old=ids["t2"])]})
    said = []
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: said.append((line, ok)))

    def boom(*a, **k):
        raise ValueError("it broke")

    monkeypatch.setattr(failover, "_finish_old", boom)
    failover.resume_finish()
    assert len(started) == 1 and st.get("failover")["finish"] == [] and failover._FINISHING == set()
    assert said[-1][1] is False and "could not be finished" in said[-1][0]


def test_the_job_does_nothing_in_read_only_mode_and_while_the_panel_stops(monkeypatch):
    started = job_world(monkeypatch)
    st.put("failover", {"finish": [entry()]})
    monkeypatch.setattr(get_settings(), "read_only", True)
    failover.resume_finish()
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(jobs, "stopping", lambda: True)
    failover.resume_finish()
    assert started == [] and len(st.get("failover")["finish"]) == 1


# ------------------------------------------------------------------ 2. the sweep: a tunnel without counters
BLIND = [row(1, "new"), row(2, "old")]


def test_a_tunnel_without_counters_is_quiet_when_it_was_calm_for_the_whole_window():
    ref = {1: True, 2: False}
    keeper, extras, why = janitor.pick_extras(BLIND, {1: None, 2: None}, OLD, ref, {2: janitor.QUIET_FOR})
    assert keeper["name"] == "new" and [t["name"] for t in extras] == ["old"] and why == ""
    keeper, extras, why = janitor.pick_extras(BLIND, {1: None, 2: None}, OLD, ref, {2: janitor.QUIET_FOR - 60})
    assert extras == [] and "not measured" in why                                              # (calm for a shorter time: not yet)
    assert janitor.pick_extras(BLIND, {1: None, 2: None}, {1: 5 * HOUR, 2: 600}, ref, {2: janitor.QUIET_FOR})[1] == []        # (a young copy stays)
    assert janitor.pick_extras(BLIND, {1: None, 2: None}, OLD, {1: True, 2: True}, {2: janitor.QUIET_FOR})[1] == []           # (a name is tied to it)
    assert janitor.pick_extras(BLIND, {1: None, 2: None}, OLD, ref) == janitor.pick_extras(BLIND, {1: None, 2: None}, OLD, ref, {}, {})     # (nothing given: as before)


def test_the_sweep_says_how_many_connections_hold_a_tunnel_it_cannot_measure():
    ref = {1: True, 2: False}
    _, extras, why = janitor.pick_extras(BLIND, {1: None, 2: None}, OLD, ref, {}, {2: 94})
    assert extras == [] and "94 connection(s)" in why and "no traffic counters" in why
    assert "not measured" in janitor.pick_extras(BLIND, {1: None, 2: None}, OLD, ref, {}, {2: 3})[2] and "not measured" in janitor.pick_extras(BLIND, {1: None, 2: None}, OLD, ref, {}, {2: None})[2]
    assert janitor.QUIET_CONNS == autopilot.QUIET_CONNS


def test_the_calm_of_a_tunnel_is_counted_over_looks_and_starts_again_when_it_is_broken(monkeypatch):
    seen = {}
    monkeypatch.setattr(failover, "_open_conns", lambda tid: seen["n"])
    group = [row(1, "new"), row(2, "old")]
    t = 1_000_000

    seen["n"] = 0
    assert janitor._calm(group, {1: None, 2: None}, t)[0] == {1: 0, 2: 0}                         # (the first look: calm since now)
    seen["n"] = 3
    calm, conns = janitor._calm(group, {1: None, 2: None}, t + 600)
    assert calm == {1: 600, 2: 600} and conns == {1: 3, 2: 3}
    seen["n"] = 94
    calm, conns = janitor._calm(group, {1: None, 2: None}, t + 1200)
    assert calm == {} and conns == {1: 94, 2: 94}                                                   # (people are on it: the count is broken)
    seen["n"] = 0
    assert janitor._calm(group, {1: None, 2: None}, t + 1800)[0] == {1: 0, 2: 0}                    # (and starts again)
    seen["n"] = None
    assert janitor._calm(group, {1: None, 2: None}, t + 2400)[0] == {}                              # (a look that cannot be made says nothing)
    seen["n"] = 0
    assert janitor._calm(group, {1: None, 2: None}, t + 3000)[0] == {1: 1200, 2: 1200}             # (... and leaves the count as it was)
    assert janitor._calm(group, {1: None, 2: None}, t + 3000 + janitor.CALM_MAX_GAP + 1)[0] == {1: 0, 2: 0}      # (a gap between two looks: it was not watched)


def test_a_measured_tunnel_and_a_tunnel_that_is_not_up_are_not_looked_at_over_ssh(monkeypatch):
    asked = []
    monkeypatch.setattr(failover, "_open_conns", lambda tid: asked.append(tid) or 0)
    group = [row(1, "a"), row(2, "b", state="down"), row(3, "c")]
    assert janitor._calm(group, {1: 4.0, 2: None, 3: None}, 1_000_000)[0] == {3: 0} and asked == [3]


def blind_world(monkeypatch):
    """`t2` is the old tunnel, `t2-dup` the new one that the DNS points at; neither has traffic counters; both are five hours old."""
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(janitor.jobs, "stopping", lambda: False)
    monkeypatch.setattr(janitor, "_TOLD", {})
    st.put("repair", {"mode": "move"})
    st.put("janitor", {"done": [], "pointed": {}, "calm": {}})
    ids = _servers_and_tunnels()
    now = int(time.time())

    with session() as db:
        t2 = db.get(Tunnel, ids["t2"])
        t2.created_at = now - 5 * HOUR
        dup = Tunnel(name="t2-dup", type="backhaul", transport="tcpmux", iran_server_id=ids["ir2"], foreign_server_id=ids["fi1"], state="up", forwarded_ports=[8075], created_at=now - 5 * HOUR)
        db.add(dup)
        db.flush()
        db.add_all([TunnelCheck(tunnel_id=x, ts=now - i * 60, ok=True, rx_mbps=None, tx_mbps=None) for x in (t2.id, dup.id) for i in range(int(3.2 * 60))])

    started = []
    monkeypatch.setattr(autopilot, "_start", lambda label, fn, *a, **k: started.append((label, fn.__name__, a)) or 1)
    monkeypatch.setattr(autopilot, "storm_now", lambda: False)
    monkeypatch.setattr(janitor, "_referenced", lambda r: r["name"] == "t2-dup")
    return ids, started, now


def test_the_job_removes_a_tunnel_without_counters_after_a_calm_window(monkeypatch):
    ids, started, now = blind_world(monkeypatch)
    monkeypatch.setattr(failover, "_open_conns", lambda tid: 0)
    janitor.run()
    assert started == []                                                                           # (the first look: calm for no time yet)
    st.put("janitor", {"calm": {str(ids["t2"]): [now - 4 * HOUR, now - 60]}})
    janitor.run()
    assert [(s[0], s[1]) for s in started] == [("t2", "remove_extra")]


def test_the_job_keeps_the_old_tunnel_while_people_are_on_it(monkeypatch):
    ids, started, now = blind_world(monkeypatch)
    monkeypatch.setattr(failover, "_open_conns", lambda tid: 94)
    st.put("janitor", {"calm": {str(ids["t2"]): [now - 4 * HOUR, now - 60]}})
    janitor.run()
    assert started == [] and str(ids["t2"]) not in st.get("janitor")["calm"]                       # (the count is broken)
    ev = [e for e in events() if "Two tunnels serve the same ports" in e[2]]
    assert len(ev) == 1 and "94 connection(s) are open" in ev[0][2]


def test_the_removal_looks_again_at_the_connections_before_it_takes_the_tunnel_off(monkeypatch):
    ids, _, _ = blind_world(monkeypatch)
    said, ev = [], []
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: said.append(line))
    monkeypatch.setattr(builder, "delete_tunnel", lambda tid, keep_record=False, trash=False, skip_offline=False: ev.append(("delete", tid, trash)) or ["Iran: removed"])
    monkeypatch.setattr(failover, "_open_conns", lambda tid: 40)
    janitor.remove_extra(1, ids["t2"], "t2-dup", 0.0)
    assert ev == [] and any("40 connection(s) are open on its ports - it stays" in s for s in said)
    monkeypatch.setattr(failover, "_open_conns", lambda tid: None)
    janitor.remove_extra(1, ids["t2"], "t2-dup", 0.0)
    assert ev == [] and any("could not be counted" in s for s in said)
    monkeypatch.setattr(failover, "_open_conns", lambda tid: 2)
    janitor.remove_extra(1, ids["t2"], "t2-dup", 0.0)
    assert ev == [("delete", ids["t2"], True)] and any("it has no traffic counters" in s for s in said)
