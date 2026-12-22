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


def test_tests_that_failed_one_after_the_other_are_one_cut_and_a_few_are_not_told():
    minute = [NOW - 600 + i * 62 for i in range(6)]
    assert sp.cuts(minute) == [(minute[0], minute[-1] + 60, 6)]
    assert sp.cuts(minute[:4]) == []                                                    # four failed tests: the measuring, not a cut
    assert sp.cuts([]) == []
    two = minute + [minute[-1] + 400 + i * 61 for i in range(5)]                         # a test passed between them: two cuts
    assert [c[2] for c in sp.cuts(two)] == [6, 5]
    assert sp.cuts(minute + [minute[-1] + 900]) == [(minute[0], minute[-1] + 60, 6)]     # one late failure alone is nothing


def test_the_document_holds_names_and_numbers_and_leaves_out_what_is_hidden():
    start = (NOW // 3600 - sp.HOURS + 1) * 3600
    hourly = {1: {start: (60, 60), NOW // 3600 * 3600: (30, 27), start - 3600: (60, 0)}, 2: {NOW // 3600 * 3600: (30, 30)}}
    failed = {1: [NOW - 900 + i * 60 for i in range(7)]}
    doc = sp.build(NOW, [(1, "Germany-1", "up"), (2, "Turkey-2", "down"), (3, "Nikatel-bot Germany-2", "up"), (4, "Fresh", "unknown")], hourly, {1: (1400, 1393), 2: (30, 30)}, failed, ["nikatel-bot*"])
    assert [c["name"] for c in doc["configs"]] == ["Germany-1", "Turkey-2", "Fresh"]
    g, t, f = doc["configs"]
    assert g["up"] is True and g["up24"] == 99.5 and g["up72"] == round(100 * 87 / 90, 2) and len(g["cells"]) == sp.HOURS          # (the hour before the window is not counted)
    assert g["cells"][0] == 100.0 and g["cells"][-1] == 90.0 and g["cells"][1] is None
    assert t["up"] is False and t["up24"] == 100.0 and f == {"name": "Fresh", "up": True, "up24": None, "up72": None, "cells": [None] * sp.HOURS}
    assert doc["incidents"] == [{"name": "Germany-1", "from": NOW - 900, "to": NOW - 900 + 6 * 60 + 60, "min": 7}]
    assert doc["at"] == NOW and doc["hours"] == sp.HOURS and doc["start"] == start
    assert set(doc) == {"at", "hours", "start", "configs", "incidents"} and all(set(c) == {"name", "up", "up24", "up72", "cells"} for c in doc["configs"])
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
    assert w["wrote"][0][2] == sp.PAGE.read_bytes() and st.get("statuspage")["page_rev"] == sp.page_rev() != ""
    assert w["wrote"][1][2][:4] == b"wOF2" and w["wrote"][2][2][:4] == b"wOF2"          # the font of the page: the two files the panel itself ships
    text = w["wrote"][-1][2].decode()
    doc = json.loads(text[len("window.NK_STATUS="):-2])
    assert [c["name"] for c in doc["configs"]] == ["Germany-1"] and doc["configs"][0]["up24"] == round(100 * 112 / 120, 2)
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
    assert "const FLAG = {" in html and "🇩🇪" not in html                                         # the flags are drawn in the page (Windows has no flag emoji)
    assert len(base64.b64encode(html.encode())) < 150_000                                       # it fits the action that writes it
