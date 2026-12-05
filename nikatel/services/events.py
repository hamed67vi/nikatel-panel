"""Events: the sentences the operator reads - the permanent log of the panel (the Log box of the dashboard).

Emit one when something changes, not on every check. A row is only ever added: nothing in the panel deletes a log row (see housekeeping.py).
Three kinds of row beyond the plain ones, all marked in `outcome`:
  failed      an operation, a request or a job that did not work (with the technical text in `detail`)
  incomplete  an operation that started and never reported an end (a restart cut it, or it hangs)
  (empty)     everything else: what happened, with `level` saying how it went (ok / info / warn / bad)
"""
from __future__ import annotations

import contextvars
import time

from sqlalchemy.orm import Session

from ..log import get_logger, request_id
from ..models import Event

log = get_logger("events")

MAX_TEXT = 1500          # a sentence longer than this keeps its start in `text` and the whole of it in `detail`: nothing is cut off and lost
LEVELS = ("ok", "info", "warn", "bad")
OUTCOMES = ("", "failed", "incomplete")

# who is doing the thing that is being logged: the signed-in user of the request that runs (set by the request middleware); jobs are known by their request id
current_actor: contextvars.ContextVar[str] = contextvars.ContextVar("current_actor", default="")


def actor_now() -> str:
    """The user of the running request, or the job that runs now ("job:doctor"), or empty (the panel itself)."""
    a = current_actor.get()

    if a:
        return a[:40]

    rid = request_id.get()
    return rid[:40] if rid.startswith("job:") else ""


def fit(text: str, detail: str = "") -> tuple[str, str]:
    """(text, detail) with the text short enough for a line and the rest of it moved into the detail."""
    text, detail = str(text), str(detail or "")

    if len(text) > MAX_TEXT:
        detail = (text + ("\n\n" + detail if detail else ""))
        text = text[:MAX_TEXT - 1] + "…"

    return text, detail


def row(level: str, domain: str, text: str, ref: str = "", *, outcome: str = "", detail: str = "", actor: str | None = None, op: str = "", ts: int | None = None) -> dict:
    """The column values of one log row (what `emit` and the writers that have no session of their own insert)."""
    text, detail = fit(text, detail)
    return {"ts": int(ts or time.time()), "level": level if level in LEVELS else "info", "domain": str(domain)[:16] or "system", "text": text, "ref": str(ref or "")[:64],
            "outcome": outcome if outcome in OUTCOMES else "", "detail": detail, "actor": (actor_now() if actor is None else str(actor))[:40], "op": str(op or "")[:64]}


def emit(db: Session, level: str, domain: str, text: str, ref: str = "", *, outcome: str = "", detail: str = "", actor: str | None = None, op: str = "") -> Event:
    ev = Event(**row(level, domain, text, ref, outcome=outcome, detail=detail, actor=actor, op=op))
    db.add(ev)
    getattr(log, {"bad": "warning", "warn": "warning"}.get(level, "info"))("%s %s", domain, ev.text)      # what happens to servers, tunnels and configs is a finding, not a failure of the panel: never ERROR
    return ev
