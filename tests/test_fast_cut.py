"""1.69.395 - the first sign of a cut is acted on sooner: a config whose newest test failed puts its tunnel in the fast lane of the tunnel checks at once, instead of waiting for the tunnel's own turn of the
slow cycle (up to a minute). The owner, 2026-12-24: every config that is cut must get its standby at once. Nothing here touches a server: the check itself is a fake."""
import time

from nikatel.db import session
from nikatel.models import Config, Server, Tunnel
from nikatel.services import configs, tunnels


def _world(n=1):
    now = int(time.time())

    with session() as db:
        ir = Server(name="abc01", host="203.0.113.5", role="iran", online=True)
        fo = Server(name="fo1", host="198.51.100.1", role="foreign", online=True)
        db.add_all([ir, fo])
        db.flush()
        ids = []

        for i in range(n):
            t = Tunnel(name=f"t{i}", type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=fo.id, state="up", state_since=now - 5000, last_check_at=now - 20, forwarded_ports=[8000 + i])
            db.add(t)
            db.flush()
            ids.append(t.id)

    tunnels.SUSPECT_NOW.clear()
    return ids, now


def test_a_suspected_tunnel_is_looked_at_by_the_fast_lane_although_its_last_check_passed(monkeypatch):
    ids, _now = _world(2)
    seen = []
    monkeypatch.setattr(tunnels, "_check_safely", lambda tid, **kw: seen.append((tid, kw)))
    tunnels.check_unhealthy()
    assert seen == []                                                                      # both are up and their last checks passed: the slow cycle's business
    tunnels.suspect(ids[0])
    tunnels.check_unhealthy()
    assert seen == [(ids[0], {"fresh_ext": True})]                                         # with a fresh look from another Iran server

    with session() as db:
        db.get(Tunnel, ids[0]).last_check_at = int(time.time()) - 2

    tunnels.check_unhealthy()
    assert len(seen) == 1                                                                  # looked at two seconds ago: not again yet
    tunnels.SUSPECT_NOW[ids[0]] = time.time() - 1
    tunnels.check_unhealthy()
    assert len(seen) == 1 and tunnels.SUSPECT_NOW == {}                                    # the suspicion is over


def test_a_config_whose_newest_test_failed_puts_its_tunnel_in_the_fast_lane(monkeypatch):
    ids, now = _world(8)

    with session() as db:
        db.add(Config(name="C0", tunnel="t0", status="up", status_since=now - 9000, meta={"pend": {"status": "down", "n": 1, "at": now - 5}}))          # one failed read: not yet a verdict on the config
        db.add(Config(name="C1", tunnel="t1", status="up", status_since=now - 9000, meta={"pend": {"status": "up", "n": 40, "at": now - 5}}))
        db.add(Config(name="C2", tunnel="t2", status="down", status_since=now - 900, meta={"pend": {"status": "down", "n": 30, "at": now - 400}}))     # an old read says nothing about now
        db.add(Config(name="C3", tunnel="", status="up", status_since=now - 9000, meta={"pend": {"status": "down", "n": 1, "at": now - 5}}))           # rides no tunnel

    assert configs.suspect_tunnels(now) == [ids[0]] and set(tunnels.SUSPECT_NOW) == {ids[0]}
    tunnels.SUSPECT_NOW.clear()

    with session() as db:
        for i in range(4, 11):
            db.add(Config(name=f"M{i}", tunnel=f"t{i % 8}", status="up", status_since=now - 9000, meta={"pend": {"status": "down", "n": 1, "at": now - 5}}))

    assert configs.suspect_tunnels(now) == [] and tunnels.SUSPECT_NOW == {}                # more than six at once: the probe's own path, not a tunnel
