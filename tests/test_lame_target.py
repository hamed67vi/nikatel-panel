"""1.69.434 - an Iran server whose own line abroad is in trouble is no home for a tunnel that is built or moved now.

The owner, 2026-12-30: "see why the Doctor did this." A busy tunnel had been moved off a server that was filling up - onto a server the panel's own host had not been able to connect to for 31 hours and
whose network look had said "bad" all that time. It was empty and its ping to the foreign server was good, so it ranked first. From inside Iran the config went on working; from abroad the address was dead."""
import time

from sqlalchemy import select

from nikatel.db import session
from nikatel.models import Server
from nikatel.services import detect, netwatch, pulse

NOW = 1_800_000_000


def _net(level, n, age=100, anchor=0.0, foreign=0.0):
    return {"at": NOW - age, "level": level, "now": level, "anchor": anchor, "foreign": foreign, "streak": {"level": level, "n": n}}


def test_a_server_cut_from_abroad_or_with_a_line_that_stays_bad_is_no_home():
    lame = detect.lame
    assert lame("", None, NOW) == "" and lame("", _net("ok", 50), NOW) == "" and lame("ssh connection lost", _net("ok", 1), NOW) == ""
    assert "cut from abroad" in lame(pulse.IRAN_ONLY + " (seen by its tunnels: the link of its tunnel to FI answers)", _net("ok", 9), NOW)
    assert "internet is cut" in lame("", _net("down", 1, anchor=100.0, foreign=netwatch.FOREIGN_LOST), NOW)
    assert "bad for 372 looks" in lame("", _net("bad", 372, anchor=50.0, foreign=25.0), NOW)
    assert lame("", _net("bad", detect.LAME_LOOKS - 1), NOW) == ""                                # (a moment is not a state)
    assert lame("", _net("weak", 442, foreign=25.0), NOW) == ""                                   # (weak is not bad: such a server carries tunnels well)
    assert lame("", _net("bad", 372, age=detect.LAME_FRESH + 1), NOW) == ""                       # (an old look says nothing about now)


def test_the_ranking_gives_such_a_server_no_score_and_does_not_even_ask_it(client, monkeypatch):
    for n, h in (("ir1", "203.0.113.1"), ("ir2", "203.0.113.2"), ("ir3", "203.0.113.3")):
        client.post("/api/servers", json={"name": n, "host": h, "role": "iran"})

    client.post("/api/servers", json={"name": "TR3", "host": "198.51.100.3", "role": "foreign"})
    now = int(time.time())

    with session() as db:
        for s in db.scalars(select(Server)):
            s.online = True
            s.facts = {"cpu": {"ir1": 2, "ir2": 5, "ir3": 60}.get(s.name, 0), "ram": 30, "load1": 0.5, "cores": 4}

            if s.name == "ir1":                             # (empty, the best ping - and cut from abroad)
                s.last_error = pulse.IRAN_ONLY + " (seen by its tunnels: the link of its tunnel to FI answers)"
            elif s.name == "ir2":
                s.extra = {"net": {"at": now - 60, "level": "bad", "now": "bad", "anchor": 50.0, "foreign": 25.0, "streak": {"level": "bad", "n": 12}}}

        ids = {s.name: s.id for s in db.scalars(select(Server))}

    asked = []

    def run(node, name, params=None, timeout=30):
        asked.append(node.host)
        return "4 packets transmitted, 4 received, 0% packet loss\nrtt min/avg/max/mdev = 50/60/70/5 ms"

    monkeypatch.setattr(detect, "run_script", run)
    r = {x["name"]: x for x in detect.auto_iran(ids["TR3"], "8443")}
    assert r["ir3"]["score"] > 0 and "lame" not in r["ir3"] and detect.auto_iran(ids["TR3"], "8443")[0]["name"] == "ir3"
    assert r["ir1"]["score"] == 0 and "cut from abroad" in r["ir1"]["reason"] and "no home for a tunnel" in r["ir1"]["reason"] and r["ir1"]["lame"]
    assert r["ir2"]["score"] == 0 and "bad for 12 looks" in r["ir2"]["reason"]
    assert set(asked) == {"203.0.113.3"}                                                         # (nothing is asked of a server that will not be chosen)

    with session() as db:                                   # (the line is fine again: the server is a candidate like any other, and the best one)
        s = db.get(Server, ids["ir1"])
        s.last_error = ""

    assert detect.auto_iran(ids["TR3"], "8443")[0]["name"] == "ir1"
