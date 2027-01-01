"""Every warning and error of the panel goes into the log too (the Log box), not only into the text file.

The panel writes its problems with the `logging` module in about seventy places: a job that failed, an SSH command that broke, a request that ended in 500,
a repair that crashed. This module hangs one handler on the root logger: each WARNING / ERROR record becomes a row of the log (with the traceback in
`detail`), written by a small thread in batches so a slow database never slows the code that logged.

What is never taken: the "events" logger (an event is already a row), the libraries (sqlalchemy, uvicorn ...), and the status line of a request that the request
middleware writes as its own row (`extra={"nk_audited": True}`)."""
from __future__ import annotations

import logging
import queue
import sys
import threading
import time

from ..db import session
from ..log import get_logger, mask, request_id
from ..models import Event
from .events import row

log = get_logger("logcapture")

# the logger of the code -> the category the operator sees; what is not here is "system"
DOMAINS = {
    "tunnels": "tunnels", "tunnel-test": "tunnels", "tunnel-speed": "tunnels", "builder": "tunnels", "build-other": "tunnels", "standby": "tunnels", "comeback": "tunnels", "bandwidth": "tunnels",
    "linkprobe": "tunnels", "pathscan": "tunnels", "retune": "tunnels", "create": "tunnels", "userq": "tunnels", "usercut": "tunnels", "knowledge": "tunnels",
    "servers": "servers", "ssh": "servers", "onboard": "servers", "detect": "servers", "dcs": "servers", "underuse": "servers", "balance": "servers", "livebw": "servers",
    "nodes": "nodes", "configs": "configs", "probe": "probe", "probe-install": "probe", "besttoday": "configs",
    "actions": "actions", "autopilot": "actions", "doctor": "actions", "failover": "actions", "analyst": "actions", "checkall": "actions", "sentinel": "actions", "extras": "actions",
    "jobs": "jobs", "auth": "security", "http": "api", "client": "api", "backup": "backup", "alerts": "alerts", "telegram": "alerts",
    "panels": "panels", "core": "panels", "pg_admin": "panels", "pg_update": "panels", "pg_usage": "panels",
    "gateway": "gateway", "outbound": "outbound", "shopbot": "shopbot", "report": "report", "engines": "engines",
    "dns": "dns", "dnscache": "dns", "accounts": "dns", "cloudflare": "dns", "arvan": "dns", "ai": "ai",
}
SKIP = ("events", "logcapture", "oplog", "sqlalchemy", "uvicorn", "httpx", "httpcore", "asyncio", "watchfiles")      # (what the log box writes itself, and the libraries)
QUEUE_MAX = 20000
_LOCAL = threading.local()


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.q: queue.Queue[dict] = queue.Queue(maxsize=QUEUE_MAX)
        self.dropped = 0
        self.pending = 0                  # rows put in the queue and not yet written (flush() waits for it to reach 0)
        self.plock = threading.Lock()     # (not `lock`: logging.Handler has its own `lock` and holds it while it calls emit - a second use of it here froze every log call)
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.WARNING or getattr(record, "nk_audited", False) or getattr(_LOCAL, "writing", False):
            return

        name = record.name

        if name.split(".")[0] in SKIP:
            return

        try:
            bad = record.levelno >= logging.ERROR
            detail = mask(logging.Formatter().formatException(record.exc_info)) if record.exc_info else ""
            rid = request_id.get()
            ref = ""

            if name == "jobs" and record.args and isinstance(record.args, tuple) and isinstance(record.args[0], str):
                ref = record.args[0][:64]                       # "job %s failed": the name of the job

            if rid and rid != "-":
                detail = (detail + "\n\n" if detail else "") + f"request {rid}"

            r = row("bad" if bad else "warn", DOMAINS.get(name, "system"), mask(record.getMessage()), ref, outcome="failed" if bad else "", detail=detail,
                    actor="", op=f"log:{name}"[:64], ts=int(record.created))

            with self.plock:
                self.pending += 1

            try:
                self.q.put_nowait(r)
            except queue.Full:
                with self.plock:
                    self.pending -= 1

                raise
        except queue.Full:
            self.dropped += 1
        except Exception:  # noqa: BLE001, S110  a logging handler never raises
            pass

    def run(self) -> None:
        _LOCAL.writing = True          # what goes wrong while writing is not written to the log again (that would never end)

        while not (self.stop.is_set() and self.q.empty()):
            batch = self._take()

            if batch:
                n = len(batch)
                self._write(batch)

                with self.plock:
                    self.pending -= n

    def _take(self) -> list[dict]:
        out: list[dict] = []

        try:
            first = self.q.get(timeout=1.0)

            if first is not None:          # (None is the wake-up of `stop`: the thread must not sit out the rest of the second)
                out.append(first)

            while len(out) < 300:
                nxt = self.q.get_nowait()

                if nxt is not None:
                    out.append(nxt)
        except queue.Empty:
            pass

        return out

    def _write(self, batch: list[dict]) -> None:
        if self.dropped:
            n, self.dropped = self.dropped, 0
            batch.append(row("warn", "system", f"{n} warnings and errors could not be written to the log (the queue was full); they are in the text file", outcome="incomplete", op="log:overflow"))

        for attempt in range(3):
            try:
                with session() as db:
                    db.add_all([Event(**r) for r in batch])

                return
            except Exception as e:  # noqa: BLE001  a locked database: wait and try again
                if attempt == 2:
                    print(f"logcapture: {len(batch)} log rows lost: {str(e)[:120]}", file=sys.stderr)
                else:
                    time.sleep(1.5)


_handler: _Capture | None = None


def start() -> None:
    """Hang the handler on the root logger and start its writer (once)."""
    global _handler

    if _handler is not None:
        return

    _handler = _Capture()
    _handler.thread = threading.Thread(target=_handler.run, name="logcapture", daemon=True)
    _handler.thread.start()
    logging.getLogger().addHandler(_handler)


def put(r: dict) -> None:
    """Add one finished log row (see events.row) without waiting for the database: the request middleware uses it, and it runs in the event loop."""
    h = _handler

    if h is None:          # the writer is not running (a command of the CLI): write it now
        try:
            with session() as db:
                db.add(Event(**r))
        except Exception:  # noqa: BLE001, S110  the log never breaks what it describes
            pass

        return

    with h.plock:
        h.pending += 1

    try:
        h.q.put_nowait(r)
    except queue.Full:
        with h.plock:
            h.pending -= 1

        h.dropped += 1


def stop() -> None:
    """Take the handler off and write what is still waiting."""
    global _handler

    h, _handler = _handler, None

    if h is None:
        return

    logging.getLogger().removeHandler(h)
    h.stop.set()

    try:
        h.q.put_nowait(None)          # wakes the writer at once (it waits for a row up to a second): a stop must not cost a second, the tests start and stop the panel thousands of times
    except queue.Full:
        pass

    if h.thread is not None:
        h.thread.join(10)


def flush(wait: float = 5.0) -> None:
    """Wait until what was logged so far is in the database (the tests and the shutdown use it)."""
    h = _handler
    end = time.time() + wait

    while h is not None and h.pending > 0 and time.time() < end:
        time.sleep(0.02)
