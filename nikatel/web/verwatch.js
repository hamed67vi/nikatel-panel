/* The page that stays open across an update.

   The page links its files with their change time (/static/app.js?v=...), so a page that is LOADED after an update is new. A page that was already OPEN keeps the old scripts in memory and goes on drawing
   the old screens - the owner, 2026-12-06: he pressed Update and his open tab still showed the three old boxes ("it is still the same as before"). So the page asks /api/health, once a minute and when the
   tab comes to the front again, for the change time of the newest file (`assets`, signed-in pages only) and compares it with the newest one it was loaded with. A different time means the panel was updated:

   - it looks again a few seconds later (the first sight can be the moment the files are swapped and the panel is about to restart; a restart makes the question fail, which only means "later"),
   - then, when the page is not in the middle of something, it loads itself again with a fresh address (a window is open, or a field has text typed in it: a bar says so and has a button instead -
     the page loads itself as soon as that is over),
   - it never does that twice for the same change within ten minutes (a page that comes back still old shows the bar with its button, not a loop). */
(() => {
  "use strict";
  const POLL = 60000, SOON = 8000, BUSY = 10000, AGAIN = 600000, KEY = "nk.vw";
  const stampOf = e => { const m = /[?&]v=(\d+)/.exec(e.getAttribute("src") || e.getAttribute("href") || ""); return m ? +m[1] : 0; };
  const mine = Math.max(0, ...[...document.querySelectorAll("script[src], link[rel=stylesheet][href]")].map(stampOf));      // (the files this page was loaded with: read once, now)
  if (!mine) return;      // (a page without change times, such as a saved copy: nothing to compare)

  let target = 0, hits = 0, timer = null;
  const T = s => (window.I18N && typeof window.I18N.tr === "function" ? window.I18N.tr(s) : s);
  const later = ms => { clearTimeout(timer); timer = setTimeout(check, ms); };

  const busy = () => {
    const m = document.querySelector("#modal .modal");
    if (m && m.getClientRects().length) return true;      // a window is open (a minimised one is hidden: it does not count)
    const a = document.activeElement;
    return !!(a && a.matches && a.matches("input:not([type=checkbox]):not([type=radio]):not([type=button]):not([type=submit]):not([type=range]), textarea, [contenteditable=true]")
      && String(a.value != null ? a.value : a.textContent).trim());      // a field with text in it: it would be lost
  };

  const bar = () => {
    let b = document.getElementById("nk-vw");
    if (!b) {
      b = document.createElement("div"); b.id = "nk-vw"; b.setAttribute("role", "status");
      b.style.cssText = "position:fixed;left:50%;bottom:52px;transform:translateX(-50%);z-index:100000;display:flex;gap:12px;align-items:center;padding:10px 14px;border-radius:12px;"
        + "background:var(--uk-card,#161a35);color:var(--uk-text,#e8eaf6);border:1px solid var(--warn,#f5b83d);box-shadow:0 8px 28px rgba(0,0,0,.45);font-size:13px;line-height:1.5;max-width:min(92vw,560px)";
      b.innerHTML = '<span></span><button type="button" class="sm" style="flex:none"></button>';
      b.querySelector("button").onclick = () => go(true);
      document.body.appendChild(b);
    }
    return b;
  };
  const show = (text, button) => { const b = bar(), k = b.querySelector("button"); b.querySelector("span").textContent = T(text); k.hidden = !button; k.textContent = button ? T(button) : ""; };
  const hide = () => { const b = document.getElementById("nk-vw"); if (b) b.remove(); };

  /* load the page again; `forced`: the button was clicked, so the guard against a loop does not apply. Returns false when the guard held it back. */
  const go = forced => {
    let seen = {};
    try { seen = JSON.parse(sessionStorage.getItem(KEY) || "{}"); } catch (e) { /* storage is blocked: no guard then */ }

    if (!forced && seen.target === target && Date.now() - (seen.at || 0) < AGAIN) {
      show("The panel was updated, but this page still looks old. Reload it again.", "Reload now");
      return false;
    }

    try { sessionStorage.setItem(KEY, JSON.stringify({target, at: Date.now()})); } catch (e) { /* storage is blocked */ }
    show("The panel was updated - loading the new version");
    setTimeout(() => location.replace(location.pathname + "?r=" + Date.now() + location.hash), forced ? 0 : 1500);      // (the same fresh address the update window uses)
    return true;
  };

  async function check() {
    clearTimeout(timer);
    let j = null;

    try { const r = await fetch("/api/health", {cache: "no-store", credentials: "same-origin"}); if (r.ok) j = await r.json(); } catch (e) { /* a restart, or no network: asked again soon */ }

    if (!j) { later(target ? SOON : POLL); return; }      // (no answer: what was seen is kept)
    const now = +j.assets || 0;

    if (!now || now === mine) { target = 0; hits = 0; hide(); later(POLL); return; }      // (the same files; or a page that is not signed in, which is told nothing)
    if (now !== target) { target = now; hits = 0; }

    if (++hits < 2) { later(SOON); return; }      // (the panel must say it twice)

    if (busy()) { show("The panel was updated. Reload this page to use the new version.", "Reload now"); later(BUSY); return; }
    if (!go(false)) later(POLL);
  }

  document.addEventListener("visibilitychange", () => { if (!document.hidden) later(1500); });      // (a tab left in the background for hours looks at once when it comes back)
  window.addEventListener("online", () => later(1500));
  window.nkVerwatch = {check, mine, state: () => ({target, hits})};      // (the tests drive it)
  later(POLL);
})();
