"""The window of a tunnel is calm: a healthy tunnel shows four numbers, two cards and its two ends; a row about a unit, a layer, a config or the capacity comes only when something is wrong with it (the owner, 2026-12-28: "tidy this box, do not show the extra information")."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP = (Path(__file__).resolve().parents[1] / "nikatel" / "web" / "app.js").read_text(encoding="utf-8")

STUBS = """
const esc = s => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;'), ago = () => '5m', when = () => 'then', SHOW_LOSS = 3, BW_STALL = 0.5;
const tunLoss = t => ({v: (t.detail || {}).loss_pct}), lossTip = () => '', bwTip = () => '', bwWhy = () => 'why', bwFmt = v => v + ' Mb/s', bwNum = v => String(v), bwTone = () => 'ok', bwPending = () => false, bwFelt = () => false;
const capOf = t => (t.bw || {}).down, useOf = () => ({down: 41, up: 5}), useDay = () => ({peak: 106}), linkTag = () => 'GRE', outWhy = e => e, tunOffServers = () => '', tunNoSvc = () => null, durText = () => '';
"""


def _part(start, end):
    return APP[APP.index(start): APP.index(end, APP.index(start))]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_healthy_tunnel_shows_no_row_and_every_problem_brings_its_own(tmp_path):
    code = STUBS + _part("const tunBwBoxInner = t => {", "const capTip") + _part("const capTip = t =>", "\n") + "\n" + _part("const wireOf = t =>", "const wireTip") + _part("function tunBanner(t) {", "const UP_WORD") + _part("function tunGrid(t) {", '/* the "times the tunnel was down" box') + """
const base = {id: 7, state: 'up', type: 'backpack', transport: 'wss', iran_name: 'ir', iran_host: '198.51.100.1', foreign_name: 'de', foreign_host: '203.0.113.1', forwarded_ports: [8078, 1823], rtt_ms: 75, port: 9921,
  bw: {down: 1080, at: 1}, quality: {score: 89, at: 1}, ux: {grade: 'good', known: 1, bad: []}, units: {iran: ['a.service'], foreign: ['b.service']}, record: {layers: {at: 1, state: {code: 'ok'}}, wire: {at: Date.now() / 1000, ratio: 1.02, model: 1.08, users_gb: 6}},
  detail: {loss_pct: 0, iran_units: {'a.service': 'active'}, foreign_units: {'b.service': 'active'}, listen: {8078: true, 1823: true}}};
const both = o => { const t = {...base, ...o}; return tunBanner(t) + tunGrid(t); };
console.log(JSON.stringify({fine: both({}), bare: both({ux: undefined, quality: undefined, bw: undefined, record: undefined, detail: undefined, units: undefined}),
  unit: both({detail: {...base.detail, iran_units: {'a.service': 'failed'}}}), port: both({detail: {...base.detail, listen: {1823: false}}}), layer: both({record: {layers: {at: 1, state: {code: 'tunnel'}, tunnel: {n: 8, tls: 3}}}}),
  users: both({ux: {grade: 'poor', known: 5, bad: [{config: 'X', issue: 'slow', text: 'slow'}]}}), full: both({cap: {state: 'full', util: .9, cap: 1080}}), wire: both({record: {wire: {at: Date.now() / 1000, ratio: 1.6, model: 1.08, users_gb: 6}}}), err: both({detail: {...base.detail, iran_error: 'timeout'}})}));
"""
    f = tmp_path / "w.js"
    f.write_text(code, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=30, check=False)
    assert r.returncode == 0, r.stderr[-800:]
    out = json.loads(r.stdout)
    fine = out["fine"]
    assert "tsum" not in fine and "Nothing needs attention." in fine and fine.count('class="tw-tile"') == 4
    for gone in ("Every layer is fine", "a.service", "Wire cost", "% lost", ">checked ", "usually"):
        assert gone not in fine, gone
    assert "control 9921" in fine and "created then" in fine and "8078" in fine and "203.0.113.1" in fine          # (what is not shown is the tip of the last card)
    assert "undefined" not in out["bare"] and "NaN" not in out["bare"] and "tsum" not in out["bare"]
    for k, want in {"unit": "a.service: failed", "layer": "The tunnel resets new connections", "users": "4 of 5 configs fine", "full": "the capacity is filling", "err": "Iran side: timeout"}.items():
        assert want in out[k] and 'class="tsum"' in out[k] and "See the rows under this line." in out[k] and "Nothing needs attention" not in out[k], k
    assert '<i class="bad">1823</i>' in out["port"] and "Wire cost: 1.60x" in out["wire"]
