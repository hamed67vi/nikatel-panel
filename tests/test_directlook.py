"""1.69.419 - the direct look: is the address of a foreign server good from every Iranian network, as the user of a direct config meets it?

The owner, 2026-12-29: "whenever a server has a fault like this one, it must say its fault, so that I know the server must be changed" - a download through one server's address stalled from one Iranian
network and a new server answered no TLS hello from two others, while every other check called both fine. Nothing here touches a server or a panel: the pulls are fakes."""
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server
from nikatel.services import autopilot, directlook, failover, standin
from nikatel.services import settings as st

DE1, DE2, NL2, OLD, BOT, DE2_NEW = "203.0.113.30", "203.0.113.31", "203.0.113.32", "203.0.113.33", "203.0.113.34", "198.51.100.31"
SIZE = 1000
IRAN = {"203.0.113.1": "abc01", "203.0.113.2": "abc02", "203.0.113.3": "klm01", "203.0.113.4": "xyz01"}          # (three networks: abc has two servers)
SNI = "cover.example.test"
WEB = Path(__file__).resolve().parents[1] / "nikatel" / "web"
NODE = shutil.which("node")


def _inbound(tag, port, security="reality", network="tcp", names=(SNI,)):
    return {"tag": tag, "port": port, "streamSettings": {"network": network, "security": security, "realitySettings": {"serverNames": list(names)}}}


CORES = [{"id": 1, "config": {"inbounds": [_inbound("r 8080", 8080), _inbound("r 1846", 1846), _inbound("other name", 1818, names=("x.example.test",)), _inbound("xhttp", 2082, network="xhttp"),
                                            _inbound("tls", 8681, security="tls"), {"tag": "plain", "port": 80}]}},
         {"id": 2, "config": {"inbounds": [_inbound("tls", 8681, security="tls")]}}]
NODES = [{"address": DE1, "core_config_id": 1}, {"address": DE2, "core_config_id": 1}, {"address": NL2, "core_config_id": 1}, {"address": OLD, "core_config_id": 2}]


class World:
    def __init__(self):
        self.asks = 0
        self.dead_here: set = set()
        self.bad: dict = {}          # (Iran server name, address) -> (code, bytes, seconds)
        self.pulled: list = []


@pytest.fixture(autouse=True)
def world(monkeypatch):
    w = World()
    monkeypatch.setitem(st.DEFAULTS["directlook"], "sni", SNI)
    monkeypatch.setitem(st.DEFAULTS["directlook"], "path", "/file.js")
    monkeypatch.setitem(st.DEFAULTS["directlook"], "size", SIZE)
    monkeypatch.setattr(autopilot, "mass_on", lambda: False)
    monkeypatch.setitem(directlook._MARKED, "at", 0.0)
    monkeypatch.setattr(failover, "_HOSTS_ON", {})

    def ask(pid):
        w.asks += 1
        return NODES, CORES

    def here(ip, port, sni, path, size, secs=directlook.SECS):
        return (0, 6.0) if (ip, port) in w.dead_here else (size, 0.2)

    def pull(node, targets, conf):
        name = IRAN[node.host]
        w.pulled.append((name, tuple(targets)))
        return {t: w.bad.get((name, t.split(":")[0]), ("200", SIZE, 1.0)) for t in targets}

    monkeypatch.setattr(directlook, "_panel_ids", lambda: [1])
    monkeypatch.setattr(directlook, "_ask", ask)
    monkeypatch.setattr(directlook, "_pull_here", here)
    monkeypatch.setattr(directlook, "_pull_from", pull)
    monkeypatch.setattr(standin, "_dialled", lambda: {"*.d-de1.example.test": {8080}, "*.d-de2.example.test": {8080}})
    monkeypatch.setattr(standin, "_copy", lambda now: [{"type": "A", "fqdn": "*.d-de1.example.test", "ips": [DE1], "id": "a"}, {"type": "A", "fqdn": "*.d-de2.example.test", "ips": [DE2], "id": "b"}])

    with session() as db:
        for host, name in IRAN.items():
            db.add(Server(name=name, host=host, role="iran", enabled=True, online=True))

        for name, host in (("DE1", DE1), ("DE2", DE2), ("NL2", NL2), ("OLD", OLD), ("BOT", BOT)):
            db.add(Server(name=name, host=host, role="foreign", enabled=True, online=True))

    return w


def _id(name):
    with session() as db:
        return db.query(Server).filter_by(name=name).one().id


def _card(name):
    with session() as db:
        return (db.query(Server).filter_by(name=name).one().extra or {}).get("direct_look")


def _events():
    with session() as db:
        return [(e.level, e.text) for e in db.query(Event).order_by(Event.id) if "Direct look" in e.text]


def _again(*names):
    """Their time has come again."""
    seen = st.get("directlook")["seen"]

    for n in names:
        seen[str(_id(n))]["next"] = 1

    st.put("directlook", {"seen": seen})


# ------------------------------------------------------------------ pure
def test_the_ports_asked_are_the_reality_inbounds_over_tcp_that_carry_the_cover_name():
    got = directlook.ports_of(NODES, CORES, SNI)
    assert got == {DE1: [1846, 8080], DE2: [1846, 8080], NL2: [1846, 8080], OLD: []}
    assert directlook.ports_of(NODES, CORES, "x.example.test")[DE1] == [1818] and directlook.ports_of(NODES, [{"id": 1, "config": "not a document"}], SNI)[DE1] == []


def test_a_pull_is_graded_by_what_arrived_and_how_long_it_took():
    g = directlook.grade
    assert g("200", SIZE, 1.2, SIZE) == "ok" and g("000", 0, 6.0, SIZE) == "none" and g("200", 0, 6.0, SIZE) == "none"
    assert g("200", 53, 6.0, SIZE) == "stall" and g("200", SIZE, directlook.SLOW + 0.1, SIZE) == "slow" and g("200", SIZE + 5, 0.5, SIZE) == "ok"
    assert g("200", SIZE // 4 - 1, 6.0, SIZE) == "stall" and g("200", SIZE // 4, 6.0, SIZE) == "slow" and g("200", SIZE - 1, 6.0, SIZE) == "slow"          # (it moved, but not fast enough to be whole in time)
    assert directlook.network("abc01") == "abc" and directlook.network("Abc-12") == "abc" and directlook.network("klm") == "klm"


def test_an_iran_server_that_fails_toward_most_servers_has_a_trouble_of_its_own():
    ok3, bad3 = {1: "ok", 2: "ok", 3: "ok"}, {1: "none", 2: "stall", 3: "ok", 4: "none", 5: "ok"}
    assert directlook.own_fault({"abc01": ok3, "abc02": bad3, "klm01": {1: "none", 2: "ok", 3: "ok", 4: "ok"}, "xyz01": {1: "none", 2: "none"}}) == {"abc02"}          # (xyz01 asked two only: too few to say)


def test_one_network_is_weak_two_or_half_of_the_networks_are_bad():
    v = directlook.verdict
    four = ["abc01", "abc02", "abc03", "abc04", "klm01", "klm02", "xyz01", "pqr01"]          # (four networks)
    two = {"n": 2, "what": "stall"}
    assert v({}, four) == ("ok", [], 4) and v({"klm01": {"n": 1, "what": "stall"}}, four) == ("ok", [], 4)          # (once does not count)
    assert v({"klm01": two}, four) == ("weak", [{"from": "klm", "what": "stall", "servers": ["klm01"]}], 4)          # (half of the servers of the network)
    assert v({"abc01": two}, four) == ("ok", [], 4)                                                                   # (one of four servers of a network: not the network)
    assert v({"abc01": two, "abc03": {"n": 3, "what": "none"}, "abc04": {"n": 2, "what": "none"}}, four)[1] == [{"from": "abc", "what": "none", "servers": ["abc01", "abc03", "abc04"]}]
    assert v({"klm01": two, "xyz01": two}, four)[0] == "bad" and [f["from"] for f in v({"xyz01": two, "klm01": two}, four)[1]] == ["klm", "xyz"]
    assert v({"klm01": two}, ["klm01", "xyz01"])[0] == "bad" and v({"klm01": two}, ["klm01", "xyz01", "pqr01"])[0] == "weak"          # (half of the networks asked)
    assert v({"gone01": two}, four) == ("ok", [], 4)                                                                  # (a server that was not asked this time has no voice)


def test_a_server_is_due_when_it_is_new_moved_asked_for_again_or_its_period_is_over():
    rows = [{"id": 1, "host": DE1, "direct": True}, {"id": 2, "host": NL2, "direct": False}]
    d = directlook.due
    assert d(rows, {}, 1000) == [1, 2]
    seen = {"1": {"host": DE1, "at": 1000}, "2": {"host": NL2, "at": 1000}}
    assert d(rows, seen, 1000 + directlook.PERIOD - 1) == [] and d(rows, seen, 1000 + directlook.PERIOD) == [1] and d(rows, seen, 1000 + directlook.PERIOD_OTHER) == [1, 2]
    assert d(rows, {**seen, "1": {"host": "203.0.113.99", "at": 1000}}, 1001) == [1]                              # (another address now)
    assert d(rows, {**seen, "2": {"host": NL2, "at": 1000, "next": 1500}}, 1499) == [] and d(rows, {**seen, "2": {"host": NL2, "at": 1000, "next": 1500}}, 1500) == [2]


def test_a_server_with_a_finding_is_never_the_stand_in_of_another():
    s = {"id": 1, "name": "IT", "host": "203.0.113.10", "role": "foreign", "enabled": True, "online": False, "place": "IT", "country": "IT"}
    t = {"id": 2, "name": "DE2", "host": DE2, "role": "foreign", "enabled": True, "online": True, "level": None, "place": "DE", "country": "DE", "cpu": 1}
    u = {**t, "id": 3, "name": "SE", "host": DE1, "cpu": 50}
    nodes = {h: {"panel": 1, "core": 1, "ok": True} for h in ("203.0.113.10", DE1, DE2)}
    assert standin.pick(s, [s, t, u], {1: "off"}, nodes, {2: 1, 3: 1}, {})["name"] == "DE2"
    assert standin.pick(s, [s, {**t, "look": "weak"}, u], {1: "off"}, nodes, {2: 1, 3: 1}, {})["name"] == "SE"
    assert standin.pick(s, [s, {**t, "look": "bad"}, {**u, "look": "bad"}], {1: "off"}, nodes, {2: 1, 3: 1}, {}) is None


# ------------------------------------------------------------------ the look
def test_every_node_with_a_reality_port_is_asked_from_every_iran_server_and_a_clean_look_says_nothing(world):
    directlook.run()
    assert world.asks == 1 and sorted(n for n, _ in world.pulled) == ["abc01", "abc02", "klm01", "xyz01"]
    assert all(t == (f"{DE1}:8080", f"{DE2}:8080", f"{NL2}:1846") for _, t in world.pulled)                       # (DE1 and DE2: the port their own direct configs are dialled on)
    assert _card("DE1") == {"at": _card("DE1")["at"], "level": "ok", "total": 3, "port": 8080, "bad": []} and _card("OLD") is None and _events() == []
    seen = st.get("directlook")["seen"]
    assert seen[str(_id("DE1"))]["direct"] is True and seen[str(_id("NL2"))]["direct"] is False and seen[str(_id("BOT"))] == {"host": BOT, "at": seen[str(_id("BOT"))]["at"], "control": False, "direct": False}
    directlook.run()
    assert world.asks == 1 and len(world.pulled) == 4                                                           # (nobody's time has come: no panel is asked)


def test_a_pair_that_fails_twice_in_a_row_is_a_finding_and_the_card_says_it(world):
    world.bad[("klm01", DE2)] = ("200", 53, 6.0)
    directlook.run()
    assert _card("DE2")["level"] == "ok" and _events() == [] and st.get("directlook")["seen"][str(_id("DE2"))]["next"] > time.time()          # (once: asked again in ten minutes)
    _again("DE2")
    world.pulled.clear()
    directlook.run()
    assert all(t == (f"{DE2}:8080",) for _, t in world.pulled)                                                  # (only the server whose time has come)
    assert _card("DE2")["level"] == "weak" and _card("DE2")["bad"] == [{"from": "klm", "what": "stall", "servers": ["klm01"]}] and _card("DE1")["level"] == "ok"
    ev = _events()
    assert len(ev) == 1 and ev[0][0] == "warn" and "DE2" in ev[0][1] and "from klm the download stalls (klm01)" in ev[0][1] and "1 of 3" in ev[0][1]
    assert [s["look"] for s in standin._servers() if s["name"] == "DE2"] == ["weak"]
    _again("DE2")
    directlook.run()
    assert len(_events()) == 1                                                                                  # (said once while it lasts)


def test_two_networks_make_it_bad_and_the_log_says_change_the_address(world, monkeypatch):
    monkeypatch.setattr(standin, "_dialled", lambda: {"*.d-nl2.example.test": {8080}})
    monkeypatch.setattr(standin, "_copy", lambda now: [{"type": "A", "fqdn": "*.d-nl2.example.test", "ips": [NL2], "id": "c"}])
    world.bad[("klm01", NL2)] = ("000", 0, 6.0)
    world.bad[("xyz01", NL2)] = ("000", 0, 6.0)
    world.bad[("abc01", NL2)] = ("000", 0, 6.0)                                                                 # (one of the two servers of abc: half of that network, it counts too)
    directlook.run()
    _again("NL2")
    directlook.run()
    assert _card("NL2")["level"] == "bad" and [(b["from"], b["what"]) for b in _card("NL2")["bad"]] == [("abc", "none"), ("klm", "none"), ("xyz", "none")]
    ev = _events()
    assert ev[-1][0] == "bad" and "no answer to the TLS hello" in ev[-1][1] and "needs a new IP" in ev[-1][1] and "3 of 3" in ev[-1][1]


def test_a_fault_that_is_gone_clears_the_card_and_is_said(world):
    world.bad[("klm01", DE2)] = ("200", SIZE, 9.0)
    directlook.run()
    _again("DE2")
    directlook.run()
    assert _card("DE2")["bad"] == [{"from": "klm", "what": "slow", "servers": ["klm01"]}]
    world.bad.clear()
    _again("DE2")
    directlook.run()
    assert _card("DE2")["level"] == "ok" and _card("DE2")["bad"] == [] and _events()[-1][0] == "ok" and "fine from every Iranian network" in _events()[-1][1]


def test_a_server_that_does_not_pass_the_control_is_not_judged(world):
    world.dead_here = {(NL2, 1846), (NL2, 8080)}
    world.dead_here.add((DE2, 8080))
    world.bad[("klm01", NL2)] = ("000", 0, 6.0)
    directlook.run()
    assert all(t == (f"{DE1}:8080", f"{DE2}:1846") for _, t in world.pulled)                                    # (DE2 passed on its second port; NL2 on none)
    row = st.get("directlook")["seen"][str(_id("NL2"))]
    assert row["control"] is False and row["next"] > time.time() + directlook.NO_CONTROL - 60 and _card("NL2") is None and _card("DE1")["port"] == 8080


def test_an_iran_server_in_trouble_of_its_own_is_left_out(world):
    for host in (DE1, DE2, NL2):
        world.bad[("xyz01", host)] = ("000", 0, 6.0)

    directlook.run()
    _again("DE1", "DE2", "NL2")
    directlook.run()
    assert [_card(n)["level"] for n in ("DE1", "DE2", "NL2")] == ["ok", "ok", "ok"] and _card("DE1")["total"] == 2 and _events() == []


def test_a_new_address_is_looked_at_at_once_and_starts_clean(world):
    world.bad[("klm01", DE2)] = ("200", 53, 6.0)
    directlook.run()
    _again("DE2")
    directlook.run()
    assert _card("DE2")["level"] == "weak"

    with session() as db:
        db.query(Server).filter_by(name="DE2").one().host = DE2_NEW

    NODES[1]["address"] = DE2_NEW

    try:
        world.pulled.clear()
        directlook.run()
        assert all(t == (f"{DE2_NEW}:1846",) for _, t in world.pulled) and _card("DE2")["level"] == "ok" and _events()[-1][0] == "warn"          # (a new address: nothing of the old one is said about it)
    finally:
        NODES[1]["address"] = DE2


def test_the_switch_and_a_failover_of_several_servers_stop_the_look(world, monkeypatch):
    st.put("directlook", {"on": False})
    directlook.run()
    assert world.asks == 0
    st.put("directlook", {"on": True})
    monkeypatch.setattr(autopilot, "mass_on", lambda: True)
    directlook.run()
    assert world.asks == 0


# ------------------------------------------------------------------ the script, the API, the job, the card
def test_the_script_pulls_with_the_cover_name_at_the_address_and_refuses_anything_else():
    text = ssh._script_text("direct_pull", {"TARGETS": f"{DE1}:1846 {DE2}:8080", "SNI": "cdn.example.test", "PATH": "/npm/a@1.2.3/b.js", "SECS": "6"})
    assert f"for t in {DE1}:1846 {DE2}:8080; do" in text and "--connect-to 'cdn.example.test:443:'\"$t\"" in text and "'https://cdn.example.test/npm/a@1.2.3/b.js'" in text and "-m 6" in text and "-o /dev/null" in text

    for bad in ({"TARGETS": "example.test:80"}, {"TARGETS": f"{DE1}:1846; id"}, {"PATH": "/a b"}, {"PATH": "/a'$(id)"}, {"SNI": "a b"}, {"SECS": "600"}):
        with pytest.raises(ValueError):
            ssh._script_text("direct_pull", {"TARGETS": f"{DE1}:1846", "SNI": "cdn.example.test", "PATH": "/a.js", "SECS": "6", **bad})


def test_the_api_shows_the_last_look_and_takes_the_switch(client, monkeypatch, world):
    directlook.run()
    r = client.get("/api/directlook").json()
    assert r["ok"] and r["on"] is True and r["every_hours"] == 6 and [x["server"] for x in r["rows"]] == ["DE1", "DE2", "NL2"] and r["rows"][0]["level"] == "ok"
    assert client.put("/api/directlook", json={"on": False}).status_code == 403
    monkeypatch.setattr(get_settings(), "read_only", False)
    assert client.put("/api/directlook", json={"every_hours": 12, "on": False}).json()["every_hours"] == 12 and st.get("directlook")["on"] is False
    assert client.put("/api/directlook", json={"every_hours": 0}).status_code == 400


def test_the_job_is_registered_and_the_real_file_is_named():
    root = Path(__file__).resolve().parents[1] / "nikatel"
    assert 'jobs.register("directlook", directlook.EVERY, directlook.run, cut=True)' in (root / "main.py").read_text(encoding="utf-8")
    text = (root / "services" / "settings.py").read_text(encoding="utf-8")
    assert '"directlook": {"on": True, "every": 21600, "sni": "cdn.jsdelivr.net", "path": "/npm/three@0.160.0/build/three.module.js", "size": 1272972, "seen": {}}' in text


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
const mk = (extra, own = ["*.d-de2.example.test"]) => ({id: 1, name: "DE2", role: "foreign", enabled: true, online: true, facts: {}, extra: {...extra, direct: {names: own, ports: [8080]}}});
%(src)s
globalThis.state = {serversCache: [], tunnelsCache: []};
const tags = s => labIssues(s).map(i => [i.sev, i.txt, !!i.path]);
const weak = mk({direct_look: {level: "weak", total: 4, bad: [{from: "klm", what: "stall", servers: ["klm01"]}]}}), bad = mk({direct_look: {level: "bad", total: 4, bad: [{from: "abc", what: "none", servers: ["abc01", "abc02"]}, {from: "xyz", what: "slow", servers: ["xyz01"]}]}});
console.log(JSON.stringify({weak: tags(weak), bad: tags(bad), ok: tags(mk({direct_look: {level: "ok", total: 4, bad: []}})), tip: labIssues(bad)[0].tip, tip2: labIssues(bad)[1].tip, tipw: labIssues(weak)[0].tip,
  tunnels: tags(mk({iran_filter: {level: "filtered"}, direct_look: bad.extra.direct_look}, [])), filtered: tags(mk({iran_filter: {level: "filtered"}})), chip: labDirChip(weak), none: labDirChip(mk({}, [])) + labDirChip(null)}));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_card_names_the_networks_and_a_bad_address_says_change_ip():
    lab, app = (WEB / "lab.js").read_text(encoding="utf-8"), (WEB / "app.js").read_text(encoding="utf-8")
    src = "\n".join([re.search(r"^const srvBusy = s =>.*$", app, re.MULTILINE).group(0), re.search(r"^const labPeerRebooting = .*$", lab, re.MULTILINE).group(0),
                     re.search(r"^const labDirChip = .*$", lab, re.MULTILINE).group(0), "const esc = t => String(t);", _function(lab, "function labIssues(s) {")])
    out = subprocess.run([NODE, "-e", CARD.replace("%(src)s", src)], check=False, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout)
    assert r["weak"] == [["warn", "Bad from Iran 1/4", True]] and r["bad"] == [["bad", "Bad from Iran 2/4", True], ["bad", "Change IP", True]] and r["ok"] == []
    assert "act: true" in lab and 'i.act ? "act" : i.sev' in lab and ".lab-iss.act" in (WEB / "lab.css").read_text(encoding="utf-8")          # (1.69.437: the tag that says what to do has its own colour)
    assert "abc (no answer: abc01, abc02)" in r["tip"] and "xyz (slow: xyz01)" in r["tip"] and "needs a new IP" in r["tip"] and "bad from several Iranian networks" in r["tip2"]
    assert "klm (it stalls: klm01)" in r["tipw"] and "it is watched" in r["tipw"]
    assert r["tunnels"] == [] and [t[1] for t in r["filtered"]] == ["Filtered", "Change IP"]          # (1.69.421: a server that only tunnels use says neither)
    assert ">Direct</span>" in r["chip"] and "*.d-de2.example.test (port 8080)" in r["chip"] and r["none"] == ""


def _direct(name):
    with session() as db:
        return (db.query(Server).filter_by(name=name).one().extra or {}).get("direct")


def test_a_server_of_direct_configs_is_marked_and_the_mark_follows_the_names(world, monkeypatch):
    """The owner, 2026-12-29: "let the servers that are used for direct configs be marked"."""
    directlook.run()
    assert _direct("DE1") == {"names": ["*.d-de1.example.test"], "ports": [8080]} and _direct("DE2") and _direct("NL2") is None and _direct("BOT") is None
    monkeypatch.setattr(standin, "_dialled", lambda: {"*.d-de1.example.test": {8080}})
    directlook.run()
    assert _direct("DE2")                                                                                       # (read again after ten minutes, not at every turn)
    directlook._MARKED["at"] = 0.0
    directlook.run()
    assert _direct("DE1") and _direct("DE2") is None
    directlook._MARKED["at"] = 0.0
    monkeypatch.setattr(standin, "_dialled", lambda: None)
    directlook.run()
    assert _direct("DE1")                                                                                       # (a panel that does not answer takes no mark away)


def test_a_name_that_is_away_marks_its_own_server_and_a_host_that_is_off_marks_nobody(monkeypatch):
    recs = [{"type": "A", "fqdn": "*.d-it.example.test", "ips": [DE1], "id": "a"}, {"type": "A", "fqdn": "cdn.example.test", "ips": [OLD], "id": "b", "cloud": True}]
    dialled = {"*.d-it.example.test": {8080, 1846}, "cdn.example.test": {443}}
    servers = [{"id": 1, "name": "DE1", "host": DE1}, {"id": 2, "name": "IT", "host": DE2}, {"id": 3, "name": "OLD", "host": OLD}]
    use = {"IT": {"to": "DE1", "records": [{"fqdn": "*.d-it.example.test", "ports": [1846, 8080]}]}}
    assert directlook.direct_marks(servers, recs, dialled, use) == {2: {"names": ["*.d-it.example.test"], "ports": [1846, 8080]}}
    assert list(directlook.direct_marks(servers, recs, dialled, {})) == [1]
    monkeypatch.setattr(failover, "_HOSTS_ON", {1: {"*.d-de1.example.test": {8080}}, 2: {"*.d-de1.example.test": {1846}}})
    assert standin._dialled_on() == {"*.d-de1.example.test": {8080, 1846}}                                       # (the name of the second server is dialled by a host that is off)


def test_a_finding_on_a_server_that_only_tunnels_use_is_kept_but_not_said(world):
    for v in ("klm01", "xyz01"):
        world.bad[(v, NL2)] = ("000", 0, 6.0)

    directlook.run()
    _again("NL2")
    directlook.run()
    assert _card("NL2")["level"] == "bad" and _events() == []                                                     # (it still keeps the server from being a stand-in)
