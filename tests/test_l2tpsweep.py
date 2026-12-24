"""The sweep of the ended L2TP accounts (services/l2tpsweep.py). The owner, 2026-12-24: "the L2TP subscriptions whose end is more than two weeks ago are deleted by themselves". No test touches a server."""
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from nikatel.db import session
from nikatel.models import Event
from nikatel.services import backup, l2tp, l2tpsweep, settings

WEB = Path(__file__).resolve().parent.parent / "nikatel" / "web"
DAY = 86400


def acc(name, days, **over):
    """An account whose end is `days` days from now (None = no end date)."""
    return {"user": name, "expires": None if days is None else time.time() + days * DAY, "online": 0, **over}


class World:
    """A fake entry and a fake backup."""

    def __init__(self, monkeypatch, accounts):
        self.accounts = {a["user"]: a for a in accounts}
        self.log = []
        self.read_only = False
        self.entry_ok, self.backup_ok, self.renewed, self.stuck = True, True, {}, set()
        monkeypatch.setattr(l2tp, "_read_entry", lambda c, now: ({"ok": self.entry_ok}, [dict(a) for a in self.accounts.values()] if self.entry_ok else [], []))
        monkeypatch.setattr(l2tp, "_call", self.call)
        monkeypatch.setattr(l2tpsweep, "get_settings", lambda: SimpleNamespace(read_only=self.read_only))          # (the panel of the tests is read-only)
        monkeypatch.setattr(l2tpsweep.jobs, "stopping", lambda: False)
        monkeypatch.setattr(backup, "run", self.backup)
        settings.put("l2tp", {"entry_id": 1, "sweep_days": 14})

    def call(self, cmd, args):
        name = args[0]
        self.log.append((cmd, name))

        if cmd == "show":
            return {"user": name, "expires": self.renewed.get(name, self.accounts[name]["expires"])}

        assert cmd == "del"

        if name in self.stuck:
            raise ValueError("busy")

        del self.accounts[name]
        return {"ok": True}

    def backup(self, **kw):
        assert kw == {"send": False, "part": "l2tp", "auto": "part"}
        self.log.append(("backup", ""))
        return {"ok": self.backup_ok, "error": "" if self.backup_ok else "no passphrase set"}

    def did(self, what):
        return [n for c, n in self.log if c == what]


def test_only_an_end_date_more_than_two_weeks_ago_is_due():
    now = time.time()
    rows = [acc("old", -14.1), acc("fresh", -13.9), acc("alive", 3), acc("endless", None), acc("zero", None, expires=0), acc("connected", -20, online=1), acc("used_up", 5, over=True, state="over"), acc("off", 5, state="disabled")]
    assert l2tpsweep.due(rows, now, 14) == ["old"]
    assert l2tpsweep.due(rows, now, 0) == []


def test_the_old_ones_go_after_a_backup(monkeypatch):
    w = World(monkeypatch, [acc("old", -14.1), acc("older", -40), acc("fresh", -2), acc("alive", 9)])
    l2tpsweep.run()
    assert w.log[0] == ("backup", "") and w.did("del") == ["old", "older"] and sorted(w.accounts) == ["alive", "fresh"]

    with session() as db:
        e = [x.text for x in db.query(Event).all() if "ended more than 14 days ago" in x.text]

    assert len(e) == 1 and "old, older" in e[0]


def test_no_backup_no_deletion(monkeypatch):
    w = World(monkeypatch, [acc("old", -15)])
    w.backup_ok = False
    l2tpsweep.run()
    assert w.did("del") == []


def test_one_that_was_renewed_in_the_meantime_stays(monkeypatch):
    w = World(monkeypatch, [acc("old", -15), acc("back", -15)])
    w.renewed["back"] = time.time() + 30 * DAY
    l2tpsweep.run()
    assert w.did("del") == ["old"]


def test_an_entry_that_does_not_answer_changes_nothing(monkeypatch):
    w = World(monkeypatch, [acc("old", -15)])
    w.entry_ok = False
    l2tpsweep.run()
    assert w.log == []


def test_one_that_cannot_be_deleted_does_not_hold_the_rest(monkeypatch):
    w = World(monkeypatch, [acc("a_stuck", -15), acc("old", -15)])
    w.stuck.add("a_stuck")
    l2tpsweep.run()
    assert list(w.accounts) == ["a_stuck"]


@pytest.mark.parametrize("conf", [{"sweep_days": 0}, {"entry_id": 0}])
def test_the_switch_and_a_panel_without_l2tp(monkeypatch, conf):
    w = World(monkeypatch, [acc("old", -15)])
    settings.put("l2tp", conf)
    l2tpsweep.run()
    assert w.log == []


def test_a_read_only_panel_deletes_nothing(monkeypatch):
    w = World(monkeypatch, [acc("old", -15)])
    w.read_only = True
    l2tpsweep.run()
    assert w.log == []


def test_the_page_says_when_and_two_weeks_is_the_default():
    assert "l2SweepNote(a)" in (WEB / "l2tp.js").read_text(encoding="utf-8") and settings.DEFAULTS["l2tp"]["sweep_days"] == 14
