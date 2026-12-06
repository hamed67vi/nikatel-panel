"""The parts of a dead server's plan (1.69.331; the owner, 2026-12-05: an Iran server lost its own network, one of its two tunnels had three Iran servers to go to and the other had none, and nothing moved -
"fix the Doctor so that it moves it by itself"): when no Iran server can carry ALL the tunnels, the ones that can move do, the records that serve only them follow, and what stays is looked at again."""
import time

from sqlalchemy import select
from test_failover import _dns_world, _servers_and_tunnels
from test_mass_failover import _outage, _row

from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import autopilot, failover
from nikatel.services import settings as st


def test_tunnels_that_a_record_ties_are_one_group():
    recs = [{"tunnels": [1, 3]}, {"tunnels": [2]}, {"tunnels": []}, {"tunnels": [3, 4]}, {"tunnels": [5, 99]}]
    assert failover.move_groups([1, 2, 3, 4, 5, 6], recs) == [{1, 3, 4}, {2}, {5}, {6}]      # 99 is not one of them (a protected tunnel): it ties nothing here
    assert failover.move_groups([], recs) == [] and failover.move_groups([7, 7], []) == [{7}]


def test_what_can_move_is_split_from_what_cannot():
    a, b, c = _row(101, "A"), _row(102, "B"), _row(103, "C")
    assert failover.split_groups([{1}, {2}], {1: [a, b], 2: []}) == ([{1}], [2])                                  # the day it happened: one tunnel has servers to go to, the other has none
    assert failover.split_groups([{1}, {2}], {1: [], 2: []}) == ([], [1, 2])
    assert failover.split_groups([{1}, {2}, {3}], {1: [a, b], 2: [b, c], 3: []}) == ([{1, 2}], [3])               # B carries both: one target, one plan
    assert failover.split_groups([{1}, {2}], {1: [a], 2: [c]}) == ([{1}, {2}], [])                                # no server carries both: each goes its own way
    assert failover.split_groups([{1, 2}, {3}], {1: [a], 2: [c], 3: [a]}) == ([{3}], [1, 2])                      # a group a record ties moves whole or not at all
    assert failover.split_groups([{1}], {}) == ([], [1])                                                          # a tunnel nobody ranked


def _half_dead(ids):
    """`plan_dead` of a dead server whose FIRST tunnel has two servers to go to and whose other tunnels have none."""
    def plan_dead(sid):
        with session() as db:
            s = db.get(Server, sid)
            ts = [{"id": t.id, "name": t.name} for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == sid).order_by(Tunnel.id))]

        rows = [_row(ids["alive"][0], "alive0", resources=90), _row(ids["alive"][1], "alive1", resources=85)]
        return {"server_id": sid, "server": s.name, "ip": s.host, "reason": "down", "why": "off", "tunnels": ts, "dns": [], "pulled": [], "problems": [], "target": None,
                "_rankings": {t["id"]: ([dict(r) for r in rows] if i == 0 else []) for i, t in enumerate(ts)}}

    return plan_dead


def test_the_tunnel_that_can_move_does_not_wait_for_the_one_that_cannot(monkeypatch):
    monkeypatch.setattr(get_settings(), "read_only", False)
    told, ran = [], []
    monkeypatch.setattr(failover, "_notice", told.append)
    st.put("repair", {"mode": "move", "server_minutes": 5})
    ids = _outage(dead=(2,), survivors=2)
    monkeypatch.setattr(failover, "plan_dead", _half_dead(ids))
    monkeypatch.setattr(failover, "run_plan", lambda p: ran.append(p) or 1)
    st.put("failover", {"seen": {str(ids["dead"][0]): 1}})
    failover.check()
    assert len(ran) == 1
    p = ran[0]
    assert [t["name"] for t in p["tunnels"]] == ["d0-t0"] and p["target"]["id"] == ids["alive"][0] and p["part"] is True and p["whole"] is False and p["reason"] == "down" and p["why"] == "off"
    assert p["id"].endswith("-1") and p["reserved"] and failover.held() == {ids["alive"][0]: 1}
    assert len(told) == 1 and "moves the ones that can move" in told[0] and "d0-t0" in told[0] and "Staying for now: d0-t1 (no other Iran server reaches its foreign server)" in told[0]

    with session() as db:
        texts = [e.text for e in db.scalars(select(Event).where(Event.domain == "actions"))]

    assert any("1 of 2 move now" in x and "d0-t1" in x for x in texts)
    failover.check()
    assert len(ran) == 1                                                           # tried a moment ago: not twice


def test_while_a_part_is_still_being_moved_the_next_look_says_nothing(monkeypatch):
    monkeypatch.setattr(get_settings(), "read_only", False)
    told, ran = [], []
    monkeypatch.setattr(failover, "_notice", told.append)
    st.put("repair", {"mode": "move", "server_minutes": 5})
    ids = _outage(dead=(2,), survivors=2)
    monkeypatch.setattr(failover, "plan_dead", _half_dead(ids))
    monkeypatch.setattr(failover, "run_plan", lambda p: ran.append(p) or 1)
    st.put("failover", {"seen": {str(ids["dead"][0]): 1}})
    monkeypatch.setitem(autopilot._BUSY, "failover dead0", 5)                      # the story of the look before this one still runs
    failover.check()
    assert ran == [] and told == [] and failover.held() == {}


def test_a_server_none_of_whose_tunnels_can_move_is_told_as_before(monkeypatch):
    monkeypatch.setattr(get_settings(), "read_only", False)
    told, ran = [], []
    monkeypatch.setattr(failover, "_notice", told.append)
    st.put("repair", {"mode": "move", "server_minutes": 5})
    ids = _outage(dead=(2,), survivors=2)
    fake = _half_dead(ids)
    monkeypatch.setattr(failover, "plan_dead", lambda sid: {**fake(sid), "_rankings": {}})
    monkeypatch.setattr(failover, "run_plan", lambda p: ran.append(p) or 1)
    st.put("failover", {"seen": {str(ids["dead"][0]): 1}})
    failover.check()
    assert ran == [] and len(told) == 1 and "no healthy Iran server can carry its 2 tunnel(s)" in told[0]


def test_a_part_takes_the_records_that_serve_only_its_tunnels(monkeypatch):
    ids = _servers_and_tunnels()                                                   # record a serves t1 AND t3, record b serves t2
    _dns_world(monkeypatch)
    row = _row(ids["ir2"], "ir2")
    p = {"server_id": ids["ir1"], "server": "ir1", "ip": "203.0.113.5", "tunnels": [{"id": ids[k], "name": k} for k in ("t1", "t2", "t3")], "problems": [], "target": None}
    parts, stay = failover.part_plans(p, {ids["t1"]: [dict(row)], ids["t2"]: [dict(row)], ids["t3"]: []}, ids["ir1"])
    assert len(parts) == 1
    q = parts[0]
    assert [t["name"] for t in q["tunnels"]] == ["t2"] and q["target"] == {"id": ids["ir2"], "name": "ir2", "ip": "203.0.113.9"} and [d["fqdn"] for d in q["dns"]] == ["b.example.test"]
    assert sorted(x["fqdn"] for x in q["left_alone"]) == ["a.example.test", "c.example.test"] and q["whole"] is False
    assert {x["name"]: x["why"] for x in stay} == {"t1": "no Iran server can take it together with the tunnels that share its DNS record", "t3": "no other Iran server reaches its foreign server"}
    failover.release(q)
    assert failover.part_plans({**p, "tunnels": p["tunnels"][:1]}, {ids["t1"]: [dict(row)]}, ids["ir1"]) == ([], [])       # one tunnel: the whole plan is the only plan
    assert failover.part_plans(p, {}, ids["ir1"]) == ([], []) and failover.held() == {}


def test_a_target_that_takes_no_file_is_left_out_of_a_part(monkeypatch):
    ids = _outage(dead=(2,), survivors=2)
    plan = _half_dead(ids)(ids["dead"][0])
    monkeypatch.setattr(failover, "PUSH_CHECK", True)
    monkeypatch.setattr(failover, "target_pushable", lambda tid, now=None: (tid != ids["alive"][0], "stalls" if tid == ids["alive"][0] else "direct"))
    parts, stay = failover.part_plans(plan, plan["_rankings"], ids["dead"][0])
    assert [q["target"]["id"] for q in parts] == [ids["alive"][1]] and ids["alive"][0] in failover.bad_targets()
    assert failover.held() == {ids["alive"][1]: 1} and [x["name"] for x in stay] == ["d0-t1"]


def test_a_part_that_moved_does_not_stop_the_next_look_at_what_stayed():
    now = int(time.time())
    part = {"server_id": 5, "reason": "down", "at": now - 300, "moved": 1, "gone": 0, "ok": True, "part": True}
    assert failover._busy({"pending": [], "history": [part]}, 5, now) is False
    assert failover._busy({"pending": [], "history": [{**part, "part": False}]}, 5, now) is True         # a whole plan that moved: the six hours stand, as before


def test_the_parts_of_one_server_run_in_one_story_one_after_the_other(monkeypatch):
    said, ran, started = [], [], []
    monkeypatch.setattr(failover, "_work", lambda aid, q, finish=True: ran.append((q["id"], finish)) or q["id"] != "b")
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: said.append((line, done, ok)))
    monkeypatch.setattr(autopilot, "_start", lambda label, fn, *args, **kw: started.append((label, fn, args, kw)) or 7)
    monkeypatch.setattr(failover, "run_plan", lambda p: started.append(("whole", p["id"])) or 3)
    parts = [{"id": "a", "server": "ir1", "target": {"id": 2}}, {"id": "b", "server": "ir1", "target": {"id": 3}}]
    assert failover.run_parts(parts[:1]) == 3 and started == [("whole", "a")]      # one part: the plain story of a plan
    assert failover.run_parts(parts) == 7 and started[1][0] == "failover ir1" and started[1][3] == {"action": "move"} and autopilot.mass_on()
    assert failover._run_parts(7, parts) is False
    assert ran == [("a", False), ("b", False)] and said == [("Done with problems: look at the lines above.", True, False)]

    try:
        failover.run_parts([{"id": "c", "server": "ir1", "target": None}])
        raise AssertionError("a part without a target must not start")
    except ValueError:
        pass


def test_the_simulation_shows_the_part_that_would_move(monkeypatch):
    ids = _outage(dead=(2,), survivors=1)

    with session() as db:
        first = db.scalar(select(Tunnel).where(Tunnel.name == "d0-t0")).id

    monkeypatch.setattr(autopilot, "ranking", lambda tid: [_row(ids["alive"][0], "alive0")] if tid == first else [])
    j = failover.simulate(ids["dead"])
    m = j["moves"][0]
    assert j["stuck"] == [] and m["target"] is None and m["parts"] == [{"tunnels": ["d0-t0"], "target": "alive0"}] and m["stay"] == ["d0-t1"]
    assert j["load_after"] == {"alive0": 2} and failover.held() == {}


def test_a_target_only_the_foreign_server_reaches_gets_a_type_the_foreign_server_dials(monkeypatch):
    """(1.69.334) The target of a dead server's plan is reached only from the foreign side: the plan says so, a tunnel that runs as a type the foreign server dials is built as that type at once, and a test of the pair
    leaves out the types the Iran server would have to dial."""
    from nikatel.services import knowledge

    row = {**_row(102, "B"), "reverse_only": True}
    p = failover.assign_target({"server_id": 10, "tunnels": [], "problems": [], "target": None, "_rankings": {1: [row]}})
    assert p["target"]["reverse_only"] is True
    plain = failover.assign_target({"server_id": 10, "tunnels": [], "problems": [], "target": None, "_rankings": {1: [_row(102, "B")]}})
    assert "reverse_only" not in plain["target"]
    said, tested = [], []
    monkeypatch.setattr(failover, "PICK_BEST", True)
    monkeypatch.setattr(failover, "FAST_KIND", True)
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: said.append(line))
    monkeypatch.setattr(knowledge, "plan_for", lambda i, f, cur, a, b, now=None: (["bpd:pck", "tcpmux", "chisel:fwd", "bp:tcpmux"], []))
    monkeypatch.setattr(autopilot, "_recommend_now", lambda aid, i, f, kinds, first_ok=False: tested.append(list(kinds)) or [])
    wss = {"name": "t1", "type": "backpack", "transport": "wss", "record": {}, "foreign_id": 9, "foreign_name": "fx"}
    assert autopilot.kind_of("backpack", "wss", {}) == "bp:wss" and knowledge.dial_side("bp:wss") == "foreign" and knowledge.dial_side("bpd:pck") == "iran"
    assert failover._fast_kind(1, wss, p["target"]) == "bp:wss" and "a type the foreign server dials" in said[-1]
    assert failover._fast_kind(1, wss, plain["target"]) == ""                      # an ordinary target: the Doctor's order decides, as before
    failover._test_pair(1, wss, p["target"], "bp:wss", True)
    failover._test_pair(1, wss, plain["target"], "bp:wss", True)
    assert tested == [["bp:wss", "tcpmux", "bp:tcpmux"], ["bp:wss", "bpd:pck", "tcpmux", "chisel:fwd", "bp:tcpmux"]]


def _last(score, now, ok=False, measured=True, age=3600, measure="latency", **more):
    return {"last": {"ok": ok, "measured": measured, "at": now - age, "measure": measure, "score": score, "error": "", **more}}


def test_the_type_the_doctor_measured_best_on_a_pair_only_the_foreign_server_reaches():
    """(1.69.336) The night 1.69.334 went live the survey of such a pair gave the types the foreign server dials 15 and the kernel links over tcpmux 34: the choice reads that - and only that."""
    from nikatel.services import knowledge

    now = int(time.time())
    night = {"bp:wss": _last(15, now), "bp:tcp": _last(15, now), "ipip:tcpmux": _last(34, now), "gretap:tcpmux": _last(33, now), "bpd:pck": _last(60, now, ok=True), "fou:tcpmux": _last(None, now, measured=False)}
    assert knowledge.dial_side("bpd:pck") == "iran" and knowledge.dial_side("ipip:tcpmux") == "" and knowledge.dial_side("tcpmux") == ""
    assert knowledge.reverse_pick({"kinds": night}, "bp:wss", now) == {"kind": "ipip:tcpmux", "score": 34, "old_score": 15, "at": now - 3600}      # (never the type the Iran server would have to dial, however it scored)
    assert knowledge.reverse_pick({"kinds": {**night, "ipip:tcpmux": _last(24, now), "gretap:tcpmux": _last(20, now)}}, "bp:wss", now) is None          # not clearly better: the type stays
    assert knowledge.reverse_pick({"kinds": {**night, "bp:wss": _last(52, now, ok=True)}}, "bp:wss", now) is None                                       # its own type passed there: it stays
    assert knowledge.reverse_pick({"kinds": {k: v for k, v in night.items() if k != "bp:wss"}}, "bp:wss", now) is None                                  # its own type was never tested there
    old = knowledge.FAIL_FRESH + 60
    assert knowledge.reverse_pick({"kinds": {**night, "bp:wss": _last(15, now, age=old)}}, "bp:wss", now) is None                                       # an old test of its own type says nothing
    assert knowledge.reverse_pick({"kinds": {**night, "ipip:tcpmux": _last(34, now, age=old)}}, "bp:wss", now)["kind"] == "gretap:tcpmux"               # an old test of another type does not count
    assert knowledge.reverse_pick({"kinds": {**night, "bp:wss": _last(None, now, measured=False)}}, "bp:wss", now) == {"kind": "ipip:tcpmux", "score": 34, "old_score": None, "at": now - 3600}
    assert knowledge.reverse_pick({"kinds": {**night, "bp:wss": _last(None, now, measured=False, skipped="server")}}, "bp:wss", now) is None           # not tested at all (a server went off): nothing is known
    assert knowledge.reverse_pick({"kinds": night}, "bp:wss", now, lambda k: k != "ipip:tcpmux")["kind"] == "gretap:tcpmux"                           # what the licence does not allow is not built
    assert knowledge.reverse_pick({"kinds": {**night, "ipip:tcpmux": _last(45, now, measure="full"), "gretap:tcpmux": _last(20, now)}}, "bp:wss", now) is None      # a full test and a delay-only one are not compared
    assert knowledge.reverse_pick({"kinds": {"bp:wss": _last(15, now), "bp:tcp": _last(30, now), "tcpmux": _last(30, now)}}, "bp:wss", now)["kind"] == "tcpmux"    # a tie: the standard order
    assert knowledge.reverse_pick({"kinds": night}, "bp:wss", now, by=25) is None
    assert knowledge.reverse_pick(None, "bp:wss", now) is None and knowledge.reverse_pick({}, "bp:wss", now) is None


def test_the_move_to_a_target_only_the_foreign_server_reaches_builds_the_type_measured_best_there(monkeypatch):
    """(1.69.336) `_fast_kind` on such a target: the tunnel's own type as before - unless the Doctor's last test of the pair says it did not pass there and another type did clearly better."""
    from nikatel.services import knowledge, license

    now = int(time.time())
    said, book = [], {}
    monkeypatch.setattr(failover, "PICK_BEST", True)
    monkeypatch.setattr(failover, "FAST_KIND", True)
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: said.append(line))
    monkeypatch.setattr(license, "tunnel_kind_allowed", lambda k: True)
    monkeypatch.setattr(knowledge, "pair", lambda i, f: book[(i, f)])
    target = {"id": 102, "name": "B", "reverse_only": True}
    wss = {"name": "t1", "type": "backpack", "transport": "wss", "record": {}, "foreign_id": 9, "foreign_name": "fx"}
    book[(102, 9)] = {"kinds": {"bp:wss": _last(15, now), "ipip:tcpmux": _last(34, now)}}
    assert failover._fast_kind(1, wss, target) == "ipip:tcpmux"
    assert "ipip:tcpmux is built at once, not bp:wss" in said[-1] and "bp:wss scored 15 and ipip:tcpmux scored 34" in said[-1] and "reaches fx" in said[-1]
    monkeypatch.setattr(license, "tunnel_kind_allowed", lambda k: k != "ipip:tcpmux")
    assert failover._fast_kind(1, wss, target) == "bp:wss" and "a type the foreign server dials" in said[-1]
    monkeypatch.setattr(license, "tunnel_kind_allowed", lambda k: True)
    book[(102, 9)] = {"kinds": {"bp:wss": _last(None, now, measured=False), "ipip:tcpmux": _last(34, now)}}
    assert failover._fast_kind(1, wss, target) == "ipip:tcpmux" and "bp:wss did not build and ipip:tcpmux scored 34" in said[-1]
    book[(102, 9)] = {"kinds": {"bp:wss": _last(55, now, ok=True), "ipip:tcpmux": _last(70, now, ok=True)}}
    assert failover._fast_kind(1, wss, target) == "bp:wss" and "a type the foreign server dials" in said[-1]      # it passed there: the type stays the same
    book.clear()
    assert failover._fast_kind(1, wss, target) == "bp:wss"                                                         # the memory cannot be read: as before
    book[(102, 9)] = {"kinds": {"bp:wss": _last(15, now), "ipip:tcpmux": _last(34, now)}}
    monkeypatch.setattr(knowledge, "plan_for", lambda i, f, cur, a, b, now=None: (["tcpmux", "bp:wss"], []))
    assert failover._fast_kind(1, wss, {"id": 102, "name": "B"}) == ""                                             # an ordinary target: the Doctor's order decides, as before
