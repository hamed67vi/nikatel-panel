"""Ways (1.69.338; the owner, 2026-12-06: "a very good method if the Doctor knows it - but I want every method, on every route, both the way there and the way back"): every road to a foreign server in one
ranking - direct (the Iran server dials / the foreign server dials / a kernel link) and in two pieces through every clean foreign server."""
import subprocess

import pytest
from sqlalchemy import select

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server, Tunnel
from nikatel.services import knowledge, onward, reserveports, ways
from nikatel.services import settings as st


def test_the_question_asked_of_a_middle_server():
    assert ways.parse_ask("ASK 1820 ok=1 ms=103\nnoise\nASK 8680 ok=0 ms=-1\n") == {1820: 103, 8680: None}
    assert ways.parse_ask("") == {}
    text, rules = ssh.SCRIPTS["onward_ask"]
    assert set(rules) == {"HOST", "PORTS"} and "ASK $p ok=1 ms=$b" in text and "/dev/tcp/$h/$p" in text and "rm " not in text and "systemctl" not in text          # a question changes nothing
    assert subprocess.run(["bash", "-n"], input=text.replace("@HOST@", "198.51.100.9").replace("@PORTS@", "1820 8680"), text=True, capture_output=True, check=False).returncode == 0


def test_what_a_way_in_two_pieces_is_worth():
    assert ways.chain_value(88, 100) == 88 - ways.PIECE_COST - 100 / ways.MS_PER_POINT == 80.0
    assert ways.chain_value(88, 5000) == 88 - ways.PIECE_COST - ways.MS_CAP          # a far second piece costs a bounded number of points
    assert ways.chain_value(2, 300) == 0.0


def test_the_ports_a_way_must_carry():
    live = [{"name": "far-ir1", "forwarded": [1840, 11444], "record": {"port_mapping": "1840:1820,11444:8680"}}, {"name": "far-ir1-sb", "forwarded": [21840], "record": {"port_mapping": "21840:1820"}},
            {"name": "far-ir2", "forwarded": [443, 1840], "record": {}}]
    assert ways.pairs_text(live) == "443:443,1840:1820,11444:8680"          # the standby's own ports are not carried; a users' port counts once
    assert ways.pairs_text([]) == ""


def _d(iran, rank, kind="bp:wss", dial="foreign", lat=175.0, **more):
    return {"iran_id": int(iran[2:]), "iran": iran, "kind": kind, "dial": dial, "rank": rank, "latency_ms": lat, **more}


def test_every_way_in_one_ranking():
    direct = [_d("ir1", 71, carries=True), _d("ir2", 34, kind="ipip:tcpmux", dial="")]
    chains = [dict(_d("ir3", 88, lat=90.0), via_id=5, via="mid", ms2=100), dict(_d("ir3", 86, lat=95.0), via_id=6, via="mid2", ms2=400), dict(_d("ir1", 74.0, lat=60.0), via_id=5, via="mid", ms2=0)]
    got = ways.rank(direct, chains)
    assert [(w["how"], w["iran"], w.get("via"), w["value"]) for w in got] == [("chain", "ir3", "mid", 80.0), ("direct", "ir1", None, 71.0), ("chain", "ir1", "mid", 71.0), ("chain", "ir3", "mid2", 68.0), ("direct", "ir2", None, 34.0)]
    assert got[0]["ms"] == 190.0 and got[1]["ms"] == 175.0          # the delay of the whole road
    assert ways.pick(got)["via"] == "mid" and ways.pick(got, via_id=6)["via"] == "mid2" and ways.pick(got, iran_id=got[1]["iran_id"])["iran"] == "ir1" and ways.pick(got, via_id=99) is None
    assert ways.pick(ways.rank(direct, [])) is None


def test_what_the_owner_is_told():
    direct = [_d("ir1", 68, carries=True)]
    chain = dict(_d("ir3", 88, lat=90.0), via_id=5, via="mid", ms2=100, built="")
    head, text = ways.tell("far", ways.rank(direct, [chain]))
    assert head == "chain:ir3:mid:0|direct:ir1::0"
    assert text.startswith("Ways: every road the Doctor knows to far today, the best first: (1) ir3 → mid → far in two pieces (bp:wss, the foreign server dials, then plain TCP +100 ms; worth 80)")
    assert "(2) ir1 → far direct (bp:wss, the foreign server dials; worth 68, carries it now)" in text and "is better than what carries far now: POST /api/onward/chain builds it" in text and "by itself" in text

    head2, text2 = ways.tell("far", ways.rank(direct, [dict(chain, built="mid-ir3")]))
    assert head2 != head and "built: mid-ir3" in text2 and "POST /api/onward/chain" not in text2          # it is built: nothing is advised

    _h, text3 = ways.tell("far", ways.rank([_d("ir1", 75, carries=True)], [chain]))
    assert "POST /api/onward/chain" not in text3          # five points are not a reason to touch anything

    head4, text4 = ways.tell("far", [])
    assert head4 == "" and "knows no road to far today besides the tunnel that carries it" in text4


# ------------------------------------------------------------------ with servers
def _world():
    with session() as db:
        rows = [Server(name="ir1", host="203.0.113.11", role="iran", online=True), Server(name="ir2", host="203.0.113.12", role="iran", online=True),
                Server(name="mid", host="198.51.100.5", role="foreign", online=True), Server(name="mid2", host="198.51.100.6", role="foreign", online=True),
                Server(name="shut", host="198.51.100.7", role="foreign", online=True, extra={"iran_filter": {"level": "blocked"}}),
                Server(name="far", host="198.51.100.9", role="foreign", online=True, extra={"iran_filter": {"level": "filtered"}})]
        db.add_all(rows)
        db.flush()
        ids = {r.name: r.id for r in rows}
        db.add(Tunnel(name="far-ir1", type="backpack", transport="wss", iran_server_id=ids["ir1"], foreign_server_id=ids["far"], state="up", forwarded_ports=[1840, 11444], record={"port_mapping": "1840:1820,11444:8680"}))
        return ids


def _fake(monkeypatch, ids, known, silent=()):
    """`known`: {(Iran name, foreign name): (kind, rank, latency)} - what the Doctor's memory holds; `silent`: the middle servers the far server does not answer."""
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(ways.jobs, "stopping", lambda: False)
    names = {v: k for k, v in ids.items()}
    hosts = {"198.51.100.5": "mid", "198.51.100.6": "mid2", "198.51.100.7": "shut"}
    asked = []
    monkeypatch.setattr(knowledge, "_doc", lambda: {"pairs": {knowledge.pair_key(ids[i], ids[f]): {"is": (i, f)} for i, f in known}})
    monkeypatch.setattr(knowledge, "ranked", lambda pair, now, include_poor=False: [{"kind": k, "rank": r, "score": r, "latency_ms": lat, "measure": "full", "at": now - 60} for k, r, lat in [known[pair["is"]]]] if pair else [])

    def script(node, name, params=None, timeout=0):
        assert name == "onward_ask" and params["HOST"] == "198.51.100.9"
        asked.append((hosts[node.host], params["PORTS"]))
        return "".join(f"ASK {p} ok={0 if hosts[node.host] in silent else 1} ms={-1 if hosts[node.host] in silent else 99}\n" for p in params["PORTS"].split())

    def action(node, name, params=None, timeout=0):
        assert name == "onward_on"
        return f"ONWARD_ON {params['PORT']} {params['HOST']}:{params['TPORT']} changed=1 reach=1"

    from nikatel.services import license

    monkeypatch.setattr(license, "tunnel_kind_allowed", lambda kind: True)
    monkeypatch.setattr(ways, "run_script", script)
    monkeypatch.setattr(onward, "run_action", action)
    monkeypatch.setattr(reserveports, "apply", lambda node, ports, runner=None: None)
    return asked, names


def _events():
    with session() as db:
        return [e.text for e in db.scalars(select(Event).where(Event.text.like("Ways:%")).order_by(Event.id))]


KNOWN = {("ir1", "far"): ("bp:wss", 68.0, 175.0), ("ir2", "mid"): ("bp:wss", 88.0, 90.0), ("ir2", "mid2"): ("bp:tcpmux", 80.0, 95.0), ("ir1", "mid"): ("tcpmux", 60.0, 80.0), ("ir2", "shut"): ("bp:wss", 95.0, 50.0)}


def test_the_ranking_asks_the_clean_middle_servers_and_knows_who_dials(monkeypatch):
    ids = _world()
    asked, _n = _fake(monkeypatch, ids, KNOWN, silent={"mid2"})
    res = ways.look(ids["far"])
    assert sorted(asked) == [("mid", "1820 8680"), ("mid2", "1820 8680")]          # the far server's own service ports; a middle server that is itself shut in Iran is not asked
    assert res["ports"] == "1840:1820,11444:8680" and res["to"] == "far"
    assert [(w["how"], w["iran"], w.get("via"), w["kind"], w["dial"], w["value"]) for w in res["ways"]] == [
        ("chain", "ir2", "mid", "bp:wss", "foreign", ways.chain_value(88, 99)), ("direct", "ir1", None, "bp:wss", "foreign", 68.0), ("chain", "ir1", "mid", "tcpmux", knowledge.dial_side("tcpmux"), ways.chain_value(60, 99))]
    assert res["ways"][1]["carries"] is True and res["ways"][0]["built"] == ""
    assert res["asked"] == [{"via_id": ids["mid"], "via": "mid", "answers": True, "ms": 99}, {"via_id": ids["mid2"], "via": "mid2", "answers": False, "ms": None}]
    assert [w["iran"] for w in ways.look(ids["far"], ids["ir1"])["ways"]] == ["ir1", "ir1"]          # one Iran server only

    for bad in (ids["ir1"], 999):
        with pytest.raises(ValueError):
            ways.look(bad)


def test_the_best_way_in_pieces_gets_its_route_and_is_not_built_twice(monkeypatch):
    ids = _world()
    _fake(monkeypatch, ids, KNOWN)
    lo = onward.BAND[0]
    p = ways.plan(ids["far"])
    assert (p["way"]["iran"], p["way"]["via"]) == ("ir2", "mid") and p["ports"] == "1840:1820,11444:8680" and p["tunnel_ports"] == f"1840:{lo},11444:{lo + 1}"
    assert list(st.get("onward")["routes"]) == [f"{ids['mid']}:{ids['far']}"]
    assert ways.plan(ids["far"], via_id=ids["mid2"], ports="8443:8680")["tunnel_ports"] == f"8443:{lo}"          # a named middle server, named ports

    with session() as db:
        db.add(Tunnel(name="mid-ir2", type="backpack", transport="wss", iran_server_id=ids["ir2"], foreign_server_id=ids["mid"], state="up", forwarded_ports=[1840, 11444], record={"port_mapping": f"1840:{lo},11444:{lo + 1}"}))

    assert ways.look(ids["far"])["ways"][0]["built"] == "mid-ir2"

    with pytest.raises(ValueError) as e:
        ways.plan(ids["far"])

    assert "built already: mid-ir2" in str(e.value)

    with pytest.raises(ValueError) as e:
        ways.plan(ids["far"], via_id=ids["shut"])

    assert "knows no road in two pieces to far" in str(e.value)


def test_the_job_tells_the_ranking_once_and_again_when_its_head_changes(monkeypatch):
    ids = _world()
    _fake(monkeypatch, ids, KNOWN)
    from nikatel.services import autopilot

    monkeypatch.setattr(autopilot, "repairing_names", lambda: set())
    monkeypatch.setattr(autopilot, "quiet_now", lambda: False)
    ways.run()
    assert len(_events()) == 1 and "(1) ir2 → mid → far in two pieces" in _events()[0] and "POST /api/onward/chain builds it" in _events()[0]
    ways.run()
    assert len(_events()) == 1                                  # one look a day
    seen = st.get("ways")["seen"]
    st.put("ways", {"seen": {k: {**v, "at": 0} for k, v in seen.items()}})
    ways.run()
    assert len(_events()) == 1                                  # the same head: not told again
    _fake(monkeypatch, ids, KNOWN, silent={"mid"})
    st.put("ways", {"seen": {k: {**v, "at": 0} for k, v in st.get("ways")["seen"].items()}})
    ways.run()
    assert len(_events()) == 2 and "(1) ir2 → mid2 → far in two pieces" in _events()[1]

    monkeypatch.setattr(get_settings(), "read_only", True)
    st.put("ways", {"seen": {k: {**v, "at": 0} for k, v in st.get("ways")["seen"].items()}})
    ways.run()
    assert len(_events()) == 2


def test_the_api(client, monkeypatch):
    ids = _world()
    _fake(monkeypatch, ids, KNOWN)
    j = client.get(f"/api/onward/ways?to_id={ids['far']}").json()
    assert j["ok"] is True and j["ways"][0]["via"] == "mid" and j["ports"] == "1840:1820,11444:8680"
    assert client.get(f"/api/onward/ways?to_id={ids['ir1']}").status_code == 400
    from nikatel.api import tunnels as tunnels_api

    built = []
    monkeypatch.setattr(tunnels_api, "build", lambda body: built.append(body) or {"ok": True, "id": 7, "kind": "backpack", "transport": "wss"})
    r = client.post("/api/onward/chain", json={"to_id": ids["far"]})
    assert r.status_code == 202 and r.json()["id"] == 7 and r.json()["way"]["via"] == "mid" and r.json()["tunnel_ports"] == f"1840:{onward.BAND[0]},11444:{onward.BAND[0] + 1}"
    assert (built[0].iran_id, built[0].foreign_id, built[0].ports, built[0].kind) == (ids["ir2"], ids["mid"], r.json()["tunnel_ports"], "auto")
    assert client.post("/api/onward/chain", json={"to_id": ids["far"], "via_id": ids["shut"]}).status_code == 400
    monkeypatch.setattr(get_settings(), "read_only", True)
    assert client.post("/api/onward/chain", json={"to_id": ids["far"]}).status_code == 403
