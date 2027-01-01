"""1.69.375 - the far standby: for every tunnel a second tunnel from ANOTHER Iran server, kept idle; a tunnel that is cut hands its users to it inside Iran, and they go back when it has held.

The owner, 2026-12-23: "the Doctor must always have a standby path from another Iran server that takes the place of the tunnel the moment it is cut, until the tunnel is fine again and its Iran server is
stable" - the night before one Iran server lost half of its packets toward abroad and the warm standby of its tunnel, on the same server, was as sick as the tunnel.
Nothing here touches a server: the ranking, the builders, the checks, the detour's actions and Telegram are fakes."""
import time

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import ActionLog, Config, Event, Server, Tunnel, is_standby
from nikatel.services import (
    actions,
    autopilot,
    build_other,
    builder,
    detour,
    doctor,
    farstandby,
    knowledge,
    orphans,
    standby,
    telegram,
    weather,
)
from nikatel.services import settings as st
from nikatel.services import tunnels as tun

far = farstandby


# ------------------------------------------------------------------ pure
def test_the_name_the_provider_and_the_ports_of_a_far_standby():
    assert far.far_name("sw-abc01", set()) == "sw-abc01-fs" and len(far.far_name("de3-rapidxx01", set())) <= 15
    assert far.far_name("sw-abc01", {"sw-abc01-fs"}) == "sw-abc01-fs2" and far.far_name("de3-abcdef01", {"de3-abcdef01-fs"}) == "de3-abcdef0-fs2"
    assert far.provider("Abc02") == "abc" and far.provider("abc-5") == "abc" and far.provider("xy10") == "xy" and far.provider("plain") == "plain" and far.provider("") == ""
    text, mapping = far.far_ports("8075,11433:8680", set(), standby.shift_mapping)
    assert text == "58075:8075,61433:8680" and mapping == {8075: 58075, 11433: 61433}
    text, mapping = far.far_ports("8075,11433:8680", {58075}, standby.shift_mapping)          # the first shift meets a port that is taken there: the next one
    assert text == "53075:8075,56433:8680" and mapping == {8075: 53075, 11433: 56433}

    try:
        far.far_ports("8075", {58075, 53075, 43075}, standby.shift_mapping)
        raise AssertionError("no shift is free")
    except ValueError as e:
        assert "already used" in str(e)


def test_the_other_iran_server_is_of_another_provider_first_then_the_least_loaded():
    rows = [{"id": 2, "name": "abc02", "quality": 95, "resources": 90}, {"id": 3, "name": "xyz01", "quality": 80, "resources": 70}, {"id": 4, "name": "xyz02", "quality": 75, "resources": 70},
            {"id": 5, "name": "kl01", "quality": 40, "resources": 90}, {"id": 6, "name": "mn01", "quality": 90, "resources": 20}, {"id": 7, "name": "op01", "quality": 90, "resources": 90, "twin": "tr3-x"},
            {"id": 8, "name": "qr01", "quality": 90, "resources": 90, "online": False}, {"id": 9, "name": "st01", "quality": 90, "resources": 90, "prev_cut": True}]
    pick = far.pick_server
    assert pick(rows, "abc01", {})["id"] == 3                           # the best rank is the same provider as the tunnel's own server: another provider first
    assert pick(rows, "abc01", {3: 2})["id"] == 4                       # ... and of those the one that holds the fewest far standbys
    assert pick(rows, "abc01", {}, {3, 4})["id"] == 2                   # no other provider left: the same provider is better than none
    assert pick(rows, "abc01", {}, {2, 3, 4}) is None                   # poor line, no room, a twin, off, a cut tunnel of its own: never
    assert pick([], "abc01", {}) is None and pick(rows, "zz01", {})["id"] == 2
    assert pick([{"id": 3, "name": "xyz01", "score": 0}], "abc01", {}) is None and pick([{"id": 3, "name": "xyz01"}], "abc01", {}) is None          # a server that was not measured


def test_a_far_standby_that_no_longer_fits_its_tunnel():
    p = {"iran_id": 1, "foreign_id": 9, "ports": [8075, 11433]}
    f = {"iran_id": 2, "foreign_id": 9, "map": {8075: 58075, 11433: 61433}}
    assert far.stale(p, f) == ""
    assert "another foreign server" in far.stale({**p, "foreign_id": 8}, f)
    assert "own Iran server" in far.stale({**p, "iran_id": 2}, f)
    assert "ports of the tunnel changed" in far.stale({**p, "ports": [8075]}, f)


def test_what_is_done_for_one_tunnel():
    now = 100_000
    up = {"state": "up", "state_since": now - 5000, "created_at": now - 90_000, "iran_online": True}
    down = {**up, "state": "down", "state_since": now - 25}
    f = {"state": "up", "state_since": now - 5000, "stale": ""}

    def d(p, f, **kw):
        return far.decide(p, f, **{"now": now, "on": True, "auto": True, **kw})[0]

    assert d(up, None) == "build"
    assert d(up, None, building=True) == "wait" and d(up, None, calm=False) == "wait" and d(up, None, wait_until=now + 5) == "wait" and d(up, None, built_at=now - 100) == "wait"
    assert d(up, None, auto=False) == "wait" and d(down, None) == "wait" and d({**up, "created_at": now - 60}, None) == "wait"          # a tunnel that is cut or new gets none now
    assert d(up, f) == "wait"
    assert d(down, f) == "takeover"
    assert d({**down, "state_since": now - 3}, f) == "wait"                                   # not down for five seconds yet
    assert d(down, f, standby_carries=True) == "takeover" and d(down, f, standby_carries=True, theirs=True) == "wait"          # the far standby comes first; a handover by hand or of a swap is theirs
    assert d(down, {**f, "state": "down"}) == "wait" and d(down, f, auto=False) == "wait" and d(down, f, retry_at=now + 30) == "wait"
    assert d({**down, "iran_online": False}, f) == "wait"                                     # a server that is off cannot be asked: the DNS failover's work
    assert d({**up, "state": "degraded"}, f) == "wait" and d({**up, "state": "degraded"}, f, hard="nothing passes through it") == "takeover"          # it still carries its users - unless nothing passes
    assert d(down, f, routed=True) == "hold" and d(up, f, routed=True) == "hold"              # the way back is the detour's
    assert d(up, {**f, "state": "down", "state_since": now - 1000}) == "rebuild" and d(up, {**f, "state": "down", "state_since": now - 100}) == "wait"
    assert d(down, {**f, "state": "down", "state_since": now - 1000}) == "wait"               # never while the tunnel is cut
    stale = {**f, "stale": "the tunnel goes to another foreign server now"}
    assert d(up, stale) == "drop" and d(up, stale, routed=True, routed_since=now - 60) == "hold" and d(up, stale, routed=True, routed_since=now - 2000) == "drop"
    assert d(up, f, on=False) == "drop" and d(up, None, on=False) == "wait" and d(down, f, on=False, routed=True) == "hold"


def test_the_far_standby_comes_first_and_the_standby_of_the_same_server_never_holds_it_back():
    """1.69.395 - the owner, 2026-12-24: every config that is cut must get its standby at once, and the standby must be from another Iran server. (1.69.375 gave the warm standby of the same server the first word,
    1.69.377 let the far one in only when the warm one was proven no cure - seen 2026-12-23: an Iran server lost 45 % toward the internet and the far standby stood by for four minutes.)"""
    now = 100_000
    down = {"state": "down", "state_since": now - 60, "created_at": now - 90_000, "iran_online": True}
    again = {**down, "state": "starting", "state_since": now - 30}          # the repair removed the tunnel and builds it again: its row does not say "down"
    f = {"state": "up", "state_since": now - 5000, "stale": ""}
    sick = "the own line of abc01 is disturbed"

    def d(p, f, **kw):
        return far.decide(p, f, **{"now": now, "on": True, "auto": True, **kw})

    assert d(down, f, standby_carries=True, held_since=now - 40) == ("takeover", "down for 60 s")                               # the warm standby holds the users: they go on to the other Iran server all the same
    assert d(again, f, standby_carries=True, held_since=now - 40) == ("takeover", "its users stand on the standby of the same Iran server")
    assert d(again, f, standby_carries=True, held_since=now - 40, sick=sick) == ("takeover", "its users stand on the standby of the same Iran server - " + sick)
    assert d(again, f, held_since=now - 40) == ("takeover", "its users stand on the standby of the same Iran server, which is not up")
    assert d(again, f)[0] == "wait" and d(again, f, standby_carries=True, held_since=now - 2)[0] == "wait"                      # nobody holds its users / held for two seconds only
    assert d({**down, "state": "degraded"}, f, standby_carries=True, held_since=now - 40)[0] == "takeover"                      # handed over for its loss: not on the same server
    assert d({**down, "state": "up"}, f, standby_carries=True, held_since=now - 40)[0] == "wait"                                # the tunnel is back: the warm standby gives the users back itself
    assert d(down, f, standby_carries=True, held_since=now - 40, theirs=True) == ("wait", "its users were put on the standby of the same server by hand or by a swap: that is theirs")
    assert d(down, {**f, "state": "down"}, standby_carries=True, held_since=now - 40)[0] == "wait"                              # the same rails as any takeover
    assert d(down, f, standby_carries=True, held_since=now - 40, auto=False)[0] == "wait"
    assert d({**down, "iran_online": False}, f, standby_carries=True, held_since=now - 40)[0] == "wait"

    nothing = "port 8072 accepts connections but no data comes back through the tunnel"
    assert far.hard_cut({"state": "degraded", "state_since": now - 10, "last_error": nothing}, now, 5) == f"nothing passes through it ({nothing})"
    assert far.hard_cut({"state": "degraded", "state_since": now - 2, "last_error": nothing}, now, 5) == ""                     # for two seconds only
    assert far.hard_cut({"state": "degraded", "state_since": now - 60, "last_error": "35% loss on the GRE link"}, now, 5) == ""  # it loses packets but carries: the repair's business
    assert far.hard_cut({"state": "degraded", "state_since": now - 60, "last_error": "port 8075 answers on the server but not from abc02: blocked in front of the server"}, now, 5) == ""          # the users do not reach the server: no rule ON it helps
    assert far.hard_cut({"state": "up", "state_since": now - 60, "last_error": nothing}, now, 5) == "" and far.hard_cut({"state": "degraded", "state_since": now - 60, "last_error": "port 8072 is not listening on the Iran server"}, now, 5)

    net = {"at": now - 100, "now": "bad", "level": "ok", "anchor": 45.0, "domestic": 0.0, "foreign": 2.5}
    assert far.line_sick(net, now, "abc01") == "the own line of abc01 is disturbed (it loses 45 % toward the internet, 2.5 % toward the foreign servers)"
    assert far.line_sick({**net, "now": "down"}, now) and far.line_sick({"at": now, "level": "bad"}, now) == "the own line of its Iran server is disturbed"
    assert far.line_sick({**net, "now": "ok", "level": "bad"}, now) == ""                    # the newest look is fine again
    assert far.line_sick({**net, "now": "weak"}, now) == "" and far.line_sick(None, now) == "" and far.line_sick({}, now) == ""
    assert far.line_sick({**net, "at": now - far.NET_FRESH - 5}, now) == ""                  # an old look says nothing about now
    assert far.line_sick({**net, "domestic": 30.0}, now) == ""                               # it cannot reach the other Iran servers either

    cfg = [{"name": "B", "status": "down", "checked_at": now - 10}, {"name": "A", "status": "down", "checked_at": now - 5}, {"name": "C", "status": "up", "checked_at": now - 5}]
    assert far.users_down(cfg, now - 60) == "A, B do not answer through it" and far.users_down(cfg[:1], now - 60) == "B does not answer through it"
    assert far.users_down(cfg, now - 20) == ""                                               # tested before the warm standby had them (or in its first seconds)
    assert far.users_down(cfg[2:], now - 60) == "" and far.users_down([], now - 60) == ""


def test_a_port_of_a_far_standby_goes_back_only_after_its_own_hold():
    ports = {"8075": {"host": "203.0.113.9", "port": 58075, "to_id": 9, "far": True, "hold": 600}, "1822": {"host": "203.0.113.9", "port": 1822, "to_id": 9}}
    there = {(9, 58075), (9, 1822)}
    now = 10_000
    assert detour.decide(ports, True, {8075: ("up", now - 61), 1822: ("up", now - 61)}, there, now) == [(1822, "its own tunnel carries again")]
    assert detour.decide(ports, True, {8075: ("up", now - 601)}, there, now) == [(8075, "its own tunnel carries again")]
    assert detour.decide(ports, True, {}, {(9, 1822)}, now) == [(8075, "the tunnel it led to is gone")]
    text = ssh.render_action("detour_on", {"MAP": "8075:203.0.113.9:58075,11433:203.0.113.9:61433"})          # the action already takes another port on the other server
    assert "map='8075:203.0.113.9:58075,11433:203.0.113.9:61433'" in text


def test_a_far_standby_is_a_hidden_helper_of_its_tunnel():
    assert is_standby({"far_of": "t1"}) and is_standby({"standby_of": "t1"}) and not is_standby({"port_mapping": "1"}) and not is_standby({"far_of": ""})


# ------------------------------------------------------------------ the job
class World:
    """t1 (ports 8075, 11433) runs between abc01 and fo1 and is up; abc02 is of the same provider, xyz01 of another; both could carry a far standby."""

    def __init__(self, monkeypatch, state="up"):
        monkeypatch.setattr(get_settings(), "read_only", False)
        monkeypatch.setattr(far.jobs, "stopping", lambda: False)
        monkeypatch.setattr(detour.jobs, "stopping", lambda: False)
        self.calls, self.told, self.rules, self.skip, self.builds, self.removed, self.checked, self.build_ok, self.kind = [], [], {}, [], [], [], [], True, "wssmux"

        for d in (far._BUILDS, far._CHECKED, far._RETRY, far._MISSING, far._NOTE, far._NOBUILD):
            d.clear()

        far._STATE["built_at"] = 0.0
        tun.HANDED.clear()
        now = int(time.time())

        with session() as db:
            a1 = Server(name="abc01", host="203.0.113.5", role="iran", online=True)
            a2 = Server(name="abc02", host="203.0.113.6", role="iran", online=True)
            x1 = Server(name="xyz01", host="203.0.113.9", role="iran", online=True)
            fo = Server(name="fo1", host="198.51.100.1", role="foreign", online=True)
            fo2 = Server(name="fo2", host="198.51.100.2", role="foreign", online=True)
            db.add_all([a1, a2, x1, fo, fo2])
            db.flush()
            db.add(Tunnel(name="t1", type="backhaul", transport="tcpmux", iran_server_id=a1.id, foreign_server_id=fo.id, state=state, state_since=now - 5000, created_at=now - 90_000,
                          forwarded_ports=[8075, 11433], record={"port_mapping": "8075,11433:8680"}))
            db.flush()
            self.ids = {s.name: s.id for s in (a1, a2, x1, fo, fo2)}

        self.rows = [{"id": self.ids["abc02"], "name": "abc02", "quality": 95, "resources": 90}, {"id": self.ids["xyz01"], "name": "xyz01", "quality": 85, "resources": 80}]
        monkeypatch.setattr(far, "_ranking", lambda p: [r for r in self.rows if r["id"] != p["iran_id"]])
        monkeypatch.setattr(autopilot, "quiet_now", lambda: False)
        monkeypatch.setattr(autopilot, "storm_now", lambda: False)
        monkeypatch.setattr(actions, "doctor_mode", lambda: "move")
        monkeypatch.setattr(knowledge, "plan_for", lambda *a, **k: (["tcpmux", "wssmux"], []))
        monkeypatch.setattr(standby, "choose_kind", lambda kinds, primary, pair, now, **k: (self.kind, "the test's type") if self.kind and self.kind not in k.get("skip", ()) else ("", "no type is left for this pair"))
        monkeypatch.setattr(weather, "blocked_families", lambda *a, **k: set())
        monkeypatch.setattr(builder, "start_build", self.start)
        monkeypatch.setattr(build_other, "start_build", lambda i, f, ports, k, tr, opts, **kw: self.start(i, f, ports, tr, **kw))
        monkeypatch.setattr(builder, "delete_tunnel", self.delete)
        monkeypatch.setattr(tun, "check_tunnel", lambda tid, **k: self.checked.append(tid))
        monkeypatch.setattr(detour, "run_action", self.act)
        monkeypatch.setattr(detour, "run_script", lambda node, name, params=None, timeout=40: "DETOUR 9 1 x")
        monkeypatch.setattr(telegram, "send_text", lambda text, require_enabled=True: self.told.append(text) or (True, ""))

    def start(self, iran_id, foreign_id, ports, tr, forced_name="", opts=None, standby_of="", hidden_key="standby_of", extra_record=None, **kw):
        now = int(time.time())
        self.builds.append({"iran": iran_id, "foreign": foreign_id, "ports": ports, "tr": tr, "name": forced_name, "of": standby_of, "key": hidden_key, "extra": extra_record, "measure": kw.get("measure")})

        with session() as db:
            e = ActionLog(ref=forced_name, action="standby", source="manual", story=["built" if self.build_ok else "the tunnel started but no data passes"], ok=self.build_ok, finished_at=now)
            db.add(e)

            if self.build_ok:
                db.add(Tunnel(name=forced_name, enabled=False, type="backhaul", transport=tr, iran_server_id=iran_id, foreign_server_id=foreign_id, state="up", state_since=now, created_at=now,
                              forwarded_ports=[int(x.split(":")[0]) for x in ports.split(",")], record={"port_mapping": ports, hidden_key: standby_of, **(extra_record or {})}))

            db.flush()
            return e.id

    def delete(self, tid, **kw):
        with session() as db:
            t = db.get(Tunnel, tid)
            self.removed.append(t.name)
            db.delete(t)

        return ["removed"]

    def act(self, node, name, params=None, timeout=90):
        self.calls.append((node.host, name, dict(params or {})))
        mine = self.rules.setdefault(node.host, set())

        if name == "detour_on":
            for e in params["MAP"].split(","):
                p, h, q = e.split(":")

                if f"{h}:{q}" not in self.skip:
                    mine.add(int(p))

            return f"DETOUR_ON {len(mine)} {','.join(self.skip) or '-'}"

        if params["PARK"] == "1":
            mine -= {int(p) for p in params["PORTS"].split(",")}
            return f"DETOUR_OFF {len(mine)} 3"

        self.rules.pop(node.host, None)
        return "DETOUR_OFF 0 0"

    def t(self, name="t1"):
        with session() as db:
            row = db.query(Tunnel).filter_by(name=name).one_or_none()
            return None if row is None else {"id": row.id, "state": row.state, "enabled": row.enabled, "iran": row.iran_server_id, "foreign": row.foreign_server_id, "ports": list(row.forwarded_ports or []), "record": dict(row.record or {})}

    def set(self, name="t1", **kw):
        with session() as db:
            row = db.query(Tunnel).filter_by(name=name).one()

            for k, v in kw.items():
                setattr(row, k, v)

    def route(self):
        return (st.get("detour")["routes"] or {}).get(str(self.ids["abc01"])) or {}

    def age_route(self, **back):
        key = str(self.ids["abc01"])
        r = dict(self.route())
        r.update({k: int(r.get(k) or time.time()) - v for k, v in back.items()})
        st.put("detour", {"routes": {key: r}})

    def age_ports(self, seconds):
        """The ports of the route were put this long ago (1.69.400: a far standby's port stands for its own hold, counted from when it was put)."""
        key = str(self.ids["abc01"])
        r = dict(self.route())
        r["ports"] = {p: {**v, "at": int(v.get("at") or time.time()) - seconds} for p, v in (r.get("ports") or {}).items()}
        st.put("detour", {"routes": {key: r}})

    def events(self):
        with session() as db:
            return [e.text for e in db.query(Event).order_by(Event.id) if e.text.startswith("Far standby")]

    def built(self):
        """Run the job until the far standby stands (the build, then the turn that takes it in)."""
        far.run()
        far.run()
        self.set("t1-fs", created_at=int(time.time()) - 4000)          # (a far standby that was just built is not looked at again for a minute)
        return self.t("t1-fs")


def test_every_tunnel_gets_a_far_standby_on_an_iran_server_of_another_provider(monkeypatch):
    w = World(monkeypatch)
    far.run()
    assert len(w.builds) == 1
    b = w.builds[0]
    assert b["iran"] == w.ids["xyz01"] and b["foreign"] == w.ids["fo1"] and b["name"] == "t1-fs" and b["of"] == "t1" and b["key"] == "far_of" and b["tr"] == "wssmux"          # the best rank is of the tunnel's own provider: the other one
    assert b["ports"] == "58075:8075,61433:8680" and b["extra"] == {"far_map": {"8075": 58075, "11433": 61433}}
    f = w.t("t1-fs")
    assert f["enabled"] is False and f["record"]["far_of"] == "t1" and f["ports"] == [58075, 61433]
    far.run()
    far.run()
    assert len(w.builds) == 1 and w.calls == []                                            # one far standby per tunnel, and nothing is carried anywhere while the tunnel is up
    assert any("Far standby of t1 is ready: t1-fs (wssmux) on xyz01" in e for e in w.events())
    j = far.state()
    assert j["on"] is True and j["tunnels"] == 1 and j["ready"] == 1 and j["in_use"] == 0 and j["after"] == 5 and j["hold_minutes"] == 10
    assert j["rows"][0] == {**j["rows"][0], "tunnel": "t1", "server": "abc01", "far": "t1-fs", "far_server": "xyz01", "far_kind": "wssmux", "far_state": "up", "in_use": False}
    assert standby._view("t1")["s"] is None                                                # it is not THE warm standby of the tunnel
    assert w.checked == []                                                                 # looked at once a minute, not at every turn


def test_nothing_is_built_in_a_storm_with_the_doctor_off_or_when_no_server_can_take_it(monkeypatch):
    w = World(monkeypatch)
    monkeypatch.setattr(autopilot, "quiet_now", lambda: True)
    far.run()
    assert w.builds == []
    monkeypatch.setattr(autopilot, "quiet_now", lambda: False)
    monkeypatch.setattr(actions, "doctor_mode", lambda: "off")
    far.run()
    assert w.builds == []
    monkeypatch.setattr(actions, "doctor_mode", lambda: "fix")
    w.rows = [{"id": w.ids["abc02"], "name": "abc02", "quality": 30, "resources": 90}, {"id": w.ids["xyz01"], "name": "xyz01", "quality": 90, "resources": 90, "twin": "t9"}]
    far.run()
    assert w.builds == [] and "no other Iran server can carry it now" in far.state()["rows"][0]["note"]
    w.rows = [{"id": w.ids["xyz01"], "name": "xyz01", "quality": 90, "resources": 90}]
    far.run()
    assert w.builds == []                                                                  # asked again later, not at every turn
    far._NOBUILD.clear()
    w.kind = ""
    far.run()
    assert w.builds == [] and "no type is left" in far.state()["rows"][0]["note"]
    far._NOBUILD.clear()
    w.kind = "wssmux"

    with session() as db:                                                                  # the server's own tunnel holds the shifted ports there: the next shift
        db.add(Tunnel(name="t7", enabled=False, type="backhaul", transport="tcpmux", iran_server_id=w.ids["xyz01"], foreign_server_id=w.ids["fo2"], state="up", forwarded_ports=[58075]))

    far.run()
    assert len(w.builds) == 1 and w.builds[0]["ports"] == "53075:8075,56433:8680"


def test_a_build_that_fails_waits_and_leaves_its_type_and_server_out(monkeypatch):
    w = World(monkeypatch)
    w.build_ok = False
    far.run()
    far.run()
    assert len(w.builds) == 1 and w.t("t1-fs") is None
    failed = st.get("farstandby")["failed"]["t1"]
    assert failed["n"] == 1 and "wssmux" in failed["kinds"] and str(w.ids["xyz01"]) in failed["servers"] and "no data passes" in failed["why"]
    assert any("could not be built on xyz01" in e for e in w.events())
    far._STATE["built_at"] = 0.0
    far.run()
    assert len(w.builds) == 1                                                              # the wait after a failed build
    st.put("farstandby", {"failed": {"t1": {**failed, "at": failed["at"] - 4000}}})
    w.build_ok, w.kind = True, "tcp"
    far.run()
    assert len(w.builds) == 2 and w.builds[1]["iran"] == w.ids["abc02"] and w.builds[1]["tr"] == "tcp"          # another server, another type
    far.run()
    assert "n" not in (st.get("farstandby")["failed"].get("t1") or {})


def test_a_cut_tunnel_hands_its_users_to_the_far_standby_and_gets_them_back_when_it_has_held(monkeypatch):
    w = World(monkeypatch)
    assert w.built() is not None
    now = int(time.time())
    w.set(state="down", state_since=now - 2)
    far.run()
    assert w.calls == []                                                                   # not down for twenty seconds yet
    w.set(state="down", state_since=now - 25)
    far.run()
    assert w.calls == [("203.0.113.5", "detour_on", {"MAP": "8075:203.0.113.9:58075,11433:203.0.113.9:61433"})]          # the rules go on the tunnel's OWN Iran server and lead to the other one
    assert w.checked == [w.t("t1-fs")["id"]]                                               # the far standby was looked at again first
    r = w.route()
    assert sorted(r["ports"]) == ["11433", "8075"] and r["ports"]["8075"] == {**r["ports"]["8075"], "host": "203.0.113.9", "port": 58075, "to_id": w.ids["xyz01"], "tunnel": "t1-fs", "far": True, "hold": 600}
    assert "t1" in tun.HANDED and st.get("farstandby")["use"]["t1"]["far"] == "t1-fs"
    assert len(w.told) == 1 and "Far standby: t1 (abc01 ⇄ fo1) is cut" in w.told[0] and "ports 8075, 11433" in w.told[0] and "t1-fs (wssmux) on xyz01" in w.told[0] and "10 minutes" in w.told[0]
    assert far.state()["in_use"] == 1 and far.state()["rows"][0]["in_use"] is True
    monkeypatch.setattr(doctor, "is_crowded", lambda load: "crowded")
    assert far.hosts_now() == {w.ids["xyz01"]}                                             # the server that carries the guests is not called crowded for a load that is not its own ...
    assert sorted(s["name"] for s in doctor.saturated_servers()) == ["abc01", "abc02"]
    far.run()
    detour.run()
    assert len(w.calls) == 1 and len(w.told) == 1                                          # it stands: nothing is put twice, nobody is told twice (the detour's own notice stays quiet for a far standby)

    w.set(state="up", state_since=int(time.time()) - 120)                                 # the tunnel is back for two minutes: the owner asked for a server that is STABLE
    w.age_route(on_since=70, at=200)
    detour.run()
    far.run()
    assert len(w.calls) == 1 and "t1" in tun.HANDED and far.state()["in_use"] == 1

    w.age_ports(1000)
    w.set(state="up", state_since=int(time.time()) - 601)                                 # ... ten minutes
    detour.run()
    assert w.calls[-1] == ("203.0.113.5", "detour_off", {"PORTS": "8075,11433", "PARK": "1"}) and w.route()["ports"] == {}
    assert len(w.told) == 1                                                                # the detour itself says nothing about a route of the far standbys
    far.run()
    assert len(w.told) == 2 and "Far standby: the users of t1 are on their own tunnel again" in w.told[1] and "t1-fs (xyz01)" in w.told[1]
    assert "t1" not in tun.HANDED and st.get("farstandby")["use"] == {} and far.state()["in_use"] == 0
    assert w.t("t1-fs") is not None and w.removed == []                                    # the far standby stays for the next cut
    assert far.hosts_now() == {w.ids["xyz01"]} and far.hosts_now(int(time.time()) + far.GUEST_GRACE + 5) == set()          # ... and for half an hour after they left


def test_no_takeover_when_the_far_standby_is_down_the_target_does_not_answer_or_the_server_is_off(monkeypatch):
    w = World(monkeypatch)
    w.built()
    now = int(time.time())
    w.set(state="down", state_since=now - 60)
    w.set("t1-fs", state="down", state_since=now - 30)
    far.run()
    assert w.calls == [] and "its far standby is down" in far._NOTE["t1"]
    w.set("t1-fs", state="up", state_since=now - 5)
    w.skip = ["203.0.113.9:58075", "203.0.113.9:61433"]
    far.run()
    assert len(w.calls) == 1 and w.route() == {} and "t1" not in tun.HANDED               # the other server does not answer on those ports from here: no rule into nothing
    assert any("could not be carried on to t1-fs on xyz01" in e for e in w.events()) and w.told == []
    far.run()
    assert len(w.calls) == 1                                                               # tried again in a minute, not at every turn
    w.skip = []
    far._RETRY.clear()

    with session() as db:
        db.get(Server, w.ids["abc01"]).online = False

    far.run()
    assert len(w.calls) == 1                                                               # a server that is off: the DNS failover's work

    with session() as db:
        db.get(Server, w.ids["abc01"]).online = True

    far.run()
    assert len(w.calls) == 2 and sorted(w.route()["ports"]) == ["11433", "8075"] and len(w.told) == 1


def test_the_far_standby_takes_the_users_although_the_standby_of_the_same_server_holds_them(monkeypatch):
    w = World(monkeypatch)
    w.built()
    now = int(time.time())
    assert far.ready("t1") is True and far.ready("nobody") is False                        # what the warm standby asks before it takes the users itself

    with session() as db:
        db.add(Tunnel(name="t1-sb", enabled=False, type="backhaul", transport="tcp", iran_server_id=w.ids["abc01"], foreign_server_id=w.ids["fo1"], state="up", state_since=now - 900,
                      forwarded_ports=[28075, 31433], record={"port_mapping": "28075:8075,31433:8680", "standby_of": "t1", "use": {"at": now - 20}}))

    w.set(state="down", state_since=now - 60)
    far.run()
    assert w.calls == [("203.0.113.5", "detour_on", {"MAP": "8075:203.0.113.9:58075,11433:203.0.113.9:61433"})]          # (1.69.395) the standby must be from another Iran server: the far one comes first
    assert len(w.told) == 1 and "is cut (down for" in w.told[0] and "t1" in tun.HANDED
    far._RETRY["t1"] = time.time() + 30
    assert far.ready("t1") is False                                                        # a takeover that failed a moment ago: the warm standby is what is left


def _warm(w, since, **use):
    """The warm standby of t1 on its own server, holding the users since `since`."""
    now = int(time.time())

    with session() as db:
        db.add(Tunnel(name="t1-sb", enabled=False, type="backhaul", transport="tcp", iran_server_id=w.ids["abc01"], foreign_server_id=w.ids["fo1"], state="up", state_since=now - 900,
                      forwarded_ports=[28075, 31433], record={"port_mapping": "28075:8075,31433:8680", "standby_of": "t1", "use": {"since": since, **use}}))


def _line(w, level, age=30, domestic=0.0):
    with session() as db:
        db.get(Server, w.ids["abc01"]).extra = {"net": {"at": int(time.time()) - age, "now": level, "level": "ok", "anchor": 45.0, "domestic": domestic, "foreign": 2.5}}


def test_a_tunnel_through_which_nothing_passes_hands_its_users_over_before_it_is_called_down(monkeypatch):
    """1.69.395 - "down" needs four failed data probes in a row (half a minute in the fast lane), and the users are cut from the first one."""
    w = World(monkeypatch)
    w.built()
    now = int(time.time())
    nothing = "port 8075 accepts connections but no data comes back through the tunnel"
    w.set(state="degraded", state_since=now - 30, last_error="35% loss on the GRE link")
    far.run()
    assert w.calls == []                                                                   # it loses packets but carries: the repair's business
    w.set(state="degraded", state_since=now - 2, last_error=nothing)
    far.run()
    assert w.calls == []                                                                   # for two seconds only
    w.set(state="degraded", state_since=now - 8, last_error=nothing)
    far.run()
    assert len(w.calls) == 1 and w.calls[0][1] == "detour_on" and len(w.told) == 1 and "is cut (nothing passes through it (port 8075 accepts connections" in w.told[0]
    far.run()
    assert len(w.calls) == 1 and len(w.told) == 1                                          # it stands


def test_the_users_do_not_stay_on_the_standby_of_the_same_server(monkeypatch):
    """1.69.395 - the tunnel loses packets, the warm standby of the same server took its users: they go on to the other Iran server (1.69.377 asked for a proof that the warm one is no cure first)."""
    w = World(monkeypatch)
    w.built()
    now = int(time.time())
    _warm(w, now - 40)
    _line(w, "bad")
    w.set(state="degraded", state_since=now - 60, last_error="35% loss on the GRE link")
    far.run()
    assert w.calls == [("203.0.113.5", "detour_on", {"MAP": "8075:203.0.113.9:58075,11433:203.0.113.9:61433"})]
    assert len(w.told) == 1 and "its users stand on the standby of the same Iran server - the own line of abc01 is disturbed (it loses 45 % toward the internet" in w.told[0] and "t1-fs (wssmux) on xyz01" in w.told[0]
    assert "t1" in tun.HANDED and st.get("farstandby")["use"]["t1"]["far"] == "t1-fs"


def test_a_handover_of_the_owner_or_of_a_swap_is_left_alone(monkeypatch):
    w = World(monkeypatch)
    w.built()
    now = int(time.time())
    _warm(w, now - 40, manual=True)
    _line(w, "bad")
    w.set(state="down", state_since=now - 60)
    far.run()
    assert w.calls == [] and "by hand or by a swap" in far._NOTE["t1"]

    with session() as db:
        row = db.query(Tunnel).filter_by(name="t1-sb").one()
        row.record = {**row.record, "use": {"since": now - 40, "by": "swap"}}

    far.run()
    assert w.calls == []


def test_the_far_standby_takes_over_while_the_cut_tunnel_is_built_again(monkeypatch):
    """1.69.377 / 1.69.395 - 2026-12-23: the repair removed the cut tunnel and built it again (three builds failed), its row said "starting", and the config was down on the warm standby for four minutes."""
    w = World(monkeypatch)
    w.built()
    now = int(time.time())
    _warm(w, now - 120)
    w.set(state="starting", state_since=now - 30)

    with session() as db:
        db.add(Config(name="C1", tunnel="t1", status="down", status_since=now - 130, checked_at=now - 10))          # tested on the warm standby: still down

    far.run()
    assert len(w.calls) == 1 and w.calls[0][1] == "detour_on" and len(w.told) == 1 and "its users stand on the standby of the same Iran server - C1 does not answer through it" in w.told[0]
    w.age_ports(1000)
    w.set(state="up", state_since=int(time.time()) - 601)                                 # the build came through and has held for ten minutes: the users go home
    w.age_route(on_since=700, at=700)
    detour.run()
    assert w.calls[-1] == ("203.0.113.5", "detour_off", {"PORTS": "8075,11433", "PARK": "1"})
    far.run()
    assert len(w.told) == 2 and "on their own tunnel again" in w.told[1] and "t1" in tun.HANDED          # the warm standby still says it holds them: its own job gives them back


def test_a_far_standby_follows_a_rename_and_goes_when_it_no_longer_fits(monkeypatch):
    w = World(monkeypatch)
    w.built()

    with session() as db:
        db.query(Tunnel).filter_by(name="t1").one().name = "t1x"

    standby.renamed("t1", "t1x")
    assert w.t("t1-fs")["record"]["far_of"] == "t1x"
    far.run()
    assert w.removed == [] and far.state()["rows"][0]["far"] == "t1-fs"
    w.set("t1x", iran_server_id=w.ids["xyz01"])                                            # the Doctor moved the tunnel onto the far standby's own server
    far.run()
    assert w.removed == ["t1-fs"]
    far._STATE["built_at"] = 0.0
    far.run()
    assert len(w.builds) == 2 and w.builds[1]["iran"] == w.ids["abc02"] and w.builds[1]["of"] == "t1x"
    assert orphans.drop_helpers_of("t1x") == [w.builds[1]["name"]]                        # removed with its tunnel


def test_a_far_standby_that_no_longer_fits_lets_its_users_go_the_careful_way_before_it_goes(monkeypatch):
    w = World(monkeypatch)
    w.built()
    w.set(state="down", state_since=int(time.time()) - 60)
    far.run()
    assert sorted(w.route()["ports"]) == ["11433", "8075"]
    w.set(foreign_server_id=w.ids["fo2"])                                                  # the server abroad was replaced: the far standby leads to the old one
    far.run()
    assert w.removed == [] and len(w.calls) == 1                                           # it still carries the users: kept for now
    u = st.get("farstandby")["use"]["t1"]
    st.put("farstandby", {"use": {"t1": {**u, "at": u["at"] - far.STALE_HOLD - 5}}})
    far.run()
    assert w.calls[-1] == ("203.0.113.5", "detour_off", {"PORTS": "8075,11433", "PARK": "1"}) and w.route()["ports"] == {} and w.removed == ["t1-fs"]
    assert st.get("farstandby")["use"] == {} and "t1" not in tun.HANDED and detour.far_all() == {}


def test_a_far_standby_that_stays_sick_is_built_again_as_another_type_and_one_without_a_tunnel_goes(monkeypatch):
    w = World(monkeypatch)
    w.built()
    now = int(time.time())
    w.set("t1-fs", state="down", state_since=now - 300)
    far.run()
    assert w.removed == []
    w.set("t1-fs", state="down", state_since=now - 1000)
    far.run()
    assert w.removed == ["t1-fs"] and "wssmux" in st.get("farstandby")["failed"]["t1"]["kinds"]
    w.kind = "tcp"
    far._STATE["built_at"] = 0.0
    far.run()
    assert len(w.builds) == 2 and w.builds[1]["tr"] == "tcp"
    far.run()

    with session() as db:                                                                  # the tunnel is gone: its far standby goes after the grace, not at once
        db.delete(db.query(Tunnel).filter_by(name="t1").one())

    far.run()
    assert w.removed == ["t1-fs"] and far.state()["loose"][0]["of"] == "t1"
    far._MISSING[w.builds[1]["name"]] = int(time.time()) - far.MISSING_GRACE - 5
    far.run()
    assert w.removed == ["t1-fs", w.builds[1]["name"]]


def test_the_switch_and_the_times(monkeypatch, client):
    w = World(monkeypatch)
    w.built()
    j = client.get("/api/farstandby").json()
    assert j["ok"] is True and j["on"] is True and j["ready"] == 1 and j["rows"][0]["far_server"] == "xyz01"
    j = client.put("/api/farstandby", json={"after": 30, "hold_minutes": 15}).json()
    assert j["after"] == 30 and j["hold_minutes"] == 15 and j["on"] is True
    assert client.put("/api/farstandby", json={"after": 2}).status_code == 400 and client.put("/api/farstandby", json={"hold_minutes": 500}).status_code == 400
    now = int(time.time())
    w.set(state="down", state_since=now - 25)
    far.run()
    assert w.calls == []                                                                   # thirty seconds now
    w.set(state="down", state_since=now - 35)
    far.run()
    assert len(w.calls) == 1 and w.route()["ports"]["8075"]["hold"] == 900
    assert client.put("/api/farstandby", json={"on": False}).json()["on"] is False
    far.run()
    assert w.removed == []                                                                 # switched off while it carries users: it stays until the tunnel is back
    w.age_ports(1000)
    w.set(state="up", state_since=int(time.time()) - 1000)
    w.age_route(on_since=70)
    detour.run()
    far.run()
    far.run()
    assert w.removed == ["t1-fs"] and len(w.builds) == 1                                   # ... then it goes, and nothing is built
    monkeypatch.setattr(get_settings(), "read_only", True)
    assert client.put("/api/farstandby", json={"on": True}).status_code == 403


# ------------------------------------------------------------------ 1.69.448: a far standby that carries nothing
def test_a_far_standby_that_carries_nothing_does_not_keep_the_users():
    """1.69.448 - 2027-01-01: a tunnel was cut, its users were put on a far standby through which no data had come back 24 seconds earlier, nobody looked at that far standby again, and the users stayed
    on it for twenty minutes - ten of them after their own tunnel was rebuilt and healthy, because a port goes back only after the hold."""
    now = 100_000
    up = {"state": "up", "state_since": now - 60, "created_at": now - 90_000, "iran_online": True}
    down = {**up, "state": "down", "state_since": now - 300}
    f = {"state": "up", "state_since": now - 5000, "stale": ""}
    gone = {**f, "state": "down", "state_since": now - 40}
    shaky = {**f, "doubt": True}

    def d(p, f, **kw):
        return far.decide(p, f, **{"now": now, "on": True, "auto": True, "routed": True, "routed_since": now - 600, **kw})

    assert far.far_dead(f) == "" and far.far_dead(gone) == "its far standby is down" and far.far_dead(shaky) == "no data came back through its far standby at the last look"
    dead = far.far_dead(gone)
    assert d(up, f) == ("hold", "its users are carried by its far standby") and d(down, f)[0] == "hold"          # it carries: the hold of ten minutes stays as it was
    assert d(up, gone, dead=dead) == ("home", "its far standby is down, and the tunnel itself carries again")
    assert d(up, shaky, dead=far.far_dead(shaky))[0] == "home"                               # home is proven, the far standby is not: home
    assert d({**up, "state_since": now - 5}, gone, dead=dead)[0] == "hold"                   # the tunnel is up for five seconds only
    assert d({**up, "state": "degraded"}, gone, dead=dead)[0] == "hold"                      # the tunnel does not carry clean either
    assert d(down, gone, dead=dead)[0] == "hold"                                             # the tunnel is cut and there is no other way: nothing is better than what stands
    assert d(down, gone, dead=dead, warm_up=True) == ("home", "its far standby is down, and the standby of the tunnel's own server is up")
    assert d(down, {**gone, "state_since": now - 10}, dead=dead, warm_up=True)[0] == "hold"  # it fell ten seconds ago
    assert d(down, gone, dead=dead, warm_up=True, routed_since=now - 10)[0] == "hold"        # the takeover is ten seconds old
    assert d(down, shaky, dead=far.far_dead(shaky), warm_up=True)[0] == "hold"               # one look without data while the tunnel is cut: not enough to leave it
    assert d(up, gone, dead=dead, auto=False)[0] == "hold" and d({**up, "iran_online": False}, gone, dead=dead)[0] == "hold"          # the Doctor is off / the server cannot be asked

    cut = {**up, "state": "down", "state_since": now - 25}
    assert far.decide(cut, f, now=now, on=True, auto=True)[0] == "takeover"
    assert far.decide(cut, shaky, now=now, on=True, auto=True) == ("wait", "no data came back through its far standby at the last look")          # nobody is sent into it

    cfg = [{"name": "B", "status": "down", "checked_at": now - 10}, {"name": "A", "status": "down", "checked_at": now - 5}, {"name": "C", "status": "up", "checked_at": now - 5}]
    assert far.users_cut(cfg[:2], now - 60) == "A, B do not answer through it" and far.users_cut(cfg[:1], now - 60) == "B does not answer through it"
    assert far.users_cut(cfg, now - 60) == ""                                                # one config answers through it: the way works, the others have a reason of their own
    assert far.users_cut(cfg[:2], now - 20) == "" and far.users_cut([], now - 60) == ""      # tested before the takeover (or in its first seconds) / nothing rides it
    assert far.users_cut([cfg[0], {"name": "D", "status": "up", "checked_at": now - 500}], now - 60) == "B does not answer through it"          # an old test says nothing about the far standby


def _taken(w):
    """t1 is cut and its users are on t1-fs; returns the id of t1-fs."""
    assert w.built() is not None
    w.set(state="down", state_since=int(time.time()) - 25)
    far.run()
    assert len(w.calls) == 1 and w.calls[0][1] == "detour_on" and "t1" in tun.HANDED and len(w.told) == 1
    return w.t("t1-fs")["id"]


def _age_use(seconds):
    u = dict(st.get("farstandby")["use"])
    u["t1"] = {**u["t1"], "at": int(u["t1"]["at"]) - seconds}
    st.put("farstandby", {"use": u})


def test_the_users_leave_a_far_standby_that_fell_as_soon_as_their_own_tunnel_carries(monkeypatch):
    w = World(monkeypatch)
    fid = _taken(w)
    now = int(time.time())
    w.set("t1-fs", state="down", state_since=now - 5)                                      # the far standby fell while it carried the users
    far.run()
    detour.run()
    assert len(w.calls) == 1 and far.state()["in_use"] == 1                                # the tunnel is still cut and no standby of its own server is there: nothing better
    w.set(state="up", state_since=now - 5)
    far.run()
    assert len(w.calls) == 1                                                               # the tunnel is up for five seconds only
    w.set(state="up", state_since=now - 30)
    far._CHECKED[fid] -= 20
    far.run()
    assert w.checked == [fid, fid]                                                         # a far standby that carries users is looked at too
    assert w.calls[-1] == ("203.0.113.5", "detour_off", {"PORTS": "8075,11433", "PARK": "1"}) and w.route()["ports"] == {}          # ... and the ports went home, ten minutes were not waited
    assert "t1" not in tun.HANDED and st.get("farstandby")["use"] == {} and far.state()["in_use"] == 0
    assert len(w.told) == 2 and "Far standby: t1-fs on xyz01 did not carry the users of t1 (abc01 ⇄ fo1) (its far standby is down, and the tunnel itself carries again)" in w.told[1]
    assert "ports 8075, 11433 left it after 1 minute, without waiting for the hold" in w.told[1] and far.hosts_now() == {w.ids["xyz01"]}
    far.run()
    detour.run()
    assert len(w.told) == 2 and len(w.calls) == 2                                          # said once, done once

    w.set("t1-fs", state="up", state_since=now)                                            # the tunnel falls again a minute later: no takeover onto the far standby that had carried nothing
    w.set(state="down", state_since=now - 25)
    assert far.ready("t1") is False                                                        # (the standby of its own server is what is left)
    far.run()
    assert len(w.calls) == 2 and "could not be put a moment ago" in far._NOTE["t1"]
    far._RETRY.clear()                                                                     # ... ten minutes later it may
    far.run()
    assert len(w.calls) == 3 and w.calls[-1][1] == "detour_on"


def test_the_users_leave_a_far_standby_through_which_no_config_answers(monkeypatch):
    """The far standby says it is fine, but nothing reaches the users through it (the real case: both configs of the tunnel were down for twenty minutes)."""
    w = World(monkeypatch)
    _taken(w)
    _age_use(120)
    now = int(time.time())

    with session() as db:
        db.add(Config(name="C1", tunnel="t1", status="down", status_since=now - 300, checked_at=now - 10))
        db.add(Config(name="C2", tunnel="t1", status="down", status_since=now - 300, checked_at=now - 400))          # not tested since the takeover

    far.run()
    assert len(w.calls) == 1                                                               # the tunnel is still cut: the far standby is all there is
    w.set(state="up", state_since=now - 30)

    with session() as db:
        c = db.query(Config).filter_by(name="C2").one()
        c.status, c.checked_at = "up", now - 10

    far.run()
    assert len(w.calls) == 1 and "t1" in tun.HANDED                                        # one config answers through it: it carries, the hold stays

    with session() as db:
        db.query(Config).filter_by(name="C2").one().status = "down"

    far.run()
    assert w.calls[-1] == ("203.0.113.5", "detour_off", {"PORTS": "8075,11433", "PARK": "1"}) and w.route()["ports"] == {} and "t1" not in tun.HANDED
    assert len(w.told) == 2 and "did not carry the users of t1 (abc01 ⇄ fo1) (C1, C2 do not answer through it, and the tunnel itself carries again)" in w.told[1]


def test_no_takeover_onto_a_far_standby_that_got_no_data_at_its_last_look(monkeypatch):
    w = World(monkeypatch)
    w.built()
    fid = w.t("t1-fs")["id"]
    now = int(time.time())
    w.set("t1-fs", detail={"data_fails": 1, "data_code": "000", "streak": {"state": "degraded", "n": 1}})          # still "up" in the books: one look is not enough to call it degraded
    assert far.ready("t1") is False                                                        # the standby of the tunnel's own server does not wait for it
    w.set(state="down", state_since=now - 25)
    far.run()
    assert w.calls == [] and "no data came back through its far standby" in far._NOTE["t1"] and w.checked == [fid]
    far.run()
    assert w.checked == [fid]
    far._CHECKED[fid] -= far.CHECK_DOUBT + 1                                               # looked at again after ten seconds, not thirty
    far.run()
    assert w.checked == [fid, fid] and w.calls == []
    w.set("t1-fs", detail={"data_fails": 0, "data_code": "404"})                           # data comes back through it again
    far.run()
    assert len(w.calls) == 1 and w.calls[0][1] == "detour_on" and far.ready("t1") is True


def test_a_far_standby_that_fell_under_a_cut_tunnel_leaves_the_users_to_the_standby_of_their_own_server(monkeypatch):
    w = World(monkeypatch)
    _taken(w)
    _age_use(60)
    now = int(time.time())
    w.set("t1-fs", state="down", state_since=now - 40)
    far.run()
    assert len(w.calls) == 1                                                               # no standby on the tunnel's own server: it stays

    with session() as db:
        db.add(Tunnel(name="t1-sb", enabled=False, type="backhaul", transport="tcp", iran_server_id=w.ids["abc01"], foreign_server_id=w.ids["fo1"], state="down", state_since=now - 900,
                      forwarded_ports=[28075, 31433], record={"port_mapping": "28075:8075,31433:8680", "standby_of": "t1"}))

    far.run()
    assert len(w.calls) == 1                                                               # ... or one that is not up
    w.set("t1-sb", state="up", state_since=now - 300)
    far.run()
    assert w.calls[-1] == ("203.0.113.5", "detour_off", {"PORTS": "8075,11433", "PARK": "1"}) and w.route()["ports"] == {} and st.get("farstandby")["use"] == {}
    assert len(w.told) == 2 and "(its far standby is down, and the standby of the tunnel's own server is up)" in w.told[1]
    assert far.ready("t1") is False                                                        # so the standby of the same server takes the users at its next turn
    far.run()
    assert len(w.calls) == 2 and len(w.told) == 2


# ------------------------------------------------------------------ 1.69.450: "up" is not enough for a spare
def test_a_far_standby_is_weak_only_by_the_average_of_many_looks():
    now = 10_000.0
    looks = [(now - 60 * i, 20.0) for i in range(12)]
    assert far.weak(looks, now) == 20.0
    assert far.weak(looks[:5], now) is None                                                # (too few looks)
    assert far.weak([(now - 60 * i, 30.0 if i == 0 else 0.0) for i in range(12)], now) is None          # (one bad look)
    assert far.weak([(at - far.WEAK_SPAN, x) for at, x in looks], now) is None             # (old looks say nothing about now)


def test_a_weak_far_standby_stays_while_no_better_server_is_known_or_the_tunnel_is_cut(monkeypatch):
    w = World(monkeypatch)
    monkeypatch.setattr(far, "_LOSS", {})
    monkeypatch.setattr(far, "_WEAK_ASKED", {})
    f = w.built()
    assert f["iran"] == w.ids["xyz01"]

    def lossy():
        far._LOSS[w.t("t1-fs")["id"]] = [(time.time() - 60 * i, 20.0) for i in range(12)]

    lossy()
    far.run()
    assert w.removed == []                                                                 # (no other server is known to be clean: a weak spare is better than none)
    w.rows = [{**r, "loss_pct": 0.0} for r in w.rows]
    far.run()
    assert w.removed == []                                                                 # (it asked a moment ago)
    far._WEAK_ASKED.clear()
    w.set("t1", state="down")
    far.run()
    assert w.removed == []                                                                 # (never while the tunnel is cut: it is the users' way now)


def test_a_weak_far_standby_is_built_again_where_the_line_is_clean(monkeypatch):
    w = World(monkeypatch)
    monkeypatch.setattr(far, "_LOSS", {})
    monkeypatch.setattr(far, "_WEAK_ASKED", {})
    w.built()
    w.rows = [{**r, "loss_pct": 0.0} for r in w.rows]
    far._LOSS[w.t("t1-fs")["id"]] = [(time.time() - 60 * i, 20.0) for i in range(12)]
    far.run()
    assert w.removed == ["t1-fs"] and str(w.ids["xyz01"]) in st.get("farstandby")["failed"]["t1"]["servers"]
    far._STATE["built_at"] = 0.0
    far.run()
    assert w.builds[-1]["iran"] == w.ids["abc02"]
