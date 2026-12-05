"""Housekeeping: finished repair stories older than 90 days go (they are in the log), running ones and recent ones stay - and the log itself is never trimmed; a story that a restart left open for good is closed first."""
import time

from nikatel.db import session
from nikatel.models import ActionLog, Event
from nikatel.services import housekeeping


def test_old_stories_go_but_the_log_keeps_every_row(client):
    now = int(time.time())

    with session() as db:
        db.add(Event(ts=now - 400 * 86400, level="info", domain="system", text="a year ago"))
        db.add(Event(ts=now - 3600, level="info", domain="system", text="new"))
        db.add(ActionLog(ts=now - 100 * 86400, ref="t1", action="fix", source="auto", ok=True, finished_at=now - 100 * 86400 + 30, story=["old, finished"]))
        db.add(ActionLog(ts=now - 2 * 3600, ref="t2", action="build", source="manual", ok=None, finished_at=0, story=["still running"]))
        db.add(ActionLog(ts=now - 86400, ref="t3", action="fix", source="auto", ok=False, finished_at=now - 86400 + 30, story=["recent"]))
        db.add(ActionLog(ts=now - 100 * 86400, ref="t4", action="build", source="manual", ok=None, finished_at=0, story=["open for 100 days: the run that had it was stopped by a restart"]))

    r = housekeeping.trim(now)
    assert r["events_removed"] == 0 and r["actions_removed"] == 2 and r["orphans_closed"] == 1          # (t4 was closed, and then it is as old as t1)

    with session() as db:
        assert sorted(e.text for e in db.query(Event).all() if e.text in ("a year ago", "new")) == ["a year ago", "new"]      # the log is for ever
        assert sorted(a.ref for a in db.query(ActionLog).all() if a.ref in ("t1", "t2", "t3", "t4")) == ["t2", "t3"]

    housekeeping.run()          # the job itself: trim + the hung runs + checkpoint, never raises
