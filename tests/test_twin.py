"""1.69.392 - the twin of a foreign server that is off: the users of its tunnels are carried on inside Iran to a tunnel of the other server of the same location, and go back when their own tunnel has held.

The owner, 2026-12-23: on 2026-12-20 a foreign server was off for four hours and its configs were down until he replaced it, while the other server of the location stood beside it with a tunnel that was fine.
Nothing here touches a server: the detour's rules and Telegram are fakes."""
import time

from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import actions, detour, farstandby, telegram, twin
from nikatel.services import settings as st
from nikatel.services import tunnels as tun


# ------------------------------------------------------------------ pure
def test_the_ports_of_one_tunnel_that_the_tunnel_of_the_twin_can_carry():
    assert twin.foreign_map("8072,1822:1820, 11422:8680") == {8072: 8072, 1822: 1820, 11422: 8680} and twin.foreign_map("") == {} and twin.foreign_map("x,12:y,7") == {7: 7}
    assert twin.pairs_for("8072,1822:1820,11422:8680", "8077:8075,1821:1820,11421:8680") == {1822: 1821, 11422: 11421}          # 8072 leads to an inbound the other tunnel does not carry
    assert twin.pairs_for("8078:8072,1823:1820,11423:8680", "8075,1824:1820,11123:8680,16451:1846") == {1823: 1824, 11423: 11123}
    assert twin.pairs_for("1830", "8075,11432:8680") == {} and twin.pairs_for("11422:8680", "11421:8680,21421:8680") == {11422: 11421}


def _t(i, name, place, foreign, iran, state="up", since=100, mapping="1821:1820,11421:8680", **kw):
    return {"id": i, "name": name, "place": place, "foreign_id": foreign, "iran_id": iran, "state": state, "state_since": since, "mapping": mapping, "iran_online": True, "foreign_online": True, **kw}


def test_the_twin_is_another_server_of_the_same_location_with_a_tunnel_that_is_up_elsewhere():
    p = _t(1, "tr3-a", "TR", 30, 1, "down", 500, "8072,1822:1820,11422:8680")
    good = _t(2, "tr2-b", "TR", 20, 2)
    pick = twin.pick_twin
    assert pick(p, [p, good], 1000)[0]["name"] == "tr2-b" and pick(p, [p, good], 1000)[1] == {1822: 1821, 11422: 11421}
    assert pick(p, [p, _t(2, "de1-b", "DE", 20, 2)], 1000) is None                                       # another location
    assert pick(p, [p, _t(2, "tr3-b", "TR", 30, 2)], 1000) is None                                       # the same (dead) foreign server
    assert pick(p, [p, _t(2, "tr2-b", "TR", 20, 1)], 1000) is None                                       # the same Iran server: its rules would lead to itself
    assert pick(p, [p, _t(2, "tr2-b", "TR", 20, 2, "degraded")], 1000) is None and pick(p, [p, _t(2, "tr2-b", "TR", 20, 2, since=950)], 1000) is None          # not up, or up for a moment only
    assert pick(p, [p, _t(2, "tr2-b", "TR", 20, 2, foreign_online=False)], 1000) is None and pick(p, [p, _t(2, "tr2-b", "TR", 20, 2, iran_online=False)], 1000) is None
    assert pick(p, [p, _t(2, "tr2-b", "TR", 20, 2, mapping="8077:8075")], 1000) is None                  # no port in common
    assert pick(p, [p, _t(2, "tr2-z", "TR", 20, 2), _t(3, "tr4-c", "TR", 40, 3, mapping="11441:8680"), _t(4, "tr2-b", "TR", 20, 4)], 1000)[0]["name"] == "tr2-b"          # the most ports, then the name
    assert pick({**p, "place": ""}, [p, good], 1000) is None


def test_what_is_done_for_one_tunnel():
    p = {"state": "down", "state_since": 1000, "foreign_off": True, "iran_online": True, "foreign_name": "TR3"}
    tw = {"name": "tr2-b"}

    def d(p_=p, twin_=tw, now=1200, **kw):
        return twin.decide(p_, twin_, now=now, **{"on": True, "auto": True, **kw})[0]

    assert d() == "carry" and "TR3 does not answer" in twin.decide(p, tw, now=1200, on=True, auto=True)[1]
    assert d(now=1100) == "wait"                                                                         # down for 100 s: the checks are not sure yet
    assert d({**p, "state": "up"}) == "wait" and d({**p, "state": "degraded"}) == "wait"
    assert d({**p, "foreign_off": False}) == "wait"                                                      # the server answers the panel: a route that is cut is the far standby's and the failover's business
    assert d({**p, "iran_online": False}) == "wait" and d({**p, "protected": True}) == "wait"
    assert d(twin_=None) == "wait" and d(on=False) == "wait" and d(auto=False) == "wait" and d(retry_at=1300) == "wait"
    assert d(routed=True) == "hold" and d({**p, "state": "up"}, routed=True) == "hold"                   # the way back is the detour's


# ------------------------------------------------------------------ the job
class World:
    """tr3-abc01 (abc01 ⇄ TR3) and tr2-xyz01 (xyz01 ⇄ TR2) are up; de1-abc01 goes to another location."""

    def __init__(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "read_only", False)
        monkeypatch.setattr(twin.jobs, "stopping", lambda: False)
        monkeypatch.setattr(actions, "doctor_mode", lambda: "move")
        self.put, self.far, self.told, self.refuse = [], {}, [], ""
        twin._RETRY.clear()
        twin._NOTE.clear()
        tun.HANDED.clear()
        now = int(time.time())

        with session() as db:
            a1 = Server(name="abc01", host="203.0.113.5", role="iran", online=True)
            x1 = Server(name="xyz01", host="203.0.113.9", role="iran", online=True)
            tr3 = Server(name="TR3", host="198.51.100.3", role="foreign", online=True)
            tr2 = Server(name="TR2", host="198.51.100.2", role="foreign", online=True)
            de1 = Server(name="DE1", host="198.51.100.1", role="foreign", online=True)
            db.add_all([a1, x1, tr3, tr2, de1])
            db.flush()
            self.ids = {s.name: s.id for s in (a1, x1, tr3, tr2, de1)}

            for name, iran, foreign, ports, mapping in (("tr3-abc01", a1, tr3, [8072, 1822, 11422], "8072,1822:1820,11422:8680"), ("tr2-xyz01", x1, tr2, [8077, 1821, 11421], "8077:8075,1821:1820,11421:8680"),
                                                         ("de1-abc01", a1, de1, [1823, 11423], "1823:1820,11423:8680")):
                db.add(Tunnel(name=name, type="backhaul", transport="tcpmux", iran_server_id=iran.id, foreign_server_id=foreign.id, state="up", state_since=now - 5000, created_at=now - 90_000,
                              forwarded_ports=ports, record={"port_mapping": mapping}))

        monkeypatch.setattr(detour, "put_far", self.put_far)
        monkeypatch.setattr(detour, "far_all", lambda: dict(self.far))
        monkeypatch.setattr(telegram, "send_text", lambda text, require_enabled=True: self.told.append(text) or (True, ""))

    def put_far(self, server_id, target, pairs, tunnel, hold):
        self.put.append({"server": server_id, "target": target, "pairs": dict(pairs), "tunnel": tunnel, "hold": hold})

        if self.refuse:
            return [], self.refuse

        self.far[(server_id, tunnel)] = sorted(pairs)
        return sorted(pairs), ""

    def set(self, tunnel=None, since=None, **server):
        with session() as db:
            if tunnel:
                t = db.query(Tunnel).filter(Tunnel.name == "tr3-abc01").one()
                t.state, t.state_since = tunnel, int(time.time()) - (since if since is not None else 0)

            for name, online in server.items():
                db.get(Server, self.ids[name]).online = online

    def events(self):
        with session() as db:
            return [e.text for e in db.query(Event).order_by(Event.id) if e.text.startswith("Twin")]


def test_a_tunnel_whose_foreign_server_is_off_hands_its_users_to_the_tunnel_of_the_twin(monkeypatch):
    w = World(monkeypatch)
    twin.run()
    assert w.put == []                                                                                   # everything is up
    w.set("down", 60, TR3=False)
    twin.run()
    assert w.put == []                                                                                   # a minute only
    w.set("down", 200, TR3=True)
    twin.run()
    assert w.put == []                                                                                   # the server answers the panel: not this job's cut
    w.set("down", 200, TR3=False)
    twin.run()
    assert len(w.put) == 1 and w.put[0]["server"] == w.ids["abc01"] and w.put[0]["tunnel"] == "tr2-xyz01" and w.put[0]["pairs"] == {1822: 1821, 11422: 11421}
    assert w.put[0]["target"] == {"id": w.ids["xyz01"], "name": "xyz01", "ip": "203.0.113.9"} and w.put[0]["hold"] == twin.HOLD
    use = st.get("twin")["use"]["tr3-abc01"]
    assert use["twin"] == "tr2-xyz01" and use["ports"] == [1822, 11422] and use["left"] == [8072] and use["by"] == "TR2" and "tr3-abc01" in tun.HANDED
    assert len(w.told) == 1 and "carried on inside Iran to tr2-xyz01 (xyz01 ⇄ TR2), the other server of TR" in w.told[0] and "Port 8072 leads to an inbound that tunnel does not carry and stays down" in w.told[0]
    assert w.ids["xyz01"] in farstandby.hosts_now()                                                      # the Doctor does not call the twin's Iran server crowded for its guests
    twin.run()
    twin.run()
    assert len(w.put) == 1 and len(w.told) == 1                                                          # once: the carry stands
    s = twin.state()
    row = next(r for r in s["rows"] if r["tunnel"] == "tr3-abc01")
    assert s["in_use"] == 1 and row["in_use"]["twin"] == "tr2-xyz01" and next(r for r in s["rows"] if r["tunnel"] == "de1-abc01")["away"] is True
    w.set("up", 700, TR3=True)                                                                           # the server is back; the detour's job lets the ports go when the tunnel has held
    w.far.clear()
    twin.run()
    assert st.get("twin")["use"] == {} and "tr3-abc01" not in tun.HANDED and len(w.told) == 2 and "are off tr2-xyz01 (TR2) again" in w.told[1]
    assert len(w.events()) == 2 and w.ids["xyz01"] not in farstandby.hosts_now()


def test_a_carry_that_cannot_be_put_is_said_once_and_tried_again(monkeypatch):
    w = World(monkeypatch)
    w.refuse = "xyz01 does not answer abc01 on the port(s) of the far standby"
    w.set("down", 200, TR3=False)
    twin.run()
    twin.run()
    assert len(w.put) == 1 and st.get("twin")["use"] == {} and w.told == [] and len(w.events()) == 1 and "could not be carried on" in w.events()[0]          # (tried again after a minute, said once)
    twin._RETRY.clear()
    w.refuse = ""
    twin.run()
    assert len(w.put) == 2 and st.get("twin")["use"]["tr3-abc01"]["ports"] == [1822, 11422]


def test_the_switch_the_times_and_the_preview(monkeypatch, client):
    w = World(monkeypatch)
    r = client.get("/api/twin").json()
    row = next(x for x in r["rows"] if x["tunnel"] == "tr3-abc01")
    assert r["ok"] and r["on"] is True and r["after"] == 120 and r["hold_minutes"] == 10 and r["with_twin"] == 3
    assert row["twin"] == "tr2-xyz01" and row["ports"] == {"1822": 1821, "11422": 11421} and row["left"] == [8072] and row["place"] == "TR"          # what WOULD happen, read without an outage
    assert client.put("/api/twin", json={"after": 5}).status_code == 400 and client.put("/api/twin", json={"hold_minutes": 500}).status_code == 400
    r = client.put("/api/twin", json={"on": False, "after": 300, "hold_minutes": 20}).json()
    assert r["on"] is False and r["after"] == 300 and r["hold_minutes"] == 20
    w.set("down", 400, TR3=False)
    twin.run()
    assert w.put == []                                                                                   # switched off: nobody is carried on


# ------------------------------------------------------------------ another location, and the drain (1.69.401)
def test_a_location_with_one_server_is_carried_by_another_location_when_the_owner_allows_it():
    """1.69.401 - the owner, 2026-12-24: the customers of a server that is off may leave through a server of another country until theirs is back."""
    p = _t(1, "fr-a", "FR", 30, 1, "down", 500, "8075,1827:1820,11427:8680")
    de = _t(2, "de1-b", "DE", 20, 2, mapping="8078:8072,1823:1820,11423:8680", rtt=85.0)
    it = _t(3, "it-c", "IT", 40, 3, mapping="8072,1841:1820,11435:8680", rtt=60.0)
    ai = _t(4, "de3-d", "DE", 50, 4, mapping="1830", rtt=10.0)
    pick = twin.pick_twin
    assert pick(p, [p, de, it, ai], 1000) is None                                                        # not without the owner's yes
    got = pick(p, [p, de, it, ai], 1000, other=True)
    assert got[0]["name"] == "it-c" and got[1] == {1827: 1841, 11427: 11435}                              # as many ports as the other one, and it answers faster from Iran
    assert pick(p, [p, de, ai], 1000, other=True)[0]["name"] == "de1-b"
    fr2 = _t(5, "fr2-e", "FR", 60, 5, mapping="11447:8680", rtt=900.0)
    assert pick(p, [p, de, it, fr2], 1000, other=True)[0]["name"] == "fr2-e"                              # a server of its own location always comes first, however far it is
    us = _t(6, "us-f", "US", 70, 6, "down", 500, "1818,1819,1830")
    assert pick(us, [us, de, it, ai], 1000, other=True) == (ai, {1830: 1830})                             # the AI configs find each other: the same AI inbound on both servers
    assert pick(p, [p, {**it, "state": "degraded"}, {**de, "foreign_online": False}], 1000, other=True) is None


def test_the_users_of_a_dead_server_leave_through_another_country_and_the_notice_says_so(monkeypatch):
    w = World(monkeypatch)
    w.set("down", 200, TR3=False)

    with session() as db:
        db.query(Tunnel).filter(Tunnel.name == "tr2-xyz01").one().state = "degraded"                     # the other server of its location has no tunnel that could take them

    twin.run()
    assert w.put == []                                                                                   # de1 rides the SAME Iran server: its rules would lead to itself

    with session() as db:
        de = db.query(Tunnel).filter(Tunnel.name == "de1-abc01").one()
        de.iran_server_id = w.ids["xyz01"]

    twin.run()
    assert len(w.put) == 1 and w.put[0]["tunnel"] == "de1-abc01" and w.put[0]["pairs"] == {1822: 1823, 11422: 11423}
    assert len(w.told) == 1 and "a server of ANOTHER location (DE): TR has no second server, so they leave through DE meanwhile" in w.told[0]
    assert st.get("twin")["use"]["tr3-abc01"]["away"] is True and next(r for r in twin.state()["rows"] if r["tunnel"] == "tr3-abc01")["in_use"]["by"] == "DE1"
    assert twin.configure(other=False)["other"] is False
    w.far.clear()
    twin.run()                                                                                           # the first carry is over (told), and no new one: the owner took the yes back
    assert len(w.put) == 1


def test_a_node_that_is_updated_is_drained_first_quietly(monkeypatch):
    w = World(monkeypatch)
    assert twin.drain(w.ids["TR3"], "the node TR3 is updated: its Xray restarts") == ["tr3-abc01"]
    assert len(w.put) == 1 and w.put[0]["tunnel"] == "tr2-xyz01" and w.put[0]["hold"] == twin.DRAIN_HOLD
    assert w.told == [] and any("is drained (the node TR3 is updated" in x for x in w.events())           # an event, not a notice: nineteen nodes a night
    assert twin.drain(w.ids["TR3"], "again") == []                                                       # it is carried already
    twin.run()
    assert len(w.put) == 1                                                                               # the job leaves a carry that stands alone
    w.far.clear()
    twin.run()
    assert st.get("twin")["use"] == {} and w.told == [] and any("are off tr2-xyz01" in x for x in w.events())
    assert twin.drain(w.ids["DE1"], "the node DE1 is updated") == ["de1-abc01"] and w.put[-1]["tunnel"] == "tr2-xyz01"          # a location with one server: another location takes its new connections
    twin.configure(on=False)
    assert twin.drain(w.ids["TR3"], "switched off") == []


def test_of_two_other_locations_the_one_whose_own_users_are_fine_comes_before_the_nearer_one():
    p = _t(1, "fr-a", "FR", 30, 1, "down", 500, "8075,1827:1820,11427:8680")
    near_but_weak = _t(2, "us-b", "US", 20, 2, mapping="8079:8075,1829:1820,11429:8680", rtt=20.0, weak=True)          # its own users get a poor connection
    fine = _t(3, "de1-c", "DE", 40, 3, mapping="8078:8072,1823:1820,11423:8680", rtt=85.0)
    assert twin.pick_twin(p, [p, near_but_weak, fine], 1000, other=True)[0]["name"] == "us-b"                # three ports in common beat two ...
    same_ports = {**near_but_weak, "mapping": "1829:1820,11429:8680"}
    assert twin.pick_twin(p, [p, same_ports, fine], 1000, other=True)[0]["name"] == "de1-c"                  # ... and with as many, the tunnel whose users are fine


# ------------------------------------------------------------------ a carry that stands puts itself right (1.69.402)
def test_a_carry_is_moved_to_the_own_location_or_off_a_dead_carrier_and_never_between_equals():
    """1.69.402 - the owner, 2026-12-24: when the server of the location is back or replaced, the Doctor itself must fix the locations."""
    p = _t(1, "fr-a", "FR", 30, 1, "down", 500, "1827:1820,11427:8680")
    de = _t(2, "de1-b", "DE", 20, 2, mapping="1823:1820,11423:8680", rtt=85.0)
    it = _t(3, "it-c", "IT", 40, 3, mapping="1841:1820,11435:8680", rtt=60.0)
    fr2 = _t(4, "fr2-d", "FR", 50, 4, mapping="11447:8680", rtt=300.0)
    away = {"twin": "de1-b", "away": True, "ports": [1827, 11427]}
    re = twin.repick
    assert re(p, away, [p, de, it], 1000, True) is None                                                  # another country is nearer now: the users are not moved from one stranger to the next
    got = re(p, away, [p, de, it, fr2], 1000, True)
    assert got[0]["name"] == "fr2-d" and got[1] == {11427: 11447} and got[2] == "a server of its own location (FR) can take its users now"
    assert re(p, {**away, "twin": "fr2-d", "away": False}, [p, de, it, fr2], 1000, True) is None         # they are home
    dead = {**de, "state": "down", "state_since": 1000 - twin.CARRIER_DOWN}
    assert re(p, away, [p, {**dead, "state_since": 990}, it], 1000, True) is None                        # down for ten seconds: a lost check
    assert re(p, away, [p, dead, it], 1000, True)[0]["name"] == "it-c" and "de1-b, which carried its users, is down itself" in re(p, away, [p, dead, it], 1000, True)[2]
    assert re(p, away, [p, it], 1000, True)[2] == "de1-b, which carried its users, is gone"
    assert re(p, away, [p, dead], 1000, True) is None and re(p, away, [p, dead, it], 1000, False) is None          # nobody else / the owner took the yes back
    assert re({**p, "state": "up"}, away, [p, de, it, fr2], 1000, True) is None                          # its own tunnel is up again: the way home is the detour's
    assert re(p, {**away, "quiet": True}, [p, de, it, fr2], 1000, True) is None                          # the three minutes of an update
    assert twin.orphan("fr-a", {"server_id": 1, "ports": [1827]}, [p]) is False and twin.orphan("fr-a", {"server_id": 1, "ports": [1827]}, [de, it]) is True
    assert twin.orphan("fr-a", {"server_id": 1, "ports": [1827]}, [_t(9, "fr-new", "FR", 77, 1, mapping="1827:1820")]) is False          # another name, the same users' port on that server: it takes them back
    assert twin.orphan("fr-a", {"server_id": 1, "ports": [1827]}, [_t(9, "fr-a", "FR", 77, 5)]) is True                                 # the tunnel lives on ANOTHER Iran server now


def test_users_who_left_through_another_country_are_moved_home_as_soon_as_their_own_location_has_a_server(monkeypatch):
    w = World(monkeypatch)
    w.set("down", 200, TR3=False)

    with session() as db:
        db.query(Tunnel).filter(Tunnel.name == "tr2-xyz01").one().state = "degraded"                     # the second server of the location cannot take them yet
        db.query(Tunnel).filter(Tunnel.name == "de1-abc01").one().iran_server_id = w.ids["xyz01"]

    twin.run()
    assert len(w.put) == 1 and w.put[0]["tunnel"] == "de1-abc01" and st.get("twin")["use"]["tr3-abc01"]["away"] is True
    twin.run()
    assert len(w.put) == 1                                                                               # nothing better: the carry stands

    with session() as db:
        t = db.query(Tunnel).filter(Tunnel.name == "tr2-xyz01").one()
        t.state, t.state_since = "up", int(time.time()) - 300

    twin.run()
    assert len(w.put) == 2 and w.put[1]["tunnel"] == "tr2-xyz01" and w.put[1]["pairs"] == {1822: 1821, 11422: 11421}
    use = st.get("twin")["use"]["tr3-abc01"]
    assert use["twin"] == "tr2-xyz01" and use["away"] is False and use["by"] == "TR2"
    assert len(w.told) == 2 and "is still cut and a server of its own location (TR) can take its users now" in w.told[1] and "the other server of TR" in w.told[1]
    twin.run()
    assert len(w.put) == 2                                                                               # home: no more moves


def test_a_carrier_that_dies_hands_the_users_on_and_a_carry_nobody_can_take_back_is_taken_off(monkeypatch):
    w = World(monkeypatch)
    ended = []
    monkeypatch.setattr(detour, "end_far", lambda sid, name: ended.append((sid, name)) or w.far.pop((sid, name), None) or [])
    w.set("down", 200, TR3=False)

    with session() as db:
        db.query(Tunnel).filter(Tunnel.name == "de1-abc01").one().iran_server_id = w.ids["xyz01"]

    twin.run()
    assert w.put[-1]["tunnel"] == "tr2-xyz01"

    with session() as db:
        t = db.query(Tunnel).filter(Tunnel.name == "tr2-xyz01").one()
        t.state, t.state_since = "down", int(time.time()) - 20

    twin.run()
    assert len(w.put) == 1                                                                               # twenty seconds

    with session() as db:
        db.query(Tunnel).filter(Tunnel.name == "tr2-xyz01").one().state_since = int(time.time()) - 90

    twin.run()
    assert len(w.put) == 2 and w.put[1]["tunnel"] == "de1-abc01" and "tr2-xyz01, which carried its users, is down itself" in w.told[1] and "ANOTHER location (DE)" in w.told[1]
    w.far.pop((w.ids["abc01"], "tr2-xyz01"), None)                                                       # (the real rules of a port are replaced; the fake keeps both)

    with session() as db:                                                                                # the owner deletes the dead tunnel: nothing on abc01 forwards its ports any more
        db.delete(db.query(Tunnel).filter(Tunnel.name == "tr3-abc01").one())

    twin.run()
    assert ended == [] and "tr3-abc01" in st.get("twin")["use"]                                          # not at once: a replacement deletes a tunnel and builds it again
    twin._GONE["tr3-abc01"] -= twin.GONE_AFTER + 5
    twin.run()
    assert ended == [(w.ids["abc01"], "de1-abc01")] and st.get("twin")["use"] == {} and "tr3-abc01" not in tun.HANDED
    assert any("tr3-abc01 is not on abc01 any more" in x for x in w.events()) and len(w.told) == 2       # an event, not a notice


def test_a_quiet_carry_does_not_stand_in_the_way_when_the_server_really_goes_off(monkeypatch):
    """1.69.404 - the three minutes of an update (or the ride of one AI port) carry a tunnel that is UP; when its server then goes off, the real carry takes all its ports and the owner is told."""
    w = World(monkeypatch)
    assert twin.drain(w.ids["TR3"], "the node TR3 is updated") == ["tr3-abc01"] and st.get("twin")["use"]["tr3-abc01"]["quiet"] is True
    w.set("down", 60, TR3=False)
    twin.run()
    assert len(w.put) == 1 and w.told == []                                                              # a minute: the quiet carry serves them
    w.set("down", 200, TR3=False)
    twin.run()
    assert len(w.put) == 2 and w.put[1]["hold"] == twin.HOLD and st.get("twin")["use"]["tr3-abc01"]["quiet"] is False and len(w.told) == 1 and "is cut (down for" in w.told[0]
