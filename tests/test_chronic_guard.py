"""The two guards of the chronic move (the next version).

Seen on 2026-11-28, 11-30 and 12-01: the chronic look moved three tunnels whose users had no complaint (the cuts were mended by a standby in seconds) to Iran servers whose route to the foreign server was worse
- one config went from about 1 % to 30-40 % of its tests failing, another tunnel from 67 to 7 Mb/s - because the only look at the new server was the ranking's four pings, which showed no loss at that moment.
Now a tunnel whose users are fine is not moved, and the server it would move to is looked at longer (three rounds of 20 pings, the worst round counts)."""
import pytest
from test_bandwidth import make_tunnel
from test_chronic import cand, row

from nikatel.config import get_settings
from nikatel.services import actions, autopilot, chronic, doctor, failover
from nikatel.services import settings as st

NOW = 1_800_000_000


def ux(grade="good", known=1, at=NOW - 300):
    return {"grade": grade, "n": 1, "known": known, "bad": [], "pend": {"grade": grade, "n": 3}, "at": at, "since": at - 7200}


# ------------------------------------------------------------------ the users' grade
def test_the_users_are_fine_only_when_the_grade_is_good_known_and_fresh():
    assert chronic.users_fine(ux(), NOW)
    assert not chronic.users_fine(ux("poor"), NOW) and not chronic.users_fine(ux("bad"), NOW)
    assert not chronic.users_fine(ux("fair"), NOW) and not chronic.users_fine(ux("unknown"), NOW)
    assert not chronic.users_fine(ux(known=0), NOW)                                          # (a grade that rests on no known config says nothing)
    assert not chronic.users_fine(ux(at=NOW - chronic.UX_FRESH - 1), NOW)                    # (an old grade: the tunnel moves as before)
    assert chronic.users_fine(ux(at=NOW - chronic.UX_FRESH), NOW)
    assert not chronic.users_fine(ux(at=NOW + 600), NOW)                                     # (a grade from the future is not trusted)
    assert not chronic.users_fine(None, NOW) and not chronic.users_fine({}, NOW)              # (no config rides the tunnel: no grade)
    assert not chronic.users_fine({"grade": "good", "known": "x", "at": "y"}, NOW)           # (garbage in the record never raises)


def test_the_grade_rides_in_the_row_the_chronic_look_gathers():
    make_tunnel("cg-a", record={"ux": ux("good", at=NOW)})
    make_tunnel("cg-b")
    rows = {r["name"]: r for r in chronic._gather(NOW)}
    assert rows["cg-a"]["ux"]["grade"] == "good" and rows["cg-b"]["ux"] == {}


# ------------------------------------------------------------------ the move
@pytest.fixture
def rails(monkeypatch):
    started = []
    asked = []
    monkeypatch.setattr(doctor, "can_move", lambda: True)
    monkeypatch.setattr(failover, "move_blocked", lambda: "")
    monkeypatch.setattr(doctor, "may_move", lambda name, moves, now, **kw: "")
    monkeypatch.setattr(failover, "room_for", lambda c, n: False)
    monkeypatch.setattr(failover, "_make_plan", lambda iran, ids, reason, target_id=None: {"pulled": [], "problems": [], "target": {"id": target_id}})
    monkeypatch.setattr(doctor, "move_now", lambda tid, to, reason, why, **kw: started.append((tid, to, reason, why)) or 1)
    monkeypatch.setattr(autopilot, "ranking", lambda tid: asked.append(tid) or [cand(2, "ir-b"), cand(3, "ir-c"), cand(4, "ir-d"), cand(5, "ir-e")])
    return started, asked


DOC = {"moved": {}, "last_move": 0}


def test_a_chronic_tunnel_whose_users_are_fine_stays_and_nothing_is_even_ranked(monkeypatch, rails):
    started, asked = rails
    monkeypatch.setattr(chronic, "_confirm", lambda c, f, **kw: pytest.fail("no server is looked at for a tunnel that stays"))
    out = chronic._try_move({**row(), "ux": ux("good")}, set(), DOC, NOW)
    assert "users are fine" in out and "moves when its users suffer" in out
    assert started == [] and asked == []


def test_a_chronic_tunnel_whose_users_suffer_or_are_not_known_is_moved_as_before(monkeypatch, rails):
    started, _ = rails
    monkeypatch.setattr(chronic, "_confirm", lambda c, f, **kw: ("", [0.0, 0.0, 5.0]))
    assert chronic._try_move({**row(), "ux": ux("poor")}, set(), DOC, NOW) == ""
    assert chronic._try_move({**row(), "ux": ux("good", at=NOW - 99999)}, set(), DOC, NOW) == ""      # (an old grade)
    assert chronic._try_move(row(), set(), DOC, NOW) == ""                                           # (no grade at all)
    assert [s[1] for s in started] == [2, 2, 2]
    assert "a longer look: 3 rounds of 20 pings, the worst lost 5 %" in started[0][3]


# ------------------------------------------------------------------ the longer look
def test_the_verdict_of_the_longer_look_is_the_worst_round():
    assert chronic.confirm_verdict([0.0, 0.0, 0.0]) == "" and chronic.confirm_verdict([0.0, 10.0, 5.0]) == ""
    out = chronic.confirm_verdict([0.0, 55.0, 0.0])
    assert "55 %" in out and "worst round" in out and "only 4 pings" in out
    assert "could not be made (2 of 3" in chronic.confirm_verdict([0.0, None, 0.0])                    # (a look that did not happen is a refusal)
    assert "0 of 0" in chronic.confirm_verdict([])


def test_the_longer_look_asks_the_panels_own_loss_script_three_times_and_reads_each_round(monkeypatch):
    _, _, ir_id, fr_id = make_tunnel("cg-look")
    calls, pauses = [], []
    answers = iter([20, 19, 9])                                                                       # (packets received of 20 in each round)

    def fake_run(node, script, params, timeout=60):
        calls.append((script, params["HOSTS"]))
        return f"LOSS {params['HOSTS']} 20 {next(answers)} 152.4\n"

    monkeypatch.setattr(chronic, "run_script", fake_run)
    why, losses = chronic._confirm({"id": ir_id}, fr_id, sleep=pauses.append)
    assert [c[0] for c in calls] == ["loss_many"] * 3 and calls[0][1].startswith("198.51.100.")
    assert losses == [0.0, 5.0, 55.0] and "55 %" in why and pauses == [chronic.CONFIRM_GAP] * 2       # (a pause between the rounds, none before the first)


def test_a_look_that_cannot_be_made_or_a_server_that_is_gone_refuses(monkeypatch):
    _, _, ir_id, fr_id = make_tunnel("cg-dead")

    def broken(node, script, params, timeout=60):
        raise chronic.SSHError("no route")

    monkeypatch.setattr(chronic, "run_script", broken)
    why, losses = chronic._confirm({"id": ir_id}, fr_id, sleep=lambda s: None)
    assert losses == [None, None, None] and "could not be made (0 of 3" in why
    assert chronic._confirm({"id": 99999}, fr_id, sleep=lambda s: None)[0] == "its address could not be read"
    assert chronic._confirm({"id": ir_id}, None, sleep=lambda s: None)[0] == "its address could not be read"


def test_a_lossy_server_is_passed_over_and_the_next_one_gets_the_tunnel(monkeypatch, rails):
    started, _ = rails
    looked = []

    def fake_confirm(c, f, **kw):
        looked.append(c["id"])
        return ("its longer ping look lost 60 %", [0.0, 60.0, 0.0]) if c["id"] == 2 else ("", [0.0, 0.0, 0.0])

    monkeypatch.setattr(chronic, "_confirm", fake_confirm)
    assert chronic._try_move(row(), set(), DOC, NOW) == ""
    assert looked == [2, 3] and started[0][1] == 3 and "ir-c" in started[0][3]


def test_when_every_server_is_refused_the_tunnel_stays_and_the_sentence_says_why(monkeypatch, rails):
    started, _ = rails
    looked = []

    def always_lossy(c, f, **kw):
        looked.append(c["id"])
        return "its longer ping look lost 60 %", [60.0, 60.0, 60.0]

    monkeypatch.setattr(chronic, "_confirm", always_lossy)
    out = chronic._try_move(row(), set(), DOC, NOW)
    assert "it stays" in out and "Looked at longer and refused" in out and "ir-b: its longer ping look lost 60 %" in out and "ir-d" in out
    assert looked == [2, 3, 4] and started == []                                                     # (at most three servers are looked at: ir-e is not)


def test_with_no_candidate_at_all_the_old_sentence_stays(monkeypatch, rails):
    monkeypatch.setattr(chronic, "_confirm", lambda c, f, **kw: pytest.fail("nothing to look at"))
    out = chronic._try_move(row(), {2, 3, 4, 5}, DOC, NOW)
    assert out.startswith("No other Iran server is steadier") and "Looked at longer" not in out


def test_the_job_tries_the_next_chronic_tunnel_when_the_first_one_stays(monkeypatch):
    """A tunnel that stays because its users are fine must not use up the day's move: the next chronic tunnel is looked at."""
    asked = []
    monkeypatch.setattr(chronic, "_try_move", lambda r, bad, doc, now: asked.append(r["name"]) or ("Its users are fine now" if r["name"] == "a-tun" else ""))
    monkeypatch.setattr(chronic, "_gather", lambda now: [{**row("a-tun", 1), "ux": ux()}, {**row("b-tun", 2, iran_id=2), "ux": {}}])
    monkeypatch.setattr(chronic.jobs, "stopping", lambda: False)
    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(autopilot, "quiet_now", lambda: False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "move")
    st.put("chronic", {"told": {}, "moved": {}, "last_move": 0})
    chronic.run(NOW)
    assert asked == ["a-tun", "b-tun"] and st.get("chronic")["moved"] == {"b-tun": NOW}
