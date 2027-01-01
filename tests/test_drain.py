"""A stop of the panel keeps its pages open until the running jobs have ended (1.69.442, main._server; the owner, 2027-01-01: "when I refresh until the end of the update, show the panel")."""
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from nikatel import jobs

PANEL = """
import os, sys, time, uvicorn
from nikatel import jobs, main
from nikatel.db import init_db
init_db()
sleep = time.sleep
jobs.time = type("T", (), {"sleep": staticmethod(lambda s: None), "time": staticmethod(time.time)})          # (the loops begin at once)
def run():
    open(sys.argv[2], "w").close()
    while not (jobs.stopping() and os.path.exists(sys.argv[2] + ".end")):          # (in the middle of its work when the stop comes, until the test lets it end)
        sleep(0.05)
jobs.register("slow", 60, run)
jobs.register("measures", 60, lambda: sleep(600), cut=True)
jobs.start_all()
app = main.create_app(run_jobs=False)
main._server(uvicorn.Config(app, host="127.0.0.1", port=int(sys.argv[1]), log_config=None, timeout_graceful_shutdown=4), app).run()
"""


@pytest.mark.skipif(sys.platform == "win32", reason="needs SIGTERM")
def test_pages_are_served_and_changes_refused_while_the_jobs_end(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    mark = tmp_path / "started"
    env = {**os.environ, "NIKATEL_DATA_DIR": str(tmp_path / "data"), "NIKATEL_LOG_DIR": str(tmp_path / "log"), "NIKATEL_DEMO": "false", "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    p = subprocess.Popen([sys.executable, "-c", PANEL, str(port), str(mark)], env=env)
    url = f"http://127.0.0.1:{port}"

    try:
        for _ in range(300):
            try:
                if mark.exists() and httpx.get(url + "/api/health").status_code == 200:
                    break
            except httpx.HTTPError:
                pass

            time.sleep(0.1)
        else:
            pytest.fail("the panel did not start")

        p.send_signal(signal.SIGTERM)
        time.sleep(0.7)
        assert httpx.get(url + "/").status_code == 200 and httpx.get(url + "/api/health").json()["ok"] is True          # (the door is open while the job runs)
        r = httpx.put(url + "/api/settings", json={})
        assert r.status_code == 503 and "restarts" in r.json()["error"] and r.headers["retry-after"] == "10"
        assert p.poll() is None
        Path(str(mark) + ".end").touch()
        assert p.wait(timeout=20) in (0, -signal.SIGTERM)                                                                # (and the measuring job, which would run for ten minutes, held nothing)
    finally:
        p.kill()


def test_the_time_to_end_is_given_once(monkeypatch):
    """The drain waits for the jobs; the shutdown of the application that follows does not wait a second time for one that hangs."""
    hang = threading.Thread(target=time.sleep, args=(3,), daemon=True)
    hang.start()
    monkeypatch.setattr(jobs, "_STOP", threading.Event())
    monkeypatch.setattr(jobs, "_DRAINED", threading.Event())
    monkeypatch.setattr(jobs, "_SPECS", {"x": jobs._Spec("x", 5, lambda: None, hang, threading.Event())})
    t0 = time.time()
    jobs.stop_all(0.4)
    first = time.time() - t0
    jobs.stop_all(0.4)
    assert 0.3 < first < 1.5 and time.time() - t0 - first < 0.2 and jobs.stopping()
