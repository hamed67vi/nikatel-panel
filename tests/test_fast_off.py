"""An Iran server that is off is replaced after FIVE minutes (1.69.342; the owner, 2026-12-06: "when an Iran server goes off the Doctor must wait five minutes at least, then start the move" - one that was off for two
minutes had its tunnels moved). It was about a minute since 1.69.215. The Doctor still wakes the moment the pulse says a server is off: the clock starts then."""
import time

from nikatel.services import failover, pulse
from nikatel.services import settings as st


def _world(monkeypatch, extra_off=0):
    from nikatel.config import get_settings
    from nikatel.db import session
    from nikatel.models import Server, Tunnel

    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(failover, "_notice", lambda text: None)
    monkeypatch.setattr(failover, "_describe", lambda p: "moved")
    st.put("repair", {"mode": "move", "server_minutes": 5})

    with session() as db:
        s, f = Server(name="ir9", host="203.0.113.77", role="iran", online=False), Server(name="fx", host="203.0.113.78", role="foreign", online=True)
        db.add_all([s, f])

        for i in range(extra_off):
            db.add(Server(name=f"gone{i}", host=f"203.0.113.{100 + i}", role="foreign", online=False))

        db.flush()
        db.add(Tunnel(name="t9", type="backhaul", transport="tcpmux", iran_server_id=s.id, foreign_server_id=f.id, state="down", forwarded_ports=[80]))
        sid = s.id

    ran = []
    monkeypatch.setattr(failover, "plan_dead", lambda server_id: {"server_id": server_id, "server": "ir9", "tunnels": [{"id": 1, "name": "t9"}], "dns": [], "target": {"id": 2, "name": "ir2"}, "problems": [], "pulled": []})
    monkeypatch.setattr(failover, "run_plan", lambda p: ran.append(p) or 1)
    return sid, ran


def test_the_panel_is_blind_when_most_servers_are_off_at_once():
    assert failover.panel_blind(10, 6) is True
    assert failover.panel_blind(10, 3) is False                # three of ten: those are servers, not the panel
    assert failover.panel_blind(5, 3) is False                 # under BLIND_MIN
    assert failover.panel_blind(0, 0) is False


def test_an_off_server_waits_five_minutes_at_least():
    assert failover.off_wait(300, False) == failover.OFF_WAIT == 300
    assert failover.off_wait(120, False) == 300 and failover.off_wait(30, True) == 300      # a smaller number of the Doctor's page (the owner's stood at 2) no longer shortens it
    assert failover.off_wait(600, False) == 600 and failover.off_wait(900, True) == 900     # a longer one counts


def test_an_off_iran_server_is_moved_after_five_minutes_not_one(monkeypatch):
    sid, ran = _world(monkeypatch)
    st.put("repair", {"mode": "move", "server_minutes": 2})    # (what the owner's page said on the day: two minutes)
    st.put("failover", {"seen": {str(sid): int(time.time()) - 79}})
    failover.check()
    assert ran == []                                           # 79 seconds - the moment the tunnels of a server that came back 48 seconds later were moved on 2026-12-06: nothing moves
    st.put("failover", {"seen": {str(sid): int(time.time()) - 290}})
    failover.check()
    assert ran == []                                           # nearly five minutes: still nothing
    st.put("failover", {"seen": {str(sid): int(time.time()) - 310}})
    failover.check()
    assert len(ran) == 1 and ran[0]["server_id"] == sid        # five minutes and ten seconds: moved


def test_a_server_that_answers_again_inside_the_five_minutes_keeps_its_tunnels(monkeypatch):
    from nikatel.db import session
    from nikatel.models import Server

    sid, ran = _world(monkeypatch)
    st.put("failover", {"seen": {str(sid): int(time.time()) - 200}})

    with session() as db:
        db.get(Server, sid).online = True                      # back after three minutes

    failover.check()
    assert ran == [] and st.get("failover")["seen"] == {}      # nothing moved, and the clock starts over at the next outage


def test_the_waiting_time_is_the_same_when_most_servers_are_off_at_once(monkeypatch):
    sid, ran = _world(monkeypatch, extra_off=4)                # five of six servers off: the panel's own network
    st.put("failover", {"seen": {str(sid): int(time.time()) - 200}})
    failover.check()
    assert ran == []
    st.put("failover", {"seen": {str(sid): int(time.time()) - 400}})
    failover.check()
    assert len(ran) == 1


def _pulse_server(role):
    from nikatel.db import session
    from nikatel.models import Server

    with session() as db:
        db.add(Server(name=f"p-{role}", host="203.0.113.55", role=role, online=True))


def test_the_pulse_wakes_the_doctor_when_an_iran_server_goes_off(client, monkeypatch):
    woke = []
    monkeypatch.setattr(pulse.jobs, "trigger", lambda name: woke.append(name))
    pulse._miss.clear()
    pulse._missed_at.clear()
    _pulse_server("iran")
    monkeypatch.setattr(pulse, "tcp_open", lambda h, p, timeout=3.0: False)
    pulse.run()
    assert "doctor" not in woke                                # one miss says nothing
    pulse.run()
    assert woke.count("doctor") == 1                           # two misses: it is off, the waiting time starts now


def test_a_foreign_server_going_off_does_not_wake_the_doctor(client, monkeypatch):
    woke = []
    monkeypatch.setattr(pulse.jobs, "trigger", lambda name: woke.append(name))
    pulse._miss.clear()
    pulse._missed_at.clear()
    _pulse_server("foreign")
    monkeypatch.setattr(pulse, "tcp_open", lambda h, p, timeout=3.0: False)
    pulse.run()
    pulse.run()
    assert "doctor" not in woke
