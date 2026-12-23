/* The Gaming DNS page (1.69.373; the owner, 2026-12-22: "build it, and build a management page for it in the monitor panel too"): the nodes (an Iran server that answers the customers + the foreign
   server it leaves through), the customers (a personal link each, on which a customer registers the address of his own line), and the names of the games.
   Routes used: GET|PUT /api/gamedns, POST /api/gamedns/cert, POST /api/gamedns/nodes, DELETE /api/gamedns/nodes/{id}, POST /api/gamedns/customers, PUT|DELETE /api/gamedns/customers/{id}, GET /api/servers.
   Uses the helpers of app.js: $, api, esc, toast, gconfirm, showModal, hideModal, refresh, PAGES, state. */
const gd = {d: null, servers: [], q: ""};
const gdErr = e => toast("✕ " + e.message, "bad");
const gdN = v => Number(v || 0).toLocaleString("en-US");
const gdBytes = b => b >= 1073741824 ? (b / 1073741824).toFixed(2) + " GB" : b >= 1048576 ? (b / 1048576).toFixed(1) + " MB" : b >= 1024 ? Math.round(b / 1024) + " KB" : (b || 0) + " B";
const gdDay = ts => ts ? new Date(ts * 1000).toLocaleDateString(undefined, {year: "numeric", month: "short", day: "numeric"}) : "no end";
const gdLeft = c => !c.until ? "" : c.until < Date.now() / 1000 ? "ran out" : Math.ceil((c.until - Date.now() / 1000) / 86400) + " d left";
const gdSend = (path, method, body) => api(path, {method, body: body == null ? undefined : JSON.stringify(body)});

window.gdPage = async () => {
  const [d, s] = await Promise.all([api("/api/gamedns"), gd.servers.length ? Promise.resolve(null) : api("/api/servers")]);
  gd.d = d;
  if (s) gd.servers = Array.isArray(s) ? s : (s.servers || []);
  if (!document.querySelector("#gd-names:focus, #gd-direct:focus, #gd-q:focus")) gdDraw();          // (a list being typed is not redrawn away by the page's own round)
};

function gdNodes(d) {
  const rows = d.nodes.map(n => `<tr class="${n.error ? "down" : n.active ? "up" : ""}">
    <td><span class="name">${esc(n.server)}</span> <span class="num">${esc(n.address)}</span></td>
    <td>${esc(n.exit)}</td>
    <td>${n.error ? `<span class="pill err" title="${esc(n.error)}">${esc(n.error.length > 46 ? n.error.slice(0, 44) + "…" : n.error)}</span>` : n.active ? `<span class="pill ok">running</span>${n.current ? "" : ` <span class="pill">updating</span>`}` : `<span class="pill">not read yet</span>`}</td>
    <td class="num" title="DNS questions answered since the service started; in brackets those for a game">${gdN(n.queries)} (${gdN(n.game_queries)})</td>
    <td class="num" title="Connections carried abroad since the service started; open now">${gdN(n.carried)} · ${gdN(n.open)}</td>
    <td class="num">${gdBytes(n.bytes)}</td>
    <td><button class="sm" onclick="gdNodeAgain(${n.server_id}, ${n.exit_server_id})" title="Write the program and its files on this server and its exit again">Install again</button> <button class="sm" onclick="gdNodeRemove(${n.server_id})">Remove</button></td></tr>`).join("");
  return `<div class="card"><h3>Nodes<span class="sp"></span><button class="sm" onclick="gdOnOff()" title="Off: no customer is let in; the nodes keep running">${d.on ? "Service is on" : "Service is OFF"}</button><button class="sm" onclick="gdNodeAdd()">＋ Add node</button></h3>
    ${d.nodes.length ? `<table class="tbl"><colgroup><col style="width:27%"><col style="width:12%"><col style="width:15%"><col style="width:12%"><col style="width:9%"><col style="width:8%"><col style="width:17%"></colgroup><thead><tr><th>Iran server</th><th>Leaves through</th><th>State</th><th>Questions</th><th>Carried</th><th>Traffic</th><th></th></tr></thead><tbody>${rows}</tbody></table>
      <div class="mut">The customers type these addresses as their DNS: <b class="num">${d.dns.map(esc).join(" , ")}</b></div>
      <div class="mut" style="margin-top:6px">The customers' page: <b class="num">${esc(d.cert.ready ? "https://" + d.page_host : "http://" + (d.dns[0] || ""))}</b> ${gdCert(d)} <button class="sm" onclick="gdPage2()">Name of the page</button>${d.page_host ? ` <button class="sm" onclick="gdCertAsk()"${d.cert.state === "working" ? " disabled" : ""}>${d.cert.ready ? "Renew the certificate" : "Get a certificate"}</button>` : ""}</div>`
    : `<div class="mut">No node yet. A node is an Iran server that answers the customers and a foreign server it has a tunnel with, through which the games are reached. Nothing runs until you add one.</div>`}</div>`;
}

function gdCustomers(d) {
  const q = gd.q.trim().toLowerCase();
  const list = d.customers.filter(c => !q || c.name.toLowerCase().includes(q) || (c.ips || []).some(ip => ip.includes(q)) || String(c.id) === q);
  const rows = list.map(c => `<tr class="${c.live ? "up" : "down"}">
    <td><span class="name">${esc(c.name)}</span> <span class="mut">#${c.id}</span>${c.bot_uid ? ` <span class="pill" title="Sold by the shop bot: its time, its key and its number of addresses are the bot's - a change made here is put back at the next look">bot</span>` : ""}</td>
    <td>${c.off ? `<span class="pill err">off</span>` : c.live ? `<span class="pill ok">active</span>` : `<span class="pill err">${d.on ? "ran out" : "service off"}</span>`}</td>
    <td>${esc(gdDay(c.until))} <span class="mut">${esc(gdLeft(c))}</span></td>
    <td class="num" title="${esc((c.ips || []).join("  "))}">${(c.ips || []).length} / ${c.max}${(c.ips || []).length ? " · " + esc(c.ips[c.ips.length - 1]) : ""}</td>
    <td class="num">${gdBytes(c.used || 0)}</td>
    <td><button class="sm" onclick="gdCopy(${c.id})" title="Copy his personal link: the page where he registers the address of his line">Copy link</button> <button class="sm" onclick="gdRenew(${c.id})" title="Thirty days more, from the end of what he has">＋30 d</button> <button class="sm" onclick="gdEdit(${c.id})">Edit</button></td></tr>`).join("");
  return `<div class="card"><h3>Customers <span class="pill">${d.customers.length}</span><span class="sp"></span><input id="gd-q" style="width:230px" placeholder="Search a name or an address" value="${esc(gd.q)}" oninput="gdSearch(this.value)"><button class="sm" onclick="gdBot()" title="${d.bot ? (d.bot_error ? esc(d.bot_error) : `Read every half minute: ${d.bot_rows} sold by the bot`) : "Off: what the shop bot sells is not taken in"}">${d.bot ? (d.bot_error ? "Shop bot: not read" : "Shop bot: on") : "Shop bot: off"}</button><button class="sm" onclick="gdEdit(0)">＋ Add customer</button></h3>
    ${list.length ? `<table class="tbl"><colgroup><col style="width:20%"><col style="width:11%"><col style="width:19%"><col style="width:20%"><col style="width:8%"><col style="width:22%"></colgroup><thead><tr><th>Customer</th><th>State</th><th>Until</th><th>Addresses</th><th>Used</th><th></th></tr></thead><tbody>${rows}</tbody></table>` : `<div class="mut">${d.customers.length ? "Nobody matches." : "No customer yet."}</div>`}</div>`;
}

function gdGames(d) {
  return `<div class="card"><h3>Games<span class="sp"></span><button class="sm" onclick="gdSaveNames()">Save the lists</button></h3>
    <div class="mut">One name to a line, like game.com - every name under it is meant too. These names are answered with our own address and carried abroad. A name whose game talks on ports other than 80 and 443 does not belong here.</div>
    <textarea id="gd-names" rows="9" spellcheck="false" style="width:100%;min-height:190px;margin:8px 0 12px;font-family:var(--mono)">${esc(d.names.join("\n"))}</textarea>
    <div class="mut">Left alone (the big downloads under a listed name: they go the customer's own way and cost our tunnels nothing):</div>
    <textarea id="gd-direct" rows="4" spellcheck="false" style="width:100%;min-height:90px;margin-top:8px;font-family:var(--mono)">${esc(d.direct.join("\n"))}</textarea></div>`;
}

function gdDraw() {
  const page = $("#page"); if (!page || state.page !== "gamedns" || !gd.d) return;
  page.innerHTML = `<div class="gamedns">${gdNodes(gd.d)}${gdCustomers(gd.d)}${gdGames(gd.d)}</div>`;
}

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
    <div class="row"><span class="sp"></span><button onclick="gdBotOn()">Switch on</button></div>`);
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
    <div class="row"><span class="sp"></span><button onclick="gdNodeSave()">Install</button></div>`);
};

function gdCert(d) {
  if (d.cert.state === "working") return `<span class="pill">asking for a certificate…</span>`;
  if (d.cert.state === "failed") return `<span class="pill err" title="${esc(d.cert.text)}">no certificate: ${esc(d.cert.text.length > 60 ? d.cert.text.slice(0, 58) + "…" : d.cert.text)}</span>`;
  if (d.cert.ready) return `<span class="pill ok" title="On the nodes that show it; asked for again by itself a month before its end">certificate until ${esc(gdDay(d.cert.not_after))}</span>`;
  return d.page_host ? `<span class="pill">${esc(d.page_host)}: no certificate yet</span>` : `<span class="pill">plain HTTP on a bare address</span>`;
}

window.gdPage2 = () => showModal("<b>Name of the customers' page</b>", `<div class="mut">A name of yours that points (an A record, not behind a proxy) to the address of a node. With a certificate, every customer's link becomes https://name/k/… and plain HTTP only shows the way there. Empty: back to the bare address.</div>
    <label style="display:block;margin:8px 0">Name<input id="gd-ph" placeholder="dns.example.com" value="${esc(gd.d.page_host || "")}"></label>
    <div class="row"><span class="sp"></span><button onclick="gdPageSave()">Save</button></div>`);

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

window.gdRenew = async id => {
  try { await gdSend("/api/gamedns/customers/" + id, "PUT", {add_days: 30}); toast("✓ Thirty days were added", "ok"); refresh(); } catch (e) { gdErr(e); }
};

window.gdEdit = id => {
  const c = id ? gd.d.customers.find(x => x.id === id) : {name: "", max: 1, ips: [], note: "", off: false};
  if (!c) return;
  showModal(`<b>${id ? "Customer " + esc(c.name) : "＋ Add a customer"}</b>`, `
    <label style="display:block;margin:8px 0">Name<input id="gd-name" maxlength="60" value="${esc(c.name)}"></label>
    ${id ? `<label style="display:block;margin:8px 0">Days to add (a renewal)<input id="gd-days" type="number" value="0"></label>` : `<label style="display:block;margin:8px 0">Days (0 = no end)<input id="gd-days" type="number" min="0" value="30"></label>`}
    <label style="display:block;margin:8px 0">Addresses at a time<input id="gd-max" type="number" min="1" max="10" value="${c.max}"></label>
    ${id ? `<label style="display:block;margin:8px 0">His addresses (one to a line; he registers them himself on his page)<textarea id="gd-ips" rows="3" spellcheck="false" style="width:100%;min-height:70px;font-family:var(--mono)">${esc((c.ips || []).join("\n"))}</textarea></label>
    <label style="display:block;margin:8px 0"><input id="gd-off" type="checkbox" ${c.off ? "checked" : ""}> Switched off</label>
    <label style="display:block;margin:8px 0">His link<input style="width:100%" value="${esc(c.link || "")}" readonly onclick="this.select()"></label>` : ""}
    <label style="display:block;margin:8px 0">Note<input id="gd-note" maxlength="200" value="${esc(c.note || "")}"></label>
    <div class="row">${id ? `<button onclick="gdRemove(${id})">Remove</button><button onclick="gdNewKey(${id})" title="The old link opens nothing any more">New link</button>` : ""}<span class="sp"></span><button onclick="gdSave(${id})">Save</button></div>`);
};

window.gdSave = async id => {
  const days = Number($("#gd-days").value || 0), body = {name: $("#gd-name").value.trim(), max_ips: Number($("#gd-max").value || 1), note: $("#gd-note").value};
  try {
    if (id) {
      Object.assign(body, {off: $("#gd-off").checked, ips: $("#gd-ips").value.split(/[\s,]+/).filter(Boolean)}, days ? {add_days: days} : {});
      await gdSend("/api/gamedns/customers/" + id, "PUT", body);
    } else await gdSend("/api/gamedns/customers", "POST", {...body, days});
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
