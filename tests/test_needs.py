"""What the owner has to do, on the Dashboard (1.69.447, web/needs.js): the list is made by the real script, run by node with a page of its own."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from nikatel import main

WEB = Path(main.__file__).resolve().parent / "web"
STUB = """
const now = Date.now() / 1000, state = {page: "dashboard"}, slot = {isConnected: true, innerHTML: ""};
const esc = s => String(s == null ? "" : s), ago = () => "1h", SI = {server: "", link: "", cube: "", check: ""}, LAB_ISS_IC = {act: ""};
const srvBusy = s => (s.extra || {}).busy || null, labIssues = s => s.issues || [], IN = JSON.parse(process.argv[1]);
const back = (o, k) => { for (const x of o) if (x.age != null) x[k] = now - x.age; return o; };
if (IN.tunnels) back(IN.tunnels, "state_since");
for (const s of IN.servers || []) if (s.cut_age) s.extra = {abroad_cut: {since: now - s.cut_age}};
const api = async u => { if (!(u in IN.api)) throw new Error("no answer"); return IN.api[u]; }, window = {};
"""
END = "\nwindow.needMount(slot, IN.servers, IN.tunnels); setTimeout(() => console.log(slot.innerHTML), 20);"
FINE = {"/api/panels": {"panels": []}, "/api/autopilot/outage": {"working": []}, "/api/doctor": {}}


def _page(servers=(), tunnels=(), **api):
    if not shutil.which("node"):
        pytest.skip("no node here")

    data = {"servers": servers if servers is None else list(servers), "tunnels": tunnels if tunnels is None else list(tunnels), "api": {**FINE, **{k.replace("_", "/"): v for k, v in api.items()}}}
    data["api"] = {k: v for k, v in data["api"].items() if v is not None}
    r = subprocess.run(["node", "-e", STUB + (WEB / "needs.js").read_text(encoding="utf-8") + END, json.dumps(data)], check=False, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _srv(name, *issues, **k):
    return {"id": 1, "name": name, "host": name + ".example", "enabled": True, "online": True, "issues": [{"txt": t, "sev": s, "tip": ""} for t, s in issues], **k}


def _tun(name, state="down", age=900, **k):
    return {"id": 7, "name": name, "enabled": True, "state": state, "age": age, "iran_name": "ir-a", "foreign_name": "de-a", **k}


def test_nothing_to_do_says_so():
    page = _page([_srv("de-a")], [_tun("de-ir", "up")])
    assert "Nothing needs you right now" in page and page.count("Fine") == 4 and "nd-r " not in page


def test_an_address_a_server_and_a_full_disk_are_in_their_groups():
    act = _srv("nl-a")
    act["issues"] = [{"txt": "Filtered", "sev": "bad", "tip": ""}, {"txt": "Change IP", "sev": "bad", "tip": "", "act": True}]
    page = _page([act, _srv("fr-a", ("Offline", "bad"), ("Disk 99%", "bad"), online=False), _srv("fi-a", ("Disk 97%", "bad"), ("RAM 86%", "warn"))])
    assert "3 things to do" in page and "srvNewIp(1)" in page and page.count("nd-r ") == 3          # (what is wrong with a server that is off is one row; a busy memory needs nothing from him)
    assert page.index("IP addresses") < page.index("nl-a") < page.index("Servers</b>") < page.index("It is off or does not answer")


def test_an_iran_address_closed_from_abroad_is_told_after_an_hour():
    iran = ("Iran access 2h", "bad")
    assert "open only inside Iran" in _page([_srv("ir-a", iran, cut_age=7200)])
    assert "Nothing needs you" in _page([_srv("ir-a", iran, cut_age=600)])


def test_a_tunnel_is_told_only_when_the_doctor_could_not_settle_it():
    both = [_srv("ir-a"), _srv("de-a")]
    assert "the Doctor could not repair it" in _page(both, [_tun("de-ir")])
    for young in (_tun("de-ir", age=120), _tun("de-ir", "degraded", 1800)):
        page = _page(both, [young])
        assert "Nothing needs you" in page and "1 with the Doctor" in page and page.count("Fine") == 3          # (not up, and not called fine)
    at_work = {"working": [{"name": "de-ir"}]}
    assert "Nothing needs you" in _page(both, [_tun("de-ir")], _api_autopilot_outage=at_work)
    assert "the repair takes long" in _page(both, [_tun("de-ir", age=2400)], _api_autopilot_outage=at_work)
    assert "It is unstable" in _page(both, [_tun("de-ir", "degraded", 4000)])


def test_the_tunnels_of_a_server_that_is_off_or_being_rebooted_are_not_said_twice():
    page = _page([_srv("ir-a", ("Offline", "bad"), online=False), _srv("de-a")], [_tun("de-ir")])
    assert "1 thing to do" in page and "de-ir" not in page
    assert "Nothing needs you" in _page([_srv("ir-a", ("Offline", "bad"), online=False, extra={"busy": {"what": "Rebooting"}}), _srv("de-a")], [_tun("de-ir")])


def test_nodes_and_services_that_need_a_hand():
    node = {"name": "n1", "address": "x", "status": "error", "fails": 3, "message": "timed out"}
    panels = {"panels": [{"name": "P", "enabled": True, "status": "up", "nodes": [node, {**node, "name": "blink", "fails": 1}, {**node, "name": "off", "status": "disabled"}]}]}
    page = _page(_api_panels=panels, _api_doctor={"l2tp": {"flags": [{"state": "hand", "level": "bad", "text": "t"}, {"state": "working", "level": "bad", "text": "t"}]}})
    assert "2 things to do" in page and ">n1<" in page and "L2TP" in page and "blink" not in page and ">off<" not in page


def test_what_could_not_be_read_is_never_called_fine():
    page = _page(None, [_tun("de-ir", "up")], _api_panels=None)
    assert "Some of it could not be read" in page and page.count("Not read") == 3 and page.count("Fine") == 1


def test_the_page_has_the_list_and_the_log_is_one_closed_bar():
    app, box, css, html = ((WEB / n).read_text(encoding="utf-8") for n in ("app.js", "logbox.js", "logbox.css", "index.html"))
    assert 'id="need-slot"' in app and "needMount($(" in app and app.index('id="need-slot"') < app.index('id="lb-slot"')
    assert "tunnelsCard" not in app and "Tunnel connections" not in app and ".tn-card" not in css
    assert "shown: false" in box and "if (!S.shown)" in box and 'className = "lb-bar"' in box and "window.lbFold" in box
    assert html.index("/static/lab.js") < html.index("/static/needs.js") and "needs.js" in main._STAMPED
