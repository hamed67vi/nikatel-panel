"""A tunnel whose OWN inner link is silent is cut, not "up" (the owner, 2027-01-01: "the Doctor must solve Azerbaijan, why has he not?"), and a service on the status page is cut only when its own test fails."""
import time

from sqlalchemy import select

from nikatel.db import session
from nikatel.models import Config, ConfigSample, Server, Tunnel, TunnelCheck
from nikatel.services import actions, statuspage
from nikatel.services import tunnels as tn

PLAN = tn.Plan(["backpack-x.service"], ["backpack-x-kharej.service"], ports=[11430], ping_iface="bp14", ping="10.10.14.2")
UP = "UNIT backpack-x.service active\n"
KH = tn.parse_side("UNIT backpack-x-kharej.service active\n")


def look(peer, code="000", rx=0, tx=13044):
    return tn.parse_side(UP + f"IFACE bp14 UNKNOWN {rx} {tx}\nPEER 10.10.14.2 {peer}\nLISTEN 11430 1\nDATA 11430 {code} 0\nNOW 1000\n")


def judge(side, seen, fails, ext=None):
    return tn.judge(PLAN, side, KH, False, 9, ext, link_seen=seen, link_fails=fails)


# ------------------------------------------------------------------ pure
def test_the_real_case_was_up_and_is_down_after_four_silent_looks():
    dead = look("100")
    assert tn.judge(PLAN, dead, KH, False, 113) == ("up", "")                                  # (what the panel said for two hours)
    prev, states = {}, []

    for _ in range(5):
        seen, fails = tn.own_link(PLAN, dead, prev)
        prev = {"link_seen": seen, "link_fails": fails}
        states.append(judge(dead, seen, fails)[0])

    assert states == ["degraded"] * 3 + ["down"] * 2
    assert any(x in judge(dead, True, 1)[1] for x in tn.FAST_DEGRADED)                          # the fast lane looks again at once, and the standby takes the users over


def test_one_answered_ping_ends_it_and_is_remembered():
    seen, fails = tn.own_link(PLAN, look("22.0 0", rx=900), {"link_seen": True, "link_fails": 7})
    assert (seen, fails) == (True, 0) and judge(look("22.0 0", rx=900), seen, fails) == ("up", "")
    assert tn.own_link(PLAN, look("22.0 60", rx=900), {}) == (True, 0)                           # some pings lost: not silent


def test_without_a_proof_silence_is_no_verdict():
    busy = look("100", rx=5_000_000)                                                            # the other end never answered a ping, but data comes in
    assert tn.own_link(PLAN, busy, {}) == (False, 1) and judge(busy, False, 1) == ("up", "")
    assert tn.own_link(PLAN, busy, {}, pinged=True) == (True, 1)
    assert tn.own_link(PLAN, look("100", rx=0, tx=0), {})[0] is False                           # nothing was sent either


def test_the_users_path_decides_over_the_pings():
    assert judge(look("100", code="404"), True, 9) == ("up", "")
    assert judge(look("100"), True, 9, ("404", 80.0, "v")) == ("up", "")


def test_pings_between_the_two_servers_are_never_taken_for_it():
    plan = tn.Plan(["backpack-x.service"], ["backpack-x-kharej.service"], ports=[11430], ping="198.51.100.7")
    dead = look("100")
    assert tn.own_link(plan, dead, {"link_seen": True, "link_fails": 9}, pinged=True) == (False, 0)
    assert tn.judge(plan, dead, KH) == ("up", "")


# ------------------------------------------------------------------ the check, the repair and the page
def world(name, monkeypatch, side, rtt=True):
    now = int(time.time())

    with session() as db:
        n = len(db.scalars(select(Server)).all()) + 10
        ir, fr = Server(name="ir-" + name, host=f"203.0.113.{n}", role="iran", online=True), Server(name="fr-" + name, host=f"198.51.100.{n}", role="foreign", online=True)
        db.add_all([ir, fr])
        db.flush()
        t = Tunnel(name=name, type="backpack", transport="l3:xdi", port=9853, iran_server_id=ir.id, foreign_server_id=fr.id, state="up", state_since=now - 5000, forwarded_ports=[11430], created_at=now - 6000,
                   foreign_tunnel_ip="10.10.14.2", iran_tunnel_ip="10.10.14.1", record={"inner_net": 14})
        db.add(t)
        db.flush()
        db.add(TunnelCheck(tunnel_id=t.id, ts=now - 5500, ok=True, rtt_ms=21.6 if rtt else None, error=""))
        tid = t.id

    def query(node, plan, is_iran, quick=False):
        return side() if is_iran else tn.parse_side("".join(f"UNIT {u} active\n" for u in plan.foreign_units))

    for m in (tn, actions):
        monkeypatch.setattr(m, "_query", query)

    return tid


def side_of(name, rx):
    return lambda: tn.parse_side(f"UNIT backpack-{name}.service active\nIFACE bp14 UNKNOWN {rx} 13044\nPEER 10.10.14.2 100\nLISTEN 11430 1\nDATA 11430 000 0\nNOW 1000\n")


def test_the_check_calls_it_down_by_the_pings_of_this_build(monkeypatch):
    tid = world("own-a", monkeypatch, side_of("own-a", 77))          # (data once came in: only the stored ping proves the link)

    for _ in range(4):
        tn._check_tunnel(tid)

    with session() as db:
        t = db.get(Tunnel, tid)
        assert t.state == "down" and "no data comes back" in t.last_error and t.detail["link_seen"] is True and t.detail["link_fails"] == 4


def test_the_check_leaves_a_link_without_proof_alone(monkeypatch):
    tid = world("own-b", monkeypatch, side_of("own-b", 77), rtt=False)

    for _ in range(4):
        tn._check_tunnel(tid)

    with session() as db:
        assert db.get(Tunnel, tid).state == "up"


def test_a_cut_tunnel_whose_users_are_carried_leaves_the_service_connected(monkeypatch):
    """The owner, 2027-01-01: some services are cut and then the Doctor puts a stand-in - those must be shown as connected: say it from the configs."""
    tid = world("own-c", monkeypatch, side_of("own-c", 0))
    now = int(time.time())

    with session() as db:
        t = db.get(Tunnel, tid)
        t.state, t.state_since = "down", now - 3000
        ok = Config(name="Ownland", status="up", enabled=True, tunnel="own-c")
        cut = Config(name="Cutland", status="down", enabled=True, tunnel="own-c")
        db.add_all([ok, cut])
        db.flush()

        for k in range(40):
            db.add(ConfigSample(config_id=ok.id, ts=now - k * 60, up=True))
            db.add(ConfigSample(config_id=cut.id, ts=now - k * 60, up=k > 9))

    doc = statuspage.collect(now, [])
    rows = {c["name"]: c for c in doc["configs"]}
    assert rows["Ownland"]["up"] is True and not [i for i in doc["incidents"] if i["name"] == "Ownland"]
    assert rows["Cutland"]["up"] is False and [i for i in doc["incidents"] if i["name"] == "Cutland"]
