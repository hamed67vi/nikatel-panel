"""The log: what the Log box of the dashboard reads. Every row is kept for ever (see services/housekeeping.py); this file only reads them.

  GET /api/events           the rows, newest first - filtered by text, category, kind, time; paged by `before` (an id) or `offset`
  GET /api/events/summary   the numbers behind the chips of the box: rows per category and per kind under the same filters
  GET /api/events/export    the same filter as a CSV file (everything that matches, not one page)
  GET /api/events/{id}      one row with its technical detail (the list leaves the long text out)
"""
import csv
import io
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_, select

from ..auth import current_user
from ..db import session
from ..models import Event

router = APIRouter(tags=["events"], dependencies=[Depends(current_user)])

MAX_PAGE = 500
EXPORT_MAX = 1_000_000
# the kinds of row the box filters by: a plain name -> the condition on the columns
KINDS = {
    "problems": or_(Event.level.in_(("warn", "bad")), Event.outcome != ""),          # everything that went wrong or was left half done
    "errors": Event.level == "bad",
    "warnings": Event.level == "warn",
    "failed": Event.outcome == "failed",
    "incomplete": Event.outcome == "incomplete",
    "success": Event.level == "ok",
    "info": Event.level == "info",
}


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _where(q: str | None = None, domain: str | None = None, level: str | None = None, kind: str | None = None, since: int = 0, until: int = 0, after: int = 0, before: int = 0, actor: str | None = None,
           exclude: str | None = None) -> list:
    """The conditions of a filter. Every word of `q` must be found somewhere in the row (its sentence, the technical detail, the reference, who did it, what produced it, the category).
    `exclude`: categories left out, comma separated (the page leaves out a category whose part of the panel is switched off - the rows stay in the log)."""
    w: list = []

    out = [d.strip() for d in (exclude or "").split(",") if d.strip()]

    if out:
        w.append(Event.domain.not_in(out))

    for term in (q or "").split()[:8]:
        like = _like(term)
        w.append(or_(*[c.ilike(like, escape="\\") for c in (Event.text, Event.detail, Event.ref, Event.actor, Event.op, Event.domain)]))

    if domain:
        w.append(Event.domain == domain)

    if level:
        w.append(Event.level == level)

    if kind:
        if kind not in KINDS:
            raise HTTPException(400, f"unknown kind {kind!r}: one of {', '.join(KINDS)}")

        w.append(KINDS[kind])

    if actor:
        w.append(Event.actor == actor)

    if since:
        w.append(Event.ts >= since)

    if until:
        w.append(Event.ts < until)

    if after:
        w.append(Event.id > after)

    if before:
        w.append(Event.id < before)

    return w


def _public(e: Event, detail: bool = False) -> dict:
    d = {"id": e.id, "ts": e.ts, "level": e.level, "domain": e.domain, "text": e.text, "ref": e.ref, "outcome": e.outcome or "", "actor": e.actor or "", "op": e.op or "", "has_detail": bool(e.detail)}

    if detail:
        d["detail"] = e.detail or ""

    return d


@router.get("/events")
def list_events(limit: int = Query(100, ge=1, le=MAX_PAGE), domain: str | None = Query(None, max_length=32), level: str | None = Query(None, max_length=8), after: int = Query(0, ge=0), before: int = Query(0, ge=0),
                offset: int = Query(0, ge=0), q: str | None = Query(None, max_length=200), kind: str | None = Query(None, max_length=16), since: int = Query(0, ge=0), until: int = Query(0, ge=0),
                actor: str | None = Query(None, max_length=40), exclude: str | None = Query(None, max_length=200)):
    """The rows the operator reads, newest first. `before` = the rows older than that id (Load more), `offset` = skip that many (pages), `after` = only the newer ones (the live box asks for them).
    (`limit` is 1 - 500: `limit=-1` used to be SQLite's "no limit", the whole table.)"""
    w = _where(q, domain, level, kind, since, until, after, before, actor, exclude)

    with session() as db:
        total = db.scalar(select(func.count(Event.id)).where(*w)) or 0
        rows = db.scalars(select(Event).where(*w).order_by(Event.id.desc()).offset(offset).limit(limit))
        return {"ok": True, "total": total, "events": [_public(e) for e in rows]}


@router.get("/events/summary")
def summary(q: str | None = None, domain: str | None = None, kind: str | None = None, since: int = 0, until: int = 0, actor: str | None = None, exclude: str | None = None):
    """The counts under the chips: rows per category (with the search, the kind and the time of the filter, but not the category itself) and per kind (the same, but not the kind).
    Also what is in the log all together: the rows, the first one, the last id."""
    with session() as db:
        by_domain = dict(db.execute(select(Event.domain, func.count(Event.id)).where(*_where(q, None, None, kind, since, until, actor=actor, exclude=exclude)).group_by(Event.domain)).all())
        base = _where(q, domain, None, None, since, until, actor=actor, exclude=exclude)
        kinds = {k: db.scalar(select(func.count(Event.id)).where(*base, cond)) or 0 for k, cond in KINDS.items()}
        kinds["all"] = db.scalar(select(func.count(Event.id)).where(*base)) or 0
        every, first, last = db.execute(select(func.count(Event.id), func.min(Event.ts), func.max(Event.id)).where(*_where(exclude=exclude))).one()
        return {"ok": True, "domains": by_domain, "kinds": kinds, "total": db.scalar(select(func.count(Event.id)).where(*_where(q, domain, None, kind, since, until, actor=actor, exclude=exclude))) or 0,
                "all_rows": every or 0, "first_ts": first or 0, "last_id": last or 0, "now": int(time.time())}


def _cell(v) -> str:
    """A CSV cell that a spreadsheet will not run as a formula."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@router.get("/events/export")
def export(q: str | None = None, domain: str | None = None, level: str | None = None, kind: str | None = None, since: int = 0, until: int = 0, actor: str | None = None, exclude: str | None = None):
    """Everything that matches the filter as a CSV file (the oldest first), a thousand rows at a time, so a big log does not have to fit in memory."""
    w = _where(q, domain, level, kind, since, until, actor=actor, exclude=exclude)
    head = ["id", "time (UTC)", "level", "category", "result", "who", "about", "text", "detail", "produced by"]

    def rows():
        buf = io.StringIO()
        out = csv.writer(buf)
        out.writerow(head)
        yield "﻿" + buf.getvalue()          # (the byte-order mark: Excel then reads the Persian text right)
        last, sent = 0, 0

        while sent < EXPORT_MAX:
            with session() as db:
                chunk = list(db.scalars(select(Event).where(*w, Event.id > last).order_by(Event.id).limit(1000)))

            if not chunk:
                return

            buf = io.StringIO()
            out = csv.writer(buf)

            for e in chunk:
                out.writerow([e.id, time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(e.ts)), e.level, e.domain, e.outcome or "", _cell(e.actor), _cell(e.ref), _cell(e.text), _cell(e.detail), _cell(e.op)])

            last, sent = chunk[-1].id, sent + len(chunk)
            yield buf.getvalue()

    name = "nikatel-log-" + time.strftime("%Y%m%d-%H%M", time.gmtime()) + ".csv"
    return StreamingResponse(rows(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/events/{event_id}")
def one_event(event_id: int):
    """One row with all of it: the technical detail too (the full error, the traceback, the steps of a repair)."""
    with session() as db:
        e = db.get(Event, event_id)

        if e is None:
            raise HTTPException(404, "this log row does not exist")

        return {"ok": True, "event": _public(e, detail=True)}
