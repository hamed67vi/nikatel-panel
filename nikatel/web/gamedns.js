/* The Gaming DNS page (1.69.373; the owner, 2026-12-22: "build it, and build a management page for it in the monitor panel too"): the nodes (an Iran server that answers the customers + the foreign
   server it leaves through), the customers (a personal link each, on which a customer registers the address of his own line), and the names of the games.
   The page is one strip (how the service is) and four tabs: the customers first - that is the daily work - then the nodes, the names of the games and what holds misuse back.
   Routes used: GET|PUT /api/gamedns, GET /api/gamedns/customers/{id}, POST /api/gamedns/cert, POST /api/gamedns/nodes, DELETE /api/gamedns/nodes/{id}, POST /api/gamedns/customers, PUT|DELETE /api/gamedns/customers/{id}, GET /api/servers.
   Uses the helpers of app.js: $, api, esc, toast, gconfirm, showModal, hideModal, refresh, PAGES, state. */
const gd = {d: null, servers: [], q: "", tab: "customers", filter: "all", sort: "new", show: 100};
const gdErr = e => toast("✕ " + e.message, "bad");
const gdN = v => Number(v || 0).toLocaleString("en-US");
const gdBytes = b => b >= 1073741824 ? (b / 1073741824).toFixed(2) + " GB" : b >= 1048576 ? (b / 1048576).toFixed(1) + " MB" : b >= 1024 ? Math.round(b / 1024) + " KB" : (b || 0) + " B";
const gdDay = ts => ts ? new Date(ts * 1000).toLocaleDateString(undefined, {year: "numeric", month: "short", day: "numeric"}) : "no end";
const gdLeft = c => !c.until ? "" : c.until < Date.now() / 1000 ? "ran out" : Math.ceil((c.until - Date.now() / 1000) / 86400) + " d left";
const gdAgo = ts => { if (!ts) return "never"; const s = Date.now() / 1000 - ts; return s < 120 ? "now" : s < 3600 ? Math.round(s / 60) + " min" : s < 86400 ? Math.round(s / 3600) + " h" : Math.round(s / 86400) + " d"; };
const gdUser = c => "NIKA-" + String(c.id).padStart(4, "0");          // the name the customer sees on his own page (the node makes it the same way)
const gdSend = (path, method, body) => api(path, {method, body: body == null ? undefined : JSON.stringify(body)});
const GD_FLAG = {heavy: ["heavy", "Carried much today (the number is on the tab Protection)"], capped: ["capped", "Used up his share of today: his games go his own way until tomorrow"],
  moves: ["addresses", "Changed his address often today: a link that is passed around looks like this"], limited: ["held back", "A limit held him back many times today: a flood, or a program that asks without end"]};
const GD_FILTER = {all: ["All", () => true], live: ["Active", c => c.live], ended: ["Ran out", c => c.until && c.until < Date.now() / 1000], off: ["Off or blocked", c => c.off || c.blocked],
  noip: ["No address yet", c => !(c.ips || []).length], look: ["To look at", c => (c.flags || []).length], soon: ["Ends within 3 days", c => c.live && c.until && c.until - Date.now() / 1000 < 259200]};
const GD_SORT = {new: ["Newest", (a, b) => b.id - a.id], today: ["Use today", (a, b) => b.today - a.today], d30: ["Use in 30 days", (a, b) => b.d30 - a.d30], end: ["Ends first", (a, b) => (a.until || 9e12) - (b.until || 9e12)],
  seen: ["Seen last", (a, b) => b.last - a.last], name: ["Name", (a, b) => a.name.localeCompare(b.name)]};

window.gdPage = async () => {
  const [d, s] = await Promise.all([api("/api/gamedns"), gd.servers.length ? Promise.resolve(null) : api("/api/servers")]);
  gd.d = d;
  if (s) gd.servers = Array.isArray(s) ? s : (s.servers || []);
  if (!document.querySelector(".gamedns input:focus, .gamedns textarea:focus, .gamedns select:focus")) gdDraw();          // (something being typed or chosen is not redrawn away by the page's own round)
};

function gdTop(d) {
  const run = d.nodes.filter(n => n.active && !n.error).length, live = d.customers.filter(c => c.live).length, look = d.customers.filter(c => (c.flags || []).length).length;
  const sum = k => d.customers.reduce((a, c) => a + (c[k] || 0), 0);
  return `<div class="card" style="display:flex;align-items:center;gap:8px 10px;flex-wrap:wrap;padding:10px 14px;margin-bottom:10px">
    <button class="sm" onclick="gdOnOff()" title="Off: no customer is let in; the nodes keep running">${d.on ? "Service is on" : "Service is OFF"}</button>
    <span class="pill ${!d.nodes.length ? "" : run === d.nodes.length ? "ok" : "err"}">${d.nodes.length ? `${run} of ${d.nodes.length} nodes running` : "no node yet"}</span>
    <span class="pill ${d.cert.ready ? "ok" : ""}" title="The customers' page">${esc(d.cert.ready ? "https://" + d.page_host : d.dns[0] ? "http://" + d.dns[0] : "no page yet")}</span>
    <span class="pill ${d.bot && d.bot_error ? "err" : d.bot ? "ok" : ""}" title="${esc(d.bot_error || "")}">${d.bot ? (d.bot_error ? "shop bot: not read" : `shop bot: ${d.bot_rows} sold`) : "shop bot: off"}</span>
    <span style="flex:1"></span>
    <span class="mut">Active <b class="num">${live}</b> of ${d.customers.length} · today <b class="num">${gdBytes(sum("today"))}</b> · 30 days <b class="num">${gdBytes(sum("d30"))}</b>${look ? ` · <a class="lnk" onclick="gdGo('customers','look')">to look at <b>${look}</b></a>` : ""}</span></div>
  <div class="tabs" style="margin:0 0 10px">${[["customers", "Customers"], ["nodes", "Nodes"], ["games", "Games"], ["guard", "Protection"]].map(([k, t]) => `<button class="${gd.tab === k ? "on" : ""}" onclick="gdGo('${k}')">${t}</button>`).join("")}</div>`;
}

function gdNodes(d) {
  const rows = d.nodes.map(n => `<tr class="${n.error ? "down" : n.active ? "up" : ""}">
    <td><span class="name">${esc(n.server)}</span> <span class="num">${esc(n.address)}</span> <span class="mut">→ ${esc(n.exit)}</span></td>
    <td>${n.error ? `<span class="pill err" title="${esc(n.error)}">${esc(n.error.length > 46 ? n.error.slice(0, 44) + "…" : n.error)}</span>` : n.active ? `<span class="pill ok">running</span>${n.current ? "" : ` <span class="pill">updating</span>`}` : `<span class="pill">not read yet</span>`}</td>
    <td class="num" title="DNS questions answered since the service started; in brackets those for a game">${gdN(n.queries)} (${gdN(n.game_queries)})</td>
    <td class="num" title="Connections carried abroad since the service started · open now · questions and connections of strangers that got no answer">${gdN(n.carried)} · ${gdN(n.open)} · ${gdN(n.refused)}</td>
    <td class="num">${gdBytes(n.bytes)}</td>
    <td><button class="sm" onclick="gdNodeAgain(${n.server_id}, ${n.exit_server_id})" title="Write the program and its files on this server and its exit again">Install again</button> <button class="sm" onclick="gdNodeRemove(${n.server_id})">Remove</button></td></tr>`).join("");
  return `<div class="card"><h3>Nodes<span class="sp"></span><button class="sm" onclick="gdNodeAdd()">＋ Add node</button></h3>
    ${d.nodes.length ? `<table class="tbl"><colgroup><col style="width:32%"><col style="width:17%"><col style="width:13%"><col style="width:13%"><col style="width:8%"><col style="width:17%"></colgroup><thead><tr><th>Iran server → leaves through</th><th>State</th><th>Questions</th><th>Carried · open · refused</th><th>Traffic</th><th></th></tr></thead><tbody>${rows}</tbody></table>
      <div class="mut">The customers type these addresses as their DNS: <b class="num">${d.dns.map(esc).join(" , ")}</b></div>
      <div class="mut" style="margin-top:6px">The customers' page: <b class="num">${esc(d.cert.ready ? "https://" + d.page_host : "http://" + (d.dns[0] || ""))}</b> ${gdCert(d)} <button class="sm" onclick="gdPage2()">Name of the page</button>${d.page_host ? ` <button class="sm" onclick="gdCertAsk()"${d.cert.state === "working" ? " disabled" : ""}>${d.cert.ready ? "Renew the certificate" : "Get a certificate"}</button>` : ""}</div>`
    : `<div class="mut">No node yet. A node is an Iran server that answers the customers and a foreign server it has a tunnel with, through which the games are reached. Nothing runs until you add one.</div>`}</div>`;
}

function gdState(c, d) {
  return c.blocked ? `<span class="pill err" title="Blocked here in the panel">blocked</span>` : c.off ? `<span class="pill err">off</span>` : c.live ? `<span class="pill ok">active</span>` : `<span class="pill err">${d.on ? "ran out" : "service off"}</span>`;
}

function gdCustomers(d) {
  const q = gd.q.trim().toLowerCase(), pick = (GD_FILTER[gd.filter] || GD_FILTER.all)[1];
  const list = d.customers.filter(c => pick(c) && (!q || c.name.toLowerCase().includes(q) || (c.ips || []).some(ip => ip.includes(q)) || String(c.id) === q || gdUser(c).toLowerCase().includes(q) || String(c.bot_uid || "").includes(q) || (c.note || "").toLowerCase().includes(q)))
    .sort((GD_SORT[gd.sort] || GD_SORT.new)[1]);
  const opt = (set, cur) => Object.entries(set).map(([k, v]) => `<option value="${k}"${k === cur ? " selected" : ""}>${v[0]}</option>`).join("");
  const rows = list.slice(0, gd.show).map(c => `<tr class="${c.live ? "up" : "down"}" style="cursor:pointer" onclick="gdOpen(${c.id})">
    <td><span class="name">${esc(c.name)}</span>${c.bot_uid ? ` <span class="pill" title="Sold by the shop bot: its time, its key and its number of addresses are the bot's">bot</span>` : ""}${(c.flags || []).map(f => ` <span class="pill err" title="${esc((GD_FLAG[f] || [f, ""])[1])}">${esc((GD_FLAG[f] || [f])[0])}</span>`).join("")}</td>
    <td>${gdState(c, d)}</td>
    <td>${esc(gdDay(c.until))} <span class="mut">${esc(gdLeft(c))}</span></td>
    <td class="num" title="${esc((c.ips || []).join("  "))}">${(c.ips || []).length ? esc(c.ips[c.ips.length - 1]) + (c.max > 1 ? ` <span class="mut">${c.ips.length}/${c.max}</span>` : "") : `<span class="mut">none yet</span>`}</td>
    <td class="num">${gdBytes(c.today)}</td>
    <td class="num">${gdBytes(c.d30)}</td>
    <td class="num mut">${gdAgo(c.last)}</td>
    <td><button class="sm" onclick="event.stopPropagation();gdCopy(${c.id})" title="Copy his personal link: the page where he registers the address of his line">Link</button></td></tr>`).join("");
  return `<div class="card"><h3>Customers <span class="pill">${list.length === d.customers.length ? list.length : list.length + " of " + d.customers.length}</span><span class="sp"></span>
    <input id="gd-q" style="width:210px" placeholder="Name, NIKA-0001, address, Telegram id" value="${esc(gd.q)}" oninput="gdSearch(this.value)">
    <select onchange="gd.filter=this.value;gd.show=100;this.blur();gdDraw()" title="Which customers">${opt(GD_FILTER, gd.filter)}</select>
    <select onchange="gd.sort=this.value;this.blur();gdDraw()" title="In which order">${opt(GD_SORT, gd.sort)}</select>
    <button class="sm" onclick="gdBot()" title="${d.bot ? (d.bot_error ? esc(d.bot_error) : `Read every half minute: ${d.bot_rows} sold by the bot`) : "Off: what the shop bot sells is not taken in"}">${d.bot ? (d.bot_error ? "Shop bot: not read" : "Shop bot: on") : "Shop bot: off"}</button><button class="sm" onclick="gdEdit(0)">＋ Add</button></h3>
    ${list.length ? `<table class="tbl"><colgroup><col style="width:27%"><col style="width:10%"><col style="width:16%"><col style="width:14%"><col style="width:10%"><col style="width:10%"><col style="width:6%"><col style="width:7%"></colgroup><thead><tr><th>Customer</th><th>State</th><th>Until</th><th>Address</th><th>Today</th><th>30 days</th><th>Seen</th><th></th></tr></thead><tbody>${rows}</tbody></table>
      ${list.length > gd.show ? `<div class="row" style="display:flex;gap:8px;align-items:center;margin-top:8px"><span class="sp"></span><button class="sm" onclick="gd.show+=200;gdDraw()">Show more (${list.length - gd.show} left)</button></div>` : ""}` : `<div class="mut">${d.customers.length ? "Nobody matches." : "No customer yet."}</div>`}</div>`;
}

function gdGames(d) {
  return `<div class="card"><h3>Games<span class="sp"></span><button class="sm" onclick="gdSaveNames()">Save the lists</button></h3>
    <div class="mut">One name to a line, like game.com - every name under it is meant too. These names are answered with our own address and carried abroad. A name whose game talks on ports other than 80 and 443 does not belong here.</div>
    <textarea id="gd-names" rows="9" spellcheck="false" style="width:100%;min-height:190px;margin:8px 0 12px;font-family:var(--mono)">${esc(d.names.join("\n"))}</textarea>
    <div class="mut">Left alone (the big downloads under a listed name: they go the customer's own way and cost our tunnels nothing):</div>
    <textarea id="gd-direct" rows="4" spellcheck="false" style="width:100%;min-height:90px;margin-top:8px;font-family:var(--mono)">${esc(d.direct.join("\n"))}</textarea></div>`;
}

function gdGuard(d) {
  const L = d.limits, f = (k, label, hint) => `<label style="display:flex;align-items:center;gap:10px;margin:7px 0" title="${esc(hint)}"><input id="gd-l-${k}" type="number" min="0" style="width:96px" value="${L[k]}"><span>${label}</span></label>`;
  const look = d.customers.filter(c => (c.flags || []).length);
  return `<div class="card"><h3>Protection<span class="sp"></span><button class="sm" onclick="gdGuardSave()">Save</button></h3>
    <div class="mut" style="margin-bottom:8px">Always on, nothing to set: an address that is not registered gets no answer at all (so the DNS cannot be used to flood somebody else); a customer can register only the address he comes from; only the listed names are carried abroad, by name and never to an address; the questions a flood or a tunnel inside DNS asks are dropped; one address cannot hold more than a few hundred connections.</div>
    ${f("qps", "DNS questions one address may ask in a second", "The rest is dropped. A house full of consoles asks a few dozen.")}
    ${f("qpm", "DNS questions one address may ask in a minute", "The rest is dropped.")}
    ${f("reg_day", "new addresses one customer may register in a day (0 = no limit)", "A line whose address changes needs a few; a link passed from hand to hand needs many. Past it his page says: try tomorrow.")}
    ${f("warn_moves", "address changes in a day that put a customer on the list below (0 = never)", "Only a mark and one line in the Log; nothing is done to him.")}
    ${f("warn_gb", "GB carried in a day that put a customer on the list below (0 = never)", "Only a mark and one line in the Log; nothing is done to him.")}
    ${f("day_cap_gb", "GB one customer may carry in a day (0 = no cap)", "Past it his games go his own way until midnight of Iran; his DNS keeps answering. It is off until you set a number.")}
    <h3 style="margin-top:14px">To look at today <span class="pill">${look.length}</span></h3>
    ${look.length ? look.map(c => `<div class="row" style="display:flex;gap:8px;align-items:center;margin:5px 0;cursor:pointer" onclick="gdOpen(${c.id})"><span class="name">${esc(c.name)}</span>${c.flags.map(x => ` <span class="pill err">${esc((GD_FLAG[x] || [x])[0])}</span>`).join("")}<span class="sp"></span><span class="mut num">${gdBytes(c.today)} today · ${c.moves} address changes · held back ${gdN(c.limited)}</span></div>`).join("") : `<div class="mut">Nobody stands out today.</div>`}</div>`;
}

function gdDraw() {
  const page = $("#page"); if (!page || state.page !== "gamedns" || !gd.d) return;
  const body = {customers: gdCustomers, nodes: gdNodes, games: gdGames, guard: gdGuard}[gd.tab] || gdCustomers;
  page.innerHTML = `<div class="gamedns">${gdTop(gd.d)}${body(gd.d)}</div>`;
}

window.gdDraw = gdDraw;
window.gd = gd;
window.gdGo = (tab, filter) => { gd.tab = tab; if (filter) gd.filter = filter; gdDraw(); };

window.gdGuardSave = async () => {
  const limits = {};
  for (const k of Object.keys(gd.d.limits)) { const v = Number($("#gd-l-" + k).value); if (!Number.isInteger(v) || v < 0) return toast("✕ Whole numbers only", "bad"); limits[k] = v; }
  if (limits.day_cap_gb && !gd.d.limits.day_cap_gb && !await gconfirm(`Set a cap of ${limits.day_cap_gb} GB a day for every customer? Past it a customer's games go his own way until midnight.`)) return;
  try { await gdSend("/api/gamedns", "PUT", {limits}); document.activeElement && document.activeElement.blur(); toast("✓ Saved: the nodes take it within half a minute", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdSearch = v => { gd.q = v; const at = v.length; gdDraw(); const i = $("#gd-q"); if (i) { i.focus(); i.setSelectionRange(at, at); } };

window.gdOnOff = async () => {
  const on = !gd.d.on;
  if (!on && !await gconfirm("Switch the gaming DNS off? No customer is let in until you switch it on again; the nodes keep running.")) return;
  try { await gdSend("/api/gamedns", "PUT", {on}); toast(on ? "✓ The gaming DNS is on" : "✓ The gaming DNS is off", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdBot = async () => {
  if (gd.d.bot) {
    if (!await gconfirm("Stop taking in what the shop bot sells? The customers it sold so far stay as they are now.")) return;
    try { await gdSend("/api/gamedns", "PUT", {bot: false}); toast("✓ The shop bot is not read any more", "ok"); refresh(); } catch (e) { gdErr(e); }
    return;
  }
  const opt = gd.servers.map(s => `<option value="${s.id}"${s.id === gd.d.bot_server ? " selected" : ""}>${esc(s.name)}</option>`).join("");
  showModal("<b>Shop bot</b>", `<div class="mut">Take in the customers the shop bot sells: its table is read every half minute on the server the bot runs on; the time, the key and the number of addresses of such a customer are the bot's.</div>
    <label style="display:block;margin:8px 0">The bot runs on<select id="gd-bs"><option value="0">the host of the Shop bot section</option>${opt}</select></label>
    <label style="display:block;margin:8px 0">Its database<input id="gd-bd" value="${esc(gd.d.bot_db || "nikabot")}"></label>
    <div class="row" style="display:flex;gap:8px;align-items:center"><span class="sp"></span><button onclick="gdBotOn()">Switch on</button></div>`);
};

window.gdBotOn = async () => {
  try { await gdSend("/api/gamedns", "PUT", {bot: true, bot_server: Number($("#gd-bs").value), bot_db: $("#gd-bd").value.trim()}); hideModal(); toast("✓ The shop bot's customers are taken in", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdSaveNames = async () => {
  const lines = id => $(id).value.split(/[\s,]+/).map(x => x.trim()).filter(Boolean);
  try { await gdSend("/api/gamedns", "PUT", {names: lines("#gd-names"), direct: lines("#gd-direct")}); $("#gd-names").blur(); toast("✓ Saved: the nodes take the lists within half a minute", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdNodeAdd = () => {
  const opt = role => gd.servers.filter(s => (s.role === "iran") === (role === "iran") && s.enabled !== false).map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join("");
  showModal("<b>＋ Add a node</b>", `<div class="mut">The gaming DNS is put on the Iran server (ports 53, 80 and 443 of its address must be free) and on the foreign server, which must be one this Iran server has a tunnel with.</div>
    <label style="display:block;margin:8px 0">Iran server<select id="gd-ir">${opt("iran")}</select></label>
    <label style="display:block;margin:8px 0">Leaves through<select id="gd-ex">${opt("foreign")}</select></label>
    <div class="row" style="display:flex;gap:8px;align-items:center"><span class="sp"></span><button onclick="gdNodeSave()">Install</button></div>`);
};

function gdCert(d) {
  if (d.cert.state === "working") return `<span class="pill">asking for a certificate…</span>`;
  if (d.cert.state === "failed") return `<span class="pill err" title="${esc(d.cert.text)}">no certificate: ${esc(d.cert.text.length > 60 ? d.cert.text.slice(0, 58) + "…" : d.cert.text)}</span>`;
  if (d.cert.ready) return `<span class="pill ok" title="On the nodes that show it; asked for again by itself a month before its end">certificate until ${esc(gdDay(d.cert.not_after))}</span>`;
  return d.page_host ? `<span class="pill">${esc(d.page_host)}: no certificate yet</span>` : `<span class="pill">plain HTTP on a bare address</span>`;
}

window.gdPage2 = () => showModal("<b>Name of the customers' page</b>", `<div class="mut">A name of yours that points (an A record, not behind a proxy) to the address of a node. With a certificate, every customer's link becomes https://name/k/… and plain HTTP only shows the way there. Empty: back to the bare address.</div>
    <label style="display:block;margin:8px 0">Name<input id="gd-ph" placeholder="dns.example.com" value="${esc(gd.d.page_host || "")}"></label>
    <div class="row" style="display:flex;gap:8px;align-items:center"><span class="sp"></span><button onclick="gdPageSave()">Save</button></div>`);

window.gdPageSave = async () => {
  try { await gdSend("/api/gamedns", "PUT", {page_host: $("#gd-ph").value.trim()}); hideModal(); toast("✓ Saved", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdCertAsk = async () => {
  if (!await gconfirm(`Ask Let's Encrypt for a free certificate of ${gd.d.page_host}? The panel keeps an account with Let's Encrypt for it and accepts its Subscriber Agreement; the name appears in the public lists of certificates. It is asked for again by itself before it ends.`)) return;
  try { await gdSend("/api/gamedns/cert", "POST", {}); toast("Asking for the certificate: half a minute…"); refresh(); } catch (e) { gdErr(e); }
};

window.gdNodeSave = () => gdNodeAgain(Number($("#gd-ir").value), Number($("#gd-ex").value));

window.gdNodeAgain = async (server_id, exit_server_id) => {
  toast("Installing the gaming DNS…");
  try { await gdSend("/api/gamedns/nodes", "POST", {server_id, exit_server_id}); hideModal(); toast("✓ The gaming DNS is installed on the node", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdNodeRemove = async id => {
  const n = gd.d.nodes.find(x => x.server_id === id);
  if (!n || !await gconfirm(`Take the gaming DNS off ${n.server}? Customers who typed ${n.address} as a DNS lose that address.`)) return;
  try { await gdSend("/api/gamedns/nodes/" + id, "DELETE"); toast("✓ The node is removed", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdCopy = async id => {
  const c = gd.d.customers.find(x => x.id === id);
  if (!c || !c.link) return toast("✕ There is no link yet: add a node first", "bad");
  try { await navigator.clipboard.writeText(c.link); toast("✓ The link is copied", "ok"); } catch (e) { showModal("<b>The link</b>", `<input value="${esc(c.link)}" readonly onclick="this.select()">`); }
};

window.gdEdit = id => {
  if (id) return gdOpen(id);
  showModal("<b>＋ Add a customer</b>", `
    <label style="display:block;margin:8px 0">Name<input id="gd-name" maxlength="60"></label>
    <label style="display:block;margin:8px 0">Days (0 = no end)<input id="gd-days" type="number" min="0" value="30"></label>
    <label style="display:block;margin:8px 0">Addresses at a time<input id="gd-max" type="number" min="1" max="10" value="1"></label>
    <label style="display:block;margin:8px 0">Note<input id="gd-note" maxlength="200"></label>
    <div class="row" style="display:flex;gap:8px;align-items:center"><span class="sp"></span><button onclick="gdSave(0)">Save</button></div>`);
};

function gdBars(days) {
  const top = Math.max(1, ...days.map(x => x.bytes));
  return `<div style="display:flex;align-items:flex-end;gap:2px;height:70px;margin:8px 0 2px">${days.map(x => `<div title="${esc(x.day.slice(0, 4) + "-" + x.day.slice(4, 6) + "-" + x.day.slice(6))}: ${gdBytes(x.bytes)} · ${gdN(x.questions)} questions · ${gdN(x.connections)} connections${x.moves ? " · " + x.moves + " address changes" : ""}" style="flex:1;min-width:3px;border-radius:3px 3px 0 0;background:var(--pri-mid, #7c83ff);opacity:${x.bytes ? 1 : .18};height:${x.bytes ? Math.max(4, Math.round(x.bytes / top * 100)) : 3}%"></div>`).join("")}</div>
    <div class="mut" style="display:flex;font-size:11.5px"><span>30 days ago</span><span style="flex:1"></span><span>today</span></div>`;
}

window.gdOpen = async id => {
  let c;
  try { c = (await api("/api/gamedns/customers/" + id)).customer; } catch (e) { return gdErr(e); }
  const bot = !!c.bot_uid, lock = bot ? ` disabled title="The shop bot's: a change made here would be put back at the next look"` : "";
  const tile = (k, v) => `<div style="flex:1;min-width:92px"><div class="mut" style="font-size:11.5px">${k}</div><div class="num" style="font-size:15px;font-weight:600">${v}</div></div>`;
  showModal(`<b>${esc(c.name)}</b> <span class="mut">#${c.id}</span> ${gdState(c, gd.d)}${(c.flags || []).map(f => ` <span class="pill err" title="${esc((GD_FLAG[f] || [f, ""])[1])}">${esc((GD_FLAG[f] || [f])[0])}</span>`).join("")}`, `
    <div style="display:flex;gap:10px;flex-wrap:wrap">${tile("Today", gdBytes(c.today))}${tile("7 days", gdBytes(c.d7))}${tile("30 days", gdBytes(c.d30))}${tile("All", gdBytes(c.used || 0))}${tile("Questions today", gdN(c.questions))}${tile("Seen", gdAgo(c.last))}</div>
    ${gdBars(c.days)}
    <div class="mut" style="margin:6px 0 10px">On his page he is <b class="num">${gdUser(c)}</b> · until ${esc(gdDay(c.until))} ${esc(gdLeft(c))} · address changes today ${c.moves} · held back by a limit today ${gdN(c.limited)}${bot ? ` · Telegram id <b class="num">${esc(c.bot_uid)}</b>, his time and link are kept by the shop bot` : ""}</div>
    <label style="display:block;margin:8px 0">Name<input id="gd-name" maxlength="60" value="${esc(c.name)}"></label>
    <div style="display:flex;gap:10px"><label style="flex:1">Days to add (30 = one renewal)<input id="gd-days" type="number" value="0"${lock}></label><label style="flex:1">Addresses at a time<input id="gd-max" type="number" min="1" max="10" value="${c.max}"${lock}></label></div>
    <label style="display:block;margin:8px 0">His addresses (one to a line; he registers them himself on his page)<textarea id="gd-ips" rows="2" spellcheck="false" style="width:100%;min-height:52px;font-family:var(--mono)">${esc((c.ips || []).join("\n"))}</textarea></label>
    <label style="display:block;margin:8px 0">Note<input id="gd-note" maxlength="200" value="${esc(c.note || "")}"></label>
    <label style="display:block;margin:8px 0">His link<input style="width:100%" value="${esc(c.link || "")}" readonly onclick="this.select()"></label>
    <div class="row" style="display:flex;gap:8px;align-items:center"><button onclick="gdRemove(${id})">Remove</button><button onclick="gdBlock(${id}, ${!c.blocked})" title="${c.blocked ? "Let him in again" : "He is let in nowhere until you unblock him - also a customer of the shop bot"}">${c.blocked ? "Unblock" : "Block"}</button>${bot ? "" : `<button onclick="gdOff(${id}, ${!c.off})">${c.off ? "Switch on" : "Switch off"}</button><button onclick="gdNewKey(${id})" title="The old link opens nothing any more">New link</button>`}<span class="sp"></span><button onclick="gdSave(${id}, ${bot})">Save</button></div>`);
};

window.gdBlock = async (id, blocked) => {
  if (blocked && !await gconfirm("Block this customer? His addresses are let in nowhere until you unblock him.")) return;
  try { await gdSend("/api/gamedns/customers/" + id, "PUT", {blocked}); hideModal(); toast(blocked ? "✓ Blocked" : "✓ Let in again", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdOff = async (id, off) => {
  try { await gdSend("/api/gamedns/customers/" + id, "PUT", {off}); hideModal(); toast(off ? "✓ Switched off" : "✓ Switched on", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdSave = async (id, bot) => {
  const days = Number($("#gd-days").value || 0), body = {name: $("#gd-name").value.trim(), note: $("#gd-note").value};
  try {
    if (id) {
      Object.assign(body, {ips: $("#gd-ips").value.split(/[\s,]+/).filter(Boolean)}, bot ? {} : {max_ips: Number($("#gd-max").value || 1)}, days && !bot ? {add_days: days} : {});
      await gdSend("/api/gamedns/customers/" + id, "PUT", body);
    } else await gdSend("/api/gamedns/customers", "POST", {...body, max_ips: Number($("#gd-max").value || 1), days});
    hideModal(); toast("✓ Saved", "ok"); refresh();
  } catch (e) { gdErr(e); }
};

window.gdNewKey = async id => {
  if (!await gconfirm("Give this customer a new link? His old link opens nothing any more; his registered addresses stay.")) return;
  try { await gdSend("/api/gamedns/customers/" + id, "PUT", {new_key: true}); hideModal(); toast("✓ A new link was made", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdRemove = async id => {
  const c = gd.d.customers.find(x => x.id === id);
  if (!c || !await gconfirm(`Remove the customer “${c.name}”? His addresses are not let in any more.`)) return;
  try { await gdSend("/api/gamedns/customers/" + id, "DELETE"); hideModal(); toast("✓ The customer is removed", "ok"); refresh(); } catch (e) { gdErr(e); }
};
