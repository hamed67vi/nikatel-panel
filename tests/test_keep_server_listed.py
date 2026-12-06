"""A node that leaves the PasarGuard panel must not take its server off the Servers page (the owner, 2026-12-06: "PTR02 is not shown in the panel - fix it so it shows, I will delete it").

The Servers page lists profiles, and a node's server is listed through the node's profile. When the node was deleted in PasarGuard the panel took the node's profile off the page (`drop_gone_nodes`) - and the server
it ran on, which the panel still watched and still held in its inventory, was left with no profile at all: it vanished from the page, and the owner could not delete it. Now the server of that node (the one with the
node's name) gets its own profile when it has none. What the page does NOT do stays as it was (1.49.1): nothing else puts a server on the page by itself."""
from sqlalchemy import select

from nikatel.db import session
from nikatel.models import Event, Panel, Profile, Server
from nikatel.services import profiles as svc

NODES = [{"id": 1, "name": "PTR02", "address": "198.51.100.34", "status": "connected"}, {"id": 2, "name": "other", "address": "198.51.100.35", "status": "connected"}]


def _world(server_name="PTR02", role="foreign", with_server_profile=False):
    with session() as db:
        s = Server(name=server_name, host="198.51.100.34", role=role)
        p = Panel(name="pg1", type="pasarguard", url="https://panel.example:8000", nodes=[dict(n) for n in NODES])
        db.add_all([s, p])
        db.flush()
        db.add(Profile(kind="node", panel_id=p.id, node_id=1, tag="PasarGuard"))

        if with_server_profile:
            db.add(Profile(kind=role, server_id=s.id, tag=""))

        return p.id, s.id


def _node_leaves(pid, names):
    with session() as db:
        panel = db.get(Panel, pid)
        panel.nodes = [n for n in NODES if n["id"] != 1]
        return svc.drop_gone_nodes(db, panel, names)


def _server_profiles(sid):
    with session() as db:
        return [(p.kind, p.tag) for p in db.scalars(select(Profile).where(Profile.server_id == sid))]


def _count():
    with session() as db:
        return len(list(db.scalars(select(Profile))))


def _events():
    with session() as db:
        return [e.text for e in db.scalars(select(Event))]


def test_the_server_of_a_node_that_leaves_the_panel_stays_on_the_page():
    pid, sid = _world()
    assert _server_profiles(sid) == []
    assert _node_leaves(pid, {"1": "PTR02"}) == 1
    assert _server_profiles(sid) == [("foreign", "")]                                         # (listed under Any: the owner can open its menu and delete it)

    with session() as db:
        assert db.scalar(select(Profile).where(Profile.kind == "node")) is None              # (the node's own profile is gone, as before)

    ev = _events()
    assert any("Node PTR02 is not in the panel pg1 any more" in t for t in ev) and any("Server PTR02 stays on the Lab page" in t for t in ev)


def test_the_name_is_compared_without_regard_to_case_and_the_profile_has_the_kind_of_the_server():
    pid, sid = _world(server_name="ptr02", role="iran")
    _node_leaves(pid, {"1": "PTR02"})
    assert _server_profiles(sid) == [("iran", "")]


def test_a_server_that_is_listed_already_gets_no_second_profile():
    pid, sid = _world(with_server_profile=True)
    _node_leaves(pid, {"1": "PTR02"})
    assert _server_profiles(sid) == [("foreign", "")]
    assert not any("stays on the Lab page" in t for t in _events())


def test_a_node_with_no_server_of_its_name_makes_nothing_and_an_unknown_name_is_not_guessed():
    pid, sid = _world(server_name="something-else")
    n = _count()
    _node_leaves(pid, {"1": "PTR02"})
    assert _count() == n - 1 and _server_profiles(sid) == []                                  # (only the node profile went)


def test_when_the_name_of_the_node_was_not_known_nothing_is_guessed():
    pid, sid = _world(server_name="node 1")
    _node_leaves(pid, None)
    assert _server_profiles(sid) == []
