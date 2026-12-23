"""Temporary tunnels for an Iran server that went off (1.69.345; the owner, 2026-12-07: "do not wait five minutes: wait one minute, then build a temporary tunnel. If the old tunnel is not back within ten minutes
remove the old one; if it is back within ten minutes remove the new one and the old one carries on").
The tunnels of a dead server are no longer replaced: a new tunnel is built BESIDE each on another Iran server, the DNS follows it, the old one is kept - and the choice is made when the server is back or the time
is over. Nothing here touches a server: the builds, the removals, the DNS provider and the clock of the watch are fakes."""
import time

import pytest
from sqlalchemy import select
from test_failover import FakeProv, _dns_world, _servers_and_tunnels

from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Server, Tunnel
from nikatel.services import autopilot, builder, doctor, failover
from nikatel.services import settings as st


@pytest.fixture(autouse=True)
def _clean():
    failover._TEMPING.clear()
    failover._HOLD.items = None
    yield
    failover._TEMPING.clear()
    failover._HOLD.items = None


class World:
    """ir1 (off) carries t1, t2, t3; ir2 is the Iran server that takes the temporary tunnels. The watch sleeps on a clock of its own: `at(seconds, fn)` runs `fn` once that many seconds of the watch have passed."""

    def __init__(self, monkeypatch, dns=False):
        self.ids = ids = _servers_and_tunnels()
        self.old = sorted(ids[k] for k in ("t1", "t2", "t3"))

        with session() as db:
            db.get(Server, ids["ir1"]).online = False

            for tid in self.old:
                db.get(Tunnel, tid).state = "down"

        if dns:
            _dns_world(monkeypatch)

        monkeypatch.setattr(get_settings(), "read_only", False)
        self.told, self.said, self.removed, self.slept, self.hooks = [], [], [], [], []
        self.start = self.t = time.time()
        monkeypatch.setattr(failover, "_notice", self.told.append)
        monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: self.said.append(line))
        monkeypatch.setattr(autopilot, "_build_kind", self.build)
        monkeypatch.setattr(autopilot, "_wait", lambda aid, limit=900: (True, ["Built."]))
        monkeypatch.setattr(autopilot, "_wait_quiet", lambda aid, tunnel_id, limit=1800, loss_counts=True, conns=None: True)
        monkeypatch.setattr(builder, "delete_tunnel", self.delete)
        monkeypatch.setattr(failover, "_not_carrying", lambda aid, built: [])
        monkeypatch.setattr(failover, "_fast_kind", lambda aid, snap, target: "")
        monkeypatch.setattr(failover, "_best_kind", lambda aid, snap, target, cache, first_ok=False, prefer="": autopilot.kind_of(snap["type"], snap["transport"], snap["record"]))
        monkeypatch.setattr(failover, "_sleep", self.sleep)
        monkeypatch.setattr(failover, "_clock", lambda: self.t)

    def build(self, snap, iran_id, foreign_id, kind, opts=None):
        with session() as db:
            db.add(Tunnel(name=snap["name"], type="backhaul", transport="tcpmux", iran_server_id=iran_id, foreign_server_id=foreign_id, state="up", state_since=int(self.start) - 5,
                          forwarded_ports=[int(x) for x in str(snap["ports"]).split(",") if x]))

        return 0

    def delete(self, tid, keep_record=False, trash=False, skip_offline=False):
        with session() as db:
            row = db.get(Tunnel, tid)
            self.removed.append((tid, row.name, trash, skip_offline))
            db.delete(row)

        return ["removed"]

    def sleep(self, secs):
        self.slept.append(secs)
        self.t += secs

        for item in [h for h in self.hooks if h[0] <= self.t - self.start]:
            self.hooks.remove(item)
            item[1]()

    def at(self, seconds, fn):
        self.hooks.append((seconds, fn))

    def plan(self, pid="tmp-1", minutes_left=9):
        p = failover._make_plan(self.ids["ir1"], None, "down", target_id=self.ids["ir2"])
        p["id"] = pid
        p["down_since"] = int(self.start) - 70
        p["temp_until"] = int(self.start) + minutes_left * 60
        return p

    def comes_back(self):
        with session() as db:
            db.get(Server, self.ids["ir1"]).online = True

            for tid in self.old:
                row = db.get(Tunnel, tid)

                if row is not None:
                    row.state, row.state_since = "up", int(self.t)

    def on(self, server):
        with session() as db:
            return sorted(t.name for t in db.scalars(select(Tunnel).where(Tunnel.iran_server_id == self.ids[server])))

    def line(self, pid="tmp-1"):
        return next(h for h in st.get("failover")["history"] if h["id"] == pid)


# ------------------------------------------------------------------ the verdict (pure)
def test_the_verdict_of_the_watch():
    v = failover.temp_verdict
    down, up_long, up_new = ("down", 0), ("up", 1000 - 200), ("up", 1000 - 20)
    assert v({"on": False, "olds": [down, down]}, 1000, 1500) == "wait"                               # off, the time is not over
    assert v({"on": False, "olds": [down]}, 1500, 1500) == "over"                                     # off when the time is over: the temporary tunnels stay
    assert v({"on": True, "on_for": 200, "olds": [up_long, up_long]}, 1000, 1500) == "back"           # on, every old tunnel up for a minute: they carry on
    assert v({"on": True, "on_for": 200, "olds": [up_long, up_new]}, 1000, 1500) == "wait"            # one came up twenty seconds ago: not yet
    assert v({"on": True, "on_for": 200, "olds": [up_long, down]}, 1000, 1500) == "wait"              # all or nothing
    assert v({"on": True, "on_for": 20, "olds": [up_long]}, 1000, 1500) == "wait"                     # the server itself answers for twenty seconds only (a tunnel may still say "up" from before the cut)
    assert v({"on": False, "olds": [up_long]}, 1000, 1500) == "wait"                                  # the tunnel says up, the server does not answer: not back
    assert v({"on": True, "on_for": 30, "olds": [up_new]}, 1500 + 60, 1500) == "wait"                 # on when the time is over: two minutes more for its tunnels
    assert v({"on": True, "on_for": 30, "olds": [down]}, 1500 + failover.TEMP_SLACK, 1500) == "over"  # ... and no longer
    assert v({"on": True, "on_for": 500, "olds": []}, 1000, 1500) == "over"                           # no old tunnel is left on it (removed, moved by hand): nothing to wait for
    assert v({"on": True, "olds": [("up", 990)]}, 1000, 0, hold=0, slack=0) == "back"                 # the look after the DNS has settled: up is enough
    assert v({"on": False, "olds": [("up", 990)]}, 1000, 0, hold=0, slack=0) == "over"


# ------------------------------------------------------------------ the server does not come back
def test_a_dead_server_gets_temporary_tunnels_and_keeps_its_own_until_the_time_is_over(monkeypatch):
    w = World(monkeypatch)
    p = w.plan()
    seen = {}

    def look():
        seen["ir1"], seen["ir2"] = w.on("ir1"), w.on("ir2")
        seen["temp"] = st.get("failover")["temp"]
        seen["line"] = dict(w.line())
        seen["moves"] = doctor.state()["moves"]

    w.at(10, look)
    assert failover._work(7, p) is True
    assert seen["ir1"] == ["t1", "t2", "t3"] and len(seen["ir2"]) == 3 and not set(seen["ir2"]) & {"t1", "t2", "t3"}      # while the time runs: the old tunnels are untouched, a temporary one stands beside each
    assert len(seen["temp"]) == 1 and seen["temp"][0]["id"] == "tmp-1" and sorted(i["old"] for i in seen["temp"][0]["items"]) == w.old and seen["temp"][0]["until"] == p["temp_until"]
    assert seen["line"]["temp"] == "wait" and seen["line"]["moved"] == 3 and seen["moves"] == []                              # (not in the Doctor's ledger yet: nothing has moved for good)
    assert w.t - w.start >= 9 * 60 and w.removed and all(x[0] in w.old and x[2] is True and x[3] is True for x in w.removed)   # the time is over: the OLD ones go (to the trash; the dead server is not asked)
    assert sorted(x[0] for x in w.removed) == w.old
    assert w.on("ir1") == [] and w.on("ir2") == ["t1", "t2", "t3"]                                                              # ... and the temporary ones take their names
    m = doctor.state()["moves"][0]
    assert sorted(m["tunnels"]) == ["t1", "t2", "t3"] and m["ok"] is True and m["from"] == "ir1" and m["to"] == "ir2" and len(m["leftover"]) == 3      # the ledger: they return after its healthy hour, its files are purged when it is back
    assert w.line()["temp"] == "kept" and st.get("failover")["temp"] == [] and failover._TEMPING == set()
    s = st.get("failover")
    assert failover._busy(s, w.ids["ir1"], int(time.time())) is True                                                           # a failover that did something, as always
    assert any("did not come back" in x for x in w.told) and any("TEMPORARY" in x or "temporary" in x for x in w.said)


def test_a_temporary_tunnel_that_is_not_up_never_costs_the_old_one(monkeypatch):
    w = World(monkeypatch)
    p = w.plan(minutes_left=2)

    def break_one():
        with session() as db:
            row = db.scalars(select(Tunnel).where(Tunnel.iran_server_id == w.ids["ir2"]).order_by(Tunnel.id)).first()
            row.state = "down"

    w.at(30, break_one)
    assert failover._work(7, p) is False
    assert len(w.removed) == 2 and len(w.on("ir1")) == 1 and len(w.on("ir2")) == 3      # two were taken over; the third old tunnel is kept beside its temporary one, which does not work
    assert any("is not up, so the old one is NOT removed" in x for x in w.said)
    assert len(doctor.state()["moves"][0]["tunnels"]) == 2 and doctor.state()["moves"][0]["ok"] is False


# ------------------------------------------------------------------ the server comes back in time
def test_a_server_that_is_back_inside_the_time_keeps_its_tunnels_and_the_temporary_ones_go(monkeypatch):
    w = World(monkeypatch)
    p = w.plan()
    w.at(100, w.comes_back)
    assert failover._work(7, p) is True
    assert 100 + failover.TEMP_HOLD <= w.t - w.start < 9 * 60                                              # a minute after it was back, long before the time was over

    with session() as db:
        assert sorted(t.id for t in db.scalars(select(Tunnel))) == w.old                                   # the very same tunnels, nothing rebuilt

    assert w.on("ir1") == ["t1", "t2", "t3"] and w.on("ir2") == []
    assert len(w.removed) == 3 and all(x[0] not in w.old and x[2] is False for x in w.removed)             # only the temporary ones were removed
    assert w.line()["temp"] == "returned" and doctor.state()["moves"] == []                                # nothing in the ledger: nothing has to return
    assert st.get("failover")["temp"] == [] and failover._TEMPING == set()
    assert failover._busy(st.get("failover"), w.ids["ir1"], int(time.time())) is False                     # ... and when it goes off again it is acted for again
    assert any("came back" in x and "carry on" in x for x in w.told)


def test_the_dns_goes_back_first_and_the_temporary_tunnels_wait_for_it_to_settle(monkeypatch):
    w = World(monkeypatch, dns=True)
    p = w.plan()
    n = len(p["dns"])
    grace = min(failover.TTL_WAIT_MAX, max((int(d.get("ttl") or 0) if int(d.get("ttl") or 0) > 1 else 300) for d in p["dns"]) + failover.TTL_GRACE)
    assert n >= 2
    w.at(100, w.comes_back)
    assert failover._work(7, p) is True
    kinds = [c[0] for c in FakeProv.calls]
    assert kinds == ["update"] * n + ["back"] * n                                                          # the records followed the temporary tunnels, and went back
    assert grace in w.slept and grace > failover.TEMP_POLL                                                 # (the longest TTL + five minutes) before a temporary tunnel is removed
    assert w.on("ir1") == ["t1", "t2", "t3"] and w.on("ir2") == [] and w.line()["temp"] == "returned"
    assert all(x["restored"] for x in st.get("failover")["dns_log"])


def test_when_the_dns_cannot_be_put_back_nothing_is_removed(monkeypatch):
    w = World(monkeypatch, dns=True)
    p = w.plan()
    w.at(100, w.comes_back)

    def boom(plan_id):
        raise RuntimeError("the provider said no")

    monkeypatch.setattr(failover, "undo", boom)
    assert failover._work(7, p) is False
    assert w.removed == [] and w.on("ir1") == ["t1", "t2", "t3"] and len(w.on("ir2")) == 3                 # both run: the records still point at the temporary ones
    assert any("could not be put back" in x for x in w.said) and st.get("failover")["temp"] == []


def test_a_server_that_goes_off_again_while_the_dns_settles_loses_its_tunnels_after_all(monkeypatch):
    w = World(monkeypatch, dns=True)
    p = w.plan()
    w.at(100, w.comes_back)

    def off_again():
        with session() as db:
            db.get(Server, w.ids["ir1"]).online = False

    w.at(100 + failover.TEMP_HOLD + 300, off_again)                                                        # in the middle of the ten minutes the records need
    n = len(p["dns"])
    assert failover._work(7, p) is True
    assert [c[0] for c in FakeProv.calls] == ["update"] * n + ["back"] * n + ["update"] * n                 # there, back, and there again
    assert w.on("ir1") == [] and w.on("ir2") == ["t1", "t2", "t3"] and w.line()["temp"] == "kept"


# ------------------------------------------------------------------ a restart of the panel while the DNS settles (1.69.389; seen 2026-12-23)
def _grace(p):
    return min(failover.TTL_WAIT_MAX, max((int(d.get("ttl") or 0) if int(d.get("ttl") or 0) > 1 else 300) for d in p["dns"]) + failover.TTL_GRACE)


def _dies_while_the_dns_settles(monkeypatch, w, p):
    """The server comes back, the records go back - and the process dies in the wait for them to settle. Returns the watch as `resume_temp` of the new process starts it."""
    grace = _grace(p)
    w.at(100, w.comes_back)

    def sleep(secs):
        if secs == grace:
            raise KeyboardInterrupt

        w.sleep(secs)

    monkeypatch.setattr(failover, "_sleep", sleep)

    with pytest.raises(KeyboardInterrupt):
        failover._work(7, p)

    assert st.get("failover")["temp"][0]["dns_back"] and len(w.on("ir2")) == 3 and all(x["restored"] for x in st.get("failover")["dns_log"])
    failover._TEMPING.clear()                                                                              # the new process knows of no watch
    monkeypatch.setattr(failover, "_sleep", w.sleep)
    w.t += 20 * 60                                                                                         # ... and it starts long after the time of the watch was over
    started = []
    monkeypatch.setattr(autopilot, "_start", lambda label, fn, *a, **kw: started.append((fn, a)) or 9)
    failover.resume_temp()
    assert len(started) == 1
    return started[0]


def test_a_restart_while_the_dns_settles_does_not_cost_the_old_tunnels(monkeypatch):
    w = World(monkeypatch, dns=True)
    p = w.plan(minutes_left=4)
    n = len(p["dns"])
    fn, args = _dies_while_the_dns_settles(monkeypatch, w, p)
    assert fn(9, *args) is True
    assert w.on("ir1") == ["t1", "t2", "t3"] and w.on("ir2") == []                                         # the old tunnels, the ones the records point at again, carry on
    assert len(w.removed) == 3 and all(x[0] not in w.old for x in w.removed)                               # only the temporary ones were removed
    assert [c[0] for c in FakeProv.calls] == ["update"] * n + ["back"] * n                                 # the records were not touched a third time
    assert _grace(p) not in w.slept                                                                        # (the wait was over long ago: nothing more to wait for)
    assert w.line()["temp"] == "returned" and st.get("failover")["temp"] == [] and failover._TEMPING == set()
    assert any("before the panel restarted" in x for x in w.said)


def test_a_restart_while_the_dns_settles_and_the_server_is_off_again(monkeypatch):
    w = World(monkeypatch, dns=True)
    p = w.plan(minutes_left=4)
    n = len(p["dns"])
    fn, args = _dies_while_the_dns_settles(monkeypatch, w, p)

    with session() as db:
        db.get(Server, w.ids["ir1"]).online = False

    assert fn(9, *args) is True
    assert [c[0] for c in FakeProv.calls] == ["update"] * n + ["back"] * n + ["update"] * n                 # there, back, and there again: the records never stay on a server without its tunnels
    assert w.on("ir1") == [] and w.on("ir2") == ["t1", "t2", "t3"] and w.line()["temp"] == "kept" and st.get("failover")["temp"] == []


class SeenProv(FakeProv):
    """A provider that can also be asked where its records point (`_current_ips`)."""
    ips: dict = {}          # noqa: RUF012  shared on purpose, like the calls
    refuse = False

    def records(self, domain):
        return [{"id": rid, "ips": list(v)} for rid, v in SeenProv.ips.items()]

    def update(self, domain, rid, name, ips, ttl, cloud):
        if SeenProv.refuse:
            raise RuntimeError("the provider said no")

        SeenProv.ips[str(rid)] = list(ips)
        return super().update(domain, rid, name, ips, ttl, cloud)


def _seen_world(monkeypatch):
    w = World(monkeypatch, dns=True)
    p = w.plan(minutes_left=4)
    SeenProv.ips, SeenProv.refuse = {str(d["id"]): [p["ip"]] for d in p["dns"]}, False
    monkeypatch.setattr(failover.dnsprov, "provider", lambda acc: SeenProv(acc))
    return w, p


def test_no_old_tunnel_is_removed_while_a_record_points_at_its_server(monkeypatch):
    w, p = _seen_world(monkeypatch)
    n = len(p["dns"])

    def someone_points_them_back():
        for rid in SeenProv.ips:
            SeenProv.ips[rid] = [p["ip"]]

    w.at(120, someone_points_them_back)                                                                    # (a watch of an older version that was cut short, or a hand)
    assert failover._work(7, p) is True
    assert [c[0] for c in FakeProv.calls] == ["update"] * n + ["update"] * n                               # pointed at the temporary tunnels again, BEFORE the old ones went
    assert all(p["ip"] not in v for v in SeenProv.ips.values())
    assert w.on("ir1") == [] and w.on("ir2") == ["t1", "t2", "t3"] and w.line()["temp"] == "kept"
    assert any("before an old tunnel is removed" in x for x in w.said)


def test_a_record_that_cannot_follow_keeps_the_old_tunnels(monkeypatch):
    w, p = _seen_world(monkeypatch)

    def back_and_stuck():
        for rid in SeenProv.ips:
            SeenProv.ips[rid] = [p["ip"]]

        SeenProv.refuse = True

    w.at(120, back_and_stuck)
    assert failover._work(7, p) is False
    assert w.removed == [] and w.on("ir1") == ["t1", "t2", "t3"] and len(w.on("ir2")) == 3                 # both run: nothing is removed under a name that points at it
    assert any("NO old tunnel is removed" in x for x in w.said) and st.get("failover")["temp"] == []


# ------------------------------------------------------------------ a restart of the panel, and the parts of one server
def test_a_restart_of_the_panel_does_not_lose_the_watch(monkeypatch):
    w = World(monkeypatch)
    p = w.plan(minutes_left=2)
    stop = []

    def crash(secs):
        stop.append(secs)
        raise KeyboardInterrupt                                                                            # (the process dies in the middle of the watch: no `finally` of ours may drop the record)

    monkeypatch.setattr(failover, "_sleep", crash)

    with pytest.raises(KeyboardInterrupt):
        failover._work(7, p)

    assert len(st.get("failover")["temp"]) == 1 and len(w.on("ir2")) == 3
    failover._TEMPING.clear()                                                                              # the new process knows of no watch
    monkeypatch.setattr(failover, "_sleep", w.sleep)
    started = []
    monkeypatch.setattr(autopilot, "_start", lambda label, fn, *a, **kw: started.append((label, fn, a)) or 9)
    failover.resume_temp()
    failover.resume_temp()                                                                                 # the job runs every minute: the watch is taken up once
    assert [x[0] for x in started] == ["failover ir1"] and failover._TEMPING == {"tmp-1"}
    fn, args = started[0][1], started[0][2]
    assert fn(9, *args) is True                                                                            # the same watch: the time is over, the old tunnels go
    assert w.on("ir1") == [] and w.on("ir2") == ["t1", "t2", "t3"] and st.get("failover")["temp"] == [] and w.line()["temp"] == "kept"


def test_a_watch_that_cannot_start_now_is_tried_again(monkeypatch):
    st.put("failover", {"temp": [{"id": "w-1", "server_id": 1, "server": "ir1", "target": {"id": 2, "name": "ir2"}, "items": [], "until": 0}]})

    def refuse(label, fn, *a, **kw):
        raise ValueError("a story of this server runs already")

    monkeypatch.setattr(autopilot, "_start", refuse)
    failover.resume_temp()
    assert failover._TEMPING == set() and len(st.get("failover")["temp"]) == 1


def test_the_parts_of_one_server_are_built_first_and_watched_together(monkeypatch):
    order = []
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: order.append(("say", done, ok)) if done else None)

    def work(aid, q, finish=True):
        order.append(("build", q["id"]))
        failover._HOLD.items.append({"id": q["id"]})
        return True

    def end(aid, e):
        order.append(("watch", e["id"]))
        return e["id"] != "p-2"

    monkeypatch.setattr(failover, "_work", work)
    monkeypatch.setattr(failover, "_temp_end", end)
    assert failover._run_parts(7, [{"id": "p-1"}, {"id": "p-2"}]) is False                                 # (the second watch ended with a problem)
    assert order[:2] == [("build", "p-1"), ("build", "p-2")] and sorted(order[2:4]) == [("watch", "p-1"), ("watch", "p-2")] and order[4] == ("say", True, False)
    assert failover._HOLD.items is None


# ------------------------------------------------------------------ the settings
def test_the_two_times_are_saved_by_the_doctors_settings(client):
    j = client.put("/api/settings/repair", json={"mode": "off", "wait_minutes": 2, "temp_minutes": 15}).json()
    assert j["wait_minutes"] == 2 and j["temp_minutes"] == 15
    j = client.put("/api/settings/repair", json={"mode": "off"}).json()
    assert j["wait_minutes"] == 2 and j["temp_minutes"] == 15                                              # a save that does not name them (an older page) leaves them as they are
    assert client.put("/api/settings/repair", json={"mode": "off", "wait_minutes": 0}).status_code == 422  # never under a minute
    assert client.put("/api/settings/repair", json={"mode": "off", "temp_minutes": 0}).json()["temp_minutes"] == 0


def test_the_page_asks_for_the_minute_and_says_what_happens():
    import pathlib

    js = (pathlib.Path(failover.__file__).parent.parent / "web" / "app.js").read_text(encoding="utf-8")
    assert 'cfg("wait_minutes", "Iran server down for", "min", rp.wait_minutes || 1, 1, 60, 1)' in js and 'cfg("server_minutes"' not in js
    assert js.count('wait_minutes: apNum("wait_minutes", 1)') == 2 and "temporary tunnels are built on another Iran server" in js
