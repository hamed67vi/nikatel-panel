"""The operations in the log: every repair, build, test and other long run of the panel is written to the log when it starts and when it ends - and
when it did not end.

The runs are the rows of `action_log` (one row per run, its story growing step by step). Instead of asking every service to write its own log lines,
the rows are watched here: a new row is "Started: ...", a row that gets its end time is "Finished: ..." or "Failed: ... Reason: ...", and a row that has
no end for good (the panel was restarted in the middle of it, or it hangs) is marked "Not finished: ..." by `sweep_unfinished`.

Runs that only LOOK (the smart repair watching a tunnel, a speed test, a health check) are logged when they fail or do not finish, not when they succeed:
a successful look changes nothing and would be hundreds of lines a day."""
from __future__ import annotations

import time

from sqlalchemy import event, insert, inspect, select

from ..db import session
from ..log import get_logger
from ..models import ActionLog, Event
from .events import actor_now, row

log = get_logger("oplog")

QUIET = {"observe", "autopilot", "health", "speed", "quality", "checkall"}      # runs that only look: logged when they fail or hang, never when they succeed

LABELS = {
    "fix": "Repair of {}", "restart": "Restart of {}", "balance": "CPU balancing: {}", "standby": "Standby tunnel {}", "delete": "Removing {}", "create": "Creating {}",
    "build": "Building {}", "comeback": "Bringing {} back", "move": "Doctor's move: {}", "install": "Installing on {}", "outbound": "Outbound pool: {}", "pgnode": "PasarGuard node: {}",
    "pgupdate": "PasarGuard update: {}", "replace": "Replacing a server: {}", "retune": "Re-tuning {}", "tunnel_test": "Test of {}", "underuse": "Using spare capacity: {}", "speed": "Speed test of {}",
    "quality": "Quality test of {}", "health": "Health check of {}", "observe": "Smart repair watching {}", "autopilot": "Smart repair of {}", "checkall": "Checking every server {}",
}
_installed = False


def label(action: str, ref: str) -> str:
    """The run in plain words: "Repair of de3-iran-a"."""
    t = LABELS.get(str(action))
    return t.format(ref or "").strip() if t else f"{action} {ref}".strip()


def _reason(story: list) -> str:
    """The last sentence of the story is what the run ended with."""
    for line in reversed([str(s).strip() for s in (story or []) if str(s).strip()]):
        return line.removeprefix("Stopped: ")[:300]

    return ""


def _when(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts or 0))


def _on_insert(mapper, connection, a: ActionLog) -> None:
    if a.action in QUIET or getattr(a, "nk_seeded", False):      # (the demo seeds finished runs together with their rows)
        return

    try:
        who = "auto" if a.source == "auto" else (actor_now() or "operator")
        connection.execute(insert(Event.__table__).values(**row("info", "actions", f"Started: {label(a.action, a.ref)}" + (" (dry run, nothing is changed)" if a.dry_run else ""), a.ref,
                                                              actor=who, op=f"action:{a.id}", ts=int(a.ts) if a.ts else None)))
    except Exception:
        log.exception("could not log the start of run %s", getattr(a, "id", "?"))


def _on_update(mapper, connection, a: ActionLog) -> None:
    try:
        h = inspect(a).attrs.finished_at.history

        if not h.has_changes() or not a.finished_at or (h.deleted and h.deleted[0]):
            return          # it is still running, or it had its end already

        if a.ok is not False and a.action in QUIET:
            return

        story = list(a.story or [])
        took = max(0, int(a.finished_at) - int(a.ts or a.finished_at))
        what = label(a.action, a.ref) + (" (dry run)" if a.dry_run else "")
        detail = "\n".join(str(s) for s in story) + f"\n\nStarted {_when(a.ts)}, took {took} s, started by {a.source or 'unknown'}."
        who = "auto" if a.source == "auto" else (actor_now() or "operator")

        if a.ok is False:
            why = _reason(story)
            text, level, outcome = f"Failed: {what}. Reason: {why}" if why else f"Failed: {what}", "bad", "failed"
        else:
            text, level, outcome = f"Finished: {what}", "ok", ""

        connection.execute(insert(Event.__table__).values(**row(level, "actions", text, a.ref, outcome=outcome, detail=detail, actor=who, op=f"action:{a.id}")))
    except Exception:
        log.exception("could not log the end of run %s", getattr(a, "id", "?"))


def install() -> None:
    """Start watching the runs (once; init_db calls it, so every way of starting the panel has it)."""
    global _installed

    if not _installed:
        event.listen(ActionLog, "after_insert", _on_insert)
        event.listen(ActionLog, "after_update", _on_update)
        _installed = True


def sweep_unfinished(reason: str, older_than: int = 0) -> int:
    """Write "Not finished" for every run that has no end and was not marked yet. `older_than`: only the runs started that many seconds ago or earlier.
    Returns how many were marked. The runs themselves are not touched: a run that is resumed later still gets its own "Finished" line."""
    now = int(time.time())
    n = 0

    with session() as db:
        marked = set(db.scalars(select(Event.op).where(Event.outcome == "incomplete", Event.op.like("action:%"))))

        for a in db.scalars(select(ActionLog).where(ActionLog.finished_at == 0, ActionLog.ok.is_(None), ActionLog.ts <= now - older_than)):
            if f"action:{a.id}" in marked or a.action in QUIET:      # (a look that was cut off is not worth a line)
                continue

            story = [str(s) for s in (a.story or [])]
            detail = "\n".join(story) + f"\n\nStarted {_when(a.ts)}, still without an end at {_when(now)}."
            db.execute(insert(Event.__table__).values(**row("warn", "actions", f"Not finished: {label(a.action, a.ref)}. {reason}", a.ref, outcome="incomplete", detail=detail,
                                                           actor="auto" if a.source == "auto" else "operator", op=f"action:{a.id}")))
            n += 1

    if n:
        log.warning("%s operation%s without an end written to the log (%s)", n, "" if n == 1 else "s", reason)

    return n
