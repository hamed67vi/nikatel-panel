"""1.69.428 - the watch of the AI sites: ChatGPT, Claude, Grok, Gemini and the others are asked through each AI config, a refusal that holds is told with what to do (the owner, 2026-12-29: "build a lasting check of these
routes ... when a route has a problem either the route is changed or we are told"). Nothing here touches a server: the script and Telegram are fakes; the script itself was tried on the real probe."""
import pytest
from sqlalchemy import select

from nikatel import ssh
from nikatel.config import get_settings
from nikatel.db import session
from nikatel.models import Config, Event, Server
from nikatel.services import aiwatch, failover
from nikatel.services import settings as st

NOW = 1_800_000_000


# ------------------------------------------------------------------ pure
def test_a_site_refuses_only_when_it_says_so():
    v = aiwatch.verdict
    assert v("chatgpt", "200") == "ok" and v("claude", "403", "challenge") == "ok" and v("openai-api", "401") == "ok" and v("copilot", "301", "-", "-", "https://copilot.com/") == "ok"
    assert v("google", "302", "-", "-", "https://notebooklm.google/?location=unsupported") == "no" and v("claude", "307", "-", "-", "https://www.anthropic.com/app-unavailable-in-region") == "no"
    assert v("openai", "403", "-", "unsupported_country") == "no" and v("mistral", "451") == "no"
    assert v("chatgpt", "403") == "no" and v("chatgpt", "403", "challenge") == "ok"          # (a site that answers 200 to everybody: a bare 403 is a refusal, a browser check is not)
    assert v("meta", "403") == "ok"                                                           # (this one says 403 to every script: it says nothing about the place)
    assert v("grok", "000") == "?" and v("grok", "") == "?" and v("grok", "502") == "?"       # (no answer, or a broken one, is never a refusal)


def test_the_answer_of_the_script_is_read_and_unknown_lines_are_left_out():
    got = aiwatch.parse("EXIT 192.0.2.77 US\nAI chatgpt 200 - - -\nAI claude 403 challenge - -\nAI openai 403 - unsupported_country -\nAI grok 000 - - -\nAI nosuch 200 - - -\nnoise\n")
    assert got == {"exit": "192.0.2.77 US", "sites": {"chatgpt": "ok", "claude": "ok", "openai": "no", "grok": "?"}}
    assert aiwatch.parse("") == {"exit": "", "sites": {}}


def test_refusals_in_a_row_are_counted_and_no_answer_keeps_the_count():
    c = aiwatch.count
    one = c({}, {"chatgpt": "no", "grok": "ok"})
    assert one == {"chatgpt": {"says": "no", "no": 1}, "grok": {"says": "ok", "no": 0}}
    assert c(one, {"chatgpt": "?"})["chatgpt"]["no"] == 1 and c(one, {"chatgpt": "no"})["chatgpt"]["no"] == 2 and c(one, {"chatgpt": "ok"})["chatgpt"]["no"] == 0


def test_the_advice_says_whether_the_clean_exit_would_do():
    a = aiwatch.advice
    assert "can be sent through it" in a(["chatgpt"], {"chatgpt": "ok"}, "de-x") and "de-x" in a(["chatgpt"], {"chatgpt": "ok"}, "de-x")
    assert "needs another address" in a(["chatgpt"], {"chatgpt": "no"}, "de-x")
    assert "another exit address" in a(["grok"], None, "")
    both = a(["gemini", "claude"], {"claude": "ok"}, "de-x")
    assert "exit of the Google AI sites" in both and "Claude: accepted from de-x" in both


def test_every_site_of_the_list_is_asked_by_the_script_and_the_script_takes_only_a_port():
    text = ssh.SCRIPTS["ai_ask"][0]

    for key, _, _ in aiwatch.SITES:
        assert f"\nq {key} https://" in text

    assert text.count("\nq ") == len(aiwatch.SITES) and "rm -rf \"$d\"" in text and "ai_ask" not in ssh.ACTIONS          # (a read; what it wrote is removed)
    assert "127.0.0.1:11007" in ssh._script_text("ai_ask", {"PORT": "11007"})

    for bad in ("11007;id", "", "abc", "123456"):
        with pytest.raises(ValueError):
            ssh._script_text("ai_ask", {"PORT": bad})


# ------------------------------------------------------------------ the job
class World:
    """The probe on `ir-x`, the Google AI exit on `de-x`, two AI configs and one that is not. `said`: what a site answers through a port ("0" = straight from the exit's server); everything else answers 200."""

    def __init__(self, monkeypatch):
        self.said, self.told, self.asked, self.fail = {}, [], [], None

        with session() as db:
            de, ir = Server(name="de-x", host="192.0.2.10", role="foreign", online=True, enabled=True), Server(name="ir-x", host="203.0.113.5", role="iran", online=True, enabled=True)
            db.add_all([de, ir])
            db.flush()
            self.de, self.ir = de.id, ir.id

            for n, p in (("AI-1", 11007), ("AI-2", 11008), ("Italy", 11009)):
                db.add(Config(name=n, status="up", port=p, enabled=True, meta={}))

        st.put("probe", {"server_id": self.ir})
        st.put("googleexit", {"server_id": self.de})
        monkeypatch.setattr(get_settings(), "read_only", False)
        monkeypatch.setattr(aiwatch.jobs, "stopping", lambda: False)
        monkeypatch.setattr(aiwatch, "run_script", self.script)
        monkeypatch.setattr(failover, "_notice", self.told.append)

    def script(self, node, name, params=None, timeout=40):
        assert name == "ai_ask" and node.host == ("192.0.2.10" if params["PORT"] == "0" else "203.0.113.5")
        self.asked.append(params["PORT"])

        if self.fail:
            raise ssh.SSHError(self.fail)

        return "EXIT 192.0.2.77 US\n" + "".join(f"AI {k} {self.said.get((params['PORT'], k), '200 - - -')}\n" for k, _, _ in aiwatch.SITES)

    def events(self):
        with session() as db:
            return [e.text for e in db.scalars(select(Event)) if "AI" in e.text]


def test_everything_fine_is_asked_every_three_hours_through_the_ai_configs_only_and_says_nothing(monkeypatch):
    w = World(monkeypatch)
    aiwatch.run(NOW)
    d = aiwatch.state()
    assert w.asked == ["11007", "11008"] and sorted(d["configs"]) == ["AI-1", "AI-2"] and d["next"] == NOW + aiwatch.EVERY and d["refused"] == []
    assert d["configs"]["AI-1"]["exit"] == "192.0.2.77 US" and set(d["configs"]["AI-1"]["sites"].values()) == {"ok"} and len(d["sites"]) == len(aiwatch.SITES)
    assert w.told == [] and w.events() == []
    aiwatch.run(NOW + 600)
    assert len(w.asked) == 2                                                                  # (not due yet)
    aiwatch.run(NOW + aiwatch.EVERY)
    assert len(w.asked) == 4


def test_a_refusal_is_believed_the_second_time_and_told_once_with_what_the_clean_exit_says(monkeypatch):
    w = World(monkeypatch)
    aiwatch.run(NOW)
    w.said[("11007", "chatgpt")] = "403 - - -"
    t = NOW + aiwatch.EVERY
    aiwatch.run(t)
    assert w.told == [] and aiwatch.state()["next"] == t + aiwatch.CONFIRM_AFTER and aiwatch.state()["refused"] == []          # (one refusal: asked again soon, nobody is told)
    aiwatch.run(t + aiwatch.CONFIRM_AFTER)
    assert len(w.told) == 1 and w.told[0].startswith("⚠️ AI-1: ChatGPT refuses this route (it leaves with 192.0.2.77 US).") and "accepted from de-x" in w.told[0] and "0" in w.asked
    assert aiwatch.state()["refused"] == [{"config": "AI-1", "site": "chatgpt", "name": "ChatGPT"}] and len(w.events()) == 1
    b = t + aiwatch.CONFIRM_AFTER
    aiwatch.run(b + aiwatch.EVERY)
    assert len(w.told) == 1                                                                   # (the same trouble: once a day)
    w.said[("11007", "grok")] = "403 - - -"
    aiwatch.run(b + 2 * aiwatch.EVERY)
    aiwatch.run(b + 2 * aiwatch.EVERY + aiwatch.CONFIRM_AFTER)
    assert len(w.told) == 2 and "ChatGPT, Grok refuse this route" in w.told[1]                # (another site joins: told at once)
    w.said.clear()
    aiwatch.run(b + 4 * aiwatch.EVERY)
    assert len(w.told) == 3 and w.told[2] == "✅ AI-1: every AI site answers through this route again." and aiwatch.state()["refused"] == []


def test_a_site_refused_from_the_clean_exit_too_needs_another_address_and_a_google_one_points_at_the_exit(monkeypatch):
    w = World(monkeypatch)
    w.said.update({("11008", "claude"): "307 - - https://www.anthropic.com/app-unavailable-in-region", ("0", "claude"): "307 - - https://www.anthropic.com/app-unavailable-in-region",
                   ("11008", "antigravity"): "403 - - -"})
    aiwatch.run(NOW)
    aiwatch.run(NOW + aiwatch.CONFIRM_AFTER)
    assert len(w.told) == 1 and w.told[0].startswith("⚠️ AI-2: Antigravity, Claude refuse this route") and "Claude: refused from de-x too - it needs another address." in w.told[0]
    assert "exit of the Google AI sites" in w.told[0]


def test_no_answer_is_never_told_and_a_probe_that_cannot_be_asked_is_tried_again_soon(monkeypatch):
    w = World(monkeypatch)
    w.said[("11007", "chatgpt")] = "000 - - -"

    for i in range(4):
        aiwatch.run(NOW + i * aiwatch.EVERY)

    assert w.told == [] and aiwatch.state()["configs"]["AI-1"]["sites"]["chatgpt"] == "?"
    w.fail = "ssh connection lost"
    t = NOW + 5 * aiwatch.EVERY
    aiwatch.run(t)
    d = aiwatch.state()
    assert w.told == [] and d["error"] == "ssh connection lost" and d["next"] == t + 3 * aiwatch.CONFIRM_AFTER and sorted(d["configs"]) == ["AI-1", "AI-2"]          # (what was seen before stays)


def test_the_switch_and_a_read_only_panel_stop_the_job_and_the_api_shows_the_state(monkeypatch, client):
    w = World(monkeypatch)
    aiwatch.configure(on=False)
    aiwatch.run(NOW)
    assert w.asked == []
    aiwatch.configure(on=True)
    monkeypatch.setattr(get_settings(), "read_only", True)
    aiwatch.run(NOW)
    assert w.asked == [] and client.post("/api/ai-watch/look").status_code == 403
    monkeypatch.setattr(get_settings(), "read_only", False)
    r = client.post("/api/ai-watch/look")
    assert r.status_code == 200 and sorted(r.json()["configs"]) == ["AI-1", "AI-2"]
    assert client.get("/api/ai-watch").json()["on"] is True and client.put("/api/ai-watch", json={"on": False}).json()["on"] is False
