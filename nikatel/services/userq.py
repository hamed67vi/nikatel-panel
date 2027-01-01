"""What the USERS really get through a tunnel - the question the Tunnel Doctor exists for (the owner, 2026-10-16: "I want the Doctor to truly tell whether the user receives quality internet or not").

A tunnel can be up, clean and fast and still give its users nothing (the foreign server's own internet, its Xray, the CDN in front of the Iran server). The only look at the whole path is the probe: a server inside
Iran that keeps one xray per config and tests it all the time (status, ping, now and then a speed test). This module reads what the panel already keeps of those tests and says, per tunnel:

  which configs ride it   the operator's label, the address of the Iran server, or - for a CDN name - the A record of that name in the DNS accounts (the Iran server it points at and the port it sends to);
  how each of them does   against ITSELF: the share of its tests answered in the last 2 hours, its ping against its own week (a config through a CDN pings 400 - 1000 ms and that is normal for it), its speed
                          against its own speed tests; a config that is down is told as down;
  the grade of the tunnel good (nothing) · fair (a few configs have a problem) · poor (half of them or more) · bad (every one) · unknown (no config, or too little data) - changed only when two looks in a row agree.

When the grade falls to poor or bad the Doctor looks by itself: if the tunnel is fine (bandwidth, loss, delay, servers) the problem is BEYOND it, and that is said; if the tunnel is not fine, the tunnel's own explanation is
(see services/bandwidth.py). Kept in the record of the tunnel, `ux`; the pure helpers (`map_configs`, `config_stats`, `config_issue`, `tunnel_ux`, `settle_grade`, `explain_users`) carry the decisions and are tested.

(1.69.288, the owner, 2026-11-18, the Austria config: 51-75 % of its tests answered for a whole day while its tunnel had no failed check - the Doctor said "the problem is beyond the tunnel" three times and did nothing) A tunnel whose
users have suffered for hours while the tunnel itself is healthy and a faster type is known on its pair gets that type built BESIDE it, without a cut (`retype_for_users`, the same swap as every automatic change of type)."""
from __future__ import annotations

import statistics
import threading
import time

from sqlalchemy import select

from .. import jobs
from ..db import session
from ..log import get_logger
from ..models import (
    Config,
    ConfigSample,
    Server,
    Tunnel,
    is_protected,
    is_standby,
    is_temp,
)
from . import dnscache
from .events import emit

log = get_logger("userq")
RECENT = 2 * 3600            # the look at "now": the tests of the last two hours
REF_WINDOW = 7 * 86400       # what a config usually does: its last week (without the last two hours)
REF_REFRESH = 3600           # the usual ping of a config is worked out again this often (it reads thousands of samples)
MIN_RECENT = 10              # fewer tests than this in the window: nothing is judged (a config just added)
MIN_REF = 100                # fewer samples than this in the week: its usual ping is not known
UNSTABLE_UNDER = 0.85        # answered less than this share of its tests: unstable
DOWN_AFTER = 600             # a config that has been down this long is down (the probe's own settle already asks two reads)
PING_RATIO = 2.0             # the ping is at least this many times its usual ...
PING_EXTRA_MS = 200          # ... and at least this much more: slow
SPEED_RATIO = 0.5            # the last speed test is under this share of the usual speed of the config: slow
SPEED_FRESH = 12 * 3600      # a speed test older than this says nothing about now
MIN_SPEEDS = 4               # speed tests needed before the usual speed is known
SPEED_ASK_GAP = 3600         # (1.69.356) a config whose last speed test was slow is tested ONCE more by the probe (35 MB) before anybody believes it; a second test that could not be made is asked again after this long
_ASKED: dict[int, int] = {}  # config id -> when its second speed test was last asked for
DNS_FRESH = 600              # the copy of the DNS records is renewed (in the background) when older than this
CONFIRM = 2                  # the grade of a tunnel changes after this many looks in a row that agree (the job runs every five minutes)
STALL_FACTOR = 3.0           # (1.69.215) an answer that took this many times the middle of the config's own answers ...
STALL_EXTRA_MS = 500         # ... and at least this much more is a stall: a jump the user feels
STALL_SHARE = 0.10           # a config with this share of stalls among its answers is "jumpy"
MIN_STALL_ANSWERS = 20       # the answers needed before stalls are counted
PROBE_NOISE = 0.5            # when this share of the configs are jumpy at once the probe's own line is noisy: nobody is called jumpy then
BUCKET = 120                 # the tests of the probe are grouped in buckets of this many seconds ...
MASS_MIN = 6                 # ... and a bucket in which this many configs were tested and half of them failed was the probe's fault (its test user out of quota for 18 days, its server overloaded, its line), not theirs: its tests are left out
MASS_SHARE = 0.5
UX_SWAP_AFTER = 3 * 3600     # (1.69.288) the grade of a tunnel has been poor or bad this long before the Doctor tries another type for it
UX_SWAP_GAP = 3600           # (1.69.347: an hour, it was six - the growing wait of `doctor.may_retype` and `swap.retry_gap` is the brake now) ... and it is tried for the same tunnel at most this often (the swap's own rails - once in 24 hours, three hours after a swap that did not finish - come on top)
UX_FLEET_SHARE = 1 / 3       # when more than this share of the graded tunnels suffer at once it is the probe or the foreign side, not the type of one tunnel
UX_MIN_GRADED = 3            # fewer graded tunnels than this: no share is judged
_UX_TRIED: dict[str, int] = {}      # tunnel name -> when the Doctor last started a change of type for its users
UX_TUNNEL_AFTER = 20 * 60    # (1.69.310, the owner, 2026-11-28: «وقتی دکتر تشخیص داد کیفیت بده و نوع بهتری هست جایگزین کنه») the users suffer and the Doctor's own look puts the cause IN the tunnel (loss, delay, slow): another type is tried after this long (the grade needs two looks, ten minutes, to be believed)
UX_BEYOND_AFTER = 60 * 60    # ... and when the tunnel looks healthy but the users still suffer: another type is tried after this long (it was three hours: three tunnels gave their users 5-9 Mb/s for ten hours)
UX_TUNNEL_GAP = 20 * 60      # (1.69.347: twenty minutes, it was two hours) a tunnel whose users suffer for a cause in the tunnel is tried again after this long (the swap's own rails stay: once in 24 hours, three hours after a swap that did not finish)
CUT_AFTER = 180              # (1.69.449) EVERY config of a tunnel has been down this long while the tunnel itself is up: nobody gets through it, and the ready standby is tried at once
CUT_FRESH = 300              # ... by tests not older than this
CUT_UP = 60                  # ... and the tunnel has been up this long (a tunnel that is down or just came back is the repair's and the standbys' work)
CUT_GAP = 3600               # the cut lane starts a change for the same tunnel at most this often (the swap's own growing wait stays)
CUT_FLEET_SHARE = 1 / 3      # more than this share of all configs down at once: the probe or a wide trouble, not one tunnel
_CUT_TRIED: dict[str, int] = {}
MOVE_AFTER_REFUSALS = 2      # (1.69.450) this many types (or tries) refused on one Iran server: another Iran server is the next step
MOVE_KEEP = 0.5              # ... and it must give at least this share of what the tunnel gives in its speed test now
TUNNEL_SIDE = ("tunnel_loss", "tunnel_slow", "tunnel_delay")          # the codes of `explain_users` that put the cause in the tunnel itself
_LOCK = threading.Lock()
_RUNNING = [False]


# ------------------------------------------------------------------ pure helpers (tested)
def map_configs(configs: list[dict], tunnels: list[dict], servers: list[dict], records: list[dict]) -> dict[str, dict]:
    """Which tunnel each config rides: {config name: {"tunnel": id, "how": "label" | "address" | "dns"}}; a config that cannot be placed for sure is left out (nothing is guessed).
    configs: [{"name", "tunnel" (the label), "address", "port", "sni", "host" (the name of the config behind a CDN: tried before the address)}]; tunnels: [{"id", "name", "iran_id", "ports": set}]; servers (Iran): [{"id", "name", "host"}]; records: the A records of the DNS accounts [{"fqdn", "ips", "port"}]."""
    by_name = {t["name"]: t for t in tunnels}
    by_host = {s["host"]: s["id"] for s in servers}
    by_sname = {str(s["name"]).lower(): s["id"] for s in servers}
    by_fqdn: dict[str, list[dict]] = {}

    for r in records:
        if str(r.get("type") or "A").upper() == "A" and r.get("fqdn"):
            by_fqdn.setdefault(str(r["fqdn"]).lower().strip("."), []).append(r)

    out: dict[str, dict] = {}

    for c in configs:
        label = str(c.get("tunnel") or "").strip()

        if label and label in by_name:
            out[c["name"]] = {"tunnel": by_name[label]["id"], "how": "label"}
            continue

        port = int(c.get("port") or 0)
        names = [x for x in dict.fromkeys(str(c.get(k) or "").lower().strip(".") for k in ("host", "sni", "address")) if x]          # (the name the config really asks for first: behind a CDN the address is the CDN's, the Host / SNI is the name of OUR record - the owner, 2026-10-23: "link the configs of this Marzban subscription")
        sids, origin, how = set(), set(), "address"

        for addr in names:
            sids, origin, how = set(), set(), "address"

            if addr in by_host:
                sids.add(by_host[addr])
            elif addr in by_sname:
                sids.add(by_sname[addr])
            else:
                for r in by_fqdn.get(addr, []):
                    for ip in r.get("ips") or []:
                        if ip in by_host:
                            sids.add(by_host[ip])
                            how = "dns"

                    if r.get("port"):
                        origin.add(int(r["port"]))                  # a CDN record sends to its own origin port: THAT is the port the tunnel forwards (the port of the config is the CDN's)

            if sids:
                break

        if not sids:
            continue

        ports = origin or ({port} if port else set())
        hits = [t for t in tunnels if t["iran_id"] in sids and t["ports"] & ports]

        if len(hits) == 1:
            out[c["name"]] = {"tunnel": hits[0]["id"], "how": how}
    return out


def mass_failures(rows: list[tuple]) -> set[int]:
    """Pure: the buckets (ts // BUCKET) in which the probe itself failed. rows: [(ts, config id, up)] of every config over the window. A bucket in which at least MASS_MIN configs were tested and MASS_SHARE of them
    failed says nothing about any one config: the tests of such a bucket are not counted for or against it (2026-11-04: the probe's test user had been out of quota since 10-17 and every full test failed)."""
    per: dict[int, dict[int, bool]] = {}

    for ts, cid, up in rows:
        b = per.setdefault(int(ts) // BUCKET, {})
        b[cid] = b.get(cid, False) or bool(up)

    return {k for k, b in per.items() if len(b) >= MASS_MIN and sum(1 for ok in b.values() if not ok) / len(b) >= MASS_SHARE}


def stall_share(answers: list[float]) -> tuple[float | None, int]:
    """Pure: (the share of the answers that were stalls, how many) of one config - None when there are fewer than MIN_STALL_ANSWERS answers. A stall is an answer that took STALL_FACTOR times the middle of the answers
    and STALL_EXTRA_MS more: the user's page that waits seconds for one connection."""
    if len(answers) < MIN_STALL_ANSWERS:
        return None, 0

    mid = statistics.median(answers)
    stalls = sum(1 for a in answers if a >= max(STALL_FACTOR * mid, mid + STALL_EXTRA_MS))
    return stalls / len(answers), stalls


def probe_noisy(shares: list[float | None]) -> bool:
    """Pure: is the probe's own line noisy - at least three configs have enough answers to judge and PROBE_NOISE of them are jumpy at once? Then nobody is called jumpy: it is the probe, not the configs."""
    known = [s for s in shares if s is not None]
    return len(known) >= 3 and sum(1 for s in known if s >= STALL_SHARE) / len(known) >= PROBE_NOISE


def config_stats(samples: list[tuple], now: int, ref: float | None = None, skip: frozenset | set = frozenset()) -> dict:
    """Pure: what the tests of one config say. samples: [(ts, up, ping_ms)] of the last two hours (any order); `ref`: its usual ping (None when not known).
    -> {"n", "up_share" (None under MIN_RECENT tests), "ping" (the middle of the last six answered pings), "ref", "ratio", "stall_share" (None under MIN_STALL_ANSWERS answers), "stalls", "answers"}.
    `skip`: the buckets of the probe's own bad minutes (`mass_failures`): their tests are left out."""
    recent = sorted((s for s in samples if now - int(s[0]) <= RECENT and int(s[0]) // BUCKET not in skip), key=lambda s: s[0])
    up_share = sum(1 for s in recent if s[1]) / len(recent) if len(recent) >= MIN_RECENT else None
    pings = [float(s[2]) for s in recent if s[1] and s[2] is not None][-6:]
    ping = statistics.median(pings) if len(pings) >= 3 else None
    share, stalls = stall_share([float(s[2]) for s in recent if s[1] and s[2] is not None])
    return {"n": len(recent), "up_share": up_share, "ping": ping, "ref": ref, "ratio": round(ping / ref, 2) if ping and ref else None, "stall_share": share, "stalls": stalls,
            "answers": sum(1 for s in recent if s[1] and s[2] is not None)}


def speed_low(speed: dict | None) -> bool:
    """Pure: the last speed test of a config is fresh and gave under SPEED_RATIO of its usual speed. `speed`: see `_speed_of`."""
    return bool(speed and speed.get("down") is not None and speed.get("ref") and speed["ref"] >= 5 and speed.get("age", 1e9) <= SPEED_FRESH and speed["down"] < SPEED_RATIO * speed["ref"])


def speed_confirmed(hist: list, ref: float, now: int, since: int = 0) -> bool:
    """Pure (1.69.356): did the test BEFORE the last one say the same - slow too, fresh, and made after `since` (when the tunnel it rides was built)? hist: [[ts, down, up]], the last test is its last entry. One test of 25 MB
    is noise: a config of 94 Mb/s gave under 25 in one of every three of its daily tests."""
    if len(hist) < 2:
        return False

    ts, down = int(hist[-2][0]), float(hist[-2][1])
    return ts >= since and now - ts <= SPEED_FRESH and down < SPEED_RATIO * ref


def config_issue(status: str, status_for: int, stats: dict, speed: dict | None = None) -> tuple[str, str]:
    """Pure: (issue, one sentence) of one config - good · down · unstable · slow_ping · jumpy · slow_speed · unknown. `speed`: {"down", "ref", "age", "confirmed"} (the last speed test, the usual one, seconds since, whether a second test said the same)."""
    if status == "down" and status_for >= DOWN_AFTER:
        return "down", f"does not connect (for {max(1, status_for // 60)} minutes)"

    if status not in ("up", "down"):
        return "unknown", ""

    share = stats.get("up_share")

    if share is not None and share < UNSTABLE_UNDER:
        return "unstable", f"answered only {share * 100:.0f} % of its tests in the last 2 hours"

    ping, ref = stats.get("ping"), stats.get("ref")

    if ping and ref and ping >= PING_RATIO * ref and ping - ref >= PING_EXTRA_MS:
        return "slow_ping", f"ping {ping:.0f} ms (usually {ref:.0f})"

    if stats.get("stall_share") is not None and stats["stall_share"] >= STALL_SHARE and not stats.get("noisy"):
        return "jumpy", f"its answers jump: {stats.get('stalls', 0)} of its last {stats.get('answers', 0)} took seconds longer than usual"

    if speed_low(speed) and speed.get("confirmed", True):
        return "slow_speed", f"speed {speed['down']:.0f} Mb/s (usually {speed['ref']:.0f})"

    if share is None and ping is None:
        return "unknown", ""

    return "good", ""


def tunnel_ux(items: list[tuple[str, str, str]]) -> dict:
    """Pure: the grade of a tunnel from its configs. items: [(config name, issue, sentence)]. good · fair (under half have a problem) · poor (half or more) · bad (every one of them is down or unstable) · unknown."""
    known = [i for i in items if i[1] != "unknown"]
    bad = [i for i in known if i[1] != "good"]

    if not known:
        grade = "unknown"
    elif len(bad) == len(known):
        grade = "bad" if all(i[1] in ("down", "unstable") for i in bad) else "poor"        # every config down or unstable: nobody gets through; every one only slow: poor
    elif len(bad) * 2 >= len(known):
        grade = "poor"
    elif bad:
        grade = "fair"
    else:
        grade = "good"

    return {"grade": grade, "n": len(items), "known": len(known), "bad": [{"config": b[0], "issue": b[1], "text": b[2]} for b in bad]}


def settle_grade(old: str, new: str, pend: dict | None) -> tuple[str, dict]:
    """Pure: the grade of a tunnel changes only when CONFIRM looks in a row say the same new grade (a tunnel with no grade yet takes its first at once)."""
    pend = dict(pend or {})

    if pend.get("grade") == new:
        pend["n"] = int(pend.get("n", 0)) + 1
    else:
        pend = {"grade": new, "n": 1}

    if new == old or old in ("", None):
        return new, pend

    return (new, pend) if pend["n"] >= CONFIRM else (old, pend)


def summary(ux: dict) -> str:
    """Pure: one sentence of a tunnel's users, for the Doctor's page and the events."""
    bad = ux.get("bad") or []
    head = f"{len(bad)} of the {ux.get('known', len(bad))} configs through it " + ("have a problem" if len(bad) != 1 else "has a problem")
    return head + ": " + "; ".join(f"{b['config']} {b['text']}" for b in bad[:3]) + (f"; and {len(bad) - 3} more" if len(bad) > 3 else "") + "."


def explain_users(f: dict) -> tuple[str, str]:
    """Pure: (a short code, ONE sentence) - where the problem of a tunnel whose users suffer most likely is. `f`: the grade, the number of configs, the tunnel's own health (state, bandwidth state,
    loss, delay against its usual) and the load of the servers. The tunnel first: when it is fine, the problem is beyond it."""
    n_bad, n = f.get("n_bad", 0), f.get("known", 0)
    what = f"{n_bad} of the {n} configs through it" if n != 1 else "the config through it"

    if f.get("state") not in (None, "up"):
        return "tunnel_down", f"The tunnel itself is {f['state']}: that is what its users feel."

    if f.get("no_service"):
        return "no_service", (f"The tunnel is connected, but nothing listens on port {', '.join(str(p) for p in f['no_service'])} of the foreign server: the inbound its users reach through it is missing there. "
                              "Add the inbound on that port, or point the tunnel at a port that has one (Ports…).")

    if f.get("bw_state") in ("drop", "slow"):          # (1.69.356: a tunnel that tests 8 Mb/s twice in a row is the cause too - it was called healthy, "it carries 8 Mb/s", because it had never been seen faster)
        return "tunnel_slow", (f"The bandwidth of the tunnel dropped ({f.get('bw_text', '')})" if f["bw_state"] == "drop" else f"The tunnel itself is very slow ({f.get('bw_text', '')})") + ": that is what its users feel - see the look at the bandwidth."

    for side in ("iran", "foreign"):
        s = f.get(side) or {}

        if (s.get("cpu") or 0) >= 85:
            return f"{side}_busy", f"The {side} server {s.get('name', '')} is busy (CPU {s['cpu']:.0f} %): everything on it is slow, the users of this tunnel too."

    if (f.get("loss") or 0) >= 5:
        return "tunnel_loss", f"The line of the tunnel loses {f['loss']:.0f} % of its packets: its users feel it."

    rtt, ref = f.get("rtt"), f.get("rtt_ref")

    if rtt is not None and ref and rtt >= 1.5 * ref:
        return "tunnel_delay", f"The delay of the tunnel rose from {ref:.0f} to {rtt:.0f} ms: its users feel it."

    dns = f.get("dns_ms")

    if dns is not None and dns >= 1500:          # (1.69.221: the Emirates server listed a dead resolver first - every new site waited 5 s while the tunnel was healthy and connected)
        return "foreign_dns", (f"The foreign server {(f.get('foreign') or {}).get('name', '')} answers every name lookup in {dns / 1000:.1f} s (a resolver in its list does not answer): everything through it waits that long for every new site, and the probe's test of {what} times out. "
                               "The Doctor puts its resolvers in order by itself (see the events of the server).")

    return "beyond", (f"The tunnel is healthy (it carries {f.get('bw_text') or 'its usual speed'}, its line loses nothing, its delay is as usual) but {what} {'has' if n == 1 else 'have'} a problem: "
                      "the problem is BEYOND the tunnel - the foreign server's own internet or its Xray, or the CDN in front of the Iran server.")


def _span(seconds: int) -> str:
    """Pure: '20 minutes', '1 hour', '3 hours'."""
    if seconds % 3600 == 0:
        h = seconds // 3600
        return f"{h} hour" + ("" if h == 1 else "s")

    return f"{max(1, seconds // 60)} minutes"


def swap_wanted(ux: dict, now: int, fleet: list[str], after: int | None = None) -> str:
    """Pure (1.69.288): '' when the users of this tunnel have suffered long enough for the Doctor to try another type, else the sentence that says why not. `ux`: the grade kept in the tunnel's record; `fleet`: the grades of every
    graded tunnel. A grade younger than `after` (UX_SWAP_AFTER unless the caller says; 1.69.310: `swap_after` of the cause) is a bad hour, not a pattern; when more than UX_FLEET_SHARE of the graded tunnels suffer at once the trouble is the probe's or the foreign side's, and no type of one tunnel cures it."""
    after = UX_SWAP_AFTER if after is None else int(after)

    if ux.get("grade") not in ("poor", "bad"):
        return "its users are not suffering"

    since = int(ux.get("since") or 0)

    if not since or now - since < after:
        return f"its users have suffered for under {_span(after)}"

    graded = [g for g in fleet if g]

    if len(graded) >= UX_MIN_GRADED and sum(1 for g in graded if g in ("poor", "bad")) > len(graded) * UX_FLEET_SHARE:
        return "the users of many tunnels suffer at once: not a matter of the type of one tunnel"

    return ""


def beyond_hold(code: str, ux: dict) -> bool:
    """Pure (1.69.356, the owner, 2026-12-16: «دکتر وقتی میبینه یه تانلی کیفیتش خوبه و جزئی فرق داره دیگه انتقال نده»): is a change for these users held to ONE in 24 hours? Yes when the tunnel itself is healthy ('beyond') and its
    users still get through (grade poor: something is slow). Another type was tried and the complaint stayed: then it is not the type, and the Doctor does not walk the tunnel from one type to the next and back (35 changes
    of healthy tunnels in eight days, one tunnel four times in an afternoon). Nobody gets through (grade bad), or a cause in the tunnel: not held, only the growing wait of `doctor.trouble_wait`."""
    return code == "beyond" and ux.get("grade") != "bad"


def swap_after(code: str) -> int | None:
    """Pure (1.69.310): how long the users must have suffered before the Doctor tries another type, by the cause its own look gave (`explain_users`): UX_TUNNEL_AFTER when the cause is in the tunnel, UX_BEYOND_AFTER when the tunnel
    looks healthy ('beyond'), None for a cause no type cures (a server that is busy, a name lookup, no service, a tunnel that is down: that is a repair, not a change of type)."""
    if code in TUNNEL_SIDE:
        return UX_TUNNEL_AFTER

    if code == "beyond":
        return UX_BEYOND_AFTER

    return None


def users_candidate(cur: str, standby: dict | None, standby_steady: int | None, proven: dict | None, urgent: bool, steady_ok: int, allowed=lambda k: True) -> tuple[dict | None, str]:
    """Pure (1.69.310): (the row of the type to try for suffering users, 'standby' | 'faster') or (None, ''). The READY standby of the tunnel - another type, up, not stale, carrying nobody, not known to be unsteady, allowed - is already
    built: the users' relief comes in about a minute, and the swap still makes it prove itself through itself before any user is sent to it. `proven`: the fastest type of the memory that is proven steady (`bandwidth._faster_row`).
    `urgent` (the cause is in the tunnel: it loses packets, it is slow or late): the standby goes first; when the tunnel looks healthy a known faster type goes first, as before."""
    sb = None

    if (standby and standby.get("state") == "up" and not standby.get("stale") and not standby.get("use") and standby.get("kind") and standby["kind"] != cur and allowed(standby["kind"])
            and (standby_steady is None or standby_steady >= steady_ok)):
        sb = {"kind": standby["kind"], "score": None, "down_mbps": None}

    first, second = ((sb, "standby"), (proven, "faster")) if urgent else ((proven, "faster"), (sb, "standby"))

    for row, how in (first, second):
        if row is not None:
            return row, how

    return None, ""


def users_cut_off(t: dict, riders: list[dict], down_all: int, cfg_all: int, now: int) -> str:
    """Pure (1.69.449, the owner, 2027-01-01: «اولویت اینه که مشتری همیشه وصل باشن» - a config was down for 105 minutes while its tunnel "looked healthy" and a ready standby stood beside it; the change
    of type cured it in seconds when it finally ran): '' when NOBODY gets through this tunnel although it is up, else the sentence that says why the cut lane leaves it. `t`: {state, state_since};
    `riders`: the configs that ride it [{name, status, status_since, checked_at}]; `down_all` / `cfg_all`: the configs that are down / all configs of the panel."""
    if t.get("state") != "up" or now - int(t.get("state_since") or now) < CUT_UP:
        return "the tunnel is not up (or only just): the repair and the standbys look after it"

    if not riders:
        return "no config rides it"

    cut = [c for c in riders if c.get("status") == "down" and now - int(c.get("status_since") or now) >= CUT_AFTER and now - int(c.get("checked_at") or 0) <= CUT_FRESH]

    if len(cut) < len(riders):
        return "a config of it answers, or has been down for under three minutes, or was not tested lately"

    if cfg_all >= UX_MIN_GRADED and down_all > cfg_all * CUT_FLEET_SHARE:
        return "many configs are down at once: the probe or a wide trouble, not this tunnel"

    return ""


def cut_lane(now: int | None = None) -> list[str]:
    """(1.69.449) The job `usercut`, every 30 seconds: a tunnel that is up while EVERY config riding it is down (`users_cut_off`) and that has a READY standby of another type gets that type at once - the same
    change without a cut as every automatic change of type (`doctor._run_retype`: the standby proves itself through itself, takes the users' new connections, the old tunnel is replaced last), judged by what it
    carries and not by a speed gain. It does not wait for the grade of the tunnel (two looks of five minutes), nor for the 20 or 60 minutes of `swap_after`. The rails: the modes fix and move, not read-only,
    nothing in a storm or a failover, never a protected tunnel, never while the users stand on a standby, a repair or a swap works on it, two swaps at once at the most, once an hour per tunnel.
    Returns the names of the tunnels a change was started for."""
    if jobs.stopping():
        return []

    from ..config import get_settings
    from . import actions, autopilot, doctor, license, swap
    from . import tunnels as tun

    now = int(now or time.time())

    if get_settings().read_only or actions.doctor_mode() not in ("fix", "move") or autopilot.quiet_now():
        return []

    with session() as db:
        cfgs, placed = _placement(db)
        rows = [{"name": c.name, "status": c.status, "status_since": int(c.status_since or 0), "checked_at": int(c.checked_at or 0), "tunnel": (placed.get(c.name) or {}).get("tunnel")} for c in cfgs]
        ts = [{"id": t.id, "name": t.name, "state": t.state, "state_since": int(t.state_since or 0), "protected": is_protected(t)}
              for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))) if not is_temp(t.name) and not is_standby(t)]

    down_all = sum(1 for r in rows if r["status"] == "down")
    started: list[str] = []
    busy: set | None = None

    for t in ts:
        name = t["name"]
        riders = [r for r in rows if r["tunnel"] == t["id"]]

        if t["protected"] or now - _CUT_TRIED.get(name, 0) < CUT_GAP or users_cut_off(t, riders, down_all, len(rows), now):
            continue

        if name in tun.HANDED or name in swap._RUNNING or swap.at_once() >= swap.MAX_AT_ONCE:
            continue

        if busy is None:
            busy = set(autopilot.repairing_names())

        if name in busy:
            continue

        sv = _ready_standby(name)

        try:
            snap = autopilot._snapshot(t["id"])
            cur = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])
        except ValueError:
            continue

        if not (sv and sv.get("state") == "up" and not sv.get("stale") and not sv.get("use") and sv.get("kind") and sv["kind"] != cur and license.tunnel_kind_allowed(sv["kind"])):
            continue

        mins = max(1, (now - max(int(r["status_since"]) for r in riders)) // 60)
        who = ", ".join(sorted(r["name"] for r in riders)[:3])
        why = (f"Nobody gets through {name}: {'every config' if len(riders) > 1 else 'the config'} that rides it ({who}) has been down for {mins} minutes while the tunnel itself looks healthy. "
               f"Its standby ({sv['kind']}) is already built and up, so it is tried at once: the users' new connections go over to it after it has proved itself through itself, and the old tunnel is "
               "replaced last, without a cut. It is judged by what it carries, not by a speed gain.")

        try:
            autopilot._start(name, doctor._run_retype, t["id"], sv["kind"], cur, why, True, False, 0.0, None, action="autopilot", source="auto")
        except ValueError as e:
            log.info("the cut lane of tunnel %s not started: %s", name, str(e)[:100])
            continue

        _CUT_TRIED[name] = now
        _UX_TRIED[name] = now
        started.append(name)

    return started


def next_step(code: str, ux: dict, now: int) -> str:
    """Pure (1.69.310): ONE sentence for the Doctor's story: what it does next about suffering users - a look that ended in «keeps looking» for 149 complaints in a week said nothing of what that meant."""
    after = swap_after(code)

    if after is None:
        return "A change of tunnel type does not cure this cause, so the Doctor does not try one; it keeps looking and says when the users are fine again."

    left = max(0, after - (now - int(ux.get("since") or now)))

    if left > 60:
        return f"If its users still suffer {max(1, left // 60)} minutes from now, the Doctor tries another type by itself (the ready standby first), without a cut."

    return "The Doctor tries another type for it at its next round (the ready standby first), without a cut - or says why it cannot."


# ------------------------------------------------------------------ reading the panel
def _ref_ping(db, c: Config, now: int) -> float | None:
    """The usual ping of a config: the middle of its answered pings of the last week without the last two hours. Worked out again once an hour and kept in its meta."""
    q = dict((c.meta or {}).get("q") or {})

    if now - int(q.get("at", 0)) < REF_REFRESH:
        return q.get("ping_ref")

    vals = [r[0] for r in db.execute(select(ConfigSample.ping_ms).where(ConfigSample.config_id == c.id, ConfigSample.ts >= now - REF_WINDOW, ConfigSample.ts < now - RECENT, ConfigSample.up.is_(True),
                                                                          ConfigSample.ping_ms.is_not(None)))]
    ref = statistics.median(vals) if len(vals) >= MIN_REF else None
    c.meta = {**(c.meta or {}), "q": {"ping_ref": ref, "at": now}}
    return ref


def _speed_of(c: Config, now: int, since: int = 0) -> dict | None:
    """The last speed test of a config against its usual one. `since`: when the tunnel it rides was built (1.69.356): a test made before that measured ANOTHER tunnel and says nothing about this one - the Doctor changed the type
    of a tunnel four times in an afternoon for one and the same number of noon."""
    hist = [h for h in ((c.meta or {}).get("speed_hist") or []) if h and h[1] is not None]

    if not c.speed_at or c.down_mbps is None or len(hist) < MIN_SPEEDS:
        return None

    vals = sorted(float(h[1]) for h in hist)
    ref = vals[round(0.75 * (len(vals) - 1))]
    try:
        import datetime

        age = now - int(datetime.datetime.fromisoformat(str(c.speed_at)).timestamp())
    except ValueError:
        return None

    if since and now - age < since:
        return None

    return {"down": float(c.down_mbps), "ref": ref, "age": age, "confirmed": speed_confirmed(hist, ref, now, since)}


FINE_MINUTES = 30            # (1.69.396) the window of `users_fine`
FINE_MIN_TESTS = 10          # fewer tests than this in the window say nothing


def users_fine(tunnel_id: int, minutes: int = FINE_MINUTES, now: int | None = None) -> str:
    """(1.69.396, the owner, 2026-12-24: "why should the Doctor change a healthy tunnel?") '' unless the USERS of this tunnel are fine right now - then the sentence that says so. Fine means: the tunnel is up or
    degraded and carries its users ITSELF (nobody holds them for it: no warm standby, far standby or twin), its grade is not poor or bad, every config that rides it is up and they passed the tests of the last
    `minutes` (one failed test in fifty is the probe's noise). The automatic repairs, changes of type and moves for quality ask this first: a week of records (2026-12-16 to 12-23) had 22 of 34 changes of type
    and 15 of 36 repairs of a "flapping" link on tunnels whose configs had not failed one test in the half hour before."""
    from ..models import ConfigSample
    from . import tunnels

    now = int(time.time()) if now is None else now

    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None or t.state not in ("up", "degraded") or t.name in tunnels.HANDED or ((t.record or {}).get("ux") or {}).get("grade") in ("poor", "bad"):
            return ""

        cfgs, placed = _placement(db)
        mine = [c for c in cfgs if (placed.get(c.name) or {}).get("tunnel") == tunnel_id]

        if not mine or any(c.status != "up" for c in mine):
            return ""

        tests = failed = 0

        for c in mine:
            for (up,) in db.execute(select(ConfigSample.up).where(ConfigSample.config_id == c.id, ConfigSample.ts >= now - minutes * 60)):
                tests += 1
                failed += 0 if up else 1

    if tests < FINE_MIN_TESTS or failed > max(1, tests // 50):
        return ""

    return (f"its users are fine ({'its config passed' if len(mine) == 1 else f'its {len(mine)} configs passed'} {tests - failed} of {tests} tests in the last "
            f"{minutes if minutes < 120 else minutes // 60} {'minutes' if minutes < 120 else 'hours'}, and nobody carries its users for it)")


def _placement(db) -> tuple[list[Config], dict[str, dict]]:
    """The enabled configs and the tunnel each one rides (see `map_configs`)."""
    tunnels = [{"id": t.id, "name": t.name, "iran_id": t.iran_server_id, "ports": {int(p) for p in (t.forwarded_ports or []) if str(p).isdigit()}}
               for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))) if not is_temp(t.name)]
    servers = [{"id": s.id, "name": s.name, "host": s.host} for s in db.scalars(select(Server).where(Server.role == "iran"))]
    cfgs = list(db.scalars(select(Config).where(Config.enabled.is_(True))))
    by_cfg = [{"name": c.name, "tunnel": c.tunnel, "address": (c.meta or {}).get("address", ""), "port": (c.meta or {}).get("port", 0), "sni": (c.meta or {}).get("sni", ""), "host": (c.meta or {}).get("host", "")} for c in cfgs]
    return cfgs, map_configs(by_cfg, tunnels, servers, list(dnscache.CACHE.get("rows") or []))


def read_all(now: int | None = None) -> dict[int, dict]:
    """{tunnel id: ux} for every enabled tunnel that has at least one config riding it (a pure read)."""
    now = now or int(time.time())

    with session() as db:
        cfgs, placed = _placement(db)
        built = {r[0]: int(r[1] or 0) for r in db.execute(select(Tunnel.id, Tunnel.created_at))}
        out: dict[int, list] = {}
        skip = mass_failures([(r[0], r[1], bool(r[2])) for r in db.execute(select(ConfigSample.ts, ConfigSample.config_id, ConfigSample.up).where(ConfigSample.ts >= now - RECENT))])
        looked = []

        for c in cfgs:
            p = placed.get(c.name)

            if p is None:
                continue

            samples = [(r[0], bool(r[1]), r[2]) for r in db.execute(select(ConfigSample.ts, ConfigSample.up, ConfigSample.ping_ms).where(ConfigSample.config_id == c.id, ConfigSample.ts >= now - RECENT))]
            looked.append((c, p, config_stats(samples, now, _ref_ping(db, c, now), skip)))

        noisy = probe_noisy([s["stall_share"] for _, _, s in looked])

        for c, p, stats in looked:
            stats["noisy"] = noisy
            issue, text = config_issue(c.status, now - int(c.status_since or now), stats, _speed_of(c, now, built.get(p["tunnel"], 0)))
            out.setdefault(p["tunnel"], []).append((c.name, issue, text))

    return {tid: tunnel_ux(items) for tid, items in out.items()}


def ask_due(rows: list[tuple[int, str, dict | None]], asked: dict[int, int], now: int) -> tuple[int, str] | None:
    """Pure: (id, name) of the one config whose slow speed test is to be made again now, None when there is none. rows: [(config id, name, `_speed_of`)]. Only a fresh slow test that no second test has confirmed yet."""
    for cid, name, speed in rows:
        if speed_low(speed) and not speed.get("confirmed") and now - asked.get(cid, 0) >= SPEED_ASK_GAP:
            return cid, name

    return None


def _ask_again(now: int) -> str:
    """(1.69.356) One slow speed test is not believed: the probe is asked for ONE more (35 MB), one config at a round. The second one is the answer - slow again: the users do suffer; fine: there was nothing. Returns the name of
    the config that is tested, '' when none is."""
    from ..config import get_settings
    from . import actions, autopilot, configs, testbudget

    if get_settings().read_only or actions.doctor_mode() == "off" or autopilot.quiet_now() or not testbudget.allow("users"):
        return ""

    with session() as db:
        cfgs, placed = _placement(db)
        built = {r[0]: int(r[1] or 0) for r in db.execute(select(Tunnel.id, Tunnel.created_at))}
        due = ask_due([(c.id, c.name, _speed_of(c, now, built.get(placed[c.name]["tunnel"], 0))) for c in cfgs if c.name in placed and c.status == "up"], _ASKED, now)

    if due is None:
        return ""

    _ASKED[due[0]] = now

    def work() -> None:
        try:
            configs.speedtest(due[0])
            testbudget.spend(configs.SPEEDTEST_BYTES, "config-speed")
            log.info("the slow speed test of config %s was made again", due[1])
        except (RuntimeError, ValueError, LookupError) as e:
            log.info("the second speed test of config %s could not be made: %s", due[1], str(e)[:120])

    threading.Thread(target=work, name="config-speed-again", daemon=True).start()
    return due[1]


def linked_state() -> dict:
    """The LINKS right now: how many configs ride a known tunnel and the names of those that do not (the Doctor cannot say what their users get through a tunnel until its configs are tied to it)."""
    with session() as db:
        cfgs, placed = _placement(db)

    return {"total": len(cfgs), "linked": len(placed), "unlinked": sorted(c.name for c in cfgs if c.name not in placed)[:300]}


# ------------------------------------------------------------------ the job
def run() -> None:
    """Job (every five minutes): the grade of every tunnel that has configs; one event when it changes; a look by the Doctor when it falls to poor or bad."""
    if jobs.stopping():
        return

    with _LOCK:
        if _RUNNING[0]:
            return

        _RUNNING[0] = True

    try:
        if time.time() - float(dnscache.CACHE.get("at") or 0) > DNS_FRESH:
            dnscache.refresh_in_background()                 # (the records of the DNS accounts: the answer is there at the next look)

        now = int(time.time())
        looked = []

        grades = read_all(now)

        for tid, ux in grades.items():
            change = _store(tid, ux, now)

            if change and change[1] in ("poor", "bad") and change[0] in ("good", "fair", "unknown", ""):
                looked.append(tid)

        for tid in looked:
            _investigate_later(tid)

        try:
            _ask_again(now)                                  # (1.69.356: one slow speed test is made again before it counts)
        except Exception:
            log.exception("the second speed test of a slow config failed")

        try:
            retype_for_users(now)                            # (1.69.288: users that suffer for hours while the tunnel is healthy: a faster known type is built beside it)
        except Exception:
            log.exception("the change of type for suffering users failed")

        _forget(set(grades))                                 # (a tunnel whose configs are gone keeps no grade: 1.69.210)

        from . import dnsheal

        dnsheal.look(grades)                                 # (a config that is down while its tunnel is up: is its name pointed at a server that carries the port? 1.69.196)
    finally:
        with _LOCK:
            _RUNNING[0] = False


def _forget(keep: set[int]) -> int:
    """(1.69.210, the owner, 2026-11-04) A tunnel that no config rides any more keeps no grade. The job only wrote the grade of the tunnels that HAVE configs, so when the dead configs were deleted from Configs monitoring
    six tunnels kept "the users get a bad connection - the config does not connect for 25 000 minutes" for good, and told it to the Doctor and the page. Returns how many were cleared."""
    n = 0

    with session() as db:
        for t in db.scalars(select(Tunnel)):
            rec = t.record or {}

            if t.id not in keep and rec.get("ux"):
                t.record = {k: v for k, v in rec.items() if k != "ux"}
                n += 1

    return n


def _store(tunnel_id: int, ux: dict, now: int) -> tuple[str, str] | None:
    """Keep the grade in the record of the tunnel (with the hysteresis) and write the event of a change; returns (old grade, new grade) when it changed."""
    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None:
            return None

        rec = dict(t.record or {})
        old = dict(rec.get("ux") or {})
        grade, pend = settle_grade(old.get("grade", ""), ux["grade"], old.get("pend"))
        new = {**ux, "grade": grade, "pend": pend, "at": now, "since": old.get("since", now) if grade == old.get("grade") else now}

        if grade != ux["grade"]:                       # not confirmed yet: the tunnel keeps its grade and its sentence
            new["bad"], new["n"], new["known"] = old.get("bad", []), old.get("n", ux["n"]), old.get("known", ux["known"])

        rec["ux"] = new
        t.record = rec
        label = f"{t.name} ({t.iran.name} ⇄ {t.foreign.name})"

        if grade == old.get("grade", ""):
            return None

        if grade in ("poor", "bad"):
            emit(db, "bad" if grade == "bad" else "warn", "tunnels", f"Tunnel {label}: the users get a {grade} connection - {summary(new)}", t.name)
        elif old.get("grade") in ("poor", "bad") and grade in ("good", "fair"):
            emit(db, "ok", "tunnels", f"Tunnel {label}: the users get a good connection again.", t.name)

        return old.get("grade", ""), grade


# ------------------------------------------------------------------ the look at suffering users
def _facts(tunnel_id: int) -> dict:
    from . import bandwidth, nodedns

    f = bandwidth._facts(tunnel_id)                    # the tunnel's own health: servers' load, loss, delay, what the line carries

    with session() as db:
        t = db.get(Tunnel, tunnel_id)
        ux = dict((t.record or {}).get("ux") or {})
        bw = dict((t.record or {}).get("bw") or {})
        state = t.state
        ns = dict((t.detail or {}).get("no_service") or {})
        foreign_id = t.foreign_server_id

    return {**f, "dns_ms": nodedns.last_of(foreign_id), "state": state, "n_bad": len(ux.get("bad") or []), "known": ux.get("known", 0), "bw_state": bw.get("state"), "no_service": ns.get("ports") if ns.get("confirmed") else [],
            "bw_text": f"{bw['down']:.0f} Mb/s" if bw.get("down") is not None else "", "ux": ux}


def investigate(aid: int, tunnel_id: int) -> None:
    """The story of the look (the Doctor's Live window): the users, the tunnel, where the problem is."""
    from . import autopilot

    f = _facts(tunnel_id)
    say = lambda line: autopilot._say(aid, line)       # (one short line for the story)
    say(f"{f['name']}: " + summary(f["ux"]))

    for b in (f["ux"].get("bad") or [])[:6]:
        say(f"✕ {b['config']}: {b['text']}")

    say(("✓ " if f["state"] == "up" else "✕ ") + f"The tunnel is {f['state']}")

    if f.get("now") is not None:
        say(("✕ " if f["bw_state"] == "drop" else "✓ ") + f"Its bandwidth is {f['now']:.0f} Mb/s" + (f", usually {f['ref']:.0f}" if f.get("ref") else ""))

    for side in ("iran", "foreign"):
        s = f[side]
        say(("✕ " if (s["cpu"] or 0) >= 85 else "✓ ") + f"The {side} server {s['name']}: " + (f"CPU {s['cpu']:.0f} %" if s["cpu"] is not None else "no reading of its load just now"))

    say(("✕ " if (f["loss"] or 0) >= 5 else "✓ ") + (f"The line loses {f['loss']:.0f} % of its packets" if f["loss"] is not None else "The loss of the line cannot be measured here (the provider drops pings); the data passes"))
    if f.get("dns_ms") is not None:
        say(("✕ " if f["dns_ms"] >= 1500 else "✓ ") + f"A name lookup on the foreign server takes {f['dns_ms']:.0f} ms")

    code, sentence = explain_users(f)

    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is not None:
            rec = dict(t.record or {})
            ux = dict(rec.get("ux") or {})
            ux["why"] = {"code": code, "text": sentence, "at": int(time.time())}
            rec["ux"] = ux
            t.record = rec
            emit(db, "warn", "tunnels", f"Tunnel {t.name}: its users suffer - {sentence}", t.name)

    say("Where the problem is: " + sentence)
    say(next_step(code, f["ux"], int(time.time())))
    autopilot._say(aid, "The Doctor keeps looking every five minutes and says when the users are fine again.", done=True, ok=True)


def _investigate_later(tunnel_id: int) -> None:
    from . import autopilot

    try:
        with session() as db:
            t = db.get(Tunnel, tunnel_id)
            name = t.name if t is not None else ""

        if name:
            autopilot._start(name, investigate, tunnel_id, action="speed", source="auto", allow_read_only=True)
    except ValueError as e:
        log.info("look at the users of tunnel %s not started: %s", tunnel_id, str(e)[:100])


# ------------------------------------------------------------------ the change of type for suffering users (1.69.288)
def _steadier_kind(snap: dict, cur: str, now: int, force: bool = False) -> tuple[dict | None, int | None]:
    """(1.69.290, the owner, 2026-11-19: the rule of 1.69.288 could not fire for the Austria tunnel - its type tested 778 Mb/s, no type was five times faster) (the best OTHER type that works on the pair and is not itself known to be
    unsteady, the percent of kept tests the tunnel's own type passed): only when the Doctor's memory calls the type the tunnel runs as UNSTEADY (under `knowledge.STEADY_OK` percent). (None, percent) otherwise.
    (1.69.291) `force`: the layered look restarted the tunnel and it still resets new connections - the type is taken off even when the memory has no number against it."""
    from . import autopilot, knowledge, license

    pct = autopilot._steady_pct(snap, cur)

    if not force and (pct is None or pct >= knowledge.STEADY_OK):
        return None, pct

    for r in knowledge.ranked(knowledge.pair(snap["iran_id"], snap["foreign_id"]), now):
        if r["kind"] != cur and license.tunnel_kind_allowed(r["kind"]) and (r.get("steady") is None or r["steady"] >= knowledge.STEADY_OK):
            return r, pct

    return None, pct


def _ready_standby(name: str) -> dict | None:
    """The standby of the tunnel as plain data (state, kind, stale, use), None when it has none or cannot be read."""
    try:
        from . import standby

        return standby._view(name)["s"]
    except Exception:  # noqa: BLE001  a standby that cannot be read is no standby here: the other candidates are looked at
        return None


def after_refusals(refused: dict[str, int], can_move: bool) -> tuple[set[str], bool]:
    """Pure (1.69.450, the owner, 2027-01-02: «وقتی زاپاسش با یه سرور دیگه مشکل داره، خب سرور عوض شه دیگه» - the Doctor offered one and the same standby ten times in eight hours, it was refused every time and the
    users stayed slow): (the types that are not offered again now, is another Iran server the next step). `refused`: {type: how often} on this server lately (`swap.refused`). One refusal: another type goes
    next. MOVE_AFTER_REFUSALS of them: the line of this server is the suspect, not the type. When no move is allowed a type may come back: a try is better than none."""
    return (set(refused) if can_move else set()), can_move and sum(refused.values()) >= MOVE_AFTER_REFUSALS


def _move_for_users(aid: int, tunnel_id: int, why: str, now_mbps: float, rtt: float | None, even_if_fine: bool = False) -> None:
    """The story of the move to another Iran server for suffering users (`failover.quality_move`: a real speed test there first, the new tunnel is built first, the DNS follows, the old one goes last). The server
    must give at least MOVE_KEEP of what the tunnel gives in its speed test, on a clean line: the users suffer from the line, not from a lack of speed. Nothing moves when they are fine again meanwhile
    (`even_if_fine`, 1.69.451: the reason is not the users' tests but the program of the tunnel, see services/tcpmem.py)."""
    from . import autopilot, bandwidth, failover

    say = lambda line, **kw: autopilot._say(aid, line, **kw)
    say(why)

    try:
        moved = failover.quality_move(aid, tunnel_id, "quality", MOVE_KEEP * float(now_mbps or 0) / bandwidth.DROP_GAIN, rtt, say, recheck=lambda: not even_if_fine and bool(users_fine(tunnel_id)))
    except failover.Recovered:
        say("The users are fine again: the tunnel stays where it is.", done=True, ok=True)
        return

    say("The move to another Iran server was started." if moved else "No other Iran server is proved better now: the tunnel stays, and the Doctor looks again later.", done=True, ok=moved)


def retype_for_users(now: int | None = None) -> list[str]:
    """(1.69.288, the owner, 2026-11-18: «بله، بساز») A tunnel whose users have had a poor or bad connection for a while gets another type built BESIDE it without a cut - `doctor._run_retype` with auto, the same swap as every automatic
    change of type (the speed test through the new tunnel, the users' new connections handed over, the old one removed last; `retypewatch` follows it and puts the old type back when the users leave). The pair test of a type and what a type
    does under real users can differ a lot (a tunnel that tested 597 Mb/s gave its users 3.7): the users' own grade is the judge that was missing. The rails: the modes fix and move, nothing while the Doctor's own affairs wait (`quiet_now`),
    two swaps at most (`swap.MAX_AT_ONCE`), the day's volume of tests (1.69.310: level "users", up to three times the budget - at 158 % the rule never ran), once in 24 hours per tunnel (`doctor.may_retype`), a protected tunnel never,
    and not while more than a third of the fleet suffers (`swap_wanted`).
    (1.69.310, the owner, 2026-11-28: «وقتی دکتر باید تشخیص بده که کیفیت بده و اگر نوع بهتری داره جایگذین کنه») The wait and the cause: the Doctor's own look (`explain_users`) is asked FIRST. A cause IN the tunnel (it loses packets,
    it is slow, its delay rose) is acted on after UX_TUNNEL_AFTER (20 minutes) and a standby that is ready goes first (it is built already: the users' relief comes in about a minute); the tunnel loses packets -> the new tunnel is judged
    by its own delay and loss (`swap.beside(lossy=...)`), the very case that stayed silent for six hours on 2026-11-26. A healthy-looking tunnel is acted on after UX_BEYOND_AFTER (an hour, it was three) - a known faster type first, then
    the ready standby. A cause no type cures (a busy server, a name lookup, no service) is left alone. Every code keeps its own gap (`UX_TUNNEL_GAP`, `UX_SWAP_GAP`).
    (1.69.290) When no faster type is known but the Doctor's memory calls the type the tunnel runs as UNSTEADY, the best other type that works there is taken (`_steadier_kind`) and the swap is not asked for a speed gain over the old number
    (`before` 0): a speed test of one big connection hides a tunnel that stalls or resets new ones, and the new tunnel still has to carry the users (the swap's own proof). Returns the names of the tunnels a change was started for."""
    from ..config import get_settings
    from . import (
        actions,
        autopilot,
        bandwidth,
        doctor,
        knowledge,
        license,
        swap,
        tcpmem,
        testbudget,
    )

    now = int(now or time.time())

    if get_settings().read_only or actions.doctor_mode() not in ("fix", "move") or autopilot.quiet_now():
        return []

    with session() as db:
        tunnels = [t for t in db.scalars(select(Tunnel).where(Tunnel.enabled.is_(True))) if not is_temp(t.name) and not is_standby(t)]
        rows = [(t.id, t.name, dict((t.record or {}).get("ux") or {}), is_protected(t)) for t in tunnels]

    fleet = [r[2].get("grade") for r in rows if r[2].get("grade")]
    started: list[str] = []

    for tid, name, ux, protected in rows:
        if protected or ux.get("grade") not in ("poor", "bad") or now - int(ux.get("since") or now) < UX_TUNNEL_AFTER or now - _UX_TRIED.get(name, 0) < UX_TUNNEL_GAP:
            continue

        if swap.at_once() >= swap.MAX_AT_ONCE or not testbudget.allow("users"):
            break

        try:
            snap = autopilot._snapshot(tid)
            cur = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])
            f = _facts(tid)
        except ValueError:
            continue

        code, sentence = explain_users(f)
        after = swap_after(code)

        if after is None or swap_wanted(ux, now, fleet, after) or doctor.may_retype(name, doctor._state().get("retype_done") or {}, now, **({"trouble": ""} if beyond_hold(code, ux) else {})):
            continue

        if code == "beyond" and now - _UX_TRIED.get(name, 0) < UX_SWAP_GAP:
            continue

        sick = tcpmem.hold([snap["iran_id"], snap["foreign_id"]], now)          # (1.69.451) the server itself slows every connection: it is cured first

        if sick:
            log.info("the users of %s suffer, but the TCP memory of %s is the cause or was cured a moment ago: the tunnel is left alone now", name, sick)
            continue

        _best, faster = bandwidth._faster_row(snap, cur, f, now)
        refused = swap.refused(name, snap["iran_id"], now)          # (1.69.450) what was built beside it on this server and turned out worse: not offered again and again
        skip, move = after_refusals(refused, bool(refused) and doctor.can_move())
        proven = next((r for r in faster if r["kind"] not in skip and (r.get("steady") is None or knowledge.dependable(r))), None)
        sv = _ready_standby(name)

        if sv and sv.get("kind") in skip:
            sv = None

        cand, how = users_candidate(cur, sv, autopilot._steady_pct(snap, sv["kind"]) if sv else None, proven, code in TUNNEL_SIDE, knowledge.STEADY_OK, license.tunnel_kind_allowed)
        flaky = None

        if cand is None and not move:
            cand, flaky = _steadier_kind(snap, cur, now)
            how = "steadier"

            if cand is not None and cand["kind"] in skip:
                cand = None

            move = cand is None and bool(skip)          # (no other type is left for this server)

        if move:
            tried = ", ".join(f"{k} {n}x" for k, n in sorted(refused.items()))
            why = (f"The users of {name} have had a {ux['grade']} connection for {_span(now - int(ux['since']))} ({summary(ux)[:160]}), and what was built beside it on {snap.get('iran_name') or 'this Iran server'} was no "
                   f"better ({tried}): the line of this Iran server is the suspect, so another Iran server is tried.")

            try:
                autopilot._start(name, _move_for_users, tid, why, float(f.get("now") or 0), f.get("rtt"), action="autopilot", source="auto")
            except ValueError as e:
                log.info("the move of tunnel %s for its users not started: %s", name, str(e)[:100])
                continue

            _UX_TRIED[name] = now
            started.append(name)
            continue

        if cand is None:
            continue

        hours = (now - int(ux["since"])) // 3600
        span = f"{hours} hours" if hours >= 1 else f"{max(1, (now - int(ux['since'])) // 60)} minutes"

        if code == "beyond":
            lead = f"The users of {name} have had a {ux['grade']} connection for {span} while the tunnel itself is healthy ({summary(ux)[:160]}); "
        else:
            lead = f"The users of {name} have had a {ux['grade']} connection for {span} and the Doctor's look puts the cause in the tunnel ({sentence[:150]}) ({summary(ux)[:100]}); "

        if how == "standby":
            why = lead + (f"its standby ({cand['kind']}) is already built and up, so it is tried at once: the users' new connections go over to it after it has proved itself through itself, "
                          "and the old tunnel is replaced last, without a cut.")
        elif how == "faster":
            why = lead + f"{cand['kind']} gave {float(cand.get('down_mbps') or 0):.0f} Mb/s on this pair (the tunnel gives {f.get('now')}), so its type is changed without a cut."
        else:
            why = lead + (f"the Doctor's memory calls {cur} UNSTEADY on this pair ({flaky} % of its kept tests passed) and {cand['kind']} works here (score {cand.get('score')}), so its type is changed without a cut. "
                          "A speed test does not see a tunnel that stalls new connections: the new tunnel is judged by what it carries, not by a speed gain.")

        lossy = {"score": None, "loss": f.get("loss")} if code == "tunnel_loss" else None          # (the line loses packets: the new tunnel is judged by its own delay and loss, as in the repair of a lossy tunnel)
        before = 0.0 if how == "steadier" or (how == "standby" and code in ("tunnel_delay", "beyond")) else None

        try:
            autopilot._start(name, doctor._run_retype, tid, cand["kind"], cur, why, True, False, before, lossy, action="autopilot", source="auto")
        except ValueError as e:
            log.info("the change of type of tunnel %s for its users not started: %s", name, str(e)[:100])
            continue

        _UX_TRIED[name] = now
        started.append(name)

    return started
