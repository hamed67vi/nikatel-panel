"""An Iran server whose address is open only inside Iran ("Iran access") says so on its card, and since when (1.69.435).

The owner, 2026-12-30: "when the IP of an Iran server has become Iran access, tell me - inside the panel, or a mark on the server itself - so that I change the IP if it is needed. I cannot see it
myself: its tunnel is connected." One Iran server had been closed from abroad for 31 hours: the pulse had written one English line into the Log on the first day and nothing after it, the row wore a tag
called «Iran only», and because its tunnels dial out they - and the configs inside Iran - went on working, so nothing looked wrong.

This job (once a minute, a read of the servers' rows; nothing is asked of a server) keeps `extra.abroad_cut = {"since", "told"}` on every Iran server the pulse calls cut from abroad
(`failover.is_cut`: on, seen from inside Iran, not reachable by the panel's host). `since` is when it began - for a server that was cut already when this version started, the time of the pulse's own
line in the Log. After TELL_AFTER seconds (half an hour: a short cut is not told) one sentence goes to the Log, in the panel only; when the address has answered from abroad again for CLEAR_AFTER
seconds the mark goes and the Log says so. The card shows «Iran access» with the time it has lasted (`lab.js`). Nothing is changed on any server and no tunnel is touched: the owner decides about the IP.

`step` is pure and tested."""
from __future__ import annotations

import time

from sqlalchemy import select

from ..db import session
from ..log import get_logger
from ..models import Event, Server
from .events import emit

log = get_logger("abroadcut")
EVERY = 60                    # the job
TELL_AFTER = 1800             # seconds an address must have been closed from abroad before the Log says it
CLEAR_AFTER = 900             # seconds it must have answered from abroad again before the mark goes
LOOK_BACK = 30 * 86400        # how far back the pulse's own line is looked for


def step(mark: dict | None, cut: bool, now: int, began: int | None = None) -> tuple[dict | None, str]:
    """Pure: (the mark the server wears after this look - None for none, what to say: "" | "cut" | "fine"). mark: {"since", "told", "clear"?}; began: when the cut began, as far as it is known, for a server
    that wears no mark yet."""
    if cut:
        m = {k: v for k, v in (mark or {"since": int(began or now), "told": 0}).items() if k != "clear"}

        if not m.get("told") and now - int(m["since"]) >= TELL_AFTER:
            return {**m, "told": now}, "cut"

        return m, ""

    if not mark:
        return None, ""

    clear = int(mark.get("clear") or now)

    if now - clear >= CLEAR_AFTER:
        return None, "fine" if mark.get("told") else ""

    return {**mark, "clear": clear}, ""


def _span(seconds: int) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600} hours" if s >= 7200 else f"{max(1, s // 60)} minutes"


def _began(db, name: str, now: int) -> int | None:
    """When the pulse last wrote that this server is on but cut from the panel's host (its line in the Log), if that is not too long ago."""
    from . import pulse

    ts = db.scalars(select(Event.ts).where(Event.ts > now - LOOK_BACK, Event.text.like(f"Server {name} is on: {pulse.IRAN_ONLY}%")).order_by(Event.ts.desc()).limit(1)).first()
    return int(ts) if ts else None


def run() -> None:
    from . import failover

    now = int(time.time())

    with session() as db:
        for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True))):
            x = dict(s.extra or {})
            old = x.get("abroad_cut")
            cut = failover.is_cut(s)

            if not cut and not old:
                continue

            new, say = step(old, cut, now, _began(db, s.name, now) if cut and not old else None)

            if new != old:
                if new is None:
                    x.pop("abroad_cut", None)
                else:
                    x["abroad_cut"] = new

                s.extra = x

            if say == "cut":
                emit(db, "warn", "servers", f"Server {s.name}: its address {s.host} has been open only inside Iran for {_span(now - int(new['since']))} (Iran access) - nothing from abroad reaches it, only "
                     "Iran sees it. Its tunnels dial out, so they and the configs keep working inside Iran. If it stays so the server needs a new IP: its card says «Iran access». The Doctor puts no new tunnel "
                     "on it meanwhile.", s.name)
            elif say == "fine":
                emit(db, "ok", "servers", f"Server {s.name}: its address {s.host} is reachable from abroad again (it was open only inside Iran for {_span(now - int(old['since']))}).", s.name)
