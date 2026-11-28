"""The IP protocol probe (1.69.312): does a pair carry IP protocol 51 (AH) and 89 (OSPF) right now - a raw socket on both servers, ten different packets each way, nothing left behind, and never a protocol that a live
tunnel of the panel runs on (GRE 47, IPIP 4, ESP 50)."""
import pytest

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Server
from nikatel.services import protoprobe
from nikatel.ssh import Node, SSHError

IRAN, FOREIGN = "203.0.113.1", "198.51.100.2"
OK_10 = "PROTO_PROBE 51 sent=30 failed=0 got=10\n"


# ------------------------------------------------------------------ pure
def test_the_answer_of_the_script_is_read_and_the_reasons_it_could_not_run_are_said():
    assert protoprobe.parse(OK_10) == ({"sent": 30, "failed": 0, "got": 10}, "")
    assert protoprobe.parse("noise\nPROTO_PROBE 89 sent=30 failed=2 got=0\n")[0] == {"sent": 30, "failed": 2, "got": 0}
    assert protoprobe.parse("PROTO_PROBE NOPYTHON") == (None, "python3 is missing on a server")
    got, why = protoprobe.parse("PROTO_PROBE NOSOCKET [Errno 1] Operation not permitted")
    assert got is None and "refused the raw socket" in why and "Operation not permitted" in why
    got, why = protoprobe.parse("")
    assert got is None and "no answer" in why


def test_a_protocol_passes_when_both_ends_heard_enough_of_the_ten():
    assert protoprobe.verdict(10, 10) and protoprobe.verdict(6, 7)
    assert not protoprobe.verdict(5, 10) and not protoprobe.verdict(10, 0) and not protoprobe.verdict(0, 0)


def test_a_summary_for_a_story():
    s = protoprobe.summary({51: {"ok": True}, 89: {"ok": False}})
    assert s == "passes: AH (IP protocol 51); does not pass: OSPF (IP protocol 89)"
    assert "not known: OSPF (IP protocol 89)" in protoprobe.summary({51: {"ok": True}, 89: {"ok": None}})


# ------------------------------------------------------------------ the two scripts on the servers
def test_the_script_asks_only_ah_and_ospf_and_takes_its_firewall_rule_away_again():
    r = ssh.render_action("proto_probe", {"PEER": "192.0.2.7", "PROTO": "51", "TAG": "abcd1234"})
    assert "SOCK_RAW" in r and "nikatel-proto-$tag" in r and "tag='abcd1234'" in r and "trap cleanup EXIT" in r and "peer='192.0.2.7'" in r and "-s \"$peer\" -p \"$proto\"" in r
    assert "PROTO_PROBE %d sent=%d failed=%d got=%d" in r

    for bad in ({"PROTO": "47"}, {"PROTO": "4"}, {"PROTO": "50"}, {"PROTO": "6"}, {"PROTO": "17"}, {"PROTO": "1"}, {"PROTO": "511"}, {"PROTO": "51;id"}, {"PEER": "host.example"}, {"PEER": "192.0.2.7; id"}, {"TAG": "x"}, {"TAG": "ABCD1234"}, {"TAG": "ab-cd-12"}):
        params = {"PEER": "192.0.2.7", "PROTO": "89", "TAG": "abcd1234"} | bad

        with pytest.raises(ValueError):
            ssh.render_action("proto_probe", params)

    c = ssh.render_action("proto_probe_clean", {"TAG": "abcd1234"})
    assert "nikatel-proto-$tag" in c and "tag='abcd1234'" in c and "sed 's/^-A/-D/'" in c and "PROTO_PROBE_CLEAN" in c and "rm -" not in c

    with pytest.raises(ValueError):
        ssh.render_action("proto_probe_clean", {"TAG": "lp-fou"})                                # (a rule of anything else is never touched)

    with pytest.raises(ValueError):
        ssh.render_action("proto_probe_clean", {"TAG": "abc;id"})


# ------------------------------------------------------------------ a probe with two fake servers
class World:
    def __init__(self, monkeypatch, iran=OK_10, foreign=OK_10, fail_host=None):
        self.calls = []
        self.iran, self.foreign, self.fail_host = iran, foreign, fail_host
        monkeypatch.setattr(protoprobe, "run_action", self.action)

    def action(self, node, name, params=None, timeout=60):
        self.calls.append((node.host, name, dict(params or {})))

        if name == "proto_probe_clean":
            return "PROTO_PROBE_CLEAN\n"

        if node.host == self.fail_host:
            raise SSHError("the server does not answer")

        return self.iran if node.host == IRAN else self.foreign


def run_one(proto=51):
    return protoprobe._probe_one(proto, "abcd1234", (Node(IRAN, "root", 22), Node(FOREIGN, "root", 22)), (IRAN, FOREIGN))


def test_a_protocol_that_both_ends_hear_passes_and_each_server_is_told_the_other_one_and_cleaned(monkeypatch):
    w = World(monkeypatch)
    r = run_one(51)
    assert r["ok"] is True and r["iran_got"] == 10 and r["foreign_got"] == 10 and r["error"] == ""
    assert [c[1] for c in w.calls if c[0] == IRAN] == ["proto_probe", "proto_probe_clean"] and [c[1] for c in w.calls if c[0] == FOREIGN] == ["proto_probe", "proto_probe_clean"]
    assert next(c[2] for c in w.calls if c[0] == IRAN and c[1] == "proto_probe") == {"PEER": FOREIGN, "PROTO": "51", "TAG": "abcd1234"}               # (the Iran server sends to the foreign one)
    assert next(c[2] for c in w.calls if c[0] == FOREIGN and c[1] == "proto_probe") == {"PEER": IRAN, "PROTO": "51", "TAG": "abcd1234"}


def test_a_protocol_that_one_end_does_not_hear_does_not_pass_and_the_answer_says_which_end(monkeypatch):
    World(monkeypatch, iran="PROTO_PROBE 89 sent=30 failed=0 got=0\n", foreign=OK_10)
    r = run_one(89)
    assert r["ok"] is False and r["iran_got"] == 0 and r["foreign_got"] == 10 and "0 reached the Iran end and 10 the foreign end" in r["error"] and "drops this protocol" in r["error"]


def test_a_server_that_cannot_run_the_script_leaves_the_answer_unknown_not_failed_and_is_still_cleaned(monkeypatch):
    w = World(monkeypatch, iran="PROTO_PROBE NOPYTHON\n")
    r = run_one(89)
    assert r["ok"] is None and "python3" in r["error"] and [c[1] for c in w.calls].count("proto_probe_clean") == 2

    w = World(monkeypatch, foreign="PROTO_PROBE 89 sent=30 failed=30 got=0\n")
    r = run_one(89)
    assert r["ok"] is None and "could not send" in r["error"]

    w = World(monkeypatch, fail_host=FOREIGN)
    r = run_one(51)
    assert r["ok"] is None and "does not answer" in r["error"] and [c[1] for c in w.calls].count("proto_probe_clean") == 2          # (a server that fails is cleaned too, and so is the other one)


def test_a_clean_up_that_fails_does_not_hide_the_answer(monkeypatch):
    w = World(monkeypatch)
    real = w.action

    def flaky(node, name, params=None, timeout=60):
        if name == "proto_probe_clean" and node.host == FOREIGN:
            raise SSHError("gone")

        return real(node, name, params, timeout)

    monkeypatch.setattr(protoprobe, "run_action", flaky)
    assert run_one(51)["ok"] is True


# ------------------------------------------------------------------ the whole probe, the memory and the API
def two_servers(monkeypatch):
    monkeypatch.setattr(get_settings(), "read_only", False)

    with session() as db:
        i = Server(name="ir-pr", host=IRAN, role="iran", online=True)
        f = Server(name="fr-pr", host=FOREIGN, role="foreign", online=True)
        db.add_all([i, f])
        db.flush()
        return i.id, f.id


def test_the_probe_asks_both_protocols_by_default_keeps_the_real_answers_and_refuses_the_rest(monkeypatch):
    ir, fr = two_servers(monkeypatch)
    World(monkeypatch, iran=OK_10, foreign=OK_10)
    res = protoprobe.probe(ir, fr)
    assert set(res) == {51, 89} and all(r["ok"] for r in res.values())
    s = protoprobe.state()["ir-pr -> fr-pr"]
    assert set(s) == {"51", "89"} and s["51"]["ok"] is True and s["51"]["iran_got"] == 10 and s["51"]["foreign_got"] == 10 and s["51"]["error"] == "" and s["51"]["at"] > 0

    World(monkeypatch, iran="PROTO_PROBE 89 sent=30 failed=0 got=1\n", foreign=OK_10)
    assert protoprobe.probe(ir, fr, [89])[89]["ok"] is False
    s = protoprobe.state()["ir-pr -> fr-pr"]
    assert s["89"]["ok"] is False and s["89"]["iran_got"] == 1 and "drops this protocol" in s["89"]["error"] and s["51"]["ok"] is True                    # (the other answer stays)

    World(monkeypatch, iran="PROTO_PROBE NOPYTHON\n", foreign=OK_10)
    assert protoprobe.probe(ir, fr, [89])[89]["ok"] is None and protoprobe.state()["ir-pr -> fr-pr"]["89"]["ok"] is False                                 # (unknown does not wipe the last real answer)

    for bad in ([47], [4], [50], [51, 47], [255]):
        with pytest.raises(ValueError, match="not asked here"):
            protoprobe.probe(ir, fr, bad)

    with pytest.raises(ValueError, match="Iran server and a foreign"):
        protoprobe.probe(ir, ir)

    monkeypatch.setattr(get_settings(), "read_only", True)

    with pytest.raises(ValueError, match="read-only"):
        protoprobe.probe(ir, fr)


def test_the_two_protocols_run_at_the_same_time_with_their_own_tags_and_an_answer_for_a_deleted_server_is_not_shown(monkeypatch):
    ir, fr = two_servers(monkeypatch)
    w = World(monkeypatch)
    protoprobe.probe(ir, fr)
    tags = {c[2]["PROTO"]: c[2]["TAG"] for c in w.calls if c[1] == "proto_probe"}
    assert set(tags) == {"51", "89"} and tags["51"] != tags["89"] and all(len(t) == 8 for t in tags.values())
    assert protoprobe.state()

    with session() as db:
        db.delete(db.get(Server, fr))

    assert protoprobe.state() == {}


def test_the_api_asks_the_probe_and_the_page_carries_the_answers(client, monkeypatch):
    ir, fr = two_servers(monkeypatch)
    World(monkeypatch, iran=OK_10, foreign="PROTO_PROBE 51 sent=30 failed=0 got=3\n")
    r = client.post("/api/doctor/knowledge/protos", json={"iran_id": ir, "foreign_id": fr})
    assert r.status_code == 200 and set(r.json()["protos"]) == {"51", "89"} and r.json()["protos"]["51"]["ok"] is False and r.json()["protos"]["51"]["foreign_got"] == 3
    g = client.get("/api/doctor/knowledge/protos").json()
    assert g["ok"] is True and g["pairs"]["ir-pr -> fr-pr"]["89"]["ok"] is False
    assert client.post("/api/doctor/knowledge/protos", json={"iran_id": ir, "foreign_id": ir}).status_code == 400
    monkeypatch.setattr(get_settings(), "read_only", True)
    assert client.post("/api/doctor/knowledge/protos", json={"iran_id": ir, "foreign_id": fr}).status_code == 403
