"""The end of a move waits for the NEW tunnel (1.69.390). Seen 2026-12-23: the users had left the old tunnel of a move and it was removed - 31 seconds after the new one had shown 40 % loss; the new one went down
19 seconds later and the config of that country was cut. Now `failover._finish_old` looks at the new tunnel first: degraded - it gets ten minutes to be up; down - the old one stays in the list.
Nothing here touches a server: the removal, the rename and the clock of the wait are fakes."""
import time

from sqlalchemy import select
from test_failover import _servers_and_tunnels

from nikatel.db import session
from nikatel.models import Tunnel
from nikatel.services import autopilot, builder, failover


class End:
    """t2 (on ir1) was moved: its new tunnel t2-mv runs on ir2 in the state given; the users have left the old one. `at(seconds, fn)` runs `fn` once that many seconds of the wait have passed."""

    def __init__(self, monkeypatch, state):
        self.ids = _servers_and_tunnels()

        with session() as db:
            db.add(Tunnel(name="t2-mv", type="backhaul", transport="tcpmux", iran_server_id=self.ids["ir2"], foreign_server_id=self.ids["fi1"], state=state, forwarded_ports=[8075]))

        self.t, self.said, self.removed, self.slept, self.hooks, self.errors = 1000.0, [], [], [], [], []
        monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: self.said.append(line))
        monkeypatch.setattr(autopilot, "_wait_quiet", lambda aid, tunnel_id, limit=1800, loss_counts=True, conns=None: True)
        monkeypatch.setattr(builder, "delete_tunnel", lambda tid, keep_record=False, trash=False, skip_offline=False: self.removed.append(tid) or ["removed"])
        monkeypatch.setattr(builder, "rename_tunnel", lambda tid, name, custom=False: None)
        monkeypatch.setattr(builder, "follow_move", lambda name, hand: name)
        monkeypatch.setattr(failover, "_clock", lambda: self.t)
        monkeypatch.setattr(failover, "_sleep", self.sleep)

    def sleep(self, secs):
        self.slept.append(secs)
        self.t += secs

        for item in [h for h in self.hooks if h[0] <= self.t - 1000.0]:
            self.hooks.remove(item)
            item[1]()

    def at(self, seconds, fn):
        self.hooks.append((seconds, fn))

    def new_is(self, state):
        with session() as db:
            db.scalar(select(Tunnel).where(Tunnel.name == "t2-mv")).state = state

    def end(self):
        return failover._finish_old(7, "ir1", "ir2", self.ids["t2"], "t2-mv", "t2", False, time.time(), self.errors)


def test_a_new_tunnel_that_is_up_does_not_hold_the_end_of_the_move(monkeypatch):
    w = End(monkeypatch, "up")
    assert w.end() == "t2" and w.removed == [w.ids["t2"]] and w.slept == [] and w.errors == []


def test_the_old_tunnel_waits_for_a_new_one_that_loses_packets(monkeypatch):
    w = End(monkeypatch, "degraded")
    w.at(45, lambda: w.new_is("up"))
    assert w.end() == "t2" and w.removed == [w.ids["t2"]] and w.errors == []
    assert 45 <= sum(w.slept) < failover.NEW_WAIT and any("is degraded now: the old one is not removed until the new one is up" in x for x in w.said)


def test_a_new_tunnel_that_is_down_keeps_the_old_one(monkeypatch):
    w = End(monkeypatch, "degraded")
    w.at(30, lambda: w.new_is("down"))
    assert w.end() is None and w.removed == []                                                             # its users would have nowhere to go
    assert sum(w.slept) >= failover.NEW_WAIT and w.errors == ["t2: the new tunnel is down, the old one is kept"] and any("is NOT removed" in x for x in w.said)


def test_a_new_tunnel_that_stays_degraded_gets_ten_minutes_and_no_more(monkeypatch):
    w = End(monkeypatch, "degraded")
    assert w.end() == "t2" and w.removed == [w.ids["t2"]] and w.errors == []                               # (it carries: the old tunnel does not stay for ever)
    assert failover.NEW_WAIT <= sum(w.slept) < failover.NEW_WAIT + 2 * failover.NEW_POLL and any("is still degraded after 10 minutes" in x for x in w.said)
