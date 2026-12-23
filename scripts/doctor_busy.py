#!/usr/bin/env python3
"""doctor_busy.py <the live database> - one line that says what the Doctor does RIGHT NOW that a restart of the panel would cut in the middle ("" when nothing): the builds and removals of tunnels and the
replacement of a server that run (`action_log` rows without an end). scripts/deploy.sh asks it before the restart of an Update (1.69.390) and waits for the line to be empty.
Read-only, the standard library only (it must answer whatever the new code is), and silent on every error: a question that cannot be asked holds no Update.
Not counted: test tunnels of a survey (they are removed again anyway), standby builds (the standby job builds them again), rows older than MAX_AGE (a build never takes that long: its row was left behind)."""
import re
import sqlite3
import sys
import time

KINDS = {"build": "building", "delete": "removing", "replace": "replacing the server of"}
MAX_AGE = 900


def busy(path: str, now: float | None = None) -> str:
    now = time.time() if now is None else now
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)

    try:
        rows = db.execute("select action, ref from action_log where ok is null and dry_run = 0 and action in ('build', 'delete', 'replace') and ts >= ? and ref not like 'test%' order by id limit 3",
                          (int(now) - MAX_AGE,)).fetchall()
    finally:
        db.close()

    return ", ".join(f"{KINDS[a]} {re.sub(r'[^A-Za-z0-9._-]', '', str(ref))[:40]}" for a, ref in rows)


if __name__ == "__main__":
    try:
        print(busy(sys.argv[1] if len(sys.argv) > 1 else "/var/lib/nikatel/data/nikatel.db"))
    except (sqlite3.Error, OSError, ValueError):
        print()
