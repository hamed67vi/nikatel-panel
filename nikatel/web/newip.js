/* Change IP (1.69.436; services/newip.py): "Change IP…" in the menu of a server - its provider gave it another address. The owner types it, sees what follows, and presses the button.
   Another machine is not this: that is "Replace this server…" (replace.js), whose look (`rp-`) this window wears. */
(() => {
  const NI = {s: null, host: "", plan: null, view: ""};
  const ARROW = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6"/></svg>';
  const isOpen = view => NI.view === view && !!document.querySelector("#modal .ni-win");
  const win = body => { state.keepWin = true; state.open = null; state.nodeWin = state.nodeWin || {lab: 1}; showModal(`<b>Change the IP of ${esc(NI.s.name)}</b>`, `<div class="rp-win ni-win">${body}</div>`, "keep"); const m = document.querySelector("#modal .modal"); if (m) m.style.minHeight = ""; };
  const wait = text => win(`<div class="fix"><div class="fx-line run"><i></i>${text}</div></div>`);
  const box = (cls, head, list) => list.length ? `<div class="rp-box ${cls}"><b>${head}</b>${list.map(x => `<div>${esc(x)}</div>`).join("")}</div>` : "";

  window.srvNewIp = id => {
    const s = (state.serversCache || []).find(x => x.id === id); if (!s) return;
    Object.assign(NI, {s: {id: s.id, name: s.name, host: s.host}, host: "", plan: null}); drawForm();
  };
  function drawForm(err) {
    NI.view = "form";
    win(`<form class="frm srv-form2 srv-f3 rp-form" onsubmit="return srvNewIpCheck(event)"><section class="f3-sec">
        <label class="f3"><span>IP now</span><input value="${esc(NI.s.host)}" readonly tabindex="-1"></label>
        <label class="f3"><span>New IP</span><input name="host" required autofocus autocomplete="off" inputmode="decimal" pattern="[0-9]{1,3}([.][0-9]{1,3}){3}" value="${esc(NI.host)}" placeholder="203.0.113.10"></label>
        <p class="f3-note">For the same server with another IP. First you see what would change: nothing is changed by Check.</p></section>
      ${err ? `<div class="rp-box bad"><div>${esc(err)}</div></div>` : ""}
      <div class="f3-foot"><span class="sp"></span><button class="pri" type="submit">Check</button></div></form>`);
    const f = document.querySelector("#modal .ni-win input[name=host]"); if (f) f.focus();
  }
  window.srvNewIpCheck = e => { e.preventDefault(); NI.host = String(new FormData(e.target).get("host") || "").trim(); check(); return false; };
  const call = path => api(`/api/servers/${NI.s.id}/new-ip${path}`, {method: "POST", body: JSON.stringify({host: NI.host})});
  async function check() {
    NI.view = "wait"; wait("Looking at the new address, the tunnels and the DNS records… (a few seconds)");
    try { const p = await call("/plan"); if (isOpen("wait")) { NI.plan = p; drawPlan(); } } catch (err) { if (isOpen("wait")) drawForm(err.message); }
  }
  window.srvNewIpBack = () => drawForm();
  window.srvNewIpAgain = () => check();
  function drawPlan(err) {
    NI.view = "plan";
    const p = NI.plan, chips = l => l.map(x => `<span class="rp-t">${esc(x)}</span>`).join(""), row = (k, l) => `<div class="rp-row"><span class="rp-k">${k}</span><span class="rp-v">${l.length ? `<b>${l.length}</b>` : '<span class="mut">none</span>'}</span>${l.length ? `<small class="mut">${chips(l)}</small>` : ""}</div>`;
    win(`<div class="rp-head"><span><small>IP now</small><b class="mono">${esc(p.server.host)}</b></span><i>${ARROW}</i><span><small>New IP</small><b class="mono">${esc(p.host)}</b></span></div>
      ${box("bad", "This stands in the way", p.problems)}
      <div class="rp-list">${row("Tunnels", p.tunnels.map(t => t.name))}${row("DNS records", p.dns.map(d => d.fqdn))}${p.nodes.length ? row("PasarGuard node", p.nodes.map(n => n.name)) : ""}${p.hosts.length ? row("Hosts of the panel", p.hosts.map(h => h.remark)) : ""}</div>
      ${box("warn", "Good to know", p.warnings)}
      ${err ? `<div class="rp-box bad"><div>${esc(err)}</div></div>` : ""}
      ${p.ok && p.tunnels.length ? `<p class="f3-note">Each tunnel is built again on the new IP, one after the other, a minute or two each: same name, same ports.</p>` : ""}
      <div class="rp-foot"><button type="button" class="sm" onclick="srvNewIpBack()">← Back</button><span class="sp"></span>${p.ok ? `<button type="button" class="sm pri" onclick="srvNewIpGo()">Change IP</button>` : `<button type="button" class="sm" onclick="srvNewIpAgain()">Check again</button>`}</div>`);
  }
  window.srvNewIpGo = async () => {
    if (!isOpen("plan")) return;
    NI.view = "going"; wait("Changing the IP…");
    try {
      const d = await call("");
      const name = d.name; NI.view = "run";
      win(`<div class="mut">You can close this window: the work goes on by itself.</div><div class="fix" id="ni-story"><div class="fx-line run"><i></i>Starting…</div></div>`);
      refresh();
      followStory(d.aid, document.getElementById("ni-story"), 4800).then(s => { toast(`${name}: ${(s.story || []).slice(-1)[0] || (s.ok ? "done" : "stopped")}`, s.ok ? "ok" : "bad"); refresh(); }).catch(() => {});
    } catch (err) { if (isOpen("going")) drawPlan(err.message); else toast(err.message, "bad"); }
  };
})();
