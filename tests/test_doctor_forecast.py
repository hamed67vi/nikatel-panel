"""The Doctor relieves an Iran server BEFORE it is full (1.69.366; the owner, 2026-12-22: "the Doctor itself should have moved it when it saw the server get heavy - it must foresee it and move").
The old rule alone (every sample of 15 minutes at 90 % CPU) never fired on a two-core server that swung between 70 and 100 % all evening. Tested: the two new decisions and the shape of a day (pure), the
servers the job sees with real samples, and that a forecast move is made once in six hours."""
import time

from nikatel.db import session
from nikatel.models import Server, ServerSample, Tunnel
from nikatel.services import doctor
from nikatel.services import settings as st


def test_a_server_is_crowded_by_its_average_and_only_with_real_traffic():
    swing = [(100, 300), (70, 280), (95, 310), (72, 290), (88, 300)] * 3
    assert doctor.is_saturated([(c, 10) for c, _ in swing][:7]) == ""                                   # (the old rule: one calm sample and nothing happens)
    assert doctor.is_crowded(swing).startswith("CPU 85 % on average for 30 minutes while it carries 296 Mb/s")
    assert doctor.is_crowded(swing[:9]) == ""                                                           # too few samples
    assert doctor.is_crowded([(70, 300)] * 15) == ""                                                    # busy, not crowded
    assert doctor.is_crowded([(100, 20)] * 15) == ""                                                    # full with no traffic: a test, a build, the host's other guests


def test_the_growth_ahead_is_read_from_the_shape_of_the_servers_own_day():
    shape = {h: 100.0 for h in range(24)} | {17: 300.0, 18: 360.0, 19: 240.0}
    assert doctor.growth_ahead(shape, 10) == 1.6                                                        # 3.6 times, never taken as more than 1.6
    assert doctor.growth_ahead(shape | {10: 300.0}, 10) == 1.2
    assert doctor.growth_ahead(shape, 18) == 1.0                                                        # the peak is now: nothing bigger ahead
    assert doctor.growth_ahead(shape, 20) == 1.0                                                        # ... or behind (the next one is more than 8 hours away)
    assert doctor.growth_ahead({h: 100.0 for h in range(6)} | {7: 900.0}, 3) == 1.0                     # half a day of samples is not a shape
    assert doctor.growth_ahead(shape | {10: 4.0}, 10) == 1.0                                            # an hour that carries next to nothing says nothing
    assert doctor.growth_ahead(shape, 23 + 24) == doctor.growth_ahead(shape, 23)
    assert doctor.day_shape([(3600 * 5 + 10, 100.0), (3600 * 5 + 900 + 86400, 300.0), (3600 * 6, 50.0)]) == {5: 200.0, 6: 50.0}
    assert doctor.day_shape([]) == {}


def test_a_server_will_fill_when_its_cpu_now_times_the_growth_reaches_the_limit():
    now = [(70, 330)] * 15
    assert doctor.will_fill(now, 1.25).startswith("CPU 70 % now with 330 Mb/s, and its traffic grows about 1.2 times by its busiest hour ahead: about 88 % then")
    assert doctor.will_fill(now, 1.2) == ""                                                             # 84 %: not full
    assert doctor.will_fill(now, 1.0) == ""                                                             # no growth ahead
    assert doctor.will_fill([(50, 330)] * 15, 1.6) == ""                                                # (the measured case, 2026-12-22: 52 % in the afternoon - a server that is not half full is left alone)
    assert doctor.will_fill([(70, 30)] * 15, 1.6) == ""                                                 # busy without traffic
    assert doctor.will_fill(now[:5], 1.6) == ""
    assert "about 100 % then" in doctor.will_fill([(80, 330)] * 15, 1.6)


def _server(db, name, host):
    s = Server(name=name, host=host, role="iran", online=True, enabled=True)
    db.add(s)
    db.flush()
    return s.id


def _samples(db, sid, now, minutes, cpu, mbps, step=120):
    for i in range(0, minutes * 60, step):
        db.add(ServerSample(server_id=sid, ts=now - i, cpu=cpu, ram=30, disk=10, load1=1, rx_mbps=mbps / 2, tx_mbps=mbps / 2, conn=100))


def test_the_job_sees_a_full_a_crowded_and_a_filling_server_and_no_other():
    now = int(time.time()) // 3600 * 3600 + 1800
    hour = now % 86400 // 3600

    with session() as db:
        full, crowded, filling, calm, idle = (_server(db, n, f"203.0.113.{i}") for i, n in enumerate(("full", "crowded", "filling", "calm", "idle"), 10))
        _samples(db, full, now, 30, 95, 300)
        _samples(db, crowded, now, 30, 84, 300)
        _samples(db, filling, now, 30, 70, 300)
        _samples(db, calm, now, 30, 70, 300)
        _samples(db, idle, now, 30, 86, 10)                                    # busy on average with next to no traffic: a test or the host's other guests, not something a tunnel move cures

        for sid, peak in ((filling, 400.0), (calm, 300.0)):                    # yesterday: the same traffic at this hour, and three hours later 400 Mb/s on one server, the same 300 on the other
            for h in range(1, 25):
                at = now - h * 3600
                db.add(ServerSample(server_id=sid, ts=at, cpu=50, ram=30, disk=10, load1=1, rx_mbps=(peak if (at % 86400 // 3600) == (hour + 3) % 24 else 300.0) / 2, tx_mbps=(peak if (at % 86400 // 3600) == (hour + 3) % 24 else 300.0) / 2, conn=1))

    got = {x["name"]: x for x in doctor.saturated_servers(now)}
    assert set(got) == {"full", "crowded", "filling"}
    assert got["full"]["kind"] == "full" and got["full"]["why"].startswith("CPU at or above 90 %")
    assert got["crowded"]["kind"] == "crowded" and "on average" in got["crowded"]["why"]
    assert got["filling"]["kind"] == "forecast" and "about 1.3 times" in got["filling"]["why"] and "about 93 % then" in got["filling"]["why"]


def test_a_forecast_moves_the_busiest_tunnel_once_in_six_hours_and_says_before_it_is_full(monkeypatch):
    from nikatel.config import get_settings
    from nikatel.services import detect

    monkeypatch.setattr(get_settings(), "read_only", False)
    why = "CPU 70 % now with 330 Mb/s, and its traffic grows about 1.3 times by its busiest hour ahead: about 91 % then"
    monkeypatch.setattr(doctor, "saturated_servers", lambda now=None: [{"id": 1, "name": "ir1", "why": why, "kind": "forecast"}])
    monkeypatch.setattr(doctor, "_tunnels_on", lambda sid: [{"id": 11, "name": "t-busy", "state": "up", "rx": 50, "tx": 5, "foreign_id": 9, "ports": "80"}, {"id": 12, "name": "t-idle", "state": "up", "rx": 1, "tx": 1, "foreign_id": 9, "ports": "81"}])
    monkeypatch.setattr(detect, "auto_iran", lambda foreign_id, ports="": [{"id": 1, "name": "ir1", "score": 50, "resources": 5, "quality": 90}, {"id": 2, "name": "ir2", "score": 80, "resources": 80, "quality": 85, "reason": "40 ms"}])

    with session() as db:
        ir, fx = Server(name="ir1", host="203.0.113.5", role="iran", online=True), Server(name="fx", host="203.0.113.50", role="foreign", online=True)
        db.add_all([ir, fx])
        db.flush()
        db.add(Tunnel(name="t-busy", type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=fx.id, state="up", forwarded_ports=[80]))

    st.put("repair", {"mode": "move"})
    st.put("doctor", {"res_at": {}, "suggestions": []})
    moved, said = [], []
    monkeypatch.setattr(doctor, "move_now", lambda tid, iran_id, reason="manual", why="": moved.append((tid, iran_id, reason, why)) or 1)
    monkeypatch.setattr(doctor, "emit", lambda db, level, domain, text, ref=None, **k: said.append(text))
    doctor.resources()
    assert [m[:3] for m in moved] == [(11, 2, "resources")] and "busiest hour ahead" in moved[0][3]
    assert said == ["Doctor: ir1 is filling up (" + why + "); t-busy moves to ir2 before it is full."]
    s = st.get("doctor")
    s["res_at"] = {"1": int(time.time()) - 2 * 3600}                      # two hours later the forecast still stands: not again (a full server would give another tunnel after one hour)
    st.put("doctor", s)
    doctor.resources()
    assert len(moved) == 1
    s["res_at"] = {"1": int(time.time()) - 7 * 3600}
    st.put("doctor", s)
    doctor.resources()
    assert len(moved) == 2
