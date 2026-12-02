"""Batch 1 of the restart audit (the next version; the owner, 2026-12-02: «if the server reboots, no work must stay half-done»).

  A. A repair that removes a tunnel writes down how to build it before EVERY build of its story and for any pair (a move to another Iran server, the second attempt of a cut tunnel, the 'put the old type back'
     build); a build that a restart resumed and that fails too puts the row back as DOWN. Before: the note was for the same pair only and every build dropped it - a restart in the middle left no tunnel.
  B. The end of a move is written down BEFORE the first DNS record changes (with the records still to follow); a kill in the middle of the records is finished by the job.
  C. The record of unfinished moves is not written by `_save`: a stale copy of the failover document cannot erase it.
  D. The cache of the engine cores is written atomically."""
import time

import pytest
from sqlalchemy import select
from test_failover import FakeProv, _dns_world, _servers_and_tunnels
from test_move_leftovers import entry, job_world, move_t2, move_world, names
from test_move_leftovers import events as event_rows

from nikatel.db import session
from nikatel.models import Tunnel
from nikatel.services import autopilot, builder, engines, failover
from nikatel.services import settings as st


def notes():
    return {i["name"]: i for i in st.get("pending_builds").get("items", [])}


# ------------------------------------------------------------------ A. the rebuild note
def test_the_note_is_written_for_the_pair_that_is_being_built_whatever_the_pair_is():
    ids = _servers_and_tunnels()
    snap = autopilot._snapshot(ids["t2"])
    autopilot._remember_rebuild(snap, ids["ir2"], ids["fi1"])                                        # (a move to ANOTHER Iran server: no note before)
    n = notes()["t2"]
    assert n["args"]["iran_id"] == ids["ir2"] and n["args"]["foreign_id"] == ids["fi1"] and n["row"]["name"] == "t2" and "secrets" not in n["row"]
    autopilot._remember_rebuild(snap, ids["ir1"], ids["fi1"])                                        # (the same pair, as before)
    assert notes()["t2"]["args"]["iran_id"] == ids["ir1"]


def test_a_later_build_of_the_story_writes_the_note_again_only_while_the_tunnel_is_gone(monkeypatch):
    ids = _servers_and_tunnels()
    snap = autopilot._snapshot(ids["t2"])
    seen = []
    monkeypatch.setattr(autopilot, "_build_kind", lambda s, i, f, k, o=None: seen.append(dict(notes())) or 1)
    monkeypatch.setattr(autopilot, "_wait", lambda aid, limit=900: (False, ["boom"]))
    assert autopilot._try_build(snap, ids["ir1"], ids["fi1"], "backhaul") == (False, ["boom"])
    assert seen == [{}]                                                                               # (the tunnel is in the list: nothing is written)

    with session() as db:
        db.delete(db.get(Tunnel, ids["t2"]))

    assert autopilot._try_build(snap, ids["ir2"], ids["fi1"], "backhaul") == (False, ["boom"])
    assert list(seen[1]) == ["t2"] and seen[1]["t2"]["args"]["iran_id"] == ids["ir2"]                 # (it is gone: the note is there when the build starts)


def test_every_build_of_a_replace_is_covered_the_first_the_second_and_the_one_that_puts_the_old_type_back(monkeypatch):
    ids = _servers_and_tunnels()
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: None)
    monkeypatch.setattr(autopilot, "servers_off_of", lambda *a: [])
    at_build = []

    def build(snap, iran_id, foreign_id, kind, opts=None):
        at_build.append((kind, iran_id, sorted(notes())))
        return len(at_build)

    def delete(tid, keep_record=False, trash=False, skip_offline=False):
        with session() as db:
            db.delete(db.get(Tunnel, tid))

        return ["Iran: removed"]

    monkeypatch.setattr(autopilot, "_build_kind", build)
    monkeypatch.setattr(builder, "delete_tunnel", delete)
    results = iter([(False, ["first failed"]), (False, ["old type failed"])])
    monkeypatch.setattr(autopilot, "_wait", lambda aid, limit=900: (builder.pending_drop("t2"), next(results))[1])          # (a build drops the note when it ends, as the worker does)
    assert autopilot._replace(1, ids["t2"], ids["ir2"], ids["fi1"], "backhaul", "Moving.") is False
    assert [(b[1], b[2]) for b in at_build] == [(ids["ir2"], ["t2"]), (ids["ir1"], ["t2"])]          # (the note was there for both builds, on the pair of each)
    assert "t2" in names() and notes() == {}                                                          # (nothing could be built: the row is back as down, the note is gone)


def test_a_resumed_build_that_fails_too_puts_the_row_back_as_down(monkeypatch):
    ids = _servers_and_tunnels()
    snap = autopilot._snapshot(ids["t2"])
    autopilot._remember_rebuild(snap, ids["ir1"], ids["fi1"])

    with session() as db:
        db.delete(db.get(Tunnel, ids["t2"]))

    watched = []
    monkeypatch.setattr(builder, "start_build", lambda *a, **k: 77)
    monkeypatch.setattr(builder, "_spawn", lambda fn, *a: fn(*a))
    monkeypatch.setattr(autopilot, "_wait", lambda aid, limit=900: watched.append(aid) or (False, ["the route is cut"]))
    assert builder.resume_pending() == 1 and watched == [77]

    with session() as db:
        t = db.scalar(select(Tunnel).where(Tunnel.name == "t2"))
        assert t is not None and t.state == "down" and "the route is cut" in t.last_error and t.forwarded_ports == [8075]

    assert notes() == {} and any("could not be built again" in e[2] for e in event_rows())


def test_a_resumed_build_that_works_is_left_alone_and_one_without_a_row_is_told(monkeypatch):
    ids = _servers_and_tunnels()
    snap = autopilot._snapshot(ids["t2"])
    autopilot._remember_rebuild(snap, ids["ir1"], ids["fi1"])

    with session() as db:
        db.delete(db.get(Tunnel, ids["t2"]))

    monkeypatch.setattr(builder, "start_build", lambda *a, **k: 5)
    monkeypatch.setattr(builder, "_spawn", lambda fn, *a: fn(*a))
    monkeypatch.setattr(autopilot, "_wait", lambda aid, limit=900: (True, ["built"]))
    assert builder.resume_pending() == 1 and "t2" not in names()                                      # (the real build makes the row: nothing is put back)
    builder._watch_resumed(5, "x", None)                                                              # (an old note without a row: nothing to put back)
    monkeypatch.setattr(autopilot, "_wait", lambda aid, limit=900: (False, ["boom"]))
    builder._watch_resumed(5, "x", None)
    assert any("Restore it from Recently removed" in e[2] and "boom" in e[2] for e in event_rows())


# ------------------------------------------------------------------ B. the end of a move before the first record
def test_the_end_of_a_move_is_written_down_before_the_first_dns_record_changes(client, monkeypatch):
    ids, _, _ = move_world(monkeypatch, [True])
    seen = []
    real = failover._apply_dns
    monkeypatch.setattr(failover, "_apply_dns", lambda aid, p: seen.append([dict(x) for x in st.get("failover")["finish"]]) or real(aid, p))
    monkeypatch.setattr(failover, "_sleep", lambda secs: None)
    assert move_t2(client, ids).status_code == 202
    assert len(seen) == 1 and len(seen[0]) == 1
    rec = seen[0][0]
    assert rec["ip"] == "203.0.113.5" and rec["target_ip"] == "203.0.113.9" and [d["fqdn"] for d in rec["dns"]] == ["b.example.test"] and rec["items"][0]["name"] == "t2"
    assert st.get("failover")["finish"] == []


class Killed(Exception):
    pass


def test_a_kill_in_the_middle_of_the_records_is_finished_dns_and_all(client, monkeypatch):
    ids, ev, _ = move_world(monkeypatch, [True])
    real = failover._apply_dns

    def die(aid, p):
        raise Killed("the panel was restarted")

    monkeypatch.setattr(failover, "_apply_dns", die)
    monkeypatch.setattr(failover, "_sleep", lambda secs: None)
    assert move_t2(client, ids).status_code == 500
    assert len(st.get("failover")["finish"]) == 1 and FakeProv.calls == [] and names() == ["t1", "t2", "t2-mv", "t3"]          # (no record changed, both tunnels stand)
    assert failover._FINISHING == set()                                                               # (the move ended with an exception: nobody runs its record any more)
    monkeypatch.setattr(failover, "_apply_dns", real)
    failover.resume_finish()
    assert [c[:2] for c in FakeProv.calls] == [("update", "arvan")] and FakeProv.calls[0][3] == "r-b" and FakeProv.calls[0][4] == ["203.0.113.9"]          # (the record followed)
    assert [e for e in ev if e[0] == "delete"] == [("delete", "t2", True)] and names() == ["t1", "t2", "t3"] and st.get("failover")["finish"] == []
    assert [e["fqdn"] for e in st.get("failover")["dns_log"]] == ["b.example.test"]                  # (and it can be undone)


def test_a_record_that_points_elsewhere_by_then_is_left_alone_by_the_resume(monkeypatch):
    job_world(monkeypatch)
    _dns_world(monkeypatch)
    monkeypatch.setattr(FakeProv, "records", lambda self, domain: [{"id": "r-b", "ips": ["198.51.100.99"]}], raising=False)          # (the provider says where the record points now)
    ids = _servers_and_tunnels()
    rec = {"id": "r-b", "domain": "example.test", "fqdn": "b.example.test", "account": "arvan", "ttl": 120, "configs": [], "tunnels": [ids["t2"]]}
    st.put("failover", {"finish": [{**entry(old=ids["t2"]), "dns": [rec], "ip": "203.0.113.5", "target_ip": "203.0.113.9"}]})
    said = []
    monkeypatch.setattr(autopilot, "_say", lambda aid, line, done=None, ok=None: said.append(line))
    monkeypatch.setattr(autopilot, "_wait_quiet", lambda aid, tid, limit=1800, **k: True)
    monkeypatch.setattr(builder, "delete_tunnel", lambda tid, keep_record=False, trash=False, skip_offline=False: ["Iran: removed"])
    failover.resume_finish()
    assert FakeProv.calls == [] and any("left alone" in s for s in said)                               # (the record points at 198.51.100.99 now, not at the old server: another story moved it, it is not touched)


# ------------------------------------------------------------------ C. the record is not written by _save
def test_a_stale_copy_of_the_failover_document_cannot_erase_the_record_of_unfinished_moves():
    st.put("failover", {"finish": [entry("a")]})
    stale = failover._state()                                                                         # (restore / follow_ip_change read the document, make network calls ...)
    failover._put_finish([entry("a"), entry("b")])                                                    # (... meanwhile a move writes its record)
    stale["history"].append({"id": "h"})
    failover._save(stale)                                                                             # (... and save the old document whole)
    doc = st.get("failover")
    assert [x["id"] for x in doc["finish"]] == ["a", "b"] and doc["history"][-1]["id"] == "h"


def test_a_record_that_cannot_be_written_does_not_stop_the_move(monkeypatch):
    p = {"id": "x", "server": "ir1", "ip": "203.0.113.5", "target": {"name": "ir2", "ip": "203.0.113.9"}}
    monkeypatch.setattr(failover, "_put_finish", lambda items: (_ for _ in ()).throw(RuntimeError("the database is locked")))
    failover._FINISHING.clear()
    failover._keep_tail(p, [(1, "t2-mv", {"name": "t2", "record": {}})], time.time(), [{"fqdn": "a", "tunnels": {1, 2}}])          # (does not raise; a set in a record is written as a list)
    assert failover._FINISHING == {"x"}
    assert failover._jsonable({"s": {3, 1, 2}, "o": object().__class__}) ["s"] == [1, 2, 3]


# ------------------------------------------------------------------ D. the engine cache
def test_a_core_binary_is_written_whole_or_not_at_all(tmp_path, monkeypatch):
    f = tmp_path / "xray"
    f.write_bytes(b"old" * 400_000)
    engines._atomic_write(f, b"new" * 400_000)
    assert f.read_bytes() == b"new" * 400_000 and not list(tmp_path.glob("*.part"))
    monkeypatch.setattr(engines.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("the disk went away")))

    with pytest.raises(OSError):
        engines._atomic_write(f, b"newer" * 400_000)

    assert f.read_bytes() == b"new" * 400_000                                                         # (the cached core is the old one, whole)


def test_the_engine_cache_never_writes_a_binary_in_place():
    import inspect

    assert "write_bytes(" not in inspect.getsource(engines)
