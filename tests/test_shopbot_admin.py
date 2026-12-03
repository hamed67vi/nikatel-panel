"""The shop's administration from the panel: every statement it builds must pass the reviewed scripts' regexes,
text must travel as base64, and the bot's own rules (wallet on approve, one state change only) must hold."""
import base64
import json
import re
from pathlib import Path

import pytest

from nikatel import ssh
from nikatel.services import shopbot
from nikatel.services import shopbot_admin as adm

READ_RE = ssh.SCRIPTS["bot_query"][1]["SQL"]
WRITE_RE = ssh.ACTIONS["bot_sql"][1]["SQL"]


class FakeDb:
    """Answers reads from a small script and records writes; both checked against the real regexes."""

    def __init__(self, answers=None):
        self.answers, self.writes, self.tg = answers or {}, [], []
        self.credits = []          # (the wallet credits that a combined UPDATE made)
        self.pays, self.before_write = {}, None          # a payment table that a settlement's UPDATE really changes (the panel reads the row back); before_write = what another writer does just before the next write

    def query(self, sql):
        assert re.match(READ_RE, shopbot._q(sql)), sql
        one = re.fullmatch(r"SELECT \* FROM pays WHERE id = (\d+)", sql)
        if one and one.group(1) in self.pays:
            return [dict(self.pays[one.group(1)])]
        for needle, rows in self.answers.items():
            if needle in sql:
                return rows() if callable(rows) else rows
        return []

    def write(self, sql):
        assert re.match(WRITE_RE, shopbot._q(sql)), sql
        if self.before_write:
            other, self.before_write = self.before_write, None
            other()
        self.writes.append(sql)
        both = re.fullmatch(r'UPDATE pays p, users u SET p\.state = "(\w+)", p\.approved_by = (\d+), u\.wallet = COALESCE\(u\.wallet, 0\) \+ (-?\d+) WHERE p\.id = (\d+) AND p\.state NOT IN \(([^)]*)\) AND u\.userid = "(-?\d+)"', sql)
        if both:          # (the approval and the wallet credit are ONE statement: both change or neither)
            row = self.pays.get(both.group(4))
            if row is not None and row["state"] not in re.findall(r'"(\w+)"', both.group(5)):
                row["state"], row["approved_by"] = both.group(1), both.group(2)
                self.credits.append((both.group(6), int(both.group(3))))
            return "DONE\n"
        m = re.fullmatch(r'UPDATE pays SET state = "(\w+)"(?:, approved_by = (\d+))? WHERE id = (\d+)(?: AND state NOT IN \(([^)]*)\))?', sql)
        row = self.pays.get(m.group(3)) if m else None
        if row is not None and row["state"] not in re.findall(r'"(\w+)"', m.group(4) or ""):          # (the WHERE of MySQL: a row in a listed state is left alone)
            row["state"] = m.group(1)
            if m.group(2) is not None:
                row["approved_by"] = m.group(2)
        return "DONE\n"

    def telegram(self, method, body):
        self.tg.append((method, body))
        return {"ok": True}


@pytest.fixture
def db(monkeypatch):
    f = FakeDb()
    monkeypatch.setattr(adm, "read", f.query)
    monkeypatch.setattr(adm, "write", f.write)
    monkeypatch.setattr(adm, "_tg", f.telegram)
    monkeypatch.setattr(adm, "_event", lambda *a, **k: None)
    return f


def b64_of(text):
    return base64.b64encode(text.encode()).decode()


def test_literals_never_contain_what_the_scripts_refuse():
    assert adm.lit(None) == "NULL" and adm.lit(5) == "5" and adm.lit(True) == "1"
    t = "سلام؛ it's `x` \\ \"q\"\nline"
    assert adm.lit(t) == 'FROM_BASE64("' + b64_of(t) + '")'
    assert re.match(WRITE_RE, shopbot._q(f"UPDATE t SET a = {adm.lit(t)} WHERE id = 1"))
    with pytest.raises(ValueError):
        adm.ident("users; DROP")


def test_approve_adds_the_price_to_the_wallet_once_and_tells_both_sides(db):
    pay = {"id": "7", "hash_id": "abc", "user_id": "555", "price": "250000", "state": "pending", "chat_id": "100", "message_id": "9", "admins_messages": json.dumps([{"chat_id": "101", "message_id": "10"}])}
    db.pays["7"] = pay
    db.answers = {"COALESCE(wallet, 0) AS w": [{"w": "1000"}]}
    r = adm.pay_approve(7, admin_id=42)
    assert r["state"] == "approved" and r["wallet"] == 251000
    assert any(w.startswith('UPDATE pays p, users u SET p.state = "approved", p.approved_by = 42, u.wallet = COALESCE(u.wallet, 0) + 250000 WHERE p.id = 7 AND p.state NOT IN (') for w in db.writes)          # (the write itself refuses a receipt that is settled already, and it carries the wallet credit)
    assert db.credits == [("555", 250000)] and not any(w.startswith("UPDATE users") for w in db.writes)          # (one statement does both)
    methods = [m for m, _ in db.tg]
    assert methods.count("editMessageReplyMarkup") == 2 and "sendMessage" in methods         # the admin messages are settled, the user is told
    assert db.tg[-1][1]["chat_id"] == "555" and "250,000" in db.tg[-1][1]["text"]

    pay["state"] = "approved"
    with pytest.raises(ValueError):          # never twice
        adm.pay_approve(7)


def test_decline_tells_the_user_the_reason(db):
    db.pays["3"] = {"id": "3", "hash_id": "h", "user_id": "9", "price": "5", "state": "pending", "chat_id": "", "message_id": "", "admins_messages": ""}
    adm.pay_decline(3, "the receipt is not readable")
    assert any('SET state = "declined" WHERE id = 3 AND state NOT IN ("approved", "declined", "paid", "auto_cart_approved", "processing")' in w for w in db.writes)
    assert db.pays["3"]["state"] == "declined"
    assert db.tg[-1][0] == "sendMessage" and "the receipt is not readable" in db.tg[-1][1]["text"]


def test_plans_categories_and_servers_are_written_with_base64_text(db):
    db.answers = {"FROM server_plans ORDER BY id DESC": [{"id": "12"}], "FROM server_categories ORDER BY id DESC": [{"id": "3"}], "FROM server_info ORDER BY id DESC": [{"id": "4"}],
                  "COUNT(*) AS n FROM server_plans WHERE catid": [{"n": "0"}], "COUNT(*) AS n FROM server_categories WHERE parent": [{"n": "0"}], "COUNT(*) AS n FROM orders_list WHERE server_id": [{"n": "0"}]}
    assert adm.plan_save(None, {"title": "پلن ۳۰ روزه", "days": 30, "volume": 50, "price": 120000, "catid": 1, "server_id": 2, "bogus": "x"}) == 12
    ins = db.writes[-1]
    assert ins.startswith("INSERT INTO server_plans (") and adm.lit("پلن ۳۰ روزه") in ins and "bogus" not in ins and "active" in ins
    adm.plan_save(12, {"price": "150000", "active": 0})
    assert "UPDATE server_plans SET price = 150000, active = 0 WHERE id = 12" in db.writes[-1]
    with pytest.raises(ValueError):
        adm.plan_save(12, {"bogus": 1})

    assert adm.category_save(None, "Europe", 0, 1) == 3
    assert adm.server_save(None, {"title": "DE panel", "ucount": 500}, {"type": "pasarguard", "panel_url": "https://p.example:8000", "username": "admin", "password": "s3cr\"et"}) == 4
    assert any("INSERT INTO server_config (id, type, panel_url, username, password" in w and adm.lit('s3cr"et') in w for w in db.writes)
    adm.server_save(4, {"ucount": 900}, {"password": ""})         # an empty password keeps the old one
    assert "UPDATE server_info SET ucount = 900 WHERE id = 4" in db.writes[-1] and not any("UPDATE server_config SET password" in w for w in db.writes)
    with pytest.raises(ValueError):
        adm.server_save(None, {"title": "x"}, {"type": "unknown"})
    adm.discount_active(5, False)
    assert db.writes[-1] == "UPDATE discounts SET is_active = 0 WHERE id = 5"
    adm.category_delete(3)
    db.answers["COUNT(*) AS n FROM server_categories WHERE parent"] = [{"n": "2"}]
    with pytest.raises(ValueError, match="sub-categories"):
        adm.category_delete(3)      # a category with categories inside it is not deleted
    adm.server_delete(4)
    assert db.writes[-1] == "DELETE FROM server_info WHERE id = 4"


def test_discounts_gifts_broadcasts(db):
    db.answers = {"FROM discounts ORDER BY id DESC": [{"id": "5"}], "FROM gift_codes ORDER BY id DESC": [{"id": "6"}], "FROM send_list ORDER BY id DESC": [{"id": "8"}]}
    assert adm.discount_save(None, {"hash_id": "OFF-20!", "type": "percent", "amount": 20, "days": 7, "audience_type": "buyers", "target_type": "all", "can_use": 2}) == 5
    assert 'INSERT INTO discounts (hash_id, type, amount' in db.writes[-1] and adm.lit("OFF-20") in db.writes[-1]
    with pytest.raises(ValueError):
        adm.discount_save(None, {"hash_id": "X", "type": "percent", "amount": 150})
    with pytest.raises(ValueError):
        adm.discount_save(None, {"hash_id": "X", "audience_type": "martians"})

    assert adm.gift_save("WELCOME", 50000, 10, 30, "spring") == 6
    assert "INSERT INTO gift_codes (code, amount, max_uses, used, used_by, expires, created, note)" in db.writes[-1] and ", 50000, 10, 0, \"[]\"," in db.writes[-1]
    with pytest.raises(ValueError):
        adm.gift_save("X", 0)
    future = int(__import__("time").time()) + 5 * 86400
    adm.gift_save("EXACT", 1000, 1, 0, "", future)      # an exact expiry moment is kept as it is
    assert f", {future}, " in db.writes[-1]
    with pytest.raises(ValueError, match="future"):
        adm.gift_save("PAST", 1000, 1, 0, "", 1000000000)
    adm.discount_save(None, {"hash_id": "EXACT", "type": "percent", "amount": 10, "expire_at": future})
    assert f", {future}, " in db.writes[-1]

    assert adm.broadcast_create("Hi", "سلام به همه 👋\nخط دوم", "agents") == 8
    assert db.writes[-1].startswith('INSERT INTO send_list (type, title, text, target_group, state, created_at) VALUES ("text",') and ", 1, " in db.writes[-1]
    with pytest.raises(ValueError):
        adm.broadcast_create("t", "x", "everyone")
    adm.broadcast_cancel(8)
    assert "UPDATE send_list SET state = 4 WHERE id = 8" in db.writes[-1]


def test_tickets_reply_writes_and_sends(db):
    db.answers = {"FROM chats WHERE id = 2": [{"id": "2", "user_id": "77", "title": "cannot connect"}]}
    r = adm.ticket_reply(2, "try the other location")
    assert r["sent"] and 'VALUES (2, ' in db.writes[-1] and '"ADMIN"' in db.writes[-1]
    assert db.tg[-1][1]["chat_id"] == "77" and "try the other location" in db.tg[-1][1]["text"]
    adm.ticket_close(2)
    assert "UPDATE chats SET state = 2 WHERE id = 2" in db.writes[-1]


def test_settings_documents_go_as_one_base64_json(db):
    db.answers = {'type = "BOT_STATES"': [{"id": "1", "value": json.dumps({"sellState": "on", "weird": "x"})}], 'type = "PAYMENT_KEYS"': []}
    d = adm.states_structured()
    assert d["groups"][0]["title"] == "Sales" and {i["key"]: i["value"] for i in d["groups"][0]["items"]}["sellState"] == "on" and d["other"] == {"weird": "x"}
    adm.states_set({"sellState": "off", "supportID": "@help"})
    doc = json.loads(base64.b64decode(re.search(r'FROM_BASE64\("([^"]+)"\)', db.writes[-1]).group(1)))
    assert doc["sellState"] == "off" and doc["supportID"] == "@help" and doc["weird"] == "x" and db.writes[-1].startswith("UPDATE setting SET value")
    with pytest.raises(ValueError):
        adm.states_set({"bad key": "1"})
    adm.payment_keys_set({"bankAccount": "6037 9977 1234 5678", "holderName": "H. Vi", "zarinpal": ""})
    assert db.writes[-1].startswith('INSERT INTO setting (type, value) VALUES ("PAYMENT_KEYS"')
    with pytest.raises(ValueError):
        adm.payment_keys_set({"paypal": "x"})


def test_texts_are_read_from_php_and_overrides_written_as_json(monkeypatch):
    calls = []
    defaults = {"texts": {"banned": "❌ شما مسدود شدید.", "hello": "hi"}, "buttons": {"cancel": "لغو"}}

    def fake_script(node, name, params=None, timeout=40):
        assert name == "bot_texts"
        return "DEFAULTS " + json.dumps(defaults, ensure_ascii=False) + "\nTEXT_OVERRIDES {\"hello\": \"salam\"}\nBUTTON_OVERRIDES {}\nHOOKED 0\n"

    def fake_action(node, name, params=None, timeout=90):
        calls.append((name, dict(params or {})))
        return "WROTE\n"

    monkeypatch.setattr(adm, "run_script", fake_script)
    monkeypatch.setattr(adm, "run_action", fake_action)
    monkeypatch.setattr(adm, "_event", lambda *a, **k: None)
    monkeypatch.setattr(shopbot, "conf", lambda: {"host": "9.9.9.9", "dir": "/var/www/nikabot", "env": "/opt/nikabot/db.env", "ssh_user": "root", "ssh_port": 22})
    d = adm.texts()
    assert d["texts"]["hello"] == "hi" and d["text_overrides"] == {"hello": "salam"} and d["hooked"] is False
    r = adm.texts_set("text", {"banned": "⛔ مسدود", "hello": ""})
    assert r["overrides"] == {"banned": "⛔ مسدود"}                    # an empty value removes an override
    put = next(c for c in calls if c[0] == "bot_put_json")
    assert put[1]["PATH"] == "/var/www/nikabot/settings/text_overrides.json" and json.loads(base64.b64decode(put[1]["B64"])) == {"banned": "⛔ مسدود"}
    assert any(c[0] == "bot_texts_hook" for c in calls)                 # the bot was not reading the file yet: it is now
    with pytest.raises(ValueError):
        adm.texts_set("text", {"nope": "x"})


def test_admin_api_routes(client, monkeypatch, db):
    client.put("/api/settings/shopbot", json={"host": "9.9.9.9"})
    pay = {"id": "1", "hash_id": "h", "user_id": "5", "price": "1000", "state": "pending", "chat_id": "", "message_id": "", "admins_messages": ""}
    db.answers = {"SELECT p.id, p.hash_id": lambda: [{"id": "1", "user_id": "5", "name": "A", "price": "1000", "state": "pending"}], "COUNT(*) AS n FROM pays": [{"n": "1"}], "GROUP BY p.state": [{"state": "pending", "c": "1"}, {"state": "approved", "c": "4"}, {"state": "have_sent", "c": "2"}],
                  "COALESCE(wallet, 0) AS w": [{"w": "0"}], "FROM needed_sofwares ORDER BY id DESC": [{"id": "2"}]}
    db.pays["1"] = pay
    r = client.get("/api/shopbot/pays?state=pending").json()
    assert r["counts"] == {"confirm": 2, "pending": 1, "approved": 4, "declined": 0, "all": 7} and r["per"] == 40
    assert client.get("/api/shopbot/pays?state=pending&limit=9").json()["per"] == 9 and client.get("/api/shopbot/pays?limit=1").json()["per"] == 5
    assert r["total"] == 1 and r["rows"][0]["name"] == "A"
    assert client.post("/api/shopbot/pays/1/approve").json()["wallet"] == 1000
    pay["state"] = "approved"
    assert client.post("/api/shopbot/pays/1/decline", json={"reason": "x"}).status_code == 400           # settled once, never again
    assert client.post("/api/shopbot/apps", json={"title": "v2rayNG", "link": "https://example.com/app"}).status_code == 201
    assert client.post("/api/shopbot/apps", json={"title": "x", "link": "ftp://nope"}).status_code == 400
    assert client.post("/api/shopbot/broadcasts", json={"text": "hi", "group": "nobody"}).status_code == 400
    monkeypatch.setattr(adm, "run_script", lambda node, name, params=None, timeout=40: "BACKUP manual-20261010-120000.sql.gz 2048\n")
    b = client.get("/api/shopbot/backups").json()["backups"]
    assert b[0]["name"] == "manual-20261010-120000.sql.gz" and b[0]["size"] == 2048 and b[0]["at"] > 0


def test_miniapp_status_compares_the_bot_server_with_the_repository(monkeypatch):
    local = {n: adm._fingerprint((adm.miniapp_dir() / n).read_bytes()) for n in adm.MINIAPP_FILES}
    assert len(local) == 4 and adm._version_in((adm.miniapp_dir() / "index.html").read_text(encoding="utf-8"))    # the repository ships the four files
    out = "\n".join(f"FILE {n} 1000 {h}" for n, h in local.items()) + "\nVERSION 2.0.0\nPHP_OK\nURL https://shop.example/bot/\n"
    st = adm.parse_miniapp_info(out, local)
    assert st["installed"] and st["up_to_date"] and st["php_ok"] and st["url"] == "https://shop.example/bot/app/" and st["version"] == "2.0.0"
    st = adm.parse_miniapp_info("FILE api.php 900 0000000000000000\nMISSING app.css\nPHP_BAD\nERRORS 3 miniapp buy: panel refused\n", local)
    assert st["installed"] and not st["up_to_date"] and st["php_ok"] is False and st["errors"] == 3 and "panel refused" in st["last_error"]
    assert [f["current"] for f in st["files"]] == [False, False]
    assert not adm.parse_miniapp_info("NOT_INSTALLED\n", local)["installed"]


def test_miniapp_deploy_sends_every_file_through_the_reviewed_action(monkeypatch, db):
    calls = []

    def fake_action(node, name, params=None, timeout=90):
        calls.append((name, dict(params or {})))
        return f"WROTE {params['PATH']} 1\n"

    monkeypatch.setattr(adm, "run_action", fake_action)
    monkeypatch.setattr(adm, "run_script", lambda node, name, params=None, timeout=40: "FILE api.php 1 x\nVERSION 2.0.0\nPHP_OK\n")
    monkeypatch.setattr(shopbot, "conf", lambda: {"host": "9.9.9.9", "dir": "/var/www/mybot", "env": "/opt/mybot/db.env", "ssh_user": "root", "ssh_port": 22})
    st = adm.miniapp_deploy()
    rules = ssh.ACTIONS["bot_miniapp_put"][1]
    assert [c[0] for c in calls] == ["bot_miniapp_put"] * 4
    for _, p in calls:
        assert re.match(rules["PATH"], p["PATH"]) and re.match(rules["B64"], p["B64"]), p["PATH"]
        name = p["PATH"].rsplit("/", 1)[1]
        assert base64.b64decode(p["B64"]) == (adm.miniapp_dir() / name).read_bytes()
    assert st["installed"] and st["version"] == "2.0.0"


def test_orders_take_a_page_size_and_report_their_counts(client, db):
    db.answers = {"SELECT o.id": lambda: [{"id": "5", "userid": "1", "status": "1"}], "COUNT(*) AS n FROM orders_list": [{"n": "1"}], "GROUP BY o.status": [{"status": "1", "c": "7"}, {"status": "0", "c": "3"}]}
    r = client.get("/api/shopbot/orders?limit=12").json()
    assert r["per"] == 12 and r["counts"] == {"all": 10, "active": 7} and r["rows"][0]["id"] == "5"
    assert client.get("/api/shopbot/orders").json()["per"] == adm.PAGE


def test_plan_inbounds_are_given_to_the_accounts_already_bought(db, monkeypatch):
    import time as _t

    from nikatel.services import panels

    db.answers = {"FROM server_plans WHERE id = 5": [{"server_id": "3", "custom_sni": json.dumps({"inbounds": {"vless": ["VLESS TCP"]}})}],
                  "FROM orders_list WHERE fileid = 5 AND status = 1": [{"remark": "u-1"}, {"remark": "u-2"}, {"remark": "u-bad"}]}
    seen = []

    def fake_update(c, name, change):
        seen.append((name, change))

        if name == "u-bad":
            raise panels.PanelError("user not found")

    monkeypatch.setattr("nikatel.config.get_settings", lambda: type("S", (), {"read_only": False})())      # the test settings are read-only
    monkeypatch.setattr(adm, "_managed_panel", lambda sid: 9)
    monkeypatch.setattr(panels, "cred_for", lambda pid: {"id": pid})
    monkeypatch.setattr(panels, "user_update", fake_update)
    monkeypatch.setattr(adm, "emit", lambda *a, **k: None)
    monkeypatch.setattr(adm, "session", lambda: __import__("contextlib").nullcontext(None))
    r = adm.plan_apply_start(5)
    assert r["total"] == 3

    for _ in range(100):
        j = adm.job(r["job"])

        if j["finished"]:
            break

        _t.sleep(0.05)

    assert j["done"] == 2 and j["failed"] == 1 and ("u-1", {"inbounds": {"vless": ["VLESS TCP"]}}) in seen
    monkeypatch.setattr(adm, "_managed_panel", lambda sid: None)
    with pytest.raises(ValueError, match="Users"):
        adm.plan_apply_start(5)


def test_only_an_open_wallet_top_up_can_be_approved_or_declined(db):
    """a purchase paid from the wallet (the Mini App and the bot write BUY_SUB / RENEW_ACCOUNT / INCREASE_VOLUME_<order>_<id> in state paid_with_wallet) has nothing to approve - approving it added its price to the wallet;
    a top-up the bot already settled (paid, auto_cart_approved) was credited once and must not be credited again (the owner, 2026-10-23: payments must agree between the bot, the Mini App and the panel)"""
    base = {"id": "5", "hash_id": "h", "user_id": "555", "price": "130000", "chat_id": "", "message_id": "", "admins_messages": ""}
    for typ, state in (("BUY_SUB", "paid_with_wallet"), ("RENEW_ACCOUNT", "paid_with_wallet"), ("INCREASE_VOLUME_12_3", "paid_with_wallet"), ("INCREASE_WALLET", "paid"), ("INCREASE_WALLET", "auto_cart_approved"), ("INCREASE_WALLET", "processing"),
                       ("INCREASE_WALLET", "approved"), ("INCREASE_WALLET", "declined")):
        db.answers = {"FROM pays WHERE id = 5": [dict(base, type=typ, state=state)], "COALESCE(wallet, 0) AS w": [{"w": "1000"}]}
        with pytest.raises(ValueError):
            adm.pay_approve(5)
        with pytest.raises(ValueError):
            adm.pay_decline(5, "no")
    assert db.writes == [] and db.tg == []          # nothing was written, nobody was told
    for state in ("pending", "have_sent", "expired_have_sent"):
        db.pays = {"5": dict(base, type="INCREASE_WALLET", state=state)}
        db.answers = {"COALESCE(wallet, 0) AS w": [{"w": "1000"}]}
        assert adm.pay_approve(5)["wallet"] == 131000          # a card receipt (and, by hand, an expired one) is approved as before
        assert db.pays["5"]["state"] == "approved"

    for state in ("pending", "have_sent"):
        db.pays = {"5": dict(base, type="INCREASE_WALLET", state=state)}
        assert adm.pay_decline(5, "no")["state"] == "declined" and db.pays["5"]["state"] == "declined"


def test_the_bot_busy_with_a_receipt_is_told_to_the_admin(db):
    db.pays = {"5": {"id": "5", "hash_id": "h", "user_id": "555", "price": "1", "type": "INCREASE_WALLET", "state": "processing", "chat_id": "", "message_id": "", "admins_messages": ""}}
    for call in (lambda: adm.pay_approve(5), lambda: adm.pay_decline(5, "no")):
        with pytest.raises(ValueError, match="handling this payment"):
            call()


_RACES = [(action, state) for action in ("approve", "decline") for state in ("auto_cart_approved", "processing", "approved", "declined") if (action, state) != ("decline", "declined")]          # (a decline that meets another decline leaves the state it wrote itself and credits nobody: the customer may be told twice, that is all)


@pytest.mark.parametrize("action, other_state", _RACES)
def test_a_receipt_settled_between_the_read_and_the_write_is_not_settled_again(db, action, other_state):
    """the bot's job (processing / auto_cart_approved) or another admin's button (approved / declined) takes the receipt after the panel read it as have_sent: the panel's UPDATE must leave it alone,
    and nothing after it - the wallet credit, the messages to the admins and to the customer - may run (the wallet would be credited twice, or a declined receipt would be paid)"""
    db.pays["5"] = {"id": "5", "hash_id": "h", "user_id": "555", "price": "130000", "type": "INCREASE_WALLET", "state": "have_sent", "approved_by": "0", "chat_id": "100", "message_id": "9", "admins_messages": ""}
    db.answers = {"COALESCE(wallet, 0) AS w": [{"w": "1000"}]}

    def other_writer():
        db.pays["5"].update(state=other_state, approved_by="7663110028")

    db.before_write = other_writer
    with pytest.raises(ValueError, match="settled by someone else"):
        if action == "approve":
            adm.pay_approve(5)
        else:
            adm.pay_decline(5, "no")
    assert db.pays["5"]["state"] == other_state          # the other writer's state stands
    assert not any(w.startswith("UPDATE users") for w in db.writes) and db.tg == []


def test_an_approval_by_another_admin_in_the_same_second_does_not_credit_twice(db):
    """the other admin's approval leaves the same state the panel writes: the admin id read back tells whose approval it is"""
    db.pays["5"] = {"id": "5", "hash_id": "h", "user_id": "555", "price": "130000", "type": "INCREASE_WALLET", "state": "have_sent", "approved_by": "0", "chat_id": "", "message_id": "", "admins_messages": ""}
    db.answers = {"COALESCE(wallet, 0) AS w": [{"w": "1000"}]}
    db.before_write = lambda: db.pays["5"].update(state="approved", approved_by="7663110028")
    with pytest.raises(ValueError, match="settled by someone else"):
        adm.pay_approve(5, admin_id=42)
    assert not any(w.startswith("UPDATE users") for w in db.writes) and db.tg == []


def test_the_auto_accept_numbers_are_checked_before_anything_is_written(db):
    db.answers = {'type = "BOT_STATES"': [{"id": "1", "value": json.dumps({"cartToCartAutoAcceptState": "off"})}]}
    for k, bad in (("cartToCartAutoAcceptType", "3"), ("cartToCartAutoAcceptType", "-1"), ("cartToCartAutoAcceptType", ""), ("cartToCartAutoAcceptType", "customers"), ("cartToCartAutoAcceptType", "1.0"),
                   ("cartToCartAutoAcceptTime", "0"), ("cartToCartAutoAcceptTime", "-5"), ("cartToCartAutoAcceptTime", "ten"), ("cartToCartAutoAcceptTime", "1.5"), ("cartToCartAutoAcceptTime", ""),
                   ("cartToCartAutoAcceptMaxHours", "0"), ("cartToCartAutoAcceptMaxHours", ""), ("cartToCartAutoAcceptMaxHours", "-1"), ("cartToCartAutoAcceptMaxHours", "٣")):          # (an Arabic-Indic 3: PHP reads it as 0)
        with pytest.raises(ValueError):
            adm.states_set({"supportID": "@help", k: bad})
    for k, bad in (("aiReceiptState", ""), ("aiReceiptState", "yes"), ("aiReceiptState", "1"), ("aiReceiptState", "advice"),
                   ("aiReceiptNewMaxToman", "0"), ("aiReceiptNewMaxToman", "-1"), ("aiReceiptNewMaxToman", "1m"), ("aiReceiptNewMaxToman", ""), ("aiReceiptNewMaxToman", "1000000000001"),
                   ("aiReceiptMinConf", "0"), ("aiReceiptMinConf", "101"), ("aiReceiptMinConf", "80%"), ("aiReceiptMinConf", ""), ("aiReceiptMinConf", "-5"),
                   ("aiReceiptDailyMax", "0"), ("aiReceiptDailyMax", "-300"), ("aiReceiptDailyMax", "many"), ("aiReceiptDailyMax", "")):
        with pytest.raises(ValueError):
            adm.states_set({"supportID": "@help", k: bad})
    assert db.writes == []          # (the good key beside the bad one is not written either)

    for k, good in (("cartToCartAutoAcceptType", "0"), ("cartToCartAutoAcceptType", "1"), ("cartToCartAutoAcceptType", "2"), ("cartToCartAutoAcceptTime", "1"), ("cartToCartAutoAcceptMaxHours", "1"),
                    ("aiReceiptState", "off"), ("aiReceiptState", "advise"), ("aiReceiptState", "on"), ("aiReceiptMinConf", "1"), ("aiReceiptMinConf", "100"), ("aiReceiptNewMaxToman", "1"), ("aiReceiptDailyMax", "1")):
        adm.states_set({k: good})
    adm.states_set({"cartToCartAutoAcceptType": " 2 ", "cartToCartAutoAcceptTime": " 10 ", "cartToCartAutoAcceptMaxHours": "24",
                    "aiReceiptState": " Advise ", "aiReceiptNewMaxToman": "1000000", "aiReceiptMinConf": "80", "aiReceiptDailyMax": "300"})
    doc = json.loads(base64.b64decode(re.search(r'FROM_BASE64\("([^"]+)"\)', db.writes[-1]).group(1)))
    assert (doc["cartToCartAutoAcceptType"], doc["cartToCartAutoAcceptTime"], doc["cartToCartAutoAcceptMaxHours"]) == ("2", "10", "24")
    assert (doc["aiReceiptState"], doc["aiReceiptNewMaxToman"], doc["aiReceiptMinConf"], doc["aiReceiptDailyMax"]) == ("advise", "1000000", "80", "300") and len(db.writes) == 13


def test_the_wallet_and_payment_switches_name_what_the_receipt_job_reads():
    items = {k: (label, kind, hint) for title, group in adm.STATE_GROUPS if title == "Wallet and payment" for k, label, kind, hint in group}
    assert items["cartToCartAutoAcceptType"][2] == "0 = agents only, 1 = customers only, 2 = everybody"
    assert items["cartToCartAutoAcceptTime"][2] == "minutes after the job first sees the receipt (default 10)"
    assert items["cartToCartAutoAcceptMaxHours"] == ("Auto-accept: newest receipts only (hours)", "number", "older receipts are never accepted by the job (default 24)")
    keys = list(items)
    assert keys.index("cartToCartAutoAcceptMaxHours") == keys.index("cartToCartAutoAcceptTime") + 1
    assert items["aiReceiptState"] == ("AI receipt check", "text", "off / advise / on: advise = the AI only comments on each new receipt for the admins, on = it also gates the automatic approval (needs the Claude key on the bot server)")
    assert items["aiReceiptNewMaxToman"] == ("AI: biggest receipt of a new customer accepted automatically (Toman)", "number", "default 1000000")
    assert items["aiReceiptMinConf"] == ("AI: least confidence for automatic approval (%)", "number", "default 80, new customers 90")
    assert items["aiReceiptDailyMax"] == ("AI: checks per day (cost guard)", "number", "default 300")
    assert keys[keys.index("aiReceiptState"):keys.index("aiReceiptState") + 4] == ["aiReceiptState", "aiReceiptNewMaxToman", "aiReceiptMinConf", "aiReceiptDailyMax"]          # (the three numbers right after the switch)
    job = next(j for j in shopbot.CRON_JOBS if j["key"] == "rewardReport")
    assert "cartToCartAutoAcceptMaxHours" in job["descr"] and "cartToCartAutoAcceptMaxHours" in job["settings"]
    assert set(job["settings"]) <= {k for _, g in adm.STATE_GROUPS for k, *_ in g}          # (the jobs box draws a cell for each key it finds in the settings groups)
    assert '"cartToCartAutoAcceptState", "aiReceiptState", "zarinpal"' in (Path(__file__).resolve().parent.parent / "nikatel" / "web" / "app.js").read_text(encoding="utf-8")          # (the switch shows in the main part of the settings page)

