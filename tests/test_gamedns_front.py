"""The way straight abroad of the gaming DNS (the owner, 2026-12-24: "can it be so that the traffic of Iran is not used at all?"): who is answered with the front's address and when a node falls
back to its own, the front on the loopback, and the panel's side of it."""
import asyncio
import json
import re
import socket

import pytest
from sqlalchemy import select
from test_gamedns import NOW, _world
from test_gamedns_node import _hello, _query, _state

from nikatel import gamedns_node as g
from nikatel import ssh
from nikatel.db import session
from nikatel.models import Event
from nikatel.services import gamedns as gd
from nikatel.services import settings as st


@pytest.fixture
def book(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "public_v4", lambda ip: ip.count(".") == 3 and not ip.startswith("10."))
    monkeypatch.setattr(g, "VAR", str(tmp_path))
    b = g.Book()
    monkeypatch.setattr(g, "BOOK", b)
    monkeypatch.setattr(g, "FRONT", {"ip": "203.0.113.9", "up": True, "bad": set(), "oks": 3, "fails": 0, "i": 0})
    b.load(_state(front={"ip": "203.0.113.9", "for": [7]}))
    return b


# ------------------------------------------------------------------ the node
def test_only_a_chosen_customer_is_sent_abroad_and_only_while_the_way_is_open(book):
    assert g.answer_ip(7, "198.51.100.7", "store.game.example") == "203.0.113.9"
    assert g.answer_ip(8, "198.51.100.8", "store.game.example") == "192.0.2.1" and g.answer_ip(0, "198.51.100.9", "game.example") == "192.0.2.1"
    book.load(_state(front={"ip": "203.0.113.9", "for": "all"}))
    assert g.answer_ip(8, "198.51.100.8", "game.example") == "203.0.113.9"
    g.FRONT["bad"] = {"game.example"}          # this one name does not come through: it alone stays on the way through Iran
    assert g.answer_ip(8, "198.51.100.8", "a.game.example") == "192.0.2.1" and g.answer_ip(8, "198.51.100.8", "login.play.example") == "203.0.113.9"
    g.FRONT.update(up=False, bad=set())
    assert g.answer_ip(8, "198.51.100.8", "game.example") == "192.0.2.1"
    g.FRONT["up"] = True
    book.load(_state(front={"ip": "203.0.113.10", "for": "all"}))          # another front, not looked at yet
    assert g.answer_ip(8, "198.51.100.8", "game.example") == "192.0.2.1"
    book.load(_state())
    assert g.answer_ip(7, "198.51.100.7", "game.example") == "192.0.2.1"


def test_an_address_registered_a_moment_ago_waits_until_the_front_can_know_it(book):
    r = book.register(7, "198.51.100.30")
    assert g.answer_ip(7, "198.51.100.30", "game.example") == "192.0.2.1"
    s = _state(front={"ip": "203.0.113.9", "for": [7]}, reg_seen=r["t"])
    s["customers"][0]["ips"] = ["198.51.100.30"]
    book.load(s)
    assert g.answer_ip(7, "198.51.100.30", "game.example") == "203.0.113.9"


def test_the_way_opens_after_three_good_looks_closes_after_two_bad_ones_and_one_filtered_name_closes_nothing(book, monkeypatch):
    blocked, asked = set(), []

    async def probe(ip, port, name):
        asked.append(name)
        return name not in blocked

    async def no_wait(_s):
        return None

    monkeypatch.setattr(g, "_front_probe", probe)
    monkeypatch.setattr(g.asyncio, "sleep", no_wait)
    g.FRONT.update(ip="", up=False, oks=0)
    step = lambda: asyncio.run(g._front_step())
    step(), step()
    assert not g.FRONT["up"]
    step()
    assert g.FRONT["up"] and asked == ["game.example", "login.play.example", "game.example"]
    blocked.add("login.play.example")
    step(), step(), step()
    assert g.FRONT["up"] and g.FRONT["bad"] == {"login.play.example"}
    blocked.add("game.example")
    step(), step()
    assert not g.FRONT["up"]
    blocked.clear()
    step(), step(), step()
    assert g.FRONT["up"] and g.FRONT["bad"] == set()
    book.load(_state())
    step()
    assert not g.FRONT["up"] and g.FRONT["ip"] == ""


def test_the_look_is_a_real_hello_under_the_name_of_a_game():
    h = g.client_hello("game.example")
    assert h[0] == 0x16 and g.sni_of(h) == "game.example" and len(h) < 600


def test_the_front_carries_a_game_itself_answers_a_node_and_shows_no_page(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "VAR", str(tmp_path))
    monkeypatch.setattr(g, "public_v4", lambda ip: True)
    b = g.Book()
    monkeypatch.setattr(g, "BOOK", b)
    monkeypatch.setitem(g.STATS, "by_customer", {})
    got: dict = {}

    async def game(r, w):
        d = await r.read(4096)
        w.write(b"GAME:" + d[:5])
        await w.drain()
        w.close()

    async def fake_lookup(host, port, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (got.get("to", "127.0.0.1"), port))]

    async def round_():
        gs = await asyncio.start_server(game, "127.0.0.1", 0)
        real_open = asyncio.open_connection
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake_lookup)

        async def open_(host, port, **kw):
            got["dialled"] = (host, port)
            return await real_open("127.0.0.1", gs.sockets[0].getsockname()[1] if port in (80, 443) else port, **kw)

        monkeypatch.setattr(g.asyncio, "open_connection", open_)
        tls, http = await asyncio.start_server(g._tls, "127.0.0.1", 0), await asyncio.start_server(g._http, "127.0.0.1", 0)
        tp, hp = tls.sockets[0].getsockname()[1], http.sockets[0].getsockname()[1]

        async def talk(port, first):
            r, w = await real_open("127.0.0.1", port)
            w.write(first)

            try:
                return await asyncio.wait_for(r.read(200), 3)
            except ConnectionError:
                return b""
            finally:
                w.close()

        doc = {"rev": "x", "role": "front", "self": "203.0.113.9", "names": ["game.example"], "direct": ["dl.game.example"], "always": [], "probe": [], "customers": []}
        b.load(doc)
        assert await talk(tp, _hello("game.example")) == b"" and not await g._front_probe("127.0.0.1", tp, "game.example")          # a stranger
        b.load({**doc, "customers": [{"id": 7, "key": "7", "max": 1, "until": 0, "ips": ["127.0.0.1"]}]})
        assert (await talk(tp, _hello("a.game.example"))).startswith(b"GAME:\x16\x03\x01")
        assert await talk(hp, b"GET / HTTP/1.1\r\nHost: game.example\r\n\r\n") == b"GAME:GET /"
        await asyncio.sleep(0.05)
        assert g.STATS["by_customer"]["7"] > 0          # counted for the customer
        assert await talk(tp, _hello("bank.example")) == b"" and await talk(tp, _hello("dl.game.example")) == b""
        assert await talk(hp, b"GET /k/x HTTP/1.1\r\nHost: 203.0.113.9\r\n\r\n") == b""          # no page here
        got["to"], got["dialled"] = "203.0.113.9", None          # a name that leads back to the front itself is not followed
        assert await talk(tp, _hello("game.example")) == b"" and got["dialled"] is None
        b.load({**doc, "always": ["127.0.0.1"], "probe": ["127.0.0.1"]})
        assert await g._front_probe("127.0.0.1", tp, "game.example") is True and await g._front_probe("127.0.0.1", tp, "bank.example") is False

        for s in (gs, tls, http):
            s.close()

    asyncio.run(round_())


def test_the_dns_answer_carries_the_address_of_the_front(book, monkeypatch):
    sent = []
    d = g._Dns()
    d.tr = type("T", (), {"sendto": lambda self, data, addr: sent.append(data)})()
    monkeypatch.setattr(g, "RATE", {})
    d.datagram_received(_query("store.game.example"), ("198.51.100.7", 5000))
    d.datagram_received(_query("store.game.example", 28), ("198.51.100.7", 5000))
    assert sent[0].endswith(socket.inet_aton("203.0.113.9")) and sent[1][6:8] == b"\x00\x00"


# ------------------------------------------------------------------ the panel
def _front_world(monkeypatch):
    """The world of test_gamedns, whose foreign server can also be a front."""
    w = _world(monkeypatch)
    w.update(front="", fstats={}, ports=[])
    script, action = gd.run_script, gd.run_action

    def run_script(node, name, params=None, timeout=40):
        if node.host == "203.0.113.9" and w.get("front_fail"):
            raise ssh.SSHError("no answer")

        out = script(node, name, params, timeout)
        return out.replace("GDNS_END", "\n".join([f"GDNS_FRONT {w['front']}", "GDNS_FSTATS " + json.dumps(w["fstats"]), "GDNS_PORTS " + " ".join(w["ports"]), "GDNS_END"])) if node.host == "203.0.113.9" else out

    def run_action(node, name, params=None, timeout=90):
        out = action(node, name, params, timeout)

        if name == "gdns_put" and params["FILE"] == "front.json":
            w["fstats"]["rev"] = json.loads(w["wrote"][-1][2])["rev"]

        if (params or {}).get("ROLE") == "front":
            w["front"] = "active" if name == "gdns_unit" else ""

        return out

    monkeypatch.setattr(gd, "run_script", run_script)
    monkeypatch.setattr(gd, "run_action", run_action)
    gd._MEM.update(front={}, front_up={})
    return w


def test_a_front_is_put_on_a_free_server_abroad_for_chosen_customers(monkeypatch):
    w = _front_world(monkeypatch)

    with pytest.raises(ValueError, match="node first"):
        gd.set_front(w["ex"], [])

    gd.add_node(w["ir"], w["ex"])
    a, b = gd.add_customer("A", days=0, max_ips=1), gd.add_customer("B", days=0, max_ips=1)
    gd.edit_customer(a["id"], ips=["198.51.100.40"])

    with pytest.raises(ValueError, match="abroad"):
        gd.set_front(w["ir"], [])

    with pytest.raises(ValueError, match="no customer"):
        gd.set_front(w["ex"], [99])

    w["ports"] = ["caddy"]

    with pytest.raises(ValueError, match="in use by caddy"):
        gd.set_front(w["ex"], [])

    assert st.get("gamedns")["front"] == {} and "front" not in [r for _, r in w["units"]]
    w["ports"] = []
    del w["wrote"][:]
    s = gd.set_front(w["ex"], [a["id"]])
    assert [(h, f) for h, f, _ in w["wrote"]] == [("203.0.113.9", "node.py"), ("203.0.113.9", "front.json")] and w["units"][-1] == ("203.0.113.9", "front")
    doc = json.loads(w["wrote"][1][2])
    assert doc["role"] == "front" and doc["self"] == "203.0.113.9" and doc["probe"] == doc["always"] == ["203.0.113.5"] and [c["id"] for c in doc["customers"]] == [a["id"]] and doc["customers"][0]["ips"] == ["198.51.100.40"]
    assert a["key"] not in json.dumps(doc) and s["front"]["server"] == "de1" and s["front"]["for"] == [a["id"]]
    del w["wrote"][:]
    gd.run()
    assert [(h, f) for h, f, _ in w["wrote"]] == [("203.0.113.5", "state.json")] and json.loads(w["wrote"][0][2])["front"] == {"ip": "203.0.113.9", "for": [a["id"]]}
    del w["wrote"][:]
    gd.run()
    assert w["wrote"] == []
    gd.set_front(w["ex"], "all")          # only for whom changed: nothing is installed again, the front learns it before the nodes
    assert w["wrote"] == []
    gd.run()
    assert [f for _, f, _ in w["wrote"]] == ["front.json", "state.json"] and len(json.loads(w["wrote"][0][2])["customers"]) == 2
    assert b["id"] != a["id"]


def test_what_the_front_carries_is_the_use_of_the_customer(monkeypatch):
    w = _front_world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    a = gd.add_customer("A", days=0, max_ips=1)
    gd.set_front(w["ex"], [a["id"]])
    gd.run()
    w["fstats"]["by_customer"] = {str(a["id"]): 700}
    w["stats"]["by_customer"] = {str(a["id"]): 50}
    gd.run()
    assert st.get("gamedns")["customers"][0]["used"] == 750
    gd.run()
    assert st.get("gamedns")["customers"][0]["used"] == 750


def test_a_front_that_fails_is_told_once_and_the_nodes_are_still_served(monkeypatch):
    w = _front_world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    gd.set_front(w["ex"], "all")
    gd.run()
    w["stats"]["front"] = {"up": True, "bad": []}
    gd.run()
    assert gd.state()["nodes"][0]["front_up"] is True
    w["front_fail"], w["stats"]["front"] = True, {"up": False, "bad": ["game.example"]}
    gd.add_customer("later", days=0, max_ips=1)
    del w["wrote"][:]
    gd.run()
    gd.run()
    assert ("203.0.113.5", "state.json") in [(h, f) for h, f, _ in w["wrote"]] and gd.state()["front"]["error"] and gd.state()["nodes"][0]["front_bad"] == ["game.example"]
    w["front_fail"], w["stats"]["front"] = False, {"up": True, "bad": []}
    gd.run()

    with session() as db:
        texts = [e.text for e in db.query(Event)]

    assert sum("does not work" in t for t in texts) == 1 and sum("works again" in t for t in texts) == 1
    assert sum("does not answer from there" in t for t in texts) == 1


def test_taking_the_front_away_tells_the_nodes_first(monkeypatch):
    w = _front_world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    a = gd.add_customer("A", days=0, max_ips=1)
    gd.set_front(w["ex"], [a["id"]])
    gd.remove_customer(a["id"])
    assert st.get("gamedns")["front"]["for"] == []
    del w["wrote"][:]
    assert gd.set_front(0, [])["front"] is None
    assert [(h, f) for h, f, _ in w["wrote"]] == [("203.0.113.5", "state.json")] and "front" not in json.loads(w["wrote"][0][2]) and w["removed"] == [("203.0.113.9", "front")]


def test_a_new_version_of_the_panel_puts_the_program_on_the_front_again(monkeypatch):
    w = _front_world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    gd.set_front(w["ex"], "all")
    gd.run()
    del w["wrote"][:]
    monkeypatch.setattr(gd, "code_rev", lambda: "another-revision")
    gd.run()
    assert [f for _, f, _ in w["wrote"]][:2] == ["node.py", "front.json"] and st.get("gamedns")["front"]["code_rev"] == "another-revision"
    del w["wrote"][:]
    gd.run()
    assert w["wrote"] == [] and NOW


def test_without_a_front_nothing_of_it_is_in_a_document():
    c = gd.conf({"nodes": [{"server_id": 5, "self": "8.8.8.8"}]})
    assert c["front"] == {} and "front" not in gd.node_state(c, c["nodes"][0])
    c["front"] = gd.front_of({"server_id": 9, "ip": "8.8.4.4", "for": []})
    assert "front" not in gd.node_state(c, c["nodes"][0])          # set up, for nobody yet
    assert gd.front_of({"server_id": 9, "ip": "8.8.4.4", "for": [3, 1, 3, True, "x"]})["for"] == [1, 3] and gd.front_of("nonsense") == {} and gd.front_of({"server_id": 9}) == {}


def test_the_api_and_the_actions_know_the_front(client, monkeypatch):
    w = _front_world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    r = client.put("/api/gamedns/front", json={"server_id": w["ex"], "who": "all"})
    assert r.status_code == 200 and r.json()["front"]["for"] == "all"
    assert client.put("/api/gamedns/front", json={"server_id": w["ex"], "who": "some"}).status_code == 422
    assert client.put("/api/gamedns/front", json={"server_id": w["ir"], "who": []}).status_code == 400
    assert re.fullmatch(ssh.ACTIONS["gdns_put"][1]["FILE"], "front.json") and all(re.fullmatch(ssh.ACTIONS[a][1]["ROLE"], "front") for a in ("gdns_unit", "gdns_remove"))
    look = gd.parse_look('GDNS_FRONT active\nGDNS_FSTATS {"rev": "a"}\nGDNS_PORTS caddy nginx\nGDNS_END')
    assert look["front"] == "active" and look["fstats"] == {"rev": "a"} and look["ports"] == ["caddy", "nginx"]


# ------------------------------------------------------------------ 1.69.426: "only" - nothing of a game ever passes Iran
def test_with_only_the_node_never_answers_with_its_own_address_and_never_carries(book, monkeypatch):
    """The owner, 2026-12-29: "in no way do I want the traffic to come onto Iran so that it gets heavy - only the small requests come to Iran"."""
    book.load(_state(front={"ip": "203.0.113.9", "for": "all"}, carry=False))
    assert g.answer_ip(7, "198.51.100.7", "store.game.example") == "203.0.113.9" and g.answer_ip(8, "198.51.100.8", "game.example") == "203.0.113.9"
    g.FRONT["up"] = False
    assert g.answer_ip(7, "198.51.100.7", "game.example") is None          # the front does not answer: NOT this server's address
    sent, passed = [], []
    d = g._Dns()
    d.tr = type("T", (), {"sendto": lambda self, data, addr: sent.append(data)})()
    monkeypatch.setattr(g, "RATE", {})
    monkeypatch.setitem(g.STATS, "forwarding", 0)          # (the question that is passed on is never run here: the count of this test is put back)
    monkeypatch.setattr(g.asyncio, "ensure_future", lambda coro: passed.append(coro.close()))
    d.datagram_received(_query("store.game.example"), ("198.51.100.7", 5000))
    assert sent == [] and len(passed) == 1          # the game's name is asked of the resolvers like every other name: its real address
    g.FRONT.update(up=True, bad={"game.example"})
    assert g.answer_ip(7, "198.51.100.7", "a.game.example") is None          # a name that does not come through the front: its real address too, never through Iran
    g.FRONT["bad"] = set()
    r = book.register(8, "198.51.100.31")
    assert g.answer_ip(8, r["ip"], "game.example") is None          # registered a moment ago, the front does not know him yet: no detour through Iran meanwhile
    carried = []

    async def carry(*a):
        carried.append(a)

    monkeypatch.setattr(g, "_carry", carry)

    class W:
        closed = False

        def get_extra_info(self, k):
            return ("198.51.100.7", 5)

        def write(self, d):
            pass

        async def drain(self):
            pass

        def close(self):
            self.closed = True

    class R:
        def __init__(self, data):
            self.data = data

        async def readexactly(self, n):
            out, self.data = self.data[:n], self.data[n:]
            return out

        async def read(self, n):
            out, self.data = self.data[:n], self.data[n:]
            return out

    w = W()
    asyncio.run(g._tls(R(g.client_hello("store.game.example")), w))
    assert carried == [] and w.closed          # a connection that still comes (an answer of a minute ago) is closed, not carried
    w = W()
    asyncio.run(g._http(R(b"GET / HTTP/1.1\r\nHost: store.game.example\r\n\r\n"), w))
    assert carried == [] and w.closed
    book.load(_state(front={"ip": "203.0.113.9", "for": "all"}))          # without "only" the same connection is carried, as always
    w = W()
    asyncio.run(g._tls(R(g.client_hello("store.game.example")), w))
    assert len(carried) == 1


def test_only_is_for_everybody_and_reaches_the_nodes_and_never_the_front(monkeypatch):
    w = _front_world(monkeypatch)
    gd.add_node(w["ir"], w["ex"])
    a, b = gd.add_customer("A", days=0, max_ips=1), gd.add_customer("B", days=0, max_ips=1)
    out = gd.set_front(w["ex"], [a["id"]], only=True)
    assert out["front"]["only"] is True and out["front"]["for"] == "all"          # nobody is left on the way through Iran
    c = gd.conf(st.get("gamedns"))
    doc = gd.node_state(c, c["nodes"][0])
    assert doc["carry"] is False and doc["front"] == {"ip": c["front"]["ip"], "for": "all"}
    fdoc = gd.front_state(c)
    assert "carry" not in fdoc and [x["id"] for x in fdoc["customers"]] == [a["id"], b["id"]]          # the front itself carries, that is its work
    with session() as db:
        assert any("nothing of a game passes Iran" in e.text for e in db.scalars(select(Event)))
    out = gd.set_front(w["ex"], [a["id"]])
    assert out["front"]["only"] is False and out["front"]["for"] == [a["id"]] and "carry" not in gd.node_state(gd.conf(st.get("gamedns")), c["nodes"][0])
    gd.set_front(w["ex"], "all", only=True)
    gd.set_front(0, [])
    c = gd.conf(st.get("gamedns"))
    assert c["front"] == {} and "carry" not in gd.node_state(c, c["nodes"][0])          # no front any more: the games go through Iran again, as the Log says
