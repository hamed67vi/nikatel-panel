"""A page that stays open across an update loads itself again (the owner, 2026-12-06: he pressed Update and his open tab still showed the three old boxes - "it is still the same as before").

Proved here: the server side (`webfiles.newest()` is the newest change time of the files index.html links, `/api/health` tells it to a signed-in page and to nobody else, it is not looked up more than
once in a few seconds, the page links verwatch.js), and the page side - the REAL web/verwatch.js run by node against a fake page: nothing happens while the files are the same, a new change time is
confirmed by a second look before the page loads itself (a restart in between only delays it), a window or a field with typed text holds the load back behind a bar with a button, the load is never
repeated for the same update within ten minutes, a page that is not signed in is told nothing, the texts have Persian. NOT proved: a real browser (the fake page has the few things the script touches)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nikatel.main import _index_html
from nikatel.services import webfiles

WEB = Path(__file__).resolve().parent.parent / "nikatel" / "web"
NODE = pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")

HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const sc = JSON.parse(fs.readFileSync(0, "utf8"));
const env = {replaced: [], bar: null, handlers: {}, next: null, modal: false, typed: false, cur: null};
const store = new Map();
if (sc.guard) store.set("nk.vw", JSON.stringify({target: sc.guard.target, at: Date.now() - sc.guard.age_ms}));

const mkEl = () => {
  const el = {style: {}, removed: false, kids: {}};
  el.setAttribute = () => {};
  Object.defineProperty(el, "innerHTML", {set() { el.kids.span = {textContent: ""}; el.kids.button = {hidden: false, textContent: "", onclick: null}; }});
  el.querySelector = s => el.kids[s === "button" ? "button" : "span"];
  el.remove = () => { el.removed = true; if (env.bar === el) env.bar = null; };
  return el;
};
const stamped = sc.stamps.map(v => ({getAttribute: k => k === "src" ? "/static/x.js?v=" + v : null}));
const plain = [{getAttribute: k => k === "src" ? "/static/patch.js" : null}, {getAttribute: k => k === "href" ? "/static/field.css" : null}];
const document = {
  hidden: false,
  querySelectorAll: () => [...stamped, ...plain],
  querySelector: s => (s === "#modal .modal" && env.modal ? {getClientRects: () => [1]} : null),
  getElementById: () => env.bar,
  createElement: mkEl,
  body: {appendChild: el => { env.bar = el; }},
  addEventListener: (n, f) => { env.handlers["doc:" + n] = f; },
};
Object.defineProperty(document, "activeElement", {get: () => (env.typed ? {matches: () => true, value: "text typed by the owner"} : {matches: () => false})});
const location = {pathname: "/entry/", hash: "#dashboard", replace: u => env.replaced.push(u)};
const sessionStorage = {getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v))};
const fetchFn = async () => { const h = env.cur; if (h === "fail") throw new Error("down"); if (h === "bad") return {ok: false}; return {ok: true, json: async () => h}; };
const ctx = {document, location, sessionStorage, fetch: fetchFn, console, Date, JSON, Math, String, Promise, Object};
ctx.window = ctx;
ctx.addEventListener = (n, f) => { env.handlers[n] = f; };
ctx.clearTimeout = () => { env.next = null; };
ctx.setTimeout = (fn, ms) => { if (ctx.nkVerwatch && fn === ctx.nkVerwatch.check) env.next = ms; else fn(); return 1; };      // (the load itself runs at once; the next look is only noted)
if (sc.i18n) ctx.I18N = {lang: "fa", tr: s => "FA:" + s};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(sc.src, "utf8"), ctx);

(async () => {
  const V = ctx.nkVerwatch;
  const out = {loaded: !!V, first_next: env.next, steps: []};
  if (V) {
    for (const st of sc.steps) {
      env.modal = !!st.modal; env.typed = !!st.typed; env.cur = st.health;
      if (st.click) env.bar.kids.button.onclick();
      else if (st.visible) env.handlers["doc:visibilitychange"]();
      else await V.check();
      const b = env.bar;
      out.steps.push({replaced: env.replaced.length, bar: b ? {text: b.kids.span.textContent, button: !b.kids.button.hidden, label: b.kids.button.textContent} : null, next: env.next, state: V.state()});
    }
  }
  out.urls = env.replaced; out.session = store.get("nk.vw") || null; out.handlers = Object.keys(env.handlers);
  console.log(JSON.stringify(out));
})();
"""


def run(steps, stamps=(100, 300), guard=None, i18n=False):
    sc = {"src": str(WEB / "verwatch.js"), "stamps": list(stamps), "steps": steps, "guard": guard, "i18n": i18n}
    p = subprocess.run(["node", "-e", HARNESS], input=json.dumps(sc), capture_output=True, text=True, timeout=60, check=False)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


LOADING = "The panel was updated - loading the new version"
ASK = "The panel was updated. Reload this page to use the new version."
STILL_OLD = "The panel was updated, but this page still looks old. Reload it again."


# ------------------------------------------------------------------ the page side (the real script, a fake page)
@NODE
def test_nothing_happens_while_the_files_are_the_same():
    r = run([{"health": {"ok": True, "assets": 300}}, {"health": {"ok": True, "assets": 300}}])
    assert r["loaded"] and r["first_next"] == 60000          # (it looks once a minute)
    assert all(s["replaced"] == 0 and s["bar"] is None and s["next"] == 60000 for s in r["steps"])
    assert "doc:visibilitychange" in r["handlers"] and "online" in r["handlers"]


@NODE
def test_a_new_change_time_is_confirmed_by_a_second_look_before_the_page_loads_itself():
    r = run([{"health": {"ok": True, "assets": 400}}, {"health": {"ok": True, "assets": 400}}])
    first, second = r["steps"]
    assert first["replaced"] == 0 and first["next"] == 8000 and first["state"] == {"target": 400, "hits": 1}          # (seen once: look again in a few seconds)
    assert second["replaced"] == 1 and second["bar"]["text"] == LOADING and second["bar"]["button"] is False and second["next"] is None
    assert re.fullmatch(r"/entry/\?r=\d+#dashboard", r["urls"][0])          # (the panel may live behind an entry path; the fresh address is the one the update window uses)
    assert json.loads(r["session"])["target"] == 400


@NODE
def test_a_restart_in_the_middle_only_delays_it_and_a_rollback_to_the_same_files_cancels_it():
    r = run([{"health": {"ok": True, "assets": 400}}, {"health": "fail"}, {"health": "bad"}, {"health": {"ok": True, "assets": 400}}])
    _a, down, bad, back = r["steps"]
    assert down["replaced"] == 0 and down["next"] == 8000 and down["state"] == {"target": 400, "hits": 1}          # (no answer: nothing is forgotten, it asks again soon)
    assert bad["replaced"] == 0 and bad["next"] == 8000
    assert back["replaced"] == 1          # (answered twice: loads)

    r = run([{"health": {"ok": True, "assets": 400}}, {"health": {"ok": True, "assets": 300}}])
    assert r["steps"][1]["replaced"] == 0 and r["steps"][1]["state"] == {"target": 0, "hits": 0} and r["steps"][1]["next"] == 60000


@NODE
@pytest.mark.parametrize("busy", ["modal", "typed"])
def test_a_window_or_typed_text_holds_the_load_back_behind_a_bar_and_it_goes_when_that_is_over(busy):
    r = run([{"health": {"ok": True, "assets": 400}}, {"health": {"ok": True, "assets": 400}, busy: True}, {"health": {"ok": True, "assets": 400}, busy: True}, {"health": {"ok": True, "assets": 400}}])
    _, held, still, free = r["steps"]
    assert held["replaced"] == 0 and held["bar"] == {"text": ASK, "button": True, "label": "Reload now"} and held["next"] == 10000
    assert still["replaced"] == 0 and still["next"] == 10000
    assert free["replaced"] == 1 and free["bar"]["text"] == LOADING


@NODE
def test_the_button_of_the_bar_loads_the_page_at_once():
    r = run([{"health": {"ok": True, "assets": 400}}, {"health": {"ok": True, "assets": 400}, "modal": True}, {"click": True}])
    assert r["steps"][1]["replaced"] == 0 and r["steps"][2]["replaced"] == 1


@NODE
def test_it_never_loads_twice_for_the_same_update_within_ten_minutes():
    r = run([{"health": {"ok": True, "assets": 400}}, {"health": {"ok": True, "assets": 400}}, {"click": True}], guard={"target": 400, "age_ms": 5000})
    held = r["steps"][1]
    assert held["replaced"] == 0 and held["bar"] == {"text": STILL_OLD, "button": True, "label": "Reload now"} and held["next"] == 60000          # (it came back still old: a bar, not a loop)
    assert r["steps"][2]["replaced"] == 1          # (the button is the owner's own word)

    r = run([{"health": {"ok": True, "assets": 400}}, {"health": {"ok": True, "assets": 400}}], guard={"target": 400, "age_ms": 11 * 60 * 1000})
    assert r["steps"][1]["replaced"] == 1          # (ten minutes later it may try again)

    r = run([{"health": {"ok": True, "assets": 500}}, {"health": {"ok": True, "assets": 500}}], guard={"target": 400, "age_ms": 5000})
    assert r["steps"][1]["replaced"] == 1          # (another update is another reason)


@NODE
def test_a_page_that_is_not_signed_in_is_told_nothing_and_does_nothing():
    r = run([{"health": {"ok": True}}, {"health": {"ok": True}}])
    assert all(s["replaced"] == 0 and s["bar"] is None and s["next"] == 60000 for s in r["steps"])


@NODE
def test_a_page_without_change_times_does_not_start():
    r = run([{"health": {"ok": True, "assets": 400}}], stamps=())
    assert r["loaded"] is False and r["first_next"] is None


@NODE
def test_a_tab_that_comes_back_to_the_front_looks_at_once_and_the_bar_is_in_persian():
    r = run([{"visible": True}, {"health": {"ok": True, "assets": 400}}, {"health": {"ok": True, "assets": 400}, "modal": True}], i18n=True)
    assert r["steps"][0]["next"] == 1500
    assert r["steps"][2]["bar"]["text"] == "FA:" + ASK and r["steps"][2]["bar"]["label"] == "FA:Reload now"


# ------------------------------------------------------------------ the server side
def _linked_stamps():
    return [int(x) for x in re.findall(r"/static/[\w.-]+\?v=(\d+)", _index_html())]


def test_the_newest_change_time_is_the_newest_the_page_is_loaded_with():
    webfiles._seen["value"] = 0
    stamps = _linked_stamps()
    assert stamps and webfiles.newest() == max(stamps) > 0          # (the page reads its own from the same links: a difference would make every open page reload for ever)


def test_the_list_of_stamped_files_is_main_pys_and_it_is_the_one_webfiles_looks_at():
    from nikatel import main

    assert tuple(webfiles.names()) == main._STAMPED and len(set(main._STAMPED)) == len(main._STAMPED)          # (no name twice: it would be stamped twice)
    assert '"verwatch.js"' in (Path(main.__file__)).read_text(encoding="utf-8")          # (where the other tests of the page look for the file)


def test_every_stamped_file_is_a_script_or_a_stylesheet_of_the_page():
    """The page takes its change times from its <script src> and <link rel=stylesheet href> tags: a stamped file linked any other way (a preload) would make the server's newest time
    different from the page's, and an open page would load itself every few seconds."""
    raw = (WEB / "index.html").read_text(encoding="utf-8")
    linked = set(re.findall(r'<script\b[^>]*\bsrc="/static/([^"?]+)"', raw)) | {m for t in re.findall(r"<link\b[^>]*>", raw) if 'rel="stylesheet"' in t for m in re.findall(r'href="/static/([^"?]+)"', t)}
    assert set(webfiles.names()) <= linked, sorted(set(webfiles.names()) - linked)
    assert "verwatch.js" in webfiles.names() and (WEB / "verwatch.js").is_file()
    assert raw.rindex("verwatch.js") > raw.rindex("logbox.js")          # (the last script: the page is drawn before it starts)


def test_the_health_check_gives_the_change_time_to_a_signed_in_page_only(client):
    webfiles._seen["value"] = 0
    anon = TestClient(client.app)
    assert anon.get("/api/health").json() == {"ok": True}          # (a stranger learns nothing: the older test of the health check holds)
    mine = client.get("/api/health").json()
    assert mine["assets"] == webfiles.newest() == max(_linked_stamps())


def test_the_files_are_not_looked_at_more_than_once_in_a_few_seconds(monkeypatch):
    calls = []
    monkeypatch.setattr(webfiles, "stamp", lambda n: calls.append(n) or 7)
    monkeypatch.setitem(webfiles._seen, "value", 0)
    assert webfiles.newest() == 7 and webfiles.newest() == 7 and webfiles.newest() == 7
    assert len(calls) == len(webfiles.names()) > 40          # (once for the whole list, not three times)


def test_the_texts_of_the_bar_have_persian():
    src = (WEB / "verwatch.js").read_text(encoding="utf-8")
    fa = (WEB / "i18n.fa.log.js").read_text(encoding="utf-8")
    texts = set(re.findall(r'show\("([^"]+)"', src)) | set(re.findall(r'show\("[^"]+", "([^"]+)"', src))
    assert len(texts) == 4 and all(f'"{t}":' in fa for t in texts), [t for t in texts if f'"{t}":' not in fa]
