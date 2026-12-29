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


def test_an_address_another_customer_holds_is_shared_and_a_private_one_is_refused(book):
    """1.69.426: two customers behind one address of a provider, or a line that got the old address of another customer, both register; until then the second one was told "taken" for good."""
    code, d = g.page_call("POST", "/gdns/register", json.dumps({"key": "key-of-eight"}).encode(), "198.51.100.7")
    assert code == 200 and d["registered"] and book.ips[7] == ["198.51.100.7"] and book.ips[8] == ["198.51.100.7"] and book.allow["198.51.100.7"] == [7, 8]
    assert g.page_call("POST", "/gdns/register", json.dumps({"key": "key-of-eight"}).encode(), "10.0.0.5")[1]["error"] == "address"
    assert book.who("198.51.100.7") == 7          # the use counts for the one who was there first ...
    book.until[7] = 1
    assert book.who("198.51.100.7") == 8 and book.allowed("198.51.100.7")          # ... and when his time is over the address still opens for the other
    book.until[8] = 1
    assert book.who("198.51.100.7") is None and not book.allowed("198.51.100.7")
    book.until.update({7: 0, 8: 0})
    book.over = frozenset({7})
    assert book.who("198.51.100.7") == 8          # one who used up his share of today does not close the address for the other
    book.over = frozenset()
    g.page_call("POST", "/gdns/remove", json.dumps({"key": "key-of-eight", "ip": "198.51.100.7"}).encode(), "198.51.100.7")
    assert book.ips[8] == [] and book.ips[7] == ["198.51.100.7"] and book.allowed("198.51.100.7")          # he takes away HIS registration only


def test_a_customer_takes_an_address_of_his_away_and_only_his_own(book):
    call = lambda path, key, peer, **more: g.page_call("POST", path, json.dumps({"key": key, **more}).encode(), peer)
    assert call("/gdns/register", "key-of-eight", "198.51.100.50")[1]["ips"] == ["198.51.100.50"]
    code, d = call("/gdns/remove", "key-of-eight", "198.51.100.77", ip="198.51.100.7")          # the address of another customer: nothing happens
    assert code == 200 and d["ips"] == ["198.51.100.50"] and book.allowed("198.51.100.7") and book.ips[7] == ["198.51.100.7"]
    code, d = call("/gdns/remove", "key-of-eight", "198.51.100.77", ip="198.51.100.50")          # his own, from another line (the old one is gone: that is why he removes it)
    assert code == 200 and d["ips"] == [] and not d["registered"] and not book.allowed("198.51.100.50")
    assert book.local[-1]["del"] == 1 and book.local[-1]["ip"] == "198.51.100.50" and book.local[-1]["t"] > book.local[-2]["t"]
    lines = [json.loads(ln) for ln in (__import__("pathlib").Path(g.VAR) / "reg.jsonl").read_text().splitlines()]
    assert [(r["ip"], r.get("del", 0)) for r in lines] == [("198.51.100.50", 0), ("198.51.100.50", 1)]          # kept for the panel, like a registration
    assert call("/gdns/remove", "guess", "198.51.100.77", ip="198.51.100.7")[0] == 403 and book.allowed("198.51.100.7")
    assert call("/gdns/remove", "key-of-eight", "198.51.100.77")[1]["ok"] is True          # no address named: nothing to do


def test_what_was_taken_away_stays_away_until_the_panel_has_read_it_and_after(book):
    book.register(8, "198.51.100.60", now=2000)
    gone = book.forget(8, "198.51.100.60", now=2001)
    s = _state()
    s["customers"][1]["ips"] = ["198.51.100.60"]          # a state the panel wrote after the registration and before it read the removal
    s["reg_seen"] = 2000
    book.load(s)
    assert book.local == [gone] and not book.allowed("198.51.100.60") and book.ips[8] == []
    book.load(_state(reg_seen=gone["t"]))          # the panel has taken it in: its own list says the same
    assert book.local == [] and not book.allowed("198.51.100.60")
    book.register(8, "198.51.100.60", now=2005)          # he may register it again
    assert book.allowed("198.51.100.60")


def test_a_full_customer_replaces_his_oldest_address_and_the_page_says_so(book):
    reg = lambda peer: g.page_call("POST", "/gdns/register", json.dumps({"key": "key-of-eight"}).encode(), peer)[1]
    assert reg("198.51.100.61")["ips"] == ["198.51.100.61"]
    d = reg("198.51.100.62")          # he may have one: the new line takes the place of the old one
    assert d["ips"] == ["198.51.100.62"] and d["registered"] and d["max"] == 1 and not book.allowed("198.51.100.61")
    page = g.__loader__.get_data(g.__file__.replace("gamedns_node.py", "gamedns_page.html")).decode()
    assert "/gdns/remove" in page and "جایگزین کردن با آی‌پی فعلی" in page and "آی‌پی‌های ثبت‌شده" in page and "مطمئنید" in page
    assert "تا آی‌پی‌ت رو ثبت نکنی، DNS اصلاً کار نمی‌کنه و بازی باز نمی‌شه." in page and ".mine .none{justify-content:center;text-align:center;color:var(--warn)" in page          # the empty list says what it costs, in the warning colour
    assert page.count("<section id=") == 3 and 'id="tabs"' in page and page.count("data-t=") >= 3 and "position:sticky" in page and '<section id="t-setup" hidden>' in page          # three buttons in a header that stays on top: register, set up, when it does not work
    assert page.count("آموزش وارد کردن DNS") == 2 and "راه‌اندازی" not in page and "نحوه فعالسازی" not in page          # the owner's own words for that part, on its button and its heading
    assert 'rel="icon"' in page and "backdrop-filter" in page and "prefers-reduced-motion" in page and "function art(" in page          # its own icon, glass, still for who asks for it, a picture behind it
    assert g._mine({"id": 8}, "198.51.100.1")["art"] == [] and isinstance(g._mine({"id": 8}, "198.51.100.1")["hist"], list)
    assert '"PRIMARY" : "SECONDARY"' in page and "DNS اصلی" not in page and "PRIMARY در خانهٔ اول و SECONDARY در خانهٔ دوم" in page          # the two addresses by the names a device shows
    assert page.count("<details>") >= 3 and page.count('<button data-d="') == 7 and "Primary DNS" in page and "دو آدرس DNS" not in page          # how to set it on each device, what to do when it does not work


def test_the_page_shows_a_customer_the_last_ten_addresses_he_registered(book, monkeypatch):
    monkeypatch.setattr(g, "HIST", {})
    now = [1000]
    monkeypatch.setattr(g.time, "time", lambda: now[0])
    reg = lambda key, peer: g.page_call("POST", "/gdns/register", json.dumps({"key": key}).encode(), peer)[1]

    for i in range(12):
        now[0] += 60
        d = reg("key-of-eight", f"198.51.100.{100 + i}")

    assert [h[1] for h in d["hist"]] == [f"198.51.100.{100 + i}" for i in range(11, 1, -1)] and d["hist"][0][0] == 1000 + 12 * 60          # ten, the newest first, each with its moment
    assert reg("key-of-eight", "198.51.100.111")["hist"] == d["hist"]          # the one he already has is not written again
    assert reg("key-of-seven", "198.51.100.90")["hist"] == [[now[0], "198.51.100.90"]]          # nobody sees the addresses of another
    kept = json.loads((__import__("pathlib").Path(g.VAR) / "hist.json").read_text())
    assert len(kept["8"]) == 10 and kept["7"] == [[now[0], "198.51.100.90"]]
    g.HIST.clear()
    g._load_local()          # after a restart of the service they are still there
    assert g.page_call("POST", "/gdns/me", json.dumps({"key": "key-of-eight"}).encode(), "198.51.100.1")[1]["hist"] == d["hist"]
    page = g.__loader__.get_data(g.__file__.replace("gamedns_node.py", "gamedns_page.html")).decode()
    assert 'id="hb"' in page and 'id="hist" hidden' in page and "d.hist" in page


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
            t, _ = await loop.create_datagram_endpoint(lambda: g._Ask(fut, q), remote_addr=("127.0.0.1", dns_port))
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


# ------------------------------------------------------------------ the page under its own name, over TLS
def _self_signed(path, host):
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(5).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=5)).add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False).sign(key, hashes.SHA256()))
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def test_plain_http_proves_the_name_and_shows_the_way_to_the_page_s_own_name(book, monkeypatch, tmp_path):
    monkeypatch.setattr(g, "CONF", str(tmp_path))
    monkeypatch.setattr(g, "TLS", {"ctx": None, "mtime": 0.0, "fp": ""})
    (tmp_path / "page.html").write_text("<html>the page</html>")
    book.load(_state(host="dns.game.example", acme={"token_12345": "token_12345.print"}))
    assert g.page_host() == ""          # a name without a certificate changes nothing
    a = g.page_answer("GET", "/k/key-of-eight", b"", "198.51.100.9")
    assert a.startswith(b"HTTP/1.1 200") and b"the page" in a and b"Referrer-Policy: no-referrer" in a and b"X-Frame-Options: DENY" in a and b"Strict-Transport" not in a
    a = g.page_answer("GET", "/.well-known/acme-challenge/token_12345", b"", "198.51.100.9")
    assert a.startswith(b"HTTP/1.1 200") and a.endswith(b"\r\n\r\ntoken_12345.print")
    assert g.page_answer("GET", "/.well-known/acme-challenge/another_token", b"", "198.51.100.9").startswith(b"HTTP/1.1 404")
    assert g.page_answer("GET", "/.well-known/acme-challenge/token_12345", b"", "198.51.100.9", True).startswith(b"HTTP/1.1 404")          # the proof is asked for on plain HTTP only
    _self_signed(tmp_path / "tls.pem", "dns.game.example")
    g._read_tls()
    assert g.page_host() == "dns.game.example" and len(g.TLS["fp"]) == 16
    a = g.page_answer("GET", "/k/key-of-eight?x=1", b"", "198.51.100.9")
    assert a.startswith(b"HTTP/1.1 301") and b"Location: https://dns.game.example/k/key-of-eight\r\n" in a
    a = g.page_answer("GET", "/k/key-of-eight", b"", "198.51.100.9", True)
    assert a.startswith(b"HTTP/1.1 200") and b"Strict-Transport-Security: max-age=15552000" in a and b"the page" in a
    assert g.page_answer("POST", "/gdns/me", json.dumps({"key": "key-of-eight"}).encode(), "198.51.100.9").startswith(b"HTTP/1.1 200")          # the page's calls still answer on plain HTTP
    (tmp_path / "tls.pem").write_text("not a certificate")
    __import__("os").utime(tmp_path / "tls.pem", (1, 1))
    g._read_tls()
    assert g.page_host() == "dns.game.example"          # one that cannot be read leaves the last good one in use
    (tmp_path / "tls.pem").unlink()
    g._read_tls()
    assert g.page_host() == "" and g.TLS["fp"] == ""


def test_the_page_is_served_over_tls_under_its_name_and_a_stranger_still_reaches_no_game(monkeypatch, tmp_path):
    import ssl

    monkeypatch.setattr(g, "VAR", str(tmp_path))
    monkeypatch.setattr(g, "CONF", str(tmp_path))
    monkeypatch.setattr(g, "public_v4", lambda ip: True)
    monkeypatch.setattr(g, "TLS", {"ctx": None, "mtime": 0.0, "fp": ""})
    monkeypatch.setattr(g, "PAGE_HITS", {})
    b = g.Book()
    monkeypatch.setattr(g, "BOOK", b)
    (tmp_path / "page.html").write_text("<html>the page</html>")
    _self_signed(tmp_path / "tls.pem", "dns.game.example")
    g._read_tls()
    b.load(_state(host="dns.game.example"))
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.load_verify_locations(tmp_path / "tls.pem")

    async def round_():
        tls = await asyncio.start_server(g._tls, "127.0.0.1", 0)
        port = tls.sockets[0].getsockname()[1]

        async def visit(request: bytes) -> bytes:
            r, w = await asyncio.open_connection("127.0.0.1", port, ssl=client, server_hostname="dns.game.example")
            w.write(request)
            await w.drain()
            out = await asyncio.wait_for(r.read(-1), 5)
            w.close()
            return out

        page = await visit(b"GET /k/key-of-eight HTTP/1.1\r\nHost: dns.game.example\r\n\r\n")
        assert page.startswith(b"HTTP/1.1 200") and b"the page" in page and b"Strict-Transport-Security" in page
        body = json.dumps({"key": "key-of-eight"}).encode()
        me = await visit(b"POST /gdns/register HTTP/1.1\r\nHost: dns.game.example\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        assert me.startswith(b"HTTP/1.1 200") and json.loads(me.split(b"\r\n\r\n", 1)[1])["registered"] and b.ips[8] == ["127.0.0.1"]          # the address the TLS connection came from
        # a stranger who names a game (or nothing) on this port gets nothing, as before
        b.load(_state(host="dns.game.example"))
        b.local.clear()
        b.load(_state(host="dns.game.example"))
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(_hello("store.game.example"))
        await w.drain()

        try:
            assert await asyncio.wait_for(r.read(100), 3) == b""
        except ConnectionError:
            pass

        w.close()
        assert g.STATS["waiting"] == 0
        g.PAGE_HITS["127.0.0.1"] = [int(__import__("time").time() // 60), g.PAGE_PER_MINUTE]          # past his share of the minute: closed before any handshake

        with pytest.raises((ConnectionError, ssl.SSLError, asyncio.IncompleteReadError)):
            await visit(b"GET /k/key-of-eight HTTP/1.1\r\nHost: dns.game.example\r\n\r\n")

        tls.close()

    asyncio.run(round_())


# ------------------------------------------------------------------ 1.69.393: what holds misuse back, and what is counted for each customer
class _Tr:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((data, addr))


def _fresh(monkeypatch):
    monkeypatch.setattr(g, "RATE", {})
    monkeypatch.setattr(g, "DAY_REG", {})
    monkeypatch.setattr(g, "STATS", {**g.STATS, "queries": 0, "game_queries": 0, "refused": 0, "forwarding": 0, "by_customer": {}, "q_customer": {}, "c_customer": {}, "limited": {}})


def test_an_address_has_a_share_of_questions_for_a_second_and_for_a_minute(book, monkeypatch):
    _fresh(monkeypatch)
    assert all(g.may_ask("198.51.100.7", 1000.0) for _ in range(g.PER_SECOND)) and not g.may_ask("198.51.100.7", 1000.5)
    assert g.may_ask("198.51.100.7", 1001.0) and g.may_ask("198.51.100.9", 1000.5)          # a new second; another address has its own share
    book.load(_state(limits={"qps": 25, "qpm": 200}))
    g.RATE.clear()
    got = [g.may_ask("198.51.100.7", 6000 + i // 25) for i in range(260)]          # 25 a second, second after second: the minute's share ends them
    assert got[:200] == [True] * 200 and not any(got[200:]) and g.may_ask("198.51.100.7", 6060.0)
    book.load(_state(limits={"qps": 1, "qpm": "x"}))
    assert book.limit("qps", g.PER_SECOND, 20) == 20 and book.limit("qpm", g.PER_MINUTE, 200) == g.PER_MINUTE and book.limit("reg_day", g.REG_DAY) == g.REG_DAY          # nonsense from the panel never opens the door


def test_the_questions_of_a_flood_or_a_tunnel_are_dropped_and_a_customers_questions_are_counted(book, monkeypatch):
    _fresh(monkeypatch)
    d = g._Dns()
    d.connection_made(_Tr())

    for qtype in g.NO_TYPES:
        d.datagram_received(_query("x.game.example", qtype), ("198.51.100.7", 4000))

    assert d.tr.sent == [] and g.STATS["queries"] == 0 and set(g.NO_TYPES) >= {10, 252, 255}
    d.datagram_received(_query("x.game.example"), ("198.51.100.7", 4000))
    d.datagram_received(_query("x.game.example"), ("203.0.113.77", 4000))          # a stranger: silence, and nothing counted for anybody
    assert len(d.tr.sent) == 1 and g.STATS["q_customer"] == {"7": 1} and g.STATS["refused"] == 1
    book.load(_state(limits={"qps": 20, "qpm": 200}))

    for _ in range(30):
        d.datagram_received(_query("x.game.example"), ("198.51.100.7", 4000))

    assert g.STATS["limited"]["7"] >= 9 and len(d.tr.sent) <= 21          # what a limit held back is counted for the customer: the panel shows it


def test_a_customer_over_his_share_of_today_gets_the_real_address_and_is_not_carried(book, monkeypatch):
    _fresh(monkeypatch)
    book.load(_state(over=[7]))

    async def go():
        d = g._Dns()
        d.connection_made(_Tr())
        d.datagram_received(_query("x.game.example"), ("198.51.100.7", 4000))
        await asyncio.sleep(0.05)
        return d.tr.sent

    assert asyncio.run(go()) == [] and g.STATS["game_queries"] == 0 and g.STATS["q_customer"] == {"7": 1}          # passed on like any other name (no resolver in this test: no answer), never answered with our address
    assert book.allowed("198.51.100.7") and 7 in book.over
    with pytest.raises(ValueError):          # a document that is broken is not taken (the keeper says so and goes on): the last good one stays in use
        book.load(_state(over=["nonsense"]))

    assert 7 in book.over


def test_a_customer_registers_only_so_many_new_addresses_a_day(book, monkeypatch):
    _fresh(monkeypatch)
    book.load(_state(limits={"reg_day": 2}))
    body = json.dumps({"key": "key-of-eight"}).encode()
    assert [g.page_call("POST", "/gdns/register", body, f"203.0.113.{i}")[0] for i in (1, 2, 3)] == [200, 200, 429]
    code, got = g.page_call("POST", "/gdns/register", body, "203.0.113.4")
    assert code == 429 and got["error"] == "often" and book.ips[8] == ["203.0.113.2"] and g.STATS["limited"]["8"] == 2
    assert g.page_call("POST", "/gdns/register", body, "203.0.113.2")[0] == 200          # the address he already has costs nothing
    assert g.page_call("POST", "/gdns/me", body, "203.0.113.9")[1]["ok"] is True
    assert g.may_register(8, 86400 * 30000.0) is True                                   # a new day
    book.load(_state(limits={"reg_day": 0}))
    g.DAY_REG.clear()
    assert all(g.may_register(8) for _ in range(500))                                    # 0 from the panel: no such limit


# ------------------------------------------------------------------ 1.69.394: the customer's page shows his subscription
def test_the_page_tells_a_customer_the_name_of_his_subscription(book):
    digits = 10000 + int(g.key_hash("key-of-eight")[:7], 16) % 90000
    assert g.user_name({"id": 8, "key": g.key_hash("key-of-eight"), "u": 5445}) == f"dns-5445-{digits}"
    code, d = g.page_call("POST", "/gdns/me", json.dumps({"key": "key-of-eight"}).encode(), "198.51.100.40")
    assert code == 200 and d["user"] == f"dns-8-{digits}" and d["max"] == 1 and "name" not in d          # the bot's name for him: the owner's own one (which may be a note) never leaves the panel
    assert "user" not in g.page_call("POST", "/gdns/me", json.dumps({"key": "wrong"}).encode(), "198.51.100.40")[1]


# ------------------------------------------------------------------ 1.69.420: the review of the page
def _book(*customers):
    import hashlib

    g.BOOK.local = []
    g.DAY_REG.clear()
    g.BOOK.load({"names": ["game.com"], "always": ["203.0.113.250"], "customers": [{**c, "key": hashlib.sha256(c["key"].encode()).hexdigest()[:32]} for c in customers]})


def _call(path, key, ip):
    return g.page_call("POST", path, json.dumps({"key": key}).encode(), ip)


def test_an_ended_subscription_is_said_as_that_and_holds_nobody_up(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "VAR", str(tmp_path))
    _book({"id": 1, "key": "trial-key", "max": 1, "until": 1000, "u": 555, "ips": ["8.8.4.4"]}, {"id": 2, "key": "other-key", "max": 1, "until": 0, "u": 777, "ips": []},
          {"id": 3, "key": "live-key", "max": 1, "until": 0, "u": 888, "ips": ["9.9.9.9"]}, {"id": 5, "key": "hand-key", "max": 1, "ips": []})
    assert _call("/gdns/me", "trial-key", "8.8.4.4")[1]["error"] == "ended"          # said as what it is
    assert _call("/gdns/register", "trial-key", "8.8.4.4") == (403, {"ok": False, "ip": "8.8.4.4", "error": "ended"})
    assert _call("/gdns/me", "nobody-key", "8.8.4.4")[1]["error"] == "key" and not g.BOOK.allowed("8.8.4.4")
    code, d = _call("/gdns/register", "other-key", "8.8.4.4")
    assert code == 200 and d["registered"] and g.BOOK.allowed("8.8.4.4") and g.BOOK.who("8.8.4.4") == 2
    code, d = _call("/gdns/register", "hand-key", "9.9.9.9")          # an address a LIVE customer holds: shared since 1.69.426
    assert code == 200 and d["registered"] and g.BOOK.ips[3] == ["9.9.9.9"] and g.BOOK.ips[5] == ["9.9.9.9"]
    assert _call("/gdns/register", "live-key", "203.0.113.250")[0] in (400, 403)          # the panel's own


def test_the_panels_own_address_is_never_taken(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "VAR", str(tmp_path))
    _book({"id": 1, "key": "a-key", "max": 1, "ips": []})
    g.BOOK.raw["always"] = ["1.0.0.1"]
    g.BOOK._index()
    assert _call("/gdns/register", "a-key", "1.0.0.1")[1]["error"] == "taken"


def test_a_deep_body_is_refused_in_words():
    assert g.page_call("POST", "/gdns/me", b"[" * 4096, "8.8.4.4")[0] == 400
    assert g.page_call("POST", "/gdns/me", b"[" * 2000 + b"]" * 2000, "8.8.4.4")[0] in (200, 400)


def test_only_the_answer_to_our_question_counts():
    q = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + b"\x03www\x04bank\x03com\x00\x00\x01\x00\x01"
    good = q[:2] + b"\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00" + q[12:] + b"rest"
    assert g.answers(q, good) and g.answers(q, good.replace(b"bank", b"BANK"))
    assert not g.answers(q, b"\x12\x35" + good[2:])          # another number
    assert not g.answers(q, good.replace(b"bank", b"evil"))          # another question
    assert not g.answers(q, q) and not g.answers(q, good[:14]) and not g.answers(q, b"")          # a question, a cut one, nothing


def test_the_resolver_is_asked_under_a_number_of_our_own(monkeypatch):
    import asyncio

    q = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + b"\x03www\x04bank\x03com\x00\x00\x01\x00\x01"
    seen = []

    async def go():
        loop = asyncio.get_running_loop()
        real = loop.create_datagram_endpoint

        class Up(asyncio.DatagramProtocol):
            def connection_made(self, tr):
                self.tr = tr

            def datagram_received(self, data, addr):
                seen.append(data)
                self.tr.sendto(q[:2] + b"\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00" + data[12:] + b"FALSE", addr)          # a guess with the customer's number comes first
                self.tr.sendto(data[:2] + b"\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00" + data[12:] + b"TRUE", addr)

        up, _ = await real(Up, local_addr=("127.0.0.1", 0))
        port = up.get_extra_info("sockname")[1]
        monkeypatch.setattr(loop, "create_datagram_endpoint", lambda f, remote_addr=None: real(f, remote_addr=("127.0.0.1", port)))
        monkeypatch.setattr(g.os, "urandom", lambda n: b"\xab\xcd")
        g.BOOK.raw = {"upstream": ["127.0.0.1"]}
        g.CACHE.clear()
        out = [await g._forward(q), await g._forward(b"\x99\x99" + q[2:])]
        up.close()
        return out

    a, b = asyncio.run(go())
    g.CACHE.clear()
    assert seen == [b"\xab\xcd" + q[2:]]          # our number, and the second one came from the cache
    assert a[:2] == q[:2] and a.endswith(b"TRUE") and b[:2] == b"\x99\x99" and b.endswith(b"TRUE")


def test_the_page_runs_only_its_own_script():
    import base64
    import hashlib

    from nikatel.services import gamedns

    page = gamedns.page_bytes()
    policy = g.page_policy(page)
    body = page.split(b"<script>")[1].split(b"</script>")[0]
    assert page.count(b"<script") == 1 and base64.b64encode(hashlib.sha256(body).digest()).decode() in policy and "'unsafe-inline'" not in policy.split("style-src")[0]
    assert "connect-src 'self'" in policy and "frame-ancestors 'none'" in policy and policy.endswith("\r\n") and policy.count("\r\n") == 1
    assert b"onclick=" not in page and b"onload=" not in page          # (the rule would stop them)
