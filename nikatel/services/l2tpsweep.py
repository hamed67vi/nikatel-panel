"""The sweep of the ended L2TP accounts (1.69.408). The owner, 2026-12-24: "the L2TP subscriptions whose end is more than two weeks ago are deleted by themselves".

Once an hour: an account of the entry whose end date is more than `sweep_days` days ago (settings `l2tp`, 14; 0 = never) is deleted from the entry. Until then it can be renewed as before.
The shop bot closes its own row by itself (its hourly job `settings/l2tpSweep.php` on the bot's server: a row that ended as long ago and whose account is not on the entry any more).

What keeps it safe:
  only the END DATE counts: an account whose traffic is used up or that is switched off, but whose time is not over, stays; so does one with no end date and one with a device connected;
  a backup of the accounts is made first (kept on this server, not sent): no backup, no deletion - the next hour tries again;
  every account is asked for again right before it goes: one that was renewed in the meantime stays.
`due` is pure and tested.

The button "Delete ended" of the L2TP page (1.69.446; the owner, 2027-01-01: "a choice in the panel that I press and the ended accounts are deleted") is `clear_ended`: the same steps for EVERY account whose end
date has passed, without the wait of `sweep_days`. `ended` is pure and tested."""
from __future__ import annotations

import time

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..ssh import SSHError
from . import backup, l2tp, license
from .events import emit

log = get_logger("l2tpsweep")
EVERY = 3600
DAY = 86400
TROUBLE = (SSHError, RuntimeError, ValueError, OSError)


def due(accounts: list[dict], now: float, days: int) -> list[str]:
    """Pure: the names of the accounts whose end is more than `days` days ago. `days` 0 = nothing is ever due."""
    if days < 1:
        return []

    return sorted(a["user"] for a in accounts if isinstance(a.get("expires"), (int, float)) and 0 < a["expires"] < now - days * DAY and not a.get("online"))


def ended(accounts: list[dict], now: float) -> list[str]:
    """Pure: the names of the accounts whose end date has passed, however short ago, and that no device is connected to."""
    return sorted(a["user"] for a in accounts if isinstance(a.get("expires"), (int, float)) and 0 < a["expires"] < now and not a.get("online"))


def _delete(name: str, now: float, days: int) -> bool:
    """One account: asked for again, then deleted. False = it was renewed in the meantime. `days` 0 = the end date itself is the line (the button)."""
    acc = l2tp._call("show", [name])
    row = [{"user": name, "expires": acc.get("expires"), "online": 0}]

    if not (due(row, now, days) if days > 0 else ended(row, now)):
        return False

    l2tp.remove(name)
    return True


def clear_ended() -> dict:
    """The button: every ended account is deleted from the entry now. A backup first (no backup, nothing is deleted); an account renewed in the meantime and one with a device connected stay.
    Answers {deleted, kept, failed}: the names that went, the ones that were renewed meanwhile, the ones the entry refused."""
    c = l2tp.conf()

    if not c.get("entry_id"):
        raise ValueError("L2TP is not set up yet")

    if get_settings().read_only:
        raise ValueError("this panel is read-only: nothing is deleted")

    now = time.time()
    entry, accounts, _ = l2tp._read_entry(c, now)

    if not entry["ok"]:
        raise RuntimeError("the entry did not answer with its list: nothing was deleted")

    old = ended(accounts, now)
    out: dict = {"deleted": [], "kept": [], "failed": []}

    if not old:
        return out

    b = backup.run(send=False, part="l2tp", auto="part")

    if not b.get("ok"):
        raise RuntimeError(f"no backup of the accounts could be made ({str(b.get('error') or 'unknown')[:120]}): nothing was deleted")

    for name in old:
        try:
            out["deleted" if _delete(name, now, 0) else "kept"].append(name)
        except TROUBLE as e:
            out["failed"].append(name)
            log.warning("l2tp clear ended: %s was not deleted: %s", name, str(e)[:160])

    if out["deleted"]:
        with session() as db:
            emit(db, "info", "l2tp", f"L2TP: {len(out['deleted'])} ended account(s) deleted by hand: {', '.join(out['deleted'])}. A backup was made first.", "l2tp.sweep")

    return out


def run() -> None:
    c = l2tp.conf()
    days = int(c.get("sweep_days") or 0)

    if jobs.stopping() or days < 1 or not c.get("entry_id") or get_settings().read_only or not license.has("l2tp"):
        return

    now = time.time()
    entry, accounts, _ = l2tp._read_entry(c, now)

    if not entry["ok"]:          # (an entry that did not answer with its list says nothing about who is on it)
        return

    old = due(accounts, now, days)
    out: list[str] = []

    if not old:
        return

    b = backup.run(send=False, part="l2tp", auto="part")

    if not b.get("ok"):
        log.warning("l2tp sweep: %s ended account(s) wait, no backup could be made: %s", len(old), b.get("error"))
        return

    for name in old:
        if jobs.stopping():
            break

        try:
            if _delete(name, now, days):
                out.append(name)
        except TROUBLE as e:
            log.warning("l2tp sweep: %s was not deleted: %s", name, str(e)[:160])

    if out:
        with session() as db:
            emit(db, "info", "l2tp", f"L2TP: {len(out)} account(s) that ended more than {days} days ago deleted: {', '.join(out)}. A backup was made first.", "l2tp.sweep")
