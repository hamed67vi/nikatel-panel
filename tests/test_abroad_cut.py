"""1.69.435 - an Iran server whose address is open only inside Iran ("Iran access") says so on its card, and since when.

The owner, 2026-12-30: "when the IP of an Iran server has become Iran access, tell me inside the panel, or put a mark on the server - I cannot see it myself, its tunnel is connected." One server had
been closed from abroad for 31 hours; its tunnels dial out, so everything inside Iran went on working and nothing looked wrong."""
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from nikatel.db import session
from nikatel.models import Event, Server
from nikatel.services import abroadcut, pulse

WEB = Path(__file__).resolve().parents[1] / "nikatel" / "web"
NODE = shutil.which("node")
NOTE = pulse.IRAN_ONLY + " (seen by its tunnels: the link of its tunnel to FI answers)"


def test_the_mark_begins_at_once_is_told_after_half_an_hour_and_goes_when_the_address_has_answered_again():
    step, t0 = abroadcut.step, 1_000_000
    m, say = step(None, True, t0)
    assert m == {"since": t0, "told": 0} and say == ""                                       # (the card shows it at once; the Log waits)
    assert step(m, True, t0 + abroadcut.TELL_AFTER - 1) == (m, "")
    m2, say = step(m, True, t0 + abroadcut.TELL_AFTER)
    assert say == "cut" and m2 == {"since": t0, "told": t0 + abroadcut.TELL_AFTER}
    assert step(m2, True, t0 + 90000) == (m2, "")                                            # (told once: the card carries it from here)
    gone, say = step(m2, False, t0 + 90000)
    assert say == "" and gone == {**m2, "clear": t0 + 90000}                                 # (it answers again - for a moment, so far)
    assert step(gone, True, t0 + 90100) == (m2, "")                                          # (cut again: the same cut, not a new one)
    assert step(gone, False, t0 + 90000 + abroadcut.CLEAR_AFTER) == (None, "fine")
    assert step({"since": t0, "told": 0, "clear": t0 + 60}, False, t0 + 60 + abroadcut.CLEAR_AFTER) == (None, "")          # (a short cut that was never told ends without a word)
    assert step(None, False, t0) == (None, "") and step(None, True, t0, began=t0 - 5000) == ({"since": t0 - 5000, "told": t0}, "cut")          # (it was cut long before this version started)


def _servers():
    with session() as db:
        db.add(Server(name="abc01", host="203.0.113.1", role="iran", enabled=True, online=True, last_error=NOTE))
        db.add(Server(name="abc02", host="203.0.113.2", role="iran", enabled=True, online=True, last_error=""))
        db.add(Server(name="klm01", host="203.0.113.3", role="iran", enabled=True, online=False, last_error="ssh connection lost"))
        db.add(Server(name="DE1", host="198.51.100.1", role="foreign", enabled=True, online=True, last_error=NOTE))


def _mark(name):
    with session() as db:
        return (db.query(Server).filter_by(name=name).one().extra or {}).get("abroad_cut")


def _log():
    with session() as db:
        return [(e.level, e.text) for e in db.query(Event).order_by(Event.id) if "Iran" in e.text and "is on:" not in e.text]


def test_the_job_marks_only_an_iran_server_that_is_cut_from_abroad_and_says_it_once_in_the_log():
    _servers()
    abroadcut.run()
    assert _mark("abc01")["told"] == 0 and abs(_mark("abc01")["since"] - time.time()) < 5 and _mark("abc02") is None and _mark("klm01") is None and _mark("DE1") is None and _log() == []

    with session() as db:                                   # (half an hour later)
        s = db.query(Server).filter_by(name="abc01").one()
        s.extra = {**s.extra, "abroad_cut": {"since": int(time.time()) - abroadcut.TELL_AFTER - 5, "told": 0}}

    abroadcut.run()
    abroadcut.run()
    log = _log()
    assert len(log) == 1 and log[0][0] == "warn" and "abc01" in log[0][1] and "open only inside Iran for 30 minutes" in log[0][1] and "needs a new IP" in log[0][1] and "«Iran access»" in log[0][1]

    with session() as db:                                   # (the address answers from abroad again)
        db.query(Server).filter_by(name="abc01").one().last_error = ""

    abroadcut.run()
    assert "clear" in _mark("abc01") and len(_log()) == 1

    with session() as db:
        s = db.query(Server).filter_by(name="abc01").one()
        s.extra = {**s.extra, "abroad_cut": {**s.extra["abroad_cut"], "clear": int(time.time()) - abroadcut.CLEAR_AFTER - 5}}

    abroadcut.run()
    assert _mark("abc01") is None and _log()[-1][0] == "ok" and "reachable from abroad again" in _log()[-1][1]


def test_a_server_that_was_cut_before_this_version_started_keeps_the_time_the_pulse_wrote():
    _servers()
    began = int(time.time()) - 31 * 3600

    with session() as db:
        db.add(Event(ts=began - 9000, level="warn", domain="servers", text=f"Server abc01 is on: {NOTE}.", ref="abc01"))
        db.add(Event(ts=began, level="warn", domain="servers", text=f"Server abc01 is on: {NOTE}.", ref="abc01"))
        db.add(Event(ts=began + 500, level="warn", domain="servers", text=f"Server abc02 is on: {NOTE}.", ref="abc02"))

    abroadcut.run()
    assert _mark("abc01")["since"] == began and _mark("abc01")["told"] > 0                    # (half an hour is long over: the Log says it at the first look)
    assert len(_log()) == 1 and "for 31 hours" in _log()[0][1]


def _function(src: str, head: str) -> str:
    start = src.index(head)
    depth, i = 0, src.index("{", start)

    while True:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1

            if depth == 0:
                return src[start:i + 1]

        i += 1


CARD = r"""
globalThis.window = {};
const noLogin = () => false;
const NOW = Date.now() / 1000;
const NOTE = %(note)s;
const mk = (role, extra) => ({id: 1, name: "abc01", role, enabled: true, online: true, last_error: NOTE, facts: {}, extra});
%(src)s
globalThis.state = {serversCache: [], tunnelsCache: []};
const tags = s => labIssues(s).map(i => [i.sev, i.txt, !!i.path]);
console.log(JSON.stringify({fresh: tags(mk("iran", {})), hours: tags(mk("iran", {abroad_cut: {since: NOW - 31 * 3600}})), mins: tags(mk("iran", {abroad_cut: {since: NOW - 25 * 60}})),
  foreign: tags(mk("foreign", {abroad_cut: {since: NOW - 31 * 3600}})), tip: labIssues(mk("iran", {abroad_cut: {since: NOW - 31 * 3600}}))[0].tip}));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_card_says_iran_access_and_how_long():
    lab, app = (WEB / "lab.js").read_text(encoding="utf-8"), (WEB / "app.js").read_text(encoding="utf-8")
    src = "\n".join([re.search(r"^const srvBusy = s =>.*$", app, re.MULTILINE).group(0), re.search(r"^const labPeerRebooting = .*$", lab, re.MULTILINE).group(0), _function(lab, "function labIssues(s) {")])
    out = subprocess.run([NODE, "-e", CARD.replace("%(src)s", src).replace("%(note)s", json.dumps(NOTE))], check=False, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout)
    assert r["fresh"] == [["bad", "Iran access", True]] and r["hours"] == [["bad", "Iran access 31h", True]] and r["mins"] == [["bad", "Iran access 25m", True]]
    assert r["foreign"] == [["warn", "Cut from panel", True]]                                # (a foreign server is another matter, as before)
    assert "open only inside Iran" in r["tip"] and "for 31h" in r["tip"] and "change its IP" in r["tip"] and "keep working inside Iran" in r["tip"]


def test_the_job_is_registered():
    assert 'jobs.register("abroadcut", abroadcut.EVERY, abroadcut.run)' in (Path(__file__).resolve().parents[1] / "nikatel" / "main.py").read_text(encoding="utf-8")
