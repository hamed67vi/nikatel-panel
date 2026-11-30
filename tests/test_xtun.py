"""Xray xhttps (1.69.316): a tunnel type whose Iran server dials the foreign one with VLESS + xhttp inside TLS (self-signed certificate, pinned). The two configs, the unit, the kind in the tests / the monitor / the Doctor's
tables, the reviewed scripts and their refused parameters, a build with fake servers, the change of ports and its restore, the API."""
import base64
import json

import pytest
from sqlalchemy import select

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Server, Tunnel
from nikatel.services import autopilot as ap
from nikatel.services import build_other as bo
from nikatel.services import builder, engines, knowledge, orphans, overhead, tunnels
from nikatel.services import tunnel_test as tt
from nikatel.services.builder import parse_ports

PIN = "ab" * 32
UID = "11111111-2222-3333-4444-555555555555"


def configs(ports="443=2096", test_port=39700):
    iran, foreign = bo.xtun_texts("198.51.100.7", 9400, UID, "abc123", PIN, parse_ports(ports), test_port, "nk-x")
    return json.loads(iran), json.loads(foreign)


# ------------------------------------------------------------------ the two configs and the unit
def test_the_iran_config_dials_the_foreign_server_with_xhttp_in_tls_and_pins_its_certificate():
    iran, _ = configs("443=2096, 8443")
    rows = {i["port"]: i for i in iran["inbounds"]}
    assert set(rows) == {443, 8443, 39700} and all(i["protocol"] == "dokodemo-door" for i in iran["inbounds"])
    assert rows[443]["listen"] == "0.0.0.0" and rows[443]["settings"] == {"address": "127.0.0.1", "port": 2096, "network": "tcp"}                    # the port the users dial, the port it is delivered to
    assert rows[8443]["settings"]["port"] == 8443 and rows[39700]["listen"] == "127.0.0.1" and rows[39700]["settings"]["port"] == 39700               # (the same port when no target is named; the test door only on the loopback)
    out = iran["outbounds"][0]
    assert out["protocol"] == "vless" and out["settings"]["vnext"] == [{"address": "198.51.100.7", "port": 9400, "users": [{"id": UID, "encryption": "none"}]}]
    ss = out["streamSettings"]
    assert ss["network"] == "xhttp" and ss["security"] == "tls" and ss["xhttpSettings"] == {"path": "/abc123", "mode": "auto"}
    assert ss["tlsSettings"]["pinnedPeerCertSha256"] == PIN and ss["tlsSettings"]["serverName"] == "www.example.com" and ss["tlsSettings"]["alpn"] == ["h2", "http/1.1"]
    assert iran["policy"]["levels"]["0"]["connIdle"] == 3600                                                                                        # (an idle connection of a user is not closed after Xray's 300 s)


def test_the_foreign_config_has_one_user_its_own_certificate_and_reaches_only_its_own_loopback():
    _, foreign = configs()
    inb = foreign["inbounds"][0]
    assert inb["port"] == 9400 and inb["listen"] == "0.0.0.0" and inb["protocol"] == "vless" and inb["settings"] == {"clients": [{"id": UID}], "decryption": "none"}
    assert inb["streamSettings"]["network"] == "xhttp" and inb["streamSettings"]["xhttpSettings"] == {"path": "/abc123", "mode": "auto"}
    assert inb["streamSettings"]["tlsSettings"]["certificates"] == [{"certificateFile": "/etc/nikatel-xtun/nk-x.crt", "keyFile": "/etc/nikatel-xtun/nk-x.key"}]
    out = foreign["outbounds"][0]
    assert out["protocol"] == "freedom" and out["settings"]["finalRules"] == [{"action": "allow", "network": "tcp", "ip": ["127.0.0.1/32"]}, {"action": "block"}]     # the loopback, and nothing else: no public address, no other private one
    both = bo.xtun_texts("h", 1, UID, "/p", PIN, parse_ports("1"), 2, "n")
    assert both[0].count("\"/p\"") == 1 and both[1].count("\"/p\"") == 1 and "//p" not in both[0] + both[1]                                      # (a path with a slash is not given a second one)


def test_the_units_of_the_two_sides_run_their_own_config():
    i, f = bo.xtun_unit("nk-x", "iran"), bo.xtun_unit("nk-x", "foreign")
    assert "ExecStart=/usr/local/bin/nikatel-xray run -c /etc/nikatel-xtun/nk-x.iran.json" in i and "(iran)" in i
    assert "ExecStart=/usr/local/bin/nikatel-xray run -c /etc/nikatel-xtun/nk-x.kharej.json" in f and "(foreign)" in f
    assert "Restart=always" in f and "LimitNOFILE=1048576" in f and "WantedBy=multi-user.target" in f


# ------------------------------------------------------------------ the kind in the tables of the tests, the monitor and the Doctor
def test_the_kind_is_known_to_the_pair_test_the_monitor_the_cost_model_and_stands_last_in_the_doctors_order():
    assert "xr:xhttps" in tt.KIND_KEYS and "xr:xhttps" not in tt.GRID_ONLY and "xr:xhttps" not in knowledge.READY                                      # (not in the first tier of the night survey)
    assert "xr:xhttps" in knowledge.PRIOR and "xr:xhttps" in knowledge.FORWARD_KINDS and knowledge.CUT_FORWARD[-2:] == ["xr:xhttps", "bpd:xdi"]          # the Doctor knows it: the Iran server dials; after the faster forward kinds, before the xDi carrier
    assert knowledge.PRIOR.index("xr:xhttps") > knowledge.PRIOR.index("bp:xdi") and knowledge.PRIOR.index("xr:xhttps") < knowledge.PRIOR.index("ipip:tcpmux") and knowledge.dial_side("xr:xhttps") == "iran"
    assert "xr:xhttps" in knowledge.MORE                                                                                                              # (the second tier of the night survey)
    assert tt.kind_parts("xr:xhttps") == ("xray", "xhttps") and ap.kind_of("xtun", "xhttps", {}) == "xr:xhttps"
    assert overhead.MODEL["xr:xhttps"] > 1.0 and "xr:xhttps" in tunnels.TCP_FORWARD
    assert tunnels.tcp_target("xr:xhttps", 9400, "203.0.113.7", "198.51.100.7") == ("iran", "198.51.100.7", 9400)                                    # (the Iran server dials: its handshakes are the tcp ping)
    assert bo.KIND_TITLE["xray"] == "Xray" and bo._engine("xray") == "xtun" and "xray" in bo.KINDS and bo.XRAY_TRANSPORTS == ("xhttps",)
    e = engines.ENGINES["xtun"]
    assert e["bin"] == "/usr/local/bin/nikatel-xray" and e["units"] == "xtun-*.service" and e["repo"] == engines.ENGINES["xray"]["repo"] and e["bin"] != engines.ENGINES["xray"]["bin"]
    t = Tunnel(name="nk-x", type="xtun", transport="xhttps", engine="xtun", port=9400, forwarded_ports=[443], iran_server_id=1, foreign_server_id=2, record={}, secrets={})
    p = tunnels._plan_for(t)
    assert p.iran_units == ["xtun-nk-x.service"] and p.foreign_units == ["xtun-nk-x-kharej.service"] and p.ports == [443]
    assert orphans._ENGINE.match("xtun-nk-x-kharej.service").groups() == ("xtun", "nk-x", "-kharej") and orphans._ENGINE.match("xtun-nk-x.service").group(2) == "nk-x"
    assert builder.pending_item("nk-x", 1, 2, "xtun", "xhttps", {"kind": "xray"}, "443")["kind"] == "other"                                         # (a repair that rebuilds it builds an Xray tunnel again)


# ------------------------------------------------------------------ the reviewed scripts
def test_the_scripts_make_the_certificate_change_the_ports_restore_them_and_remove_everything():
    prep = ssh.render_action("xtun_prepare", {"NAME": "nk-x"})
    assert "/etc/nikatel-xtun" in prep and "/usr/local/bin/nikatel-xray tls hash --cert" in prep and "-subj /CN=nikatel" in prep and "PIN=" in prep
    rm = ssh.render_action("other_remove", {"NAME": "nk-x", "KIND": "xtun", "PORT": "9400", "PROTO": "tcp"})
    assert "xtun-$n-kharej.service" in rm and "/etc/nikatel-xtun/$n.iran.json" in rm and "/etc/nikatel-xtun/$n.crt" in rm and "/etc/nikatel-xtun/$n.key" in rm

    sp = ssh.render_action("set_ports_xtun", {"NAME": "nk-x", "B64": "e30="})
    assert "bak-ports" in sp and "xtun-nk-x.service" in sp and "base64 -d" in sp and "EDITED" in sp
    assert "RESTORED" in ssh.render_action("xtun_restore", {"NAME": "nk-x"})

    for action, bad in (("xtun_prepare", {"NAME": "NK X"}), ("xtun_prepare", {"NAME": "nk-x;id"}), ("set_ports_xtun", {"NAME": "nk-x", "B64": "e30=;id"}), ("set_ports_xtun", {"NAME": "nk-x", "B64": ""}),
                        ("set_ports_xtun", {"NAME": "../x", "B64": "e30="}), ("xtun_restore", {"NAME": "nk x"})):
        with pytest.raises(ValueError):
            ssh.render_action(action, bad)

    with pytest.raises(ValueError):
        ssh.render_action("other_remove", {"NAME": "nk-x", "KIND": "xray", "PORT": "9400", "PROTO": "tcp"})                                        # (the engine name, not the kind name)

    sweep = ssh.render_action("purge_test_leftovers", {"TESTPORT": "9999"})
    assert "'xtun-test-*'" in sweep and "/etc/nikatel-xtun/test-*" in sweep                                                                          # (a cut-short pair test of this kind is swept like the others)
    assert "ENGINE xtun" in ssh.SCRIPTS["engine_versions"][0] and engines.parse_versions("ENGINE xtun Xray 26.11.9 (Xray, Penetrates Everything.)\nENGINE chisel NONE\n") == {"xtun": "v26.11.9", "chisel": "none"}


# ------------------------------------------------------------------ a build with fake servers
def _fake_build(monkeypatch, answer=f"PIN={PIN}\n", taken_foreign=(), sni=""):
    """An Xray build with every remote call recorded: (calls, the row, the story)."""
    with session() as db:
        ir, fr = Server(name="ir1", host="203.0.113.7", role="iran"), Server(name="fr1", host="198.51.100.7", role="foreign")
        db.add_all([ir, fr])
        db.flush()
        db.expunge(ir)
        db.expunge(fr)

    calls, story = [], []
    facts = {"units": [], "tcp": set(), "udp": set(), "ufw": True, "root": True, "python": True, "arch": "x86_64", "ips": []}
    monkeypatch.setattr(bo, "_node", lambda s: s.host)
    monkeypatch.setattr(bo, "_preflight", lambda b, i, f: (dict(facts), {**facts, "tcp": set(taken_foreign)}))
    monkeypatch.setattr(bo.engines, "ensure_on_node", lambda n, e: calls.append(("core", n, e)) or False)
    monkeypatch.setattr(bo, "_install_sink", lambda b, f, k, bind="": b.created.append(f) or calls.append(("sink", f)))
    monkeypatch.setattr(bo, "run_action", lambda n, a, p=None, timeout=0: calls.append((a, n, dict(p or {}))) or (answer if a == "xtun_prepare" else ""))
    monkeypatch.setattr(bo, "_put", lambda n, path, text, mode: calls.append(("put", n, path, text, mode)))
    monkeypatch.setattr(bo, "_start", lambda n, label, unit, b: calls.append(("start", n, label, unit)))
    monkeypatch.setattr(bo, "_wait_for_data", lambda b, i, k, hint, log_node, log_unit, why=None: calls.append(("wait", log_node, log_unit, hint)))
    monkeypatch.setattr(bo, "_measure", lambda b, i, k: None)
    monkeypatch.setattr(bo, "check_tunnel", lambda tid: None)
    monkeypatch.setattr(bo, "_say", lambda aid, line, done=None, ok=None: story.append(line))
    b = bo.Build(aid=1, kind="xray", iran=ir, foreign=fr, ports=parse_ports("443=2096"), transport="xhttps", name="", opts={"sni": sni} if sni else {})
    bo._build(b)

    with session() as db:
        t = db.scalar(select(Tunnel))
        row = {"id": t.id, "type": t.type, "transport": t.transport, "engine": t.engine, "port": t.port, "record": dict(t.record), "secrets": dict(t.secrets), "forwarded_ports": list(t.forwarded_ports)}

    return calls, row, story


def test_an_xray_build_makes_the_certificate_on_the_foreign_server_and_pins_it_on_the_iran_side(monkeypatch):
    calls, row, story = _fake_build(monkeypatch, taken_foreign={9400})
    puts = {c[2]: c for c in calls if c[0] == "put"}
    name = next(p for p in puts if p.endswith(".iran.json")).split("/")[-1].removesuffix(".iran.json")
    assert puts[f"/etc/nikatel-xtun/{name}.kharej.json"][1] == "198.51.100.7" and puts[f"/etc/nikatel-xtun/{name}.iran.json"][1] == "203.0.113.7" and puts[f"/etc/nikatel-xtun/{name}.iran.json"][4] == "0600"
    assert puts[f"/etc/systemd/system/xtun-{name}-kharej.service"][1] == "198.51.100.7" and puts[f"/etc/systemd/system/xtun-{name}.service"][1] == "203.0.113.7"
    assert next(c for c in calls if c[0] == "xtun_prepare")[1:] == ("198.51.100.7", {"NAME": name})                                                  # the key and the certificate are made where the server runs
    assert ("ufw_allow", "198.51.100.7", {"PORT": "9401", "PROTO": "tcp"}) in calls                                                                  # the xhttps port: 9400 was taken on the foreign server
    assert [c[1:3] for c in calls if c[0] == "start"] == [("198.51.100.7", "foreign"), ("203.0.113.7", "Iran")] and [c[1:] for c in calls if c[0] == "core"] == [("203.0.113.7", "xtun"), ("198.51.100.7", "xtun")]
    iran_cfg, foreign_cfg = json.loads(puts[f"/etc/nikatel-xtun/{name}.iran.json"][3]), json.loads(puts[f"/etc/nikatel-xtun/{name}.kharej.json"][3])
    user, _, path = row["secrets"]["token"].partition(":")
    out = iran_cfg["outbounds"][0]
    assert out["settings"]["vnext"][0]["address"] == "198.51.100.7" and out["settings"]["vnext"][0]["port"] == 9401 and out["settings"]["vnext"][0]["users"][0]["id"] == user
    assert out["streamSettings"]["tlsSettings"]["pinnedPeerCertSha256"] == PIN and out["streamSettings"]["xhttpSettings"]["path"] == "/" + path and foreign_cfg["inbounds"][0]["settings"]["clients"] == [{"id": user}]
    assert len(user) == 36 and len(path) == 12 and 39700 <= row["record"]["test_port"] < 39800
    wait = next(c for c in calls if c[0] == "wait")
    assert wait[1] == "203.0.113.7" and wait[2] == f"xtun-{name}.service" and "foreign server" in wait[3]                                            # a tunnel that carries nothing: the log of the Iran side tells why
    assert row["type"] == "xtun" and row["engine"] == "xtun" and row["transport"] == "xhttps" and row["port"] == 9401 and row["forwarded_ports"] == [443]
    assert row["record"]["kind"] == "xray" and row["record"]["direction"] == "forward" and row["record"]["transport_label"] == "Xray · xhttps" and row["record"]["pin"] == PIN and row["record"]["sni"] == "www.example.com"
    assert row["secrets"]["test_key"] and any("Iran server dials" in line and "xhttps" in line for line in story) and "foreign side running, certificate pinned on the Iran side" in story


def test_a_foreign_server_that_cannot_make_the_certificate_stops_the_build_with_the_reason(monkeypatch):
    with pytest.raises(RuntimeError, match="certificate of the foreign server could not be made.*openssl"):
        _fake_build(monkeypatch, answer="")


def test_the_server_name_of_the_hello_is_an_option_and_is_checked_before_anything_is_built(monkeypatch):
    calls, row, _ = _fake_build(monkeypatch, sni="cdn.example.com")
    assert row["record"]["sni"] == "cdn.example.com"
    cfg = json.loads(next(c for c in calls if c[0] == "put" and c[2].endswith(".iran.json"))[3])
    assert cfg["outbounds"][0]["streamSettings"]["tlsSettings"]["serverName"] == "cdn.example.com"
    monkeypatch.setattr(get_settings(), "read_only", False)

    for bad in ("bad name!", "x" * 81, "a;b", "nikatel", "localhost"):          # (a one-word name is refused too: the filter resets such a hello)
        with pytest.raises(ValueError, match="server name"):
            bo.start_build(1, 2, "443", "xray", "xhttps", {"sni": bad})


# ------------------------------------------------------------------ the ports of an existing tunnel
def test_the_ports_of_an_xray_tunnel_rewrite_the_iran_config_and_a_port_that_does_not_listen_puts_the_old_one_back(monkeypatch):
    _, row, _ = _fake_build(monkeypatch)
    sent = []

    def action(n, a, p=None, timeout=0):
        sent.append((a, n, dict(p or {})))
        return {"set_ports_xtun": "EDITED\n", "ports_wait": "LISTENING\n"}.get(a, "")

    monkeypatch.setattr(bo, "run_action", action)
    r = bo.set_ports(row["id"], "8443=2096, 10000")
    assert r == {"ports": [8443, 10000], "mapping": "8443:2096,10000"}
    call = next(c for c in sent if c[0] == "set_ports_xtun")
    cfg = json.loads(base64.b64decode(call[2]["B64"]))
    assert call[1] == "203.0.113.7" and call[2]["NAME"] == row["record"].get("slug", call[2]["NAME"]) and {i["port"] for i in cfg["inbounds"]} == {8443, 10000, row["record"]["test_port"]}
    user, _, path = row["secrets"]["token"].partition(":")
    out = cfg["outbounds"][0]
    assert out["settings"]["vnext"][0]["users"][0]["id"] == user and out["streamSettings"]["xhttpSettings"]["path"] == "/" + path and out["streamSettings"]["tlsSettings"]["pinnedPeerCertSha256"] == PIN
    assert next(c for c in sent if c[0] == "ports_wait")[2]["CHECK"] == "8443 10000" and not any(c[0] == "xtun_restore" for c in sent)

    with session() as db:
        t = db.get(Tunnel, row["id"])
        assert t.forwarded_ports == [8443, 10000] and t.record["port_mapping"] == "8443:2096,10000"

    sent.clear()
    monkeypatch.setattr(bo, "run_action", lambda n, a, p=None, timeout=0: sent.append((a, n, dict(p or {}))) or {"set_ports_xtun": "EDITED\n", "ports_wait": "NOTLISTEN\n"}.get(a, ""))

    with pytest.raises(RuntimeError, match="the ports were not changed"):
        bo.set_ports(row["id"], "9443")

    assert [c[0] for c in sent] == ["set_ports_xtun", "ports_wait", "xtun_restore"]                                                                  # the old file goes back and the unit restarts
    with session() as db:
        assert db.get(Tunnel, row["id"]).forwarded_ports == [8443, 10000]                                                                            # (the row still has the ports that work)


# ------------------------------------------------------------------ the API
def test_the_api_offers_the_kind_and_the_pair_test_groups_it(client):
    kinds = client.get("/api/tunnels/kinds").json()["kinds"]
    x = next(k for k in kinds if k["key"] == "xray")
    assert x["direction"] == "direct" and [t["key"] for t in x["transports"]] == ["xhttps"] and "WebSocket" in x["note"]
    assert "Xray" in {k["group"] for k in client.get("/api/tunnel-test/kinds").json()["kinds"]}
    r = client.post("/api/tunnels", json={"iran_id": 1, "foreign_id": 2, "ports": "8072", "kind": "xray", "transport": "xhttps"})
    assert r.status_code == 400 and "read-only" in r.json()["error"]                                                                                 # (accepted by the form, refused by the read-only panel)
    assert client.post("/api/tunnels", json={"iran_id": 1, "foreign_id": 2, "ports": "8072", "kind": "xhttp"}).status_code == 422


# ------------------------------------------------------------------ the road to the server (1.69.317)
def test_every_file_and_script_of_an_xray_build_passes_its_reviewed_validator(monkeypatch):
    """Found by the first pair test through the panel (2026-11-30): `put_file` refused /etc/nikatel-xtun/ ("bad value for PATH") - the path list of the action did not know the new directory, and the build test above mocks `_put`
    and `run_action`, so the road to the server was never walked. Here ONLY the last step (`ssh._exec`, the one that opens a connection) is a fake: every file, action and script of the build goes through its real validator."""
    import re

    monkeypatch.setattr(get_settings(), "read_only", False)

    with session() as db:
        ir, fr = Server(name="ir1", host="203.0.113.7", role="iran"), Server(name="fr1", host="198.51.100.7", role="foreign")
        db.add_all([ir, fr])
        db.flush()
        db.expunge(ir)
        db.expunge(fr)

    sent, story = [], []

    def fake_exec(node, script, timeout):
        sent.append((node.host, script))

        if "__NK_SINK__" in script:
            return "SINK_OK\n"

        if "tls hash --cert" in script:
            return f"PIN={PIN}\n"

        if "__NK_PY__" in script:
            return 'NKPROBE {"latency_ms": 12.5, "jitter_ms": 1.0, "loss_pct": 0}\n'

        m = re.search(r'echo "UNIT (\S+) \$\(', script)
        return f"UNIT {m.group(1)} active\n" if m else ""

    facts = {"units": [], "tcp": set(), "udp": set(), "ufw": True, "root": True, "python": True, "arch": "x86_64", "ips": []}
    monkeypatch.setattr(ssh, "_exec", fake_exec)
    monkeypatch.setattr(bo.time, "sleep", lambda s: None)
    monkeypatch.setattr(bo, "_preflight", lambda b, i, f: (dict(facts), dict(facts)))
    monkeypatch.setattr(bo.engines, "ensure_on_node", lambda n, e: False)
    monkeypatch.setattr(bo, "check_tunnel", lambda tid: None)
    monkeypatch.setattr(bo, "_say", lambda aid, line, done=None, ok=None: story.append(line))
    b = bo.Build(aid=1, kind="xray", iran=ir, foreign=fr, ports=parse_ports("443=2096"), transport="xhttps", name="", opts={})
    bo._build(b)
    text = "\n".join(s for _, s in sent)
    name = re.search(r"/etc/nikatel-xtun/([a-z0-9-]+)\.iran\.json", text).group(1)

    for path in (f"/etc/nikatel-xtun/{name}.iran.json", f"/etc/nikatel-xtun/{name}.kharej.json", f"/etc/systemd/system/xtun-{name}.service", f"/etc/systemd/system/xtun-{name}-kharej.service"):
        assert f'echo "WROTE {path}"' in text, path

    assert f"UNIT xtun-{name}.service" in text and f"UNIT xtun-{name}-kharej.service" in text                                                         # (both units were started through the reviewed action)
    assert {host for host, _ in sent} == {"203.0.113.7", "198.51.100.7"} and "foreign side running, certificate pinned on the Iran side" in story

    with session() as db:
        assert db.scalar(select(Tunnel)).type == "xtun"


# ------------------------------------------------------------------ removal, restore and leftovers (1.69.319)
def test_removing_an_xray_tunnel_asks_the_xtun_remover_and_its_copy_in_the_trash_is_restored_as_an_xray_build(monkeypatch):
    """Found by the second pair test through the panel (2026-11-30): it said "Everything temporary was removed" and the units of the test tunnel were still running on both servers - `builder.delete_tunnel` asked the BACKHAUL
    remover (`remove_tunnel_files`) for a tunnel of the new type: its list of the "other" engines had no `xtun`. The same list was missing in `trash.OTHER` (a restore went to the Backhaul builder) and in `failover._leftover`."""
    from nikatel.services import failover, trash

    monkeypatch.setattr(get_settings(), "read_only", False)

    with session() as db:
        ir, fr = Server(name="ir-xd", host="203.0.113.91", role="iran", online=True), Server(name="fr-xd", host="198.51.100.91", role="foreign", online=True)
        db.add_all([ir, fr])
        db.flush()
        t = Tunnel(name="xd1", type="xtun", engine="xtun", transport="xhttps", port=9401, iran_server_id=ir.id, foreign_server_id=fr.id, state="down", forwarded_ports=[8072], record={"kind": "xray", "port_mapping": "8072"})
        db.add(t)
        db.flush()
        tid = t.id

    asked = []
    monkeypatch.setattr(bo, "run_action", lambda node, name, params=None, timeout=90: asked.append((node.host, name, dict(params or {}))) or "")
    monkeypatch.setattr(builder, "run_action", lambda node, name, params=None, timeout=90: asked.append((node.host, "BACKHAUL " + name, dict(params or {}))) or "", raising=False)
    res = builder.delete_tunnel(tid, trash=True)
    assert res == ["Iran: removed", "foreign: removed"] and [(a[1], a[2].get("KIND"), a[2]["NAME"], a[2]["PORT"]) for a in asked] == [("other_remove", "xtun", "xd1", "9401")] * 2
    assert {a[0] for a in asked} == {"203.0.113.91", "198.51.100.91"}                                                                                  # (both servers were asked)
    item = next(i for i in trash.items() if i["name"] == "xd1")
    assert item["args"]["other"] is True and item["args"]["kind"] == "xray" and item["args"]["transport"] == "xhttps"          # (a restore builds an Xray tunnel, not a Backhaul one named "xhttps")
    left = failover._leftover({"name": "xd1", "type": "xtun", "transport": "xhttps", "port": 9401, "record": {}}, 7)
    assert left["other"] is True and left["type"] == "xtun"
    assert "^(backpack|paqet|chisel|xtun|nikatel-sink)" in ssh.SCRIPTS["simple_facts"][0]                                                              # (a leftover unit of an interrupted run is seen before a build)
