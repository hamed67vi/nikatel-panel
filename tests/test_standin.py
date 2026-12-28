"""1.69.418 - the stand-in of a foreign server whose own address cannot be used: the names its direct configs dial point at another server until it is fine again.

The owner, 2026-12-28: a foreign server was off for hours; the twin had carried the users of its tunnels on within minutes, the config that dials the server itself stayed dead until its record was pointed
at another server by hand. Nothing here touches a DNS account or a panel: the records, the nodes and the ports are fakes."""
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server
from nikatel.services import autopilot, doctor, failover, standin
from nikatel.services import settings as st

IT, SE, DE, FR, NEW_IT = "203.0.113.10", "203.0.113.20", "203.0.113.30", "203.0.113.40", "198.51.100.10"
DIALLED = {"*.d-it.example.test": {8080}, "*.d-se.example.test": {8080}, "*.d-de.example.test": {8080, 8681}, "cloud-it.example.test": {443}}
WEB = Path(__file__).resolve().parents[1] / "nikatel" / "web"
NODE = shutil.which("node")


def _rec(rid, name, ip, cloud=False):
    return {"account": "cf1", "account_name": "cf", "provider": "cloudflare", "domain": "example.test", "id": rid, "name": name, "fqdn": f"{name}.example.test", "type": "A", "ips": [ip], "ttl": 120,
            "cloud": cloud, "port": None}


def _node(core=1, ok=True, panel=1):
    return {"panel": panel, "core": core, "ok": ok, "name": "n"}


def _s(i, name, host, **kw):
    return {"id": i, "name": name, "host": host, "role": "foreign", "enabled": True, "online": True, "level": None, "place": name.rstrip("0123456789"), "country": "", "cpu": 10, **kw}


class World:
    def __init__(self):
        self.recs = [_rec("r-it", "*.d-it", IT), _rec("r-cit", "cloud-it", IT, cloud=True), _rec("r-se", "*.d-se", SE), _rec("r-de", "*.d-de", DE), _rec("r-x", "panel", IT)]
        self.nodes = {IT: _node(ok=False), SE: _node(), DE: _node(), FR: _node()}
        self.closed: set = set()
        self.started: list = []
        self.said: list = []

    def at(self, rid):
        return next(r for r in self.recs if r["id"] == rid)["ips"]


@pytest.fixture(autouse=True)
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(failover, "ENABLED", True)
    monkeypatch.setattr(doctor, "mode", lambda: "move")
    monkeypatch.setattr(doctor, "can_move", lambda: True)
    monkeypatch.setattr(autopilot, "mass_on", lambda: False)
    monkeypatch.setattr(autopilot, "_say", lambda aid, text, **kw: w.said.append((text, kw)))

    def start(label, fn, *args, **kw):
        w.started.append(label)
        fn(1, *args)
        return 1

    def apply(r, old, new):
        row = next(x for x in w.recs if x["id"] == str(r["id"]))
        assert row["ips"] == [old], (row["ips"], old)
        row["ips"] = [new]
        return {"before": {"ips": [old]}, "after": None}

    monkeypatch.setattr(autopilot, "_start", start)
    monkeypatch.setattr(failover, "_fetch_records", lambda ip: ([dict(r, ip=ip) for r in w.recs if ip in r["ips"]], ""))
    monkeypatch.setattr(failover, "_apply_record", apply)
    monkeypatch.setattr(standin, "_nodes", lambda now: w.nodes)
    monkeypatch.setattr(standin, "_dialled", lambda: DIALLED)
    monkeypatch.setattr(standin, "_copy", lambda now: [dict(r) for r in w.recs])
    monkeypatch.setattr(standin, "_opens", lambda ip, port, timeout=4.0: (ip, port) not in w.closed)

    for d in (standin._SEEN, standin._BACK, standin._SAID, standin._EMPTY, standin._BUSY, standin._CHECKED):
        d.clear()

    return w


def _servers(**over):
    rows = {"IT": {"host": IT, "online": False, "country": "IT"}, "SE": {"host": SE, "online": True, "country": "SE"}, "DE1": {"host": DE, "online": True, "country": "DE"},
            "FR": {"host": FR, "online": True, "country": "FR"}}

    for k, v in over.items():
        rows[k].update(v)

    with session() as db:
        for name, r in rows.items():
            db.add(Server(name=name, host=r["host"], role="foreign", enabled=r.get("enabled", True), online=r["online"], country=r["country"], facts={"cpu": r.get("cpu", 10)}, extra=dict(r.get("extra") or {})))

    with session() as db:
        return {s.name: s.id for s in db.query(Server)}


def _off_for_long(ids, name="IT"):
    standin._SEEN[ids[name]] = time.time() - 10000


def _extra(name):
    with session() as db:
        return dict(db.query(Server).filter_by(name=name).one().extra or {})


def _events():
    with session() as db:
        return [(e.level, e.text) for e in db.query(Event).order_by(Event.id)]


# ------------------------------------------------------------------ pure
def test_a_server_needs_a_stand_in_when_it_has_been_silent_long_enough_or_is_filtered():
    seen: dict = {}
    rows = [_s(1, "IT", IT, online=False), _s(2, "SE", SE), _s(3, "DE1", DE, level="filtered"), _s(4, "UK", "203.0.113.50", online=False, enabled=False), {**_s(5, "ir1", "203.0.113.60", online=False), "role": "iran"},
            _s(6, "NL", "203.0.113.70", online=None, level="blocked")]
    assert standin.needing(rows, seen, 1000) == {3: "filtered"} and seen == {1: 1000}          # (seen for the first time: a reboot takes a minute)
    assert standin.needing(rows, seen, 1000 + standin.AFTER - 1) == {3: "filtered"}
    assert standin.needing(rows, seen, 1000 + standin.AFTER) == {1: "off", 3: "filtered"}
    rows[0]["online"] = True
    assert standin.needing(rows, seen, 2000) == {3: "filtered"} and seen == {}                   # (it answered again: the wait starts anew next time)
    assert standin.needing([_s(1, "IT", IT, online=False, level="filtered")], {1: 0}, 500) == {1: "off"}


def test_the_names_of_a_server_are_the_records_at_its_address_that_a_host_dials():
    recs = [_rec("a", "*.d-it", IT), _rec("b", "cloud-it", IT, cloud=True), _rec("c", "panel", IT), _rec("d", "*.d-se", SE), {**_rec("e", "*.d-de", IT), "ips": [IT, SE]}, {**_rec("f", "*.d-de", IT), "type": "CNAME"}]
    got = standin.direct_names(recs, DIALLED, IT)
    assert [(n["id"], n["fqdn"], n["ports"], n["cloud"]) for n in got] == [("a", "*.d-it.example.test", [8080], False), ("b", "cloud-it.example.test", [443], True)]
    assert [n["id"] for n in standin.direct_names(recs, DIALLED, IT, cdn=False)] == ["a"]         # (a filtered address: a CDN reaches the server all the same)
    assert standin.direct_names([_rec("g", "d-it", IT)], DIALLED, IT)[0]["ports"] == [8080]       # (the plain name of a name the hosts dial as `*.name`)
    assert standin.direct_names(recs, {}, IT) == [] and standin.direct_names(recs, DIALLED, "203.0.113.99") == []
    assert {"account", "domain", "id", "name", "fqdn", "ttl", "cloud", "ports"} == set(got[0])


def test_the_stand_in_is_a_healthy_server_of_the_same_core_that_serves_direct_names_of_its_own():
    it = _s(1, "IT", IT, online=False, country="IT")
    se, de, fr = _s(2, "SE", SE, country="SE", cpu=30), _s(3, "DE1", DE, country="DE", cpu=20), _s(4, "FR", FR, country="FR", cpu=1)
    nodes = {IT: _node(ok=False), SE: _node(), DE: _node(), FR: _node()}
    serving = {2: 1, 3: 2, 4: 0}
    pick = standin.pick
    assert pick(it, [it, se, de, fr], {1: "off"}, nodes, serving, {})["name"] == "DE1"                            # (the lowest CPU of those that serve direct configs; FR serves none)
    assert pick(it, [it, se, de, fr], {1: "off"}, nodes, serving, {3: 1})["name"] == "SE"                          # (DE1 carries another server already)
    assert pick(it, [it, se, de, _s(5, "IT2", "203.0.113.11", cpu=90)], {1: "off"}, {**nodes, "203.0.113.11": _node()}, {**serving, 5: 1}, {})["name"] == "IT2"          # (the same location first)
    assert pick(it, [it, se, {**de, "country": "IT"}], {1: "off"}, nodes, serving, {3: 5})["name"] == "DE1"       # (then the same country)
    assert pick(it, [it, se, de], {1: "off"}, nodes, serving, {}, skip=(3,))["name"] == "SE"
    assert pick(it, [it, {**se, "online": False}, {**de, "level": "filtered"}], {1: "off"}, nodes, serving, {}) is None
    assert pick(it, [it, se, de], {1: "off", 2: "off", 3: "filtered"}, nodes, serving, {}) is None
    assert pick(it, [it, se], {1: "off"}, {**nodes, SE: _node(core=2)}, serving, {}) is None and pick(it, [it, se], {1: "off"}, {**nodes, SE: _node(panel=2)}, serving, {}) is None
    assert pick(it, [it, se], {1: "off"}, {**nodes, SE: _node(ok=False)}, serving, {}) is None and pick(it, [it, {**se, "enabled": False}], {1: "off"}, nodes, serving, {}) is None
    assert pick(it, [it, se, de], {1: "off"}, {SE: _node(), DE: _node()}, serving, {}) is None                     # (the server is no node of a panel: nobody knows who runs its inbounds)


def test_the_names_go_home_only_to_a_server_that_is_on_clean_and_connected():
    home = _s(1, "IT", IT)
    assert standin.way_back(home, {}) == "" and standin.way_back(home, {}, None) == ""
    assert "no server of this name" in standin.way_back(None, {})
    assert "switched off in the panel" in standin.way_back({**home, "enabled": False}, {})
    assert "does not answer" in standin.way_back({**home, "online": False}, {}) and "does not answer" in standin.way_back(home, {1: "off"})
    assert "filtered" in standin.way_back(home, {1: "filtered"}) and "filtered" in standin.way_back({**home, "level": "blocked"}, {})
    assert "node is not connected" in standin.way_back(home, {}, False)


# ------------------------------------------------------------------ a server that is off
def test_a_server_that_is_off_gets_a_stand_in_and_its_card_says_so(world):
    ids = _servers()
    standin.run()
    assert world.started == [] and world.at("r-it") == [IT]                                 # (the first look: it may be a reboot)
    _off_for_long(ids)
    standin.run()
    assert world.started == ["stand-in IT"] and world.at("r-it") == [DE] and world.at("r-cit") == [DE]          # (the direct name AND the name behind a CDN: the server is off for both)
    assert world.at("r-x") == [IT] and world.at("r-se") == [SE]                                                 # (a record no host dials is nobody's config: left)
    u = st.get("standin")["use"]["IT"]
    assert (u["why"], u["to"], u["to_ip"], u["home_ip"], u["server_id"]) == ("off", "DE1", DE, IT, ids["IT"]) and [r["id"] for r in u["records"]] == ["r-it", "r-cit"]
    assert _extra("IT")["stand_in"]["to"] == "DE1" and _extra("IT")["stand_in"]["why"] == "off" and _extra("DE1")["stands_for"] == ["IT"] and "stands_for" not in _extra("SE")
    log = [e for e in failover._state()["dns_log"] if e["plan_id"].startswith("standin-")]
    assert [(e["fqdn"], e["old"], e["new"], e["server"], e["target"]) for e in log] == [("*.d-it.example.test", IT, DE, "IT", "DE1"), ("cloud-it.example.test", IT, DE, "IT", "DE1")]
    assert any(lv == "warn" and "Stand-in: IT does not answer" in t and "DE1" in t for lv, t in _events())
    standin.run()
    assert world.started == ["stand-in IT"]                                                 # (it stands: nothing is started twice)
    assert standin.state()["in_use"][0]["names"] == ["*.d-it.example.test", "cloud-it.example.test"]


def test_a_server_whose_node_is_connected_is_not_off(world):
    ids = _servers()
    world.nodes[IT] = _node(ok=True)                                                         # (only the panel's own way to it is cut)
    _off_for_long(ids)
    standin.run()
    assert world.started == [] and world.at("r-it") == [IT]


def test_a_name_moves_only_when_the_stand_in_answers_on_its_ports(world):
    ids = _servers()
    _off_for_long(ids)
    world.closed = {(DE, 443), (SE, 443)}
    standin.run()
    assert world.at("r-it") == [DE] and world.at("r-cit") == [IT] and any("left as it is" in t for t, _ in world.said)
    assert [r["id"] for r in st.get("standin")["use"]["IT"]["records"]] == ["r-it"]


def test_nothing_is_changed_when_no_port_answers_or_nobody_can_stand_in(world):
    ids = _servers()
    _off_for_long(ids)
    world.closed = {(DE, 443), (DE, 8080), (SE, 443), (SE, 8080)}
    standin.run()
    assert world.started == [] and any("(DE1, SE) answers on the ports" in t for _, t in _events())
    world.closed = set()
    world.nodes[DE], world.nodes[SE] = _node(core=2), _node(ok=False)
    standin.run()
    assert world.started == [] and any("no other server can carry them" in t for _, t in _events()) and world.at("r-it") == [IT]


def test_the_next_best_server_stands_in_when_the_best_one_does_not_answer(world):
    ids = _servers()
    _off_for_long(ids)
    world.closed = {(DE, 443), (DE, 8080)}
    standin.run()
    assert world.started == ["stand-in IT"] and world.at("r-it") == [SE] and world.at("r-cit") == [SE] and st.get("standin")["use"]["IT"]["to"] == "SE"


def test_in_a_mode_that_may_not_change_the_dns_it_is_said_once(world, monkeypatch):
    ids = _servers()
    _off_for_long(ids)
    monkeypatch.setattr(doctor, "mode", lambda: "fix")

    for _ in range(3):
        standin.run()

    said = [t for _, t in _events() if "Stand-in" in t]
    assert world.started == [] and len(said) == 1 and "mode 'fix'" in said[0] and world.at("r-it") == [IT]


def test_the_switch_off_starts_nothing_and_a_fourth_stand_in_in_a_day_is_refused(world):
    ids = _servers()
    _off_for_long(ids)
    st.put("standin", {"on": False})
    standin.run()
    assert world.started == []
    st.put("standin", {"on": True, "starts": {"IT": [int(time.time()) - 60 * i for i in range(standin.PER_DAY)]}})
    standin.run()
    assert world.started == [] and any("in the last 24 hours" in t for _, t in _events())


# ------------------------------------------------------------------ an address that is filtered
def test_a_filtered_address_gets_a_stand_in_for_its_direct_names_only(world):
    _servers(IT={"online": True, "extra": {"iran_filter": {"level": "filtered", "host": IT, "checked_at": int(time.time())}}})
    world.nodes[IT] = _node()
    standin.run()
    assert world.started == ["stand-in IT"] and world.at("r-it") == [DE] and world.at("r-cit") == [IT]          # (the CDN reaches it whatever Iran filters)
    assert st.get("standin")["use"]["IT"]["why"] == "filtered" and any("Change IP" in t for _, t in _events())


def test_a_verdict_made_for_another_address_of_the_server_does_not_count(world):
    _servers(IT={"online": True, "extra": {"iran_filter": {"level": "filtered", "host": "203.0.113.99", "checked_at": int(time.time())}}})
    world.nodes[IT] = _node()
    standin.run()
    assert world.started == [] and [s["level"] for s in standin._servers() if s["name"] == "IT"] == [None]


# ------------------------------------------------------------------ the way back
def _standing(world, why="off"):
    ids = _servers() if why == "off" else _servers(IT={"online": True, "extra": {"iran_filter": {"level": "filtered", "host": IT, "checked_at": int(time.time())}}})

    if why == "off":
        _off_for_long(ids)
    else:
        world.nodes[IT] = _node()

    standin.run()
    assert world.at("r-it") == [DE]
    standin._BUSY.clear()
    return ids


def _set(name, **kw):
    with session() as db:
        s = db.query(Server).filter_by(name=name).one()

        for k, v in kw.items():
            setattr(s, k, v)


def test_the_names_go_home_when_the_server_has_been_fine_for_the_hold(world):
    _standing(world)
    _set("IT", online=True)
    world.nodes[IT] = _node()
    standin.run()
    assert world.at("r-it") == [DE] and "IT" in standin._BACK                                # (fine for a moment only)
    standin._BACK["IT"] = time.time() - standin.HOLD - 1
    standin.run()
    assert world.started[-1] == "stand-in IT: home" and world.at("r-it") == [IT] and world.at("r-cit") == [IT] and world.at("r-de") == [DE]
    assert st.get("standin")["use"] == {} and "stand_in" not in _extra("IT") and "stands_for" not in _extra("DE1")
    assert any(lv == "ok" and "Stand-in over: IT is fine again" in t for lv, t in _events())


def test_they_stay_while_the_node_is_not_connected_or_a_port_does_not_answer(world):
    _standing(world)
    _set("IT", online=True)
    standin._BACK["IT"] = time.time() - 10000
    standin.run()
    assert world.at("r-it") == [DE] and "IT" not in standin._BACK                            # (its node is not connected yet)
    world.nodes[IT] = _node()
    world.closed = {(IT, 8080)}
    standin._BACK["IT"] = time.time() - 10000
    standin.run()
    assert world.at("r-it") == [DE]


def test_a_record_somebody_changed_meanwhile_is_left_on_the_way_back(world):
    _standing(world)
    next(r for r in world.recs if r["id"] == "r-cit")["ips"] = [FR]
    _set("IT", online=True)
    world.nodes[IT] = _node()
    standin._BACK["IT"] = time.time() - 10000
    standin.run()
    assert world.at("r-it") == [IT] and world.at("r-cit") == [FR] and st.get("standin")["use"] == {} and any("somebody changed it" in t for t, _ in world.said)


def test_a_filtered_server_that_got_a_new_address_takes_its_names_at_the_new_address(world):
    _standing(world, "filtered")
    standin.run()
    assert world.at("r-it") == [DE]                                                          # (still filtered: it stays)
    _set("IT", host=NEW_IT)                                                                  # (the owner replaced the server: the name is the same, the address is new)
    world.nodes[NEW_IT] = _node()
    standin._BACK["IT"] = time.time() - 10000
    standin.run()
    assert world.at("r-it") == [NEW_IT] and st.get("standin")["use"] == {}


def test_a_stand_in_that_goes_off_itself_hands_the_names_to_the_next_one(world):
    ids = _standing(world)
    _set("DE1", online=False)
    standin._SEEN[ids["DE1"]] = time.time() - 10000
    world.nodes[DE] = _node(ok=False)
    world.recs = [r for r in world.recs if r["id"] != "r-de"] + [_rec("r-de", "*.d-de", "203.0.113.99")]          # (its own names are elsewhere: not this test's business)
    standin.run()
    assert world.started[-1] == "stand-in IT: next" and world.at("r-it") == [SE] and st.get("standin")["use"]["IT"]["to"] == "SE" and _extra("SE")["stands_for"] == ["IT"]


def test_a_server_that_left_the_panel_is_said_and_its_names_are_left(world):
    _standing(world)

    with session() as db:
        db.delete(db.query(Server).filter_by(name="IT").one())

    standin.run()
    assert world.at("r-it") == [DE] and any("no server called IT" in t for _, t in _events())


# ------------------------------------------------------------------ the API, the job, the card
def test_the_api_shows_the_state_and_takes_the_switch(client, monkeypatch):
    assert client.put("/api/standin", json={"on": False}).status_code == 403          # (a panel that is read-only changes nothing)
    monkeypatch.setattr(get_settings(), "read_only", False)
    r = client.get("/api/standin").json()
    assert r["ok"] and r["on"] is True and r["after"] == standin.AFTER and r["hold_minutes"] == standin.HOLD // 60 and r["in_use"] == []
    assert client.put("/api/standin", json={"on": False, "after": 300, "hold_minutes": 20}).json()["after"] == 300
    c = st.get("standin")
    assert (c["on"], c["after"], c["hold"]) == (False, 300, 1200)
    assert client.put("/api/standin", json={"after": 5}).status_code == 400 and client.put("/api/standin", json={"hold_minutes": 500}).status_code == 400


def test_the_job_is_registered_and_the_filter_check_says_which_address_it_judged():
    root = Path(__file__).resolve().parents[1] / "nikatel"
    assert 'jobs.register("standin", standin.EVERY, standin.run)' in (root / "main.py").read_text(encoding="utf-8")
    assert '"host": host, "source":' in (root / "services" / "nodes.py").read_text(encoding="utf-8")


def _function(src: str, head: str) -> str:
    start = src.index(head)
    depth, i = 0, src.index("{", start)

    while True:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1

            if depth == 0:
                return src[start:i + 1]

        i += 1


CARD = r"""
globalThis.window = {};
const noLogin = () => false;
const NOW = Date.now() / 1000;
const mk = (extra, online) => ({id: 1, name: "IT", role: "foreign", enabled: true, online: online !== false, facts: {}, extra: {direct: {names: ["*.d-it.example.test"], ports: [8080]}, ...extra}});
%(src)s
globalThis.state = {serversCache: [], tunnelsCache: []};
const tags = s => labIssues(s).map(i => [i.sev, i.txt, !!i.path, !!i.keep]);
console.log(JSON.stringify({filtered: tags(mk({iran_filter: {level: "filtered"}, stand_in: {to: "SE", why: "filtered"}})), off: tags(mk({stand_in: {to: "SE", why: "off"}}, false)),
  carrier: tags(mk({stands_for: ["IT", "UK"]})), clean: tags(mk({iran_filter: {level: "clean"}})), tip: labIssues(mk({iran_filter: {level: "blocked"}, stand_in: {to: "SE", why: "filtered"}}))[1].tip}));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_card_of_a_server_says_change_ip_and_who_stands_in():
    lab, app = (WEB / "lab.js").read_text(encoding="utf-8"), (WEB / "app.js").read_text(encoding="utf-8")
    src = "\n".join([re.search(r"^const srvBusy = s =>.*$", app, re.MULTILINE).group(0), re.search(r"^const labPeerRebooting = .*$", lab, re.MULTILINE).group(0), _function(lab, "function labIssues(s) {")])
    out = subprocess.run([NODE, "-e", CARD.replace("%(src)s", src)], check=False, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout)
    assert r["filtered"] == [["bad", "Filtered", True, False], ["bad", "Change IP", True, False], ["warn", "Stand-in → SE", True, True]]
    assert r["off"] == [["bad", "Offline", False, False], ["warn", "Stand-in → SE", True, True]]
    assert r["carrier"] == [["warn", "Stands in: IT, UK", True, False]] and r["clean"] == []
    assert "needs a new IP" in r["tip"] and "SE" in r["tip"]
    assert 'i.txt === "Offline" || i.keep' in lab                                            # (a server that is off shows "Offline" alone - and who stands in for it)


# ------------------------------------------------------------------ a verdict that may be stale, and the servers the owner keeps out
def _checks(monkeypatch, level):
    """The filter check as a fake: it writes `level` for the address the server has now."""
    from nikatel.services import nodes as nodes_service

    asked = []

    def check(server_id, wait=28):
        asked.append(server_id)

        with session() as db:
            s = db.get(Server, server_id)
            s.extra = {**(s.extra or {}), "iran_filter": {"level": level, "host": s.host, "checked_at": int(time.time())}}

    monkeypatch.setattr(nodes_service, "filter_check", check)
    return asked


def test_an_old_verdict_is_taken_again_before_a_filtered_address_gets_a_stand_in(world, monkeypatch):
    ids = _servers(IT={"online": True, "extra": {"iran_filter": {"level": "blocked", "checked_at": int(time.time()) - 7200}}})          # (made hours ago - perhaps while the server was off)
    world.nodes[IT] = _node()
    asked = _checks(monkeypatch, "clean")
    standin.run()
    assert asked == [ids["IT"]] and world.started == [] and world.at("r-it") == [IT]
    standin.run()
    assert asked == [ids["IT"]] and world.started == []                                      # (the fresh verdict says clean: nothing to do)


def test_a_fresh_verdict_that_still_says_filtered_starts_the_stand_in(world, monkeypatch):
    ids = _servers(IT={"online": True, "extra": {"iran_filter": {"level": "filtered", "checked_at": int(time.time()) - 7200}}})
    world.nodes[IT] = _node()
    asked = _checks(monkeypatch, "filtered")
    standin.run()
    assert asked == [ids["IT"]] and world.started == []
    standin.run()
    assert world.started == ["stand-in IT"] and world.at("r-it") == [DE] and st.get("standin")["use"]["IT"]["why"] == "filtered"


def test_a_server_that_comes_back_from_being_off_is_checked_again_before_it_is_called_filtered(world, monkeypatch):
    ids = _standing(world)
    _set("IT", online=True, extra={"iran_filter": {"level": "blocked", "checked_at": int(time.time()) - 7200}})          # (the daily check ran while it was off: "blocked")
    world.nodes[IT] = _node()
    asked = _checks(monkeypatch, "clean")
    standin.run()
    assert asked == [ids["IT"]] and world.at("r-it") == [DE]
    standin._BACK["IT"] = time.time() - 10000
    standin.run()
    assert world.at("r-it") == [IT] and st.get("standin")["use"] == {}


def test_a_server_that_is_back_and_really_filtered_keeps_its_stand_in_as_filtered(world, monkeypatch):
    _standing(world)
    _set("IT", online=True, extra={"iran_filter": {"level": "blocked", "checked_at": int(time.time()) - 7200}})
    world.nodes[IT] = _node()
    asked = _checks(monkeypatch, "filtered")
    standin.run()
    standin.run()
    assert len(asked) == 1 and world.at("r-it") == [DE] and st.get("standin")["use"]["IT"]["why"] == "filtered" and _extra("IT")["stand_in"]["why"] == "filtered"


def test_a_server_on_the_avoid_list_never_stands_in(world, monkeypatch, client):
    monkeypatch.setattr(get_settings(), "read_only", False)
    assert client.put("/api/standin", json={"avoid": ["DE1", " ", "DE1"]}).json()["avoid"] == ["DE1"]
    ids = _servers()
    _off_for_long(ids)
    standin.run()
    assert world.at("r-it") == [SE] and st.get("standin")["use"]["IT"]["to"] == "SE"
