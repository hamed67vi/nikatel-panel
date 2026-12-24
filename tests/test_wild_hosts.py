"""1.69.403 (the owner, 2026-12-24: "make the domains so that every update of the subscription brings a random subdomain - and the old domains must go on working").
A host `*.name` + the record `*.name CNAME name`: the customers get random names, the probe, the records and the moves go on with `name`."""
import base64
import json

import test_move_host_links as mh
from test_follow_and_dns import _fake_probe

from nikatel.db import session
from nikatel.models import Config, Subscription
from nikatel.services import cfgmap, configs, failover

_world = mh._world          # (the same DNS world as the move tests)


def _link(host, port=11421, name="Turkey-1"):
    return f"vless://uid-1@{host}:{port}?security=tls&sni=api.tls.example.test&type=tcp#{name}"


def test_a_link_gets_another_address_and_keeps_everything_else():
    assert configs.with_host(_link("ab12.tr.example.test"), "tr.example.test") == _link("tr.example.test")
    assert configs.with_host("trojan://pw@x.example.test:443#n", "y.example.test") == "trojan://pw@y.example.test:443#n"
    vm = "vmess://" + base64.b64encode(json.dumps({"add": "q1.v.example.test", "port": "443", "id": "u", "ps": "V"}).encode()).decode()
    assert configs.meta_from_uri(configs.with_host(vm, "v.example.test"))["address"] == "v.example.test" and configs.link_name(configs.with_host(vm, "v.example.test")) == "V"
    assert configs.with_host("ss://not-a-link", "y.example.test") == "ss://not-a-link"


def test_the_random_label_of_a_wildcard_host_is_not_a_change():
    wild = {"*.tr.example.test", "*.d-de.example.test"}
    nodes = [{"name": "Turkey-1", "uri": _link("k3j9.tr.example.test")}, {"name": "Germany", "uri": _link("zz81.d-de.example.test", 8681, "Germany")}, {"name": "Other", "uri": _link("new.other.example.test", 1, "Other")}]
    got = configs.settle_links(nodes, {"Turkey-1": "tr.example.test", "Germany": "aa11.d-de.example.test", "Other": "other.example.test"}, wild)
    assert [configs.meta_from_uri(n["uri"])["address"] for n in got] == ["tr.example.test", "aa11.d-de.example.test", "new.other.example.test"]      # (no host says `*.other...`: that one really changed)
    assert got[0]["uri"] == _link("tr.example.test") and got[2] is nodes[2]


def test_a_real_change_of_the_address_is_still_a_change():
    wild = {"*.tr.example.test"}
    moved = configs.settle_links([{"name": "Turkey-1", "uri": _link("k3j9.tr.example.test")}], {"Turkey-1": "de.example.test"}, wild)
    assert configs.meta_from_uri(moved[0]["uri"])["address"] == "k3j9.tr.example.test"          # watched on another name: the new link is taken
    plain = configs.settle_links([{"name": "Turkey-1", "uri": _link("tr2.example.test")}], {"Turkey-1": "tr.example.test"}, wild)
    assert configs.meta_from_uri(plain[0]["uri"])["address"] == "tr2.example.test"


def test_when_the_hosts_cannot_be_read_only_one_label_in_front_of_the_watched_name_is_held():
    got = configs.settle_links([{"name": "A", "uri": _link("k3j9.tr.example.test")}, {"name": "B", "uri": _link("x.other.example.test")}], {"A": "tr.example.test", "B": "tr.example.test"}, None)
    assert [configs.meta_from_uri(n["uri"])["address"] for n in got] == ["tr.example.test", "x.other.example.test"]


def test_only_wildcards_of_one_label_count_and_a_silent_panel_gives_none(monkeypatch):
    monkeypatch.setattr(failover, "_host_ports", lambda: ({"*.tr.example.test": {11421}, "plain.example.test": {1}, "*.a.*.example.test": {2}}, ""))
    assert configs._wild_hosts() == {"*.tr.example.test"}
    monkeypatch.setattr(failover, "_host_ports", lambda: ({}, "the hosts of the PasarGuard panel pg could not be read (timed out)"))
    assert configs._wild_hosts() is None


def test_the_group_follows_a_subscription_with_random_labels_without_rewriting_anything(client, monkeypatch):
    calls = _fake_probe(monkeypatch)
    calls["links"] = [{"name": "Turkey-1", "uri": _link("tr.example.test")}]
    labels = iter(f"r{i:04d}" for i in range(100))
    asked = []
    monkeypatch.setattr(configs, "fetch_subscription", lambda url: [{"name": "Turkey-1", "uri": _link(next(labels) + ".tr.example.test"), "proto": "vless"}])
    monkeypatch.setattr(configs, "_wild_hosts", lambda: asked.append(1) or {"*.tr.example.test"})

    with session() as db:
        db.add(Subscription(name="grp", url="https://sub.example.net/x", nodes=["Turkey-1"], excluded=[]))
        db.add(Config(name="Turkey-1", group="grp", status="up", status_since=1, meta=configs.meta_from_uri(_link("tr.example.test"))))

    first = configs.sync_subscription("grp")
    assert first["updated"] == [] and first["added"] == [] and first["removed"] == 0 and calls["updated"] == [] and asked
    assert configs.sync_subscription("grp").get("same") is True          # every download had another label: the look still sees the same

    with session() as db:
        assert db.query(Config).one().meta["address"] == "tr.example.test"


def test_a_group_without_wildcard_hosts_never_asks_the_panels(client, monkeypatch):
    calls = _fake_probe(monkeypatch)
    calls["links"] = [{"name": "Turkey-1", "uri": _link("tr.example.test")}]
    monkeypatch.setattr(configs, "fetch_subscription", lambda url: [{"name": "Turkey-1", "uri": _link("tr.example.test"), "proto": "vless"}])
    monkeypatch.setattr(configs, "_wild_hosts", lambda: (_ for _ in ()).throw(AssertionError("asked")))

    with session() as db:
        db.add(Subscription(name="grp", url="https://sub.example.net/x", nodes=["Turkey-1"], excluded=[]))
        db.add(Config(name="Turkey-1", group="grp", status="up", status_since=1, meta=configs.meta_from_uri(_link("tr.example.test"))))

    assert configs.sync_subscription("grp")["updated"] == []


def test_the_plain_record_follows_the_tunnel_whose_port_a_wildcard_host_dials(monkeypatch):
    ids = mh._servers()
    monkeypatch.setattr(failover, "_fetch_records", lambda ip: ([mh._rec("cf1", "tls-us"), mh._rec("cf1", "other")], ""))
    monkeypatch.setattr(failover, "_host_ports", lambda: ({"*.tls-us.example.test": {11429}}, ""))
    recs, err = failover._records("203.0.113.5", failover._tunnels_of(ids["ir1"]))
    assert err == "" and {r["name"]: r["tunnels"] for r in recs} == {"tls-us": [ids["us"]], "other": []}


def test_the_usage_map_puts_a_wildcard_twin_on_the_server_of_its_name():
    servers = [{"id": 7, "name": "ir1", "host": "203.0.113.5", "role": "iran", "enabled": True}]
    idx = cfgmap._Index(servers, {})
    rows = [{"type": "A", "fqdn": "tr.example.test", "ips": ["203.0.113.5"], "cloud": False}, {"type": "CNAME", "fqdn": "*.tr.example.test", "ips": [], "value": "tr.example.test", "cloud": False},
            {"type": "A", "fqdn": "*.d-de.example.test", "ips": ["203.0.113.5"], "cloud": False}]
    exact, wild = cfgmap._dns_index(rows)
    twin = cfgmap.classify("*.tr.example.test", idx, exact, wild)
    assert twin["kind"] == "direct" and twin["server"]["id"] == 7 and twin == cfgmap.classify("tr.example.test", idx, exact, wild)
    assert cfgmap.classify("*.d-de.example.test", idx, exact, wild)["server"]["id"] == 7          # a wildcard with its own address is read as before
