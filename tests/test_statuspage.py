"""The public status page of the configs (1.69.369; the owner, 2026-12-22: "a live status page for the v2ray configs that shows their uptime, above all for those who say it cuts in and out").
Tested: what counts as a cut, the document (names and numbers only), what the job writes and when, a page that cannot be written, the owner's switch, the action that writes, and the page itself."""
import base64
import json
import re

import pytest

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Config, ConfigSample, Event, Server
from nikatel.services import settings as st
from nikatel.services import statuspage as sp

NOW = 1_800_000_000 // 3600 * 3600 + 1800          # half past an hour


def test_a_run_of_failed_tests_is_felt_by_how_long_it_lasted_not_by_how_many_tests_it_holds():
    f = sp.felt
    assert f(NOW, NOW) == 0 and f(NOW, NOW + 5) == 0                                     # one failed test (or two of the same round): the measuring, not the service
    assert f(NOW, NOW + 115) == 0                                                        # two rounds: under three minutes, a customer does not feel it
    assert f(NOW, NOW + 120) == 1 and f(NOW, NOW + 239) == 1                             # three to under five minutes without one passed test: a short disturbance
    assert f(NOW, NOW + 240) == 2 and f(NOW, NOW + 7200) == 2                            # five minutes and more: a cut
    assert sp.SHORT_SECONDS == 180 and sp.CUT_SECONDS == 300


def test_the_document_holds_names_and_numbers_and_leaves_out_what_is_hidden():
    start = (NOW // 3600 - sp.HOURS + 1) * 3600
    hourly = {1: {start: (60, 60), NOW // 3600 * 3600: (30, 27), start - 3600: (60, 0)}, 2: {NOW // 3600 * 3600: (30, 30)}}
    runs = {1: [(NOW - 900, NOW - 900 + 6 * 60), (start - 7200, start - 7100)], 3: [(NOW - 900, NOW - 300)]}          # (one before the window, one of a hidden config: neither is told)
    doc = sp.build(NOW, [(1, "Germany-1", "up"), (2, "Turkey-2", "down"), (3, "Nikatel-bot Germany-2", "up"), (4, "Fresh", "unknown")], hourly, {1: (1400, 1393), 2: (30, 30)}, runs, ["nikatel-bot*"], ms={1: 84.6, 2: None, 3: 40.0})
    assert [c["name"] for c in doc["configs"]] == ["Germany-1", "Turkey-2", "Fresh"]
    g, t, f = doc["configs"]
    assert g["up"] is True and g["up24"] == 99.5 and g["up72"] == round(100 * 87 / 90, 2) and len(g["cells"]) == sp.HOURS          # (the hour before the window is not counted)
    assert g["cells"][0] == 100.0 and g["cells"][-1] == 90.0 and g["cells"][1] is None
    assert t["up"] is False and t["up24"] == 100.0 and f == {"name": "Fresh", "up": True, "up24": None, "up72": None, "cells": [None] * sp.HOURS, "marks": [None] * sp.HOURS, "ms": None} and g["ms"] == 85 and t["ms"] is None
    assert doc["incidents"] == [{"name": "Germany-1", "from": NOW - 900, "to": NOW - 900 + 6 * 60 + 60, "min": 7}]
    assert doc["at"] == NOW and doc["hours"] == sp.HOURS and doc["start"] == start
    assert set(doc) == {"at", "hours", "start", "configs", "incidents"} and all(set(c) == {"name", "up", "up24", "up72", "cells", "marks", "ms"} for c in doc["configs"])
    assert sp.text_of(doc).startswith("window.NK_STATUS={") and sp.text_of(doc).endswith(";\n")
    assert sp.hidden("TCP-1", ["tcp-?"]) and not sp.hidden("TCP-10", ["tcp-?"]) and not sp.hidden("Germany-1", [])


def _world(monkeypatch):
    """A web server abroad, an Iran server, two configs with samples; every write recorded instead of sent."""
    from nikatel import jobs

    monkeypatch.setattr(get_settings(), "read_only", False)
    monkeypatch.setattr(jobs, "stopping", lambda: False)
    monkeypatch.setattr(sp, "_now", lambda: NOW)          # (never the clock of the whole process: the login of the test client lives by it)
    sp._MEM.update(ok_at=0, error="", bytes=0, configs=0, failing=False, said=False)
    wrote, fail = [], []

    def run_action(node, name, params=None, timeout=90):
        if fail:
            raise ssh.SSHError(fail[0])

        assert name == "web_put" and re.fullmatch(ssh.ACTIONS["web_put"][1]["PATH"], params["PATH"])
        wrote.append((node.host, params["PATH"], base64.b64decode(params["B64"])))
        return f"WROTE {params['PATH']}\n"

    monkeypatch.setattr(sp, "run_action", run_action)

    with session() as db:
        web, ir = Server(name="WEB", host="203.0.113.60", role="foreign", online=True, enabled=True), Server(name="ir1", host="203.0.113.5", role="iran", online=True, enabled=True)
        db.add_all([web, ir])
        a = Config(name="Germany-1", slug="g1", port=11001, enabled=True, status="up", meta={"address": "edge.example.test", "port": 11423})
        b = Config(name="Nikatel-bot Germany-2", slug="g2", port=11002, enabled=True, status="up", meta={"address": "edge.example.test"})
        off = Config(name="Old", slug="old", port=11003, enabled=False, status="down", meta={})
        db.add_all([a, b, off])
        db.flush()

        for i in range(120):                                                              # two hours of tests, the last eight minutes failed
            db.add(ConfigSample(config_id=a.id, ts=NOW - i * 60, up=i >= 8, ping_ms=600.0))
            db.add(ConfigSample(config_id=b.id, ts=NOW - i * 60, up=True, ping_ms=500.0))

        return {"web": web.id, "ir": ir.id, "wrote": wrote, "fail": fail}


def test_the_job_writes_the_page_once_and_the_document_every_minute_and_nothing_private(monkeypatch):
    w = _world(monkeypatch)
    sp.run()
    assert w["wrote"] == []                                                              # off until the owner switches it on
    sp.configure(on=True, server_id=w["web"], dir="/var/www/site/status/", url="https://site.example.test/status/")
    sp.run()
    assert {h for h, _, _ in w["wrote"]} == {"203.0.113.60"}
    assert [p for _, p, _ in w["wrote"]] == ["/var/www/site/status/" + n for n in ("index.html", "vazirmatn-arabic.woff2", "vazirmatn-latin.woff2", "data.js")]
    assert w["wrote"][0][2] == sp.page_bytes() and st.get("statuspage")["page_rev"] == sp.page_rev() != ""
    assert f'const PAGE_REV = "{sp.page_rev()}";'.encode() in w["wrote"][0][2] and sp.REV_MARK not in w["wrote"][0][2] and sp.REV_MARK in sp.PAGE.read_bytes()
    assert w["wrote"][1][2][:4] == b"wOF2" and w["wrote"][2][2][:4] == b"wOF2"          # the font of the page: the two files the panel itself ships
    text = w["wrote"][-1][2].decode()
    doc = json.loads(text[len("window.NK_STATUS="):-2])
    assert [c["name"] for c in doc["configs"]] == ["Germany-1"] and doc["configs"][0]["up24"] == round(100 * 112 / 120, 2)
    assert doc["tested"] == NOW and "eta" not in doc and "eta" not in doc["configs"][0]          # (1.69.438) the newest test; no time for a config the panel does not call down
    assert doc["rev"] == sp.page_rev() and len(doc["rev"]) == 16          # (a page that carries another revision loads itself again)
    assert doc["configs"][0]["cells"][-1] == round(100 * 23 / 31, 1) and doc["configs"][0]["cells"][-2] == 100.0 and doc["configs"][0]["cells"][0] is None
    assert doc["incidents"] == [{"name": "Germany-1", "from": NOW - 420, "to": NOW + 60, "min": 8}]
    assert not re.search(r"example\.test|203\.0\.113|11423|11001|edge|Old|Nikatel-bot", text)                    # no address, no port, no hidden or disabled config
    sp.run()
    assert [p for _, p, _ in w["wrote"][4:]] == ["/var/www/site/status/data.js"]          # the page and its font only when they changed
    s = sp.state()
    assert s["on"] and s["server"] == "WEB" and s["written_at"] == NOW and s["configs"] == 1 and s["page_current"] and s["error"] == "" and s["dir"] == "/var/www/site/status"

    with session() as db:
        said = [e.text for e in db.query(Event).all() if "status page" in e.text]

    assert said == ["The status page is published on WEB: https://site.example.test/status/ (1 configs, one document a minute)."]


def test_a_page_that_cannot_be_written_is_told_once_and_again_when_it_is_back(monkeypatch):
    w = _world(monkeypatch)
    sp.configure(on=True, server_id=w["web"], dir="/var/www/site/status")
    sp.run()
    w["fail"].append("ssh: connect to host timed out")
    sp.run()
    sp.run()
    assert sp.state()["error"] == "ssh: connect to host timed out" and len(w["wrote"]) == 4

    with session() as db:
        db.get(Server, w["web"]).online = False

    w["fail"].clear()
    sp.run()
    assert sp.state()["error"] == "WEB does not answer" and len(w["wrote"]) == 4          # a server that is off is not asked

    with session() as db:
        db.get(Server, w["web"]).online = True

    sp.run()
    assert sp.state()["error"] == "" and len(w["wrote"]) == 5

    with session() as db:
        said = [e.text for e in db.query(Event).order_by(Event.id).all() if "status page" in e.text]

    assert len(said) == 3 and said[1].startswith("The status page could not be written: ssh: connect to host timed out") and said[2] == "The status page is written again."


def test_the_owners_switch_takes_only_a_place_that_makes_sense(monkeypatch):
    w = _world(monkeypatch)

    for bad, why in (({"on": True}, "give the web server"), ({"server_id": w["web"], "dir": "/etc/nginx"}, "under /var/www"), ({"server_id": w["web"], "dir": "/var/www/a/../b"}, "under /var/www"),
                     ({"server_id": w["web"], "dir": "/var/www/a/b/c/d/e"}, "under /var/www"), ({"server_id": 9999, "dir": "/var/www/site"}, "no server"),
                     ({"server_id": w["ir"], "dir": "/var/www/site"}, "abroad"), ({"url": "http://site.example.test/"}, "https://"), ({"hide": ["a;b"]}, "hide")):
        with pytest.raises(ValueError, match=why):
            sp.configure(**bad)

    assert st.get("statuspage")["on"] is False
    sp.configure(on=True, server_id=w["web"], dir="/var/www/site/status", hide=["Germany-*"])
    sp.run()
    assert json.loads(w["wrote"][-1][2].decode()[len("window.NK_STATUS="):-2])["configs"][0]["name"] == "Nikatel-bot Germany-2"
    sp.configure(dir="/var/www/site/up")                                                   # another folder: the page and its font go there too
    sp.run()
    assert [p for _, p, _ in w["wrote"][4:]] == ["/var/www/site/up/" + n for n in ("index.html", "vazirmatn-arabic.woff2", "vazirmatn-latin.woff2", "data.js")]
    sp.configure(on=False)
    sp.run()
    assert len(w["wrote"]) == 8


def test_the_action_writes_only_the_two_files_under_var_www():
    script, rules = ssh.ACTIONS["web_put"]
    ok = lambda p: bool(re.fullmatch(rules["PATH"], p))
    assert ok("/var/www/site/status/data.js") and ok("/var/www/site/index.html") and ok("/var/www/a/b/c/d/data.js") and ok("/var/www/site/status/vazirmatn-arabic.woff2") and ok("/var/www/site/vazirmatn-latin.woff2")
    assert all(len(base64.b64encode(f.read_bytes())) < 200_000 for f in sp.FONTS.values())          # each font file fits the action
    assert not any(ok(p) for p in ("/etc/passwd", "/var/www/site/bot.php", "/var/www/site/status/other.woff2", "/var/www/site/../x/data.js", "/var/www/data.js", "/var/www/site/status/data.json", "/var/www/a/b/c/d/e/data.js",
                                   "/var/www/site/.env/data.js", "/var/www/si te/data.js", "/var/www/site/data.js; rm -rf /"))
    assert "chmod 0644" in script and "mv -f" in script and set(rules) == {"PATH", "B64"}


def test_the_api_shows_the_state_and_the_document_and_takes_the_switch(client, monkeypatch):
    w = _world(monkeypatch)
    r = client.get("/api/statuspage").json()
    assert r["ok"] and r["on"] is False and r["hide"] == ["Nikatel-bot*"] and r["hours"] == 72
    assert client.put("/api/statuspage", json={"on": True}).status_code == 400
    r = client.put("/api/statuspage", json={"on": True, "server_id": w["web"], "dir": "/var/www/site/status", "url": "https://site.example.test/status/"}).json()
    assert r["ok"] and r["on"] and r["server"] == "WEB" and r["url"] == "https://site.example.test/status/"
    doc = client.get("/api/statuspage/preview").json()["document"]
    assert [c["name"] for c in doc["configs"]] == ["Germany-1"] and doc["incidents"][0]["min"] == 8


def test_the_page_reads_its_document_every_minute_and_does_not_stay_green_when_it_is_not_fed():
    html = sp.PAGE.read_text(encoding="utf-8")
    assert 'lang="fa" dir="rtl"' in html and '"data.js?_=" + Date.now()' in html and "setInterval(load, 60000)" in html and "window.NK_STATUS" in html
    assert "STALE = 15 * 60" in html and "اطلاعات تازه در دسترس نیست" in html and 'name="robots" content="noindex"' in html
    assert not re.search(r"https?://", html.replace("http://www.w3.org", ""))                     # nothing is loaded from anywhere else: no font, no script, no picture
    assert set(re.findall(r'url\("([^"]+)"\)', html)) == set(sp.FONTS) and all(f.is_file() for f in sp.FONTS.values())      # its font: the two files written beside it
    assert "seg-group" not in html and "state.group" not in html and "!land(a) - !land(b)" in html          # (1.69.424) one list, the countries first
    assert "const FLAG = {" in html and "🇩🇪" not in html                                         # the flags are drawn in the page (Windows has no flag emoji)
    assert len(base64.b64encode(html.encode())) < 150_000                                       # it fits the action that writes it


def test_an_hour_is_marked_by_what_a_customer_would_feel_not_by_every_missed_test():
    """(1.69.370; the owner, 2026-12-22: "when it is yellow the customer thinks it is cut - no yellow for the small things he does not notice".) One or two missed tests, also several spread over an
    hour, leave the hour healthy; three or four minutes without one passed test are a short disturbance; five and more a cut; and an hour in which fewer than 85 % passed is a disturbance however the
    misses were spread."""
    start = (NOW // 3600 - sp.HOURS + 1) * 3600
    h = [start + i * 3600 for i in range(sp.HOURS)]
    hourly = {1: {h[0]: (60, 54), h[1]: (60, 57), h[2]: (60, 55), h[3]: (60, 50), h[4]: (60, 58), h[5]: (60, 56), h[6]: (60, 60)}}
    one = lambda t: (t, t)
    runs = {1: [one(h[0] + m * 60) for m in (3, 9, 15, 21, 27, 33)]                 # six misses spread over the hour: 90 %, nobody felt it
               + [(h[1] + 10 * 60, h[1] + 12 * 60)]                                 # three minutes without a passed test
               + [(h[2] + 20 * 60, h[2] + 24 * 60)]                                 # five minutes
               + [one(h[3] + m * 120) for m in range(10)]                           # every second test for twenty minutes: 83 % of the hour
               + [(h[4] + 58 * 60, h[5] + 60)]}                                     # four minutes across the turn of an hour: both hours
    doc = sp.build(NOW, [(1, "Germany-1", "up")], hourly, {1: (420, 390)}, runs, [])
    c = doc["configs"][0]
    assert c["marks"][:8] == [0, 1, 1, 1, 1, 1, 0, None] and c["cells"][:4] == [90.0, 95.0, 91.7, 83.3]          # (1.69.374: the five-minute cut of the third hour is over - amber, not red)
    assert [(i["from"], i["to"], i["min"]) for i in doc["incidents"]] == [(h[2] + 20 * 60, h[2] + 25 * 60, 5)]          # only the cut is listed; the short ones colour their hour and nothing more
    assert sp.LOW_PCT == 85.0


def test_an_hour_is_red_only_when_it_was_cut_all_through_or_while_the_cut_still_lasts(monkeypatch):
    """(1.69.374; the owner, 2026-12-22, a picture of a last hour at 81.6 % drawn red: "once its problem is solved do not show this red any more - yellow when its server is connected; red only when the
    whole of that hour was cut, or when it is cut right now".)"""
    start = (NOW // 3600 - sp.HOURS + 1) * 3600
    h = [start + i * 3600 for i in range(sp.HOURS)]
    last = h[-1]                                                                             # the running hour (NOW is half past it)
    hourly = {1: {h[0]: (60, 49), h[1]: (60, 20), h[2]: (60, 0), h[3]: (60, 30), last: (30, 19)}}
    runs = {1: [(h[0] + 600, h[0] + 600 + 10 * 60),                                          # ten minutes, long over
                (h[1] + 2400, h[3] + 1800),                                                  # a cut over three hours: the middle one without one passed test
                (last + 60, last + 11 * 60)]}                                                # eleven minutes in the running hour ...
    over = sp.build(NOW, [(1, "Germany-1", "up")], hourly, {1: (270, 118)}, runs, [], latest={1: NOW - 30})          # ... and a test passed after it
    assert over["configs"][0]["marks"][:4] == [1, 1, 2, 1] and over["configs"][0]["marks"][-1] == 1                  # amber everywhere, red only where the whole hour was cut
    assert len(over["incidents"]) == 3                                                                               # the cuts are still told in the list
    going = sp.build(NOW, [(1, "Germany-1", "down")], hourly, {1: (270, 118)}, runs, [], latest={1: last + 11 * 60})  # the newest test is the last failed one: the cut still lasts
    assert going["configs"][0]["marks"][-1] == 2 and going["configs"][0]["marks"][:4] == [1, 1, 2, 1]
    # when the newest test is not known: a last failed test within three minutes of now is "still failing"
    near = {1: [(NOW - 600, NOW - 60)]}
    assert sp.build(NOW, [(1, "Germany-1", "down")], {1: {last: (30, 20)}}, {1: (30, 20)}, near, [])["configs"][0]["marks"][-1] == 2
    assert sp.build(NOW, [(1, "Germany-1", "up")], {1: {last: (30, 20)}}, {1: (30, 20)}, {1: [(NOW - 1500, NOW - 900)]}, [])["configs"][0]["marks"][-1] == 1
    assert sp.build(NOW, [(1, "Germany-1", "down")], {1: {last: (30, 0)}}, {1: (30, 0)}, {}, [])["configs"][0]["marks"][-1] == 2          # not one test of the running hour passed
    # a three-minute stop that still lasts is a short disturbance, not a cut: amber
    assert sp.build(NOW, [(1, "Germany-1", "down")], {1: {last: (30, 27)}}, {1: (30, 27)}, {1: [(NOW - 150, NOW - 30)]}, [], latest={1: NOW - 30})["configs"][0]["marks"][-1] == 1

    # the job itself: a cut that is over is amber, the same cut still going is red
    _world(monkeypatch)
    t0 = NOW - 1500

    with session() as db:
        c = Config(name="Lately", slug="la", port=11010, enabled=True, status="up", meta={})
        db.add(c)
        db.flush()
        cid = c.id

        for off, up in [(0, True), (60, False), (120, False), (180, False), (240, False), (300, False), (360, False), (420, False), (480, False)] + [(540 + i * 60, True) for i in range(16)]:
            db.add(ConfigSample(config_id=cid, ts=t0 + off, up=up, ping_ms=None if not up else 400.0))

    doc = sp.collect(NOW, hide=["Germany-1", "Nikatel-bot*"])
    assert doc["configs"][0]["name"] == "Lately" and doc["configs"][0]["marks"][-1] == 1 and len(doc["incidents"]) == 1          # eight minutes without a passed test, then connected again

    with session() as db:
        db.query(ConfigSample).filter(ConfigSample.config_id == cid, ConfigSample.ts >= t0 + 540).delete()

    assert sp.collect(t0 + 500, hide=["Germany-1", "Nikatel-bot*"])["configs"][0]["marks"][-1] == 2          # the same cut while it lasts


def test_a_run_is_failed_tests_with_no_passed_one_between_however_unevenly_they_were_taken(monkeypatch):
    """The samples do not come once a minute: two of one round lie seconds apart, the next round up to two minutes later (measured on the live panel). 1.69.369 went by the DISTANCE of failed tests and
    read every second test failing as one long cut, and missed a real one whose tests lay 115 seconds apart."""
    w = _world(monkeypatch)
    t0 = NOW - 20 * 3600

    with session() as db:
        c = Config(name="Uneven", slug="un", port=11009, enabled=True, status="up", meta={})
        db.add(c)
        db.flush()
        plan = [(0, True), (60, False), (65, False), (180, False), (185, False), (300, False), (305, False), (420, False), (480, True),          # 60 .. 420 with no passed test: 420 s, a cut
                (3600, False), (3660, True), (3720, False), (3780, True), (3840, False), (3900, True),                                            # every second test: three single misses, nothing
                (7200, False), (7205, False), (7315, False), (7320, False), (7380, True),                                                         # 7200 .. 7320: 180 s, a short disturbance
                (10800, False), (10805, False), (10860, True)] + [(10920 + i * 60, True) for i in range(12)]                                      # two of one round in a healthy hour: nothing

        for off, up in plan:
            db.add(ConfigSample(config_id=c.id, ts=t0 + off, up=up, ping_ms=None if not up else 500.0))

    doc = sp.collect(NOW, hide=["Germany-1", "Nikatel-bot*"])
    assert [x["name"] for x in doc["configs"]] == ["Uneven"]
    assert doc["incidents"] == [{"name": "Uneven", "from": t0 + 60, "to": t0 + 480, "min": 7}]
    marks = doc["configs"][0]["marks"]
    i0 = (t0 // 3600 * 3600 - doc["start"]) // 3600
    assert marks[i0:i0 + 4] == [1, 1, 1, 0] and doc["configs"][0]["cells"][i0 + 1] == 50.0          # (hour two: half of its six tests failed - under 85 %, however they were spread)
    assert w["wrote"] == []


def test_the_page_colours_by_the_marks_and_knows_a_document_without_them():
    html = sp.PAGE.read_text(encoding="utf-8")
    assert 'Array.isArray(c.marks)' in html and 'tone(c, DATA.hours - n + i)' in html and "const LOW = 85;" in html
    assert "اختلال، یا قطعی‌ای که برطرف شده" in html and "قطع کامل آن ساعت، یا قطعی فعلی" in html          # (1.69.374)
    assert "c.up24 >= 99.9" not in html                                                     # "without any cut" is counted from the cuts, not from a share of 99.9 %


def test_the_delay_of_a_service_is_the_round_trip_of_the_tunnel_it_rides_and_nothing_when_it_rides_none(monkeypatch):
    """(1.69.371; the owner, 2026-12-22: "show the ping in this part too" - the real delay of the route, not the time of the config test, which is a whole new connection and several times as much.)"""
    from nikatel.models import Tunnel, TunnelCheck

    w = _world(monkeypatch)

    with session() as db:
        fx = Server(name="DEX", host="203.0.113.70", role="foreign", online=True, enabled=True)
        db.add(fx)
        db.flush()
        t = Tunnel(name="de-ir1", type="backhaul", transport="tcpmux", iran_server_id=w["ir"], foreign_server_id=fx.id, state="up", enabled=True, forwarded_ports=[11423])
        db.add(t)
        db.flush()
        db.get(Config, 1)          # (the two configs of the world: one is given the label of the tunnel, the other rides nothing the panel knows)
        g = db.query(Config).filter_by(name="Germany-1").one()
        g.tunnel = "de-ir1"

        for i, (ok, rtt) in enumerate([(True, 80.0), (True, 90.0), (True, 88.0), (False, None), (True, 5000.0)]):
            db.add(TunnelCheck(tunnel_id=t.id, ts=NOW - 600 - i * 60 if i < 4 else NOW - 3 * 3600, ok=ok, rtt_ms=rtt, error=""))          # (the last one is older than the hour: not counted)

    doc = sp.collect(NOW, hide=[])
    by = {c["name"]: c for c in doc["configs"]}
    assert by["Germany-1"]["ms"] == 86 and by["Nikatel-bot Germany-2"]["ms"] is None
    html = sp.PAGE.read_text(encoding="utf-8")
    assert 'class="ping ' in html and "${ping(c)}" in html and "چند برابر این عدد است" in html and "پینگ مسیر" not in html          # (a small coloured tag in the top line of the row, not a fact of the opened row)


def test_an_open_or_cached_page_moves_to_the_page_that_is_current():
    """(1.69.372; the owner, 2026-12-22: "I updated but it does not show the ping".) The web server sends no cache rule for the page, and a page that was open through an update stays the old one."""
    html = sp.PAGE.read_text(encoding="utf-8")
    assert html.count("__PAGE_REV__") == 1 and 'DATA.rev !== PAGE_REV' in html and 'location.replace(location.pathname + "?r=" + DATA.rev)' in html
    assert "location.search.indexOf(DATA.rev) < 0" in html          # once: the page it lands on carries the revision in its address and does not jump again
    assert len(sp.page_rev()) == 16 and sp.page_bytes().count(sp.page_rev().encode()) == 1


def test_the_time_until_it_is_back_comes_from_cuts_that_are_over_and_is_not_made_up():
    past = [200, 240, 300, 360, 400, 500, 600, 700, 900, 1500]
    assert sp.rest(past, 180) == 700 - 180                                               # seven of the ten were over by then
    assert sp.rest(past, 240) == 700 - 240 and sp.rest(past, 300) is None                # fewer than eight lasted longer: not known
    assert sp.rest([5000] * 20, sp.ETA_LATEST) == 4100 and sp.rest([5000] * 20, sp.ETA_LATEST + 1) is None
    assert sp.rest([], 180) is None
    assert [sp.rounded(x) for x in (1, 300, 301, 1800, 1801, 2400)] == [300, 300, 600, 1800, 2400, 2400]
    memo: dict = {}
    to = sp.expect(memo, 1, NOW - 180, NOW, past)
    assert to == NOW + 600 and sp.expect(memo, 1, NOW - 180, NOW + 120, past) == to      # it stands still
    assert sp.expect({}, 1, NOW - 180, NOW, past, rounds=3) == NOW + 1800 and sp.expect({}, 1, NOW - 180, NOW, past, rounds=9) is None          # (above an hour: no promise)
    long = [3000] * 20
    first = sp.expect(memo := {}, 1, NOW, NOW, [300] * 20)
    second = sp.expect(memo, 1, NOW, first, long)
    assert first == NOW + 300 and second > first and sp.expect(memo, 1, NOW, second, long) is None          # renewed once, then "being looked at"


def test_a_cut_service_says_when_and_a_cut_of_all_only_while_the_doctor_repairs(monkeypatch):
    from nikatel.models import RepairCase, Tunnel
    from nikatel.services import autopilot, userq

    _world(monkeypatch)
    monkeypatch.setattr(sp, "_ETA", {})

    with session() as db:
        db.add(Tunnel(name="de-ir1", type="backhaul", iran_server_id=db.query(Server).filter(Server.name == "ir1").one().id, foreign_server_id=db.query(Server).filter(Server.name == "WEB").one().id))
        db.flush()
        tid = db.query(Tunnel).filter(Tunnel.name == "de-ir1").one().id

        for c in db.query(Config).filter(Config.enabled.is_(True)):
            c.status = "down"

            if c.name != "Germany-1":
                db.query(ConfigSample).filter(ConfigSample.config_id == c.id, ConfigSample.ts >= NOW - 420).update({"up": False})

        for i in range(12):
            db.add(RepairCase(tunnel="de-ir1", healed=True, secs=600 + i * 20))

        db.add(RepairCase(tunnel="de-ir1", healed=False, secs=9000))

    monkeypatch.setattr(userq, "_placement", lambda db: (list(db.query(Config).filter(Config.enabled.is_(True))), {"Germany-1": {"tunnel": tid}}))
    monkeypatch.setattr(autopilot, "repairing_names", list)
    doc = sp.collect(NOW, hide=[])
    assert [c["eta"] for c in doc["configs"]] == [NOW + 600, NOW + 600] and "eta" not in doc          # 760 s by the record, 420 s gone: 340, rounded up
    monkeypatch.setattr(autopilot, "repairing_names", lambda: ["de-ir1"])
    assert sp.collect(NOW, hide=[])["eta"] == NOW + 600
    monkeypatch.setattr(autopilot, "repairing_names", list)
    assert sp.collect(NOW + 60, hide=[])["eta"] == NOW + 600                             # once said it stands until it has passed
    assert "de-ir1" not in sp.text_of(doc)
