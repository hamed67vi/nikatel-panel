"""The update of the panel itself: where a run of scripts/deploy.sh stands, whether a newer version exists, and the start of a run.
(The owner, 2026-10-17: "the update is very slow - the percentage starts again when the page is refreshed - and while it is not finished the card says a new update exists".)

  progress   scripts/deploy.sh keeps ONE small file, `update-progress.json` ({run, step, at, from, to, reason}), and replaces it at every step. `progress()` turns it into {state, percent, ...}; between two steps the
             percentage creeps by the clock of the SERVER, so every page, every tab and every refresh shows the same number, and the restart of the panel in the middle of the run loses nothing.
  status     the answer of GET /api/system/update: what runs, what GitHub has (one `ls-remote`, kept for 30 s) and - first of all - whether a run goes: then it is "updating", never "up to date" and never "a new version
             is available" (the page asks only the progress, a file, while it runs).
  start      downloads the new version (git fetch: the files of the running panel are NOT touched), lays it out in a folder of its own (`stage`), writes the first step and starts the deploy.sh of the new version in
             its own unit. That script checks the copy and moves the running panel to exactly the commit it checked, only at the moment of the restart (1.69.442: until then a page that was loaded during the update
             got the new files from the old panel, and a reboot in the middle started a version nobody had checked).

The pure helpers (`percent_of`, `progress`, `version_key`) carry the decisions and are tested."""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .. import __version__
from ..config import get_settings
from ..log import get_logger

log = get_logger("updater")
STATE_DIR = get_settings().data_dir.parent          # next to the data directory (the live panel: /var/lib/nikatel). NOT a fixed path: a second panel or a test run with its own data directory must never write the
                                                    # progress and the log of the LIVE panel (2026-10-20: a robustness run called the update route and the live About page said "the last update did not finish")
PROGRESS_FILE = STATE_DIR / "update-progress.json"
LOG_FILE = STATE_DIR / "update.log"
STAGE = STATE_DIR / "update-stage"          # the new version while it is checked (root only, like the whole directory)
SRC = Path(__file__).resolve().parent.parent.parent
STALE_AFTER = 420            # seconds a step may stay the last one written: a restart waits up to 60 s and the health check 90 s, and every step writes its own time
REMOTE_KEEP = 30             # seconds the answer of GitHub is kept
STEPS = {                    # step: (percent where it starts, percent where the next one starts, seconds it usually takes) - the percentage creeps from the first towards the second and stops short of it
    "download": (2, 12, 3), "checks": (12, 30, 4), "install": (30, 52, 6), "wait": (52, 55, 90), "restart": (55, 85, 8), "health": (85, 99, 6), "rollback": (90, 98, 20),
}                            # wait: only while a command of a PasarGuard update runs on a node (services/pg_safe.py STEP_FILE) - deploy.sh lets it finish before the restart
_remote: dict = {"at": 0.0, "head": "", "tag": "", "ok": False}
_START_LOCK = threading.Lock()


def percent_of(step: str, age: float) -> float:
    """Pure: how far a run is, `age` seconds into `step` - creeping from where the step starts towards where the next one starts, and never reaching it."""
    a, b, tau = STEPS.get(step, STEPS["download"])
    return round(min(b - 0.5, a + (b - a) * (1 - math.exp(-max(0.0, age) / tau))), 1)


def progress(rec: dict | None, now: float) -> dict:
    """Pure: where the run is, from what deploy.sh wrote - {state: idle | running | done | failed, percent, step, from, to, reason, at}. A run whose last step is older than STALE_AFTER is a run that stopped."""
    step = str((rec or {}).get("step") or "")

    if not rec or not step:
        return {"state": "idle", "percent": 0}

    at = float(rec.get("at") or 0)
    out = {"step": step, "run": rec.get("run"), "from": str(rec.get("from") or ""), "to": str(rec.get("to") or ""), "at": at, "reason": str(rec.get("reason") or "")}

    if step == "done":
        return {**out, "state": "done", "percent": 100}

    if step == "failed":
        return {**out, "state": "failed", "percent": 0, "reason": out["reason"] or "the update stopped"}

    if now - at > STALE_AFTER:
        return {**out, "state": "failed", "percent": 0, "reason": "the update stopped without saying why"}

    return {**out, "state": "running", "percent": percent_of(step, now - at)}


def version_key(v: str) -> tuple[int, ...]:
    """Pure: "1.62.1" as (1, 62, 1) to compare two versions; () for what is not a version."""
    try:
        return tuple(int(x) for x in v.split("."))
    except ValueError:
        return ()


def read_progress(now: float | None = None) -> dict:
    """The run as its file says it ("idle" when there is no file, or it cannot be read)."""
    try:
        rec = json.loads(PROGRESS_FILE.read_text())
    except (OSError, ValueError):
        rec = None

    return progress(rec if isinstance(rec, dict) else None, time.time() if now is None else now)


def write_progress(rec: dict) -> None:
    """Replace the file in one move (a reader never sees half of it); a disk that refuses is logged, the update goes on."""
    try:
        PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PROGRESS_FILE.with_name(PROGRESS_FILE.name + ".tmp")
        tmp.write_text(json.dumps(rec))
        os.replace(tmp, PROGRESS_FILE)
    except OSError as e:
        log.warning("the progress of the update could not be written: %s", e)


def _env() -> dict:
    """git never asks a question here (a password prompt in a service would wait for nobody)."""
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def _git(*args: str, timeout: int = 40) -> str:
    try:
        return subprocess.run(["git", "-C", str(SRC), *args], check=False, capture_output=True, text=True, timeout=timeout, env=_env()).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def https_of(origin: str) -> str:
    """Pure: the https address of a GitHub origin that is written as an SSH address ("" for anything else: another host, or already https). The repository is public, so a read over https needs no key; GitHub's SSH login
    answered "Permission denied (publickey)" about every other time from the panel's host (2026-11-04: "the panel does not update", the card said "Could not reach GitHub")."""
    m = re.match(r"^(?:git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?$", origin.strip())
    return f"https://github.com/{m.group(1)}.git" if m else ""


def _origin_url() -> str:
    """The address of `origin` as the repository's own config file holds it (read from the file: no git process, the rewrite rules of git are not applied)."""
    try:
        text = (SRC / ".git" / "config").read_text(errors="replace")
    except OSError:
        return ""

    m = re.search(r'\[remote "origin"\][^\[]*?^\s*url\s*=\s*(\S+)', text, re.MULTILINE | re.DOTALL)
    return m.group(1) if m else ""


def _ls_remote(*refs: str, timeout: int = 10) -> str:
    """`git ls-remote` of GitHub: over https first when the origin is written as an SSH address (a public repository, no key, answers in a second), over the origin itself when that gives nothing."""
    alt = https_of(_origin_url())

    for target in ([alt] if alt else []) + ["origin"]:
        out = _git("ls-remote", target, *refs, timeout=timeout)

        if out:
            return out

    return ""


def _repo_url() -> str:
    """The web address of the GitHub repository the panel was installed from ("" when it is not GitHub)."""
    m = re.match(r"^(?:https?://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?$", _git("remote", "get-url", "origin"))
    return f"https://github.com/{m.group(1)}" if m else ""


def remote() -> dict:
    """What GitHub has - {head, tag, ok}: the newest commit and the highest version tag from ONE `ls-remote` (kept 30 s). When GitHub cannot be reached the last answer stays and `ok` is false."""
    now = time.time()

    if now - _remote["at"] < REMOTE_KEEP:
        return dict(_remote)

    head, best = "", ()

    for ln in _ls_remote("HEAD", "refs/tags/v*").splitlines():
        sha, _, ref = ln.partition("\t")
        m = re.fullmatch(r"refs/tags/v(\d+)\.(\d+)\.(\d+)", ref.strip())

        if ref.strip() == "HEAD":
            head = sha
        elif m:
            best = max(best, tuple(int(x) for x in m.groups()))

    _remote.update(at=now, ok=bool(head or best))

    if head or best:
        _remote.update(head=head, tag=".".join(str(x) for x in best))

    return dict(_remote)


def log_tail(lines: int = 12) -> str:
    """The last lines of the log of the update runs ("" when there is none)."""
    try:
        return "\n".join(LOG_FILE.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def status() -> dict:
    """The whole answer of GET /api/system/update: the version that runs, what GitHub has, and the run that goes. `up_to_date` is true only when GitHub answered, nothing newer is there and no run goes."""
    prog = read_progress()
    cur = _git("rev-parse", "--short", "HEAD")
    gh = remote()
    newest = str(gh["head"])[:7]
    behind = bool(newest and cur) and not newest.startswith(cur[:7])
    newer = bool(gh["tag"]) and version_key(str(gh["tag"])) > version_key(__version__)      # (the VERSION that runs, not the files on the disk: after a failed update the disk may already be ahead of the process)
    repo = _repo_url()
    return {"ok": True, "version": __version__, "installed": cur, "newest": newest, "checked": bool(gh["ok"]), "progress": prog, "last_log": log_tail(),
            "up_to_date": bool(gh["ok"]) and prog["state"] != "running" and not behind and not newer,
            "latest": gh["tag"], "newer": newer, "notes_url": f"{repo}/releases/tag/v{gh['tag']}" if repo and gh["tag"] and newer else ""}


_NET_FAULT = re.compile(r"permission denied|could not read from remote|connection (?:timed out|refused|reset|closed)|could not resolve|unable to access|hung up|repository exists|timed out", re.IGNORECASE)


def _fetch(target: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(SRC), "fetch", "-q", target, "main"], check=False, capture_output=True, text=True, timeout=90, env=_env())


def download() -> subprocess.CompletedProcess:
    """git fetch of the new version. An origin written as an SSH address is read over https first (see `https_of`); when that fails the way a connection fails (not a real conflict) the origin itself is tried, and when
    both fail the answer of the origin is the one told."""
    alt = https_of(_origin_url())
    first = _fetch(alt or "origin")

    if first.returncode == 0 or not alt or not _NET_FAULT.search(f"{first.stderr or ''}\n{first.stdout or ''}"):
        return first

    second = _fetch("origin")
    return second


def _failed(rec: dict, why: str) -> dict:
    write_progress({**rec, "step": "failed", "at": time.time(), "reason": why})
    return {"ok": False, "error": why, "code": "upstream_failed"}


def stage() -> str:
    """Lay the downloaded commit out in STAGE, a folder of its own; returns "" or what went wrong. A version that does not continue the one that runs (its history was rewritten) is refused here."""
    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(SRC), *args], check=False, capture_output=True, text=True, timeout=60, env=_env())

    sha = (run("rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout or "").strip()

    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        return "git did not say which commit it downloaded"

    if run("merge-base", "--is-ancestor", "HEAD", sha).returncode != 0:
        return "the new version does not continue the one that runs here (Not possible to fast-forward)"

    shutil.rmtree(STAGE, ignore_errors=True)
    run("worktree", "prune")
    made = run("worktree", "add", "--force", "--detach", str(STAGE), sha)
    return "" if made.returncode == 0 else ((made.stderr or "").strip().splitlines() or ["git worktree failed"])[-1][:200]


def _tree_version() -> str:
    """The version the downloaded files carry ("" when they cannot be read): what the update goes to."""
    try:
        m = re.search(r'^__version__\s*=\s*"([^"]+)"', (STAGE / "nikatel" / "__init__.py").read_text(), re.MULTILINE)
    except OSError:
        return ""

    return m.group(1) if m else ""


def start() -> dict:
    """Start an update: no second run, download the new version, write the first step, run deploy.sh in its own unit (the panel restarts under it). A download that fails answers at once, with git's own words."""
    with _START_LOCK:          # (the look and the first write are one step: two presses at one moment - two tabs, a double click that got past the question - started two runs with ONE unit name, the second `systemd-run` failed and wrote "failed" over the run that was going)
        if read_progress()["state"] == "running":
            return {"ok": False, "error": "An update is already running", "code": "conflict"}

        run = int(time.time())
        rec = {"run": run, "step": "download", "at": run, "from": __version__, "to": "", "reason": ""}
        write_progress(rec)

    try:
        pull = download()
    except (OSError, subprocess.SubprocessError) as e:
        return _failed(rec, "could not download the new version: " + str(e)[:160])

    if pull.returncode != 0:
        said = [x.strip() for x in (pull.stderr or pull.stdout).splitlines() if x.strip()]
        return _failed(rec, "could not download the new version: " + (said[-1][:200] if said else "git fetch failed"))

    try:
        bad = stage()
    except (OSError, subprocess.SubprocessError) as e:
        bad = str(e)[:160]

    if bad:
        return _failed(rec, "could not prepare the new version: " + bad)

    to = _tree_version()
    write_progress({**rec, "to": to})
    cmd = f"cd {shlex.quote(str(STAGE))} && echo '== update started' && bash scripts/deploy.sh"

    try:
        subprocess.run(["systemd-run", "--no-block", "--unit", f"nikatel-update-{run}", f"--setenv=UPDATE_RUN={run}", f"--setenv=UPDATE_FROM={__version__}", f"--setenv=STATE_DIR={STATE_DIR}", f"--setenv=LIVE={SRC}",
                        f"--property=StandardOutput=append:{LOG_FILE}", f"--property=StandardError=append:{LOG_FILE}", "bash", "-c", cmd], check=True, capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        return _failed({**rec, "to": to}, "could not start the update: " + str(e)[:160])

    return {"ok": True, "started": True, "to": to}
