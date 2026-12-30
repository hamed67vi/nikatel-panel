"""Change IP (1.69.436, services/newip.py): the address of a server was changed at its provider - the panel is told, and all that knows the old one follows."""
from __future__ import annotations

from pathlib import Path

import pytest

from nikatel import main
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Server, Tunnel
from nikatel.services import autopilot, dnsprov, failover, newip, nodes, replace

WEB = Path(newip.__file__).resolve().parents[1] / "web"
OLD, NEW = "203.0.113.5", "203.0.113.55"
A, B = {"ssh-ed25519": "AAAA1"}, {"ssh-ed25519": "BBBB2"}


@pytest.fixture
def world(client, monkeypatch):
    with session() as db:
        i, f = Server(name="ni-ir", host=OLD, role="iran", online=False, last_error="no answer", extra={"net": {"level": "bad"}, "abroad_cut": {"since": 1}, "peak": {"v": 5}}), Server(name="NI-DE", host="198.51.100.77", role="foreign", online=True)
        db.add_all([i, f])
        db.flush()
        db.add_all([Tunnel(name="ni-a", type="backhaul", transport="tcpmux", iran_server_id=i.id, foreign_server_id=f.id, state="down", forwarded_ports=[8072], record={"port_mapping": "8072"}),
                    Tunnel(name="ni-b", type="backhaul", transport="tcpmux", iran_server_id=i.id, foreign_server_id=f.id, state="down", forwarded_ports=[1822], record={"port_mapping": "1822"}),
                    Tunnel(name="ni-off", type="backhaul", transport="tcpmux", iran_server_id=i.id, foreign_server_id=f.id, enabled=False, forwarded_ports=[9001], record={"port_mapping": "9001"})])
        db.flush()
        w = type("W", (), {"ir": i.id, "de": f.id})()

    w.login, w.keys, w.recs, w.nodes, w.hosts, w.said, w.dns, w.built, w.client = ("ok", ""), {OLD: A, NEW: A}, [{"id": 1, "fqdn": "tr.example.test", "account": "a", "account_name": "A", "domain": "example.test"}], [], [], [], [], [], client
    get_settings().read_only = False
    monkeypatch.setattr(newip, "_login", lambda node, iran: w.login)
    monkeypatch.setattr(newip, "_keys", lambda host, port: w.keys.get(host, {}))
    w.abroad = True
    monkeypatch.setattr(newip, "_ask", lambda node: (w.keys.get(node.host, {}), w.abroad))
    monkeypatch.setattr(newip, "_nodes_at", lambda ip: (w.nodes if ip != NEW else [], []))
    monkeypatch.setattr(newip, "_sleep", lambda s: None)
    monkeypatch.setattr(nodes, "where", lambda host: {"role": "", "country": ""})
    monkeypatch.setattr(replace, "_hosts_naming", lambda ip: (w.hosts, []))
    monkeypatch.setattr(dnsprov, "accounts", lambda: ["a"])
    monkeypatch.setattr(failover, "_fetch_records", lambda ip: (w.recs, ""))
    monkeypatch.setattr(failover, "_apply_record", lambda r, old, new: w.dns.append((r["fqdn"], old, new)) or {"before": {}})
    monkeypatch.setattr("nikatel.services.facts.sample_server", lambda sid: None)
    monkeypatch.setattr(autopilot, "_start", lambda label, fn, *a, **k: fn(7) or 7)
    monkeypatch.setattr(autopilot, "_say", lambda aid, text, **k: w.said.append((text, k)))

    def rebuild(aid, tid, fresh_link=False, check=True):
        with session() as db:
            w.built.append((db.get(Tunnel, tid).name, db.get(Server, w.ir).host, check))
        return True, ["Tunnel is ready."]

    monkeypatch.setattr(autopilot, "_rebuild_safe", rebuild)
    yield w
    get_settings().read_only = True

    with session() as db:
        for t in db.query(Tunnel).filter(Tunnel.name.like("ni-%")):
            db.delete(t)
        db.flush()
        for s in db.query(Server).filter(Server.id.in_([w.ir, w.de])):
            db.delete(s)


def row(sid):
    with session() as db:
        s = db.get(Server, sid)
        return s.host, s.online, s.last_error, dict(s.extra)


def test_the_identity_of_a_machine():
    text = "# Host 203.0.113.5 found: line 3\n203.0.113.5 ssh-ed25519 AAAA1\n|1|x=|y= ssh-rsa RRR comment\n"
    assert newip.parse_keys(text) == {"ssh-ed25519": "AAAA1", "ssh-rsa": "RRR"} and newip.parse_keys("") == {}
    assert newip.same_machine(A, A) is True and newip.same_machine(A, B) is False
    assert newip.same_machine(A, {}) is None and newip.same_machine(A, {"ssh-rsa": "R"}) is None


def test_the_plan_reads_and_changes_nothing(world):
    p = world.client.post(f"/api/servers/{world.ir}/new-ip/plan", json={"host": NEW}).json()
    assert p["ok"] and [t["name"] for t in p["tunnels"]] == ["ni-a", "ni-b"] and [d["fqdn"] for d in p["dns"]] == ["tr.example.test"] and p["same"] is True
    assert row(world.ir)[0] == OLD and not world.dns and not world.built


@pytest.mark.parametrize("host,word", [(OLD, "already"), ("198.51.100.77", "belongs to the server NI-DE"), ("203.0.113.999", "four numbers"), ("example.test", "four numbers")])
def test_an_address_that_cannot_be_is_refused(world, host, word):
    r = world.client.post(f"/api/servers/{world.ir}/new-ip", json={"host": host})
    assert r.status_code == 400 and word in r.json()["error"] and row(world.ir)[0] == OLD


@pytest.mark.parametrize("login,keys,word", [(("silent", "Connection timed out"), A, "does not answer on SSH"), (("password", "Permission denied (publickey)"), A, "does not accept the panel's key"), (("ok", ""), B, "is another machine")])
def test_a_wrong_or_dead_address_changes_nothing(world, login, keys, word):
    world.login, world.keys[NEW] = login, keys
    r = world.client.post(f"/api/servers/{world.ir}/new-ip", json={"host": NEW})
    assert r.status_code == 400 and word in r.json()["error"]
    assert row(world.ir)[0] == OLD and not world.dns and not world.built


def test_an_address_that_is_open_only_inside_iran_is_said_before_the_change(world):
    world.login, world.abroad = ("jump", ""), False
    p = newip.plan(world.ir, NEW)
    assert p["ok"] and "reaches nothing outside Iran" in p["warnings"][0] and "only from inside Iran" in p["warnings"][1]
    world.abroad = None          # (not known is not said)
    assert not any("outside Iran" in w for w in newip.plan(world.ir, NEW)["warnings"])


def test_what_the_machine_says_about_itself(monkeypatch):
    from nikatel.services import netwatch
    from nikatel.ssh import Node

    a, b = netwatch.ANCHORS[:2]
    loss = {}
    monkeypatch.setattr(newip, "run_script", lambda node, name, *a, **k: "host ssh-rsa RRR\nhost ssh-ed25519 AAAA1\n" if name == "host_keys" else "")
    monkeypatch.setattr(netwatch, "parse_loss", lambda text: loss)
    loss.update({a: {"loss": 100.0}, b: {"loss": 100.0}})
    assert newip._ask(Node(NEW, "root", 22)) == ({"ssh-rsa": "RRR", "ssh-ed25519": "AAAA1"}, False)
    loss[b] = {"loss": 10.0}
    assert newip._ask(Node(NEW, "root", 22))[1] is True
    loss.clear()
    assert newip._ask(Node(NEW, "root", 22))[1] is None


def test_the_new_address_goes_everywhere_once(world):
    r = world.client.post(f"/api/servers/{world.ir}/new-ip", json={"host": NEW})
    assert r.status_code == 200 and r.json()["aid"] == 7
    host, online, err, extra = row(world.ir)
    assert (host, online, err) == (NEW, None, "") and extra == {"peak": {"v": 5}}          # (what was measured on the old address is forgotten)
    assert world.dns == [("tr.example.test", OLD, NEW)]          # (asked by the owner himself: also when the Doctor is not in the mode that moves)
    assert world.built == [("ni-a", NEW, False), ("ni-b", NEW, False)]          # (each once, on the new address, the switched-off one not)
    assert "2 of 2" in world.said[-1][0] and world.said[-1][1] == {"done": True, "ok": True}
    assert [x["fqdn"] for x in failover._state()["dns_log"] if x["id"] == "ip-7:1"] == ["tr.example.test"]          # (it can be put back)


def test_a_dns_record_that_did_not_follow_is_not_called_done(world, monkeypatch):
    monkeypatch.setattr(failover, "_apply_record", lambda *a: (_ for _ in ()).throw(RuntimeError("no")))
    newip.start(world.ir, NEW)
    assert world.said[-1][1]["ok"] is False and "did not follow" in world.said[-1][0] and len(world.built) == 2


def test_a_tunnel_the_doctor_moves_is_left_to_him(world, monkeypatch):
    monkeypatch.setattr(replace, "_in_move", lambda: {"ni-a"})
    newip.start(world.ir, NEW)
    assert [b[0] for b in world.built] == ["ni-b"] and "1 of 1" in world.said[-1][0] and world.said[-1][1]["ok"] is True


def test_the_node_and_the_hosts_of_a_foreign_server_follow(world, monkeypatch):
    from nikatel.services import panels, pg_hosts, pg_nodes

    edits, hosts = [], []
    world.nodes, world.hosts = [{"panel_id": 1, "panel": "P", "id": 4, "name": "DE"}], [{"panel_id": 1, "panel": "P", "id": 9, "remark": "r", "address": ["198.51.100.77", "x.example.test"]}]
    world.keys["198.51.100.77"] = A
    monkeypatch.setattr(panels, "cred_for", lambda pid: {})
    monkeypatch.setattr(pg_nodes, "node_edit", lambda c, i, ch: edits.append((i, ch)))
    monkeypatch.setattr(pg_nodes, "_node_raw", lambda c, i: {"status": "connected"})
    monkeypatch.setattr(pg_hosts, "host_update", lambda c, i, ch: hosts.append((i, ch)))
    newip.start(world.de, NEW)
    assert edits == [(4, {"address": NEW})] and hosts == [(9, {"address": [NEW, "x.example.test"]})] and len(world.built) == 2


def test_the_edit_form_does_the_same_work(world):
    r = world.client.put(f"/api/servers/{world.ir}", json={"name": "ni-ir", "host": NEW, "role": "iran"})
    assert r.status_code == 200 and world.dns and [b[0] for b in world.built] == ["ni-a", "ni-b"]


def test_it_is_in_the_menu():
    lab, js, html = ((WEB / n).read_text(encoding="utf-8") for n in ("lab.js", "newip.js", "index.html"))
    assert 'labIt("Change IP…"' in lab and "window.srvNewIp = " in js and "/new-ip" in js
    assert html.index("/static/newip.js") < html.index("/static/lab.js") and "newip.js" in main._STAMPED
