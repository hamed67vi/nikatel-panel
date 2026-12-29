"""THE GAMING DNS (1.69.373): a DNS service of the owner's own, for sale, managed from the panel.

(The owner, 2026-12-22: "how can we build a great gaming DNS service of our own that is managed well and easily?" - "I want it for sale" - and, with two pictures of such a service: "exactly like this";
then "build it, and build a management page for it in the monitor panel too".)

What is sold: a customer puts two addresses as the DNS of his console, PC or phone - nothing is installed. For the names of the games those addresses answer with themselves, the connection arrives on
an IRAN server of the panel and is handed, by name, to a server ABROAD over the link the two already have; every other name is answered as it is and goes the customer's own way. Who may use it is the
source address alone: a customer registers the address of his own line on a small page with his personal link, on the Iran server itself (so it is the address that server sees).

The program that does this on the servers is nikatel/gamedns_node.py (one file, the standard library only); its page is nikatel/gamedns_page.html. This module is the panel's side:

  the document `gamedns` (settings)   the nodes (an Iran server + its exit abroad), the names of the games, the names left alone, the customers (name, key, how many addresses, until when, addresses)
  add_node / remove_node              the owner's word: put the program on an Iran server and on the foreign server it has a link to, or take it off
  run()  every 30 seconds             one read of every node (its state, its counters, what customers registered there), the registrations into the document, and the document to every node whose
                                      copy is not the current one. A node never waits for the panel to let a customer in: it lets him in at once and the panel tells the OTHER nodes.

Nothing happens until the owner adds a node. `on: false` closes the service for every customer at once (the nodes get a document without customers) and changes nothing else.
The key of a customer is kept here in clear (the panel shows his link); a node only ever gets its SHA-256."""
from __future__ import annotations

import base64
import copy
import hashlib
import ipaddress
import json
import math
import re
import secrets
import socket
import threading
import time
from pathlib import Path

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server
from ..ssh import Node, SSHError, run_action, run_script
from . import acme_min, shopbot
from . import settings as st
from .events import emit

log = get_logger("gamedns")
EVERY = 30
EXIT_PORT = 7443
PAGE_AFTER = 180             # (1.69.426) the node the customers' page lives on must fail this long before the page moves to another node ...
PAGE_HOLD = 900              # ... and after a move the record is left alone this long (its change needs minutes to be seen, also by this panel)
GONE_AFTER = 30 * 86400      # (1.69.426) a customer of the shop bot leaves the list this long after his time ended
MAX_CUSTOMERS = 1000          # what one document of a node holds comfortably ...
DOC_MAX = 140_000             # ... bytes: the reviewed action that writes it takes 200,000 letters of base64; a longer document is refused here, in words, instead of failing on the server
CODE = Path(__file__).resolve().parent.parent / "gamedns_node.py"
PAGE = Path(__file__).resolve().parent.parent / "gamedns_page.html"
FONTS = {"@FONT_FA@": "vazirmatn-arabic-400-700.woff2", "@FONT_LAT@": "poppins-latin-600.woff2", "@FONT_BIG@": "unbounded-700-latin.woff2"}          # the panel's own fonts, put INTO the page: a node serves one file
ART_RE = r"https://[a-z0-9.-]{3,253}/[A-Za-z0-9_/-]{0,200}"
NAME_RE = r"[a-z0-9_]([a-z0-9_-]{0,62})(\.[a-z0-9_]([a-z0-9_-]{0,62})){1,20}"
_LOCK = threading.RLock()          # the job and the API both read, change and write the document
_MEM: dict = {"nodes": {}, "failing": set(), "used": {}, "use": None, "bot_at": 0, "bot_error": "", "bot_rows": 0, "acme": {}, "cert": {}, "tls": (None, {})}
RENEW_DAYS = 30           # a certificate with less life than this is asked for again by the job ...
RENEW_EVERY = 12 * 3600   # ... at most this often when it fails
PROOF_WAIT = 6            # seconds between writing the proof to the nodes and telling the authority to look (a node reads its document every two)
LIMITS = {"qps": 200, "qpm": 6000, "reg_day": 30, "day_cap_gb": 0, "warn_gb": 20, "warn_moves": 10}          # what holds misuse back (the owner, 2026-12-23: "stop the possible misuses of the DNS from now"):
#   qps / qpm    DNS questions one address may ask in a second / a minute (a node drops the rest)
#   reg_day      addresses new to him one customer may register in a day (0 = no limit)
#   day_cap_gb   carried traffic of one customer in a day; past it his games go his own way until tomorrow (0 = no cap - it ships OFF: a limit on customers is the owner's word)
#   warn_gb / warn_moves   the panel SAYS so in the Log (once a day for a customer) and marks him on the page; it does nothing to him
LIMIT_MAX = {"qps": 2000, "qpm": 60000, "reg_day": 1000, "day_cap_gb": 100000, "warn_gb": 100000, "warn_moves": 1000}
COUNTERS = {"by_customer": "b", "q_customer": "q", "c_customer": "n", "limited": "l"}          # what a node counts per customer -> the letter it is kept under, per day
KEEP_DAYS = 35
DAY_SHIFT = 12600         # a "day" of the use is a day of Iran (UTC+3:30): that is the day the owner and his customers live in
BOT_SQL = "SELECT id, userid, skey, until_ts, max_ips, off FROM gdns_subs ORDER BY id LIMIT 2000"          # what the shop bot sold (its module game_dns.php keeps one row per subscription; one person may hold several)


# ------------------------------------------------------------------ pure
def conf(v: dict | None) -> dict:
    v = v or {}
    return {"on": bool(v.get("on", True)), "nodes": [dict(n) for n in v.get("nodes") or [] if isinstance(n, dict)], "names": [str(x) for x in v.get("names") or []], "direct": [str(x) for x in v.get("direct") or []],
            "upstream": [str(x) for x in v.get("upstream") or []], "always": [str(x) for x in v.get("always") or []], "customers": [dict(c) for c in v.get("customers") or [] if isinstance(c, dict)],
            "next_id": int(v.get("next_id") or 1), "bot": bool(v.get("bot")), "bot_server": int(v.get("bot_server") or 0), "bot_db": str(v.get("bot_db") or "nikabot"), "page_host": str(v.get("page_host") or ""), "page_art": str(v.get("page_art") or ""), "page_art_n": int(v.get("page_art_n") or 0), "seen": {str(k): float(x) for k, x in (v.get("seen") or {}).items()}, "limits": limits_of(v.get("limits")), "front": front_of(v.get("front"))}


def front_of(v) -> dict:
    """Pure (1.69.412): the server abroad the chosen customers reach straight, or {} - {"server_id", "ip", "for": "all" or the numbers of the customers, "code_rev"}."""
    if not isinstance(v, dict) or not v.get("server_id") or not v.get("ip"):
        return {}

    who = "all" if v.get("only") else v.get("for")          # (1.69.426) "only": nothing of a game ever passes Iran - then everybody goes straight abroad
    return {"only": bool(v.get("only")), "server_id": int(v["server_id"]), "ip": str(v["ip"]), "for": "all" if who == "all" else sorted({int(x) for x in who if isinstance(x, int) and not isinstance(x, bool)}) if isinstance(who, list) else [], "code_rev": str(v.get("code_rev") or "")}


def limits_of(v) -> dict:
    """Pure: the numbers that hold misuse back - what is kept, else the built-in one; never under what a real house needs, never over what makes sense."""
    v = v if isinstance(v, dict) else {}
    out = {}

    for k, d in LIMITS.items():
        x = v.get(k)
        out[k] = min(LIMIT_MAX[k], int(x)) if isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0 else d

    out["qps"], out["qpm"] = max(20, out["qps"]), max(200, out["qpm"])
    return out


def day_of(now: float) -> str:
    return time.strftime("%Y%m%d", time.gmtime(now + DAY_SHIFT))


def deltas(last: dict, cur: dict) -> dict:
    """Pure: what a node counted since the last look, per customer ({cid: n}). `last` is brought up to `cur` in place. A total smaller than before means the service started again and counts
    from zero: all of it is new."""
    out = {}

    for cid, total in cur.items():
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            continue

        more = total - last.get(cid, 0) if total >= last.get(cid, 0) else total
        last[cid] = total

        if more > 0:
            out[str(cid)] = more

    return out


def use_add(use: dict, cid, letter: str, n: int, now: float) -> None:
    """Pure: add to what one customer did today (`use` = {cid: {"b": {day: bytes}, "q": .., "n": .., "l": .., "m": {day: addresses changed}, "last": moment}}); days older than a month go."""
    u = use.setdefault(str(cid), {})
    days = u.setdefault(letter, {})
    day = day_of(now)
    days[day] = int(days.get(day, 0)) + int(n)

    if letter in ("b", "q", "n"):
        u["last"] = int(now)

    if len(days) > KEEP_DAYS:
        for k in sorted(days)[:-KEEP_DAYS]:
            del days[k]


def use_sum(u: dict, letter: str, now: float, days: int = 1) -> int:
    """Pure: one customer's total of the last `days` days, today included."""
    d = u.get(letter) or {}
    return sum(int(d.get(day_of(now - i * 86400), 0)) for i in range(days))


def flags_of(u: dict, lim: dict, now: float) -> list[str]:
    """Pure: why the owner may want to look at this customer today."""
    out = []
    today = use_sum(u, "b", now)

    if lim["day_cap_gb"] and today >= lim["day_cap_gb"] * 2 ** 30:
        out.append("capped")
    elif lim["warn_gb"] and today >= lim["warn_gb"] * 2 ** 30:
        out.append("heavy")

    if lim["warn_moves"] and use_sum(u, "m", now) >= lim["warn_moves"]:
        out.append("moves")

    if use_sum(u, "l", now) >= 200:
        out.append("limited")

    return out


def over_cap(c: dict, use: dict, now: float) -> list[int]:
    """Pure: the customers whose games are not carried any more today (nobody while the cap is 0)."""
    cap = c["limits"]["day_cap_gb"] * 2 ** 30
    return sorted(int(x["id"]) for x in c["customers"] if use_sum(use.get(str(x["id"])) or {}, "b", now) >= cap) if cap else []


def clean_names(names: list[str], what: str = "names") -> list[str]:
    """Pure: a list of names as it is kept - lower case, no dot at the ends, each once, in the order given. ValueError for anything that is not a name of at least two parts."""
    out: list[str] = []

    for raw in names:
        n = str(raw).strip().lower().strip(".")

        n = n.removeprefix("*.")          # "*.game.com" is what people type: every name under a listed name is on the list anyway

        if not re.fullmatch(NAME_RE, n) or len(n) > 253:
            raise ValueError(f"{what}: {str(raw)[:60]!r} is not a name (write it like game.com - every name under it is meant too)")

        if n not in out:
            out.append(n)

    if len(out) > 2000:
        raise ValueError(f"{what}: at most 2000 names")

    return out


def public_v4(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return False

    return a.version == 4 and a.is_global


def peer_of(cidr: str) -> str:
    """Pure: the other address of a link of two ("10.1.2.5/30" -> "10.1.2.6"; '' when it is not such a link)."""
    try:
        i = ipaddress.ip_interface(cidr)
    except ValueError:
        return ""

    hosts = [h for h in (i.network.hosts() if i.network.prefixlen < 31 else i.network) if h != i.ip]
    return str(hosts[0]) if i.network.prefixlen in (30, 31) and len(hosts) == 1 else ""


def parse_look(text: str) -> dict:
    """Pure: what the read of a server said."""
    out: dict = {"node": "unknown", "exit": "unknown", "stats": {}, "regs": [], "links": [], "front": "", "fstats": {}, "ports": [], "whole": "GDNS_END" in text}

    for ln in text.splitlines():
        kind, _, rest = ln.partition(" ")

        if kind == "GDNS_ACTIVE":
            parts = rest.split()
            out["node"], out["exit"] = (parts + ["unknown", "unknown"])[:2]
        elif kind == "GDNS_FRONT":
            out["front"] = rest.strip()
        elif kind == "GDNS_PORTS":
            out["ports"] = rest.split()
        elif kind in ("GDNS_STATS", "GDNS_FSTATS", "GDNS_REG") and rest.strip():
            try:
                d = json.loads(rest)
            except ValueError:
                continue

            if kind == "GDNS_STATS" and isinstance(d, dict):
                out["stats"] = d
            elif kind == "GDNS_FSTATS" and isinstance(d, dict):
                out["fstats"] = d
            elif (kind == "GDNS_REG" and isinstance(d, dict) and isinstance(d.get("t"), (int, float)) and math.isfinite(d["t"]) and 0 < d["t"] < _now() + 300 and isinstance(d.get("id"), int)
                  and public_v4(str(d.get("ip")))):          # (a moment far ahead would hold back every later registration of that node: it is not taken)
                out["regs"].append({"t": float(d["t"]), "id": d["id"], "ip": str(d["ip"]), **({"del": 1} if d.get("del") else {})})          # ("del": he took that address away on his page)
        elif kind == "GDNS_LINK":
            parts = rest.split()

            if len(parts) == 3:
                out["links"].append({"name": parts[0], "addr": parts[1], "peer": parts[2]})

    return out


def apply_regs(customers: list[dict], regs: list[dict]) -> bool:
    """Pure: the registrations of the nodes, oldest first, into the customers (changed in place). A customer keeps the newest `max` of his - exactly what the node itself did when it let him in. One marked
    "del" takes that address away from him. Since 1.69.426 an address may stand with several customers (people behind one address of a provider; a line that got the old address of another customer):
    a registration changes the list of its own customer only. True when something changed."""
    changed = False
    by_id = {int(c["id"]): c for c in customers}

    for r in sorted(regs, key=lambda r: r["t"]):
        c = by_id.get(int(r["id"]))

        if c is None:
            continue

        mine = c.setdefault("ips", [])

        if r.get("del"):          # taken away by the customer himself: only from his own
            if r["ip"] in mine:
                mine.remove(r["ip"])
                changed = True

            continue

        if mine and mine[-1] == r["ip"]:
            continue          # already his newest one

        if r["ip"] in mine:
            mine.remove(r["ip"])

        mine.append(r["ip"])
        del mine[:max(0, len(mine) - max(1, int(c.get("max") or 1)))]
        changed = True

    return changed


def merge_bot(c: dict, rows: list[dict], now: int) -> bool:
    """Pure: the rows the shop bot sold into the customers (changed in place). The bot is the master of what it sold - the key, the end of the time, how many addresses, on or off; the panel only
    adds what it learns itself (his addresses, his use). A row that is not well formed is passed over; a customer of the bot whose row is gone is switched off, never removed (his row may come back).
    True when something changed."""
    changed, seen = False, set()
    mine = {_bot_ref(x.get("bot_uid"), x.get("bot_sid")): x for x in c["customers"] if x.get("bot_uid")}

    for r in rows:
        uid, key, sid = str(r.get("userid") or ""), str(r.get("skey") or ""), str(r.get("id") or "")

        try:
            want = {"key": key, "until": max(0, int(r.get("until_ts") or 0)), "max": max(1, min(10, int(r.get("max_ips") or 1))), "off": str(r.get("off") or "0") not in ("0", "")}
        except (TypeError, ValueError):
            continue

        if not re.fullmatch(r"\d{3,20}", uid) or not re.fullmatch(r"[A-Za-z0-9_-]{16,48}", key) or not re.fullmatch(r"\d{0,10}", sid):
            continue

        if want["until"] and want["until"] < now - GONE_AFTER:          # (1.69.426) ended long ago: not taken in, and what was taken in is switched off below and leaves with `prune`
            continue

        ref = _bot_ref(uid, sid)          # (1.69.379) one person may hold several subscriptions: the id of the row tells them apart
        cust = mine.get(ref)

        if cust is None and sid and uid in mine and mine[uid].get("key") == key and uid not in seen:          # taken in before the rows had an id: the same subscription, by its key
            cust = mine.pop(uid)
            cust["bot_sid"] = sid
            mine[ref] = cust
            changed = True

        seen.add(ref)

        if cust is None:
            if len(c["customers"]) >= MAX_CUSTOMERS:
                continue

            cust = {"id": c["next_id"], "name": f"bot {uid} #{sid}" if sid else f"bot {uid}", "ips": [], "used": 0, "made": int(now), "note": "sold by the shop bot", "bot_uid": uid, **({"bot_sid": sid} if sid else {}), **want}
            c["customers"].append(cust)
            c["next_id"] += 1
            changed = True
            continue

        if any(cust.get(k) != v for k, v in want.items()):
            cust.update(want)
            cust["ips"] = (cust.get("ips") or [])[-want["max"]:]
            changed = True

    for ref, cust in mine.items():
        if ref not in seen and not cust.get("off"):
            cust["off"] = True
            changed = True

    return changed


def prune(c: dict, now: int) -> list[str]:
    """Pure (1.69.426): the customers the shop bot sold whose time ended more than GONE_AFTER ago leave the document (changed in place); returns their names. The panel holds MAX_CUSTOMERS, and until
    now an ended trial or subscription kept its place for ever, so the list could only fill up. One the owner made by hand, and one without an end, never leaves. A renewal after that time comes in
    as a new customer with the same link, who registers his address again."""
    gone = [x for x in c["customers"] if x.get("bot_uid") and int(x.get("until") or 0) and int(x["until"]) < now - GONE_AFTER]

    if gone:
        ids = {x["id"] for x in gone}
        c["customers"] = [x for x in c["customers"] if x["id"] not in ids]
        f = c.get("front") or {}

        if isinstance(f.get("for"), list):
            f["for"] = [i for i in f["for"] if i not in ids]

    return [user_name(x) for x in gone]


def user_name(x: dict) -> str:
    """Pure: the name of a subscription - one name everywhere (the owner, 2026-12-24: "the user name must be the same everywhere, and in the monitor panel too"). It is the shop bot's own (gdnName in its
    game_dns.php): dns-<his Telegram id>-<five digits of the hash of the key>; a customer added by hand has his number in the panel in place of the Telegram id. The node makes the same from its document."""
    uid = str(x.get("bot_uid") or "")
    return f"dns-{int(uid) if uid.isdigit() else int(x['id'])}-{10000 + int(hashlib.sha256(str(x.get('key') or '').encode()).hexdigest()[:7], 16) % 90000}"


def own_name(x: dict) -> str:
    """Pure: the name the owner himself gave a customer ('' while a customer of the bot still has the one he was taken in with)."""
    name = str(x.get("name") or "")
    return "" if x.get("bot_uid") and re.fullmatch(r"bot \d+( #\d+)?", name) else name


def _bot_ref(uid, sid) -> str:
    return f"{uid}/{sid}" if sid else str(uid)


def node_state(c: dict, node: dict, panel_ip: str = "", acme: dict | None = None, over: list[int] | None = None) -> dict:
    """Pure: the document of one node. Its `rev` is a hash of everything else in it, so "does the node have the current one" is one compare. A key leaves as its hash only."""
    customers = [{"id": int(x["id"]), "key": hashlib.sha256(str(x.get("key") or "").encode()).hexdigest()[:32], "max": max(1, int(x.get("max") or 1)), "until": int(x.get("until") or 0), **({"u": int(x["bot_uid"])} if str(x.get("bot_uid") or "").isdigit() else {}),
                  "ips": [ip for ip in x.get("ips") or [] if public_v4(ip)]} for x in (c["customers"] if c["on"] else []) if not x.get("off") and not x.get("blocked")]          # (no name: a node needs none; a customer who is switched off or blocked is not in it at all)
    doc = {"self": node.get("self") or "", "names": c["names"], "direct": c["direct"], "upstream": c["upstream"] or ["8.8.8.8", "1.1.1.1"], "exits": [[node.get("exit_inner") or "", EXIT_PORT]] if node.get("exit_inner") else [],
           "dns": [n.get("self") for n in c["nodes"] if n.get("self")], "always": sorted({ip for ip in [*c["always"], panel_ip] if ip}), "reg_seen": float(c["seen"].get(str(node.get("server_id")), 0)), "customers": customers}

    lim = c.get("limits") or LIMITS
    doc["limits"] = {k: int(lim[k]) for k in ("qps", "qpm", "reg_day")}

    f = c.get("front") or {}

    if f.get("ip") and f.get("for"):          # who is sent straight abroad; the node itself looks whether that way is open and falls back to its own address when it is not
        doc["front"] = {"ip": f["ip"], "for": f["for"]}

        if f.get("only"):          # (1.69.426) the node carries nothing itself: a game is answered with the front's address or, while the front does not answer, with its real one
            doc["carry"] = False

    if over:          # customers past their share of today: the node answers them a game's real address
        doc["over"] = sorted(int(x) for x in over)

    if c.get("page_host"):          # (1.69.380) the name the page is served under over TLS, once the node has its certificate
        doc["host"] = c["page_host"]

    if c.get("page_art") and c.get("page_art_n"):          # the pictures behind the page: <folder>1.webp ... <folder>N.webp, with a light -m.webp of each for a phone
        doc["art"] = [c["page_art"], c["page_art_n"]]

    if acme:          # the proof a certificate authority is about to ask this name for
        doc["acme"] = dict(acme)

    doc["rev"] = hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()[:16]
    return doc


def front_state(c: dict, over: list[int] | None = None) -> dict:
    """Pure: the document of the front abroad: the names, and only the customers who are sent there with their registered addresses (no key of theirs, not even its hash: nothing is asked for one there)."""
    f = c["front"]
    nodes = sorted({str(n["self"]) for n in c["nodes"] if n.get("self")})
    customers = [{"id": int(x["id"]), "key": str(x["id"]), "max": max(1, int(x.get("max") or 1)), "until": int(x.get("until") or 0), "ips": [ip for ip in x.get("ips") or [] if public_v4(ip)]}
                 for x in (c["customers"] if c["on"] else []) if not x.get("off") and not x.get("blocked") and (f["for"] == "all" or int(x["id"]) in f["for"])]
    doc = {"role": "front", "self": f["ip"], "names": c["names"], "direct": c["direct"], "always": nodes, "probe": nodes, "customers": customers, **({"over": sorted(int(x) for x in over)} if over else {})}
    doc["rev"] = hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()[:16]
    return doc


def exit_conf(c: dict, exit_server_id: int) -> dict:
    """Pure: what the exit on one foreign server listens on and whom it takes from - one pair for every node that leaves through it."""
    mine = [n for n in c["nodes"] if int(n.get("exit_server_id") or 0) == int(exit_server_id) and n.get("exit_inner") and n.get("inner")]
    return {"listen": [[n["exit_inner"], EXIT_PORT] for n in mine], "from": [n["inner"] for n in mine]}


def page_bytes() -> bytes:
    """The customers' page as it goes to a node: its fonts inside it (the action that writes it takes 200,000 letters of base64: a test holds it under that)."""
    page = PAGE.read_bytes()

    for mark, name in FONTS.items():
        page = page.replace(mark.encode(), base64.b64encode((PAGE.parent / "web" / "fonts" / name).read_bytes()))

    return page


def code_rev() -> str:
    """The revision of the program and its page as they ship with this version of the panel."""
    h = hashlib.sha256()

    for read in (CODE.read_bytes, page_bytes):
        try:
            h.update(read())
        except OSError:
            pass

    return h.hexdigest()[:16]


def _tls_path() -> Path:
    return get_settings().data_dir / "gdns_tls.json"


def _tls() -> dict:
    """The certificate of the page's name as the panel keeps it: {"host", "cert", "key", "account", "not_after", "made"} (a file of its own beside the database, readable by the panel alone)."""
    p = _tls_path()

    try:
        m = p.stat().st_mtime
    except OSError:
        return {}

    if _MEM["tls"][0] != (str(p), m):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}

        _MEM["tls"] = ((str(p), m), d if isinstance(d, dict) else {})

    return _MEM["tls"][1]


def _tls_save(d: dict) -> None:
    p = _tls_path()
    tmp = p.with_name(p.name + ".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(d), encoding="utf-8")
    tmp.replace(p)
    _MEM["tls"] = (None, {})


def tls_pem(c: dict) -> bytes:
    """What a node gets as tls.pem: the chain, then its key - only for the name the page has NOW."""
    t = _tls()
    return (str(t["cert"]).strip() + "\n" + str(t["key"]).strip() + "\n").encode() if c.get("page_host") and t.get("host") == c["page_host"] and t.get("cert") and t.get("key") else b""


def tls_fp(pem: bytes) -> str:
    return hashlib.sha256(pem).hexdigest()[:16] if pem else ""


def _use_path() -> Path:
    return get_settings().data_dir / "gdns_use.json"


def _use() -> dict:
    """What every customer did, day by day (a file of its own beside the database: it changes every half minute and has no place in a setting). Read once; the job is its only writer."""
    p = _use_path()

    if _MEM["use"] is None or _MEM["use"][0] != str(p):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}

        _MEM["use"] = (str(p), d if isinstance(d, dict) else {})

    return _MEM["use"][1]


def _use_save() -> None:
    p = _use_path()

    try:
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(_use(), separators=(",", ":")), encoding="utf-8")
        tmp.replace(p)
    except OSError as e:
        log.warning("the use of the gaming DNS was not saved: %s", e)


def _over(c: dict) -> list[int]:
    return over_cap(c, _use(), _now())


def link_of(c: dict, key: str) -> str:
    first = next((n.get("self") for n in c["nodes"] if n.get("self")), "")

    if not first or not key:
        return ""

    return f"https://{c['page_host']}/k/{key}" if tls_pem(c) else f"http://{first}/k/{key}"


def _now() -> int:
    return int(time.time())


# ------------------------------------------------------------------ the servers
def _server(server_id: int) -> dict | None:
    with session() as db:
        s = db.get(Server, int(server_id)) if server_id else None
        return None if s is None else {"id": s.id, "name": s.name, "host": s.host, "ssh_user": s.ssh_user, "ssh_port": s.ssh_port, "online": bool(s.online), "role": s.role, "enabled": bool(s.enabled)}


def _node(row: dict) -> Node:
    return Node(row["host"], row["ssh_user"], row["ssh_port"])


def _doc(doc: dict) -> bytes:
    data = json.dumps(doc, separators=(",", ":")).encode()

    if len(data) > DOC_MAX:
        raise ValueError(f"the document of a node is {len(data)} bytes, more than the {DOC_MAX} that can be written: fewer customers or fewer names")

    return data


def _put(row: dict, name: str, data: bytes) -> None:
    out = run_action(_node(row), "gdns_put", {"FILE": name, "B64": base64.b64encode(data).decode()}, timeout=40)

    if "WROTE " not in out:
        raise SSHError(f"{name} was not written on {row['name']}: " + out.strip()[-120:])


def _unit(row: dict, role: str) -> None:
    out = run_action(_node(row), "gdns_unit", {"ROLE": role}, timeout=60)

    if f"GDNS_UNIT {role} active" not in out:
        raise SSHError(f"the gaming DNS ({role}) did not start on {row['name']}: " + out.strip()[-160:])


def _look(row: dict) -> dict:
    return parse_look(run_script(_node(row), "gdns_look", timeout=20))


def _sold(c: dict) -> list[dict]:
    """What the shop bot sold. `bot_server` = the server of the panel the bot really runs on (its database is read there, as root); 0 = the host of the panel's own Shop bot section."""
    if not c["bot_server"]:
        return shopbot.query(BOT_SQL)

    row = _server(c["bot_server"])

    if row is None:
        raise ValueError("the server the shop bot was said to run on is not in the panel any more: choose it again")

    return shopbot.rows(run_script(_node(row), "gdns_bot", {"DB": c["bot_db"]}, timeout=40))


def _panel_ip() -> str:
    """The address this machine goes out with (no packet is sent: a UDP socket is only pointed at a test address). Its own few lines since 1.69.425: it used to borrow them from `facts`, and when they
    were taken out there (1.69.422) the job and the page of the gaming DNS failed at every call - no customer the shop bot sold reached a node."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("192.0.2.1", 9))
            ip = sk.getsockname()[0]
    except OSError:
        ip = ""

    return ip if public_v4(ip) else ""


def _say(level: str, text: str, ref: str) -> None:
    with session() as db:
        emit(db, level, "servers", text, ref)


KEPT = ("on", "nodes", "names", "direct", "upstream", "always", "customers", "next_id", "seen", "bot", "bot_server", "bot_db", "page_host", "page_art", "page_art_n", "limits", "front")          # the document `gamedns`


def _save(c: dict) -> None:
    st.put("gamedns", {k: c[k] for k in KEPT})


def _write_exit(c: dict, exit_server_id: int) -> None:
    row = _server(exit_server_id)

    if row is None:
        raise ValueError("the exit server is not among the servers any more")

    ec = exit_conf(c, exit_server_id)

    if not ec["listen"]:
        run_action(_node(row), "gdns_remove", {"ROLE": "exit"}, timeout=60)
        return

    _put(row, "node.py", CODE.read_bytes())
    _put(row, "exit.json", json.dumps(ec).encode())
    _unit(row, "exit")


# ------------------------------------------------------------------ the owner's word: a node
def add_node(server_id: int, exit_server_id: int) -> dict:
    """Put the gaming DNS on an Iran server, leaving through a foreign server it has a link to. ValueError when the two are not such a pair; SSHError when a server did not take it."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only")

    row, ex = _server(server_id), _server(exit_server_id)

    if row is None or ex is None:
        raise ValueError("there is no server with this id")

    if row["role"] != "iran" or ex["role"] == "iran":
        raise ValueError("a node is an Iran server and its exit is a server abroad")

    if not public_v4(row["host"]):
        raise ValueError("the Iran server must be known to the panel by its public IPv4 address: that address is what the customers type")

    look = _look(row)
    link = next((ln for ln in look["links"] if ln["peer"] == ex["host"] and peer_of(ln["addr"])), None)

    if link is None:
        raise ValueError(f"{row['name']} has no link (GRE) to {ex['name']}: pick a foreign server it has a tunnel with")

    node = {"server_id": row["id"], "exit_server_id": ex["id"], "self": row["host"], "inner": link["addr"].split("/")[0], "exit_inner": peer_of(link["addr"]), "link": link["name"], "code_rev": ""}

    with _LOCK:
        c = conf(st.get("gamedns"))
        c["nodes"] = [n for n in c["nodes"] if int(n.get("server_id") or 0) != row["id"]] + [node]

        if not c["names"]:
            c["names"], c["direct"] = list(DEFAULT_NAMES), list(DEFAULT_DIRECT)

        _write_exit(c, ex["id"])
        _put(row, "node.py", CODE.read_bytes())
        _put(row, "page.html", page_bytes())
        _put(row, "state.json", _doc(node_state(c, node, _panel_ip(), _MEM["acme"], _over(c))))
        _unit(row, "node")
        node["code_rev"] = code_rev()
        _save(c)

    _say("info", f"The gaming DNS runs on {row['name']} ({row['host']}) and leaves through {ex['name']}.", row["name"])
    return state()


def remove_node(server_id: int) -> dict:
    if get_settings().read_only:
        raise ValueError("the panel is read-only")

    with _LOCK:
        c = conf(st.get("gamedns"))
        node = next((n for n in c["nodes"] if int(n.get("server_id") or 0) == int(server_id)), None)

        if node is None:
            raise ValueError("this server is not a node of the gaming DNS")

        row = _server(server_id)

        if row is not None:
            try:
                run_action(_node(row), "gdns_remove", {"ROLE": "node"}, timeout=60)
            except SSHError as e:          # a server that is gone for good must still leave the list
                log.warning("the gaming DNS could not be taken off %s (it leaves the list all the same): %s", row["name"], e)

        c["nodes"] = [n for n in c["nodes"] if n is not node]
        c["seen"].pop(str(server_id), None)

        try:
            _write_exit(c, int(node.get("exit_server_id") or 0))
        except (SSHError, ValueError) as e:
            log.warning("the exit of a removed node was not tidied: %s", e)

        _save(c)

    _MEM["nodes"].pop(int(server_id), None)
    _say("info", f"The gaming DNS was taken off {row['name'] if row else server_id}.", row["name"] if row else "gamedns")
    return state()


# ------------------------------------------------------------------ the owner's word: the front, the way straight abroad
def _install_front(c: dict, row: dict) -> None:
    _put(row, "node.py", CODE.read_bytes())
    _put(row, "front.json", _doc(front_state(c, _over(c))))
    _unit(row, "front")
    c["front"]["code_rev"] = code_rev()


def set_front(server_id: int, who: str | list[int], only: bool = False) -> dict:
    """Which server abroad the games are reached on directly, and for whom: "all", or the numbers of the customers ([] = nobody yet). 0 = no front: everything goes through Iran again. The nodes
    take it within half a minute, and use the front only while they can reach it. ValueError when the server cannot be one; SSHError when it did not take it.
    `only` (1.69.426; the owner, 2026-12-29: "in no way do I want the traffic to come onto Iran - only the small requests") = for everybody, and the Iran servers never carry a game: while the front
    does not answer, a game gets its real address and goes the customer's own way (it may not open), and not one byte of it passes Iran. Only the DNS questions stay there."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only")

    row = _server(server_id) if server_id else None

    if server_id and (row is None or row["role"] == "iran" or not row["enabled"]):
        raise ValueError("the front is a server abroad that is in the panel")

    if row is not None and not public_v4(row["host"]):
        raise ValueError("the server must be known to the panel by its public IPv4 address: that address is what the games' names are answered with")

    with _LOCK:
        c = conf(st.get("gamedns"))
        old = c["front"]

        if row is not None and not c["nodes"]:
            raise ValueError("add a node first: the DNS itself stays in Iran")

        if isinstance(who, list) and any(all(int(x["id"]) != int(cid) for x in c["customers"]) for cid in who):
            raise ValueError("there is no customer with this id")

        if row is None or (old and old["server_id"] != row["id"]):
            c["front"] = {}

        if row is not None:
            same = old.get("server_id") == row["id"] and old.get("ip") == row["host"]
            c["front"] = front_of({"server_id": row["id"], "ip": row["host"], "for": who, "only": bool(only), "code_rev": old.get("code_rev") if same else ""})
            look = _look(row)

            if look["front"] != "active" or not same:
                busy = [p for p in look["ports"] if look["front"] != "active"]

                if busy:
                    raise ValueError(f"port 80 or 443 of {row['name']} is in use by {', '.join(busy)}: the games come in on these two, so they must be free")

                _install_front(c, row)

        _save(c)

        if old and old["server_id"] != c["front"].get("server_id"):          # the nodes first, so nobody is sent to a front that is not there any more
            for n in c["nodes"]:
                nrow = _server(int(n.get("server_id") or 0))

                try:
                    if nrow is not None:
                        _put(nrow, "state.json", _doc(node_state(c, n, _panel_ip(), _MEM["acme"], _over(c))))
                except SSHError as e:
                    log.warning("%s was not told that the front is gone (the next round does it; it falls back by itself): %s", nrow["name"], e)

            orow = _server(old["server_id"])

            try:
                if orow is not None:
                    run_action(_node(orow), "gdns_remove", {"ROLE": "front"}, timeout=60)
            except SSHError as e:
                log.warning("the front could not be taken off %s: %s", orow["name"], e)

    _MEM["front"] = {}
    f = c["front"]
    _say("info", f"Gaming DNS: the games go straight to {row['name']} for " + ("everybody, and nothing of a game passes Iran any more." if f.get("only") else "everybody." if f["for"] == "all" else f"{len(f['for'])} chosen customers.") if row else "Gaming DNS: no way straight abroad any more, the games go through Iran.", row["name"] if row else "gamedns")
    return state()


def _front_look(c: dict) -> tuple[dict, dict] | None:
    """The front read once: (its server, what it said), None when there is none or it did not answer. It never stops the job: the nodes fall back by themselves."""
    f = c["front"]

    if not f:
        return None

    row, mem = _server(f["server_id"]), _MEM.setdefault("front", {})

    try:
        if row is None or not row["enabled"]:
            raise ValueError("the server is not among the servers any more")

        look = _look(row)

        if not look["whole"]:
            raise SSHError("the read came back cut")

        error = "" if look["front"] == "active" else f"the service is {look['front'] or 'unknown'}"

        if row["host"] != f["ip"]:
            error = "the address of the server changed: set the front again"

        mem.update(error=error, at=_now(), active=not error, stats=look["fstats"])
        out = (row, {"stats": look["fstats"], "regs": []})
    except (SSHError, ValueError, OSError, TypeError, AttributeError, KeyError) as e:
        mem.update(error=str(e)[:200], at=_now(), active=False)
        out = None

    name, failing = row["name"] if row else "?", _MEM["failing"]

    if mem["error"] and "front" not in failing:
        failing.add("front")
        _say("warn", f"Gaming DNS: the way straight abroad over {name} does not work ({mem['error'][:120]}). The games go through Iran meanwhile.", name)
    elif not mem["error"] and "front" in failing:
        failing.discard("front")
        _say("ok", f"Gaming DNS: the way straight abroad over {name} works again.", name)

    return out


def _front_seen(looks: dict) -> None:
    """Said once when a node that used the front cannot reach it any more, and once when it can again."""
    ups = _MEM.setdefault("front_up", {})

    for sid, (row, look) in looks.items():
        up = bool((look["stats"].get("front") or {}).get("up"))

        if ups.get(sid) and not up:
            _say("warn", f"Gaming DNS on {row['name']}: the front abroad does not answer from there, the games go through Iran meanwhile.", row["name"])
        elif ups.get(sid) is False and up:
            _say("ok", f"Gaming DNS on {row['name']}: the front abroad answers, the chosen customers go straight there.", row["name"])

        ups[sid] = up


# ------------------------------------------------------------------ (1.69.426) the customers' page has a spare: it follows a node that answers
def page_target(nodes: list[dict], ok: dict, cur: str, since: float, now: float) -> tuple[str, float]:
    """Pure: (the address the page's name should point at now, or "" to leave it; since when its node is failing). `ok`: server id -> did this look find the node well (a node that was not looked at
    is no place to go). The page moves only when the node it lives on has failed at every look for PAGE_AFTER and another node is well; it does not move back by itself - any node serves it."""
    mine = next((n for n in nodes if n.get("self") and n.get("self") == cur), None)

    if mine is None or ok.get(int(mine.get("server_id") or 0)) is not False:
        return "", 0.0

    since = since or now

    if now - since < PAGE_AFTER:
        return "", since

    return next((n["self"] for n in nodes if n.get("self") and n["self"] != cur and ok.get(int(n.get("server_id") or 0)) is True), ""), since


def _page_ip(host: str) -> str:
    try:
        return socket.gethostbyname(host)
    except OSError:
        return ""


def _page_guard(c: dict, ok: dict, now: float) -> None:
    """The owner, 2026-12-29: "make it so that there are no more problems with registering an IP, all of it by itself - a spare server". The page where a customer registers his address is served by
    every node, but its name pointed at one of them: with that server off nobody could register. Now the name follows: its A record is pointed at a node that is well, and the Log says so."""
    host = str(c.get("page_host") or "").lower()

    if not host or len(c["nodes"]) < 2:
        return

    p = _MEM.setdefault("page", {"since": 0.0, "moved": 0.0, "at": "", "told": 0.0})
    cur = p["at"] if p["at"] and now - p["moved"] < PAGE_HOLD else _page_ip(host)
    new, p["since"] = page_target(c["nodes"], ok, cur, p["since"], now)

    if not new:
        return

    from . import failover  # (here: the failover reads half the panel)

    names = {n.get("self"): (_server(int(n.get("server_id") or 0)) or {}).get("name") or n.get("self") for n in c["nodes"]}

    try:
        recs, _err = failover._fetch_records(cur)
        recs = [r for r in recs if str(r.get("fqdn") or "").rstrip(".").lower() == host]

        if not recs:
            if now - p["told"] > 6 * 3600:
                p["told"] = now
                _say("bad", f"Gaming DNS: {names.get(cur)} does not answer and the customers' page {host} lives on it, but its DNS record is in none of the panel's DNS accounts: point {host} at {new} by hand.", "gamedns")

            return

        for r in recs:
            failover._apply_record(r, cur, new)
    except (RuntimeError, ValueError) as e:
        log.warning("the page of the gaming DNS was not moved: %s", str(e)[:160])
        return

    mins = int((now - p["since"]) // 60)
    p.update(at=new, moved=now, since=0.0)
    _say("warn", f"Gaming DNS: the customers' page {host} now lives on {names.get(new)} ({new}): {names.get(cur)} had not answered for {mins} minutes. Customers register their address as before; nothing changes for them.", "gamedns")


# ------------------------------------------------------------------ the job
def run() -> None:
    """Every 30 seconds: read every node, take in what was registered there, write the document to the nodes that do not have the current one. Nothing without a node."""
    if jobs.stopping() or get_settings().read_only:
        return

    c0 = conf(st.peek("gamedns"))

    if not c0["nodes"]:
        return

    looks: dict = {}

    for n in c0["nodes"]:
        sid = int(n.get("server_id") or 0)
        row = _server(sid)
        mem = _MEM["nodes"].setdefault(sid, {})

        if row is None or not row["enabled"]:
            mem.update(error="the server is not among the servers any more", at=_now())
            continue

        try:
            look = _look(row)

            if not look["whole"]:
                raise SSHError("the read came back cut")

            looks[sid] = (row, look)
            mem.update(error="" if look["node"] == "active" else f"the service is {look['node']}", at=_now(), active=look["node"] == "active", stats=look["stats"],
                       link_ok=any(ln["name"] == n.get("link") and peer_of(ln["addr"]) == n.get("exit_inner") for ln in look["links"]))

            if mem["active"] and not mem["link_ok"]:
                mem["error"] = "its link to the exit is gone: the games are not carried (add the node again with a foreign server it has a tunnel with)"
        except (SSHError, ValueError, OSError, TypeError, AttributeError, KeyError) as e:          # (whatever one node sent: the others are still read and written)
            mem.update(error=str(e)[:200], at=_now(), active=False)
            looks.pop(sid, None)

        _tell(sid, row["name"], mem.get("error") or "")

    flook = _front_look(c0)

    if c0["front"]:
        _front_seen(looks)

    sold = None

    if c0["bot"]:          # what the shop bot sold since the last look (one read of its table; a failed read changes nothing)
        try:
            sold = _sold(c0)
            _MEM.update(bot_at=_now(), bot_error="", bot_rows=len(sold))
        except (SSHError, RuntimeError, ValueError, OSError, KeyError, TypeError) as e:
            _MEM["bot_error"] = str(e)[:200]

    with _LOCK:
        c = conf(st.get("gamedns"))
        regs, changed, used_changed, use, now, warn = [], False, False, _use(), _now(), []
        gone_said = full_said = ""

        if sold is not None and c["bot"] and merge_bot(c, sold, _now()):
            changed = True

        left = prune(c, now) if sold is not None and c["bot"] else []          # (only after a good read of the bot's table: its rows decide who has ended)

        if left:
            changed = True
            gone_said = f"Gaming DNS: {len(left)} subscription(s) that ended more than {GONE_AFTER // 86400} days ago left the list ({', '.join(left[:5])}{' …' if len(left) > 5 else ''})."

        if sold is not None and c["bot"] and len(c["customers"]) >= MAX_CUSTOMERS and now - _MEM.get("full_told", 0) > 6 * 3600:
            _MEM["full_told"] = now
            full_said = f"Gaming DNS: the list is full ({MAX_CUSTOMERS} customers). A new subscription of the shop bot is NOT taken in and its link opens nothing: remove ended customers."

        for sid, (_row, look) in [*looks.items(), *([("front", flook)] if flook else [])]:          # (what goes straight abroad is counted by the front, into the same use of the customer)
            seen = c["seen"].get(str(sid), 0.0)
            new = [r for r in look["regs"] if r["t"] > seen]

            if new:
                regs += new
                c["seen"][str(sid)] = max(r["t"] for r in new)
                changed = True

            first = sid not in _MEM["used"]          # the first read after a start of the PANEL: what the node counted until now was (mostly) added before - it is the line to count from, not use to add
            last = _MEM["used"].setdefault(sid, {})
            known = {str(x.get("id")): x for x in c["customers"]}

            for what, letter in COUNTERS.items():
                cur = look["stats"].get(what)
                more = deltas(last.setdefault(what, {}), {str(k): v for k, v in cur.items()} if isinstance(cur, dict) else {})

                if first:
                    continue

                for cid, n in more.items():
                    if cid not in known:
                        continue

                    use_add(use, cid, letter, n, now)
                    used_changed = True

                    if letter == "b":
                        known[cid]["used"] = int(known[cid].get("used") or 0) + n
                        changed = True

        for r in regs:          # an address new to him, registered on his page: counted, so a link that goes from hand to hand shows
            if not r.get("del") and any(int(x["id"]) == int(r["id"]) for x in c["customers"]):
                use_add(use, r["id"], "m", 1, now)
                used_changed = True

        if used_changed:
            for cid in [k for k in use if not any(str(x.get("id")) == k for x in c["customers"])]:
                del use[cid]

            warn = _warn(c, use, now)
            _use_save()

        if apply_regs(c["customers"], regs):
            changed = True

        if changed:
            _save(c)

    for text, ref in warn:
        _say("warn", text, ref)

    if gone_said:
        _say("info", gone_said, "gamedns")

    if full_said:
        _say("bad", full_said, "gamedns")

    panel_ip, rev, pem, over = _panel_ip(), code_rev(), tls_pem(c), _over(c)

    if flook and c["front"] and c["front"]["server_id"] == flook[0]["id"]:          # the front before the nodes: nobody is sent to a front that does not know him yet
        try:
            if c["front"]["code_rev"] != rev:
                with _LOCK:
                    c2 = conf(st.get("gamedns"))

                    if c2["front"].get("server_id") == flook[0]["id"]:
                        _install_front(c2, flook[0])
                        _save(c2)
            elif flook[1]["stats"].get("rev") != front_state(c, over)["rev"]:
                _put(flook[0], "front.json", _doc(front_state(c, over)))
        except (SSHError, ValueError, OSError, TypeError, KeyError) as e:
            _MEM["front"]["error"] = str(e)[:200]

    for n in c["nodes"]:
        sid = int(n.get("server_id") or 0)

        if sid not in looks:
            continue

        row, look = looks[sid]
        want = node_state(c, n, panel_ip, _MEM["acme"], over)

        try:
            if n.get("code_rev") != rev:          # a new version of the panel: the program and the page go to the node (and the program to its exit) again
                with _LOCK:
                    c2 = conf(st.get("gamedns"))
                    _write_exit(c2, int(n.get("exit_server_id") or 0))
                    _put(row, "node.py", CODE.read_bytes())
                    _put(row, "page.html", page_bytes())
                    _put(row, "state.json", _doc(want))
                    _unit(row, "node")

                    for x in c2["nodes"]:
                        if int(x.get("server_id") or 0) == sid:
                            x["code_rev"] = rev

                    _save(c2)
            elif look["stats"].get("rev") != want["rev"]:
                _put(row, "state.json", _doc(want))

            if pem and look["stats"].get("tls") != tls_fp(pem):          # the certificate of the page's name: to a node that does not have this one
                _put(row, "tls.pem", pem)
        except (SSHError, ValueError, OSError, TypeError, KeyError) as e:
            _MEM["nodes"][sid]["error"] = str(e)[:200]
            _tell(sid, row["name"], str(e))

    try:
        _page_guard(c, {int(n.get("server_id") or 0): int(n.get("server_id") or 0) in looks and looks[int(n.get("server_id") or 0)][1]["node"] == "active" for n in c0["nodes"]}, _now())
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as e:          # the page's spare must never end the job
        log.warning("the look at the page of the gaming DNS failed: %s", str(e)[:160])

    t = _tls()

    if pem and int(t.get("not_after") or 0) - _now() < RENEW_DAYS * 86400 and _MEM["cert"].get("state") != "working" and _now() - int(_MEM["cert"].get("at") or 0) > RENEW_EVERY:
        try:          # the certificate the owner once asked for is kept alive: asked for again well before its end
            cert_start()
        except ValueError as e:
            log.warning("the certificate of the gaming DNS page was not asked for again: %s", e)


# ------------------------------------------------------------------ the certificate of the page's own name
def _proof(token: str, value: str) -> None:
    """The proof a certificate authority asks for, put on (or taken off) every node at once: it goes into their documents, and a node answers it on plain HTTP."""
    _MEM["acme"] = {token: value} if token else {}

    with _LOCK:
        c, ip = conf(st.get("gamedns")), _panel_ip()

        for n in c["nodes"]:
            row = _server(int(n.get("server_id") or 0))

            if row is not None and row["enabled"]:
                try:
                    _put(row, "state.json", _doc(node_state(c, n, ip, _MEM["acme"], _over(c))))
                except SSHError as e:
                    if token:
                        raise

                    log.warning("the proof was not taken off %s (the next round does it): %s", row["name"], e)

    if token:
        time.sleep(PROOF_WAIT)


def _cert_work(host: str) -> None:
    try:
        got = acme_min.issue(host, _proof, account_key=_tls().get("account") or None)
        _tls_save({"host": host, "cert": got["cert"], "key": got["key"], "account": got["account"], "not_after": int(got["not_after"]), "made": _now()})
        _MEM["cert"] = {"state": "ok", "text": "", "at": _now()}
        _say("ok", f"Gaming DNS: the certificate of {host} is here; the nodes take it within a minute and the customers' links become https://{host}/k/…", "gamedns")
    except (acme_min.AcmeError, SSHError, ValueError, OSError, KeyError, TypeError) as e:
        _MEM["cert"] = {"state": "failed", "text": str(e)[:300], "at": _now()}
        _say("warn", f"Gaming DNS: no certificate for {host}: {str(e)[:200]}", "gamedns")


def cert_start() -> dict:
    """The owner's word (and, later, the job's renewal): ask Let's Encrypt for a certificate of the page's name. It runs beside the request (half a minute); the state shows how it went.
    ValueError when there is no name, no node, or one is being asked for right now."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only")

    c = conf(st.get("gamedns"))

    if not c["page_host"]:
        raise ValueError("give the page a name first")

    if not c["nodes"]:
        raise ValueError("there is no node that could answer for this name")

    if _MEM["cert"].get("state") == "working":
        raise ValueError("a certificate is being asked for right now")

    _MEM["cert"] = {"state": "working", "text": "", "at": _now()}
    threading.Thread(target=_cert_work, args=(c["page_host"],), daemon=True, name="gdns-cert").start()
    return state()


def _warn(c: dict, use: dict, now: float) -> list[tuple[str, str]]:
    """What to say in the Log about customers who stand out today - once a day for a customer and a reason. The panel only says it: nothing is done to anybody here."""
    out, day, words = [], day_of(now), {"heavy": "carried {gb:.1f} GB today", "capped": "used up his share of today: his games go his own way until tomorrow",
                                         "moves": "changed his address {moves} times today (a link that is passed around looks like this)", "limited": "was held back by a limit {lim} times today (a flood, or a program that asks without end)"}

    for x in c["customers"]:
        u = use.get(str(x["id"])) or {}
        said = u.setdefault("w", {}) if u else {}

        for f in flags_of(u, c["limits"], now):
            if said.get(f) != day:
                said[f] = day
                out.append((f"Gaming DNS: the customer {user_name(x)}{' (' + own_name(x)[:60] + ')' if own_name(x) else ''} " + words[f].format(gb=use_sum(u, "b", now) / 2 ** 30, moves=use_sum(u, "m", now), lim=use_sum(u, "l", now)) + ".", "gamedns"))

    return out


def _tell(sid: int, name: str, error: str) -> None:
    """Said once when a node starts failing and once when it is well again."""
    if error and sid not in _MEM["failing"]:
        _MEM["failing"].add(sid)
        _say("warn", f"Gaming DNS on {name}: {error[:160]}. Customers who have it as their only DNS cannot open anything until it is back - that is what the second address is for.", name)
    elif not error and sid in _MEM["failing"]:
        _MEM["failing"].discard(sid)
        _say("ok", f"Gaming DNS on {name} is well again.", name)


# ------------------------------------------------------------------ the owner's word: the list and the customers
def configure(on: bool | None = None, names: list[str] | None = None, direct: list[str] | None = None, upstream: list[str] | None = None, always: list[str] | None = None, bot: bool | None = None, bot_server: int | None = None,
              bot_db: str | None = None, page_host: str | None = None, page_art: str | None = None, page_art_n: int | None = None, limits: dict | None = None) -> dict:
    with _LOCK:
        c = conf(st.get("gamedns"))

        if limits is not None:          # only the numbers that were sent; the others stay
            c["limits"] = limits_of({**c["limits"], **{k: v for k, v in limits.items() if k in LIMITS and v is not None}})

        if page_art is not None:          # the folder of the pictures behind the page ("" = none)
            if page_art and (not re.fullmatch(ART_RE, page_art) or not page_art.endswith("/")):
                raise ValueError("the folder of the pictures is an https address that ends with /")

            c["page_art"] = page_art

        if page_art_n is not None:
            c["page_art_n"] = max(0, min(200, int(page_art_n)))

        if page_host is not None:          # the name of the customers' page ("" = back to the bare address of the first node)
            page_host = page_host.strip().lower().rstrip(".")

            if page_host and (len(page_host) > 253 or not re.fullmatch(NAME_RE, page_host)):
                raise ValueError("the name of the page is a plain host name, like dns.example.com")

            c["page_host"] = page_host

        if bot_server is not None:
            if bot_server and _server(bot_server) is None:
                raise ValueError("there is no such server")

            c["bot_server"] = int(bot_server)

        if bot_db is not None:
            if not re.fullmatch(r"[A-Za-z0-9_]{1,40}", bot_db):
                raise ValueError("the name of the bot's database: letters, digits and _ only")

            c["bot_db"] = bot_db

        if bot is not None:
            c["bot"] = bool(bot)

        if on is not None:
            c["on"] = bool(on)

        if names is not None:
            c["names"] = clean_names(names)

        if direct is not None:
            c["direct"] = clean_names(direct, "direct")

        for key, value in (("upstream", upstream), ("always", always)):
            if value is not None:
                value = [str(x).strip() for x in value if str(x).strip()]

                if len(value) > 8 or any(not public_v4(x) for x in value):
                    raise ValueError(f"{key}: at most 8 public IPv4 addresses")

                c[key] = value

        _save(c)

    return state()


def _customer(c: dict, cid: int) -> dict:
    cust = next((x for x in c["customers"] if int(x.get("id") or 0) == int(cid)), None)

    if cust is None:
        raise ValueError("there is no customer with this id")

    return cust


def _clean_ips(c: dict, cust: dict, ips: list[str]) -> list[str]:
    out: list[str] = []

    for raw in ips:
        ip = str(raw).strip()

        if not public_v4(ip):
            raise ValueError(f"{ip[:40]!r} is not a public IPv4 address")

        if ip not in out:
            out.append(ip)

    return out[-max(1, int(cust.get("max") or 1)):]


def add_customer(name: str, days: int = 30, max_ips: int = 1, note: str = "") -> dict:
    """A new customer: a key of his own, `days` from now (0 = no end), `max_ips` addresses at a time. Returns the customer with his link."""
    name = str(name).strip()

    if not name or len(name) > 60:
        raise ValueError("give the customer a name of at most 60 letters")

    with _LOCK:
        c = conf(st.get("gamedns"))

        if len(c["customers"]) >= MAX_CUSTOMERS:
            raise ValueError(f"the gaming DNS holds {MAX_CUSTOMERS} customers at most for now")

        cust = {"id": c["next_id"], "name": name, "key": secrets.token_urlsafe(18), "max": max(1, min(10, int(max_ips))), "until": _now() + int(days) * 86400 if int(days) > 0 else 0, "off": False, "ips": [], "used": 0,
                "made": _now(), "note": str(note)[:200]}
        c["customers"].append(cust)
        c["next_id"] += 1
        _save(c)

    return {**cust, "link": link_of(c, cust["key"])}


def edit_customer(cid: int, name: str | None = None, add_days: int | None = None, until: int | None = None, max_ips: int | None = None, off: bool | None = None, ips: list[str] | None = None, note: str | None = None,
                  new_key: bool = False, blocked: bool | None = None) -> dict:
    with _LOCK:
        c = conf(st.get("gamedns"))
        cust = _customer(c, cid)

        if name is not None:
            if not str(name).strip() or len(str(name).strip()) > 60:
                raise ValueError("give the customer a name of at most 60 letters")

            cust["name"] = str(name).strip()

        if until is not None:
            cust["until"] = max(0, int(until))

        if add_days:          # a renewal: from the end of what he has, or from now when it has run out
            cust["until"] = max(int(cust.get("until") or 0), _now()) + int(add_days) * 86400

        if max_ips is not None:
            cust["max"] = max(1, min(10, int(max_ips)))
            cust["ips"] = (cust.get("ips") or [])[-cust["max"]:]

        if off is not None:
            cust["off"] = bool(off)

        if blocked is not None:          # the panel's OWN switch: also for a customer of the shop bot, whose "off" is the bot's and is put back at the next look
            cust["blocked"] = bool(blocked)

        if note is not None:
            cust["note"] = str(note)[:200]

        if ips is not None:
            cust["ips"] = _clean_ips(c, cust, ips)

        if new_key:
            cust["key"] = secrets.token_urlsafe(18)

        _save(c)

    return {**cust, "link": link_of(c, cust["key"])}


def customer_use(cid: int, days: int = 30) -> dict:
    """One customer with what he did day by day, the oldest first: bytes carried, DNS questions, connections, held back by a limit, addresses changed."""
    c = conf(st.get("gamedns"))
    cust, now = _customer(c, cid), _now()
    u = _use().get(str(cust["id"])) or {}
    rows = [{"day": day_of(now - i * 86400), **{k: int((u.get(letter) or {}).get(day_of(now - i * 86400), 0)) for k, letter in (("bytes", "b"), ("questions", "q"), ("connections", "n"), ("limited", "l"), ("moves", "m"))}}
            for i in range(max(1, min(KEEP_DAYS, int(days))) - 1, -1, -1)]
    return {**_shown(c, cust, now), "days": rows}


def remove_customer(cid: int) -> dict:
    with _LOCK:
        c = conf(st.get("gamedns"))
        cust = _customer(c, cid)
        c["customers"] = [x for x in c["customers"] if x is not cust]

        if isinstance(c["front"].get("for"), list):
            c["front"]["for"] = [x for x in c["front"]["for"] if x != int(cid)]

        _save(c)

    return state()


# ------------------------------------------------------------------ what the API shows
def _shown(c: dict, x: dict, now: int) -> dict:
    """One customer as the page gets him: what is kept, his link, is he let in now, and his use in short (the days themselves come with customer_use)."""
    u = _use().get(str(x.get("id"))) or {}
    return {**copy.deepcopy(x), "user": user_name(x), "own": own_name(x), "link": link_of(c, str(x.get("key") or "")), "blocked": bool(x.get("blocked")), "live": bool(c["on"]) and not x.get("off") and not x.get("blocked") and not (x.get("until") and x["until"] < now),
            "today": use_sum(u, "b", now), "d7": use_sum(u, "b", now, 7), "d30": use_sum(u, "b", now, 30), "questions": use_sum(u, "q", now), "moves": use_sum(u, "m", now), "limited": use_sum(u, "l", now),
            "last": int(u.get("last") or 0), "flags": flags_of(u, c["limits"], now)}


def state() -> dict:
    c = conf(st.get("gamedns"))
    now, nodes, pem, t = _now(), [], tls_pem(c), _tls()

    for n in c["nodes"]:
        sid = int(n.get("server_id") or 0)
        row, ex, mem = _server(sid), _server(int(n.get("exit_server_id") or 0)), _MEM["nodes"].get(sid, {})
        s = mem.get("stats") or {}
        nodes.append({"server_id": sid, "server": row["name"] if row else "", "address": n.get("self") or "", "exit_server_id": int(n.get("exit_server_id") or 0), "exit": ex["name"] if ex else "", "link": n.get("link") or "",
                      "active": bool(mem.get("active")), "error": mem.get("error") or "", "looked_at": mem.get("at") or 0, "current": bool(s) and s.get("rev") == node_state(c, n, _panel_ip(), _MEM["acme"], _over(c))["rev"], "tls": bool(pem) and s.get("tls") == tls_fp(pem),
                      "queries": int(s.get("queries") or 0), "game_queries": int(s.get("game_queries") or 0), "refused": int(s.get("refused") or 0), "carried": int(s.get("carried") or 0), "open": int(s.get("open") or 0),
                      "bytes": int(s.get("bytes") or 0), "exit_failed": int(s.get("exit_failed") or 0), "since": int(s.get("since") or 0), "front_up": bool((s.get("front") or {}).get("up")), "front_bad": [str(x)[:80] for x in (s.get("front") or {}).get("bad") or []][:50]})

    f, fm = c["front"], _MEM.get("front") or {}
    frow, fs = _server(f["server_id"]) if f else None, fm.get("stats") or {}
    front = {"server_id": f["server_id"], "server": frow["name"] if frow else "", "address": f["ip"], "for": f["for"], "only": bool(f.get("only")), "active": bool(fm.get("active")), "error": fm.get("error") or "", "carried": int(fs.get("carried") or 0), "open": int(fs.get("open") or 0),
             "refused": int(fs.get("refused") or 0), "bytes": int(fs.get("bytes") or 0)} if f else None
    customers = [_shown(c, x, now) for x in c["customers"]]
    return {"front": front, "limits": c["limits"], "on": c["on"], "nodes": nodes, "names": c["names"], "direct": c["direct"], "upstream": c["upstream"], "always": c["always"], "customers": customers, "dns": [n.get("self") for n in c["nodes"] if n.get("self")],
            "every": EVERY, "max_customers": MAX_CUSTOMERS, "bot": c["bot"], "bot_server": c["bot_server"], "bot_db": c["bot_db"], "page_host": c["page_host"], "page_art": c["page_art"], "page_art_n": c["page_art_n"],
            "cert": {"state": _MEM["cert"].get("state") or "", "text": _MEM["cert"].get("text") or "", "ready": bool(pem), "host": str(t.get("host") or ""), "not_after": int(t.get("not_after") or 0)}, "bot_at": _MEM["bot_at"], "bot_error": _MEM["bot_error"], "bot_rows": _MEM["bot_rows"]}


# ------------------------------------------------------------------ backup and restore (the encrypted file itself is made by services/backup.py)
def backup_ready() -> bool:
    c = conf(st.get("gamedns"))
    return bool(c["customers"] or c["nodes"])


def backup_data() -> dict:
    """Everything the panel keeps about the gaming DNS: the document, the use day by day, the certificate - and, to read by a person, which servers the nodes were."""
    with _LOCK:
        c = conf(st.get("gamedns"))
        out = {"doc": {k: c[k] for k in KEPT}, "use": copy.deepcopy(_use()), "tls": dict(_tls())}

    pairs = [(_server(int(n.get("server_id") or 0)), _server(int(n.get("exit_server_id") or 0))) for n in c["nodes"]]
    return {**out, "nodes": [{"server": a["name"] if a else "", "address": n.get("self") or "", "exit": b["name"] if b else ""} for n, (a, b) in zip(c["nodes"], pairs, strict=True)]}


def clean_customer(x) -> dict | None:
    """Pure: one customer of a backup file as the document keeps him, or None when it is not one (a file is never taken at its word)."""
    if not isinstance(x, dict) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", str(x.get("key") or "")):
        return None

    try:
        cid, top = int(x["id"]), max(1, min(10, int(x.get("max") or 1)))
        out = {"id": cid, "name": str(x.get("name") or f"customer {cid}")[:60], "key": str(x["key"]), "max": top, "until": max(0, int(x.get("until") or 0)), "off": bool(x.get("off")),
               "ips": [ip for ip in x.get("ips") or [] if isinstance(ip, str) and public_v4(ip)][-top:], "used": max(0, int(x.get("used") or 0)), "made": max(0, int(x.get("made") or 0)), "note": str(x.get("note") or "")[:200]}
    except (TypeError, ValueError, KeyError, OverflowError):
        return None

    if cid < 1:
        return None

    if re.fullmatch(r"\d{3,20}", str(x.get("bot_uid") or "")):
        out["bot_uid"] = str(x["bot_uid"])

        if re.fullmatch(r"\d{1,10}", str(x.get("bot_sid") or "")):
            out["bot_sid"] = str(x["bot_sid"])

    if x.get("blocked"):
        out["blocked"] = True

    return out


def merge_backup(c: dict, doc: dict, mode: str) -> dict:
    """Pure: the document of a backup into the one of now (`c`, changed in place). `missing`: only the customers who are gone come back, and what is empty now is filled. `all`: the customers, the names and the limits are the
    backup's. Never, in either way: a node (a program on a server is put there by Add node), the address a customer who is still here uses NOW (an old one would cut him off), and what belongs to the shop bot (whom it sold to,
    until when, with which key: the bot itself is the master of that). Returns what was done, with `ids` = {number in the backup: number here}."""
    old = [y for y in (clean_customer(x) for x in doc.get("customers") or []) if y]
    here = c["customers"]
    by_ref = {_bot_ref(x["bot_uid"], x.get("bot_sid")): x for x in here if x.get("bot_uid")}
    by_key = {str(x.get("key")): x for x in here}
    by_born = {(int(x["id"]), int(x.get("made") or 0)): x for x in here if not x.get("bot_uid")}
    done = {"added": 0, "updated": 0, "removed": 0, "skipped": len(doc.get("customers") or []) - len(old), "ids": {}}
    met: set = set()
    b = conf({k: doc.get(k) for k in KEPT if k != "customers"})
    c["next_id"] = max([c["next_id"], min(b["next_id"], 10 ** 9), *(int(x["id"]) + 1 for x in here)])          # (the number of a customer who was removed is never given again)

    for y in old:
        cur = by_ref.get(_bot_ref(y["bot_uid"], y.get("bot_sid"))) if y.get("bot_uid") else None
        cur = cur or by_key.get(y["key"]) or (None if y.get("bot_uid") else by_born.get((y["id"], y["made"])))

        if cur is not None:
            done["ids"][str(y["id"])] = int(cur["id"])
            met.add(int(cur["id"]))

            if mode == "all":
                want = {k: y[k] for k in (("name", "note") if cur.get("bot_uid") else ("name", "note", "key", "max", "until", "off"))}
                want["blocked"] = bool(y.get("blocked"))

                if any((cur.get(k) or False) != (v or False) for k, v in want.items()):
                    cur.update(want)
                    cur["ips"] = (cur.get("ips") or [])[-max(1, int(cur.get("max") or 1)):]
                    done["updated"] += 1

            continue

        if len(here) >= MAX_CUSTOMERS:
            done["skipped"] += 1
            continue

        was = y["id"]

        if any(int(x["id"]) == was for x in here):
            y["id"] = c["next_id"]

        c["next_id"] = max(c["next_id"], y["id"] + 1)
        taken = {ip for x in here for ip in x.get("ips") or []}
        y["ips"] = [ip for ip in y["ips"] if ip not in taken]          # (an address belongs to one customer: the one who has it now keeps it)
        here.append(y)
        by_key[y["key"]] = y
        met.add(y["id"])
        done["ids"][str(was)] = y["id"]
        done["added"] += 1

    if mode == "all":
        gone = [x for x in here if int(x["id"]) not in met and not (c["bot"] and x.get("bot_uid"))]
        c["customers"] = [x for x in here if x not in gone]
        done["removed"] = len(gone)

    for k in ("names", "direct"):
        if mode == "all" or not c[k]:
            c[k] = clean_names(b[k], k)

    if mode == "all":
        c["on"], c["limits"] = b["on"], b["limits"]
        c["upstream"], c["always"] = [x for x in b["upstream"] if public_v4(x)][:8], [x for x in b["always"] if public_v4(x)][:8]

    if (mode == "all" or not c["page_host"]) and re.fullmatch(NAME_RE, b["page_host"] or "-"):
        c["page_host"] = b["page_host"]

    if (mode == "all" or not c["page_art"]) and re.fullmatch(ART_RE, b["page_art"]) and b["page_art"].endswith("/"):
        c["page_art"], c["page_art_n"] = b["page_art"], max(0, min(200, b["page_art_n"]))

    have = {str(n.get("self")) for n in c["nodes"]}
    done["nodes_gone"] = [str(n.get("self"))[:40] for n in b["nodes"] if n.get("self") and str(n.get("self")) not in have]
    return done


def merge_use(use: dict, old: dict, ids: dict) -> bool:
    """Pure: the days of a backup into the use of now: a day that is already here stays as it is. True when something came in."""
    changed = False

    for cid, u in old.items():
        to = ids.get(str(cid))

        if to is None or not isinstance(u, dict):
            continue

        cur = use.setdefault(str(to), {})

        for letter in ("b", "q", "n", "l", "m"):
            for day, n in (u.get(letter) if isinstance(u.get(letter), dict) else {}).items():
                if re.fullmatch(r"\d{8}", str(day)) and isinstance(n, int) and not isinstance(n, bool) and n >= 0 and day not in cur.setdefault(letter, {}):
                    cur[letter][day] = n
                    changed = True

            if len(cur.get(letter) or {}) > KEEP_DAYS:
                cur[letter] = {k: cur[letter][k] for k in sorted(cur[letter])[-KEEP_DAYS:]}

        if isinstance(u.get("last"), int) and u["last"] > int(cur.get("last") or 0):
            cur["last"] = u["last"]
            changed = True

    return changed


def restore(doc: dict, use: dict, tls: dict, mode: str = "missing") -> dict:
    """Take a backup in (see merge_backup). ValueError, with nothing changed, when it does not fit. The job writes the result to the nodes."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only")

    if mode not in ("missing", "all"):
        raise ValueError("the way to restore is 'missing' (only the customers who are gone) or 'all' (as in the backup)")

    with _LOCK:
        c = conf(copy.deepcopy(st.get("gamedns")))

        try:
            done = merge_backup(c, doc, mode)
        except (TypeError, AttributeError, KeyError, OverflowError) as e:
            raise ValueError("this is not a gaming DNS backup: " + str(e)[:80])

        for n in c["nodes"]:          # refused here, in words, when a node could not hold it
            _doc(node_state(c, n))

        _save(c)

        if merge_use(_use(), use, done["ids"]):
            _use_save()

        now = _tls()

        if tls.get("host") == c["page_host"] and c["page_host"] and now.get("host") != c["page_host"] and all(isinstance(tls.get(k), str) and tls[k] for k in ("cert", "key")) and int(tls.get("not_after") or 0) > _now():
            _tls_save({k: tls[k] for k in ("host", "cert", "key", "account", "not_after", "made") if k in tls})
            done["cert"] = True

    del done["ids"]
    _say("info", "Gaming DNS: " + restore_text(done), "gamedns")
    return done


def restore_text(d: dict) -> str:
    bits = [f"{d[k]} {word}" for k, word in (("added", "put back"), ("updated", "set as in the backup"), ("removed", "removed (they were not in the backup)"), ("skipped", "left out (not a customer, or no room)")) if d.get(k)]
    text = "customers restored: " + ", ".join(bits) + "." if bits else "nothing had to be put back: every customer of the backup is here."

    if d.get("cert"):
        text += " The certificate of the page came back too."

    if d.get("nodes_gone"):
        text += f" These nodes of the backup are not here now, add them on the tab Nodes: {', '.join(d['nodes_gone'])}."

    return text


# the list a first node starts with (the owner changes it on the page). Names whose game talks on ports other than 80 and 443 do NOT belong here: such a name would be answered with our address and the game
# would find nobody on its own port.
DEFAULT_NAMES = ["playstation.com", "playstation.net", "sonyentertainmentnetwork.com", "xboxlive.com", "xbox.com", "epicgames.com", "epicgames.dev", "ea.com", "origin.com", "activision.com", "callofduty.com", "battle.net",
                 "blizzard.com", "riotgames.com", "playvalorant.com", "leagueoflegends.com", "rockstargames.com", "ubisoft.com", "ubi.com"]
DEFAULT_DIRECT = ["dl.playstation.net", "assets1.xboxlive.com", "assets2.xboxlive.com", "download.epicgames.com"]          # the big downloads: left alone, they go the customer's own way
