"""After an update of a tunnel core the Doctor tests every transport of it (the owner, 2026-12-28: "always, after a full update, the protocols must be tested by the Doctor").

Proved here: the plan and the verdict (pure), the run against a fake check and a fake measurement (every tunnel is looked at, one speed test per transport, a tunnel that does not pass is a warning and is
remembered), and that the update calls it only when it went through. NOT proved here: a real tunnel, a real measurement."""
import types
from pathlib import Path

import pytest

from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import engines, testbudget, tunnel_test, tunnels
from nikatel.services import settings as cfg

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _a_panel_that_may_act(monkeypatch):
    """The tests run a read-only panel; the test after an update is not made by one (it measures through the servers)."""
    monkeypatch.setattr(engines, "get_settings", lambda: types.SimpleNamespace(read_only=False))


def test_the_speed_is_measured_on_one_tunnel_of_each_transport():
    assert engines.after_plan([(1, "wss", True), (2, "wss", True), (3, "tcp", False), (4, "tcp", True), (5, "kcp", False)]) == [1, 4]
    assert len(engines.after_plan([(i, f"k{i}", True) for i in range(40)])) == engines.AFTER_SPEED_MAX


def test_the_verdict_of_a_tunnel():
    ok = {"latency_ms": 80.0, "loss_pct": 0.0}
    assert engines.after_verdict("up", ok, "") == ""
    assert "degraded" in engines.after_verdict("degraded", ok, "")
    assert engines.after_verdict("up", {"latency_ms": None, "loss_pct": 100.0}, "") == "no packet passes through it"
    assert engines.after_verdict("up", None, "this tunnel has no GRE link or test door to measure") == ""          # nothing to measure it with: the check decides
    assert engines.after_verdict("up", None, "ssh: timed out") == "ssh: timed out"


def _fleet(spare="up"):
    with session() as db:
        a, b = Server(name="ir-a", host="192.0.2.1", role="iran"), Server(name="fo-b", host="192.0.2.2", role="foreign")
        db.add_all([a, b])
        db.flush()

        for name, kind, door in (("t-wss-1", "wss", True), ("t-wss-2", "wss", True), ("t-tcp", "tcp", True), ("t-old", "kcp", False)):
            db.add(Tunnel(name=name, type="backpack", transport=kind, iran_server_id=a.id, foreign_server_id=b.id, port=9000, state="up", enabled=True,
                          record={"test_port": 39100} if door else {}, secrets={"test_key": "k"} if door else {}))

        db.add(Tunnel(name="t-wss-1-sb", type="backpack", transport="xdi", iran_server_id=a.id, foreign_server_id=b.id, port=9002, state=spare, enabled=False, record={"standby_of": "t-wss-1"}))
        db.add(Tunnel(name="other-core", type="backhaul", transport="tcpmux", iran_server_id=a.id, foreign_server_id=b.id, port=9001, state="up", enabled=True))


def _names():
    with session() as db:
        return {t.id: t.name for t in db.query(Tunnel)}


def test_every_tunnel_of_the_core_is_tested_and_one_of_each_transport_for_speed(monkeypatch):
    _fleet()
    names, checked, asked = _names(), [], []
    monkeypatch.setattr(tunnels, "check_tunnel", lambda tid, *a, **k: checked.append(names[tid]))

    def quality(tid, speed=True):
        asked.append((names[tid], speed))

        if names[tid] == "t-old":
            raise ValueError("this tunnel has no GRE link or test door to measure")

        return {"latency_ms": 90.0, "loss_pct": 0.0, "down_mbps": 400.0 if speed else None, "up_mbps": 300.0 if speed else None}

    monkeypatch.setattr(tunnel_test, "quality", quality)
    res = engines.run_tests_after("backpack", "v9.9.9")
    assert sorted(checked) == ["t-old", "t-tcp", "t-wss-1", "t-wss-2"]                                   # the other core is left alone
    assert sorted(n for n, s in asked if s) == ["t-tcp", "t-wss-1"] and res["bad"] == []
    assert res["kinds"] == {"wss": [2, 2], "tcp": [1, 1], "kcp": [1, 1], "xdi": [1, 1]} and res["speed"]["wss"]["down"] == 400.0
    assert "tested 5 tunnels of 4 types after the update: all of them carry data" in res["text"] and "wss ↓400 ↑300" in res["text"]
    assert cfg.get("engines")["tested"]["backpack"]["version"] == "v9.9.9" and engines.auto_state()["tested"]["backpack"]["bad"] == 0

    with session() as dbs:
        e = dbs.query(Event).order_by(Event.id.desc()).first()
        assert e.level == "ok" and e.domain == "engines" and "v9.9.9" in e.text


def test_a_tunnel_that_does_not_pass_is_a_warning_and_gets_no_speed_test(monkeypatch):
    _fleet()
    names, asked = _names(), []
    monkeypatch.setattr(tunnels, "check_tunnel", lambda tid, *a, **k: None)

    def quality(tid, speed=True):
        asked.append((names[tid], speed))
        return {"latency_ms": None, "loss_pct": 100.0} if names[tid] == "t-tcp" else {"latency_ms": 90.0, "loss_pct": 0.0, "down_mbps": 1.0, "up_mbps": 1.0}

    monkeypatch.setattr(tunnel_test, "quality", quality)
    res = engines.run_tests_after("backpack", "v9.9.9")
    assert [(b["name"], b["kind"]) for b in res["bad"]] == [("t-tcp", "tcp")] and res["kinds"]["tcp"] == [0, 1]
    assert ("t-tcp", True) not in asked and "1 did not pass: t-tcp (tcp): no packet passes through it" in res["text"]

    with session() as dbs:
        assert dbs.query(Event).order_by(Event.id.desc()).first().level == "warn"


def test_a_standby_is_counted_by_its_state_and_never_measured(monkeypatch):
    _fleet(spare="down")
    names, asked = _names(), []
    monkeypatch.setattr(tunnels, "check_tunnel", lambda tid, *a, **k: asked.append(names[tid]))
    monkeypatch.setattr(tunnel_test, "quality", lambda tid, speed=True: asked.append(names[tid]) or {"latency_ms": 90.0, "loss_pct": 0.0})
    res = engines.run_tests_after("backpack", "v1")
    assert "t-wss-1-sb" not in asked and res["bad"] == [{"name": "t-wss-1-sb", "kind": "xdi", "why": "the standby: it is down after the update"}]


def test_no_speed_test_when_the_budget_of_the_day_is_used(monkeypatch):
    _fleet()
    monkeypatch.setattr(tunnels, "check_tunnel", lambda tid, *a, **k: None)
    monkeypatch.setattr(testbudget, "allow", lambda level="routine", now=None: False)
    asked = []
    monkeypatch.setattr(tunnel_test, "quality", lambda tid, speed=True: asked.append(speed) or {"latency_ms": 90.0, "loss_pct": 0.0})
    res = engines.run_tests_after("backpack", "v1")
    assert asked and not any(asked) and res["speed"] == {} and res["bad"] == []


def test_a_core_without_a_tunnel_is_not_tested():
    assert engines.run_tests_after("paqet", "v1") is None


def test_the_update_ends_with_the_test_only_when_it_went_through():
    src = (ROOT / "nikatel" / "services" / "engines.py").read_text(encoding="utf-8")
    body = src.split("def update(engine: str, only_missing: bool = False) -> dict:", 1)[1].split("\ndef auto_state", 1)[0]
    assert 'if not only_missing and done and not job.get("halt"):' in body and 'job["tests"] = run_tests_after(engine, version)' in body
    assert "lost_names(lost)" in src                                                                  # a stopped update names the tunnel
    js = (ROOT / "nikatel" / "web" / "app.js").read_text(encoding="utf-8")
    assert '"testing…"' in js and "((au.tested || {})[k] || {}).text" in js
