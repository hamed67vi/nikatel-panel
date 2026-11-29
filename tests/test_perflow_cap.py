"""A route that holds back EACH connection is found and said (the next version).

Seen on a live tunnel on 2026-11-29: one connection gave 12 Mb/s, two 31, four 48, eight 102. The link test uses two connections, read 25 and called the tunnel «ok»; users with one big download got 12 Mb/s and
the Doctor, with nobody using the tunnel, never looked. Now a low link test is asked again with eight connections; when they give much more, the tunnel's record says each connection is held back, an event tells
the owner, and the Doctor's look at a quiet tunnel says it."""
import time

from sqlalchemy import select
from test_bandwidth import fake_world, make_tunnel

from nikatel.db import session
from nikatel.models import Event, Tunnel
from nikatel.services import bandwidth

NOW = 1_800_000_000


def _answer(down):
    return {"latency_ms": 88.0, "loss_pct": 0.0, "down_mbps": down}


def _events():
    with session() as db:
        return [e.text for e in db.scalars(select(Event).where(Event.domain == "tunnels"))]


# ------------------------------------------------------------------ the pure rules
def test_only_a_low_reading_is_asked_again_and_not_too_often():
    f = bandwidth.cap_wanted
    assert f(24.0, None, NOW) is True                                                       # (low, never checked)
    assert f(150.0, None, NOW) is False                                                     # (two connections give plenty: no cap that matters)
    assert f(None, None, NOW) is False
    assert f(24.0, {"at": NOW - 100}, NOW) is False                                         # (checked a moment ago)
    assert f(24.0, {"at": NOW - bandwidth.CAP_EVERY - 1}, NOW) is True


def test_many_connections_giving_much_more_means_each_connection_is_held_back():
    c = bandwidth.cap_of(24.0, 102.0, NOW)
    assert c["capped"] is True and c["per"] == 12.0 and c["streams"] == [2, 8] and "each connection is held at about 12 Mb/s" in c["text"] and "102" in c["text"]
    assert bandwidth.cap_of(10.0, 40.0, NOW)["capped"] is True                              # (4x and 30 Mb/s more)
    assert bandwidth.cap_of(24.0, 30.0, NOW)["capped"] is False                             # (the many give hardly more: the line itself is the limit)
    assert bandwidth.cap_of(24.0, 50.0, NOW)["capped"] is False                             # (not 2.5x)
    assert bandwidth.cap_of(24.0, 30.0, NOW)["text"] is None


# ------------------------------------------------------------------ the measurement
def test_a_low_link_test_is_asked_again_with_eight_connections_and_the_cap_is_written_down(monkeypatch):
    tid, _, _, _ = make_tunnel()
    calls = fake_world(monkeypatch, answers=[_answer(24.0), _answer(102.0)])
    bw, _ = bandwidth.measure(tid)
    probes = [c[2] for c in calls if c[1] == "probe_run"]
    assert [p["STREAMS"] for p in probes] == ["2", "8"] and bw["down"] == 24.0               # (the sample stays the two-connection one: the scale of the history does not change)
    assert bw["cap"]["capped"] is True and bw["cap"]["many"] == 102.0

    with session() as db:
        assert db.get(Tunnel, tid).record["bw"]["cap"]["capped"] is True

    assert any("each connection is held at about 12 Mb/s" in e for e in _events())


def test_the_last_check_stays_for_twelve_hours_and_a_second_test_asks_nothing_more(monkeypatch):
    tid, _, _, _ = make_tunnel()
    calls = fake_world(monkeypatch, answers=[_answer(24.0), _answer(102.0), _answer(23.0)])
    bandwidth.measure(tid)
    calls.clear()
    bw, _ = bandwidth.measure(tid)
    assert [c[2]["STREAMS"] for c in calls if c[1] == "probe_run"] == ["2"]                  # (checked a minute ago: no second probe)
    assert bw["cap"]["capped"] is True                                                       # (and the record still says so)
    assert len([e for e in _events() if "held at about" in e]) == 1                         # (the owner is told once)


def test_a_line_that_is_slow_for_every_number_of_connections_is_not_called_capped(monkeypatch):
    tid, _, _, _ = make_tunnel()
    fake_world(monkeypatch, answers=[_answer(24.0), _answer(27.0)])
    bw, _ = bandwidth.measure(tid)
    assert bw["cap"]["capped"] is False and not any("held at about" in e for e in _events())


def test_a_tunnel_that_gives_plenty_is_not_asked_again(monkeypatch):
    tid, _, _, _ = make_tunnel()
    calls = fake_world(monkeypatch, answers=[_answer(310.5)])
    bw, _ = bandwidth.measure(tid)
    assert [c[1] for c in calls].count("probe_run") == 1 and "cap" not in bw


def test_a_check_that_cannot_be_made_is_no_error(monkeypatch):
    tid, _, _, _ = make_tunnel()
    fake_world(monkeypatch, answers=[_answer(24.0), {"error": "connection refused"}])
    bw, _ = bandwidth.measure(tid)
    assert bw["down"] == 24.0 and "cap" not in bw


def test_the_look_at_a_quiet_tunnel_says_the_route_holds_each_connection_back():
    cap = bandwidth.cap_of(24.0, 102.0, int(time.time()))
    assert cap["capped"] and cap["text"].startswith("each connection is held at")
