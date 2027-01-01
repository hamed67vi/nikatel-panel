"""Background jobs. Every job is registered with a name and an interval, runs in its own thread,
never dies, and writes its status to the `jobs` table so the UI can show what is going on."""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select

from .db import session
from .log import get_logger, request_id
from .models import Job

log = get_logger("jobs")


@dataclass
class _Spec:
    name: str
    interval: int
    fn: Callable[[], None]
    thread: threading.Thread | None = None
    wake: threading.Event | None = None
    cut: bool = False          # a stop does not wait for a run of it (see `register`)


_SPECS: dict[str, _Spec] = {}
_STOP = threading.Event()
_DRAINED = threading.Event()          # the jobs were already given their time to end (main._Server): the shutdown that follows does not wait for them again
FAIL_AFTER = 300             # (1.69.426) a job that has failed at EVERY run for this long is said in the Log, once, and again every FAIL_AGAIN
FAIL_AGAIN = 6 * 3600
_FAILING: dict[str, dict] = {}          # job -> {"since", "n", "told"}: the failures in a row


def register(name: str, interval: int, fn: Callable[[], None], cut: bool = False) -> None:
    """`cut`: the job only MEASURES (it changes nothing on a server), so a stop of the panel does not wait for its run: the next run measures again (1.69.442: such a run held an update for up to 40 s)."""
    _SPECS[name] = _Spec(name, interval, fn, cut=cut)


def run_once(name: str) -> None:
    """Run a job now (also used by the API's "run now" button and by tests)."""
    spec = _SPECS[name]
    token = request_id.set(f"job:{name}")
    t0 = time.time()

    try:
        with session() as db:
            job = db.get(Job, name) or Job(name=name, interval=spec.interval)
            db.add(job)
            job.running = True
            job.last_start = int(t0)
            job.runs = int(job.runs or 0) + 1          # (a row that is made right here has no count yet: `nikatel run-job NAME` runs a job that has no row)
    except Exception:
        log.exception("job %s: could not mark the start", name)

    try:
        spec.fn()
        err = ""
    except Exception as e:  # the boundary: a job never kills its loop
        err = str(e)[:300]
        log.exception("job %s failed", name)
    finally:
        request_id.reset(token)

    _tell(name, err)

    for attempt in range(3):                 # the result row: three tries over a locked database, then give up on the row (never on the job)
        try:
            with session() as db:
                job = db.get(Job, name)

                if job is not None:
                    job.running = False
                    job.last_duration_ms = int((time.time() - t0) * 1000)

                    if err:
                        job.failures = int(job.failures or 0) + 1
                        job.last_error = err
                        job.last_failure, job.last_failure_at = err, int(time.time())
                    else:
                        job.last_ok = int(time.time())
                        job.last_error = ""

            break
        except Exception:
            if attempt == 2:
                log.exception("job %s: could not write its result", name)
            else:
                time.sleep(2)


def failing(name: str, err: str, now: float | None = None) -> tuple[str, str] | None:
    """Pure but for `_FAILING`: count a run of a job (err "" = it worked) and say when the owner must hear of it: ("bad", text) once a job has failed at every run for FAIL_AFTER seconds (three runs at
    the least) and again every FAIL_AGAIN, ("info", text) when one that was said works again. The gaming DNS failed at every run for hours in 1.69.422 and only the log file knew."""
    now = time.time() if now is None else now
    f = _FAILING.get(name)

    if not err:
        _FAILING.pop(name, None)
        return ("info", f"The job {name} works again (it had failed {f['n']} times in a row).") if f and f.get("told") else None

    f = _FAILING.setdefault(name, {"since": now, "n": 0, "told": 0.0})
    f["n"] += 1

    if f["n"] >= 3 and now - f["since"] >= FAIL_AFTER and (not f["told"] or now - f["told"] >= FAIL_AGAIN):
        f["told"] = now
        return "bad", f"The job {name} fails at every run ({f['n']} times in a row, for {int((now - f['since']) // 60)} minutes): {err[:160]}"

    return None


def _tell(name: str, err: str) -> None:
    try:
        said = failing(name, err)

        if said:
            from .services.events import (
                emit,  # (here: the events import half the panel)
            )

            with session() as db:
                emit(db, said[0], "system", said[1], f"job:{name}")
    except Exception:
        log.exception("job %s: its failures could not be said", name)


def _loop(spec: _Spec) -> None:
    """The thread of one job. NOTHING may end it: a "database is locked" while the job row was being updated once killed five job threads at the same moment
    and the panel kept running with no checks for hours. Whatever goes wrong is logged and the loop waits and goes on."""
    assert spec.wake is not None
    time.sleep(3 + (sum(map(ord, spec.name)) * 7) % 23)   # let the server come up first; every job has its own start (a fixed rate from one common start would make jobs fire in the same second for ever)

    while not _STOP.is_set():
        t_start = time.time()

        try:
            with session() as db:
                job = db.get(Job, spec.name)
                enabled = job.enabled if job is not None else True

            if enabled:
                run_once(spec.name)
        except Exception:
            log.exception("job %s: its loop hit an error (the job goes on next time)", spec.name)

        spec.wake.wait(max(1.0, spec.interval - (time.time() - t_start)))      # every `interval` from the START of the turn; a turn longer than the interval goes on at once
        spec.wake.clear()


def dead() -> list[str]:
    """The jobs whose thread is not running any more (it should never happen; the dashboard says so when it does)."""
    return [s.name for s in _SPECS.values() if s.thread is not None and not s.thread.is_alive()]


def ensure_alive() -> list[str]:
    """Start the thread again for every job whose thread died. Returns the names that were revived."""
    revived = []

    for spec in _SPECS.values():
        if spec.thread is not None and not spec.thread.is_alive() and not _STOP.is_set():
            spec.wake = threading.Event()
            spec.thread = threading.Thread(target=_loop, args=(spec,), name=f"job-{spec.name}", daemon=True)
            spec.thread.start()
            revived.append(spec.name)
            log.warning("job %s: its thread had died - started again", spec.name)

    return revived


def start_all() -> None:
    _DRAINED.clear()

    with session() as db:
        for gone in [j for j in db.scalars(select(Job)) if j.name not in _SPECS]:       # a job that was merged or switched off must not stay in the list as stale
            db.delete(gone)

        for spec in _SPECS.values():
            job = db.get(Job, spec.name)

            if job is None:
                db.add(Job(name=spec.name, interval=spec.interval))
            else:
                if job.running and not spec.cut:          # it was in the middle of a run when the panel went down: that run never ended, and the log says so
                    from .services.events import emit

                    emit(db, "warn", "jobs", f"Job {spec.name} was cut off by a restart in the middle of its run", spec.name, outcome="incomplete", detail=f"The run started at {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(job.last_start or 0))}.", actor="panel", op=f"job:{spec.name}")

                job.interval = spec.interval
                job.running = False

    for spec in _SPECS.values():
        spec.wake = threading.Event()
        spec.thread = threading.Thread(target=_loop, args=(spec,), name=f"job-{spec.name}", daemon=True)
        spec.thread.start()

    log.info("jobs started: %s", ", ".join(_SPECS))


def trigger(name: str) -> None:
    """Make a job run on its next tick, now."""
    spec = _SPECS.get(name)

    if spec is None:
        raise KeyError(name)

    if spec.wake is not None:
        spec.wake.set()


def stopping() -> bool:
    """True once shutdown began: a check that fails now failed because of the restart, not the server."""
    return _STOP.is_set()


def stop_all(wait_seconds: float = 40) -> None:
    """Stop the loops and give running jobs time to finish, so a restart does not leave half-done
    checks (the systemd unit uses KillMode=mixed so the ssh children live until the process exits)."""
    _STOP.set()

    if _DRAINED.is_set():
        return

    _DRAINED.set()

    for spec in _SPECS.values():
        if spec.wake is not None:
            spec.wake.set()

    deadline = time.time() + wait_seconds

    for spec in _SPECS.values():
        if spec.thread is not None and not spec.cut and spec.thread.is_alive():
            spec.thread.join(max(0.0, deadline - time.time()))

    still = [s.name for s in _SPECS.values() if s.thread is not None and not s.cut and s.thread.is_alive()]

    if still:
        log.warning("jobs still running at shutdown: %s", ", ".join(still))
