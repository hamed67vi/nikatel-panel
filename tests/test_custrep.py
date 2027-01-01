"""The reports of the customers on the status page and the Doctor's look at them (services/custrep.py, 1.69.439)."""
from __future__ import annotations

import base64
import json
import time

import pytest

from nikatel.db import session
from nikatel.models import Config, ConfigSample
from nikatel.services import (
    actions,
    autopilot,
    configs,
    custrep,
    radar,
    testbudget,
    userq,
)


def _line(ask) -> str:
    return "WROTE /var/www/site/status/data.js\nASK " + base64.b64encode(json.dumps({"ask": ask}).encode()).decode() + "\n"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(custrep, "_MEM", {"answers": {}, "busy": False, "written": ""})


def test_only_counts_of_known_shapes_pass():
    good = {"id": 5, "cut": 4, "slow": 1}
    assert custrep.parse(_line({"France": {**good, "net": {"mci": 3}}})) == {"France": good}
    assert custrep.parse(_line({"Fra$(id)": good, "../x": good, "A": {"id": "5", "cut": 1, "slow": 1}})) == {}
    assert custrep.parse(_line({"France": {**good, "cut": -1}})) == {} and custrep.parse(_line({"France": {**good, "cut": True}})) == {}
    assert custrep.parse("WROTE x") == {} and custrep.parse("ASK !!!!") == {} and custrep.parse("ASK " + base64.b64encode(b"[1]").decode()) == {} and custrep.parse(_line([1])) == {}


def test_one_look_in_half_an_hour_and_the_new_question_gets_the_same_answer():
    had = {"France": {"id": 5, "at": 1000, "k": "ok"}}
    assert custrep.due({"France": {"id": 5}}, had, 1100) == ([], {})
    assert custrep.due({"France": {"id": 6}}, had, 1100) == ([], {"France": {"id": 6, "at": 1000, "k": "ok"}})
    assert custrep.due({"France": {"id": 6}, "Italy": {"id": 7}}, had, 1000 + custrep.GAP) == (["France", "Italy"], {})
    assert [custrep.code_of(x, False) for x in ("down", "slow_speed", "unstable", "jumpy", "good", "unknown")] == ["down", "slow", "weak", "weak", "ok", "unknown"] and custrep.code_of("good", True) == "repair"


def _config(name: str) -> int:
    now = int(time.time())

    with session() as db:
        c = Config(name=name, slug=name.lower(), port=11001, enabled=True, status="up", status_since=now - 9000, down_mbps=80.0, speed_at="2026-12-30T00:00:00+00:00", meta={"speed_hist": [[now - 90000 * i, 80.0, 20.0] for i in range(5, 0, -1)]})
        db.add(c)
        db.flush()

        for i in range(60):
            db.add(ConfigSample(config_id=c.id, ts=now - 60 * i, up=True, ping_ms=500.0))

        return c.id


def test_the_look_makes_one_speed_test_and_a_slow_service_wakes_the_doctor(monkeypatch):
    import datetime

    cid, tests, woken = _config("France"), [], []

    def speedtest(i):
        tests.append(i)

        with session() as db:
            c = db.get(Config, i)
            c.down_mbps, c.speed_at = 9.0, datetime.datetime.now(datetime.UTC).isoformat()
            c.meta = {**c.meta, "speed_hist": [*c.meta["speed_hist"], [int(time.time()), 9.0, 2.0]]}

    monkeypatch.setattr(configs, "speedtest", speedtest)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "move")
    monkeypatch.setattr(autopilot, "quiet_now", lambda: False)
    monkeypatch.setattr(autopilot, "repairing_names", list)
    monkeypatch.setattr(testbudget, "allow", lambda *a, **k: True)
    monkeypatch.setattr(radar, "fetch", lambda *a, **k: {"rows": [{"key": "mci", "state": "ok"}, {"key": "irancell", "state": "bad"}, {"key": "paris", "state": "bad"}]})
    monkeypatch.setattr(userq, "_placement", lambda db: ([], {}))
    monkeypatch.setattr(userq, "_investigate_later", woken.append)
    monkeypatch.setattr(custrep.get_settings(), "read_only", False)
    r = custrep.look("France")
    assert r == {"k": "slow", "down": 9, "usual": 80, "tun": 0, "ops": {"mci": "ok", "mtn": "bad"}} and tests == [cid] and woken == []          # (no tunnel known: nobody to wake)
    monkeypatch.setattr(userq, "_placement", lambda db: ([], {"France": {"tunnel": 77}}))
    r = custrep.look("France")
    assert r["k"] == "slow" and r["tun"] == 1 and woken == [77]
    monkeypatch.setattr(testbudget, "allow", lambda *a, **k: False)
    assert custrep.look("France")["down"] is None and len(tests) == 2                    # over the budget: no test, the answer from what is known
    assert custrep.look("Nowhere") == {"k": "unknown"}


def test_the_question_is_answered_once_and_the_answer_names_no_server(monkeypatch):
    _config("France")
    monkeypatch.setattr(custrep, "look", lambda name: {"k": "ok", "down": 81, "usual": 80, "ops": {}})
    monkeypatch.setattr(custrep, "_spawn", custrep._work)
    assert custrep.fresh() is None
    custrep.take(_line({"France": {"id": 9, "cut": 4, "slow": 1}}))
    data = custrep.fresh()
    a = json.loads(data)["answer"]
    assert set(a) == {"France"} and {**a["France"], "at": 0} == {"id": 9, "at": 0, "k": "ok", "down": 81, "usual": 80, "ops": {}} and custrep._MEM["busy"] is False
    custrep.written(data)
    assert custrep.fresh() is None
    custrep.take(_line({"France": {"id": 9, "cut": 4, "slow": 1}}))
    assert custrep.fresh() is None
