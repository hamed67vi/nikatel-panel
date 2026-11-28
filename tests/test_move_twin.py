"""1.69.311: the new tunnel of a move takes a FREE temporary name, and the Doctor's resource rule does not move a tunnel again while the new tunnel of its last move still stands beside it.

The live panel lost two moves to `UNIQUE constraint failed: tunnels.name` and moved one tunnel four times in eight hours: the old tunnel was kept (its users did not leave), so the server's RAM stayed high,
the rule fired again, and the second move built the same temporary name once more."""
import pytest

from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Server, Tunnel
from nikatel.services import detect, doctor, failover
from nikatel.services import settings as st


# ------------------------------------------------------------------ the pure rules
def test_the_temporary_name_is_free():
    assert failover._temp_name("ca-prov-a") == "ca-prov-a-mv"                           # (nothing held: the shape it always had)
    assert failover._temp_name("a-very-long-tunnel-name") == "a-very-long-mv"
    assert failover._temp_name("mvtest1", "mvtest1-mv") == "mvtest1-mw"
    assert failover._temp_name("t1", "", {"t1"}) == "t1-mv"                             # (its own name is not the temporary name)
    assert failover._temp_name("t1", "", {"t1", "t1-mv"}) == "t1-mw"                    # (-mv is held by the twin of an earlier move: -mw)
    assert failover._temp_name("t1", "t1-mv", {"t1"}) == "t1-mw"                        # (moved before: -mw first)
    assert failover._temp_name("t1", "t1-mv", {"t1", "t1-mw"}) == "t1-mv"               # (-mw is held: the other name, when the pure rule is asked alone)
    with pytest.raises(ValueError, match="both in use"):
        failover._temp_name("t1", "", {"t1", "t1-mv", "t1-mw"})                         # (both held: the move says so and builds nothing)


def test_the_twin_names_match_the_old_rule():
    assert failover.twin_names("t1") == ("t1-mv", "t1-mw")
    assert failover.twin_names("t1", "t1-mv") == ("t1-mw", "t1-mv")
    assert failover.twin_names("t1", "t1-mw") == ("t1-mv", "t1-mw")
    assert failover.twin_names("a-very-long-tunnel-name") == ("a-very-long-mv", "a-very-long-mw")


def test_a_tunnel_has_a_twin_only_when_another_tunnel_holds_its_temporary_name():
    names = {"t1", "t1-mv", "other"}
    assert doctor.has_twin("t1", names) is True
    assert doctor.has_twin("other", names) is False
    assert doctor.has_twin("t1-mv", names) is False                                     # (the twin is not its own twin)
    assert doctor.has_twin("t1", {"t1"}) is False
    assert doctor.has_twin("t1", {"t1", "t1-mw"}) is True                               # (-mw counts too)


# ------------------------------------------------------------------ the names a move must not take
def test_every_name_a_tunnel_holds_counts_as_taken():
    with session() as db:
        ir, fx = Server(name="ir1", host="203.0.113.5", role="iran", online=True), Server(name="fx", host="203.0.113.50", role="foreign", online=True)
        db.add_all([ir, fx])
        db.flush()
        db.add(Tunnel(name="t1", type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=fx.id, state="up", forwarded_ports=[80], record={"slug": "t1-mv"}))
        db.add(Tunnel(name="t2", type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=fx.id, state="up", forwarded_ports=[81], record=None))

    taken = failover._taken_names()
    assert {"t1", "t1-mv", "t2"} <= taken                                                # (the panel name AND the name it was built with)
    assert failover._temp_name("t1", "t1-mv", taken) == "t1-mw"                          # (the old rule's pick is free here)
    assert failover._temp_name("t2", "", taken) == "t2-mv"


# ------------------------------------------------------------------ the resource rule
def test_the_resource_rule_skips_a_tunnel_whose_twin_still_stands(monkeypatch):
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(doctor, "saturated_servers", lambda now=None: [{"id": 1, "name": "ir1", "why": "RAM at or above 90 % for 15 minutes"}])
    monkeypatch.setattr(doctor, "_tunnels_on", lambda sid: [{"id": 11, "name": "t-busy", "state": "up", "rx": 50, "tx": 5, "foreign_id": 9, "ports": "80"},
                                                           {"id": 12, "name": "t-next", "state": "up", "rx": 20, "tx": 2, "foreign_id": 9, "ports": "81"}])
    monkeypatch.setattr(detect, "auto_iran", lambda foreign_id, ports="": [{"id": 1, "name": "ir1", "score": 50, "resources": 5, "quality": 90}, {"id": 2, "name": "ir2", "score": 80, "resources": 80, "quality": 85, "reason": "40 ms"}])
    st.put("repair", {"mode": "move"})

    with session() as db:
        ir, fx = Server(name="ir1", host="203.0.113.5", role="iran", online=True), Server(name="fx", host="203.0.113.50", role="foreign", online=True)
        db.add_all([ir, fx])
        db.flush()

        for n, p in (("t-busy", 80), ("t-next", 81), ("t-busy-mv", 82)):         # (t-busy-mv = the new tunnel of an earlier move of t-busy)
            db.add(Tunnel(name=n, type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=fx.id, state="up", forwarded_ports=[p]))

    moved = []
    monkeypatch.setattr(doctor, "move_now", lambda tid, iran_id, reason="manual", why="": moved.append((tid, iran_id, reason)) or 1)
    doctor.resources()
    assert moved == [(12, 2, "resources")]                                             # (the busiest has its twin beside it: the next one goes)


def test_the_resource_rule_still_moves_the_busiest_when_it_has_no_twin(monkeypatch):
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(doctor, "saturated_servers", lambda now=None: [{"id": 1, "name": "ir1", "why": "RAM at or above 90 % for 15 minutes"}])
    monkeypatch.setattr(doctor, "_tunnels_on", lambda sid: [{"id": 11, "name": "t-busy", "state": "up", "rx": 50, "tx": 5, "foreign_id": 9, "ports": "80"},
                                                           {"id": 12, "name": "t-next", "state": "up", "rx": 20, "tx": 2, "foreign_id": 9, "ports": "81"}])
    monkeypatch.setattr(detect, "auto_iran", lambda foreign_id, ports="": [{"id": 1, "name": "ir1", "score": 50, "resources": 5, "quality": 90}, {"id": 2, "name": "ir2", "score": 80, "resources": 80, "quality": 85, "reason": "40 ms"}])
    st.put("repair", {"mode": "move"})

    with session() as db:
        ir, fx = Server(name="ir1", host="203.0.113.5", role="iran", online=True), Server(name="fx", host="203.0.113.50", role="foreign", online=True)
        db.add_all([ir, fx])
        db.flush()

        for n, p in (("t-busy", 80), ("t-next", 81)):
            db.add(Tunnel(name=n, type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=fx.id, state="up", forwarded_ports=[p]))

    moved = []
    monkeypatch.setattr(doctor, "move_now", lambda tid, iran_id, reason="manual", why="": moved.append((tid, iran_id, reason)) or 1)
    doctor.resources()
    assert moved == [(11, 2, "resources")]
