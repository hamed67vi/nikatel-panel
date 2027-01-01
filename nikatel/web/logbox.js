/* The Log box of the Dashboard, closed to one bar until it is opened: ONE box that holds the whole log of the panel - what happened, what failed, what was left unfinished.
   Everything comes from /api/events (api/events.py); every row is kept for ever on the server, this file only shows it:
     Live      the newest rows; new ones appear by themselves every few seconds
     History   every row since the first day: pages, a time range, a date picker
   Both have the search box (every word must be found: in the sentence, the technical detail, the name, who did it) the category drop-down and the result chips.
   The box is built once and kept: the Dashboard draws itself again every few seconds, the box is moved into the new page with what the operator typed, chose and opened. */
(() => {
  "use strict";
  const CATS = {tunnels: "Tunnels", servers: "Servers", nodes: "Nodes", configs: "Configs", probe: "Probe", actions: "Repairs", jobs: "Background jobs", panels: "Panels", gateway: "Gateway", outbound: "Outbound",
    engines: "Cores", backup: "Backup", alerts: "Alerts", security: "Security", system: "System", api: "Requests", audit: "Your actions", dns: "DNS", ai: "AI", shopbot: "Shop bot", report: "Reports", l2tp: "L2TP"};
  const catName = c => CATS[c] || (c ? c.charAt(0).toUpperCase() + c.slice(1) : "—");
  const KINDS = [["all", "All", "Every row of the log"],
    ["problems", "Problems", "Everything that went wrong or was left half done: warnings, errors, failed and unfinished operations"],
    ["failed", "Failed", "Operations, requests and jobs that did not work"],
    ["incomplete", "Not finished", "Operations that started and never ended: a restart cut them, or they hang"],
    ["success", "Succeeded", "What worked, was repaired or came back"]];
  const RANGES = [["1h", "Last hour", 3600], ["24h", "Last 24 hours", 86400], ["7d", "Last 7 days", 7 * 86400], ["30d", "Last 30 days", 30 * 86400], ["all", "All time", 0], ["custom", "Choose dates", 0]];
  const KEY = "nk.lb", POLL = 5000, MAX_LIVE = 1000;
  const saved = (() => { try { return JSON.parse(localStorage.getItem(KEY) || "{}"); } catch (e) { return {}; } })();
  const nowSec = () => Math.floor(Date.now() / 1000);
  const S = window.lbState = {
    tab: saved.tab === "history" ? "history" : "live", kind: KINDS.some(k => k[0] === saved.kind) ? saved.kind : "all", cat: typeof saved.cat === "string" && saved.cat ? saved.cat : "all",
    range: RANGES.some(r => r[0] === saved.range) ? saved.range : "24h", from: saved.from || "", to: saved.to || "", size: [50, 100, 200].includes(saved.size) ? saved.size : 100,
    q: "", page: 1, paused: false, open: null, around: 0, anchor: nowSec(),
    rows: [], total: 0, sum: null, after: 0, err: "", loading: false, fresh: new Set(), det: {}, node: null, shown: false, seq: 0, sumAt: 0, loadedAt: 0, scroll: 0, qt: 0,
  };
  const keep = () => { try { localStorage.setItem(KEY, JSON.stringify({tab: S.tab, kind: S.kind, cat: S.cat, range: S.range, from: S.from, to: S.to, size: S.size})); } catch (e) { /* private mode */ } };
  const $l = sel => (S.node ? S.node.querySelector(sel) : null);
  const two = n => String(n).padStart(2, "0");
  const clock = ts => { const d = new Date(ts * 1000); return `${two(d.getHours())}:${two(d.getMinutes())}:${two(d.getSeconds())}`; };
  const dayKey = ts => { const d = new Date(ts * 1000); return `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())}`; };
  const dayName = ts => {
    const k = dayKey(ts);
    if (k === dayKey(nowSec())) return "Today";
    if (k === dayKey(nowSec() - 86400)) return "Yesterday";
    return new Date(ts * 1000).toLocaleDateString(undefined, {weekday: "short", day: "numeric", month: "short", year: "numeric"});
  };
  const utc = ts => new Date(ts * 1000).toISOString().replace("T", " ").slice(0, 19) + " UTC";
  const who = a => a === "auto" ? "Automatic" : a === "panel" ? "Panel" : a === "operator" ? "You" : a.startsWith("job:") ? "Job " + a.slice(4) : a;

  /* ---- what is asked from the server */
  function span() {          // the time window of the History tab ([from, until) in seconds, 0 = open)
    if (S.tab !== "history") return [0, 0];
    if (S.range === "around") return [S.around - 900, S.around + 900];
    if (S.range === "custom") return [S.from ? Math.floor(new Date(S.from + "T00:00:00").getTime() / 1000) : 0, S.to ? Math.floor(new Date(S.to + "T00:00:00").getTime() / 1000) + 86400 : 0];
    const r = RANGES.find(x => x[0] === S.range);
    return r && r[2] ? [S.anchor - r[2], 0] : [0, 0];      // (the anchor stays while the pages are turned: a row that ages out of "last hour" does not slip between two pages)
  }
  function qs(extra = {}, withSpan = true) {
    const p = new URLSearchParams(), q = S.q.trim();
    if (q) p.set("q", q);
    if (S.cat !== "all") p.set("domain", S.cat);
    if (S.kind !== "all") p.set("kind", S.kind);
    if (typeof CONFIGS_UI !== "undefined" && !CONFIGS_UI) p.set("exclude", "configs");      // (the Configs part of the panel is switched off: its rows are not shown, they stay in the log)
    if (withSpan) { const [a, b] = span(); if (a > 0) p.set("since", a); if (b > 0) p.set("until", b); }
    for (const [k, v] of Object.entries(extra)) p.set(k, v);
    return p.toString();
  }
  const refilter = () => { S.page = 1; S.open = null; S.anchor = nowSec(); keep(); return load(); };

  async function load(o = {}) {
    const seq = ++S.seq, more = !!o.more && S.rows.length;
    S.loading = true; S.err = "";
    if (!o.quiet) paintList();
    try {
      const url = "/api/events?" + qs(S.tab === "live" ? {limit: S.size, ...(more ? {before: S.rows[S.rows.length - 1].id} : {})} : {limit: S.size, offset: (S.page - 1) * S.size});
      const [r, sum] = await Promise.all([api(url), o.noSum ? null : api("/api/events/summary?" + qs())]);
      if (seq !== S.seq) return;
      S.total = r.total; S.rows = more ? S.rows.concat(r.events) : r.events;
      if (sum) { S.sum = sum; S.sumAt = Date.now(); S.total = sum.total; }
      if (!more) S.after = S.rows.length ? S.rows[0].id : (S.sum ? S.sum.last_id : 0);
      S.loadedAt = Date.now();
    } catch (e) { if (seq !== S.seq) return; S.err = e.message || "the log could not be read"; }
    S.loading = false;
    paintBar(); paintList(); paintFoot();
  }
  async function refreshSum() {
    const seq = S.seq;
    try { const s = await api("/api/events/summary?" + qs()); if (seq !== S.seq) return; S.sum = s; S.sumAt = Date.now(); S.total = s.total; paintBar(); paintFoot(); } catch (e) { /* the next tick */ }
  }
  /* Live: the rows that came after the newest one on the screen, every few seconds, only while the box is on the screen and not paused */
  async function poll() {
    if (!S.node || !S.node.isConnected || S.tab !== "live" || S.paused || document.hidden || S.err || !S.after) return;
    const seq = S.seq;
    try {
      const r = await api("/api/events?" + qs({limit: 200, after: S.after}));
      if (seq !== S.seq || S.tab !== "live") return;
      S.loadedAt = Date.now();
      if (r.total > r.events.length) { load({quiet: true}); return; }      // more came than one answer holds: read it again from the top
      if (r.events.length) {
        const list = $l("#lb-list"), h0 = list ? list.scrollHeight : 0, down = list && list.scrollTop > 4;
        r.events.forEach(e => S.fresh.add(e.id));
        S.rows = r.events.concat(S.rows).slice(0, MAX_LIVE); S.total += r.events.length; S.after = r.events[0].id;
        paintList(); paintFoot();
        if (down && list) list.scrollTop += list.scrollHeight - h0;      // the one who reads further down is not pushed away by what is added on top
        setTimeout(() => S.fresh.clear(), 2500);
      }
      if (Date.now() - S.sumAt > 20000) refreshSum();
    } catch (e) { /* the next tick */ }
  }
  setInterval(poll, POLL);

  /* ---- drawing */
  const chip = (on, fn, label, n, tip) => `<button type="button" class="lb-chip${on ? " on" : ""}" onclick="${fn}"${tip ? ` title="${esc(tip)}"` : ""}>${label}${n == null ? "" : `<small>${fmt(n)}</small>`}</button>`;
  function paintBar() {
    if (!S.node) return;
    const sum = S.sum, live = S.tab === "live";
    $l("#lb-tabs").innerHTML = `<button type="button" class="${live ? "on" : ""}" onclick="lbTab('live')"><i class="lb-pulse${S.paused ? " off" : ""}"></i>Live</button><button type="button" class="${live ? "" : "on"}" onclick="lbTab('history')">History</button>`;
    $l("#lb-kinds").innerHTML = KINDS.map(([k, label, tip]) => chip(S.kind === k, `lbKind('${k}')`, label, sum ? sum.kinds[k] : null, tip)).join("");
    paintCats();
    const rg = $l("#lb-range");
    rg.hidden = live;
    if (!live) {
      const named = RANGES.map(([k, label]) => chip(S.range === k, `lbRange('${k}')`, label)).join("");
      const around = S.range === "around" ? `<button type="button" class="lb-chip on" onclick="lbRange('24h')" title="Back to the last 24 hours">Around ${esc(clock(S.around))} ✕</button>` : "";
      const dates = S.range === "custom" ? `<span class="lb-dates"><label>From <input type="date" value="${esc(S.from)}" max="${esc(S.to || "")}" onchange="lbDate('from', this.value)"></label><label>Until <input type="date" value="${esc(S.to)}" min="${esc(S.from || "")}" onchange="lbDate('to', this.value)"></label></span>` : "";
      rg.innerHTML = named + around + dates;
    }
    const lv = $l("#lb-live");
    lv.hidden = !live;
    lv.innerHTML = live ? `<button type="button" class="sm lb-pause" onclick="lbPause()" title="${S.paused ? "New rows are held back: press to show them" : "Hold the list still while you read"}">${S.paused ? "▶ Resume" : "❚❚ Pause"}</button>` : "";
    const x = $l("#lb-x"); if (x) x.hidden = !S.q;
  }
  /* the categories: one drop-down, not a row of chips (the owner, 2026-12-17). Its list is written again only when it changed, and never while the drop-down has the focus: an open list would jump or close under the hand */
  function paintCats() {
    const el = $l("#lb-cat"); if (!el || el === document.activeElement) return;
    const sum = S.sum, dom = sum ? sum.domains : {}, names = Object.keys(dom).filter(c => dom[c] > 0).sort((a, b) => dom[b] - dom[a] || catName(a).localeCompare(catName(b)));
    if (S.cat !== "all" && !names.includes(S.cat)) names.push(S.cat);      // (the chosen one stays in the list, also before the counts arrive and when it has no row)
    const opt = (v, label, n) => `<option value="${esc(v)}">${esc(label)}${n == null ? "" : ` (${fmt(n)})`}</option>`;
    const html = opt("all", "All categories", sum ? Object.values(dom).reduce((x, y) => x + y, 0) : null) + names.map(c => opt(c, catName(c), sum ? dom[c] || 0 : null)).join("");
    if (el.nkHtml !== html) { el.nkHtml = html; el.innerHTML = html; }
    el.value = S.cat;
    el.classList.toggle("on", S.cat !== "all");
  }
  function groups(rows) {          // identical rows next to each other (the same thing said again and again) are shown as one line with a count: all of them stay in the log
    const out = [];
    for (const e of rows) {
      const g = out[out.length - 1];
      if (g && g.e.level === e.level && g.e.domain === e.domain && g.e.text === e.text && g.e.ref === e.ref && g.e.outcome === e.outcome && g.e.actor === e.actor && dayKey(g.e.ts) === dayKey(e.ts)) { g.n++; g.all.push(e); }
      else out.push({e, n: 1, all: [e]});
    }
    return out;
  }
  const sevOf = e => e.outcome === "failed" ? "bad" : e.outcome === "incomplete" ? "warn" : e.level;
  const SAYS = /failed|not finished|cut off|did not stop cleanly|could not|did not help/i;      // (a sentence that already says it went wrong needs no badge)
  function rowHtml(g) {
    const e = g.e, open = S.open === e.id, sev = sevOf(e);
    const badge = e.outcome && !SAYS.test(e.text) ? `<b class="lb-badge ${e.outcome}">${e.outcome === "failed" ? "Failed" : "Not finished"}</b>` : "";
    return `<div class="lb-row ${sev}${open ? " open" : ""}${S.fresh.has(e.id) ? " fresh" : ""}"><div class="lb-r" onclick="lbOpen(${e.id})" title="${esc(when(e.ts))}">
      <time>${clock(e.ts)}</time><i class="lb-dot"></i><span class="lb-cat">${esc(catName(e.domain))}</span>
      <span class="lb-msg">${badge}<span class="lb-t">${esc(e.text)}</span>${g.n > 1 ? `<em class="lb-n" title="The same line, ${g.n} times in a row">×${g.n}</em>` : ""}</span>
      ${e.actor ? `<span class="lb-who">${esc(who(e.actor))}</span>` : "<span></span>"}<b class="lb-chev">›</b></div>${open ? detailHtml(g) : ""}</div>`;
  }
  function target(e) {          // a tunnel or a server this row is about: the page where it can be looked at
    const n = e.ref; if (!n) return null;
    const t = (state.tunnelsCache || []).find(x => x.name === n); if (t) return {label: "Open the tunnel", js: `go('tunnels','list');state.open=${t.id};refresh()`};
    const s = (state.serversCache || []).find(x => x.name === n); if (s) return {label: "Open the server", js: `docOpen(${s.id})`};
    return null;
  }
  function detailHtml(g) {
    const e = g.e, d = S.det[e.id], tg = target(e);
    const f = (k, v) => v ? `<dt>${k}</dt><dd>${v}</dd>` : "";
    const res = e.outcome === "failed" ? "Failed" : e.outcome === "incomplete" ? "Not finished" : ({ok: "Succeeded", info: "Note", warn: "Warning", bad: "Problem"})[e.level] || e.level;
    const times = g.n > 1 ? `<dt>Happened</dt><dd>${g.n} times: <span class="lb-times" data-notr>${g.all.slice(0, 20).map(x => clock(x.ts)).join(", ")}${g.n > 20 ? ", …" : ""}</span></dd>` : "";
    return `<div class="lb-det"><dl>${f("Time", `<span data-notr>${esc(when(e.ts))} · ${esc(utc(e.ts))}</span>`)}${f("Category", esc(catName(e.domain)))}${f("Result", res)}${f("Who", e.actor ? esc(who(e.actor)) : "")}${f("About", e.ref ? `<span data-notr>${esc(e.ref)}</span>` : "")}${f("Produced by", e.op ? `<span data-notr>${esc(e.op)}</span>` : "")}${f("Entry", `<span data-notr>#${e.id}</span>`)}${times}</dl>
      ${e.has_detail ? `<div class="lb-tech"><h5>Technical details</h5><pre data-notr id="lb-pre-${e.id}">${d == null ? "Loading…" : esc(d)}</pre></div>` : ""}
      <div class="lb-acts"><button type="button" class="sm" onclick="lbCopy(${e.id})">Copy</button>${e.ref ? `<button type="button" class="sm" onclick="lbOnly(${e.id})" title="Search the log for this name">Only this name</button>` : ""}<button type="button" class="sm" onclick="lbAround(${e.id})" title="Every row of the 15 minutes before and after this one">What happened around it</button>${tg ? `<button type="button" class="sm" onclick="${tg.js}">${tg.label}</button>` : ""}</div></div>`;
  }
  function paintList() {
    const el = $l("#lb-list"); if (!el) return;
    if (S.err) { el.innerHTML = `<div class="lb-empty bad"><b>The log could not be read</b><span>${esc(S.err)}</span><button type="button" class="sm" onclick="lbReload()">Try again</button></div>`; return; }
    if (S.loading && !S.rows.length) { el.innerHTML = `<div class="lb-empty"><i class="spin"></i><span>Loading the log…</span></div>`; return; }
    if (!S.rows.length) { el.innerHTML = `<div class="lb-empty"><b>${S.sum && S.sum.all_rows ? "Nothing in the log matches" : "The log is empty"}</b><span>${S.sum && S.sum.all_rows ? "Change the words, the category or the time." : "Everything the panel does from now on is written here."}</span></div>`; return; }
    let day = "", html = "";
    for (const g of groups(S.rows)) {
      const k = dayKey(g.e.ts);
      if (k !== day) { day = k; html += `<div class="lb-day">${esc(dayName(g.e.ts))}</div>`; }
      html += rowHtml(g);
    }
    el.innerHTML = html;
  }
  function paintFoot() {
    const el = $l("#lb-foot"); if (!el) return;
    const n = S.rows.length, sum = S.sum, since = sum && sum.first_ts ? new Date(sum.first_ts * 1000).toLocaleDateString(undefined, {day: "numeric", month: "short", year: "numeric"}) : "";
    const keepNote = sum && sum.all_rows ? `<span class="lb-keep" title="Nothing in the log is ever deleted">${fmt(sum.all_rows)} rows in the log${since ? ` since ${esc(since)}` : ""} · none is ever deleted</span>` : "";
    let left;
    if (S.tab === "live") left = `<span>${n ? `Showing ${fmt(n)} of ${fmt(S.total)}` : ""}</span>${n < S.total ? `<button type="button" class="sm" onclick="lbMore()">Load more</button>` : ""}`;
    else {
      const pages = Math.max(1, Math.ceil(S.total / S.size)), a = n ? (S.page - 1) * S.size + 1 : 0;
      left = `<span>${n ? `Showing ${fmt(a)}–${fmt(a + n - 1)} of ${fmt(S.total)}` : ""}</span><span class="lb-pager"><button type="button" class="sm" ${S.page <= 1 ? "disabled" : ""} onclick="lbPage(${S.page - 1})" title="Newer rows">‹</button><span>Page <input type="number" min="1" max="${pages}" value="${S.page}" onchange="lbPage(this.value)" data-notr> of ${fmt(pages)}</span><button type="button" class="sm" ${S.page >= pages ? "disabled" : ""} onclick="lbPage(${S.page + 1})" title="Older rows">›</button></span>
        <select onchange="lbSize(this.value)" title="Rows on a page">${[50, 100, 200].map(v => `<option value="${v}"${v === S.size ? " selected" : ""}>${v} per page</option>`).join("")}</select>`;
    }
    el.innerHTML = `<div class="lb-fl">${left}</div>${keepNote}`;
  }
  function build() {
    const n = document.createElement("div");
    n.className = "card lb"; n.id = "lb";
    n.innerHTML = `<div class="lb-head"><button type="button" class="lb-fold" id="lb-fold" aria-expanded="true" onclick="lbFold()" title="Close the log"><b class="lb-chev">›</b></button><div class="lb-ttl"><h3>Log</h3><small>Everything the panel does, and everything that goes wrong. Nothing in it is ever deleted.</small></div><span class="sp"></span><div class="tabs lb-tabs" id="lb-tabs"></div></div>
      <div class="lb-tools"><label class="lb-search"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.5 4.5"/></svg><input id="lb-q" type="text" placeholder="Search the log: a name, a word, an error…" autocomplete="off" spellcheck="false" data-lpignore="true" value="${esc(S.q)}" oninput="lbSearch(this.value)" onkeydown="lbKey(event)"><button type="button" class="lb-x" id="lb-x" hidden onclick="lbClear()" title="Clear the search" aria-label="Clear the search">✕</button></label>
        <select class="lb-catsel" id="lb-cat" aria-label="Category" title="Show one category of the log" onchange="lbCat(this.value)" onblur="lbCats()"><option value="all">All categories</option></select>
        <div class="lb-kinds" id="lb-kinds"></div><span class="sp"></span><span id="lb-live"></span><button type="button" class="sm" onclick="lbExport()" title="Download what is shown, all of it, as a CSV file (opens in Excel)">⬇ Download</button></div>
      <div class="lb-range" id="lb-range" hidden></div>
      <div class="lb-list" id="lb-list"></div><div class="lb-foot" id="lb-foot"></div>`;
    n.querySelector("#lb-list").addEventListener("scroll", e => { S.scroll = e.target.scrollTop; }, {passive: true});
    return n;
  }

  /* closed (the owner, 2027-01-01: "a bar or a button: I press it and it opens"): only its bar is on the page, and nothing is asked from the server; open until it is closed or the panel is loaded again */
  function bar() {
    const b = document.createElement("button");
    b.type = "button"; b.className = "lb-bar"; b.setAttribute("aria-expanded", "false"); b.onclick = () => lbFold();
    b.innerHTML = `<i>${SI.doc}</i><b>Log</b><small>Everything the panel did</small><span class="sp"></span><span class="lb-open">Open</span><b class="lb-chev">›</b>`;
    return b;
  }

  /* ---- what the operator does */
  window.lbFold = () => { S.shown = !S.shown; const slot = document.getElementById("lb-slot"); if (!slot) return; lbMount(slot); if (S.shown) slot.scrollIntoView({behavior: "smooth", block: "start"}); };
  window.lbMount = slot => {          // the Dashboard calls it each time it draws itself: the same box is put in the new page
    if (!slot) return;
    if (!S.shown) { if (!slot.querySelector(".lb-bar")) slot.replaceChildren(bar()); return; }
    const first = !S.node;
    if (first) { S.node = build(); paintBar(); paintList(); }
    if (S.node.parentNode !== slot) slot.replaceChildren(S.node);      // (a box that is there already is not taken out and put back: an open drop-down would close)
    const list = $l("#lb-list"); if (list) list.scrollTop = S.scroll;
    if (first || Date.now() - S.loadedAt > 20000) load({quiet: !first});
    else { paintBar(); paintFoot(); }
  };
  window.lbTab = t => { if (S.tab === t) return; S.tab = t; S.paused = false; S.scroll = 0; refilter(); };
  window.lbKind = k => { S.kind = k; refilter(); };
  window.lbCat = c => { S.cat = c; const el = $l("#lb-cat"); if (el) el.classList.toggle("on", c !== "all"); refilter(); };
  window.lbCats = () => paintCats();
  window.lbRange = r => { S.range = r; S.around = 0; if (r === "custom" && !S.from) { S.from = dayKey(nowSec() - 6 * 86400); S.to = dayKey(nowSec()); } refilter(); };
  window.lbDate = (w, v) => { S[w] = v; refilter(); };
  window.lbSearch = (v, now) => { clearTimeout(S.qt); S.qt = setTimeout(() => { S.q = v; refilter(); }, now ? 0 : 300); const x = $l("#lb-x"); if (x) x.hidden = !v; };
  window.lbKey = e => { if (e.key === "Enter") lbSearch(e.target.value, true); else if (e.key === "Escape") lbClear(); };
  window.lbClear = () => { const i = $l("#lb-q"); if (i) { i.value = ""; i.focus(); } lbSearch("", true); };
  window.lbPause = () => { S.paused = !S.paused; paintBar(); if (!S.paused) poll(); };
  window.lbReload = () => load();
  window.lbMore = () => load({more: true, noSum: true, quiet: true});
  window.lbPage = p => { const max = Math.max(1, Math.ceil(S.total / S.size)); S.page = Math.min(max, Math.max(1, parseInt(p, 10) || 1)); S.open = null; S.scroll = 0; load().then(() => { const l = $l("#lb-list"); if (l) l.scrollTop = 0; }); };
  window.lbSize = v => { S.size = +v || 100; refilter(); };
  window.lbOpen = async id => {
    S.open = S.open === id ? null : id; paintList();
    const e = S.rows.find(x => x.id === id);
    if (S.open !== id || !e || !e.has_detail || id in S.det) return;
    try { S.det[id] = (await api("/api/events/" + id)).event.detail; } catch (err) { S.det[id] = "The details could not be read: " + err.message; }
    const pre = $l("#lb-pre-" + id); if (pre) pre.textContent = S.det[id];
  };
  window.lbOnly = id => { const e = S.rows.find(x => x.id === id); if (!e || !e.ref) return; const i = $l("#lb-q"); if (i) i.value = e.ref; lbSearch(e.ref, true); };
  window.lbAround = id => { const e = S.rows.find(x => x.id === id); if (!e) return; S.tab = "history"; S.range = "around"; S.around = e.ts; S.kind = "all"; S.cat = "all"; S.q = ""; const i = $l("#lb-q"); if (i) i.value = ""; refilter().then(() => { S.open = id; paintList(); }); };
  window.lbCopy = async id => {
    const e = S.rows.find(x => x.id === id); if (!e) return;
    if (e.has_detail && !(id in S.det)) { try { S.det[id] = (await api("/api/events/" + id)).event.detail; } catch (err) { /* copy what there is */ } }
    const t = [`${utc(e.ts)}  [${catName(e.domain)}]  ${e.text}`, e.ref ? "about: " + e.ref : "", e.actor ? "who: " + e.actor : "", e.op ? "produced by: " + e.op : "", S.det[id] ? "\n" + S.det[id] : ""].filter(Boolean).join("\n");
    try { await navigator.clipboard.writeText(t); } catch (err) { const a = document.createElement("textarea"); a.value = t; document.body.appendChild(a); a.select(); try { document.execCommand("copy"); } catch (e2) { /* no clipboard */ } a.remove(); }
    toast("✓ Copied", "ok");
  };
  window.lbExport = () => {          // everything that matches the search, the chips and the time - not only the page on the screen
    const a = document.createElement("a"); a.href = "/api/events/export?" + qs(); a.download = ""; document.body.appendChild(a); a.click(); a.remove();
    toast("Preparing the file - every row that matches goes into it", "ok");
  };
})();
