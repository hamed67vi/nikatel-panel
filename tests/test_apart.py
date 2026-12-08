"""The servers of one location ride different Iran servers (1.69.342; the owner, 2026-12-06: both servers of one location rode one Iran server, it went off for two minutes, the location was gone - and the Doctor
then moved both to one server again: "the locations that have two servers - their Iran server must be different"). The ranking puts a server that carries the twin after the good ones, a dead server's twins go to two
servers, a move for quality never joins them, and a return does not bring the second one back."""
from sqlalchemy import select
from test_mass_failover import _outage, _row

from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import detect, doctor, failover
from nikatel.services import settings as st


def test_the_location_of_a_server_is_its_name_without_the_number():
    assert [detect.place(n) for n in ("DE1", "de2", "DE-3", "TR 2", "NL", "tr_10", "", None, "42")] == ["DE", "DE", "DE", "TR", "NL", "TR", "", "", "42"]


def test_a_server_that_carries_a_twin_comes_after_the_good_ones_and_before_the_poor_ones():
    a = {"id": 1, "name": "a", "score": 90, "quality": 95, "resources": 90, "unused": 80, "twin": "tr3-a"}
    b = {"id": 2, "name": "b", "score": 70, "quality": 60, "resources": 50, "unused": 50}
    c = {"id": 3, "name": "c", "score": 40, "quality": 40, "resources": 90, "unused": 90}
    d = {"id": 4, "name": "d", "score": 0, "quality": 0}
    assert [r["name"] for r in sorted([a, c, d, b], key=detect.rank_key)] == ["b", "a", "c", "d"]          # the best line carries the twin: after the good one, before the poor one
    plain = [{k: v for k, v in r.items() if k != "twin"} for r in (d, c, b, a)]
    assert [r["name"] for r in sorted(plain, key=detect.rank_key)] == ["a", "b", "c", "d"]                 # no twin anywhere: the order it always was


def test_a_move_for_quality_never_goes_to_the_server_of_the_twin():
    good, second = _row(1, "a", quality=95, resources=90, score=90), _row(2, "b", quality=90, resources=80, score=80)
    assert failover.quality_pick([good, second], 40)["id"] == 1
    assert failover.quality_pick([{**good, "twin": "tr3-a"}, second], 40)["id"] == 2
    assert failover.quality_pick([{**good, "twin": "tr3-a"}], 40) is None


def test_the_ranking_marks_the_iran_server_of_the_other_server_of_the_location(client, monkeypatch):
    for n, h in (("ir1", "203.0.113.1"), ("ir2", "203.0.113.2"), ("ir3", "203.0.113.3")):
        client.post("/api/servers", json={"name": n, "host": h, "role": "iran"})

    for n, h in (("TR2", "198.51.100.2"), ("TR3", "198.51.100.3"), ("NL", "198.51.100.4")):
        client.post("/api/servers", json={"name": n, "host": h, "role": "foreign"})

    with session() as db:
        for s in db.scalars(select(Server)):
            s.online = True
            s.facts = {"cpu": {"ir1": 5, "ir2": 10, "ir3": 20}.get(s.name, 0), "ram": 30, "load1": 0.5, "cores": 4}

        ids = {s.name: s.id for s in db.scalars(select(Server))}
        db.add(Tunnel(name="tr3-ir1", type="backhaul", transport="tcpmux", iran_server_id=ids["ir1"], foreign_server_id=ids["TR3"], port=9901, forwarded_ports=[443], state="up"))
        db.add(Tunnel(name="nl-ir2", type="backhaul", transport="tcpmux", iran_server_id=ids["ir2"], foreign_server_id=ids["NL"], port=9902, forwarded_ports=[444], state="up"))
        db.add(Tunnel(name="tr3-ir2-sb", type="backhaul", transport="tcp", iran_server_id=ids["ir2"], foreign_server_id=ids["TR3"], port=9903, forwarded_ports=[445], state="up", enabled=False))
        db.add(Tunnel(name="nl-ir3", type="backhaul", transport="tcpmux", iran_server_id=ids["ir3"], foreign_server_id=ids["NL"], port=9904, forwarded_ports=[446], state="up"))          # (every server carries one: the room decides between them, as this test means)

    monkeypatch.setattr(detect, "run_script", lambda node, name, params=None, timeout=30: "4 packets transmitted, 4 received, 0% packet loss\nrtt min/avg/max/mdev = 50/60/70/5 ms")
    r = detect.auto_iran(ids["TR2"], "8443")
    assert [x["name"] for x in r] == ["ir2", "ir3", "ir1"]                         # ir1 has the most room, but it carries TR3: the last of the good ones
    assert r[2]["twin"] == "tr3-ir1" and "another server of this location" in r[2]["reason"]
    assert "twin" not in r[0] and "twin" not in r[1]                               # (ir2 carries only a switched-off standby of TR3, and a tunnel of another location)
    assert detect.auto_iran(ids["NL"], "8443")[0]["name"] == "ir1" and all("twin" not in x for x in detect.auto_iran(ids["NL"], "8443"))
    assert "twin" not in detect.auto_iran(ids["TR3"], "8443")[0]                   # the server's own other tunnel is not a twin
    monkeypatch.setattr(detect, "APART", False)
    assert detect.auto_iran(ids["TR2"], "8443")[0]["name"] == "ir1"


def test_twins_are_parted_into_buckets_and_everything_else_stays_together():
    where = {1: ("TR", 20), 2: ("TR", 21), 3: ("NL", 30), 4: ("TR", 20), 5: ("TR", 22)}
    assert failover.twins({1}, {2}, where) and not failover.twins({1}, {4}, where) and not failover.twins({1}, {3}, where) and not failover.twins({1}, {99}, where)
    assert failover.apart_buckets([{1}, {2}, {3}, {4}, {5}], where) == [[{1}, {3}, {4}], [{2}], [{5}]]
    assert failover.apart_buckets([{1, 2}, {3}], where) == [[{1, 2}, {3}]]         # a DNS record ties the twins: they move together
    assert failover.apart_buckets([{1}, {3}], where) == [[{1}, {3}]] and failover.apart_buckets([], where) == []


def _twin_world(monkeypatch, survivors=2, same=False):
    """A dead Iran server with two tunnels - to TR2 and TR3 (`same`: both to TR2) - and `survivors` Iran servers that can take either; the first one ranks best."""
    monkeypatch.setattr(get_settings(), "read_only", False)
    told, ran = [], []
    monkeypatch.setattr(failover, "_notice", told.append)
    monkeypatch.setattr(failover, "_describe", lambda p: ", ".join(t["name"] for t in p["tunnels"]) + " -> " + p["target"]["name"])
    st.put("repair", {"mode": "move", "server_minutes": 5})
    ids = _outage(dead=(2,), survivors=survivors)

    with session() as db:
        a, b = Server(name="TR2", host="198.51.100.2", role="foreign", online=True), Server(name="TR3", host="198.51.100.3", role="foreign", online=True)
        db.add_all([a, b])
        db.flush()
        t0, t1 = (db.scalars(select(Tunnel).where(Tunnel.name == n)).one() for n in ("d0-t0", "d0-t1"))
        t0.foreign_server_id, t1.foreign_server_id = a.id, (a.id if same else b.id)

    def plan_dead(sid):
        with session() as db:
            s = db.get(Server, sid)
            ts = [{"id": t.id, "name": t.name} for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == sid).order_by(Tunnel.id))]
            name, host = s.name, s.host

        rows = [_row(ids["alive"][i], f"alive{i}", resources=90 - 5 * i) for i in range(survivors)]
        return {"server_id": sid, "server": name, "ip": host, "reason": "down", "why": "off", "tunnels": ts, "dns": [], "pulled": [], "problems": [], "target": None,
                "_rankings": {t["id"]: [dict(r) for r in rows] for t in ts}}

    monkeypatch.setattr(failover, "plan_dead", plan_dead)
    monkeypatch.setattr(failover, "run_plan", lambda p: ran.append([p]) or 1)
    monkeypatch.setattr(failover, "run_parts", lambda parts: ran.append(list(parts)) or 1)
    st.put("failover", {"seen": {str(ids["dead"][0]): 1}})
    return ids, told, ran


def test_the_two_servers_of_a_location_leave_a_dead_iran_server_for_two_different_ones(monkeypatch):
    ids, told, ran = _twin_world(monkeypatch)
    failover.check()
    assert len(ran) == 1 and len(ran[0]) == 2
    a, b = ran[0]
    assert [t["name"] for t in a["tunnels"]] == ["d0-t0"] and a["target"]["id"] == ids["alive"][0]
    assert [t["name"] for t in b["tunnels"]] == ["d0-t1"] and b["target"]["id"] == ids["alive"][1]          # not the best ranked: that one has just been given the twin
    assert a["part"] is True and b["part"] is True and failover.held() == {ids["alive"][0]: 1, ids["alive"][1]: 1}
    assert len(told) == 1 and "sends them to different Iran servers" in told[0] and "d0-t0 -> alive0" in told[0] and "d0-t1 -> alive1" in told[0]

    with session() as db:
        texts = [e.text for e in db.scalars(select(Event).where(Event.domain == "actions"))]

    assert any("go to different Iran servers (alive0, alive1); 2 of 2 move now." in x for x in texts)


def test_with_one_iran_server_left_the_twins_go_there_together_up_is_better_than_down(monkeypatch):
    ids, told, ran = _twin_world(monkeypatch, survivors=1)
    failover.check()
    assert len(ran) == 1 and len(ran[0]) == 1 and len(ran[0][0]["tunnels"]) == 2 and ran[0][0]["target"]["id"] == ids["alive"][0] and not ran[0][0].get("part")
    assert failover.held() == {ids["alive"][0]: 2}                                 # (what the try to part them reserved was given back)
    assert len(told) == 1 and "different Iran servers" not in told[0]


def test_two_tunnels_of_the_same_server_and_a_rule_that_is_off_move_as_one_plan(monkeypatch):
    ids, _told, ran = _twin_world(monkeypatch, same=True)
    failover.check()
    assert len(ran) == 1 and len(ran[0]) == 1 and len(ran[0][0]["tunnels"]) == 2 and ran[0][0]["target"]["id"] == ids["alive"][0]


def test_the_rule_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(detect, "APART", False)
    ids, _told, ran = _twin_world(monkeypatch)
    failover.check()
    assert len(ran) == 1 and len(ran[0]) == 1 and len(ran[0][0]["tunnels"]) == 2 and ran[0][0]["target"]["id"] == ids["alive"][0]


def test_a_tunnel_does_not_return_to_the_server_its_twin_is_on():
    with session() as db:
        o, x = Server(name="ir1", host="203.0.113.1", role="iran", online=True), Server(name="ir2", host="203.0.113.2", role="iran", online=True)
        f2, f3, nl = (Server(name=n, host=f"198.51.100.{i}", role="foreign", online=True) for i, n in enumerate(("TR2", "TR3", "NL"), 2))
        db.add_all([o, x, f2, f3, nl])
        db.flush()
        twin = Tunnel(name="tr3-ir1", type="backhaul", transport="tcp", iran_server_id=o.id, foreign_server_id=f3.id, state="up", forwarded_ports=[443])
        me = Tunnel(name="tr2-ir2", type="backhaul", transport="tcp", iran_server_id=x.id, foreign_server_id=f2.id, state="up", forwarded_ports=[444])
        other = Tunnel(name="nl-ir2", type="backhaul", transport="tcp", iran_server_id=x.id, foreign_server_id=nl.id, state="up", forwarded_ports=[445])
        db.add_all([twin, me, other])
        db.flush()
        oid, twin_id, me_id, other_id = o.id, twin.id, me.id, other.id

    said = doctor.apart_clash(me_id, oid)
    assert "tr3-ir1 runs on that server" in said and "TR3 is a server of the same location as TR2" in said and "not returned" in said
    assert doctor.apart_clash(other_id, oid) == "" and doctor.apart_clash(twin_id, oid) == "" and doctor.apart_clash(10 ** 6, oid) == ""

    with session() as db:
        db.get(Tunnel, twin_id).enabled = False                                    # only a switched-off standby of TR3 is left there

    assert doctor.apart_clash(me_id, oid) == ""
