"""1.69.426 - a job that fails at every run is said in the Log. In 1.69.422 the job of the gaming DNS raised an ImportError at every run for hours and only the log file knew."""
import ast
import importlib
import pkgutil
from pathlib import Path

import nikatel
from nikatel import jobs


def test_a_job_that_fails_at_every_run_is_said_once_and_again_after_hours():
    jobs._FAILING.clear()
    assert jobs.failing("x", "boom", 1000) is None and jobs.failing("x", "boom", 1030) is None          # one bad run, two: not yet
    assert jobs.failing("x", "boom", 1200) is None          # three runs, but not five minutes
    lv, text = jobs.failing("x", "boom", 1000 + jobs.FAIL_AFTER)
    assert lv == "bad" and "fails at every run (4 times in a row, for 5 minutes): boom" in text
    assert jobs.failing("x", "boom", 2000) is None and jobs.failing("x", "boom", 1000 + jobs.FAIL_AFTER + jobs.FAIL_AGAIN - 1) is None          # not at every run
    assert jobs.failing("x", "boom", 1000 + jobs.FAIL_AFTER + jobs.FAIL_AGAIN)[0] == "bad"
    assert jobs.failing("x", "", 99999) == ("info", "The job x works again (it had failed 7 times in a row).") and jobs.failing("x", "", 99999) is None
    assert jobs.failing("y", "boom", 1) is None and jobs.failing("y", "", 2) is None          # one hiccup is nobody's news
    jobs._FAILING.clear()


def test_a_job_that_runs_seldom_needs_three_bad_runs():
    jobs._FAILING.clear()
    assert jobs.failing("hourly", "boom", 0) is None and jobs.failing("hourly", "boom", 3600) is None and jobs.failing("hourly", "boom", 7200)[0] == "bad"
    jobs._FAILING.clear()


def test_the_failure_reaches_the_log(monkeypatch):
    from sqlalchemy import select

    from nikatel.db import session
    from nikatel.models import Event

    jobs._FAILING.clear()
    monkeypatch.setattr(jobs, "FAIL_AFTER", 0)

    def bad():
        raise RuntimeError("cannot import name")

    jobs.register("test-broken", 30, bad)

    try:
        for _ in range(3):
            jobs.run_once("test-broken")

        with session() as db:
            said = [(e.level, e.text) for e in db.scalars(select(Event)) if "test-broken" in e.text]

        assert len(said) == 1 and said[0][0] == "bad" and "cannot import name" in said[0][1]
    finally:
        jobs._SPECS.pop("test-broken", None)
        jobs._FAILING.clear()


def test_every_name_a_module_takes_from_a_sister_module_is_there():
    """Also the imports INSIDE functions, which nothing looks at when the panel starts: `from .facts import _own_address` in the gaming DNS outlived the function it named."""
    missing = []

    for m in pkgutil.walk_packages(nikatel.__path__, "nikatel."):
        try:
            mod = importlib.import_module(m.name)
            tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001  a module that cannot be loaded is a finding too
            missing.append(f"{m.name}: {type(e).__name__} {e}")
            continue

        pkg = m.name.split(".") if m.ispkg else m.name.split(".")[:-1]

        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue

            base = ".".join(pkg[:len(pkg) - node.level + 1] + ([node.module] if node.module else []))

            try:
                src = importlib.import_module(base)
            except Exception as e:  # noqa: BLE001
                missing.append(f"{m.name}: {base} ({type(e).__name__})")
                continue

            for a in node.names:
                if a.name != "*" and not hasattr(src, a.name):
                    try:
                        importlib.import_module(base + "." + a.name)          # (`from . import module`)
                    except ImportError:
                        missing.append(f"{m.name}: {base}.{a.name}")

    assert missing == []
