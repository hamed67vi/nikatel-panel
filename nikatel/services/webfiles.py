"""The files of the web page and when they changed.

The page links its scripts and stylesheets with their change time (`/static/app.js?v=1796515738`), so a deploy never shows an old copy to a page that is LOADED. A page that stays OPEN across an
update keeps the old scripts in memory and goes on drawing the old screens, so it has to learn that the files changed: `newest()` is the latest change time of all of them, `/api/health` tells it to a
signed-in page, and web/verwatch.js compares it with the change times the page itself was loaded with (the owner, 2026-12-06: the panel was updated, his open page still showed the three old boxes).

The list of the files is main.py's `_STAMPED` (the tests of the page read it there, and a new file of the page is added to it as always); main.py hands it over with `register()`."""
from __future__ import annotations

import time
from collections.abc import Iterable
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
_LOOK_EVERY = 5          # seconds: monitors ask for /api/health often, and 50 stat calls each time would be for nothing
_names: list[str] = []
_seen = {"at": 0.0, "value": 0}


def register(names: Iterable[str]) -> None:
    """The files index.html links with `?v=` (main.py calls this once, when it is loaded)."""
    _names[:] = list(names)
    _seen["value"] = 0


def names() -> list[str]:
    return list(_names)


def stamp(name: str) -> int:
    """When one file of the page changed (0 when it is not there)."""
    try:
        return int((WEB / name).stat().st_mtime)
    except OSError:
        return 0


def newest() -> int:
    """The latest change time of all the stamped files: it changes with every deploy that changes a file of the page (0 before main.py has registered the list)."""
    now = time.monotonic()

    if not _seen["value"] or now - _seen["at"] > _LOOK_EVERY:
        _seen["at"], _seen["value"] = now, max((stamp(n) for n in _names), default=0)

    return int(_seen["value"])
