#!/usr/bin/env python3
"""THE GAMING DNS of the panel, as it runs on a server (services/gamedns.py writes this file there; nothing but the standard library, so an Iran server needs no package).

Three roles, one file:

  node   on an IRAN server. A customer puts the address of this server as the DNS of his console, PC or phone - nothing is installed on his side. For the names of the games
         (the list the panel writes) the DNS answers with the address of THIS server; every other name is asked of the server's own resolvers and answered as it is. So a
         connection to a game arrives here on port 443 or 80, the name is read from it (the SNI of the TLS hello, the Host of a plain request) and, when it is a name of the
         list, it is handed to an exit abroad, which opens the real connection. A name that is not on the list is never carried: this is not an open proxy.
         WHO may use it is decided by the source address alone (a console has no place for a password): the panel writes the registered addresses, and a customer registers
         his own from the small page this program serves on port 80 with his personal key. An address that is not registered gets no DNS answer at all (no answer = nothing
         to abuse for a reflection attack) and no connection.

  exit   on a server ABROAD, listening on the inner address of the link the two servers already have. It takes "C <name> <port>\n" from the node, opens the connection
         from abroad, says "OK\n" and carries the bytes. Only names (never an address), only ports 80 and 443, never a private destination, only from the node's address.

  front  on a server ABROAD, open to the internet on 443 and 80 of its address (1.69.412; the owner, 2026-12-24: "can it be so that the traffic of Iran is not used at all?"). For the customers
         the panel chose, the node answers a game's name with the address of the FRONT, so the connection goes from the customer straight abroad and only his DNS questions touch
         Iran. The front takes the same registered addresses and the same names as a node, and opens the real connection itself. Every node asks the front every ten seconds, with
         the hello of a real game's name: when it does not come back, the node answers with its OWN address again and the games go through Iran as before, by themselves.

Files:   /etc/nikatel-gdns/state.json   written by the panel (read again within two seconds of a change)
         /etc/nikatel-gdns/page.html    the customer's page
         /etc/nikatel-gdns/exit.json    the exit's listen address and who may use it
         /etc/nikatel-gdns/front.json   the document of a front (the same shape as state.json, with "role": "front")
         /var/lib/nikatel-gdns/reg.jsonl  what customers registered here since the panel last read it (the panel reads it, puts it into the state of every node and says up
                                          to which moment it did: `reg_seen`)
         /run/nikatel-gdns/stats.json   counters for the panel"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import struct
import sys
import time

CONF = os.environ.get("NK_GDNS_CONF", "/etc/nikatel-gdns")
VAR = os.environ.get("NK_GDNS_VAR", "/var/lib/nikatel-gdns")
RUN = os.environ.get("NK_GDNS_RUN", "/run/nikatel-gdns")
IDLE = 300                # seconds a carried connection may stay silent
HELLO_WAIT = 10           # seconds to send the first bytes (the TLS hello, the request head)
ANSWER_TTL = 30           # the life of our own answer for a game's name: short, so a name taken off the list is free again soon
CACHE_SECONDS = 30        # the life of a forwarded answer in the small cache
CACHE_MAX = 5000
PER_SOURCE = 300          # open carried connections one address may have
WAITING_PER_SOURCE = 20   # connections of one address that have not said yet what they want (the hello, the head of a request)
WAITING_MAX = 3000        # ... and of everybody together: past it a new one is closed at once, so the silent ones cannot use up the sockets
PER_SECOND = 200          # DNS questions one address may ask in a second ...
PER_MINUTE = 6000         # ... and in a minute (a house of consoles asks a few hundred, a game net with thirty machines a few thousand; a flood sent in the name of a customer's address stops here). The panel may send other numbers ("limits")
REG_DAY = 30              # times a day one customer may register an address new to him: a line that changes its address needs a few, a link passed from hand to hand needs many
NO_TYPES = (10, 251, 252, 255)          # questions never answered and never passed on: NULL (what a tunnel inside DNS asks), the two zone transfers, and "everything about this name" (what a reflection attack asks)
FORWARD_MAX = 500         # questions that wait for a resolver at one moment
ANSWER_MAX = 1232         # bytes of a forwarded answer; a longer one goes back cut short and marked so (nothing here makes a small question into a big answer)
TLS_WAIT = 20             # seconds one visit of the page over TLS may take, the handshake included
FRONT_EVERY = 10          # seconds between two looks of a node at the front
FRONT_WAIT = 4            # seconds one step of such a look may take
PROBE_OK = b"\x15\x03\x03\x00\x02\x01\x5a"          # what a front answers the hello of a node with (a TLS alert nobody else sends first): seven bytes that prove the way there AND back, under the name of a game
STATE_FILE = "state.json"          # (the front reads front.json: one server may be both a front and an exit)
PAGE_PER_MINUTE = 40      # requests one address may send to the page's two calls in a minute
NAME_RE = re.compile(r"[a-z0-9_]([a-z0-9_-]{0,62})(\.[a-z0-9_]([a-z0-9_-]{0,62})){1,20}")


# ------------------------------------------------------------------ pure pieces (the tests of the panel import them)
def parse_question(data: bytes):
    """One DNS query -> (name, qtype, qclass, the offset after the question) or None for anything that is not one plain question."""
    if len(data) < 17 or data[2] & 0xF8 or data[4:6] != b"\x00\x01":          # an answer, another opcode, or not exactly one question
        return None

    i, labels = 12, []

    while True:
        if i >= len(data):
            return None

        n = data[i]
        i += 1

        if n == 0:
            break

        if n > 63 or i + n > len(data):
            return None

        labels.append(data[i:i + n].decode("ascii", "replace").lower())
        i += n

    if i + 4 > len(data):
        return None

    qtype, qclass = struct.unpack("!HH", data[i:i + 4])
    return ".".join(labels), qtype, qclass, i + 4


def own_answer(data: bytes, end: int, ip: str | None) -> bytes:
    """The answer to a query for a game's name: one A record with our address, or (ip None) "no such record" without an error - for the IPv6 and HTTPS records of that name, so
    the game falls back to the address we gave."""
    head = data[:2] + bytes([0x80 | (data[2] & 1), 0x80]) + b"\x00\x01" + (b"\x00\x01" if ip else b"\x00\x00") + b"\x00\x00\x00\x00"
    out = head + data[12:end]

    if ip:
        out += b"\xc0\x0c\x00\x01\x00\x01" + struct.pack("!IH", ANSWER_TTL, 4) + socket.inet_aton(ip)

    return out


def sni_of(record: bytes) -> str:
    """The server name in a TLS ClientHello record ('' when there is none or it is not a hello)."""
    try:
        if record[0] != 0x16 or record[5] != 0x01:
            return ""

        i = 5 + 4 + 2 + 32                       # record head, handshake head, version, random
        i += 1 + record[i]                        # session id
        i += 2 + struct.unpack("!H", record[i:i + 2])[0]          # cipher suites
        i += 1 + record[i]                        # compression
        end = i + 2 + struct.unpack("!H", record[i:i + 2])[0]
        i += 2

        while i + 4 <= min(end, len(record)):
            kind, size = struct.unpack("!HH", record[i:i + 4])
            i += 4

            if kind == 0:
                n = struct.unpack("!H", record[i + 3:i + 5])[0]
                return record[i + 5:i + 5 + n].decode("ascii").lower().rstrip(".")

            i += size
    except (IndexError, struct.error, UnicodeDecodeError):
        pass

    return ""


def head_of(raw: bytes):
    """The head of a plain HTTP request -> (method, path, host) or None."""
    try:
        text = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        first, *lines = text.split("\r\n")
        method, path, _ = first.split(" ", 2)
        host = ""

        for ln in lines:
            if ln.lower().startswith("host:"):
                host = ln.split(":", 1)[1].strip().lower()

        if host.count(":") == 1:
            host = host.split(":")[0]

        return method.upper(), path, host.rstrip(".")
    except ValueError:
        return None


def on_list(name: str, suffixes) -> bool:
    """Is this name, or a name above it, on the list? (`a.b.game.com` is on a list that holds `game.com`.)"""
    labels = name.lower().rstrip(".").split(".")
    return any(".".join(labels[i:]) in suffixes for i in range(len(labels) - 1)) if len(labels) > 1 else False


def public_v4(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False

    return a.version == 4 and a.is_global


def user_name(c: dict) -> str:
    """The name of a subscription, the SAME one the shop bot and the panel show: dns-<his Telegram id>-<five digits of the hash of the key> (gdnName in the bot, user_name in services/gamedns.py). A customer
    the owner added by hand has no Telegram id: his number in the panel stands there. The document carries the hash of the key, never the key: its first digits are all this needs."""
    return f"dns-{int(c.get('u') or c['id'])}-{10000 + int(str(c.get('key') or '0')[:7], 16) % 90000}"


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:32]


class Book:
    """What the node knows: the list of names, the customers and their addresses. The panel's state first, then what was registered HERE after the panel last read this node."""

    def __init__(self):
        self.raw: dict = {}
        self.names: frozenset = frozenset()
        self.direct: frozenset = frozenset()          # names UNDER a listed name that are left alone (the big downloads: they go the customer's own way)
        self.allow: dict = {}          # address -> the customers who registered it (1.69.426: several may share one address; 0 = the panel's own)
        self.ips: dict = {}            # customer id -> his addresses, oldest first
        self.keys: dict = {}           # hash of a key -> the customer
        self.until: dict = {}          # customer id -> the end of his time (0: none)
        self.over: frozenset = frozenset()            # customers who used up their share of today (the panel counts): their games are not carried until tomorrow, everything else of theirs is answered as before
        self.local: list = []          # [{"t", "id", "ip"}] registered here (with "del": taken away here), not yet in the panel's state
        self.mtime = 0.0

    def load(self, state: dict) -> None:
        """Take a new document. It is built aside and put in place whole: one that is broken half way leaves the last good one in use."""
        names = frozenset(str(x).lower().strip(".") for x in state.get("names") or [])
        direct = frozenset(str(x).lower().strip(".") for x in state.get("direct") or [])
        keys, ips, until = {}, {}, {}

        for c in state.get("customers") or []:
            cid = int(c["id"])
            keys[str(c["key"])] = c
            ips[cid] = [ip for ip in c.get("ips") or [] if public_v4(ip)]
            until[cid] = int(c.get("until") or 0)

        seen = float(state.get("reg_seen") or 0)
        over = frozenset(int(x) for x in state.get("over") or [])
        self.raw, self.names, self.direct, self.keys, self.ips, self.until, self.over = state, names, direct, keys, ips, until, over
        self.local = [r for r in self.local if r["t"] > seen]

        for r in self.local:
            self._apply(r)

        self._index(state)

    def _index(self, state: dict | None = None) -> None:
        state = self.raw if state is None else state
        allow: dict = {}

        for cid, ips in self.ips.items():
            for ip in ips:
                allow.setdefault(ip, []).append(cid)

        for ip in state.get("always") or []:          # the panel's own addresses: its health check
            allow.setdefault(str(ip), []).insert(0, 0)

        self.allow = allow

    def _apply(self, r: dict) -> None:
        c = next((c for c in self.keys.values() if int(c["id"]) == int(r["id"])), None)

        if c is None:
            return

        if r.get("del"):          # he took one of his own away
            mine = self.ips.get(int(r["id"]), [])

            if r["ip"] in mine:
                mine.remove(r["ip"])

            return

        mine = self.ips.setdefault(int(r["id"]), [])          # (1.69.426) only HIS list changes: another customer on the same address - one line shared by a provider, a neighbour's old address - keeps his own

        if r["ip"] in mine:
            mine.remove(r["ip"])

        mine.append(r["ip"])
        del mine[:max(0, len(mine) - max(1, int(c.get("max") or 1)))]          # more than he may have: the oldest goes

    def _stamp(self, now: float | None = None) -> float:
        """The moment of something done here: later than everything the panel has taken in and than everything kept here, also when the clock of the server stepped back - what the panel would pass
        over is lost."""
        now = time.time() if now is None else now
        return max(now, (self.local[-1]["t"] + 0.001) if self.local else 0.0, float(self.raw.get("reg_seen") or 0) + 0.001)

    def _note(self, r: dict) -> dict:
        self.local.append(r)
        self._apply(r)
        self._index()
        return r

    def register(self, cid: int, ip: str, now: float | None = None) -> dict:
        return self._note({"t": self._stamp(now), "id": int(cid), "ip": ip})

    def forget(self, cid: int, ip: str, now: float | None = None) -> dict:
        """A customer takes one of his addresses away: from that moment it gets no answer. Kept like a registration, so the panel and the other nodes learn it."""
        return self._note({"t": self._stamp(now), "id": int(cid), "ip": ip, "del": 1})

    def live(self, cid: int, now: float | None = None) -> bool:
        """Has this customer time left? Looked at when he comes: a document is only written when something changes, and the end of a time changes nothing in it."""
        end = self.until.get(int(cid), 0)
        return not end or end >= (time.time() if now is None else now)

    def customer(self, key: str, now: float | None = None):
        c = self.keys.get(key_hash(key)) if key else None
        return c if c is not None and self.live(c["id"], now) else None

    def wanted(self, name: str) -> bool:
        """Is this a name we answer with our own address and carry?"""
        return on_list(name, self.names) and not on_list(name, self.direct)

    def who(self, ip: str, now: float | None = None):
        """The customer an address counts for: 0 for the panel's own, the first holder who has time left (one who has not used up his share of today before one who has), None when nobody holds it."""
        holders = self.allow.get(ip)

        if not holders:
            return None

        if 0 in holders:
            return 0

        live = [c for c in holders if self.live(c, now)]
        return next((c for c in live if c not in self.over), live[0]) if live else None

    def allowed(self, ip: str, now: float | None = None) -> bool:
        return self.who(ip, now) is not None

    def limit(self, key: str, default: int, least: int = 0) -> int:
        """A number of the panel's ("limits" of the document), or the one built in when the panel sent none or sent nonsense."""
        v = self.raw.get("limits")
        v = v.get(key) if isinstance(v, dict) else None
        return max(least, v) if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else default


# ------------------------------------------------------------------ the node
BOOK = Book()
STATS = {"since": int(time.time()), "queries": 0, "game_queries": 0, "refused": 0, "carried": 0, "open": 0, "bytes": 0, "exit_failed": 0, "registered": 0, "waiting": 0, "forwarding": 0, "by_customer": {},
         "q_customer": {}, "c_customer": {}, "limited": {}}          # per customer: bytes carried, DNS questions, connections carried, and what was held back by a limit
DAY_REG: dict = {}        # customer id -> [day, addresses new to him registered in it]
OPEN: dict = {}           # address -> carried connections open now
PAGE_HITS: dict = {}      # address -> [minute, count]
WAITING: dict = {}        # address -> connections that have not said yet what they want
RATE: dict = {}           # address -> [second, DNS questions in it, minute, DNS questions in it]
CACHE: dict = {}
TLS: dict = {"ctx": None, "mtime": 0.0, "fp": ""}          # the certificate of the page's own name (tls.pem: the chain, then its key), written by the panel


def _count(what: str, cid: int, n: int = 1) -> None:
    if cid:
        STATS[what][str(cid)] = STATS[what].get(str(cid), 0) + n


def may_ask(ip: str, now: float | None = None) -> bool:
    """Count one DNS question of this address; False when it has had its share of this second or of this minute."""
    sec = int(time.time() if now is None else now)
    hit = RATE.get(ip)

    if hit is None:
        if len(RATE) > 20000:
            RATE.clear()

        hit = RATE[ip] = [sec, 0, sec // 60, 0]

    if hit[0] != sec:
        hit[0], hit[1] = sec, 0

    if hit[2] != sec // 60:
        hit[2], hit[3] = sec // 60, 0

    hit[1] += 1
    hit[3] += 1
    return hit[1] <= BOOK.limit("qps", PER_SECOND, 20) and hit[3] <= BOOK.limit("qpm", PER_MINUTE, 200)


def may_register(cid: int, now: float | None = None) -> bool:
    """Count one address new to this customer; False when he has registered his share of today (0 from the panel: no such limit)."""
    most = BOOK.limit("reg_day", REG_DAY)
    day = int((time.time() if now is None else now) // 86400)
    hit = DAY_REG.get(int(cid))

    if hit is None or hit[0] != day:
        if len(DAY_REG) > 20000:
            DAY_REG.clear()

        hit = DAY_REG[int(cid)] = [day, 0]

    if most and hit[1] >= most:
        return False

    hit[1] += 1
    return True


def _read_state(force: bool = False) -> None:
    path = CONF + "/" + STATE_FILE

    try:
        m = os.stat(path).st_mtime

        if m == BOOK.mtime and not force:
            return

        with open(path, encoding="utf-8") as f:
            BOOK.load(json.load(f))

        BOOK.mtime = m
        _save_local()
    except (OSError, ValueError, KeyError, TypeError) as e:
        print("state not read:", e, flush=True)          # the last good one stays in use


def _read_tls() -> None:
    """Take in the certificate when the panel wrote a new one. One that cannot be read leaves the last good one in use; without any, the page stays on plain HTTP."""
    path = CONF + "/tls.pem"

    try:
        m = os.stat(path).st_mtime
    except OSError:
        if TLS["ctx"] is not None:
            TLS.update(ctx=None, mtime=0.0, fp="")

        return

    if m == TLS["mtime"]:
        return

    TLS["mtime"] = m

    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(path)

        with open(path, "rb") as f:
            TLS.update(ctx=ctx, fp=hashlib.sha256(f.read()).hexdigest()[:16])
    except (OSError, ValueError) as e:          # (ssl.SSLError is an OSError)
        print("certificate not read:", e, flush=True)


def page_host() -> str:
    """The name the page is served under over TLS: only when the panel named one AND its certificate is here."""
    return str(BOOK.raw.get("host") or "").lower() if TLS["ctx"] is not None else ""


def _save_local() -> None:
    try:
        os.makedirs(VAR, exist_ok=True)

        with open(VAR + "/reg.jsonl.tmp", "w", encoding="utf-8") as f:
            f.writelines(json.dumps(r) + "\n" for r in BOOK.local)

        os.replace(VAR + "/reg.jsonl.tmp", VAR + "/reg.jsonl")
    except OSError as e:
        print("registrations not saved:", e, flush=True)


HIST: dict = {}           # customer id -> [[moment, address], ...]: the last ten addresses he registered on this node's page, the newest last


def _remember(cid: int, ip: str) -> None:
    """Keep the registration for the customer's own look at his last ten (the page shows them). Only here: the panel needs no history, and a document of a node has no room for one."""
    h = HIST.setdefault(str(int(cid)), [])
    h.append([int(time.time()), ip])
    del h[:-10]

    try:
        os.makedirs(VAR, exist_ok=True)

        with open(VAR + "/hist.json.tmp", "w", encoding="utf-8") as f:
            json.dump(HIST, f)

        os.replace(VAR + "/hist.json.tmp", VAR + "/hist.json")
    except OSError as e:
        print("history not saved:", e, flush=True)


def _load_hist() -> None:
    HIST.clear()

    try:
        with open(VAR + "/hist.json", encoding="utf-8") as f:
            HIST.update({str(k): [[int(t), str(ip)] for t, ip in v][-10:] for k, v in json.load(f).items()})
    except (OSError, ValueError, TypeError, AttributeError):
        HIST.clear()


def _load_local() -> None:
    _load_hist()

    try:
        with open(VAR + "/reg.jsonl", encoding="utf-8") as f:
            BOOK.local = [json.loads(ln) for ln in f if ln.strip()]
    except (OSError, ValueError):
        BOOK.local = []


def _write_stats() -> None:
    try:
        os.makedirs(RUN, exist_ok=True)

        with open(RUN + "/stats.json.tmp", "w") as f:
            json.dump({**STATS, "at": int(time.time()), "rev": BOOK.raw.get("rev"), "addresses": len(BOOK.allow), "waiting": len(BOOK.local), "tls": TLS["fp"], "front": {"up": FRONT["up"], "bad": sorted(FRONT["bad"])}}, f)

        os.replace(RUN + "/stats.json.tmp", RUN + "/stats.json")
    except OSError:
        pass


def _page() -> bytes | None:
    try:
        with open(CONF + "/page.html", "rb") as f:
            return f.read()
    except OSError:
        return None


async def _keeper() -> None:
    n = 0

    while True:
        await asyncio.sleep(2)
        _read_state()
        _read_tls()
        n += 1

        if n % 5 == 0:
            _write_stats()
            now = time.time()

            for k in [k for k, v in CACHE.items() if v[0] < now]:
                CACHE.pop(k, None)


def answers(ask: bytes, ans: bytes) -> bool:
    """Pure: is this the answer to OUR question - the same number, the same question? Anything else is passed over (a guess sent in the name of the resolver must not end up in the cache)."""
    q = parse_question(ask)
    return q is not None and len(ans) >= q[3] and ans[:2] == ask[:2] and bool(ans[2] & 0x80) and ans[4:6] == b"\x00\x01" and ans[12:q[3]].lower() == ask[12:q[3]].lower()


class _Ask(asyncio.DatagramProtocol):
    def __init__(self, fut, ask: bytes):
        self.fut, self.ask = fut, ask

    def datagram_received(self, data, addr):
        if not self.fut.done() and answers(self.ask, data):
            self.fut.set_result(data)

    def error_received(self, exc):
        if not self.fut.done():
            self.fut.set_result(b"")


async def _forward(data: bytes) -> bytes:
    """A name that is not a game's: asked of the server's own resolvers, the first that answers."""
    key = data[2:]
    hit = CACHE.get(key)

    if hit and hit[0] > time.time():
        return data[:2] + hit[1][2:]

    loop = asyncio.get_running_loop()
    ask = os.urandom(2) + data[2:]          # a number of our own: the customer's is known to the customer, who could race the resolver with an answer of his making (1.69.420)

    for up in BOOK.raw.get("upstream") or []:
        fut = loop.create_future()

        try:
            tr, _ = await loop.create_datagram_endpoint(lambda fut=fut: _Ask(fut, ask), remote_addr=(up, 53))
        except OSError:
            continue

        try:
            tr.sendto(ask)
            ans = await asyncio.wait_for(fut, 2.5)
        except asyncio.TimeoutError:
            ans = b""
        finally:
            tr.close()

        if ans:
            if len(CACHE) < CACHE_MAX and ans[3] & 0x0F in (0, 3):
                CACHE[key] = (time.time() + CACHE_SECONDS, ans)

            return data[:2] + ans[2:]

    return b""


def cut_short(data: bytes, end: int) -> bytes:
    """Pure: the answer "too long for here" to a question - the question back, marked truncated, nothing else."""
    return data[:2] + bytes([0x82 | (data[2] & 1), 0x80]) + b"\x00\x01\x00\x00\x00\x00\x00\x00" + data[12:end]


class _Dns(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.tr = transport

    def datagram_received(self, data, addr):
        cid = BOOK.who(addr[0])

        if cid is None:
            STATS["refused"] += 1
            return          # silence: an answer to an address we do not know is what a reflection attack lives on

        if not may_ask(addr[0]):
            return _count("limited", cid)

        q = parse_question(data)

        if q is None or q[1] in NO_TYPES:
            return

        name, qtype, qclass, end = q
        STATS["queries"] += 1
        _count("q_customer", cid)

        if qclass == 1 and qtype in (1, 28, 64, 65) and BOOK.wanted(name) and cid not in BOOK.over:          # (over his share of today: he gets the game's real address and goes his own way)
            ip = answer_ip(cid, addr[0], name)

            if ip:          # (none: nothing of ours can take the game now - it is asked of the resolvers like every other name)
                STATS["game_queries"] += 1
                self.tr.sendto(own_answer(data, end, ip if qtype == 1 else None), addr)
                return

        if STATS["forwarding"] < FORWARD_MAX:
            STATS["forwarding"] += 1
            asyncio.ensure_future(self._other(data, addr, end))

    async def _other(self, data, addr, end):
        try:
            ans = await _forward(data)
        except (OSError, ValueError, RuntimeError) as e:          # one bad query must not end the service
            print("forward:", e, flush=True)
            ans = b""
        finally:
            STATS["forwarding"] -= 1

        if ans:
            self.tr.sendto(ans if len(ans) <= ANSWER_MAX else cut_short(data, end), addr)


async def _pump(r: asyncio.StreamReader, w: asyncio.StreamWriter, cid: int) -> None:
    try:
        while True:
            d = await asyncio.wait_for(r.read(65536), IDLE)

            if not d:
                break

            w.write(d)
            await w.drain()
            STATS["bytes"] += len(d)

            if cid:
                STATS["by_customer"][str(cid)] = STATS["by_customer"].get(str(cid), 0) + len(d)
    except (asyncio.TimeoutError, OSError, ConnectionError):
        pass
    finally:
        try:
            if w.can_write_eof():
                w.write_eof()
        except (OSError, RuntimeError):
            pass


def _shut(w) -> None:
    try:
        w.close()
    except (OSError, RuntimeError):
        pass


async def _carry(host: str, port: int, first: bytes, r, w, peer: str) -> None:
    """Hand one connection to an exit abroad (the first that takes it) and carry the bytes."""
    if OPEN.get(peer, 0) >= PER_SOURCE:
        return _shut(w)

    OPEN[peer] = OPEN.get(peer, 0) + 1          # (counted before the first wait: a burst cannot pass the limit while the exits are asked)
    STATS["open"] += 1
    ew = None

    try:
        if BOOK.raw.get("role") == "front":          # abroad already: the real connection is opened here
            er, ew = await _dial(host, port)

        for ex in BOOK.raw.get("exits") or []:
            try:
                er, ew = await asyncio.wait_for(asyncio.open_connection(ex[0], int(ex[1])), 5)
                ew.write(f"C {host} {port}\n".encode())
                await ew.drain()

                if await asyncio.wait_for(er.readline(), 15) == b"OK\n":
                    break
            except (asyncio.TimeoutError, OSError, ConnectionError, ValueError):
                pass

            if ew is not None:
                _shut(ew)

            ew = None

        if ew is None:
            STATS["exit_failed"] += 1
            return

        STATS["carried"] += 1
        ew.write(first)
        await ew.drain()
        cid = BOOK.who(peer) or 0
        _count("c_customer", cid)
        await asyncio.gather(_pump(r, ew, cid), _pump(er, w, cid))
    except (OSError, ConnectionError):
        pass
    finally:
        STATS["open"] -= 1
        OPEN[peer] -= 1

        if OPEN[peer] <= 0:
            OPEN.pop(peer, None)

        if ew is not None:
            _shut(ew)

        _shut(w)


def _enter(peer: str) -> bool:
    """A connection that has not said yet what it wants: let in only while its address and everybody together are under their limits."""
    if WAITING.get(peer, 0) >= WAITING_PER_SOURCE or STATS["waiting"] >= WAITING_MAX:
        return False

    WAITING[peer] = WAITING.get(peer, 0) + 1
    STATS["waiting"] += 1
    return True


def _leave(peer: str) -> None:
    STATS["waiting"] -= 1
    WAITING[peer] = WAITING.get(peer, 1) - 1

    if WAITING[peer] <= 0:
        WAITING.pop(peer, None)


async def _hello(r) -> bytes:
    head = await r.readexactly(5)
    size = struct.unpack("!H", head[3:5])[0]
    return head + await r.readexactly(size) if head[0] == 0x16 and size <= 16384 else b""


async def _tls(r, w) -> None:
    peer = (w.get_extra_info("peername") or ("",))[0]
    known, mine = BOOK.allowed(peer), page_host()

    if not known and not mine:          # (with a page of our own on this port a stranger may say hello: he may be a customer who comes to register)
        STATS["refused"] += 1
        return _shut(w)

    if not _enter(peer):
        return _shut(w)

    try:
        try:
            rec = await asyncio.wait_for(_hello(r), HELLO_WAIT)          # (the whole hello in this time, however slowly it is sent)
        finally:
            _leave(peer)

        name = sni_of(rec) if rec else ""

        if mine and name == mine:
            if _page_hit(peer) and _enter(peer):          # (a handshake costs: the same limits as every other visit of the page)
                try:
                    await asyncio.wait_for(_secure(rec, r, w, peer), TLS_WAIT)
                finally:
                    _leave(peer)

            return _shut(w)

        if not known:
            STATS["refused"] += 1
            return _shut(w)

        if not name or not NAME_RE.fullmatch(name) or not BOOK.wanted(name) or (BOOK.who(peer) or 0) in BOOK.over:
            return _shut(w)

        if peer in (BOOK.raw.get("probe") or []):          # a node looks whether the way is open: answered, never carried
            w.write(PROBE_OK)
            await w.drain()
            return _shut(w)

        if BOOK.raw.get("carry") is False:          # (1.69.426) the owner wants no game through this server: a connection that still comes (an answer of before) is closed
            return _shut(w)

        await _carry(name, 443, rec, r, w, peer)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, OSError, ConnectionError):
        _shut(w)


def page_policy(page: bytes) -> str:
    """The rule a browser holds the page to: only the script that is IN the page runs (by its hash), it talks to this server alone, and nothing is loaded but pictures (1.69.420)."""
    own = " ".join("'sha256-" + base64.b64encode(hashlib.sha256(x).digest()).decode() + "'" for x in re.findall(rb"<script>(.*?)</script>", page, re.DOTALL)) or "'none'"
    return (f"Content-Security-Policy: default-src 'none'; script-src {own}; style-src 'unsafe-inline'; img-src https: data:; font-src data:; connect-src 'self'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'\r\n")


def _answer(code: int, body: bytes, kind: str = "application/json", extra: str = "") -> bytes:
    """One whole answer of the page. (The key of a customer is in the address of his page: it is never sent on as a referrer, and the page is never shown inside another one.)"""
    text = {200: "OK", 301: "Moved Permanently", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 429: "Too Many Requests"}.get(code, "OK")
    return (f"HTTP/1.1 {code} {text}\r\nContent-Type: {kind}; charset=utf-8\r\nContent-Length: {len(body)}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
            f"Referrer-Policy: no-referrer\r\nX-Frame-Options: DENY\r\n{extra}Connection: close\r\n\r\n").encode() + body


def _page_hit(peer: str) -> bool:
    """Count one visit of this address; False when it has had its share of this minute."""
    minute = int(time.time() // 60)
    hit = PAGE_HITS.get(peer)

    if hit is None or hit[0] != minute:
        if len(PAGE_HITS) > 20000:
            PAGE_HITS.clear()

        hit = PAGE_HITS[peer] = [minute, 0]

    hit[1] += 1
    return hit[1] <= PAGE_PER_MINUTE


def _mine(c: dict, peer: str) -> dict:
    ips = list(BOOK.ips.get(int(c["id"]), []))
    return {"ok": True, "user": user_name(c), "ip": peer, "registered": peer in ips, "ips": ips, "max": int(c.get("max") or 1), "until": int(c.get("until") or 0), "dns": BOOK.raw.get("dns") or [], "art": BOOK.raw.get("art") or [], "hist": list(reversed(HIST.get(str(int(c["id"])), [])))}


def page_call(method: str, path: str, body: bytes, peer: str) -> tuple[int, dict]:
    """The three calls of the customer's page. (Pure but for the book: the tests call it.)
    A customer registers the address he COMES from and no other one: an address typed by hand would let anybody with one key open the DNS for an address of a stranger - and then ask it, with that
    address forged, to send its answers there. An address that must be set by hand is set by the owner in the panel."""
    try:
        d = json.loads(body.decode("utf-8") or "{}") if body else {}
    except (ValueError, RecursionError):
        return 400, {"ok": False, "error": "bad"}

    key = str(d.get("key") or "") if isinstance(d, dict) else ""
    c = BOOK.customer(key)
    why = "ended" if c is None and key and key_hash(key) in BOOK.keys else "key"          # a time that ran out is said as that; a key nobody knows may be one sold a moment ago (the page asks again)

    if path == "/gdns/me" and method == "POST":
        return (200, _mine(c, peer)) if c else (200, {"ok": False, "ip": peer, "error": why})

    if path == "/gdns/register" and method == "POST":
        if c is None:
            return 403, {"ok": False, "ip": peer, "error": why}

        if not public_v4(peer):
            return 400, {"ok": False, "ip": peer, "error": "address"}

        if 0 in (BOOK.allow.get(peer) or []):          # the panel's own address is nobody's. (1.69.426: an address another customer holds is NOT refused any more - see `Book._apply`)
            return 403, {"ok": False, "ip": peer, "error": "taken"}

        if peer not in BOOK.ips.get(int(c["id"]), []):
            if not may_register(int(c["id"])):          # (a link that goes from hand to hand registers a new address again and again)
                _count("limited", int(c["id"]))
                return 429, {"ok": False, "ip": peer, "error": "often"}

            BOOK.register(int(c["id"]), peer)
            _save_local()
            _remember(int(c["id"]), peer)
            STATS["registered"] += 1

        return 200, _mine(c, peer)

    if path == "/gdns/remove" and method == "POST":          # one of HIS addresses, named by him: taking away opens nothing, so the address may be another than the one he comes from
        if c is None:
            return 403, {"ok": False, "ip": peer, "error": why}

        ip = str(d.get("ip") or "")

        if ip in BOOK.ips.get(int(c["id"]), []):
            BOOK.forget(int(c["id"]), ip)
            _save_local()

        return 200, _mine(c, peer)

    return 404, {"ok": False, "error": "not found"}


async def _request(read) -> tuple[bytes, bytes]:
    """The head of a plain request and, for the page's calls, its small body. `read(n)` gives the next bytes (of the connection, or of what TLS unwrapped)."""
    raw = b""

    while b"\r\n\r\n" not in raw:
        d = await read(4096)

        if not d or len(raw) > 16384:
            return b"", b""

        raw += d

    m = re.search(rb"(?i)\r\ncontent-length:\s*(\d{1,5})\r\n", raw)
    need = min(int(m.group(1)) if m else 0, 4096) if raw.startswith(b"POST /gdns/") else 0
    body = raw.split(b"\r\n\r\n", 1)[1]

    while len(body) < need:
        d = await read(4096)

        if not d:
            break

        body += d

    return raw, body[:need]


def page_answer(method: str, path: str, body: bytes, peer: str, secure: bool = False) -> bytes:
    """Everything on the page's side that is not a game: the page, its two calls, the proof for the certificate, and the way from plain HTTP to the page's own name. (The tests call it.)"""
    path = path.split("?", 1)[0]
    extra = "Strict-Transport-Security: max-age=15552000\r\n" if secure else ""

    if path.startswith("/gdns/"):
        if not secure and not _page_hit(peer):          # (over TLS the visit was counted before the handshake)
            return _answer(429, json.dumps({"ok": False, "error": "slow"}).encode())

        code, obj = page_call(method, path, body, peer)
        return _answer(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), extra=extra)

    if not secure and method == "GET":
        m = re.fullmatch(r"/\.well-known/acme-challenge/([A-Za-z0-9_-]{8,200})", path)

        if m:          # the proof a certificate authority asks for: only what the panel put here, for as long as it is here
            proof = BOOK.raw.get("acme") if isinstance(BOOK.raw.get("acme"), dict) else {}
            value = proof.get(m.group(1))
            return _answer(200, str(value).encode(), "text/plain") if value else _answer(404, b"not here", "text/plain")

    if method == "GET" and (path == "/" or re.fullmatch(r"/k/[A-Za-z0-9_-]{8,80}", path)):
        mine = page_host()

        if mine and not secure:          # the page has a name and a certificate: plain HTTP only shows the way
            return _answer(301, b"", "text/plain", f"Location: https://{mine}{path}\r\n")

        page = _page()
        return _answer(200 if page else 404, page or b"not here", "text/html" if page else "text/plain", extra + (page_policy(page) if page else ""))

    return _answer(404, b"not here", "text/plain", extra)


async def _secure(first: bytes, r, w, peer: str) -> None:
    """One visit of the page under its own name: TLS is ended HERE (the hello was already read off the connection, so it is fed to TLS by hand), one request is answered, and the
    connection is closed. The address a customer registers is still the one this connection comes from."""
    inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
    o = TLS["ctx"].wrap_bio(inc, out, server_side=True)
    inc.write(first)

    async def flush() -> None:
        d = out.read()

        if d:
            w.write(d)
            await w.drain()

    async def step(fn, *a):
        while True:
            try:
                res = fn(*a)
            except ssl.SSLWantReadError:
                await flush()
                d = await r.read(16384)

                if not d:
                    raise ConnectionError("closed during TLS") from None

                inc.write(d)
                continue

            await flush()
            return res

    async def read(n: int) -> bytes:
        try:
            return await step(o.read, n)
        except ssl.SSLZeroReturnError:
            return b""

    await step(o.do_handshake)
    raw, body = await _request(read)
    h = head_of(raw) if raw else None

    if h is not None:
        await step(o.write, page_answer(h[0], h[1], body, peer, True))

        try:
            o.unwrap()
        except ssl.SSLError:
            pass

        await flush()


async def _http(r, w) -> None:
    peer = (w.get_extra_info("peername") or ("",))[0]

    if not _enter(peer):
        return _shut(w)

    try:
        try:
            raw, body = await asyncio.wait_for(_request(r.read), HELLO_WAIT)          # (the whole head and body in this time, however slowly they are sent)
        finally:
            _leave(peer)

        h = head_of(raw) if raw else None

        if h is None:
            return _shut(w)

        method, path, host = h

        if host and NAME_RE.fullmatch(host) and BOOK.wanted(host):          # a game's own plain request
            if not BOOK.allowed(peer):
                STATS["refused"] += 1
                return _shut(w)

            if (BOOK.who(peer) or 0) in BOOK.over or BOOK.raw.get("carry") is False:
                return _shut(w)

            return await _carry(host, 80, raw, r, w, peer)

        if BOOK.raw.get("role") == "front":          # the customers' page lives on the nodes, never here
            return _shut(w)

        w.write(page_answer(method, path, body, peer))          # everything else on this port is the customer's page
        await asyncio.wait_for(w.drain(), HELLO_WAIT)
    except (asyncio.TimeoutError, OSError, ConnectionError):
        pass

    _shut(w)


# ------------------------------------------------------------------ the way straight abroad, seen from a node
FRONT: dict = {"ip": "", "up": False, "bad": set(), "oks": 0, "fails": 0, "i": 0}          # `bad`: names that do not come through while others do (a filter that knows a name): those stay on the way through Iran


def answer_ip(cid: int, peer: str, name: str) -> str | None:
    """The address a game's name is answered with: the front's for a customer the panel sends straight abroad, while the way there is open; this server's own in every other case."""
    own, f = BOOK.raw.get("self") if BOOK.raw.get("carry") is not False else None, BOOK.raw.get("front")          # (1.69.426, carry false: this server never carries a game - None = the game gets its real address)

    if not cid or not isinstance(f, dict) or not FRONT["up"] or FRONT["ip"] != f.get("ip"):
        return own

    who = f.get("for")

    if who != "all" and not (isinstance(who, list) and cid in who):
        return own

    if any(r["ip"] == peer for r in BOOK.local) or on_list(name, FRONT["bad"]):          # (registered a moment ago: the front learns the address from the panel, within a minute)
        return own

    return FRONT["ip"]


def client_hello(name: str) -> bytes:
    """The first bytes of a TLS connection to this name, as a real program sends them (TLS 1.2: three hundred bytes)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    out = ssl.MemoryBIO()

    try:
        ctx.wrap_bio(ssl.MemoryBIO(), out, server_hostname=name).do_handshake()
    except ssl.SSLWantReadError:
        pass

    return out.read()


async def _front_probe(ip: str, port: int, name: str) -> bool:
    w = None

    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), FRONT_WAIT)
        w.write(client_hello(name))
        return await asyncio.wait_for(r.readexactly(len(PROBE_OK)), FRONT_WAIT) == PROBE_OK
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, OSError, ConnectionError, ValueError):
        return False
    finally:
        if w is not None:
            _shut(w)


async def _front_step() -> None:
    """One look: the next name of the list, asked twice before it counts as failed. Up after three good ones in a row, down after two bad ones."""
    f = BOOK.raw.get("front")
    ip = str(f.get("ip") or "") if isinstance(f, dict) else ""

    if ip != FRONT["ip"]:
        FRONT.update(ip=ip, up=False, bad=set(), oks=0, fails=0, i=0)

    names = sorted(BOOK.names)

    if not ip or not names:
        FRONT["up"] = False
        return

    name, port = names[FRONT["i"] % len(names)], int(f.get("port") or 443)
    FRONT["i"] += 1
    ok = await _front_probe(ip, port, name)

    if not ok:
        await asyncio.sleep(1)
        ok = await _front_probe(ip, port, name)

    if FRONT["ip"] != ip:
        return

    if ok:
        FRONT["bad"].discard(name)
        FRONT.update(oks=FRONT["oks"] + 1, fails=0)
        FRONT["up"] = FRONT["up"] or FRONT["oks"] >= 3
    else:
        FRONT["bad"].add(name)
        FRONT.update(oks=0, fails=FRONT["fails"] + 1)
        FRONT["up"] = FRONT["up"] and FRONT["fails"] < 2


async def _front_watch() -> None:
    while True:
        try:
            await _front_step()
        except (OSError, ValueError, TypeError, AttributeError) as e:          # one odd look must not end the service, and never leaves the front in use
            FRONT["up"] = False
            print("front:", e, flush=True)

        await asyncio.sleep(FRONT_EVERY)


async def node() -> None:
    _load_local()
    _read_state(force=True)
    _read_tls()
    bind = BOOK.raw.get("bind") or BOOK.raw.get("self") or "0.0.0.0"
    ports = {"dns": 53, "http": 80, "tls": 443, **(BOOK.raw.get("ports") or {})}
    loop = asyncio.get_running_loop()
    await loop.create_datagram_endpoint(_Dns, local_addr=(bind, int(ports["dns"])))
    servers = [await asyncio.start_server(_tls, bind, int(ports["tls"]), backlog=512), await asyncio.start_server(_http, bind, int(ports["http"]), backlog=512)]
    print(f"gaming DNS node on {bind}: {len(BOOK.names)} names, {len(BOOK.allow)} addresses", flush=True)
    await asyncio.gather(_keeper(), _front_watch(), *(s.serve_forever() for s in servers))


async def front() -> None:
    """The front abroad: the two ports of the games on its own address, no DNS and no page."""
    _read_state(force=True)

    if BOOK.raw.get("role") != "front" or not BOOK.raw.get("self"):
        raise SystemExit("front.json is not the document of a front")

    ip = str(BOOK.raw["self"])
    servers = [await asyncio.start_server(_tls, ip, 443, backlog=512), await asyncio.start_server(_http, ip, 80, backlog=512)]
    print(f"gaming DNS front on {ip}: {len(BOOK.names)} names, {len(BOOK.allow)} addresses", flush=True)
    await asyncio.gather(_keeper(), *(s.serve_forever() for s in servers))


async def _dial(host: str, port: int):
    """The real connection to a game, from abroad: a name only, never an address, never a place inside. (None, None) when it cannot be opened."""
    try:
        found = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM), 6)
    except (asyncio.TimeoutError, OSError, ValueError):
        return None, None

    for info in found[:4]:
        ip = info[4][0]

        if not public_v4(ip) or ip == BOOK.raw.get("self"):          # a name that points inside, or back at us: never
            continue

        try:
            return await asyncio.wait_for(asyncio.open_connection(ip, port), 6)
        except (asyncio.TimeoutError, OSError):
            pass

    return None, None


# ------------------------------------------------------------------ the exit
EXIT: dict = {"from": []}


async def _exit(r, w) -> None:
    peer = (w.get_extra_info("peername") or ("",))[0]
    uw = None

    try:
        if peer not in EXIT["from"]:
            return _shut(w)

        m = re.fullmatch(rb"C ([a-z0-9_.-]{4,253}) (80|443)\n", await asyncio.wait_for(r.readline(), HELLO_WAIT))

        if m is None or not NAME_RE.fullmatch(m.group(1).decode()) or not re.search(rb"[a-z]", m.group(1).rsplit(b".", 1)[-1]):          # a name, never an address
            return _shut(w)

        host, port = m.group(1).decode(), int(m.group(2))
        ur, uw = await _dial(host, port)

        if uw is None:
            return _shut(w)

        w.write(b"OK\n")
        await w.drain()
        await asyncio.gather(_pump(r, uw, 0), _pump(ur, w, 0))
    except (asyncio.TimeoutError, OSError, ConnectionError, ValueError, socket.gaierror):
        pass
    finally:
        if uw is not None:
            _shut(uw)

        _shut(w)


async def exit_(c: dict) -> None:
    EXIT["from"] = [str(x) for x in c.get("from") or []]
    servers = [await asyncio.start_server(_exit, str(a[0]), int(a[1]), backlog=512) for a in c.get("listen") or []]

    if not servers:
        raise SystemExit("exit.json names no address to listen on")

    print(f"gaming DNS exit on {c.get('listen')} for {EXIT['from']}", flush=True)
    await asyncio.gather(*(s.serve_forever() for s in servers))


if __name__ == "__main__":
    role = sys.argv[1] if len(sys.argv) > 1 else ""

    if role not in ("node", "exit", "front"):
        raise SystemExit("usage: node.py node|exit|front")

    if role == "node":
        asyncio.run(node())
    elif role == "front":
        STATE_FILE = "front.json"
        asyncio.run(front())
    else:
        with open(CONF + "/exit.json", encoding="utf-8") as f:
            asyncio.run(exit_(json.load(f)))
