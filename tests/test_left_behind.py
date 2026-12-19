"""1.69.361 (the owner, 2026-12-19: the Doctor moved two of three tunnels of a dead Iran server and the third - a config - stayed down for six hours): a failover that LEFT tunnels behind does not hold the
server for six hours, and what was left is not built again on the server where its build failed."""
import time

from nikatel.services import failover


def _rec(**kw):
    now = int(time.time())
    return {"server_id": 5, "reason": "down", "at": now - 30, "moved": 2, "gone": 0, "tunnels": 3, "left": 1, "ok": False, "part": False, **kw}


def test_a_failover_that_left_a_tunnel_behind_is_tried_again_after_a_minute():
    now = int(time.time())
    assert failover._busy({"pending": [], "history": [_rec(at=now - 30)]}, 5, now) is True            # the first minute: wait (the same as for a failover that moved nothing)
    assert failover._busy({"pending": [], "history": [_rec(at=now - 120)]}, 5, now) is False          # then the rest is looked at again - it was six hours of nothing


def test_a_failover_that_moved_everything_still_holds_the_server_for_six_hours():
    now = int(time.time())
    assert failover._busy({"pending": [], "history": [_rec(at=now - 3600, left=0, ok=True)]}, 5, now) is True
    assert failover._busy({"pending": [], "history": [{k: v for k, v in _rec(at=now - 3600).items() if k != "left"}]}, 5, now) is True      # an old record without the count: as before


def test_the_wait_grows_when_the_rest_keeps_staying_behind():
    now = int(time.time())
    two = [_rec(at=now - 400), _rec(at=now - 90)]
    assert failover._busy({"pending": [], "history": two}, 5, now) is True          # the second miss waits two minutes, not one
    assert failover._busy({"pending": [], "history": [_rec(at=now - 400), _rec(at=now - 150)]}, 5, now) is False


def test_the_server_where_the_rest_could_not_be_built_is_avoided_for_that_dead_server_only():
    now = time.time()
    failover.clear_avoid(5)
    failover.mark_avoid(5, 74, now)
    assert failover.avoid_targets(5, now + 60) == frozenset({74})
    assert failover.avoid_targets(6, now + 60) == frozenset()                  # another dead server may still use it
    assert failover.avoid_targets(5, now + failover.BAD_TARGET_TTL + 1) == frozenset()
    failover.clear_avoid(5)
    assert failover.avoid_targets(5, now + 60) == frozenset()


def test_the_avoided_servers_are_kept_with_the_failover_record():
    from nikatel.services import settings as st

    failover.mark_avoid(5, 74)
    assert (st.get("failover").get("avoid") or {}).get("5", {}).get("74")
    failover.clear_avoid(5)
