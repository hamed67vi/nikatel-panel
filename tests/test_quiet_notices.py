"""«Only what needs me» (1.69.429). The owner, 2026-12-29, a picture of the alerts chat full of "Far standby: … is cut … its users are carried on …" / "… are on their own tunnel again": "these messages are not
clear at all, there are far too many … I want only what I must act on - like changing an IP, or a server that goes off - in short messages, in Persian, like «the server went off»".

While the switch of the Telegram box is on (the default) a job's message reaches Telegram only when the thing needs the owner, as one short Persian line; the whole English text stays in the Log. No test talks to
Telegram: the senders are replaced."""
from pathlib import Path

import pytest

from nikatel.api import alerts as api_alerts
from nikatel.db import session
from nikatel.models import Config, Event, Server, Tunnel
from nikatel.services import (
    alerts,
    failover,
    farstandby,
    needfa,
    outbound,
    speedcap,
    telegram,
)
from nikatel.services import settings as st

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "123456789:" + "E" * 35
CHAT = "-1001234567890"


@pytest.fixture
def sent(monkeypatch):
    out = []

    def fake(text, require_enabled=True):
        out.append(text)
        return True, "sent"

    monkeypatch.setattr(alerts, "send_text", fake)
    monkeypatch.setattr(telegram, "send_text", fake)
    monkeypatch.setitem(st.DEFAULTS["alerts"], "down_seconds_by_kind", {})          # (the times each kind waits are another test's: tests/test_alert_kind_confirm.py)
    alerts._OUTBOX.clear()
    alerts._NEXT_TRY["at"] = 0.0
    telegram._SAID.clear()
    yield out
    alerts._OUTBOX.clear()
    telegram._SAID.clear()


def _world(n):
    with session() as db:
        ir, fo = Server(name=f"ir-q{n}", host=f"203.0.113.{n}", role="iran", online=True), Server(name=f"fo-q{n}", host=f"198.51.100.{n}", role="foreign", online=True)
        db.add_all([ir, fo])
        db.flush()
        db.add(Tunnel(name=f"t-q{n}", type="backhaul", transport="tcpmux", iran_server_id=ir.id, foreign_server_id=fo.id, state="up", enabled=True, forwarded_ports=[8075]))
        db.add(Config(name=f"cfg-q{n}", status="up", status_since=1, meta={"address": f"192.0.2.{n}"}))
        return {"ir": ir.id, "fo": fo.id}


def _looks(*times):
    for t in times:
        alerts.run(now=t)


# ------------------------------------------------------------------ the switch
def test_the_switch_is_on_until_it_is_switched_off_and_a_save_that_does_not_know_it_keeps_it():
    assert telegram.quiet() is True and st.get("telegram")["quiet"] is True

    r = api_alerts.telegram_put(api_alerts.TelegramIn(enabled=True, token=TOKEN, chat_id=CHAT, quiet=False))
    assert r["quiet"] is False and telegram.quiet() is False

    api_alerts.telegram_put(api_alerts.TelegramIn(enabled=True, token="", chat_id=CHAT))          # (a screen that does not send the field)
    assert telegram.quiet() is False and st.get("telegram")["token"] == TOKEN

    assert api_alerts.telegram_put(api_alerts.TelegramIn(enabled=True, token="", chat_id=CHAT, quiet=True))["quiet"] is True and api_alerts.telegram_get()["quiet"] is True


def test_the_box_of_the_settings_page_has_the_switch_and_its_persian_name():
    app = (ROOT / "nikatel" / "web" / "app.js").read_text(encoding="utf-8")
    assert "<span>Only what needs me (short, Persian)</span>" in app and """pgSw(tg.quiet !== false, "", 'name="quiet"')""" in app and 'formJson(e, ["thread_id"], ["enabled", "quiet"])' in app
    assert '"Only what needs me (short, Persian)": "فقط موارد لازم برای من (کوتاه و فارسی)"' in (ROOT / "nikatel" / "web" / "i18n.fa.ui2.js").read_text(encoding="utf-8")


# ------------------------------------------------------------------ the one door of the jobs
def test_quiet_a_message_without_a_line_is_not_sent_and_a_line_is_sent_alone(sent):
    assert telegram.notice("Far standby: t-a is cut - its users are carried on …")[0] is False and sent == []
    assert telegram.notice("the whole story", "⚠️ خط کوتاه") == (True, "sent") and sent == ["⚠️ خط کوتاه"]


def test_the_same_line_is_not_sent_twice_in_a_short_while(sent, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(telegram.time, "time", lambda: clock["t"])
    assert telegram.notice("x", "یک خط")[0] is True and telegram.notice("x", "یک خط")[0] is False

    clock["t"] += telegram.NEED_REPEAT + 1
    assert telegram.notice("x", "یک خط")[0] is True and sent == ["یک خط", "یک خط"]

    clock["t"] += 3600
    assert telegram.notice("x", "یک خط", again=43200)[0] is False          # (a longer silence for a thing that stays as it is: «Change IP»)


def test_switched_off_the_whole_text_goes_out_as_before(sent):
    st.put("telegram", {"quiet": False})
    assert telegram.notice("the whole story", "⚠️ خط کوتاه")[0] is True and telegram.notice("another story")[0] is True
    assert sent == ["the whole story", "another story"]


# ------------------------------------------------------------------ the alerts
def test_a_server_that_goes_off_and_comes_back_is_two_short_persian_lines(sent):
    ids = _world(11)
    _looks(900)

    with session() as db:
        db.get(Server, ids["fo"]).online = False

    _looks(1000, 1015, 1030)
    assert sent == ["🔴 سرور fo-q11 خاموش شد"]

    with session() as db:
        db.get(Server, ids["fo"]).online = True

    _looks(1100, 1120, 1140)
    assert sent == ["🔴 سرور fo-q11 خاموش شد", "🟢 سرور fo-q11 روشن شد"]


def test_a_tunnel_that_is_cut_is_the_doctors_work_and_is_not_told_but_a_config_is(sent):
    _world(12)
    _looks(900)

    with session() as db:
        t = db.query(Tunnel).filter(Tunnel.name == "t-q12").one()
        t.state, t.state_since, t.last_error = "down", 1000, "no data passes"

    _looks(1000, 1015, 1030)
    assert sent == []

    with session() as db:
        c = db.query(Config).filter(Config.name == "cfg-q12").one()
        c.status, c.status_since, c.last_error = "down", 1100, "no answer through it"

    _looks(1100, 1115, 1130)
    assert sent == ["🔴 کانفیگ cfg-q12 قطع شد"]


def test_switched_off_the_alert_is_the_english_one_and_tells_the_tunnel(sent):
    st.put("telegram", {"quiet": False})
    _world(13)
    _looks(900)

    with session() as db:
        t = db.query(Tunnel).filter(Tunnel.name == "t-q13").one()
        t.state, t.state_since, t.last_error = "down", 1000, "no data passes"

    _looks(1000, 1015, 1030)
    assert len(sent) == 1 and sent[0].startswith("🔴 DOWN (1)\n") and "t-q13" in sent[0]


def test_the_lines_of_the_alerts():
    assert needfa.down({"server": [("a", "server a", "x")], "node": [("pg/n1", "node n1 of pg", "x")], "panel": [("pg", "panel pg", "x")]}, alerts.group_min) == "🔴 سرور a خاموش شد\n🔴 نود n1 از پنل pg قطع شد\n🔴 پنل pg جواب نمی‌دهد"
    assert needfa.down({"server": [(n, "", "") for n in ("a", "b", "c")]}, alerts.group_min) == "🔴 3 سرور با هم خاموش شدند: a، b، c"
    assert needfa.up({"config": [(f"c{i}", "", "") for i in range(8)]}, alerts.group_min) == "🟢 8 کانفیگ با هم وصل شدند: c0، c1، c2، c3، c4، c5 و 2 مورد دیگر"
    assert needfa.still([("server", "a", 7500)]) == "⚠️ سرور a هنوز خاموش است (2 ساعت و 5 دقیقه)" and needfa.flapping([("config", "c", 4)]) == "🟠 کانفیگ c مدام قطع و وصل می‌شود (4 بار در یک ساعت)"
    assert [needfa.dur(x) for x in (45, 720, 3600, 90000)] == ["45 ثانیه", "12 دقیقه", "1 ساعت", "1 روز و 1 ساعت"]


# ------------------------------------------------------------------ the jobs
def test_what_the_panel_looked_after_by_itself_is_in_the_log_and_not_in_telegram(sent):
    farstandby._tell("warn", "Far standby: t-a (iran-a ⇄ XX) is cut - its users are carried on inside Iran to its far standby, at once.", "t-a")
    farstandby._tell("ok", "Far standby: the users of t-a are on their own tunnel again after 10 minutes.", "t-a")
    failover._notice("✅ Doctor: iran-a → iran-b (off for 5 minutes): 3/3 tunnels moved.")
    assert sent == []

    with session() as db:
        assert sum(1 for e in db.query(Event) if e.text.startswith("Far standby:")) == 2


def test_what_needs_the_owner_is_one_short_line(sent):
    speedcap._tell("warn", "Speed cap (switched OFF, nothing is limited): iran-a is full - 97.5 % CPU in its last looks.", "iran-a", needfa.server_full("iran-a", 97.5))
    failover._notice("⚠ Doctor: iran-a → iran-b (off for 5 minutes): 1/3 tunnels moved. Errors: no route")
    failover._notice("⚠ Iran server iran-c is off for 3 minutes, but no healthy Iran server can carry its 4 tunnel(s) right now. The Doctor tries again in 5 minutes.")
    outbound._tell("🔴 Outbound relay on iran-a is NOT running.", needfa.relay("iran-a", False))
    assert sent == ["⚠️ سرور iran-a پر شده است (CPU 97.5 درصد).", "⚠️ جابه‌جایی خودکار تونل‌های iran-a کامل نشد.", "⚠️ سرور ایران iran-c خاموش است و برای 4 تونل آن جایی نیست.", "🔴 رله خروجی روی iran-a کار نمی‌کند."]


def test_the_doctors_notices_say_by_their_text_whether_they_need_him():
    after = "⚠ After the move of iran-a → iran-b: 3 of 5 configs behind x connect; still down: c1, c2."
    assert failover._need_of(after + " Look at them: the tunnels, the node and the DNS name.") == needfa.after_move("iran-a", 2)
    assert failover._need_of(after + " The Doctor looks again in 5 minutes.") == ""          # (not yet: the Doctor looks once more by itself)
    assert failover._need_of("🔶 Iran server iran-a is off for 5 minutes: 3 tunnels move to iran-b.") == "" and failover._need_of("✅ Doctor: iran-a came back 4 minute(s) after it went off.") == ""
    assert failover._need_of("⚠ Doctor: iran-a did not come back in 30 minutes: its 3 tunnel(s) stay on iran-b now.") == needfa.move_trouble("iran-a")


def test_the_other_lines():
    assert needfa.change_ip("de-1") == "⚠️ آی‌پی سرور de-1 از ایران بسته است. تعویض آی‌پی لازم است." and needfa.ip_fine("de-1") == "🟢 آی‌پی سرور de-1 دوباره از ایران باز است."
    assert needfa.outbound("o", "ok", "down") == "🔴 خروجی o قطع است." and needfa.outbound("o", "down", "ok") == "🟢 خروجی o دوباره وصل شد."
    assert needfa.outbound("o", "ok", "degraded") == "" and needfa.outbound("o", "degraded", "ok") == ""          # (fewer exits than all needs nothing from him)
    assert needfa.l2tp(True, 600) == "🔴 L2TP قطع است (10 دقیقه)." and needfa.l2tp(False) == "🟢 L2TP دوباره وصل شد."
    assert needfa.pg_night(2) == "⚠️ بروزرسانی شبانه PasarGuard: 2 مورد کار شما را لازم دارد." and needfa.after_move("iran-a", 3) == "⚠️ بعد از جابه‌جایی تونل‌های iran-a هنوز 3 کانفیگ قطع است."
    assert needfa.server_full("s", "?") == "⚠️ سرور s پر شده است."


def test_the_two_places_that_find_a_filtered_address_tell_it():
    d, s = (ROOT / "nikatel" / "services" / "directlook.py").read_text(encoding="utf-8"), (ROOT / "nikatel" / "services" / "standin.py").read_text(encoding="utf-8")
    assert "needfa.change_ip(name) if level == \"bad\" else needfa.ip_fine(name), again=43200)" in d and "needfa.change_ip(s[\"name\"]), again=43200)" in s


def test_a_part_of_the_backup_can_be_pointed_at_a_topic_that_is_there_already():
    r = api_alerts.backup_part("panel", api_alerts.PartIn(topic=316, topic_name="بکاپ‌ها"))
    assert r["parts"]["panel"]["topic"] == 316 and r["parts"]["panel"]["topic_name"] == "بکاپ‌ها"
    assert api_alerts.backup_part("panel", api_alerts.PartIn(enabled=True))["parts"]["panel"]["topic"] == 316          # (a save that does not send the field keeps it)
    assert api_alerts.backup_part("bot", api_alerts.PartIn(topic=316))["parts"]["bot"]["topic"] == 316          # (several parts, one topic)
