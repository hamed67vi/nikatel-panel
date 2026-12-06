"""An Iran server that is off is acted for after ONE minute again (1.69.345; the owner, 2026-12-07: "do not wait five minutes: wait one minute, then build a temporary tunnel" - what is built then is temporary, see
tests/test_temp_tunnel.py). It was five minutes in 1.69.342 - 1.69.344 and about a minute before. The Doctor still wakes the moment the pulse says a server is off: the clock starts then."""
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
    st.put("repair", {"mode": "move"})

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


def test_an_off_server_waits_one_minute_at_least():
    assert failover.off_wait(60, False) == failover.OFF_WAIT == 60
    assert failover.off_wait(30, True) == 60 and failover.off_wait(0, False) == 60          # never less than the minute
    assert failover.off_wait(300, False) == 300 and failover.off_wait(900, True) == 900     # a longer one counts


def test_the_time_is_the_new_field_of_the_page_and_the_old_one_is_not_read():
    st.put("repair", {"mode": "move", "server_minutes": 10})   # (what an older page saved: it was ignored for a long time and stood at 2 on the owner's panel)
    assert failover.wait_conf() == 60 and failover.temp_for() == 600 == failover.TEMP_FOR
    st.put("repair", {"wait_minutes": 3, "temp_minutes": 5})
    assert failover.wait_conf() == 180 and failover.temp_for() == 300
    st.put("repair", {"temp_minutes": 0})
    assert failover.temp_for() == 0                            # 0: no temporary time - the tunnels are moved for good at once, as before
    assert failover.state()["confirm_minutes"] == 3 and failover.state()["temp_minutes"] == 0


def test_an_off_iran_server_is_acted_for_after_one_minute_and_its_new_tunnels_are_temporary(monkeypatch):
    sid, ran = _world(monkeypatch)
    st.put("failover", {"seen": {str(sid): int(time.time()) - 40}})
    failover.check()
    assert ran == []                                           # forty seconds: nothing
    since = int(time.time()) - 70
    st.put("failover", {"seen": {str(sid): since}})
    failover.check()
    assert len(ran) == 1 and ran[0]["server_id"] == sid        # a minute and ten seconds: the plan runs
    assert ran[0]["temp_until"] == since + 600                 # ... and what it builds is temporary until ten minutes after the server went off


def test_a_longer_time_on_the_page_counts(monkeypatch):
    sid, ran = _world(monkeypatch)
    st.put("repair", {"wait_minutes": 3})
    st.put("failover", {"seen": {str(sid): int(time.time()) - 70}})
    failover.check()
    assert ran == []
    st.put("failover", {"seen": {str(sid): int(time.time()) - 190}})
    failover.check()
    assert len(ran) == 1


def test_without_a_temporary_time_the_plan_moves_for_good(monkeypatch):
    sid, ran = _world(monkeypatch)
    st.put("repair", {"temp_minutes": 0})
    st.put("failover", {"seen": {str(sid): int(time.time()) - 70}})
    failover.check()
    assert len(ran) == 1 and "temp_until" not in ran[0]


def test_a_server_that_answers_again_inside_the_minute_keeps_its_tunnels(monkeypatch):
    from nikatel.db import session
    from nikatel.models import Server

    sid, ran = _world(monkeypatch)
    st.put("failover", {"seen": {str(sid): int(time.time()) - 30}})

    with session() as db:
        db.get(Server, sid).online = True                      # back after half a minute

    failover.check()
    assert ran == [] and st.get("failover")["seen"] == {}      # nothing built, and the clock starts over at the next outage


def test_the_waiting_time_is_the_same_when_most_servers_are_off_at_once(monkeypatch):
    sid, ran = _world(monkeypatch, extra_off=4)                # five of six servers off: the panel's own network
    st.put("failover", {"seen": {str(sid): int(time.time()) - 30}})
    failover.check()
    assert ran == []
    st.put("failover", {"seen": {str(sid): int(time.time()) - 70}})
    failover.check()
    assert len(ran) == 1


def test_a_server_whose_temporary_tunnels_are_watched_is_not_planned_again(monkeypatch):
    sid, ran = _world(monkeypatch)
    st.put("failover", {"seen": {str(sid): int(time.time()) - 400}, "temp": [{"id": "w-1", "server_id": sid, "server": "ir9"}]})
    failover.check()
    assert ran == []                                           # its old tunnels are still on it, on purpose
    st.put("failover", {"temp": []})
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
