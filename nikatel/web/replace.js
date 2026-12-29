/* Replace server (1.69.355; services/replace.py): the button beside "Add server" and "Replace this server…" in the menu of a server.
   ONE window from the first click to the end:  which server + the new IP  ->  Check  ->  what moves (tunnels, node, DNS, keys) and what stands in the way  ->  Replace  ->  the steps, tunnel by tunnel.
   The work runs on the panel: the window can be closed at any moment, the button of the bar shows how far it is and opens it again. */
(() => {
  "use strict";
  const RP = {run: null, runs: [], cur: "", history: [], late: [], leaving: [], at: 0, form: {old: 0, host: "", user: "root", port: 22}, plan: null, view: "", timer: 0, busy: false, told: ""};
  const ICON = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 8h13l-3.5-3.5M20 16H7l3.5 3.5"/></svg>';
  const isOpen = () => !!document.querySelector("#modal .rp-win");
  const quick = () => { try { return localStorage.getItem("nk.rpquick") === "1"; } catch (e) { return false; } };      // (the tick "a quarter of an hour" is remembered in this browser)
  const left = r => r.steps.filter(s => s.state === "done").length;
  /* (1.69.427; the owner, 2026-12-29: "let me replace several servers at the same time") `RP.runs` = every replacement in hand; `RP.run` = the one the window shows (`RP.cur`), else the first that is not finished. */
  const inHand = () => RP.runs.filter(r => r.status !== "done");
  const pick = () => RP.runs.find(r => r.id === RP.cur) || inHand()[0] || RP.runs[0] || null;
  const servers = () => (state.serversCache || []).filter(s => s.enabled !== false).slice().sort((a, b) => (a.role === b.role ? 0 : a.role === "foreign" ? -1 : 1) || a.name.localeCompare(b.name));
  const win = (title, body) => { state.keepWin = true; state.open = null; state.nodeWin = state.nodeWin || {lab: 1}; showModal(`<b>${title}</b>`, `<div class="rp-win">${body}</div>`, "keep"); const m = document.querySelector("#modal .modal"); if (m) m.style.minHeight = ""; };      // (the next step may be shorter than the one before: the window follows)

  /* ---- the button of the bar: "Replace server", and while one runs its name and how far it is */
  const btnInner = () => {
    const all = inHand(), going = all.filter(x => x.status === "running").length, r = all[0];
    if (all.length > 1) return `<span class="lab-ic">${ICON}</span><span class="lab-lb"><span>${going ? "Replacing" : "Replacements stopped"}</span> <b>${all.length} servers</b>${going && going < all.length ? ` <span class="rp-n">${all.length - going} stopped</span>` : ""}</span>`;
    if (!r) return `<span class="lab-ic">${ICON}</span><span class="lab-lb">Replace server</span>`;
    return `<span class="lab-ic">${ICON}</span><span class="lab-lb"><span>${r.status === "running" ? "Replacing" : "Replacement stopped"}</span> <b>${esc(r.old.name)}</b> <span class="rp-n">${left(r)}/${r.steps.length}</span></span>`;
  };
  const btnCls = () => "sm lab-add lab-rep" + (RP.runs.some(r => r.status === "running") ? " run" : inHand().length ? " bad" : "");
  window.srvReplaceBtn = () => {      // (drawn with the bar; what the server knows is asked for in the background, every quarter of a minute at the most)
    if (Date.now() - RP.at > 15000) setTimeout(look, 0);
    return `<button id="rp-btn" class="${btnCls()}" onclick="srvReplace()" title="Put a new server in the place of one of these: its tunnels, its node, its DNS records and its name move to the new IP" aria-label="Replace server">${btnInner()}</button>`;
  };
  const drawBtn = () => { const b = document.getElementById("rp-btn"); if (b) { b.className = btnCls(); b.innerHTML = btnInner(); } };
  const take = d => {
    const before = RP.runs;
    RP.runs = d.runs || (d.run ? [d.run] : []);
    Object.assign(RP, {run: pick(), history: d.history || [], late: d.late || [], leaving: d.leaving || [], at: Date.now()}); drawBtn();
    for (const was of before) {      // one that has just ended, while its window is not on the page: said once
      const now = RP.runs.find(r => r.id === was.id), key = was.id + (now ? now.status : "");
      if (was.status !== "running" || !now || now.status === "running" || (isOpen() && RP.view === "run" && RP.cur === was.id) || RP.told.includes(key)) continue;
      RP.told += " " + key;
      toast(now.status === "done" ? `${now.old.name} is replaced: it runs on ${now.new.host} now` : `The replacement of ${now.old.name} stopped: ${now.why || "stopped by you"}`, now.status === "done" ? "ok" : "bad"); refresh();
    }
  };
  async function look() {
    if (RP.busy) return; RP.busy = true;
    try { take(await api("/api/replace")); } catch (e) { RP.at = Date.now(); } finally { RP.busy = false; }
    clearTimeout(RP.timer);
    const watching = isOpen() && (RP.view === "run" || RP.view === "list");
    if (watching) (RP.view === "list" ? drawList : drawRun)();
    if (RP.runs.some(r => r.status === "running")) RP.timer = setTimeout(look, watching ? 3000 : window.dockHas && dockHas("rp") ? 5000 : 15000);
  }

  /* ---- 1: which server, which address */
  window.srvReplace = async id => {
    if (window.dockDropKey) dockDropKey("rp");      // (its chip at the bottom of the page goes: the window is open again)
    if (RP.at === 0 || RP.runs.some(r => r.status === "running")) await look();
    const mine = id ? RP.runs.find(r => r.old.id === id || r.new.id === id) : null, all = inHand();
    if (mine) { openRun(mine.id); return; }      // (from the menu of a server that is being replaced: its own window)
    if (!id && all.length === 1) { openRun(all[0].id); return; }
    if (!id && all.length > 1) { drawList(); return; }
    if (id) RP.form.old = id;
    drawForm();
  };
  /* ---- 0: the replacements in hand, when there are several: one row each, a click opens its steps */
  const listHtml = () => {
    const rows = RP.runs.map(r => {
      const run = r.status === "running", done = r.status === "done", s = r.steps.find(x => x.state === "now" || x.state === "bad");
      return `<div class="rp-tr rp-pick ${done ? "done" : run ? "now" : "bad"}" role="button" tabindex="0" onclick="srvReplaceOpen('${esc(r.id)}')"><b>${esc(r.old.name)}</b><small class="mut mono">${esc(r.new.host)}</small><span>${done ? "Replaced" : run ? esc(s ? s.label : "Running") : r.status === "stopped" ? "Stopped by you" : "It stopped"}</span><em>${left(r)}/${r.steps.length}</em>${run ? "<i></i>" : `<button type="button" class="sm rp-drop" title="${done ? "Take it off this list" : "Give this replacement up and take it off the list"}" onclick="event.stopPropagation(); srvReplaceDrop('${esc(r.id)}')">Remove</button>`}</div>`;
    }).join("");
    return `<p class="f3-note">These replacements work at the same time, each on its own servers. Click one to see its steps.</p><div class="rp-tuns">${rows}</div>
      <div class="rp-foot"><small class="mut">You can close this window: the work goes on by itself.</small><span class="sp"></span><button type="button" class="sm pri" onclick="srvReplaceNew()">Replace another server</button></div>`;
  };
  function drawList() {
    if (!RP.runs.length) { drawForm(); return; }
    const html = listHtml(), box = RP.view === "list" ? document.getElementById("rp-list") : null;
    RP.view = "list";
    if (box) { if (box.dataset.h !== html) { box.innerHTML = html; box.dataset.h = html; } return; }
    win("Replace server", `<div id="rp-list">${html}</div>`);
  }
  window.srvReplaceOpen = id => openRun(id);
  window.srvReplaceNew = () => drawForm();
  window.srvReplaceAll = () => drawList();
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
      <div class="f3-foot">${RP.runs.length ? `<button type="button" onclick="srvReplaceAll()">← In hand (${RP.runs.length})</button>` : ""}${RP.history.length ? `<span class="mut rp-last"><span>Last one</span> <b>${esc(RP.history[0].old)}</b> <span>${esc(RP.history[0].from)} → ${esc(RP.history[0].to)}</span></span>` : ""}<span class="sp"></span><button class="pri" type="submit">Check</button></div></form>`);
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
        ${n && !iran ? `<label class="chk rp-tick"><input type="checkbox" name="quick"${quick() ? " checked" : ""}><span><span>Wait a quarter of an hour for open connections, not half an hour</span> <small class="mut">what is still open on an old tunnel then reconnects once, through the new server</small></span></label>` : ""}
        <p class="f3-note">${n ? (many ? `${many} connections are open now: new ones go to the new server at once, the open ones are given time to end by themselves. ` : "") + (iran ? "It takes one to two hours, because open connections are waited for." : "It takes about three quarters of an hour: the open connections of the old tunnels are waited for, half an hour at the most.") + " You can close this window." : "It takes a few minutes. You can close this window."}</p>
        <div class="f3-foot"><button type="button" onclick="srvReplaceBack()">← Back</button><span class="sp"></span><button class="pri" type="submit">Replace</button></div></form>`
      : `<div class="rp-foot"><button type="button" class="sm" onclick="srvReplaceBack()">← Back</button><span class="sp"></span><button type="button" class="sm" onclick="srvReplaceAgain()">Check again</button></div>`}`);
  }
  window.srvReplaceBack = () => drawForm();
  window.srvReplaceAgain = () => makePlan();
  window.srvReplaceStart = e => {
    e.preventDefault();
    const d = new FormData(e.target), body = {...planBody(), password: String(d.get("password") || ""), remove_old: !!d.get("remove_old"), quick: !!d.get("quick")};
    try { localStorage.setItem("nk.rpquick", body.quick ? "1" : "0"); } catch (err) { /* private mode */ }
    go(body); return false;
  };
  async function go(body) {
    RP.view = "wait";
    win("Replace a server", `<div class="fix"><div class="fx-line run"><i></i>Logging in to the new server…</div></div>`);
    try { const d = await api("/api/replace/start", {method: "POST", body: JSON.stringify(body)}); take(d); RP.form.host = ""; openRun(d.id); refresh(); }
    catch (err) { if (isOpen() && RP.view === "wait" && RP.plan) drawPlan(err.message); else toast(err.message, "bad"); }
  }

  /* ---- 3: how far it is */
  function openRun(id) {
    if (id) RP.cur = id;
    const r = RP.run = pick(); if (!r) return;
    RP.cur = r.id; RP.view = "run";
    win(`Replacing ${esc(r.old.name)}`, `<div id="rp-live">${liveHtml(r)}</div><details class="rp-log"><summary>Every step</summary><div id="rp-story" class="fix"><div class="fx-line run"><i></i>Loading…</div></div></details>`);
    follow(r); clearTimeout(RP.timer); RP.timer = setTimeout(look, 3000);
  }
  const follow = r => { RP.aid = r.aid; if (r.aid) followStory(r.aid, document.getElementById("rp-story"), 20000).catch(() => {}); };
  function drawRun() {
    const r = RP.runs.find(x => x.id === RP.cur) || null, box = document.getElementById("rp-live"); if (!box) return;
    if (!r) { if (RP.runs.length) drawList(); else drawForm(); return; }      // (put away from another window)
    const html = liveHtml(r); if (box.dataset.h !== html) { box.innerHTML = html; box.dataset.h = html; }
    if (r.aid !== RP.aid) follow(r);
  }
  const gone = r => {      // (1.69.423) the old server leaves the list by itself when the DNS change has reached everybody: the window does not wait for it
    const x = (RP.leaving || []).find(v => v.host === r.old.host);
    return x ? `<div>The old server stays in the list as ${esc(x.name)} for ${x.mins > 0 ? `about ${+x.mins} more minute(s)` : "a moment"}, for the devices that still hold the old address; then it leaves by itself.</div><div>After that the old machine can be cancelled at its provider.</div>` : "<div>The old machine can be cancelled at its provider.</div>";
  };
  function liveHtml(r) {
    const run = r.status === "running", done = r.status === "done";
    const steps = r.steps.map(s => `<li class="${s.state}"><i></i><span>${esc(s.label)}</span></li>`).join("");
    const tun = r.tunnels.map(t => `<div class="rp-tr ${t.phase === "done" ? "done" : t.phase === "wait" ? "wait" : "now"}"><b>${esc(t.name)}</b><small class="mut">${esc(t.iran)}</small><span>${esc(t.label)}</span>${t.left != null && (t.helper || ["drain", "clean", "undo"].includes(t.phase)) ? `<em>${+t.left}</em>` : "<em></em>"}</div>`).join("");
    const say = done ? `<div class="rp-box ok"><b>Replaced</b><div>${esc(r.old.name)} runs on ${esc(r.new.host)} now.</div>${gone(r)}${r.tunnels.some(t => t.helper) ? "<div>The helper tunnels leave by themselves when the connections that are open on them have ended, half an hour at the most.</div>" : ""}</div>`
      : !run ? `<div class="rp-box bad"><b>${r.status === "stopped" ? "Stopped by you" : "It stopped"}</b>${r.status === "stopped" ? "" : `<div>${esc(r.why)}</div>`}<div>${r.past ? "Some users ride a temporary tunnel to the new server: press Continue soon." : "The replacement cut nobody. Continue goes on from here."}</div></div>`
      : r.stopping ? `<div class="rp-box warn"><b>Stopping at the next safe place…</b><div>The tunnel in hand is put back or finished first, so no user is cut.</div></div>` : "";
    const btn = (fn, t, c = "") => `<button type="button" class="sm ${c}" onclick="${fn}">${t}</button>`;
    return `<div class="rp-head"><span><small>${esc(r.old.name)}</small><b class="mono">${esc(r.old.host)}</b></span><i>${ICON}</i><span><small>New server</small><b class="mono">${esc(r.new.host)}</b></span></div>
      ${say}<ol class="rp-steps">${steps}</ol>${tun ? `<div class="rp-tuns">${tun}</div>` : ""}
      <div class="rp-foot">${RP.runs.length > 1 ? btn("srvReplaceAll()", `← All ${RP.runs.length}`) : ""}${btn("srvReplaceNew()", "Replace another server")}${run ? '<small class="mut">You can close this window: the work goes on by itself.</small>' : ""}<span class="sp"></span>${run && !r.stopping && r.can_skip ? btn("srvReplaceSkip()", "Skip the wait") : ""}${run && !r.stopping ? btn("srvReplaceStop()", "Stop", "danger") : ""}${!run && !done ? (r.past ? "" : btn("srvReplaceClose()", "Give it up")) + btn("srvReplaceContinue()", "Continue", "pri") : ""}${done ? btn("srvReplaceClose()", "OK", "pri") : ""}</div>`;
  }
  const act = async what => { try { take(await api("/api/replace/" + what + "?id=" + encodeURIComponent(RP.cur || ""), {method: "POST"})); return true; } catch (e) { toast(e.message, "bad"); return false; } };
  window.srvReplaceStop = async () => { if (await gconfirm("Stop the replacement? The tunnel in hand is put back or finished first; nobody is cut, and Continue goes on later.") && await act("stop")) drawRun(); };
  window.srvReplaceSkip = async () => {      // (the owner, 2026-12-22: an optional skip - the tunnel changes at once, the open connections are not waited for)
    const r = RP.run, n = r ? r.tunnels.filter(t => ["drain", "undo"].includes(t.phase)).reduce((a, t) => a + (+t.left || 0), 0) : 0;
    if (await gconfirm(`Skip the wait? ${n ? `${n} connection(s) that are` : "The connections that are"} still open are cut now and reconnect through the new server. A tunnel whose turn comes later waits as always.`) && await act("skip")) drawRun();
  };
  window.srvReplaceContinue = async () => { if (await act("continue")) { openRun(); look(); } };
  /* (1.69.430; the owner, 2026-12-29, with a picture of two rows "It stopped": "they gave an error and here nothing can be removed - make it so that we can skip it from here, remove it, and press Replace again")
     a row of the list that is not running has its own Remove: the same as "Give it up" / "OK" inside it, without opening it. The panel refuses while customers stand on a temporary tunnel of it. */
  window.srvReplaceDrop = async id => {
    const r = RP.runs.find(x => x.id === id);
    if (!r || r.status === "running") return;
    if (r.status !== "done" && !(await gconfirm(`Take the replacement of ${r.old.name} off the list? What has moved stays on the new server, the rest stays on the old one, and both servers stay in the list. After that you can start it again.`))) return;
    try { take(await api("/api/replace/close?id=" + encodeURIComponent(id), {method: "POST"})); } catch (e) { toast(e.message, "bad"); return; }
    if (RP.runs.length) drawList(); else closeModal();
    refresh();
  };
  window.srvReplaceClose = async () => {
    const r = RP.run, done = !r || r.status === "done";
    if (!done && !(await gconfirm("Give the replacement up? What has moved stays on the new server, the rest stays on the old one, and both servers stay in the list."))) return;
    if (await act("close")) { if (RP.runs.length) drawList(); else closeModal(); refresh(); }
  };
  /* ---- the chip at the bottom of the page (1.69.365; the owner, 2026-12-22, with a picture of three "Replacing TR2" chips: every minimise made one more, because the button of the bar opens a NEW window).
     The window of a replacement has ONE chip (app.js `minModal` keeps one per kind); the chip says how far the replacement is NOW - from what the panel says, not from the copy of the window that was put away -
     and a click opens the window as it is now. A form or a plan that was put away comes back as it was. */
  (window.DOCK_LIVE = window.DOCK_LIVE || {}).rp = {
    status() {
      if (RP.view === "list") { const all = RP.runs, going = all.filter(x => x.status === "running").length; return all.length ? {run: going > 0, bad: !going && inHand().length > 0, text: `${all.length} replacements · ${going} running`} : null; }
      const r = RP.run; if (!r || RP.view !== "run") return null;
      const run = r.status === "running", done = r.status === "done", t = r.tunnels.find(x => !["done", "wait"].includes(x.phase)), s = r.steps.find(x => x.state === "now" || x.state === "bad");
      const now = t ? `${t.name}: ${t.left != null && ["drain", "undo"].includes(t.phase) ? `${+t.left} open · ` : ""}${t.label}` : s ? s.label : "";
      const text = done ? `${r.old.name} runs on ${r.new.host} now` : run ? `${left(r)}/${r.steps.length} · ${now}` : r.status === "stopped" ? "Stopped by you" : `It stopped: ${r.why || ""}`;
      return {run, bad: !run && !done, text: text.slice(0, 90)};
    },
    open() { if (RP.view === "list" && RP.runs.length) { RP.view = ""; drawList(); look(); return true; } if (!RP.run || RP.view !== "run") return false; openRun(); look(); return true; },
    back() { if (RP.view === "wait") { if (RP.form.old && RP.form.host) makePlan(); else drawForm(); } else if (RP.view === "run" || RP.view === "list") look(); },
  };
})();
