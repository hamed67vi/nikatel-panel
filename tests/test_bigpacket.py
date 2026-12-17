"""Large packets from abroad (1.69.360): the panel, which stands abroad, asks every Iran server whether a full-size packet arrives, and tells the owner when it does not."""
import socket
import sys
import threading

import pytest

from nikatel.db import session
from nikatel.models import Config, Event, Server, Tunnel
from nikatel.services import bigpacket, failover
from nikatel.services import settings as st

NOW = 1_800_000_000


def test_what_some_writes_say():
    j = bigpacket.judge
    assert j([True, True, True]) == "ok" and j([True, False, True]) == "ok"          # (a single lost packet is not a lost size)
    assert j([False, False, False]) == "lost"
    assert j([True, False, False]) == "?" and j([None, False, False]) == "?" and j([None, None, None]) == "?" and j([]) == "?"


def test_it_is_believed_after_the_second_look_and_told_once():
    d = bigpacket.decide
    first = d({}, "lost", NOW)
    assert first == {"says": "lost", "bad": 1, "told": 0, "next": NOW + bigpacket.CONFIRM_AFTER, "event": ""}
    second = d(first, "lost", NOW + 600)
    assert second["event"] == "lost" and second["told"] == NOW + 600 and second["next"] == NOW + 600 + bigpacket.EVERY
    third = d(second, "lost", NOW + 9000)
    assert third["event"] == "" and third["told"] == NOW + 600          # (not told again while it goes on)
    unsure = d(third, "?", NOW + 10000)
    assert unsure["says"] == "lost" and unsure["told"] == NOW + 600 and unsure["event"] == "" and unsure["next"] == NOW + 10000 + bigpacket.UNSURE_AFTER
    back = d(unsure, "ok", NOW + 20000)
    assert back == {"says": "ok", "bad": 0, "told": 0, "next": NOW + 20000 + bigpacket.EVERY, "event": "back"}
    assert d(first, "ok", NOW)["event"] == ""          # (never told: nothing to take back)


def test_the_words_name_the_configs_and_what_passes():
    text = bigpacket.words("iran-a", 1500, 1476, ["One", "Two"])
    assert "iran-a" in text and "1500 bytes" in text and "1476 bytes still arrive" in text and "One, Two" in text and "Nothing was changed" in text
    assert "No config rides it now" in bigpacket.words("iran-a", 1500, 0, []) and "still arrive" not in bigpacket.words("iran-a", 1500, 0, [])


def test_one_look_asks_small_then_big_then_what_passes(monkeypatch):
    asked = []

    def push(host, port, small=False, packet=0):
        asked.append((small, packet))
        return (True, 1500) if small or packet and packet <= 1476 else (False, 1500)

    monkeypatch.setattr(bigpacket, "push", push)
    assert bigpacket.look_at("192.0.2.5", 22) == {"says": "lost", "size": 1500, "passes": 1476}
    assert asked[0] == (True, 0) and asked[1:4] == [(False, 0)] * 3 and [p for _, p in asked[4:]] == [1492] * 3 + [1476] * 3
    monkeypatch.setattr(bigpacket, "push", lambda *a, **k: (None, 0))
    assert bigpacket.look_at("192.0.2.5", 22) == {"says": "?", "size": 0, "passes": 0}          # (no connection: nothing is said about packets)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="TCP_INFO is Linux")
def test_the_real_wire_on_this_host():
    """A listener that takes what it gets: every byte is seen to be acknowledged; a closed port is no connection."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    held = []

    def serve():
        for _ in range(2):
            c, _a = srv.accept()
            held.append(c)

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    port = srv.getsockname()[1]

    try:
        ok, size = bigpacket.push("127.0.0.1", port, small=True)
        assert ok is True and size > 1000
        assert bigpacket.push("127.0.0.1", port, packet=1476)[0] is True
    finally:
        t.join(5)

        for c in held:
            c.close()

        srv.close()

    assert bigpacket.push("127.0.0.1", port) == (None, 0)


class World:
    """Two Iran servers; a config rides a tunnel of the first. `lost`: the hosts that lose large packets."""

    def __init__(self, monkeypatch):
        self.lost, self.said, self.looked = set(), [], []

        with session() as db:
            a, b, f = (Server(name="iran-a", host="192.0.2.11", role="iran", online=True, enabled=True), Server(name="iran-b", host="192.0.2.12", role="iran", online=True, enabled=True),
                       Server(name="far-a", host="203.0.113.7", role="foreign", online=True, enabled=True))
            db.add_all([a, b, f])
            db.flush()
            db.add(Tunnel(name="far-a-iran-a", iran_server_id=a.id, foreign_server_id=f.id, type="backhaul", engine="backhaul",transport="tcpmux", forwarded_ports=[11001], enabled=True, state="up"))
            db.add(Config(name="One", enabled=True, port=11007, meta={"address": "192.0.2.11", "port": 11001}))
            self.a, self.b, self.far = a.id, b.id, f.id

        monkeypatch.setattr(bigpacket, "look_at", self.look_at)
        monkeypatch.setattr(failover, "_notice", self.said.append)
        monkeypatch.setattr(bigpacket.jobs, "stopping", lambda: False)
        monkeypatch.setattr(bigpacket.get_settings(), "read_only", False)

    def look_at(self, host, port):
        self.looked.append((host, port))
        return {"says": "lost", "size": 1500, "passes": 1476} if host in self.lost else {"says": "ok", "size": 1500, "passes": 0}

    def tag(self, sid):
        with session() as db:
            return (db.get(Server, sid).extra or {}).get("health")


def test_the_job_tells_tags_and_takes_back(client, monkeypatch):
    w = World(monkeypatch)
    w.lost = {"192.0.2.11"}
    bigpacket.run(NOW)
    assert sorted(w.looked) == [("192.0.2.11", 22), ("192.0.2.12", 22)] and w.said == [] and w.tag(w.a) is None          # (one look is not believed)
    bigpacket.run(NOW + 60)
    assert len(w.looked) == 2          # (nothing is due yet)
    bigpacket.run(NOW + bigpacket.CONFIRM_AFTER)
    assert w.looked[2:] == [("192.0.2.11", 22)]          # (only the one that lost something is asked again so soon)
    assert len(w.said) == 1 and "iran-a" in w.said[0] and "One" in w.said[0] and "1476" in w.said[0]
    assert w.tag(w.a)["code"] == "bigpacket" and w.tag(w.a)["short"] == "large packets lost" and w.tag(w.b) is None
    rows = {r["name"]: r for r in bigpacket.state()["servers"]}
    assert rows["iran-a"]["confirmed"] and rows["iran-a"]["says"] == "lost" and rows["iran-a"]["configs"] == ["One"] and rows["iran-b"]["says"] == "ok"

    with session() as db:
        assert [e.level for e in db.query(Event).filter(Event.ref == "iran-a")] == ["warn"]

    w.lost = set()
    bigpacket.run(NOW + bigpacket.CONFIRM_AFTER + bigpacket.EVERY)
    assert len(w.said) == 2 and "arrive again" in w.said[1] and w.tag(w.a) is None


def test_one_message_for_all_and_another_tag_stays(client, monkeypatch):
    w = World(monkeypatch)
    w.lost = {"192.0.2.11", "192.0.2.12"}

    with session() as db:
        db.get(Server, w.b).extra = {"health": {"code": "node", "short": "node problem", "text": "x"}}

    bigpacket.run(NOW)
    bigpacket.run(NOW + bigpacket.CONFIRM_AFTER)
    assert len(w.said) == 1 and "iran-a" in w.said[0] and "iran-b" in w.said[0]
    assert w.tag(w.b)["code"] == "node"


def test_a_server_that_is_switched_off_is_forgotten(client, monkeypatch):
    w = World(monkeypatch)
    bigpacket.run(NOW)

    with session() as db:
        db.get(Server, w.b).enabled = False

    bigpacket.run(NOW + bigpacket.EVERY)
    assert list(st.get("bigpacket")["servers"]) == [str(w.a)]


def test_the_api_and_the_switch(client, monkeypatch):
    w = World(monkeypatch)
    j = client.get("/api/big-packets").json()
    assert j["on"] is True and [r["name"] for r in j["servers"]] == ["iran-a", "iran-b"] and j["servers"][0]["says"] == ""
    j = client.post("/api/big-packets/look", json={"server_id": w.a}).json()
    assert j["servers"][0]["says"] == "ok" and w.looked == [("192.0.2.11", 22)]
    assert client.post("/api/big-packets/look", json={"server_id": w.far}).status_code == 400          # (a foreign server is not looked at)
    assert client.put("/api/big-packets", json={"on": False}).json()["on"] is False
    bigpacket.run(NOW * 2)
    assert w.looked == [("192.0.2.11", 22)]
    monkeypatch.setattr(bigpacket.get_settings(), "read_only", True)
    assert client.put("/api/big-packets", json={"on": True}).status_code == 403 and client.post("/api/big-packets/look", json={"server_id": w.a}).status_code == 403
