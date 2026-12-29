"""The gaming DNS, the panel's side (1.69.373; the owner, 2026-12-22: "build it, and build a management page for it in the monitor panel too").
Tested: the pure pieces (names, the other end of a link, what a read says, registrations into customers, the document of a node), a node put on a pair of servers, what the job takes in and writes,
the customers, the API, the reviewed actions and the page."""
import base64
import hashlib
import json
import re
from pathlib import Path

import pytest

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Event, Server
from nikatel.services import gamedns as gd
from nikatel.services import settings as st

WEB = Path(__file__).resolve().parents[1] / "nikatel" / "web"
NOW = 1_800_000_000


# ------------------------------------------------------------------ pure
def test_names_are_kept_clean_and_a_thing_that_is_no_name_is_refused():
    assert gd.clean_names([" Game.Example. ", "*.play.example", "game.example"]) == ["game.example", "play.example"]

    for bad in ("example", "192.0.2.1/x", "a b.example", "-x.example", ""):
        with pytest.raises(ValueError):
            gd.clean_names([bad])


def test_the_other_end_of_a_link_of_two():
    assert gd.peer_of("10.1.2.5/30") == "10.1.2.6" and gd.peer_of("10.1.2.6/30") == "10.1.2.5" and gd.peer_of("10.1.2.4/31") == "10.1.2.5"
    assert gd.peer_of("10.1.2.5/24") == "" and gd.peer_of("nonsense") == ""


def test_what_a_read_of_a_server_says():
    lines = ["GDNS_ACTIVE active inactive", 'GDNS_STATS {"rev": "abc", "queries": 12, "by_customer": {"3": 500}}', 'GDNS_REG {"t": 10.5, "id": 3, "ip": "8.8.4.4"}', "GDNS_REG {broken", 'GDNS_REG {"t": 11, "id": 3, "ip": "10.0.0.1"}',
                      "GDNS_LINK de-ir1 10.1.2.5/30 203.0.113.9", "GDNS_END"]
    look = gd.parse_look("\n".join(lines))
    assert look["node"] == "active" and look["exit"] == "inactive" and look["stats"]["queries"] == 12 and look["whole"]
    assert look["regs"] == [{"t": 10.5, "id": 3, "ip": "8.8.4.4"}]          # a private address or a broken line is never taken in
    assert look["links"] == [{"name": "de-ir1", "addr": "10.1.2.5/30", "peer": "203.0.113.9"}]
    assert gd.parse_look("GDNS_ACTIVE active")["whole"] is False
    far = gd.parse_look('GDNS_REG {"t": 99999999999, "id": 3, "ip": "8.8.4.4"}\nGDNS_REG {"t": Infinity, "id": 3, "ip": "8.8.4.4"}\nGDNS_STATS [1, 2]')
    assert far["regs"] == [] and far["stats"] == {}          # a moment far ahead would hold back every later registration of that node


def test_registrations_go_into_the_customers_as_the_node_itself_let_them_in():
    cs = [{"id": 1, "max": 2, "ips": ["8.8.4.4"]}, {"id": 2, "max": 1, "ips": ["1.1.1.1"]}]
    assert gd.apply_regs(cs, [{"t": 2, "id": 1, "ip": "9.9.9.9"}, {"t": 1, "id": 1, "ip": "8.8.8.8"}, {"t": 3, "id": 9, "ip": "4.4.4.4"}]) is True
    assert cs[0]["ips"] == ["8.8.8.8", "9.9.9.9"]                                                   # oldest first, the newest two kept; an unknown customer is nobody
    assert gd.apply_regs(cs, [{"t": 4, "id": 2, "ip": "9.9.9.9"}]) is True and cs[0]["ips"] == ["8.8.8.8", "9.9.9.9"] and cs[1]["ips"] == ["9.9.9.9"]          # (1.69.426) an address may stand with two customers: nobody loses his
    cs[0]["ips"] = ["8.8.8.8"]
    assert gd.apply_regs(cs, [{"t": 5, "id": 2, "ip": "9.9.9.9"}]) is False                       # the same again changes nothing
    assert gd.apply_regs(cs, [{"t": 6, "id": 1, "ip": "9.9.9.9", "del": 1}]) is False and cs[1]["ips"] == ["9.9.9.9"]          # nobody takes away the address of another
    assert gd.apply_regs(cs, [{"t": 8, "id": 2, "ip": "8.8.4.4"}, {"t": 7, "id": 2, "ip": "9.9.9.9", "del": 1}]) is True and cs[1]["ips"] == ["8.8.4.4"]          # taken away, then another one registered
    assert gd.apply_regs(cs, [{"t": 9, "id": 2, "ip": "8.8.4.4", "del": 1}]) is True and cs[1]["ips"] == [] and gd.apply_regs(cs, [{"t": 10, "id": 2, "ip": "8.8.4.4", "del": 1}]) is False
    look = gd.parse_look('GDNS_REG {"t": 10.5, "id": 3, "ip": "8.8.4.4", "del": 1}\nGDNS_REG {"t": 11, "id": 3, "ip": "8.8.4.4"}')
    assert look["regs"] == [{"t": 10.5, "id": 3, "ip": "8.8.4.4", "del": 1}, {"t": 11.0, "id": 3, "ip": "8.8.4.4"}]


def test_the_document_of_a_node_carries_hashes_not_keys_and_its_revision_follows_its_content():
    c = gd.conf({"on": True, "nodes": [{"server_id": 5, "self": "198.51.100.1", "exit_inner": "10.1.2.6"}, {"server_id": 6, "self": "198.51.100.2"}], "names": ["game.example"], "direct": ["dl.game.example"],
                 "customers": [{"id": 1, "name": "A", "key": "secret-key", "max": 2, "until": 0, "ips": ["8.8.8.8", "10.0.0.1"]}], "seen": {"5": 7.5}})
    doc = gd.node_state(c, c["nodes"][0], "8.8.4.4")
    assert "secret-key" not in json.dumps(doc) and doc["customers"][0]["key"] == hashlib.sha256(b"secret-key").hexdigest()[:32] and set(doc["customers"][0]) == {"id", "key", "max", "until", "ips"}
    assert doc["customers"][0]["ips"] == ["8.8.8.8"] and doc["dns"] == ["198.51.100.1", "198.51.100.2"] and doc["exits"] == [["10.1.2.6", gd.EXIT_PORT]] and doc["always"] == ["8.8.4.4"] and doc["reg_seen"] == 7.5
    assert gd.node_state(c, c["nodes"][0], "8.8.4.4")["rev"] == doc["rev"] and len(doc["rev"]) == 16
    c["customers"][0]["ips"].append("9.9.9.9")
    assert gd.node_state(c, c["nodes"][0], "8.8.4.4")["rev"] != doc["rev"]
    c["on"] = False
    assert gd.node_state(c, c["nodes"][0], "8.8.4.4")["customers"] == []          # switched off: nobody is let in, the names and the rest stay


def test_one_exit_serves_every_node_that_leaves_through_it():
    c = gd.conf({"nodes": [{"server_id": 5, "exit_server_id": 9, "inner": "10.1.2.5", "exit_inner": "10.1.2.6"}, {"server_id": 6, "exit_server_id": 9, "inner": "10.3.4.1", "exit_inner": "10.3.4.2"},
                           {"server_id": 7, "exit_server_id": 8, "inner": "10.9.9.1", "exit_inner": "10.9.9.2"}]})
    assert gd.exit_conf(c, 9) == {"listen": [["10.1.2.6", gd.EXIT_PORT], ["10.3.4.2", gd.EXIT_PORT]], "from": ["10.1.2.5", "10.3.4.1"]}
    assert gd.exit_conf(c, 4) == {"listen": [], "from": []}


# ------------------------------------------------------------------ a world of two servers
def _world(monkeypatch):
    """An Iran server with a link to a foreign one; every write and read recorded instead of sent."""
    from nikatel import jobs

    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(jobs, "stopping", lambda: False)
    monkeypatch.setattr(gd, "_now", lambda: NOW)
    monkeypatch.setattr(gd, "public_v4", lambda ip: str(ip).count(".") == 3 and not str(ip).startswith("10."))          # (the documentation addresses of the tests are not "global")
    monkeypatch.setattr(gd, "_panel_ip", lambda: "203.0.113.200")
    gd._MEM.update(nodes={}, failing=set(), used={}, acme={}, cert={}, tls=(None, {}), use=("mem", {}))
    monkeypatch.setattr(gd, "_use_path", lambda: Path("mem"))          # (the use of the customers stays in memory: no test writes a file for it)
    monkeypatch.setattr(gd, "_use_save", lambda: None)
    w: dict = {"wrote": [], "units": [], "removed": [], "stats": {}, "regs": [], "links": ["GDNS_LINK de-ir1 10.1.2.5/30 203.0.113.9"], "active": "active", "fail": []}

    def run_action(node, name, params=None, timeout=90):
        if w["fail"]:
            raise ssh.SSHError(w["fail"][0])

        for key, rule in ssh.ACTIONS[name][1].items():
            assert re.fullmatch(rule, params[key]), (name, key)

        if name == "gdns_put":
            w["wrote"].append((node.host, params["FILE"], base64.b64decode(params["B64"])))

            if params["FILE"] == "state.json":
                w["stats"]["rev"] = json.loads(w["wrote"][-1][2])["rev"]          # the node reads its document within two seconds

            if params["FILE"] == "tls.pem":
                w["stats"]["tls"] = hashlib.sha256(w["wrote"][-1][2]).hexdigest()[:16]

            return f"WROTE {params['FILE']}\n"

        if name == "gdns_unit":
            w["units"].append((node.host, params["ROLE"]))
            return f"GDNS_UNIT {params['ROLE']} active\n"

        assert name == "gdns_remove"
        w["removed"].append((node.host, params["ROLE"]))
        return f"GDNS_REMOVED {params['ROLE']}\n"

    def run_script(node, name, params=None, timeout=40):
        assert name == "gdns_look" and name in ssh.SCRIPTS

        if w["fail"]:
            raise ssh.SSHError(w["fail"][0])

        return "\n".join([f"GDNS_ACTIVE {w['active']} unknown", "GDNS_STATS " + json.dumps(w["stats"]), *("GDNS_REG " + json.dumps(r) for r in w["regs"]), *w["links"], "GDNS_END"])

    monkeypatch.setattr(gd, "run_action", run_action)
    monkeypatch.setattr(gd, "run_script", run_script)

    with session() as db:
        ir, ex = Server(name="ir1", host="203.0.113.5", role="iran", online=True, enabled=True), Server(name="de1", host="203.0.113.9", role="foreign", online=True, enabled=True)
        db.add_all([ir, ex])
        db.flush()
        w.update(ir=ir.id, ex=ex.id)

    return w


def test_nothing_runs_until_a_node_is_added(monkeypatch):
    w = _world(monkeypatch)
    gd.run()
    assert w["wrote"] == [] and gd.state()["nodes"] == [] and gd.state()["on"] is True


def test_a_node_is_an_iran_server_and_a_foreign_server_it_has_a_link_to(monkeypatch):
    w = _world(monkeypatch)

    with pytest.raises(ValueError, match="Iran server"):
        gd.add_node(w["ex"], w["ir"])

    w["links"] = ["GDNS_LINK fr-ir1 10.7.7.1/30 203.0.113.77"]

    with pytest.raises(ValueError, match="no link"):
        gd.add_node(w["ir"], w["ex"])

    assert w["wrote"] == [] and st.get("gamedns")["nodes"] == []
    w["links"] = ["GDNS_LINK de-ir1 10.1.2.5/30 203.0.113.9"]
    s = gd.add_node(w["ir"], w["ex"])
    assert [(h, f) for h, f, _ in w["wrote"]] == [("203.0.113.9", "node.py"), ("203.0.113.9", "exit.json"), ("203.0.113.5", "node.py"), ("203.0.113.5", "page.html"), ("203.0.113.5", "state.json")]
    assert w["units"] == [("203.0.113.9", "exit"), ("203.0.113.5", "node")]          # the exit first: a node never points at nothing
    assert json.loads(w["wrote"][1][2]) == {"listen": [["10.1.2.6", gd.EXIT_PORT]], "from": ["10.1.2.5"]}
    doc = json.loads(w["wrote"][4][2])
    assert doc["self"] == "203.0.113.5" and doc["exits"] == [["10.1.2.6", gd.EXIT_PORT]] and doc["names"] == gd.DEFAULT_NAMES and doc["direct"] == gd.DEFAULT_DIRECT and doc["always"] == ["203.0.113.200"]
    assert w["wrote"][0][2] == gd.CODE.read_bytes() and w["wrote"][3][2] == gd.page_bytes()
    assert s["dns"] == ["203.0.113.5"] and s["nodes"][0]["server"] == "ir1" and s["nodes"][0]["exit"] == "de1"

    with session() as db:
        assert any("gaming DNS runs on ir1" in e.text for e in db.query(Event))


def test_the_job_takes_in_what_was_registered_and_writes_only_a_changed_document(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    cust = gd.add_customer("Ali", days=30, max_ips=2)
    assert cust["link"] == "http://203.0.113.5/k/" + cust["key"] and cust["until"] == NOW + 30 * 86400 and len(cust["key"]) >= 20
    del w["wrote"][:]
    gd.run()
    assert [(h, f) for h, f, _ in w["wrote"]] == [("203.0.113.5", "state.json")]          # the new customer goes to the node
    del w["wrote"][:]
    gd.run()
    assert w["wrote"] == []                                                              # the node has the current document: nothing is written
    w["regs"] = [{"t": NOW + 1.5, "id": cust["id"], "ip": "198.51.100.40"}]
    w["stats"]["by_customer"] = {str(cust["id"]): 4000}
    gd.run()
    c = st.get("gamedns")
    assert c["customers"][0]["ips"] == ["198.51.100.40"] and c["seen"][str(w["ir"])] == NOW + 1.5 and c["customers"][0]["used"] == 4000
    doc = json.loads(w["wrote"][-1][2])
    assert doc["customers"][0]["ips"] == ["198.51.100.40"] and doc["reg_seen"] == NOW + 1.5          # the node may forget what the panel has taken in
    del w["wrote"][:]
    w["stats"]["by_customer"] = {str(cust["id"]): 1000}                                  # the service started again and counts from zero
    gd.run()
    assert st.get("gamedns")["customers"][0]["used"] == 5000 and st.get("gamedns")["customers"][0]["ips"] == ["198.51.100.40"]          # (the same registration is not taken in twice)


def test_a_node_that_fails_is_told_once_and_once_when_it_is_well(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    w["active"] = "failed"
    gd.run()
    gd.run()
    w["active"] = "active"
    gd.run()

    with session() as db:
        texts = [e.text for e in db.query(Event) if "Gaming DNS on ir1" in e.text]

    assert len(texts) == 2 and "the service is failed" in texts[0] and "well again" in texts[1]
    w["links"] = []
    gd.run()
    assert "link to the exit is gone" in gd.state()["nodes"][0]["error"]


def test_a_new_version_of_the_panel_puts_the_program_on_the_node_again(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    del w["wrote"][:], w["units"][:]
    gd.run()
    assert not [f for _, f, _ in w["wrote"] if f == "node.py"]
    monkeypatch.setattr(gd, "code_rev", lambda: "another-revision")
    gd.run()
    assert [f for _, f, _ in w["wrote"]] == ["node.py", "exit.json", "node.py", "page.html", "state.json"] and w["units"] == [("203.0.113.9", "exit"), ("203.0.113.5", "node")]
    del w["wrote"][:]
    gd.run()
    assert w["wrote"] == []


def test_a_customer_is_renewed_switched_off_given_a_new_link_and_removed(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    a, b = gd.add_customer("A", days=10), gd.add_customer("B", days=0, max_ips=3)
    assert b["until"] == 0 and b["id"] == a["id"] + 1
    assert gd.edit_customer(a["id"], add_days=30)["until"] == NOW + 40 * 86400          # a renewal counts from the end of what he has
    gd.edit_customer(a["id"], until=NOW - 5)
    assert gd.edit_customer(a["id"], add_days=30)["until"] == NOW + 30 * 86400          # ... or from now when it ran out
    assert gd.edit_customer(b["id"], ips=["198.51.100.1", "198.51.100.2"])["ips"] == ["198.51.100.1", "198.51.100.2"]

    assert gd.edit_customer(a["id"], ips=["198.51.100.1"])["ips"] == ["198.51.100.1"]          # (1.69.426) an address another customer holds may be given by hand too
    gd.edit_customer(a["id"], ips=[])

    with pytest.raises(ValueError, match="not a public"):
        gd.edit_customer(a["id"], ips=["10.0.0.1"])

    assert gd.edit_customer(b["id"], max_ips=1)["ips"] == ["198.51.100.2"]              # fewer addresses: the newest stay
    new = gd.edit_customer(a["id"], new_key=True)
    assert new["key"] != a["key"] and new["link"].endswith(new["key"])
    assert [c["live"] for c in gd.state()["customers"]] == [True, True]
    gd.edit_customer(a["id"], off=True)
    gd.configure(on=True)
    assert [c["live"] for c in gd.state()["customers"]] == [False, True]
    gd.configure(on=False)
    assert [c["live"] for c in gd.state()["customers"]] == [False, False]
    assert [c["name"] for c in gd.remove_customer(a["id"])["customers"]] == ["B"]

    with pytest.raises(ValueError):
        gd.remove_customer(a["id"])


def test_one_odd_node_does_not_stop_the_job_and_use_is_not_counted_twice_after_a_restart(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    cust = gd.add_customer("Ali")
    w["stats"]["by_customer"] = {str(cust["id"]): 9000}
    gd._MEM["used"].clear()                                                              # the panel has just started: what the node counted until now is the line to count from
    gd.run()
    assert st.get("gamedns")["customers"][0]["used"] == 0
    w["stats"]["by_customer"] = {str(cust["id"]): 9500, "x": "nonsense", "7": None}
    gd.run()
    assert st.get("gamedns")["customers"][0]["used"] == 500
    w["stats"]["by_customer"] = ["not", "a", "dict"]
    gd.run()                                                                             # (nothing thrown)
    assert gd.state()["nodes"][0]["active"] is True


def test_a_document_that_is_too_long_is_refused_in_words_and_a_dead_node_can_still_be_removed(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])

    with pytest.raises(ValueError, match="more than"):
        gd._doc({"names": ["x" * 60 + ".example"] * 3000})

    w["fail"].append("the server is gone")
    assert gd.remove_node(w["ir"])["nodes"] == []


def test_removing_a_node_takes_it_off_both_servers(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    s = gd.remove_node(w["ir"])
    assert w["removed"] == [("203.0.113.5", "node"), ("203.0.113.9", "exit")] and s["nodes"] == [] and s["dns"] == []

    with pytest.raises(ValueError):
        gd.remove_node(w["ir"])


# ------------------------------------------------------------------ what the shop bot sold
def test_what_the_bot_sold_becomes_customers_and_the_bot_stays_their_master():
    c = gd.conf({"customers": [{"id": 1, "name": "by hand", "key": "k" * 20, "max": 1, "until": 0, "ips": ["8.8.8.8"]}], "next_id": 2})
    rows = [{"userid": "5445", "skey": "a" * 24, "until_ts": "1800100000", "max_ips": "2", "off": "0"}, {"userid": "x", "skey": "b" * 24, "until_ts": "1", "max_ips": "1", "off": "0"},
            {"userid": "777", "skey": "short", "until_ts": "1", "max_ips": "1", "off": "0"}, {"userid": "888", "skey": "c" * 24, "until_ts": "soon", "max_ips": "1", "off": "0"}]
    assert gd.merge_bot(c, rows, NOW) is True
    assert [x["name"] for x in c["customers"]] == ["by hand", "bot 5445"] and c["next_id"] == 3          # a row that is not well formed is passed over
    b = c["customers"][1]
    assert b["key"] == "a" * 24 and b["until"] == 1800100000 and b["max"] == 2 and b["off"] is False and b["bot_uid"] == "5445" and b["id"] == 2
    assert gd.merge_bot(c, rows, NOW) is False                                                       # the same again changes nothing
    b["ips"] = ["9.9.9.9", "1.1.1.1"]
    b["until"] = 5                                                                                   # a change made in the panel ...
    rows[0].update(until_ts="1800200000", max_ips="1")
    assert gd.merge_bot(c, rows, NOW) is True and b["until"] == 1800200000 and b["ips"] == ["1.1.1.1"]          # ... is put back: a renewal in the bot; fewer addresses keep the newest
    assert gd.merge_bot(c, [], NOW) is True and b["off"] is True and len(c["customers"]) == 2 and c["customers"][0].get("off") is None          # his row is gone: switched off, not removed; a customer made by hand is never touched
    assert gd.merge_bot(c, rows, NOW) is True and b["off"] is False


def test_the_job_reads_the_bot_only_when_switched_on_and_a_failed_read_changes_nothing(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    asked, fail = [], []

    def query(sql):
        asked.append(sql)

        if fail:
            raise RuntimeError("ERROR 1146: Table gdns_subs does not exist")

        return [{"userid": "5445", "skey": "a" * 24, "until_ts": str(NOW + 86400), "max_ips": "1", "off": "0"}]

    monkeypatch.setattr(gd.shopbot, "query", query)
    gd.run()
    assert asked == [] and gd.state()["bot"] is False                                                # off until the owner switches it on
    gd.configure(bot=True)
    del w["wrote"][:]
    gd.run()
    assert asked == [gd.BOT_SQL] and asked[0].startswith("SELECT ") and "LIMIT" in asked[0]
    s = gd.state()
    assert [x["name"] for x in s["customers"]] == ["bot 5445"] and s["customers"][0]["live"] and s["customers"][0]["link"].endswith("/k/" + "a" * 24) and s["bot_rows"] == 1 and s["bot_error"] == ""
    assert json.loads(w["wrote"][-1][2])["customers"][0]["key"] == hashlib.sha256(b"a" * 24).hexdigest()[:32]          # and the node has him in the same round
    fail.append(1)
    gd.run()
    s = gd.state()
    assert "gdns_subs" in s["bot_error"] and [x["off"] for x in s["customers"]] == [False]          # a read that failed switches nobody off


# ------------------------------------------------------------------ the API, the actions, the page
def test_the_api_adds_a_node_and_a_customer_and_says_no_in_plain_words(client, monkeypatch):
    w = _world(monkeypatch)
    assert client.get("/api/gamedns").json()["nodes"] == []
    assert client.post("/api/gamedns/nodes", json={"server_id": w["ex"], "exit_server_id": w["ir"]}).status_code == 400
    r = client.post("/api/gamedns/nodes", json={"server_id": w["ir"], "exit_server_id": w["ex"]}).json()
    assert r["ok"] and r["dns"] == ["203.0.113.5"]
    cu = client.post("/api/gamedns/customers", json={"name": "Sara", "days": 30, "max_ips": 2}).json()["customer"]
    assert cu["link"].startswith("http://203.0.113.5/k/") and cu["max"] == 2
    assert client.put(f"/api/gamedns/customers/{cu['id']}", json={"add_days": 30}).json()["customer"]["until"] == NOW + 60 * 86400
    assert client.put("/api/gamedns/customers/999", json={"off": True}).status_code == 400
    assert client.put("/api/gamedns", json={"names": ["not a name"]}).status_code == 400
    r = client.put("/api/gamedns", json={"names": ["Game.Example", "*.play.example"], "direct": ["dl.game.example"], "on": False}).json()
    assert r["names"] == ["game.example", "play.example"] and r["direct"] == ["dl.game.example"] and r["on"] is False
    assert client.put("/api/gamedns", json={"bot": True}).json()["bot"] is True and client.put("/api/gamedns", json={"on": True}).json()["bot"] is True
    w["fail"].append("the server does not answer")
    assert client.post("/api/gamedns/nodes", json={"server_id": w["ir"], "exit_server_id": w["ex"]}).status_code == 502
    del w["fail"][:]
    assert client.delete(f"/api/gamedns/customers/{cu['id']}").json()["customers"] == []
    assert client.delete(f"/api/gamedns/nodes/{w['ir']}").json()["nodes"] == []
    monkeypatch.setattr(get_settings(), "read_only", True)
    assert client.put("/api/gamedns", json={"on": True}).status_code == 403


def test_the_actions_write_four_files_only_and_the_read_changes_nothing():
    rule = ssh.ACTIONS["gdns_put"][1]["FILE"]
    assert all(re.fullmatch(rule, f) for f in ("node.py", "page.html", "state.json", "exit.json"))
    assert not any(re.fullmatch(rule, f) for f in ("../node.py", "authorized_keys", "node.py;x", "a/state.json", ""))
    assert {"gdns_put", "gdns_unit", "gdns_remove"} <= set(ssh.ACTIONS) and "gdns_look" in ssh.SCRIPTS and "gdns_look" not in ssh.ACTIONS
    look = ssh.SCRIPTS["gdns_look"][0]
    assert not re.search(r"\b(rm|mv|systemctl (restart|stop|start|enable|disable)|tee)\b", look)
    unit = ssh.ACTIONS["gdns_unit"][0]
    assert "ProtectSystem=strict" in unit and "NoNewPrivileges=yes" in unit and re.fullmatch(ssh.ACTIONS["gdns_unit"][1]["ROLE"], "exit") and not re.fullmatch(ssh.ACTIONS["gdns_unit"][1]["ROLE"], "node; id")
    assert "umask 077" in ssh.ACTIONS["gdns_put"][0]          # the document holds the hashes of the keys: root only


def test_the_page_is_in_the_menu_and_the_program_ships_with_the_panel():
    index, app, js, main = (WEB / "index.html").read_text(encoding="utf-8"), (WEB / "app.js").read_text(encoding="utf-8"), (WEB / "gamedns.js").read_text(encoding="utf-8"), (WEB.parent / "main.py").read_text(encoding="utf-8")
    assert 'data-page="gamedns"' in index and "/static/gamedns.js" in index and '"gamedns.js"' in main and 'INFO.gamedns = ["Gaming DNS"' in app
    assert index.index('data-group="services"') < index.index('data-page="gamedns" data-in="services"') < index.index('data-page="settings"')          # (1.69.378: it is one of the Services of the menu)
    assert "window.gdPage = async" in js and "PAGES.gamedns = async () => { if (!window.gdPage" in app and 'jobs.register("gamedns", gamedns.EVERY, gamedns.run)' in main
    for route in ("/api/gamedns/nodes", "/api/gamedns/customers"):
        assert route in js

    assert gd.CODE.is_file() and gd.PAGE.is_file() and len(gd.code_rev()) == 16
    page = gd.PAGE.read_text(encoding="utf-8")
    whole = gd.page_bytes()
    assert all(page.count(m) == 1 and m.encode() not in whole for m in gd.FONTS) and len(whole) * 4 / 3 < 195_000          # the fonts are inside, and it still fits the action that writes it
    c = gd.conf({"page_art": "https://pics.example/bg/", "page_art_n": 12})
    assert gd.node_state(c, {"server_id": 1})["art"] == ["https://pics.example/bg/", 12] and "art" not in gd.node_state(gd.conf({}), {"server_id": 1})

    for bad in ("http://pics.example/bg/", "https://pics.example/bg", 'https://pics.example/"x/'):
        with pytest.raises(ValueError):
            gd.configure(page_art=bad)

    assert "/gdns/me" in page and "/gdns/register" in page and "http://" not in page.replace("http://www.w3.org", "") and "https://" not in page          # the customer's page loads nothing from anywhere else
    compile(gd.CODE.read_text(encoding="utf-8"), "gamedns_node.py", "exec")


def test_the_bot_is_read_on_the_server_it_runs_on_when_one_is_named(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    asked, old = [], gd.run_script

    def script(node, name, params=None, timeout=0):
        if name == "gdns_bot":
            asked.append((node.host, dict(params)))
            return "id\tuserid\tskey\tuntil_ts\tmax_ips\toff\n7\t5445\t" + "a" * 24 + f"\t{NOW + 86400}\t1\t0\n"

        return old(node, name, params, timeout=timeout) if params is not None else old(node, name, timeout=timeout)

    monkeypatch.setattr(gd, "run_script", script)
    monkeypatch.setattr(gd.shopbot, "query", lambda sql: (_ for _ in ()).throw(AssertionError("the Shop bot section's host is not asked when a server is named")))

    with pytest.raises(ValueError):
        gd.configure(bot_server=987654)

    with pytest.raises(ValueError):
        gd.configure(bot_db="nikabot; id")

    s = gd.configure(bot=True, bot_server=w["ex"], bot_db="shop_1")
    assert s["bot"] is True and s["bot_server"] == w["ex"] and s["bot_db"] == "shop_1"
    gd.run()
    s = gd.state()
    assert [p for _h, p in asked] == [{"DB": "shop_1"}] and [x["name"] for x in s["customers"]] == ["bot 5445 #7"] and s["bot_error"] == "" and s["bot_rows"] == 1
    assert gd.configure(bot_server=0)["bot_server"] == 0


def test_the_read_on_the_bots_server_is_one_fixed_select():
    text, rules = ssh.SCRIPTS["gdns_bot"]
    assert "gdns_bot" not in ssh.ACTIONS and re.fullmatch(rules["DB"], "nikabot") and not any(re.fullmatch(rules["DB"], x) for x in ("", "a b", "a'; id", "a-b", "x" * 41))
    assert text.count("@DB@") == 1 and "'@DB@'" in text and "SELECT id, userid, skey, until_ts, max_ips, off FROM gdns_subs" in text and not re.search(r"\b(UPDATE|INSERT|DELETE|DROP|rm|mv)\b", text)
    from pydantic import ValidationError

    from nikatel.api.gamedns import ConfIn

    with pytest.raises(ValidationError):
        ConfIn(bot_db="a b")

    with pytest.raises(ValidationError):
        ConfIn(bot_server=-1)

    assert ConfIn(bot=True, bot_server=62, bot_db="nikabot").bot_server == 62


def test_one_person_of_the_bot_may_hold_several_subscriptions():
    c = gd.conf({"customers": [{"id": 1, "name": "bot 5445", "key": "a" * 24, "max": 1, "until": NOW + 100, "ips": ["1.1.1.1"], "bot_uid": "5445"}], "next_id": 2})
    rows = [{"id": "1", "userid": "5445", "skey": "a" * 24, "until_ts": str(NOW + 100), "max_ips": "1", "off": "0"},
            {"id": "2", "userid": "5445", "skey": "b" * 24, "until_ts": str(NOW + 200), "max_ips": "1", "off": "0"},
            {"id": "x", "userid": "5445", "skey": "c" * 24, "until_ts": "1", "max_ips": "1", "off": "0"}]
    assert gd.merge_bot(c, rows, NOW) is True
    a, b = c["customers"]
    assert len(c["customers"]) == 2 and a["id"] == 1 and a["bot_sid"] == "1" and a["ips"] == ["1.1.1.1"] and a["name"] == "bot 5445"          # the one taken in before the rows had an id is the same customer still
    assert b["name"] == "bot 5445 #2" and b["key"] == "b" * 24 and b["bot_uid"] == "5445" and b["bot_sid"] == "2" and b["until"] == NOW + 200
    assert gd.merge_bot(c, rows, NOW) is False
    assert gd.merge_bot(c, rows[:1], NOW) is True and b["off"] is True and not a.get("off")          # the second row is gone: only that one is switched off
    assert gd.merge_bot(c, rows, NOW) is True and b["off"] is False and len(c["customers"]) == 2


# ------------------------------------------------------------------ the page under its own name
def test_the_page_gets_a_name_a_certificate_and_https_links(monkeypatch, tmp_path):
    w = _world(monkeypatch)
    monkeypatch.setattr(gd, "_tls_path", lambda: tmp_path / "gdns_tls.json")
    monkeypatch.setattr(gd, "PROOF_WAIT", 0)
    gd.add_node(w["ir"], w["ex"])
    cust = gd.add_customer("Ali")
    assert cust["link"].startswith("http://203.0.113.5/k/") and gd.state()["cert"] == {"state": "", "text": "", "ready": False, "host": "", "not_after": 0}

    with pytest.raises(ValueError, match="name first"):
        gd.cert_start()

    with pytest.raises(ValueError, match="plain host name"):
        gd.configure(page_host="https://dns.game.example/")

    assert gd.configure(page_host=" DNS.Game.Example. ")["page_host"] == "dns.game.example"
    assert gd.state()["customers"][0]["link"].startswith("http://203.0.113.5/k/")          # a name without a certificate changes no link
    seen: dict = {}

    def issue(host, challenge, account_key=None):
        del w["wrote"][:]
        challenge("tok12345", "tok12345.print")
        seen["with"] = [json.loads(d) for _h, f, d in w["wrote"] if f == "state.json"]
        challenge("", "")
        seen.update(host=host, account=account_key)
        return {"cert": "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n", "key": "-----BEGIN PRIVATE KEY-----\nBBBB\n-----END PRIVATE KEY-----\n", "account": "ACCOUNT", "not_after": NOW + 90 * 86400}

    monkeypatch.setattr(gd.acme_min, "issue", issue)
    gd._cert_work("dns.game.example")
    assert seen["host"] == "dns.game.example" and seen["account"] is None and seen["with"][0]["acme"] == {"tok12345": "tok12345.print"} and seen["with"][0]["host"] == "dns.game.example"
    assert "acme" not in json.loads([d for _h, f, d in w["wrote"] if f == "state.json"][-1])          # the proof is taken off the nodes again
    s = gd.state()
    assert s["cert"]["ready"] and s["cert"]["state"] == "ok" and s["cert"]["not_after"] == NOW + 90 * 86400 and s["customers"][0]["link"] == "https://dns.game.example/k/" + cust["key"]
    assert (tmp_path / "gdns_tls.json").stat().st_mode & 0o077 == 0          # the key is the panel's alone
    del w["wrote"][:]
    gd.run()
    pem = [d for _h, f, d in w["wrote"] if f == "tls.pem"]
    assert len(pem) == 1 and pem[0].startswith(b"-----BEGIN CERTIFICATE-----") and pem[0].rstrip().endswith(b"-----END PRIVATE KEY-----")
    del w["wrote"][:]
    gd.run()
    assert not [f for _h, f, _d in w["wrote"] if f == "tls.pem"] and gd.state()["nodes"][0]["tls"] is True          # a node that has it is not written again
    # another name: the old certificate is not this name's, the links go back to the bare address until a new one is here
    gd.configure(page_host="other.game.example")
    assert gd.state()["cert"]["ready"] is False and gd.state()["customers"][0]["link"].startswith("http://203.0.113.5/k/")
    gd.configure(page_host="dns.game.example")
    # the job asks again a month before the end, with the same account, and not again right after a failure
    started = []
    monkeypatch.setattr(gd.threading, "Thread", lambda **kw: type("T", (), {"start": lambda self: started.append(kw["args"])})())
    monkeypatch.setattr(gd, "_now", lambda: NOW + 70 * 86400)
    gd._MEM["cert"] = {}
    gd.run()
    assert started == [("dns.game.example",)] and gd.state()["cert"]["state"] == "working"

    with pytest.raises(ValueError, match="right now"):
        gd.cert_start()

    monkeypatch.setattr(gd.acme_min, "issue", lambda *a, **k: (_ for _ in ()).throw(gd.acme_min.AcmeError("the proof was not accepted: timeout")))
    gd._cert_work("dns.game.example")
    assert gd.state()["cert"]["state"] == "failed" and "timeout" in gd.state()["cert"]["text"] and gd.state()["cert"]["ready"] is True          # the old one stays in use
    gd.run()
    assert len(started) == 1


def test_the_api_names_the_page_and_asks_for_its_certificate(client, monkeypatch, tmp_path):
    w = _world(monkeypatch)
    monkeypatch.setattr(gd, "_tls_path", lambda: tmp_path / "gdns_tls.json")
    assert client.post("/api/gamedns/cert").status_code == 400
    assert client.put("/api/gamedns", json={"page_host": "dns.game.example"}).json()["page_host"] == "dns.game.example"
    assert client.post("/api/gamedns/cert").status_code == 400          # no node yet
    gd.add_node(w["ir"], w["ex"])
    started = []
    monkeypatch.setattr(gd.threading, "Thread", lambda **kw: type("T", (), {"start": lambda self: started.append(kw["args"])})())
    r = client.post("/api/gamedns/cert")
    assert r.status_code == 200 and r.json()["cert"]["state"] == "working" and started == [("dns.game.example",)]
    assert re.fullmatch(ssh.ACTIONS["gdns_put"][1]["FILE"], "tls.pem") and not re.fullmatch(ssh.ACTIONS["gdns_put"][1]["FILE"], "tls.pem.bak")


# ------------------------------------------------------------------ 1.69.393: the use of a customer day by day, and what holds misuse back
def test_the_numbers_that_hold_misuse_back_are_kept_sane():
    assert gd.limits_of(None) == gd.LIMITS and gd.LIMITS["day_cap_gb"] == 0          # the cap ships off: a limit on customers is the owner's word
    got = gd.limits_of({"qps": 1, "qpm": 5, "reg_day": 0, "day_cap_gb": 10 ** 9, "warn_gb": "many", "warn_moves": True, "other": 3})
    assert got == {"qps": 20, "qpm": 200, "reg_day": 0, "day_cap_gb": gd.LIMIT_MAX["day_cap_gb"], "warn_gb": gd.LIMITS["warn_gb"], "warn_moves": gd.LIMITS["warn_moves"]}


def test_what_a_node_counted_since_the_last_look():
    last = {"1": 100}
    assert gd.deltas(last, {"1": 150, "2": 7, "3": "x", "4": True, "5": -1}) == {"1": 50, "2": 7} and last == {"1": 150, "2": 7}
    assert gd.deltas(last, {"1": 30, "2": 7}) == {"1": 30}          # smaller than before: the service started again and counts from zero


def test_the_use_is_kept_by_the_day_of_iran_and_old_days_go():
    assert gd.day_of(1_800_000_000) == "20270115" and gd.day_of(1_800_000_000 + 13 * 3600) == "20270116"          # 08:00 UTC is 11:30 there; 21:00 UTC is already half past midnight of the next day there
    use: dict = {}

    for i in range(40):
        gd.use_add(use, 3, "b", 10, NOW - i * 86400)

    gd.use_add(use, 3, "m", 2, NOW)
    assert len(use["3"]["b"]) == gd.KEEP_DAYS and use["3"]["last"] == NOW - 39 * 86400          # (the moment of the last call that carried something; a change of address is not "seen")
    assert gd.use_sum(use["3"], "b", NOW) == 10 and gd.use_sum(use["3"], "b", NOW, 7) == 70 and gd.use_sum(use["3"], "m", NOW) == 2 and gd.use_sum({}, "b", NOW, 30) == 0


def test_who_stands_out_today_and_who_is_over_his_share():
    lim = gd.limits_of({"warn_gb": 2, "warn_moves": 3, "day_cap_gb": 0})
    use: dict = {}
    gd.use_add(use, 1, "b", 3 * 2 ** 30, NOW)
    gd.use_add(use, 1, "m", 3, NOW)
    gd.use_add(use, 1, "l", 500, NOW)
    gd.use_add(use, 2, "b", 3 * 2 ** 30, NOW - 86400)          # yesterday is not today
    assert gd.flags_of(use["1"], lim, NOW) == ["heavy", "moves", "limited"] and gd.flags_of(use["2"], lim, NOW) == [] and gd.flags_of({}, lim, NOW) == []
    c = gd.conf({"customers": [{"id": 1}, {"id": 2}], "limits": {"day_cap_gb": 0}})
    assert gd.over_cap(c, use, NOW) == []          # no cap: nobody is ever held back for his traffic
    c = gd.conf({"customers": [{"id": 1}, {"id": 2}], "limits": {"day_cap_gb": 3}})
    assert gd.over_cap(c, use, NOW) == [1] and gd.flags_of(use["1"], c["limits"], NOW)[0] == "capped"


def test_the_document_carries_the_limits_and_leaves_out_a_blocked_customer():
    c = gd.conf({"on": True, "nodes": [{"server_id": 5, "self": "198.51.100.1"}], "limits": {"qps": 90, "reg_day": 12},
                 "customers": [{"id": 1, "key": "k1", "ips": ["8.8.8.8"]}, {"id": 2, "key": "k2", "ips": ["9.9.9.9"], "blocked": True}]})
    doc = gd.node_state(c, c["nodes"][0])
    assert doc["limits"] == {"qps": 90, "qpm": gd.LIMITS["qpm"], "reg_day": 12} and "over" not in doc and [x["id"] for x in doc["customers"]] == [1]
    over = gd.node_state(c, c["nodes"][0], over=[1])
    assert over["over"] == [1] and over["rev"] != doc["rev"]          # (a customer over his share stays in the document: his DNS keeps answering)


def test_the_job_keeps_every_customers_use_by_the_day_and_says_once_who_stands_out(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    a, b = gd.add_customer("Ali"), gd.add_customer("Sara")
    gd.configure(limits={"warn_gb": 1, "warn_moves": 2})
    gd.run()                                                                             # the first look: the line to count from
    w["stats"].update(by_customer={str(a["id"]): 2 * 2 ** 30, str(b["id"]): 500, "77": 900}, q_customer={str(a["id"]): 40}, c_customer={str(a["id"]): 3}, limited={str(b["id"]): 4})
    w["regs"] = [{"t": NOW - 5, "id": a["id"], "ip": "198.51.100.7"}, {"t": NOW - 4, "id": a["id"], "ip": "198.51.100.8"}, {"t": NOW - 3, "id": a["id"], "ip": "198.51.100.8", "del": 1}]
    gd.run()
    s = {x["name"]: x for x in gd.state()["customers"]}
    assert s["Ali"]["today"] == 2 * 2 ** 30 == s["Ali"]["d30"] == s["Ali"]["used"] and s["Ali"]["questions"] == 40 and s["Ali"]["moves"] == 2 and s["Ali"]["last"] == NOW and s["Ali"]["flags"] == ["heavy", "moves"]
    assert s["Sara"]["today"] == 500 and s["Sara"]["limited"] == 4 and s["Sara"]["flags"] == [] and "77" not in gd._use()          # what a node counted for nobody we know is not kept

    with session() as db:
        said = [e.text for e in db.query(Event).all() if "Ali" in e.text]

    assert len(said) == 2 and any("2.0 GB today" in m for m in said) and any("changed his address 2 times" in m for m in said)
    w["stats"]["by_customer"][str(a["id"])] += 1000
    gd.run()

    with session() as db:
        assert len([e for e in db.query(Event).all() if "Ali" in e.text]) == 2          # once a day for a customer and a reason

    days = gd.customer_use(a["id"], 3)["days"]
    assert [d["day"] for d in days] == [gd.day_of(NOW - 2 * 86400), gd.day_of(NOW - 86400), gd.day_of(NOW)] and days[-1] == {"day": gd.day_of(NOW), "bytes": 2 * 2 ** 30 + 1000, "questions": 40, "connections": 3, "limited": 0, "moves": 2}
    gd.remove_customer(a["id"])
    w["stats"]["by_customer"][str(b["id"])] = 900
    gd.run()
    assert str(a["id"]) not in gd._use()          # a customer who was removed leaves no use behind


def test_a_cap_of_the_day_sends_a_heavy_customers_games_his_own_way_only_when_the_owner_set_one(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    a = gd.add_customer("Ali")
    gd.run()
    w["stats"]["by_customer"] = {str(a["id"]): 5 * 2 ** 30}
    gd.run()
    doc = json.loads([x for x in w["wrote"] if x[1] == "state.json"][-1][2])
    assert "over" not in doc and gd.state()["customers"][0]["live"] is True          # no cap was set: nothing is done to him
    gd.configure(limits={"day_cap_gb": 4})
    gd.run()
    doc = json.loads([x for x in w["wrote"] if x[1] == "state.json"][-1][2])
    assert doc["over"] == [a["id"]] and [x["id"] for x in doc["customers"]] == [a["id"]] and gd.state()["customers"][0]["flags"] == ["capped"]
    monkeypatch.setattr(gd, "_now", lambda: NOW + 86400)          # tomorrow he starts again
    gd.run()
    assert "over" not in json.loads([x for x in w["wrote"] if x[1] == "state.json"][-1][2])


def test_the_api_sets_the_limits_blocks_a_customer_and_shows_his_days(client, monkeypatch):
    w = _world(monkeypatch)
    client.post("/api/gamedns/nodes", json={"server_id": w["ir"], "exit_server_id": w["ex"]})
    cu = client.post("/api/gamedns/customers", json={"name": "Sara"}).json()["customer"]
    r = client.put("/api/gamedns", json={"limits": {"reg_day": 9}}).json()
    assert r["limits"]["reg_day"] == 9 and r["limits"]["qps"] == gd.LIMITS["qps"]          # only the number that was sent changed
    assert client.put("/api/gamedns", json={"limits": {"qps": 1}}).status_code == 422 and client.put("/api/gamedns", json={"limits": {"day_cap_gb": -1}}).status_code == 422
    assert client.put(f"/api/gamedns/customers/{cu['id']}", json={"blocked": True}).json()["customer"]["blocked"] is True
    s = client.get("/api/gamedns").json()["customers"][0]
    assert s["blocked"] is True and s["live"] is False and s["off"] is False          # the panel's own switch, beside the one the shop bot keeps
    one = client.get(f"/api/gamedns/customers/{cu['id']}").json()["customer"]
    assert len(one["days"]) == 30 and one["days"][-1]["day"] == gd.day_of(NOW) and one["name"] == "Sara" and client.get("/api/gamedns/customers/999").status_code == 404
    assert len(client.get(f"/api/gamedns/customers/{cu['id']}?days=500").json()["customer"]["days"]) == gd.KEEP_DAYS


def test_the_page_is_a_strip_and_four_tabs_with_the_customers_first():
    js = (WEB / "gamedns.js").read_text(encoding="utf-8")
    assert 'tab: "customers"' in js and all(k in js for k in ('["customers", "Customers"]', '["nodes", "Nodes"]', '["games", "Games"]', '["guard", "Protection"]'))
    assert all(k in js for k in ("gdOpen", "gdBars", "gdBlock", "gdGuardSave", "GD_FILTER", "GD_SORT", "/api/gamedns/customers/")) and "<th><button" not in js and "<th><input" not in js
    assert all("gd-l-" in js and k in js for k in gd.LIMITS)          # every number of the limits can be set on the page


def test_the_customers_page_shows_his_subscription_as_a_small_dashboard():          # (1.69.394; the owner, 2026-12-24: "make this part a tidy dashboard, write the subscription's data, like the user name and the number of devices")
    page = gd.PAGE.read_text(encoding="utf-8")
    assert 'id="dash" hidden' in page and all(f'id="{k}"' in page for k in ("d-user", "d-state", "d-dev", "d-left", "d-until")) and "نام کاربری" in page and "تعداد دستگاه" in page
    assert 'd.user' in page and '$("dash").hidden = false' in page
    js = (WEB / "gamedns.js").read_text(encoding="utf-8")
    assert "NIKA-" not in js and "c.user.includes(q)" in js and '<span class="name">${esc(c.user)}</span>' in js          # the panel names him as his page and the bot do


def test_on_the_customers_page_his_subscription_is_one_panel_and_the_tabs_stay_in_the_head():          # (1.69.406; the owner, 2026-12-24, with a picture of the six boxes: "these should be more of one piece")
    page = gd.PAGE.read_text(encoding="utf-8")
    assert ".dash div{padding:12px 8px 10px;text-align:center;border-bottom:1px solid" in page and "gap:0;padding:6px 10px" in page          # thin lines between the tiles, no box around each
    top, tabs, dash = page.index('<div class="top">'), page.index('<div class="tabs" id="tabs">'), page.index('id="dash" hidden')
    assert top < tabs < dash          # (the same day he had the tabs moved below the panel, saw it, and said: back to where they were)


def test_the_customers_page_teaches_every_kind_of_device_step_by_step_like_the_bot():          # (1.69.406; the owner, 2026-12-24, with a picture of the tab: "complete this part exactly like the bot, with their own logos")
    page = gd.PAGE.read_text(encoding="utf-8")
    assert all(f'<button data-d="{k}"><svg' in page for k in ("ps5", "ps4", "xbox", "win", "ios", "and", "mod")) and page.count('<button data-d="') == 7          # a button for each, with its own mark drawn in the page (a node serves one file)
    assert "var DEVS = {" in page and "ncpa.cpl" in page and "Configure DNS" in page and "Private DNS" in page and "DHCP Server" in page and 'id="dev-steps"' in page
    assert "<details><summary>پلی‌استیشن" not in page          # the four short lines it had before are gone
    assert len(base64.b64encode(gd.page_bytes())) < 200_000          # what the action that writes it on a node takes


def test_a_subscription_has_one_name_in_the_bot_in_the_panel_and_on_its_page(monkeypatch):          # (1.69.406; the owner, 2026-12-24, with two pictures: "the user name must be the same everywhere, and in the monitor panel too")
    from nikatel import gamedns_node as g

    key = "0123456789abcdef01234567"
    bot = {"id": 1, "name": "bot 5445 #1", "key": key, "max": 1, "until": 0, "ips": [], "bot_uid": "5445", "bot_sid": "1"}
    hand = {"id": 2, "name": "Ali", "key": "k" * 24, "max": 1, "until": 0, "ips": []}
    assert gd.user_name(bot) == "dns-5445-" + str(10000 + int(hashlib.sha256(key.encode()).hexdigest()[:7], 16) % 90000) == "dns-5445-24106"          # what gdnName of the bot gives for the same row
    assert re.fullmatch(r"dns-2-\d{5}", gd.user_name(hand)) and gd.own_name(bot) == "" and gd.own_name({**bot, "name": "Reza"}) == "Reza" and gd.own_name(hand) == "Ali"
    c = gd.conf({"on": True, "nodes": [{"server_id": 5, "self": "198.51.100.1"}], "customers": [bot, hand]})
    doc = gd.node_state(c, c["nodes"][0])
    assert [g.user_name(x) for x in doc["customers"]] == [gd.user_name(bot), gd.user_name(hand)] and key not in json.dumps(doc)          # the node makes the same name without ever having the key
    monkeypatch.setattr(gd, "_use", dict)
    assert gd._shown(c, bot, NOW)["user"] == gd.user_name(bot) and gd._shown(c, bot, NOW)["own"] == ""


def test_the_tabs_of_the_panels_page_are_one_bar_with_tabs_of_one_size():          # (1.69.406; the owner, 2026-12-24, with a picture: "fix the size of the bubbles" - the plain .tabs of the page cut the round corners of the first one)
    js = (gd.PAGE.parent / "web" / "gamedns.js").read_text(encoding="utf-8")
    assert '<div class="ap-ttabs" style="display:grid;grid-template-columns:repeat(5,1fr);' in js and '<div class="tabs"' not in js


# ------------------------------------------------------------------ 1.69.425: the job failed at every run since 1.69.422
def test_the_panels_own_address_is_read_here_and_nothing_is_borrowed_by_name(monkeypatch):
    """1.69.422 took `_own_address` out of services/facts.py; `_panel_ip` imported it inside the function, so nothing failed at the start of the panel and no test saw it (they all replace `_panel_ip`):
    the job and GET /api/gamedns raised ImportError at every call, and what the shop bot sold reached no node."""
    import ast
    import importlib
    import inspect

    class Sock:
        def __init__(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def connect(self, where):
            self.where = where

        def getsockname(self):
            return ("8.8.4.4", 5)

    real = inspect.unwrap(gd._panel_ip) if not hasattr(gd._panel_ip, "__wrapped__") else gd._panel_ip
    src = importlib.import_module("nikatel.services.gamedns")
    monkeypatch.setattr(src.socket, "socket", Sock)
    assert real() == "8.8.4.4"
    monkeypatch.setattr(Sock, "getsockname", lambda self: ("10.0.0.5", 5))
    assert real() == ""          # an inner address is not "the panel's": nothing is let in for it

    def broken(*a):
        raise OSError("no network")

    monkeypatch.setattr(src.socket, "socket", broken)
    assert real() == ""
    missing = []

    for node in ast.walk(ast.parse(inspect.getsource(src))):          # every name the module takes from a sister module, also inside a function, must be there
        if isinstance(node, ast.ImportFrom) and node.level and node.module:
            mod = importlib.import_module("nikatel." + ("services." if node.level == 1 else "") + node.module)
            missing += [f"{node.module}.{a.name}" for a in node.names if not hasattr(mod, a.name)]

    assert missing == []


# ------------------------------------------------------------------ 1.69.426: the list does not only fill up
def test_a_subscription_of_the_bot_that_ended_long_ago_leaves_the_list_and_comes_back_new():
    day = 86400
    c = {"customers": [{"id": 1, "name": "hand", "key": "k" * 24, "until": NOW - 90 * day, "ips": ["8.8.4.4"]},          # made by the owner: never
                       {"id": 2, "name": "bot 5445 #1", "bot_uid": "5445", "bot_sid": "1", "key": "a" * 24, "until": NOW - 31 * day, "max": 1, "off": False, "ips": ["9.9.9.9"]},
                       {"id": 3, "name": "bot 5445 #2", "bot_uid": "5445", "bot_sid": "2", "key": "b" * 24, "until": NOW - 29 * day, "max": 1, "off": False, "ips": []},
                       {"id": 4, "name": "bot 5446 #3", "bot_uid": "5446", "bot_sid": "3", "key": "c" * 24, "until": 0, "max": 1, "off": False, "ips": []}],          # no end: never
         "next_id": 5, "front": {"ip": "x", "for": [2, 4]}}
    rows = [{"id": "1", "userid": "5445", "skey": "a" * 24, "until_ts": str(NOW - 31 * day), "max_ips": "1", "off": "0"}, {"id": "2", "userid": "5445", "skey": "b" * 24, "until_ts": str(NOW - 29 * day), "max_ips": "1", "off": "0"},
            {"id": "3", "userid": "5446", "skey": "c" * 24, "until_ts": "0", "max_ips": "1", "off": "0"}, {"id": "9", "userid": "5447", "skey": "d" * 24, "until_ts": str(NOW - 400 * day), "max_ips": "1", "off": "0"}]
    gd.merge_bot(c, rows, NOW)
    assert [x["id"] for x in c["customers"]] == [1, 2, 3, 4]          # what ended long ago in the bot's table is not taken in at all
    assert gd.prune(c, NOW) == [gd.user_name({"id": 2, "bot_uid": "5445", "key": "a" * 24})] and [x["id"] for x in c["customers"]] == [1, 3, 4] and c["front"]["for"] == [4]
    assert gd.prune(c, NOW) == [] and gd.merge_bot(c, rows, NOW) is False          # ... and it does not come back at the next look
    rows[0]["until_ts"] = str(NOW + 30 * day)          # he renews after all: the same link, a new customer, his address is registered anew
    assert gd.merge_bot(c, rows, NOW) is True and [(x["id"], x["key"], x["ips"]) for x in c["customers"] if x.get("bot_sid") == "1"] == [(5, "a" * 24, [])]


def test_a_full_list_is_said_and_the_job_says_who_left(monkeypatch):
    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    c = gd.conf(st.get("gamedns"))
    c["bot"] = True
    gd._save(c)
    now, said, sold = [NOW], [], [{"id": "7", "userid": "5445", "skey": "a" * 24, "until_ts": str(NOW - 2 * 86400), "max_ips": "1", "off": "0"}]
    monkeypatch.setattr(gd, "_now", lambda: now[0])
    monkeypatch.setattr(gd, "_say", lambda lv, t, ref: said.append((lv, t)))
    monkeypatch.setattr(gd, "_sold", lambda c: sold)
    gd.run()
    assert [x["bot_sid"] for x in st.get("gamedns")["customers"]] == ["7"] and not said          # ended two days ago: it keeps its place, he may renew
    now[0] = NOW + 40 * 86400
    gd.run()
    assert st.get("gamedns")["customers"] == [] and [lv for lv, t in said if "left the list" in t] == ["info"]
    gd.run()
    assert st.get("gamedns")["customers"] == [] and len(said) == 1          # it does not come back and is not said again
    monkeypatch.setattr(gd, "_sold", lambda c: (_ for _ in ()).throw(RuntimeError("the bot does not answer")))
    c = gd.conf(st.get("gamedns"))
    c["customers"] = [{"id": 1, "name": "bot 1 #1", "bot_uid": "1111", "bot_sid": "1", "key": "z" * 24, "until": NOW - 90 * 86400, "max": 1, "ips": []}]
    gd._save(c)
    gd.run()
    assert len(st.get("gamedns")["customers"]) == 1          # without a good read of the bot's table nobody is taken out
    gd._MEM.pop("full_told", None)
    monkeypatch.setattr(gd, "_sold", lambda c: [])
    c = gd.conf(st.get("gamedns"))
    c["customers"] = [{"id": i, "name": f"c{i}", "key": f"{i:024d}", "until": 0, "max": 1, "ips": []} for i in range(1, gd.MAX_CUSTOMERS + 1)]
    c["next_id"] = gd.MAX_CUSTOMERS + 1
    gd._save(c)
    gd.run()
    gd.run()
    assert [lv for lv, t in said if "the list is full" in t] == ["bad"]          # once, not at every look
    gd._MEM.pop("full_told", None)


# ------------------------------------------------------------------ 1.69.426: the customers' page follows a node that answers
def test_when_the_page_moves_to_another_node():
    nodes = [{"server_id": 1, "self": "203.0.113.5"}, {"server_id": 2, "self": "203.0.113.6"}]
    t = gd.page_target
    assert t(nodes, {1: True, 2: True}, "203.0.113.5", 0, NOW) == ("", 0.0)          # its node is well
    assert t(nodes, {1: False, 2: True}, "203.0.113.5", 0, NOW) == ("", NOW)          # the first bad look: only the clock starts
    assert t(nodes, {1: False, 2: True}, "203.0.113.5", NOW, NOW + gd.PAGE_AFTER - 1) == ("", NOW)
    assert t(nodes, {1: False, 2: True}, "203.0.113.5", NOW, NOW + gd.PAGE_AFTER) == ("203.0.113.6", NOW)
    assert t(nodes, {1: True, 2: True}, "203.0.113.5", NOW, NOW + gd.PAGE_AFTER) == ("", 0.0)          # it answered in between: the clock is gone
    assert t(nodes, {1: False, 2: False}, "203.0.113.5", NOW, NOW + 999) == ("", NOW) and t(nodes, {1: False}, "203.0.113.5", NOW, NOW + 999) == ("", NOW)          # nowhere to go: a node that is off or was not looked at
    assert t(nodes, {1: False, 2: True}, "198.51.100.9", NOW, NOW + 999) == ("", 0.0)          # the name points elsewhere (by hand, a CDN): not ours to move
    assert t(nodes[:1], {1: False}, "203.0.113.5", NOW, NOW + 999) == ("", NOW)


def test_the_page_follows_a_node_that_answers_and_says_so(monkeypatch):
    from nikatel.services import failover

    w = _world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])

    with session() as db:
        two = Server(name="ir2", host="203.0.113.6", role="iran", online=True, enabled=True)
        db.add(two)
        db.flush()
        w["ir2"] = two.id

    c = gd.conf(st.get("gamedns"))
    c["nodes"].append({"server_id": w["ir2"], "self": "203.0.113.6"})
    c["page_host"] = "dns.example.test"
    said, moved, now = [], [], [NOW]
    rec = {"account": "a", "domain": "example.test", "id": "r1", "name": "dns", "fqdn": "dns.example.test", "ip": "203.0.113.5", "ips": ["203.0.113.5"], "ttl": 300}
    monkeypatch.setattr(gd, "_say", lambda lv, t, ref: said.append((lv, t)))
    monkeypatch.setattr(gd, "_page_ip", lambda host: "203.0.113.5")
    monkeypatch.setattr(failover, "_fetch_records", lambda ip: ([dict(rec), {**rec, "id": "r2", "fqdn": "other.example.test"}] if ip == "203.0.113.5" else [], ""))
    monkeypatch.setattr(failover, "_apply_record", lambda r, old, new: moved.append((r["fqdn"], old, new)))
    gd._MEM.pop("page", None)
    gd._page_guard(c, {w["ir"]: True, w["ir2"]: True}, now[0])
    gd._page_guard(c, {w["ir"]: False, w["ir2"]: True}, now[0])
    gd._page_guard(c, {w["ir"]: False, w["ir2"]: True}, now[0] + gd.PAGE_AFTER - 1)
    assert moved == [] and said == []
    gd._page_guard(c, {w["ir"]: False, w["ir2"]: True}, now[0] + gd.PAGE_AFTER)
    assert moved == [("dns.example.test", "203.0.113.5", "203.0.113.6")] and [lv for lv, _t in said] == ["warn"] and "now lives on ir2 (203.0.113.6)" in said[0][1]          # only the page's own name follows
    gd._page_guard(c, {w["ir"]: False, w["ir2"]: True}, now[0] + gd.PAGE_AFTER + 60)          # this panel still resolves the old address for a while: the record is left alone
    gd._page_guard(c, {w["ir"]: False, w["ir2"]: False}, now[0] + gd.PAGE_AFTER + 120)
    assert len(moved) == 1 and len(said) == 1
    gd._MEM.pop("page", None)
    monkeypatch.setattr(failover, "_fetch_records", lambda ip: ([], ""))
    gd._page_guard(c, {w["ir"]: False, w["ir2"]: True}, now[0])
    gd._page_guard(c, {w["ir"]: False, w["ir2"]: True}, now[0] + gd.PAGE_AFTER)
    gd._page_guard(c, {w["ir"]: False, w["ir2"]: True}, now[0] + gd.PAGE_AFTER + 30)
    assert len(moved) == 1 and [lv for lv, _t in said] == ["warn", "bad"] and "by hand" in said[1][1]          # a record the panel cannot reach is said, once
    c["nodes"] = c["nodes"][:1]
    gd._MEM.pop("page", None)
    gd._page_guard(c, {w["ir"]: False}, now[0] + 9999)
    assert len(said) == 2          # one node: there is no spare
    gd._MEM.pop("page", None)


def test_the_page_registers_by_itself():
    page = gd.page_bytes().decode("utf-8")
    assert 'var auto = location.hash === "#auto", tried = false;' in page and "if (!d.registered && !tried && (auto || !ips.length)) {" in page and "setTimeout(register, 0);" in page          # the link with #auto, and a subscription that has no address yet: no button to press. Only a browser that runs the script registers - a preview of the link does not
    assert 'id="quick" hidden>' in page and 'location.origin + location.pathname + "#auto"' in page and "برای اشتراک دیگری ثبت شده است" not in page
