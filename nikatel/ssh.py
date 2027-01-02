"""SSH to the managed servers.

Only *named scripts* from SCRIPTS run. They are reviewed, read-only, and take validated
parameters. While `settings.read_only` is true, `run_raw` refuses everything else - the panel
can look at the servers but cannot change them. That is the safety net of phase 1.
"""
from __future__ import annotations

import atexit
import base64
import os
import re
import secrets
import select
import shlex
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .config import get_settings
from .log import get_logger

log = get_logger("ssh")


class SSHError(RuntimeError):
    def __init__(self, msg: str, code: int = 1):
        super().__init__(msg)
        self.code = code          # 255 = the ssh connection itself failed (worth one retry)
        self.stale = False        # True: the shared connection of this server was stuck and has just been taken out of service (`_control_stop`) - one try on a fresh one is worth it


@dataclass(frozen=True)
class Node:
    host: str
    user: str = "root"
    port: int = 22


_USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,31}")
_HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:\-]{0,252}")


def target(node: Node) -> str:
    """`user@host` for an ssh / scp command line, checked: a user or a host that starts with `-` would be read by ssh as an OPTION (`-oProxyCommand=...` runs a command on the panel host).
    Every command line that names a server takes it from here, and puts `--` before it."""
    if not _USER_RE.fullmatch(str(node.user or "")) or not _HOST_RE.fullmatch(str(node.host or "")):
        raise SSHError("bad ssh user or host")

    return f"{node.user}@{node.host}"


# ---------------------------------------------------------------- reviewed read-only scripts
# Each value: (script, {param: validation regex}). Params are substituted as @NAME@.

_IDENT = r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$"
_IPV4 = r"^\d{1,3}(\.\d{1,3}){3}$"
_PORTS = r"^(\d{1,5}( \d{1,5})*)?$"
_UNITS = r"^([A-Za-z0-9][A-Za-z0-9._@-]{0,63}(\.service)?( |$))+$"
# the config meter (services/cfgmeter.py): the counters of the table `inet nikatel_meter` as "C <port> <rx|tx> <bytes>" lines (the chain of a port is named p<port>, its two counters carry the comments rx and tx)
_NFT_AWK = r"""/^[ \t]*chain p[0-9]+ [{]/ {p=$2; sub(/^p/,"",p)} /counter packets/ {d=""; if ($0 ~ /comment "rx"/) d="rx"; else if ($0 ~ /comment "tx"/) d="tx"; b=""; for(i=1;i<=NF;i++) if ($i=="bytes") b=$(i+1); if (d!="" && b!="") print "C " p " " d " " b}"""

SCRIPTS: dict[str, tuple[str, Mapping[str, str]]] = {
    # the national doors (services/natout.py, 1.69.454), a read: one line "NATOUT {json}" with every outbound (on, alive, delay, bytes carried) from the door's own Xray; no secret, no test
    "natout_look": (r"""python3 - <<'NKPY'
import json, time, urllib.request
D = "/opt/nikatel-melidoor/"
try:
    c = json.load(open(D + "config.json"))
except (OSError, ValueError):
    print("NATOUT " + json.dumps({"err": "no door on this server"})); raise SystemExit
T = {o.get("tag", ""): o for o in c["outbounds"]}
def key(o):
    while (p := ((o.get("streamSettings") or {}).get("sockopt") or {}).get("dialerProxy")) in T:
        o = T[p]
    s = o["settings"]; s = (s.get("vnext") or s.get("servers") or [s])[0]
    return "%s:%s" % (s["address"], s["port"])
try:
    v = json.load(urllib.request.urlopen("http://" + c["metrics"]["listen"] + "/debug/vars", timeout=4))
except (KeyError, OSError, ValueError):
    v = {}
b = v.get("observatory") or {}; n = (v.get("stats") or {}).get("outbound") or {}
b = {t: x for t, x in b.items() if x.get("last_try_time")}
r = {"t": round(time.time(), 1), "ready": bool(v), "mode": "", "outs": {}, "back": [sum(1 for t in b if t[:2] == "d-" and b[t].get("alive")), sum(1 for t in T if t[:2] == "d-")]}
for a in c["routing"].get("balancers", []):
    if "e-" in a["selector"]:
        r["mode"] = "share" if a["strategy"]["type"] == "roundRobin" else "switch"
for t, o in T.items():
    if t[:2] in ("e-", "z-"):
        s = n.get(t) or {}; x = b.get(t)
        r["outs"][key(o)] = {"on": t[0] == "e", "ok": bool(x.get("alive")) if x else None, "ms": (x or {}).get("delay", 0) if (x or {}).get("alive") else 0, "down": s.get("downlink", 0), "up": s.get("uplink", 0)}
print("NATOUT " + json.dumps(r, separators=(",", ":")))
NKPY
""", {}),
    # the DNS tunnel (services/dnstunnel.py, 1.69.440), a read: one random name of the zone asked through each resolver; "DNSASK <resolver> ok|fail" (the tunnel's server says NOERROR with no authority)
    "dnstun_ask": (r"""command -v python3 >/dev/null 2>&1 || { echo "DNSASK none"; exit 0; }
python3 - '@ZONE@' @RES@ <<'NKPY'
import random, socket, struct, sys
def ask(res, zone):
    host, _, port = res.partition(":")
    ident = random.randrange(65536)
    name = "p%010d.%s" % (random.randrange(10 ** 10), zone)
    q = struct.pack(">HHHHHH", ident, 256, 1, 0, 0, 0) + b"".join(bytes([len(x)]) + x.encode() for x in name.split(".")) + bytes(1) + struct.pack(">HH", 16, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    try:
        s.sendto(q, (host, int(port or 53)))
        r = s.recv(2048)
        return len(r) >= 12 and r[:2] == q[:2] and r[3] & 15 == 0 and r[8:10] == bytes(2)
    except OSError:
        return False
    finally:
        s.close()
for res in sys.argv[2:]:
    print("DNSASK", res, "ok" if ask(res, sys.argv[1]) or ask(res, sys.argv[1]) else "fail")
NKPY
""", {"ZONE": r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.){1,8}[a-z]{2,24}$", "RES": r"^[0-9.]{7,15}(:[0-9]{1,5})?( [0-9.]{7,15}(:[0-9]{1,5})?){0,3}$"}),
    # what a server says is its own (services/replace.py, 1.69.440), a read: the lines of /etc/nikatel-carry.conf
    "carry_look": (r"""f=/etc/nikatel-carry.conf; [ -f $f ] || { echo "CARRY none"; exit 0; }
grep -E '^(package|user|path|unit) ' $f | head -120
""", {}),
    # the exit of the Google AI sites (services/googleexit.py, 1.69.358), a read: "UNIT <state>", "WAY <v4 | v6>" (the address it leaves with now) and one "ASK <way> <http code> <where it was sent>" for each address of the
    # server: what Google's notebook site says to it (a HEAD request, no sign-in, next to no bytes). "GEXIT none" = the server has no such exit.
    "gexit_look": (r"""C=/etc/nikatel-gexit/config.json; [ -f $C ] || { echo "GEXIT none"; exit 0; }
echo "UNIT $(systemctl is-active nikatel-gexit 2>/dev/null || true)"
grep -q '"domainStrategy": "UseIPv6"' $C && echo "WAY v6" || echo "WAY v4"
for f in 4 6; do
  r=""; for i in 1 2; do r=$(curl -sI -$f -m 12 -A 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36' -o /dev/null -w '%{http_code} %{redirect_url}' https://notebook.google.com/ 2>/dev/null || true); case "$r" in 000*|"") sleep 2;; *) break;; esac; done
  echo "ASK v$f ${r:-000}"
done
""", {}),

    # the same question asked THROUGH a config, on the server that runs the probe: PORT = the local socks port the probe keeps for the config. "ASK cfg <http code> <where it was sent>" (read-only).
    "gexit_ask": (r"""r=$(curl -sI -m 20 --socks5-hostname 127.0.0.1:@PORT@ -A 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36' -o /dev/null -w '%{http_code} %{redirect_url}' https://notebook.google.com/ 2>/dev/null || true); echo "ASK cfg ${r:-000}"
""", {"PORT": r"^\d{4,5}$"}),

    # the watch of the AI sites (services/aiwatch.py, 1.69.428), a read: one small request to every AI site, all at the same moment, through the local socks port the probe keeps for a config (PORT) or straight from this
    # server (PORT 0). "EXIT <address> <country>" (the address the route leaves with, as Cloudflare sees it) and per site "AI <key> <http code> <cf-mitigated or -> <a sentence of refusal found in the answer or -> <where it
    # was sent or ->". Nothing is kept on the server.
    "ai_ask": (r"""d=$(mktemp -d) || exit 1; trap 'rm -rf "$d"' EXIT
[ "@PORT@" = 0 ] && PX="" || PX="--socks5-hostname 127.0.0.1:@PORT@"
UA='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36'
q() { r=$(curl -s -m 15 $PX -A "$UA" --max-filesize 1500000 -o "$d/$1.b" -D "$d/$1.h" -w '%{http_code} %{redirect_url}' "$2" 2>/dev/null || true)
  c=$(grep -i -m1 '^cf-mitigated:' "$d/$1.h" 2>/dev/null | tr -d '\r' | awk '{print $2}')
  m=$(head -c 200000 "$d/$1.b" 2>/dev/null | grep -a -o -i -m1 'unsupported_country\|not available in your country\|not available in your region\|unavailable in your country\|unavailable in your region\|unsupported region' | head -n 1 | tr ' ' '_')
  code=${r%% *}; to=${r#* }; [ "$to" = "$r" ] && to=""
  echo "AI $1 ${code:-000} ${c:--} ${m:--} ${to:--}" > "$d/$1.r"; }
q google https://notebook.google.com/ &
q gemini https://gemini.google.com/app &
q antigravity https://antigravity.google/ &
q aistudio https://aistudio.google.com/ &
q chatgpt https://chatgpt.com/ &
q openai https://api.openai.com/compliance/cookie_requirements &
q openai-api https://api.openai.com/v1/models &
q sora https://sora.chatgpt.com/ &
q claude https://claude.ai/ &
q claude-api https://api.anthropic.com/v1/models &
q grok https://grok.com/ &
q xai-api https://api.x.ai/v1/models &
q copilot https://copilot.microsoft.com/ &
q perplexity https://www.perplexity.ai/ &
q meta https://www.meta.ai/ &
q mistral https://chat.mistral.ai/ &
q deepseek https://chat.deepseek.com/ &
q cursor https://api2.cursor.sh/ &
q github-copilot https://api.githubcopilot.com/ &
q midjourney https://www.midjourney.com/ &
q elevenlabs https://elevenlabs.io/ &
q huggingface https://huggingface.co/ &
t=$(curl -s -m 12 $PX https://chatgpt.com/cdn-cgi/trace 2>/dev/null || true)
wait
echo "EXIT $(echo "$t" | sed -n 's/^ip=//p' | head -n 1 | grep . || echo -) $(echo "$t" | sed -n 's/^loc=//p' | head -n 1 | grep . || echo -)"
cat "$d"/*.r 2>/dev/null
""", {"PORT": r"^\d{1,5}$"}),

    # the detour of a cut Iran server (services/detour.py, 1.69.353), a read: "DETOUR <port rules in the chain> <jumps to it from PREROUTING> <the users' ports of the rules, comma separated, or ->".
    "detour_look": (r"""r=$(iptables -t nat -S NKDET_PRE 2>/dev/null | grep -- '-j DNAT')
echo "DETOUR $(echo "$r" | grep -c -- '-j DNAT') $(iptables -t nat -S PREROUTING 2>/dev/null | grep -c -- '-j NKDET_PRE') $(echo "$r" | sed -n 's/.*--dport \([0-9][0-9]*\) .*/\1/p' | sort -n | paste -sd, - | grep . || echo -)"
""", {}),

    # the speed cap of a crowded Iran server (services/speedcap.py, 1.69.352), a read: "SPEEDCAP <rules in the chain> <the rate of the first rule, in units of 1024 bytes a second; 0 = none> <jumps to the chain>
    # <packets the rules dropped>".
    "speedcap_look": (r"""r=$(iptables -t mangle -S NKCAP 2>/dev/null)
echo "SPEEDCAP $(echo "$r" | grep -c -- '-j DROP') $(echo "$r" | sed -n 's/.*--hashlimit-above \([0-9][0-9]*\)kb\/s.*/\1/p' | head -n 1 | grep . || echo 0) $(iptables -t mangle -S POSTROUTING 2>/dev/null | grep -c -- '-j NKCAP') $(iptables -t mangle -nvxL NKCAP 2>/dev/null | awk '$3 == "DROP" { n += $1 } END { print n + 0 }')"
""", {}),

    # the config meter, a read: boot id and uptime (a reboot zeroes the counters), the counters of the table when it is there, which of the given ports have a listener ("L"), how many connections are open on each ("S" from the
    # sockets of a listener, "T" from conntrack for a port nobody listens on = a port that is forwarded to another machine; "CT no" when this machine can say nothing about conntrack: no /proc/net/nf_conntrack - newer
    # kernels leave it out - and no `conntrack` tool). Only reads; the connections of the server's OWN outgoing sessions are not counted.
    "meter_read": (r"""echo "BOOT $(cat /proc/sys/kernel/random/boot_id 2>/dev/null)"
echo "UP $(cut -d' ' -f1 /proc/uptime 2>/dev/null)"
t=$(nft list table inet nikatel_meter 2>/dev/null) && { echo "TABLE ok"; echo "$t" | awk '@NFTAWK@'; } || echo "TABLE missing"
ss -Hltn 2>/dev/null | awk -v ports='@PORTS@' 'BEGIN{n=split(ports,a," "); for(i=1;i<=n;i++) want[a[i]]=1} {m=split($(NF-1),x,":"); p=x[m]; if (p in want) l[p]=1} END{for(p in l) print "L " p}'
ss -Htn state established 2>/dev/null | awk -v ports='@PORTS@' 'BEGIN{n=split(ports,a," "); for(i=1;i<=n;i++) want[a[i]]=1} {m=split($(NF-1),x,":"); p=x[m]; if (p in want) c[p]++} END{for(p in c) print "S " p " " c[p]}'
ct="${NIKATEL_CT_FILE:-/proc/net/nf_conntrack}"; src=""
if [ -r "$ct" ]; then src="cat $ct"; elif command -v conntrack >/dev/null 2>&1; then src="conntrack -L -p tcp"; fi
if [ -n "$src" ]; then echo "CT yes"; $src 2>/dev/null | awk -v ports='@PORTS@' -v ips="$(ip -o addr show 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | tr '\n' ' ')" 'BEGIN{n=split(ports,a," "); for(i=1;i<=n;i++) want[a[i]]=1; m=split(ips,b," "); for(i=1;i<=m;i++) loc[b[i]]=1} {st=0; for(i=1;i<=NF;i++) if ($i=="ESTABLISHED") {st=i; break} if (!st) next; s="";d=""; for(i=st+1;i<=NF;i++){ if (s=="" && substr($i,1,4)=="src=") s=substr($i,5); else if (d=="" && substr($i,1,6)=="dport=") d=substr($i,7); if (s!="" && d!="") break } if ((d in want) && !(s in loc)) k[d]++} END{for(p in k) print "T " p " " k[p]}'; else echo "CT no"; fi
echo DONE
""".replace("@NFTAWK@", _NFT_AWK), {"PORTS": _PORTS}),


    # how the network work is spread over the cores: cores, receive queues and their RPS masks, per-core load and NET_RX over two seconds (read only)
    "cpu_spread": (r"""IF=$(ip -o -4 route show default 2>/dev/null | awk '{print $5}' | head -1); echo "IF $IF"
echo "CORES $(nproc)"
for q in /sys/class/net/$IF/queues/rx-*; do [ -d "$q" ] && echo "RXQ $(basename $q) $(cat $q/rps_cpus 2>/dev/null | tr -d ',')"; done
awk '/^cpu[0-9]/{printf "S1 %s %.0f %.0f\n", $1, $2+$3+$4+$5+$6+$7+$8, $5+$6}' /proc/stat
grep NET_RX /proc/softirqs | sed 's/^ *NET_RX: */N1 /'
sleep 2
awk '/^cpu[0-9]/{printf "S2 %s %.0f %.0f\n", $1, $2+$3+$4+$5+$6+$7+$8, $5+$6}' /proc/stat
grep NET_RX /proc/softirqs | sed 's/^ *NET_RX: */N2 /'
echo "UNIT $(systemctl is-enabled nikatel-rps.service 2>/dev/null || echo no)"
""", {}),

    # how healthy the server's own network is, measured while it really downloads for a few seconds: TCP settings, retransmits, steal, drops, the speed (read only)
    "net_health": (r"""IF=$(ip -o -4 route show default 2>/dev/null | awk '{print $5}' | head -1)
echo "IF $IF"
echo "SPEED $(cat /sys/class/net/$IF/speed 2>/dev/null || echo -1)"
echo "MTU $(cat /sys/class/net/$IF/mtu 2>/dev/null || echo 0)"
echo "CC $(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null)"
echo "QDISC $(tc qdisc show dev $IF 2>/dev/null | head -1 | awk '{print $2}') $(sysctl -n net.core.default_qdisc 2>/dev/null)"
echo "RMEM $(sysctl -n net.core.rmem_max 2>/dev/null) $(sysctl -n net.core.wmem_max 2>/dev/null)"
echo "TCPMEM $(sysctl -n net.ipv4.tcp_rmem 2>/dev/null | awk '{print $3}') $(sysctl -n net.ipv4.tcp_wmem 2>/dev/null | awk '{print $3}')"
echo "MTUPROBE $(sysctl -n net.ipv4.tcp_mtu_probing 2>/dev/null)"
echo "CT $(cat /proc/sys/net/netfilter/nf_conntrack_count 2>/dev/null || echo -1) $(cat /proc/sys/net/netfilter/nf_conntrack_max 2>/dev/null || echo -1)"
echo "TUNED $([ -f /etc/sysctl.d/99-nikatel-tunnel.conf ] && echo yes || echo no)"
echo "MEM $(awk '/MemAvailable/{print $2}' /proc/meminfo) $(awk '/MemTotal/{print $2}' /proc/meminfo) $(awk '/SwapTotal/{t=$2}/SwapFree/{f=$2}END{print t-f}' /proc/meminfo)"
st() { awk 'NR==1{printf "%.0f %.0f\n", $2+$3+$4+$5+$6+$7+$8+$9, $9}' /proc/stat; }
tcpc() { awk '/^Tcp:/{if(h){print $12, $13}; h=1}' /proc/net/snmp; }
ifs() { for f in rx_packets tx_packets rx_errors tx_errors rx_dropped tx_dropped; do printf '%s ' "$(cat /sys/class/net/$IF/statistics/$f 2>/dev/null || echo 0)"; done; echo; }
echo "ST1 $(st)"; echo "TCP1 $(tcpc)"; echo "IF1 $(ifs)"
echo "DOWN $(curl -s -o /dev/null -m 8 --connect-timeout 4 -w '%{speed_download} %{size_download}' 'https://speed.cloudflare.com/__down?bytes=30000000' 2>/dev/null || echo '0 0')"
echo "ST2 $(st)"; echo "TCP2 $(tcpc)"; echo "IF2 $(ifs)"
""", {}),

    # resources of a server, one second of CPU and network counters
    # (1.53.2: every counter is printed with printf "%.0f": mawk - the awk of many Ubuntu servers - prints a big number with six digits ("2.91282e+10"), so the rates came out in steps of 1 MB or 10 MB over three
    # seconds and the CPU windows of a long-running server in steps of minutes; and the network counters are the ones of the card of the default route, not the sum of every interface (a GRE link or a tunnel
    # interface counts the same bytes a second time))
    "facts": (r"""IF=$(ip -o -4 route show default 2>/dev/null | awk '{print $5}' | head -1)
cpu() { awk 'NR==1{printf "%.0f %.0f\n", $2+$3+$4+$5+$6+$7+$8, $5+$6}' /proc/stat; }
net() { if [ -n "$IF" ] && [ -r /sys/class/net/$IF/statistics/rx_bytes ]; then echo "$(cat /sys/class/net/$IF/statistics/rx_bytes) $(cat /sys/class/net/$IF/statistics/tx_bytes)"; else awk 'NR>2 && $1!~/^(lo|docker|veth|br-|gre|gretap|erspan|tun|tap|wg|sit|ip6tnl)/{gsub(":"," ");rx+=$2;tx+=$10}END{printf "%.0f %.0f\n", rx, tx}' /proc/net/dev; fi; }
s1=$(cpu)
r1=$(net)
sleep 1
s2=$(cpu)
sleep 1
s3=$(cpu)
sleep 1
s4=$(cpu)
r2=$(net)
echo "CPU=$s1 $s2"
echo "CPU2=$s2 $s3"
echo "CPU3=$s3 $s4"
echo "NET=$r1 $r2"
echo "NETDT=3"
awk '/^MemTotal/{t=$2}/^MemAvailable/{a=$2}/^SwapTotal/{st=$2}/^SwapFree/{sf=$2}END{print "MEM="t" "a" "st" "sf}' /proc/meminfo
df -P / | awk 'NR==2{print "DISK="$2" "$3}'
echo "LOAD=$(cut -d' ' -f1-3 /proc/loadavg) $(nproc)"
echo "UP=$(cut -d. -f1 /proc/uptime)"
echo "LINK=$(cat /sys/class/net/$IF/speed 2>/dev/null || echo -1)"
echo "CONN=$(ss -tan state established 2>/dev/null | tail -n +2 | wc -l)"
echo "HOST=$(hostname) $(uname -r)"
echo "TOP=$(ps -eo comm=,pcpu= --sort=-pcpu 2>/dev/null | head -1)"
echo "ABUSE=$(iptables -S abuse-defender 2>/dev/null | grep -c DROP)"
echo "PWAUTH=$(sshd -T 2>/dev/null | awk '/^passwordauthentication /{print $2}')"
echo "V6=$(ip -6 addr show scope global 2>/dev/null | grep -c inet6)"
echo "TCPM=$(awk '/^TCP:/{print $NF}' /proc/net/sockstat 2>/dev/null) $(cat /proc/sys/net/ipv4/tcp_mem 2>/dev/null | tr '\t' ' ')"
if [ -f /etc/unbound/unbound.conf.d/nikatel-dnsenc.conf ]; then
  if systemctl is-active --quiet unbound && systemctl is-active --quiet nikatel-dnsenc-guard; then
    if iptables -w 5 -t nat -C OUTPUT -j NK_DNSENC 2>/dev/null; then echo DNSENC=on
    elif grep -q 'state=blocked' /run/nikatel-dnsenc.state 2>/dev/null; then echo DNSENC=blocked
    else echo DNSENC=open; fi
  else echo DNSENC=down; fi
else echo DNSENC=none; fi
echo "MZNODE=$(command -v docker >/dev/null 2>&1 && timeout 3 docker ps --format '{{.Names}} {{.Status}}' 2>/dev/null | grep -ci 'marzban-node.* Up')"
""", {}),

    # what tunnels already exist on this server (backhaul tomls + our GRE links), without any secret
    "scan_tunnels": (r"""for f in /etc/backhaul/*.toml; do [ -f "$f" ] || continue
  role=$(grep -m1 -oE '^\[(server|client)\]' "$f" | tr -d '[]'); addr=$(grep -m1 -oE '^(bind_addr|remote_addr) *= *"[^"]+"' "$f" | sed 's/.*"\(.*\)"/\1/')
  tr=$(grep -m1 -oE '^transport *= *"[^"]+"' "$f" | sed 's/.*"\(.*\)"/\1/'); ports=$(awk '/^ports *= *\[/{f=1;next} f&&/\]/{f=0} f{gsub(/[",]/,""); gsub(/ /,""); print}' "$f" | tr '\n' ',')
  echo "BH $(basename "$f" .toml) ${role:-?} ${addr:-?} ${tr:-?} ${ports:-none}"; done
for i in $(ip -o link show type gre 2>/dev/null | awk -F': ' '{print $2}' | cut -d@ -f1); do case "$i" in gre0|gretap0|erspan0) continue;; esac
  echo "GRE $i $(ip -o -4 addr show dev "$i" 2>/dev/null | awk '{print $4}' | head -1 || echo -) $(ip -d link show "$i" 2>/dev/null | grep -oE 'remote [0-9.]+' | awk '{print $2}' | head -1) $(systemctl is-active "nikatel-gre-$i.service" 2>/dev/null || echo none)"; done
echo "END"
""", {}),

    # versions of the tunnel cores on this server
    "engine_versions": (r"""echo "ENGINE backhaul $([ -x /usr/local/bin/backhaul ] && /usr/local/bin/backhaul -v 2>&1 | head -1 || echo NONE)"
echo "ENGINE xray $([ -x /opt/nikatel-xgw/xray ] && /opt/nikatel-xgw/xray version 2>&1 | head -1 || echo NONE)"
echo "ENGINE backpack $([ -x /usr/local/bin/backpack ] && /usr/local/bin/backpack -v 2>&1 | head -1 || echo NONE)"
echo "ENGINE paqet $([ -x /usr/local/bin/paqet ] && /usr/local/bin/paqet version 2>&1 | head -1 || echo NONE)"
echo "ENGINE chisel $([ -x /usr/local/bin/nikatel-chisel ] && /usr/local/bin/nikatel-chisel --version 2>&1 | head -1 || echo NONE)"
echo "ENGINE xtun $([ -x /usr/local/bin/nikatel-xray ] && /usr/local/bin/nikatel-xray version 2>&1 | head -1 || echo NONE)"
echo "WGTOOL $(command -v wg >/dev/null 2>&1 && echo 1 || echo 0)"
modprobe wireguard 2>/dev/null; echo "WGMOD $( (lsmod | grep -q '^wireguard' || [ -d /sys/module/wireguard ]) && echo 1 || echo 0)"
echo "WGAPT $(command -v apt-get >/dev/null 2>&1 && echo 1 || echo 0)"
echo "ARCH $(uname -m)"
""", {}),

    # checksum of one core binary (is the same build installed as the one in the panel's cache?) and the machine the server is (an ARM server gets the ARM build of the core)
    "engine_sha": (r"""if [ -x '@BIN@' ]; then echo "SHA=$(sha256sum '@BIN@' | awk '{print $1}')"; else echo SHA=none; fi
echo "ARCH=$(uname -m)"
# (1.69.263) how many processes hold the core OPEN FOR WRITING: the sftp-server of a copy that stalled and never ended on this side (2026-11-13: a bulk copy to one Iran server stalled all morning). The binary is the same build but it
# cannot run - the unit that starts it fails with "Text file busy" - so it must be put there again, as a new file.
# (1.69.293) ONE `find` reads where every fd of every process points (a loop in C: a few milliseconds for ten thousand open files); only the few fds that point at the core get a look at their flags (one writer = one process, counted once).
# The loop of 1.69.263 started a `readlink` for EVERY open fd on the server: about 8,500 fds on a busy Iran server took 46 s, longer than the 30 s of this probe, so every build on that server failed with "timeout after 20s".
W=0; L=''; for fd in $(find /proc/[0-9]*/fd -lname '@BIN@' 2>/dev/null); do p=${fd%/fd/*}; [ "$p" = "$L" ] && continue; fl=$(awk '/^flags:/ {print $2}' "$p/fdinfo/${fd##*/}" 2>/dev/null); if [ -n "$fl" ] && [ $((8#$fl & 3)) -ne 0 ]; then W=$((W+1)); L=$p; fi; done; echo "WRITERS=$W"
""", {"BIN": r"^/(usr/local/bin|opt/nikatel-xgw)/[A-Za-z0-9._-]{1,40}$"}),

    # (1.69.355, services/replace.py) what is on a server besides what the panel knows, before another machine takes its place; only reads: "KEY <type> <key> <name>" per public SSH key that opens root's login,
    # "ODD <n>" keys with options (not copied), "PORT <port> <program>" per TCP listener, "BOX <container> <image>" per running container
    # (1.69.436) every SSH identity of the machine that answers: the one the panel saved may be of another type than the one a new login shows
    "host_keys": (r"""cat /etc/ssh/ssh_host_*_key.pub 2>/dev/null | awk '{ print "host", $1, $2 }'
true""", {}),

    "replace_look": (r"""f="$HOME/.ssh/authorized_keys"; o=0
[ -f "$f" ] && { awk '$1 ~ /^ssh-(ed25519|rsa)$/ { print "KEY", $1, $2, $3 }' "$f"; o=$(grep -v '^[[:space:]]*#' "$f" | grep -v '^[[:space:]]*$' | grep -vcE '^ssh-(ed25519|rsa) '); }
echo "ODD ${o:-0}"
ss -Hltnp 2>/dev/null | awk '{ n = $4; sub(/.*:/, "", n); p = "-"; if (match($0, /\(\("[^"]+"/)) { p = substr($0, RSTART + 3, RLENGTH - 4); gsub(/[^A-Za-z0-9._-]/, "_", p) } print "PORT", n, p }' | sort -u
command -v docker >/dev/null 2>&1 && timeout 10 docker ps --format 'BOX {{.Names}} {{.Image}}' 2>/dev/null
true
""", {}),

    # what the BackPack / Paqet / Chisel builders must know about a server
    "simple_facts": (r"""echo "LISTEN=$(ss -ltnH 2>/dev/null | awk '{print $4}' | sed 's/.*://' | sort -un | tr '\n' ' ')"
echo "LISTENU=$(ss -lunH 2>/dev/null | awk '{print $5}' | sed 's/.*://' | sort -un | tr '\n' ' ')"
echo "UNITS=$(systemctl list-unit-files --no-legend 2>/dev/null | awk '{print $1}' | grep -E '^(backpack|paqet|chisel|xtun|nikatel-sink)' | tr '\n' ' ')"
echo "IPS=$(ip -4 -o addr show 2>/dev/null | awk '{print $4}' | tr '\n' ' ')"
echo "ARCH=$(uname -m)"
echo "ID=$(id -u)"
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | head -1 | grep -q "Status: active"; then echo "UFW=1"; else echo "UFW=0"; fi
if command -v python3 >/dev/null 2>&1; then echo "PY=1"; else echo "PY=0"; fi
""", {}),

    # (1.69.290) the LIGHT layered look (services/pathprobe.py): for each port, N fresh connections to HOST:PORT - the TCP connect time, then the TLS handshake with the config's SNI, nothing is sent after it (a few kilobytes in
    # all). HOST 127.0.0.1 on an Iran server = its tunnel and the node behind it, no network in between; the address of another Iran server = the way the users come. The ports run in threads; one line per port.
    "tls_probe": (r"""python3 - '@HOST@' '@PORTS@' '@SNI@' '@COUNT@' <<'__NK_PY__'
import socket, ssl, sys, threading, time
host, ports, sni, n = sys.argv[1], [int(p) for p in sys.argv[2].split()], sys.argv[3], int(sys.argv[4])
T = 4
need = int(0.75 * n + 0.999)
out = {}
def one(port):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    conn = tls = fails = 0; times = []; err = ""
    for i in range(n):
        s = None
        try:
            s = socket.create_connection((host, port), timeout=T); conn += 1
            t0 = time.time(); w = ctx.wrap_socket(s, server_hostname=sni); times.append((time.time() - t0) * 1000); tls += 1; w.close(); s = None
        except (OSError, ssl.SSLError) as e:
            fails += 1; err = err or type(e).__name__
        finally:
            if s is not None:
                s.close()
        if fails > n - need:
            break
        if i < n - 1:
            time.sleep(0.2)
    times.sort()
    out[port] = (conn, tls, int(times[len(times) // 2]) if times else 0, int(times[min(len(times) - 1, int(len(times) * 0.9))]) if times else 0, err)
th = [threading.Thread(target=one, args=(p,)) for p in ports]
[t.start() for t in th]
[t.join() for t in th]
for p in ports:
    c, t, p50, p90, e = out.get(p, (0, 0, 0, 0, "NoResult"))
    print("PORT=%d N=%d CONN=%d TLS=%d P50=%d P90=%d ERR=%s" % (p, n, c, t, p50, p90, e))
__NK_PY__
""", {"HOST": r"^[0-9]{1,3}(\.[0-9]{1,3}){3}$", "PORTS": r"^[0-9]{1,5}( [0-9]{1,5}){0,63}$", "SNI": r"^[a-z0-9][a-z0-9.-]{0,98}$", "COUNT": r"^[0-9]{1,2}$"}),

    # the default interface, its address and the gateway's MAC (Paqet sends raw frames through it)
    "paqet_net": (r"""IF=$(ip route show default 2>/dev/null | awk '/default/ {print $5; exit}')
IP=$(ip -4 -o addr show dev "$IF" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1)
GW=$(ip route show default 2>/dev/null | awk '/default/ {print $3; exit}')
ping -c1 -W1 "$GW" >/dev/null 2>&1 || true
MAC=$(ip neigh show "$GW" 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="lladdr") print $(i+1)}' | head -1)
echo "IF=$IF"; echo "IP=$IP"; echo "GW=$GW"; echo "MAC=$MAC"
""", {}),

    # the fingerprint the Chisel server printed when it started (the client pins it); the server is the unit of the Iran server (reverse) or the -kharej unit of the foreign one (forward): the other unit is a client and prints none
    "chisel_fp": (r"""echo "FP=$(journalctl -u 'chisel-@NAME@.service' -u 'chisel-@NAME@-kharej.service' -u 'nikatel-carrier-@NAME@.service' -n 60 --no-pager 2>/dev/null | grep -o 'Fingerprint [A-Za-z0-9+/=]*' | tail -1 | cut -d' ' -f2)"
""", {"NAME": r"^[a-z0-9][a-z0-9-]{0,14}$"}),

    # latency / jitter / loss and (when SECS > 0) speed both ways through a tunnel's test door
    # (runs on the Iran server, talks to the sink on the foreign server through the tunnel)
    "probe_run": (r"""python3 - '@PORT@' '@SECS@' '@STREAMS@' '@PINGS@' '@KEY@' '@TO@' '@HOST@' '@BYTES@' '@DIR@' '@UDPN@' '@UBYTES@' <<'__NK_PY__'
import socket, threading, time, json, sys, os, select
# every block is NEW random bytes: a tunnel that compresses or de-duplicates (BackPack) must not look faster than it is for the encrypted traffic of real customers (a pool of the same blocks over and over is found again by a window of a few MB)
P = int(sys.argv[1]); SECS = float(sys.argv[2]); N = int(sys.argv[3]); PINGS = int(sys.argv[4]); KEY = sys.argv[5].encode()
TO = float(sys.argv[6]) if len(sys.argv) > 6 else 2.5
# HOST: where the sink is (empty = the test door on this server); BYTES: stop a stream after this many bytes (0 = only the time limit); DIR: d = download only, u = upload only, du = both (the default)
H = (sys.argv[7] if len(sys.argv) > 7 else "") or "127.0.0.1"
LIM = int(sys.argv[8] or 0) if len(sys.argv) > 8 else 0
DIRS = (sys.argv[9] if len(sys.argv) > 9 else "") or "du"
UDPN = int(sys.argv[10] or 0) if len(sys.argv) > 10 else 0          # UDP packets to echo through the link (0 = none): the loss of a link that drops ICMP
ULIM = int(sys.argv[11]) if len(sys.argv) > 11 and sys.argv[11] else LIM          # (1.69.282) UBYTES: stop an UPLOAD stream after this many bytes (empty = the same as BYTES): a customer downloads, the upload of a pair test can be a smaller one
def card():
    # bytes in + out of the card of the default route since boot - the wire the tunnel really uses (1.69.223); None when this machine cannot say
    try:
        for ln in open("/proc/net/route").read().splitlines()[1:]:
            f = ln.split()
            if len(f) > 7 and f[1] == "00000000" and int(f[7], 16) == 0:
                q = "/sys/class/net/" + f[0] + "/statistics/"
                return int(open(q + "rx_bytes").read()) + int(open(q + "tx_bytes").read())
    except Exception:
        pass
    return None
MOVED = []
CS = card(); TS = time.time()
out = {"port": P}
rtts = []; lost = 0
try:
    s = socket.create_connection((H, P), timeout=min(6, TO * 2 + 1))
    s.sendall(KEY + b"E")
    for i in range(PINGS):
        t = time.time()
        try:
            s.settimeout(TO)
            s.sendall(b"ping%03d" % i)
            d = s.recv(16)
            if d:
                rtts.append((time.time() - t) * 1000)
            else:
                lost += 1
        except Exception:
            lost += 1
        time.sleep(0.04)
    s.close()
except Exception as e:
    out["error"] = str(e)[:120]
if rtts:
    rtts.sort()
    avg = sum(rtts) / len(rtts)
    out["latency_ms"] = round(avg, 1)
    out["min_ms"] = round(rtts[0], 1)
    out["p95_ms"] = round(rtts[int(len(rtts) * 0.95) - 1] if len(rtts) > 1 else rtts[0], 1)
    out["jitter_ms"] = round(sum(abs(r - avg) for r in rtts) / len(rtts), 1)
out["loss_pct"] = round(lost * 100.0 / max(PINGS, 1), 1)
if UDPN > 0 and "error" not in out:
    # UDP packets at 20 ms, the echoes collected on the side: what does not come back (the packet or its echo) is lost - the way ping counts, over a path that may drop ICMP but carries UDP
    try:
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.connect((H, P)); u.setblocking(False)
        got = set(); sent = 0; t0 = time.time()
        while True:
            now = time.time()
            if sent < UDPN and now - t0 >= sent * 0.02:
                u.send(KEY + b"%05d" % sent); sent += 1
            r, _, _ = select.select([u], [], [], 0.005)
            if r:
                try:
                    d = u.recv(64)
                    if d[:len(KEY)] == KEY:
                        got.add(d[len(KEY):])
                except Exception:
                    pass
            if sent >= UDPN and now - t0 > UDPN * 0.02 + 1.2:
                break
        if got:
            out["udp_loss_pct"] = round((UDPN - len(got)) * 100.0 / UDPN, 1)
    except Exception:
        pass
LOADED = []; LOST = [0]
def loaded_pings(stop, t_begin):
    # (1.69.256) the latency UNDER LOAD: while the download streams run, one more connection to the same door sends a 7-byte echo every 0.1 s - a few hundred bytes in all, nothing is added to the volume of the test (MOVED counts the streams only).
    # The pings of the first 0.7 s (the streams are still opening) are not kept. A line that queues packets when it is full (bufferbloat) answers these slowly; one that does not, answers as it did when it was idle.
    s = None; i = 0
    while not stop.is_set():
        t = time.time(); keep = t - t_begin >= 0.7
        try:
            if s is None:
                s = socket.create_connection((H, P), timeout=min(6, TO * 2 + 1)); s.sendall(KEY + b"E")
            s.settimeout(TO); s.sendall(b"load%03d" % (i % 1000)); d = s.recv(16)
            if not d:
                raise OSError("closed")
            if keep:
                LOADED.append((time.time() - t) * 1000)
        except Exception:
            if keep:
                LOST[0] += 1
            try:
                s.close()
            except Exception:
                pass
            s = None
        i += 1; stop.wait(0.1)
    try:
        s.close()
    except Exception:
        pass
def run(mode, results, i):
    rate = 0.0; got = 0
    try:
        s = socket.create_connection((H, P), timeout=6)
        s.sendall(KEY + mode)
        t0 = time.time()
        if mode == b"D":
            n = 0; nw = 0; warm = None
            while time.time() - t0 < SECS and (not LIM or n < LIM):
                d = s.recv(1 << 20)
                if not d:
                    break
                now = time.time(); n += len(d)
                if warm is None and now - t0 >= 0.7:
                    warm = now; nw = n
            end = time.time(); got = n
            rate = (n - nw) * 8 / (end - warm) / 1e6 if (warm and end > warm) else n * 8 / max(end - t0, 0.2) / 1e6
        else:
            sent = 0
            while time.time() - t0 < SECS and (not ULIM or sent < ULIM):
                s.sendall(os.urandom(65536)); sent += 65536
            got = sent
            s.settimeout(30)
            buf = b""
            while b"\n" not in buf:
                d = s.recv(32)
                if not d:
                    break
                buf += d
            try:
                rate = float(buf[1:].strip() or 0)
            except ValueError:
                rate = 0.0
        s.close()
    except Exception:
        pass
    MOVED.append(got)
    results[i] = rate
C0 = card(); T0 = time.time()
if SECS > 0 and "error" not in out:
    for mode, key in ((b"D", "down_mbps"), (b"U", "up_mbps")):
        if (mode == b"D" and "d" not in DIRS) or (mode == b"U" and "u" not in DIRS):
            continue
        res = [0.0] * N
        th = [threading.Thread(target=run, args=(mode, res, i)) for i in range(N)]
        stop = threading.Event(); lp = None
        if mode == b"D":
            lp = threading.Thread(target=loaded_pings, args=(stop, time.time()), daemon=True); lp.start()
        [x.start() for x in th]; [x.join() for x in th]
        if lp is not None:
            stop.set(); lp.join(3)
        out[key] = round(sum(res), 1)
        out[key.replace("mbps", "streams")] = [round(x, 1) for x in res]
if len(LOADED) >= 5:
    LOADED.sort()
    out["loaded_ms"] = round(LOADED[len(LOADED) // 2], 1); out["loaded_p95_ms"] = round(LOADED[max(int(len(LOADED) * 0.95) - 1, 0)], 1)
    out["loaded_n"] = len(LOADED); out["loaded_lost_pct"] = round(LOST[0] * 100.0 / (len(LOADED) + LOST[0]), 1)
if SECS > 0 and "error" not in out and MOVED:
    # the wire (1.69.223): what crossed the card while the streams ran, and the rate it ran at just before and just after; the panel works out what the tunnel costs (overhead.wire_ratio)
    C1 = card(); T1 = time.time()
    time.sleep(1.0)
    C2 = card(); T2 = time.time()
    out["w_moved"] = sum(MOVED)
    if C0 is not None and C1 is not None:
        out["w_nic"] = C1 - C0; out["w_dur"] = round(T1 - T0, 2)
        if CS is not None and T0 - TS >= 0.8:
            out["w_pre"] = round((C0 - CS) / (T0 - TS))
        if C2 is not None:
            out["w_post"] = round((C2 - C1) / max(T2 - T1, 0.1))
print("NKPROBE " + json.dumps(out))
__NK_PY__
""", {"PORT": r"^\d{1,5}$", "SECS": r"^\d{1,2}(\.\d)?$", "STREAMS": r"^\d{1,2}$", "PINGS": r"^\d{1,3}$", "KEY": r"^[a-z0-9]{1,32}$", "TO": r"^\d{1,2}(\.\d)?$",
       "HOST": r"^(\d{1,3}(\.\d{1,3}){3})?$", "BYTES": r"^\d{0,9}$", "DIR": r"^(d|u|du)?$", "UDPN": r"^\d{0,3}$", "UBYTES": r"^\d{0,9}$"}),

    # how many packets the firewall counted on the raw port of a Paqet tunnel (the rules of its own firewall script count): PAQET_IN = packets that arrived for the port, PAQET_OUT = packets the server sent from it. Read-only.
    "paqet_count": (r"""P=@PORT@
IN=$(iptables -t raw -L PREROUTING -v -n -x 2>/dev/null | awk -v p="dpt:$P" '/nikatel-paqet/ && index($0, p) {s += $1} END {print s + 0}')
OUT=$(iptables -t raw -L OUTPUT -v -n -x 2>/dev/null | awk -v p="spt:$P" '/nikatel-paqet/ && index($0, p) {s += $1} END {print s + 0}')
echo "PAQET_IN=$IN PAQET_OUT=$OUT"
""", {"PORT": r"^\d{1,5}$"}),

    # can this server open a TCP connection to HOST:PORT (a tunnel's control port, seen from the other side)?
    "tcp_probe": (r"""if timeout 4 bash -c "exec 3<>/dev/tcp/@HOST@/@PORT@" 2>/dev/null; then echo OPEN; else echo CLOSED; fi
""", {"HOST": r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,120}$", "PORT": r"^\d{1,5}$"}),

    # services/firstpacket: a listener on PORT that answers every packet it receives and stops by itself after 40 s; its file is removed as it starts
    "first_listen": (r"""command -v python3 >/dev/null 2>&1 || { echo NOPYTHON; exit 0; }
F=/tmp/nikatel-first-@PORT@.py
cat > $F <<'PY'
import os,socket,sys,threading,time
os.remove(sys.argv[0])
s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(("0.0.0.0",int(sys.argv[1])));s.listen(30);s.settimeout(2)
def serve(c):
    c.settimeout(15)
    try:
        while c.recv(4096): c.sendall(b"ok")
    except Exception: pass
    c.close()
end=time.time()+40
while time.time()<end:
    try: c,_=s.accept()
    except socket.timeout: continue
    threading.Thread(target=serve,args=(c,),daemon=True).start()
PY
nohup timeout 45 python3 $F @PORT@ >/dev/null 2>&1 </dev/null &
for i in 1 2 3 4 5 6; do sleep 0.5; ss -ltn 2>/dev/null | grep -q ':@PORT@ ' && { echo LISTENING; exit 0; }; done
echo FAILED
""", {"PORT": r"^\d{4,5}$"}),

    # services/firstpacket: 3 connections per opening (web, TLS, random bytes), 10 exchanges each; prints how many exchanges every connection got ("x" = it did not connect)
    "first_connect": (r"""command -v python3 >/dev/null 2>&1 || { echo NOPYTHON; exit 0; }
timeout 40 python3 - <<'PY'
import os,socket,ssl,threading,time
def hello():
    i,o=ssl.MemoryBIO(),ssl.MemoryBIO();t=ssl.create_default_context().wrap_bio(i,o,server_hostname="www.microsoft.com")
    try: t.do_handshake()
    except ssl.SSLWantReadError: pass
    return o.read()
first={"web":lambda:b"GET / HTTP/1.1\\r\\nHost: www.example.com\\r\\nUser-Agent: Mozilla/5.0\\r\\nAccept: */*\\r\\n\\r\\n","tls":hello,"random":lambda:os.urandom(220)}
res={k:["x"]*3 for k in first}
def one(k,j):
    try: s=socket.create_connection(("@HOST@",@PORT@),timeout=6)
    except Exception: return
    s.settimeout(6);got=0
    try:
        for data in (first[k](),)+tuple(os.urandom(500) for _ in range(9)):
            s.sendall(data)
            if not s.recv(64): break
            got+=1;time.sleep(0.25)
    except Exception: pass
    s.close();res[k][j]=got
ts=[threading.Thread(target=one,args=(k,j)) for k in first for j in range(3)]
for t in ts: t.start();time.sleep(0.15)
for t in ts: t.join()
print("RES "+" ".join("%s=%s"%(k,",".join(map(str,v))) for k,v in res.items()))
PY
""", {"HOST": r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,120}$", "PORT": r"^\d{4,5}$"}),

    # 4 pings to a host (used from the Iran servers: is a foreign address reachable / filtered?)
    # the text of one Backhaul config file, base64 (the re-tune reads the real file, changes two lines and can put the original back). Read-only.
    "read_cfg": (r"""base64 -w0 '@PATH@'
""", {"PATH": r"^/etc/backhaul/[A-Za-z0-9._-]{1,80}\.toml$"}),

    # how far a detached install (install_btblock / install_marzban_node) is: "STATE running|ok|failed|none" and the last lines of its log or result. Read-only.
    "install_status": (r"""d=/var/lib/nikatel-install; n=@NAME@
if [ -f $d/$n.ok ]; then echo "STATE ok"; cat $d/$n.out 2>/dev/null | tail -n 3
elif [ -f $d/$n.fail ]; then echo "STATE failed"; tail -n 12 $d/$n.log 2>/dev/null
elif pgrep -f "nikatel-install/$n.sh" >/dev/null 2>&1; then echo "STATE running"; tail -n 2 $d/$n.log 2>/dev/null; tail -n 1 $d/mz-install.log 2>/dev/null
else echo "STATE none"; fi
exit 0
""", {"NAME": r"^(btblock|mznode|pgnode|osupdate|pgpanel)$"}),

    # the machine that runs a PasarGuard PANEL, before it is updated (services/pg_update.py): is the official command there, does it have a backup command, how many PasarGuard containers run, free space. Read-only.
    "pgpanel_info": (r"""if command -v pasarguard >/dev/null 2>&1; then echo "CLI yes"; else echo "CLI no"; fi
if command -v pasarguard >/dev/null 2>&1 && pasarguard help 2>&1 | grep -qw backup; then echo "BACKUP yes"; else echo "BACKUP no"; fi
if [ -d /opt/pasarguard ]; then echo "DIR /opt/pasarguard"; else echo "DIR none"; fi
echo "DOCKER $(docker ps --format '{{.Names}}' 2>/dev/null | grep -ci pasarguard)"
echo "DF $(df -P /var/lib 2>/dev/null | awk 'NR==2{print $4}')"
N=$(docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | awk '$2 ~ /pasarguard\/panel/ {print $1; exit}')
echo "CONTAINER ${N:-none}"
if [ -n "$N" ]; then
  echo "REF $(docker inspect --format '{{.Config.Image}}' "$N" 2>/dev/null | head -1)"
  echo "ID $(docker inspect --format '{{.Image}}' "$N" 2>/dev/null | head -1)"
  P=$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project" }}' "$N" 2>/dev/null | head -1); W=$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' "$N" 2>/dev/null | head -1)
  echo "SERVICE $(docker inspect --format '{{ index .Config.Labels "com.docker.compose.service" }}' "$N" 2>/dev/null | head -1)"
  echo "PROJECT $P"; echo "WDIR $W"
  echo "VERSION $(docker exec "$N" sh -c 'cat /code/app/version.py /code/app/__init__.py 2>/dev/null' 2>/dev/null | sed -n 's/^__version__ *= *"\([^"]*\)".*/\1/p' | head -n 1)"
  if docker ps --filter "label=com.docker.compose.project=$P" --format '{{.Image}}' 2>/dev/null | grep -q '^postgres'; then echo "DB postgres"; elif [ -f /var/lib/pasarguard/db.sqlite3 ]; then echo "DB sqlite"; else echo "DB unknown"; fi
  echo "OVERRIDES $( { grep -c ':/code/' "$W/docker-compose.override.yml" 2>/dev/null || true; } )"
fi
exit 0
""", {}),

    # where a PasarGuard PANEL update stands after a restart of the Doctor's panel cut it (services/pg_auto.py `_panel_after_cut`): the image of the note that pgpanel_keep wrote, the image that runs now, and whether a
    # compose pull / up of the cut run is still going on on this server (the script of the cut run keeps running by itself). Read-only.
    "pgpanel_state": (r"""F=/var/lib/nikatel-install/pgpanel-prev/note.txt
echo "NOTE_ID $(sed -n 's/^ID=//p' "$F" 2>/dev/null | head -1)"
if [ -f "$F" ]; then echo "NOTE_AGE $(( ( $(date +%s) - $(stat -c %Y "$F") ) / 60 ))"; else echo "NOTE_AGE -1"; fi
N=$(docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | awk '$2 ~ /pasarguard\/panel/ {print $1; exit}')
echo "CONTAINER ${N:-none}"
[ -n "$N" ] && echo "CUR_ID $(docker inspect --format '{{.Image}}' "$N" 2>/dev/null | head -1)"
if ps -eo args 2>/dev/null | grep -E 'docker[ -]compose.* (pull|up)( |$)' | grep -v grep | grep -q .; then echo BUSY; else echo IDLE; fi
exit 0
""", {}),

    # the machine that runs a PasarGuard NODE, before it is updated (services/pg_safe.py): is the official command there, is docker, does the node container run, its image, where its compose file is, free space. Read-only.
    "pgnode_info": (r"""if command -v pg-node >/dev/null 2>&1; then echo "CLI yes"; else echo "CLI no"; fi
if command -v docker >/dev/null 2>&1; then echo "DOCKER yes"; else echo "DOCKER no"; fi
N=$(docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | awk '$2 ~ /pasarguard\/node/ {print $1; exit}'); N=${N:-node}
echo "RUNNING $(docker ps --format '{{.Names}}' 2>/dev/null | grep -cx "$N")"
echo "REF $(docker inspect --format '{{.Config.Image}}' "$N" 2>/dev/null | head -1)"
echo "ID $(docker inspect --format '{{.Image}}' "$N" 2>/dev/null | head -1)"
echo "DIR $(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' "$N" 2>/dev/null | head -1)"
echo "DF $(df -P /var/lib 2>/dev/null | awk 'NR==2{print $4}')"
exit 0
""", {}),

    # the PUBLIC certificate of a PasarGuard node (never a key): the operator pastes it into the PasarGuard panel. Read-only.
    "pgnode_cert": (r"""for f in $(find / -xdev -maxdepth 6 -type f \( -path '*pg-node*' -o -path '*pasarguard*' \) \( -name '*cert*' -o -name '*.crt' -o -name '*.pem' \) ! -iname '*key*' 2>/dev/null | head -20); do
  if grep -q 'BEGIN CERTIFICATE' "$f" 2>/dev/null && ! grep -q 'PRIVATE KEY' "$f" 2>/dev/null; then cat "$f"; exit 0; fi
done
echo NO_CERT
""", {}),

    # read-only: who listens on the ports 62000-62300 (where a PasarGuard node lives) - "62050 users:(("python",pid=1004,fd=6))" - so the plan can say a port is taken, and pick a free pair, BEFORE anything is installed
    "ports_busy": (r"""ss -ltnpH 2>/dev/null | awk '{n=split($4,a,":"); p=a[n]+0; if (p>=62000 && p<=62300) print p" "$6}' | sort -un | head -60; true
""", {}),
    # read-only: is a PasarGuard node container running on this server? (a certificate alone is not an install: a failed install leaves one behind)
    "pgnode_running": (r"""docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | grep -i -E 'pasarguard|pg-node' | head -n 3; true
""", {}),
    "ping_host": (r"""ping -c 4 -W 2 -i 0.4 '@HOST@' 2>&1 | grep -E 'packets transmitted|rtt'; true
""", {"HOST": r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,120}$"}),

    # (1.69.338) asked of a foreign server that may become the MIDDLE of a chained tunnel (services/ways.py), read-only: does HOST take a TCP handshake on each of the ports from here, and in how many ms
    # (the best of three; a few ms of the shell are in it). "ASK <port> ok=<0|1> ms=<n|-1>".
    "onward_ask": (r"""h='@HOST@'
for p in @PORTS@; do b=-1
  for i in 1 2 3; do s=$(date +%s%N)
    if timeout 4 bash -c "exec 3<>/dev/tcp/$h/$p" 2>/dev/null; then e=$(( ($(date +%s%N) - s) / 1000000 )); if [ "$b" -lt 0 ] || [ "$e" -lt "$b" ]; then b=$e; fi; else break; fi
  done
  if [ "$b" -ge 0 ]; then echo "ASK $p ok=1 ms=$b"; else echo "ASK $p ok=0 ms=-1"; fi
done
""", {"HOST": _IPV4, "PORTS": _PORTS}),

    # (1.69.337) the onward ports of a middle server (services/onward.py), read-only: per port "ONWARD <port> active=<0|1> target=<address:port|-> reach=<0|1> conns=<n>" - is its socket unit
    # there, where does its service point, does that address answer on the port (one TCP handshake from here), how many connections ride it now.
    "onward_look": (r"""for p in @PORTS@; do u="nikatel-onward-$p"; a=0; systemctl is-active --quiet "$u.socket" && a=1
tg=$(sed -n 's/^ExecStart=.* \([0-9.]*:[0-9]*\)$/\1/p' "/etc/systemd/system/$u.service" 2>/dev/null | head -n 1)
r=0; if [ -n "$tg" ] && timeout 4 bash -c "exec 3<>/dev/tcp/${tg%:*}/${tg##*:}" 2>/dev/null; then r=1; fi
c=$(ss -Htn state established "( sport = :$p )" 2>/dev/null | wc -l)
echo "ONWARD $p active=$a target=${tg:--} reach=$r conns=$c"; done
""", {"PORTS": _PORTS}),

    # packet loss from this server to several hosts at once (20 pings each, in parallel): "LOSS host sent received avg_ms". Read-only.
    "loss_many": (r"""for h in @HOSTS@; do ( o=$(ping -c 20 -i 0.2 -W 1 -q "$h" 2>&1); t=$(echo "$o" | sed -n 's/^\([0-9]*\) packets transmitted, \([0-9]*\) received.*/\1 \2/p'); a=$(echo "$o" | awk -F/ '/^rtt/{print $5}'); echo "LOSS $h ${t:-20 0} ${a:--}" ) & done; wait
""", {"HOSTS": r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,120}( [A-Za-z0-9][A-Za-z0-9.\-]{0,120}){0,11}$"}),

    # one side of a tunnel: unit states, the GRE interface, its counters, a ping to the other end,
    # and the forwarded ports (only on the Iran side, where users connect)
    # QUICK=1 (the sentinel, a unit or the card shows a fault): the units and the card only, a second. Otherwise the request through the first forwarded port runs WHILE the pings run, and a peer that answers
    # none of three quick pings is silent - the other seventeen are not waited for: a link that does not answer costs ~4 s here, it cost ~9.
    "tunnel_side": (r"""for u in @UNITS@; do echo "UNIT $u $(systemctl is-active "$u" 2>/dev/null || echo unknown)"; done
if [ -n "@IFACE@" ]; then
  echo "IFACE @IFACE@ $(ip -o link show '@IFACE@' 2>/dev/null | grep -o 'state [A-Z]*' | head -1 | cut -d' ' -f2) $(cat /sys/class/net/@IFACE@/statistics/rx_bytes /sys/class/net/@IFACE@/statistics/tx_bytes 2>/dev/null | tr '\n' ' ')"
  # a WireGuard link: how long ago the last handshake was (seconds; "never" = none yet) - a link whose handshake is old has no session, whatever the units say
  if ip -d link show '@IFACE@' 2>/dev/null | grep -q wireguard; then H=$(wg show '@IFACE@' latest-handshakes 2>/dev/null | awk '{print $2}' | head -1); if [ -n "$H" ]; then if [ "$H" -gt 0 ]; then echo "WGHS $(( $(date +%s) - H ))"; else echo "WGHS never"; fi; fi; fi
fi
if [ "@QUICK@" = 1 ]; then echo "NOW $(date +%s)"; exit 0; fi
# end to end: one request through the first forwarded port (Iran side only); any HTTP answer proves the data path, 000 = nothing came back
set -- @PORTS@; if [ -n "$1" ]; then ( C=$(curl -s -m 4 -o /dev/null -w '%{http_code} %{time_total}' http://127.0.0.1:$1/ 2>/dev/null); echo "DATA $1 ${C:-000 0}" ) & fi
if [ -n "@PEER@" ]; then
  P=$(ping -c 3 -i 0.2 -W 1 -q '@PEER@' 2>/dev/null)
  case "$P" in *" 0 received"*|*" 0 packets received"*) ;; *) P=$(ping -c 20 -i 0.2 -W 1 -q '@PEER@' 2>/dev/null) ;; esac
  echo "PEER @PEER@ $(echo "$P" | awk -F/ '/^rtt/{print $5}') $(echo "$P" | grep -o '[0-9]*% packet loss' | cut -d% -f1)"
fi
for p in @PORTS@; do echo "LISTEN $p $(ss -ltnH 2>/dev/null | grep -c ":$p ")"; done
# (1.69.256) what the TCP connections of this tunnel say about the path, from `ss -ti` - a READ, no traffic at all: the connections that are open to the peer of the tunnel (Iran side only; the peer is the other end of the link or the foreign
# server's address). "TCPI <connections> <segments sent again> <segments sent> <mean rtt ms> <max rtt ms>"; nothing is printed when there is no such connection or `ss` cannot say.
if [ -n "@PEER@" ] && command -v ss >/dev/null 2>&1; then timeout 3 ss -tinH state established dst '@PEER@' 2>/dev/null | awk '/rtt:/ { n++; for (i = 1; i <= NF; i++) { if ($i ~ /^rtt:/) { split(substr($i, 5), a, "/"); r += a[1]; if (a[1] + 0 > m) m = a[1] + 0 } else if ($i ~ /^segs_out:/) s += substr($i, 10); else if ($i ~ /^retrans:/) { split(substr($i, 9), b, "/"); t += b[2] } } } END { if (n > 0) printf "TCPI %d %d %d %.1f %.1f\n", n, t, s, r / n, m }'; fi
# the FOREIGN side, the ports the tunnel delivers to: does anything LISTEN on each (TCP or UDP)? "TLISTEN <port> <1|0>". One `ss` for all of them; nothing is printed when `ss` is missing or says nothing (a server always listens on SSH), so a tool that is not there never reads as "no service".
if [ -n "@TARGETS@" ] && command -v ss >/dev/null 2>&1; then ss -ltunH 2>/dev/null | awk -v ports='@TARGETS@' 'BEGIN{n=split(ports,a," "); for(i=1;i<=n;i++) want[a[i]]=1} {c++; m=split($(NF-1),x,":"); p=x[m]; if (p in want) l[p]=1} END{if (c>0) for(i=1;i<=n;i++) print "TLISTEN", a[i], ((a[i] in l) ? 1 : 0)}'; fi
wait
echo "NOW $(date +%s)"
""", {"UNITS": _UNITS, "IFACE": r"^([A-Za-z0-9][A-Za-z0-9._-]{0,14})?$", "PEER": r"^(\d{1,3}(\.\d{1,3}){3})?$", "PORTS": _PORTS, "TARGETS": _PORTS, "QUICK": r"^[01]?$"}),

    # the sentinel (services/sentinel.py), every 5 s, ONE command per server for ALL its tunnels: the state of every unit, of every GRE card and three quick pings of every GRE peer, in parallel (about two seconds when a
    # peer is silent). "UNIT <name> <state>", "IFACE <card> <state>" (the state is empty when there is no such card), "PEER <ip> <loss %>", "NOW <seconds>". Read-only.
    "sentinel": (r"""for u in @UNITS@; do echo "UNIT $u $(systemctl is-active "$u" 2>/dev/null || echo unknown)"; done
for i in @IFACES@; do echo "IFACE $i $(ip -o link show "$i" 2>/dev/null | grep -o 'state [A-Z]*' | head -1 | cut -d' ' -f2)"; done
for h in @PEERS@; do ( o=$(ping -c 3 -i 0.2 -W 1 -q "$h" 2>/dev/null); l=$(echo "$o" | grep -o '[0-9]*% packet loss' | cut -d% -f1); echo "PEER $h ${l:-100}" ) & done; wait
echo "NOW $(date +%s)"
""", {"UNITS": _UNITS, "IFACES": r"^([A-Za-z0-9][A-Za-z0-9._-]{0,14}( [A-Za-z0-9][A-Za-z0-9._-]{0,14}){0,59})?$", "PEERS": r"^(\d{1,3}(\.\d{1,3}){3}( \d{1,3}(\.\d{1,3}){3}){0,59})?$"}),

    # the TCP of the tunnels (services/freesignals.py), read-only (1.69.281): for every far end asked, "S <far end> <local port> <peer port> <bytes sent> <bytes sent again> <rtt ms or ->" of the sockets that have sent data - the counters
    # the kernel keeps per socket (`ss -tin`: bytes_sent, bytes_retrans, rtt) - at most KEEP sockets of one far end. Nothing is sent, nothing is changed.
    "tcp_health": (r"""for h in @PEERS@; do ss -tin dst "$h" 2>/dev/null | awk -v h="$h" -v keep=@KEEP@ '
  /^ESTAB/ { n = split($4, a, ":"); lp = a[n]; m = split($5, b, ":"); pp = b[m]; next }
  /bytes_sent:/ && lp != "" {
    sent = 0; retr = 0; rtt = "-"
    for (i = 1; i <= NF; i++) {
      if ($i ~ /^bytes_sent:/) { split($i, x, ":"); sent = x[2] }
      else if ($i ~ /^bytes_retrans:/) { split($i, x, ":"); retr = x[2] }
      else if ($i ~ /^rtt:/) { split($i, x, ":"); split(x[2], y, "/"); rtt = y[1] }
    }
    c++; if (c <= keep) print "S", h, lp, pp, sent, retr, rtt
    lp = ""
  }'; done
echo "NOW $(date +%s)"
""", {"PEERS": r"^\d{1,3}(\.\d{1,3}){3}( \d{1,3}(\.\d{1,3}){3}){0,59}$", "KEEP": r"^\d{1,4}$"}),

    # the WARM STANDBY (services/standby.py), read-only: the redirects of the users' ports that stand on this server - "STANDBY <standby name> <tcp|udp> <users' port> <shifted port>" for every NAT rule tagged
    # "nikatel-standby-<name>". The panel compares it with what it believes (a rule nobody asked for is taken off, a handover whose rules are gone is put again).
    "standby_list": (r"""iptables -t nat -S PREROUTING 2>/dev/null | awk '/nikatel-standby-/ { n = ""; p = ""; d = ""; s = ""; for (i = 1; i <= NF; i++) { if ($i == "-p") p = $(i + 1); if ($i == "--dport") d = $(i + 1); if ($i == "--to-ports") s = $(i + 1); if ($i == "--comment") { n = $(i + 1); gsub(/"/, "", n); sub(/^nikatel-standby-/, "", n) } } if (n != "" && p != "" && d != "" && s != "") print "STANDBY", n, p, d, s }'
echo "NOW $(date +%s)"
""", {}),

    # the LANES (services/lanes.py), read-only: "LANE <standby name> <tcp|udp> <users' port> <shifted port> <share> <shadowed>" for every statistic redirect tagged "nikatel-lane-<name>" (`share`: the kernel's
    # number, 0.39999999991 for 40 %; `shadowed`: parked RETURN rules of a standby's way back that stand ABOVE it for the same port - they make it dead until they are taken off) and "PARKED <name> <proto> <users' port>"
    # for a lane that was ended the careful way (a RETURN is all that is left of it).
    "lane_list": (r"""iptables -t nat -S PREROUTING 2>/dev/null | awk '/^-A PREROUTING / { p = ""; d = ""; c = ""; j = ""; to = ""; pr = ""; for (i = 1; i <= NF; i++) { if ($i == "-p") p = $(i + 1); if ($i == "--dport") d = $(i + 1); if ($i == "--comment") { c = $(i + 1); gsub(/"/, "", c) } if ($i == "-j") j = $(i + 1); if ($i == "--to-ports") to = $(i + 1); if ($i == "--probability") pr = $(i + 1) }
  key = p " " d
  if (c ~ /^nikatel-lane-/) { name = c; sub(/^nikatel-lane-/, "", name); if (j == "REDIRECT" && to != "" && d != "" && pr != "") print "LANE", name, p, d, to, pr, sh[key] + 0; else if (j == "RETURN" && d != "") print "PARKED", name, p, d }
  else if (c ~ /^nikatel-standby-/ && j == "RETURN") sh[key]++ }'
echo "NOW $(date +%s)"
""", {}),

    # the WEATHER of a route (services/weather.py), read-only: from the Iran server, five pings and three TCP handshakes to the foreign server - does ICMP pass, does TCP pass - "REACH icmp <came back>/5 tcp <ok>/3".
    "reach_probe": (r"""h='@HOST@'; p='@PORT@'
pi=$(ping -c 5 -i 0.3 -W 1 -q "$h" 2>/dev/null | grep -o '[0-9]* received' | cut -d' ' -f1); pi=${pi:-0}
pt=0; for i in 1 2 3; do timeout 3 bash -c "exec 3<>/dev/tcp/$h/$p" 2>/dev/null && pt=$((pt+1)); done
echo "REACH icmp $pi/5 tcp $pt/3"
""", {"HOST": r"^\d{1,3}(\.\d{1,3}){3}$", "PORT": r"^\d{1,5}$"}),

    # the STALL LOOK of the Trident (services/trident.py `_stall_look`, 1.69.226), read-only, on the Iran server itself: for each given port - the users' port of the tunnel and the shifted ports of its strands
    # (+20000, +30000, +40000) - N small HTTP GETs to 127.0.0.1:<port>, one after another, 0.1 s apart, 6 s each at most (the ports are asked at the same time). A request made ON the server never passes the Trident's
    # NAT chain (it stands in PREROUTING), so every port measures its own strand alone - the 10 s check of a strand sees its delay and loss, not a connection that hangs for 3 - 7 s (the owner, 2026-11-05: "پرش").
    # One line per port: "STRAND <port> n=<requests> ok=<answered> stalls=<answers that took over 1.5 s, a timeout counted> p95=<s> max=<s> kb=<KB received>". The services behind the ports answer a plain GET with
    # a short refusal: under 20 KB moved in all. Nothing is installed, nothing changes on the server.
    "strand_probe": (r"""n='@N@'
for p in @PORTS@; do ( i=0; while [ "$i" -lt "$n" ]; do i=$((i+1)); r=$(curl -s -o /dev/null -m 6 --connect-timeout 6 -w '%{time_total} %{http_code} %{size_download}' "http://127.0.0.1:$p/" 2>/dev/null); [ -n "$r" ] || r="6.0 000 0"; echo "$r"; sleep 0.1; done | sort -n | awk -v p="$p" 'BEGIN { ok = 0; st = 0; b = 0 } { t[NR] = $1 + 0; if ($2 != "000") ok++; if ($1 + 0 > 1.5) st++; b += $3 } END { i = int(NR * 0.95); if (i < 1) i = 1; printf "STRAND %s n=%d ok=%d stalls=%d p95=%.3f max=%.3f kb=%.1f\n", p, NR, ok, st, t[i] + 0, t[NR] + 0, b / 1024 }' ) < /dev/null & done; wait
""", {"PORTS": r"^\d{1,5}( \d{1,5}){0,7}$", "N": r"^[1-9][0-9]?$"}),

    # the TRIDENT (services/trident.py), read-only: "TRULE <name> <tcp|udp> <users' port> <shifted port> <probability>" for every redirect inside a trident chain (a chain NKTR_*, rules tagged "nikatel-trident-<name>"; the
    # probability is the kernel's number, 0.29999999981 for 30 %, and "1" for a rule with no statistic match: everything that reaches it goes there) and "TJUMP <name> <proto> <users' port> <chain> <shadowed>" for every jump to
    # such a chain from PREROUTING (`shadowed`: terminating rules of anybody else - a handover, a lane, a DNAT - that stand ABOVE the jump for the same port: they take the first packet before the trident sees it).
    "trident_list": (r"""iptables -t nat -S 2>/dev/null | awk '/^-A / { ch = $2; p = ""; d = ""; c = ""; j = ""; to = ""; pr = ""; for (i = 1; i <= NF; i++) { if ($i == "-p") p = $(i + 1); if ($i == "--dport") d = $(i + 1); if ($i == "--comment") { c = $(i + 1); gsub(/"/, "", c) } if ($i == "-j") j = $(i + 1); if ($i == "--to-ports") to = $(i + 1); if ($i == "--probability") pr = $(i + 1) }
  key = p " " d
  if (c ~ /^nikatel-trident-/) { name = c; sub(/^nikatel-trident-/, "", name)
    if (ch == "PREROUTING" && j ~ /^NKTR_/ && d != "") print "TJUMP", name, p, d, j, sh[key] + 0
    else if (ch ~ /^NKTR_/ && j == "REDIRECT" && to != "" && d != "") print "TRULE", name, p, d, to, (pr == "" ? "1" : pr) }
  else if (ch == "PREROUTING" && d != "" && (j == "REDIRECT" || j == "RETURN" || j == "DNAT" || j == "ACCEPT")) sh[key]++ }'
echo "NOW $(date +%s)"
""", {}),

    # read-only: the byte counters of some network cards, the byte counters of the TCP connections of some tunnels, and the uptime, in one go - the live numbers of the tunnels (services/livebw.py):
    #   "IF <card> <rx_bytes> <tx_bytes>" for every card that exists;
    #   "SOCK <spec> <local> <remote> <bytes_acked> <bytes_received>" for every established connection of a tunnel that has no card of its own (a reverse proxy: BackPack, Chisel): spec "s8072" = the connections that
    #   came IN on port 8072 (the foreign server dials the Iran server), "d443@203.0.113.9" = the connections the Iran server opened to that address and port (forward tunnels), "u80,443" = the USERS' connections
    #   to the forwarded ports 80 and 443 of the Iran server (Paqet, BackPack over UDP: nothing else of them is a TCP connection) - the kernel's own socket counters (ss);
    #   "UP <seconds>". The uptime is the clock of the rate: it does not move with the time the ssh answer takes.
    "iface_counters": (r"""for i in @IFACES@; do [ -r /sys/class/net/$i/statistics/rx_bytes ] && echo "IF $i $(cat /sys/class/net/$i/statistics/rx_bytes) $(cat /sys/class/net/$i/statistics/tx_bytes)"; done
for sp in @SOCKS@; do
  case "$sp" in
    s*) f="( sport = :${sp#s} )" ;;
    u*) f="("; o=""; for p in $(echo "${sp#u}" | tr ',' ' '); do f="$f $o sport = :$p"; o="or"; done; f="$f )" ;;
    *) p=${sp#d}; f="( dport = :${p%@*} and dst ${p#*@} )" ;;
  esac
  ss -tniH "$f" 2>/dev/null | awk -v sp="$sp" '/^ESTAB/ { loc = $4; rem = $5; next } /bytes_/ { a = ""; r = ""; for (i = 1; i <= NF; i++) { if ($i ~ /^bytes_acked:/) { split($i, x, ":"); a = x[2] } if ($i ~ /^bytes_received:/) { split($i, x, ":"); r = x[2] } } if (loc != "" && a != "" && r != "") print "SOCK " sp " " loc " " rem " " a " " r; loc = "" }'
done
echo "UP $(cut -d' ' -f1 /proc/uptime)"
""", {"IFACES": r"^([A-Za-z0-9][A-Za-z0-9._-]{0,14}( [A-Za-z0-9][A-Za-z0-9._-]{0,14}){0,39})?$",
      "SOCKS": r"^((s\d{1,5}|d\d{1,5}@\d{1,3}(\.\d{1,3}){3}|u\d{1,5}(,\d{1,5}){0,15})( (s\d{1,5}|d\d{1,5}@\d{1,3}(\.\d{1,3}){3}|u\d{1,5}(,\d{1,5}){0,15})){0,39})?$"}),
    # read-only: the WIRE METER (services/wiremeter.py, 1.69.266): exactly `iface_counters` (the same cards and connections, the same names and limits), and after each card line its packet counters
    # "PK <card> <rx_packets> <tx_packets>": the header a link adds is paid per packet. One light command per Iran server, a few times every ten minutes.
    "wire_counters": (r"""for i in @IFACES@; do [ -r /sys/class/net/$i/statistics/rx_bytes ] && echo "IF $i $(cat /sys/class/net/$i/statistics/rx_bytes) $(cat /sys/class/net/$i/statistics/tx_bytes)" && echo "PK $i $(cat /sys/class/net/$i/statistics/rx_packets) $(cat /sys/class/net/$i/statistics/tx_packets)"; done
for sp in @SOCKS@; do
  case "$sp" in
    s*) f="( sport = :${sp#s} )" ;;
    u*) f="("; o=""; for p in $(echo "${sp#u}" | tr ',' ' '); do f="$f $o sport = :$p"; o="or"; done; f="$f )" ;;
    *) p=${sp#d}; f="( dport = :${p%@*} and dst ${p#*@} )" ;;
  esac
  ss -tniH "$f" 2>/dev/null | awk -v sp="$sp" '/^ESTAB/ { loc = $4; rem = $5; next } /bytes_/ { a = ""; r = ""; for (i = 1; i <= NF; i++) { if ($i ~ /^bytes_acked:/) { split($i, x, ":"); a = x[2] } if ($i ~ /^bytes_received:/) { split($i, x, ":"); r = x[2] } } if (loc != "" && a != "" && r != "") print "SOCK " sp " " loc " " rem " " a " " r; loc = "" }'
done
echo "UP $(cut -d' ' -f1 /proc/uptime)"
""", {"IFACES": r"^([A-Za-z0-9][A-Za-z0-9._-]{0,14}( [A-Za-z0-9][A-Za-z0-9._-]{0,14}){0,39})?$",
      "SOCKS": r"^((s\d{1,5}|d\d{1,5}@\d{1,3}(\.\d{1,3}){3}|u\d{1,5}(,\d{1,5}){0,15})( (s\d{1,5}|d\d{1,5}@\d{1,3}(\.\d{1,3}){3}|u\d{1,5}(,\d{1,5}){0,15})){0,39})?$"}),

    # read-only: the byte counters of ONE network card and the uptime - the Live window (services/livebw.py `sample`), asked once a second while the window is open. IFACE "auto" = the card of the default route
    # (the one nload shows). "IF <card> <rx_bytes> <tx_bytes>" (nothing when the card does not exist), "UP <seconds>" (the clock of the rate).
    "live_sample": (r"""i=@IFACE@
if [ "$i" = auto ]; then i=$(ip -o route get 1.1.1.1 2>/dev/null | awk '{ for (k = 1; k <= NF; k++) if ($k == "dev") { print $(k + 1); exit } }'); fi
if [ -n "$i" ] && [ -r "/sys/class/net/$i/statistics/rx_bytes" ]; then echo "IF $i $(cat /sys/class/net/$i/statistics/rx_bytes) $(cat /sys/class/net/$i/statistics/tx_bytes)"; fi
echo "UP $(cut -d' ' -f1 /proc/uptime)"
""", {"IFACE": r"^(auto|[A-Za-z0-9][A-Za-z0-9._-]{0,14})$"}),
    # the users' path, looked at from another Iran server: one HTTP request to host:port (several at once, in parallel) - http first,
    # then https without verification for TLS ports. "REACH host port <http code> <seconds>": any code but 000 proves the port answers from Iran.
    "reach_many": (r"""i=0; for hp in @TARGETS@; do i=$((i+1)); [ $((i % 6)) -eq 0 ] && wait; ( h=${hp%:*}; p=${hp##*:}; r=$(curl -s -o /dev/null -m 6 --connect-timeout 4 -w '%{http_code} %{time_total}' "http://$h:$p/" 2>/dev/null); c=${r%% *}; if [ -z "$r" ] || [ "$c" = "000" ]; then r=$(curl -sk -o /dev/null -m 6 --connect-timeout 4 -w '%{http_code} %{time_total}' "https://$h:$p/" 2>/dev/null); fi; [ -n "$r" ] || r="000 0"; echo "REACH $h $p $r" ) & done; wait
""", {"TARGETS": r"^[A-Za-z0-9.\-]{1,253}:\d{1,5}( [A-Za-z0-9.\-]{1,253}:\d{1,5}){0,80}$"}),

    # a "ping" made of TCP handshakes, for a route that drops ICMP (the owner, 2026-10-17: a working tunnel showed "no ping"): ten connections to host:port, one every 0.1 s, each waits at most 1 s; one that needs more than
    # 800 ms counts as lost (the kernel repeats a lost SYN after 1 s, so a handshake that slow lost a packet). "TPING host:port <sent> <answered> <average ms of the answered>". Only connects, sends nothing.
    "tcp_ping": (r"""h=@HOST@; p=@PORT@; d=$(mktemp -d)
base=1000; for i in 1 2 3; do s=$(date +%s%N); timeout 1 bash -c "echo > /dev/tcp/127.0.0.1/9" 2>/dev/null; e=$(date +%s%N); v=$(( (e - s) / 1000000 )); [ "$v" -lt "$base" ] && base=$v; done
for i in 1 2 3 4 5 6 7 8 9 10; do ( s=$(date +%s%N); if timeout 1 bash -c "echo > /dev/tcp/$h/$p" 2>/dev/null; then e=$(date +%s%N); echo $(( (e - s) / 1000000 )) > "$d/$i"; fi ) & sleep 0.1; done; wait
ok=0; sum=0
for f in "$d"/*; do [ -f "$f" ] || continue; v=$(cat "$f"); if [ "$v" -lt 800 ]; then ok=$((ok + 1)); sum=$((sum + v)); fi; done
avg=0; [ "$ok" -gt 0 ] && avg=$(( sum / ok - base )); [ "$avg" -lt 0 ] && avg=0
echo "TPING $h:$p 10 $ok $avg"
rm -rf "$d"
""", {"HOST": r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,120}$", "PORT": r"^\d{1,5}$"}),

    # is the OTHER end of a tunnel there, seen from this (foreign) server, read-only (services/vantage.py): "PEER_EST <TCP connections to the peer that were HEARD FROM in the last 90 s>" (an ESTABLISHED line alone proves nothing: a connection stays established for hours after its far end died - 2026-10-31, a Chisel connection with 157 KB unacknowledged still showed) and, when an L3 link or a GRE link and the inner address of the
    # peer are given, "PEER_PING <answered>/3" over that link. The way the panel learns that an Iran server is on while its own host is cut from it (in a cut abroad -> Iran only the spoof link still answers).
    "peer_alive": (r"""p='@PEER@'; i='@IFACE@'; a='@INNER@'
n=$(ss -Htni state established dst "$p" 2>/dev/null | awk '{ for (k = 1; k <= NF; k++) if ($k ~ /^lastrcv:/) { split($k, a, ":"); if (a[2] + 0 < 90000) c++ } } END { print c + 0 }'); echo "PEER_EST ${n:-0}"
if [ -n "$i" ] && [ -n "$a" ]; then r=$(ping -c 3 -i 0.3 -W 1 -I "$i" -q "$a" 2>/dev/null | grep -o '[0-9]* received' | cut -d' ' -f1); echo "PEER_PING ${r:-0}/3"; fi
""", {"PEER": r"^\d{1,3}(\.\d{1,3}){3}$", "IFACE": r"^[A-Za-z0-9_.\-]{0,15}$", "INNER": r"^(\d{1,3}(\.\d{1,3}){3})?$"}),

    # can this server open a TCP connection to host:port (several at once): "REACH host:port 1|0 <connect ms>". Only connects, sends nothing.
    "tcp_reach": (r"""for hp in @TARGETS@; do h=${hp%:*}; p=${hp##*:}; ( s=$(date +%s%N); if timeout 4 bash -c "echo > /dev/tcp/$h/$p" 2>/dev/null; then e=$(date +%s%N); echo "REACH $hp 1 $(( (e - s) / 1000000 ))"; else echo "REACH $hp 0 0"; fi ) & done; wait
""", {"TARGETS": r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,100}:\d{1,5}( [A-Za-z0-9][A-Za-z0-9.\-]{0,100}:\d{1,5}){0,39}$"}),
    # SPOOF TEST, the receiving end (read-only: it only LISTENS): the ICMP echo requests of the test (a size no other ping has: 115 bytes in all) that reach this server in the next SECS seconds, one line each with the source
    # they came from: "PKT <source address>". "NOTCPDUMP" when tcpdump is not installed here. The sending end is the action spoof_send.
    "spoof_listen": (r"""command -v tcpdump >/dev/null 2>&1 || { echo NOTCPDUMP; exit 0; }
echo LISTENING
timeout @SECS@ tcpdump -n -l -i any -c 200 'icmp and icmp[icmptype] == icmp-echo and ip[2:2] == 115' 2>/dev/null | awk '{ for (i = 1; i <= NF; i++) if ($i == "IP") { print "PKT " $(i + 1); break } }'
echo DONE
""", {"SECS": r"^\d{1,2}$"}),

    # does a TLS handshake with this server name (SNI) get an answer, and does one with a neutral name: tells a filtered name from a filtered address
    "tls_sni": (r"""ip=$(getent ahostsv4 '@HOST@' | head -1 | cut -d" " -f1)
c() { timeout 7 openssl s_client -connect "$ip:@PORT@" -servername "$1" </dev/null 2>/dev/null | grep -c 'BEGIN CERTIFICATE'; }
echo "SNI $ip own=$(c '@HOST@') control=$(c example.com)"
""", {"HOST": r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,100}$", "PORT": r"^\d{1,5}$"}),

    # (1.69.419, services/directlook.py) a download THROUGH the REALITY port of a foreign server, as the user of a direct config makes it: the cover site's own file, asked with the cover's name at the
    # server's address (a REALITY inbound hands a visitor it does not know to its cover site). One target after the other: "PULL ip:port <http code> <bytes> <seconds to the first byte> <seconds in all>".
    # Read-only: nothing is kept, nothing is installed.
    "direct_pull": (r'''for t in @TARGETS@; do r=$(curl -s -o /dev/null -m @SECS@ --connect-to '@SNI@:443:'"$t" -w '%{http_code} %{size_download} %{time_starttransfer} %{time_total}' 'https://@SNI@@PATH@' 2>/dev/null); echo "PULL $t ${r:-000 0 0 0}"; done
''', {"TARGETS": r"^\d{1,3}(\.\d{1,3}){3}:\d{1,5}( \d{1,3}(\.\d{1,3}){3}:\d{1,5}){0,39}$", "SNI": r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,100}$", "PATH": r"^/[A-Za-z0-9@._/\-]{1,200}$", "SECS": r"^\d{1,2}$"}),

    # is the server there at all, and what is it
    "ping": (r"""echo "HOST=$(hostname) $(uname -sr)" """, {}),

    # the L2TP product (services/l2tp.py), a read: is the entry installed, its services, the accounts WITHOUT passwords, the live sessions, the pool and the count - the pre-shared key is dropped here, it never travels with a list
    "l2tp_state": (r"""NK=/usr/local/sbin/nk-l2tp
[ -x "$NK" ] || { echo "L2TP none"; exit 0; }
echo "L2TP ok"
echo "UNIT strongswan $(systemctl is-active strongswan 2>/dev/null || echo unknown)"
echo "UNIT xl2tpd $(pgrep -c -x xl2tpd >/dev/null 2>&1 && echo active || echo inactive)"
echo "UNIT tick $(systemctl is-active nk-l2tp-tick.timer 2>/dev/null || echo unknown)"
echo "UDP $(ss -lun 2>/dev/null | grep -cE ':(500|4500|1701)\b')"
echo "LOAD $(cut -d' ' -f1 /proc/loadavg)"
echo "INFO $($NK info 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); d.pop("psk",None); print(json.dumps(d))' 2>/dev/null)"
echo "LIST $($NK list 2>/dev/null | tr -d '\n')"
echo "SESS $($NK sessions 2>/dev/null | tr -d '\n')"
echo DONE
""", {}),

    # the L2TP product, the foreign end (the exit): the routes it keeps for the entry and that its rules stand
    "l2tp_exit_state": (r"""[ -x /usr/local/sbin/nk-l2tp-exit ] || { echo "EXIT none"; exit 0; }
echo "EXIT ok"
echo "ROUTES $(tr '\n' ';' < /etc/nk-l2tp/exit-routes.conf 2>/dev/null)"
echo "RULES $(iptables-save 2>/dev/null | grep -c -- '--comment nk-l2tp-exit')"
echo "FORWARD $(sysctl -n net.ipv4.ip_forward 2>/dev/null)"
echo "TIMER $(systemctl is-active nk-l2tp-exit.timer 2>/dev/null || echo unknown)"
echo DONE
""", {}),

    # the L2TP product, the WATCH read of an entry (services/l2tpwatch.py; the direct server is an entry too): what a connection needs - the services, the three UDP ports, where the entry sends its customers (exit.conf and the
    # route table 250), whether that far end answers through the tunnel, the accounts mirror's last word and its timer, the manager's facts without the key, and how many devices are connected. A read: nothing is changed.
    # (1.69.349) the far end is asked five times: `ping` fails only when NOT ONE answer comes back, so a single lost packet no longer raises the alarm.
    "l2tp_watch": (r"""NK=/usr/local/sbin/nk-l2tp
[ -x "$NK" ] || { echo "L2TP none"; exit 0; }
echo "L2TP ok"
echo "UNIT strongswan $(systemctl is-active strongswan 2>/dev/null || echo unknown)"
echo "UNIT xl2tpd $(pgrep -c -x xl2tpd >/dev/null 2>&1 && echo active || echo inactive)"
echo "UNIT tick $(systemctl is-active nk-l2tp-tick.timer 2>/dev/null || echo unknown)"
echo "UDP $(ss -lun 2>/dev/null | grep -oE ':(500|4500|1701)\b' | tr -d ':' | sort -u | tr '\n' ' ')"
e=$(sed -n 's/^EXIT_IP=//p' /etc/nk-l2tp/exit.conf 2>/dev/null | head -1)
echo "EXITIP $e"
echo "ROUTE $(ip route show table 250 2>/dev/null | grep -m1 '^default via' | awk '{print $3}')"
[ -n "$e" ] && echo "PING $(ping -c 5 -i 0.3 -W 1 "$e" >/dev/null 2>&1 && echo ok || echo no)"
echo "MIRRORTIMER $(systemctl is-active nk-l2tp-mirror.timer 2>/dev/null || echo none)"
echo "MIRROR $(head -c 300 /run/nk-l2tp/mirror.last 2>/dev/null | tr -d '\n')"
echo "INFO $($NK info 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); d.pop("psk",None); print(json.dumps(d))' 2>/dev/null)"
echo "SESSIONS $($NK sessions 2>/dev/null | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["sessions"]))' 2>/dev/null)"
echo DONE
""", {}),

    # the L2TP product, the BACKUP read (services/backup.py): the manager's accounts file as it is (WITH the passwords - it goes straight into an encrypted backup and nowhere else), the shared key and the pool. A read: nothing is changed.
    # "L2TP none" = no manager here; "ERROR ..." = the file is not readable; a missing file is an entry with no account yet. Values travel in base64, one line each.
    "l2tp_backup": (r"""[ -x /usr/local/sbin/nk-l2tp ] || { echo "L2TP none"; exit 0; }
echo "L2TP ok"
python3 - <<'__NK_PY__'
import base64, json
def b64(b):
    return base64.b64encode(b).decode()
try:
    try:
        d = json.loads(open("/var/lib/nk-l2tp/accounts.json", "rb").read())
    except FileNotFoundError:
        d = {"users": {}}
    assert isinstance(d, dict) and isinstance(d.get("users", {}), dict)
    d.setdefault("users", {})
    print("ACCOUNTS", b64(json.dumps(d, sort_keys=True, separators=(",", ":")).encode()))
except Exception as e:
    print("ERROR", str(e)[:100].replace("\n", " "))
for key, path in (("PSK", "/etc/nk-l2tp/psk"), ("POOL", "/etc/nk-l2tp/pool")):
    try:
        print(key, b64(open(path, "rb").read().strip()))
    except OSError:
        print(key, "")
__NK_PY__
echo DONE
""", {}),

    # the shop bot (PHP + MariaDB on the bot server): services, cron, counts, states, logs - as JSON.
    # DB credentials are read on that server from its own env file; nothing secret leaves it.
    # the Mini App installed next to the bot: which files, their fingerprints, the version in index.html, whether the PHP parses, the public URL
    "bot_miniapp_info": (r"""cd '@DIR@' 2>/dev/null || { echo NO_DIR; exit 0; }
[ -d app ] || { echo NOT_INSTALLED; exit 0; }
for f in api.php index.html app.js app.css; do if [ -f "app/$f" ]; then echo "FILE $f $(stat -c %s "app/$f") $(sha256sum "app/$f" | cut -c1-16)"; else echo "MISSING $f"; fi; done
grep -oE 'app\.js\?v=[0-9.]+' app/index.html 2>/dev/null | head -1 | sed 's/.*v=/VERSION /'
[ -f app/api.php ] && { php -l app/api.php >/dev/null 2>&1 && echo PHP_OK || echo PHP_BAD; }
grep -oE "botUrl *= *'[^']+'" baseInfo.php 2>/dev/null | head -1 | sed "s/.*'\(.*\)'/URL \1/"
[ -f settings/miniapp_error.log ] && echo "ERRORS $(grep -c . settings/miniapp_error.log) $(tail -n 1 settings/miniapp_error.log | cut -c1-200)"; true
""", {"DIR": r"^/var/www/[A-Za-z0-9._-]{1,40}$"}),

    "bot_info": (r"""set -a; [ -f '@ENV@' ] && . '@ENV@'; set +a
Q() { mysql --batch --raw -N --default-character-set=utf8mb4 -u "$DB_USER" -p"$DB_PASS" "$DB_NAME" -e "$1" 2>/dev/null; }
echo "INSTALLED $([ -d '@DIR@' ] && [ -n "$DB_PASS" ] && echo 1 || echo 0)"
for u in php8.3-fpm php8.2-fpm php-fpm mariadb mysql caddy nginx; do echo "UNIT $u $(systemctl is-active "$u" 2>/dev/null || echo unknown)"; done
echo "CRON $([ -f /etc/cron.d/nikabot ] && grep -c '^[^#]' /etc/cron.d/nikabot || echo 0)"
echo "COUNTS $(Q "SELECT CONCAT((SELECT COUNT(*) FROM users),' ',(SELECT COUNT(*) FROM orders_list),' ',(SELECT COUNT(*) FROM pays WHERE state='have_sent'),' ',(SELECT COUNT(*) FROM pays WHERE state IN ('confirmed','approved')),' ',(SELECT COUNT(*) FROM server_plans),' ',(SELECT COUNT(*) FROM server_config))")"
echo "STAGE $(mysql -N -e "SELECT COUNT(*) FROM nikabot_stage.users" 2>/dev/null || echo -)"
echo "STATES $(Q "SELECT value FROM setting WHERE type='BOT_STATES' LIMIT 1" | head -c 4000)"
echo "PANELS $(Q "SELECT CONCAT(id,'|',type,'|',SUBSTRING_INDEX(SUBSTRING_INDEX(panel_url,'/',3),'/',-1)) FROM server_config" | tr '\n' ' ')"
echo "TODAY $(Q "SELECT CONCAT(COUNT(*),' ',COALESCE(SUM(amount),0)) FROM orders_list WHERE date >= UNIX_TIMESTAMP(CURDATE())")"
echo "WEEK $(Q "SELECT CONCAT(COUNT(*),' ',COALESCE(SUM(amount),0)) FROM orders_list WHERE date >= UNIX_TIMESTAMP()-7*86400")"
echo "MONTH $(Q "SELECT CONCAT(COUNT(*),' ',COALESCE(SUM(amount),0)) FROM orders_list WHERE date >= UNIX_TIMESTAMP()-30*86400")"
echo "NEWUSERS $(Q "SELECT CONCAT((SELECT COUNT(*) FROM users WHERE date >= UNIX_TIMESTAMP(CURDATE())),' ',(SELECT COUNT(*) FROM users WHERE date >= UNIX_TIMESTAMP()-7*86400))")"
echo "BACKUPS $(ls -1 /opt/nikabot/backups 2>/dev/null | tail -n 5 | tr '\n' ' ')"
echo "TICKETS $(Q "SELECT COUNT(*) FROM chats WHERE state=1")"
echo "QUEUE $(Q "SELECT COUNT(*) FROM send_list WHERE state IN (1,2)")"
echo "HOOKED $(grep -c text_overrides.json '@DIR@/config.php' 2>/dev/null || echo 0)"
echo "LOG_ERRORS"; tail -n 20 '@DIR@/error_log.txt' 2>/dev/null | cut -c1-240
echo "LOG_PHP"; tail -n 10 '@DIR@/php_errors.log' 2>/dev/null | cut -c1-240
echo "LOG_END"
""", {"DIR": r"^/var/www/[A-Za-z0-9._-]{1,40}$", "ENV": r"^/opt/[A-Za-z0-9._-]{1,40}/db\.env$"}),

    # ask Telegram about the bot, from the bot server with the bot's own token (the token never leaves it)
    "bot_tg_get": (r"""TOK=$(grep -oE "botToken *= *'[^']+'" '@DIR@/baseInfo.php' | head -1 | sed "s/.*'\(.*\)'/\1/")
[ -n "$TOK" ] || { echo '{"ok":false,"description":"no bot token in baseInfo.php"}'; exit 0; }
curl -s -m 20 "https://api.telegram.org/bot$TOK/@METHOD@" | head -c 4000
""", {"DIR": r"^/var/www/[A-Za-z0-9._-]{1,40}$", "METHOD": r"^(getMe|getWebhookInfo)$"}),

    # one read-only query against the bot's database (SELECT / SHOW only, no second statement)
    "bot_query": (r"""set -a; [ -f '@ENV@' ] && . '@ENV@'; set +a
mysql --batch --default-character-set=utf8mb4 -u "$DB_USER" -p"$DB_PASS" "$DB_NAME" -e @SQL@ 2>&1 | head -c 200000
""", {"ENV": r"^/opt/[A-Za-z0-9._-]{1,40}/db\.env$", "SQL": r"^'(SELECT|SHOW|DESCRIBE)\b[^;'`\\]{0,1500}'$"}),

    # the bot's own texts and button labels (values.php, read by PHP itself) and the panel's overrides next to them
    "bot_texts": (r"""cd '@DIR@' || exit 1
echo "DEFAULTS $(php -r 'include "settings/values.php"; echo json_encode(["texts" => $mainValues, "buttons" => $buttonValues], JSON_UNESCAPED_UNICODE);' 2>/dev/null | head -c 600000)"
echo "TEXT_OVERRIDES $(cat settings/text_overrides.json 2>/dev/null | tr -d '\n' | head -c 300000)"
echo "BUTTON_OVERRIDES $(cat settings/button_overrides.json 2>/dev/null | tr -d '\n' | head -c 300000)"
echo "HOOKED $(grep -c text_overrides.json config.php 2>/dev/null || echo 0)"
""", {"DIR": r"^/var/www/[A-Za-z0-9._-]{1,40}$"}),

    # the database dumps of the bot
    # shop bot: one dump file as base64 (for the Telegram backup); refuses a file over 30 MB
    "bot_fetch_dump": (r"""f='@FILE@'; if [ -f "$f" ] && [ "$(stat -c %s "$f")" -lt 30000000 ]; then base64 -w0 "$f"; else echo TOO_BIG_OR_MISSING; fi
""", {"FILE": r"^/opt/nikabot/backups/[A-Za-z0-9._-]{1,80}\.sql\.gz$"}),

    # shop bot: the bot's cron jobs, as the cron file is now (active, or renamed with .disabled)
    "bot_cron_get": (r"""if [ -f /etc/cron.d/nikabot ]; then echo "CRONFILE active"; cat /etc/cron.d/nikabot
elif [ -f /etc/cron.d/nikabot.disabled ]; then echo "CRONFILE disabled"; cat /etc/cron.d/nikabot.disabled
else echo "CRONFILE missing"; fi
""", {}),
    "bot_backups": (r"""for f in /opt/nikabot/backups/*.sql.gz; do [ -f "$f" ] && echo "BACKUP $(basename "$f") $(stat -c %s "$f")"; done; true
""", {}),

    # what the tunnel builder must know about a server before it touches it
    "build_facts": (r"""echo "IPS=$(ip -o -4 addr show scope global 2>/dev/null | awk '{print $4}' | tr '\n' ' ')"
echo "LINKS=$(ip -br link show 2>/dev/null | awk '{print $1}' | cut -d@ -f1 | tr '\n' ' ')"
echo "LISTEN=$(ss -ltnH 2>/dev/null | awk '{print $4}' | sed 's/.*://' | sort -un | tr '\n' ' ')"
echo "UNITS=$(systemctl list-units --all --no-legend --plain 'backhaul-*' 'nikatel-*' 'backpack-*' 'chisel-*' 'paqet-*' 2>/dev/null | awk '{print $1}' | tr '\n' ' ')"
echo "BROKEN=$(systemctl list-units --all --no-legend --plain 'backhaul-*.service' 'nikatel-gre-*.service' 2>/dev/null | awk '$2=="loaded" && $3=="failed"{print $1}' | tr '\n' ' ')"
modprobe ip_gre 2>/dev/null; echo "GRE_MOD=$( (lsmod | grep -q '^ip_gre' || [ -d /sys/module/ip_gre ]) && echo 1 || echo 0)"
echo "BACKHAUL=$([ -x /usr/local/bin/backhaul ] && /usr/local/bin/backhaul -v 2>&1 | head -1 || echo none)"
echo "IPTABLES=$(command -v iptables >/dev/null 2>&1 && echo 1 || echo 0)"
echo "ARCH=$(uname -m)"
""", {}),

    # what a Backhaul link that is NOT plain GRE needs from a server (read-only apart from loading a module): the WireGuard module and tool, the FOU module (GRE inside UDP), the UDP ports in use,
    # and whether apt can install wireguard-tools. "WG_MOD=1", "WG_TOOL=1", "FOU_MOD=1", "UDP=<ports>", "FOU_PORTS=<ports>", "APT=1"; 1.69.0: "MODS=<the modules of the nine link models that are there>" and
    # "IPIP_PAIRS=<remote>><local> ..." (an IPIP tunnel has no key: the kernel holds one per pair of addresses)
    "link_facts": (r"""modprobe wireguard 2>/dev/null; echo "WG_MOD=$( (lsmod | grep -q '^wireguard' || [ -d /sys/module/wireguard ]) && echo 1 || echo 0)"
echo "WG_TOOL=$(command -v wg >/dev/null 2>&1 && echo 1 || echo 0)"
modprobe ip_gre 2>/dev/null; modprobe fou 2>/dev/null; echo "FOU_MOD=$( (lsmod | grep -q '^fou' || [ -d /sys/module/fou ]) && echo 1 || echo 0)"
echo "UDP=$(ss -lunH 2>/dev/null | awk '{print $4}' | sed 's/.*://' | sort -un | tr '\n' ' ')"
echo "FOU_PORTS=$(ip fou show 2>/dev/null | grep -o 'port [0-9]*' | cut -d' ' -f2 | tr '\n' ' ')"
echo "APT=$(command -v apt-get >/dev/null 2>&1 && echo 1 || echo 0)"
for m in ipip xfrm_interface esp4 l2tp_eth l2tp_ip vxlan geneve; do modprobe "$m" 2>/dev/null; done
echo "MODS=$(for m in ip_gre ipip fou xfrm_interface esp4 wireguard l2tp_eth l2tp_ip vxlan geneve; do if lsmod | grep -q "^$m " || [ -d "/sys/module/$m" ]; then printf '%s ' "$m"; fi; done)"
echo "IPIP_PAIRS=$(ip -d -o link show type ipip 2>/dev/null | grep -oE 'remote [0-9.]+ local [0-9.]+' | sed -E 's/remote ([0-9.]+) local ([0-9.]+)/\1>\2/' | tr '\n' ' ')"
echo "TCP=$(ss -ltnH 2>/dev/null | awk '{print $4}' | sed 's/.*://' | sort -un | tr '\n' ' ')"
echo "CHISEL=$([ -x /usr/local/bin/nikatel-chisel ] && echo 1 || echo 0)"
""", {}),

    # largest ICMP payload that crosses to the peer with DF set (GRE inner MTU)
    "mtu_probe": (r"""best=0; for s in 1472 1464 1452 1440 1420 1400 1380 1350 1300 1250 1200; do ping -c 2 -W 1 -M do -s $s '@PEER@' >/dev/null 2>&1 && { best=$s; break; }; done; echo "MTU=$best"
""", {"PEER": _IPV4}),

    # the same for a link inside a Chisel carrier (services/builder.py `carrier_ends`): the carrier connects and WireGuard shakes hands only after the first packets, which the carrier may lose while it opens its UDP flow - WireGuard
    # repeats a lost handshake after 5 s - so up to fourteen single pings first (about 14 s when nothing answers, one ping when it does), then the ten that count
    "carrier_probe_ping": (r"""for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14; do ping -c 1 -W 1 -I '@IFACE@' '@PEER@' >/dev/null 2>&1 && break; done
ping -c 10 -i 0.3 -W 1 -I '@IFACE@' '@PEER@' 2>&1 | tail -3
""", {"IFACE": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,14}$", "PEER": _IPV4}),

    # 10 pings over the GRE interface to the other end
    "gre_verify": (r"""ping -c 10 -i 0.3 -W 1 -I '@IFACE@' '@PEER@' 2>&1 | tail -3
""", {"IFACE": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,14}$", "PEER": _IPV4}),

    # the LINK PROBE's pings (services/linkprobe.py): up to 8 single pings first - a UDP flow that is new on this route loses its first packets for a few seconds, and WireGuard repeats a lost handshake only after 5 s (found on the
    # test servers: 40 % of the first pings lost, then none) - and, when one answers, the 10 pings that count. A link that does not pass costs the 8 s of the warm-up, one that passes costs no more than one ping.
    "link_probe_ping": (r"""for i in 1 2 3 4 5 6 7 8; do ping -c 1 -W 1 -I '@IFACE@' '@PEER@' >/dev/null 2>&1 && break; done
ping -c 10 -i 0.3 -W 1 -I '@IFACE@' '@PEER@' 2>&1 | tail -3
""", {"IFACE": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,14}$", "PEER": _IPV4}),

    # hold test: 20 slow pings, does the link keep passing packets
    "gre_hold": (r"""ping -c 20 -i 0.4 -W 1 -I '@IFACE@' '@PEER@' 2>&1 | tail -3
""", {"IFACE": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,14}$", "PEER": _IPV4}),

    # who is connected to a local port (the backhaul control connection)
    "estab_check": (r"""ss -tnH state established '( sport = :@PORT@ )' 2>/dev/null | head -5
""", {"PORT": r"^\d{1,5}$"}),

    # (1.69.303) how many connections are open to each of these local ports - the users of a tunnel's forwarded ports: one "S <port> <count>" line each (0 too); only reads
    "port_conns": (r"""for P in @PORTS@; do echo "S $P $(ss -Htn state established "( sport = :$P )" 2>/dev/null | wc -l)"; done
""", {"PORTS": r"^\d{1,5}( \d{1,5}){0,200}$"}),

    # a request through a forwarded port on the Iran side
    "http_probe": (r"""curl -sS -m 8 -o /dev/null -w '%{http_code}' 'http://127.0.0.1:@PORT@/' 2>/dev/null || echo FAIL
""", {"PORT": r"^\d{1,5}$"}),

    # 30 pings with per-packet times (for jitter) over the GRE interface
    "gre_pings": (r"""I=""; V=0.6; [ -n '@IFACE@' ] && I="-I @IFACE@" && V=0.2
ping -c 30 -i $V -W 1 $I '@PEER@' 2>&1 | grep -E 'time=|packets transmitted'
""", {"IFACE": r"^([A-Za-z0-9][A-Za-z0-9._-]{0,14})?$", "PEER": _IPV4}),

    # pull from a sink through a forwarded port for 10 s; bytes per second
    "speed_pull": (r"""curl -s -m 12 -o /dev/null -w 'SPEED=%{speed_download} SIZE=%{size_download} TIME=%{time_total} CODE=%{http_code}\n' 'http://127.0.0.1:@PORT@/' 2>/dev/null || echo "SPEED=0 SIZE=0 TIME=0 CODE=000"
echo "WHO $(ss -tnpH state established '( dport = :@PORT@ or sport = :@PORT@ )' 2>/dev/null | head -3 | tr '\n' ';')"
""", {"PORT": r"^\d{1,5}$"}),

    # (1.69.318) the same pull with a limit of seconds AND of bytes (the Doctor's own pair tests): python3, because curl cannot stop an endless answer by its size. Same line of numbers as speed_pull.
    "speed_pull_capped": (r"""python3 - '@PORT@' '@SECS@' '@BYTES@' <<'__NK_PY__'
import socket, sys, time
port, secs, cap = int(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3])
n, t0, code = 0, time.time(), "000"
try:
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.settimeout(3)
    s.sendall(b"GET / HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
    t0 = time.time()
    while n < cap and time.time() - t0 < secs:
        d = s.recv(262144)
        if not d:
            break
        n += len(d)
        code = "200"
    s.close()
except OSError:
    pass
dt = max(time.time() - t0, 0.001)
print("SPEED=%.0f SIZE=%d TIME=%.3f CODE=%s" % (n / dt, n, dt, code))
__NK_PY__
""", {"PORT": r"^\d{1,5}$", "SECS": r"^\d{1,2}$", "BYTES": r"^\d{1,10}$"}),

    # the last log lines of a unit
    "unit_log": (r"""journalctl -u '@UNIT@' -n 8 --no-pager 2>/dev/null | cut -c1-180
""", {"UNIT": r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}(\.service|\.timer)?$"}),

    # the Iran gateway: service state, version, which of our ports listen, last log lines
    "xgw_status": (r"""echo "ACTIVE $(systemctl is-active nikatel-xgw 2>/dev/null || echo none)"
echo "VER $(/opt/nikatel-xgw/xray version 2>/dev/null | head -1)"
for p in @PORTS@; do echo "LISTEN $p $(ss -ltnH 2>/dev/null | grep -c ":$p ")"; done
echo LOG; tail -n 6 /opt/nikatel-xgw/error.log 2>/dev/null | cut -c1-200
""", {"PORTS": _PORTS}),

    # through every local test door of the gateway: alive, how fast, which exit IP / country
    "xgw_test": (r"""for p in @PORTS@; do
  r=$(curl -s -m 14 --socks5-hostname 127.0.0.1:$p -o /dev/null -w '%{http_code} %{time_total}' https://www.gstatic.com/generate_204 2>/dev/null)
  t=$(curl -s -m 14 --socks5-hostname 127.0.0.1:$p https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | grep -E '^(ip|loc)=' | tr '\n' ' ')
  echo "T $p $r | $t"
done
""", {"PORTS": _PORTS}),

    # the Bale relay (services/bale.py), a read: its unit, whether this server resolves the Bale API name, and the status file the relay writes about itself (between STATUS and END)
    "relay_status": (r"""echo "UNIT $(systemctl is-active nikatel-relay 2>/dev/null || echo none)"
echo "ENABLED $(systemctl is-enabled nikatel-relay 2>/dev/null || echo no)"
echo "PY $(python3 -V 2>&1 | head -1)"
echo "DNS $(getent hosts tapi.bale.ai 2>/dev/null | head -1 | cut -d' ' -f1)"
echo STATUS
head -c 30000 /opt/nikatel-relay/data/status.json 2>/dev/null; echo
echo END
""", {}),

    # the GAMING DNS (services/gamedns.py, 1.69.373), a read of one server every half minute: whether its two services run, the counters of the node, what customers registered on it since the panel
    # last took them in (one JSON object a line, at most 500), and the links of two (GRE) this server has: "GDNS_LINK <interface> <its inner address/len> <the public address of the other end>".
    # the gaming DNS: what the shop bot sold, read on the server the bot runs on (1.69.379; a fixed SELECT, the name of the database is the only thing put in)
    "gdns_bot": (r"""mysql --batch --default-character-set=utf8mb4 '@DB@' -e 'SELECT id, userid, skey, until_ts, max_ips, off FROM gdns_subs ORDER BY id LIMIT 2000' 2>&1 | head -c 400000
""", {"DB": r"^[A-Za-z0-9_]{1,40}$"}),

    "gdns_look": (r"""echo "GDNS_ACTIVE $(systemctl is-active nikatel-gdns 2>/dev/null || echo unknown) $(systemctl is-active nikatel-gdns-exit 2>/dev/null || echo unknown)"
echo "GDNS_STATS $(cat /run/nikatel-gdns/stats.json 2>/dev/null)"
[ -f /var/lib/nikatel-gdns/reg.jsonl ] && head -500 /var/lib/nikatel-gdns/reg.jsonl | sed -e 's/^/GDNS_REG /'
ip -d -o link show type gre 2>/dev/null | while read -r _ n rest; do n=${n%%@*}; n=${n%:}; p=$(echo "$rest" | grep -oE 'peer [0-9.]+' | cut -d' ' -f2); a=$(ip -4 -o addr show dev "$n" 2>/dev/null | awk '{print $4}' | head -1)
  [ -n "$p" ] && [ -n "$a" ] && echo "GDNS_LINK $n $a $p"; done
echo "GDNS_FRONT $(systemctl is-active nikatel-gdns-front 2>/dev/null)"
echo "GDNS_FSTATS $(cat /run/nikatel-gdns-front/stats.json 2>/dev/null)"
echo "GDNS_PORTS $(ss -Hltnp '( sport = :80 or sport = :443 )' 2>/dev/null | grep -oE '\("[^"]+"' | tr -d '("' | sort -u | tr '\n' ' ')"
echo GDNS_END
""", {}),

    # the Doctor's look at the name lookups of a foreign server (services/nodedns.py), a read: the best of three lookups of a test name in ms (a dead resolver in front of the list makes it 2000-5000), whether /etc/resolv.conf is a link, its first resolver
    "dns_look": (r"""command -v curl >/dev/null 2>&1 || { echo "DNS_MS -1"; exit 0; }
best=$(for i in 1 2 3; do t=$(curl -s -o /dev/null -m 7 -w '%{time_namelookup}' https://www.gstatic.com/generate_204 2>/dev/null); rc=$?; [ "$rc" = 6 ] && t=9; echo "${t:-9}"; done | sort -n | head -1)
awk -v t="${best:-9}" 'BEGIN { printf "DNS_MS %d\n", t * 1000 }'
if [ -L /etc/resolv.conf ]; then echo "DNS_LINK 1"; else echo "DNS_LINK 0"; fi
echo "DNS_FIRST $(grep -m1 '^nameserver' /etc/resolv.conf 2>/dev/null | awk '{print $2}')"
""", {}),
}


# ---------------------------------------------------------------- a way round a path that stalls
# Some Iran servers answer on the SSH port but the SSH session from the panel server stalls after the banner (a filter or a bad path on that route; a direct ssh to such a
# server waits for its whole time-out and every job that needs it fails - the panel called a healthy server "offline"). The same server is reached at once through another
# Iran server that the panel can reach (ssh -W). After a direct failure that looks like that, the panel goes through a jump server for ten minutes and then tries direct again.
_VIA: dict[str, tuple[Node, float]] = {}      # host -> (jump server, until when)
VIA_TTL = 600
_JUMPS: Callable[[Node], list[Node]] | None = None


def set_jump_provider(fn: Callable[[Node], list[Node]] | None) -> None:
    """The servers that may carry a stalled connection (set by the panel at start-up: its online Iran servers)."""
    global _JUMPS
    _JUMPS = fn


def via_of(host: str) -> str:
    """The jump server a host is reached through now (its address), or '."""
    v = _VIA.get(host)
    return v[0].host if v and v[1] > time.time() else ""


def jump_node(host: str) -> Node | None:
    """The jump server a host is reached through now, as a Node (for a command line of one's own, such as the password login of Connect SSH), or None."""
    v = _VIA.get(host)
    return v[0] if v and v[1] > time.time() else None


def _link_error(e: SSHError) -> bool:
    return e.code == 255 and "key is not accepted" not in str(e) and "host key" not in str(e) or str(e).startswith("timeout after")


def _proxy_option(jump: Node) -> list[str]:
    s = get_settings()
    inner = ["ssh", "-i", str(s.ssh_key), "-p", str(jump.port), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={s.known_hosts}",
             "-o", f"ConnectTimeout={s.ssh_connect_timeout}", "-o", "ServerAliveInterval=10", "-o", "LogLevel=ERROR"]

    if s.ssh_multiplex:        # the jump hop keeps one connection of its own (a ProxyCommand cannot use the %C of the main path)
        inner += ["-o", "ControlMaster=auto", "-o", f"ControlPath={s.data_dir / 'cm' / ('j-' + re.sub(r'[^A-Za-z0-9.-]', '_', jump.host) + '-' + str(jump.port))}", "-o", "ControlPersist=120"]

    inner += ["-W", "%h:%p", "--", target(jump)]
    return ["-o", "ProxyCommand=" + " ".join(x if x == "%h:%p" else shlex.quote(x) for x in inner)]


def _ssh_base(node: Node, jump: Node | None = None) -> list[str]:
    """The ssh command line. With multiplexing on, every command shares one background connection per server (ControlMaster=auto: the first command starts it and it
    stays two minutes after the last use; a second command that races the start simply connects on its own). A new SSH handshake for each of the many short commands
    of the jobs was most of the CPU the panel used."""
    s = get_settings()
    cmd = [
        "ssh", "-i", str(s.ssh_key), "-p", str(node.port),
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={s.known_hosts}",
        "-o", f"ConnectTimeout={s.ssh_connect_timeout}",
        "-o", "ServerAliveInterval=10",
        "-o", "LogLevel=ERROR",
    ]

    if s.ssh_multiplex:
        try:
            (s.data_dir / "cm").mkdir(parents=True, exist_ok=True)
            (s.data_dir / "cm").chmod(0o700)
        except OSError:
            pass

        cmd += ["-o", "ControlMaster=auto", "-o", f"ControlPath={s.data_dir / 'cm' / '%C'}", "-o", "ControlPersist=120"]

    if jump is not None:
        cmd += _proxy_option(jump)

    return cmd + ["--", target(node)]


def _jump_socket(jump: Node):
    """The control socket of the connection a jump hop keeps (the path `_proxy_option` gives its inner ssh)."""
    return get_settings().data_dir / "cm" / ("j-" + re.sub(r"[^A-Za-z0-9.-]", "_", jump.host) + "-" + str(jump.port))


def _stop_master(cmd: list[str]) -> bool:
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=8, check=False)
    except (OSError, subprocess.SubprocessError):      # (nothing here may turn a failed command into another failure: the panel only tries to clear the way)
        return False

    return getattr(r, "returncode", 1) == 0


def _control_stop(node: Node, jump: Node | None = None) -> bool:
    """A command through the shared connection of a server ran out of time, or the connection broke: the shared connection (the ControlMaster of `_ssh_base`) may be STUCK - it still answers
    `ssh -O check` and keeps taking sessions that never finish, so every later command waited on it, direct or through a jump (both use the same control socket) and the server looked down for as
    long as it was used (2026-12-02: an Iran server was shown as «Iran server down» for 56 minutes while it was up). `ssh -O stop` takes it out of service at once: the commands that run on it finish by themselves,
    the next command opens a fresh connection. It only talks to the local socket, never to the server. A jump hop's own connection is stopped too. True when a connection was told to stop."""
    s = get_settings()
    _chan_retire(node)          # (the light channel of this server lives on the same connection: it is opened again on the fresh one)

    if not s.ssh_multiplex:
        return False

    base = _ssh_base(node)         # (the options and the control path of the command that failed: `%C` is the socket of this server, whether it went direct or through a jump)
    stopped = _stop_master(base[:-2] + ["-O", "stop"] + base[-2:])

    if jump is not None:
        stopped = _stop_master(["ssh", "-i", str(s.ssh_key), "-p", str(jump.port), "-o", "BatchMode=yes", "-o", f"ControlPath={_jump_socket(jump)}", "-O", "stop", "--", target(jump)]) or stopped

    if stopped:
        log.warning("ssh %s: the shared connection looked stuck - taken out of service, the next command opens a fresh one", node.host)

    return stopped


def _exec(node: Node, script: str, timeout: int) -> str:
    """Run a script on a server: direct, and - when a direct session stalls or drops - through a jump server (see above)."""
    via = _VIA.get(node.host)
    cap = timeout

    if via is not None:
        if via[1] > time.time():
            try:
                return _exec_once(node, script, timeout, via[0])
            except SSHError as e:
                if not _link_error(e):
                    raise

                _VIA.pop(node.host, None)         # the jump does not work any more: direct again, then another jump
        else:
            cap = min(timeout, 20)               # the time to try direct again: a short try, the jump is still there when it stalls

    try:
        return _exec_once(node, script, cap)
    except SSHError as e:
        if not _link_error(e):
            raise

        first = e

        if getattr(e, "stale", False):      # a stuck shared connection was just taken out of service: one try on a fresh one before any detour (the jump would have used the same stuck socket)
            try:
                return _exec_once(node, script, min(timeout, 40))
            except SSHError as again:
                if not _link_error(again):
                    raise

                first = again

        if _JUMPS is None:
            raise first

    for j in (_JUMPS(node) or [])[:2]:
        try:
            out = _exec_once(node, script, min(timeout, 40), j)
        except SSHError as e2:
            if _link_error(e2):
                continue

            raise

        _VIA[node.host] = (j, time.time() + VIA_TTL)
        log.warning("ssh %s: the direct session fails (%s); reached through %s - the panel goes that way for %s min", node.host, str(first)[:80], j.host, VIA_TTL // 60)
        return out

    raise first


def _exec_once(node: Node, script: str, timeout: int, jump: Node | None = None) -> str:
    try:
        r = subprocess.run(_ssh_base(node, jump) + ["bash -s"], input=script.encode(), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout, check=False)
    except FileNotFoundError:
        raise SSHError("ssh is not installed on the panel server")
    except subprocess.TimeoutExpired:
        err = SSHError(f"timeout after {timeout}s")
        err.stale = _control_stop(node, jump)
        raise err from None

    out = r.stdout.decode("utf-8", "replace")

    if r.returncode != 0:
        tail = out.strip().splitlines()[-1] if out.strip() else f"exit {r.returncode}"
        log.debug("ssh %s exit %s: %s", node.host, r.returncode, out.strip().replace("\n", " | ")[-400:])      # the caller logs what it was doing and why it failed; the raw output is for debugging

        if re.search(r"Permission denied \((publickey|password|keyboard-interactive|gssapi)", out):          # (ssh's own refusal of the login; a command of the script that was refused - "iptables: Permission denied (you must be root)" - is not a rejected key)
            tail = "the panel's key is not accepted (authorized_keys)"
        elif "Host key verification failed" in out or "IDENTIFICATION HAS CHANGED" in out:
            tail = "the host key of this server changed (reinstalled?) - press Trust the new server in its window, or menu Access → Forget host key"
        elif r.returncode == 255:
            why = re.search(r"(Timeout, server[^|]*|Connection (reset|closed|timed out)[^|]*|kex_exchange_identification[^|]*|Broken pipe)", out)
            tail = "ssh connection lost (" + (why.group(0).strip() if why else "network") + ")"

        err = SSHError(tail[:200], r.returncode)

        if r.returncode == 255 and tail.startswith("ssh connection lost"):          # (not a refused key, not a changed host key: only a connection that broke)
            err.stale = _control_stop(node, jump)

        raise err

    return out


def ensure_via(node: Node, timeout: int = 20) -> str:
    """Prime the jump route to a server the panel reaches only through another Iran server, BEFORE a job (a build, the Doctor) runs its real SSH to it, so no call waits on a direct time-out first (the owner, 2026-11-02:
    a build to an Iran server that is cut from abroad should use a connected Iran server as the intermediary by itself). A fresh jump already known is kept; otherwise the jump candidates are tried with a tiny probe and the
    first that answers is cached (VIA_TTL), so every later call to this host goes straight through it. Returns the jump's address, or '' when none could be set (the caller then behaves exactly as before: direct, with the
    usual fall-back to a jump on failure). Read-write only, like the scripts it precedes."""
    host = node.host
    v = _VIA.get(host)

    if v is not None and v[1] > time.time():
        return v[0].host

    if _JUMPS is None:
        return ""

    for j in (_JUMPS(node) or [])[:3]:
        try:
            _exec_once(node, "echo nikatel-via-ok", min(timeout, 20), j)
        except SSHError:
            continue

        _VIA[host] = (j, time.time() + VIA_TTL)
        log.info("ssh %s: the jump through %s is primed for a build", host, j.host)
        return j.host

    return ""


# ---------------------------------------------------------------- copying a file: the same way as a command (1.69.260)
# An Iran server went off (2026-11-13) and its tunnels did not move: every build on the target died in `scp` ("timed out after 240 seconds") - a command answered there in a second, but a
# bulk copy from the panel's host stalled (a filter or a bad path on that route: the trouble above, only seen with a file instead of a command). The jump route was used for commands only; every copy went direct.
# `copy_file` is the panel's `scp`: a copy that stalls ends in about 30 s (ServerAlive), and a link error is tried again through a jump server, the way `_exec` does it.
SCP_ALIVE = ["-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", "-o", "LogLevel=ERROR"]
PUSH_PROBE_KB = 1024


def _plain_opts() -> list[str]:
    s = get_settings()
    return ["-i", str(s.ssh_key), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={s.known_hosts}", "-o", "ConnectTimeout=15", *SCP_ALIVE]


def _fail_of(code: int, text: str) -> SSHError:
    """The SSHError of a finished scp / ssh that failed: a lost connection says so (`_link_error` reads it), anything else keeps the last line of what the tool said."""
    err = (text or "").strip()
    why = re.search(r"(Timeout, server[^\n]*|Connection (reset|closed|timed out)[^\n]*|kex_exchange_identification[^\n]*|Broken pipe)", err)

    if re.search(r"Permission denied \((publickey|password|keyboard-interactive|gssapi)", err):
        return SSHError("the panel's key is not accepted (authorized_keys)", code)

    if code == 255 and why and "Host key verification failed" not in err:
        return SSHError("ssh connection lost (" + why.group(0).strip() + ")", 255)

    return SSHError((err.splitlines()[-1] if err else f"exit {code}")[:200], code)


def _through(node: Node, once: Callable[[Node | None], None], what: str) -> str:
    """Run `once(jump)` the way `_exec` runs a command: through the jump the panel already uses for this host, else direct; a link error goes through a jump server next, and that jump is kept for VIA_TTL.
    Returns the jump's address, or '' when it went direct. Raises the first SSHError when nothing carries it."""
    via = _VIA.get(node.host)

    if via is not None and via[1] > time.time():
        try:
            once(via[0])
            return via[0].host
        except SSHError as e:
            if not _link_error(e):
                raise

            _VIA.pop(node.host, None)

    try:
        once(None)
        return ""
    except SSHError as e:
        if _JUMPS is None or not _link_error(e):
            raise

        first = e

    for j in (_JUMPS(node) or [])[:2]:
        try:
            once(j)
        except SSHError as e2:
            if _link_error(e2):
                continue

            raise

        _VIA[node.host] = (j, time.time() + VIA_TTL)
        log.warning("%s %s: the direct way fails (%s); done through %s - the panel goes that way for %s min", what, node.host, str(first)[:80], j.host, VIA_TTL // 60)
        return j.host

    raise first


def _copy_cmd(node: Node, local: str, remote: str, to_server: bool, jump: Node | None) -> list[str]:
    cmd = ["scp", *_plain_opts()]

    if jump is not None:
        cmd += _proxy_option(jump)

    cmd += ["-P", str(node.port), "--"]
    return cmd + ([local, f"{target(node)}:{remote}"] if to_server else [f"{target(node)}:{remote}", local])


def _copy_once(node: Node, local: str, remote: str, to_server: bool, timeout: int, jump: Node | None = None) -> None:
    try:
        r = subprocess.run(_copy_cmd(node, local, remote, to_server, jump), capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        raise SSHError("scp is not installed on the panel server") from None
    except subprocess.TimeoutExpired:
        raise SSHError(f"timeout after {timeout}s") from None

    if r.returncode != 0:
        raise _fail_of(r.returncode, r.stderr)


def copy_file(node: Node, local, remote: str, to_server: bool = True, timeout: int = 240) -> str:
    """`scp` of one file to (`to_server`) or from a server: direct, and through a jump server when the direct copy stalls or drops (see above). Returns the jump's address when it went through one, '' when direct."""
    return _through(node, lambda jump: _copy_once(node, str(local), remote, to_server, timeout, jump), "copy to" if to_server else "copy from")


def push_probe(node: Node, kb: int = PUSH_PROBE_KB, timeout: int = 30) -> str:
    """Can a file be pushed to this server from here? A command answers fast on a server where a bulk copy stalls, so the Doctor asks before it picks the server for a move: `kb` KB of zeros are sent to `cat >/dev/null`
    (nothing is written there), direct and then through a jump server. Returns '' (direct) or the jump's address; raises SSHError when no way carries it."""
    data = b"\0" * (max(1, kb) * 1024)

    def once(jump: Node | None) -> None:
        cmd = ["ssh", *_plain_opts(), *(_proxy_option(jump) if jump is not None else []), "-p", str(node.port), "--", target(node), "cat >/dev/null; echo nikatel-push-ok"]

        try:
            r = subprocess.run(cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, check=False)
        except FileNotFoundError:
            raise SSHError("ssh is not installed on the panel server") from None
        except subprocess.TimeoutExpired:
            raise SSHError(f"timeout after {timeout}s") from None

        out = r.stdout.decode("utf-8", "replace")

        if r.returncode != 0 or "nikatel-push-ok" not in out:
            raise _fail_of(r.returncode or 255, out)

    return _through(node, once, "push probe")


def run_script(node: Node, name: str, params: Mapping[str, str] | None = None, timeout: int = 40) -> str:
    """Run one reviewed script with validated parameters."""
    script = _script_text(name, params)
    log.debug("run %s on %s", name, node.host)
    return _exec(node, script, timeout)


# ---------------------------------------------------------------- the light channel (1.69.367)
# The polls that repeat every few seconds (the sentinel, the live numbers) started a new `ssh` process for every server at every turn: about nine a second on a panel with forty servers, and - with the remote
# shell each one starts - close to half of the CPU the panel's server used (measured 2026-12-22: 21 new processes a second). A light poll now goes through ONE `ssh ... bash -s` per server that stays open:
# the script is sent as one line (base64) to that shell, which runs it in a shell of its own exactly as before (`bash -s` with the script on its input) and prints a mark with the exit code after it.
# Nothing else changes: the same reviewed scripts, the same time limits, the same errors. Whenever the channel cannot be used - it is busy with another poll, it could not be opened, it broke, the server is
# reached through a jump - the poll runs the old way, by a process of its own.
CHANNEL_IDLE = 90            # seconds a channel nobody used stays open
CHANNEL_REST = 30            # seconds a channel that could not be opened or that broke is left alone (a server that is off must not cost two ssh processes at every poll)
CHANNEL_MAX_SCRIPT = 32000   # a script longer than this goes the old way (one write into the pipe must never block)
_CHANNELS_ON = False         # switched on by the running panel (main.py); a test, the CLI and a one-off run never open one
_CHANS: dict[tuple[str, int, str], _Chan] = {}
_CHANS_LOCK = threading.Lock()
_CHANS_SWEPT = [0.0]


class _Chan:
    """One open `ssh ... bash -s` to one server. Used by one poll at a time (`lock`)."""

    def __init__(self, node: Node) -> None:
        self.node = node
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.used = time.monotonic()
        self.rest = 0.0             # not tried before this moment (it could not be opened, or it broke)
        self.stale = False          # the shared connection under it was taken out of service: it is opened again at its next use

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and not self.stale

    def open(self) -> bool:
        self.close()

        try:
            self.proc = subprocess.Popen(_chan_cmd(self.node), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        except OSError:
            self.proc = None
            return False

        self.stale = False
        return True

    def close(self) -> None:
        p, self.proc = self.proc, None

        if p is None:
            return

        for f in (p.stdin, p.stdout):
            try:
                if f is not None:
                    f.close()
            except OSError:
                pass

        try:
            if p.poll() is None:
                p.kill()

            p.wait(timeout=3)
        except (OSError, subprocess.SubprocessError):
            pass


def _chan_cmd(node: Node) -> list[str]:
    return _ssh_base(node) + ["bash -s"]


def light_channels(on: bool) -> None:
    """Switch the light channel on (the running panel) or off (every open channel is closed)."""
    global _CHANNELS_ON
    _CHANNELS_ON = bool(on)

    if not on:
        with _CHANS_LOCK:
            chans = list(_CHANS.values())
            _CHANS.clear()

        for c in chans:
            if c.lock.acquire(blocking=False):
                try:
                    c.close()
                finally:
                    c.lock.release()
            elif c.proc is not None:          # a poll is reading from it right now: it is only ended, and the poll closes its files itself when it sees the end
                try:
                    c.proc.kill()
                except OSError:
                    pass


atexit.register(light_channels, False)


def _chan_retire(node: Node) -> None:
    """The channels to this address are opened again at their next use (their shared connection was stopped)."""
    with _CHANS_LOCK:
        for (host, _port, _user), c in _CHANS.items():
            if host == node.host:
                c.stale = True


def _chan_sweep(now: float) -> None:
    if now - _CHANS_SWEPT[0] < 15:
        return

    _CHANS_SWEPT[0] = now

    with _CHANS_LOCK:
        idle = [(k, c) for k, c in _CHANS.items() if now - c.used > CHANNEL_IDLE]

    for k, c in idle:
        if c.lock.acquire(blocking=False):
            try:
                if now - c.used > CHANNEL_IDLE:
                    c.close()

                    with _CHANS_LOCK:
                        if _CHANS.get(k) is c:
                            del _CHANS[k]
            finally:
                c.lock.release()


def _chan_run(node: Node, script: str, timeout: int) -> str | None:
    """Run a script through the open channel of its server. The output, exactly as `_exec_once` gives it; an SSHError when the script failed or ran out of time; None when the channel could not be used
    for this one (the caller then runs it the old way)."""
    raw = script.encode()

    if len(raw) > CHANNEL_MAX_SCRIPT:
        return None

    now = time.monotonic()
    _chan_sweep(now)
    key = (node.host, int(node.port), str(node.user))

    with _CHANS_LOCK:
        c = _CHANS.get(key)

        if c is None:
            c = _CHANS[key] = _Chan(node)

    if not c.lock.acquire(blocking=False):          # another poll of the same server is on it right now
        return None

    def broke() -> None:
        c.close()
        c.rest = time.monotonic() + CHANNEL_REST

    try:
        with _CHANS_LOCK:
            if _CHANS.get(key) is not c:          # (it was closed as idle between the two locks: the next poll makes a new one)
                return None

        if now < c.rest:
            return None

        c.used = now

        if not c.alive() and not c.open():
            broke()
            return None

        p = c.proc
        assert p is not None and p.stdin is not None and p.stdout is not None
        mark = ("NKCH" + secrets.token_hex(10)).encode()
        # a mark BEFORE the output too: whatever arrives between two polls (a late line of a child an earlier script left behind, a message of ssh itself) is not part of this answer
        line = (b"echo \"" + mark + b" B\"; printf %s '" + base64.b64encode(raw) + b"' | base64 -d | bash -s 2>&1; r=(\"${PIPESTATUS[@]}\"); echo; echo \"" + mark + b" E ${r[2]} ${r[1]}\"\n")

        try:
            p.stdin.write(line)
        except (OSError, ValueError):
            broke()
            return None

        fd = p.stdout.fileno()
        poller = select.poll()
        poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
        deadline = time.monotonic() + timeout
        buf = bytearray()
        want = b"\n" + mark + b" E "

        while True:
            left = deadline - time.monotonic()

            if left <= 0:
                c.close()          # (the shell on the far side ends with the session)
                err = SSHError(f"timeout after {timeout}s")
                err.stale = _control_stop(node)
                raise err

            try:
                ready = poller.poll(min(left, 1.0) * 1000)          # (poll, not select: select refuses a file number above 1024, and the panel can hold more open files than that)
            except (OSError, ValueError):
                broke()
                return None

            if not ready:
                if p.poll() is not None:          # the ssh of the channel is gone (it was ended at shutdown, or it died) and nothing more will come
                    broke()
                    return None

                continue

            try:
                chunk = os.read(fd, 65536)
            except OSError:
                chunk = b""

            if not chunk:          # the channel ended in the middle (the connection dropped, the server is off, its ssh restarted): the old way tells why
                broke()
                return None

            buf += chunk
            at = buf.find(want, max(0, len(buf) - len(chunk) - len(want) - 8))

            if at >= 0 and buf.find(b"\n", at + len(want)) >= 0:
                break

        codes = bytes(buf[at + len(want):buf.find(b"\n", at + len(want))]).split()
        head = mark + b" B\n"
        start = buf.rfind(head, 0, at + 1)
        c.used = time.monotonic()

        if start < 0 or len(codes) != 2 or not all(x.isdigit() for x in codes) or int(codes[1]) != 0 or int(codes[0]) == 255:
            broke()          # (an answer that cannot be read, a script that did not arrive whole, or the code ssh itself uses for a lost connection: nothing is guessed here)
            return None

        code = int(codes[0])
        out = bytes(buf[start + len(head):at]).decode("utf-8", "replace")

        if code != 0:
            tail = out.strip().splitlines()[-1] if out.strip() else f"exit {code}"
            log.debug("ssh %s exit %s: %s", node.host, code, out.strip().replace("\n", " | ")[-400:])
            raise SSHError(tail[:200], code)

        return out
    finally:
        c.lock.release()


def run_light(node: Node, name: str, params: Mapping[str, str] | None = None, timeout: int = 8) -> str:
    """Run one reviewed script that is repeated every few seconds (the live numbers of the tunnels). It never starts the search for a jump server - that belongs to the commands that matter, and a poll that
    stalls must not send the panel round another server for ten minutes: it goes through the jump the server is ALREADY reached by, else direct - and direct means through the open light channel of the
    server (above) whenever that can be used."""
    script = _script_text(name, params)
    via = _VIA.get(node.host)
    jump = via[0] if via is not None and via[1] > time.time() else None

    if _CHANNELS_ON and jump is None:
        t0 = time.monotonic()
        got = _chan_run(node, script, timeout)

        if got is not None:
            return got

        timeout = max(2, round(timeout - (time.monotonic() - t0)))          # (the time the channel took before it broke is not given twice)

    return _exec_once(node, script, timeout, jump)


def _script_text(name: str, params: Mapping[str, str] | None) -> str:
    """The text of a reviewed script with its parameters checked against their rules and put in."""
    if name not in SCRIPTS:
        raise ValueError(f"unknown script {name!r}")

    script, rules = SCRIPTS[name]
    params = dict(params or {})

    for key, rule in rules.items():
        value = str(params.get(key, ""))

        if not re.fullmatch(rule, value):
            raise ValueError(f"bad value for {key}: {value[:40]!r}")

        script = script.replace(f"@{key}@", value)

    unknown = [k for k in params if k not in rules]

    if unknown:
        raise ValueError(f"script {name} takes no parameter {unknown[0]!r}")

    return script


# ---------------------------------------------------------------- reviewed actions (they change a server)
# Same shape as SCRIPTS. They run only when the panel is not read-only, only through services/actions.py.
_UNIT1 = r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}\.(service|timer)$"
_B64 = r"^[A-Za-z0-9+/=]{0,200000}$"
_PATH = r"^/(etc/(systemd/system|backhaul|backpack|paqet|nikatel-chisel|nikatel-xtun|nikatel/ipsec|sysctl\.d)|usr/local/(bin|sbin)|opt/nikatel-probe-manager|opt/nikatel-relay(/outbox)?|opt/nikatel-probe/xray)/[A-Za-z0-9._-]{1,80}$"
_TNAME = r"^[a-z0-9][a-z0-9-]{0,14}$"

ACTIONS: dict[str, tuple[str, Mapping[str, str]]] = {
    # one change on a national door (services/natout.py, 1.69.454): try / add / on / off / drop an outbound, switch / share, ready. The new config is tested by Xray first, the old one is kept beside it, and it goes back by
    # itself when nothing answers after the restart. B64 = the change as JSON. Prints one line "NATOUT {json}".
    "natout_do": (r"""python3 - <<'NKPY'
import base64, json, os, shutil, subprocess, sys, tempfile, time, urllib.parse, urllib.request
D = "/opt/nikatel-melidoor/"; U = "nikatel-melidoor"; M = "127.0.0.1:28590"; TRY = 28592
P = json.loads(base64.b64decode("@B64@"))
def say(**k):
    print("NATOUT " + json.dumps(k, separators=(",", ":"))); raise SystemExit
def sh(*a, t=30):
    return subprocess.run(a, capture_output=True, text=True, timeout=t, stdin=subprocess.DEVNULL)
try:
    c = json.load(open(D + "config.json"))
except (OSError, ValueError):
    say(err="no door on this server")
O = c["outbounds"]; T = {o.get("tag", ""): o for o in O}
def via(o):
    return ((o.get("streamSettings") or {}).get("sockopt") or {}).get("dialerProxy")
def key(o):
    while via(o) in T:
        o = T[via(o)]
    s = o["settings"]; s = (s.get("vnext") or s.get("servers") or [s])[0]
    return "%s:%s" % (s["address"], s["port"])
mine = [o for o in O if o.get("tag", "")[:2] in ("e-", "z-")]
bal = next((b for b in c["routing"].get("balancers", []) if "e-" in b["selector"]), None)
probe = (c.get("observatory") or {}).get("probeURL", "")
if not bal or not probe or not bal.get("fallbackTag"):
    say(err="this door has no automatic choice yet")
shape = next((o for o in mine if via(o) in T and o["protocol"] == "vless"), None)      # our own encrypted line that goes inside an outbound of somebody else
def pair(n, out):
    out = dict(out)
    if shape is None:
        out["tag"] = "e-%d" % n
        return [out]
    o = json.loads(json.dumps(shape)); o["tag"] = "e-%d" % n; o["streamSettings"]["sockopt"]["dialerProxy"] = "x-%d" % n; out["tag"] = "x-%d" % n
    return [o, out]
def beats():
    try:
        v = json.load(urllib.request.urlopen("http://" + c["metrics"]["listen"] + "/debug/vars", timeout=4)).get("observatory") or {}
        return [t for t, x in v.items() if x.get("alive")]
    except (KeyError, OSError, ValueError):
        return None
def again():
    # a stop that waits for the open connections took 25 to 38 seconds on a busy door, and nobody gets in meanwhile; Xray keeps nothing, so it is ended at once
    try:
        sh("systemctl", "kill", "-s", "KILL", U); sh("systemctl", "restart", U)
    except subprocess.TimeoutExpired:
        pass      # (the look below says whether it runs)
def check(f):
    r = sh(D + "xray", "run", "-test", "-c", f)
    return "" if r.returncode == 0 else ((r.stdout + r.stderr).strip().splitlines() or ["refused"])[-1][-200:]
def write():
    before = beats()
    c["metrics"] = {"tag": "nk-metrics", "listen": M}; c["stats"] = {}
    c.setdefault("policy", {}).setdefault("system", {}).update(statsOutboundUplink=True, statsOutboundDownlink=True)
    new, old = D + "panel-new.json", D + "config.before-panel.json"
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(c, f)
    bad = check(new)
    if bad:
        os.remove(new); say(err="Xray refused it: " + bad)
    if not os.path.exists(D + "config.first-panel.json"):
        shutil.copy2(D + "config.json", D + "config.first-panel.json")
    shutil.copy2(D + "config.json", old); os.replace(new, D + "config.json"); again()
    end = time.time() + 40
    while time.time() < end:
        time.sleep(1.5); now = beats()
        if now:
            return say(ok=True)
        if not before and time.time() > end - 30:      # (nothing answered before either, or the door was too full to say: then the change cannot make it worse, and a new outbound is the cure; it stays when the door runs)
            break
    if not before and sh("systemctl", "is-active", "--quiet", U).returncode == 0:
        return say(ok=True)
    shutil.copy2(old, D + "config.json"); again()
    say(err="nothing answered after the change, so the door was put back as it was")
w = P["do"]
if w == "try":
    u = urllib.parse.urlsplit(probe); t = {"log": {"loglevel": "none"}, "outbounds": pair(1, P["out"]),
        "inbounds": [{"tag": "t", "listen": "127.0.0.1", "port": TRY, "protocol": "dokodemo-door", "settings": {"address": u.hostname, "port": u.port or 80, "network": "tcp"}}]}
    fd, f = tempfile.mkstemp(suffix=".json", dir="/run")
    with os.fdopen(fd, "w") as h:
        json.dump(t, h)
    x = None
    try:
        bad = check(f)
        if bad:
            say(err="Xray refused it: " + bad)
        x = subprocess.Popen([D + "xray", "run", "-c", f], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); time.sleep(1.5)
        for _ in range(3):
            r = sh("curl", "-s", "-o", "/dev/null", "-m", "9", "-w", "%{http_code} %{time_total}", "http://127.0.0.1:%d/" % TRY).stdout.split()
            if r and r[0] != "000":
                say(ok=True, ms=round(float(r[1]) * 1000))
        say(ok=False)
    finally:
        if x:
            x.terminate(); x.wait()
        os.remove(f)
hit = next((o for o in mine if key(o) == P.get("key")), None)
if w == "add":
    k = key(P["out"]); hit = next((o for o in mine if key(o) == k), None)
    n = int(hit["tag"][2:]) if hit else max([int(o["tag"][2:]) for o in mine if o["tag"][2:].isdigit()] + [0]) + 1
    gone = {hit["tag"], via(hit)} if hit else set()
    c["outbounds"] = [o for o in O if o.get("tag") not in gone] + pair(n, P["out"]); write()
if w in ("on", "off", "drop"):
    if not hit:
        say(ok=True, same=True)
    if w == "drop":
        gone = {hit["tag"], via(hit)}; c["outbounds"] = [o for o in O if o.get("tag") not in gone]
    else:
        t = ("e-" if w == "on" else "z-") + hit["tag"][2:]
        if t == hit["tag"]:
            say(ok=True, same=True)
        hit["tag"] = t
    write()
if w in ("switch", "share", "ready"):
    s = {"switch": "leastPing", "share": "roundRobin"}.get(w) or bal["strategy"]["type"]
    if bal["strategy"]["type"] == s and (c.get("metrics") or {}).get("listen") == M:
        say(ok=True, same=True)
    bal["strategy"] = {"type": s}; write()
say(err="unknown")
NKPY
""", {"B64": r"^[A-Za-z0-9+/=]{4,20000}$"}),
    # a new server that is to carry a DNS tunnel (services/replace.py, 1.69.440): the system's own resolver gives up port 53 and the UDP buffers are made big enough for one shared socket
    "dnstun_prep": (r"""mkdir -p /etc/systemd/resolved.conf.d
printf '[Resolve]\\nDNSStubListener=no\\n' > /etc/systemd/resolved.conf.d/nikatel-dns.conf
if [ -L /etc/resolv.conf ] && systemctl is-active -q systemd-resolved; then ln -sfn /run/systemd/resolve/resolv.conf /etc/resolv.conf; systemctl restart systemd-resolved; fi
printf 'net.core.rmem_default = 8388608\\nnet.core.wmem_default = 8388608\\nnet.core.netdev_max_backlog = 16384\\n' > /etc/sysctl.d/99-nikatel-dns.conf
sysctl -q -p /etc/sysctl.d/99-nikatel-dns.conf || true
sleep 1
echo "BUSY $(ss -H -lun 'sport = :53' 2>/dev/null | awk '{print $4}' | tr '\\n' ' ')"
""", {}),
    # the own services of a server move to its new machine (services/replace.py `_carry`): packed on the old one with its units stopped, unpacked and started on the new one
    "carry_pack": (r"""cd /; L=""; for p in @PATHS@; do [ -e "$p" ] && L="$L ${p#/}"; done
[ -n "$L" ] || { echo "PACK empty"; exit 0; }
for u in @UNITS@; do systemctl stop "$u" 2>/dev/null; done
umask 077
if tar -czf /root/nikatel-carry.tgz $L; then echo "PACK $(stat -c %s /root/nikatel-carry.tgz)"; else echo "PACK failed"; fi
""", {"PATHS": r"^((/[A-Za-z0-9_@-][A-Za-z0-9._@-]*)+( (/[A-Za-z0-9_@-][A-Za-z0-9._@-]*)+){0,79})?$", "UNITS": r"^([A-Za-z0-9][A-Za-z0-9._@-]{0,63}\.(service|timer)( [A-Za-z0-9][A-Za-z0-9._@-]{0,63}\.(service|timer)){0,39})?$"}),
    "carry_unpack": (r"""export DEBIAN_FRONTEND=noninteractive
M=""; for p in @PACKAGES@; do dpkg -s "$p" >/dev/null 2>&1 || M="$M $p"; done
if [ -n "$M" ]; then apt-get update -qq >/dev/null 2>&1; apt-get install -y -qq $M >/dev/null 2>&1 || { echo "UNPACK packages-failed"; exit 0; }; fi
for u in @USERS@; do id "$u" >/dev/null 2>&1 || useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$u"; done
tar -xzpf /root/nikatel-carry.tgz -C / --no-overwrite-dir || { echo "UNPACK tar-failed"; exit 0; }
rm -f /root/nikatel-carry.tgz
systemctl daemon-reload
for u in @UNITS@; do systemctl enable -q --now "$u" 2>/dev/null; done
sleep 10
for u in @UNITS@; do echo "UNIT $u $(systemctl is-active "$u")"; done
echo "UNPACK done"
""", {"PACKAGES": r"^([a-z0-9][a-z0-9.+-]{0,63}( [a-z0-9][a-z0-9.+-]{0,63}){0,39})?$", "USERS": r"^([a-z_][a-z0-9_-]{0,31}( [a-z_][a-z0-9_-]{0,31}){0,9})?$", "UNITS": r"^([A-Za-z0-9][A-Za-z0-9._@-]{0,63}\.(service|timer)( [A-Za-z0-9][A-Za-z0-9._@-]{0,63}\.(service|timer)){0,39})?$"}),
    "carry_off": (r"""for u in @UNITS@; do systemctl disable -q --now "$u" 2>/dev/null; done; rm -f /root/nikatel-carry.tgz; echo OFF
""", {"UNITS": r"^([A-Za-z0-9][A-Za-z0-9._@-]{0,63}\.(service|timer)( [A-Za-z0-9][A-Za-z0-9._@-]{0,63}\.(service|timer)){0,39})?$"}),
    "carry_back": (r"""for u in @UNITS@; do systemctl start "$u" 2>/dev/null; done; rm -f /root/nikatel-carry.tgz; echo BACK
""", {"UNITS": r"^([A-Za-z0-9][A-Za-z0-9._@-]{0,63}\.(service|timer)( [A-Za-z0-9][A-Za-z0-9._@-]{0,63}\.(service|timer)){0,39})?$"}),
    # the DETOUR of an Iran server that is cut from abroad (services/detour.py, 1.69.353; the owner, 2026-12-08: "automate that way in the Doctor too"): the users still reach the server and the server still
    # reaches the other Iran servers, so a connection that arrives on a users' port is sent on by the KERNEL to the same port of a server that has its line, where the temporary tunnel listens. Three chains of
    # its own: NKDET_PRE in the NAT table, jumped to from the TOP of PREROUTING (`-p tcp --dport <users' port> -j DNAT --to-destination <address>:<port>` - above a lane, a trident or a handover of the same
    # port: the server's own tunnel is down), NKDET_POST from POSTROUTING (`-m conntrack --ctstate DNAT -j MASQUERADE`: the healthy server answers to this server, which answers the user) and NKDET_FWD from
    # FORWARD (an accept for what was detoured and its answers: a closed FORWARD chain would drop it). net.ipv4.ip_forward is switched on when it was off (and left on). A target that does not answer from this
    # server (one TCP connect, four seconds) gets NO rule: a detour into nothing would be worse than the wait for the DNS. A port that has a rule gets the new one first and loses the old one after. Only the
    # first packet of a connection meets the NAT table: a connection that is open is never touched. No boot unit: after a reboot nothing is detoured (the safe state); the panel puts it again while the server
    # is still cut. MAP: "<users' port>:<IPv4 address>:<port there>,...". "DETOUR_ON <port rules in the chain> <targets that did not answer, comma separated, or ->" / "DETOUR_FAIL <why>".
    "detour_on": (r"""map='@MAP@'; tag=nikatel-detour
command -v iptables >/dev/null 2>&1 || { echo "DETOUR_FAIL this server has no iptables"; exit 0; }
W=""; iptables -w -t nat -S PREROUTING >/dev/null 2>&1 && W="-w"
ipt() { iptables $W "$@"; }
good=""; bad=""
for e in $(echo "$map" | tr ',' ' '); do h=$(echo "$e" | cut -d: -f2); q=$(echo "$e" | cut -d: -f3)
  if timeout 4 bash -c "exec 3<>/dev/tcp/$h/$q" 2>/dev/null; then good="$good $e"; else bad="$bad,$h:$q"; fi
done
bad=${bad#,}
[ -n "$good" ] || { echo "DETOUR_ON $(ipt -t nat -S NKDET_PRE 2>/dev/null | grep -c -- '-j DNAT') ${bad:--}"; exit 0; }
if [ "$(cat /proc/sys/net/ipv4/ip_forward 2>/dev/null)" != 1 ]; then sysctl -qw net.ipv4.ip_forward=1 2>/dev/null || echo 1 > /proc/sys/net/ipv4/ip_forward 2>/dev/null; fi
[ "$(cat /proc/sys/net/ipv4/ip_forward 2>/dev/null)" = 1 ] || { echo "DETOUR_FAIL forwarding could not be switched on"; exit 0; }
ipt -t nat -N NKDET_PRE 2>/dev/null; ipt -t nat -N NKDET_POST 2>/dev/null; ipt -N NKDET_FWD 2>/dev/null
for e in $good; do p=$(echo "$e" | cut -d: -f1); h=$(echo "$e" | cut -d: -f2); q=$(echo "$e" | cut -d: -f3)
  ipt -C NKDET_FWD -d "$h" -m conntrack --ctstate DNAT -m comment --comment $tag -j ACCEPT 2>/dev/null || ipt -A NKDET_FWD -d "$h" -m conntrack --ctstate DNAT -m comment --comment $tag -j ACCEPT
  ipt -C NKDET_FWD -s "$h" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment $tag -j ACCEPT 2>/dev/null || ipt -A NKDET_FWD -s "$h" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment $tag -j ACCEPT
  ipt -t nat -C NKDET_POST -p tcp -d "$h" --dport "$q" -m conntrack --ctstate DNAT -m comment --comment $tag -j MASQUERADE 2>/dev/null || ipt -t nat -A NKDET_POST -p tcp -d "$h" --dport "$q" -m conntrack --ctstate DNAT -m comment --comment $tag -j MASQUERADE
  if ! ipt -t nat -C NKDET_PRE -p tcp --dport "$p" -m comment --comment $tag -j DNAT --to-destination "$h:$q" 2>/dev/null; then
    ipt -t nat -I NKDET_PRE 1 -p tcp --dport "$p" -m comment --comment $tag -j DNAT --to-destination "$h:$q" || { echo "DETOUR_FAIL the kernel did not take the rule for port $p"; exit 0; }
    ipt -t nat -S NKDET_PRE 2>/dev/null | grep -- "--dport $p " | grep -v -- "--to-destination $h:$q\$" | sed 's/^-A /-D /' | tr -d '"' | while read -r r; do ipt -t nat $r; done
  fi
done
ipt -C FORWARD -m comment --comment $tag -j NKDET_FWD 2>/dev/null || ipt -I FORWARD 1 -m comment --comment $tag -j NKDET_FWD
ipt -t nat -C POSTROUTING -m comment --comment $tag -j NKDET_POST 2>/dev/null || ipt -t nat -I POSTROUTING 1 -m comment --comment $tag -j NKDET_POST
ipt -t nat -C PREROUTING -m comment --comment $tag -j NKDET_PRE 2>/dev/null || ipt -t nat -I PREROUTING 1 -m comment --comment $tag -j NKDET_PRE || { echo "DETOUR_FAIL the kernel did not take the jump"; exit 0; }
echo "DETOUR_ON $(ipt -t nat -S NKDET_PRE 2>/dev/null | grep -c -- '-j DNAT') ${bad:--}"
""", {"MAP": r"^\d{1,5}:\d{1,3}(\.\d{1,3}){3}:\d{1,5}(,\d{1,5}:\d{1,3}(\.\d{1,3}){3}:\d{1,5}){0,59}$"}),

    # the way a detour ends. PARK=1: the rules of the given users' ports are taken out of NKDET_PRE - new connections stay on this server, and the ones that are open keep running through the healthy server
    # (the chains, the jumps and the MASQUERADE stay; the jump keeps PREROUTING from becoming empty - deleting the LAST rule of a NAT chain makes the kernel forget the translation of every open connection,
    # see the lanes). PARK=0 (PORTS "0"): everything of the detour leaves the server. "DETOUR_OFF <port rules left> <lines of the tables that still name the detour>".
    "detour_off": (r"""ports='@PORTS@'; park='@PARK@'; tag=nikatel-detour
if command -v iptables >/dev/null 2>&1; then
  W=""; iptables -w -t nat -S PREROUTING >/dev/null 2>&1 && W="-w"
  ipt() { iptables $W "$@"; }
  if [ "$park" = 1 ]; then
    for p in $(echo "$ports" | tr ',' ' '); do
      ipt -t nat -S NKDET_PRE 2>/dev/null | grep -- "--dport $p " | sed 's/^-A /-D /' | tr -d '"' | while read -r r; do ipt -t nat $r; done
    done
  else
    while ipt -t nat -C PREROUTING -m comment --comment $tag -j NKDET_PRE 2>/dev/null; do ipt -t nat -D PREROUTING -m comment --comment $tag -j NKDET_PRE || break; done
    while ipt -t nat -C POSTROUTING -m comment --comment $tag -j NKDET_POST 2>/dev/null; do ipt -t nat -D POSTROUTING -m comment --comment $tag -j NKDET_POST || break; done
    while ipt -C FORWARD -m comment --comment $tag -j NKDET_FWD 2>/dev/null; do ipt -D FORWARD -m comment --comment $tag -j NKDET_FWD || break; done
    ipt -t nat -F NKDET_PRE 2>/dev/null; ipt -t nat -X NKDET_PRE 2>/dev/null; ipt -t nat -F NKDET_POST 2>/dev/null; ipt -t nat -X NKDET_POST 2>/dev/null; ipt -F NKDET_FWD 2>/dev/null; ipt -X NKDET_FWD 2>/dev/null
  fi
fi
echo "DETOUR_OFF $(iptables -t nat -S NKDET_PRE 2>/dev/null | grep -c -- '-j DNAT') $( (iptables -t nat -S; iptables -S) 2>/dev/null | grep -c NKDET)"
""", {"PORTS": r"^(0|[1-9]\d{0,4}(,[1-9]\d{0,4}){0,59})$", "PARK": r"^[01]$"}),

    # the SPEED CAP of a crowded Iran server (services/speedcap.py, 1.69.352; the owner, 2026-12-08: "limit the speeds if it takes that"): every CONNECTION of a user is held to a rate while the CPU of the server is
    # full. One chain of its own, NKCAP, in the mangle table, jumped to from POSTROUTING (the packets that leave the server from a users' port - answered by a program on the server or forwarded by the kernel: at
    # POSTROUTING the reply of a forwarded connection carries the users' port as its source again). A rule: `-p tcp -m multiport --sports <users' ports> -m hashlimit --hashlimit-above <RATE>kb/s --hashlimit-mode
    # dstip,dstport -j DROP` - one bucket for every address AND port of a user (one connection; never one per address: the mobile operators put hundreds of customers behind one address). A packet over the rate is
    # dropped and TCP slows the connection down by itself; nothing is reset, nobody is cut. Download only. The chain is replaced in ONE iptables-restore transaction (flush + the new rules: never a moment without
    # the cap or with half of it; a mistake in the text leaves the old chain as it was); the name of the hashlimit table carries the rate, so a new rate is a new table. No boot unit: after a reboot there is no cap
    # (the safe state) and the panel puts it again if the server is still full. RATE / BURST: units of 1024 bytes (a second); PORTS: "p,p,...;p,p,..." - one rule per group of at most 15 ports.
    # "SPEEDCAP_ON <rate> <rules in the chain>" / "SPEEDCAP_FAIL <why>".
    "speedcap_on": (r"""rate='@RATE@'; burst='@BURST@'; groups='@PORTS@'; ch=NKCAP; tag=nikatel-speedcap
command -v iptables >/dev/null 2>&1 && command -v iptables-restore >/dev/null 2>&1 || { echo "SPEEDCAP_FAIL this server has no iptables-restore"; exit 0; }
W=""; iptables -w -t mangle -S POSTROUTING >/dev/null 2>&1 && W="-w"
RW=""; iptables-restore --help 2>&1 | grep -q -- '--wait' && RW="--wait=10"
ipt() { iptables $W "$@"; }
rules=$(echo "$groups" | tr ';' '\n' | while read -r g; do
  [ -n "$g" ] && echo "-A $ch -p tcp -m multiport --sports $g -m hashlimit --hashlimit-above ${rate}kb/s --hashlimit-burst ${burst}kb --hashlimit-mode dstip,dstport --hashlimit-name nkcap$rate --hashlimit-htable-expire 60000 -m comment --comment $tag -j DROP"
done)
err=$(printf '*mangle\n:%s - [0:0]\n-F %s\n%s\nCOMMIT\n' "$ch" "$ch" "$rules" | iptables-restore --noflush $RW 2>&1) || { echo "SPEEDCAP_FAIL the kernel did not take the rules: $(echo "$err" | grep -v '^Try' | head -n 1 | cut -c1-120)"; exit 0; }
ipt -t mangle -C POSTROUTING -m comment --comment $tag -j $ch 2>/dev/null || ipt -t mangle -A POSTROUTING -m comment --comment $tag -j $ch || { ipt -t mangle -F $ch; ipt -t mangle -X $ch; echo "SPEEDCAP_FAIL the kernel did not take the jump"; exit 0; }
echo "SPEEDCAP_ON $rate $(ipt -t mangle -S $ch 2>/dev/null | grep -c -- '-j DROP')"
""", {"RATE": r"^[1-9]\d{1,5}$", "BURST": r"^[1-9]\d{1,6}$", "PORTS": r"^\d{1,5}(,\d{1,5}){0,14}(;\d{1,5}(,\d{1,5}){0,14}){0,39}$"}),

    # the cap is taken off: the jump first (from that moment no packet meets a rule), then the chain. "SPEEDCAP_OFF <lines of the mangle table that still name the chain> <packets the rules dropped while they stood>".
    "speedcap_off": (r"""ch=NKCAP; tag=nikatel-speedcap; drops=0
if command -v iptables >/dev/null 2>&1; then
  W=""; iptables -w -t mangle -S POSTROUTING >/dev/null 2>&1 && W="-w"
  ipt() { iptables $W "$@"; }
  drops=$(ipt -t mangle -nvxL $ch 2>/dev/null | awk '$3 == "DROP" { n += $1 } END { print n + 0 }')
  while ipt -t mangle -C POSTROUTING -m comment --comment $tag -j $ch 2>/dev/null; do ipt -t mangle -D POSTROUTING -m comment --comment $tag -j $ch || break; done
  ipt -t mangle -F $ch 2>/dev/null; ipt -t mangle -X $ch 2>/dev/null
fi
echo "SPEEDCAP_OFF $(iptables -t mangle -S 2>/dev/null | grep -c NKCAP) $drops"
""", {}),

    # RPS on or off for one network card: the steering mask goes to all cores (up to 32), a boot unit keeps it; off puts everything back
    "rps_set": (r"""set -e
cat > /usr/local/sbin/nikatel-rps <<'EOS'
#!/bin/bash
IF="$1"; MODE="$2"; N=$(nproc); [ "$N" -gt 32 ] && N=32
if [ "$MODE" = on ]; then MASK=$(printf '%x' $(( (1<<N) - 1 ))); CNT=4096; ENT=32768; else MASK=0; CNT=0; ENT=0; fi
for q in /sys/class/net/$IF/queues/rx-*; do [ -d "$q" ] || continue; echo $MASK > $q/rps_cpus; echo $CNT > $q/rps_flow_cnt 2>/dev/null || true; done
sysctl -qw net.core.rps_sock_flow_entries=$ENT || true
EOS
chmod 755 /usr/local/sbin/nikatel-rps
cat > /etc/systemd/system/nikatel-rps.service <<'EOS'
[Unit]
Description=Nikatel RPS (network packets on all cores) for @IFACE@
After=network-online.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/nikatel-rps @IFACE@ on
ExecStop=/usr/local/sbin/nikatel-rps @IFACE@ off
[Install]
WantedBy=multi-user.target
EOS
systemctl daemon-reload
if [ '@MODE@' = on ]; then systemctl enable --now nikatel-rps.service >/dev/null 2>&1 || /usr/local/sbin/nikatel-rps @IFACE@ on; echo "RPS on @IFACE@ ($(cat /sys/class/net/@IFACE@/queues/rx-0/rps_cpus))"; else systemctl disable --now nikatel-rps.service >/dev/null 2>&1 || true; /usr/local/sbin/nikatel-rps @IFACE@ off; echo "RPS off @IFACE@"; fi
""", {"IFACE": r"^[A-Za-z0-9_.-]{1,15}$", "MODE": r"^(on|off)$"}),

    # restart systemd units, one after the other, report each state afterwards
    "restart_units": (r"""for u in @UNITS@; do systemctl restart "$u" 2>/dev/null; sleep 1; echo "UNIT $u $(systemctl is-active "$u" 2>/dev/null || echo unknown)"; done
""", {"UNITS": _UNITS}),

    # write one file (base64 payload) atomically into an allowed directory
    "put_file": (r"""set -e; mkdir -p "$(dirname '@PATH@')"; echo '@B64@' | base64 -d > '@PATH@.nikatel-tmp'; chmod @MODE@ '@PATH@.nikatel-tmp'; mv -f '@PATH@.nikatel-tmp' '@PATH@'; echo "WROTE @PATH@"
""", {"PATH": _PATH, "B64": _B64, "MODE": r"^0[67][0145][0145]$"}),

    # the public status page of the configs (services/statuspage.py, 1.69.369): ONE of its files (the page, its document, its two font files) into a folder under /var/www of a web server (no dot in a folder name, so no "..";
    # written beside and moved, so a visitor never reads half a file; readable by the web server). "WROTE <path>".
    "web_put": (r"""set -e; mkdir -p "$(dirname '@PATH@')"; echo '@B64@' | base64 -d > '@PATH@.nikatel-tmp'; chmod 0644 '@PATH@.nikatel-tmp'; mv -f '@PATH@.nikatel-tmp' '@PATH@'; echo "WROTE @PATH@"
A="$(dirname '@PATH@')/ask.state"; case '@PATH@' in */data.js) [ -f "$A" ] && [ ! -L "$A" ] && { printf 'ASK '; head -c 8000 "$A" | base64 -w0; echo; };; esac; true
""", {"PATH": r"^/var/www/[A-Za-z0-9_-]{1,60}(/[A-Za-z0-9_-]{1,60}){0,3}/(index\.html|data\.js|answer\.state|vazirmatn-(arabic|latin)\.woff2)$", "B64": _B64}),

    # the GAMING DNS (services/gamedns.py, 1.69.373). `gdns_put`: ONE of its files into /etc/nikatel-gdns (the program, the customer's page, the document of a node, the settings of an exit), readable by
    # root only (the document holds the hashes of the customers' keys), written beside and moved so the service never reads half a file. "WROTE <file>".
    "gdns_put": (r"""set -e; umask 077; mkdir -p /etc/nikatel-gdns; echo '@B64@' | base64 -d > '/etc/nikatel-gdns/@FILE@.nikatel-tmp'; mv -f '/etc/nikatel-gdns/@FILE@.nikatel-tmp' '/etc/nikatel-gdns/@FILE@'; echo "WROTE @FILE@"
""", {"FILE": r"^(node\.py|page\.html|state\.json|exit\.json|front\.json|tls\.pem)$", "B64": _B64}),

    # `gdns_unit`: the service of the node (on an Iran server: DNS on 53, the games on 80 and 443 of its own address) or of the exit (abroad: one port on the inner address of a link) or of the front (abroad: 80 and 443 of its own address), written, enabled and
    # (re)started. It may write nothing but its own state and run folders. "GDNS_UNIT <role> <active|...>".
    "gdns_unit": (r"""R='@ROLE@'; U=nikatel-gdns; D=nikatel-gdns; [ "$R" = exit ] && U=nikatel-gdns-exit; [ "$R" = front ] && U=nikatel-gdns-front && D=$U
[ -s /etc/nikatel-gdns/node.py ] || { echo "GDNS_UNIT $R failed the program is not on this server"; exit 0; }
cat > /etc/systemd/system/$U.service <<UNIT
[Unit]
Description=Nikatel gaming DNS ($R)
After=network-online.target
Wants=network-online.target

[Service]
Environment=NK_GDNS_RUN=/run/$D
Environment=NK_GDNS_VAR=/var/lib/$D
ExecStart=/usr/bin/python3 /etc/nikatel-gdns/node.py $R
Restart=always
RestartSec=3
LimitNOFILE=65536
StateDirectory=$D
RuntimeDirectory=$D
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload; systemctl enable $U >/dev/null 2>&1 || true; systemctl restart $U 2>&1 | tail -2; sleep 2; echo "GDNS_UNIT $R $(systemctl is-active $U 2>/dev/null || echo unknown)"
""", {"ROLE": r"^(node|exit|front)$"}),

    # `gdns_remove`: one of the three services off this server; the files go when none is left. "GDNS_REMOVED <role>".
    "gdns_remove": (r"""R='@ROLE@'; U=nikatel-gdns; [ "$R" = exit ] && U=nikatel-gdns-exit; [ "$R" = front ] && U=nikatel-gdns-front
systemctl disable --now $U >/dev/null 2>&1 || true; rm -f /etc/systemd/system/$U.service; systemctl daemon-reload
[ -f /etc/systemd/system/nikatel-gdns.service ] || [ -f /etc/systemd/system/nikatel-gdns-exit.service ] || [ -f /etc/systemd/system/nikatel-gdns-front.service ] || rm -rf /etc/nikatel-gdns /var/lib/nikatel-gdns
echo "GDNS_REMOVED $R"
""", {"ROLE": r"^(node|exit|front)$"}),

    # the exit of the Google AI sites (services/googleexit.py, 1.69.358): it leaves with the other address of its server from now on. The new config is tested before it is used and the old one is put back when the service does not
    # come up. "GEXIT_USE ok <way>" or "GEXIT_USE failed <why>". The same way again = a restart of the service.
    "gexit_use": (r"""C=/etc/nikatel-gexit/config.json; X=/usr/local/bin/nikatel-xray; [ -f $C ] || { echo "GEXIT_USE failed there is no exit on this server"; exit 0; }
umask 077; rm -f /etc/nikatel-gexit/new.json; cp -p $C $C.prev
python3 - '@WAY@' <<'PY'
import json, os, sys
c = "/etc/nikatel-gexit/config.json"
d = json.load(open(c))
w = {"v4": "UseIPv4", "v6": "UseIPv6"}[sys.argv[1]]
for o in d["outbounds"]:
    if o.get("protocol") == "freedom":
        o.setdefault("settings", {})["domainStrategy"] = w
d.setdefault("dns", {})["queryStrategy"] = w
json.dump(d, open("/etc/nikatel-gexit/new.json", "w"), indent=1)
PY
[ -s /etc/nikatel-gexit/new.json ] && $X run -test -c /etc/nikatel-gexit/new.json >/dev/null 2>&1 || { rm -f /etc/nikatel-gexit/new.json; echo "GEXIT_USE failed the new config does not pass its test"; exit 0; }
mv -f /etc/nikatel-gexit/new.json $C; systemctl restart nikatel-gexit; sleep 2
if [ "$(systemctl is-active nikatel-gexit)" = active ]; then echo "GEXIT_USE ok @WAY@"; else mv -f $C.prev $C; systemctl restart nikatel-gexit; echo "GEXIT_USE failed the service did not come up with it: the old config is back"; fi
""", {"WAY": r"^v[46]$"}),

    # who may reach that exit: the addresses of the panel's own servers, nobody else. The list is kept in a file the service reads at every start; the rules are put again now. "GEXIT_ALLOW <addresses>".
    "gexit_allow": (r"""[ -f /etc/nikatel-gexit/config.json ] || { echo "GEXIT_ALLOW failed there is no exit on this server"; exit 0; }
umask 077; echo '@IPS@' > /etc/nikatel-gexit/allow
cat > /etc/nikatel-gexit/fw.sh <<'FW'
#!/bin/bash
# only the servers of the panel may reach the exit of the Google AI sites (written by the panel: services/googleexit.py)
P=$(grep -m1 -oE '"port": [0-9]+' /etc/nikatel-gexit/config.json | grep -oE '[0-9]+'); N=nikatel-gexit
for p in tcp udp; do
  iptables -C INPUT -p $p --dport $P -j DROP -m comment --comment $N 2>/dev/null || iptables -A INPUT -p $p --dport $P -j DROP -m comment --comment $N
  for ip in $(cat /etc/nikatel-gexit/allow); do iptables -C INPUT -p $p --dport $P -s $ip -j ACCEPT -m comment --comment $N 2>/dev/null || iptables -I INPUT 1 -p $p --dport $P -s $ip -j ACCEPT -m comment --comment $N; done
done
iptables -S INPUT | grep -- "--comment $N" | grep -- '-j ACCEPT' | while read -r a ch rest; do ip=$(echo "$rest" | grep -oE -- '-s [0-9.]+' | cut -d' ' -f2); grep -qwF -- "$ip" /etc/nikatel-gexit/allow || iptables -D $ch $rest; done
FW
bash /etc/nikatel-gexit/fw.sh && echo "GEXIT_ALLOW $(wc -w < /etc/nikatel-gexit/allow)"
""", {"IPS": r"^\d{1,3}(\.\d{1,3}){3}( \d{1,3}(\.\d{1,3}){3}){0,99}$"}),

    # (re)load systemd, enable and restart one unit, report its state
    "unit_enable_restart": (r"""systemctl daemon-reload; systemctl enable '@UNIT@' >/dev/null 2>&1 || true; systemctl restart '@UNIT@' 2>&1 | tail -2; sleep 2; echo "UNIT @UNIT@ $(systemctl is-active '@UNIT@' 2>/dev/null || echo unknown)"
""", {"UNIT": _UNIT1}),

    # who listens on a TCP port of this server: the pid, the process name and the systemd unit it runs in (read-only). Used by the Create tunnel check to tell a DEAD tunnel of ours from a real service.
    "port_owner": (r"""p='@PORT@'; l=$(ss -ltnpH "( sport = :$p )" 2>/dev/null | head -1)
pid=$(echo "$l" | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2); comm=$(echo "$l" | grep -o 'users:(("[^"]*"' | sed 's/users:(("//; s/"//')
unit=""; [ -n "$pid" ] && unit=$(grep -o '[A-Za-z0-9@._-]*\.service' /proc/$pid/cgroup 2>/dev/null | tail -1)
echo "OWNER ${pid:--} ${comm:--} ${unit:--}"
""", {"PORT": r"^\d{1,5}$"}),

    # remove ONE Iran-side backhaul server unit and its config (a dead tunnel that holds a port a new tunnel needs); the panel has checked that nobody is connected to it
    "remove_backhaul_unit": (r"""u='@UNIT@'; c="${u#backhaul-iran-}"; c="${c%.service}"
systemctl disable --now "$u" >/dev/null 2>&1 || true; rm -f "/etc/systemd/system/$u" "/etc/backhaul/iran-$c.toml"; systemctl daemon-reload; echo "REMOVED $u"
""", {"UNIT": r"^backhaul-iran-(tcp|tcpmux|wsmux|wssmux)-\d{1,5}\.service$"}),

    # Backhaul over TLS WebSocket (wssmux / wss): the server side needs a certificate; a self-signed one, made once per tunnel, is enough (the client does not verify it)
    "backhaul_tls": (r"""set -e; n='@NAME@'; mkdir -p /etc/backhaul
[ -s "/etc/backhaul/$n.crt" ] && [ -s "/etc/backhaul/$n.key" ] || openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=$n" -keyout "/etc/backhaul/$n.key" -out "/etc/backhaul/$n.crt" >/dev/null 2>&1
chmod 600 "/etc/backhaul/$n.key"; echo "TLS_OK $n"
""", {"NAME": _TNAME}),

    # remove everything a tunnel of ours left on a server: units, scripts, configs, the link interface (GRE, GRE inside UDP or WireGuard) and the WireGuard key of the tunnel
    "remove_tunnel_files": (r"""n='@NAME@'; p='@PORT@'; tr='@TRANSPORT@'
f="/usr/local/sbin/nikatel-gre-down-$n"; [ -f "$f" ] && sed -i 's/grep -- "--comment \$TAG" |/grep -F -- "--comment $TAG " |/g' "$f"; true
systemctl disable --now "nikatel-gre-check-$n.timer" >/dev/null 2>&1 || true
systemctl disable --now "nikatel-gre-$n.service" >/dev/null 2>&1 || true
[ -x "/usr/local/sbin/nikatel-gre-down-$n" ] && "/usr/local/sbin/nikatel-gre-down-$n" || true
for u in "backhaul-iran-$tr-$p.service" "backhaul-kharej-$tr-$p.service"; do systemctl disable --now "$u" >/dev/null 2>&1 || true; rm -f "/etc/systemd/system/$u"; done
rm -f "/etc/backhaul/iran-$tr-$p.toml" "/etc/backhaul/kharej-$tr-$p.toml" "/etc/backhaul/$n.crt" "/etc/backhaul/$n.key"
rm -f "/etc/systemd/system/nikatel-gre-$n.service" "/etc/systemd/system/nikatel-gre-check-$n.service" "/etc/systemd/system/nikatel-gre-check-$n.timer"
rm -f "/usr/local/sbin/nikatel-gre-up-$n" "/usr/local/sbin/nikatel-gre-down-$n" "/usr/local/sbin/nikatel-gre-check-$n"
systemctl daemon-reload; ip tunnel del "$n" 2>/dev/null || true
systemctl disable --now "nikatel-ipsec-sock-$n.service" >/dev/null 2>&1 || true
systemctl disable --now "nikatel-carrier-$n.service" >/dev/null 2>&1 || true
rm -f "/etc/systemd/system/nikatel-carrier-$n.service" "/etc/nikatel-chisel/$n.key" "/etc/nikatel-chisel/$n.crt" "/etc/nikatel-chisel/$n.tls.key" "/etc/nikatel-chisel/$n.srv.env" "/etc/nikatel-chisel/$n.cli.env"; systemctl daemon-reload
if ip -d link show "$n" 2>/dev/null | grep -qE 'wireguard|gre |gretap|ipip|xfrm|vxlan|geneve|l2tp'; then ip link del "$n" 2>/dev/null || true; fi
rm -f "/etc/nikatel/wg/$n.key" "/etc/nikatel/ipsec/$n.keys"; echo "REMOVED $n"
""", {"NAME": _TNAME, "PORT": r"^\d{1,5}$", "TRANSPORT": r"^(tcp|tcpmux|wsmux|wssmux)$"}),

    # the WARM STANDBY (services/standby.py), the handover: the users' ports of a tunnel that is cut are handed to the ports of its standby tunnel (the same two servers, shifted ports) with a NAT redirect in PREROUTING -
    # one command, about two seconds. Every rule is tagged "nikatel-standby-<standby name>" so that nothing else is touched, an ACCEPT for the shifted port is put in INPUT (a closed INPUT chain would drop what
    # was redirected), and everything can be run again (idempotent). A small script and a boot unit keep it across a reboot while the handover stands.
    # The request the panel makes ON the server (127.0.0.1) is NOT redirected: the tunnel that is cut is still judged by what it carries itself. "STANDBY_ON <name> <rules>" / "STANDBY_FAIL <why>". MAP: "<users' port>:<shifted port>,...".
    # (The redirect is put at the TOP of the chain and a rule left by the way back is removed only after that: the NAT chain is never empty in between - see standby_off.)
    "standby_on": (r"""set -e; n='@NAME@'
command -v iptables >/dev/null 2>&1 || { echo "STANDBY_FAIL this server has no iptables"; exit 0; }
cat > "/usr/local/sbin/nikatel-standby-$n" <<'EOS'
#!/bin/sh
# Nikatel warm standby '@NAME@': the users' ports (@MAP@, @PROTOS@) go to the shifted ports of the standby tunnel. `on` puts the redirects, `off` takes every rule of this standby off; both can be run again and again.
tag="nikatel-standby-@NAME@"
W=""; iptables -w -t nat -S PREROUTING >/dev/null 2>&1 && W="-w"
ipt() { iptables $W "$@"; }
each() { for pair in $(echo '@MAP@' | tr ',' ' '); do p=${pair%%:*}; s=${pair##*:}; for proto in @PROTOS@; do "$1" "$proto" "$p" "$s"; done; done; }
on_one() {
  ipt -t nat -C PREROUTING -p "$1" --dport "$2" -m comment --comment "$tag" -j REDIRECT --to-ports "$3" 2>/dev/null || ipt -t nat -I PREROUTING 1 -p "$1" --dport "$2" -m comment --comment "$tag" -j REDIRECT --to-ports "$3"
  while ipt -t nat -C PREROUTING -p "$1" --dport "$2" -m comment --comment "$tag" -j RETURN 2>/dev/null; do ipt -t nat -D PREROUTING -p "$1" --dport "$2" -m comment --comment "$tag" -j RETURN; done
  ipt -C INPUT -p "$1" --dport "$3" -m comment --comment "$tag" -j ACCEPT 2>/dev/null || ipt -I INPUT 1 -p "$1" --dport "$3" -m comment --comment "$tag" -j ACCEPT
  while ipt -C INPUT -p "$1" --dport "$3" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT 2>/dev/null; do ipt -D INPUT -p "$1" --dport "$3" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT; done
}
off_all() {
  for spec in "nat PREROUTING" "filter INPUT"; do
    set -- $spec
    ipt -t "$1" -S "$2" 2>/dev/null | grep -- "--comment \"\?$tag\"\? " | sed 's/^-A /-D /' | tr -d '"' | while read -r r; do ipt -t "$1" $r; done
  done
}
case "$1" in on) each on_one ;; off) off_all ;; *) exit 2 ;; esac
EOS
chmod 755 "/usr/local/sbin/nikatel-standby-$n"
cat > "/etc/systemd/system/nikatel-standby-$n.service" <<'EOS'
[Unit]
Description=Nikatel warm standby @NAME@ (the users' ports go to the standby tunnel)
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/nikatel-standby-@NAME@ on
ExecStop=/usr/local/sbin/nikatel-standby-@NAME@ off
[Install]
WantedBy=multi-user.target
EOS
systemctl daemon-reload
"/usr/local/sbin/nikatel-standby-$n" on
systemctl enable "nikatel-standby-$n.service" >/dev/null 2>&1 || true
echo "STANDBY_ON @NAME@ $(iptables -t nat -S PREROUTING 2>/dev/null | grep -c -- "--comment \"\?nikatel-standby-$n\"\? .*-j REDIRECT")"
""", {"NAME": _TNAME, "MAP": r"^\d{1,5}:\d{1,5}(,\d{1,5}:\d{1,5}){0,199}$", "PROTOS": r"^(tcp|udp|tcp udp)$"}),

    # the way back. PARK=1 (the users go back to the tunnel): new connections stop being redirected, and the CONNECTIONS THAT ARE OPEN STAY on the standby until they close. Measured on a kernel with nft-backed iptables: deleting the
    # last rule of the NAT chain makes the kernel forget the translation of every open connection (they are reset), so a rule of ours is PUT FIRST (a tagged RETURN at the top of the chain, harmless) and the redirect is deleted
    # after it; the same for INPUT (the accept becomes an accept of the established connections only). PARK=0 (the standby is removed): every rule of the tag is taken off, parked ones too. Either way the boot unit and the script
    # are removed, so a reboot puts nothing again. Found by the tag, so it works even when the script is gone. "STANDBY_OFF <name> <redirects left>" (PARK=0: <rules of the tag left>).
    "standby_off": (r"""n='@NAME@'; park='@PARK@'; tag="nikatel-standby-$n"
if command -v iptables >/dev/null 2>&1; then
  W=""; iptables -w -t nat -S PREROUTING >/dev/null 2>&1 && W="-w"
  ipt() { iptables $W "$@"; }
  mine() { ipt -t "$1" -S "$2" 2>/dev/null | grep -- "--comment \"\?$tag\"\? " | tr -d '"'; }
  pd() { awk '{ p = ""; d = ""; for (i = 1; i <= NF; i++) { if ($i == "-p") p = $(i + 1); if ($i == "--dport") d = $(i + 1) } if (p != "" && d != "") print p, d }' | sort -u; }
  if [ "$park" = 1 ]; then
    mine nat PREROUTING | grep -- '-j REDIRECT' | pd | while read -r p d; do
      ipt -t nat -C PREROUTING -p "$p" --dport "$d" -m comment --comment "$tag" -j RETURN 2>/dev/null || ipt -t nat -I PREROUTING 1 -p "$p" --dport "$d" -m comment --comment "$tag" -j RETURN
    done
    mine nat PREROUTING | grep -- '-j REDIRECT' | sed 's/^-A /-D /' | while read -r r; do ipt -t nat $r; done
    mine filter INPUT | grep -v conntrack | pd | while read -r p d; do
      ipt -C INPUT -p "$p" --dport "$d" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT 2>/dev/null || ipt -I INPUT 1 -p "$p" --dport "$d" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT
      while ipt -C INPUT -p "$p" --dport "$d" -m comment --comment "$tag" -j ACCEPT 2>/dev/null; do ipt -D INPUT -p "$p" --dport "$d" -m comment --comment "$tag" -j ACCEPT; done
    done
  else
    for spec in "nat PREROUTING" "filter INPUT"; do
      set -- $spec
      mine "$1" "$2" | sed 's/^-A /-D /' | while read -r r; do ipt -t "$1" $r; done
    done
  fi
fi
systemctl disable "nikatel-standby-$n.service" >/dev/null 2>&1 || true
rm -f "/etc/systemd/system/nikatel-standby-$n.service" "/usr/local/sbin/nikatel-standby-$n"
systemctl daemon-reload
if [ "$park" = 1 ]; then LEFT=$(iptables -t nat -S PREROUTING 2>/dev/null | grep -c -- "--comment \"\?$tag\"\? .*-j REDIRECT"); else LEFT=$( (iptables -t nat -S PREROUTING; iptables -t filter -S INPUT) 2>/dev/null | grep -c -- "--comment \"\?$tag\"\? "); fi
echo "STANDBY_OFF $n $LEFT"
""", {"NAME": _TNAME, "PARK": r"^[01]$"}),

    # a LANE (services/lanes.py): the warm standby of a tunnel put to work BESIDE it. On the Iran server a NAT rule per users' port sends a RANDOM share of the NEW connections to the shifted port of the standby
    # (`-m statistic --mode random --probability <share> -j REDIRECT --to-ports <shifted>`), the others go on to the tunnel; a connection that is open is never touched (the NAT table only sees the first packet of a
    # flow, and conntrack keeps what it decided). Tagged "nikatel-lane-<standby name>" - another tag than the standby's handover, which is a full redirect put ABOVE it. Idempotent; a changed share REPLACES the rule in
    # place (-R: never a gap); a lane rule that sits under a parked RETURN of the standby's way back (that RETURN would shadow it) is freed by taking that RETURN off - the lane rule keeps the chain from being empty.
    # No boot unit: after a reboot the rules are gone = everything goes to the tunnel (the safe state); the panel puts the lane again. PROB: "0.40000000" (the share of the new connections that go to the standby).
    # "LANE_ON <name> <rules>" / "LANE_FAIL <why>". MAP: "<users' port>:<shifted port>,...".
    "lane_on": (r"""n='@NAME@'; prob='@PROB@'; tag="nikatel-lane-$n"
command -v iptables >/dev/null 2>&1 || { echo "LANE_FAIL this server has no iptables"; exit 0; }
W=""; iptables -w -t nat -S PREROUTING >/dev/null 2>&1 && W="-w"
ipt() { iptables $W "$@"; }
idx() { ipt -t nat -S PREROUTING 2>/dev/null | awk -v tag="$tag" -v pr="$1" -v dp="$2" -v tgt="$3" '/^-A PREROUTING / { n++; p = ""; d = ""; c = ""; j = ""; for (i = 1; i <= NF; i++) { if ($i == "-p") p = $(i + 1); if ($i == "--dport") d = $(i + 1); if ($i == "--comment") { c = $(i + 1); gsub(/"/, "", c) } if ($i == "-j") j = $(i + 1) } if (c == tag && p == pr && d == dp && j == tgt) { print n; exit } }'; }
put() {
  spec="-p $1 --dport $2 -m statistic --mode random --probability $prob -m comment --comment $tag -j REDIRECT --to-ports $3"
  if ! ipt -t nat -C PREROUTING $spec 2>/dev/null; then
    i=$(idx "$1" "$2" REDIRECT)
    if [ -n "$i" ]; then ipt -t nat -R PREROUTING "$i" $spec; else ipt -t nat -I PREROUTING 1 $spec; fi
  fi
  ipt -t nat -C PREROUTING $spec 2>/dev/null || return 1
  while ipt -t nat -C PREROUTING -p "$1" --dport "$2" -m comment --comment "$tag" -j RETURN 2>/dev/null; do ipt -t nat -D PREROUTING -p "$1" --dport "$2" -m comment --comment "$tag" -j RETURN; done
  ipt -t nat -S PREROUTING 2>/dev/null | grep -- '--comment "\?nikatel-standby-' | grep -- "-p $1 " | grep -- "--dport $2 " | grep -- '-j RETURN' | sed 's/^-A /-D /' | tr -d '"' | while read -r r; do ipt -t nat $r; done
  ipt -C INPUT -p "$1" --dport "$3" -m comment --comment "$tag" -j ACCEPT 2>/dev/null || ipt -I INPUT 1 -p "$1" --dport "$3" -m comment --comment "$tag" -j ACCEPT
  while ipt -C INPUT -p "$1" --dport "$3" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT 2>/dev/null; do ipt -D INPUT -p "$1" --dport "$3" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT; done
}
for pair in $(echo '@MAP@' | tr ',' ' '); do p=${pair%%:*}; s=${pair##*:}; for proto in @PROTOS@; do
  put "$proto" "$p" "$s" || { echo "LANE_FAIL the kernel did not take the rule for port $p: $(iptables $W -t nat -S PREROUTING 2>&1 | tail -n 1 | cut -c1-120)"; exit 0; }
done; done
echo "LANE_ON $n $(ipt -t nat -S PREROUTING 2>/dev/null | grep -- "--comment \"\?$tag\"\? " | grep -c -- '-j REDIRECT')"
""", {"NAME": _TNAME, "PROB": r"^0\.\d{8}$", "MAP": r"^\d{1,5}:\d{1,5}(,\d{1,5}:\d{1,5}){0,199}$", "PROTOS": r"^(tcp|udp|tcp udp)$"}),

    # the way a lane ends. PARK=1: new connections stop going to the standby and the open ones STAY (the same lesson as the standby's way back: deleting the LAST rule of the NAT chain makes the kernel reset every
    # connection it translated, so a tagged RETURN is put at the top first and the redirect is deleted after it; INPUT keeps an accept of the established connections). PARK=2: the parked rules are taken off - but
    # ONLY when no connection to the shifted ports is left (ss), so nothing is reset; otherwise they stay and the panel asks again later. PARK=0: every rule of the tag goes (the standby is being removed).
    # "LANE_OFF <name> <redirects left> <rules of the tag left> <connections to the shifted ports>".
    "lane_off": (r"""n='@NAME@'; park='@PARK@'; tag="nikatel-lane-$n"; conns=0
if command -v iptables >/dev/null 2>&1; then
  W=""; iptables -w -t nat -S PREROUTING >/dev/null 2>&1 && W="-w"
  ipt() { iptables $W "$@"; }
  mine() { ipt -t "$1" -S "$2" 2>/dev/null | grep -- "--comment \"\?$tag\"\? " | tr -d '"'; }
  pd() { awk '{ p = ""; d = ""; for (i = 1; i <= NF; i++) { if ($i == "-p") p = $(i + 1); if ($i == "--dport") d = $(i + 1) } if (p != "" && d != "") print p, d }' | sort -u; }
  for sp in $(mine filter INPUT | pd | awk '{ print $2 }' | sort -u); do c=$(ss -Htn state established "( sport = :$sp )" 2>/dev/null | wc -l); conns=$((conns + c)); done
  parkit() {
    mine nat PREROUTING | grep -- '-j REDIRECT' | pd | while read -r p d; do
      ipt -t nat -C PREROUTING -p "$p" --dport "$d" -m comment --comment "$tag" -j RETURN 2>/dev/null || ipt -t nat -I PREROUTING 1 -p "$p" --dport "$d" -m comment --comment "$tag" -j RETURN
    done
    mine nat PREROUTING | grep -- '-j REDIRECT' | sed 's/^-A /-D /' | while read -r r; do ipt -t nat $r; done
    mine filter INPUT | grep -v conntrack | pd | while read -r p d; do
      ipt -C INPUT -p "$p" --dport "$d" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT 2>/dev/null || ipt -I INPUT 1 -p "$p" --dport "$d" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT
      while ipt -C INPUT -p "$p" --dport "$d" -m comment --comment "$tag" -j ACCEPT 2>/dev/null; do ipt -D INPUT -p "$p" --dport "$d" -m comment --comment "$tag" -j ACCEPT; done
    done
  }
  dropall() { for spec in "nat PREROUTING" "filter INPUT"; do set -- $spec; mine "$1" "$2" | sed 's/^-A /-D /' | while read -r r; do ipt -t "$1" $r; done; done; }
  if [ "$park" = 0 ]; then dropall
  elif [ "$park" = 2 ] && [ "$conns" = 0 ]; then dropall
  else parkit; fi
fi
echo "LANE_OFF $n $(iptables -t nat -S PREROUTING 2>/dev/null | grep -- "--comment \"\?$tag\"\? " | grep -c -- '-j REDIRECT') $( (iptables -t nat -S PREROUTING; iptables -t filter -S INPUT) 2>/dev/null | grep -c -- "--comment \"\?$tag\"\? ") $conns"
""", {"NAME": _TNAME, "PARK": r"^[012]$"}),

    # the TRIDENT (services/trident.py): the users' NEW connections are shared between the tunnel and its other strands (more tunnels of other kinds between the same two servers, on shifted ports). All the redirects of one trident
    # live in ONE chain of its own, NKTR_<10 hex of sha1(name)>, called from PREROUTING by one jump per users' port; the chain is replaced with ONE iptables-restore transaction (flush + the new rules, all or nothing: there is
    # never a moment with half of the old shares and half of the new, and a mistake in the text leaves the old chain as it was). A rule is `-m statistic --mode random --probability p -j REDIRECT --to-ports <shifted>`, p the chance
    # to be taken GIVEN that the rules above did not take the connection ("1" = no statistic match: all that is left); what no rule takes goes on to the tunnel. The NAT table sees only the first packet of a flow and conntrack
    # keeps what it decided: a connection that is open is never touched. The jumps are not removed while the trident stands, so the chain of the NAT table is never empty (deleting the LAST rule of a NAT chain makes the kernel forget
    # the translation of every open connection - measured, see lanes). INPUT gets one tagged ACCEPT per shifted port (a closed INPUT chain would drop what was redirected); the accept of a shifted port that has left the plan lets
    # only the established connections go on. No boot unit: after a reboot everything goes to the tunnel (the safe state) and the panel puts the trident again.
    # PLAN: "<proto>:<users' port>:<shifted port>:<probability>,..." in the order of the rules (the rules of one port in the order they are tried). "TRIDENT_SET <name> <redirect rules in the chain>" / "TRIDENT_FAIL <why>".
    # the RELAY strand of a Trident (services/trident.py `build_relay`): on a SECOND foreign server, a small forwarder - python3 only, nothing installed - listens on 127.0.0.1 ports and carries every connection on to the
    # tunnel's own foreign server (whose address the Iran server cannot reach any more); the relay strand's tunnel (Iran -> this server) delivers the users there. One unit per Trident, `nikatel-relay-<name>.service`,
    # enabled at boot; SPEC "<local port>:<address>:<port>,...". Put again = the unit restarted with the new SPEC. "RELAY_ON <name> <listeners>" / "RELAY_FAIL <why>".
    "relay_on": (r"""n='@NAME@'; spec='@SPEC@'; u="nikatel-relay-$n"
command -v python3 >/dev/null 2>&1 || { echo "RELAY_FAIL this server has no python3"; exit 0; }
mkdir -p /usr/local/bin
cat > /usr/local/bin/nikatel-relay.py.new <<'PY'
import asyncio, sys


async def pipe(r, w):
    try:
        while True:
            b = await r.read(65536)
            if not b:
                break
            w.write(b)
            await w.drain()
    except Exception:
        pass
    finally:
        try:
            w.close()
        except Exception:
            pass


async def handle(host, port, r, w):
    try:
        r2, w2 = await asyncio.wait_for(asyncio.open_connection(host, port), 10)
    except Exception:
        w.close()
        return
    await asyncio.gather(pipe(r, w2), pipe(r2, w))


async def main(specs):
    servers = []
    for s in specs:
        lp, host, port = s.split(":")
        servers.append(await asyncio.start_server(lambda r, w, h=host, p=int(port): handle(h, p, r, w), "127.0.0.1", int(lp), backlog=1024))
    await asyncio.gather(*(x.serve_forever() for x in servers))


asyncio.run(main(sys.argv[1].split(",")))
PY
if ! cmp -s /usr/local/bin/nikatel-relay.py.new /usr/local/bin/nikatel-relay.py 2>/dev/null; then mv -f /usr/local/bin/nikatel-relay.py.new /usr/local/bin/nikatel-relay.py; else rm -f /usr/local/bin/nikatel-relay.py.new; fi
chmod 755 /usr/local/bin/nikatel-relay.py
cat > /etc/systemd/system/$u.service <<EOF
[Unit]
Description=Nikatel Trident relay $n (a second foreign server carries the users on to the tunnel's foreign server)
After=network-online.target
[Service]
ExecStart=/usr/bin/env python3 /usr/local/bin/nikatel-relay.py $spec
Restart=always
RestartSec=2
LimitNOFILE=65536
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload; systemctl enable "$u" >/dev/null 2>&1; systemctl restart "$u" || { echo "RELAY_FAIL the unit did not start: $(systemctl status "$u" 2>&1 | tail -n 2 | cut -c1-120)"; exit 0; }
sleep 1
systemctl is-active --quiet "$u" || { echo "RELAY_FAIL the unit stopped: $(journalctl -u "$u" -n 2 --no-pager 2>/dev/null | tail -n 1 | cut -c1-120)"; exit 0; }
n_all=0; n_ok=0
for s in $(printf '%s' "$spec" | tr ',' '\n' | head -n 8); do
  h=$(printf '%s' "$s" | cut -d: -f2); p=$(printf '%s' "$s" | cut -d: -f3); n_all=$((n_all + 1))
  if timeout 4 bash -c "exec 3<>/dev/tcp/$h/$p" 2>/dev/null; then n_ok=$((n_ok + 1)); fi
done
echo "RELAY_ON $n $(ss -ltn 2>/dev/null | grep -c '127.0.0.1:') $n_ok/$n_all"
""", {"NAME": _TNAME, "SPEC": r"^\d{1,5}:\d{1,3}(\.\d{1,3}){3}:\d{1,5}(,\d{1,5}:\d{1,3}(\.\d{1,3}){3}:\d{1,5}){0,199}$"}),

    # the relay unit goes (the relay strand is removed, the tunnel's own route is open again). "RELAY_OFF <name>".
    "relay_off": (r"""n='@NAME@'; u="nikatel-relay-$n"
systemctl disable --now "$u" >/dev/null 2>&1; rm -f /etc/systemd/system/$u.service; systemctl daemon-reload
echo "RELAY_OFF $n"
""", {"NAME": _TNAME}),

    # (1.69.337) one ONWARD port of a middle foreign server (services/onward.py): 127.0.0.1:PORT is carried on to HOST:TPORT by systemd's own socket proxy, started by a socket unit - nothing is
    # installed, the bytes are moved inside the kernel, the port is never open to the world. Put again with the same values = nothing is touched (no connection is cut); with other values, or when the
    # socket is not active, the units are written and the socket restarted. "ONWARD_ON <port> <address:port> changed=<0|1> reach=<0|1>" (reach: one TCP handshake to the far port from here) / "ONWARD_FAIL <why>".
    "onward_on": (r"""p='@PORT@'; h='@HOST@'; t='@TPORT@'; u="nikatel-onward-$p"; d=/etc/systemd/system
bin=/lib/systemd/systemd-socket-proxyd; [ -x "$bin" ] || bin=/usr/lib/systemd/systemd-socket-proxyd
[ -x "$bin" ] || { echo "ONWARD_FAIL this server has no systemd-socket-proxyd"; exit 0; }
cat > "$d/$u.socket.new" <<EOF
[Unit]
Description=Nikatel onward port $p (a chained tunnel: carried on to $h:$t)
[Socket]
ListenStream=127.0.0.1:$p
Backlog=1024
NoDelay=true
[Install]
WantedBy=sockets.target
EOF
cat > "$d/$u.service.new" <<EOF
[Unit]
Description=Nikatel onward port $p -> $h:$t (a chained tunnel carries its users on to another foreign server)
Requires=$u.socket
After=network-online.target $u.socket
[Service]
LimitNOFILE=65536
Restart=on-failure
RestartSec=2
ExecStart=$bin --connections-max=10000 $h:$t
EOF
ch=0
for x in socket service; do
  if cmp -s "$d/$u.$x.new" "$d/$u.$x" 2>/dev/null; then rm -f "$d/$u.$x.new"; else mv -f "$d/$u.$x.new" "$d/$u.$x"; ch=1; fi
done
if [ "$ch" = 1 ] || ! systemctl is-active --quiet "$u.socket"; then
  ch=1; systemctl daemon-reload; systemctl stop "$u.service" >/dev/null 2>&1; systemctl enable "$u.socket" >/dev/null 2>&1
  systemctl restart "$u.socket" >/dev/null 2>&1 || { echo "ONWARD_FAIL the socket did not start: $(systemctl status "$u.socket" 2>&1 | tail -n 2 | tr '\n' ' ' | cut -c1-160)"; exit 0; }
fi
systemctl is-active --quiet "$u.socket" || { echo "ONWARD_FAIL the socket is not active"; exit 0; }
r=0; if timeout 4 bash -c "exec 3<>/dev/tcp/$h/$t" 2>/dev/null; then r=1; fi
echo "ONWARD_ON $p $h:$t changed=$ch reach=$r"
""", {"PORT": r"^\d{4,5}$", "HOST": _IPV4, "TPORT": r"^\d{1,5}$"}),

    # the onward port goes: both units are stopped and removed. "ONWARD_OFF <port>".
    "onward_off": (r"""p='@PORT@'; u="nikatel-onward-$p"
systemctl disable --now "$u.socket" >/dev/null 2>&1; systemctl stop "$u.service" >/dev/null 2>&1
rm -f "/etc/systemd/system/$u.socket" "/etc/systemd/system/$u.service"; systemctl daemon-reload
echo "ONWARD_OFF $p"
""", {"PORT": r"^\d{4,5}$"}),

    "trident_set": (r"""n='@NAME@'; plan='@PLAN@'; tag="nikatel-trident-$n"; ch="NKTR_$(printf '%s' "$n" | sha1sum | cut -c1-10)"
command -v iptables >/dev/null 2>&1 && command -v iptables-restore >/dev/null 2>&1 || { echo "TRIDENT_FAIL this server has no iptables-restore"; exit 0; }
W=""; iptables -w -t nat -S PREROUTING >/dev/null 2>&1 && W="-w"
RW=""; iptables-restore --help 2>&1 | grep -q -- '--wait' && RW="--wait=10"
ipt() { iptables $W "$@"; }
keys=$(echo "$plan" | tr ',' '\n' | awk -F: '{ print $1 ":" $2 }' | sort -u)
wantp=$(echo "$plan" | tr ',' '\n' | awk -F: '{ print $1 ":" $3 }' | sort -u)
for pt in $wantp; do proto=${pt%%:*}; sp=${pt##*:}
  ipt -C INPUT -p "$proto" --dport "$sp" -m comment --comment "$tag" -j ACCEPT 2>/dev/null || ipt -I INPUT 1 -p "$proto" --dport "$sp" -m comment --comment "$tag" -j ACCEPT || { echo "TRIDENT_FAIL the kernel did not take the accept for port $sp"; exit 0; }
  while ipt -C INPUT -p "$proto" --dport "$sp" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT 2>/dev/null; do ipt -D INPUT -p "$proto" --dport "$sp" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT; done
done
rules=$(echo "$plan" | tr ',' '\n' | while IFS=: read -r proto port to prob; do
  st=""; [ "$prob" = 1 ] || st="-m statistic --mode random --probability $prob"
  echo "-A $ch -p $proto --dport $port $st -m comment --comment $tag -j REDIRECT --to-ports $to"
done)
err=$(printf '*nat\n:%s - [0:0]\n-F %s\n%s\nCOMMIT\n' "$ch" "$ch" "$rules" | iptables-restore --noflush $RW 2>&1) || { echo "TRIDENT_FAIL the kernel did not take the chain: $(echo "$err" | grep -v '^Try' | head -n 1 | cut -c1-120)"; exit 0; }
for pp in $keys; do proto=${pp%%:*}; port=${pp##*:}
  ipt -t nat -C PREROUTING -p "$proto" --dport "$port" -m comment --comment "$tag" -j "$ch" 2>/dev/null || ipt -t nat -I PREROUTING 1 -p "$proto" --dport "$port" -m comment --comment "$tag" -j "$ch" || { echo "TRIDENT_FAIL the kernel did not take the jump for port $port"; exit 0; }
done
ipt -t nat -S PREROUTING 2>/dev/null | grep -- "--comment \"\?$tag\"\? " | grep -- "-j $ch" | tr -d '"' | while read -r r; do
  p=$(echo "$r" | awk '{ for (i = 1; i <= NF; i++) if ($i == "-p") print $(i + 1) }'); d=$(echo "$r" | awk '{ for (i = 1; i <= NF; i++) if ($i == "--dport") print $(i + 1) }')
  echo "$keys" | grep -qx "$p:$d" || ipt -t nat $(echo "$r" | sed 's/^-A /-D /')
done
ipt -t filter -S INPUT 2>/dev/null | grep -- "--comment \"\?$tag\"\? " | grep -v conntrack | tr -d '"' | while read -r r; do
  p=$(echo "$r" | awk '{ for (i = 1; i <= NF; i++) if ($i == "-p") print $(i + 1) }'); d=$(echo "$r" | awk '{ for (i = 1; i <= NF; i++) if ($i == "--dport") print $(i + 1) }')
  echo "$wantp" | grep -qx "$p:$d" && continue
  ipt -C INPUT -p "$p" --dport "$d" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT 2>/dev/null || ipt -I INPUT 1 -p "$p" --dport "$d" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT
  ipt $(echo "$r" | sed 's/^-A /-D /')
done
echo "TRIDENT_SET $n $(ipt -t nat -S "$ch" 2>/dev/null | grep -c -- '-j REDIRECT')"
""", {"NAME": _TNAME, "PLAN": r"^(tcp|udp):\d{1,5}:\d{1,5}:(0\.\d{8}|1)(,(tcp|udp):\d{1,5}:\d{1,5}:(0\.\d{8}|1)){0,599}$"}),

    # (order of trident_set: the accepts of the shifted ports FIRST, then the chain, then the jumps, and only then the accepts of the shifted ports that left the plan - a redirected connection must never meet a port that is
    # not open yet; measured: with the accepts last, every change of plan dropped the first SYNs of the new strand.)

    # the way a trident ends. PARK=1 (the careful way): the chain is emptied - new connections all go to the tunnel - but the jumps STAY (the NAT chain is not empty, so the connections that are open keep their translation) and the
    # accepts keep only the established connections. PARK=2: the jumps, the chain and the accepts go - but ONLY when no connection to the shifted ports is left (ss), so nothing is reset; otherwise it stays as PARK=1 and the panel
    # asks again later. PARK=0: everything of the trident goes now (the trident or its tunnel is being removed). "TRIDENT_OFF <name> <redirects left> <rules of the tag left> <connections to the shifted ports>".
    "trident_off": (r"""n='@NAME@'; park='@PARK@'; tag="nikatel-trident-$n"; ch="NKTR_$(printf '%s' "$n" | sha1sum | cut -c1-10)"; conns=0
if command -v iptables >/dev/null 2>&1; then
  W=""; iptables -w -t nat -S PREROUTING >/dev/null 2>&1 && W="-w"
  ipt() { iptables $W "$@"; }
  mine() { ipt -t "$1" -S "$2" 2>/dev/null | grep -- "--comment \"\?$tag\"\? " | tr -d '"'; }
  pd() { awk '{ p = ""; d = ""; for (i = 1; i <= NF; i++) { if ($i == "-p") p = $(i + 1); if ($i == "--dport") d = $(i + 1) } if (p != "" && d != "") print p, d }' | sort -u; }
  for sp in $(mine filter INPUT | pd | awk '{ print $2 }' | sort -u); do c=$(ss -Htn state established "( sport = :$sp )" 2>/dev/null | wc -l); conns=$((conns + c)); done
  parkit() {
    ipt -t nat -F "$ch" 2>/dev/null
    mine filter INPUT | grep -v conntrack | pd | while read -r p d; do
      ipt -C INPUT -p "$p" --dport "$d" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT 2>/dev/null || ipt -I INPUT 1 -p "$p" --dport "$d" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$tag" -j ACCEPT
      while ipt -C INPUT -p "$p" --dport "$d" -m comment --comment "$tag" -j ACCEPT 2>/dev/null; do ipt -D INPUT -p "$p" --dport "$d" -m comment --comment "$tag" -j ACCEPT; done
    done
  }
  dropall() {
    mine nat PREROUTING | grep -- "-j $ch" | sed 's/^-A /-D /' | while read -r r; do ipt -t nat $r; done
    ipt -t nat -F "$ch" 2>/dev/null; ipt -t nat -X "$ch" 2>/dev/null
    mine filter INPUT | sed 's/^-A /-D /' | while read -r r; do ipt -t filter $r; done
  }
  if [ "$park" = 0 ]; then dropall
  elif [ "$park" = 2 ] && [ "$conns" = 0 ]; then dropall
  else parkit; fi
fi
echo "TRIDENT_OFF $n $(iptables -t nat -S "$ch" 2>/dev/null | grep -c -- '-j REDIRECT') $( (iptables -t nat -S PREROUTING; iptables -t filter -S INPUT) 2>/dev/null | grep -c -- "--comment \"\?$tag\"\? ") $conns"
""", {"NAME": _TNAME, "PARK": r"^[012]$"}),

    # WireGuard for a Backhaul link: install wireguard-tools when the server has none (apt only; nothing is copied from another machine - a binary of another release does not run), then make the key of one tunnel
    # on the server itself - the private key never leaves it and never appears in a command line or a log - and print the public key. "WG_OK ..." / "WG_FAIL <why>", "PUB=<key>"
    "wg_install": (r"""export DEBIAN_FRONTEND=noninteractive
command -v wg >/dev/null 2>&1 && { modprobe wireguard 2>/dev/null; if lsmod | grep -q '^wireguard' || [ -d /sys/module/wireguard ]; then echo "WG_OK present"; else echo "WG_FAIL wireguard-tools is there but this kernel cannot load the wireguard module (it needs Linux 5.6 or newer, or the wireguard module package)"; fi; exit 0; }
command -v apt-get >/dev/null 2>&1 || { echo "WG_FAIL this server has no apt-get: install wireguard-tools by hand"; exit 0; }
L=/tmp/nikatel-wg-install.log
timeout 150 apt-get install -y -qq wireguard-tools >"$L" 2>&1 || { timeout 90 apt-get update -qq >>"$L" 2>&1; timeout 150 apt-get install -y -qq wireguard-tools >>"$L" 2>&1; } || true
if command -v wg >/dev/null 2>&1; then
  modprobe wireguard 2>/dev/null
  if lsmod | grep -q '^wireguard' || [ -d /sys/module/wireguard ]; then echo "WG_OK installed (the kernel module is loaded)"; else echo "WG_FAIL wireguard-tools is installed but this kernel cannot load the wireguard module (it needs Linux 5.6 or newer, or the wireguard module package)"; fi
else echo "WG_FAIL apt could not install wireguard-tools: $(tail -n 2 "$L" | tr '\n' ' ' | cut -c1-200)"; fi
rm -f "$L"
""", {}),
    "wg_keygen": (r"""set -e; n='@NAME@'; d=/etc/nikatel/wg; umask 077; mkdir -p "$d"; chmod 700 "$d"
k="$d/$n.key"; [ -s "$k" ] || wg genkey > "$k"
chmod 600 "$k"; echo "PUB=$(wg pubkey < "$k")"
""", {"NAME": _TNAME}),

    # kernel tuning for many connections (BBR, fq, big buffers); previous values kept once
    "sysctl_tune": (r"""set -e; mkdir -p /etc/nikatel
[ -f /etc/nikatel/sysctl-before.conf ] || sysctl -a 2>/dev/null | grep -E '^net\.(core\.default_qdisc|ipv4\.tcp_congestion_control|core\.rmem_max|core\.wmem_max|ipv4\.tcp_rmem|ipv4\.tcp_wmem) ' > /etc/nikatel/sysctl-before.conf || true
cat > /etc/sysctl.d/99-nikatel-tunnel.conf <<'EOF'
# Nikatel tunnel tuning (previous values: /etc/nikatel/sysctl-before.conf)
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.core.rmem_max = 67108864
net.core.wmem_max = 67108864
net.ipv4.tcp_rmem = 4096 262144 67108864
net.ipv4.tcp_wmem = 4096 262144 67108864
net.ipv4.tcp_mtu_probing = 1
net.ipv4.tcp_slow_start_after_idle = 0
net.ipv4.tcp_fastopen = 3
net.core.somaxconn = 65535
net.ipv4.tcp_max_syn_backlog = 65535
net.core.netdev_max_backlog = 250000
net.ipv4.ip_local_port_range = 1024 65535
net.ipv4.tcp_tw_reuse = 1
net.ipv4.tcp_fin_timeout = 15
fs.file-max = 2097152
net.ipv4.ip_forward = 1
net.ipv4.conf.all.rp_filter = 0
net.ipv4.conf.default.rp_filter = 0
EOF
sysctl -q -p /etc/sysctl.d/99-nikatel-tunnel.conf >/dev/null 2>&1 || true
echo "TUNED cc=$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null) qdisc=$(sysctl -n net.core.default_qdisc 2>/dev/null)"
""", {}),

    # the ports a foreign server's xray and pg-node LISTEN on are kept out of the kernel's pool for OUTGOING connections (ip_local_reserved_ports): with the range 1024-65535 that sysctl_tune sets, a socket of an outgoing
    # connection - or its TIME-WAIT - on one of them makes the next xray start fail with "bind: address already in use" (TR3, 2026-12-01). Merged with what is set already (the old value is kept once), written to
    # /etc/sysctl.d so it survives a reboot, nothing is restarted. Prints "RESERVED changed|same <ports>" (or "RESERVED skipped|failed <why>").
    "reserve_ports": (r"""set -e; mkdir -p /etc/nikatel
f=/etc/sysctl.d/99-nikatel-reserved-ports.conf; p=/proc/sys/net/ipv4/ip_local_reserved_ports
[ -r "$p" ] || { echo "RESERVED skipped this kernel has no ip_local_reserved_ports"; exit 0; }
cur=$(cat "$p")
[ -f /etc/nikatel/reserved-ports-before.conf ] || echo "$cur" > /etc/nikatel/reserved-ports-before.conf
new='@PORTS@'; [ -z "$cur" ] || new="$cur,$new"
sysctl -q -w "net.ipv4.ip_local_reserved_ports=$new" >/dev/null 2>&1 || { echo "RESERVED failed the kernel refused the list"; exit 0; }
now=$(cat "$p")
t=$(mktemp)
cat > "$t" <<EOF
# Nikatel: the xray / pg-node listening ports must never be given to outgoing connections.
# With ip_local_port_range 1024-65535 a TIME-WAIT socket on one of them makes the next xray restart fail with
# 'bind: address already in use' (TR3 outage 2026-12-01). Undo: delete this file and run: sysctl -w net.ipv4.ip_local_reserved_ports=
net.ipv4.ip_local_reserved_ports = $now
EOF
if [ "$now" = "$cur" ] && [ "$(cat "$t")" = "$(cat "$f" 2>/dev/null || true)" ]; then echo "RESERVED same $now"; else cat "$t" > "$f"; echo "RESERVED changed $now"; fi
rm -f "$t"
""", {"PORTS": r"^[0-9]{1,5}([,-][0-9]{1,5}){0,400}$"}),

    # (1.69.451) what the kernel counts as TCP memory against what the sockets of every network namespace really hold (services/tcpmem.py), in pages. Changes nothing.
    # Prints "TCPMEM used=<n> real=<n> sockets=<n> now=<low,press,max> base=<the limits before the first raise since the boot> ram=<n> avail=<n> holder=<the service that keeps the most closed connections>:<how many>".
    "tcpmem_read": (r"""U=$(awk '/^TCP:/{print $NF}' /proc/net/sockstat)
N=$(tr -s ' \t' ',' < /proc/sys/net/ipv4/tcp_mem); B=$(cat /run/nikatel-tcpmem-before 2>/dev/null || true); [ -n "$B" ] || B=$N
S=$( { ss -tanmH 2>/dev/null; seen=" $(readlink /proc/self/ns/net) "
for p in /proc/[0-9]*; do n=$(readlink "$p/ns/net" 2>/dev/null) || continue; case "$seen" in *" $n "*) ;; *) seen="$seen$n "; nsenter -t "${p#/proc/}" -n ss -tanmH 2>/dev/null ;; esac; done; } \
  | grep -o 'skmem:([^)]*)' | awk -F'[(,)]' -v pg="$(getconf PAGESIZE)" 'function n(x){x=substr(x,2)+0; return x>=2147483648 ? x-4294967296 : x} {b+=n($2)+n($6)+n($7); c++} END{printf "real=%d sockets=%d", b/pg, c}')
H=$(python3 - 2>/dev/null <<'EOP'
import os, re
me = os.readlink("/proc/1/ns/net")
known = set()
for f, c in (("tcp", 9), ("tcp6", 9), ("udp", 9), ("udp6", 9), ("raw", 9), ("raw6", 9), ("icmp", 9), ("unix", 6), ("packet", 8), ("netlink", 9)):
    try:
        known |= {x.split()[c] for x in open("/proc/1/net/" + f).read().splitlines()[1:] if len(x.split()) > c}
    except OSError:
        pass
best = ("", 0)
for p in os.listdir("/proc"):
    if not p.isdigit():
        continue
    try:
        if os.readlink(f"/proc/{p}/ns/net") != me:
            continue
        n = 0
        for d in os.listdir(f"/proc/{p}/fd"):
            try:
                t = os.readlink(f"/proc/{p}/fd/{d}")
            except OSError:
                continue
            n += t.startswith("socket:[") and t[8:-1] not in known
        if n > max(best[1], 19):
            g = re.findall(r"([A-Za-z0-9@_.-]+\.service)", open(f"/proc/{p}/cgroup").read())
            best = (g[-1] if g else open(f"/proc/{p}/comm").read().strip().replace(" ", "_"), n)
    except OSError:
        continue
print(f"{best[0]}:{best[1]}" if best[0] else "")
EOP
)
echo "TCPMEM used=$U $S now=$N base=$B ram=$(getconf _PHYS_PAGES) avail=$(awk -v pg="$(getconf PAGESIZE)" '/^MemAvailable/{printf "%d", $2*1024/pg}' /proc/meminfo) holder=$H"
""", {}),

    # (1.69.451) the limits of the TCP memory raised on the running kernel only (services/tcpmem.py: closed connections fill it, no restart is needed); the limits of before are kept in /run, which a reboot empties.
    # Undo: sysctl -w net.ipv4.tcp_mem="$(tr , ' ' < /run/nikatel-tcpmem-before)". Prints "TCPMEM raised <low press max>" or "TCPMEM failed".
    "tcpmem_raise": (r"""[ -s /run/nikatel-tcpmem-before ] || tr -s ' \t' ',' < /proc/sys/net/ipv4/tcp_mem > /run/nikatel-tcpmem-before
if sysctl -q -w net.ipv4.tcp_mem='@LOW@ @PRESS@ @MAX@' >/dev/null 2>&1; then echo "TCPMEM raised $(tr -s ' \t' ' ' < /proc/sys/net/ipv4/tcp_mem)"; else echo "TCPMEM failed"; fi
""", {"LOW": r"^[0-9]{1,9}$", "PRESS": r"^[0-9]{1,9}$", "MAX": r"^[0-9]{1,9}$"}),

    # the kernel tuning put back as it was before sysctl_tune (the values it saved once), and its file removed
    "sysctl_untune": (r"""set -e
if [ -f /etc/nikatel/sysctl-before.conf ]; then while IFS= read -r l; do k="${l%% =*}"; v="${l#*= }"; [ -n "$k" ] && sysctl -q -w "$k=$v" >/dev/null 2>&1 || true; done < /etc/nikatel/sysctl-before.conf; fi
unlink /etc/sysctl.d/99-nikatel-tunnel.conf 2>/dev/null || true
echo "UNTUNED cc=$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null)"
""", {}),

    # GRE reach test, step 1 (on BOTH servers): a temporary GRE interface nkgpN with a small private network from 10.253.x.x, and the firewall rules (tagged) that let protocol 47 and the interface through. Nothing is written to disk; gre_probe_down removes it again.
    "gre_probe_up": (r"""set -e; n='@NAME@'; tag="nikatel-gre-probe-$n"
modprobe ip_gre 2>/dev/null || true
if command -v iptables >/dev/null 2>&1; then
  iptables -C INPUT -s '@REMOTE@' -d '@LOCAL@' -p gre -m comment --comment "$tag" -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -s '@REMOTE@' -d '@LOCAL@' -p gre -m comment --comment "$tag" -j ACCEPT
  iptables -C OUTPUT -s '@LOCAL@' -d '@REMOTE@' -p gre -m comment --comment "$tag" -j ACCEPT 2>/dev/null || iptables -I OUTPUT 1 -s '@LOCAL@' -d '@REMOTE@' -p gre -m comment --comment "$tag" -j ACCEPT
  iptables -C INPUT -i "$n" -m comment --comment "$tag" -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -i "$n" -m comment --comment "$tag" -j ACCEPT
  iptables -C OUTPUT -o "$n" -m comment --comment "$tag" -j ACCEPT 2>/dev/null || iptables -I OUTPUT 1 -o "$n" -m comment --comment "$tag" -j ACCEPT
fi
ip tunnel del "$n" 2>/dev/null || true
ip tunnel add "$n" mode gre local '@LOCAL@' remote '@REMOTE@' key '@KEY@' ttl 64
ip addr add '@ADDR@' dev "$n"; ip link set "$n" mtu 1400 up
sysctl -qw "net.ipv4.conf.$n.rp_filter=0" 2>/dev/null || true
echo "PROBE_UP $n"
""", {"NAME": r"^nkgp[0-9]{1,3}$", "LOCAL": _IPV4, "REMOTE": _IPV4, "KEY": r"^\d{1,9}$", "ADDR": r"^10\.253\.\d{1,3}\.\d{1,3}/30$"}),

    # GRE reach test, last step (on BOTH servers, always run): the temporary interface and its tagged firewall rules are removed
    "gre_probe_down": (r"""n='@NAME@'; tag="nikatel-gre-probe-$n"
ip link set "$n" down 2>/dev/null || true; ip tunnel del "$n" 2>/dev/null || true
if command -v iptables >/dev/null 2>&1; then
  for chain in INPUT OUTPUT; do iptables -S "$chain" 2>/dev/null | grep -- "--comment $tag" | sed "s/^-A/-D/" | while read -r rule; do iptables $rule 2>/dev/null || true; done; done
fi
echo "PROBE_DOWN $n"
""", {"NAME": r"^nkgp[0-9]{1,3}$"}),

    # the LINK PROBE (services/linkprobe.py): the up or down script of a temporary link "lp-<model>" that the probe has just written (nikatel-gre-up-lp-fou ...) is run; nothing but those two scripts is ever run
    "link_probe_run": (r"""n='@NAME@'; f="/usr/local/sbin/nikatel-gre-@MODE@-$n"
if [ -x "$f" ]; then "$f"; echo "LINK_PROBE @MODE@ $n rc=$?"; else echo "LINK_PROBE @MODE@ $n missing rc=1"; fi
""", {"NAME": r"^lp-[a-z0-9]{2,11}$", "MODE": r"^(up|down)$"}),

    # the LINK PROBE, last step (on BOTH servers, always run): the temporary link comes down, its scripts, its key file and its tagged firewall rules are removed
    # (1.69.278) the down script of the link does all of this when it is there; when it is not (a sweep of test leftovers took it, a cut-short probe) the clean-up itself deletes the L2TPv3 SESSION of the device (a device of that kind
    # cannot be removed with `ip link del`), the tunnel only when no session is left in it, and the firewall rules of the link's tag.
    "link_probe_clean": (r"""n='@NAME@'
[ -x "/usr/local/sbin/nikatel-gre-down-$n" ] && "/usr/local/sbin/nikatel-gre-down-$n" >/dev/null 2>&1
systemctl stop "nikatel-ipsec-sock-$n.service" >/dev/null 2>&1 || true
systemctl stop "nikatel-carrier-$n.service" >/dev/null 2>&1 || true
ip link set "$n" down 2>/dev/null || true; ip link del "$n" 2>/dev/null || true
ip l2tp show session 2>/dev/null | awk -v n="$n" '/^Session /{sid=$2; tid=$5} /interface name:/ && $3==n {print sid, tid}' | while read -r sid tid; do ip l2tp del session tunnel_id "$tid" session_id "$sid" 2>/dev/null || true; ip l2tp show session tunnel_id "$tid" 2>/dev/null | grep -q '^Session' || ip l2tp del tunnel tunnel_id "$tid" 2>/dev/null || true; done
TAG="nikatel-gre-$n"; for chain in INPUT OUTPUT FORWARD; do iptables -w 5 -S "$chain" 2>/dev/null | grep -- "--comment $TAG " | sed 's/^-A/-D/' | while read -r rule; do iptables -w 5 $rule 2>/dev/null || true; done; done; iptables -w 5 -t mangle -S FORWARD 2>/dev/null | grep -- "--comment $TAG " | sed 's/^-A/-D/' | while read -r rule; do iptables -w 5 -t mangle $rule 2>/dev/null || true; done
rm -f "/usr/local/sbin/nikatel-gre-up-$n" "/usr/local/sbin/nikatel-gre-down-$n" "/etc/nikatel/ipsec/$n.keys" "/etc/nikatel/wg/$n.key"
rm -f "/etc/systemd/system/nikatel-carrier-$n.service" /etc/nikatel-chisel/$n.key /etc/nikatel-chisel/$n.crt /etc/nikatel-chisel/$n.tls.key /etc/nikatel-chisel/$n.srv.env /etc/nikatel-chisel/$n.cli.env; systemctl daemon-reload 2>/dev/null || true
echo "LINK_PROBE_CLEAN $n"
""", {"NAME": r"^lp-[a-z0-9]{2,11}$"}),

    # (1.69.312) the IP PROTOCOL PROBE (services/protoprobe.py), on BOTH servers at the same time: does IP protocol 51 (AH) or 89 (OSPF) cross the route? A raw socket listens for 16 seconds; this server sends ten different
    # raw packets of the protocol to the peer in three bursts (from the 3rd, 6.5th and 10th second, so that a command that arrives late still meets a burst) and says how many DIFFERENT packets of the peer it heard. A tagged firewall
    # rule for exactly this peer and protocol is put in for the run and taken out again by the trap (and by `proto_probe_clean`). Only 51 and 89 are accepted: a raw socket on GRE, IPIP or ESP would copy every packet of a live tunnel.
    "proto_probe": (r"""peer='@PEER@'; proto='@PROTO@'; tag='@TAG@'
cleanup() { for chain in INPUT OUTPUT; do iptables -w 5 -S "$chain" 2>/dev/null | grep -- "--comment nikatel-proto-$tag " | sed 's/^-A/-D/' | while read -r rule; do iptables -w 5 $rule 2>/dev/null || true; done; done; }
trap cleanup EXIT HUP INT TERM
command -v python3 >/dev/null 2>&1 || { echo "PROTO_PROBE NOPYTHON"; exit 0; }
if command -v iptables >/dev/null 2>&1; then
  iptables -w 5 -I INPUT 1 -s "$peer" -p "$proto" -m comment --comment "nikatel-proto-$tag" -j ACCEPT 2>/dev/null || true
  iptables -w 5 -I OUTPUT 1 -d "$peer" -p "$proto" -m comment --comment "nikatel-proto-$tag" -j ACCEPT 2>/dev/null || true
fi
python3 - nikatel-proto-probe "$peer" "$proto" "$tag" <<'__NK_PY__'
import socket, sys, time
peer, proto, tag = sys.argv[2], int(sys.argv[3]), sys.argv[4]
magic = ("NKPROBE" + tag).encode()
try:
    rx = socket.socket(socket.AF_INET, socket.SOCK_RAW, proto)
    tx = socket.socket(socket.AF_INET, socket.SOCK_RAW, proto)
except OSError as e:
    print("PROTO_PROBE NOSOCKET " + str(e)[:60])
    sys.exit(0)
rx.settimeout(0.05)
plan = [(b + i * 0.1, i) for b in (3.0, 6.5, 10.0) for i in range(10)]
got, sent, failed, t0 = set(), 0, 0, time.time()
while time.time() - t0 < 16:
    el = time.time() - t0
    while plan and plan[0][0] <= el:
        _, i = plan.pop(0)
        sent += 1
        try:
            tx.sendto(magic + ("%02d" % i).encode() + b"-" * 20, (peer, 0))
        except OSError:
            failed += 1
    try:
        data, addr = rx.recvfrom(2048)
    except socket.timeout:
        continue
    except OSError:
        break
    if addr[0] == peer and magic in data:
        k = data.find(magic) + len(magic)
        got.add(data[k:k + 2])
print("PROTO_PROBE %d sent=%d failed=%d got=%d" % (proto, sent, failed, len(got)))
__NK_PY__
""", {"PEER": _IPV4, "PROTO": r"^(51|89)$", "TAG": r"^[a-z0-9]{6,12}$"}),

    # the IP PROTOCOL PROBE, last step (on BOTH servers, always run): the tagged firewall rules of this probe are taken out (the script's own trap did it already when it ended normally)
    "proto_probe_clean": (r"""tag='@TAG@'
for chain in INPUT OUTPUT; do iptables -w 5 -S "$chain" 2>/dev/null | grep -- "--comment nikatel-proto-$tag " | sed 's/^-A/-D/' | while read -r rule; do iptables -w 5 $rule 2>/dev/null || true; done; done
echo "PROTO_PROBE_CLEAN $tag"
""", {"TAG": r"^[a-z0-9]{6,12}$"}),

    # SPOOF TEST, before it: what a server needs for its part is installed when it is missing (the owner started the test; 1.69.13: a new Debian 12 server has no iptables, no ping, no tcpdump and the test stopped with "iptables is not installed on the
    # sending server"). ROLE send needs iptables and ping, ROLE listen needs tcpdump. Done BEFORE the listener starts, so a slow apt does not eat its listening time. "TRIED <packages>" says what was missing and tried, then READY or what is still missing.
    "spoof_prepare": (r"""set -u; export DEBIAN_FRONTEND=noninteractive
role='@ROLE@'; need=""
if [ "$role" = send ]; then
  command -v iptables >/dev/null 2>&1 || need="$need iptables"
  command -v ping >/dev/null 2>&1 || need="$need iputils-ping"
else
  command -v tcpdump >/dev/null 2>&1 || need="$need tcpdump"
fi
if [ -n "$need" ] && command -v apt-get >/dev/null 2>&1; then
  apt-get update -qq >/dev/null 2>&1 || true
  apt-get install -y -qq $need >/dev/null 2>&1 || true
  echo "TRIED$need"
fi
if [ "$role" = send ]; then
  command -v iptables >/dev/null 2>&1 || { echo NOIPTABLES; exit 0; }
  command -v ping >/dev/null 2>&1 || { echo NOPING; exit 0; }
else
  command -v tcpdump >/dev/null 2>&1 || { echo NOTCPDUMP; exit 0; }
fi
echo READY
""", {"ROLE": r"^(send|listen)$"}),

    # SPOOF TEST, the sending end (the owner's method, 2026-10-17: "put an SNAT rule on the Iran server, ping the other server, look with tcpdump there"): CONTROL ordinary pings of a size nobody else uses (115 bytes in all), then COUNT
    # of the same pings whose source address is rewritten to SPOOF. The rule is the narrowest there can be - ICMP echo requests to TARGET only, tagged - so nothing else the server sends (not the tunnels to TARGET) is touched;
    # it is put in after the control pings and taken out again at the end, ALWAYS (a trap removes it however the script ends). Nothing is written to disk. spoof_listen on the other server counts what arrives.
    "spoof_send": (r"""set -u
T='@TARGET@'; S='@SPOOF@'; tag="nikatel-spoof-test"
command -v iptables >/dev/null 2>&1 || { echo NOIPTABLES; exit 0; }
command -v ping >/dev/null 2>&1 || { echo NOPING; exit 0; }
clean() { iptables -t nat -S POSTROUTING 2>/dev/null | grep -- "--comment $tag" | sed 's/^-A/-D/' | while read -r r; do iptables -t nat $r 2>/dev/null || true; done; }
trap clean EXIT
clean
ping -c @CONTROL@ -i 0.3 -W 1 -s 87 -n "$T" >/dev/null 2>&1
sleep 1
iptables -t nat -I POSTROUTING 1 -d "$T" -p icmp --icmp-type echo-request -m comment --comment "$tag" -j SNAT --to-source "$S" || { echo RULEFAIL; exit 0; }
ping -c @COUNT@ -i 0.3 -W 1 -s 87 -n "$T" >/dev/null 2>&1
sleep 1
clean
echo "SENT @CONTROL@ @COUNT@"
echo "LEFT $(iptables -t nat -S POSTROUTING 2>/dev/null | grep -c -- "--comment $tag")"
""", {"TARGET": _IPV4, "SPOOF": _IPV4, "CONTROL": r"^\d{1,2}$", "COUNT": r"^\d{1,2}$"}),

    # a throw-away web server on 127.0.0.1 for 14 s, to prove the data path through a forwarded port
    "data_test_server": (r"""(timeout 14 python3 -m http.server '@PORT@' --bind 127.0.0.1 >/dev/null 2>&1 &); sleep 1; echo started
""", {"PORT": r"^\d{1,5}$"}),

    # the Iran gateway binary was copied to /opt/nikatel-xgw/xray.new by scp: make it the live one
    "xgw_install_bin": (r"""set -e; cd /opt/nikatel-xgw; chmod 755 xray.new; ./xray.new version >/dev/null 2>&1; mv -f xray.new xray; echo "VER $(./xray version | head -1)"
""", {}),

    # apply a gateway config: test it, swap it in, (re)start the unit, open the ports; put the old one back when it does not start
    "xgw_apply": (r"""set -e; cd /opt/nikatel-xgw
echo '@B64@' | base64 -d > config.new.json
if ! ./xray run -test -c config.new.json >/tmp/xgw-test.out 2>&1; then echo "REFUSED $(tail -n 2 /tmp/xgw-test.out | tr '\n' ' ')"; exit 0; fi
cat > /etc/systemd/system/nikatel-xgw.service <<'EOF'
[Unit]
Description=Nikatel Xray gateway
After=network-online.target

[Service]
ExecStart=/opt/nikatel-xgw/xray run -c /opt/nikatel-xgw/config.json
Restart=always
RestartSec=3
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
EOF
[ -f config.json ] && cp -f config.json config.prev.json; mv -f config.new.json config.json
for p in @PORTS@; do if iptables -S INPUT 2>/dev/null | head -1 | grep -q DROP; then iptables -C INPUT -p tcp --dport $p -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport $p -j ACCEPT; fi; done
systemctl daemon-reload; systemctl enable nikatel-xgw >/dev/null 2>&1; systemctl restart nikatel-xgw; sleep 2
if systemctl is-active --quiet nikatel-xgw; then echo "ACTIVE"; else [ -f config.prev.json ] && cp -f config.prev.json config.json && systemctl restart nikatel-xgw; echo "FAILED $(tail -n 3 error.log 2>/dev/null | tr '\n' ' ')"; fi
""", {"B64": _B64, "PORTS": _PORTS}),

    # a throw-away server on 127.0.0.1 that streams zeros for 20 s (the other end of the speed test)
    "speed_sink": (r"""(timeout 20 python3 -c 'import socket,sys
s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(("127.0.0.1",int(sys.argv[1]))); s.listen(4)
c,_=s.accept(); c.recv(2048); c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nConnection: close\r\n\r\n"); z=b"\0"*65536
try:
    while True: c.sendall(z)
except OSError: pass' '@PORT@' >/dev/null 2>&1 &); sleep 1; echo started
""", {"PORT": r"^\d{1,5}$"}),

    # put a public key into authorized_keys (the operator's own key, so PuTTY / ssh open without a password)
    "add_pubkey": (r"""umask 077; mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; chmod 700 ~/.ssh; chmod 600 ~/.ssh/authorized_keys
grep -qxF '@PUB@' ~/.ssh/authorized_keys || echo '@PUB@' >> ~/.ssh/authorized_keys; echo ADDED
""", {"PUB": r"^ssh-(ed25519|rsa) [A-Za-z0-9+/=]{20,800}( [A-Za-z0-9@._-]{1,64})?$"}),

    # change the forwarded ports of a backhaul tunnel on the Iran side: the toml is edited, the unit
    # restarted, every port must listen within 10 s, otherwise the old file is put back
    "set_ports": (r"""set -e; CFG='/etc/backhaul/@CFG@.toml'; SVC='backhaul-@CFG@.service'
[ -f "$CFG" ] || { echo "NOCFG"; exit 2; }
cp "$CFG" "$CFG.bak-ports"
echo '@B64@' | base64 -d > /tmp/.nikatel-ports.txt
python3 - "$CFG" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read(); new = open("/tmp/.nikatel-ports.txt").read()
s2, n = re.subn(r"ports\s*=\s*\[.*?\]", lambda m: "ports = [\n" + new + "\n]", s, count=1, flags=re.S)
sys.exit(3 if n != 1 else 0) if n != 1 else open(p, "w").write(s2)
PY
rm -f /tmp/.nikatel-ports.txt
systemctl restart "$SVC"
ok=0; for i in 1 2 3 4 5 6 7 8 9 10; do sleep 1; ok=1; for P in @CHECK@; do ss -ltn "( sport = :$P )" 2>/dev/null | grep -q LISTEN || ok=0; done; [ $ok = 1 ] && break; done
if [ $ok = 1 ]; then echo "PORTS_OK"; exit 0; fi
cp "$CFG.bak-ports" "$CFG"; systemctl restart "$SVC"; echo "NOTLISTEN"; exit 4
""", {"CFG": r"^iran-(tcp|tcpmux|wsmux|wssmux)-\d{1,5}$", "B64": _B64, "CHECK": r"^\d{1,5}( \d{1,5}){0,200}$"}),

    # the same for a BackPack tunnel (reverse or direct): its Iran toml has the same `ports = [...]` list; the old file is put back when a port does not listen
    "set_ports_bp": (r"""set -e; CFG='/etc/backpack/@CFG@.toml'; SVC='backpack-@CFG@.service'
[ -f "$CFG" ] || { echo "NOCFG"; exit 2; }
cp "$CFG" "$CFG.bak-ports"
echo '@B64@' | base64 -d > /tmp/.nikatel-ports.txt
python3 - "$CFG" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read(); new = open("/tmp/.nikatel-ports.txt").read()
s2, n = re.subn(r"(?m)^ports\s*=\s*\[.*?\]", lambda m: "ports = [\n" + new + "\n]", s, count=1, flags=re.S)
sys.exit(3) if n != 1 else open(p, "w").write(s2)
PY
rm -f /tmp/.nikatel-ports.txt
systemctl restart "$SVC"
ok=0; for i in 1 2 3 4 5 6 7 8 9 10; do sleep 1; ok=1; for P in @CHECK@; do ss -ltn "( sport = :$P )" 2>/dev/null | grep -q LISTEN || ok=0; done; [ $ok = 1 ] && break; done
if [ $ok = 1 ]; then echo "PORTS_OK"; exit 0; fi
cp "$CFG.bak-ports" "$CFG"; systemctl restart "$SVC"; echo "NOTLISTEN"; exit 4
""", {"CFG": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$", "B64": _B64, "CHECK": r"^\d{1,5}( \d{1,5}){0,200}$"}),

    # the same for a Paqet tunnel: the `forward:` block of the Iran yaml is replaced (up to the next top-level key)
    "set_ports_paqet": (r"""set -e; CFG='/etc/paqet/@CFG@.yaml'; SVC='paqet-@CFG@.service'
[ -f "$CFG" ] || { echo "NOCFG"; exit 2; }
cp "$CFG" "$CFG.bak-ports"
echo '@B64@' | base64 -d > /tmp/.nikatel-ports.txt
python3 - "$CFG" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read(); new = open("/tmp/.nikatel-ports.txt").read()
s2, n = re.subn(r"(?ms)^forward:\n.*?(?=^\S)", lambda m: "forward:\n" + new + "\n", s, count=1)
sys.exit(3) if n != 1 else open(p, "w").write(s2)
PY
rm -f /tmp/.nikatel-ports.txt
systemctl restart "$SVC"
ok=0; for i in 1 2 3 4 5 6 7 8 9 10; do sleep 1; ok=1; for P in @CHECK@; do ss -ltn "( sport = :$P )" 2>/dev/null | grep -q LISTEN || ok=0; done; [ $ok = 1 ] && break; done
if [ $ok = 1 ]; then echo "PORTS_OK"; exit 0; fi
cp "$CFG.bak-ports" "$CFG"; systemctl restart "$SVC"; echo "NOTLISTEN"; exit 4
""", {"CFG": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$", "B64": _B64, "CHECK": r"^\d{1,5}( \d{1,5}){0,200}$"}),

    # a Chisel tunnel: the remotes ('R:0.0.0.0:443:127.0.0.1:443' ...) end the ExecStart line of the CLIENT unit (the foreign server of a reverse tunnel, the Iran server of a forward one); the old unit is kept for `unit_restore`
    "set_ports_chisel": (r"""set -e; U='/etc/systemd/system/@UNIT@'
[ -f "$U" ] || { echo "NOUNIT"; exit 2; }
cp "$U" "$U.bak-ports"
echo '@B64@' | base64 -d > /tmp/.nikatel-ports.txt
python3 - "$U" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read(); new = open("/tmp/.nikatel-ports.txt").read().strip()
s2, n = re.subn(r"(?m)^(ExecStart=.*?://\S+) '.*$", lambda m: m.group(1) + " " + new, s, count=1)
sys.exit(3) if n != 1 else open(p, "w").write(s2)
PY
rm -f /tmp/.nikatel-ports.txt
systemctl daemon-reload; systemctl restart '@UNIT@'; echo "EDITED"
""", {"UNIT": r"^chisel-[A-Za-z0-9][A-Za-z0-9._-]{0,60}\.service$", "B64": _B64}),

    "unit_restore": (r"""U='/etc/systemd/system/@UNIT@'
[ -f "$U.bak-ports" ] || { echo "NOBACKUP"; exit 2; }
cp "$U.bak-ports" "$U"; systemctl daemon-reload; systemctl restart '@UNIT@'; echo "RESTORED"
""", {"UNIT": r"^chisel-[A-Za-z0-9][A-Za-z0-9._-]{0,60}\.service$"}),

    # every port listens (up to 20 s)
    "ports_wait": (r"""ok=0; for i in $(seq 1 20); do sleep 1; ok=1; for P in @CHECK@; do ss -ltn "( sport = :$P )" 2>/dev/null | grep -q LISTEN || ok=0; done; [ $ok = 1 ] && break; done
if [ $ok = 1 ]; then echo "LISTENING"; else echo "NOTLISTEN"; fi
""", {"CHECK": r"^\d{1,5}( \d{1,5}){0,200}$"}),

    # every port the server forwards really CARRIES a connection (1.69.208): a connection to it stays open waiting for the client's first bytes (what a proxy does); one that is closed at once found nothing at its end; (1.69.272) one that does not ANSWER within 6 s (`timeout` exits 124) is NOANSWER, not CLOSED - a firewall that drops the probe (the SS fence of the Iran servers drops loopback connects to 1820-1829 / 1840-1841) says nothing about the tunnel
    "ports_carry": (r"""for P in @CHECK@; do
  ( timeout 6 bash -c 'exec 3<>/dev/tcp/127.0.0.1/$1 || exit 99; read -t 2 -u 3 x; [ $? -eq 1 ] && exit 1; exit 0' _ "$P"; case $? in 0) echo "CARRIES $P";; 99) echo "NOCONNECT $P";; 124) echo "NOANSWER $P";; *) echo "CLOSED $P";; esac ) &
done
wait
""", {"CHECK": r"^\d{1,5}( \d{1,5}){0,200}$"}),

    # swap a core binary that put_file left next to it (checksum verified there), restart its tunnel units
    "engine_swap": (r"""set -e; NEW='@BIN@.nikatel.new'; [ -f "$NEW" ] || { echo NO_FILE; exit 2; }
S=$(sha256sum "$NEW" | awk '{print $1}'); [ "$S" = '@SHA@' ] || { rm -f "$NEW"; echo BAD_SHA; exit 3; }
chmod 755 "$NEW"
# the build that runs now stays beside the new one as '<bin>.nikatel.prev' (one step back: engine_rollback puts it back when the new build does not hold)
if [ -f '@BIN@' ]; then cp -p '@BIN@' '@BIN@.nikatel.prev'; echo "PREV kept"; else echo "PREV none"; fi
mv -f "$NEW" '@BIN@'
# only the units that RUN (or crashed) are restarted: a unit that is stopped on purpose is never started by an update, and a server that runs no unit of this core restarts nothing. After the restart every one of them must be active again ("NOT_ACTIVE: ..." otherwise: the caller puts the old build back).
U=$(systemctl list-units --state=active,activating,failed --no-legend --plain '@UNITS@' 2>/dev/null | awk '{print $1}' | tr '\n' ' ')
for u in $U; do systemctl restart "$u" || true; done; echo "SWAPPED units=$U"
if [ -n "$U" ]; then
  sleep 3; B=""; for u in $U; do systemctl is-active --quiet "$u" || B="$B $u"; done; [ -n "$B" ] && echo "NOT_ACTIVE:$B"
  # then the units are WATCHED for @WATCH@ seconds: one that is active but restarts again by itself (a build that starts and crashes, over and over) is "UNSTABLE"
  base=""; for u in $U; do base="$base $(systemctl show -p NRestarts --value "$u" 2>/dev/null || echo 0)"; done
  i=0; W=@WATCH@; while [ "$i" -lt "$W" ]; do sleep 2; i=$((i+2)); done
  V=""; set -- $base; for u in $U; do n=$(systemctl show -p NRestarts --value "$u" 2>/dev/null || echo 0); b=${1:-0}; shift || true; if [ "${n:-0}" -gt "${b:-0}" ] 2>/dev/null; then V="$V $u"; elif ! systemctl is-active --quiet "$u"; then V="$V $u"; fi; done
  [ -n "$V" ] && [ -z "$B" ] && echo "UNSTABLE:$V"
fi; true
""", {"BIN": r"^/(usr/local/bin|opt/nikatel-xgw)/[A-Za-z0-9._-]{1,40}$", "SHA": r"^[0-9a-f]{64}$", "UNITS": r"^[A-Za-z0-9*._-]{1,40}$", "WATCH": r"^\d{1,3}$"}),

    # (1.69.263) take a stale temp file of a copy away ('<bin>.nikatel.new', '.backhaul.nikatel-tmp') BEFORE the next copy: the copy then makes a NEW file, and an old stalled copy that still holds the old one open for writing
    # can never make the binary busy (a file that is held for writing cannot be run)
    "engine_prep": (r"""rm -f '@FILE@'; echo PREPARED
""", {"FILE": r"^/(usr/local/bin|opt/nikatel-xgw)/[A-Za-z0-9._-]{1,60}$"}),

    # put the build back that engine_swap kept ('<bin>.nikatel.prev'): the new one is kept beside it as '<bin>.nikatel.bad' for a look, the units that run are restarted and must come back
    "engine_rollback": (r"""set -e; P='@BIN@.nikatel.prev'; [ -f "$P" ] || { echo NO_PREV; exit 2; }
if [ -f '@BIN@' ]; then cp -p '@BIN@' '@BIN@.nikatel.bad'; fi
chmod 755 "$P"; mv -f "$P" '@BIN@'
U=$(systemctl list-units --state=active,activating,failed --no-legend --plain '@UNITS@' 2>/dev/null | awk '{print $1}' | tr '\n' ' ')
for u in $U; do systemctl restart "$u" || true; done; echo "ROLLED_BACK units=$U"
if [ -n "$U" ]; then sleep 3; B=""; for u in $U; do systemctl is-active --quiet "$u" || B="$B $u"; done; [ -n "$B" ] && echo "NOT_ACTIVE:$B"; fi; true
""", {"BIN": r"^/(usr/local/bin|opt/nikatel-xgw)/[A-Za-z0-9._-]{1,40}$", "UNITS": r"^[A-Za-z0-9*._-]{1,40}$"}),

    # update a PasarGuard NODE (services/pg_safe.py): the image that runs is kept first (a local tag + a note), then the official `pg-node update -y` (pull the new image, recreate the container)
    "pgnode_update": (r"""rm -f /var/lib/pg-node/nikatel-prev.txt
command -v pg-node >/dev/null 2>&1 || { echo NO_CLI; exit 2; }
N=$(docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | awk '$2 ~ /pasarguard\/node/ {print $1; exit}'); N=${N:-node}
ID=$(docker inspect --format '{{.Image}}' "$N" 2>/dev/null | head -1); REF=$(docker inspect --format '{{.Config.Image}}' "$N" 2>/dev/null | head -1)
[ -n "$ID" ] && [ -n "$REF" ] || { echo NO_CONTAINER; exit 3; }
mkdir -p /var/lib/pg-node
docker tag "$ID" nikatel/pg-node-prev:keep || { echo TAG_FAILED; exit 4; }
printf 'REF=%s\nID=%s\nNAME=%s\n' "$REF" "$ID" "$N" > /var/lib/pg-node/nikatel-prev.txt
echo "PREV kept"
TERM=dumb pg-node update -y > /tmp/nikatel-pgnode-update.log 2>&1; rc=$?
tail -n 12 /tmp/nikatel-pgnode-update.log
if [ "$rc" -eq 0 ]; then echo NODE_UPDATED; else echo "NODE_UPDATE_FAILED $rc"; fi
exit 0
""", {}),

    # put the image back that pgnode_update kept (only when the note is fresh: it is never used to go back to an older update), and recreate the container from it
    "pgnode_rollback": (r"""F=/var/lib/pg-node/nikatel-prev.txt
[ -n "$(find "$F" -mmin -90 2>/dev/null)" ] || { echo NO_PREV; exit 2; }
REF=$(sed -n 's/^REF=//p' "$F" | head -1); ID=$(sed -n 's/^ID=//p' "$F" | head -1); N=$(sed -n 's/^NAME=//p' "$F" | head -1)
[ -n "$REF" ] && [ -n "$ID" ] || { echo NO_PREV; exit 2; }
docker image inspect "$ID" >/dev/null 2>&1 || { echo NO_IMAGE; exit 3; }
docker tag "$ID" "$REF" || { echo TAG_FAILED; exit 4; }
D=$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' "${N:-node}" 2>/dev/null | head -1); [ -d "$D" ] || D=/opt/pg-node
cd "$D" || { echo NO_DIR; exit 5; }
if docker compose version >/dev/null 2>&1; then docker compose up -d --force-recreate > /tmp/nikatel-pgnode-rollback.log 2>&1; rc=$?; else docker-compose up -d --force-recreate > /tmp/nikatel-pgnode-rollback.log 2>&1; rc=$?; fi
tail -n 8 /tmp/nikatel-pgnode-rollback.log
if [ "$rc" -eq 0 ]; then echo ROLLED_BACK; else echo "ROLLBACK_FAILED $rc"; fi
exit 0
""", {}),

    # the Xray of a PasarGuard node to one version: the official `pg-node core-update` (the same command puts an old version back)
    "pgnode_core": (r"""command -v pg-node >/dev/null 2>&1 || { echo NO_CLI; exit 2; }
V=@VERSION@; V=v${V#v}
TERM=dumb pg-node core-update --version "$V" -y > /tmp/nikatel-pgnode-core.log 2>&1; rc=$?
tail -n 10 /tmp/nikatel-pgnode-core.log
if [ "$rc" -eq 0 ]; then echo CORE_UPDATED; else echo "CORE_UPDATE_FAILED $rc"; fi
exit 0
""", {"VERSION": r"^v?\d{1,3}\.\d{1,3}\.\d{1,3}$"}),

    # reboot the server (the tunnel units come back with systemd)
    "reboot": (r"""echo REBOOTING; (sleep 1; systemctl reboot) >/dev/null 2>&1 &
""", {}),

    # the test sink of a tunnel (foreign server): a tiny python service behind the tunnel's test door
    # that echoes pings and streams bytes both ways so the Iran side can measure the real tunnel
    "sink_install": (r"""set -e; install -d /usr/local/sbin
cat > /usr/local/sbin/nikatel-sink-@NAME@.py <<'__NK_SINK__'
import socket, threading, time, sys, os
P = int(sys.argv[1]); KEY = sys.argv[2].encode()
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind((sys.argv[3] if len(sys.argv) > 3 else "127.0.0.1", P)); s.listen(256)
def h(c):
    try:
        c.settimeout(15); need = len(KEY) + 1; buf = b""
        while len(buf) < need:
            d = c.recv(need - len(buf))
            if not d:
                return
            buf += d
        if buf[:len(KEY)] != KEY:
            return
        m = buf[len(KEY):]
        if m == b"E":
            while True:
                d = c.recv(256)
                if not d:
                    break
                c.sendall(d)
        elif m == b"D":
            t = time.time()
            while time.time() - t < 12:
                c.sendall(os.urandom(65536))      # (new random bytes every time: see probe_run)
        elif m == b"U":
            t_first = None; n = 0; n1 = 0; t1 = None; tl = None
            c.settimeout(2.0)
            while True:
                try:
                    d = c.recv(1 << 20)
                except socket.timeout:
                    break
                if not d:
                    break
                now = time.time()
                if t_first is None:
                    t_first = now
                n += len(d); tl = now
                if t1 is None and now - t_first >= 1.0:
                    t1 = now; n1 = n
            overall = (n * 8 / (tl - t_first) / 1e6) if (t_first and tl and tl > t_first) else 0.0
            if t1 and tl and tl > t1 and n > n1:
                rate = (n - n1) * 8 / (tl - t1) / 1e6
                if overall and rate > 1.5 * overall:
                    rate = overall * 1.2
            else:
                rate = overall
            c.sendall(("K%.1f\n" % rate).encode())
    except Exception:
        pass
    finally:
        try:
            c.close()
        except Exception:
            pass
def echo_udp():
    # the same port over UDP: the packets that start with the key come back as they are (the loss of a link that drops ICMP is counted with them)
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        u.bind((sys.argv[3] if len(sys.argv) > 3 else "127.0.0.1", P))
    except Exception:
        return
    while True:
        try:
            d, a = u.recvfrom(512)
            if d[:len(KEY)] == KEY:
                u.sendto(d, a)
        except Exception:
            pass
_u = threading.Thread(target=echo_udp); _u.daemon = True; _u.start()      # (python 2.7 has no daemon keyword for a thread: the attribute)
while True:
    c, _ = s.accept()
    _t = threading.Thread(target=h, args=(c,)); _t.daemon = True; _t.start()
__NK_SINK__
cat > /etc/systemd/system/nikatel-sink-@NAME@.service <<'__NK_UNIT__'
[Unit]
Description=Nikatel tunnel test sink @NAME@
After=network.target

[Service]
ExecStart=/usr/bin/python3 /usr/local/sbin/nikatel-sink-@NAME@.py @PORT@ @KEY@ @BIND@
Restart=always
RestartSec=3
DynamicUser=yes
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
__NK_UNIT__
PY=""; for c in python3 python3.12 python3.11 python3.10 python3.9 python3.8 python3.7 python3.6 python python2.7; do p=$(command -v $c 2>/dev/null) && { PY=$p; break; }; done      # (the owner, 2026-10-21: a new foreign server had no /usr/bin/python3 - the unit ended "203/EXEC" and its tunnel never got a capacity)
if [ -z "$PY" ]; then echo "SINK_DOWN this server has no python (the test of the capacity needs it)"; exit 0; fi
sed -i "s#^ExecStart=/usr/bin/python3 #ExecStart=$PY #" /etc/systemd/system/nikatel-sink-@NAME@.service
systemctl daemon-reload; systemctl enable nikatel-sink-@NAME@.service >/dev/null 2>&1; systemctl restart nikatel-sink-@NAME@.service
for i in 1 2 3 4 5 6 7 8 9 10 11 12; do sleep 0.5; if systemctl is-active --quiet nikatel-sink-@NAME@.service; then echo SINK_OK; exit 0; fi; done      # (up to 6 s: the owner, 2026-10-21: the new tunnel had no capacity - the check came after ONE second and called a slow start "down")
echo "SINK_DOWN $(journalctl -u nikatel-sink-@NAME@.service -n 3 --no-pager -o cat 2>/dev/null | tr '\n' ' ' | cut -c1-110)"
""", {"NAME": _TNAME, "PORT": r"^\d{1,5}$", "KEY": r"^[a-z0-9]{8,32}$", "BIND": r"^(\d{1,3}(\.\d{1,3}){3})?$"}),      # BIND: empty = this server only; 0.0.0.0 = the L3 link of BackPack Direct; the inner address of a GRE link = the bandwidth sink of services/bandwidth.py (reachable only through that link)

    # the bandwidth sink of a GRE tunnel (services/bandwidth.py), removed with the tunnel: its unit and its script, nothing else
    "bw_sink_remove": (r"""n='@NAME@'; systemctl disable --now "nikatel-sink-$n.service" >/dev/null 2>&1 || true
rm -f "/etc/systemd/system/nikatel-sink-$n.service" "/usr/local/sbin/nikatel-sink-$n.py"; systemctl daemon-reload; echo "REMOVED $n"
""", {"NAME": r"^bw\d{1,7}$"}),

    # the Doctor's sweep of leftovers (services/orphans.py): every unit of the tunnel engines on the server with its state and the connections of its process, and the traffic of every GRE link in six seconds. Read only.
    "orphan_look": (r"""tmp=$(mktemp)
systemctl list-units --all --no-legend --plain 'backpack-*' 'backhaul-*' 'paqet-*' 'chisel-*' 'nikatel-gre-*' 'nikatel-sink-*' 2>/dev/null | awk '$2!="not-found"{print $1, $3}' | grep -E '^[a-z0-9@._-]+[.](service|timer) ' > $tmp
ifs=$(sed -n -e 's/^nikatel-gre-check-\([^ ]*\)[.]\(service\|timer\) .*/\1/p' -e 's/^nikatel-gre-\([^ ]*\)[.]service .*/\1/p' $tmp | grep -v '^check-' | sort -u)
for n in $ifs; do [ -d "/sys/class/net/$n" ] && echo "$n $(( $(cat /sys/class/net/$n/statistics/rx_bytes) + $(cat /sys/class/net/$n/statistics/tx_bytes) ))"; done > $tmp.a
sleep 6
while read -r u a; do
  e="-"
  case "$u" in
    backpack-*.service|backhaul-*.service|paqet-*.service|chisel-*.service)
      pid=$(systemctl show -p MainPID --value "$u" 2>/dev/null); e=0
      if [ -n "$pid" ] && [ "$pid" != 0 ]; then e=$(ss -Htnp state established 2>/dev/null | grep -c "pid=$pid,"); fi;;
  esac
  echo "U $u $a $e"
done < $tmp
for n in $ifs; do
  if [ -d "/sys/class/net/$n" ]; then b=$(( $(cat /sys/class/net/$n/statistics/rx_bytes) + $(cat /sys/class/net/$n/statistics/tx_bytes) )); a0=$(grep "^$n " $tmp.a | cut -d' ' -f2); echo "L $n $(( b - ${a0:-$b} ))"; else echo "L $n -1"; fi
done
systemctl list-units --all --no-legend --plain 'backpack-*' 'backhaul-*' 'paqet-*' 'chisel-*' 'nikatel-*' 2>/dev/null | awk '$2=="not-found" && $3=="failed"{print "G", $1}'
echo "D $(grep -l -- 'grep -- "--comment $TAG" |' /usr/local/sbin/nikatel-gre-down-* 2>/dev/null | wc -l)"
rm -f $tmp $tmp.a
""", {}),

    # (1.69.275) GHOST failed units: the unit file is gone (LOAD not-found) but systemd keeps the failed state, and the builder refuses every tunnel test of a server that "has failed tunnel units". The orphan sweep reads them
    # (`G <unit>` in orphan_look) and clears them here: `reset-failed` of the units of OUR engines whose LOAD is not-found and whose state is failed - a unit that exists is never touched, nothing is removed or stopped.
    "ghost_reset": (r"""n=0; for u in $(systemctl list-units --all --no-legend --plain 'backpack-*' 'backhaul-*' 'paqet-*' 'chisel-*' 'nikatel-*' 2>/dev/null | awk '$2=="not-found" && $3=="failed"{print $1}'); do systemctl reset-failed "$u" >/dev/null 2>&1 && n=$((n+1)); done
echo "GHOSTS_RESET $n"
""", {}),

    # (1.69.391) The stop script of a link written before 1.69.391 deletes the firewall rules of every link whose name BEGINS with its own (see `_LINK_FW_DOWN` in services/builder.py). This corrects those scripts in place: the
    # one `grep` gets `-F` and the blank after the tag. Nothing is stopped, started or removed; a script that is right already is not touched. The orphan sweep runs it on a server that still has such a script
    # (`D <count>` in orphan_look), and `remove_tunnel_files` corrects the script of the tunnel it removes before it runs it.
    # (1.69.398) the WATCHDOG of an Iran server (services/watch.py): the script, its list and its unit are written with `put_file`; these two read it and take it off. `watch_state` only reads: the state the
    # watchdog wrote after its last round (`W <tunnel> <ok|fail|handsoff|blind> <failures in a row> <held since, 0 = not> <the port it asks>`, `T <when>`), whether the unit runs (`A`), and its last events
    # (`E <when> <tunnel> <took|gave|fardead|norules|released> ...`). `watch_remove`: the unit is stopped first (so that nothing is taken over again), the ports the watchdog still holds go back
    # (`nikatel-watch release`: only its own rules), then its files go.
    "watch_state": (r"""cat /run/nikatel-watch/state 2>/dev/null
echo "A $(systemctl is-active nikatel-watch.service 2>/dev/null || true)"
tail -n 30 /run/nikatel-watch/events 2>/dev/null
tail -n 120 /run/nikatel-watch/runs 2>/dev/null
true
""", {}),
    "watch_remove": (r"""systemctl disable --now nikatel-watch.service >/dev/null 2>&1 || true
if [ -x /usr/local/sbin/nikatel-watch ]; then /usr/local/sbin/nikatel-watch release || true; fi
rm -f /etc/systemd/system/nikatel-watch.service /usr/local/sbin/nikatel-watch /usr/local/sbin/nikatel-watch.conf
systemctl daemon-reload; rm -rf /run/nikatel-watch
echo "WATCH_REMOVED"
""", {}),

    "link_down_exact": (r"""d=${NIKATEL_SBIN:-/usr/local/sbin}; n=0
for f in "$d"/nikatel-gre-down-*; do
  [ -f "$f" ] || continue
  if grep -q -- 'grep -- "--comment $TAG" |' "$f"; then sed -i 's/grep -- "--comment \$TAG" |/grep -F -- "--comment $TAG " |/g' "$f" && n=$((n+1)); fi
done
echo "DOWN_EXACT $n"
""", {}),

    # a copy of what the engines keep on this server, taken before the sweep removes a leftover (the last five stay)
    "orphan_backup": (r"""d=/var/lib/nikatel-orphans; mkdir -p $d; f=$d/before-$(date +%Y%m%d-%H%M%S).tgz
tar czf "$f" /etc/backhaul /etc/backpack /etc/paqet /etc/nikatel-chisel /etc/systemd/system/*.service /etc/systemd/system/*.timer /usr/local/sbin/nikatel-* 2>/dev/null
ls -1t $d/before-*.tgz 2>/dev/null | tail -n +6 | xargs -r rm -f; echo "BACKUP $f"
""", {}),

    # open / close one port in ufw (only when ufw is active; otherwise a no-op)
    "ufw_allow": (r"""command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | head -1 | grep -q active && ufw allow '@PORT@/@PROTO@' >/dev/null 2>&1; echo UFW_DONE
""", {"PORT": r"^\d{1,5}$", "PROTO": r"^(tcp|udp)$"}),

    # Chisel server key (and a self-signed certificate for the TLS variant) on the Iran server
    "chisel_prepare": (r"""set -e; B=/etc/nikatel-chisel; install -d -m 700 $B
[ -f $B/@NAME@.key ] || /usr/local/bin/nikatel-chisel server --keygen $B/@NAME@.key >/dev/null 2>&1
if [ '@TLS@' = 1 ]; then [ -f $B/@NAME@.crt ] || openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 -subj /CN=nikatel -keyout $B/@NAME@.tls.key -out $B/@NAME@.crt >/dev/null 2>&1; fi
chmod 600 $B/@NAME@.*; echo PREPARED
""", {"NAME": _TNAME, "TLS": r"^[01]$"}),

    # (1.69.316) the Xray xhttps tunnel, the FOREIGN server: its directory, a self-signed certificate (the Iran side pins it) and the hash the Iran config pins, printed as PIN=<sha256 of the leaf certificate> (made by the core itself)
    "xtun_prepare": (r"""set -e; B=/etc/nikatel-xtun; install -d -m 700 $B
[ -f $B/@NAME@.crt ] || openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 -subj /CN=nikatel -keyout $B/@NAME@.key -out $B/@NAME@.crt >/dev/null 2>&1
chmod 600 $B/@NAME@.key $B/@NAME@.crt
echo "PIN=$(/usr/local/bin/nikatel-xray tls hash --cert $B/@NAME@.crt 2>/dev/null | grep -o '[0-9a-f]\{64\}' | head -n 1)"
""", {"NAME": _TNAME}),

    # (the ports of an xhttps tunnel) the Iran config holds every listening port: the new one replaces it (the old one is kept for `xtun_restore`), the unit restarts
    "set_ports_xtun": (r"""set -e; f='/etc/nikatel-xtun/@NAME@.iran.json'
[ -f "$f" ] || { echo "NOFILE"; exit 2; }
cp "$f" "$f.bak-ports"
echo '@B64@' | base64 -d > "$f.new"
mv -f "$f.new" "$f"; chmod 600 "$f"
systemctl restart 'xtun-@NAME@.service'; echo EDITED
""", {"NAME": _TNAME, "B64": r"^[A-Za-z0-9+/=]{1,60000}$"}),

    "xtun_restore": (r"""f='/etc/nikatel-xtun/@NAME@.iran.json'
[ -f "$f.bak-ports" ] || { echo "NOBACKUP"; exit 2; }
cp "$f.bak-ports" "$f"; systemctl restart 'xtun-@NAME@.service'; echo RESTORED
""", {"NAME": _TNAME}),

    # remove everything a BackPack / Paqet / Chisel tunnel (and its test sink) left on a server
    # a tunnel TEST that was cut short (a restart of the panel in the middle of it) leaves its temporary units behind: the test-* units of every engine, the sink,
    # the GRE link, and a backhaul unit whose config forwards the reserved test port. Removing them is safe: no real tunnel is named test-* or forwards that port.
    # (1.69.278) A link of the L2TPv3 kind has no `ip link del`: the kernel keeps its device while its SESSION exists. The sweep used to delete the scripts and the device and only the tunnels WITHOUT a session, so the session,
    # the device and the firewall rules of a cut-short L2TPv3 probe stayed for ever (found on an Iran server, 2026-11-15). Now the sessions of the lp-* / test-* devices go first (the tunnel left empty goes in the next
    # line) and so do the firewall rules whose comment is the tag of such a link (`nikatel-gre-lp-*` / `nikatel-gre-test-*`: the exact tag, with the space that ends it - test-1 is not test-10).
    "purge_test_leftovers": (r"""tp='@TESTPORT@'; n=0
for u in $(systemctl list-units --all --no-legend --plain 'backpack-test-*' 'paqet-test-*' 'chisel-test-*' 'xtun-test-*' 'nikatel-carrier-test-*' 'nikatel-carrier-lp-*' 'nikatel-gre-test-*' 'nikatel-gre-check-test-*' 'nikatel-sink-test-*' 2>/dev/null | awk '{print $1}'); do systemctl disable --now "$u" >/dev/null 2>&1 || true; rm -f "/etc/systemd/system/$u"; systemctl reset-failed "$u" >/dev/null 2>&1 || true; n=$((n+1)); done
for f in $(grep -lE "\"$tp(=|\")|\"$tp:" /etc/backhaul/*.toml 2>/dev/null); do b=$(basename "$f" .toml); systemctl disable --now "backhaul-$b.service" >/dev/null 2>&1 || true; rm -f "/etc/systemd/system/backhaul-$b.service" "$f"; n=$((n+1)); done
for s in /usr/local/sbin/nikatel-gre-up-test-* /usr/local/sbin/nikatel-gre-down-test-* /usr/local/sbin/nikatel-gre-check-test-* /usr/local/sbin/nikatel-bpfw-test-* /usr/local/sbin/nikatel-paqet-fw-test-* /usr/local/sbin/nikatel-sink-test-*; do [ -e "$s" ] && rm -f "$s"; done
rm -f /etc/backpack/test-*.toml /etc/backpack/test-*.metrics.json /etc/paqet/test-*.yaml /etc/nikatel-chisel/test-*.key /etc/nikatel-chisel/test-*.crt /etc/nikatel-chisel/test-*.env /etc/nikatel-xtun/test-* 2>/dev/null
for i in $(ip -o link show type gre 2>/dev/null | awk -F': ' '{print $2}' | cut -d@ -f1 | grep -E '^(test|lp)-'); do ip tunnel del "$i" 2>/dev/null || true; done
for i in $(ip -o link show type wireguard 2>/dev/null | awk -F': ' '{print $2}' | cut -d@ -f1 | grep -E '^(test|lp)-'); do ip link del "$i" 2>/dev/null || true; done
for i in $(ip -o link show type ipip 2>/dev/null | awk -F': ' '{print $2}' | cut -d@ -f1 | grep -E '^(test|lp)-'); do ip link del "$i" 2>/dev/null || true; done
for i in $(ip -o link show type xfrm 2>/dev/null | awk -F': ' '{print $2}' | cut -d@ -f1 | grep -E '^(test|lp)-'); do ip link del "$i" 2>/dev/null || true; done
for ty in gretap vxlan geneve l2tpeth; do for i in $(ip -o link show type "$ty" 2>/dev/null | awk -F': ' '{print $2}' | cut -d@ -f1 | grep -E '^(test|lp)-'); do ip link del "$i" 2>/dev/null || true; done; done
ip l2tp show session 2>/dev/null | awk '/^Session /{sid=$2; tid=$5} /interface name:/{print sid, tid, $3}' | grep -E ' (test|lp)-[a-z0-9-]+$' | while read -r sid tid nm; do ip l2tp del session tunnel_id "$tid" session_id "$sid" 2>/dev/null || true; done
for tag in $(iptables-save 2>/dev/null | grep -oE -- '--comment nikatel-gre-(lp|test)-[A-Za-z0-9-]+' | awk '{print $2}' | sort -u); do for chain in INPUT OUTPUT FORWARD; do iptables -w 5 -S "$chain" 2>/dev/null | grep -- "--comment $tag " | sed 's/^-A/-D/' | while read -r rule; do iptables -w 5 $rule 2>/dev/null || true; done; done; iptables -w 5 -t mangle -S FORWARD 2>/dev/null | grep -- "--comment $tag " | sed 's/^-A/-D/' | while read -r rule; do iptables -w 5 -t mangle $rule 2>/dev/null || true; done; done
for t in $(ip l2tp show tunnel 2>/dev/null | sed -n 's/^Tunnel \([0-9]*\),.*/\1/p'); do ip l2tp show session tunnel_id "$t" 2>/dev/null | grep -qi session || ip l2tp del tunnel tunnel_id "$t" 2>/dev/null || true; done
for s in /usr/local/sbin/nikatel-gre-up-lp-* /usr/local/sbin/nikatel-gre-down-lp-*; do [ -e "$s" ] && rm -f "$s"; done; rm -f /etc/nikatel/ipsec/lp-*.keys /etc/nikatel/wg/lp-*.key 2>/dev/null
for u in $(systemctl list-units --all --no-legend --plain 'nikatel-ipsec-sock-test-*' 2>/dev/null | awk '{print $1}'); do systemctl stop "$u" >/dev/null 2>&1 || true; done
rm -f /etc/nikatel/wg/test-*.key /etc/nikatel/ipsec/test-*.keys /etc/systemd/system/nikatel-carrier-test-*.service /etc/systemd/system/nikatel-carrier-lp-*.service /etc/nikatel-chisel/lp-* 2>/dev/null
systemctl daemon-reload; for p in 'nikatel-gre-test-*' 'nikatel-gre-check-test-*' 'backpack-test-*' 'paqet-test-*' 'chisel-test-*' 'nikatel-sink-test-*'; do systemctl reset-failed "$p" >/dev/null 2>&1 || true; done; echo "PURGED $n"
""", {"TESTPORT": r"^\d{4,5}$"}),

    "other_remove": (r"""n='@NAME@'; k='@KIND@'; p='@PORT@'; pr='@PROTO@'
case "$k" in
  backpack) U="backpack-$n.service backpack-$n-kharej.service"; F="/etc/backpack/$n.toml /etc/backpack/$n-kharej.toml /etc/backpack/$n.metrics.json /etc/backpack/$n-kharej.metrics.json";;
  paqet) U="paqet-$n.service"; F="/etc/paqet/$n.yaml";;
  chisel) U="chisel-$n.service chisel-$n-kharej.service"; F="/etc/nikatel-chisel/$n.key /etc/nikatel-chisel/$n.crt /etc/nikatel-chisel/$n.tls.key /etc/nikatel-chisel/$n.srv.env /etc/nikatel-chisel/$n.cli.env";;
  xtun) U="xtun-$n.service xtun-$n-kharej.service"; F="/etc/nikatel-xtun/$n.iran.json /etc/nikatel-xtun/$n.iran.json.bak-ports /etc/nikatel-xtun/$n.iran.json.new /etc/nikatel-xtun/$n.kharej.json /etc/nikatel-xtun/$n.crt /etc/nikatel-xtun/$n.key";;
esac
for u in $U nikatel-sink-$n.service; do systemctl disable --now "$u" >/dev/null 2>&1 || true; rm -f "/etc/systemd/system/$u"; done
for s in nikatel-bpfw-$n nikatel-paqet-fw-$n; do [ -x "/usr/local/sbin/$s" ] && "/usr/local/sbin/$s" down >/dev/null 2>&1 || true; rm -f "/usr/local/sbin/$s"; done
rm -f $F "/usr/local/sbin/nikatel-sink-$n.py"
[ "$p" != 0 ] && command -v ufw >/dev/null 2>&1 && ufw delete allow "$p/$pr" >/dev/null 2>&1 || true
systemctl daemon-reload; echo "REMOVED $n"
""", {"NAME": _TNAME, "KIND": r"^(backpack|paqet|chisel|xtun)$", "PORT": r"^\d{1,5}$", "PROTO": r"^(tcp|udp)$"}),

    # Abuse-Defender (foreign servers only): drop outgoing traffic to a public list of abused ranges,
    # the panel's own servers / tunnel links / DNS / gateway stay whitelisted; refreshed nightly by cron.
    # 1.56.13 (the owner: it stuck, and an Abuse-Defender that is on the server already must go first): the install STARTS FRESH - the chains, the cron lines and the scripts of an earlier Abuse-Defender
    # (ours or the old one) are removed - and the ranges go in with ONE iptables-restore (a call for each of the thousands of ranges took minutes and the SSH call timed out).
    "abuse_install": (r"""set -e
export DEBIAN_FRONTEND=noninteractive
LAST=$(date +%s); LAPS=0; UPDATED=""
lap() { _n=$(date +%s); LAPS=$((_n - LAST)); LAST=$_n; }          # (the seconds of each step go into its line: the owner, 2026-10-21, "the install took very long" - the script never said which step)
upd() { [ -n "$UPDATED" ] || { apt-get update -y >/dev/null 2>&1; UPDATED=1; }; }          # (the package list is refreshed ONCE, not once for each missing package)
command -v iptables >/dev/null 2>&1 || { upd; apt-get install -y iptables >/dev/null 2>&1; }
command -v curl >/dev/null 2>&1 || { upd; apt-get install -y curl >/dev/null 2>&1; }
command -v crontab >/dev/null 2>&1 || { upd; apt-get install -y cron >/dev/null 2>&1; systemctl enable --now cron >/dev/null 2>&1 || true; }          # (a minimal server has no cron: "crontab: command not found" ended the install after the rules were already in - the owner, 2026-10-19)
if ! dpkg -s iptables-persistent >/dev/null 2>&1; then
  echo iptables-persistent iptables-persistent/autosave_v4 boolean true | debconf-set-selections 2>/dev/null || true
  echo iptables-persistent iptables-persistent/autosave_v6 boolean true | debconf-set-selections 2>/dev/null || true
  apt-get install -y iptables-persistent >/dev/null 2>&1 || true
fi
lap; echo "STEP 1/5 packages checked: iptables, curl, cron (${LAPS} s)"
URL="@URL@"; WL="@WL@"
tmp=$(mktemp)
curl -fsS --max-time 25 "$URL" -o "$tmp" || { echo "LIST-DOWNLOAD-FAILED"; exit 3; }
[ -s "$tmp" ] || { echo "LIST-EMPTY"; exit 3; }
lap; echo "STEP 2/5 the list was downloaded ($(wc -l < "$tmp") lines, ${LAPS} s)"
for c in abuse-defender abuse-defender-custom abuse-defender-whitelist; do
  while iptables -D OUTPUT -j "$c" 2>/dev/null; do :; done
  iptables -F "$c" 2>/dev/null || true; iptables -X "$c" 2>/dev/null || true
done
( crontab -l 2>/dev/null | grep -v -i 'abuse-defender' || true ) | crontab - 2>/dev/null || true
rm -f /root/abuse-defender*.sh /etc/cron.d/abuse-defender*
systemctl disable --now abuse-defender-update.timer >/dev/null 2>&1 || true; rm -f /etc/systemd/system/abuse-defender-update.service /etc/systemd/system/abuse-defender-update.timer
lap; echo "STEP 3/5 an earlier Abuse-Defender was taken off first (chains, cron lines, scripts; ${LAPS} s)"
for c in abuse-defender abuse-defender-custom abuse-defender-whitelist; do iptables -N "$c"; done
for i in $(ip -o link show type gre 2>/dev/null | awk -F': ' '{print $2}' | cut -d@ -f1); do
  case "$i" in gre0|gretap0|erspan0) continue;; esac
  iptables -A abuse-defender-whitelist -o "$i" -j ACCEPT
done
for ip in $WL; do iptables -A abuse-defender-whitelist -d "$ip" -j ACCEPT; done
for ip in $(awk '/^nameserver/{print $2}' /etc/resolv.conf 2>/dev/null | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'); do iptables -A abuse-defender-whitelist -d "$ip" -j ACCEPT; done
gw=$(ip route show default 2>/dev/null | awk '/default/{print $3; exit}')
[ -n "$gw" ] && iptables -A abuse-defender-whitelist -d "$gw" -j ACCEPT
iptables -A abuse-defender-whitelist -d 169.254.169.254 -j ACCEPT
iptables -A abuse-defender-custom -p tcp --dport 25 -j REJECT --reject-with tcp-reset          # (1.69.417) mail sent straight to port 25 is how an exit is used for spam, and the abuse letters follow; mail apps use 465 / 587 / 993, which stay open. The panel's own servers are allowed before this chain is read
{ echo '*filter'; echo '-F abuse-defender'; tr -d '\r ' < "$tmp" | grep -E '^[0-9]+(\.[0-9]+){3}(/[0-9]+)?$' | awk '{print "-A abuse-defender -d " $0 " -j DROP"}'; echo 'COMMIT'; } | iptables-restore --noflush
rm -f "$tmp"
for c in abuse-defender abuse-defender-custom abuse-defender-whitelist; do
  iptables -I OUTPUT 1 -j "$c"
done
lap; echo "STEP 4/5 the rules are in: $(iptables -S abuse-defender | grep -c DROP) ranges blocked; the panel's servers, the tunnel links and the DNS stay allowed (${LAPS} s)"
cat > /root/abuse-defender-update.sh <<'EOF'
#!/bin/bash
# Cron runs this with PATH=/usr/bin:/bin: without the next line iptables-restore and iptables-save are "not found", and the old last line (iptables-save > /etc/iptables/rules.v4) truncated that file to 0 bytes
# every midnight - on 15 servers (seen 2026-12-02) nothing was restored at the next reboot and the protection was gone.
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
save_abuse() {
  # only the abuse chains (and their jumps from OUTPUT) are written into rules.v4, merged into what is there; never an empty file, never the whole live ruleset (it holds rules that must not come back at boot)
  mkdir -p /etc/iptables
  p=$(mktemp); o=$(mktemp); m=$(mktemp)
  { iptables-save -t filter | grep -E '^:abuse-defender'
    iptables-save -t filter | grep -E '^-A OUTPUT -j abuse-defender'
    iptables-save -t filter | grep -E '^-A abuse-defender'; } > "$p"
  n=$(grep -c -E '^-A abuse-defender' "$p")
  grep -v -E '^(:abuse-defender|-A OUTPUT -j abuse-defender|-A abuse-defender)' /etc/iptables/rules.v4 2>/dev/null > "$o" || true
  if grep -q '^\*filter' "$o"; then
    awk -v pf="$p" '/^\*filter/{f=1} f && /^COMMIT/ {while ((getline l < pf) > 0) print l; close(pf); f=0} {print}' "$o" > "$m"
  else
    { cat "$o"; echo '*filter'; echo ':INPUT ACCEPT [0:0]'; echo ':FORWARD ACCEPT [0:0]'; echo ':OUTPUT ACCEPT [0:0]'; cat "$p"; echo 'COMMIT'; } > "$m"
  fi
  if [ "$n" -gt 0 ] && iptables-restore --test < "$m"; then cat "$m" > /etc/iptables/rules.v4; echo "saved $n abuse rules"; fi
  rm -f "$p" "$o" "$m"
}
if [ "$1" = "--save" ]; then save_abuse; exit 0; fi
tmp=$(mktemp)
curl -fsS --max-time 25 "@URL@" -o "$tmp" || exit 1
[ -s "$tmp" ] || exit 1
{ echo '*filter'; echo '-F abuse-defender'; tr -d '\r ' < "$tmp" | grep -E '^[0-9]+(\.[0-9]+){3}(/[0-9]+)?$' | awk '{print "-A abuse-defender -d " $0 " -j DROP"}'; echo 'COMMIT'; } | iptables-restore --noflush
rm -f "$tmp"
save_abuse
EOF
chmod +x /root/abuse-defender-update.sh
if command -v crontab >/dev/null 2>&1; then
  ( crontab -l 2>/dev/null | grep -v 'abuse-defender-update.sh' || true; echo "0 0 * * * /root/abuse-defender-update.sh" ) | crontab -          # (|| true: with set -e an empty crontab - grep finds nothing, status 1 - ended the subshell before the echo, so the cron line was never written)
else      # (no cron here and none could be installed: a systemd timer refreshes the list every night instead)
  cat > /etc/systemd/system/abuse-defender-update.service <<'EOT'
[Unit]
Description=Abuse-Defender list refresh
[Service]
Type=oneshot
ExecStart=/root/abuse-defender-update.sh
EOT
  cat > /etc/systemd/system/abuse-defender-update.timer <<'EOT'
[Unit]
Description=Abuse-Defender list refresh every night
[Timer]
OnCalendar=*-*-* 00:00:00
Persistent=true
[Install]
WantedBy=timers.target
EOT
  systemctl daemon-reload; systemctl enable --now abuse-defender-update.timer >/dev/null 2>&1 || true
fi
lap; echo "STEP 5/5 the list is refreshed every night by $(command -v crontab >/dev/null 2>&1 && echo cron || echo a systemd timer) (${LAPS} s)"
/root/abuse-defender-update.sh --save
echo "ABUSE_OK=$(iptables -S abuse-defender | grep -c DROP)"
""", {"URL": r"^https://raw\.githubusercontent\.com/[A-Za-z0-9._/-]{5,120}$", "WL": r"^(\d{1,3}(\.\d{1,3}){3}( \d{1,3}(\.\d{1,3}){3}){0,200})?$"}),
    "abuse_remove": (r"""for c in abuse-defender abuse-defender-custom abuse-defender-whitelist; do
  while iptables -D OUTPUT -j "$c" 2>/dev/null; do :; done
  iptables -F "$c" 2>/dev/null; iptables -X "$c" 2>/dev/null
done
( crontab -l 2>/dev/null | grep -v -i 'abuse-defender' ) | crontab - 2>/dev/null || true
systemctl disable --now abuse-defender-update.timer >/dev/null 2>&1 || true; rm -f /etc/systemd/system/abuse-defender-update.service /etc/systemd/system/abuse-defender-update.timer
rm -f /root/abuse-defender*.sh /etc/cron.d/abuse-defender*
if [ -s /etc/iptables/rules.v4 ]; then t=$(mktemp); grep -v -E '^(:abuse-defender|-A OUTPUT -j abuse-defender|-A abuse-defender)' /etc/iptables/rules.v4 > "$t" || true; iptables-restore --test < "$t" 2>/dev/null && cat "$t" > /etc/iptables/rules.v4; rm -f "$t"; fi
echo ABUSE_REMOVED
""", {}),

    # (1.69.340) IPv6 off on an exit server (services/noipv6.py, the owner's leak list of 2026-12-06): a sysctl file that survives a reboot (all and default off, the loopback left alone), the old addresses and routes kept in a
    # file, then CHECKED - as many listening sockets and xray processes as before, and the server still reaches the internet over IPv4 - and put back by itself when a check fails.
    # Prints "IPV6_OFF changed|same|reverted|failed|skipped ...".
    "ipv6_off": (r"""F=/etc/sysctl.d/99-nikatel-noipv6.conf
A=$(sysctl -n net.ipv6.conf.all.disable_ipv6 2>/dev/null) || { echo "IPV6_OFF skipped this kernel has no IPv6 switch"; exit 0; }
V6=$(ip -6 addr show scope global 2>/dev/null | grep -c inet6)
if [ -f "$F" ] && [ "$A" = 1 ] && [ "$V6" = 0 ]; then echo "IPV6_OFF same"; exit 0; fi
BK=/root/nikatel-ipv6-before-$(date -u +%Y%m%d-%H%M%S).txt
OD=$(sysctl -n net.ipv6.conf.default.disable_ipv6 2>/dev/null || echo 0)
{ date -u; echo "--- ip -6 addr"; ip -6 addr; echo "--- ip -6 route"; ip -6 route; echo "--- sysctl"; sysctl net.ipv6.conf.all.disable_ipv6 net.ipv6.conf.default.disable_ipv6 net.ipv6.conf.lo.disable_ipv6; echo "--- listeners"; ss -ltnH | awk '{print $4}' | sort; } > "$BK" 2>&1
L0=$(ss -ltnH | wc -l); X0=$(pgrep -cx xray || true)
cat > "$F" <<'EOS'
# nikatel: no IPv6 on an exit server - every name and address goes out over IPv4 only (the owner's DNS / IPv6 leak list, 2026-12-06). Done by the Doctor (services/noipv6.py).
# Undo: remove this file, `sysctl -w net.ipv6.conf.all.disable_ipv6=0 net.ipv6.conf.default.disable_ipv6=0`, then bring the network up again so the addresses come back
# (systemctl restart systemd-networkd on netplan hosts, ifdown eth0 && ifup eth0 on ifupdown hosts); the addresses and routes of before are in /root/nikatel-ipv6-before-*.txt
net.ipv6.conf.all.disable_ipv6 = 1
net.ipv6.conf.default.disable_ipv6 = 1
net.ipv6.conf.lo.disable_ipv6 = 0
EOS
if ! sysctl -q -p "$F" >/dev/null 2>&1; then rm -f "$F"; sysctl -q -w net.ipv6.conf.all.disable_ipv6="$A" net.ipv6.conf.default.disable_ipv6="$OD" >/dev/null 2>&1; echo "IPV6_OFF failed the kernel refused the setting"; exit 0; fi
sleep 2
L1=$(ss -ltnH | wc -l); X1=$(pgrep -cx xray || true); V6=$(ip -6 addr show scope global 2>/dev/null | grep -c inet6)
H=$(curl -4 -s -m 8 -o /dev/null -w '%{http_code}' https://example.com 2>/dev/null || true)
if [ "$L1" -ge "$L0" ] && [ "$X1" -ge "$X0" ] && [ "$H" = 200 ]; then
  echo "IPV6_OFF changed v6=$V6 listeners=$L0/$L1 xray=$X0/$X1"
else
  rm -f "$F"; sysctl -q -w net.ipv6.conf.all.disable_ipv6="$A" net.ipv6.conf.default.disable_ipv6="$OD" >/dev/null 2>&1
  systemctl is-active systemd-networkd >/dev/null 2>&1 && systemctl restart systemd-networkd >/dev/null 2>&1
  echo "IPV6_OFF reverted listeners=$L0/$L1 xray=$X0/$X1 https=${H:-none}"
fi
""", {}),

    # (1.69.341) key-only SSH, three steps (services/hardening.py; the recipe of x7_all.py of 2026-11-15, proven on 25 servers): `sshkey_apply` sets a TEN-MINUTE REVERT TIMER first, then writes a drop-in that sorts
    # before a provider's own file and reloads sshd; the panel then checks from outside, and `sshkey_confirm` stops the timer - or `sshkey_revert` puts the old setting back at once. Each prints "KEYONLY <word> ...".
    "sshkey_apply": (r"""CONF=/etc/ssh/sshd_config.d/00-0-nikatel-keyonly.conf
SVC=ssh
systemctl is-active --quiet ssh || SVC=sshd
[ -d /etc/ssh/sshd_config.d ] || { echo "KEYONLY skipped no sshd_config.d here"; exit 0; }
grep -qE '^[[:space:]]*Include[[:space:]]+/etc/ssh/sshd_config.d/' /etc/ssh/sshd_config || { echo "KEYONLY skipped sshd_config has no Include line"; exit 0; }
[ -s /root/.ssh/authorized_keys ] || { echo "KEYONLY skipped root has no authorized key"; exit 0; }
if [ -f "$CONF" ] && sshd -T 2>/dev/null | grep -q '^passwordauthentication no'; then echo "KEYONLY same"; exit 0; fi
mkdir -p /root/nikatel-sshd-before && cp -a /etc/ssh/sshd_config /etc/ssh/sshd_config.d /root/nikatel-sshd-before/ 2>/dev/null
systemctl stop nikatel-ssh-revert.timer >/dev/null 2>&1; systemctl reset-failed nikatel-ssh-revert.service >/dev/null 2>&1
systemd-run --unit=nikatel-ssh-revert --on-active=600 /bin/sh -c "rm -f $CONF; systemctl reload $SVC" >/dev/null 2>&1 || { echo "KEYONLY skipped the revert timer could not be set"; exit 0; }
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' > "$CONF"
if ! sshd -t; then rm -f "$CONF"; systemctl stop nikatel-ssh-revert.timer >/dev/null 2>&1; echo "KEYONLY failed sshd -t refused the file"; exit 0; fi
systemctl reload $SVC; sleep 1
if sshd -T 2>/dev/null | grep -q '^passwordauthentication yes'; then rm -f "$CONF"; systemctl reload $SVC; systemctl stop nikatel-ssh-revert.timer >/dev/null 2>&1; echo "KEYONLY failed the password login is still on"; exit 0; fi
echo "KEYONLY applied"
""", {}),
    "sshkey_confirm": (r"""systemctl stop nikatel-ssh-revert.timer >/dev/null 2>&1
if sshd -T 2>/dev/null | grep -q '^passwordauthentication no'; then echo "KEYONLY confirmed"; else echo "KEYONLY not confirmed the password login is on"; fi
""", {}),
    "sshkey_revert": (r"""CONF=/etc/ssh/sshd_config.d/00-0-nikatel-keyonly.conf
SVC=ssh
systemctl is-active --quiet ssh || SVC=sshd
rm -f "$CONF"; systemctl reload $SVC; systemctl stop nikatel-ssh-revert.timer >/dev/null 2>&1
echo "KEYONLY reverted $(sshd -T 2>/dev/null | grep -E '^passwordauthentication ' | tr -d '\n')"
""", {}),

    # (1.69.346) ENCRYPTED DNS on an exit server (services/dnsenc.py, the owner's leak list of 2026-12-06 and his order of 2026-12-07): unbound on 127.0.0.1:53 that forwards over TLS (853), an iptables redirect of the plain questions
    # to 1.1.1.1 / 1.0.0.1 / 8.8.8.8 / 8.8.4.4 into it (nat OUTPUT chain NK_DNSENC - nothing is restarted, no customer is cut), and a guard service that takes the redirect off by itself (plain DNS as before) when unbound is not
    # healthy. MODE apply = install + check + take everything out again when a check fails; heal = restart unbound and the guard and test the whole way; remove = take everything out. Proved by hand on DE2 (Ubuntu) and SG (Debian).
    # Prints "DNSENC applied|same|reverted|failed|skipped|blocked|healed|removed ...".
    "dnsenc": (r"""main() {
MODE='@MODE@'
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1
CONF=/etc/unbound/unbound.conf.d/nikatel-dnsenc.conf
GUARD=/usr/local/sbin/nikatel-dnsenc-guard
UNIT=/etc/systemd/system/nikatel-dnsenc-guard.service
DROP=/etc/systemd/system/unbound.service.d/nikatel-dnsenc.conf
MARK=/etc/nikatel-dnsenc.installed-unbound
say() { echo "DNSENC $*"; }
have() { command -v "$1" >/dev/null 2>&1; }
on() { iptables -w 5 -t nat -C OUTPUT -j NK_DNSENC 2>/dev/null; }
wait_on() { local i=0; while [ "$i" -lt "$1" ]; do on && return 0; sleep 2; i=$((i + 2)); done; return 1; }
ms() { python3 "$GUARD" probe up 2>/dev/null | sed -n 's/.*ms=\(-\{0,1\}[0-9]*\).*/\1/p' | head -1; }
do_remove() {
  [ -x "$GUARD" ] && python3 "$GUARD" open >/dev/null 2>&1
  systemctl disable --now nikatel-dnsenc-guard >/dev/null 2>&1
  while iptables -w 5 -t nat -D OUTPUT -j NK_DNSENC 2>/dev/null; do :; done
  iptables -w 5 -t nat -F NK_DNSENC 2>/dev/null; iptables -w 5 -t nat -X NK_DNSENC 2>/dev/null
  systemctl disable --now unbound >/dev/null 2>&1
  rm -f "$UNIT" "$GUARD" "$CONF" "$DROP" /run/nikatel-dnsenc.state
  rmdir /etc/systemd/system/unbound.service.d 2>/dev/null
  systemctl daemon-reload >/dev/null 2>&1
  if [ "$1" = purge ] && [ -f "$MARK" ]; then apt-get purge -y -qq -o DPkg::Lock::Timeout=120 unbound >/dev/null 2>&1; rm -f "$MARK"; fi
  return 0
}
giveup() { do_remove purge; say "$1 $2"; exit 0; }

have flock || { say skipped "no flock here"; exit 0; }
exec 9>/run/nikatel-dnsenc.lock
flock -n 9 || { say skipped "another run is in progress"; exit 0; }
NEWG=$(mktemp); NEWU=$(mktemp)
trap 'rm -f "$NEWG" "$NEWU"' EXIT

cat > "$NEWG" <<'__NK_GUARD__'
#!/usr/bin/env python3
# nikatel-dnsenc-guard: keeps the encrypted-DNS redirect on this exit server ON only while unbound is healthy (services/dnsenc.py).
#   daemon       run for ever: test unbound, take the redirect OFF when it is not healthy (plain DNS again = fail-open), put it back ON when it is
#   open|close   take the redirect off / put it on, once
#   probe KIND   one test: local (the canary asked of unbound), path (the canary asked of 1.1.1.1 - it must be answered by unbound through the redirect),
#                up (a name that does not exist, through unbound and the encrypted upstream), real (example.com through the redirect). Exit 0 = good.
#   status       print the state file
import os
import pwd
import random
import socket
import struct
import subprocess
import sys
import time

CANARY = "canary.nikatel-dnsenc.invalid"
CANARY_IP = "127.0.0.77"
UPSTREAMS = ("1.1.1.1", "1.0.0.1", "8.8.8.8", "8.8.4.4")     # the plain resolvers the exit's Xray asks: what is sent to them goes to unbound instead
CHAIN = "NK_DNSENC"
STATE = "/run/nikatel-dnsenc.state"
DNS_PORT = 53
TICK = 2.0                 # seconds between two looks
UP_EVERY = 5               # the encrypted upstream is tried every 5th look (10 s)
OPEN_AFTER_LOCAL = 2       # two bad looks in a row (4 s) -> plain DNS again
OPEN_AFTER_UP = 3          # three bad upstream tries in a row (30 s) -> plain DNS again
CLOSE_AFTER = 10           # ten good looks (20 s) ...
CLOSE_UP_OK = 2            # ... and two good upstream tries -> the redirect goes back on
FLAP_OPENS = 3             # three openings in an hour: stay open and say "blocked" (the Doctor heals or removes)
FLAP_WINDOW = 3600
SLOW_MS = 1500             # an upstream answer slower than this counts as bad
RESTART_GAP = 20.0         # unbound is restarted at most this often


def log(text):
    print(text, flush=True)


# ------------------------------------------------------------------ a small DNS client (UDP, one A question)
def _query(name, qtype=1):
    tid = random.getrandbits(16)
    head = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    body = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.strip(".").split(".")) + b"\x00" + struct.pack(">HH", qtype, 1)
    return tid, head + body


def _skip_name(buf, i):
    while True:
        n = buf[i]

        if n == 0:
            return i + 1

        if n & 0xC0 == 0xC0:
            return i + 2

        i += 1 + n


def parse(buf, tid):
    '''(rcode, [ipv4 text, ...]) of an answer to the query `tid`, or None when it is not that.'''
    try:
        if len(buf) < 12:
            return None

        rid, flags, qd, an = struct.unpack(">HHHH", buf[:8])

        if rid != tid or not flags & 0x8000:
            return None

        i = 12

        for _ in range(qd):
            i = _skip_name(buf, i) + 4

        ips = []

        for _ in range(an):
            i = _skip_name(buf, i)
            t, c, _ttl, ln = struct.unpack(">HHIH", buf[i:i + 10])
            i += 10

            if t == 1 and c == 1 and ln == 4:
                ips.append(".".join(str(b) for b in buf[i:i + 4]))

            i += ln

        return flags & 0xF, ips
    except (struct.error, IndexError):
        return None


def ask(server, name, timeout=3.0):
    '''(rcode, ips, milliseconds) or None when nothing (or a refusal) came back in time.'''
    tid, pkt = _query(name)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    t0 = time.monotonic()

    try:
        s.connect((server, DNS_PORT))
        s.send(pkt)

        while True:
            r = parse(s.recv(4096), tid)

            if r is not None:
                return r[0], r[1], int((time.monotonic() - t0) * 1000)
    except OSError:
        return None
    finally:
        s.close()


def probe(kind):
    '''(good, text)'''
    if kind in ("local", "path"):
        r = ask("127.0.0.1" if kind == "local" else UPSTREAMS[0], CANARY, 1.5)
        ok = bool(r) and r[0] == 0 and CANARY_IP in r[1]
        return ok, f"{kind} {'ok' if ok else 'BAD'} ms={r[2] if r else -1}"

    if kind == "up":
        r = ask("127.0.0.1", "r%08x.example.com" % random.getrandbits(32), 3.0)       # (a name that does not exist: answered by the upstream, never from a cache)
        ok = bool(r) and r[0] in (0, 3) and r[2] <= SLOW_MS
        return ok, f"up {'ok' if ok else 'BAD'} ms={r[2] if r else -1}"

    if kind == "real":
        r = ask(UPSTREAMS[0], "example.com", 4.0)
        ok = bool(r) and r[0] == 0 and bool(r[1])
        return ok, f"real {'ok' if ok else 'BAD'} ms={r[2] if r else -1}"

    return False, "unknown probe"


# ------------------------------------------------------------------ the redirect (iptables nat OUTPUT, one chain of ours)
def _ipt(*args):
    return subprocess.run(["iptables", "-w", "5", "-t", "nat", *args], capture_output=True, text=True, timeout=30, check=False)


def present():
    return _ipt("-C", "OUTPUT", "-j", CHAIN).returncode == 0


def redirect_off():
    for _ in range(5):
        if _ipt("-D", "OUTPUT", "-j", CHAIN).returncode != 0:
            break

    _ipt("-F", CHAIN)
    _ipt("-X", CHAIN)


def redirect_on():
    if present():
        return True

    try:
        owner = str(pwd.getpwnam("unbound").pw_uid)
    except KeyError:
        owner = "unbound"

    _ipt("-N", CHAIN)

    if _ipt("-F", CHAIN).returncode != 0:
        return False

    rules = [["-A", CHAIN, "-m", "owner", "--uid-owner", owner, "-j", "RETURN"]]            # (unbound's own questions are never sent back to unbound)

    for ip in UPSTREAMS:
        for proto in ("udp", "tcp"):
            rules.append(["-A", CHAIN, "-p", proto, "-d", ip, "--dport", "53", "-j", "REDIRECT", "--to-ports", "53"])

    for r in rules:
        if _ipt(*r).returncode != 0:
            redirect_off()
            return False

    if _ipt("-I", "OUTPUT", "1", "-j", CHAIN).returncode != 0:                  # (the jump goes in last: the chain is whole before anything is sent into it)
        redirect_off()
        return False

    return True


# ------------------------------------------------------------------ the decision (pure)
class Machine:
    '''closed = the redirect is ON (DNS goes through unbound and the encrypted upstream); open = OFF (plain DNS, as before).'''

    def __init__(self, now, closed=False):
        self.closed = closed
        self.local_fail = 0
        self.up_fail = 0
        self.up_ok_run = 0
        self.ok_run = 0
        self.opens = []
        self.blocked = False
        self.since = now

    def feed(self, local_ok, up_ok, now):
        '''One look. local_ok: the canary was answered; up_ok: the upstream try (True / False) or None when none was made this time. Returns 'open', 'close', 'restart' or None.'''
        if up_ok is True:
            self.up_ok_run += 1
            self.up_fail = 0
        elif up_ok is False:
            self.up_ok_run = 0
            self.up_fail += 1

        if self.closed:
            self.local_fail = 0 if local_ok else self.local_fail + 1

            if self.local_fail >= OPEN_AFTER_LOCAL or self.up_fail >= OPEN_AFTER_UP:
                self.closed = False
                self.ok_run = 0
                self.since = now
                self.opens = [t for t in self.opens if now - t < FLAP_WINDOW] + [now]

                if len(self.opens) >= FLAP_OPENS:
                    self.blocked = True

                return "open"

            return None

        self.ok_run = self.ok_run + 1 if local_ok and self.up_fail == 0 else 0

        if self.blocked:
            return None if local_ok else "restart"

        if self.ok_run >= CLOSE_AFTER and self.up_ok_run >= CLOSE_UP_OK:
            self.closed = True
            self.local_fail = 0
            self.since = now
            return "close"

        return None if local_ok else "restart"

    def word(self):
        return "blocked" if self.blocked else ("on" if self.closed else "open")


def write_state(m):
    tmp = STATE + ".tmp"

    with open(tmp, "w") as f:
        f.write(f"state={m.word()} since={int(m.since)} opens={len(m.opens)}\n")

    os.replace(tmp, STATE)


def daemon():
    redirect_off()                                          # (a redirect left by an earlier run goes first: the guard puts it on only after its own looks)
    m = Machine(time.time())
    last_restart = 0.0
    tick = 0
    log(f"guard started: {m.word()}")
    write_state(m)

    while True:
        tick += 1

        try:
            local_ok = probe("path" if m.closed else "local")[0]
            up_ok = probe("up")[0] if tick % UP_EVERY == 0 else None
            now = time.time()
            was = m.word()
            act = m.feed(local_ok, up_ok, now)

            if act == "open":
                redirect_off()
            elif act == "close":
                if not redirect_on():
                    m.closed = False
            elif act == "restart" and now - last_restart >= RESTART_GAP:
                last_restart = now
                subprocess.run(["systemctl", "restart", "unbound"], capture_output=True, timeout=60, check=False)
            elif m.closed and not present():                                                    # (rules wiped by something else: put them back)
                redirect_on()

            if m.word() != was:
                log(f"state {was} -> {m.word()} (opens in the last hour: {len(m.opens)})")

            write_state(m)
        except Exception as e:                                                                  # (one bad look must not end the guard)
            log(f"look failed: {str(e)[:160]}")

        time.sleep(TICK)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""

    if cmd == "daemon":
        daemon()
    elif cmd == "open":
        redirect_off()
    elif cmd == "close":
        return 0 if redirect_on() else 1
    elif cmd == "probe" and len(argv) > 2:
        ok, text = probe(argv[2])
        print(text)
        return 0 if ok else 1
    elif cmd == "status":
        try:
            print(open(STATE).read().strip())
        except OSError:
            print("state=none")
    else:
        print("usage: nikatel-dnsenc-guard daemon|open|close|probe local|path|up|real|status")
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
__NK_GUARD__

cat > "$NEWU" <<'EOS'
[Unit]
Description=Nikatel encrypted-DNS guard (the redirect is on only while unbound is healthy)
After=unbound.service network-online.target
Wants=unbound.service

[Service]
Type=simple
ExecStart=/usr/local/sbin/nikatel-dnsenc-guard daemon
ExecStopPost=/usr/local/sbin/nikatel-dnsenc-guard open
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOS

if [ "$MODE" = remove ]; then
  if [ ! -e "$CONF" ] && [ ! -e "$UNIT" ] && [ ! -e "$GUARD" ] && ! on; then say same "nothing to remove"; exit 0; fi
  do_remove purge
  say removed "plain DNS as before (the redirect, the guard and the resolver are gone)"
  exit 0
fi

if [ "$MODE" = heal ]; then
  if [ ! -f "$CONF" ] || [ ! -x "$GUARD" ] || [ ! -f "$UNIT" ]; then MODE=apply; fi
fi

if [ "$MODE" = heal ]; then
  unbound-checkconf >/dev/null 2>&1 || { say failed "unbound-checkconf refuses the file"; exit 0; }
  systemctl reset-failed unbound >/dev/null 2>&1
  systemctl restart unbound >/dev/null 2>&1
  g=0; for i in 1 2 3 4 5 6 7 8; do python3 "$GUARD" probe local >/dev/null 2>&1 && { g=1; break; }; sleep 2; done
  [ "$g" = 1 ] || { say failed "unbound does not answer after a restart"; exit 0; }
  systemctl restart nikatel-dnsenc-guard >/dev/null 2>&1
  wait_on 80 || { say failed "the guard did not put the redirect back ($(python3 "$GUARD" status 2>/dev/null))"; exit 0; }
  sleep 2
  python3 "$GUARD" probe path >/dev/null 2>&1 && python3 "$GUARD" probe real >/dev/null 2>&1 || { say failed "the redirect is on but the answers are wrong"; exit 0; }
  say healed "lat_ms=$(ms)"
  exit 0
fi

# ---------------------------------------------------------------- apply
if [ -f "$CONF" ] && cmp -s "$NEWG" "$GUARD" && cmp -s "$NEWU" "$UNIT" && systemctl is-active --quiet unbound && systemctl is-active --quiet nikatel-dnsenc-guard && on && python3 "$GUARD" probe path >/dev/null 2>&1; then say same "lat_ms=$(ms)"; exit 0; fi

for c in python3 apt-get iptables systemctl; do have "$c" || { say skipped "no $c here"; exit 0; }; done
M=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
[ "${M:-0}" -ge 250 ] || { say skipped "only ${M:-0} MB of memory is free"; exit 0; }
[ -s /etc/ssl/certs/ca-certificates.crt ] || { say skipped "no certificate bundle here"; exit 0; }
[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] || { say skipped "the clock is not synchronised (TLS needs it)"; exit 0; }
if [ ! -f "$CONF" ] && systemctl is-active --quiet unbound; then say skipped "an unbound that is not ours is running here"; exit 0; fi
B=$(ss -lntuHp 'sport = :53' 2>/dev/null | awk '$5 ~ /^(127\.0\.0\.1|0\.0\.0\.0|\*|\[::\]|\[::1\]):53$/ && $0 !~ /"unbound"/ {print $5; exit}')
[ -z "$B" ] || { say skipped "port 53 on this server is used by something else ($B)"; exit 0; }

FWD=""; N=0
for t in 1.1.1.1:cloudflare-dns.com 1.0.0.1:cloudflare-dns.com 8.8.8.8:dns.google 8.8.4.4:dns.google; do
  ip=${t%%:*}; nm=${t##*:}
  if timeout 5 bash -c "exec 3<>/dev/tcp/$ip/853" 2>/dev/null; then FWD="$FWD    forward-addr: $ip@853#$nm"$'\n'; N=$((N + 1)); fi
done
[ "$N" -ge 1 ] || { say blocked "port 853 (DNS over TLS) is closed from this server"; exit 0; }

BK=/root/nikatel-dnsenc-before-$(date -u +%Y%m%d-%H%M%S).txt
{ date -u; echo "--- resolv.conf"; cat /etc/resolv.conf; echo "--- listeners"; ss -lntuH | awk '{print $1, $5}' | sort; echo "--- nat OUTPUT"; iptables -t nat -S OUTPUT; } > "$BK" 2>&1
L0=$(ss -ltnH | wc -l); X0=$(pgrep -cx xray || true)

if ! dpkg-query -W -f='${Status}' unbound 2>/dev/null | grep -q 'install ok installed'; then
  touch "$MARK"
  [ -n "$(apt-cache policy unbound 2>/dev/null | awk '/Candidate/ && $2 != "(none)" {print $2}')" ] || apt-get update -qq -o DPkg::Lock::Timeout=120 >/dev/null 2>&1
  apt-get install -y -qq --no-install-recommends -o DPkg::Lock::Timeout=120 -o Dpkg::Options::=--force-confold unbound >/tmp/nikatel-dnsenc-apt.log 2>&1 || giveup failed "apt could not install unbound: $(tail -n 2 /tmp/nikatel-dnsenc-apt.log | tr '\n' ' ' | cut -c1-160)"
fi

NP=$(nproc); NT=1; [ "${NP:-1}" -gt 2 ] && NT=2

systemctl stop nikatel-dnsenc-guard >/dev/null 2>&1          # (stopping it takes the redirect off: DNS stays plain while the files and the resolver are rewritten)
cat "$NEWG" > "$GUARD"; chmod 755 "$GUARD"
cat "$NEWU" > "$UNIT"

mkdir -p /etc/systemd/system/unbound.service.d
printf '[Service]\nRestart=always\nRestartSec=2\n' > "$DROP"

cat > "$CONF" <<EOF
# nikatel: encrypted DNS on this exit server (the owner, 2026-12-07: "encrypt DNS ... the Doctor must know what to do when it hits a problem"). Done by the Doctor (services/dnsenc.py).
# unbound listens on the loopback only and sends every question to a DNS-over-TLS upstream. nikatel-dnsenc-guard.service sends the plain questions to 1.1.1.1 / 1.0.0.1 / 8.8.8.8 / 8.8.4.4
# here (an iptables redirect in the nat OUTPUT chain NK_DNSENC, nothing is restarted) and takes the redirect off by itself - plain DNS as before - when this resolver is not healthy.
# Undo: python3 /usr/local/sbin/nikatel-dnsenc-guard open; systemctl disable --now nikatel-dnsenc-guard unbound; rm this file (the Doctor does all of it with the action dnsenc remove).
server:
    interface: 127.0.0.1
    port: 53
    do-ip4: yes
    do-ip6: no
    do-udp: yes
    do-tcp: yes
    access-control: 0.0.0.0/0 allow
    hide-identity: yes
    hide-version: yes
    num-threads: $NT
    msg-cache-slabs: $NT
    rrset-cache-slabs: $NT
    infra-cache-slabs: $NT
    key-cache-slabs: $NT
    msg-cache-size: 16m
    rrset-cache-size: 32m
    cache-min-ttl: 30
    cache-max-ttl: 3600
    prefetch: yes
    serve-expired: yes
    serve-expired-ttl: 3600
    serve-expired-client-timeout: 1500
    tls-cert-bundle: /etc/ssl/certs/ca-certificates.crt
    module-config: "iterator"
    use-syslog: yes
    verbosity: 0
    local-zone: "nikatel-dnsenc.invalid." static
    local-data: "canary.nikatel-dnsenc.invalid. 60 IN A 127.0.0.77"

forward-zone:
    name: "."
    forward-tls-upstream: yes
$FWD
EOF
RK=/etc/unbound/unbound.conf.d/root-auto-trust-anchor-file.conf
if [ -e "$RK" ] && [ ! -s /var/lib/unbound/root.key ]; then          # (Debian's own drop-in names a DNSSEC key file; without the package unbound-anchor it is not there and unbound-checkconf refuses. We do not validate DNSSEC here (the upstream does), so the drop-in is put aside)
  { have unbound-anchor && mkdir -p /var/lib/unbound && unbound-anchor -a /var/lib/unbound/root.key; } >/dev/null 2>&1
  [ -s /var/lib/unbound/root.key ] || mv -f "$RK" /etc/unbound/root-auto-trust-anchor-file.conf.nikatel-off
fi
unbound-checkconf >/tmp/nikatel-dnsenc-check.log 2>&1 || giveup failed "unbound-checkconf refuses the file: $(tail -n 1 /tmp/nikatel-dnsenc-check.log | cut -c1-140)"

systemctl daemon-reload >/dev/null 2>&1
systemctl enable unbound >/dev/null 2>&1
systemctl reset-failed unbound >/dev/null 2>&1          # (the package's own first start fails and loops until our file is in; systemd may have given up on it)
systemctl restart unbound >/dev/null 2>&1
g=0; for i in 1 2 3 4 5 6 7 8; do python3 "$GUARD" probe local >/dev/null 2>&1 && { g=1; break; }; sleep 1; done
[ "$g" = 1 ] || giveup failed "unbound does not answer the canary ($(journalctl -u unbound -n 1 --no-pager 2>/dev/null | tail -n 1 | cut -c1-120))"
g=0; for i in 1 2 3; do python3 "$GUARD" probe up >/dev/null 2>&1 && { g=1; break; }; sleep 2; done
[ "$g" = 1 ] || giveup failed "unbound cannot reach the encrypted upstream ($(python3 "$GUARD" probe up 2>&1 | tail -n 1))"

systemctl enable nikatel-dnsenc-guard >/dev/null 2>&1
systemctl restart nikatel-dnsenc-guard >/dev/null 2>&1
wait_on 90 || giveup reverted "the guard did not turn the redirect on in time ($(python3 "$GUARD" status 2>/dev/null))"
sleep 3
L1=$(ss -ltnH | wc -l); X1=$(pgrep -cx xray || true)
H=$(curl -4 -s -m 8 -o /dev/null -w '%{http_code}' https://example.com 2>/dev/null || true)
P=$(python3 "$GUARD" probe path 2>&1 | tail -n 1); R=$(python3 "$GUARD" probe real 2>&1 | tail -n 1)
if [ "$L1" -ge "$L0" ] && [ "$X1" -ge "$X0" ] && [ "$H" = 200 ] && echo "$P" | grep -q ' ok ' && echo "$R" | grep -q ' ok '; then
  say applied "upstreams=$N threads=$NT lat_ms=$(ms) listeners=$L0/$L1 xray=$X0/$X1"
else
  giveup reverted "a check failed after the redirect went on: listeners=$L0/$L1 xray=$X0/$X1 https=${H:-none} $P / $R"
fi
}
main </dev/null
""", {"MODE": r"^(apply|heal|remove)$"}),

    # shop bot: one UPDATE/INSERT with validated values (statement chosen here, values are quoted by the regexes)
    "bot_sql": (r"""set -a; [ -f '@ENV@' ] && . '@ENV@'; set +a
mysql --batch --raw --default-character-set=utf8mb4 -u "$DB_USER" -p"$DB_PASS" "$DB_NAME" -e @SQL@ 2>&1 | head -c 20000; echo DONE
""", {"ENV": r"^/opt/[A-Za-z0-9._-]{1,40}/db\.env$", "SQL": r"^'(UPDATE|INSERT INTO|DELETE FROM|CREATE TABLE IF NOT EXISTS) [^;'`\\]{1,20000}'$"}),

    # shop bot: dump the live database (before an import, or on request)
    "bot_backup": (r"""set -e; set -a; . '@ENV@'; set +a; mkdir -p /opt/nikabot/backups
F=/opt/nikabot/backups/@NAME@-$(date +%Y%m%d-%H%M%S).sql
mysqldump -u "$DB_USER" -p"$DB_PASS" --single-transaction "$DB_NAME" > "$F"; gzip -f "$F"; echo "BACKUP $F.gz $(stat -c %s "$F.gz")"
""", {"ENV": r"^/opt/[A-Za-z0-9._-]{1,40}/db\.env$", "NAME": r"^[a-z-]{1,24}$"}),

    # shop bot: load a dump (base64 of a .sql.gz taken by bot_backup) into the live database; the panel takes a safety dump first
    "bot_restore": (r"""set -e; set -a; . '@ENV@'; set +a
T=$(mktemp /tmp/botrestore.XXXXXX)
trap 'rm -f "$T"' EXIT
base64 -d > "$T" <<'NIKATEL_B64'
@B64@
NIKATEL_B64
gunzip -t "$T"
gunzip < "$T" | mysql -u "$DB_USER" -p"$DB_PASS" "$DB_NAME"
echo "RESTORED $(mysql -N -u "$DB_USER" -p"$DB_PASS" "$DB_NAME" -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()") tables"
""", {"ENV": r"^/opt/[A-Za-z0-9._-]{1,40}/db\.env$", "B64": r"^[A-Za-z0-9+/=]{16,60000000}$"}),

    # shop bot: keep only the last 7 dumps of the automatic backup (auto-*.sql.gz)
    "bot_prune_dumps": (r"""ls -1t /opt/nikabot/backups/auto-*.sql.gz 2>/dev/null | tail -n +8 | xargs -r rm -f; echo PRUNED
""", {}),

    # the L2TP product (services/l2tp.py): ONE command of the account manager on the entry. CMD is one word of a list; B64 is the JSON list of its arguments (names, passwords, numbers) in base64 - they are handed to the manager as separate
    # arguments (never through a shell) and never appear in this script's text or in the panel's log. The manager prints one JSON line; this prints its last line.
    "l2tp_cmd": (r"""python3 - '@CMD@' '@B64@' <<'__NK_PY__'
import base64, json, subprocess, sys
cmd, raw = sys.argv[1], sys.argv[2]
try:
    args = json.loads(base64.b64decode(raw).decode() or "[]")
    assert isinstance(args, list) and len(args) <= 24 and all(isinstance(a, str) and len(a) <= 200 for a in args)
except Exception:
    print(json.dumps({"error": "bad arguments"}))
    sys.exit(0)
try:
    r = subprocess.run(["/usr/local/sbin/nk-l2tp", cmd] + args, capture_output=True, text=True, timeout=40)
    out = r.stdout.strip()
    print(out.splitlines()[-1] if out else json.dumps({"error": (r.stderr.strip() or "no answer")[:200]}))
except Exception as e:
    print(json.dumps({"error": str(e)[:200]}))
__NK_PY__
""", {"CMD": r"^(add|renew|set|del|show|kick|info)$", "B64": r"^[A-Za-z0-9+/=]{0,8000}$"}),

    # the L2TP product, RESTORE from a backup (services/l2tp.py `restore`): the accounts of a backup (base64 of {"users": {...}}) are checked one by one against the manager's own rules, the file now on the entry is kept first as
    # accounts.json.before-restore-<time> (the last 6 stay), then, under the manager's own lock, MODE=missing puts back only the accounts the entry does not have, MODE=all makes the entry's accounts exactly the backup's (the others are removed, a
    # session of a removed account is ended). The shared key is NEVER touched. The manager writes its files itself (save + chap-secrets), so nothing here edits them by hand. It prints one JSON line.
    "l2tp_restore": (r"""T=$(mktemp /tmp/l2restore.XXXXXX)
trap 'rm -f "$T"' EXIT
base64 -d > "$T" <<'NIKATEL_B64'
@B64@
NIKATEL_B64
python3 - '@MODE@' "$T" <<'__NK_PY__'
import importlib.machinery, importlib.util, json, os, re, shutil, sys, time
mode, path = sys.argv[1], sys.argv[2]
def out(d):
    print(json.dumps(d))
    sys.exit(0)
try:
    spec = importlib.util.spec_from_loader("nk", importlib.machinery.SourceFileLoader("nk", "/usr/local/sbin/nk-l2tp"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    users = json.load(open(path))["users"]
    assert isinstance(users, dict)
except Exception as e:
    out({"error": "the backup could not be read: " + str(e)[:100]})
LIM = 4102444800
def num(v, lo, hi):
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi
def clean(name, a):
    if not (isinstance(name, str) and m.NAME.match(name) and isinstance(a, dict)):
        return None
    pw = a.get("password")
    if not (isinstance(pw, str) and m.PASS.match(pw)) or not num(a.get("limit", 1), 1, 10):
        return None
    r = {"password": pw, "limit": a.get("limit", 1), "note": ""}
    exp = a.get("expires")
    if exp is not None and not num(exp, 0, LIM):
        return None
    r["expires"] = exp
    for k in ("created", "last_seen", "last_limit_hit"):
        if a.get(k) is not None:
            if not num(a[k], 0, LIM):
                return None
            r[k] = a[k]
    for k in ("rx", "tx"):
        if not num(a.get(k, 0), 0, 10 ** 16):
            return None
        r[k] = a.get(k, 0)
    if a.get("quota"):
        if not num(a["quota"], 1, 10 ** 15):
            return None
        r["quota"] = a["quota"]
    if a.get("limit_hits"):
        if not num(a["limit_hits"], 0, 10 ** 9):
            return None
        r["limit_hits"] = a["limit_hits"]
    note = a.get("note", "")
    if not isinstance(note, str) or len(note) > 200 or re.search(r"[\x00-\x1f\x7f]", note):
        return None
    r["note"] = note
    if a.get("disabled"):
        r["disabled"] = True
    sp = a.get("speed")
    if sp:
        if not isinstance(sp, dict):
            return None
        s = {}
        for k in ("down", "up"):
            v = sp.get(k)
            if v is None:
                s[k] = None
            elif isinstance(v, (int, float)) and not isinstance(v, bool) and 0.1 <= v <= 1000:
                s[k] = round(float(v), 3)
            else:
                return None
        if s["down"] or s["up"]:
            r["speed"] = s
    return r
good, bad = {}, []
for n, a in users.items():
    c = clean(n, a)
    if c is None:
        bad.append(str(n)[:30])
    else:
        good[n] = c
if users and not good:
    out({"error": "none of the accounts in the backup is valid"})
if mode == "all" and not good:
    out({"error": "the backup holds no account: nothing was changed (a restore of all accounts from an empty backup would remove every account)"})
added = updated = removed = 0
safety = ""
try:
    with m.locked():
        st = m.load()
        cur = st["users"]
        if os.path.exists(m.STATE):
            safety = "accounts.json.before-restore-%d" % int(time.time())
            shutil.copy2(m.STATE, os.path.join(m.DIR, safety))
            os.chmod(os.path.join(m.DIR, safety), 0o600)
            for p in sorted(x for x in os.listdir(m.DIR) if x.startswith("accounts.json.before-restore-"))[:-6]:
                os.unlink(os.path.join(m.DIR, p))
        if mode == "all":
            for n in list(cur):
                if n not in good:
                    del cur[n]
                    removed += 1
            for n, a in good.items():
                if n in cur:
                    updated += 1
                else:
                    added += 1
                cur[n] = a
        else:
            for n, a in good.items():
                if n not in cur:
                    cur[n] = a
                    added += 1
        m.save(st)
        m.write_chap(st)
        if removed and hasattr(m, "_drop_inactive"):
            m._drop_inactive(st)
except Exception as e:
    out({"error": "the restore stopped: " + str(e)[:120]})
out({"ok": True, "mode": mode, "added": added, "updated": updated, "removed": removed, "skipped": len(bad), "skipped_names": bad[:5], "safety": safety, "total": len(st["users"])})
__NK_PY__
""", {"MODE": r"^(missing|all)$", "B64": r"^[A-Za-z0-9+/=]{16,8000000}$"}),

    # the L2TP product, the REPAIRS of the watch (services/l2tpwatch.py) on an entry (or the direct server) - one word each, nothing of the owner's travels in them:
    # tick = the entry's own 30-second tick now (firewall rules, the route to the exit, expiry); restart = the IPsec and L2TP services and the tick timer; route = the entry sends its customers to this inner address of the exit
    # (the tunnel was rebuilt and its far end changed); mirror = the accounts mirror's timer and one run of it now
    "l2tp_heal": (r"""case '@MODE@' in
  tick) /usr/local/sbin/nk-l2tp-tick >/dev/null 2>&1; echo "HEAL tick route=$(ip route show table 250 2>/dev/null | grep -m1 '^default via' | awk '{print $3}')";;
  restart) systemctl restart strongswan >/dev/null 2>&1; systemctl restart xl2tpd >/dev/null 2>&1; pgrep -x xl2tpd >/dev/null 2>&1 || systemctl start xl2tpd >/dev/null 2>&1; systemctl enable --now nk-l2tp-tick.timer >/dev/null 2>&1; sleep 2
    echo "HEAL restart strongswan=$(systemctl is-active strongswan 2>/dev/null || echo unknown) xl2tpd=$(pgrep -c -x xl2tpd 2>/dev/null) tick=$(systemctl is-active nk-l2tp-tick.timer 2>/dev/null || echo unknown) udp=$(ss -lun 2>/dev/null | grep -oE ':(500|4500|1701)\b' | tr -d ':' | sort -u | tr '\n' ' ')";;
  route) [ -n '@IP@' ] || { echo "HEAL route no-ip"; exit 0; }; /usr/local/sbin/nk-l2tp-route set '@IP@' >/dev/null 2>&1; echo "HEAL route $(ip route show table 250 2>/dev/null | grep -m1 '^default via' | awk '{print $3}')";;
  mirror) systemctl enable --now nk-l2tp-mirror.timer >/dev/null 2>&1; systemctl start nk-l2tp-mirror.service >/dev/null 2>&1; echo "HEAL mirror $(head -c 200 /run/nk-l2tp/mirror.last 2>/dev/null | tr -d '\n')";;
esac
""", {"MODE": r"^(tick|restart|route|mirror)$", "IP": r"^(\d{1,3}(\.\d{1,3}){3})?$"}),

    # the same on the EXIT: reconcile = its rules, routes and timer put back as its file says; add = the pool of the entry routed to this inner address of the entry (the tunnel was rebuilt and the entry's inner address changed)
    "l2tp_exit_heal": (r"""[ -x /usr/local/sbin/nk-l2tp-exit ] || { echo "HEAL exit none"; exit 0; }
case '@MODE@' in
  reconcile) /usr/local/sbin/nk-l2tp-exit reconcile >/dev/null 2>&1;;
  add) /usr/local/sbin/nk-l2tp-exit add '@POOL@' '@IP@' >/dev/null 2>&1;;
esac
systemctl enable --now nk-l2tp-exit.timer >/dev/null 2>&1
echo "HEAL exit rules=$(iptables-save 2>/dev/null | grep -c -- '--comment nk-l2tp-exit') routes=$(tr '\n' ';' < /etc/nk-l2tp/exit-routes.conf 2>/dev/null) forward=$(sysctl -n net.ipv4.ip_forward 2>/dev/null)"
""", {"MODE": r"^(reconcile|add)$", "POOL": r"^(\d{1,3}(\.\d{1,3}){3}/\d{1,2})?$", "IP": r"^(\d{1,3}(\.\d{1,3}){3})?$"}),

    # shop bot: copy every table of the staging database (the real data) over the live one,
    # except the broadcast queues; tables that exist only in one of them are left alone
    "bot_import_stage": (r"""set -e; set -a; . '@ENV@'; set +a
# the staging copy over the live database, table by table and column by column BY NAME (the real database and the bot's own schema differ in the order and the list of columns); the broadcast queues are not copied
TABLES=$(mysql -N -e "SELECT s.table_name FROM information_schema.tables s JOIN information_schema.tables l ON l.table_name=s.table_name AND l.table_schema='$DB_NAME' WHERE s.table_schema='nikabot_stage' AND s.table_name NOT IN ('bc_jobs','bc_messages','send_list')")
[ -n "$TABLES" ] || { echo "NO_STAGE"; exit 1; }
SQL="SET FOREIGN_KEY_CHECKS=0; SET SESSION sql_mode='';"
for t in $TABLES; do
  ROW=$(mysql -N -e "SELECT GROUP_CONCAT(CONCAT('\`',s.column_name,'\`') ORDER BY l.ordinal_position SEPARATOR ','), GROUP_CONCAT(CASE WHEN l.data_type IN ('bigint','int') AND s.data_type IN ('datetime','timestamp') THEN CONCAT('UNIX_TIMESTAMP(\`',s.column_name,'\`)') WHEN l.data_type IN ('datetime','timestamp') AND s.data_type IN ('bigint','int') THEN CONCAT('FROM_UNIXTIME(\`',s.column_name,'\`)') ELSE CONCAT('\`',s.column_name,'\`') END ORDER BY l.ordinal_position SEPARATOR ',') FROM information_schema.columns s JOIN information_schema.columns l ON l.table_schema='$DB_NAME' AND l.table_name=s.table_name AND l.column_name=s.column_name WHERE s.table_schema='nikabot_stage' AND s.table_name='$t'")
  COLS=$(printf '%s' "$ROW" | cut -f1); SEL=$(printf '%s' "$ROW" | cut -f2)
  [ -n "$COLS" ] && SQL="$SQL TRUNCATE TABLE \`$t\`; INSERT INTO \`$t\` ($COLS) SELECT $SEL FROM nikabot_stage.\`$t\`;"
done
mysql -u "$DB_USER" -p"$DB_PASS" "$DB_NAME" -e "$SQL SET FOREIGN_KEY_CHECKS=1;"
# the bot's schema has only primary keys: the panel and the bot join on userid, so these indexes keep every list fast with 15 000 users (best effort)
mysql -u "$DB_USER" -p"$DB_PASS" "$DB_NAME" -e "ALTER TABLE users ADD INDEX IF NOT EXISTS idx_users_userid (userid); ALTER TABLE orders_list ADD INDEX IF NOT EXISTS idx_orders_userid (userid), ADD INDEX IF NOT EXISTS idx_orders_status_id (status, id); ALTER TABLE pays ADD INDEX IF NOT EXISTS idx_pays_user (user_id), ADD INDEX IF NOT EXISTS idx_pays_state_id (state, id);" >/dev/null 2>&1 || true
for t in $TABLES; do echo "TABLE $t $(mysql -N -u "$DB_USER" -p"$DB_PASS" "$DB_NAME" -e "SELECT COUNT(*) FROM \`$t\`")"; done
echo IMPORTED""", {"ENV": r"^/opt/[A-Za-z0-9._-]{1,40}/db\.env$"}),

    # shop bot: the bot's cron on / off - a rename of /etc/cron.d/nikabot (cron ignores names with a dot), nothing is lost
    "bot_cron": (r"""case '@STATE@' in
  on) [ -f /etc/cron.d/nikabot.disabled ] && mv /etc/cron.d/nikabot.disabled /etc/cron.d/nikabot; [ -f /etc/cron.d/nikabot ] && echo "CRON ON" || echo "CRON MISSING";;
  off) [ -f /etc/cron.d/nikabot ] && mv /etc/cron.d/nikabot /etc/cron.d/nikabot.disabled; [ -f /etc/cron.d/nikabot.disabled ] && echo "CRON OFF" || echo "CRON MISSING";;
esac
""", {"STATE": r"^(on|off)$"}),

    # shop bot: write the bot's cron jobs. The file comes base64 from the panel and every line is checked again here: only the five known scripts of the bot, only a plain schedule.
    # At least one active line -> /etc/cron.d/nikabot; none -> the same text is kept as nikabot.disabled (cron ignores names with a dot), nothing is lost.
    "bot_cron_set": (r"""echo '@B64@' | base64 -d > /tmp/nikabot.cron.new || { echo CRON_BAD_B64; exit 1; }
BAD=$(grep -vE '^(#[^`$]*|SHELL=/bin/bash|PATH=[A-Za-z0-9/:._-]+|)$|^(#OFF )?[0-9*/,-]+( [0-9*/,-]+){4} www-data cd /var/www/[A-Za-z0-9._-]+/settings && timeout [0-9]{1,3} php (messagewizwiz|warnusers|rewardReport|tronChecker|dailyjobs)\.php >/dev/null 2>&1$' /tmp/nikabot.cron.new || true)
[ -z "$BAD" ] || { echo CRON_BAD_LINE; unlink /tmp/nikabot.cron.new; exit 1; }
if grep -qE '^[0-9*]' /tmp/nikabot.cron.new; then
  install -m 644 -o root -g root /tmp/nikabot.cron.new /etc/cron.d/nikabot; unlink /etc/cron.d/nikabot.disabled 2>/dev/null || true
else
  install -m 644 -o root -g root /tmp/nikabot.cron.new /etc/cron.d/nikabot.disabled; unlink /etc/cron.d/nikabot 2>/dev/null || true
fi
unlink /tmp/nikabot.cron.new
echo "CRON_SET $(grep -cE '^[0-9*]' /etc/cron.d/nikabot 2>/dev/null || echo 0)"
""", {"B64": r"^[A-Za-z0-9+/=]{1,6000}$"}),
    # shop bot: restart PHP / clear the bot's log files
    "bot_restart_php": (r"""for u in php8.3-fpm php8.2-fpm php-fpm; do systemctl is-active "$u" >/dev/null 2>&1 && systemctl restart "$u" && echo "RESTARTED $u"; done; true
""", {}),
    "bot_clear_logs": (r"""for n in error_log.txt api_trace.txt php_errors.log in_trace.txt; do [ -f '@DIR@'/$n ] && : > '@DIR@'/$n; done; echo CLEARED
""", {"DIR": r"^/var/www/[A-Za-z0-9._-]{1,40}$"}),

    # shop bot: talk to Telegram from the bot server with the bot's own token (the token never leaves it)
    "bot_tg": (r"""TOK=$(grep -oE "botToken *= *'[^']+'" '@DIR@/baseInfo.php' | head -1 | sed "s/.*'\(.*\)'/\1/")
[ -n "$TOK" ] || { echo '{"ok":false,"description":"no bot token in baseInfo.php"}'; exit 0; }
curl -s -m 20 -X POST "https://api.telegram.org/bot$TOK/@METHOD@" -H 'Content-Type: application/json' -d @BODY@ | head -c 4000
""", {"DIR": r"^/var/www/[A-Za-z0-9._-]{1,40}$", "METHOD": r"^(setWebhook|setMyCommands|setChatMenuButton|deleteWebhook)$", "BODY": r"^'\{[^'`\\$]{0,3000}\}'$"}),

    # the same with the JSON body as base64 (messages with any text, keyboards): methods that send or edit, never ones that read the chats
    "bot_tg_json": (r"""TOK=$(grep -oE "botToken *= *'[^']+'" '@DIR@/baseInfo.php' | head -1 | sed "s/.*'\(.*\)'/\1/")
[ -n "$TOK" ] || { echo '{"ok":false,"description":"no bot token in baseInfo.php"}'; exit 0; }
echo '@B64@' | base64 -d | curl -s -m 20 -X POST "https://api.telegram.org/bot$TOK/@METHOD@" -H 'Content-Type: application/json' -d @- | head -c 4000
""", {"DIR": r"^/var/www/[A-Za-z0-9._-]{1,40}$", "METHOD": r"^(sendMessage|editMessageReplyMarkup|editMessageText|setMyCommands|setChatMenuButton|setWebhook|deleteWebhook|pinChatMessage)$", "B64": _B64}),

    # one of the two override files the bot reads (texts, buttons); checked as JSON, owned by the web server user
    "bot_put_json": (r"""set -e; echo '@B64@' | base64 -d > '@PATH@.tmp'
php -r 'exit(json_decode(file_get_contents("@PATH@.tmp"), true) === null ? 1 : 0);' || { unlink '@PATH@.tmp'; echo BAD_JSON; exit 1; }
mv -f '@PATH@.tmp' '@PATH@'; chown www-data:www-data '@PATH@' 2>/dev/null; chmod 0640 '@PATH@'; echo "WROTE @PATH@"
""", {"PATH": r"^/var/www/[A-Za-z0-9._-]{1,40}/settings/(text|button)_overrides\.json$", "B64": _B64}),

    # the Mini App (bot/miniapp in this repository) goes to <bot dir>/app/ one file at a time; PHP is syntax-checked before it replaces the old file
    "bot_miniapp_put": (r"""set -e; mkdir -p "$(dirname '@PATH@')"; echo '@B64@' | base64 -d > '@PATH@.tmp'
case '@PATH@' in *.php) php -l '@PATH@.tmp' >/dev/null 2>&1 || { unlink '@PATH@.tmp'; echo PHP_SYNTAX; exit 1; };; esac
[ -f '@PATH@' ] && cp -f '@PATH@' '@PATH@.prev' || true
mv -f '@PATH@.tmp' '@PATH@'; chown www-data:www-data '@PATH@' 2>/dev/null || true; chmod 0644 '@PATH@'; echo "WROTE @PATH@ $(stat -c %s '@PATH@')"
""", {"PATH": r"^/var/www/[A-Za-z0-9._-]{1,40}/app/(api\.php|index\.html|app\.js|app\.css)$", "B64": _B64}),

    # make the bot read settings/text_overrides.json on top of its values.php: one line in config.php, put there once, checked with php -l
    "bot_texts_hook": (r"""set -e; cd '@DIR@'
grep -q text_overrides.json config.php && { echo HOOKED; exit 0; }
cp config.php "config.php.bak-texts-$(date +%s)"
sed -i '0,/include_once "settings\/values.php";/s//include_once "settings\/values.php"; if(is_file(__DIR__ . "\/settings\/text_overrides.json")){ $__tv = json_decode((string) file_get_contents(__DIR__ . "\/settings\/text_overrides.json"), true); if(is_array($__tv)) $mainValues = array_merge($mainValues, $__tv); }/' config.php
php -l config.php >/dev/null 2>&1 || { cp "$(ls -t config.php.bak-texts-* | head -1)" config.php; echo SYNTAX_ERROR; exit 1; }
grep -q text_overrides.json config.php && echo HOOKED || { echo NOT_HOOKED; exit 1; }
""", {"DIR": r"^/var/www/[A-Za-z0-9._-]{1,40}$"}),

    # probe install: directories, python deps, then start everything
    "probe_prepare": (r"""set -e; mkdir -p /opt/nikatel-probe-manager/{configs,health-state,speed-state,logs} /opt/nikatel-probe/xray /etc/systemd/system
command -v curl >/dev/null 2>&1 || (export DEBIAN_FRONTEND=noninteractive; apt-get update -qq >/dev/null; apt-get install -y -qq curl >/dev/null)
python3 --version; echo PREPARED
""", {}),
    "probe_start": (r"""set -e; cd /opt/nikatel-probe/xray; [ -f xray ] && chmod 755 xray && ./xray version | head -1
cp -f /opt/nikatel-probe-manager/manager.py /usr/local/bin/nikatel-probe; chmod 755 /usr/local/bin/nikatel-probe
systemctl daemon-reload
for u in nikatel-speed-api nikatel-probe-manager nikatel-probe-monitor; do systemctl enable "$u" >/dev/null 2>&1 || true; systemctl restart "$u"; done
systemctl enable --now nikatel-daily-speed.timer >/dev/null 2>&1 || true
sleep 3; for u in nikatel-speed-api nikatel-probe-manager nikatel-probe-monitor; do echo "UNIT $u $(systemctl is-active "$u" 2>/dev/null || echo unknown)"; done
""", {}),

    # run a speed test for one config on the probe (the daily timer does the same for all)
    "probe_speed": (r"""timeout 180 /usr/local/bin/nikatel-probe speed '@NAME@' 2>&1 | tail -n 5
""", {"NAME": r"^[\w .\-]{1,32}$"}),

    # after adding a server: stop the public torrent trackers. The tracker LIST is the public one of Heclalava/blockpublictorrent-iptables (4634 names); how it is applied is ours (1.56.10): that project's own script
    # makes SIX iptables calls per name (27 000 calls, 5-7 minutes) and then maps the names to 0.0.0.0 in /etc/hosts, so its rules only ever drop 0.0.0.0. Here every name is resolved ONCE (in parallel, 2 s each), the
    # addresses go into ONE ipset, and three iptables rules drop it: about a minute. Addresses that are shared - a name that points where more than three others point, or any address of Cloudflare - are never blocked
    # (that would cut ordinary sites and CDN configs); if the CDN list cannot be had nothing is blocked. The refresh script runs daily (cron.daily) and at boot. The whole install runs DETACHED on the server
    # (it survives the SSH call and a restart of the panel); the panel asks `install_status` how far it is.
    "install_btblock": (r"""set -e; d=/var/lib/nikatel-install; mkdir -p $d
if pgrep -f 'nikatel-install/btblock.sh' >/dev/null 2>&1; then echo ALREADY_RUNNING; exit 0; fi
rm -f $d/btblock.ok $d/btblock.fail $d/btblock.out
cat > $d/btblock.sh <<'EOS'
set -e; export DEBIAN_FRONTEND=noninteractive; d=/var/lib/nikatel-install
need() { command -v "$1" >/dev/null 2>&1 || { apt-get update -qq >/dev/null; apt-get install -y -qq "$2" >/dev/null; }; }
need curl curl; need iptables iptables; need ipset ipset; need python3 python3-minimal
command -v crontab >/dev/null 2>&1 || { apt-get update -qq >/dev/null; apt-get install -y -qq cron >/dev/null 2>&1 || true; }          # (a minimal server has no cron: the nightly refresh and the @reboot line below would never run, and the rules - not saved anywhere - would be gone after the first restart)
systemctl enable --now cron >/dev/null 2>&1 || true
command -v ipset >/dev/null 2>&1 || { echo "BT_FAILED: ipset could not be installed"; exit 1; }
cat > /usr/local/sbin/nikatel-btblock <<'EOF'
#!/bin/bash
# Nikatel: blocks the public torrent trackers (the list of Heclalava/blockpublictorrent-iptables). Every name is resolved ONCE (in parallel), the addresses go into one ipset, three iptables rules drop it.
# Shared addresses (a CDN, an address many names point at) are never blocked. Runs from cron.daily and at boot.
set -u
d=/var/lib/nikatel-install; mkdir -p "$d"
w=$(mktemp -d); trap 'rm -rf "$w"' EXIT
if curl -fsSL --max-time 60 https://raw.githubusercontent.com/Heclalava/blockpublictorrent-iptables/main/trackers -o "$w/trackers"; then cp "$w/trackers" "$d/trackers"; else cp "$d/trackers" "$w/trackers" 2>/dev/null || exit 1; fi
if curl -fsSL --max-time 30 https://www.cloudflare.com/ips-v4 -o "$w/cf"; then cp "$w/cf" "$d/cf-ips"; else cp "$d/cf-ips" "$w/cf" 2>/dev/null || exit 2; fi
sort -u "$w/trackers" | grep -E '^[A-Za-z0-9._-]+$' | xargs -P 128 -n 1 sh -c 'timeout 2 getent ahostsv4 "$1" 2>/dev/null | awk -v n="$1" "{print n, \$1}" | sort -u' _ > "$w/pairs"
python3 - "$w/pairs" "$w/cf" > "$w/ips" <<'PY'
import collections, ipaddress, sys
cf = [ipaddress.ip_network(x) for x in open(sys.argv[2]).read().split() if "/" in x]
names = collections.defaultdict(set)
for ln in open(sys.argv[1]):
    p = ln.split()
    if len(p) == 2:
        names[p[1]].add(p[0])
for ip, ns in sorted(names.items()):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        continue
    if not a.is_global or len(ns) > 3 or any(a in c for c in cf):
        continue
    print(ip)
PY
n=$(wc -l < "$w/ips")
[ "$n" -gt 0 ] || exit 3
ipset create -exist bt-block hash:ip maxelem 262144 || exit 4
ipset create -exist bt-block-new hash:ip maxelem 262144 || exit 4
ipset flush bt-block-new
sed 's/^/add bt-block-new /' "$w/ips" | ipset restore -exist
ipset swap bt-block-new bt-block
ipset destroy bt-block-new 2>/dev/null || true
for c in INPUT FORWARD OUTPUT; do iptables -C "$c" -m set --match-set bt-block dst -j DROP 2>/dev/null || iptables -I "$c" 1 -m set --match-set bt-block dst -j DROP; done
echo "$n" > "$d/btblock.count"
EOF
chmod +x /usr/local/sbin/nikatel-btblock
ln -sf /usr/local/sbin/nikatel-btblock /etc/cron.daily/denypublic
printf '@reboot root /usr/local/sbin/nikatel-btblock >/dev/null 2>&1\n' > /etc/cron.d/nikatel-btblock
# what the old script left: the names mapped to 0.0.0.0 in /etc/hosts (they would be resolved to 0.0.0.0 and never blocked) and its rules that drop 0.0.0.0
w=$(mktemp -d)
if curl -fsSL --max-time 30 https://raw.githubusercontent.com/Heclalava/blockpublictorrent-iptables/main/hostsTrackers -o "$w/ht"; then grep -v -x -F -f "$w/ht" /etc/hosts > "$w/hosts.new" || true; [ -s "$w/hosts.new" ] && cat "$w/hosts.new" > /etc/hosts; fi
for c in INPUT FORWARD OUTPUT; do while iptables -D "$c" -d 0.0.0.0/32 -j DROP 2>/dev/null; do :; done; done
rm -rf "$w"
rc=0; bash /usr/local/sbin/nikatel-btblock || rc=$?
[ "$rc" = 0 ] || { echo "BT_FAILED: the rules could not be made (code $rc: 1 no tracker list, 2 no list of the CDN ranges, 3 nothing resolved, 4 no ipset support in the kernel)"; exit 1; }
echo "BT_OK blocked_ips=$(cat $d/btblock.count)" > $d/btblock.out
EOS
nohup setsid bash -c 'bash /var/lib/nikatel-install/btblock.sh > /var/lib/nikatel-install/btblock.log 2>&1 && touch /var/lib/nikatel-install/btblock.ok || touch /var/lib/nikatel-install/btblock.fail' >/dev/null 2>&1 &
echo STARTED
""", {}),

    # after adding a server: a Marzban node (the official installer of Gozargah/Marzban-scripts). It reads the panel's certificate from stdin, then asks about REST (Enter = yes)
    # and the two ports (Enter = 62050 / 62051), and ends in `logs -f`, which never returns: it runs in the background and is stopped as soon as the container is up.
    # Detached like the torrent block: Docker alone can take minutes.
    "install_marzban_node": (r"""set -e; d=/var/lib/nikatel-install; mkdir -p $d
[ "$(id -u)" = 0 ] || { echo NOT_ROOT; exit 1; }
# What is on the server decides (1.69.9; the owner, 2026-10-19: "the Marzban node did not install from the panel" - the folder /opt/marzban-node was there, made by an installer started by hand a few seconds before, nothing ran, and the panel said "already installed, nothing changed" and ended OK):
#   a node that RUNS is done; the panel's own install is followed; ANOTHER installer running (by hand) is not started over and not called done; a folder with nothing running is a half install - it is installed again over it (the official script then asks "override?": y).
if docker ps --format '{{.Names}} {{.Status}}' 2>/dev/null | grep -qi 'marzban-node.* Up'; then echo MZNODE_EXISTS; exit 0; fi
if pgrep -f 'nikatel-install/mznode.sh' >/dev/null 2>&1; then echo ALREADY_RUNNING; exit 0; fi
if pgrep -f '[m]arzban-node.sh' >/dev/null 2>&1; then echo MZNODE_BUSY; exit 0; fi
over=""; [ -d /opt/marzban-node ] && over=" OVER_OLD"
rm -f $d/mznode.ok $d/mznode.fail $d/mznode.out
echo '@B64@' | base64 -d | sed '/^[[:space:]]*$/d' > $d/mznode.cert; chmod 600 $d/mznode.cert
grep -q 'BEGIN CERTIFICATE' $d/mznode.cert || { echo BAD_CERT; exit 1; }
cat > $d/mznode.sh <<'EOS'
set -e; export DEBIAN_FRONTEND=noninteractive
d=/var/lib/nikatel-install; cd $d
command -v curl >/dev/null 2>&1 || { apt-get update -qq >/dev/null; apt-get install -y -qq curl >/dev/null; }
curl -fsSL https://github.com/Gozargah/Marzban-scripts/raw/master/marzban-node.sh -o mz.sh
[ -s mz.sh ] || { echo DOWNLOAD_FAILED; exit 1; }
( [ -d /opt/marzban-node ] && echo y; cat mznode.cert; printf '\n\n\n\n\n' ) | setsid bash mz.sh install > mz-install.log 2>&1 &
ok=0
for i in $(seq 1 200); do sleep 3; if docker ps --format '{{.Names}} {{.Status}}' 2>/dev/null | grep -qi 'marzban-node.* Up'; then ok=1; break; fi; done
sleep 3
pkill -f 'docker.* logs' 2>/dev/null || true; pkill -f 'bash mz.sh' 2>/dev/null || true
if [ "$ok" = 1 ]; then echo "MZNODE_OK $(docker ps --format '{{.Names}} {{.Status}}' | grep -i marzban-node | head -1)" > mznode.out; else echo MZNODE_FAILED; tail -n 12 mz-install.log; exit 1; fi
shred -u mznode.cert 2>/dev/null || true
EOS
nohup setsid bash -c 'bash /var/lib/nikatel-install/mznode.sh > /var/lib/nikatel-install/mznode.log 2>&1 && touch /var/lib/nikatel-install/mznode.ok || touch /var/lib/nikatel-install/mznode.fail' >/dev/null 2>&1 &
echo "STARTED$over"
""", {"B64": _B64}),

    # (1.69.431) a new server that Docker refuses (get.docker.com and Docker Hub answer 403 to some addresses: seen on a real replacement, 2026-12-29, "Failed to install Docker"): the look, Docker from the
    # system's own packages, and the node image carried over from a node that has it (services/pg_nodes.py `_docker_ready`). GET: the answer of Docker's install script; HUB: of Docker Hub (401 = it
    # answers and asks for a login, which is the healthy answer).
    "pgnode_reach": (r"""if command -v docker >/dev/null 2>&1; then echo "DOCKER yes"; else echo "DOCKER no"; fi
if command -v pg-node >/dev/null 2>&1; then echo "CLI yes"; else echo "CLI no"; fi
if command -v apt-get >/dev/null 2>&1; then echo "APT yes"; else echo "APT no"; fi
echo "GET $(curl -s -o /dev/null -m 10 -w '%{http_code}' https://get.docker.com 2>/dev/null || true)"
echo "HUB $(curl -s -o /dev/null -m 10 -w '%{http_code}' https://registry-1.docker.io/v2/ 2>/dev/null || true)"
if docker image inspect @IMAGE@ >/dev/null 2>&1; then echo "IMAGE yes"; else echo "IMAGE no"; fi
true
""", {"IMAGE": r"^[a-z0-9][a-z0-9._/-]{1,60}:[A-Za-z0-9._-]{1,40}$"}),

    "pgnode_docker_own": (r"""export DEBIAN_FRONTEND=noninteractive
command -v docker >/dev/null 2>&1 && { echo DOCKER_OWN_OK already; exit 0; }
command -v apt-get >/dev/null 2>&1 || { echo NO_APT; exit 0; }
timeout 150 apt-get update -qq >/dev/null 2>&1 || true
timeout 400 apt-get install -y -qq docker.io docker-compose-v2 >/var/tmp/nikatel-docker-own.log 2>&1 || { echo DOCKER_OWN_FAILED; tail -n 4 /var/tmp/nikatel-docker-own.log | cut -c1-200; exit 0; }
systemctl enable docker >/dev/null 2>&1 || true
timeout 60 systemctl start docker >/dev/null 2>&1 || true
for i in 1 2 3 4 5 6 7 8 9 10; do docker info >/dev/null 2>&1 && break; sleep 2; done
rm -f /var/tmp/nikatel-docker-own.log
if docker info >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then echo "DOCKER_OWN_OK $(docker --version | cut -c1-60)"; else echo DOCKER_OWN_FAILED; echo "docker does not answer after the install"; fi
""", {}),

    "pgnode_image_save": (r"""docker image inspect @IMAGE@ >/dev/null 2>&1 || { echo NOIMAGE; exit 0; }
[ "$(df --output=avail -k /var/tmp | tail -1)" -gt 400000 ] || { echo NOSPACE; exit 0; }
( umask 077; timeout 240 docker save @IMAGE@ | gzip -1 > /var/tmp/nikatel-pgnode-image.tgz ) || { rm -f /var/tmp/nikatel-pgnode-image.tgz; echo SAVE_FAILED; exit 0; }
echo "SAVED $(stat -c %s /var/tmp/nikatel-pgnode-image.tgz)"
""", {"IMAGE": r"^[a-z0-9][a-z0-9._/-]{1,60}:[A-Za-z0-9._-]{1,40}$"}),

    "pgnode_image_load": (r"""[ -s /var/tmp/nikatel-pgnode-image.tgz ] || { echo NOFILE; exit 0; }
gunzip -c /var/tmp/nikatel-pgnode-image.tgz | timeout 240 docker load >/dev/null 2>&1 || true
rm -f /var/tmp/nikatel-pgnode-image.tgz
if docker image inspect @IMAGE@ >/dev/null 2>&1; then echo LOADED; else echo LOAD_FAILED; fi
""", {"IMAGE": r"^[a-z0-9][a-z0-9._/-]{1,60}:[A-Za-z0-9._-]{1,40}$"}),

    "pgnode_image_clean": (r"""rm -f /var/tmp/nikatel-pgnode-image.tgz; echo CLEAN
""", {}),

    # a PasarGuard node, installed the way PasarGuard documents it: bash -c "$(curl -sL .../pg-node.sh)" @ install. Every answer is given as a flag of the installer (it asks questions in a different order
    # from one release to the next, so answering on stdin lands on the wrong question): -y, --api-key (a UUID: the node's key from the panel, in a 0600 file only while the installer runs and shredded
    # after), --self-signed (the node makes its own certificate, which is then set in the panel: see pgnode_cert), --use-grpc, the ports 62050 / 62051 and --install-service. Detached.
    "install_pasarguard_node": (r"""set -e; d=/var/lib/nikatel-install; mkdir -p $d
[ "$(id -u)" = 0 ] || { echo NOT_ROOT; exit 1; }
command -v pg-node >/dev/null 2>&1 && { echo PGNODE_EXISTS; exit 0; }
if pgrep -f 'nikatel-install/pgnode.sh' >/dev/null 2>&1; then echo ALREADY_RUNNING; exit 0; fi
rm -f $d/pgnode.ok $d/pgnode.fail $d/pgnode.out
( umask 077; printf '%s\n' '@KEY@' > $d/pgnode.key )
cat > $d/pgnode.sh <<'EOS'
set -e; export DEBIAN_FRONTEND=noninteractive
d=/var/lib/nikatel-install; cd $d
command -v curl >/dev/null 2>&1 || { apt-get update -qq >/dev/null; apt-get install -y -qq curl >/dev/null; }
command -v apt-get >/dev/null 2>&1 && { timeout 150 apt-get update -qq >/dev/null 2>&1 || true; }          # (1.69.430) a server that is a few minutes old has not read its package lists yet, and the installer then fails with "Failed to install jq with apt-get" (seen on a real replacement, 2026-12-29)
curl -fsSL https://github.com/PasarGuard/scripts/raw/main/pg-node.sh -o pg-node.sh
[ -s pg-node.sh ] || { echo DOWNLOAD_FAILED; shred -u pgnode.key 2>/dev/null; exit 1; }
timeout 900 bash -c "$(cat pg-node.sh)" @ install -y --api-key "$(cat pgnode.key)" --self-signed --use-grpc --service-port @PORT@ --install-service --api-port @APIPORT@ < /dev/null > pg-install.log 2>&1 || true
shred -u pgnode.key 2>/dev/null || unlink pgnode.key 2>/dev/null || true
pkill -f 'docker.* logs' 2>/dev/null || true
if command -v pg-node >/dev/null 2>&1; then echo "PGNODE_OK installed" > pgnode.out; else echo PGNODE_FAILED; tail -n 12 pg-install.log | cut -c1-200; exit 1; fi
EOS
nohup setsid bash -c 'bash /var/lib/nikatel-install/pgnode.sh > /var/lib/nikatel-install/pgnode.log 2>&1 && touch /var/lib/nikatel-install/pgnode.ok || touch /var/lib/nikatel-install/pgnode.fail' >/dev/null 2>&1 &
echo STARTED
""", {"KEY": r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$", "PORT": r"^[0-9]{4,5}$", "APIPORT": r"^[0-9]{4,5}$"}),      # the installer accepts only a UUID as the node's API key; the ports are 62050 / 62051, or a free pair the plan picked when those are taken

    # update the system packages of the server (apt update + upgrade, no questions, old config files kept); the server is NOT rebooted. Detached.
    "install_os_update": (r"""set -e; d=/var/lib/nikatel-install; mkdir -p $d
[ "$(id -u)" = 0 ] || { echo NOT_ROOT; exit 1; }
command -v apt-get >/dev/null 2>&1 || { echo NO_APT; exit 1; }
if pgrep -f 'nikatel-install/osupdate.sh' >/dev/null 2>&1; then echo ALREADY_RUNNING; exit 0; fi
rm -f $d/osupdate.ok $d/osupdate.fail $d/osupdate.out
cat > $d/osupdate.sh <<'EOS'
set -e; export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get -y -qq -o Dpkg::Options::=--force-confold -o Dpkg::Options::=--force-confdef upgrade
r=no; [ -f /var/run/reboot-required ] && r=yes
echo "OSUPDATE_OK packages updated; a reboot is needed: $r" > /var/lib/nikatel-install/osupdate.out
EOS
nohup setsid bash -c 'bash /var/lib/nikatel-install/osupdate.sh > /var/lib/nikatel-install/osupdate.log 2>&1 && touch /var/lib/nikatel-install/osupdate.ok || touch /var/lib/nikatel-install/osupdate.fail' >/dev/null 2>&1 &
echo STARTED
""", {}),

    # update a PasarGuard PANEL with its own command, the way the owner would type it over SSH (services/pg_update.py follows it): a backup first when @BACKUP@ is 1 and the command has one (a backup that
    # fails stops everything BEFORE anything is changed), then `pasarguard update` (pull the new images, restart). Every command has a time limit and no stdin, so nothing can wait for a key.
    # Detached, like the installs above: the update goes on if the panel that started it restarts.
    "install_pgpanel_update": (r"""set -e; d=/var/lib/nikatel-install; mkdir -p $d
[ "$(id -u)" = 0 ] || { echo NOT_ROOT; exit 1; }
command -v pasarguard >/dev/null 2>&1 || { echo NO_CLI; exit 1; }
if pgrep -f 'nikatel-install/pgpanel.sh' >/dev/null 2>&1; then echo ALREADY_RUNNING; exit 0; fi
rm -f $d/pgpanel.ok $d/pgpanel.fail $d/pgpanel.out
cat > $d/pgpanel.sh <<'EOS'
set -e
if [ "@BACKUP@" = "1" ]; then
  if pasarguard help 2>&1 | grep -qw backup; then
    echo "backup: running the pasarguard backup command"
    timeout 600 pasarguard backup < /dev/null || { echo "BACKUP_FAILED: the backup did not work, nothing was updated"; exit 1; }
    echo "backup: done"
  else
    echo "backup: this pasarguard command has no backup; skipped"
  fi
fi
echo "update: running pasarguard update"
timeout 1500 pasarguard update < /dev/null
echo "PGPANEL_OK the update command finished" > /var/lib/nikatel-install/pgpanel.out
EOS
nohup setsid bash -c 'bash /var/lib/nikatel-install/pgpanel.sh > /var/lib/nikatel-install/pgpanel.log 2>&1 && touch /var/lib/nikatel-install/pgpanel.ok || touch /var/lib/nikatel-install/pgpanel.fail' >/dev/null 2>&1 &
echo STARTED
""", {"BACKUP": r"^[01]$"}),

    # keep a PasarGuard PANEL that runs from a compose file before it is updated (services/pg_auto.py, the nightly update): the image that runs (a local tag + a note with the compose project, service and folder), its
    # compose files and .env, and a dump of its database (pg_dump through the postgres container of the same project, or a copy of the SQLite file); the last three dumps are kept. Nothing is restarted.
    # The words that matter: PANEL_KEPT, DUMP postgres|sqlite|none, OVERRIDES n (files of the panel the owner replaces through the override file); NO_CONTAINER, NO_COMPOSE, TAG_FAILED, DUMP_FAILED.
    "pgpanel_keep": (r"""K=/var/lib/nikatel-install/pgpanel-prev; mkdir -p "$K"; chmod 700 "$K"; rm -f "$K/note.txt"
N=$(docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | awk '$2 ~ /pasarguard\/panel/ {print $1; exit}')
[ -n "$N" ] || { echo NO_CONTAINER; exit 0; }
ID=$(docker inspect --format '{{.Image}}' "$N" 2>/dev/null | head -1); REF=$(docker inspect --format '{{.Config.Image}}' "$N" 2>/dev/null | head -1)
P=$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project" }}' "$N" 2>/dev/null | head -1)
S=$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.service" }}' "$N" 2>/dev/null | head -1)
W=$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' "$N" 2>/dev/null | head -1)
[ -n "$ID" ] && [ -n "$REF" ] && [ -n "$P" ] && [ -n "$S" ] && [ -d "$W" ] || { echo NO_COMPOSE; exit 0; }
docker tag "$ID" nikatel/pg-panel-prev:keep || { echo TAG_FAILED; exit 0; }
for f in docker-compose.yml docker-compose.override.yml compose.yml compose.override.yml .env; do [ -f "$W/$f" ] && cp -a "$W/$f" "$K/$f"; done; chmod 600 "$K/.env" 2>/dev/null
TS=$(date +%Y%m%d-%H%M%S)
PGC=$(docker ps --filter "label=com.docker.compose.project=$P" --format '{{.Names}} {{.Image}}' 2>/dev/null | awk '$2 ~ /^postgres/ {print $1; exit}')
if [ -n "$PGC" ]; then
  if docker exec "$PGC" sh -c 'exec pg_dump -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-postgres}" -Fc' > "$K/db-$TS.dump" 2> "$K/dump.err" && [ -s "$K/db-$TS.dump" ]; then echo "DUMP postgres $K/db-$TS.dump $(stat -c %s "$K/db-$TS.dump")"; else echo "DUMP_FAILED postgres $(tail -c 200 "$K/dump.err" 2>/dev/null | tr '\n' ' ')"; rm -f "$K/db-$TS.dump"; exit 0; fi
elif [ -f /var/lib/pasarguard/db.sqlite3 ]; then
  if cp -a /var/lib/pasarguard/db.sqlite3 "$K/db-$TS.sqlite3"; then echo "DUMP sqlite $K/db-$TS.sqlite3 $(stat -c %s "$K/db-$TS.sqlite3")"; else echo "DUMP_FAILED sqlite"; exit 0; fi
else
  echo "DUMP none (no postgres container in the project $P and no /var/lib/pasarguard/db.sqlite3: the database is somewhere else)"
fi
ls -1t "$K"/db-* 2>/dev/null | tail -n +4 | xargs -r rm -f
printf 'REF=%s\nID=%s\nNAME=%s\nPROJECT=%s\nSERVICE=%s\nDIR=%s\nAT=%s\n' "$REF" "$ID" "$N" "$P" "$S" "$W" "$TS" > "$K/note.txt"
echo "OVERRIDES $( { grep -c ':/code/' "$W/docker-compose.override.yml" 2>/dev/null || true; } )"
echo "PANEL_KEPT $ID"
exit 0
""", {}),

    # update a PasarGuard PANEL that runs from a compose file (services/pg_auto.py), only after pgpanel_keep (a fresh note): the new image is pulled and the panel service ALONE is recreated - its database and the other
    # services of the project are not touched. SAME_IMAGE when the registry has nothing newer than what runs; PULL_FAILED when the pull did not work (nothing was changed); PANEL_UPDATED / PANEL_UPDATE_FAILED.
    "pgpanel_update": (r"""F=/var/lib/nikatel-install/pgpanel-prev/note.txt
[ -n "$(find "$F" -mmin -30 2>/dev/null)" ] || { echo NO_KEEP; exit 0; }
REF=$(sed -n 's/^REF=//p' "$F" | head -1); ID=$(sed -n 's/^ID=//p' "$F" | head -1); S=$(sed -n 's/^SERVICE=//p' "$F" | head -1); W=$(sed -n 's/^DIR=//p' "$F" | head -1)
[ -n "$REF" ] && [ -n "$S" ] && [ -d "$W" ] || { echo NO_KEEP; exit 0; }
cd "$W" || { echo NO_DIR; exit 0; }
if docker compose version >/dev/null 2>&1; then DC="docker compose"; else DC="docker-compose"; fi
if ! timeout 1200 $DC pull -q "$S" > /tmp/nikatel-pgpanel-pull.log 2>&1; then tail -n 5 /tmp/nikatel-pgpanel-pull.log; echo PULL_FAILED; exit 0; fi
NEW=$(docker image inspect --format '{{.Id}}' "$REF" 2>/dev/null | head -1)
[ -n "$NEW" ] && [ "$NEW" != "$ID" ] || { echo SAME_IMAGE; exit 0; }
timeout 600 $DC up -d --no-deps "$S" > /tmp/nikatel-pgpanel-up.log 2>&1; rc=$?
tail -n 8 /tmp/nikatel-pgpanel-up.log
if [ "$rc" -eq 0 ]; then echo "PANEL_UPDATED $NEW"; else echo "PANEL_UPDATE_FAILED $rc"; fi
exit 0
""", {}),

    # put the panel image back that pgpanel_keep kept (only while the note is fresh) and recreate the panel service alone from it. The database is NOT put back: the dump is there for the owner.
    "pgpanel_rollback": (r"""F=/var/lib/nikatel-install/pgpanel-prev/note.txt
[ -n "$(find "$F" -mmin -180 2>/dev/null)" ] || { echo NO_PREV; exit 0; }
REF=$(sed -n 's/^REF=//p' "$F" | head -1); ID=$(sed -n 's/^ID=//p' "$F" | head -1); S=$(sed -n 's/^SERVICE=//p' "$F" | head -1); W=$(sed -n 's/^DIR=//p' "$F" | head -1)
[ -n "$REF" ] && [ -n "$ID" ] && [ -n "$S" ] && [ -d "$W" ] || { echo NO_PREV; exit 0; }
docker image inspect "$ID" >/dev/null 2>&1 || { echo NO_IMAGE; exit 0; }
docker tag "$ID" "$REF" || { echo TAG_FAILED; exit 0; }
cd "$W" || { echo NO_DIR; exit 0; }
if docker compose version >/dev/null 2>&1; then DC="docker compose"; else DC="docker-compose"; fi
timeout 600 $DC up -d --no-deps --force-recreate "$S" > /tmp/nikatel-pgpanel-rollback.log 2>&1; rc=$?
tail -n 8 /tmp/nikatel-pgpanel-rollback.log
if [ "$rc" -eq 0 ]; then echo ROLLED_BACK; else echo "ROLLBACK_FAILED $rc"; fi
exit 0
""", {}),

    # restart the panel service alone (the one known fix for a panel that does not answer after its update, tried once by services/pg_auto.py before the old image comes back)
    "pgpanel_restart": (r"""F=/var/lib/nikatel-install/pgpanel-prev/note.txt
S=$(sed -n 's/^SERVICE=//p' "$F" 2>/dev/null | head -1); W=$(sed -n 's/^DIR=//p' "$F" 2>/dev/null | head -1)
[ -n "$S" ] && [ -d "$W" ] || { echo NO_PREV; exit 0; }
cd "$W" || { echo NO_DIR; exit 0; }
if docker compose version >/dev/null 2>&1; then DC="docker compose"; else DC="docker-compose"; fi
timeout 300 $DC restart "$S" > /tmp/nikatel-pgpanel-restart.log 2>&1; rc=$?
tail -n 5 /tmp/nikatel-pgpanel-restart.log
if [ "$rc" -eq 0 ]; then echo RESTARTED; else echo "RESTART_FAILED $rc"; fi
exit 0
""", {}),

    # change the login password of the SSH user (the payload is base64 of "user:password"; it never appears in the logs). The panel logs in with its key, so it is not affected.
    "set_password": (r"""set -e; u=$(echo '@B64@' | base64 -d | cut -d: -f1); [ "$u" = '@USER@' ] || { echo BAD_USER; exit 1; }
echo '@B64@' | base64 -d | chpasswd && echo PASSWORD_SET
""", {"B64": _B64, "USER": r"^[a-z_][a-z0-9_-]{0,31}$"}),

    # the gateway directory must exist before the binary is copied in
    "xgw_mkdir": (r"""mkdir -p /opt/nikatel-xgw && chmod 755 /opt/nikatel-xgw && echo OK
""", {}),

    # the relay of the outbound (a foreign server): its directory, the binary that was copied there, a config applied with a test and a roll-back, its state, its removal
    "xrelay_mkdir": (r"""mkdir -p /opt/nikatel-xrelay && chmod 755 /opt/nikatel-xrelay && echo OK
""", {}),

    "xrelay_install_bin": (r"""set -e; cd /opt/nikatel-xrelay; chmod 755 xray.new; ./xray.new version >/dev/null 2>&1; mv -f xray.new xray; echo "VER $(./xray version | head -1)"
""", {}),

    "xrelay_apply": (r"""set -e; cd /opt/nikatel-xrelay
echo '@B64@' | base64 -d > config.new.json
if ! ./xray run -test -c config.new.json >/tmp/xrelay-test.out 2>&1; then echo "REFUSED $(tail -n 2 /tmp/xrelay-test.out | tr '\n' ' ')"; exit 0; fi
cat > /etc/systemd/system/nikatel-xrelay.service <<'EOF'
[Unit]
Description=Nikatel outbound relay
After=network-online.target

[Service]
ExecStart=/opt/nikatel-xrelay/xray run -c /opt/nikatel-xrelay/config.json
Restart=always
RestartSec=3
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
EOF
[ -f config.json ] && cp -f config.json config.prev.json; mv -f config.new.json config.json
p='@PORT@'; if iptables -S INPUT 2>/dev/null | head -1 | grep -q DROP; then iptables -C INPUT -p tcp --dport $p -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport $p -j ACCEPT; fi
systemctl daemon-reload; systemctl enable nikatel-xrelay >/dev/null 2>&1; systemctl restart nikatel-xrelay; sleep 2
if systemctl is-active --quiet nikatel-xrelay; then echo "ACTIVE"; else [ -f config.prev.json ] && cp -f config.prev.json config.json && systemctl restart nikatel-xrelay; echo "FAILED $(tail -n 3 error.log 2>/dev/null | tr '\n' ' ')"; fi
""", {"B64": _B64, "PORT": r"^\d{4,5}$"}),

    "xrelay_status": (r"""echo "ACTIVE $(systemctl is-active nikatel-xrelay 2>/dev/null || echo none)"
echo "VER $(/opt/nikatel-xrelay/xray version 2>/dev/null | head -1)"
echo "LISTEN @PORT@ $(ss -ltnH 2>/dev/null | grep -c ":@PORT@ ")"
echo LOG; tail -n 4 /opt/nikatel-xrelay/error.log 2>/dev/null | cut -c1-200
""", {"PORT": r"^\d{4,5}$"}),

    "xrelay_remove": (r"""systemctl disable --now nikatel-xrelay >/dev/null 2>&1 || true; rm -f /etc/systemd/system/nikatel-xrelay.service; systemctl daemon-reload; rm -rf /opt/nikatel-xrelay; echo REMOVED
""", {}),

    # remove the gateway completely (the list in the panel stays)
    "xgw_remove": (r"""systemctl disable --now nikatel-xgw >/dev/null 2>&1 || true; rm -f /etc/systemd/system/nikatel-xgw.service; systemctl daemon-reload; rm -rf /opt/nikatel-xgw; echo REMOVED
""", {}),

    # the CONFIG METER (services/cfgmeter.py): ONE nftables table `inet nikatel_meter` that only COUNTS the bytes of the given ports (policy accept, no drop / redirect / nat verdict anywhere, nothing restarted, no file left on the
    # disk and no boot unit: after a reboot the panel puts the table back at its next turn). The ruleset (base64) is loaded in one transaction (add, delete, new): the old table is read first and printed between OLD and ENDOLD, so
    # the bytes counted since the last read are not lost. "METER_ON" / "METER_FAIL <why>".
    "meter_apply": (r"""command -v nft >/dev/null 2>&1 || { echo "METER_FAIL this server has no nft (nftables is not installed)"; exit 0; }
echo "BOOT $(cat /proc/sys/kernel/random/boot_id 2>/dev/null)"
t=$(nft list table inet nikatel_meter 2>/dev/null) && { echo OLD; echo "$t" | awk '@NFTAWK@'; echo ENDOLD; }
err=$(echo '@B64@' | base64 -d | nft -f - 2>&1) && echo METER_ON || echo "METER_FAIL $(echo "$err" | head -3 | tr '\n' ' ' | cut -c1-200)"
""".replace("@NFTAWK@", _NFT_AWK), {"B64": _B64}),

    # the way back: the table is deleted (its counters are printed first). Nothing else was ever changed, so nothing else is undone. "METER_OFF" / "METER_FAIL <why>".
    "meter_remove": (r"""command -v nft >/dev/null 2>&1 || { echo "METER_OFF this server has no nft"; exit 0; }
t=$(nft list table inet nikatel_meter 2>/dev/null) && { echo OLD; echo "$t" | awk '@NFTAWK@'; echo ENDOLD; nft delete table inet nikatel_meter 2>&1 | head -2; }
nft list table inet nikatel_meter >/dev/null 2>&1 && echo "METER_FAIL the table is still there" || echo METER_OFF
""".replace("@NFTAWK@", _NFT_AWK), {}),

    # the Bale relay (services/bale.py): make its folder (0700) after checking that this server has a python3 that can run it. "RELAY_READY <python version>" / "RELAY_FAIL <why>".
    "relay_prepare": (r"""command -v python3 >/dev/null 2>&1 || { echo "RELAY_FAIL this server has no python3"; exit 0; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null || { echo "RELAY_FAIL python3 on this server is older than 3.8"; exit 0; }
python3 -c 'import sqlite3, ssl, http.client' 2>/dev/null || { echo "RELAY_FAIL python3 on this server lacks sqlite3 or ssl"; exit 0; }
mkdir -p /opt/nikatel-relay/data /opt/nikatel-relay/outbox && chmod 700 /opt/nikatel-relay /opt/nikatel-relay/data /opt/nikatel-relay/outbox
echo "RELAY_READY $(python3 -V 2>&1)"
""", {}),

    # the way back: stop it, take its unit, program and config (the bot token) away. Its data (the customers who started the bot) stays unless PURGE is 1. "REMOVED".
    "relay_remove": (r"""systemctl disable --now nikatel-relay >/dev/null 2>&1 || true
rm -f /etc/systemd/system/nikatel-relay.service /opt/nikatel-relay/bale_relay.py /opt/nikatel-relay/config.json
systemctl daemon-reload
if [ '@PURGE@' = 1 ]; then rm -rf /opt/nikatel-relay; fi
echo REMOVED
""", {"PURGE": r"^[01]$"}),

    # the Doctor puts the resolvers of a foreign server in order when its first one does not answer (services/nodedns.py): the public resolvers are tried FROM the server, the ones that answer go first (the old ones stay behind them),
    # `options timeout:2 attempts:2`; the host's file and, when the node runs in Docker on the host network, the container's copy (written in place: nothing is restarted). Measured before and after; the old files are put back when the lookup
    # did not get better. Stops (DNS_SKIP) on a link (systemd-resolved), when the lookup is fast, or when fewer than two resolvers answer. The old file is kept as /etc/resolv.conf.nikatel-bak. Last line: DNS_OK <ms before> <ms after> <first resolver> | DNS_SKIP <why> | DNS_FAIL <why>.
    "dns_heal": (r"""RC=/etc/resolv.conf; BAK=/etc/resolv.conf.nikatel-bak; BAKC=/etc/resolv.conf.nikatel-bak-ctr
lookup() { best=$(for i in 1 2 3; do t=$(curl -s -o /dev/null -m 7 -w '%{time_namelookup}' https://www.gstatic.com/generate_204 2>/dev/null); rc=$?; [ "$rc" = 6 ] && t=9; echo "${t:-9}"; done | sort -n | head -1); awk -v t="${best:-9}" 'BEGIN { printf "%d", t * 1000 }'; }
ask() ( s=$(date +%s%N); exec 3<>/dev/udp/$1/53 || exit 1; printf '\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x03www\x07gstatic\x03com\x00\x00\x01\x00\x01' >&3; if read -t 1.5 -n 1 -u 3 x; then e=$(date +%s%N); echo $(( (e - s) / 1000000 )); fi )
command -v curl >/dev/null 2>&1 || { echo "DNS_SKIP curl is not installed"; exit 0; }
[ -L $RC ] && { echo "DNS_SKIP /etc/resolv.conf is a link (systemd-resolved)"; exit 0; }
[ -f $RC ] || { echo "DNS_SKIP there is no /etc/resolv.conf"; exit 0; }
before=$(lookup)
if [ "$before" -lt 1000 ]; then echo "DNS_SKIP the lookup is fast now ($before ms)"; exit 0; fi
ok=""; n=0
for ip in 8.8.4.4 1.0.0.1 9.9.9.9 208.67.222.222 8.8.8.8 1.1.1.1; do ms=$(ask $ip); if [ -n "$ms" ] && [ "$ms" -lt 300 ]; then ok="$ok $ip"; n=$((n+1)); fi; done
if [ "$n" -lt 2 ]; then echo "DNS_SKIP fewer than two public resolvers answer from this server"; exit 0; fi
[ -e $BAK ] || cp -p $RC $BAK
CT=0
if command -v docker >/dev/null 2>&1 && [ "$(docker inspect node --format '{{.HostConfig.NetworkMode}}' 2>/dev/null)" = host ]; then CT=1; [ -e $BAKC ] || docker exec node cat /etc/resolv.conf > $BAKC 2>/dev/null; fi
old=$(grep '^nameserver' $RC | awk '{print $2}')
{ echo "# written by Nikatel (the Doctor): the resolver listed first did not answer, every lookup waited seconds. The original is $BAK"; for ip in $ok; do echo "nameserver $ip"; done; for ip in $old; do case " $ok " in *" $ip "*) ;; *) echo "nameserver $ip";; esac; done; echo "options timeout:2 attempts:2"; } > $RC.nk-new
chmod 644 $RC.nk-new && mv -f $RC.nk-new $RC
if [ "$CT" = 1 ]; then sleep 3; first=$(docker exec node sh -c "grep -m1 '^nameserver' /etc/resolv.conf" 2>/dev/null | awk '{print $2}'); want=$(grep -m1 '^nameserver' $RC | awk '{print $2}'); [ "$first" = "$want" ] || cat $RC | docker exec -i node sh -c 'cat > /etc/resolv.conf'; fi
sleep 2
after=$(lookup)
if [ "$after" -gt 500 ]; then cp -p $BAK $RC; if [ "$CT" = 1 ] && [ -e $BAKC ]; then cat $BAKC | docker exec -i node sh -c 'cat > /etc/resolv.conf'; fi; echo "DNS_FAIL the lookup did not get better ($before ms -> $after ms); the old files are back"; exit 0; fi
echo "DNS_OK $before $after $(grep -m1 '^nameserver' $RC | awk '{print $2}')"
""", {}),
}


def run_action(node: Node, name: str, params: Mapping[str, str] | None = None, timeout: int = 90) -> str:
    """Run one reviewed action. Refused while the panel is read-only."""
    if get_settings().read_only:
        raise SSHError("the panel is in read-only mode: set NIKATEL_READ_ONLY=false on the server to allow repairs")

    if name not in ACTIONS:
        raise ValueError(f"unknown action {name!r}")

    script, rules = ACTIONS[name]
    params = dict(params or {})

    for key, rule in rules.items():
        value = str(params.get(key, ""))

        if not re.fullmatch(rule, value):
            raise ValueError(f"bad value for {key}: {value[:40]!r}")

        script = script.replace(f"@{key}@", value)

    log.info("action %s on %s params=%s", name, node.host, {k: ("…" if k in ("B64", "KEY", "TOKEN") else v) for k, v in params.items()})   # payloads (files, passwords, keys) stay out of the log
    return _exec(node, script, timeout)


def run_way(node: Node, way: str, name: str, params: Mapping[str, str] | None = None, action: bool = False, timeout: int = 40) -> str:
    """Run one reviewed script (or action) on a server that is closed from abroad, through a SOCKS address on the panel's own host (`way`, 127.0.0.1:port; services/natout.py). That line is very thin, so it has a shared
    connection of its OWN (the control path `w-...`): the other jobs of the panel never find it and never pour their work into it. Nothing falls back on it by itself."""
    if not re.fullmatch(r"127\.0\.0\.1:\d{2,5}", way):
        raise ValueError("bad way in")

    if action:
        if get_settings().read_only:
            raise SSHError("the panel is in read-only mode: set NIKATEL_READ_ONLY=false on the server to allow repairs")

        script = render_action(name, params or {})
        log.info("action %s on %s through the way in", name, node.host)
    else:
        script = _script_text(name, params)

    s = get_settings()
    (s.data_dir / "cm").mkdir(parents=True, exist_ok=True)
    cmd = ["ssh", "-i", str(s.ssh_key), "-p", str(node.port), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={s.known_hosts}", "-o", "ConnectTimeout=25",
           "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4", "-o", "Compression=yes", "-o", "LogLevel=ERROR", "-o", "ControlMaster=auto", "-o", f"ControlPath={s.data_dir / 'cm' / 'w-%C'}",
           "-o", "ControlPersist=600", "-o", f"ProxyCommand=nc -X 5 -x {way} %h %p", "--", target(node), "bash -s"]

    try:
        r = subprocess.run(cmd, input=script.encode(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, check=False)
    except FileNotFoundError:
        raise SSHError("ssh is not installed on the panel server") from None
    except subprocess.TimeoutExpired:
        _stop_master(cmd[:-3] + ["-O", "stop"] + cmd[-3:-1])
        raise SSHError(f"timeout after {timeout}s") from None

    out = r.stdout.decode("utf-8", "replace")

    if r.returncode != 0:
        raise SSHError(("the way into Iran does not answer" if r.returncode == 255 else (out.strip().splitlines() or [f"exit {r.returncode}"])[-1])[:200], r.returncode)

    return out


def render_action(name: str, params: Mapping[str, str]) -> str:
    """The exact script an action would run - for dry runs. Validates like run_action, touches nothing."""
    if name not in ACTIONS:
        raise ValueError(f"unknown action {name!r}")

    script, rules = ACTIONS[name]

    for key, rule in rules.items():
        value = str(params.get(key, ""))

        if not re.fullmatch(rule, value):
            raise ValueError(f"bad value for {key}: {value[:40]!r}")

        script = script.replace(f"@{key}@", value)

    return script.strip()


def fresh_login(node: Node, password: bool = False, timeout: int = 30) -> tuple[bool, str]:
    """(1.69.341) ONE login that does NOT share the connection the panel keeps for the server (ControlPath none): with the panel's key (`password` False), or an attempt that offers a password only - what is printed
    says which methods the server still takes (`auth_methods`). Returns (the login was accepted, what ssh printed)."""
    s = get_settings()
    cmd = ["ssh", "-p", str(node.port), "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={s.known_hosts}",
           "-o", "ConnectTimeout=15"]

    if password:
        cmd += ["-v", "-o", "PreferredAuthentications=password,keyboard-interactive", "-o", "PubkeyAuthentication=no"]
    else:
        cmd += ["-i", str(s.ssh_key), "-o", "IdentitiesOnly=yes", "-o", "LogLevel=ERROR"]

    try:
        r = subprocess.run(cmd + ["--", target(node), "true"], capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)[:200]

    return r.returncode == 0, ((r.stderr or "") + (r.stdout or ""))[-4000:]


def auth_methods(text) -> list[str]:
    """Pure (1.69.341): the methods a server still takes, from the `-v` text of a refused login ("Authentications that can continue: publickey,password"); the last such line counts. [] when it says nothing."""
    found = re.findall(r"Authentications that can continue: ([A-Za-z0-9,-]+)", str(text or ""))
    return found[-1].split(",") if found else []


def run_raw(node: Node, script: str, timeout: int = 60) -> str:
    """Arbitrary command - refused while the panel is read-only. Changing anything on a server
    goes through a named, reviewed action, never through this directly from an API handler."""
    if get_settings().read_only:
        raise SSHError("the panel is in read-only mode: no commands that change servers")

    log.info("raw command on %s: %s", node.host, script[:120].replace("\n", " "))
    return _exec(node, script, timeout)
