/* "What you need to do" on the Dashboard (the owner, 2027-01-01, with a picture of the log and the list of the tunnels: "make this minimal ... on the main page only a part where the things that I must do are
   written, like changing an IP, a server that is off, or a tunnel whose problem was not solved ... sorted in groups").
   Four groups, always in the same place: IP addresses, Servers, Tunnels, Panels and nodes. A row is here only when the panel cannot settle it by itself: what the Doctor is still working on is not shown,
   and what is only the result of another row (the tunnels of a server that is off) is not said twice.
   The servers and the tunnels come from the page itself; the panels and the Doctor are asked here, at most once in EVERY ms. */
(() => {
  "use strict";
  const EVERY = 15000, MIN = 60, HOUR = 3600;
  const TUN_DOWN = 10 * MIN, TUN_WORKED = 30 * MIN, TUN_WEAK = HOUR;      // how long a tunnel is cut before it is shown: with nobody working on it, while the Doctor still works on it, and when it is up but unstable
  const IRAN_ONLY = HOUR;                                                 // an Iran address that is closed from abroad often opens again by itself: shown after an hour
  const NODE_FAILS = 3;                                                   // looks in a row that found the node bad (a node that blinks is reconnected by the panel)
  const N = {slot: null, more: null, at: 0, busy: false, srv: null, tl: null, html: ""};
  const nowSec = () => Date.now() / 1000;

  const openTunnel = id => `go('tunnels','list');state.open=${+id};refresh()`;
  const openServer = id => `labOpenServer(${+id})`;
  /* what a tag of a server (lab.js, labIssues) asks of the owner: [group, sentence]; a tag that is not here needs nothing from him */
  const SERVER = [
    [i => i.act, "ip", "Its address is bad from Iran. It needs a new IP."],
    [i => i.txt === "Offline", "servers", "It is off or does not answer. Switch it on at its provider."],
    [i => i.txt === "No login", "servers", "The panel cannot log in. Give it the SSH password once."],
    [i => i.txt === "SSH port blocked", "servers", "Its SSH port is blocked. Move SSH to another port."],
    [i => i.txt === "Network cut", "servers", "It has no internet. Tell its provider."],
    [i => i.sev === "bad" && /^Disk /.test(i.txt), "servers", "Its disk is full. Free some space."],
    [i => i.sev === "bad" && /^DNS/.test(i.txt), "servers", "Its emergency DNS tunnel does not work."],
  ];

  function serverRows(list) {
    const out = [];
    for (const s of list) {
      if (!s.enabled || srvBusy(s)) continue;      // (a server that is being rebooted or replaced is not a fault)
      const issues = labIssues(s), off = issues.some(i => i.txt === "Offline");
      for (const i of issues) {
        const rule = SERVER.find(r => r[0](i));
        if (!rule || (off && i.txt !== "Offline" && !i.act)) continue;
        out.push({group: rule[1], name: s.name, text: rule[2], tip: i.tip, since: i.txt === "Offline" ? s.last_seen_at : 0, bad: i.sev === "bad", js: i.act ? `srvNewIp(${+s.id})` : openServer(s.id), label: i.act ? "Change IP" : "Open"});
      }
      const cut = (s.extra || {}).abroad_cut;
      if (!off && cut && cut.since && nowSec() - cut.since >= IRAN_ONLY && issues.some(i => /^Iran access/.test(i.txt))) out.push({group: "ip", name: s.name, text: "Its address is open only inside Iran. Ask its provider, or give it a new IP.", tip: s.last_error, since: cut.since, bad: true, js: `srvNewIp(${+s.id})`, label: "Change IP"});
    }
    return out;
  }
  function tunnelRows(list, servers, outage) {
    const off = new Set(servers.filter(s => s.enabled && (s.online === false || srvBusy(s))).map(s => s.name)), work = new Set(((outage || {}).working || []).map(w => w.name)), out = [];
    for (const t of list) {
      if (!t.enabled || !["down", "degraded"].includes(t.state) || off.has(t.iran_name) || off.has(t.foreign_name)) continue;
      const age = t.state_since ? nowSec() - t.state_since : 0, down = t.state === "down", working = work.has(t.name);
      if (age < (!down ? TUN_WEAK : working ? TUN_WORKED : TUN_DOWN)) continue;
      out.push({group: "tunnels", name: t.name, text: !down ? "It is unstable and the Doctor could not settle it." : working ? "It is cut and the repair takes long." : "It is cut and the Doctor could not repair it.", tip: t.last_error, since: t.state_since, bad: down, js: openTunnel(t.id), label: "Open"});
    }
    return out;
  }
  function panelRows(more, servers) {
    const off = new Set(servers.filter(s => s.enabled && (s.online === false || srvBusy(s))).map(s => s.host)), out = [], doc = more.doctor || {};
    for (const p of (more.panels || {}).panels || []) {
      if (!p.enabled) continue;
      if (p.status === "down") { out.push({group: "panels", name: p.name, text: "The panel does not answer.", tip: p.error, since: p.status_since, bad: true, js: "go('pgpanel')", label: "Open"}); continue; }      // (its nodes are not known then)
      for (const n of p.nodes || []) {
        if (["connected", "disabled", "connecting"].includes(n.status) || (n.fails || 0) < NODE_FAILS || off.has(n.address)) continue;
        const s = servers.find(x => x.host === n.address);
        out.push({group: "panels", name: n.name, text: "The node is not connected.", tip: [p.name, n.message].filter(Boolean).join(" · "), bad: true, js: s ? openServer(s.id) : "go('pgpanel')", label: "Open"});
      }
    }
    for (const w of doc.warp || []) if (w.state === "hand") out.push({group: "panels", name: w.name, text: "The config is down and the Doctor could not bring it back.", tip: w.why, since: w.since, bad: true, js: "go('tunnels','repairs')", label: "Open"});
    for (const f of (doc.l2tp || {}).flags || []) if (f.state === "hand" && f.level === "bad") out.push({group: "panels", name: "L2TP", text: "It does not work and the Doctor could not repair it.", tip: f.text, since: f.since, bad: true, js: "go('l2tp')", label: "Open"});
    for (const g of doc.suggestions || []) out.push({group: "tunnels", name: g.tunnel || "Tunnel Doctor", text: "The Doctor asks for your yes to a move.", tip: g.why, since: g.at, js: "go('tunnels','repairs')", label: "Open"});
    return out;
  }

  const GROUPS = [["ip", "IP addresses", () => LAB_ISS_IC.act], ["servers", "Servers", () => SI.server], ["tunnels", "Tunnels", () => SI.link], ["panels", "Panels and nodes", () => SI.cube]];
  const row = r => `<div class="nd-r ${r.bad ? "bad" : "warn"}"${r.tip ? ` title="${esc(r.tip)}"` : ""}><div class="nd-x"><b data-notr>${esc(r.name)}</b>${r.since ? `<small>${ago(r.since)}</small>` : ""}<span>${r.text}</span></div><button type="button" class="sm" onclick="${r.js}">${r.label}</button></div>`;
  function html() {
    const srv = N.srv, tl = N.tl, more = N.more, servers = srv || [];
    const unread = {ip: !srv, servers: !srv, tunnels: !tl, panels: !!more && !more.panels}, wait = {panels: !more};      // (what could not be read is said: it is never shown as "fine")
    const rows = [...serverRows(servers), ...tunnelRows(tl || [], servers, (more || {}).outage), ...panelRows(more || {}, servers)].sort((a, b) => !!b.bad - !!a.bad || (a.since || 0) - (b.since || 0));
    const blind = Object.values(unread).some(Boolean), n = rows.length;
    const head = n ? `${n} thing${n === 1 ? "" : "s"} to do` : blind ? "Some of it could not be read" : wait.panels ? "Checking…" : "Nothing needs you right now";
    const held = (tl || []).filter(t => t.enabled && ["down", "degraded"].includes(t.state)).length;      // (not up, and nothing for him to do yet: that is not "Fine")
    const card = ([k, title, ic]) => {
      const mine = rows.filter(r => r.group === k), st = mine.length ? "on" : unread[k] ? "grey" : wait[k] || (k === "tunnels" && held) ? "grey" : "ok";
      return `<section class="nd-g ${st}"><header><i class="nd-ic">${ic()}</i><b>${title}</b><em>${mine.length ? mine.length : unread[k] ? "Not read" : wait[k] ? "Checking…" : k === "tunnels" && held ? `${held} with the Doctor` : `${SI.check}Fine`}</em></header>${mine.length ? `<div class="nd-l">${mine.map(row).join("")}</div>` : ""}</section>`;
    };
    return `<div class="nd-h"><b>What you need to do</b><small class="${n ? "on" : ""}">${head}</small></div><div class="nd-grid">${GROUPS.map(card).join("")}</div>`;
  }
  function paint() {
    if (!N.slot || !N.slot.isConnected) return;
    const h = html(); if (N.slot.nkHtml === h) return;
    N.slot.nkHtml = h; N.slot.innerHTML = h;
  }
  async function ask() {
    if (N.busy || Date.now() - N.at < EVERY) return;
    N.busy = true;
    try {
      const [panels, outage, doctor] = await Promise.all(["/api/panels", "/api/autopilot/outage", "/api/doctor"].map(u => api(u).catch(() => null)));
      if (state.page !== "dashboard") return;      // (leaving the page drops its requests: that is no answer)
      N.more = {panels, outage, doctor}; N.at = Date.now(); paint();
    } finally { N.busy = false; }
  }
  /* the Dashboard calls it each time it draws itself; `srv` / `tl` = null when that list could not be read */
  window.needMount = (slot, srv, tl) => { if (!slot) return; N.slot = slot; N.srv = srv; N.tl = tl; paint(); ask(); };
})();
