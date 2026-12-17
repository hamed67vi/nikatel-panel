"""1.69.358 - the exit of the Google AI sites asks Google whether its address is still accepted and changes it for the other one of its server when it is not (the owner, 2026-12-17: "don't you have an idea to make it permanent?").
Nothing here touches a server: the actions, the looks and Telegram are fakes; the scripts themselves were tried on the real exit."""
import pytest
from sqlalchemy import select

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Config, Event, Server
from nikatel.services import failover, googleexit
from nikatel.services import settings as st

NOW = 1_800_000_000
REFUSED = "302 https://notebooklm.google/?location=unsupported"


# ------------------------------------------------------------------ pure
def test_what_google_says_to_an_address():
    v = googleexit.verdict
    assert v("200") == "ok" and v("302", "https://notebooklm.google/?location=unsupported") == "no" and v("403") == "no"
    assert v("000") == "?" and v("500") == "?" and v("302", "https://accounts.google.com/x") == "?"          # (no network, or an answer that says nothing about the place, is never a refusal)
    got = googleexit.parse(f"UNIT active\nWAY v4\nASK v4 {REFUSED}\nASK v6 200 \n")
    assert got == {"exit": True, "unit": "active", "way": "v4", "ask": {"v4": "no", "v6": "ok"}}
    assert googleexit.parse("GEXIT none")["exit"] is False and googleexit.parse("")["exit"] is False


def test_an_address_is_changed_after_the_second_refusal_and_only_for_an_accepted_one():
    def look(v4, v6, way="v4"):
        return {"exit": True, "unit": "active", "way": way, "ask": {"v4": v4, "v6": v6}}

    d = googleexit.decide
    assert d(look("ok", "ok"), 1, 0, NOW) == {"refused": 0, "next": NOW + googleexit.EVERY, "use": "", "dead": False}
    assert d(look("no", "ok"), 0, 0, NOW) == {"refused": 1, "next": NOW + googleexit.CONFIRM_AFTER, "use": "", "dead": False}
    assert d(look("no", "ok"), 1, 0, NOW)["use"] == "v6" and d(look("ok", "no", "v6"), 1, 0, NOW)["use"] == "v4"      # (and back, when the first one is accepted again)
    assert d(look("?", "ok"), 1, 0, NOW) == {"refused": 1, "next": NOW + googleexit.UNSURE_AFTER, "use": "", "dead": False}
    dead = d(look("no", "no"), 1, 0, NOW)
    assert dead["dead"] is True and dead["use"] == "" and dead["next"] == NOW + googleexit.EVERY
    assert d(look("no", "?"), 1, 0, NOW)["dead"] is False                                                      # (the other address could not be asked: nobody is told that nothing is left)
    held = d(look("no", "ok"), 1, NOW - 60, NOW)
    assert held["use"] == "" and held["next"] == NOW - 60 + googleexit.SWITCH_GAP                              # (changed a minute ago: not back and forth)


# ------------------------------------------------------------------ the scripts
def test_the_scripts_take_only_what_they_should():
    assert "notebook.google.com" in ssh.SCRIPTS["gexit_look"][0] and "curl -sI" in ssh.SCRIPTS["gexit_look"][0]          # (a HEAD request: next to no bytes)
    assert {"gexit_use", "gexit_allow"} <= set(ssh.ACTIONS) and not {"gexit_use", "gexit_allow"} & set(ssh.SCRIPTS)
    use = ssh.render_action("gexit_use", {"WAY": "v6"})
    assert "run -test" in use and use.index("run -test") < use.index("systemctl restart") and "the old config is back" in use          # (tested before it is used)
    assert "echo '192.0.2.1 192.0.2.2' >" in ssh.render_action("gexit_allow", {"IPS": "192.0.2.1 192.0.2.2"})

    for name, bad in (("gexit_use", {"WAY": "v5"}), ("gexit_use", {"WAY": "v4;reboot"}), ("gexit_allow", {"IPS": ""}), ("gexit_allow", {"IPS": "192.0.2.1; reboot"}), ("gexit_allow", {"IPS": "0.0.0.0/0"})):
        with pytest.raises(ValueError):
            ssh.render_action(name, bad)

    with pytest.raises(ValueError):
        ssh._script_text("gexit_ask", {"PORT": "80;id"})


# ------------------------------------------------------------------ the job
class World:
    """An exit on `de-x`, another foreign server, the server of the probe and three configs. `ask`: what Google says to each address; `cfg`: through each config's local port."""

    def __init__(self, monkeypatch):
        self.ask, self.cfg, self.way, self.unit, self.calls, self.said, self.fail = {"v4": "200", "v6": "200"}, {"11007": "200", "11008": "200"}, "v4", "active", [], [], None

        with session() as db:
            de, us, ir = (Server(name="de-x", host="192.0.2.10", role="foreign", online=True, enabled=True), Server(name="us-x", host="192.0.2.20", role="foreign", online=True, enabled=True),
                          Server(name="ir-x", host="203.0.113.5", role="iran", online=True, enabled=True))
            db.add_all([de, us, ir])
            db.flush()
            self.de, self.ir = de.id, ir.id

            for n, p in (("AI-1", 11007), ("AI-2", 11008), ("Italy", 11009)):
                db.add(Config(name=n, status="up", port=p, enabled=True, meta={}))

        st.put("probe", {"server_id": self.ir})
        monkeypatch.setattr(get_settings(), "read_only", False)
        monkeypatch.setattr(googleexit.jobs, "stopping", lambda: False)
        monkeypatch.setattr(googleexit, "run_script", self.script)
        monkeypatch.setattr(googleexit, "run_action", self.action)
        monkeypatch.setattr(failover, "_notice", self.said.append)
        googleexit.configure(server_id=self.de)

    def script(self, node, name, params=None, timeout=40):
        if self.fail:
            raise ssh.SSHError(self.fail)

        if name == "gexit_look":
            assert node.host == "192.0.2.10"
            return f"UNIT {self.unit}\nWAY {self.way}\n" + "".join(f"ASK {w} {a}\n" for w, a in self.ask.items())

        assert name == "gexit_ask" and node.host == "203.0.113.5"
        return "ASK cfg " + self.cfg[params["PORT"]]

    def action(self, node, name, params=None, timeout=90):
        self.calls.append((name, dict(params)))

        if name == "gexit_allow":
            return "GEXIT_ALLOW 2"

        self.way, self.unit = params["WAY"], "active"
        return f"GEXIT_USE ok {params['WAY']}"

    def events(self):
        with session() as db:
            return [e.text for e in db.scalars(select(Event)) if "Google" in e.text]


def test_everything_fine_is_asked_every_three_hours_and_says_nothing(monkeypatch):
    w = World(monkeypatch)
    googleexit.run(NOW)
    d = googleexit.state()
    assert d["way"] == "v4" and d["ask"] == {"v4": "ok", "v6": "ok"} and d["next"] == NOW + googleexit.EVERY and sorted(d["configs"]) == ["AI-1", "AI-2"]
    assert w.calls == [("gexit_allow", {"IPS": "192.0.2.10 192.0.2.20"})] and w.said == [] and w.events() == []          # (the list of who may use it was put once; nobody is told that all is well)
    googleexit.run(NOW + 600)
    assert googleexit.state()["at"] == NOW
    googleexit.run(NOW + googleexit.EVERY)
    assert len(w.calls) == 1 and googleexit.state()["at"] == NOW + googleexit.EVERY                             # (the same list is not put again)


def test_a_refused_address_is_changed_after_the_second_refusal_and_the_owner_is_told(monkeypatch):
    w = World(monkeypatch)
    googleexit.run(NOW)
    w.ask["v4"] = REFUSED
    t = NOW + googleexit.EVERY
    googleexit.run(t)
    assert w.way == "v4" and w.said == [] and googleexit.state()["next"] == t + googleexit.CONFIRM_AFTER
    googleexit.run(t + googleexit.CONFIRM_AFTER)
    assert w.way == "v6" and len(w.said) == 1 and "IPv6" in w.said[0] and "de-x" in w.said[0] and googleexit.state()["way"] == "v6" and googleexit.state()["refused"] == 0
    googleexit.run(t + 2 * googleexit.CONFIRM_AFTER)
    assert googleexit.state()["next"] == t + 2 * googleexit.CONFIRM_AFTER + googleexit.EVERY and len(w.said) == 1


def test_no_address_left_is_told_once_a_day_and_nothing_is_changed(monkeypatch):
    w = World(monkeypatch)
    w.ask = {"v4": "403", "v6": REFUSED}

    for i in range(6):
        googleexit.run(NOW + i * googleexit.EVERY)

    assert len(w.said) == 1 and "every address" in w.said[0] and [c for c in w.calls if c[0] == "gexit_use"] == []
    googleexit.run(NOW + 10 * googleexit.EVERY)
    assert len(w.said) == 2


def test_no_answer_is_not_a_refusal_and_a_dead_server_is_told_once(monkeypatch):
    w = World(monkeypatch)
    w.ask = {"v4": "000", "v6": "200"}

    for i in range(4):
        googleexit.run(NOW + i * googleexit.UNSURE_AFTER)

    assert w.way == "v4" and w.said == [] and googleexit.state()["refused"] == 0
    w.fail = "connection timed out"
    googleexit.run(NOW + 5 * googleexit.UNSURE_AFTER)
    googleexit.run(NOW + 6 * googleexit.UNSURE_AFTER)
    assert len(w.said) == 1 and "does not answer" in w.said[0] and googleexit.state()["error"] == "connection timed out"


def test_a_stopped_service_is_started_again(monkeypatch):
    w = World(monkeypatch)
    w.unit = "failed"
    googleexit.run(NOW)
    assert ("gexit_use", {"WAY": "v4"}) in w.calls and w.unit == "active" and "started again" in w.said[0]


def test_a_config_that_is_refused_behind_an_accepted_exit_is_told_after_the_second_time(monkeypatch):
    w = World(monkeypatch)
    w.cfg["11008"] = REFUSED
    googleexit.run(NOW)
    assert w.said == [] and googleexit.state()["next"] == NOW + googleexit.CONFIRM_AFTER
    googleexit.run(NOW + googleexit.CONFIRM_AFTER)
    googleexit.run(NOW + googleexit.CONFIRM_AFTER + googleexit.EVERY)
    assert len(w.said) == 1 and "AI-2:" in w.said[0] and "reconnect that node" in w.said[0]
    assert [c for c in w.calls if c[0] != "gexit_allow"] == []                                                  # (no node is restarted and the exit is not touched)


def test_the_api_the_switch_and_the_read_only_panel(monkeypatch, client):
    w = World(monkeypatch)
    assert w.de in st.get("noipv6")["skip"]                                                                    # (its IPv6 address is the second way out: the job that turns IPv6 off leaves it alone)
    j = client.post("/api/google-exit/look").json()
    assert j["ok"] is True and j["server"] == "de-x" and j["way"] == "v4"
    assert client.put("/api/google-exit", json={"server_id": w.ir}).status_code == 400
    assert client.put("/api/google-exit", json={"on": False}).json()["on"] is False
    at = googleexit.state()["at"]
    googleexit.run(at * 2)
    assert googleexit.state()["at"] == at and client.get("/api/google-exit").json()["on"] is False
    assert client.put("/api/google-exit", json={"server_id": 0}).json()["server_id"] == 0 and client.post("/api/google-exit/look").status_code == 400
    monkeypatch.setattr(get_settings(), "read_only", True)
    assert client.put("/api/google-exit", json={"on": True}).status_code == 403 and client.post("/api/google-exit/look").status_code == 403
