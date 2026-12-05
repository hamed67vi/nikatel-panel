"""The reach scout (1.69.331; the owner, 2026-12-05: "for the server that is filtered the Doctor must test on the other Iran servers which methods it can use, so that a tunnel can be built"): a foreign server that is
filtered in Iran is looked at from the other Iran servers once a day, and the tunnel types between them are surveyed on quiet servers - before its Iran server fails."""
import time

from sqlalchemy import select

from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import autopilot, detect, knowledge, reachscout
from nikatel.services import settings as st


def test_who_is_looked_at_who_reaches_and_what_comes_next():
    servers = [{"id": 1, "name": "ir1", "role": "iran", "on": True, "level": None}, {"id": 5, "name": "fa", "role": "foreign", "on": True, "level": "filtered"},
               {"id": 6, "name": "fb", "role": "foreign", "on": True, "level": "clean"}, {"id": 7, "name": "fc", "role": "foreign", "on": False, "level": "blocked"},
               {"id": 8, "name": "fd", "role": "foreign", "on": True, "level": "blocked"}]
    tunnels = [{"name": "fa-ir1", "iran_id": 1, "foreign_id": 5}, {"name": "fb-ir1", "iran_id": 1, "foreign_id": 6}, {"name": "fc-ir1", "iran_id": 1, "foreign_id": 7}]
    want = reachscout.wanted(servers, tunnels)
    assert want == {5: {"name": "fa", "iran": {1}, "tunnels": ["fa-ir1"]}}          # clean, off, or carrying nothing: not looked at
    rows = [{"id": 2, "name": "ir2", "score": 70}, {"id": 1, "name": "ir1", "score": 60}, {"id": 3, "name": "ir3", "score": 0}, {"id": 4, "name": "ir4", "score": 50}]
    assert [r["name"] for r in reachscout.reaching(rows, {1})] == ["ir2", "ir4"] and reachscout.reaching(rows, {1}, limit=1)[0]["id"] == 2
    now = 1_000_000
    assert reachscout.next_step(want, {}, now) == ("look", 5)
    v = reachscout.STATE_V
    assert reachscout.next_step(want, {"5": {"at": now - 60, "queue": [2], "v": v}}, now) == ("survey", 5)
    assert reachscout.next_step(want, {"5": {"at": now - 60, "queue": [], "v": v}}, now) == ("", 0)
    assert reachscout.next_step(want, {"5": {"at": now - 60, "queue": []}}, now) == ("look", 5)          # (1.69.334) a look an older version kept: made again at once
    assert reachscout.next_step(want, {"5": {"at": now - reachscout.LOOK_EVERY, "queue": [2], "v": v}}, now) == ("look", 5)          # a day later: a new look first
    assert reachscout.next_step({}, {}, now) == ("", 0)
    assert reachscout.queue_of(rows[:2], {"2": now - 3600}, now) == [1] and reachscout.queue_of(rows[:2], {"2": now - reachscout.PAIR_FRESH}, now) == [2, 1]


def _world(level="filtered"):
    with session() as db:
        rows = [Server(name="ir1", host="203.0.113.11", role="iran", online=True), Server(name="ir2", host="203.0.113.12", role="iran", online=True), Server(name="ir3", host="203.0.113.13", role="iran", online=True),
                Server(name="fx", host="198.51.100.9", role="foreign", online=True, extra={"iran_filter": {"level": level}})]
        db.add_all(rows)
        db.flush()
        db.add(Tunnel(name="fx-ir1", type="backpack", transport="wss", iran_server_id=rows[0].id, foreign_server_id=rows[3].id, state="up", forwarded_ports=[8443]))
        return {"ir1": rows[0].id, "ir2": rows[1].id, "ir3": rows[2].id, "fx": rows[3].id}


def _calm(monkeypatch):
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(reachscout.jobs, "stopping", lambda: False)
    monkeypatch.setattr(autopilot, "repairing_names", list)
    monkeypatch.setattr(autopilot, "storm_now", lambda: False)
    monkeypatch.setattr(knowledge, "_running", lambda: None)
    monkeypatch.setattr(knowledge, "in_window", lambda *a, **k: False)
    monkeypatch.setattr(knowledge, "not_now", lambda i, f, now, quiet=knowledge.QUIET_MBPS: "")
    st.put("knowledge", {"on": True})


def _events():
    with session() as db:
        return [e.text for e in db.scalars(select(Event).where(Event.text.like("Reach scout:%")).order_by(Event.id))]


def test_a_filtered_foreign_server_is_looked_at_and_its_other_pairs_are_surveyed_one_a_turn(monkeypatch):
    ids = _world()
    _calm(monkeypatch)
    looks, started = [], []
    rank = [{"id": ids["ir2"], "name": "ir2", "score": 70, "reason": "95 ms, 0% loss over TCP port 22"}, {"id": ids["ir1"], "name": "ir1", "score": 65, "reason": "x"}, {"id": ids["ir3"], "name": "ir3", "score": 50, "reason": "140 ms"}]
    monkeypatch.setattr(detect, "auto_iran", lambda fid, ports="": looks.append(fid) or [dict(r) for r in rank])
    monkeypatch.setattr(knowledge, "survey_start", lambda iran_id, foreign_id, source="survey-manual", kinds=None: started.append((iran_id, foreign_id, source, bool(kinds))) or "cmp1")
    reachscout.run()
    seen = st.get("reachscout")["seen"][str(ids["fx"])]
    assert looks == [ids["fx"]] and seen["reach"] == ["ir2", "ir3"] and seen["queue"] == [ids["ir2"], ids["ir3"]] and started == []          # the first turn only looks
    assert len(_events()) == 1 and "ir2 (95 ms, 0% loss over TCP port 22); ir3 (140 ms)" in _events()[0]
    reachscout.run()
    assert started == [(ids["ir2"], ids["fx"], "survey-cold", True)] and st.get("reachscout")["seen"][str(ids["fx"])]["queue"] == [ids["ir3"]] and str(ids["ir2"]) in st.get("reachscout")["seen"][str(ids["fx"])]["done"]
    monkeypatch.setattr(knowledge, "_running", lambda: {"id": "cmp1"})
    reachscout.run()
    assert len(started) == 1                                                       # a survey runs: the next pair waits
    monkeypatch.setattr(knowledge, "_running", lambda: None)
    monkeypatch.setattr(knowledge, "in_window", lambda *a, **k: True)
    reachscout.run()
    assert started[1] == (ids["ir3"], ids["fx"], "survey", True) and st.get("reachscout")["seen"][str(ids["fx"])]["queue"] == []
    reachscout.run()
    assert len(started) == 2 and looks == [ids["fx"]] and len(_events()) == 1      # nothing left, and the look of today is not repeated


def test_servers_that_carry_users_a_running_failover_or_a_switch_hold_it_back(monkeypatch):
    ids = _world()
    _calm(monkeypatch)
    looks, started = [], []
    monkeypatch.setattr(detect, "auto_iran", lambda fid, ports="": looks.append(fid) or [{"id": ids["ir2"], "name": "ir2", "score": 70, "reason": "r"}])
    monkeypatch.setattr(knowledge, "survey_start", lambda iran_id, foreign_id, source="survey-manual", kinds=None: started.append(iran_id) or "cmp1")
    autopilot.mass_begin()
    reachscout.run()
    assert looks == []                                                             # a failover runs: nothing, not even the look
    autopilot.mass_end()
    autopilot._MASS.update(running=0, until=0.0)
    st.put("reachscout", {"on": False})
    reachscout.run()
    assert looks == []
    st.put("reachscout", {"on": True})
    reachscout.run()
    assert looks == [ids["fx"]]
    monkeypatch.setattr(knowledge, "not_now", lambda i, f, now, quiet=knowledge.QUIET_MBPS: "its servers carry 200 Mb/s for users")
    reachscout.run()
    assert started == [] and st.get("reachscout")["seen"][str(ids["fx"])]["queue"] == [ids["ir2"]]          # the pair waits for a quiet moment, it is not dropped
    now = int(time.time())
    st.put("reachscout", {"seen": {str(ids["fx"]): {"at": now - reachscout.LOOK_EVERY - 5, "reach": ["ir2"], "queue": [], "done": {str(ids["ir2"]): now - 3600, "99": now - reachscout.PAIR_FRESH - 5}}}})
    reachscout.run()
    e = st.get("reachscout")["seen"][str(ids["fx"])]
    assert e["queue"] == [] and list(e["done"]) == [str(ids["ir2"])] and len(_events()) == 1          # surveyed an hour ago: not queued again by the look of the next day, and the same answer is not told twice


def test_no_other_server_reaches_it_is_told_once_and_a_clean_server_is_left_alone(monkeypatch):
    ids = _world()
    _calm(monkeypatch)
    monkeypatch.setattr(detect, "auto_iran", lambda fid, ports="": [{"id": ids["ir1"], "name": "ir1", "score": 60}, {"id": ids["ir2"], "name": "ir2", "score": 0, "reason": "cannot reach the foreign server"}])
    reachscout.run()
    ev = _events()
    assert len(ev) == 1 and "no other Iran server reaches it" in ev[0] and "fx-ir1" in ev[0] and st.get("reachscout")["seen"][str(ids["fx"])]["queue"] == []

    with session() as db:
        db.get(Server, ids["fx"]).extra = {"iran_filter": {"level": "clean"}}

    reachscout.run()
    assert st.get("reachscout")["seen"] == {} and len(_events()) == 1               # clean again: forgotten, nothing more is asked


def test_a_look_kept_by_the_version_before_is_made_again_and_the_new_answer_is_told(monkeypatch):
    """(1.69.334) 1.69.331 asked one direction only and said "no other Iran server reaches it": its look is made again at once, and the Iran servers the foreign server reaches are told and queued."""
    ids = _world()
    _calm(monkeypatch)
    st.put("reachscout", {"seen": {str(ids["fx"]): {"at": int(time.time()) - 60, "reach": [], "queue": []}}})
    how = "88.5 ms, 5% loss as the foreign server sees this Iran server (nothing that starts here is answered: only a tunnel type the foreign server dials)"
    monkeypatch.setattr(detect, "auto_iran", lambda fid, ports="": [{"id": ids["ir2"], "name": "ir2", "score": 70, "reverse_only": True, "reason": how}, {"id": ids["ir1"], "name": "ir1", "score": 60, "reverse_only": True, "reason": how}])
    reachscout.run()
    e = st.get("reachscout")["seen"][str(ids["fx"])]
    assert e["v"] == reachscout.STATE_V and e["reach"] == ["ir2"] and e["queue"] == [ids["ir2"]] and e["rev"] == [ids["ir2"]]
    assert len(_events()) == 1 and "only a tunnel type the foreign server dials" in _events()[0]
    started = []
    monkeypatch.setattr(knowledge, "survey_start", lambda iran_id, foreign_id, source="survey-manual", kinds=None: started.append(list(kinds)) or "cmp1")
    reachscout.run()
    assert len(started) == 1 and "bp:wss" in started[0] and started[0] and all(knowledge.dial_side(k) != "iran" for k in started[0])          # the types the Iran server would dial are not tested on this pair
