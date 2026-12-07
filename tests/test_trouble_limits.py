"""The limits of the Doctor do not hold a tunnel in trouble (1.69.347). The owner, 2026-12-07, after a config that did not connect while the Doctor's story said "once in 24 hours" and "one a day for the
whole panel": «وقتی تانلی مشکل داره کلن نباید محدودیتی داشته باشه ... یه جوریم نباشه یه کاری بیوفته تو لوپ بینهایت»."""
import inspect
import itertools
import pathlib
import time

from nikatel.db import session
from nikatel.models import Server, Tunnel
from nikatel.services import (
    autopilot,
    capacity,
    chronic,
    doctor,
    duel,
    failover,
    pathprobe,
    swap,
    userq,
)
from nikatel.services import settings as st

NOW = 1_800_000_000
M, H = 60, 3600
HOSTS = itertools.count(40)


def tunnel(name, state="up", record=None, detail=None):
    n = next(HOSTS)

    with session() as db:
        ir, fr = Server(name=f"ir-{name}", host=f"203.0.113.{n}", role="iran", online=True), Server(name=f"fr-{name}", host=f"198.51.100.{n}", role="foreign", online=True)
        db.add_all([ir, fr])
        db.flush()
        t = Tunnel(name=name, type="backhaul", transport="tcpmux", port=9901, iran_server_id=ir.id, foreign_server_id=fr.id, state=state, forwarded_ports=[8076], record=record or {}, detail=detail or {}, secrets={})
        db.add(t)
        db.flush()
        return t.id


def cand(cid, name, score=90):
    return {"id": cid, "name": name, "online": True, "score": score, "rtt_ms": 95.0, "loss_pct": 0.0, "gre_bad": False, "prev_cut": False}


def moved(name, *ago, from_id=1):
    return [{"at": NOW - a, "tunnels": [name], "ok": True, "from_id": from_id} for a in ago]


# ------------------------------------------------------------------ pure: the wait, and what trouble is
def test_the_wait_of_a_tunnel_in_trouble_doubles_and_stops_at_three_hours():
    assert [doctor.trouble_wait(n) // M for n in range(8)] == [0, 20, 40, 80, 160, 180, 180, 180]
    assert doctor.trouble_wait(5000) == doctor.TROUBLE_MAX == 3 * H and doctor.trouble_wait(-1) == 0
    assert doctor.span(20 * M) == "20 minutes" and doctor.span(80 * M) == "80 minutes" and doctor.span(H) == "1 hour" and doctor.span(3 * H) == "3 hours"


def test_what_counts_as_a_tunnel_in_trouble():
    assert doctor.trouble_of("up", {}, {}, NOW) == "" and doctor.trouble_of("up", None, None, NOW) == ""
    assert doctor.trouble_of("down", {}, {}, NOW) == "it is down" and doctor.trouble_of("degraded", {}, {}, NOW) == "it is degraded"
    assert doctor.trouble_of("up", {}, {"loss_pct": 10}, NOW) == "it loses 10 % of its packets" and doctor.trouble_of("up", {}, {"loss_pct": 5.0}, NOW) != ""
    assert doctor.trouble_of("up", {}, {"loss_pct": 4.9}, NOW) == "" and doctor.trouble_of("up", {}, {"loss_pct": "x"}, NOW) == ""
    assert doctor.trouble_of("up", {"ux": {"grade": "poor", "at": NOW - 600}}, {}, NOW) == "the connection of its users is poor"
    assert doctor.trouble_of("up", {"ux": {"grade": "bad", "at": NOW - 600}}, {}, NOW) != ""
    assert doctor.trouble_of("up", {"ux": {"grade": "poor", "at": NOW - 4 * H}}, {}, NOW) == ""                      # (a grade nobody looked at for hours says nothing about now)
    assert doctor.trouble_of("up", {"ux": {"grade": "good", "at": NOW}}, {}, NOW) == ""
    assert doctor.trouble_of("up", {"bw": {"state": "slow"}}, {}, NOW) == "it is slow" and doctor.trouble_of("up", {"bw": {"state": "drop"}}, {}, NOW) == "its speed dropped"
    assert doctor.trouble_of("up", {"bw": {"state": "ok"}}, {}, NOW) == "" and doctor.trouble_of("up", {"bw": {"state": "learning"}}, {}, NOW) == ""


def test_the_list_is_asked_and_a_tunnel_that_is_not_there_is_not_in_trouble():
    tunnel("tr-ok")
    tunnel("tr-lossy", detail={"loss_pct": 12.5})
    assert doctor.in_trouble("tr-ok", NOW) == "" and doctor.in_trouble("no-such-tunnel", NOW) == ""
    assert doctor.in_trouble("tr-lossy", NOW) == "it loses 12.5 % of its packets"


# ------------------------------------------------------------------ the change of type
def test_a_healthy_tunnel_keeps_once_a_day_and_a_tunnel_in_trouble_waits_twenty_minutes():
    st.put("repair", {"mode": "fix"})
    tunnel("ty-ok")
    tunnel("ty-bad", record={"bw": {"state": "slow"}})
    done = {"ty-ok": NOW - 3 * H, "ty-bad": NOW - 3 * H}
    assert doctor.may_retype("ty-ok", done, NOW) == "ty-ok was changed by the Doctor 3 hours ago (once in 24 hours)"          # (an upgrade of a healthy tunnel: as before)
    assert doctor.may_retype("ty-bad", done, NOW) == ""                                                                       # (the tunnel of 2026-12-07: changed three hours ago, slow and lossy since)
    held = doctor.may_retype("ty-bad", {"ty-bad": NOW - 10 * M}, NOW)
    assert "it is slow" in held and "the next change waits 20 minutes" in held and "up to 3 hours" in held
    assert doctor.may_retype("ty-bad", {"ty-bad": NOW - 20 * M}, NOW) == ""
    log = {"ty-bad": [NOW - 30 * H, NOW - 5 * H, NOW - 2 * H, NOW - 50 * M]}                                                  # (three changes in the last 24 hours: the fourth waits 80 minutes)
    assert "waits 80 minutes" in doctor.may_retype("ty-bad", {"ty-bad": NOW - 50 * M}, NOW, log=log)
    assert doctor.may_retype("ty-bad", {"ty-bad": NOW - 80 * M}, NOW, log={"ty-bad": [NOW - 5 * H, NOW - 2 * H, NOW - 80 * M]}) == ""
    assert doctor.may_retype("ty-ok", {"ty-ok": NOW - 3 * H}, NOW, trouble="it is chronic") == ""                             # (the caller may say it itself)
    assert "once in 24 hours" in doctor.may_retype("ty-bad", {"ty-bad": NOW - 3 * H}, NOW, trouble="")
    st.put("repair", {"mode": "off"})
    assert doctor.may_retype("ty-bad", done, NOW) == "the Doctor is off"


def test_a_tunnel_nothing_cures_is_changed_a_bounded_number_of_times_never_in_a_loop():
    st.put("repair", {"mode": "fix"})
    done, times = {}, []

    for now in range(NOW, NOW + 48 * H, 5 * M):                                                                               # (a look every five minutes for two days, the tunnel in trouble all the time)
        if not doctor.may_retype("lp-1", done, now, trouble="it is slow", log={"lp-1": [x for x in times if now - x < 24 * H]}):
            done["lp-1"] = now
            times.append(now)

    assert [(x - NOW) // M for x in times[:6]] == [0, 20, 60, 140, 300, 480]
    assert len([x for x in times if x - NOW < 24 * H]) == 11 and len([x for x in times if x - NOW >= 24 * H]) == 8             # (then one in three hours, for as long as it lasts)
    assert min(b - a for a, b in itertools.pairwise(times[5:])) == 3 * H


def test_the_ledger_keeps_the_changes_of_the_last_day():
    now = int(time.time())
    st.put("doctor", {"retype_log": {"lg-1": [now - 30 * H, now - 2 * H], "lg-gone": [now - 40 * H]}})
    doctor.mark_retyped("lg-1", now)
    s = doctor._state()
    assert s["retype_log"] == {"lg-1": [now - 2 * H, now]} and s["retype_done"]["lg-1"] == now
    assert "retype_log" in st.DEFAULTS["doctor"]


# ------------------------------------------------------------------ the move
def test_a_tunnel_in_trouble_moves_without_the_limit_of_a_day_but_with_the_growing_wait():
    tunnel("mv-ok")
    tunnel("mv-bad", state="degraded")
    assert "the next move waits 2 hours" in doctor.may_move("mv-ok", moved("mv-ok", 70 * M), NOW)                              # (a healthy tunnel: as before)
    assert "the limit is 3" in doctor.may_move("mv-ok", moved("mv-ok", 3 * H, 6 * H, 9 * H), NOW)
    assert doctor.may_move("mv-bad", moved("mv-bad", 70 * M), NOW) == ""                                                       # (the config of 2026-12-07: moved 70 minutes ago, still bad on the new server)
    held = doctor.may_move("mv-bad", moved("mv-bad", 10 * M), NOW)
    assert "it is degraded" in held and "the next move waits 20 minutes" in held
    assert doctor.may_move("mv-bad", moved("mv-bad", 3 * H, 6 * H, 9 * H), NOW) == ""                                          # (three moves today: no limit of a day, the wait of 80 minutes is over)
    assert "waits 3 hours" in doctor.may_move("mv-bad", moved("mv-bad", H, 4 * H, 7 * H, 10 * H, 13 * H), NOW)                 # (the fifth move of the day: three hours, the brake)
    assert doctor.may_move("mv-ok", moved("mv-ok", 70 * M), NOW, trouble="it is chronic") == ""
    assert doctor.may_move("mv-bad", moved("mv-bad", 5 * M), NOW, cooldown=0) == ""                                            # (the return to a server that is healthy again never waited)
    assert doctor.may_move("mv-new", [], NOW) == ""


def test_a_move_for_quality_does_not_go_back_to_a_server_left_lately(monkeypatch):
    ledger = moved("q1", 2 * H, from_id=4) + moved("q1", 7 * H, from_id=5) + moved("other", H, from_id=7) + [{"at": NOW - H, "tunnels": ["q1"], "ok": False, "from_id": 6}]
    assert doctor.left_lately("q1", ledger, NOW) == {4}                                                                         # (seven hours ago: free again; a move that failed and another tunnel's do not count)
    monkeypatch.setattr(failover, "room_for", lambda c, n: False)
    ranking = [cand(4, "ir-d"), cand(8, "ir-h")]
    assert failover.quality_pick(ranking, 100.0)["id"] == 4
    assert failover.quality_pick(ranking, 100.0, frozenset(doctor.left_lately("q1", ledger, NOW)))["id"] == 8
    assert "doctor.left_lately(" in inspect.getsource(failover.quality_move) and "doctor.left_lately(" in inspect.getsource(chronic._try_move)


# ------------------------------------------------------------------ the chronic move
def test_a_chronic_tunnel_does_not_wait_a_day_behind_another_and_does_not_go_back(monkeypatch):
    started = []
    monkeypatch.setattr(doctor, "can_move", lambda: True)
    monkeypatch.setattr(failover, "move_blocked", lambda: "")
    monkeypatch.setattr(autopilot, "ranking", lambda tid: [cand(2, "ir-b"), cand(3, "ir-c")])
    monkeypatch.setattr(chronic, "_confirm", lambda cand, foreign_id, **kw: ("", [0.0, 0.0, 0.0]))
    monkeypatch.setattr(failover, "room_for", lambda c, n: False)
    monkeypatch.setattr(failover, "_make_plan", lambda iran, ids, reason, target_id=None: {"pulled": [], "problems": [], "target": {"id": target_id}})
    monkeypatch.setattr(doctor, "move_now", lambda tid, to, reason, why, **kw: started.append(to) or 1)
    r = {"id": 1, "name": "ch-tun", "state": "up", "iran_id": 1, "iran_name": "ir-a", "foreign_name": "fr-a", "rtt": 100.0, "protected": False, "week": 9, "day": 4}
    st.put("doctor", {"moves": moved("ch-tun", 2 * H, from_id=2) + moved("ch-tun", 8 * H, 12 * H, from_id=9)})                 # (three moves today already: a healthy tunnel would be at its limit)
    assert chronic.MOVE_GAP == 600 and chronic.PER_TUNNEL == 24 * H
    assert "one every 10 minutes" in chronic._try_move(r, set(), {"moved": {}, "last_move": NOW - 5 * M}, NOW) and started == []
    assert chronic._try_move(r, set(), {"moved": {}, "last_move": NOW - 11 * M}, NOW) == ""                                     # (another tunnel was moved 11 minutes ago: it was "one a day for the whole panel")
    assert started == [3]                                                                                                       # (not ir-b: it left that one two hours ago)
    assert "less than 24 hours ago" in chronic._try_move(r, set(), {"moved": {"ch-tun": NOW - 3 * H}, "last_move": 0}, NOW)
    st.put("doctor", {"moves": moved("ch-tun", 5 * M, from_id=9)})
    assert "the next move waits 20 minutes" in chronic._try_move(r, set(), {"moved": {}, "last_move": 0}, NOW)


# ------------------------------------------------------------------ the swap and the smaller gaps
def test_the_retry_wait_of_a_swap_grows_for_a_tunnel_in_trouble_and_stays_three_hours_for_a_healthy_one(monkeypatch):
    monkeypatch.setattr(swap, "_TRIES", {})
    tunnel("sw-ok")
    tunnel("sw-bad", record={"ux": {"grade": "bad", "at": NOW}})
    assert swap.retry_gap("sw-ok", NOW) == swap.RETRY_GAP == 3 * H
    assert swap.retry_gap("sw-bad", NOW) == 20 * M
    swap._TRIES["sw-bad"] = [NOW - 30 * H, NOW - 3 * H, NOW - 2 * H, NOW - H]
    assert swap.retry_gap("sw-bad", NOW) == 80 * M
    swap._TRIES["sw-bad"] = [NOW - i * H for i in range(9, 0, -1)]
    assert swap.retry_gap("sw-bad", NOW) == 3 * H                                                                               # (never longer than the old flat wait)


def test_the_gaps_for_suffering_users_are_short_and_the_limits_of_a_healthy_tunnel_are_as_they_were():
    assert userq.UX_TUNNEL_GAP == 20 * M and userq.UX_SWAP_GAP == H and pathprobe.ESCALATE_GAP == 3 * H
    assert doctor.RETYPE_GAP == 24 * H and doctor.MAX_PER_DAY == 3 and doctor.COOLDOWN == 2 * H and doctor.LEFT_FOR == 6 * H
    assert capacity.ACT_GAP == 24 * H and duel.MAX_PER_DAY == 2 and swap.RETRY_GAP == 3 * H
    page = (pathlib.Path(doctor.__file__).parent.parent / "web" / "app.js").read_text(encoding="utf-8")
    assert "rails.trouble_minutes" in page and "A tunnel in trouble" in page
