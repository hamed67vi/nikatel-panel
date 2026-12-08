"""The quiet servers are used too: among Iran servers with a good line and room to spare, the one that carries fewer tunnels comes first (the owner, 2026-12-08)."""
from sqlalchemy import select

from nikatel.db import session
from nikatel.models import Server, Tunnel
from nikatel.services import detect, failover


def row(name, resources, carried, quality=100, **kw):
    return {"id": name, "name": name, "score": 80, "quality": quality, "resources": resources, "carried": carried, "tunnels": carried, "unused": max(0, round(100 - carried * 12.5)), **kw}


def order(*rows):
    return [r["name"] for r in sorted(rows, key=detect.rank_key)]


def test_an_empty_server_with_room_comes_before_a_busier_one_with_a_few_points_more():
    assert order(row("busy", 96, 3), row("empty", 88, 0), row("one", 92, 1)) == ["empty", "one", "busy"]
    assert order(row("busy", 100, 2), row("empty", 70, 0)) == ["empty", "busy"]          # room is room: from ROOMY on the resources do not decide


def test_a_tight_server_stays_behind_one_with_room():
    assert order(row("tight", 45, 0), row("roomy", 90, 4)) == ["roomy", "tight"]
    assert order(row("tighter", 35, 0), row("tight", 55, 3)) == ["tight", "tighter"]


def test_the_line_and_the_safety_rules_still_come_first():
    assert order(row("poor-line", 95, 0, quality=60), row("good-line", 80, 3)) == ["good-line", "poor-line"]
    assert order(row("gre", 95, 0, gre_bad=True), row("fine", 80, 3)) == ["fine", "gre"]
    assert order(row("twin", 95, 0, twin="x"), row("apart", 80, 3)) == ["apart", "twin"]


def test_tunnels_on_their_way_count_as_carried():
    rows = [row("a", 90, 0), row("b", 90, 1)]
    after = failover.with_reserved(rows, {"a": 2})
    assert [r["name"] for r in after] == ["b", "a"] and next(r for r in after if r["name"] == "a")["carried"] == 2


def test_auto_iran_counts_the_carrying_tunnels_and_not_the_standbys(client, monkeypatch):
    client.post("/api/servers", json={"name": "ir-busy", "host": "192.0.2.1", "role": "iran"})
    client.post("/api/servers", json={"name": "ir-quiet", "host": "192.0.2.2", "role": "iran"})
    client.post("/api/servers", json={"name": "far-a", "host": "198.51.100.1", "role": "foreign"})
    client.post("/api/servers", json={"name": "far-b", "host": "198.51.100.2", "role": "foreign"})

    with session() as db:
        ids = {}

        for s in db.scalars(select(Server)):
            ids[s.name] = s.id
            s.online = True
            s.facts = {"cpu": 2, "ram": 10 if s.name == "ir-busy" else 25, "load1": 0.2, "cores": 4}

        for n, enabled in (("one", True), ("two", True)):
            db.add(Tunnel(name=n, type="backhaul", transport="tcpmux", iran_server_id=ids["ir-busy"], foreign_server_id=ids["far-b"], port=9900 if n == "one" else 9901, forwarded_ports=[], enabled=enabled, state="up"))

        db.add(Tunnel(name="spare", type="backhaul", transport="tcpmux", iran_server_id=ids["ir-quiet"], foreign_server_id=ids["far-b"], port=9902, forwarded_ports=[], enabled=False, state="up"))

    monkeypatch.setattr(detect, "run_script", lambda node, name, params=None, timeout=30: "4 packets transmitted, 4 received, 0% packet loss\nrtt min/avg/max/mdev = 40/41/42/1 ms")
    ranked = detect.auto_iran(ids["far-a"], "8443")
    assert [r["name"] for r in ranked] == ["ir-quiet", "ir-busy"]
    assert [r["carried"] for r in ranked] == [0, 2] and ranked[0]["tunnels"] == 1
