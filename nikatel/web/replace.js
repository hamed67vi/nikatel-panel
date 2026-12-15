/* Replace server (1.69.355; services/replace.py): the button beside "Add server" and "Replace this server…" in the menu of a server.
   ONE window from the first click to the end:  which server + the new IP  ->  Check  ->  what moves (tunnels, node, DNS, keys) and what stands in the way  ->  Replace  ->  the steps, tunnel by tunnel.
   The work runs on the panel: the window can be closed at any moment, the button of the bar shows how far it is and opens it again. */
(() => {
  "use strict";
  const RP = {run: null, history: [], late: [], at: 0, form: {old: 0, host: "", user: "root", port: 22}, plan: null, view: "", timer: 0, busy: false, told: ""};
  const ICON = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 8h13l-3.5-3.5M20 16H7l3.5 3.5"/></svg>';
  const isOpen = () => !!document.querySelector("#modal .rp-win");
  const left = r => r.steps.filter(s => s.state === "done").length;
  const servers = () => (state.serversCache || []).filter(s => s.enabled !== false).slice().sort((a, b) => (a.role === b.role ? 0 : a.role === "foreign" ? -1 : 1) || a.name.localeCompare(b.name));
  const win = (title, body) => { state.keepWin = true; state.open = null; state.nodeWin = state.nodeWin || {lab: 1}; showModal(`<b>${title}</b>`, `<div class="rp-win">${body}</div>`, "keep"); const m = document.querySelector("#modal .modal"); if (m) m.style.minHeight = ""; };      // (the next step may be shorter than the one before: the window follows)

  /* ---- the button of the bar: "Replace server", and while one runs its name and how far it is */
  const btnInner = () => {
    const r = RP.run;
    if (!r || r.status === "done") return `<span class="lab-ic">${ICON}</span><span class="lab-lb">Replace server</span>`;
    return `<span class="lab-ic">${ICON}</span><span class="lab-lb"><span>${r.status === "running" ? "Replacing" : "Replacement stopped"}</span> <b>${esc(r.old.name)}</b> <span class="rp-n">${left(r)}/${r.steps.length}</span></span>`;
  };
  const btnCls = () => "sm lab-add lab-rep" + (RP.run && RP.run.status === "running" ? " run" : RP.run && RP.run.status !== "done" ? " bad" : "");
  window.srvReplaceBtn = () => {      // (drawn with the bar; what the server knows is asked for in the background, every quarter of a minute at the most)
    if (Date.now() - RP.at > 15000) setTimeout(look, 0);
    return `<button id="rp-btn" class="${btnCls()}" onclick="srvReplace()" title="Put a new server in the place of one of these: its tunnels, its node, its DNS records and its name move to the new IP" aria-label="Replace server">${btnInner()}</button>`;
  };
  const drawBtn = () => { const b = document.getElementById("rp-btn"); if (b) { b.className = btnCls(); b.innerHTML = btnInner(); } };
  const take = d => { const was = RP.run; Object.assign(RP, {run: d.run, history: d.history || [], late: d.late || [], at: Date.now()}); drawBtn();
    if (was && was.status === "running" && d.run && d.run.id === was.id && d.run.status !== "running" && !isOpen() && RP.told !== was.id + d.run.status) { RP.told = was.id + d.run.status; toast(d.run.status === "done" ? `${d.run.old.name} is replaced: it runs on ${d.run.new.host} now` : `The replacement of ${d.run.old.name} stopped: ${d.run.why || "stopped by you"}`, d.run.status === "done" ? "ok" : "bad"); refresh(); } };
  async function look() {
    if (RP.busy) return; RP.busy = true;
    try { take(await api("/api/replace")); } catch (e) { RP.at = Date.now(); } finally { RP.busy = false; }
    clearTimeout(RP.timer);
    const watching = isOpen() && RP.view === "run";
    if (watching) drawRun();
    if (RP.run && RP.run.status === "running") RP.timer = setTimeout(look, watching ? 3000 : 15000);
  }

  /* ---- 1: which server, which address */
  window.srvReplace = async id => {
    if (RP.at === 0 || (RP.run && RP.run.status === "running")) await look();
    if (RP.run && RP.run.status !== "done") { openRun(); return; }
    if (id) RP.form.old = id;
    drawForm();
  };
  function drawForm(err) {
    RP.view = "form"; RP.plan = null;
    const f = RP.form, all = servers(), opt = s => `<option value="${+s.id}" ${s.id === f.old ? "selected" : ""}>${esc(s.name)} — ${esc(s.host)}</option>`, grp = (role, head) => { const l = all.filter(s => s.role === role); return l.length ? `<optgroup label="${head}">${l.map(opt).join("")}</optgroup>` : ""; };
    win("Replace a server", `<form class="frm srv-form2 srv-f3 rp-form" onsubmit="return srvReplaceCheck(event)">
      <section class="f3-sec">
        <label class="f3"><span>Server to be replaced</span><select name="old" required><option value="">Choose a server…</option>${grp("foreign", "Foreign servers")}${grp("iran", "Iran servers")}</select></label>
        <label class="f3"><span>IP of the new server</span><input name="host" required autocomplete="off" inputmode="decimal" pattern="[0-9]{1,3}([.][0-9]{1,3}){3}" value="${esc(f.host)}" placeholder="203.0.113.10"></label>
        <details class="rp-more"${f.user !== "root" || +f.port !== 22 ? " open" : ""}><summary>SSH user and port of the new server</summary><div class="f3-g2"><label class="f3"><span>User</span><input name="ssh_user" value="${esc(f.user)}"></label><label class="f3"><span>Port</span><input name="ssh_port" type="number" min="1" max="65535" value="${+f.port}"></label></div></details>
        <p class="f3-note">Its tunnels, its PasarGuard node, its DNS records, its SSH keys and its name move to the new server. First you see what would move: nothing is changed by Check.</p></section>
      ${err ? `<div class="rp-box bad"><div>${esc(err)}</div></div>` : ""}
      <div class="f3-foot">${RP.history.length ? `<span class="mut rp-last"><span>Last one</span> <b>${esc(RP.history[0].old)}</b> <span>${esc(RP.history[0].from)} → ${esc(RP.history[0].to)}</span></span>` : ""}<span class="sp"></span><button class="pri" type="submit">Check</button></div></form>`);
  }
  window.srvReplaceCheck = e => {
    e.preventDefault();
    const d = new FormData(e.target);
    Object.assign(RP.form, {old: +d.get("old"), host: String(d.get("host") || "").trim(), user: String(d.get("ssh_user") || "root").trim() || "root", port: +d.get("ssh_port") || 22});
    makePlan(); return false;
  };
  const planBody = () => ({old_id: RP.form.old, host: RP.form.host, ssh_user: RP.form.user, ssh_port: RP.form.port});
  async function makePlan() {
    RP.view = "wait";
    win("Replace a server", `<div class="fix"><div class="fx-line run"><i></i>Looking at both servers, the tunnels, the node and the DNS records… (a few seconds)</div></div>`);
    try { const p = await api("/api/replace/plan", {method: "POST", body: JSON.stringify(planBody())}); if (!isOpen() || RP.view !== "wait") return; RP.plan = p; drawPlan(); }
    catch (err) { if (isOpen() && RP.view === "wait") drawForm(err.message); }
  }

  /* ---- 2: the plan */
  const row = (k, v, sub) => `<div class="rp-row"><span class="rp-k">${k}</span><span class="rp-v">${v}</span>${sub ? `<small class="mut">${sub}</small>` : ""}</div>`;
  function drawPlan(err) {
    RP.view = "plan";
    const p = RP.plan, n = p.tunnels.length, many = p.tunnels.reduce((a, t) => a + (t.conns || 0), 0), iran = p.old.role === "iran";
    const box = (cls, head, list) => list.length ? `<div class="rp-box ${cls}"><b>${head}</b>${list.map(x => `<div>${esc(x)}</div>`).join("")}</div>` : "";
    const what = row("Tunnels", n ? `<b>${n}</b>` : '<span class="mut">none</span>', n ? p.tunnels.map(t => `<span class="rp-t ${["up", "degraded"].includes(t.state) ? "" : "bad"}">${esc(t.name)} <i>${esc(iran ? t.foreign : t.iran)}</i></span>`).join("") : "")
      + (iran ? "" : row("PasarGuard node", p.node ? `<b>${esc(p.node.name)}</b>` : '<span class="mut">none</span>', p.node ? `<span>made again on the new server with the same core config</span>` : ""))
      + row("DNS records", p.dns.length ? `<b>${p.dns.length}</b>` : '<span class="mut">none</span>', p.dns.map(d => `<span class="rp-t">${esc(d.fqdn)}</span>`).join(""))
      + (p.hosts.length ? row("Hosts of the panel", `<b>${p.hosts.length}</b>`, p.hosts.slice(0, 8).map(h => `<span class="rp-t">${esc(h.remark)}</span>`).join("")) : "")
      + row("SSH keys", p.keys ? `<b>${p.keys}</b>` : '<span class="mut">none</span>', "");
    win("Replace a server", `<div class="rp-head"><span><small>${esc(p.old.name)}</small><b class="mono">${esc(p.old.host)}</b></span><i>${ICON}</i><span><small>${p.new.country ? esc(p.new.country) : "New server"}</small><b class="mono">${esc(p.new.host)}</b></span></div>
      ${box("bad", "This stands in the way", p.problems)}
      <div class="rp-list">${what}</div>
      ${box("warn", "Good to know", p.warnings)}
      ${err ? `<div class="rp-box bad"><div>${esc(err)}</div></div>` : ""}
      ${p.ok ? `<form class="frm srv-form2 srv-f3 rp-form" onsubmit="return srvReplaceStart(event)">
        ${p.new.needs_password ? `<label class="f3"><span>SSH password of the new server</span><input name="password" type="password" autocomplete="new-password" required><small class="mut">Used once to put the panel's key on it, then forgotten.</small></label>` : ""}
        <label class="chk rp-tick"><input type="checkbox" name="remove_old" checked><span><span>At the end take the old server and its node off the panels</span> <small class="mut">nothing is cancelled at its provider</small></span></label>
        <p class="f3-note">${n ? (many ? `${many} connections are open now and none of them is cut: new ones go to the new server, the old ones end by themselves. ` : "") + "It takes one to two hours, because open connections are waited for. You can close this window." : "It takes a few minutes. You can close this window."}</p>
        <div class="f3-foot"><button type="button" onclick="srvReplaceBack()">← Back</button><span class="sp"></span><button class="pri" type="submit">Replace</button></div></form>`
      : `<div class="rp-foot"><button type="button" class="sm" onclick="srvReplaceBack()">← Back</button><span class="sp"></span><button type="button" class="sm" onclick="srvReplaceAgain()">Check again</button></div>`}`);
  }
  window.srvReplaceBack = () => drawForm();
  window.srvReplaceAgain = () => makePlan();
  window.srvReplaceStart = e => {
    e.preventDefault();
    const d = new FormData(e.target), body = {...planBody(), password: String(d.get("password") || ""), remove_old: !!d.get("remove_old")};
    go(body); return false;
  };
  async function go(body) {
    RP.view = "wait";
    win("Replace a server", `<div class="fix"><div class="fx-line run"><i></i>Logging in to the new server…</div></div>`);
    try { take(await api("/api/replace/start", {method: "POST", body: JSON.stringify(body)})); RP.form.host = ""; openRun(); refresh(); }
    catch (err) { if (isOpen() && RP.view === "wait" && RP.plan) drawPlan(err.message); else toast(err.message, "bad"); }
  }

  /* ---- 3: how far it is */
  function openRun() {
    const r = RP.run; if (!r) return;
    RP.view = "run";
    win(`Replacing ${esc(r.old.name)}`, `<div id="rp-live">${liveHtml(r)}</div><details class="rp-log"><summary>Every step</summary><div id="rp-story" class="fix"><div class="fx-line run"><i></i>Loading…</div></div></details>`);
    follow(r); clearTimeout(RP.timer); RP.timer = setTimeout(look, 3000);
  }
  const follow = r => { RP.aid = r.aid; if (r.aid) followStory(r.aid, document.getElementById("rp-story"), 20000).catch(() => {}); };
  function drawRun() {
    const r = RP.run, box = document.getElementById("rp-live"); if (!box) return;
    if (!r) { drawForm(); return; }
    const html = liveHtml(r); if (box.dataset.h !== html) { box.innerHTML = html; box.dataset.h = html; }
    if (r.aid !== RP.aid) follow(r);
  }
  function liveHtml(r) {
    const run = r.status === "running", done = r.status === "done";
    const steps = r.steps.map(s => `<li class="${s.state}"><i></i><span>${esc(s.label)}</span></li>`).join("");
    const tun = r.tunnels.map(t => `<div class="rp-tr ${t.phase === "done" ? "done" : t.phase === "wait" ? "wait" : "now"}"><b>${esc(t.name)}</b><small class="mut">${esc(t.iran)}</small><span>${esc(t.label)}</span>${t.left != null && ["drain", "clean", "undo"].includes(t.phase) ? `<em>${+t.left}</em>` : "<em></em>"}</div>`).join("");
    const say = done ? `<div class="rp-box ok"><b>Replaced</b><div>${esc(r.old.name)} runs on ${esc(r.new.host)} now.</div><div>The old machine can be cancelled at its provider.</div></div>`
      : !run ? `<div class="rp-box bad"><b>${r.status === "stopped" ? "Stopped by you" : "It stopped"}</b>${r.status === "stopped" ? "" : `<div>${esc(r.why)}</div>`}<div>${r.past ? "Some users ride a temporary tunnel to the new server: press Continue soon." : "The replacement cut nobody. Continue goes on from here."}</div></div>`
      : r.stopping ? `<div class="rp-box warn"><b>Stopping at the next safe place…</b><div>The tunnel in hand is put back or finished first, so no user is cut.</div></div>` : "";
    const btn = (fn, t, c = "") => `<button type="button" class="sm ${c}" onclick="${fn}">${t}</button>`;
    return `<div class="rp-head"><span><small>${esc(r.old.name)}</small><b class="mono">${esc(r.old.host)}</b></span><i>${ICON}</i><span><small>New server</small><b class="mono">${esc(r.new.host)}</b></span></div>
      ${say}<ol class="rp-steps">${steps}</ol>${tun ? `<div class="rp-tuns">${tun}</div>` : ""}
      <div class="rp-foot">${run ? '<small class="mut">You can close this window: the work goes on by itself.</small>' : ""}<span class="sp"></span>${run && !r.stopping ? btn("srvReplaceStop()", "Stop", "danger") : ""}${!run && !done ? (r.past ? "" : btn("srvReplaceClose()", "Give it up")) + btn("srvReplaceContinue()", "Continue", "pri") : ""}${done ? btn("srvReplaceClose()", "OK", "pri") : ""}</div>`;
  }
  const act = async what => { try { take(await api("/api/replace/" + what, {method: "POST"})); return true; } catch (e) { toast(e.message, "bad"); return false; } };
  window.srvReplaceStop = async () => { if (await gconfirm("Stop the replacement? The tunnel in hand is put back or finished first; nobody is cut, and Continue goes on later.") && await act("stop")) drawRun(); };
  window.srvReplaceContinue = async () => { if (await act("continue")) { openRun(); look(); } };
  window.srvReplaceClose = async () => {
    const r = RP.run, done = !r || r.status === "done";
    if (!done && !(await gconfirm("Give the replacement up? What has moved stays on the new server, the rest stays on the old one, and both servers stay in the list."))) return;
    if (await act("close")) { closeModal(); refresh(); }
  };
})();
