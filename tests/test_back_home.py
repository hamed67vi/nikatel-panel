"""1.69.350 - the way home after an outage, and the three faults the evening of 2026-12-07 showed.

The owner, after seven Iran servers lost their line abroad for twelve minutes and their tunnels sat on three crowded servers: "after the Iran servers have been stable for 10 minutes the Doctor must go back to the
servers they were on, by itself, without a cut for the users". The tunnels go back after ten healthy minutes (an hour before), one for each server that came back in a look, built as the type they run as; a server
that keeps going off waits twice as long each time. And: two plans never build under one name, a move that waited does not replace a tunnel that works again, a list of records is not overwritten by a set of ports."""
import time
from pathlib import Path

from nikatel.db import session
from nikatel.models import Server, Tunnel
from nikatel.services import doctor, failover
from nikatel.services import settings as st

WEB = Path(failover.__file__).resolve().parents[1] / "web"
H = 3600


# ------------------------------------------------------------------ pure: how long a server must have been healthy
def test_ten_minutes_after_the_first_outage_and_twice_as_long_after_every_further_one():
    assert doctor.BACK_AFTER == 600 and doctor.BACK_MAX == 3 * H
    assert [doctor.back_wait(n) // 60 for n in (0, 1, 2, 3, 4, 5, 6, 40)] == [10, 10, 20, 40, 80, 160, 180, 180]


def test_the_parts_of_one_outage_count_once_and_an_old_one_does_not_count():
    now = 1_000_000
    one = [{"reason": "down", "from_id": 7, "at": now - 900}, {"reason": "down", "from_id": 7, "at": now - 700}, {"reason": "down", "from_id": 7, "at": now - 500}]          # (three parts of one outage, minutes apart)
    assert doctor.outages(one, 7, now) == 1 and doctor.outages(one, 8, now) == 0
    more = one + [{"reason": "down", "from_id": 7, "at": now - 5 * H}, {"reason": "down", "from_id": 7, "at": now - 30 * H}, {"reason": "return", "from_id": 7, "at": now - 2 * H}, {"reason": "resources", "from_id": 7, "at": now - 3 * H}]
    assert doctor.outages(more, 7, now) == 2                                                                # (the one of five hours ago; not the one of yesterday, not a return, not a move for resources)
    e = {"reason": "down", "returned": False, "ok": True}
    assert "must stay healthy for 10 minutes" in doctor.ready_to_return(e, now - 300, now, "ok")
    assert doctor.ready_to_return(e, now - 660, now, "ok") == ""
    assert "must stay healthy for 20 minutes" in doctor.ready_to_return(e, now - 660, now, "ok", back_after=doctor.back_wait(2))


# ------------------------------------------------------------------ the job
def _world(monkeypatch, back_min=11):
    """Three Iran servers that came back `back_min` minutes ago, each with tunnels that a failover put on ir-d: two of ir-a, one of ir-b, one of ir-c."""
    from nikatel.config import get_settings
    from nikatel.services import netwatch

    monkeypatch.setattr(get_settings(), "read_only", False)
    st.put("repair", {"mode": "move"})
    now = int(time.time())

    with session() as db:
        irs = [Server(name=n, host=f"203.0.113.{i}", role="iran", online=True) for i, n in enumerate(("ir-a", "ir-b", "ir-c", "ir-d"), 5)]
        fos = [Server(name=f"fo{i}", host=f"198.51.100.{i}", role="foreign", online=True) for i in range(1, 5)]
        db.add_all(irs + fos)
        db.flush()
        ts = [Tunnel(name=f"t{i}", type="backhaul", transport="tcpmux", iran_server_id=irs[3].id, foreign_server_id=fos[i - 1].id, state="up", forwarded_ports=[8000 + i]) for i in range(1, 5)]
        db.add_all(ts)
        db.flush()
        ids = {s.name: s.id for s in irs} | {t.name: t.id for t in ts}

    def entry(mid, origin, names, ago=20 * 60):
        return {"id": mid, "at": now - ago, "reason": "down", "why": "off", "tunnels": names, "from_id": ids[origin], "from": origin, "from_ip": "203.0.113.5", "to_id": ids["ir-d"], "to": "ir-d", "to_ip": "203.0.113.8",
                "dns": 1, "ok": True, "returned": False, "returned_at": None, "leftover": []}

    moves = [entry("a", "ir-a", ["t1", "t2"]), entry("b", "ir-b", ["t3"]), entry("c", "ir-c", ["t4"])]
    st.put("doctor", {"moves": moves, "back": {str(ids[n]): now - back_min * 60 for n in ("ir-a", "ir-b", "ir-c")}})
    monkeypatch.setattr(netwatch, "report", lambda: {"items": [], "iran": [{"name": n, "level": "ok"} for n in ("ir-a", "ir-b", "ir-c")]})
    started = []
    monkeypatch.setattr(doctor, "move_now", lambda tid, iran_id, reason="manual", why="", **k: started.append((tid, iran_id, reason, k.get("rails"))) or 1)
    monkeypatch.setattr(doctor, "return_clash", lambda tid, origin_id: "")
    return ids, started, now, entry


def test_one_return_for_each_server_that_came_back_starts_in_one_look(monkeypatch):
    ids, started, _now, _entry = _world(monkeypatch)
    doctor.returns()
    assert started == [(ids["t1"], ids["ir-a"], "return", False), (ids["t3"], ids["ir-b"], "return", False), (ids["t4"], ids["ir-c"], "return", False)]          # (it was ONE for the whole panel; the second tunnel of ir-a goes with the next look)


def test_not_before_ten_healthy_minutes_and_not_more_than_the_batch(monkeypatch):
    ids, started, _now, _entry = _world(monkeypatch, back_min=8)
    doctor.returns()
    assert started == []                                                                                     # (eight minutes)
    monkeypatch.setattr(doctor, "RETURN_BATCH", 2)
    s = doctor._state()
    s["back"] = {k: v - 3 * 60 for k, v in s["back"].items()}
    doctor._save(s)
    doctor.returns()
    assert [x[1] for x in started] == [ids["ir-a"], ids["ir-b"]]                                             # (eleven minutes: they go - two in a look, as the batch says)


def test_a_server_that_went_off_twice_today_waits_twenty_minutes(monkeypatch):
    ids, started, _now, entry = _world(monkeypatch, back_min=15)
    s = doctor._state()
    s["moves"] = [{**entry("old", "ir-a", ["gone"], ago=6 * H), "returned": True}] + s["moves"]              # (ir-a lost its tunnels six hours ago too)
    doctor._save(s)
    doctor.returns()
    assert sorted(x[1] for x in started) == sorted([ids["ir-b"], ids["ir-c"]])                               # (fifteen minutes are enough for the two that went off once; ir-a needs twenty)
    started.clear()
    s = doctor._state()
    s["back"][str(ids["ir-a"])] -= 6 * 60
    s["moves"] = [m for m in s["moves"] if m["id"] in ("old", "a")]
    doctor._save(s)
    doctor.returns()
    assert started == [(ids["t1"], ids["ir-a"], "return", False)]                                            # (twenty-one minutes)


def test_the_three_moves_a_day_do_not_hold_the_way_home(monkeypatch):
    ids, started, now, entry = _world(monkeypatch)
    s = doctor._state()
    s["moves"] = [{**entry(f"x{i}", "ir-b", ["t3"], ago=(i + 2) * H), "reason": "route", "from_id": 999} for i in range(3)] + [m for m in s["moves"] if m["id"] == "b"]          # (t3 moved three times today already, and once more with the failover)
    doctor._save(s)
    assert "limit" in doctor.may_move("t3", s["moves"], now, cooldown=0)                                     # (what held it before)
    doctor.returns()
    assert started == [(ids["t3"], ids["ir-b"], "return", False)]


# ------------------------------------------------------------------ one book of names for every plan
def test_two_plans_never_build_under_one_name(monkeypatch):
    monkeypatch.setattr(failover, "_taken_names", lambda: set())
    failover._NAMES.clear()
    a = failover.reserve_name("de3-ir-alpha1", now=1000)                                                     # (both names shorten to the same eleven letters, as de3-…01 and de3-…04 did)
    b = failover.reserve_name("de3-ir-alpha4", now=1000)
    assert {a, b} == {"de3-ir-alph-mv", "de3-ir-alph-mw"}

    try:
        failover.reserve_name("de3-ir-alpha9", now=1000)
        raise AssertionError("a third tunnel got a name that is taken")
    except ValueError as e:
        assert "both in use" in str(e)

    failover.free_name(a)
    assert failover.reserve_name("de3-ir-alpha9", now=1000) == a                                             # (given back: free)
    assert failover.reserve_name("de3-ir-alpha7", now=1000 + failover.NAME_HOLD + 1) in (a, b)               # (a promise nobody gave back is forgotten after half an hour)
    failover._NAMES.clear()
    src = (Path(failover.__file__)).read_text(encoding="utf-8")
    assert src.count("reserve_name(snap[\"name\"]") == 2 and "_taken_names() | reserved" not in src          # (both builds - the temporary one and the one of a move - ask the one book)


def test_a_line_that_is_not_a_record_does_not_stop_the_story(monkeypatch):
    said = []
    monkeypatch.setattr(failover.autopilot, "_say", lambda aid, text, **k: said.append(text))
    failover._say_left(1, {"ip": "203.0.113.5", "left_alone": [8072, {"fqdn": "a.example.org", "tunnels": [3]}, {"fqdn": "b.example.org", "tunnels": []}]})
    assert len(said) == 2 and "a.example.org" in said[0] and "it also serves a tunnel that stays" in said[0] and "nothing tells which tunnel it serves" in said[1]
    src = (Path(failover.__file__)).read_text(encoding="utf-8")
    assert "ports - freed" in src and "ports - left)" not in src                                             # (the set of ports has a name of its own: `left` is the list of records)


# ------------------------------------------------------------------ a tunnel that works again is not replaced
def test_a_tunnel_that_is_up_again_on_a_server_that_is_back_is_alive_again():
    now = int(time.time())

    with session() as db:
        on, off, fo = Server(name="ir-a", host="203.0.113.5", role="iran", online=True), Server(name="ir-b", host="203.0.113.6", role="iran", online=False), Server(name="fo", host="198.51.100.3", role="foreign", online=True)
        db.add_all([on, off, fo])
        db.flush()
        rows = [Tunnel(name="up-long", type="backpack", transport="wss", iran_server_id=on.id, foreign_server_id=fo.id, state="up", state_since=now - 300, forwarded_ports=[1]),
                Tunnel(name="up-new", type="backpack", transport="wss", iran_server_id=on.id, foreign_server_id=fo.id, state="up", state_since=now - 10, forwarded_ports=[2]),
                Tunnel(name="cut", type="backpack", transport="wss", iran_server_id=on.id, foreign_server_id=fo.id, state="degraded", state_since=now - 300, forwarded_ports=[3]),
                Tunnel(name="stale", type="backpack", transport="wss", iran_server_id=off.id, foreign_server_id=fo.id, state="up", state_since=now - 300, forwarded_ports=[4])]
        db.add_all(rows)
        db.flush()
        ids = {t.name: t.id for t in rows}

    assert failover.alive_again(ids["up-long"]) is True
    assert failover.alive_again(ids["up-new"]) is False                                                      # (up for ten seconds: not yet)
    assert failover.alive_again(ids["cut"]) is False
    assert failover.alive_again(ids["stale"]) is False                                                       # (the row still says up, its server is off)
    assert failover.alive_again(987654) is False
    src = (Path(failover.__file__)).read_text(encoding="utf-8")
    guard, replace = src.index("if alive_again(t[\"id\"]):"), src.index("ok = autopilot._replace(aid, t[\"id\"], p[\"target\"][\"id\"]")
    assert src.index("kind = fast or _best_kind(aid, snap, p[\"target\"], pairs, first_ok=True)      #") < guard < replace          # (asked after the wait for the tests, before the old tunnel is taken away)


# ------------------------------------------------------------------ a return builds the type the tunnel runs as
def test_a_return_does_not_test_the_types_first_and_the_page_says_ten_minutes():
    src = (Path(failover.__file__)).read_text(encoding="utf-8")
    assert 'home = p.get("reason") == "return" and not prefer and PICK_BEST' in src and "it goes back to its own server, the types are not tested again first" in src
    assert "if not ok and home:" in src                                                                      # (the tests run when that type does not build)
    rails = doctor.state()["rails"]
    assert rails["back_after_minutes"] == 10 and rails["back_max_hours"] == 3
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "after ${rails.back_after_minutes || 10} healthy minutes" in js and "rails.back_after_hours" not in js
    assert '"Its tunnels come back by themselves after {} healthy minutes"' in (WEB / "i18n.fa.ui2.js").read_text(encoding="utf-8")
