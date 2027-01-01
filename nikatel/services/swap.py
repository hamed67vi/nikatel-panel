"""MAKE BEFORE BREAK: the automatic change of a tunnel's type without a cut (the owner, 2026-10-21: "make the tunnels steady fast, WITHOUT the customer noticing").

Until 1.69.77 the Doctor changed the type of a dropped or very slow tunnel by REMOVING it and building it again (`autopilot._replace`): the users were cut for a minute or two. Now the new type is built BESIDE the old
one, as the warm standby of the tunnel (`standby.py`), and the old tunnel is removed only when the new one has shown that it carries:

  1. the standby of the new type is built on the shifted ports (an older standby of another type is a spare that carries nobody: it is built again) - the tunnel keeps carrying its users meanwhile;
  2. the new tunnel is measured by a speed test through ITSELF (`bandwidth.measure`): it must give clearly more than the dropped tunnel gives now (`confirm_ok`);
  3. the users' NEW connections are handed to it (`standby.handover`, a NAT redirect, about two seconds; the open ones stay on the old tunnel) and it is watched for a minute and a half: up, little loss,
     data flowing (`carry_verdict`). If it is worse, the new connections go back (`standby.give_back`) and the old tunnel was never touched;
  4. the old tunnel is waited for until its open connections have ended (`autopilot._wait_quiet`, however bad its line is - nobody is cut), and only then removed and built again as the new type, while the users
     stand on the standby (when that build fails the old type is built again, as `autopilot._replace` does - nobody is cut either);
  5. the new connections go back to the rebuilt tunnel (the way back of the standby); the connections that are left on the standby end there.

At every step the users stand on a tunnel that works. Whatever ends the story - a refusal, a crash - the new connections are given back (`finally`). When the swap cannot even start (no port to hand over, a busy
server, the licence, the tunnel not up) the Doctor does NOT cut the users by itself: the change is a SUGGESTION on the Doctor page (one click = the old way, with its cut).

The rails of every automatic change stay: once in 24 hours per tunnel (`doctor.mark_retyped`, counted when the users are first touched), only the modes fix and move, and only a type whose steadiness is proven
(the callers' rule: `knowledge.STEADY_MIN_TESTS` tests, `STEADY_OK`).

A BUSY tunnel that loses packets (1.69.283, the owner, 2026-11-16, «راه a»): the smart repair used to swap such a tunnel only at a quiet moment (under 1.5 Mb/s), which a tunnel with users never reaches - 11 of the 39
lossy repairs of 21 days found a clearly better type and could do nothing with it. It now calls `beside(..., lossy={...})` first (`autopilot._lossy_beside`): the same story, but the new tunnel must prove itself by ITS OWN delay and loss
(`confirm_lossy`) before anyone is sent to it, and a tunnel that is only degraded may start. What came of it is returned (`DONE` ... `KEPT`), so the repair knows whether the old way (a cut at a quiet moment) is still its to take
(only after `CANNOT`: nothing was built or moved)."""
from __future__ import annotations

import time

from sqlalchemy import select

from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Tunnel, is_protected
from ..ssh import SSHError
from .events import emit

log = get_logger("swap")
BUILD_WAIT = 900                # the standby of the new type must be up within this long (seconds)
POLL = 10                       # seconds between two looks while it is built
SETTLE = 90                     # the new tunnel is watched this long after the users' new connections came to it ...
SETTLE_STEP = 15                # ... one look this often
CARRY_MBPS = 0.05               # the users' data through the new tunnel (both ways together) counts as "carries" from this
BAD_LOSS = 5.0                  # % of the packets the new tunnel may lose while it carries the users
CONFIRM_GAIN = 1.5              # the speed test through the new tunnel must give this many times what the dropped tunnel gives now ...
DRAIN_LIMIT = 1800              # ... the old tunnel is waited for this long (seconds) until its open connections have ended
RETRY_GAP = 3 * 3600            # a swap that did not finish is not started again for the same tunnel before this
LOSSY_DRAIN_LIMIT = 3600        # a LOSSY tunnel (1.69.283) is waited for this long: its new connections already run on the clean line, so waiting costs the users nothing
LOSSY_SPEED_KEEP = 0.5          # a clean line must still give this share of what the lossy tunnel gave in its last speed test (a clean line that crawls is no cure)
MAX_AT_ONCE = 2                 # swaps beside a tunnel going on at the same time (1.69.283): each one builds a second tunnel and holds one of the Doctor's repair places for up to an hour or two
_TRIED: dict[str, int] = {}     # tunnel name -> when a swap of it was last started
_TRIES: dict[str, list[int]] = {}   # (1.69.347) tunnel name -> when swaps of it were started in the last 24 hours


def retry_gap(name: str, now: int) -> int:
    """(1.69.347) How long the next swap of a tunnel waits after one that was started: RETRY_GAP for a healthy tunnel; a tunnel in trouble (`doctor.in_trouble`) is tried again after 20 minutes, then 40, 80, 160 and
    three hours from the fifth try of the last 24 hours on (`doctor.trouble_wait`) - sooner than before, and never in a loop."""
    from . import doctor

    if not doctor.in_trouble(name, now):
        return RETRY_GAP

    return doctor.trouble_wait(max(1, len([x for x in _TRIES.get(name, []) if now - x < doctor.TROUBLE_DAY])))
_RUNNING: set[str] = set()      # the tunnels a swap beside is going on for now
REFUSED_KEEP = 3 * 3600         # (1.69.450) a type that was built beside a tunnel and refused is remembered this long
_REFUSED: dict[tuple[str, int], dict[str, list[int]]] = {}   # (tunnel name, Iran server id) -> {type: when a swap to it ended without the users on it}


def refused(name: str, iran_id: int, now: int) -> dict[str, int]:
    """(1.69.450) {type: how often} of the types that were built beside this tunnel on this Iran server in the last REFUSED_KEEP seconds and refused (worse through themselves, or the users had to go back)."""
    out = {k: len([x for x in at if now - x < REFUSED_KEEP]) for k, at in _REFUSED.get((name, int(iran_id)), {}).items()}
    return {k: n for k, n in out.items() if n}


def _note_result(name: str, iran_id: int, kind: str, res: str, now: int) -> None:
    """Keep what became of a swap for `refused`: a refused type is counted, a swap that was done clears the list of the tunnel."""
    key = (name, int(iran_id))

    if res == DONE:
        _REFUSED.pop(key, None)
    elif res in (REJECTED, ROLLED_BACK):
        mine = _REFUSED.setdefault(key, {})
        mine[kind] = [x for x in mine.get(kind, []) if now - x < REFUSED_KEEP] + [now]

# what became of a swap (`beside` returns one of these; the callers of the drop swap ignore it, the repair of a LOSSY tunnel reads it)
DONE = "done"                   # the tunnel runs as the new type, nobody was cut
CANNOT = "cannot"               # it could not even start (no port to hand over, a busy server, the tunnel's own type ...): nothing was built or moved, the old way (a cut at a quiet moment) is still the repair's to take
HOLD = "hold"                   # it was not started ON PURPOSE (protected, read-only, tried a short while ago, the users already stand on the standby, the link does not pass): the tunnel stays as it is
REJECTED = "rejected"           # the new type was built beside and tested through itself, and it was not clearly better (or could not be built or measured): no user was sent to it
ROLLED_BACK = "rolled_back"     # the users' new connections went over and it carried them badly: they went back, the old tunnel was never touched
KEPT = "kept"                   # the new type carried, but the old tunnel was not replaced (its connections did not end in time, or the build failed): the connections went back, nobody was cut


def at_once() -> int:
    """How many swaps beside a tunnel are going on now."""
    return len(_RUNNING)


# ------------------------------------------------------------------ pure decisions
def confirm_lossy(q: dict | None, down: float | None, before: float | None, current_score: float | None) -> str:
    """'' when the new tunnel, measured through ITSELF, is clearly better than the tunnel that loses packets; else the sentence that says why not (1.69.283, the owner, 2026-11-16: «راه a»). The same bars the candidate had to pass
    in the test beside the tunnel (`autopilot.choose_better`) - it loses under LOSSY_CLEAN % and its line scores BETTER_BY points more by delay and loss, than the tunnel does now - but now they are asked of the REAL new tunnel,
    on the shifted ports, before any user is sent to it; and a speed test through it must give at least what keeps the users' speed (the lossy tunnel's last speed test, LOSSY_SPEED_KEEP of it, never under the lowest line).
    `q`: what `tunnel_test.quality` read of the new tunnel (latency, jitter, loss); `current_score`: the score of the lossy tunnel by delay and loss (None = not known: the loss bar alone)."""
    from . import autopilot, knowledge, tunnel_test

    if not q or q.get("latency_ms") is None or q.get("loss_pct") is None:
        return "its delay and loss could not be measured through the new tunnel"

    loss = float(q["loss_pct"])

    if loss >= autopilot.LOSSY_CLEAN:
        return f"it loses {loss:g} % of the packets itself (a change needs under {autopilot.LOSSY_CLEAN:g} %)"

    score = tunnel_test.score(q.get("latency_ms"), q.get("jitter_ms"), loss, None)

    if current_score is not None and score < float(current_score) + autopilot.BETTER_BY:
        return f"its line scores {score}/100 by delay and loss, not {autopilot.BETTER_BY} points more than the {float(current_score):g} of the tunnel now"

    if down is None:
        return "the speed test through the new tunnel gave no number"

    need = max(float(knowledge.FASTER_MIN_MBPS), LOSSY_SPEED_KEEP * float(before or 0))
    return "" if float(down) >= need else f"it gave {float(down):.0f} Mb/s in the speed test through itself, less than the {need:.0f} Mb/s that keep the users' speed"


def confirm_ok(down: float | None, before: float | None) -> str:
    """'' when the speed test through the new tunnel backs the change, else the sentence that says why not. `before`: what the dropped tunnel gives now (Mb/s). The new one must give CONFIRM_GAIN times that and at
    least `knowledge.FASTER_MIN_MBPS`."""
    from . import knowledge

    if down is None:
        return "the speed test through the new tunnel gave no number"

    need = max(float(knowledge.FASTER_MIN_MBPS), CONFIRM_GAIN * float(before or 0))
    return "" if float(down) >= need else f"it gave {float(down):.0f} Mb/s in the speed test through itself, less than the {need:.0f} Mb/s that make a change worth it"


def carry_verdict(samples: list[dict]) -> tuple[str, str]:
    """('carries' | 'idle' | 'bad', the sentence) from the looks at the new tunnel after the users' new connections came to it; `samples`: [{"state", "rx", "tx", "loss"}] in time order. 'bad': the last look found it
    not up, or it lost more than BAD_LOSS % of the packets (the mean of the last three looks that knew). 'carries': data flowed through it. 'idle': nothing flowed (nobody used it, or its counters are not
    readable) - the speed test through the tunnel itself is then what backs it."""
    if not samples:
        return "idle", "no look was made"

    last = samples[-1]

    if last.get("state") != "up":
        return "bad", f"it is {last.get('state') or 'not up'}"

    losses = [float(s["loss"]) for s in samples if s.get("loss") is not None][-3:]

    if losses and sum(losses) / len(losses) > BAD_LOSS:
        return "bad", f"it loses {sum(losses) / len(losses):.0f} % of the packets"

    flow = max((float(s.get("rx") or 0) + float(s.get("tx") or 0)) for s in samples)

    if flow >= CARRY_MBPS:
        return "carries", f"the users' data flows through it ({flow:.1f} Mb/s)"

    return "idle", "no user data flowed through it in this time"


# ------------------------------------------------------------------ the pieces
def _sample(sb_id: int) -> dict:
    """One fresh look at the standby (its row after a check)."""
    from . import tunnels

    try:
        tunnels.check_tunnel(sb_id)
    except (ValueError, RuntimeError, SSHError, OSError) as e:
        log.info("swap: the look at the new tunnel failed: %s", str(e)[:100])

    with session() as db:
        t = db.get(Tunnel, sb_id)

        if t is None:
            return {"state": "gone"}

        return {"state": t.state, "rx": t.rx_mbps, "tx": t.tx_mbps, "loss": (t.detail or {}).get("loss_pct")}


def _settle(sb_id: int) -> tuple[str, str]:
    samples: list[dict] = []

    for _ in range(max(1, SETTLE // max(1, SETTLE_STEP))):
        time.sleep(SETTLE_STEP)
        samples.append(_sample(sb_id))
        verdict = carry_verdict(samples)

        if verdict[0] == "bad" or (verdict[0] == "carries" and len(samples) >= 2):
            return verdict

    return carry_verdict(samples)


def _await_ready(name: str, kind: str, limit: float = BUILD_WAIT) -> tuple[dict | None, str]:
    """(the standby once it is `kind` and up, '') or (None, why not). Waits for the build that the swap (or the standby job, which obeys `standby.want`) started."""
    from . import standby, tunnels

    end = time.time() + limit

    while True:
        building = name in standby._BUILDS
        s = standby._view(name)["s"]

        if s is not None and s["kind"] == kind and not s["stale"]:
            if s["state"] != "up" and not building:
                try:
                    tunnels.check_tunnel(s["id"])
                except (ValueError, RuntimeError, SSHError, OSError):
                    pass

                s = standby._view(name)["s"] or s

            if s["state"] == "up":
                return s, ""

        elif not building and s is None:
            return None, str(standby._failed(name).get("why") or "the build did not finish")

        if time.time() > end:
            return None, f"it was not up after {int(limit) // 60} minutes"

        time.sleep(POLL)


def _wait_standby_quiet(name: str) -> None:
    """The standby the swap borrowed (the owner had switched the standby off for this tunnel) goes away only when the connections that stayed on it have ended."""
    from . import autopilot, standby

    end = time.time() + DRAIN_LIMIT

    while time.time() < end:
        s = standby._view(name)["s"]

        if s is None:
            return

        x = _sample(s["id"])

        if autopilot.quiet_ok(x.get("rx"), x.get("tx"), None):
            return

        time.sleep(POLL)


def _suggest(say, snap: dict, cur: str, kind: str, reason: str, lossy: dict | None = None, hold: bool = False) -> str:
    """The swap cannot be made beside the tunnel: it is NOT done and NOT suggested (the owner, 2026-10-22: "no more suggestions - when it sees a steady tunnel with better quality it does it by itself"). A change the old way would
    cut the users, so the Doctor leaves the tunnel as it is and looks again at its next round. (The name is old: nothing is suggested now.) Returns CANNOT, or HOLD when it was held back on purpose (`hold`).
    The repair of a LOSSY tunnel (`lossy`) has the old way as its own next step (a cut at a quiet moment): its story only says why nothing was built beside."""
    if lossy is None:
        say(f"{snap['name']} is NOT changed to {kind} by itself: {reason}. A change would cut the users, so the Doctor leaves it as it is and looks again later; it suggests nothing.", done=True, ok=True)
    else:
        say(f"{snap['name']}: {kind} is not built beside {cur}: {reason}.")

    return HOLD if hold else CANNOT


def _remember(snap: dict, kind: str, healed: bool) -> None:
    """What the swap taught the Doctor (the owner, 2026-10-23: "when it has tested the types the problem and the type that fixed it go into its memory"): the problem (a drop or a very slow tunnel - the cause `slow`, as the restart of
    the engine writes it), the type tried and whether it fixed it, kept with the other incidents of the pair (`knowledge.remember`). The next drop of this pair tests that type first (`bandwidth._swap_after_drop`)."""
    from . import knowledge

    try:
        knowledge.remember(snap["iran_id"], snap["foreign_id"], "slow", snap["name"], [{"step": "swap", "kind": kind, "ok": bool(healed)}], bool(healed), max(0, int(time.time()) - _TRIED.get(snap["name"], int(time.time()))))
    except Exception:
        log.exception("what the swap of %s taught could not be kept", snap["name"])


# ------------------------------------------------------------------ the story
def _hand_over(name: str, why: str) -> dict:
    """The swap hands the users' new connections to the standby by hand (`manual`) and waits up to an hour for the old ones to end. The handover is marked as the swap's (`by: "swap"`): when the panel is restarted in
    the middle of it nobody gives the ports back (a handover by hand stays until Back now) - `standby.decide` gives them back when no swap runs for the tunnel any more."""
    from . import standby

    standby._BY.v = "swap"

    try:
        return standby.handover(name, why, manual=True)
    finally:
        standby._BY.v = ""


def beside(aid: int, snap: dict, kind: str, why: str, before: float, revert: bool = False, lossy: dict | None = None, close: bool = True) -> str:
    """Change the type of the tunnel in `snap` to `kind` without a cut (see the module's text). `why`: the sentence of the change; `before`: what the tunnel gives now (Mb/s). Returns what became of it (DONE, CANNOT, HOLD,
    REJECTED, ROLLED_BACK, KEPT).
    `lossy` (1.69.283): the tunnel LOSES PACKETS and is busy, so it is changed for loss, not for speed - {"score": its score by delay and loss now (None = not known), "loss": its loss in %}. The new tunnel is then judged
    by its own delay and loss (`confirm_lossy`) besides its speed, a tunnel that is only DEGRADED may start (loss is exactly what degrades it), the connections that stay on it are waited for longer (LOSSY_DRAIN_LIMIT) and what
    the swap learns is left to the repair that called (it writes the incident under the real cause). `close` False: the story belongs to a repair that goes on after this - no line of it ends the story."""
    from . import autopilot, standby

    def say(line: str, **kw) -> None:
        autopilot._say(aid, line, **(kw if close else {}))

    name = snap["name"]
    cur = autopilot.kind_of(snap["type"], snap["transport"], snap["record"])
    now = int(time.time())

    if get_settings().read_only:
        say("The panel is read-only: nothing is changed.", done=True, ok=False)
        return HOLD

    if is_protected(snap["record"]):          # (1.69.221: the standby is not even built - the swap, and the way back to the old type too, would end in a replacement, which a protected tunnel never gets)
        say(f"{name} is protected: its type is not changed. Nothing is built or removed.", done=True, ok=False)
        return HOLD

    if not revert and name in _TRIED:
        from . import doctor

        gap = retry_gap(name, now)

        if now - _TRIED[name] < gap:
            say(f"A swap of {name} was tried {(now - _TRIED[name]) // 60} minutes ago and did not finish: it is not tried again before {doctor.span(gap)} have passed.", done=True, ok=False)
            return HOLD

    v = standby._view(name)
    p, s = v["p"], v["s"]
    live = ("up", "degraded") if lossy is not None else ("up",)          # (a tunnel that loses packets is DEGRADED, not down: it still carries its users, which is what makes it a swap and not a repair)

    if p is None or p["state"] not in live:
        return _suggest(say, snap, cur, kind, f"{name} is not up, and a tunnel that is not up cannot hand its users to a new one", lossy)

    carried = s is not None and bool(s["use"]) and lossy is None and s["kind"] == kind and not s["stale"] and s["state"] == "up"          # (1.69.309: the users' ports already stand on a standby of the type that is wanted - handed over by hand ("Make main") or by an earlier look: the swap goes on from there, it does not hand over a second time)

    if s is not None and s["use"] and not carried:
        return _suggest(say, snap, cur, kind, f"the users' ports of {name} stand on its standby now", lossy, hold=True)

    if lossy is not None:
        from . import trident

        if trident.owns(name):          # (a handover would fight the Trident for the NAT chain: it would fail AFTER a tunnel was built and measured - asked first)
            return _suggest(say, snap, cur, kind, f"the Trident of {name} shares the users' ports, so they cannot be handed over", lossy)

    try:
        standby.build_plan(name, kind)                     # (only a look: the ports, the licence, the load of the two servers - nothing is built or removed yet)
    except ValueError as e:
        return _suggest(say, snap, cur, kind, str(e), lossy)

    if not autopilot._probe_links(aid, snap, [kind]):
        say(f"The link of {kind} does not pass between {snap['iran_name']} and {snap['foreign_name']}: nothing is built, {name} is not touched.", done=True, ok=False)
        return HOLD

    _TRIED[name] = now
    _TRIES[name] = [x for x in _TRIES.get(name, []) if now - x < 86400][-20:] + [now]
    say(f"{name}: changing the type {cur} → {kind} WITHOUT a cut - {kind} is built beside {cur}, the users go over to it, and {cur} is removed last. {why}")
    from . import retypewatch

    pre = retypewatch.snapshot(snap["id"], now)          # (the use of the tunnel and of the fleet BEFORE the change: the watch after it compares with these)
    was = standby.borrow_mark(name)
    _RUNNING.add(name)

    try:
        res = _work(aid, snap, cur, kind, why, before, say, revert, pre, lossy)

        if res == CANNOT and _TRIED.get(name) == now:          # (1.69.449) it could not even start: nothing was built or moved, so it is no "try" the next one has to wait twenty minutes for
            _TRIED.pop(name, None)
            _TRIES[name] = [x for x in _TRIES.get(name, []) if x != now]

        if not revert:
            _note_result(name, snap["iran_id"], kind, res, int(time.time()))

        return res
    finally:
        _RUNNING.discard(name)
        standby.unwant(name)

        if not was["marked"] and was["optout"]:
            _wait_standby_quiet(name)
            standby.return_mark(name, was)


def _work(aid: int, snap: dict, cur: str, kind: str, why: str, before: float, say, revert: bool = False, pre: dict | None = None, lossy: dict | None = None) -> str:
    from . import (
        autopilot,
        bandwidth,
        doctor,
        failover,
        knowledge,
        retypewatch,
        standby,
        tunnel_test,
    )

    name = snap["name"]
    s = standby._view(name)["s"]
    remember = (lambda snap_, kind_, healed_: None) if lossy is not None else _remember          # (the repair of a lossy tunnel writes the incident itself, under its real cause)

    if s is not None and (s["kind"] != kind or s["stale"]):
        say(f"The standby of {name} is {s['kind']}: it is a spare that carries nobody, so it is built again as {kind}; {name} keeps carrying its users.")

        try:
            standby.remove_standby(name)
        except (ValueError, RuntimeError, SSHError) as e:
            say(f"The old standby could not be removed ({str(e)[:140]}): nothing was changed.", done=True, ok=False)
            return CANNOT

        s = None

        for _ in range(4):          # (1.69.449: 2027-01-01, a tunnel that was moved three times had three old standby rows under its name - the build then said "this tunnel already has a standby" and its users stayed cut for an hour more)
            more = standby._view(name)["s"]

            if more is None:
                break

            if more["use"]:
                say(f"Another standby of {name} ({more['name']}) holds its users' ports: nothing was changed.", done=True, ok=False)
                return CANNOT

            try:
                standby.remove_standby(name)
            except (ValueError, RuntimeError, SSHError) as e:
                say(f"An older standby of {name} could not be removed ({str(e)[:140]}): nothing was changed.", done=True, ok=False)
                return CANNOT

    if s is None:
        standby.want(name, kind)

        try:
            standby.build(name, kind, by_swap=True)
        except ValueError as e:
            if "being built" not in str(e):
                say(f"The new tunnel cannot be built now ({str(e)[:140]}): nothing was changed.", done=True, ok=False)
                return CANNOT

        say(f"Building {kind} beside {cur} (a minute or two); {name} carries its users meanwhile.")

    s, reason = _await_ready(name, kind)

    if s is None:
        say(f"{kind} could not be built beside {cur} ({reason[:160]}): nothing was changed, {name} was never touched.", done=True, ok=False)
        return REJECTED

    try:
        bw, _ = bandwidth.measure(s["id"])
        down = None if bw.get("down") is None else float(bw["down"])
    except (ValueError, RuntimeError, SSHError, OSError) as e:
        say(f"The new tunnel could not be measured ({str(e)[:120]}): the users stay on {cur}.", done=True, ok=False)
        return REJECTED

    if lossy is not None:                                  # (the lossy tunnel is judged by its line: the new tunnel's own delay and loss, asked through the new tunnel itself)
        try:
            q = tunnel_test.quality(s["id"], speed=False)
        except (ValueError, RuntimeError, SSHError, OSError) as e:
            say(f"The delay and loss of the new tunnel could not be measured ({str(e)[:120]}): the users stay on {cur}.", done=True, ok=False)
            return REJECTED

        bad = confirm_lossy(q, down, before, lossy.get("score"))
        proof = (f"{kind} measures {q.get('latency_ms')} ms and {q.get('loss_pct')} % loss through itself" + ("" if down is None else f" and gives {down:g} Mb/s in the speed test")
                 + f" ({cur} loses {lossy.get('loss')} % and gave {before:g} Mb/s in its last speed test).")
    else:
        bad = "" if revert else confirm_ok(down, before)          # (a change BACK to the old type does not have to be faster than the one the users left)
        proof = f"{kind} gives {down:g} Mb/s in the speed test through itself (the dropped {cur} gives {before:g})." if down is not None else ""

    if bad:
        say(f"{kind} is up beside {cur}, but {bad}: " + ("the users stay where they are." if s.get("use") else f"the users stay on {cur}."), done=True, ok=False)
        remember(snap, kind, False)
        return REJECTED

    carried = bool(s.get("use"))          # (1.69.309: the users' ports already stand on it - there is nothing to hand over; the way back below still gives them back to the tunnel when it is built again)
    say(f"{proof} The users' ports already stand on it.".strip() if carried else f"{proof} The users' new connections go over to it now.".strip())
    doctor.mark_retyped(name, int(time.time()))

    if not carried:
        try:
            _hand_over(name, why)
        except (ValueError, RuntimeError, SSHError) as e:
            say(f"The new connections could not be handed over ({str(e)[:140]}): nothing was changed.", done=True, ok=False)
            return CANNOT

    state = {"back": False}

    def back(label: str) -> bool:
        if state["back"]:
            return True

        try:
            standby.give_back(name, label)
            state["back"] = True
        except (ValueError, RuntimeError, SSHError) as e:
            say(f"The way back failed ({str(e)[:140]}): press Back now in the window of the tunnel.")

        return state["back"]

    ok = False
    drain = LOSSY_DRAIN_LIMIT if lossy is not None else DRAIN_LIMIT

    try:
        verdict, note = _settle(s["id"])

        if verdict == "bad":
            say(f"{kind} does not carry the users well ({note}): the new connections go back to {cur}, which was never touched.", done=True, ok=False)
            back("swap beside: the new tunnel is worse")

            with session() as db:
                emit(db, "warn", "tunnels", f"Tunnel {name}: the Doctor built {kind} beside {cur}, but it did not carry well ({note}); the users stayed on {cur}.", name)

            remember(snap, kind, False)
            return ROLLED_BACK

        say(f"{kind} carries the users' new connections ({note}). Waiting up to {drain // 60} minutes for the connections that are open on {cur} to end - it is not touched before.")

        if not autopilot._wait_quiet(aid, snap["id"], drain, loss_counts=False):
            say(f"{name} still carries open connections after {drain // 60} minutes: it is NOT touched (that would cut them). The new connections go back to it; {kind} stays as its standby.", done=True, ok=False)
            back("swap beside: the open connections did not end")
            return KEPT

        say(f"{name} is quiet: it is built again as {kind} while the users stand on {kind} beside it.")
        ok = autopilot._replace(aid, snap["id"], snap["iran_id"], snap["foreign_id"], kind, "Swap beside the tunnel: the line of the old type is poor." if lossy is not None else "Swap beside the tunnel: the old type dropped.", snap=snap)

        if ok and not revert:
            retypewatch.begin(name, cur, kind, pre)          # (the users are watched after the change: they leave a type they dislike)
    finally:
        if not state["back"]:
            back("swap beside: the tunnel is built again" if ok else "swap beside: ended")

    if not ok:
        if state["back"]:
            say(f"The build of {kind} failed; {cur} was put back. Nobody was cut.", done=True, ok=False)

        return KEPT

    say("The new connections are on the tunnel again; the connections that are left on the standby end there.")
    after = ""

    try:
        with session() as db:
            new_id = db.scalar(select(Tunnel.id).where(Tunnel.name == name))

        bw, _ = bandwidth.measure_or_recent(new_id)
        got = float(bw.get("down") or 0)
        after = f" It gives {got:g} Mb/s in the Doctor's test now (before: {before:g})."

        try:
            knowledge.record(snap["iran_id"], snap["foreign_id"], {"kind": kind, "ok": True, "works": True, "down_mbps": got}, "full")
        except Exception:
            log.exception("the speed of %s could not be kept", kind)
    except (ValueError, RuntimeError, SSHError, OSError) as e:
        after = f" It could not be measured just now ({str(e)[:80]}): the Doctor measures it in a few minutes."

    remember(snap, kind, True)

    with session() as db:
        emit(db, "ok", "tunnels", f"Tunnel {name} is now {kind} (it was {cur}): the Doctor changed it without a cut" + (" - its line lost packets." if lossy is not None else ".") + after, name)

    try:
        failover._notice(f"✅ {name}: {cur} → {kind} without a cut" + (" (its line lost packets)." if lossy is not None else ".") + after)
    except Exception:
        log.exception("the notice of the swap could not be sent")

    d = doctor._state()
    d["suggestions"] = [x for x in d["suggestions"] if x.get("tunnel") != name]          # (what was suggested for this tunnel is done)
    doctor._save(d)
    say(f"{name} runs as {kind} now.{after}", done=True, ok=True)
    return DONE

