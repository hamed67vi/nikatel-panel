"""Editable panel settings (as opposed to deployment settings in config.py): one JSON document per
key in the `settings` table. Telegram credentials live here too - the data dir is 0700 and the API
never returns them in clear."""
from __future__ import annotations

import copy
import threading
import time
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from ..db import engine, generation, session
from ..models import Setting

DEFAULTS: dict[str, dict[str, Any]] = {
    "telegram": {"enabled": False, "token": "", "chat_id": "", "thread_id": 0, "quiet": True},          # quiet (1.69.429): only what needs the owner goes to Telegram, short and in Persian (services/telegram.py quiet)
    # down_seconds / up_seconds: how long a thing must stay bad / good (as its checker confirmed it) before one DOWN / UP message (services/alerts.py); the older rules (failed checks in a row, minutes, stable seconds) became these two - see _alerts_today
    "alerts": {"down_seconds": 10, "up_seconds": 15, "remind_hours": 0, "flap_max": 3, "flap_quiet_hours": 6, "muted": [],
               "down_seconds_by_kind": {"config": 300, "tunnel": 60, "server": 90, "node": 120}},          # (1.69.273: a blip is not told - each kind waits at least this long before its DOWN goes out; the base down_seconds is the floor)
    "report": {"enabled": True, "hour": 9, "tz_offset_minutes": 210},   # 09:00 Tehran (UTC+3:30)
    "alerts_held": {"items": [], "lost": 0, "why": ""},          # the alerts Telegram REFUSED (services/alerts.py): kept and sent in one message when it answers again
    "chronic": {"told": {}, "moved": {}, "last_move": 0},         # the chronic look (services/chronic.py): when each chronic tunnel was told and moved
    "backup": {"enabled": True, "hour": 3, "keep_days": 14, "send_telegram": True, "every_minutes": 0, "tg_every": "all", "parts": {"panel": {"enabled": True, "topic": 0, "topic_name": ""}, "bot": {"enabled": True, "topic": 0, "topic_name": ""}}},
    # the smart repair is on by default (restart, rebuild, a new GRE link, another tunnel type - by itself); it can be switched off on Smart repair to work by hand
    "repair": {"auto": True, "after_seconds": 0, "level": "switch", "mode": "", "server_minutes": 10, "wait_minutes": 1, "temp_minutes": 10},       # (1.69.345) wait_minutes: an Iran server off or cut off this long gets temporary tunnels on another Iran server; temp_minutes: the old tunnels are kept this long after the cut (0: moved for good at once, as before); server_minutes: no longer used       # after_seconds: no longer used - the Doctor starts at the first moment a tunnel is down (kept so that an old client and an old saved value do not break)   # mode: off | fix | move (the Doctor; "" = not chosen yet: derived from the old `auto` switch, so an install that had it off stays off); server_minutes: an Iran server off this long is replaced (mode move)
    "outbound": {"mode": "spread", "gateways": [], "foreign": [], "ports": [], "port_mark": 0, "routes": [], "health": {}, "users": {"mode": "manual", "after_minutes": 5, "back_minutes": 30, "auto": {}}},                         # the Outbound section (services/outbound.py): how the exits are used, the Iran servers that carry it, the forwards, what the last checks found. The exit links themselves are in the table outbound_configs
    # the outbounds of the national doors (services/natout.py): the door servers, the SOCKS address they are reached through while Iran is closed, per outbound its number, name, volume and subscription link (a secret: never returned), what was counted
    "natout": {"servers": [], "way": "", "mode": "switch", "names": {}, "use": {}},
    "accounts": {"links": [], "sub_secret": ""},                                                                         # hand-made links between users with different names on different panels (services/accounts.py)
    "capacity": {"tunnels": {}, "acted": {}},                    # the tunnels whose capacity is filling and when the Doctor last looked for more (services/capacity.py)
    "doctor": {"moves": [], "suggestions": [], "back": {}, "tried": {}, "res_at": {}, "retyped": {}, "retype_done": {}, "retype_log": {}, "dns_heal": {}},                  # the Doctor's ledger of moves, its suggestions, who came back when
    # the tunnel cores (services/engines.py): `auto` = the Doctor keeps them up to date by itself (off until the owner switches it on), `hour` = the local hour it starts (panel clock), `bad` = {core: version} that did
    # not hold on a server and was put back (never tried again by itself), `last` = what the last automatic run did
    "pathprobe": {"restarted": {}, "escalated": {}},                               # the layered look (services/pathprobe.py): when a tunnel was last restarted by it, per tunnel name
    "janitor": {"done": [], "pointed": {}, "calm": {}},                      # (pointed: when the DNS names of a second copy were moved to the keeper, per tunnel id)
    "retypewatch": {"watch": {}},                                 # the notes of the changes of type the Doctor watches the users after (services/retypewatch.py)
    "testbudget": {"daily_gb": 30.0, "day": 0, "bytes": 0, "by": {}, "tests": {}, "days": {}, "days_by": {}, "firsts": {}, "firsts_day": 0, "speed_days": 10.0},          # the volume the Doctor's own speed tests moved today and the daily budget (services/testbudget.py)
    "wiremeter": {"rings": {}},                                   # the wire meter (services/wiremeter.py): per tunnel the last 24 hours of [time, users bytes, wire bytes]
    "livedayuse": {"ring": {}, "at": 0},                          # the users' last 24 hours per tunnel with no counter of its own (services/livebw.py `day_*`): {tunnel: {hour: [highest download Mb/s, sum of samples, samples]}}
    "duel": {"on": True, "cases": {}},                            # the duel (services/duel.py): `on` = the owner's switch, `cases` = per tunnel the rounds of its test against its standby and what they decided
    "nodedns": {"healed": {}, "done": []},                        # the Doctor's look at the name lookups of the foreign servers (services/nodedns.py): when a server's resolvers were last put in order (per server id), and the times of the heals of the last day
    "orphans": {"seen": {}, "done": []},                          # the Doctor's sweep of leftovers (services/orphans.py): when a unit was first seen unowned and idle, and when it removed one
                                     # when the Doctor last removed an extra copy of a tunnel (services/janitor.py: one every half hour, three a day)
    "engines": {"paused": False, "hour": 5, "bad": {}, "last": {}, "tested": {}},
    # the PasarGuard panel and its nodes updated by themselves at night (services/pg_auto.py): `auto` = the owner's switch (OFF until he flips it), `hour` = the local hour it starts (panel clock, Tehran by
    # default), `budget_minutes` = no new node or the panel is started after this long, `bad` = {node | xray | panel: {version, why, day}} a release that did not hold and was put back (never tried again by
    # itself; the buttons still try it), `last` = what the last night did
    "pg_auto": {"auto": False, "hour": 3, "budget_minutes": 60, "bad": {}, "last": {}},
    # the probe(s): primary + standby list [{name, api_url, api_token}]
    "probe": {"api_url": "", "api_token": "", "standby": [], "witness": [], "server_id": 0},      # witness: second probes on other networks that only look (services/witness.py)
    # the shop bot: where it runs (reached over SSH with the panel's key) and its public webhook URL
    "shopbot": {"host": "", "ssh_user": "root", "ssh_port": 22, "dir": "/var/www/nikabot", "env": "/opt/nikabot/db.env", "public_url": ""},
    # the Bale relay (services/bale.py): a customer channel for the days the international internet is cut. server_id / installed_at: where it runs (an Iran server) and since when; hosts: the hosts a customer's subscription link may be on;
    # texts: the owner's own wording of the relay's messages (only those that differ from the default)
    "bale": {"server_id": 0, "installed_at": 0, "version": "", "token": "", "admins": [], "hosts": [], "auto_notice": True, "support": True, "cut_after": 180, "restore_after": 120, "texts": {}},
    # the AI assistant (Anthropic): advises inside Fix; `actions` lets its suggested steps be added to the plan
    "ai": {"enabled": False, "api_key": "", "model": "claude-sonnet-5-5", "actions": True, "status": {},   # api_key / model / status: the Anthropic record (status = the result of the last key test)
           "provider": "anthropic", "providers": {}},                                                                       # provider: the AI every call uses; providers: {id: {api_key, model, base_url, status}} of the other AIs (services/ai.py)
    # the Costs page (services/costs.py): the prices the owner typed (items), the rates of the dollar, the euro and the lira in toman (and when the site gave them), the calendar of a month, the finished months kept as they were (frozen), the last item number (seq), the income: the inventory server of the shop bot (bot_server_id), the rates by themselves (rates_auto: the job reads chand.online; rates_info: each price's change and time; rates_checked / rates_error: the last read; rates_stale: the site says its prices are old)
    "costs": {"items": [], "rates": {"USD": 0, "EUR": 0, "TRY": 0}, "rates_at": "", "calendar": "jalali", "frozen": {}, "seq": 0, "income": {"bot_server_id": 0}, "rates_auto": True, "rates_info": {}, "rates_checked": 0, "rates_error": "", "rates_stale": False},
    # ArvanCloud DNS: the failover of an Iran server points the records that used its address at the replacement (mode: off | approve | auto)
    "arvan": {"api_key": "", "mode": "off", "confirm_minutes": 5, "domains": [], "status": {}},
    # CPU balance: the Tunnel Doctor turns RPS on for a busy multi-core server whose network work sits on one core (auto), what was found per server
    # DNS accounts added on the DNS page (ArvanCloud accounts, Cloudflare); the main ArvanCloud key stays in "arvan" (the failover uses it). Keys never come back through the API.
    "dns": {"accounts": []},
    # the usage of the CONFIGS (hosts) of a PasarGuard panel (services/cfgstats.py): read the CDN reports of the DNS accounts (read only), and what the last read of each said
    "cfgstats": {"cdn": True, "cdn_state": {}},
    "balance": {"auto": True, "servers": {}},
    "underuse": {"auto": True},       # the Doctor fixes what the kernel settings can fix on a server that carries little (services/underuse.py)
    "failover": {"seen": {}, "pending": [], "history": [], "dns_log": [], "tried": {}, "bad": {}, "avoid": {}, "finish": [], "temp": []},   # dns_log: every record the failover re-pointed, so each one can be put back; tried: dead servers looked at without a target
    # rebuilds that were started but not finished: a restart of the panel in the middle must not leave a removed tunnel unbuilt
    "pending_builds": {"items": []},
    # tunnels removed on request: a copy of each so that it can be restored (30 days)
    "trash": {"items": []},
    # installs on a server (torrent block, Marzban node) that the panel is following: picked up again when the panel starts
    "pending_installs": {"items": []},
    # the secret entry path: when set, the panel answers 404 to everything until the browser has opened /<entry_path>
    "security": {"entry_path": ""},
    # Add server → Marzban node: the certificate of the Marzban panel that is filled in by default (a public certificate, kept in the panel database only)
    "nodes": {"marzban_cert": ""},
    # the Lab page (services/profiles.py): the categories (tags) the owner made by hand, kept even while no profile carries them
    "lab": {"tags": None, "skip_nodes": []},      # tags: None = none from the start; a list = his own set (made, renamed, deleted by hand). skip_nodes: "panel:node" of the nodes he took off the page on purpose (the check does not put them back)
    # the first-run checklist of the Dashboard (services/setup.py): hidden by the owner or not
    "setup": {"dismissed": False},
    # the license token (see services/license.py); empty = the free tier, unless NIKATEL_LICENSE=owner
    "license": {"token": ""},
    # the Add tab of a PasarGuard panel (services/pg_kinds.py): the protocols the owner added to the table, and the drawers he made for them
    "pg_kinds": {"custom": [], "families": []},
    # the warm standby of a tunnel (services/standby.py): the tunnels the owner marked (by name: a rebuild or a repair gives a tunnel a new row but keeps its name), what went wrong with the build of a standby, and
    # how long a tunnel is down before the users' ports are handed to its standby
    "standby": {"marked": {}, "failed": {}, "after_seconds": 5, "touched": [], "optout": {}},         # touched: the Iran servers a handover was ever put on (read now and then for rules nobody asked for)
    # the lanes (services/lanes.py): the warm standby put to work beside its tunnel when the tunnel is nearly full. on: the owner's switch (OFF by default); tunnels: the wish of each tunnel by NAME (want, manual,
    # the share, both capacities, when the last one ended); touched: the Iran servers a lane was ever put on (their rules are read now and then)
    "lanes": {"on": False, "tunnels": {}, "touched": []},
    # the TRIDENT (services/trident.py): a tunnel shared between itself and other tunnels of other kinds between the same two servers (its strands), the users' new connections spread by live quality. tunnels: the owner's mark by
    # tunnel NAME ({"on", "since", "manual"}); applied: what stands on the Iran server by tunnel name (weights, ramp stages, the plan, when); failed: strand builds that failed; touched: the Iran servers a trident was ever put on
    "trident": {"tunnels": {}, "applied": {}, "failed": {}, "touched": [], "weather": {}, "pattern": {}, "probed": {}, "reach": {}, "lean": True},      # lean: the lean Trident (1.69.226, services/trident.py `lean_on`: the best strand carries 94 %, the others 3 %, a heavier kind gets less, a strand's capacity once a day); weather / pattern / probed / reach: services/weather.py - what each family of carriers does on each route now, the hourly pattern, when a pair was last probed, the reach probe's answers
    # what the Doctor knows about every pair of servers (services/knowledge.py): the night survey (on, the local hours it may run in) and the tests kept per pair and tunnel kind
    "knowledge": {"on": True, "from_hour": 2, "to_hour": 6, "pairs": {}, "incidents": [], "no_tools": {}},      # the night survey (temporary tunnels, tested one pair at a time, only at night, only on quiet servers) and what the Doctor remembers of every cut
    # the way back to the better tunnel type (services/comeback.py): a cut tunnel swapped to an emergency type is tested again for its old type, with growing waits, and swapped back when it is clearly better
    "alert_orphans": {"since": {}},          # the alert state of a thing that is gone ("kind|ref") -> when the sweep first saw it missing (alerts.prune_orphans)
    "hardening": {"skip": [], "owner_keys": []},          # (1.69.341) services/hardening.py: the servers the Doctor leaves alone for Abuse rules and key-only SSH, and the owner's public keys put on a server before its password login is turned off
    "dnsenc": {"skip": [], "enabled": True},          # (1.69.346) services/dnsenc.py: the server ids or names the Doctor must NOT encrypt DNS on, and the whole job on / off
    "noipv6": {"skip": []},          # (1.69.340) services/noipv6.py: the server ids or names the Doctor must NOT turn IPv6 off on
    "protoprobe": {"pairs": {}},          # the IP protocol probe (services/protoprobe.py): "<iran id>:<foreign id>" -> {"51": {"ok", "at", "iran_got", "foreign_got", "error"}, "89": ...}: did ten raw packets of the protocol cross the route both ways - knowledge for the owner, the Doctor does not read it
    "warpwatch": {"on": True, "done": {}, "told": {}, "flags": {}, "moved": {}, "away": {}},          # the WARP watch (services/warpwatch.py): an AI config down for 4 minutes with its tunnel and node up gets its node reconnected; done: node key -> times of its reconnects, told: config -> when the "needs a look" event was last sent, flags: config -> what the Doctor page shows about it (state, node, tries, next try)
    "ways": {"seen": {}},              # (1.69.338, services/ways.py) the daily ranking of every road to a foreign server that is filtered in Iran: foreign server id -> {at, head: what the owner was last told}
    "speedcap": {"on": False, "high": 85, "low": 60, "levels": [12, 8, 5, 3, 2], "servers": {}},          # (1.69.352, services/speedcap.py) the speed cap of a crowded Iran server: on = the owner's switch, OFF until he says otherwise (his word, 2026-12-08: "the limits only and only when I say"); high / low = the CPU (percent) at which a server counts as full / as calm; levels = megabits per second for ONE connection of a user, step by step; servers: Iran server id -> what stands on it (level = the step wished, applied = the step on the server, rate, ports, since, the counters of the samples, fail)
    "gamedns": {"on": True, "nodes": [], "names": [], "direct": [], "upstream": [], "always": [], "customers": [], "next_id": 1, "seen": {}, "bot": False, "bot_server": 0, "bot_db": "nikabot", "page_host": "", "page_art": "", "page_art_n": 0, "limits": {}, "front": {}},          # (1.69.373, services/gamedns.py; front (1.69.412) = the server abroad the chosen customers reach directly, {} = none; bot (1.69.376) = the customers the shop bot sold are read from its table gdns_subs every half minute, off until the owner switches it on) the gaming DNS that is sold: nodes = the Iran servers that answer the customers, each with the foreign server it leaves through (none = nothing runs); names / direct: the names of the games that are carried abroad and the names under them that are left alone; customers: name, key, how many addresses, until when, his addresses, his use; seen: up to which moment the registrations of each node were taken in; on = false lets no customer in
    "statuspage": {"on": False, "server_id": 0, "dir": "", "url": "", "hide": ["Nikatel-bot*"], "page_rev": ""},          # (1.69.369, services/statuspage.py) the public status page of the configs: on = the owner's switch, OFF until he says so; server_id + dir: the web server and the folder under /var/www the page is written to; url: its public address; hide: names or patterns of configs left off it; page_rev: the revision of the page that was written there
    "bigpacket": {"on": True, "servers": {}},          # (1.69.360, services/bigpacket.py) do large packets from abroad reach each Iran server? on = the owner's switch; servers: id -> what the last look said
    "aiwatch": {"on": True, "next": 0, "at": 0, "error": "", "told": {}, "configs": {}, "clean": {}},          # (1.69.428, services/aiwatch.py) the watch of the AI sites: on = the owner's switch; beside it what was seen: per AI config the address it leaves with and what every site said, what was told, what the clean exit said
    "googleexit": {"on": True, "server_id": 0, "way": "", "ask": {}, "refused": 0, "next": 0, "at": 0, "error": "", "told": {}, "switched_at": 0, "allow": "", "configs": {}},          # (1.69.358, services/googleexit.py) the exit of the Google AI sites: on = the owner's switch, server_id = the server that carries it (0 = none: the job does nothing); beside them what was seen: way, ask, refused, next, at, switched_at, allow, configs
    "nodehome": {"relay": {}},          # (1.69.453, services/nodehome.py) the name of a node that runs on an Iran server -> the addresses of the other Iran servers that carry it, the last one that served first
    "farstandby": {"on": True, "after": 5, "fast": False, "hold": 600, "failed": {}, "use": {}, "hosted": {}},          # (1.69.375, services/farstandby.py) the far standby of every tunnel, on another Iran server: on = the owner's switch; after = seconds a tunnel is down before its users are carried on to it; hold = seconds the tunnel must be up before they go back; failed: tunnel name -> {n, at, why, kinds, servers} of the builds that failed; use: tunnel name -> {at, server_id, server, far, to, to_id, ports} while it carries the users; hosted: Iran server id -> until when it is not called crowded (it carried such guests)
    "twin": {"on": True, "other": True, "after": 120, "hold": 600, "use": {}},          # (1.69.392, services/twin.py) a foreign server that is off: on = the owner's switch; after: seconds a tunnel is down with its foreign server off before its users are carried on to a tunnel of the other server of the location; hold: seconds the tunnel must be up before they go back; use: tunnel -> the carry that stands
    "standin": {"on": True, "after": 180, "hold": 600, "avoid": [], "use": {}, "starts": {}},          # (1.69.418, services/standin.py) a foreign server whose own address cannot be used (off, or filtered in Iran): on = the owner's switch; avoid: the names of the servers that never stand in for another; after: seconds without an answer before the names of its direct configs are pointed at another server; hold: seconds it must be fine before they go home; use: server name -> {server_id, server, home_ip, why, to_id, to, to_ip, at, records}; starts: server name -> the times a stand-in began in the last 24 hours
    "directlook": {"on": True, "every": 21600, "sni": "cdn.jsdelivr.net", "path": "/npm/three@0.160.0/build/three.module.js", "size": 1272972, "seen": {}},          # (1.69.419, services/directlook.py) is the address of a foreign server good from every Iranian network: on = the owner's switch; every: seconds between two looks at a server that serves direct configs (another node: once a day); sni / path / size: the cover site of the REALITY inbounds, one of its files and its length in bytes; seen: server id -> {host, at, port, fails: Iran server -> {n, what, at}, level, asked, next, control, direct}
    "watch": {"on": False, "auto": True, "servers": [], "hash": {}, "seen": {}},          # (1.69.398, services/watch.py) the watchdog on an Iran server: on = the owner's switch (OFF until he chooses a server); servers: the Iran servers it runs on; hash: what is installed on each (the script and the list); seen: the last event of each that the panel read
    "detour": {"on": True, "routes": {}},          # (1.69.353, services/detour.py) the detour of an Iran server that is cut from abroad: on = the owner's switch; routes: Iran server id -> {server, at, ports: users' port -> {host, port, to_id, to, tunnel, at} (where the port is carried on to), told, parked_at, on_since, checked, fail, retry, hand}
    "replace": {"run": {}, "more": [], "history": [], "late": [], "helpers": [], "leaving": []},          # (1.69.355, services/replace.py) run: the replacement of a server in hand (where it stands, so a restart of the panel does not lose it); history: the last ten; late: nodes that get their name back at night; helpers (1.69.365): the temporary tunnels of finished tunnels that still wait for their open connections to end
    "onward": {"routes": {}},          # the onward routes of the chained tunnels (services/onward.py, 1.69.337): "<middle server id>:<far server id>" -> {via, to, host: the far address the units point at, ports: [[onward port on the middle server, port of the far server]], at, look: {at, n: silent looks in a row, dead: [far ports that do not answer], conns}}
    "reachscout": {"on": True, "seen": {}},          # the reach scout (services/reachscout.py, 1.69.331): seen: foreign server id -> {at: the last look, reach: the names of the other Iran servers that reach it, queue: the Iran server ids whose pair still waits for its survey, done: Iran server id -> when the scout started the survey of that pair}
    "comeback": {"wants": {}, "returns": {}},          # wants: tunnel name -> {kind it should go back to, kind it runs as, cause, when it left, looks so far, next look}; returns: tunnel name -> when it was swapped back (the last 24 hours)
    # the Reviewer (services/reviewer.py), the teacher of the Doctor: ai = the AI may write the reviews (when a key is saved); reviews = what it found about the repairs that went badly (newest last); lessons = what it proposes to
    # teach the Doctor (proposed -> approved / dismissed by the owner); seq = the last lesson number
    "reviewer": {"ai": True, "reviews": [], "lessons": [], "seq": 0},
    # the phone assistant (services/commander.py): OFF until the owner switches it on from the page itself (/m); `careful` = every change needs his tap, not only the risky ones
    "commander": {"enabled": False, "careful": False},
    # the L2TP product (services/l2tp.py): the Iran server that is the entry (the customers connect to it; it holds the accounts), the foreign server that is the exit, the tunnel between them (only to show its state), the connection name the customer sees, the address
    # shown to the customer (empty = the entry's own address) and the start of the names the shop bot gives its accounts (the page marks them "bot")
    # direct_id (1.69.257): the optional second entry with a direct address (a foreign server that is an entry and the way out at once; its accounts are mirrored from the entry)
    # sweep_days (1.69.408): an account that ended more than this many days ago is deleted by itself (services/l2tpsweep.py); 0 = never
    "l2tp": {"entry_id": 0, "exit_id": 0, "tunnel_id": 0, "direct_id": 0, "title": "Nikatel Shop", "address": "", "bot_prefix": "l2_", "sweep_days": 14},
    # the L2TP watch (services/l2tpwatch.py, 1.69.257): the entry, the exit, the tunnel between them, the direct server and the accounts mirror looked at every two minutes and put right; done: repair key -> times of its runs (24 h),
    # told: finding key -> when its "needs a hand" event was last sent, flags: part -> what the Doctor page shows (state, text, since, tries, next), seen: the last look (at, ok, the state of every part)
    # down: the open outage the owner is told about (since = the first bad look, last = the latest bad look, told = when the last message went, n = how many went, why = the sentence)
    "l2tpwatch": {"on": True, "done": {}, "told": {}, "flags": {}, "seen": {}, "down": {}},
}

SECRET_FIELDS = {"telegram": ("token",), "bale": ("token",), "probe": ("api_token",), "ai": ("api_key",), "arvan": ("api_key",), "license": ("token",)}


_ALERT_OLD = ("tunnel_fails", "server_fails", "config_fails", "min_down_minutes", "up_stable_seconds")


def _alerts_today(v: dict) -> dict:
    """The alert rules saved before 1.67.0 counted failed checks in a row and minutes; the checkers confirm a fault themselves now, so only two times are left. The old numbers
    go; what the owner had CHANGED (the minutes down, the seconds good) is kept as seconds, and the defaults of the version he never touched do not hold the alerts back."""
    if not any(k in v for k in _ALERT_OLD):
        return v

    out = {k: x for k, x in v.items() if k not in _ALERT_OLD}
    minutes, stable = int(v.get("min_down_minutes", 4)), int(v.get("up_stable_seconds", 600))

    if (minutes, stable) != (4, 600):
        out.setdefault("down_seconds", minutes * 60)
        out.setdefault("up_seconds", stable)

    return out


def _stored(key: str, value: dict) -> dict:
    return _alerts_today(value) if key == "alerts" else value


def get(key: str) -> dict:
    with session() as db:
        row = db.get(Setting, key)
        merged = copy.deepcopy(DEFAULTS.get(key, {}))

        if row is not None and isinstance(row.value, dict):
            merged.update(_stored(key, row.value))

        return merged


PEEK_TTL = 1.0          # seconds a document read with peek() is served without a look at the database
_PEEKED: dict[tuple[int, str], tuple[float, dict, int, int | None]] = {}          # (which database, key) -> (looked at, the document, the version of the key then, the revision of its row then)
_VERSION: dict[str, int] = {}          # raised by put() AFTER its commit: a document read before that is never served again
_NO_REV: set[int] = set()          # the databases that have no `settings_rev` table (made without init_db): there a peeked document lives PEEK_TTL seconds, as before 1.69.367


def _rev(key: str) -> int | None:
    """The number the database keeps for this key (db.py `settings_rev`: a trigger raises it at EVERY write of the row, whoever writes); 0 for a row never written since, None when the database does not count."""
    gen = generation()

    if gen in _NO_REV:
        return None

    try:
        with engine().connect() as conn:
            row = conn.exec_driver_sql("SELECT rev FROM settings_rev WHERE key = ?", (key,)).first()
    except SQLAlchemyError as e:
        if "no such table" in str(e):          # (only that is for good; a busy pool or a locked database is over at the next look)
            _NO_REV.add(gen)

        return None

    return int(row[0]) if row is not None else 0


def peek(key: str) -> dict:
    """`get()` for code that only READS the document. One turn of a job reads a settings document hundreds of times (every tunnel asks for its own slice) and the big ones are 1 - 2 MB, 10 - 20 ms to parse:
    a third of the panel's CPU was spent there (py-spy on the live panel, 2026-11-04 and again 2026-12-22). The same merged document, parsed once and kept: for PEEK_TTL seconds with no look at the database,
    after that for as long as the revision of its row is the same (one tiny query; 1.69.367 - before that it was parsed again every second). `put()` drops it at once.
    The result is SHARED between callers: change nothing in it - copy the small part you hand on (`copy.deepcopy(doc.get("applied", {}).get(name))`)."""
    ck = (generation(), key)
    ver = _VERSION.get(key, 0)
    hit = _PEEKED.get(ck)
    now = time.monotonic()

    if hit is not None and hit[2] == ver:
        if now - hit[0] < PEEK_TTL:
            return hit[1]

        if hit[3] is not None and _rev(key) == hit[3]:          # (nothing wrote the row since it was parsed)
            _PEEKED[ck] = (now, hit[1], ver, hit[3])
            return hit[1]

    rev = _rev(key)          # BEFORE the read: a write that lands between the two makes the kept number too old, never too new
    doc = get(key)

    if _VERSION.get(key, 0) == ver:          # (a put that ran while this was read has raised the version: this document may be older than the stored one)
        _PEEKED[ck] = (now, doc, ver, rev)

    return doc


_PUT_LOCK = threading.Lock()         # put() reads the document, changes some fields and writes ALL of it back: two puts at the same moment (a job and a page) must not lose each other's fields


def put(key: str, changes: dict) -> dict:
    """Merge `changes` into the stored document. An empty string for a secret field keeps the old value."""
    if key not in DEFAULTS:
        raise ValueError(f"unknown settings key {key!r}")

    with _PUT_LOCK:
        with session() as db:
            row = db.get(Setting, key)
            current = copy.deepcopy(DEFAULTS[key])

            if row is not None and isinstance(row.value, dict):
                current.update(_stored(key, row.value))

            for k, v in changes.items():
                if k not in DEFAULTS[key]:
                    raise ValueError(f"unknown field {k!r} for {key}")

                if k in SECRET_FIELDS.get(key, ()) and v == "":
                    continue

                current[k] = v

            if row is None:
                row = Setting(key=key, value=current)
                db.add(row)
            else:
                row.value = current

            result = copy.deepcopy(current)

        _VERSION[key] = _VERSION.get(key, 0) + 1          # (after the commit: peek() reads the new document from now on)
        return result


def public(key: str) -> dict:
    """The document with secrets replaced by a flag."""
    d = get(key)

    for f in SECRET_FIELDS.get(key, ()):
        d[f"has_{f}"] = bool(d.get(f))
        if key in ("ai", "arvan"):
            d[f"{f}_tail"] = str(d.get(f) or "")[-4:] if len(str(d.get(f) or "")) >= 12 else ""   # the last four characters tell which key it is

        d[f] = ""

    if key == "ai":                             # the keys of the other AIs sit one level down: they leave as a flag and four characters too
        d["providers"] = {pid: {**v, "api_key": "", "has_api_key": bool(v.get("api_key")), "api_key_tail": str(v.get("api_key") or "")[-4:] if len(str(v.get("api_key") or "")) >= 12 else ""}
                          for pid, v in (d.get("providers") or {}).items() if isinstance(v, dict)}

    return d
