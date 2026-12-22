"""The gaming DNS as it runs on a server (nikatel/gamedns_node.py): the pure pieces, the book of customers and addresses, the page's two calls, and one whole round on the loopback - a DNS query,
a TLS hello and a plain request carried through an exit to a "game" that listens here."""
import asyncio
import json
import socket
import struct

import pytest

from nikatel import gamedns_node as g


def _query(name: str, qtype: int = 1, qid: int = 0x1234) -> bytes:
    q = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00"
    return struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0) + q + struct.pack("!HH", qtype, 1)


def _hello(name: str) -> bytes:
    sni = struct.pack("!HBH", len(name) + 3, 0, len(name)) + name.encode()
    ext = struct.pack("!HH", 0x000A, 2) + b"\x00\x00" + struct.pack("!HH", 0, len(sni)) + sni
    body = b"\x03\x03" + b"r" * 32 + b"\x00" + struct.pack("!H", 2) + b"\x13\x01" + b"\x01\x00" + struct.pack("!H", len(ext)) + ext
    hs = b"\x01" + struct.pack("!I", len(body))[1:] + body
    return b"\x16\x03\x01" + struct.pack("!H", len(hs)) + hs


def _state(**over) -> dict:
    s = {"rev": 1, "self": "192.0.2.1", "names": ["game.example", "login.play.example"], "upstream": [], "exits": [], "dns": ["192.0.2.1", "192.0.2.2"], "always": [], "reg_seen": 0,
         "customers": [{"id": 7, "name": "A", "key": g.key_hash("key-of-seven"), "max": 2, "until": 0, "ips": ["198.51.100.7"]}, {"id": 8, "name": "B", "key": g.key_hash("key-of-eight"), "max": 1, "until": 0, "ips": []}]}
    s.update(over)
    return s


@pytest.fixture
def book(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "public_v4", lambda ip: ip.count(".") == 3 and not ip.startswith("10."))          # (the documentation addresses of the tests are not "global")
    monkeypatch.setattr(g, "VAR", str(tmp_path))
    b = g.Book()
    monkeypatch.setattr(g, "BOOK", b)
    b.load(_state())
    return b


# ------------------------------------------------------------------ pure
def test_a_question_is_read_and_anything_else_is_not():
    assert g.parse_question(_query("Login.Game.Example", 28))[:3] == ("login.game.example", 28, 1)
    assert g.parse_question(b"\x00" * 5) is None
    answer = bytearray(_query("game.example"))
    answer[2] |= 0x80
    assert g.parse_question(bytes(answer)) is None          # an answer is never answered
    assert g.parse_question(_query("game.example")[:-3]) is None


def test_our_answer_carries_our_address_and_the_asker_s_id():
    q = _query("store.game.example", 1, 0xBEEF)
    end = g.parse_question(q)[3]
    a = g.own_answer(q, end, "192.0.2.1")
    assert a[:2] == b"\xbe\xef" and a[2] & 0x80 and a[3] & 0x0F == 0 and a[6:8] == b"\x00\x01"
    assert a.endswith(socket.inet_aton("192.0.2.1")) and q[12:end] in a
    none = g.own_answer(q, end, None)
    assert none[6:8] == b"\x00\x00" and none[3] & 0x0F == 0 and len(none) == end          # "no such record", not an error: the game takes the IPv4 answer


def test_a_name_under_a_listed_name_is_on_the_list_and_a_lookalike_is_not():
    names = frozenset(["game.example", "login.play.example"])
    assert g.on_list("game.example", names) and g.on_list("a.b.GAME.example.", names)
    assert not g.on_list("notgame.example", names) and not g.on_list("play.example", names) and not g.on_list("example", names)
    assert not g.on_list("game.example.evil.test", names)


def test_the_name_is_read_from_a_tls_hello():
    assert g.sni_of(_hello("store.game.example")) == "store.game.example"
    assert g.sni_of(b"GET / HTTP/1.1\r\n\r\n") == "" and g.sni_of(_hello("x.example")[:30]) == ""


def test_the_head_of_a_plain_request():
    assert g.head_of(b"GET /a?b=1 HTTP/1.1\r\nHost: Game.Example:80\r\nX: y\r\n\r\nbody") == ("GET", "/a?b=1", "game.example")
    assert g.head_of(b"nonsense\r\n\r\n") is None


# ------------------------------------------------------------------ the book
def test_only_registered_addresses_are_let_in(book):
    assert book.allowed("198.51.100.7") and not book.allowed("198.51.100.8")
    book.load(_state(always=["203.0.113.5"]))
    assert book.allowed("203.0.113.5")          # the panel's own address, for its health check


def test_a_customer_who_ran_out_or_is_switched_off_is_not_let_in(book):
    s = _state()
    s["customers"][0]["until"] = 900
    book.load(s)
    assert book.allowed("198.51.100.7", now=800) and book.customer("key-of-seven", now=800) is not None
    assert not book.allowed("198.51.100.7", now=1000) and book.customer("key-of-seven", now=1000) is None          # looked at when he comes: no new document is needed for his time to end
    s["customers"] = s["customers"][1:]          # (a customer who is switched off is not in the document at all)
    book.load(s)
    assert not book.allowed("198.51.100.7") and book.customer("key-of-seven") is None


def test_a_broken_document_leaves_the_last_good_one_in_use(book):
    bad = _state(names=["other.example"])
    bad["customers"].append({"name": "no id"})

    with pytest.raises(KeyError):
        book.load(bad)

    assert book.wanted("www.game.example") and book.allowed("198.51.100.7") and book.customer("key-of-eight") is not None


def test_registering_keeps_the_newest_addresses_a_customer_may_have(book):
    book.register(7, "198.51.100.20", now=1001)
    assert book.ips[7] == ["198.51.100.7", "198.51.100.20"]
    book.register(7, "198.51.100.21", now=1002)
    assert book.ips[7] == ["198.51.100.20", "198.51.100.21"] and not book.allowed("198.51.100.7")          # he may have two: the oldest went


def test_a_registration_stays_until_the_panel_says_it_has_read_it(book):
    r = book.register(8, "198.51.100.30", now=1005)
    book.load(_state())          # a state the panel wrote before it read this node
    assert book.allowed("198.51.100.30") and book.local == [r]
    s = _state(reg_seen=r["t"])
    s["customers"][1]["ips"] = ["198.51.100.31"]          # the panel read it - and he registered a newer one on the other node meanwhile
    book.load(s)
    assert book.local == [] and book.ips[8] == ["198.51.100.31"] and not book.allowed("198.51.100.30")
    late = book.register(8, "198.51.100.32", now=5)          # the clock of the server stepped back: still later than what the panel has taken in
    assert late["t"] > r["t"]


# ------------------------------------------------------------------ the page's calls
def test_the_page_tells_a_customer_his_address_and_registers_it(book):
    code, d = g.page_call("POST", "/gdns/me", json.dumps({"key": "key-of-eight"}).encode(), "198.51.100.40")
    assert code == 200 and d["ok"] and d["ip"] == "198.51.100.40" and not d["registered"] and d["dns"] == ["192.0.2.1", "192.0.2.2"]
    code, d = g.page_call("POST", "/gdns/register", json.dumps({"key": "key-of-eight"}).encode(), "198.51.100.40")
    assert code == 200 and d["registered"] and book.allowed("198.51.100.40")
    assert json.loads((__import__("pathlib").Path(g.VAR) / "reg.jsonl").read_text().splitlines()[0])["ip"] == "198.51.100.40"


def test_a_wrong_key_registers_nothing_and_learns_nothing(book):
    code, d = g.page_call("POST", "/gdns/register", json.dumps({"key": "guess"}).encode(), "198.51.100.41")
    assert code == 403 and not book.allowed("198.51.100.41") and set(d) == {"ok", "ip", "error"}
    assert g.page_call("POST", "/gdns/me", b"{not json", "198.51.100.41")[0] == 400


def test_an_address_of_another_customer_or_a_private_one_is_refused(book):
    assert g.page_call("POST", "/gdns/register", json.dumps({"key": "key-of-eight"}).encode(), "198.51.100.7")[1]["error"] == "taken"
    assert g.page_call("POST", "/gdns/register", json.dumps({"key": "key-of-eight"}).encode(), "10.0.0.5")[1]["error"] == "address"
    assert book.ips[7] == ["198.51.100.7"]


def test_only_the_address_a_customer_comes_from_is_registered_never_one_he_names(book):
    code, _ = g.page_call("POST", "/gdns/register", json.dumps({"key": "key-of-eight", "ip": "198.51.100.99"}).encode(), "198.51.100.43")
    assert code == 200 and book.ips[8] == ["198.51.100.43"] and not book.allowed("198.51.100.99")          # (else one key would open the DNS for a stranger's address)
    assert "regm" not in g.__loader__.get_data(g.__file__.replace("gamedns_node.py", "gamedns_page.html")).decode()


def test_a_long_answer_goes_back_cut_short_and_marked():
    q = _query("big.example", 16, 0x7777)
    end = g.parse_question(q)[3]
    a = g.cut_short(q, end)
    assert a[:2] == b"\x77\x77" and a[2] & 0x02 and a[2] & 0x80 and a[4:12] == b"\x00\x01\x00\x00\x00\x00\x00\x00" and a[12:] == q[12:end] and len(a) < g.ANSWER_MAX


# ------------------------------------------------------------------ one whole round on the loopback
def test_a_game_is_answered_and_carried_and_a_stranger_gets_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "VAR", str(tmp_path))
    monkeypatch.setattr(g, "public_v4", lambda ip: True)
    b = g.Book()
    monkeypatch.setattr(g, "BOOK", b)
    got: dict = {}

    async def game(r, w):          # the "game server": says what it was sent
        d = await r.read(4096)
        w.write(b"GAME:" + d[:5])
        await w.drain()
        w.close()

    async def fake_lookup(host, port, **kw):
        got["asked"] = host
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", got["game_port"]))]

    async def round_():
        loop = asyncio.get_running_loop()
        gs = await asyncio.start_server(game, "127.0.0.1", 0)
        got["game_port"] = gs.sockets[0].getsockname()[1]
        monkeypatch.setattr(loop, "getaddrinfo", fake_lookup)
        real_open = asyncio.open_connection

        async def open_(host, port, **kw):          # the exit asks for port 443 of the game: the test's game listens on another one
            return await real_open(host, got["game_port"] if port in (80, 443) else port, **kw)

        monkeypatch.setattr(g.asyncio, "open_connection", open_)
        g.EXIT["from"] = ["127.0.0.1"]
        ex = await asyncio.start_server(g._exit, "127.0.0.1", 0)
        tls = await asyncio.start_server(g._tls, "127.0.0.1", 0)
        http = await asyncio.start_server(g._http, "127.0.0.1", 0)
        tr, _ = await loop.create_datagram_endpoint(g._Dns, local_addr=("127.0.0.1", 0))
        dns_port = tr.get_extra_info("sockname")[1]

        async def ask(q):
            fut = loop.create_future()
            t, _ = await loop.create_datagram_endpoint(lambda: g._Ask(fut), remote_addr=("127.0.0.1", dns_port))
            t.sendto(q)

            try:
                return await asyncio.wait_for(fut, 0.6)
            except asyncio.TimeoutError:
                return None
            finally:
                t.close()

        async def talk(port, first):
            r, w = await real_open("127.0.0.1", port)
            w.write(first)
            await w.drain()

            try:
                out = await asyncio.wait_for(r.read(100), 3)
            except ConnectionError:          # closed on us with our bytes unread: the same "nothing"
                out = b""

            w.close()
            return out

        # a stranger: no DNS answer, no connection carried
        b.load(_state(exits=[["127.0.0.1", ex.sockets[0].getsockname()[1]]]))
        assert await ask(_query("store.game.example")) is None
        assert await talk(tls.sockets[0].getsockname()[1], _hello("store.game.example")) == b""

        # a registered address
        b.load(_state(exits=[["127.0.0.1", ex.sockets[0].getsockname()[1]]], always=["127.0.0.1"]))
        a = await ask(_query("store.game.example"))
        assert a is not None and a.endswith(socket.inet_aton("192.0.2.1"))
        assert (await ask(_query("store.game.example", 28)))[6:8] == b"\x00\x00"
        assert await ask(_query("other.example")) is None          # (no resolver in this test: nothing comes back, and nothing breaks)
        assert await ask(_query("store.game.example", 255)) is None          # "everything about this name" is never answered
        assert g.STATS["forwarding"] == 0 and g.STATS["waiting"] == 0
        assert await talk(tls.sockets[0].getsockname()[1], _hello("store.game.example")) == b"GAME:\x16\x03\x01" + _hello("store.game.example")[3:5]
        assert got["asked"] == "store.game.example"
        assert await talk(http.sockets[0].getsockname()[1], b"GET / HTTP/1.1\r\nHost: cdn.game.example\r\n\r\n") == b"GAME:GET /"
        # a name that is not on the list is never carried, registered or not
        got["asked"] = ""
        assert await talk(tls.sockets[0].getsockname()[1], _hello("bank.example")) == b"" and got["asked"] == ""
        # the exit takes a name only, on the two ports only
        assert await talk(ex.sockets[0].getsockname()[1], b"C 192.0.2.9 443\n") == b""
        assert await talk(ex.sockets[0].getsockname()[1], b"C game.example 22\n") == b""
        # the page is there for anybody, and its calls answer
        page = await talk(http.sockets[0].getsockname()[1], b"GET /nothing HTTP/1.1\r\nHost: 192.0.2.1\r\n\r\n")
        assert page.startswith(b"HTTP/1.1 404")
        body = json.dumps({"key": "key-of-eight"}).encode()
        me = await talk(http.sockets[0].getsockname()[1], b"POST /gdns/me HTTP/1.1\r\nHost: 192.0.2.1\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        assert me.startswith(b"HTTP/1.1 200")

        for s in (gs, ex, tls, http):
            s.close()

        tr.close()

    asyncio.run(round_())
