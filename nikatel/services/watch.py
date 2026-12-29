"""The WATCHDOG on an Iran server (1.69.398): the server itself sees within seconds that nothing passes through one of its tunnels and carries its users on to the far standby, without waiting for the panel.

The owner, 2026-12-24: "every config that is cut must get its standby AT ONCE". The panel sits abroad, tests a config about every 30 seconds and a tunnel every minute (a few seconds in the fast lane): with the far
standby first (1.69.395) a cut is still felt for 20 to 40 seconds - and when the Iran server is cut from abroad the panel cannot reach it at all (2026-12-23: a takeover failed on "ssh connection lost").

What runs on the server (`SCRIPT`, a plain sh loop under systemd, `nikatel-watch.service`): every three seconds, for each tunnel of its list, one request through the users' port on 127.0.0.1 - an HTTP answer or
a finished TLS handshake is "data comes back" (a request made ON the server is never redirected: it meets the tunnel itself). Three failures in a row (about ten seconds): the same request is made through the far
standby's port on the other Iran server, and when THAT answers the watchdog puts the detour's own rules (the chains NKDET_*, the tag nikatel-detour - exactly what `detour_on` puts, so the panel reads and ends them
as its own). When the far standby does not answer either, the SECOND way (1.69.399, the owner: what if every Iran server loses its line abroad and the panel reaches none of them?): the same request through the
port of the tunnel's warm standby - another TYPE, on this same server - and when that answers a redirect to it (a cut of one protocol leaves another one open). When neither answers (the foreign server is off,
or everything is cut) nothing is put. While a tunnel is carried and still cut, every fifth round asks the way that carries it and moves to the other one when only that answers (the far standby is preferred).
The users' ports go back when the tunnel has answered for eleven minutes in a row (a little after the panel's ten); only the rules the watchdog put itself are taken off. A port that speaks neither HTTP nor TLS (Shadowsocks) cannot be asked: the watchdog picks the first port of the tunnel that can.

What the panel does (the job, every 30 s, only for the servers the owner chose - OFF until he does): writes the list (`conf_text`: the tunnels of the server that have a far standby that is up; a tunnel whose users
were put on a standby by hand, by a swap or by a replacement is marked "hands off"), installs the script and the unit when they changed, reads the watchdog's state and its events, and ADOPTS a takeover the
watchdog made: `farstandby.takeover` writes the same rules again (nothing changes on the server), so the route is in the panel's books, the owner is told once, and the way back is the detour's as always.

The METER (1.69.404; the owner, 2026-12-24, wants an uptime of 99.99 % - and the panel's own history holds one test of a config every two minutes, which cannot show it). The watchdog looks through every
tunnel every three seconds anyway: it counts its looks (`M <tunnel> <looks>` in its state) and writes every cut that is over into `runs` (`R <start> <tunnel> <end> <failed looks> <seconds the users FELT>
<who carried them>`: felt = until this script or the panel carried the users' port on; the rest of the cut they were served). The panel adds the looks to the hour (`watch_hours`) and keeps every cut once
(`watch_cuts`); `meter()` / `GET /api/watch/meter?hours=` gives for every tunnel the share of the time it carried and the share its users were served, to three decimals. It measures the way from the Iran
server to the foreign one - not the customer's own line to the Iran server, and not what lies behind the foreign server.

EVERY Iran server, by itself (1.69.405; the owner, 2026-12-24: "when a new server is added the watchdog must be installed automatically"). While the switch is on and `auto` is true (the default) the
watchdog runs on every enabled Iran server of the panel: a server that is added - or the new row the Replace button makes of one - gets it at the next turn of the job, nobody has to name it. A list given
by hand (`PUT /api/watch {"servers": [...]}`) ends that and only those servers are watched; `{"auto": true}` goes back to all. What is noted for a server whose row is gone is forgotten.

Pure and tested: `conf_text`, `parse_state`; the script is tested against a fake curl and a fake iptables. `GET /api/watch` shows it, `PUT /api/watch {"on", "servers", "auto"}` chooses the servers."""
from __future__ import annotations

import base64
import hashlib
import threading
import time

from sqlalchemy import select, text

from .. import jobs
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server
from ..ssh import Node, SSHError, run_action
from . import settings as st
from .events import emit

log = get_logger("watch")
EVERY = 30                    # the job
SCRIPT_PATH = "/usr/local/sbin/nikatel-watch"
CONF_PATH = "/usr/local/sbin/nikatel-watch.conf"
UNIT_PATH = "/etc/systemd/system/nikatel-watch.service"
STATE_OLD = 60                # a state older than this: the watchdog does not run
_LOCK = threading.Lock()

UNIT = """[Unit]
Description=Nikatel watchdog (a tunnel through which nothing passes hands its users to its far standby)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/local/sbin/nikatel-watch
Restart=always
RestartSec=5
Nice=5

[Install]
WantedBy=multi-user.target
"""

SCRIPT = r"""#!/bin/sh
# Nikatel watchdog (services/watch.py of the panel wrote this file; do not edit it here). Every EVERY seconds: one request through the users' port of each tunnel of the list; FAILS failures in a row and a far
# standby that answers: the detour's own rules carry the users on to it. They go back after HOLD seconds of answers. Only what this script put is taken off.
CONF=${NKW_CONF:-/usr/local/sbin/nikatel-watch.conf}
RUN=${NKW_RUN:-/run/nikatel-watch}
FWD=${NKW_FWD:-/proc/sys/net/ipv4/ip_forward}
EVERY=${NKW_EVERY:-3}; FAILS=${NKW_FAILS:-3}; HOLD=${NKW_HOLD:-660}; TMO=${NKW_TMO:-2.5}; ROUNDS=${NKW_ROUNDS:-0}
tag=nikatel-detour
mkdir -p "$RUN" || exit 1
command -v iptables >/dev/null 2>&1 || { echo "nikatel-watch: no iptables"; exit 1; }
command -v curl >/dev/null 2>&1 || { echo "nikatel-watch: no curl"; exit 1; }
W=""; iptables -w -t nat -S PREROUTING >/dev/null 2>&1 && W="-w"
ipt() { iptables $W "$@"; }
get() { cat "$RUN/$1.$2" 2>/dev/null; }
put() { printf '%s' "$3" > "$RUN/$1.$2"; }
event() { echo "E $(date +%s) $*" >> "$RUN/events"; tail -n 200 "$RUN/events" > "$RUN/events.t" 2>/dev/null && mv -f "$RUN/events.t" "$RUN/events"; logger -t nikatel-watch "$*" 2>/dev/null || true; }
ran() { echo "R $*" >> "$RUN/runs"; tail -n 300 "$RUN/runs" > "$RUN/runs.t" 2>/dev/null && mv -f "$RUN/runs.t" "$RUN/runs"; }      # (the meter) ran <start> <tunnel> <end> <failed looks> <seconds felt> <who carried the users>

probe() {      # probe <host> <port>: 0 when DATA comes back - an HTTP answer or a finished TLS handshake (both asked at once: TMO seconds at the most)
  pf="$RUN/.probe"
  ( curl -s -m "$TMO" -o /dev/null -w '%{http_code}' "http://$1:$2/" > "$pf.a" 2>/dev/null ) &
  ( curl -sk -m "$TMO" -o /dev/null -w '%{time_appconnect}' "https://$1:$2/" > "$pf.b" 2>/dev/null ) &
  wait
  pa=$(cat "$pf.a" 2>/dev/null); pb=$(cat "$pf.b" 2>/dev/null); rm -f "$pf.a" "$pf.b"
  if [ -n "$pa" ] && [ "$pa" != 000 ]; then return 0; fi
  case "$pb" in ""|0|0.0|0.00|0.000|0.0000|0.00000|0.000000|0,000000) return 1 ;; esac
  return 0
}

rules_on() {      # rules_on <map>: what `detour_on` of the panel puts, rule for rule
  [ "$(cat "$FWD" 2>/dev/null)" = 1 ] || { sysctl -qw net.ipv4.ip_forward=1 2>/dev/null || echo 1 > "$FWD" 2>/dev/null; }
  [ "$(cat "$FWD" 2>/dev/null)" = 1 ] || return 1
  ipt -t nat -N NKDET_PRE 2>/dev/null; ipt -t nat -N NKDET_POST 2>/dev/null; ipt -N NKDET_FWD 2>/dev/null
  for re in $(echo "$1" | tr ',' ' '); do rp=$(echo "$re" | cut -d: -f1); rh=$(echo "$re" | cut -d: -f2); rq=$(echo "$re" | cut -d: -f3)
    ipt -C NKDET_FWD -d "$rh" -m conntrack --ctstate DNAT -m comment --comment $tag -j ACCEPT 2>/dev/null || ipt -A NKDET_FWD -d "$rh" -m conntrack --ctstate DNAT -m comment --comment $tag -j ACCEPT
    ipt -C NKDET_FWD -s "$rh" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment $tag -j ACCEPT 2>/dev/null || ipt -A NKDET_FWD -s "$rh" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment $tag -j ACCEPT
    ipt -t nat -C NKDET_POST -p tcp -d "$rh" --dport "$rq" -m conntrack --ctstate DNAT -m comment --comment $tag -j MASQUERADE 2>/dev/null || ipt -t nat -A NKDET_POST -p tcp -d "$rh" --dport "$rq" -m conntrack --ctstate DNAT -m comment --comment $tag -j MASQUERADE
    if ! ipt -t nat -C NKDET_PRE -p tcp --dport "$rp" -m comment --comment $tag -j DNAT --to-destination "$rh:$rq" 2>/dev/null; then
      ipt -t nat -I NKDET_PRE 1 -p tcp --dport "$rp" -m comment --comment $tag -j DNAT --to-destination "$rh:$rq" || return 1
    fi
  done
  ipt -C FORWARD -m comment --comment $tag -j NKDET_FWD 2>/dev/null || ipt -I FORWARD 1 -m comment --comment $tag -j NKDET_FWD
  ipt -t nat -C POSTROUTING -m comment --comment $tag -j NKDET_POST 2>/dev/null || ipt -t nat -I POSTROUTING 1 -m comment --comment $tag -j NKDET_POST
  ipt -t nat -C PREROUTING -m comment --comment $tag -j NKDET_PRE 2>/dev/null || ipt -t nat -I PREROUTING 1 -m comment --comment $tag -j NKDET_PRE || return 1
  return 0
}

rules_off() {      # rules_off <map>: the port AND the very target - a rule the panel pointed elsewhere meanwhile is not this script's
  for re in $(echo "$1" | tr ',' ' '); do rp=$(echo "$re" | cut -d: -f1); rh=$(echo "$re" | cut -d: -f2); rq=$(echo "$re" | cut -d: -f3)
    ipt -t nat -S NKDET_PRE 2>/dev/null | grep -- "--dport $rp " | grep -- "--to-destination $rh:$rq\$" | sed 's/^-A /-D /' | tr -d '"' | while read -r rr; do ipt -t nat $rr; done
  done
}

warm_on() {      # warm_on <users' port:shifted port,...>: the users' ports go to the ports of the standby of ANOTHER TYPE on this same server (a redirect in the detour's chain, above everything else of the port)
  ipt -t nat -N NKDET_PRE 2>/dev/null
  for xe in $(echo "$1" | tr ',' ' '); do xp=${xe%%:*}; xs=${xe##*:}      # (names of its own: the shell has one set of variables, and the round keeps the port it asked in `ws`)
    ipt -C INPUT -p tcp --dport "$xs" -m comment --comment nikatel-watch -j ACCEPT 2>/dev/null || ipt -I INPUT 1 -p tcp --dport "$xs" -m comment --comment nikatel-watch -j ACCEPT
    if ! ipt -t nat -C NKDET_PRE -p tcp --dport "$xp" -m comment --comment $tag -j REDIRECT --to-ports "$xs" 2>/dev/null; then
      ipt -t nat -I NKDET_PRE 1 -p tcp --dport "$xp" -m comment --comment $tag -j REDIRECT --to-ports "$xs" || return 1
    fi
  done
  ipt -t nat -C PREROUTING -m comment --comment $tag -j NKDET_PRE 2>/dev/null || ipt -t nat -I PREROUTING 1 -m comment --comment $tag -j NKDET_PRE || return 1
  return 0
}

warm_off() {      # warm_off <map>: the redirect of the port to that very shifted port, and the accept that went with it
  for xe in $(echo "$1" | tr ',' ' '); do xp=${xe%%:*}; xs=${xe##*:}
    ipt -t nat -S NKDET_PRE 2>/dev/null | grep -- "--dport $xp " | grep -- "--to-ports $xs\$" | sed 's/^-A /-D /' | tr -d '"' | while read -r rr; do ipt -t nat $rr; done
    ipt -D INPUT -p tcp --dport "$xs" -m comment --comment nikatel-watch -j ACCEPT 2>/dev/null
  done
  return 0
}

all_off() {      # all_off <far map> <warm map>: whatever this script put for the tunnel
  rules_off "$1"
  if [ -n "$2" ] && [ "$2" != - ]; then warm_off "$2"; fi
}

round() {
  t=$(date +%s); : > "$RUN/state.t"
  if [ ! -r "$CONF" ]; then echo "T $t" >> "$RUN/state.t"; mv -f "$RUN/state.t" "$RUN/state"; return 0; fi
  while read -r name hold map warm rest; do
    case "$name" in ""|\#*) continue ;; esac
    warm=${warm:--}
    if [ "$(get "$name" map)" != "$map" ]; then put "$name" map "$map"; put "$name" pp ""; put "$name" fails 0; put "$name" oks ""; put "$name" scan 0; fi
    held=$(get "$name" held); pp=$(get "$name" pp); kind=$(get "$name" kind)
    if [ "$hold" = 1 ]; then echo "W $name handsoff 0 ${held:-0} ${pp:-0} ${kind:--}" >> "$RUN/state.t"; continue; fi
    if [ -z "$pp" ]; then
      last=$(get "$name" scan)
      if [ $(( t - ${last:-0} )) -lt 60 ]; then echo "W $name blind 0 ${held:-0} 0 ${kind:--}" >> "$RUN/state.t"; continue; fi
      put "$name" scan "$t"
      for e in $(echo "$map" | tr ',' ' '); do p=${e%%:*}; if probe 127.0.0.1 "$p"; then pp=$p; put "$name" pp "$p"; break; fi; done
      if [ -z "$pp" ]; then echo "W $name blind 0 ${held:-0} 0 ${kind:--}" >> "$RUN/state.t"; continue; fi
    fi
    e=$(echo "$map" | tr ',' '\n' | grep "^$pp:" | head -n 1); hq=${e#*:}; h=${hq%%:*}; q=${hq##*:}
    ws=""
    if [ "$warm" != - ]; then we=$(echo "$warm" | tr ',' '\n' | grep "^$pp:" | head -n 1); ws=${we#*:}; fi
    if [ -n "$held" ] && ! ipt -t nat -S NKDET_PRE 2>/dev/null | grep -q -- "--dport $pp "; then      # (1.69.400) its rules are gone - the panel gave the port back, or a reboot: the tunnel is not carried any more, whatever this script remembers
      rm -f "$RUN/$name.held" "$RUN/$name.kind"; held=""; kind=""; put "$name" lost "$t"
    fi
    mr=$(get "$name" rounds); mr=$(( ${mr:-0} + 1 )); put "$name" rounds "$mr"; echo "M $name $mr" >> "$RUN/state.t"      # (the meter) every look is counted
    if probe 127.0.0.1 "$pp"; then
      n=$(get "$name" fails)
      if [ "${n:-0}" -gt 0 ]; then      # (the meter) a cut is over: written down once, with the seconds its users felt - until somebody carried their port on
        first=$(get "$name" first); first=${first:-$t}; fe=$(get "$name" fe); ran "$first" "$name" "$t" "$n" "$(( ${fe:-$t} - first ))" "${kind:--}"; put "$name" fe ""
      fi
      put "$name" fails 0; oks=$(get "$name" oks)
      if [ -z "$oks" ]; then oks=$t; put "$name" oks "$t"; fi
      if [ -n "$held" ] && [ $(( t - oks )) -ge "$HOLD" ]; then all_off "$map" "$warm"; rm -f "$RUN/$name.held" "$RUN/$name.kind"; event "$name gave $(( t - held )) 0 ${kind:-far}"; held=""; kind=""; fi
      echo "W $name ok 0 ${held:-0} $pp ${kind:--}" >> "$RUN/state.t"
    else
      n=$(get "$name" fails); n=$(( ${n:-0} + 1 )); put "$name" fails "$n"; put "$name" oks ""
      if [ "$n" = 1 ]; then put "$name" first "$t"; put "$name" fe ""; fi
      if [ -z "$(get "$name" fe)" ] && ipt -t nat -S NKDET_PRE 2>/dev/null | grep -q -- "--dport $pp "; then put "$name" fe "$t"; fi      # (the meter) the port is carried on - by this script earlier or by the panel: from here the cut is not felt
      if [ -z "$held" ] && [ "$n" -ge "$FAILS" ]; then
        first=$(get "$name" first)
        if probe "$h" "$q" && rules_on "$map"; then      # the standby on the OTHER Iran server first
          put "$name" held "$t"; put "$name" kind far; put "$name" fe "$t"; held=$t; kind=far; event "$name took $n $(( t - ${first:-$t} )) $h"
        elif [ -n "$ws" ] && probe 127.0.0.1 "$ws" && warm_on "$warm"; then      # it does not answer: the standby of another TYPE on this server, when THAT carries
          put "$name" held "$t"; put "$name" kind warm; put "$name" fe "$t"; held=$t; kind=warm; event "$name tookwarm $n $(( t - ${first:-$t} )) $ws"
        else
          lastd=$(get "$name" fardead)
          if [ $(( t - ${lastd:-0} )) -ge 300 ]; then put "$name" fardead "$t"; event "$name nopath $n 0 $h"; fi
        fi
      elif [ -n "$held" ] && [ $(( n % 5 )) = 0 ]; then      # it is carried and still cut: every fifth round the way that carries it is asked again
        if [ "$kind" = warm ]; then
          if probe "$h" "$q" && rules_on "$map"; then warm_off "$warm"; put "$name" kind far; kind=far; event "$name switched $n 0 far"; fi
        elif [ -n "$ws" ] && ! probe "$h" "$q" && probe 127.0.0.1 "$ws" && warm_on "$warm"; then
          rules_off "$map"; put "$name" kind warm; kind=warm; event "$name switched $n 0 warm"
        fi
      fi
      echo "W $name fail $n ${held:-0} $pp ${kind:--}" >> "$RUN/state.t"
    fi
  done < "$CONF"
  echo "T $t" >> "$RUN/state.t"; mv -f "$RUN/state.t" "$RUN/state"
}

if [ "${1:-run}" = release ]; then      # the panel takes the watchdog off this server: the ports it holds go back first
  if [ -r "$CONF" ]; then while read -r name hold map warm rest; do
    case "$name" in ""|\#*) continue ;; esac
    if [ -n "$(get "$name" held)" ]; then all_off "$map" "${warm:--}"; rm -f "$RUN/$name.held" "$RUN/$name.kind"; event "$name released 0 0 -"; fi
  done < "$CONF"; fi
  exit 0
fi
i=0
while :; do
  round; i=$((i + 1))
  if [ "$ROUNDS" -gt 0 ] && [ "$i" -ge "$ROUNDS" ]; then exit 0; fi
  sleep "$EVERY"
done
"""


# ------------------------------------------------------------------ pure
def conf_text(rows: list[dict]) -> str:
    """Pure: the list the watchdog reads - one line a tunnel: `<name> <1 = hands off, 0> <users' port>:<address of the far standby's server>:<port there>,... <users' port>:<port of the warm standby on this
    server>,...` (`-` when the tunnel has no warm standby that is up). A row without a far map is left out."""
    out = ["# written by the panel (services/watch.py): tunnel, hands off, users' port:far address:far port, users' port:port of the standby of another type here"]

    for r in sorted(rows, key=lambda r: r["name"]):
        pairs = [(int(p), str(h), int(q)) for p, h, q in r.get("map") or []]

        if pairs:
            warm = ",".join(f"{int(p)}:{int(s)}" for p, s in r.get("warm") or []) or "-"
            out.append(f"{r['name']} {1 if r.get('hold') else 0} " + ",".join(f"{p}:{h}:{q}" for p, h, q in pairs) + f" {warm}")

    return "\n".join(out) + "\n"


def parse_state(out: str) -> dict:
    """Pure: the answer of `watch_state` -> {"active", "at" (when the watchdog last finished a round), "tunnels": {name: {"state", "fails", "held", "port"}}, "events": [{"ts", "tunnel", "kind", "a", "b", "c"}],
    "rounds": {name: looks counted so far}, "cuts": [{"ts", "tunnel", "secs", "looks", "felt", "via"}] (1.69.404, the meter)}."""
    res: dict = {"active": "", "at": 0, "tunnels": {}, "events": [], "rounds": {}, "cuts": []}

    for ln in str(out or "").splitlines():
        p = ln.split()

        try:
            if len(p) >= 2 and p[0] == "A":
                res["active"] = p[1]
            elif len(p) >= 2 and p[0] == "T":
                res["at"] = int(p[1])
            elif len(p) >= 6 and p[0] == "W":
                res["tunnels"][p[1]] = {"state": p[2], "fails": int(p[3]), "held": int(p[4]), "port": int(p[5]), "via": p[6] if len(p) > 6 and p[6] != "-" else ""}
            elif len(p) >= 3 and p[0] == "M":
                res["rounds"][p[1]] = int(p[2])
            elif len(p) >= 6 and p[0] == "R":
                secs = max(0, int(p[3]) - int(p[1]))
                res["cuts"].append({"ts": int(p[1]), "tunnel": p[2], "secs": secs, "looks": int(p[4]), "felt": max(0, min(secs, int(p[5]))), "via": p[6] if len(p) > 6 and p[6] != "-" else ""})
            elif len(p) >= 4 and p[0] == "E":
                res["events"].append({"ts": int(p[1]), "tunnel": p[2], "kind": p[3], "a": p[4] if len(p) > 4 else "", "b": p[5] if len(p) > 5 else "", "c": p[6] if len(p) > 6 else ""})
        except ValueError:
            continue

    return res


def _hash(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:16]


# ------------------------------------------------------------------ settings
def _conf() -> dict:
    return st.get("watch")


def auto_on(conf: dict | None = None) -> bool:
    """(1.69.405) Every Iran server of the panel, also one that is added later? True unless the owner gave a list by hand."""
    return bool((conf or _conf()).get("auto", True))


def chosen(conf: dict | None = None) -> list[int]:
    """The Iran servers the watchdog is meant for, whatever the switch says: all the enabled ones (`auto`), or the owner's list."""
    c = conf or _conf()

    if not auto_on(c):
        return [int(x) for x in (c.get("servers") or [])]

    with session() as db:
        return sorted(s.id for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True))))


def servers_now(conf: dict | None = None) -> list[int]:
    c = conf or _conf()
    return chosen(c) if c.get("on") else []


def configure(on: bool | None = None, servers: list[int] | None = None, auto: bool | None = None) -> dict:
    """The owner's switch and the Iran servers the watchdog runs on: all of them, new ones too (`auto`, the default), or a list - a list given without `auto` ends `auto`. ValueError for a server that is
    not an Iran server of the panel. A server that leaves the list loses its watchdog at the next turn of the job."""
    changes: dict = {}

    if on is not None:
        changes["on"] = bool(on)

    if auto is not None:
        changes["auto"] = bool(auto)
    elif servers is not None:
        changes["auto"] = False

    if servers is not None:
        ids = sorted({int(x) for x in servers})

        with session() as db:
            for i in ids:
                s = db.get(Server, i)

                if s is None or s.role != "iran":
                    raise ValueError(f"server {i} is not an Iran server of this panel")

        changes["servers"] = ids

    if changes:
        st.put("watch", changes)

    return state()


# ------------------------------------------------------------------ the panel now
def _rows(server_id: int, views: dict) -> list[dict]:
    """The tunnels of this Iran server the watchdog may act for: a far standby that is up, fits and has a map; `hold` when the users were put on a standby by hand or by a swap, or the server is being replaced."""
    from . import replace, standby

    rows = []

    for name, v in sorted(views.items()):
        p, f = v["p"], v["f"]

        if p["iran_id"] != server_id or f is None or f.get("stale") or f.get("state") != "up" or not f.get("map") or not f.get("iran_host"):
            continue

        hold, warm = False, []

        try:
            sv = standby._view(name)
            s = sv.get("s") or {}
            use = dict(s.get("use") or {})
            hold = bool(use.get("manual") or use.get("by")) or bool(replace.holds(name))

            if s and s.get("state") == "up" and not s.get("stale") and sv.get("p"):          # (the pairs the panel's own handover redirects: `standby.nat_map`)
                try:
                    warm = [tuple(int(x) for x in pair.split(":")) for pair in standby.nat_map(list(sv["p"]["ports"]), list(s["ports"])).split(",")]
                except (ValueError, KeyError, TypeError):
                    warm = []
        except Exception:
            log.exception("watch: the standby of %s could not be read", name)
            hold = True          # (what cannot be read is not acted on)

        fmap = {int(k): int(q) for k, q in f["map"].items()}
        order = [int(x) for x in p.get("ports") or [] if int(x) in fmap] + sorted(k for k in fmap if k not in (p.get("ports") or []))
        rows.append({"name": name, "hold": hold, "map": [(k, f["iran_host"], fmap[k]) for k in order], "warm": warm})

    return rows


def _put(node: Node, path: str, text: str, mode: str) -> None:
    run_action(node, "put_file", {"PATH": path, "B64": base64.b64encode(text.encode()).decode(), "MODE": mode}, timeout=40)


def _sync(s: dict, rows: list[dict], conf: dict) -> None:
    """Install the script and the unit when they changed (the first time: enable and start), write the list when it changed."""
    node = Node(s["host"], s["ssh_user"], s["ssh_port"])
    sid = str(s["id"])
    have = dict((conf.get("hash") or {}).get(sid) or {})
    code, text = _hash(SCRIPT, UNIT), conf_text(rows)
    want = {"code": code, "conf": _hash(text)}

    if have == want:
        return

    _put(node, CONF_PATH, text, "0644")

    if have.get("code") != code:
        _put(node, SCRIPT_PATH, SCRIPT, "0755")
        _put(node, UNIT_PATH, UNIT, "0644")
        run_action(node, "unit_enable_restart", {"UNIT": "nikatel-watch.service"}, timeout=40)

        with session() as db:
            emit(db, "info", "servers", f"Watchdog installed on {s['name']}: it asks {len(rows)} tunnel(s) every three seconds and carries their users on to the far standby itself when nothing passes.", s["name"])

    with _LOCK:
        hashes = dict(_conf().get("hash") or {})
        hashes[sid] = want
        st.put("watch", {"hash": hashes})


def _remove(s: dict) -> None:
    run_action(Node(s["host"], s["ssh_user"], s["ssh_port"]), "watch_remove", {}, timeout=60)

    with _LOCK:
        c = _conf()
        st.put("watch", {"hash": {k: v for k, v in (c.get("hash") or {}).items() if k != str(s["id"])}, "seen": {k: v for k, v in (c.get("seen") or {}).items() if k != str(s["id"])}})

    with session() as db:
        emit(db, "info", "servers", f"Watchdog taken off {s['name']}: the ports it held went back first.", s["name"])


def _told(s: dict, ev: dict, views: dict) -> None:
    """One event of the watchdog: a takeover is adopted (the same rules written again through the far standby's own way, so the route is in the panel's books and the owner is told once); the rest is an event."""
    from . import detour, farstandby

    name, kind = ev["tunnel"], ev["kind"]
    v = views.get(name)

    if kind == "took":
        why = f"the watchdog on {s['name']} saw nothing pass through it {ev['a']} times in {ev['b']} s and carried its users on at once"

        if v and v["f"] is not None and not detour.far_all().get((v["p"]["iran_id"], v["f"]["name"])) and farstandby.takeover(name, v["p"], v["f"], why, farstandby._conf()):
            return

        with session() as db:
            emit(db, "warn", "tunnels", f"Watchdog on {s['name']}: {name} - {why}.", name)
    elif kind == "gave":
        with session() as db:
            emit(db, "ok", "tunnels", f"Watchdog on {s['name']}: {name} has answered for eleven minutes - the rules the watchdog had put for it are off again (after {int(ev['a'] or 0) // 60} minutes).", name)
    elif kind == "tookwarm":          # (1.69.399) the far standby did not answer; the standby of another type on the same server did. The panel changes nothing: when it reaches the server its own order holds (the far standby first)
        text = (f"Watchdog on {s['name']}: nothing passes through {name} ({ev['a']} failed requests in {ev['b']} s) and its far standby does not answer either - its users were put on its standby of "
                f"another type on the same server (port {ev['c']}), which carries. They go back when {name} has answered for eleven minutes.")

        with session() as db:
            emit(db, "warn", "tunnels", text, name)

        try:
            from . import telegram

            telegram.notice(text)          # (1.69.429: it was looked after; the Log has it)
        except Exception:
            log.warning("watch notice not sent", exc_info=True)
    elif kind == "switched":
        with session() as db:
            emit(db, "info", "tunnels", f"Watchdog on {s['name']}: {name} is still cut; its users were moved to its {'far standby on the other Iran server' if ev['c'] == 'far' else 'standby of another type on the same server'}, which answers now.", name)
    elif kind in ("fardead", "nopath", "norules"):
        what = "the rules could not be put on the server" if kind == "norules" else "neither its far standby nor its standby of another type answers (the foreign server, or the line of this server): nothing was put"

        with session() as db:
            emit(db, "warn", "tunnels", f"Watchdog on {s['name']}: nothing passes through {name} ({ev['a']} failed requests) and {what}.", name)


_UP_HOUR = text("INSERT INTO watch_hours (tunnel, hour, rounds) VALUES (:t, :h, :n) ON CONFLICT(tunnel, hour) DO UPDATE SET rounds = rounds + excluded.rounds")
_IN_CUT = text("INSERT OR IGNORE INTO watch_cuts (tunnel, ts, server, secs, looks, felt, via) VALUES (:t, :ts, :s, :secs, :looks, :felt, :via)")
_ROUNDS: dict[tuple[int, str], int] = {}          # the count of looks the read before saw (the first read after a start of the panel only sets the mark)
_PRUNED = [0.0]
KEEP_DAYS = 35


def _meter(s: dict, got: dict) -> None:
    """(1.69.404) The meter: the looks since the read before go into the hour; a cut that is over becomes a row, once (tunnel + start)."""
    now = int(time.time())
    hours, cuts = [], [{"t": c["tunnel"], "ts": c["ts"], "s": s["name"], "secs": c["secs"], "looks": c["looks"], "felt": c["felt"], "via": c["via"] or ("panel" if c["felt"] < c["secs"] else "")} for c in got.get("cuts") or []]

    for name, n in (got.get("rounds") or {}).items():
        key = (int(s["id"]), name)
        had = _ROUNDS.get(key)
        _ROUNDS[key] = int(n)
        add = 0 if had is None else int(n) - had if int(n) >= had else int(n)          # (a count that fell: the server was rebooted and counts from one again)

        if add > 0:
            hours.append({"t": name, "h": now - now % 3600, "n": add})

    if hours or cuts:
        with session() as db:
            if hours:
                db.execute(_UP_HOUR, hours)

            if cuts:
                db.execute(_IN_CUT, cuts)

    if now - _PRUNED[0] > 3600:
        _PRUNED[0] = float(now)

        with session() as db:
            db.execute(text("DELETE FROM watch_hours WHERE hour < :c"), {"c": now - KEEP_DAYS * 86400})
            db.execute(text("DELETE FROM watch_cuts WHERE ts < :c"), {"c": now - KEEP_DAYS * 86400})


def meter(hours: int = 24) -> dict:
    """(1.69.404) What the watchdogs measured in the last `hours` (1 .. 35 days): for every tunnel the hours it was watched, its cuts, the seconds it did not carry and the seconds its users FELT (until their
    port was carried on), `carried` / `served` = the share of the watched time in percent, three decimals; `blips` = cuts of one or two failed looks; the twenty longest cuts; the same for all together.
    A tunnel that is failing right now is in `open` (its cut is written down when it is over)."""
    hours = max(1, min(KEEP_DAYS * 24, int(hours)))
    now = int(time.time())
    lo = now - hours * 3600

    with session() as db:
        hrs = db.execute(text("SELECT tunnel, hour, rounds FROM watch_hours WHERE hour > :lo"), {"lo": lo - 3600}).all()
        cuts = db.execute(text("SELECT tunnel, ts, server, secs, looks, felt, via FROM watch_cuts WHERE ts >= :lo ORDER BY ts"), {"lo": lo}).all()

    per: dict[str, dict] = {}

    for name, hour, rounds in hrs:
        r = per.setdefault(name, {"tunnel": name, "server": "", "looks": 0, "watched": 0, "cuts": 0, "blips": 0, "down_s": 0, "felt_s": 0, "longest_s": 0})
        r["looks"] += int(rounds or 0)
        r["watched"] += max(0, min(int(hour) + 3600, now) - max(int(hour), lo))

    for name, _ts, server, secs, looks, felt, _via in cuts:
        r = per.setdefault(name, {"tunnel": name, "server": "", "looks": 0, "watched": 0, "cuts": 0, "blips": 0, "down_s": 0, "felt_s": 0, "longest_s": 0})
        r.update({"server": server or r["server"], "cuts": r["cuts"] + 1, "blips": r["blips"] + (1 if int(looks or 0) <= 2 else 0), "down_s": r["down_s"] + int(secs or 0), "felt_s": r["felt_s"] + int(felt or 0),
                  "longest_s": max(r["longest_s"], int(secs or 0))})

    def share(bad: int, of: int) -> float | None:
        return round(100.0 * max(0, of - bad) / of, 3) if of > 0 else None

    rows, watched = [], 0

    for r in per.values():
        secs = int(r.pop("watched"))
        watched += secs
        rows.append({**r, "watched_h": round(secs / 3600, 1), "carried": share(r["down_s"], secs), "served": share(r["felt_s"], secs)})

    rows.sort(key=lambda r: (r["served"] if r["served"] is not None else 101.0, r["tunnel"]))
    longest = sorted(cuts, key=lambda c: -int(c[3] or 0))[:20]
    opened = [{"tunnel": name, "server": s_name, "fails": t.get("fails", 0), "carried_by": t.get("via") or ("watchdog" if t.get("held") else "")}
              for sid, last in _LAST.items() for s_name in [str(last.get("server") or sid)] for name, t in (last.get("tunnels") or {}).items() if t.get("state") == "fail"]

    return {"hours": hours, "tunnels": len(rows), "cuts": len(cuts), "down_s": sum(r["down_s"] for r in rows), "felt_s": sum(r["felt_s"] for r in rows), "watched_h": round(watched / 3600, 1),
            "carried": share(sum(r["down_s"] for r in rows), watched), "served": share(sum(r["felt_s"] for r in rows), watched), "rows": rows, "open": opened,
            "longest": [{"tunnel": c[0], "ts": int(c[1]), "server": c[2], "secs": int(c[3] or 0), "looks": int(c[4] or 0), "felt": int(c[5] or 0), "via": c[6] or ""} for c in longest]}


def _read(s: dict, views: dict) -> dict:
    out = run_action(Node(s["host"], s["ssh_user"], s["ssh_port"]), "watch_state", {}, timeout=30)
    got = parse_state(out)
    sid = str(s["id"])
    seen = int((_conf().get("seen") or {}).get(sid) or 0)
    new = [e for e in got["events"] if e["ts"] > seen]

    for e in new:
        try:
            _told(s, e, views)
        except Exception:
            log.exception("watch: the event %s of %s", e, s["name"])

    if new:
        with _LOCK:
            st.put("watch", {"seen": {**(_conf().get("seen") or {}), sid: max(e["ts"] for e in new)}})

    try:
        _meter(s, got)
    except Exception:
        log.exception("watch: the meter of %s", s["name"])

    _LAST[int(s["id"])] = {**got, "server": s["name"], "read": int(time.time())}
    return got


_LAST: dict[int, dict] = {}


def run() -> None:
    """The job (every 30 s): the servers the owner chose get their list (and the script when it changed) and are read; a server that left the list loses its watchdog."""
    if jobs.stopping() or get_settings().read_only:
        return

    conf = _conf()
    want = set(servers_now(conf))
    had = {int(k) for k in (conf.get("hash") or {})}

    if not want and not had:
        return

    from . import farstandby

    with session() as db:
        srv = {s.id: {"id": s.id, "name": s.name, "host": s.host, "ssh_user": s.ssh_user, "ssh_port": s.ssh_port, "online": s.online is True}
               for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True)))}
        known = set(db.scalars(select(Server.id)))

    views, _loose = farstandby._views()

    for sid in sorted(had - want):
        if sid in srv and srv[sid]["online"]:
            try:
                _remove(srv[sid])
            except (SSHError, ValueError, RuntimeError, OSError) as e:
                log.warning("watch: %s could not be cleaned: %s", srv[sid]["name"], str(e)[:120])
        elif sid not in known:          # (1.69.405) the row is gone - deleted, or replaced under a new row: there is nothing to clean there, and nothing to remember
            with _LOCK:
                c = _conf()
                st.put("watch", {"hash": {k: v for k, v in (c.get("hash") or {}).items() if k != str(sid)}, "seen": {k: v for k, v in (c.get("seen") or {}).items() if k != str(sid)}})

    for sid in sorted(want):
        s = srv.get(sid)

        if s is None or not s["online"]:          # (a server the panel cannot reach: its watchdog goes on by itself with the list it has)
            continue

        try:
            _sync(s, _rows(sid, views), _conf())
            _read(s, views)
        except (SSHError, ValueError, RuntimeError, OSError) as e:
            log.warning("watch: %s: %s", s["name"], str(e)[:160])


# ------------------------------------------------------------------ what the API shows
def state() -> dict:
    conf = _conf()
    now = int(time.time())

    with session() as db:
        iran = [{"id": s.id, "name": s.name} for s in db.scalars(select(Server).where(Server.role == "iran", Server.enabled.is_(True)).order_by(Server.name))]

    want = set(chosen(conf))
    rows = []

    for s in iran:
        last = _LAST.get(s["id"]) or {}
        rows.append({"id": s["id"], "name": s["name"], "chosen": s["id"] in want, "installed": str(s["id"]) in (conf.get("hash") or {}), "active": last.get("active", ""),
                     "running": bool(last.get("at")) and now - int(last.get("at") or 0) <= STATE_OLD, "tunnels": last.get("tunnels") or {}, "events": (last.get("events") or [])[-10:]})

    return {"on": bool(conf.get("on")), "auto": auto_on(conf), "servers": sorted(int(x) for x in (conf.get("servers") or [])), "rows": rows}
