"""The backup of the gaming DNS (1.69.406; the owner, 2026-12-24: "put a backup section for the gaming DNS too, and send it in the bot in that same L2TP backup section, separately - and do test it")."""
import copy
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from nikatel.config import get_settings
from nikatel.services import backup, telegram
from nikatel.services import gamedns as gd
from nikatel.services import settings as st

PW = "a-long-test-passphrase"
NOW = 1_800_000_000
HAND = {"id": 1, "name": "ali", "key": "key-of-ali-0001", "max": 2, "until": NOW + 99, "off": False, "ips": ["8.8.4.4"], "used": 50, "made": 11, "note": "n"}
BOT = {"id": 2, "name": "bot 5445 #7", "key": "key-of-the-bot-0002", "max": 1, "until": NOW + 50, "off": False, "ips": ["9.9.9.9"], "used": 5, "made": 12, "note": "", "bot_uid": "5445", "bot_sid": "7"}
DOC = {"on": True, "nodes": [], "names": ["game.example"], "direct": [], "customers": [HAND, BOT], "next_id": 9, "bot": True, "page_host": "dns.example.com", "limits": {"qps": 150}}


@pytest.fixture(autouse=True)
def _own_files(client, monkeypatch):
    s = get_settings()
    open_ = SimpleNamespace(data_dir=s.data_dir, read_only=False)
    monkeypatch.setattr(backup, "get_settings", lambda: open_)
    monkeypatch.setattr(gd, "get_settings", lambda: open_)

    def clean():
        for p in (backup.pass_file(), s.data_dir / "gdns_use.json", s.data_dir / "gdns_tls.json", *(s.data_dir.parent / "backups").glob("nikatel-*.tar.gz.enc")):
            p.unlink(missing_ok=True)

        gd._MEM.update(use=None, tls=(None, {}))

    clean()
    backup.set_passphrase(PW)
    st.put("gamedns", copy.deepcopy(DOC))
    yield
    st.put("gamedns", {"nodes": [], "customers": [], "names": [], "direct": [], "bot": False, "page_host": ""})
    clean()


def _telegram(monkeypatch, send=None):
    sent, topics = [], []
    monkeypatch.setattr(telegram, "ready", lambda: True)
    monkeypatch.setattr(telegram, "create_topic", lambda name: topics.append(name) or (77, ""))
    monkeypatch.setattr(backup, "send_file", send or (lambda name, data, caption="", thread_id=0: sent.append((name, thread_id, caption)) or (True, "sent")))
    return sent, topics


def _now():
    return gd.conf(st.get("gamedns"))


def test_what_goes_in_comes_back_after_everything_was_lost():
    gd._use()["1"] = {"b": {"20261224": 700}, "last": 9}
    gd._use_save()
    gd._tls_save({"host": "dns.example.com", "cert": "C", "key": "K", "account": "A", "not_after": int(time.time()) + 9999, "made": 1})
    blob = backup.encrypt(backup.make_gdns_archive(), PW)
    part, files = backup.read_archive(blob)
    assert part == "gdns" and set(files) == set(backup.GDNS_FILES) and json.loads(files["gdns-info.json"])["customers"] == 2
    assert b"key-of-ali" not in blob                                   # the file is encrypted: it holds the links and the key of the certificate

    st.put("gamedns", {"customers": [], "names": [], "page_host": "", "next_id": 1, "bot": False})
    (get_settings().data_dir / "gdns_use.json").unlink()
    (get_settings().data_dir / "gdns_tls.json").unlink()
    gd._MEM.update(use=None, tls=(None, {}))
    r = backup.restore_blob(blob)
    c = _now()
    assert r["part"] == "gdns" and r["added"] == 2 and r["cert"] is True and "2 put back" in r["message"] and "before-restore" in r["message"]
    assert c["customers"] == [HAND, BOT] and c["next_id"] == 9 and c["names"] == ["game.example"] and c["page_host"] == "dns.example.com"
    assert gd._use()["1"] == {"b": {"20261224": 700}, "last": 9} and gd._tls()["key"] == "K"
    assert backup.restore_blob(blob)["message"].startswith("nothing had to be put back") and len(_now()["customers"]) == 2          # the same again changes nothing


def test_missing_leaves_everybody_who_is_here_alone():
    c = {**gd.conf(copy.deepcopy(DOC)), "customers": [{**HAND, "id": 2, "made": 90, "key": "somebody-else-01", "ips": ["9.9.9.9"], "name": "new"}]}
    d = gd.merge_backup(c, DOC, "missing")
    assert d["added"] == 2 and d["removed"] == d["updated"] == 0 and d["ids"] == {"1": 1, "2": 9}
    assert [(x["id"], x["name"], x["ips"]) for x in c["customers"]] == [(2, "new", ["9.9.9.9"]), (1, "ali", ["8.8.4.4"]), (9, "bot 5445 #7", [])]          # a number and an address that are taken stay with who has them
    assert c["next_id"] == 10


def test_all_is_as_the_backup_but_cuts_nobody_off_and_leaves_the_bot_its_own():
    later = {**HAND, "id": 5, "key": "made-by-hand-later", "made": 80, "ips": []}
    sold = {**BOT, "id": 6, "bot_sid": "8", "key": "sold-later-by-the-bot", "ips": ["1.0.0.1"]}
    c = {**gd.conf(copy.deepcopy(DOC)), "names": ["other.example"], "next_id": 7, "limits": gd.limits_of({"qps": 999}),
         "customers": [{**HAND, "name": "renamed", "until": 1, "key": "a-new-link-of-ali", "ips": ["1.1.1.1"]}, {**BOT, "until": NOW + 5000, "ips": ["8.8.8.8"]}, later, sold]}
    d = gd.merge_backup(c, DOC, "all")
    assert (d["added"], d["updated"], d["removed"]) == (0, 1, 1)
    ali, bot, last = c["customers"]
    assert ali["name"] == "ali" and ali["key"] == HAND["key"] and ali["until"] == HAND["until"] and ali["ips"] == ["1.1.1.1"]          # his line of NOW, not an old one
    assert bot["until"] == NOW + 5000 and bot["ips"] == ["8.8.8.8"] and last["bot_sid"] == "8"
    assert c["names"] == ["game.example"] and c["limits"]["qps"] == 150 and c["next_id"] == 9


def test_the_nodes_are_never_touched_and_the_ones_that_are_gone_are_named():
    c = gd.conf({"nodes": [{"server_id": 1, "self": "8.8.8.8"}]})
    d = gd.merge_backup(c, {**DOC, "nodes": [{"server_id": 1, "self": "8.8.8.8"}, {"server_id": 2, "self": "8.8.4.4"}]}, "all")
    assert c["nodes"] == [{"server_id": 1, "self": "8.8.8.8"}] and d["nodes_gone"] == ["8.8.4.4"] and "add them on the tab Nodes: 8.8.4.4" in gd.restore_text(d)


def test_a_file_is_never_taken_at_its_word():
    assert gd.clean_customer({"id": 1}) is None and gd.clean_customer("x") is None and gd.clean_customer({"id": 0, "key": "abcdefgh1"}) is None and gd.clean_customer({"id": "x", "key": "abcdefgh1"}) is None
    x = gd.clean_customer({"id": 4, "key": "abcdefgh1", "max": 99, "ips": ["10.0.0.1", 5, "8.8.8.8"], "until": -4, "evil": 1, "bot_uid": "1; drop"})
    assert x == {"id": 4, "name": "customer 4", "key": "abcdefgh1", "max": 10, "until": 0, "off": False, "ips": ["8.8.8.8"], "used": 0, "made": 0, "note": ""}
    before = _now()

    with pytest.raises(ValueError):
        gd.restore({**DOC, "names": ["not a name"]}, {}, {}, "all")

    with pytest.raises(ValueError, match="not a gaming DNS backup"):
        gd.restore({**DOC, "nodes": 5}, {}, {}, "all")

    with pytest.raises(ValueError):
        gd.restore(DOC, {}, {}, "some")

    assert _now() == before          # refused as a whole
    assert gd.merge_use({}, {"1": {"b": {"x": 1, "20261224": -5}}, "9": {"b": {"20261224": 5}}}, {"1": 1}) is False


def test_its_files_go_to_the_topic_of_l2tp_each_as_a_message_of_its_own(monkeypatch):
    monkeypatch.setattr("nikatel.services.license.has", lambda f: True)
    sent, topics = _telegram(monkeypatch)
    st.put("backup", {"parts": {"l2tp": {"enabled": True, "topic": 13, "topic_name": "L2TP backups"}}})
    backup._scheduled_parts()
    assert topics == [] and len(sent) == 1 and sent[0][0].startswith("nikatel-gdns-") and sent[0][1] == 13 and "Gaming DNS" in sent[0][2]
    backup._scheduled_parts()
    assert len(sent) == 1 and backup.part_state("gdns")["sent"] is True          # once an hour

    st.put("backup", {"parts": {}})
    backup.run(send=True, part="gdns")
    assert topics == ["L2TP backups"] and sent[1][1] == 77 and backup.parts_conf()["l2tp"]["topic"] == 77 and backup.parts_conf()["gdns"]["topic"] == 0          # no topic yet: the shared one is made

    _telegram(monkeypatch, send=lambda name, data, caption="", thread_id=0: (False, "message thread not found"))
    backup.run(send=True, part="gdns")
    assert backup.parts_conf()["l2tp"]["topic"] == 0          # deleted in Telegram: forgotten, the next file makes a new one
    st.put("backup", {"parts": {}})


def test_the_schedule_the_api_and_the_page(client, monkeypatch):
    assert set(backup.run(send=False, auto="global")["parts"]) == {"panel", "bot"} and backup.part_ready("gdns")
    p = client.get("/api/settings/backup").json()["parts"]["gdns"]
    assert p["every_minutes"] == 60 and p["send"] is True and p["ready"] is True and p["label"] == "Gaming DNS"
    r = client.post("/api/backup/now?part=gdns&send=false").json()
    assert r["ok"] and r["file"].startswith("nikatel-gdns-") and backup.part_of(r["file"]) == "gdns"
    st.put("gamedns", {"customers": [BOT]})
    x = client.post("/api/backup/restore", json={"file": r["file"]}).json()
    assert x["added"] == 1 and x["part"] == "gdns" and len(_now()["customers"]) == 2
    st.put("gamedns", {"customers": [], "nodes": []})
    assert not backup.part_ready("gdns")          # nothing sold, no node: no file every hour
    js = (Path(gd.__file__).parents[1] / "web" / "gamedns.js").read_text(encoding="utf-8")
    assert '["backup", "Backup"]' in js and "backup: gdBackup" in js and "/api/backup/now?part=gdns" in js and "X-Backup-Mode" in js
