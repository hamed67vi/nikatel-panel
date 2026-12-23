"""The Tunnel Doctor's three modes, and the moves of tunnels between Iran servers.

  off   - watches and reports; every button still works by hand
  fix   - the repair ladder (restart, rebuild, a new GRE link, another tunnel type); a move to another Iran server is only SUGGESTED, and so is a change of TYPE for a tunnel that is very slow while
          the Doctor's memory of the pair knows a type that gave clearly more (1.69.14; one click, never by itself)
  move  - the ladder, plus the move of tunnels to another Iran server, by itself and without asking:
          * an Iran server that is OFF (no answer) for `server_minutes` (default 10): ALL of its tunnels go to the best healthy Iran
            server and the DNS records that carried its address follow - in whichever account they live (ArvanCloud, another
            ArvanCloud, Cloudflare). A provider-wide outage (several Iran servers off at once) is handled server by server, as long
            as one healthy Iran server is left; the storm guard of the repair never holds a move back.
          * an Iran server whose resources are exhausted (CPU or RAM >= 90 % for 15 minutes): its busiest tunnel goes to a server
            with room - one per hour per server.
          * (1.69.366) ... and BEFORE that: a server that is crowded (CPU 80 % on average over 30 minutes while it carries real traffic) or that will
            be full at its busiest hour ahead (its CPU now, times the growth of its own traffic towards that hour over the last week, reaches 85 %)
            gives its busiest tunnel away while it still has the room to do it without a cut (`is_crowded`, `will_fill`).
          * a config that is DOWN while its tunnel is up and listens, whose DNS name points at no Iran server that forwards its port: the record is pointed at the Iran server of that tunnel
            (services/dnsheal.py, 1.69.196; one name once in 6 hours, never a CDN name or a wildcard).
          * NEVER for packet loss or a poor route: those climb the ladder, and when no tunnel type works a move is suggested.
          * back: a server that came back and stayed healthy for 3 hours gets back the tunnels that left it because it was off.

Rails: one tunnel moves at most MAX_PER_DAY times a day with COOLDOWN between two moves; when the source server is on, the new
tunnel is built and checked FIRST, then the DNS, and the old tunnel lives on for the TTL + 5 minutes before it is removed
(make before break); nothing moves while the panel is read-only. Every move is in the ledger (the Moves tab) with Return.

The pure helpers (`is_saturated`, `is_crowded`, `will_fill`, `may_move`, `pick_busiest`, `ready_to_return`) carry the decisions and are tested."""
from __future__ import annotations

import time

from sqlalchemy import select

from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server, ServerSample, Tunnel, is_protected
from . import actions, autopilot, detect, failover, folders, license, netwatch
from . import settings as st
from .events import emit

log = get_logger("doctor")
MODES = ("off", "fix", "move")
MAX_PER_DAY = 3             # moves of one tunnel in 24 hours (out and back count)
COOLDOWN = 2 * 3600         # between two moves of the same tunnel
BACK_AFTER = 600            # (1.69.350, the owner, 2026-12-07, after seven Iran servers lost their line abroad for twelve minutes and their tunnels sat on three crowded servers: "after the Iran servers have been stable for 10 minutes the Doctor must go back to the servers they were on, by itself, without a cut for the users") a server that came back must stay healthy this long before its tunnels return (it was an hour since 1.69.230, three before) ...
BACK_MAX = 3 * 3600         # ... twice as long for every further time it went off in the last 24 hours (`back_wait`), and never longer than this: a server that goes off and on all day does not pull its tunnels back and forth
OUTAGE_APART = 1800         # two failovers of one server that began within this time are one outage (its tunnels leave in parts, to several servers)
RETURN_BATCH = 4            # (1.69.350) returns started in one look of the job: one for each server that came back, this many at the most (it was one for the whole panel: nine tunnels took most of an hour)
RETURN_RETRY = 3 * 3600     # (1.69.303) a return that failed is not tried again for this long (it was tried every 10 minutes for hours: nine minutes of tests between two live servers each time) ...
RETURN_TRIES = 3            # ... and not more than this many times in 24 hours
SATURATED = 90.0            # % CPU or RAM ...
SATURATED_FOR = 900         # ... over this many seconds of samples (one every 2 minutes)
SATURATED_MIN_SAMPLES = 5
RESOURCE_GAP = 3600         # one resource move per server per hour
CROWDED = 80.0              # (1.69.366, the owner, 2026-12-22: "the Doctor itself should have moved it when it saw the server get heavy - it must foresee it and move") % CPU ON AVERAGE ...
CROWDED_FOR = 1800          # ... over this many seconds of samples (the old rule wants EVERY sample of 15 minutes at 90 %: a two-core server that swings between 70 and 100 % all evening never met it) ...
CROWDED_MIN_SAMPLES = 10
CROWDED_MBPS = 50.0         # ... while the server carries at least this much (rx + tx, Mb/s): a CPU that is full with no traffic is a test, a build or the host's other guests - no tunnel move cures that
FORECAST = 85.0             # the CPU a server is expected to reach at its busiest hour ahead, from which its busiest tunnel leaves NOW ...
FORECAST_FROM = 55.0        # ... when its CPU is at least this much already (on average over CROWDED_FOR, with CROWDED_MBPS of traffic)
FORECAST_AHEAD = 8          # hours looked ahead for the busiest hour
FORECAST_DAYS = 7           # the days of samples the shape of a server's day is read from
FORECAST_MOST = 1.6         # the growth is never taken as more than this (one odd day must not promise a doubling)
FORECAST_GAP = 6 * 3600     # one move for a forecast per server in this time (the forecast is made again from what the server carries after the move)
TARGET_MIN_RESOURCES = 60   # a target for a resource move must have this much room
TARGET_MIN_QUALITY = 50
_SLOW = [0.0]


# ------------------------------------------------------------------ the mode
def mode() -> str:
    return actions.doctor_mode()


def can_move() -> bool:
    """Mode "move", the failover licensed, the panel writable."""
    return mode() == "move" and failover.ENABLED and license.has("failover") and not get_settings().read_only


# ------------------------------------------------------------------ state: the ledger of moves, the suggestions, who came back when
def _state() -> dict:
    s = st.get("doctor")
    s.setdefault("moves", [])
    s.setdefault("suggestions", [])
    s.setdefault("back", {})
    s.setdefault("tried", {})
    s.setdefault("res_at", {})
    s.setdefault("retype_done", {})
    s.setdefault("retype_log", {})
    s.setdefault("dns_heal", {})
    return s


def _save(s: dict) -> None:
    st.put("doctor", {"moves": s["moves"][-60:], "suggestions": s["suggestions"][-20:], "back": s["back"], "tried": s["tried"], "res_at": s["res_at"], "retype_done": s["retype_done"], "retype_log": s["retype_log"], "dns_heal": s["dns_heal"]})


RETYPE_GAP = 24 * 3600     # the Doctor changes the TYPE of a HEALTHY tunnel by itself at most once in this time (1.69.17) ...
TROUBLE_GAP = 20 * 60      # ... (1.69.347, the owner, 2026-12-07: «وقتی تانلی مشکل داره کلن نباید محدودیتی داشته باشه») a tunnel IN TROUBLE is not held by the limits of a day: after a change it waits only this long ...
TROUBLE_MAX = 3 * 3600     # ... twice as long after every further change of the last 24 hours, and never longer than this. The growing wait is the brake («یه کاری نیوفته تو لوپ بینهایت»): a tunnel that nothing cures
TROUBLE_DAY = 24 * 3600    #     is changed at 0, 20, 60, 140, 300 minutes and then once in three hours - never in a loop
TROUBLE_LOSS = 5.0         # % loss from which a tunnel counts as in trouble (where the Doctor's own looking starts: `autopilot.OBSERVE_FROM`)
TROUBLE_UX_FRESH = 3 * 3600   # the users' grade counts when it was looked at at most this long ago
LEFT_FOR = 6 * 3600        # a tunnel is not moved by itself back to an Iran server it left less than this long ago (no ping-pong between two servers)


def span(seconds: int) -> str:
    """Pure: 1200 -> '20 minutes', 10800 -> '3 hours'."""
    seconds = int(seconds)

    if seconds and seconds % 3600 == 0:
        return f"{seconds // 3600} hour" + ("" if seconds == 3600 else "s")

    return f"{max(1, seconds // 60)} minutes"


def trouble_wait(n: int, gap: int = TROUBLE_GAP, most: int = TROUBLE_MAX) -> int:
    """Pure (1.69.347): the seconds a tunnel in trouble waits after its `n`-th change of the last 24 hours (a change of type, or a move) before the next one - 0 for none, then 20, 40, 80, 160 minutes and three
    hours from the fifth on."""
    if n <= 0:
        return 0

    return int(min(most, gap * 2 ** min(n - 1, 16)))


def trouble_of(state: str | None, record: dict | None, detail: dict | None, now: int) -> str:
    """Pure (1.69.347): what is wrong with a tunnel as its own row says it - '' when nothing is. Cut or degraded, a line that loses TROUBLE_LOSS % or more, users whose grade is poor or bad, a speed that dropped or is slow."""
    if state in ("down", "degraded"):
        return f"it is {state}"

    loss = (detail or {}).get("loss_pct")

    try:
        if loss is not None and float(loss) >= TROUBLE_LOSS:
            return f"it loses {float(loss):g} % of its packets"
    except (TypeError, ValueError):
        pass

    ux = (record or {}).get("ux") or {}

    if ux.get("grade") in ("poor", "bad") and now - int(ux.get("at") or now) <= TROUBLE_UX_FRESH:
        return f"the connection of its users is {ux['grade']}"

    bw = (record or {}).get("bw") or {}

    if bw.get("state") in ("drop", "slow"):
        return "its speed dropped" if bw["state"] == "drop" else "it is slow"

    return ""


def in_trouble(name: str, now: int | None = None) -> str:
    """(1.69.347) `trouble_of` for the tunnel of this name, read from the list; '' when there is no such tunnel or it cannot be read (then the limits of a healthy tunnel hold)."""
    try:
        with session() as db:
            t = db.scalars(select(Tunnel).where(Tunnel.name == name)).first()

            if t is None:
                return ""

            return trouble_of(t.state, dict(t.record or {}), dict(t.detail or {}), int(now or time.time()))
    except Exception:          # noqa: BLE001 (a question about the limits never breaks the job that asks it)
        return ""


def may_retype(name: str, retyped: dict, now: int, gap: int = RETYPE_GAP, trouble: str | None = None, log: dict | None = None) -> str:
    """'' when the Doctor may change the type of this tunnel by itself now, else the sentence that says why not. Only in the modes fix and move. A healthy tunnel: once in `gap`. (1.69.347) A tunnel in trouble
    (`trouble`: the words of `trouble_of`; None = read from the list) is not held by that: it waits `trouble_wait` of its changes of the last 24 hours (`log`: the ledger `retype_log`; None = read)."""
    if mode() == "off":
        return "the Doctor is off"

    last = int((retyped or {}).get(name) or 0)

    if not last or now - last >= gap:
        return ""

    why = in_trouble(name, now) if trouble is None else trouble

    if why:
        times = [int(x) for x in ((_state().get("retype_log") or {}) if log is None else log).get(name) or [] if now - int(x) < TROUBLE_DAY]
        n = max(1, len(times))
        wait = trouble_wait(n)

        if now - last >= wait:
            return ""

        return (f"{name} was changed by the Doctor {(now - last) // 60} minutes ago; {why}, so it is not held for a day, but the next change waits {span(wait)} "
                f"({n} in the last 24 hours: the wait doubles with every change, up to {span(TROUBLE_MAX)})")

    return f"{name} was changed by the Doctor {(now - last) // 3600} hours ago (once in {gap // 3600} hours)"


def mark_retyped(name: str, now: int) -> None:
    s = _state()
    s["retype_done"] = {k: v for k, v in s["retype_done"].items() if now - int(v) < RETYPE_GAP * 7}
    s["retype_done"][name] = now
    kept = {k: [int(x) for x in v if now - int(x) < TROUBLE_DAY] for k, v in (s.get("retype_log") or {}).items()}          # (1.69.347: every change of the last 24 hours, for the growing wait of a tunnel in trouble)
    kept = {k: v for k, v in kept.items() if v}
    kept[name] = (kept.get(name) or [])[-20:] + [int(now)]
    s["retype_log"] = kept
    _save(s)


HEALTHY_FOR = 600           # a suggestion to move a tunnel is withdrawn once the tunnel has been up, without loss, for this long: the problem it was written for is over


def suggestion_valid(e: dict, tunnel: dict | None, saturated: set[int], now: int) -> str:
    """Pure: '' when the suggestion still stands, else the sentence that says why it is withdrawn. `tunnel`: {"state", "state_since", "loss"} of the tunnel it is about, None when that tunnel is gone;
    `saturated`: the ids of the Iran servers that are exhausted now. (The owner, 2026-10-16: three suggestions of two days earlier stood on the Doctor's page for tunnels that had been up and clean for a day.)"""
    if tunnel is None:
        return "the tunnel is not in the list any more"

    if e.get("kind") == "type":                                  # (1.69.83, the owner, 2026-10-22: "no more suggestions - when it sees a steady, better tunnel it does it by itself": a type suggestion of an older version is withdrawn)
        return "the Doctor changes a type by itself when it is proven steady; it no longer suggests one"

    if e.get("kind") == "resources":
        return "" if int(e.get("from_id") or 0) in saturated else f"{e.get('from') or 'the server'} is no longer exhausted"

    if e.get("kind") == "capacity":                              # (stands while the capacity of the tunnel is filling)
        return "" if tunnel.get("cap_state") in ("warm", "full") else f"{e.get('tunnel')} no longer fills its capacity"

    if e.get("kind") == "type" and e.get("upgrade"):             # (a better type known for a tunnel that WORKS: it stands while the tunnel runs the same type, a week - then the look asks again)
        if tunnel.get("kind") and e.get("now_kind") and tunnel["kind"] != e["now_kind"]:
            return f"{e.get('tunnel')} runs as {tunnel['kind']} now, not as {e['now_kind']}"

        return "" if now - int(e.get("at") or now) < 7 * 86400 else "the suggestion is a week old: the Doctor looks again"

    if e.get("kind") == "type":                                  # (a very slow tunnel is UP and clean all the time: the rule below would withdraw it at once; this one stands until the speed is back or the type was changed)
        if tunnel.get("kind") and e.get("now_kind") and tunnel["kind"] != e["now_kind"]:
            return f"{e.get('tunnel')} runs as {tunnel['kind']} now, not as {e['now_kind']}"

        return "" if tunnel.get("bw_state") in ("slow", "drop") else f"{e.get('tunnel')} is no longer very slow"

    healthy = tunnel.get("state") == "up" and (tunnel.get("loss") or 0) < autopilot.ACT_FROM and now - int(tunnel.get("state_since") or now) >= HEALTHY_FOR

    return f"{e.get('tunnel')} has been up without loss for {(now - int(tunnel.get('state_since') or now)) // 60} minutes: the problem is over" if healthy else ""


def refresh_suggestions(now: int | None = None) -> list[str]:
    """Withdraw the suggestions whose problem is over (see `suggestion_valid`); returns the sentences. Called by the job and whenever the Doctor's state is read, so the page never shows an old verdict."""
    from . import capacity

    s = _state()

    if not s["suggestions"]:
        return []

    now = now or int(time.time())

    with session() as db:
        rows = {t.name: {"state": t.state, "state_since": t.state_since, "loss": (t.detail or {}).get("loss_pct"), "kind": autopilot.kind_of(t.type, t.transport, t.record or {}), "bw_state": ((t.record or {}).get("bw") or {}).get("state"), "cap_state": capacity.state_of(t.name)}
                for t in db.scalars(select(Tunnel))}

    sat = {x["id"] for x in saturated_servers(now)}
    kept, told = [], []

    for e in s["suggestions"]:
        why = suggestion_valid(e, rows.get(e.get("tunnel")), sat, now)

        if why:
            told.append(f"{e.get('tunnel')}: {why}")
        else:
            kept.append(e)

    if told:
        s["suggestions"] = kept
        _save(s)

        with session() as db:
            for line in told:
                emit(db, "info", "actions", f"Doctor: a suggestion was withdrawn - {line}.", line.split(":")[0])

    return told


def state() -> dict:
    from . import l2tpwatch, userq, warpwatch

    refresh_suggestions()
    s = _state()
    conf = st.get("repair")
    return {"mode": mode(), "can_move": can_move(), "licensed": license.has("failover"), "server_minutes": int(conf.get("server_minutes", 10)), "wait_minutes": failover.off_wait(failover.wait_conf(), False) // 60, "temp_minutes": failover.temp_for() // 60, "after_seconds": actions.DOWN_GRACE,
            "moves": list(reversed(s["moves"]))[:40], "suggestions": list(reversed(s["suggestions"])), "back": {k: v for k, v in s["back"].items()},
            "users": userq.linked_state(), "warp": warpwatch.flags_view(), "l2tp": l2tpwatch.view(), "rails": {"max_per_day": MAX_PER_DAY, "cooldown_hours": COOLDOWN // 3600, "trouble_minutes": TROUBLE_GAP // 60, "trouble_max_hours": TROUBLE_MAX // 3600, "left_hours": LEFT_FOR // 3600, "back_after_hours": BACK_AFTER // 3600, "back_after_minutes": BACK_AFTER // 60, "back_max_hours": BACK_MAX // 3600, "saturated": SATURATED, "saturated_minutes": SATURATED_FOR // 60}}


# ------------------------------------------------------------------ pure decisions
def is_saturated(samples: list[tuple[float, float]], min_n: int = SATURATED_MIN_SAMPLES, limit: float = SATURATED) -> str:
    """Pure: the sentence that says why a server counts as exhausted ('' when it does not). `samples` are (cpu, ram) over the window, newest or oldest first."""
    if len(samples) < min_n:
        return ""

    if all(c >= limit for c, _ in samples):
        return f"CPU at or above {limit:g} % for {SATURATED_FOR // 60} minutes"

    if all(r >= limit for _, r in samples):
        return f"RAM at or above {limit:g} % for {SATURATED_FOR // 60} minutes"

    return ""


def _means(samples: list[tuple[float, float]]) -> tuple[float, float]:
    n = max(1, len(samples))
    return sum(float(a or 0) for a, _ in samples) / n, sum(float(b or 0) for _, b in samples) / n


def is_crowded(samples: list[tuple[float, float]], min_n: int = CROWDED_MIN_SAMPLES, limit: float = CROWDED, mbps: float = CROWDED_MBPS) -> str:
    """Pure (1.69.366): the sentence that says why a server counts as crowded ('' when it does not). `samples` are (cpu %, rx + tx Mb/s) over CROWDED_FOR. The AVERAGE counts, and only with real traffic."""
    if len(samples) < min_n:
        return ""

    cpu, bw = _means(samples)

    if cpu >= limit and bw >= mbps:
        return f"CPU {cpu:.0f} % on average for {CROWDED_FOR // 60} minutes while it carries {bw:.0f} Mb/s"

    return ""


def growth_ahead(shape: dict[int, float], hour: int, ahead: int = FORECAST_AHEAD, most: float = FORECAST_MOST) -> float:
    """Pure (1.69.366): how many times the traffic of this hour the server carries at the busiest of the next `ahead` hours, read from the shape of its own day (`shape`: hour of the day 0-23 -> mean Mb/s
    over the last week). 1.0 when the peak is behind, when the shape is not known (fewer than 12 hours of it) or when this hour carries next to nothing (a ratio over 5 Mb/s says nothing)."""
    here = float(shape.get(hour % 24) or 0.0)

    if len(shape) < 12 or here < 10.0:
        return 1.0

    peak = max(float(shape.get((hour + i) % 24) or 0.0) for i in range(1, ahead + 1))
    return max(1.0, min(most, peak / here))


def will_fill(samples: list[tuple[float, float]], growth: float, min_n: int = CROWDED_MIN_SAMPLES, start: float = FORECAST_FROM, limit: float = FORECAST, mbps: float = CROWDED_MBPS) -> str:
    """Pure (1.69.366): the sentence that says why a server will be full at its busiest hour ahead ('' when it will not, or nothing says so). The CPU of a server that forwards tunnels grows with what it
    carries (measured: 61 % at 339 Mb/s and 73 % at 406 Mb/s on a two-core server), so its CPU now times the growth of its traffic is what it will need then."""
    if len(samples) < min_n or growth <= 1.0:
        return ""

    cpu, bw = _means(samples)
    then = cpu * growth

    if cpu >= start and bw >= mbps and then >= limit:
        return f"CPU {cpu:.0f} % now with {bw:.0f} Mb/s, and its traffic grows about {growth:.1f} times by its busiest hour ahead: about {min(100.0, then):.0f} % then"

    return ""


def day_shape(rows: list[tuple[int, float]]) -> dict[int, float]:
    """Pure (1.69.366): hour of the day (0-23, of the clock the timestamps are in) -> the mean Mb/s of the samples of that hour. `rows` are (ts, rx + tx)."""
    acc: dict[int, list[float]] = {}

    for ts, bw in rows:
        a = acc.setdefault(int(ts) % 86400 // 3600, [0.0, 0.0])
        a[0] += float(bw or 0)
        a[1] += 1

    return {h: a[0] / a[1] for h, a in acc.items() if a[1]}


def left_lately(name: str, moves: list[dict], now: int, lately: int = LEFT_FOR) -> set[int]:
    """Pure (1.69.347): the Iran servers this tunnel left in the last `lately` seconds (the moves that ran) - a move the Doctor makes by itself for quality does not take it back to one of them."""
    return {int(m["from_id"]) for m in moves if name in (m.get("tunnels") or []) and m.get("ok") is not False and m.get("from_id") is not None and now - int(m.get("at", 0)) < lately}


def may_move(name: str, moves: list[dict], now: int, max_per_day: int = MAX_PER_DAY, cooldown: int = COOLDOWN, trouble: str | None = None) -> str:
    """'' when the tunnel may move now, else the sentence that says why not (too many moves today, the cooldown). (1.69.347) A tunnel in trouble (`trouble`: the words of `trouble_of`; None = read from the
    list) has no limit of a day and no fixed cooldown: it waits `trouble_wait` of its moves of the last 24 hours."""
    mine = [m for m in moves if name in (m.get("tunnels") or []) and m.get("ok") is not False]
    today = [m for m in mine if now - int(m.get("at", 0)) < 86400]
    newest = max((int(m.get("at", 0)) for m in mine), default=0)

    if len(today) < max_per_day and not (newest and now - newest < cooldown):
        return ""

    why = in_trouble(name, now) if trouble is None else trouble

    if why:
        wait = trouble_wait(len(today)) if cooldown else 0

        if newest and now - newest < wait:
            return (f"{name} moved {(now - newest) // 60} minutes ago; {why}, so the limit of a day does not hold it, but the next move waits {span(wait)} "
                    f"({len(today)} in the last 24 hours: the wait doubles with every move, up to {span(TROUBLE_MAX)})")

        return ""

    if len(today) >= max_per_day:
        return f"{name} already moved {len(today)} times in the last 24 hours (the limit is {max_per_day})"

    last = max((int(m.get("at", 0)) for m in mine), default=0)

    if last and now - last < cooldown:
        return f"{name} moved {(now - last) // 60} minutes ago; the next move waits {cooldown // 3600} hours"

    return ""


def has_twin(name: str, names) -> bool:
    """Pure (1.69.311): True when the new tunnel of an earlier move of this tunnel still stands beside it (the old one was kept because its users did not leave, so it still holds the server's RAM): the
    same tunnel must not be moved again, the second try only builds another twin or breaks on the name. The tunnel itself does not count: a tunnel that is called <name>-mw is not its own twin."""
    return any(c in names and c != name for c in failover.twin_names(name))


def pick_busiest(tunnels: list[dict]) -> dict | None:
    """Pure: the tunnel that carries the most traffic among those that are up (the one whose move relieves the server most)."""
    up = [t for t in tunnels if t.get("state") == "up"]
    return max(up, key=lambda t: (t.get("rx") or 0) + (t.get("tx") or 0)) if up else None


def ready_to_return(entry: dict, back_since: int | None, now: int, net_level: str, back_after: int = BACK_AFTER) -> str:
    """Pure: '' when the tunnels of this ledger entry may go back to the server they left, else why not."""
    if entry.get("returned") or entry.get("reason") != "down" or entry.get("ok") is False:
        return "not a move that returns"

    if not back_since:
        return "the server is still off"

    if now - int(back_since) < back_after:
        return f"the server has been back for {(now - int(back_since)) // 60} minutes; it must stay healthy for {back_after // 60} minutes"

    if net_level in ("bad", "down"):
        return "the server's own network is still disturbed"

    return ""


def outages(moves: list[dict], origin_id, now: int, day: int = 86400, apart: int = OUTAGE_APART) -> int:
    """Pure (1.69.350): how many times this server lost its tunnels to a failover in the last 24 hours - the ledger lines of one outage (the parts that went to several servers) count once."""
    ats = sorted(int(m.get("at") or 0) for m in moves if m.get("reason") == "down" and m.get("from_id") == origin_id and now - int(m.get("at") or 0) < day)
    n, last = 0, None

    for at in ats:
        if last is None or at - last > apart:
            n += 1

        last = at

    return n


def back_wait(n: int, first: int = BACK_AFTER, most: int = BACK_MAX) -> int:
    """Pure (1.69.350): the seconds a server must have been healthy before its tunnels go back to it - ten minutes after its first outage of the day, twice as long after every further one, three hours at the most."""
    return min(most, first * 2 ** min(10, max(0, int(n) - 1)))


# ------------------------------------------------------------------ the ledger and the suggestions
def return_backoff(moves: list[dict], entry: dict, now: int, retry: int = RETURN_RETRY, tries: int = RETURN_TRIES) -> str:
    """Pure (1.69.303): '' when the tunnels of this ledger entry may be tried to return now, else why not. A return that FAILED is a ledger entry of the reason "return" with ok False that went from the server the tunnels are on
    to the server they left: the next try waits `retry`, and no more than `tries` of them in a day."""
    fails = [m for m in moves if m.get("reason") == "return" and m.get("ok") is False and m.get("from_id") == entry.get("to_id") and m.get("to_id") == entry.get("from_id")]
    last = max((int(m.get("at") or 0) for m in fails), default=0)

    if last and now - last < retry:
        return f"the last return failed {(now - last) // 60} minutes ago: the next try waits {retry // 3600} hours"

    if sum(1 for m in fails if now - int(m.get("at") or 0) < 86400) >= tries:
        return f"{tries} returns failed in the last day: the next try waits"

    return ""


def return_clash(tunnel_id: int, origin_id: int) -> str:
    """(1.69.303) '' when the ports a tunnel forwards are free of the panel's other tunnels on the server it would return to, else the sentence: the return builds the tunnel there first and the build refuses a port that is held
    (a tunnel left behind by an earlier try holds them), after nine minutes of tests."""
    with session() as db:
        t = db.get(Tunnel, tunnel_id)
        mine = {int(x) for x in (t.forwarded_ports or []) if str(x).isdigit()} if t is not None else set()
        held = [(x.name, sorted({int(p) for p in (x.forwarded_ports or []) if str(p).isdigit()} & mine)) for x in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == origin_id, Tunnel.id != tunnel_id))]

    held = [(n, p) for n, p in held if p]

    if not held:
        return ""

    return "port " + ", ".join(str(p) for _n, ps in held for p in ps) + " is held on that server by " + ", ".join(f"the tunnel {n}" for n, _ps in held) + ": the tunnel is not returned until it is free"


def apart_clash(tunnel_id: int, origin_id: int) -> str:
    """(1.69.342, the owner, 2026-12-06: "the locations that have two servers - their Iran server must be different") '' when the server a tunnel would return to carries no tunnel of ANOTHER foreign server of the same
    location (`detect.place`), else the sentence: two tunnels that left a dead server together do not both go back to it - the first one returns, the second stays where the failover put it."""
    if not detect.APART:
        return ""

    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None or t.foreign is None:
            return ""

        mine = detect.place(t.foreign.name)

        for x in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == origin_id, Tunnel.enabled.is_(True), Tunnel.foreign_server_id != t.foreign_server_id)):
            if x.foreign is not None and detect.place(x.foreign.name) == mine:
                return f"{x.name} runs on that server and {x.foreign.name} is a server of the same location as {t.foreign.name}: the servers of one location stay on different Iran servers, so the tunnel is not returned"

    return ""


def record_move(p: dict, moved: list[str], leftover: list[dict], ok: bool) -> dict:
    """Written by failover._work when a plan ran: one ledger entry per plan. A return marks the entry it undoes."""
    s = _state()
    now = int(time.time())
    e = {"id": p["id"], "at": now, "reason": p.get("reason", "down"), "why": p.get("why", ""), "tunnels": moved, "asked": [t["name"] for t in p.get("tunnels") or []],
         "from_id": p["server_id"], "from": p["server"], "from_ip": p["ip"], "to_id": (p.get("target") or {}).get("id"), "to": (p.get("target") or {}).get("name"), "to_ip": (p.get("target") or {}).get("ip"),
         "dns": len(p.get("dns") or []), "ok": ok, "returned": False, "returned_at": None, "leftover": leftover}

    if e["reason"] == "return":
        for old in s["moves"]:
            if not old.get("returned") and old.get("reason") == "down" and old.get("to_id") == p["server_id"] and set(moved) & set(old.get("tunnels") or []):
                old["tunnels"] = [n for n in old["tunnels"] if n not in moved]

                if not old["tunnels"]:
                    old["returned"], old["returned_at"] = True, now

    s["moves"].append(e)
    s["suggestions"] = [x for x in s["suggestions"] if x.get("tunnel") not in moved]
    _save(s)
    return e


def renamed(old: str, new: str) -> None:
    """(1.69.243) A tunnel got a new name (by hand, or because it moved to another Iran server): the ledger of moves and the suggestions follow it, so a return still finds the tunnel by the name the ledger holds and the rails
    (moves per day, the cooldown) go on counting it as one tunnel."""
    if not old or not new or old == new:
        return

    s = _state()
    changed = False

    for e in s["moves"]:
        for key in ("tunnels", "asked"):
            if old in (e.get(key) or []):
                e[key] = [new if n == old else n for n in e[key]]
                changed = True

    for x in s["suggestions"]:
        if x.get("tunnel") == old:
            x["tunnel"] = new
            changed = True

    if changed:
        _save(s)


def suggest(kind: str, tunnel_id: int, tunnel: str, from_id: int, from_name: str, to_id: int | None, to_name: str, why: str, extra: dict | None = None) -> dict:
    """A move the Doctor would make in mode "move": written down for the operator (one per tunnel, the newest wins). kind "type" (1.69.14): not a move - a change of the tunnel's type (`from`: the running type,
    `to`: the type the Doctor's memory has seen give clearly more on this pair; `extra`: now_kind, to_kind, now_mbps, memory_mbps)."""
    s = _state()
    s["suggestions"] = [x for x in s["suggestions"] if x.get("tunnel") != tunnel]
    e = {"id": f"s-{int(time.time())}-{tunnel_id}", "at": int(time.time()), "kind": kind, "tunnel_id": tunnel_id, "tunnel": tunnel, "from_id": from_id, "from": from_name, "to_id": to_id, "to": to_name, "why": why, **(extra or {})}
    s["suggestions"].append(e)
    _save(s)
    return e


def dismiss_suggestion(sid: str) -> None:
    s = _state()
    s["suggestions"] = [x for x in s["suggestions"] if x.get("id") != sid]
    _save(s)


# ------------------------------------------------------------------ moving one tunnel (a suggestion applied, a resource move, a return, the Move button)
def _run_move(aid: int, tunnel_id: int, target_id: int, reason: str, why: str, prefer: str = "") -> None:
    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None:
            raise ValueError("the tunnel is not in the list any more")

        src_id, name = t.iran_server_id, t.name

    if reason == "return":
        _purge_leftovers(aid, target_id, name)

    p = failover._make_plan(src_id, {tunnel_id}, reason, target_id=target_id)
    p["id"] = f"{reason}-{src_id}-{int(time.time())}"

    if why:
        p["why"] = why

    if prefer:
        p["prefer"] = {tunnel_id: prefer}                                  # (a move for quality: the type that was speed-tested on the new pair is the one that is built)

    if not p["target"]:
        autopilot._say(aid, "No target: " + ("; ".join(p["problems"]) or "the Iran server cannot carry this tunnel"), done=True, ok=False)
        return

    if reason != "return":          # (1.69.307: before anything is built, the ports of the tunnel are read from the target server itself - a program of another tunnel may listen on one and the panel's own record may not say so; the Return puts a tunnel back where it was and the build tells the truth)
        bad = failover.plan_ports_problem(p, target_id)

        if bad:
            autopilot._say(aid, f"Not moved: {p['target']['name']} cannot take {name} now - {bad}. Nothing was built, {name} stays where it is.", done=True, ok=False)
            return

    if p["pulled"]:
        autopilot._say(aid, "Also moved, so that the DNS stays consistent: " + ", ".join(p["pulled"]))

    failover._work(aid, p)


def move_now(tunnel_id: int, iran_id: int, reason: str = "manual", why: str = "", rails: bool = True, prefer: str = "") -> int:
    """Start the move of one tunnel to this Iran server (the DNS records that serve only it follow). Returns the story id. `rails`: the limits of the automatic moves (how many a day,
    the cooldown) apply to every reason but "manual"; the Return button passes rails=False, because it is the operator asking (found by the real test: it was refused for two hours)."""
    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None:
            raise ValueError("tunnel not found")

        if is_protected(t):          # (1.69.221: not by a suggestion, not by the owner's click, not for quality - the owner turns the protection off first)
            raise ValueError(f"{t.name} is protected: it is never moved. Turn the protection off in the tunnel's menu first")

        if t.iran_server_id == iran_id:
            raise ValueError("choose another Iran server")

        tgt = db.get(Server, iran_id)

        if tgt is None or tgt.role != "iran" or not tgt.enabled or tgt.online is False:
            raise ValueError("the target must be an Iran server that is on")

        name, src, tname = t.name, t.iran_server_id, tgt.name

    if not folders.same_pool(src, iran_id):          # (1.69.286: a tunnel never leaves its Servers folder by a move the panel makes)
        raise ValueError(f"{tname} is in another Servers folder than {name}: a tunnel is moved only inside its folder")

    if reason == "quality":          # (1.69.396) a chronic or slow tunnel is moved for its users: not while they have been fine for three hours
        from . import userq

        fine = userq.users_fine(tunnel_id, minutes=180)

        if fine:
            raise ValueError(f"{name}: {fine}: a tunnel whose users are fine is not moved")

    if reason != "manual" and rails:
        block = may_move(name, _state()["moves"], int(time.time()))

        if block:
            raise ValueError(block)

    return autopilot._start(f"move {name}", _run_move, tunnel_id, iran_id, reason, why, prefer, action="move", source="manual" if reason == "manual" else "auto")


def apply_suggestion(sid: str) -> int:
    s = _state()
    e = next((x for x in s["suggestions"] if x.get("id") == sid), None)

    if e is None:
        raise ValueError("this suggestion is gone")

    if e.get("kind") == "type":
        return retype_now(int(e["tunnel_id"]), str(e.get("to_kind") or ""), str(e.get("now_kind") or ""), e.get("why", ""))

    if not e.get("to_id"):
        raise ValueError("no Iran server was found for it: choose one with “Move to another Iran server”")

    return move_now(int(e["tunnel_id"]), int(e["to_id"]), "manual", e.get("why", ""))


# ------------------------------------------------------------------ a change of the tunnel's type (a "type" suggestion applied)
def _run_retype(aid: int, tunnel_id: int, kind: str, was: str, why: str, auto: bool = False, revert: bool = False, before_override: float | None = None, lossy: dict | None = None) -> None:
    """The tunnel is built again as `kind` (same name, same ports), the old type is put back when the new one does not build; then it is measured again, and what it gave is told next to what it gave before."""
    from ..ssh import SSHError
    from . import bandwidth, knowledge, retypewatch

    snap = autopilot._snapshot(tunnel_id)
    cur = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])
    say = lambda line, **kw: autopilot._say(aid, line, **kw)

    if not kind or not license.tunnel_kind_allowed(kind):
        raise ValueError(f"{kind or 'this type'} is not allowed here (the licence)")

    if cur == kind:
        say(f"{snap['name']} runs as {kind} already: nothing to change.", done=True, ok=True)
        return

    if was and cur != was:
        raise ValueError(f"{snap['name']} runs as {cur} now, not as {was}: the suggestion is out of date")

    if auto and not revert:          # (1.69.396) the Doctor's own idea (a faster type, a steadier one, a duel it won): not while the users are fine. The way back to the old type (`revert`) is not held
        from . import duel, userq

        fine = userq.users_fine(tunnel_id)

        # (1.69.397, the owner, 2026-12-24: "when there is a better type it MUST take its place - but without a cut: the customer must feel nothing") A better type is taken for a tunnel whose users are fine too,
        # but only in the quiet hours (01:00-07:00 Tehran, the duel's own): the change is the swap beside the tunnel - new connections ride the new type at once, the old tunnel is removed only when the
        # connections that are open on it have ended - and at night the fewest are open. A tunnel whose users are NOT fine is changed at any hour, as always.
        if fine and not duel.in_quiet_hours(time.time(), duel._tz()):
            say(f"{snap['name']}: {fine}. The change to {kind} ({why[:160]}) waits for the quiet hours ({duel.QUIET_HOURS[0]:02d}:00-{duel.QUIET_HOURS[1]:02d}:00 Tehran): a better type is taken while the fewest "
                "users are on the tunnel, beside it and without a cut.", done=True, ok=True)
            return

    before = float(((snap["record"].get("bw") or {}).get("down")) or 0) if before_override is None else float(before_override)          # (1.69.290: the caller says what the speed bar is - 0 for a tunnel that is changed because its type is UNSTEADY, not because it is slow)

    if auto:                                                                  # (1.69.78: the Doctor's own change never cuts the users - the new type is built BESIDE the old one, the users go over, the old one is removed last: services/swap.py)
        from . import swap

        swap.beside(aid, snap, kind, why, before, revert, lossy=lossy)          # (1.69.310: `lossy` - the tunnel loses packets: the new one is judged by its own delay and loss)
        return

    say(f"{snap['name']}: changing the type {cur} → {kind}. {why}")

    if not autopilot._probe_links(aid, snap, [kind]):
        say(f"The link of {kind} does not pass between {snap['iran_name']} and {snap['foreign_name']}: nothing is built, {snap['name']} is not touched.", done=True, ok=False)
        return

    started = int(time.time())
    pre = retypewatch.snapshot(tunnel_id, started)

    if not autopilot._replace(aid, tunnel_id, snap["iran_id"], snap["foreign_id"], kind, "The Doctor suggested it and you asked for it.", snap=snap):
        say(f"The build of {kind} failed; {cur} was put back.", done=True, ok=False)
        return

    retypewatch.begin(snap["name"], cur, kind, pre)          # (1.69.220: the users are watched after a change the owner asked for, too)
    autopilot.taught(snap, kind, started)                             # (a change the owner asked for while the tunnel had dropped is kept in the Doctor's memory, like its own swap)

    after, down = "", None

    try:
        bw, _ = bandwidth.measure(tunnel_id)
        down = float(bw.get("down") or 0)
        after = f" It gives {bw.get('down')} Mb/s in the Doctor's test now (before: {before:g})."
    except (ValueError, RuntimeError, SSHError, OSError) as ex:
        after = f" It could not be measured just now ({str(ex)[:80]}): the Doctor measures it in a few minutes."

    if down is not None:                                              # what it gave is kept in the Doctor's memory of the pair, so the next choice stands on today's number
        try:
            knowledge.record(snap["iran_id"], snap["foreign_id"], {"kind": kind, "ok": True, "works": True, "down_mbps": down}, "full")
        except Exception:
            log.exception("the speed of %s could not be kept", kind)

    who = "by your click on the Doctor's suggestion"

    with session() as db:
        emit(db, "ok", "tunnels", f"Tunnel {snap['name']} is now {kind} (it was {cur}): changed {who}.{after}", snap["name"])

    s = _state()
    s["suggestions"] = [x for x in s["suggestions"] if x.get("tunnel") != snap["name"]]
    _save(s)
    say(f"{snap['name']} runs as {kind} now.{after}", done=True, ok=True)


def retype_now(tunnel_id: int, kind: str, was: str = "", why: str = "", auto: bool = False) -> int:
    """Start the change of a tunnel's type as an action (the story is followed by its id). `was`: the type the suggestion was written for - if the tunnel runs another type by now, nothing is changed."""
    with session() as db:
        t = db.get(Tunnel, tunnel_id)

        if t is None:
            raise ValueError("tunnel not found")

        if is_protected(t):          # (1.69.221: the button, a suggestion and the phone assistant are told at once - the swap itself refuses too)
            raise ValueError(f"{t.name} is protected: its type is not changed. Turn the protection off in the tunnel's menu first")

        name = t.name

    return autopilot._start(name, _run_retype, tunnel_id, kind, was, why, auto, source="manual")          # (`auto`: the change goes BESIDE the old type, no cut - what the "Make main" button of a standby asks for)


def return_now(move_id: str) -> int:
    """The Return button of the ledger: the tunnels of this move go back to the server they left (now, whatever the clock says)."""
    s = _state()
    e = next((x for x in s["moves"] if x.get("id") == move_id), None)

    if e is None or e.get("returned"):
        raise ValueError("nothing to return for this entry")

    names = list(e.get("tunnels") or [])

    with session() as db:
        rows = [(t.id, t.name) for t in db.scalars(select(Tunnel).where(Tunnel.name.in_(names), Tunnel.iran_server_id == e.get("to_id")))]

    if not rows:
        raise ValueError("these tunnels are no longer on the server they were moved to")

    tid = rows[0][0]
    clash = return_clash(tid, int(e["from_id"]))

    if clash:
        raise ValueError(clash)

    return move_now(tid, int(e["from_id"]), "return", f"back to {e['from']} as asked", rails=False)


def _purge_leftovers(aid: int, server_id: int, name: str) -> None:
    """The files of a tunnel that was moved away while its Iran server was off are still on that server: removed before the tunnel is built there again."""
    from ..ssh import Node, SSHError, run_action

    s = _state()
    changed = False

    for e in s["moves"]:
        for lo in list(e.get("leftover") or []):
            if lo.get("server_id") != server_id or lo.get("name") != name:
                continue

            with session() as db:
                srv = db.get(Server, server_id)

                if srv is None:
                    continue

                node = Node(srv.host, srv.ssh_user, srv.ssh_port)

            try:
                if lo.get("other"):
                    run_action(node, "other_remove", {"NAME": lo["slug"], "KIND": lo.get("type", ""), "PORT": str(lo.get("port", 0)), "PROTO": lo.get("proto", "tcp")}, timeout=90)
                else:
                    run_action(node, "remove_tunnel_files", {"NAME": lo["slug"], "PORT": str(lo.get("port", 0)), "TRANSPORT": lo.get("transport", "tcpmux")}, timeout=90)

                autopilot._say(aid, f"{srv.name}: the leftover units of {name} were removed.")
            except (SSHError, ValueError) as ex:
                autopilot._say(aid, f"{srv.name}: the leftover units of {name} could not be removed ({str(ex)[:100]}); the build will say if a port is held.")

            e["leftover"] = [x for x in e["leftover"] if x is not lo]
            changed = True

    if changed:
        _save(s)


# ------------------------------------------------------------------ the job
def _track_back(s: dict, now: int) -> bool:
    """Who is on since when: the clock of a server that came back starts when it is first seen on, and is forgotten when it goes off."""
    with session() as db:
        on = {str(x.id) for x in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True), Server.online.is_(True))) if not failover.is_cut(x) and not failover.is_netcut(x)}          # (a server that is on but cut from abroad, or cut off in itself, is not back)

    changed = False

    for sid in list(s["back"]):
        if sid not in on:
            s["back"].pop(sid)
            changed = True

    for sid in on:
        if sid not in s["back"]:
            s["back"][sid] = now
            changed = True

    return changed


def saturated_servers(now: int | None = None) -> list[dict]:
    now = now or int(time.time())
    out = []

    from . import farstandby

    guests = farstandby.hosts_now(now)          # (1.69.375) the servers that carry the users of ANOTHER server's cut tunnel through a far standby: that load is not their own - they are moved from only when really full

    with session() as db:
        for srv in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True), Server.online.is_(True))):
            got = list(db.scalars(select(ServerSample).where(ServerSample.server_id == srv.id, ServerSample.ts >= now - CROWDED_FOR)))
            rows = [(float(x.cpu or 0), float(x.ram or 0)) for x in got if x.ts >= now - SATURATED_FOR]
            why, kind = is_saturated(rows), "full"

            if not why and srv.id not in guests:          # (1.69.366: before it is full - crowded on average, or on its way to full at the busiest hour ahead)
                load = [(float(x.cpu or 0), float(x.rx_mbps or 0) + float(x.tx_mbps or 0)) for x in got]
                why, kind = is_crowded(load), "crowded"

                if not why and len(load) >= CROWDED_MIN_SAMPLES and _means(load)[0] >= FORECAST_FROM and _means(load)[1] >= CROWDED_MBPS:          # (the week of samples is read only for a server that is half full already)
                    week = db.execute(select(ServerSample.ts, ServerSample.rx_mbps, ServerSample.tx_mbps).where(ServerSample.server_id == srv.id, ServerSample.ts >= now - FORECAST_DAYS * 86400)).all()
                    why, kind = will_fill(load, growth_ahead(day_shape([(t, float(r or 0) + float(x or 0)) for t, r, x in week]), now % 86400 // 3600)), "forecast"

            if why:
                out.append({"id": srv.id, "name": srv.name, "why": why, "kind": kind})

    return out


def _tunnels_on(server_id: int) -> list[dict]:
    with session() as db:
        return [{"id": t.id, "name": t.name, "state": t.state, "rx": t.rx_mbps, "tx": t.tx_mbps, "foreign_id": t.foreign_server_id, "ports": (t.record or {}).get("port_mapping") or ",".join(str(p) for p in (t.forwarded_ports or []))}
                for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == server_id, Tunnel.enabled.is_(True)))]


def _all_names() -> set[str]:
    with session() as db:
        return {str(n) for n in db.scalars(select(Tunnel.name))}


def _mark_res(server_id: int, now: int) -> None:
    s = _state()                      # read again: suggest() or the story of the move may have written in between
    s["res_at"][str(server_id)] = now
    _save(s)


def resources() -> None:
    """Every 5 minutes: an exhausted Iran server gives its busiest tunnel to a server with room (mode move), or the move is suggested (mode fix)."""
    m = mode()

    if m == "off" or get_settings().read_only or autopilot.quiet_now():          # (1.69.230: an exhausted server is relieved after the failover, not in the middle of it)
        return

    now = int(time.time())
    sat = saturated_servers(now)

    if not sat:
        return

    s = _state()
    sat_ids = {x["id"] for x in sat}

    for srv in sat:
        early = srv.get("kind") in ("crowded", "forecast")          # (1.69.366: not full yet - the move is made ahead of it)

        if now - int(s["res_at"].get(str(srv["id"]), 0)) < (FORECAST_GAP if srv.get("kind") == "forecast" else RESOURCE_GAP):
            continue

        names = _all_names()
        pool = []

        for t in _tunnels_on(srv["id"]):
            if has_twin(t["name"], names):          # (1.69.311: the new tunnel of its last move still stands beside it: the next busiest goes instead)
                log.info("resource move of %s skipped: the new tunnel of an earlier move still stands beside it", t["name"])
                continue

            pool.append(t)

        busiest = pick_busiest(pool)

        if busiest is None:
            continue

        block = may_move(busiest["name"], s["moves"], now)

        if block:
            log.info("resource move of %s skipped: %s", busiest["name"], block)
            continue

        try:
            ranking = folders.in_pool(detect.auto_iran(busiest["foreign_id"], busiest["ports"]), srv["id"])          # (1.69.286: the tunnels of a Servers folder go to a server of that folder only - never onto the separate folder of someone else's servers)
        except (ValueError, RuntimeError) as e:
            log.warning("resource move: no ranking for %s: %s", busiest["name"], e)
            continue

        target = next((r for r in ranking if r.get("score", 0) > 0 and r["id"] != srv["id"] and r["id"] not in sat_ids and r.get("resources", 0) >= TARGET_MIN_RESOURCES and r.get("quality", 0) >= TARGET_MIN_QUALITY and not r.get("twin")), None)          # (`twin`, 1.69.342: never onto the Iran server of another server of the same location)
        why = f"{srv['name']}: {srv['why']}; {busiest['name']} is its busiest tunnel"

        if target is None:
            suggest("resources", busiest["id"], busiest["name"], srv["id"], srv["name"], None, "", why + " - no other Iran server has room and a good route right now")
            _mark_res(srv["id"], now)
            continue

        if m == "fix" or not can_move():
            suggest("resources", busiest["id"], busiest["name"], srv["id"], srv["name"], target["id"], target["name"], why + f"; {target['name']} has room ({target.get('reason', '')})")
            _mark_res(srv["id"], now)
            continue

        try:
            move_now(busiest["id"], target["id"], "resources", why + f" → {target['name']} ({target.get('reason', '')})")
            _mark_res(srv["id"], now)

            with session() as db:
                if early:
                    emit(db, "warn", "actions", f"Doctor: {srv['name']} is filling up ({srv['why']}); {busiest['name']} moves to {target['name']} before it is full.", srv["name"])
                else:
                    emit(db, "warn", "actions", f"Doctor: {srv['name']} is exhausted ({srv['why']}); {busiest['name']} moves to {target['name']}.", srv["name"])

            return                                          # one move at a time
        except ValueError as e:
            log.info("resource move of %s refused: %s", busiest["name"], e)


def returns() -> None:
    """Every 5 minutes: the tunnels that left a server because it was off go back once it has been healthy for `back_wait` (ten minutes; longer for a server that went off several times today). (1.69.350) One return
    for each server that came back is started in a look, RETURN_BATCH at the most; the tunnel is built there first as the type it runs as now, the DNS follows, the old one goes when its users have left."""
    if not can_move() or autopilot.quiet_now():          # (1.69.230: the tunnels go back to a server that came back only when no failover is going on)
        return

    now = int(time.time())
    s = _state()
    levels = {x["name"]: x.get("level", "unknown") for x in netwatch.report().get("iran", [])}
    started: set[int] = set()                               # (1.69.350) the servers a return was started to in this look

    for e in s["moves"]:
        with session() as db:
            origin = db.get(Server, int(e.get("from_id") or 0))

        if origin is None or not origin.enabled or origin.online is not True or origin.id in started:
            continue

        block = ready_to_return(e, s["back"].get(str(origin.id)), now, levels.get(origin.name, "unknown"), back_after=back_wait(outages(s["moves"], origin.id, now)))

        if block:
            continue

        with session() as db:
            rows = [(t.id, t.name) for t in db.scalars(select(Tunnel).where(Tunnel.name.in_(e.get("tunnels") or []), Tunnel.iran_server_id == e.get("to_id")))]

        if not rows:
            e["returned"], e["returned_at"] = True, now        # nothing of it is where it was put: nothing to bring back
            _save(s)
            continue

        free = [r for r in rows if not apart_clash(r[0], origin.id)]          # (1.69.342: a tunnel whose twin is on that server already stays where it is)

        if not free:
            said = apart_clash(rows[0][0], origin.id)

            if e.get("return_note") != said:
                e["return_note"] = said
                _save(s)
                log.info("return of %s is not tried: %s", rows[0][1], said)

            continue

        tid, name = free[0]
        block = may_move(name, s["moves"], now, cooldown=0, trouble="it goes back to its own server")          # (the time of health is the wait - `back_wait`, which doubles for a server that keeps going off: neither the two hours between two moves of a tunnel nor its three moves a day hold the way home)

        if block:
            continue

        if return_backoff(s["moves"], e, now):
            continue

        clash = return_clash(tid, origin.id)

        if clash:
            if e.get("return_note") != clash:
                e["return_note"] = clash
                _save(s)
                log.info("return of %s is not tried: %s", name, clash)

            continue

        try:
            move_now(tid, origin.id, "return", f"{origin.name} has been back and healthy for {(now - int(s['back'][str(origin.id)])) // 60} minutes", rails=False)
        except ValueError as ex:
            log.info("return of %s refused: %s", name, ex)

        started.add(origin.id)                              # (one tunnel for a server in a look: the next one of that server goes with the next look)

        if len(started) >= RETURN_BATCH:
            return


def run() -> None:
    """The job (every minute): the suggestions whose problem is over are withdrawn, the clock of the servers that came back, the dead servers (mode move), and - every five minutes - the exhausted servers and the returns."""
    try:
        refresh_suggestions()
    except Exception:       # (a job that must go on: the rest below does not depend on it)
        log.exception("doctor: suggestions")

    try:
        from . import capacity

        capacity.check()                  # (the capacity that is filling is told in every mode; the Doctor acts on it in fix and move)
    except Exception:
        log.exception("doctor: capacity")

    if mode() == "off":
        return

    s = _state()

    if _track_back(s, int(time.time())):
        _save(s)

    if can_move():
        failover.check()

    if time.time() - _SLOW[0] < 290:
        return

    _SLOW[0] = time.time()

    try:
        resources()
    except Exception:
        log.exception("doctor: resources")

    try:
        returns()
    except Exception:
        log.exception("doctor: returns")


def plan_preview(server_id: int) -> dict:
    """What a failover of this Iran server would do right now (nothing is changed)."""
    return failover.plan_for(server_id)
