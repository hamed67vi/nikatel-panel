"""Every test gets its own data dir; no test touches a real server (ssh is stubbed)."""
import os
import tempfile

import pytest

_TMP = tempfile.mkdtemp(prefix="nikatel-test-")
os.environ["NIKATEL_DATA_DIR"] = _TMP + "/data"
os.environ["NIKATEL_LOG_DIR"] = _TMP + "/logs"
os.environ["NIKATEL_SSH_KEY"] = _TMP + "/no-key"
os.environ["NIKATEL_READ_ONLY"] = "true"
os.environ["NIKATEL_BOOTSTRAP_DIR"] = _TMP + "/etc"      # never the real /etc/nikatel of the machine the tests run on
os.environ["NIKATEL_LICENSE"] = "owner"                  # every feature on; test_license switches to the free tier on purpose

from nikatel import db
from nikatel.config import get_settings


@pytest.fixture(autouse=True)
def fresh_db():
    get_settings.cache_clear()
    db.reset_for_tests()
    s = get_settings()

    for f in ("nikatel.db", "nikatel.db-wal", "nikatel.db-shm", "auth.json"):
        try:
            (s.data_dir / f).unlink()
        except FileNotFoundError:
            pass

    db.init_db()

    from nikatel import auth, gate

    auth._FAILS.clear()
    auth._RESET.clear()
    gate._CACHE.update({"at": 0.0, "path": ""})

    from nikatel.services import configs as _configs
    from nikatel.services import nodedns as _nodedns

    _configs._SUB_SIG.clear()
    _configs._FOLLOW_AT[0] = 0.0
    _nodedns._STATE.clear()
    _nodedns._TOLD.clear()
    yield
    db.reset_for_tests()


@pytest.fixture(autouse=True)
def _no_type_test_in_moves(monkeypatch):
    """A moved tunnel's type is chosen by a test on the new pair (failover._best_kind): that needs SSH and minutes - the tests that are not about it build the type the tunnel has."""
    from nikatel.services import failover

    monkeypatch.setattr(failover, "PICK_BEST", False)
    monkeypatch.setattr(failover, "PUSH_CHECK", False)      # (1.69.260: the push probe before a move needs SSH - tests/test_move_resilience.py turns it on with a stub)
    monkeypatch.setattr(failover, "_open_conns", lambda tid: 0)      # (1.69.303: counting the open connections of an old tunnel needs SSH, and a tunnel whose counters cannot be read is waited for up to 30 minutes when they cannot be counted: the tests that are not about it find it quiet)
    failover._PUSH.clear()


@pytest.fixture(autouse=True)
def _no_live_ports_read_in_moves(monkeypatch):
    """(1.69.307) A move reads the listening ports of its target Iran server over SSH (failover._live_busy) before it builds: the tests find the ports free - tests/test_move_live_ports.py and tests/test_move_server.py replace it with what they need."""
    from nikatel.services import failover

    monkeypatch.setattr(failover, "_live_busy", lambda sid, ports: [])


@pytest.fixture(autouse=True)
def _no_type_test_after_a_drop(monkeypatch):
    """After a drop the Doctor tests other types between the pair's servers (bandwidth._swap_after_drop): that needs SSH and minutes - only the tests that are about it turn it on."""
    from nikatel.services import bandwidth

    monkeypatch.setattr(bandwidth, "DROP_SWAP", False)


@pytest.fixture(autouse=True)
def _no_room_held_for_a_move():
    """The tunnels on their way to an Iran server (failover._RESERVED), the quiet time of a failover (autopilot._MASS) and the looks still to be made after a move (failover._FOLLOW) belong to one test only."""
    from nikatel.services import autopilot, failover

    def clean():
        failover._RESERVED.clear()
        failover._FOLLOW.clear()
        autopilot._MASS.update(running=0, until=0.0)

    clean()
    yield
    clean()


@pytest.fixture(autouse=True)
def _no_review_after_a_repair(monkeypatch):
    """After a smart repair the Reviewer reads what happened in a thread of its own (services/reviewer.py): a thread that writes settings after the test that started the repair is over is not wanted - only tests/test_reviewer.py turns it on."""
    from nikatel.services import reviewer

    monkeypatch.setattr(reviewer, "AUTO", False)


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from nikatel import auth
    from nikatel.main import create_app

    auth.set_password("test-password-1")
    app = create_app(run_jobs=False)

    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"user": "admin", "password": "test-password-1"})
        assert r.status_code == 200, r.text
        yield c


# the Doctor's mode decides whether the failover moves anything (services/doctor.py); the tests set the mode they need


@pytest.fixture(autouse=True)
def _no_kind_times_in_the_alert_timing_tests(request, monkeypatch):
    """(1.69.273) Each KIND of thing waits its own time before its DOWN is told (settings `alerts.down_seconds_by_kind`). The tests of the alert rule's own seconds (down_seconds / up_seconds) and of what is told
    in which order run without those times: they are about the mechanics, and tests/test_alert_kind_confirm.py is about the times."""
    if request.module.__name__.rsplit(".", 1)[-1] in ("test_alert_mass", "test_alert_server_off_alone", "test_alert_speed"):
        from nikatel.services import settings as _st

        monkeypatch.setitem(_st.DEFAULTS["alerts"], "down_seconds_by_kind", {})


@pytest.fixture(autouse=True)
def _whole_messages_in_the_older_tests(request, monkeypatch):
    """(1.69.429) «Only what needs me» is on by default: Telegram gets short Persian lines, and nothing about what the panel looked after by itself. The older tests read the whole English messages, so they run
    with the switch off; tests/test_quiet_notices.py is about the switch."""
    if request.module.__name__.rsplit(".", 1)[-1] != "test_quiet_notices":
        from nikatel.services import settings as _st

        monkeypatch.setitem(_st.DEFAULTS["telegram"], "quiet", False)


@pytest.fixture(autouse=True)
def _no_quick_look_of_the_network(monkeypatch):
    """(1.69.292) The first tunnel of an Iran server that is down earns the server a quick look at its own network (services/netwatch.py quick_look): that needs SSH - a test gets an answer that is an error, the
    tests that are about the look put their own in place."""
    from nikatel.services import netwatch

    monkeypatch.setattr(netwatch, "probe_one", lambda item: {"id": item[0], "name": item[1], "error": "tests: no ssh"})
    netwatch._QUICK.clear()
