"""The log (the Log box of the dashboard): everything is written, nothing is deleted, failed and unfinished operations are rows, and it can be searched and filtered."""
import logging
import time

from nikatel import jobs
from nikatel.db import session
from nikatel.models import ActionLog, Event, Job
from nikatel.services import events, logcapture, oplog


def _rows(**where):
    with session() as db:
        q = db.query(Event)

        for k, v in where.items():
            q = q.filter(getattr(Event, k) == v)

        return list(q.order_by(Event.id).all())


def _log_row(db_text: str):
    logcapture.flush()
    return [e for e in _rows() if db_text in e.text]


# ---------------------------------------------------------------- the rows themselves
def test_emit_keeps_all_of_a_long_text_and_who_did_it(client):
    long = "x" * 3000

    with session() as db:
        events.emit(db, "bad", "tunnels", long, "t1", outcome="failed", detail="step 1\nstep 2", actor="admin", op="action:7")

    e = _rows(ref="t1")[0]
    assert len(e.text) == events.MAX_TEXT and e.text.endswith("…")
    assert e.detail.startswith(long) and e.detail.endswith("step 1\nstep 2")          # nothing was cut off: the whole sentence is in the detail
    assert (e.outcome, e.actor, e.op) == ("failed", "admin", "action:7")


def test_the_panel_writes_its_start_and_an_unclean_stop(client):
    logcapture.flush()
    assert next(e.text for e in _rows(op="lifecycle:start")).startswith("The panel started")

    from nikatel.main import _log_boot

    _log_boot(False)          # a second start with no "stopped" between: the last run did not end cleanly
    bad = _rows(op="lifecycle:unclean")
    assert len(bad) == 1 and bad[0].outcome == "incomplete" and bad[0].level == "warn"


# ---------------------------------------------------------------- the operations
def test_a_run_is_logged_when_it_starts_and_when_it_ends_or_fails(client):
    with session() as db:
        ok = ActionLog(ref="de1-ir1", action="fix", source="auto", story=["Starting…"])
        bad = ActionLog(ref="de2-ir1", action="build", source="manual", story=["Starting…"])
        db.add_all([ok, bad])

    assert {e.text for e in _rows(domain="actions", op=f"action:{ok.id}")} == {"Started: Repair of de1-ir1"}

    with session() as db:
        a, b = db.get(ActionLog, ok.id), db.get(ActionLog, bad.id)
        a.story, a.ok, a.finished_at = [*a.story, "Restarted both sides."], True, int(time.time())
        b.story, b.ok, b.finished_at = [*b.story, "Stopped: the foreign server does not answer on SSH."], False, int(time.time())

    done = next(e for e in _rows(op=f"action:{ok.id}") if e.text.startswith("Finished"))
    assert done.level == "ok" and done.outcome == "" and "Restarted both sides." in done.detail and done.actor == "auto"
    failed = next(e for e in _rows(op=f"action:{bad.id}") if e.outcome == "failed")
    assert failed.level == "bad" and failed.text == "Failed: Building de2-ir1. Reason: the foreign server does not answer on SSH." and "Starting…" in failed.detail

    with session() as db:          # a later change of the same row (more story) is not a second end
        a = db.get(ActionLog, ok.id)
        a.story = [*a.story, "late line"]

    assert len([e for e in _rows(op=f"action:{ok.id}") if e.text.startswith("Finished")]) == 1


def test_a_run_that_only_looks_is_logged_only_when_it_fails(client):
    with session() as db:
        a = ActionLog(ref="x1", action="observe", source="auto", story=["Starting…"])
        b = ActionLog(ref="x2", action="observe", source="auto", story=["Starting…"])
        db.add_all([a, b])

    with session() as db:
        db.get(ActionLog, a.id).ok, db.get(ActionLog, a.id).finished_at = True, int(time.time())
        db.get(ActionLog, b.id).ok, db.get(ActionLog, b.id).finished_at = False, int(time.time())

    assert _rows(op=f"action:{a.id}") == []                      # a successful look: nothing to say
    assert [e.outcome for e in _rows(op=f"action:{b.id}")] == ["failed"]


def test_a_run_without_an_end_is_marked_not_finished_once(client):
    now = int(time.time())

    with session() as db:
        db.add(ActionLog(ts=now - 4 * 3600, ref="t9", action="build", source="manual", story=["Starting…", "Copying the files…"]))
        db.add(ActionLog(ts=now - 60, ref="t10", action="build", source="manual", story=["Starting…"]))

    assert oplog.sweep_unfinished("It has been running for hours.", 3 * 3600) == 1          # only the old one
    inc = _rows(outcome="incomplete", ref="t9")[0]
    assert inc.text == "Not finished: Building t9. It has been running for hours." and "Copying the files…" in inc.detail and inc.level == "warn"
    assert oplog.sweep_unfinished("The panel was restarted while it was running.") == 1       # the other one (t9 is marked already)
    assert len(_rows(outcome="incomplete", ref="t9")) == 1


def test_a_job_cut_off_by_a_restart_is_logged(client):
    jobs.register("unit-job", 60, lambda: None)

    with session() as db:
        db.add(Job(name="unit-job", interval=60, running=True, last_start=int(time.time()) - 30))

    jobs.start_all()
    jobs._STOP.set()          # (the loops of the started jobs end at once)
    row = _rows(op="job:unit-job")[0]
    assert row.outcome == "incomplete" and "cut off by a restart" in row.text and row.domain == "jobs"
    jobs._STOP.clear()


# ---------------------------------------------------------------- the errors of the code
def test_warnings_and_errors_of_the_code_are_rows_with_their_traceback(client):
    log = logging.getLogger("tunnels")
    log.warning("the link flaps on %s", "de3-ir2")

    try:
        raise RuntimeError("boom password=hunter2")
    except RuntimeError:
        logging.getLogger("jobs").exception("job %s failed", "doctor")

    logging.getLogger("events").warning("never copied")           # an event is a row already
    logging.getLogger("sqlalchemy.engine").error("a library")
    logging.getLogger("tunnels").info("only a note")
    logcapture.flush()
    rows = _rows()
    warn = next(e for e in rows if e.text == "the link flaps on de3-ir2")
    assert (warn.level, warn.domain, warn.outcome, warn.op) == ("warn", "tunnels", "", "log:tunnels")
    err = next(e for e in rows if e.text == "job doctor failed")
    assert (err.level, err.domain, err.outcome, err.ref) == ("bad", "jobs", "failed", "doctor")
    assert "RuntimeError" in err.detail and "hunter2" not in err.detail and "<hidden>" in err.detail      # the secret is masked in the log, like in the text file
    assert not [e for e in rows if e.text in ("never copied", "a library", "only a note")]


# ---------------------------------------------------------------- the requests
def test_requests_that_change_something_or_fail_are_rows(client):
    assert client.post("/api/setup/dismiss").status_code == 200
    assert client.get("/api/no-such-page").status_code == 404
    assert client.post("/api/no-such-page", json={}).status_code in (404, 405)
    assert client.get("/api/events?limit=1").status_code == 200           # a read that works: nothing written
    logcapture.flush()
    rows = _rows()
    done = next(e for e in rows if e.op == "http:POST /api/setup/dismiss")
    assert (done.domain, done.level, done.outcome, done.actor) == ("audit", "info", "", "admin") and done.text.startswith("Request POST /api/setup/dismiss done in ")
    miss = next(e for e in rows if e.op == "http:GET /api/no-such-page")
    assert (miss.domain, miss.level, miss.outcome) == ("api", "warn", "failed") and miss.text.startswith("Request GET /api/no-such-page failed with 404:")
    post = next(e for e in rows if e.op == "http:POST /api/no-such-page")
    assert post.domain == "audit" and post.outcome == "failed" and "Request id:" in post.detail
    assert not [e for e in rows if e.op == "http:GET /api/events"]
    assert not [e for e in rows if "/api/auth/" in e.op]                  # signing in has its own ("security") rows
    assert not [e for e in rows if e.op == "log:http" and "no-such-page" in e.text]      # (the same failure is not written twice)


# ---------------------------------------------------------------- reading it
def _fill():
    now = int(time.time())

    with session() as db:
        for i, (lvl, dom, text, ref, out, ago) in enumerate([
            ("ok", "tunnels", "Tunnel de1-ir1 is up again", "de1-ir1", "", 50),
            ("bad", "tunnels", "Tunnel de2-ir1 went down: the foreign side does not answer", "de2-ir1", "", 40),
            ("bad", "actions", "Failed: Repair of de2-ir1. Reason: nothing answers", "de2-ir1", "failed", 30),
            ("warn", "actions", "Not finished: Building de4-ir1. The panel was restarted while it was running.", "de4-ir1", "incomplete", 20),
            ("info", "servers", "Server ir7 added", "ir7", "", 10),
            ("info", "audit", "Request POST /api/servers done in 90 ms", "", "", 5),
        ]):
            db.add(Event(ts=now - ago * 3600, level=lvl, domain=dom, text=text, ref=ref, outcome=out, detail="the steps: look, restart" if out else "", actor="admin" if dom == "audit" else ""))

    return now


def _ids(r):
    return [e["text"] for e in r.json()["events"]]


def test_search_category_kind_and_time_filters(client):
    now = _fill()
    base = len(client.get("/api/events?limit=500").json()["events"])
    r = client.get("/api/events?domain=tunnels")
    assert r.json()["total"] == 2 and _ids(r)[0].startswith("Tunnel de2-ir1")              # newest first
    assert client.get("/api/events?kind=failed").json()["total"] == 1
    assert client.get("/api/events?kind=incomplete").json()["total"] == 1
    assert client.get("/api/events?kind=problems&domain=actions").json()["total"] == 2
    assert client.get("/api/events?kind=errors&domain=tunnels").json()["total"] == 1
    assert client.get("/api/events?kind=success&domain=tunnels").json()["total"] == 1
    assert client.get("/api/events?kind=nonsense").status_code == 400
    assert client.get("/api/events?q=de2-ir1").json()["total"] == 2                          # in the sentence and in the reference
    assert client.get("/api/events?q=de2-ir1 failed").json()["total"] == 1                   # every word must be found
    assert client.get("/api/events?q=look restart").json()["total"] == 2                     # in the technical detail
    assert client.get("/api/events?q=100%25").json()["total"] == 0                           # a % is a letter, not a wildcard
    assert client.get("/api/events?q=admin&domain=audit").json()["total"] == 1               # who did it (the failed read above is a row of the log too: category "api")
    assert client.get("/api/events?actor=admin&kind=info").json()["total"] == 1
    assert client.get(f"/api/events?since={now - 35 * 3600}&until={now - 15 * 3600}").json()["total"] == 2
    assert base >= 6


def test_paging_by_cursor_and_by_offset(client):
    _fill()
    all_ids = [e["id"] for e in client.get("/api/events?limit=500&domain=tunnels").json()["events"]] + [e["id"] for e in client.get("/api/events?limit=500&domain=actions").json()["events"]]
    first = client.get("/api/events?limit=2&kind=problems").json()
    assert len(first["events"]) == 2 and first["total"] >= 3
    nxt = client.get(f"/api/events?limit=2&kind=problems&before={first['events'][-1]['id']}").json()
    assert nxt["events"][0]["id"] < first["events"][-1]["id"]
    assert [e["id"] for e in client.get("/api/events?limit=2&kind=problems&offset=2").json()["events"]] == [e["id"] for e in nxt["events"]]
    newest = first["events"][0]["id"]
    assert client.get(f"/api/events?after={newest}&kind=problems").json()["events"] == []          # nothing newer: what the live box asks every few seconds
    assert all_ids


def test_summary_counts_follow_the_filters(client):
    _fill()
    s = client.get("/api/events/summary").json()
    assert s["domains"]["tunnels"] == 2 and s["domains"]["actions"] == 2
    assert s["kinds"]["failed"] == 1 and s["kinds"]["incomplete"] == 1 and s["kinds"]["all"] == s["total"] == s["all_rows"]
    t = client.get("/api/events/summary?domain=tunnels").json()
    assert t["kinds"]["all"] == 2 and t["kinds"]["errors"] == 1 and t["domains"]["tunnels"] == 2 and t["domains"]["actions"] == 2          # a chip's number does not shrink when the category is chosen
    f = client.get("/api/events/summary?kind=failed").json()
    assert f["domains"] == {"actions": 1} and f["total"] == 1 and f["kinds"]["all"] >= 6                                                      # and a kind's number does not shrink when the kind is chosen
    assert s["first_ts"] > 0 and s["last_id"] > 0


def test_one_row_has_its_detail_and_the_list_has_only_a_flag(client):
    _fill()
    row = next(iter(client.get("/api/events?kind=failed").json()["events"]))
    assert row["has_detail"] is True and "detail" not in row
    full = client.get(f"/api/events/{row['id']}").json()["event"]
    assert full["detail"] == "the steps: look, restart" and full["outcome"] == "failed"
    assert client.get("/api/events/99999999").status_code == 404


def test_export_is_a_csv_of_everything_that_matches_and_safe_in_a_spreadsheet(client):
    _fill()

    with session() as db:
        db.add(Event(ts=int(time.time()), level="info", domain="system", text="=HYPERLINK(\"http://x\")", ref="r,1"))

    r = client.get("/api/events/export?domain=system")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv") and "attachment" in r.headers["content-disposition"]
    body = r.content.decode("utf-8-sig")
    lines = body.strip().splitlines()
    assert lines[0].startswith("id,time (UTC),level,category,result,who,about,text,detail,produced by")
    assert any("'=HYPERLINK" in ln for ln in lines) and not any(ln.split(",")[7:8] == ["=HYPERLINK"] for ln in lines)          # a formula is shown as text
    assert '"r,1"' in body                                                                                                          # a comma inside a cell is quoted
    every = client.get("/api/events/export").content.decode("utf-8-sig").strip().splitlines()
    assert len(every) - 1 == client.get("/api/events/summary").json()["all_rows"]                                                   # not one page: all of it


def test_the_log_needs_a_sign_in(client):
    from fastapi.testclient import TestClient

    from nikatel.main import create_app

    with TestClient(create_app(run_jobs=False)) as anon:
        for p in ("/api/events", "/api/events/summary", "/api/events/export", "/api/events/1"):
            assert anon.get(p).status_code == 401


def test_the_log_writer_stops_at_once():
    """The tests (and a restart of the panel) start and stop the writer thread: it must not sit out its one-second wait for a row - that once made the whole suite twice as slow."""
    logcapture.stop()          # (the client of an earlier test may have left one)
    logcapture.start()
    t0 = time.time()
    logcapture.stop()
    assert time.time() - t0 < 0.5
