"""Application factory and command line."""
from __future__ import annotations

import argparse
import secrets
import sys
import time
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, auth, jobs
from . import log as logmod
from . import ssh as ssh_mod
from .api import router as api_router
from .api import sub as sub_api
from .config import get_settings
from .db import init_db, session
from .services import (
    abroadcut,
    aiwatch,
    alerts,
    autopilot,
    backup,
    balance,
    bandwidth,
    besttoday,
    bigpacket,
    builder,
    carry,
    cfgstats,
    chronic,
    comeback,
    commander,
    configs,
    costs,
    demo,
    detour,
    directlook,
    dnsenc,
    dnstunnel,
    doctor,
    duel,
    engines,
    extras,
    facts,
    failover,
    farstandby,
    freesignals,
    gamedns,
    googleexit,
    hardening,
    housekeeping,
    janitor,
    knowledge,
    l2tpsweep,
    l2tpwatch,
    lanes,
    livebw,
    logcapture,
    natout,
    netwatch,
    nodedns,
    nodes,
    noipv6,
    onward,
    oplog,
    orphans,
    outbound,
    panels,
    pathprobe,
    pg_auto,
    pg_watch,
    probe,
    pulse,
    purpose,
    reachscout,
    replace,
    report,
    reserveports,
    retypewatch,
    sentinel,
    speedcap,
    standby,
    standin,
    statuspage,
    tcpmem,
    trident,
    tunnel_test,
    tunnels,
    twin,
    underuse,
    userq,
    warpwatch,
    watch,
    ways,
    weather,
    webfiles,
    wiremeter,
    witness,
)
from .services import events as evlog

log = logmod.get_logger("http")
WEB = Path(__file__).parent / "web"
ERROR_CODES = {400: "bad_request", 401: "not_signed_in", 402: "license_needed", 403: "forbidden", 404: "not_found", 405: "method_not_allowed", 409: "conflict", 422: "invalid",
               413: "too_large", 429: "too_many_requests", 500: "internal", 502: "upstream_failed", 503: "unavailable"}      # docs/api.md: one error shape, these codes


def error_json(status: int, message: str, code: str | None = None, headers: dict | None = None) -> JSONResponse:
    """The one error shape of the API: {"ok": false, "error": <sentence>, "code": <slug>}."""
    return JSONResponse({"ok": False, "error": str(message), "code": code or ERROR_CODES.get(status, "error")}, status_code=status, headers=headers)


SLOW_MS = 3000          # an API answer slower than this is written to the log, so the slow routes are found instead of guessed
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}      # the requests that change something: every one of them is a row of the log (who, what, how it ended)


def _audit_row(request: Request, status: int, ms: float, actor: str, rid: str) -> dict | None:
    """The log row of one API request: every change the operator (or a token) asked for, and every request that failed. None for the rest (the page's own reads)."""
    path, method = request.url.path, request.method

    if not path.startswith("/api/") or path.startswith("/api/auth/") or get_settings().demo:      # (signing in has its own rows, the "security" ones)
        return None

    if method not in MUTATING and status < 400:
        return None

    op = f"http:{method} {path}"[:64]

    if status < 400:
        return evlog.row("info", "audit", f"Request {method} {path} done in {int(ms)} ms", "", actor=actor, op=op)

    why = str(getattr(request.state, "nk_err", "") or "")

    if not why:
        try:
            why = HTTPStatus(status).phrase
        except ValueError:
            why = "error"

    return evlog.row("bad" if status >= 500 else "warn", "audit" if method in MUTATING else "api", f"Request {method} {path} failed with {status}: {why[:300]}", "", outcome="failed", actor=actor,
                     detail=f"{method} {path} answered {status} after {int(ms)} ms. Request id: {rid}.", op=op)
MAX_BODY = 8 * 1024 * 1024      # a request body this big is never a real one (the biggest honest JSON is a core config); the backup upload has its own, larger limit


class _BodyLimit:
    """The limit of MAX_BODY for the requests that do not SAY how big they are. The look at `Content-Length` (in the middleware below) cannot see a body sent in chunks: 40 MB of it, before any sign-in, was read into memory
    whole and parsed (+88 MB), and a gigabyte of it would take the machine's memory - there is no swap on the panel's server. Here the bytes are counted as the route reads them; the one over the limit is a 413."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        limit = backup.MAX_RESTORE + 1_000_000 if scope.get("path") == "/api/backup/restore-upload" else MAX_BODY
        seen = 0

        async def counted():
            nonlocal seen
            msg = await receive()

            if msg["type"] == "http.request":
                seen += len(msg.get("body") or b"")

                if seen > limit:
                    raise StarletteHTTPException(413, "the request is too big")

            return msg

        await self.app(scope, counted, send)


# the files index.html links with `?v=<change time>` (a deploy never shows an old copy to a page that is loaded); /api/health tells a signed-in page the newest of those times, so a page
# that stays OPEN across an update can tell that it is old (services/webfiles.py, web/verwatch.js)
_STAMPED = (
    "app.js", "analyst.js", "knowledge.js", "review.js", "outbound.js", "bale.js", "pg_common.js", "pg_access.js", "pg_nodes.js", "pg_srvnode.js", "pg_cores.js",
    "pg_admin.js", "pg_roles.js", "pg_client.js", "pg_users.js", "pg_hosts.js", "pg_kinds.js", "pg_usage.js", "pg_configs.js", "pg_update.js", "replace.js", "newip.js", "lab.js", "logbox.js", "needs.js",
    "logbox.css", "one.css", "verwatch.js", "i18n.fa.log.js", "costs.js", "gamedns.js", "natout.js", "natout.css", "l2tp.js", "l2tp.css", "pg.css", "pg_access.css", "pg_nodes.css", "pg_cores.css", "pg_admin.css",
    "pg_usage.css", "pg_configs.css", "pg_kinds.css", "lab.css", "costs.css", "doctor.css", "fluid.css", "uikit.css", "login.css", "light.css", "app.css", "mobile.css",
    "mobile2.css", "early.js", "fluid.js", "i18n.js", "i18n.fa.ui.js", "i18n.fa.msg.js", "i18n.fa.doctor.js", "i18n.fa.ui2.js"
)
webfiles.register(_STAMPED)


def _index_html() -> str:
    """index.html; the script and stylesheet links carry their change time, so a deploy never shows an old copy."""
    html = (WEB / "index.html").read_text(encoding="utf-8")

    for name in _STAMPED:
        html = html.replace(f"/static/{name}", f"/static/{name}?v={webfiles.stamp(name)}")

    from .services import license

    sections = [k for k, on in (("l2tp", license.has("l2tp")), ("finance", get_settings().finance)) if on]          # (the optional sections of THIS install: the page draws only these - web/app.js, SECTIONS)
    edition = ' data-edition="lite"' if license.lite() else ""          # (the limited edition: the page draws only Servers, Network and the Settings that belong to them)
    html = html.replace('<html lang="en">', f'<html lang="en" data-sections="{",".join(sections)}"{edition}>', 1)
    return html


def _m_html() -> str:
    """The phone assistant's page (/m); its script and stylesheet carry their change time like the panel's."""
    html = (WEB / "m.html").read_text(encoding="utf-8")

    for name in ("m.js", "m.css"):
        try:
            stamp = int((WEB / name).stat().st_mtime)
        except OSError:
            stamp = 0

        html = html.replace(f"/static/{name}", f"/static/{name}?v={stamp}")

    return html


def _m_manifest(entry: str) -> dict:
    """The web-app manifest of the phone assistant: the icon on the home screen opens /m (behind the secret entry path when there is one), without the browser's bars."""
    start = (f"/{entry}" if entry else "") + "/m"
    return {"name": "Nikatel assistant", "short_name": "Assistant", "start_url": start, "scope": "/", "display": "standalone", "orientation": "portrait", "background_color": "#0b0e24", "theme_color": "#0b0e24", "lang": "fa", "dir": "rtl",
            "icons": [{"src": "/static/m-icon-180.png", "sizes": "180x180", "type": "image/png", "purpose": "any"}, {"src": "/static/favicon.svg", "sizes": "any", "type": "image/svg+xml"}]}


# the public demo: what it never serves (a key pair is made on the first read, the API description and the log are for the operator, the rest reach out of the machine - the diagnose and the
# PasarGuard certificate are GETs that open SSH sessions: a visitor must not be able to start those, one per request, toward the invented servers)
_DEMO_BLOCK = ("/api/nodes/user-key", "/api/system/", "/api/arvan", "/api/radar", "/api/logs", "/api/openapi.json", "/api/docs", "/launcher", "/api/backup/download", "/api/tokens", "/api/auth/security", "/api/servers/where", "/api/shopbot", "/api/autopilot/diagnose", "/pasarguard-cert", "/api/commander")
_DEMO_HITS: dict[str, list[float]] = {}
_DEMO_LIMIT, _DEMO_WINDOW = 300, 60.0         # requests per client address per minute: a page load is a few dozen, a group of people looking is fine, a script hammering is not


def _demo_refuse(request: Request) -> JSONResponse | None:
    """The three things the demo refuses: a change, a route that is not for visitors, a client that asks too often. None = let it through."""
    p = request.url.path

    if not p.startswith("/api/"):
        return None

    msg = "This is a read-only demo with invented data - nothing can be changed here."

    if request.method not in ("GET", "HEAD", "OPTIONS"):
        return error_json(403, msg, "read_only_demo")

    if any(b in p for b in _DEMO_BLOCK):
        return error_json(403, "Not available in the demo.", "read_only_demo")

    ip, now = auth.client_ip(request), time.time()
    hits = [t for t in _DEMO_HITS.get(ip, []) if now - t < _DEMO_WINDOW]
    hits.append(now)
    _DEMO_HITS[ip] = hits

    if len(_DEMO_HITS) > 5000:
        for k in [k for k, v in _DEMO_HITS.items() if not v or now - v[-1] > _DEMO_WINDOW]:
            _DEMO_HITS.pop(k, None)

    if len(hits) > _DEMO_LIMIT:
        return error_json(429, "Too many requests - slow down a little.", headers={"Retry-After": "30"})

    return None


def _harden(resp) -> None:
    """Browser-side protection on every answer: no framing, no type sniffing, no referrer leaks, no powerful features."""
    h = resp.headers
    h["X-Frame-Options"] = "DENY"
    h["X-Content-Type-Options"] = "nosniff"
    h["Referrer-Policy"] = "no-referrer"
    h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
    h["Cross-Origin-Opener-Policy"] = "same-origin"
    h["Cross-Origin-Resource-Policy"] = "same-origin"
    h["Strict-Transport-Security"] = "max-age=31536000"
    h["X-Robots-Tag"] = "noindex, nofollow"
    # what the browser may load and where it may send: only this origin (plus the flag pictures), never inside a frame
    h["Content-Security-Policy"] = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                                    "font-src 'self'; img-src 'self' data:; connect-src 'self'; "
                                    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'")


def _engine_cache() -> None:
    engines.prefetch()


def _register_jobs() -> None:
    s = get_settings()
    jobs.register("servers", s.server_sample_interval, facts.sample_all)
    from . import ssh as _ssh

    _ssh.set_jump_provider(nodes.jump_candidates)                # a server whose direct SSH stalls is reached through another Iran server (ssh.py)
    jobs.register("pulse", 3, pulse.run)                        # a server that is switched off is called off within ~8 s (two misses of 3 s), a server that came back is put back within seconds; the tunnels that end on it are looked at at once (1.69.49)
    from .services import vantage

    jobs.register("vantage", 60, vantage.run)                   # an Iran server the panel's host cannot connect to is asked about from INSIDE Iran (the Iran servers of the panel, check-host.net): on, even when it is cut from abroad (services/vantage.py)
    jobs.register("abroadcut", abroadcut.EVERY, abroadcut.run)              # (1.69.435) an Iran server whose address is open only inside Iran ("Iran access"): its card says so with the time it has lasted, and the Log says it once after half an hour - its tunnels dial out and keep working, so nothing else shows it
    jobs.register("dnstunnel", dnstunnel.EVERY, dnstunnel.run)          # (1.69.440) the servers that carry a DNS tunnel: their card says DNS, and DNS ✕ when it does not answer
    jobs.register("tunnels", s.tunnel_check_interval, tunnels.check_all)
    jobs.register("tunnels-fast", 8, tunnels.check_unhealthy)   # the tunnels that are not up are looked at again every ~8 s (and at once when a server goes off or comes back)
    jobs.register("livebw", 5, livebw.run)                      # what the users use of each tunnel RIGHT NOW: the counters of its card on the Iran server, every 5 s while the page looks at the tunnels, every 30 s otherwise (services/livebw.py)
    jobs.register("alerts", 5, alerts.run)                      # every 5 s: the states the checkers wrote become one DOWN / UP message once they held for down_seconds / up_seconds (was every 60 s, after 3 checks and 4 minutes down, 10 minutes up); a message Telegram did not take is sent again (services/alerts.py)
    jobs.register("report", 300, report.run)
    if get_settings().finance:          # (switched off by default, 2026-11-11: no rate is read from the web and no month is made ahead for a page nobody can open)
        jobs.register("cost-rates", 600, costs.run_rates)           # the Costs page: today's dollar, euro and lira from chand.online by themselves (a read every 30 minutes, retried after 5 when it failed; the owner can switch it off)
        jobs.register("cost-warm", 120, costs.run_warm)           # the Finance page: the current month is made ahead, so the page opens at once
    jobs.register("backup", 300, backup.scheduled)
    jobs.register("repair", 5, autopilot.repair_cycle)          # the plain restarts and the climb of a cut tunnel every 5 s, and at once when a tunnel is cut or a repair ends (was every 20 s: each hand-off waited ten to twenty seconds); the look at lossy tunnels every five minutes (one job, not three)
    jobs.register("sentinel", 5, sentinel.run)                  # every 5 s (was 10: measured on the test servers, a cut was called down 8-10 s after it happened and nearly all of that was the wait for the next tick), ONE light command per server over the shared SSH connection: are the units active, is the GRE card up, does the GRE peer answer - a tunnel that is up and loses one of them is checked at once, not at the next turn of the minute cycle (services/sentinel.py)
    jobs.register("standby", 5, standby.run)                    # the warm standby of the tunnels the owner marked (services/standby.py): built beside the tunnel on shifted ports, looked at every 15 s, the users' ports handed to it a few seconds after the tunnel is cut (and at once when a tunnel falls) and back when the tunnel has held for a minute; nothing happens while no tunnel is marked
    jobs.register("lanes", 10, lanes.run)                       # the lanes (services/lanes.py): a tunnel that is nearly full shares its NEW connections with its warm standby (a NAT rule on the Iran server; nobody is cut); OFF until the owner switches it on, nothing happens while no tunnel has a standby
    jobs.register("trident", 5, trident.run)                        # the Trident (services/trident.py): a marked tunnel and its strands (tunnels of other kinds between the same two servers) share the users' NEW connections by live quality - one NAT chain on the Iran server, replaced in one transaction; OFF until the owner marks a tunnel, nothing happens while none is marked
    jobs.register("weather", 60, weather.run)                   # the weather of the routes (services/weather.py): what each family of carriers does on each route now, from the fleet, the probes and the builds - the Trident's weights and choices read it; a light probe of one Trident pair every ten minutes while calm
    jobs.register("netwatch", 300, netwatch.probe_all, cut=True)
    jobs.register("cpu-balance", 600, balance.run)              # a busy server whose network work sits on one core gets RPS (the Doctor does it by itself; no tunnel is touched)
    jobs.register("underuse", 1800, underuse.run)               # a server that carries little is looked at: its own network may be the reason; what the kernel settings can fix is fixed
    jobs.register("quality", 1800, besttoday.refresh, cut=True)           # the latency, jitter and loss of every tunnel are measured again every half hour (read-only, PINGS ONLY since 1.69.226 - no data moved; the speed is the bandwidth job's): the ranking of the best tunnels of the day uses them
    jobs.register("usercut", 30, userq.cut_lane)                 # (1.69.449) a tunnel that is up while every config riding it is down: its ready standby is tried at once, not after the grade and its waits
    jobs.register("userq", 300, userq.run)                      # what the USERS get through every tunnel: the probe's tests of the configs that ride it, each against its own week; the grade of the tunnel, a look by the Doctor when it falls (services/userq.py)
    jobs.register("pathprobe", pathprobe.EVERY, pathprobe.run)   # the LAYERED look (1.69.290): the node from abroad, the tunnel on its Iran server itself, the Iran network to it - light, in parallel, a verdict per tunnel, a restart of a tunnel that resets new connections, a small tag on a foreign server whose node does not answer (services/pathprobe.py)
    jobs.register("comeback", 60, comeback.run)                 # a cut tunnel that was swapped to an emergency type: its old type is tested again with growing waits (5, 10, 20 ... min) and the tunnel goes back when it is clearly better (services/comeback.py)
    jobs.register("reachscout", reachscout.EVERY, reachscout.run)          # (1.69.331) a foreign server that is filtered in Iran: which OTHER Iran servers reach it (ping, then TCP handshakes), and the tunnel types surveyed between them on quiet servers - before its Iran server fails (services/reachscout.py)
    jobs.register("knowledge", 600, knowledge.run)            # what the Doctor KNOWS about every pair of servers: the night survey of the tunnel types, one pair at a time, when nothing else needs the servers (services/knowledge.py)
    jobs.register("wiremeter", wiremeter.EVERY, wiremeter.run, cut=True)    # what every tunnel costs on the wire against what its users move: three light reads of an Iran server every 10 minutes, nothing is changed (1.69.266)
    jobs.register("duel", duel.EVERY, duel.run)                    # the duel (1.69.268): a tunnel and its warm standby tested one after the other, round after round; a standby that is clearly faster in every round becomes the tunnel's type, by the Doctor's own no-cut change and its rails
    jobs.register("movefinish", 60, failover.resume_finish)       # the end of a move that a restart of the panel cut short (wait for the users, remove the old tunnel, give the new one its name) is finished (the next version, services/failover.py)
    jobs.register("ways", ways.EVERY, ways.run)                           # (1.69.338) every road the Doctor knows to a foreign server that is filtered in Iran (direct, the other way round, in two pieces), ranked once a day and told when the best changes
    jobs.register("natout", natout.EVERY, natout.run)                     # (1.69.454) the outbounds of the national doors: one small read a minute (alive, bytes carried), no test; nothing while no door is chosen
    jobs.register("gamedns", gamedns.EVERY, gamedns.run)                  # (1.69.373) the gaming DNS: one read of every node each half minute, the registrations of the customers into the document, the document to the nodes; nothing without a node
    jobs.register("statuspage", statuspage.EVERY, statuspage.run)         # (1.69.369) the public status page of the configs: one small document a minute to the owner's web server; off until he switches it on
    jobs.register("speedcap", speedcap.EVERY, speedcap.run)               # (1.69.352) an Iran server whose CPU stays full holds every connection of a user to a number of megabits, step by step, and lets go when it is calm: a few heavy downloads must not take the server from everybody
    jobs.register("bigpacket", bigpacket.JOB_EVERY, bigpacket.run)          # (1.69.360) do large packets from abroad reach each Iran server? the config tests run inside Iran and cannot see it; nothing is changed, the owner is told
    jobs.register("googleexit", googleexit.JOB_EVERY, googleexit.run)        # (1.69.358) does Google still accept the address the AI configs use for Flow, Gemini and NotebookLM? asked every three hours; a refused address is changed for the other one of its server
    jobs.register("aiwatch", aiwatch.JOB_EVERY, aiwatch.run)        # (1.69.428) do ChatGPT, Claude, Grok, Gemini and the other AI sites still answer through each AI config? asked every three hours from the probe; a refusal that holds is told, nothing is changed
    jobs.register("farstandby", farstandby.EVERY, farstandby.run)             # (1.69.375) the far standby of every tunnel: a second tunnel from ANOTHER Iran server, kept idle; a tunnel that is cut hands its users to it inside Iran (the detour's rules), and they go back when it has held
    jobs.register("twin", twin.EVERY, twin.run)                           # (1.69.392) a foreign server that is OFF: the users of its tunnels are carried on inside Iran to a tunnel of the other server of the same location (the detour's rules), and go back when their own tunnel has held
    jobs.register("standin", standin.EVERY, standin.run)                    # (1.69.418) a foreign server that is OFF or FILTERED in Iran: the names its direct configs dial are pointed at another server of the same core until it is fine again, and its card says so
    jobs.register("directlook", directlook.EVERY, directlook.run, cut=True)            # (1.69.419) is the ADDRESS of every foreign server good from every Iranian network? each Iran server pulls a small file through the server's REALITY port, as the user of a direct config does; a fault twice in a row is a tag on the card
    jobs.register("watch", watch.EVERY, watch.run)                        # (1.69.398) the watchdog on the Iran servers the owner chose: their list is kept up to date, their state is read, a takeover they made is adopted
    jobs.register("detour", detour.EVERY, detour.run)                     # (1.69.353) the detours of the Iran servers that are cut from abroad: a port goes back to the server's own tunnel when that carries again, a port that leads nowhere is let go, rules a reboot took away are put again
    jobs.register("replace", replace.EVERY, replace.run)                    # (1.69.355) the replacement of a server that a restart of the panel cut short goes on; a new node gets the old name back at night
    jobs.register("onward", onward.EVERY, onward.run)                     # (1.69.337) the onward ports of the chained tunnels: a unit that is gone is put again, a far server that does not answer is told, the tunnels that ride one are labelled
    jobs.register("hardening", hardening.EVERY, hardening.run)         # (1.69.341) Abuse rules and key-only SSH on every exit server by the Doctor itself, a new server too: one step on one server per run, checked, put back if a check fails (key-only: with a ten-minute revert timer on the server)
    jobs.register("dnsenc", dnsenc.EVERY, dnsenc.run)                   # (1.69.346) DNS is encrypted on every exit server by the Doctor itself, a new server too, and it heals / takes out what fails: one server per run, checked, fail-open on the server (services/dnsenc.py)
    jobs.register("noipv6", noipv6.EVERY, noipv6.run)                   # (1.69.340) IPv6 is turned off on every exit server by the Doctor itself, a new server too: an address left on a foreign server that carries a node (or is new) -> the reviewed action, checked, put back if a check fails
    jobs.register("tcpmem", tcpmem.EVERY, tcpmem.run)                   # (1.69.451) closed connections that fill the TCP memory of a server slow every connection: its limit is raised by the Doctor, no restart
    jobs.register("reserveports", reserveports.EVERY, reserveports.run)   # the ports xray and pg-node listen on are kept out of the kernel's pool for outgoing connections on every foreign server that has a PasarGuard node, so an xray restart cannot fail with "address already in use" (1.69.321, services/reserveports.py)
    jobs.register("chronic", chronic.EVERY, chronic.run)           # the chronic look (1.69.269): a tunnel cut eight times in a week - three of them in the last day - is moved to a steadier Iran server by the Doctor's own move (mode move), and told; a server with two chronic tunnels says so
    jobs.register("bandwidth", 60, bandwidth.run)               # the bandwidth of every tunnel: one light measurement per minute at most (two connections, 120 MB at most; through the door for BackPack / Paqet / Chisel), each tunnel about every 4 hours (1.69.226; was 90 minutes) and not at all while its own users carry 60 % of its usual level; a drop is looked at by the Doctor (services/bandwidth.py)
    jobs.register("freesignals", freesignals.EVERY, freesignals.run, cut=True)     # the free quality signals (1.69.281): the TCP of the tunnels themselves (what the kernel resent) and the users against the same hour of the last days - no byte is sent; a bad one asks the bandwidth job for a speed test (services/freesignals.py)
    jobs.register("temp-purge", 600, tunnel_test.purge_stale)
    jobs.register("housekeeping", 6 * 3600, housekeeping.run)   # old events and finished repair stories go; the write-ahead log is folded back
    jobs.register("engine-cache", 6 * 3600, _engine_cache)      # the tunnel cores the panel's cache lacks are downloaded (verified), so a server added later gets them at once (the owner, 2026-10-16: "they must install by themselves"); nothing is changed on any server
    jobs.register("engines-auto", 600, engines.auto_run)         # the Doctor keeps the tunnel cores up to date, once a night, ALWAYS (the owner, 2026-11-04; services/engines.py auto_run): one server at a time, the quietest first, the old build put back when a new one does not hold
    jobs.register("carry", carry.EVERY, carry.run)                  # the Doctor asks every port of every tunnel that is up whether it really CARRIES a connection, every 3 minutes, one light command per Iran server; a port that does not (and whose service answers) is repaired by itself: restart, rebuild, another Iran server (services/carry.py)
    jobs.register("test-users", 1800, panels.keep_test_users)       # the test user of the probe on every panel is kept fit (no quota, not expired): without it every full test of every config fails (1.69.215)
    jobs.register("subscriptions", configs.FOLLOW_EVERY, configs.sync_all_subscriptions)       # every group follows its saved subscription: new configs come under the probe by themselves (1.69.215; every five minutes since 1.69.221, was six hours)
    jobs.register("subscriptions-soon", 10, configs.follow_due)         # a host of a PasarGuard panel was made, changed or deleted in the panel: the groups follow ~20 s later (1.69.221)
    jobs.register("nodedns", nodedns.EVERY, nodedns.run)         # the Doctor asks each foreign server how fast it answers a name lookup; a dead resolver in front of the list (5 s for every new site, a config that "is down" behind a connected tunnel) is put right by itself (1.69.221)
    jobs.register("purpose", purpose.EVERY, purpose.run)       # every tunnel says what it is for: the hosts of the economy (ECO) and AI configs are placed on the tunnels they end on (1.69.216)
    jobs.register("retypewatch", retypewatch.EVERY, retypewatch.run)       # after a change of a tunnel's type the users are watched: they leave a type they dislike, and the old type goes back (1.69.220)
    jobs.register("orphans", orphans.EVERY, orphans.run)       # the Doctor takes off what nothing owns: the standby of a removed tunnel, idle units and links on the servers (1.69.219; never a DNS record)
    jobs.register("janitor", janitor.EVERY, janitor.run)              # the Doctor sweeps duplicate tunnels: two that go to the same foreign server with the same ports - the quiet one nobody is tied to goes to Recently removed (services/janitor.py)
    jobs.register("pg-auto", 300, pg_auto.run)                   # the PasarGuard panel and its nodes updated by themselves once a night (03:00 Tehran by default), when the owner switched it on (services/pg_auto.py): the Safe update with a time budget, the users looked at after every node, the panel kept and put back when it does not hold
    jobs.register("outbound", 180, outbound.check)              # what the outbound pool looks like from each Iran server that carries it (read-only: curl through every exit); nothing runs while no Iran server is chosen
    jobs.register("outbound-users", 60, outbound.auto_users)    # the automatic switch of CDN records: OFF for now (AUTO_USERS in services/outbound.py), the job returns at once; when it is on, the records of a tunnel that stays down are pointed at the pool, and back when it is healthy
    jobs.register("doctor", 60, doctor.run)                    # the Doctor's moves (mode "move"): dead Iran servers, exhausted ones, the returns; nothing in mode off / fix
    jobs.register("failover", 10, failover.tick)               # the dead Iran servers on their own clock (1.69.230): a server that is off for a minute is replaced at once, every dead server at the same moment, not at the next round of the Doctor

    jobs.register("configs", 120, configs.sync)
    jobs.register("warpwatch", warpwatch.EVERY, warpwatch.run)             # an AI config down 4 minutes with its tunnel and node up: its node is reconnected (stuck WARP session of its Xray); at most once in 30 minutes and 3 times a day per node (services/warpwatch.py)
    jobs.register("l2tpsweep", l2tpsweep.EVERY, l2tpsweep.run)             # the L2TP accounts that ended more than two weeks ago, deleted (services/l2tpsweep.py)
    jobs.register("l2tpwatch", l2tpwatch.EVERY, l2tpwatch.run)             # the L2TP product looked at every two minutes - the entry's services and ports, its route to the tunnel's far end, the exit's rules and route, the tunnel, the direct server, the accounts mirror - and put right (services/l2tpwatch.py)
    jobs.register("witness", 300, witness.mirror)                          # the second vantage(s) of the Configs monitoring keep the same configs as the main probe (services/witness.py); nothing happens while no witness is installed
    jobs.register("configs-fast", configs.QUICK_READ, configs.sync_fast)   # the probe's answer read every 15 s (it tests each config about every 30 s): a config is called down / up after two different tests, ~30-60 s, not 2-4 minutes
    jobs.register("panels", 15, panels.check_all)          # a panel that stops answering or a node that drops off a Marzban / PasarGuard panel shows within ~30 s (two checks; the reconnect request is still sent at most every 30 s)
    jobs.register("geo", 3600, nodes.geo_missing_job)
    jobs.register("filter", 3600, nodes.filter_daily_job)
    jobs.register("user-watch", 60, pg_watch.run)               # the users the owner put under watch (services/pg_watch.py): every 2 minutes the used traffic and the addresses each is connected from are read into the panel's own database; ends by itself
    jobs.register("cfgstats", 300, cfgstats.run)               # the usage of the configs of a PasarGuard panel (services/cfgstats.py): the counters of the servers whose meter the owner switched on are read every five minutes into hours, the CDN reports of the DNS accounts once an hour (read only); nothing happens while no meter is on and no host is behind a CDN


def _log_boot(demo: bool) -> None:
    """The start of the panel is a row of the log, and so is what the last run left unfinished: a start that follows a start (no "stopped" between) means the last run
    was killed or lost power; every operation that had no end is written as "not finished". Never stops the panel from starting."""
    if demo:
        return

    try:
        from sqlalchemy import select

        from .models import Event

        with session() as db:
            last = db.scalar(select(Event.op).where(Event.op.in_(("lifecycle:start", "lifecycle:stop"))).order_by(Event.id.desc()).limit(1))

            if last == "lifecycle:start":
                evlog.emit(db, "warn", "system", "The panel did not stop cleanly last time (a crash, a power cut or a forced kill): what it was doing then did not finish",
                           outcome="incomplete", actor="panel", op="lifecycle:unclean")

            evlog.emit(db, "info", "system", f"The panel started (version {__version__})", actor="panel", op="lifecycle:start")

        oplog.sweep_unfinished("The panel was restarted while it was running.")
    except Exception:
        log.exception("could not write the start of the panel to the log")


def _log_stop(demo: bool) -> None:
    """A clean stop is a row too (the next start looks for it), and what the log still holds in memory is written before the process ends."""
    try:
        if not demo:
            with session() as db:
                evlog.emit(db, "info", "system", "The panel stopped", actor="panel", op="lifecycle:stop")

        logcapture.flush()
        logcapture.stop()
    except Exception:  # noqa: BLE001, S110  the stop of the panel never fails because of the log
        pass


@asynccontextmanager
async def _lifespan(app: FastAPI):
    s = get_settings()
    s.data_dir.mkdir(parents=True, exist_ok=True)

    try:
        s.data_dir.chmod(0o700)          # the database, the session secret, the sign-in file: not for any other account of the machine (review 2026-10-16)
    except OSError:
        pass

    backup.apply_pending_restore()          # a restore asked for in the Backups card: the files are put in place before the database is opened
    init_db()
    pw = auth.ensure_admin()

    if pw:
        (s.data_dir / "initial-admin-password.txt").write_text(pw + "\n")
        (s.data_dir / "initial-admin-password.txt").chmod(0o600)
        log.info("first start: the admin password is in %s", s.data_dir / "initial-admin-password.txt")

    logcapture.start()          # from here every warning and error of the code is a row of the log too
    _log_boot(s.demo)

    if s.demo:
        s.read_only = True
        demo.seed()                          # only into an empty database
        jobs.register("demo", 30, demo.tick)
        jobs.start_all()
    else:
        probe.bootstrap()
        panels.bootstrap()
        commander.recover()                  # an order of the phone assistant that a restart cut short is closed; one that waits for the owner's tap stays

    if app.state.run_jobs and not s.demo:
        _register_jobs()
        jobs.start_all()
        ssh_mod.light_channels(True)          # the polls of every few seconds share one open ssh per server (ssh.py "the light channel")

        from .services import dnscache

        dnscache.warm()                        # the records of the DNS accounts are read once now, so the first open of the DNS page does not wait

        def resume() -> None:
            """What a restart interrupted is picked up again - in the background: it talks to servers for seconds, and the panel must answer /api/health at once."""
            time.sleep(2)

            try:
                builder.resume_pending()
                extras.resume_pending()
                tunnel_test.purge_stale()      # a test that a restart cut short: its temporary tunnel goes now, not in ten minutes
            except Exception:
                log.exception("resuming interrupted work failed")

        import threading

        threading.Thread(target=resume, name="resume", daemon=True).start()

    log.info("nikatel %s listening on %s:%s read_only=%s", __version__, s.listen_host, s.listen_port, s.read_only)
    yield
    jobs.stop_all()
    ssh_mod.light_channels(False)
    _log_stop(s.demo)


def create_app(run_jobs: bool = True) -> FastAPI:
    # (FastAPI's other two documentation pages - /redoc and /docs/oauth2-redirect - are switched off: they were answered to everyone, signed in or not, and nothing links to them)
    app = FastAPI(title="Nikatel panel", version=__version__, lifespan=_lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None, swagger_ui_oauth2_redirect_url=None)
    app.state.run_jobs = run_jobs
    app.state.draining = False
    app.add_middleware(_BodyLimit)
    app.include_router(api_router)
    app.include_router(sub_api.router)                 # /sub/<token>: outside /api, public, signed

    @app.middleware("http")
    async def _request_id(request: Request, call_next):
        rid = secrets.token_hex(3)
        token = logmod.request_id.set(rid)
        actor, atoken = "", None
        t0 = time.time()

        try:
            from . import gate

            entry = gate.entry_path()
            p = request.url.path

            if entry and p.rstrip("/") == "/" + entry and request.method == "GET":
                # the secret door: set the gate cookie and show the login page
                resp = HTMLResponse(_index_html())
                resp.set_cookie(auth.GATE_COOKIE, gate.make_cookie(entry), httponly=True, samesite="strict", secure=auth.is_https(request), max_age=30 * 86400, path="/")
                resp.headers["X-Request-Id"] = rid
                _harden(resp)
                return resp

            if entry and p.rstrip("/") == "/" + entry + "/m" and request.method == "GET" and (WEB / "m.html").exists():
                # the same door for the phone assistant: the icon on the home screen opens /<entry_path>/m (a home-screen app keeps its own cookies, so it must be able to pass the door itself)
                resp = HTMLResponse(_m_html())
                resp.set_cookie(auth.GATE_COOKIE, gate.make_cookie(entry), httponly=True, samesite="strict", secure=auth.is_https(request), max_age=30 * 86400, path="/")
                resp.headers["X-Request-Id"] = rid
                resp.headers["Cache-Control"] = "no-cache"
                _harden(resp)
                return resp

            if get_settings().demo:
                refused = _demo_refuse(request)

                if refused is not None:
                    refused.headers["X-Request-Id"] = rid
                    _harden(refused)
                    return refused

            if not gate.allowed(request):
                return error_json(404, "Not Found", headers={"X-Request-Id": rid})   # looks exactly like a missing page

            declared = request.headers.get("content-length", "")

            if declared.isdigit() and int(declared) > (backup.MAX_RESTORE + 1_000_000 if p == "/api/backup/restore-upload" else MAX_BODY):      # refused before one byte is read into memory
                return error_json(413, "the request is too big", headers={"X-Request-Id": rid})

            if app.state.draining and request.method in MUTATING and p.startswith("/api/") and not p.startswith("/api/auth/"):
                # the panel is about to restart (_Server): pages are still shown, but nothing new is begun that the restart would cut in the middle
                return error_json(503, "The panel restarts in a few seconds (an update): nothing was changed - try again in a moment", headers={"X-Request-Id": rid, "Retry-After": "10"})

            if p in ("/api/docs", "/api/openapi.json") and not auth.session_user(request):   # the API description is for the signed-in operator only
                return error_json(401, "not logged in", headers={"X-Request-Id": rid})

            if request.method in MUTATING and p.startswith("/api/"):          # who is asking: every log row written while the request runs says it (events.actor_now)
                try:
                    actor = auth.session_user(request) or ""
                except Exception:  # noqa: BLE001
                    actor = ""

                atoken = evlog.current_actor.set(actor)

            response = await call_next(request)
        except Exception:  # the boundary: never a traceback to the browser
            log.exception("unhandled %s %s", request.method, request.url.path)

            try:
                r = _audit_row(request, 500, (time.time() - t0) * 1000, actor, rid)

                if r is not None:
                    logcapture.put(r)
            except Exception:  # noqa: BLE001, S110  the log never breaks the answer
                pass

            return error_json(500, "internal error (request id " + rid + ")", headers={"X-Request-Id": rid})
        finally:
            logmod.request_id.reset(token)

            if atoken is not None:
                evlog.current_actor.reset(atoken)

        response.headers["X-Request-Id"] = rid
        _harden(response)

        if request.url.path.startswith("/static/") and "v" in request.query_params:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"   # the page links its files with their change time (?v=): a deploy changes the link, so a reload asks for nothing
        elif request.url.path.startswith("/static/fonts/"):
            response.headers["Cache-Control"] = "public, max-age=2592000, immutable"
        elif request.url.path in ("/", "/m", "/m.webmanifest") or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"   # the browser revalidates (ETag), so a deploy shows at once
        elif request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"

        ms = (time.time() - t0) * 1000

        if request.url.path.startswith("/api/") and response.status_code >= 400:
            log.warning("%s %s -> %s in %dms", request.method, request.url.path, response.status_code, ms, extra={"nk_audited": True})      # (the log gets this request as its own row, below)
        elif request.url.path.startswith("/api/") and ms > SLOW_MS:
            log.warning("slow %s %s -> %s in %dms", request.method, request.url.path, response.status_code, ms)      # a route that blocks this long belongs behind an action id (docs/api.md)

        try:
            if request.url.path.startswith("/api/") and (request.method in MUTATING or response.status_code >= 400):
                who = actor or (auth.session_user(request) or "")
                r = _audit_row(request, response.status_code, ms, who, rid)

                if r is not None:
                    logcapture.put(r)          # (queued: the writer thread puts it in the database, the answer does not wait for it)
        except Exception:  # noqa: BLE001, S110  the log never breaks an answer
            pass

        return response

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        """Every HTTPException a route raises, and every unknown path, in the one shape."""
        d = exc.detail

        if isinstance(d, dict):
            request.state.nk_err = str(d.get("error") or d.get("detail") or "")          # (the request middleware writes it into the log row of the failed request)
            return error_json(exc.status_code, d.get("error") or d.get("detail") or "", d.get("code"), getattr(exc, "headers", None))

        request.state.nk_err = str(d or "")
        return error_json(exc.status_code, d, None, getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        """A body or query that does not fit the model: one sentence per field."""
        parts = []

        for e in exc.errors()[:6]:
            loc = ".".join(str(x) for x in e.get("loc", ()) if x not in ("body", "query", "path"))
            parts.append((loc + ": " if loc else "") + str(e.get("msg", "invalid")))

        request.state.nk_err = "; ".join(parts) or "invalid request"
        return error_json(422, "; ".join(parts) or "invalid request", "invalid")

    @app.exception_handler(Exception)
    async def _any(request: Request, exc: Exception):
        """What got past every other handler: the log has the whole story under this request id; the browser gets only the id (an exception text can carry a path, a query, a host)."""
        rid, token = logmod.request_id.get(), None

        if rid == "-":          # (the request id of the middleware is already gone here: a new one is made and put on the log line, so the id the browser shows finds the story)
            rid = secrets.token_hex(3)
            token = logmod.request_id.set(rid)

        request.state.nk_err = f"internal error (request id {rid})"          # (only the id: an exception text can carry a path, a query, a host - the log row of the error itself has the whole story)

        try:
            log.error("error in %s %s: %s", request.method, request.url.path, exc, exc_info=exc)
        finally:
            if token is not None:
                logmod.request_id.reset(token)

        return error_json(500, "internal error (request id " + rid + ")", headers={"X-Request-Id": rid})

    @app.exception_handler(OverflowError)
    async def _too_big(request: Request, exc: OverflowError):
        """An id, a port or a count beyond what the database holds (64 bits) is a wrong request, not a fault of the panel: every route that looks a row up by a number the caller typed would
        otherwise answer 500 to `/api/servers/99999999999999999999`. Any other OverflowError is a real fault and goes the way of every unexpected error."""
        if "SQLite" not in str(exc):
            return await _any(request, exc)

        return error_json(422, "a number in the request is too big", "invalid")

    @app.exception_handler(IntegrityError)
    async def _conflict(request: Request, exc: IntegrityError):
        """Two requests that make the same thing at one moment both pass the "does it exist?" look; the database's UNIQUE (or a row that is gone for a FOREIGN KEY) refuses the second. That is a conflict
        the caller can understand (409), not a fault of the panel. A NOT NULL or CHECK failure IS a fault and goes the way of every unexpected error."""
        msg = str(getattr(exc, "orig", exc))

        if "UNIQUE constraint failed" not in msg and "FOREIGN KEY constraint failed" not in msg:
            return await _any(request, exc)

        return error_json(409, "this already exists, or something it refers to is gone - another request changed it at the same moment; look at the list and try again", "conflict")

    @app.exception_handler(autopilot.Busy)
    async def _busy(request: Request, exc: autopilot.Busy):
        """The same work is already running (a double click, a second tab): 409, as the routes that catch it themselves answer."""
        return error_json(409, str(exc), "conflict")

    if WEB.exists():
        app.mount("/static", StaticFiles(directory=WEB), name="static")

        @app.get("/flags/{cc}.png", include_in_schema=False, dependencies=[Depends(auth.current_user)])
        def flag(cc: str):
            """A country flag: the panel server fetches it once and keeps it, so the browser never has to reach a foreign server for it."""
            import httpx
            from fastapi.responses import FileResponse, Response

            cc = cc.lower()

            if len(cc) != 2 or not cc.isalpha():
                return Response(status_code=404)

            d = get_settings().data_dir / "flags"
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"{cc}.png"

            if not f.exists():
                try:
                    r = httpx.get(f"https://flagcdn.com/w80/{cc}.png", timeout=8)
                    r.raise_for_status()
                    f.write_bytes(r.content)
                except Exception:  # noqa: BLE001  no flag is not an error: the page shows the country code
                    return Response(status_code=404)

            return FileResponse(f, media_type="image/png", headers={"Cache-Control": "private, max-age=2592000, immutable"})

        @app.get("/", include_in_schema=False)
        def index():
            return HTMLResponse(_index_html())

        @app.get("/m", include_in_schema=False)
        def phone_page():
            """The phone assistant's page. It holds no data: it asks for the phone's key, and every route it uses is guarded."""
            return HTMLResponse(_m_html())

        @app.get("/m.webmanifest", include_in_schema=False)
        def phone_manifest():
            from . import gate

            return JSONResponse(_m_manifest(gate.entry_path()), media_type="application/manifest+json")

    return app


def _server(config, app: FastAPI):
    """The web server, with a stop that keeps the pages open (1.69.442; the owner, 2027-01-01: "when I refresh until the end of the update, show the panel"). Uvicorn closes its door at the first SIGTERM and only then
    ends the application, which gives the running jobs up to 40 s: the panel answered 502 all that time. Here the jobs end FIRST, in a thread, while every page is still served (`app.state.draining`: a request
    that changes something is refused meanwhile); the door closes after them, so what is left without an answer is the few seconds of the start. A second signal stops at once, as before."""
    import signal
    import threading

    import uvicorn

    class _Server(uvicorn.Server):
        def handle_exit(self, sig, frame) -> None:
            if sig != signal.SIGTERM or app.state.draining:
                super().handle_exit(sig, frame)
                return

            app.state.draining = True
            threading.Thread(target=self._drain, args=(sig, frame), name="drain", daemon=True).start()

        def _drain(self, sig, frame) -> None:
            try:
                jobs.stop_all()
            except Exception:
                log.exception("the jobs could not be stopped")
            finally:
                super().handle_exit(sig, frame)

    return _Server(config)


def cli(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="nikatel")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="run the panel")
    sub.add_parser("demo-seed", help="fill an empty database with invented demo data")
    imp = sub.add_parser("import", help="import the old panel's JSON files")
    imp.add_argument("seed_dir")
    pw = sub.add_parser("set-password", help="set the admin password")
    pw.add_argument("password")
    sub.add_parser("disable-2fa", help="switch two-step sign-in off (lost phone and recovery codes) - run on the server")
    ep = sub.add_parser("entry-path", help="show / set / clear the secret entry path - run on the server")
    ep.add_argument("--set", dest="path", default=None)
    ep.add_argument("--clear", action="store_true")
    sub.add_parser("run-job").add_argument("name")
    sub.add_parser("backup", help="make an encrypted backup now (and send it to Telegram when configured)")
    sub.add_parser("engines", help="download the tunnel cores (Backhaul, BackPack, Paqet, Chisel, Xray) into the panel's cache - a server added later gets them at once; nothing is changed on any server")
    rs = sub.add_parser("restore", help="restore a backup into the data dir - stop the service first")
    rs.add_argument("file")
    rs.add_argument("--passphrase", default="", help="omit to be asked")
    a = p.parse_args(argv)

    s = get_settings()
    logmod.setup(s.log_level, s.log_dir)

    if a.cmd == "import":
        from .services.importer import import_seed_dir

        init_db()
        print(import_seed_dir(Path(a.seed_dir)))
        return 0

    if a.cmd == "demo-seed":
        init_db()
        print(demo.seed())
        return 0

    if a.cmd == "set-password":
        init_db()
        auth.set_password(a.password)
        print("ok")
        return 0

    if a.cmd == "disable-2fa":
        auth.totp_disable()
        print("two-step sign-in is off; every session was signed out")
        return 0

    if a.cmd == "entry-path":
        from . import gate
        from .services import settings as st

        init_db()

        if a.clear:
            gate.set_entry_path("")
            print("secret path removed: the panel answers on / again")
        elif a.path:
            print("secret path set: /" + gate.set_entry_path(a.path))
        else:
            print("secret path: " + (("/" + str(st.get("security").get("entry_path"))) if st.get("security").get("entry_path") else "(none)"))

        return 0

    if a.cmd == "run-job":
        init_db()
        _register_jobs()
        jobs.run_once(a.name)
        return 0

    if a.cmd == "backup":
        init_db()
        print(backup.run())
        return 0

    if a.cmd == "engines":
        res = engines.prefetch()

        for name, state in res.items():
            print(f"{engines.ENGINES[name]['title']}: {state}")

        return 0 if not any(v.startswith("failed") for v in res.values()) else 1

    if a.cmd == "restore":
        import getpass

        pw = a.passphrase or getpass.getpass("backup passphrase: ")
        files = backup.restore(Path(a.file), pw)
        print("restored:", ", ".join(files), "- start the service again")
        return 0

    import uvicorn

    kw = {}

    if not s.demo and s.tls_cert and s.tls_key and s.tls_cert.exists() and s.tls_key.exists():      # the demo is plain HTTP (a self-signed certificate would only scare the people who look)
        kw = {"ssl_certfile": str(s.tls_cert), "ssl_keyfile": str(s.tls_key)}

    app = create_app()
    server = _server(uvicorn.Config(app, host=s.listen_host, port=s.listen_port, log_config=None, access_log=False, timeout_graceful_shutdown=4, server_header=False, **kw), app)      # a restart waits 4 s for open connections, not 16 s of 502s
    server.run()
    return 0 if server.started else 3


if __name__ == "__main__":
    sys.exit(cli())
