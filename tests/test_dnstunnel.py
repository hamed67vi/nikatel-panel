"""The DNS-tunnel servers (1.69.440; services/dnstunnel.py) and what Replace server takes along of a server's own (services/replace.py `parse_carry`)."""
import struct

from nikatel import ssh
from nikatel.db import session
from nikatel.models import Server
from nikatel.services import dnstunnel, replace

CORE = {"inbounds": [{"tag": "dns-in", "streamSettings": {"finalmask": {"udp": [{"type": "xdns", "settings": {"domains": [{"names": ["x.example.org."], "edns0": 1232}]}}]}}},
                     {"tag": "plain", "streamSettings": {"network": "tcp"}}]}


def test_zones_and_resolvers():
    assert dnstunnel.zones_of(CORE) == ["x.example.org"]
    assert dnstunnel.zones_of({"inbounds": [{"tag": "a", "streamSettings": {}}]}) == []
    hosts = [{"inbound_tag": "dns-in", "final_mask_settings": {"udp": [{"type": "xdns", "settings": {"resolvers": [{"addrs": ["udp://192.0.2.1:53", "udp://192.0.2.2:5353"]}]}}]}},
             {"inbound_tag": "other", "final_mask_settings": {"udp": [{"settings": {"resolvers": [{"addrs": ["udp://192.0.2.9:53"]}]}}]}}]
    assert dnstunnel.resolvers_of(hosts, {"dns-in"}) == ["192.0.2.1", "192.0.2.2:5353"]


def test_only_the_tunnel_server_counts_as_an_answer():
    q = dnstunnel.question("p1.x.example.org", 7)
    head = lambda rcode, ns: struct.pack(">HHHHHH", 7, 0x8180 | rcode, 1, 0, ns, 0) + q[12:]
    assert dnstunnel.answered(head(0, 0), 7)
    assert not dnstunnel.answered(head(0, 1), 7)          # the parent's SOA: the zone is not delegated
    assert not dnstunnel.answered(head(2, 0), 7)          # a failure: nobody answers for it
    assert not dnstunnel.answered(head(0, 0), 8)
    assert not dnstunnel.answered(b"", 7)


def test_a_fault_needs_two_looks_and_one_good_look_clears_it():
    a = dnstunnel.step({}, "down", "no answer", 100)
    assert a["level"] == "ok" and a["fails"] == 1 and a["why"] == ""
    b = dnstunnel.step(a, "down", "no answer", 400)
    assert b["level"] == "down" and b["why"] == "no answer" and b["since"] == 400
    c = dnstunnel.step(b, "ok", "", 700)
    assert c["level"] == "ok" and c["fails"] == 0 and c["why"] == ""


def test_the_card_is_marked_and_the_owner_told_once(monkeypatch):
    with session() as db:
        s = Server(name="dns-a", host="192.0.2.10", role="foreign")
        db.add(s)
        db.flush()
        sid = s.id

    told = []
    monkeypatch.setattr(dnstunnel, "found", lambda: ({sid: {"node": "n1", "status": "connected", "zones": ["x.example.org"], "resolvers": ["192.0.2.1"]}}, True))
    monkeypatch.setattr(dnstunnel, "ask_abroad", lambda zone: False)
    monkeypatch.setattr(dnstunnel.telegram, "notice", lambda text, need="", again=0: told.append(need))
    dnstunnel.run()
    dnstunnel.run()
    dnstunnel.run()

    with session() as db:
        assert db.get(Server, sid).extra["dnstun"]["level"] == "down"

    assert len(told) == 1 and "dns-a" in told[0]
    monkeypatch.setattr(dnstunnel, "found", lambda: ({}, False))
    dnstunnel.run()

    with session() as db:
        assert "dnstun" in db.get(Server, sid).extra          # a panel that did not answer changes nothing

    monkeypatch.setattr(dnstunnel, "found", lambda: ({}, True))
    dnstunnel.run()

    with session() as db:
        assert "dnstun" not in db.get(Server, sid).extra


def test_carry_list_takes_services_and_refuses_the_system():
    got = replace.parse_carry("package ffmpeg\nuser dlbot\nuser root\npath /opt/my-bot/\npath /etc/telegram-x.env\npath /root/.ssh\npath /etc/ssh/sshd_config\npath /opt/../etc/shadow\n"
                              "path /var/lib/pg-node\npath /etc/systemd/system/my-bot.service\nunit my-bot.service\nunit evil;rm\njunk line\n")
    assert got["path"] == ["/opt/my-bot", "/etc/telegram-x.env", "/etc/systemd/system/my-bot.service"]
    assert got["unit"] == ["my-bot.service"] and got["user"] == ["dlbot"] and got["package"] == ["ffmpeg"]
    assert len(got["refused"]) == 6
    assert replace.parse_carry("CARRY none\n") == {}


def test_the_reviewed_scripts_take_only_checked_values():
    assert "x.example.org" in ssh._script_text("dnstun_ask", {"ZONE": "x.example.org", "RES": "192.0.2.1 192.0.2.2:53"})

    for bad in ({"ZONE": "x.example.org; id", "RES": "192.0.2.1"}, {"ZONE": "x.example.org", "RES": "$(id)"}):
        try:
            ssh._script_text("dnstun_ask", bad)
        except ValueError:
            continue

        raise AssertionError("a bad value was taken")

    assert "carry_pack" in ssh.ACTIONS and "carry_unpack" in ssh.ACTIONS and "carry_look" in ssh.SCRIPTS
