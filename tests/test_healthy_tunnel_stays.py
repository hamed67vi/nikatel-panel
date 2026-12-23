"""1.69.396 - the Doctor leaves a tunnel whose users are fine alone. The owner, 2026-12-24: "why should the Doctor change a healthy tunnel?" - a week of records had 22 of 34 changes of type and 15 of 36 repairs of
a "flapping" link on tunnels whose configs had not failed one test in the half hour before. Nothing here touches a server: the swap, the repair's ladder and the stories are fakes."""
import time

import pytest

from nikatel.db import session
from nikatel.models import Config, ConfigSample, Server, Tunnel
from nikatel.services import autopilot, doctor, duel, license, swap, userq
from nikatel.services import tunnels as tun


class World:
    """t1 (abc01 ⇄ fo1) is up and carries the config C1, which passed every test of the last hour; xyz01 is another Iran server."""

    def __init__(self, monkeypatch, failed=0):
        tun.HANDED.clear()
        self.now = now = int(time.time())
        self.said = []

        with session() as db:
            a1 = Server(name="abc01", host="203.0.113.5", role="iran", online=True, enabled=True)
            x1 = Server(name="xyz01", host="203.0.113.9", role="iran", online=True, enabled=True)
            fo = Server(name="fo1", host="198.51.100.1", role="foreign", online=True, enabled=True)
            db.add_all([a1, x1, fo])
            db.flush()
            t = Tunnel(name="t1", type="backhaul", transport="tcpmux", iran_server_id=a1.id, foreign_server_id=fo.id, state="up", state_since=now - 5000, forwarded_ports=[8075], record={"port_mapping": "8075"})
            c = Config(name="C1", tunnel="t1", status="up", status_since=now - 9000)
            db.add_all([t, c])
            db.flush()
            self.tid, self.cid, self.other = t.id, c.id, x1.id

            for i in range(60):
                db.add(ConfigSample(config_id=c.id, ts=now - 30 * i - 5, up=i >= failed, ping_ms=500.0))

        monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: self.said.append(line))

    def set(self, **kw):
        with session() as db:
            t = db.get(Tunnel, self.tid)

            for k, v in kw.items():
                setattr(t, k, v)


def test_what_fine_users_means(monkeypatch):
    w = World(monkeypatch)
    assert userq.users_fine(w.tid) == "its users are fine (its config passed 60 of 60 tests in the last 30 minutes, and nobody carries its users for it)"
    assert "in the last 3 hours" in userq.users_fine(w.tid, minutes=180)
    w.set(state="degraded")
    assert userq.users_fine(w.tid)                                                         # its link loses packets and its users do not feel it
    w.set(state="down")
    assert userq.users_fine(w.tid) == ""                                                   # a tunnel that is down is repaired, whatever a test says
    w.set(state="up", record={"port_mapping": "8075", "ux": {"grade": "poor"}})
    assert userq.users_fine(w.tid) == ""                                                   # slow for its users: the Doctor may act
    w.set(record={"port_mapping": "8075", "ux": {"grade": "good"}})
    tun.HANDED.add("t1")
    assert userq.users_fine(w.tid) == ""                                                   # its users stand on a standby: the tunnel carries nobody and is repaired freely
    tun.HANDED.clear()

    with session() as db:
        db.get(Config, w.cid).status = "down"

    assert userq.users_fine(w.tid) == "" and userq.users_fine(999_999) == ""


def test_one_failed_test_is_noise_and_three_are_not(monkeypatch):
    assert userq.users_fine(World(monkeypatch, failed=1).tid)


def test_three_failed_tests_or_too_few_tests_say_the_users_are_not_fine(monkeypatch):
    w = World(monkeypatch, failed=3)
    assert userq.users_fine(w.tid) == "" and userq.users_fine(w.tid, minutes=2) == ""      # ... and four tests in two minutes say nothing


def test_a_better_type_is_taken_for_a_healthy_tunnel_in_the_quiet_hours_only(monkeypatch):
    """1.69.397 - the owner: "when there is a better type it must take its place, but without a cut". By day the change waits; at night it is the swap beside the tunnel."""
    w = World(monkeypatch)
    calls, night = [], [False]
    monkeypatch.setattr(license, "tunnel_kind_allowed", lambda kind: True)
    monkeypatch.setattr(duel, "in_quiet_hours", lambda ts, off=210: night[0])
    monkeypatch.setattr(swap, "beside", lambda aid, snap, kind, why, before, revert=False, lossy=None, close=True: calls.append((kind, revert)) or swap.HOLD)
    doctor._run_retype(7, w.tid, "wssmux", "", "wssmux gave 1.6 times as much in the Doctor's tests", True)
    assert calls == [] and "its users are fine" in w.said[-1] and "waits for the quiet hours (01:00-07:00 Tehran)" in w.said[-1]          # by day: the users are fine, the better type waits
    night[0] = True
    doctor._run_retype(7, w.tid, "wssmux", "", "wssmux gave 1.6 times as much in the Doctor's tests", True)
    assert calls == [("wssmux", False)]                                                             # at night it is taken, beside the tunnel
    night[0] = False
    doctor._run_retype(7, w.tid, "wssmux", "", "the users left the new type", True, True)          # the way back to the old type is not held at any hour
    assert calls == [("wssmux", False), ("wssmux", True)]
    w.set(record={"port_mapping": "8075", "ux": {"grade": "poor"}})
    doctor._run_retype(7, w.tid, "wssmux", "", "its users get a poor connection", True)            # users that are NOT fine: at once, whatever the hour
    assert calls == [("wssmux", False), ("wssmux", True), ("wssmux", False)]


def test_the_automatic_repair_does_not_touch_a_tunnel_whose_users_are_fine(monkeypatch):
    w = World(monkeypatch)
    asked = []
    monkeypatch.setattr(autopilot, "servers_off_of", lambda *a: [])
    monkeypatch.setattr(autopilot, "diagnose", lambda tid: {"summary": "the link flaps: 3 of the last 10 checks failed", "cause": "lossy_route", "kind": "tcpmux"})
    monkeypatch.setattr(autopilot, "ladder_for", lambda *a: asked.append(a) or [])
    assert autopilot.smart_fix(7, w.tid, "switch", source="auto") is True
    assert asked == [] and "does not restart, rebuild or change a tunnel whose users are fine" in w.said[-1]
    assert autopilot.smart_fix(7, w.tid, "switch", source="doctor") is True and asked == []
    autopilot.smart_fix(7, w.tid, "switch", source="manual")                                       # the owner asked for it: it is his
    assert len(asked) == 1
    w.set(state="down")
    autopilot.smart_fix(7, w.tid, "switch", source="auto")                                         # a tunnel that is down is repaired
    assert len(asked) == 2


def test_a_tunnel_whose_users_are_fine_is_not_moved_for_quality(monkeypatch):
    w = World(monkeypatch)

    with pytest.raises(ValueError, match="a tunnel whose users are fine is not moved"):
        doctor.move_now(w.tid, w.other, "quality", "t1 was cut 8 times in 7 days")
