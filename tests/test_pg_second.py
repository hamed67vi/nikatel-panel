"""(1.69.452) The nightly PasarGuard update and the nodes it must leave alone: one without Xray, and a second node on one server."""
from nikatel.services import panels, pg_nodes, pg_safe, pg_update


def raw(i, name, addr, port, core="26.12.22", node="0.6.0"):
    return {"id": i, "name": name, "address": addr, "port": port, "status": "connected", "xray_version": core, "node_version": node, "keep_alive": 0}


def wire(monkeypatch, nodes):
    servers = {"192.0.2.1": 1, "192.0.2.2": 2}
    monkeypatch.setattr(pg_update, "latest_tags", lambda force=False: {"panel": {"version": "v6.0.0"}, "node": {"version": "v0.6.1"}, "xray": {"version": "v27.1.5"}})
    monkeypatch.setattr(pg_update, "_panels", lambda: [{"id": 1, "name": "P", "url": "https://panel.example.com", "version": "6.0.0", "status": "up", "enabled": True, "host_id": 0}])
    monkeypatch.setattr(pg_update, "host_server", lambda *a, **k: None)
    monkeypatch.setattr(panels, "cred_for", lambda i: {"id": i})
    monkeypatch.setattr(pg_nodes, "_nodes_raw", lambda c: nodes)
    monkeypatch.setattr(pg_nodes, "keep_cache", lambda c, r: None)
    monkeypatch.setattr(pg_nodes, "_join", lambda rows, resolver=None: ([{**n, "server": {"id": servers[n["address"]], "name": f"S{servers[n['address']]}"}} for n in rows], []))
    monkeypatch.setattr(pg_safe, "sample_usage", lambda c: {})


def test_is_xray():
    assert all(pg_update.is_xray(v) for v in ("26.12.31", "v24.9.7", "1.8.24", "", None, "unknown"))
    assert not any(pg_update.is_xray(v) for v in ("3.5.14", "v3.6.0"))


def test_second_nodes_only_where_a_server_has_two():
    n = lambda i, port, sid: {"id": i, "port": port, "server": {"id": sid} if sid else None}
    assert pg_update.second_nodes([n(1, 62050, 1), n(2, 62060, 1), n(3, 7000, 2), n(4, 62070, None)]) == {2}
    assert pg_update.second_nodes([n(1, 62070, 1), n(2, 62080, 1)]) == {1, 2}


def test_overview_mtproxy_is_not_an_old_xray(monkeypatch):
    wire(monkeypatch, [raw(1, "A", "192.0.2.1", 62050), raw(2, "MTP", "192.0.2.2", 62050, core="3.5.14")])
    got = {n["name"]: n for n in pg_update.overview(resolver=lambda h: [])["nodes"]}
    assert got["A"]["xray_behind"] is True and got["MTP"]["xray_behind"] is None
    assert got["MTP"]["behind"] is True and not got["MTP"]["second"]


def test_plan_leaves_the_second_node(monkeypatch):
    wire(monkeypatch, [raw(1, "A", "192.0.2.1", 62050), raw(2, "B", "192.0.2.1", 62060), raw(3, "C", "192.0.2.2", 62050)])
    p = pg_safe.plan(resolver=lambda h: [], scope="nodes")
    assert sorted(n["name"] for n in p["nodes"]) == ["A", "C"]
    assert [x["name"] for x in p["skipped"]] == ["B"] and "second node" in p["skipped"][0]["why"]


def test_a_user_by_name_has_its_own_route_in_pasarguard():
    assert panels._upath({"type": "pasarguard"}, "nora") == "/api/user/by-username/nora"
    assert panels._upath({"type": "marzban"}, "nora") == "/api/user/nora"
