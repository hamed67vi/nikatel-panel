/* The Outbounds tab of Network (1.69.454; the owner, 2027-01-02: "very simple ... show live how much each carries, its volume and whether it is connected, and it switches by itself"): the ways abroad of the national doors.
   One card on top (connected or not, the bandwidth now, how they are used), one row per outbound, one button to add. The page asks every four seconds while it is open; nothing here makes a test.
   Routes used: GET /api/natout, POST|PATCH|DELETE /api/natout/outs, PUT /api/natout/mode. Uses the helpers of app.js: $, api, esc, toast, gconfirm, showModal, hideModal, PAGES, state, sub. */
const no = {d: null, t: 0, was: ""};
const noErr = e => toast("✕ " + e.message, "bad");
const noBit = b => b >= 1e6 ? [(b / 1e6).toFixed(b >= 1e8 ? 0 : 1), "Mbit/s"] : [Math.round(b / 1e3), "Kbit/s"];
const noGb = b => b >= 1073741824 ? (b / 1073741824).toFixed(b >= 107374182400 ? 0 : 2) + " GB" : Math.round(b / 1048576) + " MB";
const noAgo = s => s < 90 ? "just now" : s < 5400 ? Math.round(s / 60) + " min ago" : s < 172800 ? Math.round(s / 3600) + " h ago" : Math.round(s / 86400) + " d ago";
const noName = o => o.name || "Outbound " + (o.no || "?");
const noSend = (path, method, body) => api("/api/natout" + path, {method, body: body == null ? undefined : JSON.stringify(body)});

function noRow(o, d) {
  const top = Math.max(...d.outs.map(x => Math.max(x.bps, x.best)), 1), [n, u] = noBit(o.bps), v = o.volume, left = v ? Math.max(0, v.total - v.used) : 0, part = o.ok && o.seen.some(s => s.ok === false);
  const [cls, word] = !o.on ? ["off", "off"] : o.ok === null ? ["unk", "not known"] : !o.ok ? ["bad", "cut"] : ["ok", "connected"];
  return `<div class="no-row ${cls}"><i class="no-dot"></i>
    <div class="no-who"><b>${esc(noName(o))}</b><span class="num mut">${esc(o.key)}</span></div>
    <div class="no-st"><span class="pill ${cls === "ok" ? "ok" : cls === "bad" ? "err" : ""}">${word}</span>${part ? `<span class="mut">from ${esc(o.seen.filter(s => s.ok).map(s => s.server).join(", "))} only</span>` : o.ok === false && o.on && o.cut_at ? `<span class="mut">${noAgo(d.now - o.cut_at)}</span>` : ""}</div>
    <div class="no-bw"><div><b class="num">${n}</b> <span class="mut">${u}</span></div><div class="no-bar"><i style="width:${Math.round(100 * o.bps / top)}%"></i></div><span class="mut">${o.best ? "Most seen: " + noBit(o.best).join(" ") : ""}</span></div>
    <div class="no-vol">${v ? `<div><b class="num">${noGb(left)}</b> <span class="mut">left of ${noGb(v.total)}</span></div><div class="no-bar ${left < v.total * .1 ? "low" : ""}"><i style="width:${Math.min(100, Math.round(100 * v.used / v.total))}%"></i></div>` : `<div><b class="num">${noGb(o.total)}</b> <span class="mut">used</span></div>`}<span class="mut">Today: ${noGb(o.today)}</span></div>
    <label class="srv-sw ${o.on ? "on" : ""}" title="${o.on ? "Switch off" : "Switch on"}"><input type="checkbox" ${o.on ? "checked" : ""} ${d.busy.on ? "disabled" : ""} onchange="noOn('${esc(o.key)}', this.checked)"><i></i></label>
    <button class="sm no-more" onclick="noEdit('${esc(o.key)}')" title="Name, volume, remove">⋯</button></div>`;
}

function noHtml(d) {
  if (!d.doors.length) return `<div class="card"><h3>Outbounds</h3><div class="mut">No door is set up yet.</div></div>`;
  const live = d.outs.filter(o => o.on && o.ok), [n, u] = noBit(d.bps), lost = d.doors.filter(x => x.error), old = d.at && d.now - d.at > 90;
  const say = !d.at ? ["unk", "Reading the doors…"] : live.length ? ["ok", "Connected"] : d.outs.some(o => o.on && o.ok === false) ? ["bad", d.backup ? "All are cut, the slow backup line carries the customers" : "All are cut"] : ["unk", "Not known"];
  return `<div class="card no-top"><div class="no-now"><i class="no-dot ${say[0]}"></i><div><div class="mut">${say[1]}</div><div class="no-big"><b class="num">${n}</b> <span>${u}</span></div></div></div>
    <div class="no-facts"><span class="mut">Connected <b class="num">${live.length} / ${d.outs.filter(o => o.on).length}</b></span>${d.backup === null ? "" : `<span class="mut">Backup line: ${d.backup ? "ready" : "does not answer"}</span>`}${lost.length ? `<span class="mut" title="${esc(lost.map(x => x.name + ": " + x.error).join(" · "))}">No answer now from ${esc(lost.map(x => x.name).join(", "))}</span>` : old ? `<span class="mut">Read ${noAgo(d.now - d.at)}</span>` : ""}</div>
    <div class="ap-ttabs no-mode">${[["switch", "Switch by itself", "The quickest connected outbound carries everybody; when it is cut, the next one takes over within seconds"], ["share", "Share the load", "Every connected outbound gets its turn; one that is cut is left out by itself"]].map(([k, t, h]) => `<button class="${d.mode === k ? "on" : ""}" ${d.busy.on ? "disabled" : ""} title="${h}" onclick="noMode('${k}')">${t}</button>`).join("")}</div>
    <button class="primary" ${d.busy.on ? "disabled" : ""} onclick="noAdd()">＋ Add outbound</button></div>
  ${d.busy.on ? `<div class="card no-busy"><span class="no-spin"></span><span>${esc(d.busy.what)}</span><span class="mut">about a minute</span></div>` : d.busy.error ? `<div class="card no-busy bad"><span>✕ ${esc(d.busy.error)}</span></div>` : ""}
  <div class="card no-list">${d.outs.map(o => noRow(o, d)).join("") || `<div class="mut">${d.at ? "No outbound yet." : "Reading the doors…"}</div>`}</div>`;
}

const noHere = () => state.page === "tunnels" && sub("tunnels") === "outs";
function noDraw() { const v = $("#page"); if (!v || !noHere() || !no.d) return; if (!v.querySelector(":scope > .natout")) v.innerHTML = '<div class="natout"></div>'; const h = noHtml(no.d), box = v.querySelector(".natout"); if (h !== no.was || !box.firstChild) { no.was = h; morphHtml(box, h); } }
async function noTick() { if (!noHere()) { clearInterval(no.t); no.t = 0; return; } if (document.hidden) return; try { no.d = await api("/api/natout"); noDraw(); } catch (e) { /* the next turn asks again */ } }
window.noPage = async () => { no.d = await api("/api/natout"); noDraw(); if (!no.t) no.t = setInterval(noTick, 4000); };

const noDo = async (f, close) => { try { await f(); if (close) hideModal(); await noTick(); } catch (e) { noErr(e); noTick(); } };
window.noMode = k => { if (no.d.mode !== k) noDo(() => noSend("/mode", "PUT", {mode: k})); };
window.noOn = async (key, on) => {
  const o = no.d.outs.find(x => x.key === key);
  if (!on && !await gconfirm(`Switch off ${noName(o)}? Its customers go to the other outbounds.`)) return noDraw(no.was = "");
  noDo(() => noSend("/outs", "PATCH", {key, on}));
};
const noFields = (o = {}) => `<label>Name<input id="no-name" maxlength="40" value="${esc(o.name || "")}" placeholder="optional"></label>
  <label>Volume in GB<input id="no-gb" type="number" min="0" step="any" value="${o.gb || ""}" placeholder="optional"></label>
  <label>Subscription link, to read the volume by itself<input id="no-sub" maxlength="1000" placeholder="${o.has_sub ? "saved; type a new one to change it" : "optional"}"></label>`;
window.noAdd = () => showModal("<b>Add outbound</b>", `<div class="no-form"><label>Config link<textarea id="no-link" rows="4" placeholder="vless:// vmess:// trojan:// ss://" spellcheck="false"></textarea></label>${noFields()}
  <button class="primary" onclick="noAddGo()">Add</button></div>`);
window.noAddGo = () => { const link = $("#no-link").value.trim(); if (!link) return toast("✕ Paste the config link first", "bad"); noDo(() => noSend("/outs", "POST", {link, name: $("#no-name").value, gb: +$("#no-gb").value || 0, sub: $("#no-sub").value}), true); };
window.noEdit = key => { const o = no.d.outs.find(x => x.key === key); showModal(`<b>${esc(noName(o))}</b>`, `<div class="no-form">${noFields(o)}<div class="no-btns"><button class="primary" onclick="noEditGo('${esc(key)}')">Save</button><button class="danger" onclick="noDrop('${esc(key)}')">Remove</button></div></div>`); };
window.noEditGo = key => { const s = $("#no-sub").value.trim(); noDo(() => noSend("/outs", "PATCH", {key, name: $("#no-name").value, gb: +$("#no-gb").value || 0, ...(s ? {sub: s} : {})}), true); };
window.noDrop = async key => { const o = no.d.outs.find(x => x.key === key); if (!await gconfirm(`Remove ${noName(o)}? You need its link to add it again.`)) return; noDo(() => noSend("/outs?key=" + encodeURIComponent(key), "DELETE"), true); };
