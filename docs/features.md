# Features

Everything the panel does, by area. Where a feature has its own page in the UI the name is in **bold**.
(The panel's interface is English; the shop bot and its Mini App are Persian.)

## 1. Dashboard
| | |
|---|---|
| Number chips | tunnels up / total, servers online, problems now (the chip opens the Log box on *Problems*), and the getting-started card |
| Log | ONE box that replaces the old Infrastructure health, Problems and Activity boxes: everything the panel does and everything that goes wrong, with plain words. **Live** shows the newest rows and adds new ones by itself (Pause holds the list still); **History** has every row since the first day (last hour / 24 hours / 7 / 30 days / all time / chosen dates, pages of 50 / 100 / 200). **Search** (every word must be found: in the sentence, the technical detail, the name, who did it), result chips (*All · Problems · Failed · Not finished · Succeeded*) and one drop-down box of the categories with their counts (Tunnels, Servers, Repairs, Background jobs, Requests, Your actions, …). Failed operations, errors and operations that never ended (a restart cut them) are logged as rows of their own; a click opens a row with its technical details, *Only this name* and *What happened around it*. **Download** gives every matching row as CSV. **Nothing in the log is ever deleted** |
| Tunnel connections | the small card beside the Log: only the connection of the tunnels - «10 of 12 connected», a bar of connected / unstable / disconnected, and every tunnel with its state and for how long, the broken ones first; a click opens the tunnel |
| Open page learns of an update | a page left open across an Update used to keep the old scripts for ever (the three old boxes stayed on screen). Now it asks `/api/health` once a minute (and when the tab comes to the front) for the change time of the newest page file and compares it with its own; when they differ twice in a row it loads itself again with a fresh address. A window or a field with typed text holds it back: a bar says «The panel was updated» with a Reload button, and the page reloads as soon as that is over. It never does it twice for the same update within ten minutes. |
| Message bar | the panel's own messages in one bar under the header (click for the last ones) |

## 2. Nodes (servers)
* **The Lab (1.49.0; the section that was called Servers is called Lab since 1.49.1 - its list is Any, the kinds that have a profile (Foreign · Iran · PasarGuard), and + Add profile at the end; the old Foreign and Iran lists are out of the project, a copy is kept outside):** a **profile** comes first - nothing is on the page until one is added, and **Add profile** offers what the owner named: **Iran server**, **Foreign server**, **PasarGuard node**. One list, with the tabs **Any · Foreign · Iran · PasarGuard** (a kind has its tab only while a profile of it exists); the cards and icons of the old list (the flag over the name - Iran has its flag too - and the server with its two lights), with the columns **Profile** (name, address, provider), **Serves** (the nodes that run on it, its tunnels), **IP** (1.53.2; it took the place of the State column - the state is the colour of the icon, the 24-hour strip is in the Overview), **Load** and **Traffic** (Mbit/s of the card of the default route). A server is added new (name, address, SSH, optional password), several at once (one per line), or picked from the ones the panel already has (**Already in the panel**: name, address and provider listed, with a search and **Select all** - nothing moves a server onto the page by itself); **a PasarGuard node needs a connected PasarGuard panel** - its option is grey until one is, and asking for it leads to connecting one with the **API key** of the panel (or a username and password - used once for a token, or kept if asked) - and then lists the nodes of the panel to pick. **One "⋯" menu** (in a card, in the header of a window, over the Node view) holds what used to be rows of buttons; the dangerous item is last and red. The window of a server has **Overview** (the state in plain words with the button that fixes it, the three boxes, the strip, what runs on it, the last results), **Node** (the Node view of PasarGuard plus the traffic of the week and the users online of the last day) and **Monitor** (the strip of 1 h - 7 days and the charts); the window of a node profile is the Node view. The **Panel** item of the menu is grey with a lock only while no panel is connected, and says so when it is clicked.
* **Iran / Foreign lists** with the monitoring view inside: CPU, RAM, swap, disk, load, traffic, connections, busiest process, Abuse-Defender rules; sampled every 2 minutes over SSH; 24 h charts.
* **Server window** (More): Overview (system, resources, access, *Provider* with its website link and a site check, location and security, tunnels on it) · Charts 24 h · Tools · Console · **Node** (below).
* **PasarGuard nodes live with their server (1.48.0):** a node and the server it runs on are one row. The Panel column of the list names the panels whose node runs on the server (matched by address, or through the DNS); a click opens the window of the server on its **Node** view: what the panel knows about the node (state and the panel's sentence about it, address and ports, Xray and node versions, core config, traffic since the reset and all time, data limit, coefficient, what the node reports about itself - CPU, RAM, speed, how long it runs) and every operation - **Log, Usage, Resources, Latency, Certificate, Edit, Restart, Disable / Enable** and **More…** (resync users, reset counters, update the node, update Xray, update the geo files, delete). The log, the usage, a form open *inside* the window with a Back link. A server that is no node yet has the offer **Make a node…** there (install, read the certificate, add it to the panel). A server that carries nodes of several panels has a chip for each. The nodes of a Marzban panel show their state and the way to their panel.
* **The Nodes… menu of the list** (once one server carries a PasarGuard node, every server has a tick): what is done to the nodes of the **ticked** servers (restart, enable, disable, reset the counters, update, delete - one confirm, the panels' bulk routes), what concerns a **whole panel** (add a node by hand, users online over time, backups of the nodes, restart every node, clear the usage data) and **Nodes outside our servers** - the nodes of your panels whose address is none of your servers, each with the same Node view and "Add to servers".
* **Tools**: GRE test, console with presets, connect with the password once (installs the panel's key), forget host key, "filtered in Iran?" check (your Iran servers + check-host.net), Abuse-Defender install / remove, open in Windows ssh / PuTTY / MobaXterm with your own key, reboot.
* Add one server or many at once (where it is - Iran or foreign - is found from its address; its GRE links are checked by themselves once it answers); edit, disable, delete (nothing changes on the server); country of foreign servers by majority vote of four services; hosting provider (name, website, AS) from registry data.
* **Gateway & outbounds**: a plain Xray pushed to an Iran server over SSH (ports forwarded to foreign nodes, borrowed vless / vmess / trojan / ss configs as the way out during internet cuts, modes auto / borrowed / direct, exit test per config) and the Xray outbounds of every panel with backup, validation and automatic rollback.

## 3. Tunnels
* **Tunnel manager**: health every minute (units on both sides, GRE interface, 20 pings, forwarded ports, one HTTP request through the tunnel) plus one HTTP request through the first forwarded port from the server itself and from another Iran server (the users' path): data decides, the ping over the GRE link only matters when no data passes; with a reason per state and hysteresis against flapping - a link that failed 3 of the last 10 checks stays *degraded* ("the link flaps") even when this check passed, so users' cuts are never shown green; More window with quality, ports, rebuild, history, remove; detect tunnels already on the servers and adopt them.
* **Create**: backhaul-over-GRE (preflight of both servers, free control port, path-MTU measurement, kernel tuning, hold test, rollback on failure), plus BackPack, BackPack Direct, Paqet and Chisel engines; "choose for me" ranks the Iran servers for the foreign one. Before a build the ports are checked: a port already used on the chosen Iran server stops the build with a sentence (choose another server or port); a tunnel that already carries the port to the same foreign server can be replaced (removed first), and the CDN records that served only it follow the new Iran server through the failover.
* **Tunnel test**, in two tabs. *Tunnel test*: builds a temporary tunnel per chosen transport, measures latency / jitter / loss / download, compares, removes it; Advanced lists the transports; the live log stays on the page. *Network advisor*: for an existing tunnel, tests every type between its two servers and says which is best today; "Use" replaces the tunnel with that type (same name and ports, the old type comes back if the new one fails).
* **Core update**: backhaul / Xray version on every server against the newest release, verified download.
* **DNS · IP switch**: the records of every domain of your DNS accounts (several ArvanCloud accounts and Cloudflare under one list) like the account's own page - Type · Name · Value · TTL · Cloud - with add / edit / delete of A records, a Restore for every change, the failover plans and the connection status of each account. The automatic IP switching is paused while it is tested; a record can always be changed by hand.
* **Tunnel Doctor** (tunnels only), in two tabs. *Working now*: the tunnels that are down, degraded or lossy, what the Doctor is doing with each, Diagnose (both sides, the route, GRE, control port, data path), Fix with AI (restart → rebuild → a new GRE link → another type, and the move to another Iran server through the IP switch), Fix all, Explain with AI; the CPU-on-the-cores card (RPS for a server whose packets sit on one core); the History of the problems and whether they were solved. *Analyst*: what the history says - a profile of every tunnel (availability, outages and how long they last, normal latency and whether it is rising, weak hours, verdict), the tunnels at risk, outages that come together on tunnels of one server, what fixes what (how often each step healed which cause), and the servers at the peak hours (idle, redundant, busy) with a look at each one's own network and a one-click fix of the kernel settings. The smart repair asks the Analyst before it climbs: a step that failed again and again is skipped. Auto-repair with limits (2 plain restarts per tunnel per hour, a smart repair every half hour, never when a server is off, never in a storm).

## 4. Panels (configs and Marzban / PasarGuard)
* **Configs**: the probe's configs with status, ping (green < 800 ms, yellow 800-999, red above), daily speed, 24 h history; groups per subscription with chips; inline tunnel and CDN port; v2rayN-style editor; subscriptions import / sync / edit (nodes in categories, untick = never comes back); Ping all, Speed test all, Delete all; single delete without a question; direct configs are judged by TCP reachability from Iran, CDN-fronted ones by name (SNI) too.
* **Panel** (the Marzban / PasarGuard panels; ONE page of tabs since 1.47.0 - Users was called Panels until 1.43.0): **General** (the first tab, 1.48.0: usage with users over time and subscription apps, system, settings of the panel) · **Users** (search, status filter, edit, bulk disable / enable / renew; on a PasarGuard panel the whole user window - devices, the last fetches of the subscription, the subscription in each client format - and the **More…** tools: owner, template, reset, new links, delete, shift end dates or data limits, set the Shadowsocks method, clean up, new users from a template) · **Configs** (1.54.0; Hosts, Access and Core are one section: **Add** - choose a protocol and the panel makes the inbound, the group, the host and a user template; **Hosts** (edit, clone, disable; on a PasarGuard panel every field and the advanced settings); **Groups**; **Core**) · **＋ Account type** (1.53.0, a button in Access, Hosts and Core: pick the protocol - eleven kinds: VLESS REALITY, REALITY with Vision, WebSocket, gRPC, Trojan, VMess, Shadowsocks, and Trojan / VLESS WebSocket with a certificate the panel makes and pins in the link - and the panel chooses the name, the address, the port and the keys and makes the inbound, the group and the host - and, if ticked, a user template that gives the group - in one step, checked first, read back, taken back if a step fails) · **Access** (groups; the user templates and client templates are a tab of General since 1.53.5) · **Core** (the Xray configs, one inbound from a form, delete several at once) · **Admins** (admins - several at once -, API keys, roles); the nodes of a PasarGuard panel are in the windows of the servers they run on (Servers, above), and "Nodes 2 / 2" in the bar of a panel lists them beside their servers. The top of the page is ONE row (1.53.0): outside General it only switches between the PasarGuard panels and holds, in the same row, what the tab has (search, filters, buttons); adding, editing and removing a panel is General's. Every page with tabs is a group of the left menu (the arrow opens its tabs). A list you can act on in bulk has tick boxes. The route matrix: docs/pasarguard-coverage.md. Users and hosts are read from the panel only when their tab opens. A small test user per panel keeps a test config alive on the probe. The Configs section is switched off in the menu for now.

## 5. Shop bot
The PHP bot on its own server, run from the panel (see [`shop-bot.md`](shop-bot.md)): Overview · Payments (to confirm → ✅ / ❌ like the bot) · Orders · Users · Plans (quick add: category, server, time, volume, price) · Categories · Servers (the panels it sells from) · Discounts · Gift codes · Broadcast · Tickets · Texts and buttons · Settings (switches, payment keys) · Tools (**Mini App**, backups, apps list, top-up prices, tables, SQL, stats, webhook, command menu, restart PHP, dump, clear logs, import the real database).

## 6. Telegram Mini App
The customers' app inside Telegram, installed from the panel: services with live usage, buying from the wallet, renew, extra volume and days, card-to-card top-up with the receipt sent to the admins, history and cashback, gift codes, lucky wheel, tickets, referral, apps, outage reports. Details in [`../bot/miniapp/README.md`](../bot/miniapp/README.md).

## 7. Alerts, reports, backups
* **Alerts** (Telegram): one DOWN after N failed checks *and* a minimum down time (default 4 min), one UP after a stable period, reminders optional (off by default), a FLAPPING notice then quiet for hours when something goes down and up repeatedly; mute per item; maintenance windows.
* **Daily report** at a chosen hour; preview and send now.
* **Encrypted backups** (aes-256, passphrase set once) kept locally and sent to Telegram; one-command restore.

## 8. Settings
Account (password, two-step sign-in with recovery codes, reset by Telegram code, **API tokens** with a scope for scripts, bots and AI) · Alerts · Backups · Probe (primary + standby with failover, installer for any Iran server) · Repairs & AI (auto-repair level and delay, Anthropic key) · Shop bot (where it runs) · Appearance (themes, day / night, text size, animations) · **PasarGuard** (1.48.0: the newest releases of PasarGuard, its node and Xray beside what each panel and node runs; **nodes updated one at a time**, each connected again with its new version before the next; **the panel itself updated on its own server** with the official `pasarguard backup` + `pasarguard update`, the name typed back) · Update (one click from GitHub with rollback, tunnel cores).

## 9. Interface
Plain JS, no build step; hover fade on every button and row; a loading box and automatic retry so a page switch never shows the old page; fixed-height log boxes; **fluid layout**: the page shrinks with the window (rows stay rows, bars and tabs are one row, a table cuts its texts with "…" and drops its less important columns by the width of its box), locks at 560 px on a desktop window, and has a phone layout with a bottom bar (`?fluid=0` brings the old card layout back); the installer, the updater and the docs are in the repository.

## Customer notices while the internet is cut (Bale)
| | |
|---|---|
| **Settings → Api & Key → Bale · customer notices** | a small Bale bot on one Iran server (`relay/bale_relay.py`): customers start it once and may link their subscription; it tells them by itself when the server has lost the whole outside world for a few minutes and again when it is back; customers can write to you in the same chat and you answer from your own Bale (so an owner abroad with only Bale reachable can run it: `/send`, `/cut`, `/back`, `/info`). Install / update / remove from the box, the state read from the server, the texts changeable. Design and limits: [`bale.md`](bale.md) |

## The layered look, second phase (1.69.291)

Three additions (the owner, 2026-11-19, «بریم فاز بعدی»). (1) The quality job (`quality`, the latency, jitter and loss of every tunnel, every 30 minutes) took 156 seconds one tunnel after the other on the live fleet - the only background test
that was fully serial (the rest already run their servers in a pool, some on purpose slowly): now every Iran server is a lane (its tunnels one after the other, so a small server is never asked for two measurements at once) and six lanes run at once.
(2) A tunnel that the layered look restarted and that STILL resets new connections two looks later gets another type built beside it without a cut (`pathprobe.escalate`: the best other type that works on the pair and is not known to be unsteady,
the same swap as every automatic change, no speed gain asked for), once in 24 hours per tunnel, never a protected one, not while more than a third of the looked-at tunnels have that verdict at once. (1.69.298: when the tunnel's own warm standby is another type that is up already and is not known to be unsteady, the FIRST look after the restart that still says so is enough, `ESCALATE_FAST`, and that type is taken - no second look is waited for.) (3) The tunnel window has a Layers row: what each layer
answered (fresh TLS handshakes through, out of those tried) and the verdict. Not built: a DNS layer (a name that points at a CDN or rotates on purpose would be accused) and the configs behind a CDN name.

## The layered look: where is the problem (1.69.290)

When the users of a config suffer, the Doctor used to ask one question - how fast is the tunnel - and a speed test of one big connection hides a tunnel that stalls or resets NEW connections. On 2026-11-19 a config answered 24-85 % of the probe's
tests for two days while its foreign server, its DNS and the Iran network to its Iran server were all fine; only the tunnel instance reset new connections (one restart cured it). Now a job (`pathprobe`, every 30 minutes) looks at every layer
between a user and the internet, lightly and in parallel: for the user port of every config that rides a tunnel, N fresh connections - the TCP connect time and the TLS handshake with the config's own SNI, nothing sent after it, a few kilobytes
in all. Three layers: the NODE (from the panel's host, abroad: the foreign server's inbound port, no tunnel, no Iran network), the TUNNEL (on its Iran server itself, 127.0.0.1: the tunnel and the node behind it, no network in between; one ssh call
per Iran server, its ports in threads there) and the PATH (from other Iran servers to the Iran server's own address - only for a tunnel whose users suffer while the first two are fine, and only a failure of every vantage counts). The verdict is the
first layer that fails - `node`, `tunnel`, `path`, `ok` - kept in the record of the tunnel (`layers`) and changed only after two looks in a row; a layer that was not measured accuses nobody, and when most nodes fail at once from the panel's host
the panel's host is the blind one and no node is judged. What is done: a tunnel whose settled verdict is `tunnel` (the node answers, the tunnel resets) is restarted on both ends - the same action as the Restart button - at most once in six hours, only in the
modes fix and move, never a protected one, never while the Doctor's own affairs wait; and a foreign server whose node does not answer for two looks in a row gets a small tag next to its name (the Tunnels table and the server's window) with an event,
which goes when the node answers again. The volume (about 100 MB a day for thirty configs) is counted in the day's volume of the Doctor's tests. The rule of 1.69.288 (a better type beside a tunnel whose users suffer) now also fires when the Doctor's memory calls
the type the tunnel runs as UNSTEADY and no faster type is known: the best other type that works on the pair is taken, and the swap is not asked for a speed gain over a number that hides the fault.

## The duplicate sweep does not side with the old tunnel (1.69.289)

When a move builds a tunnel beside the old one and the users still hold the old one, the two serve the same ports of the same foreign server and the duplicate sweep (`janitor`) judges the group: the keeper is the busiest tunnel that is up AND
measured. 12 of 26 tunnels of the owner's panel cannot be measured - chisel, BackPack wss / wssmux / stealth / tcpmux have no traffic counters. So when the new tunnel was one of those, the old one was always the keeper: on 2026-11-18 the sweep
pointed the DNS name that the Doctor's own move had changed BACK at the old tunnel, and the new tunnel was neither keeper nor extra for good (it stayed called -mv). Now a tunnel that cannot be measured but is up and has a DNS name tied to it is the keeper
(when no measured tunnel of the group is tied to a name), no name is ever pointed at a tunnel while the use of any tunnel of the group is not known (`consolidation_target`), and the old tunnel goes when it is quiet for three hours and no name is tied
to it - after which the -mv name of the new one is dropped by the tidy round. Two tunnels that cannot be told apart are still told once a day and nothing is removed.

## A tunnel whose users suffer gets a faster type beside it (1.69.288)

The Doctor grades every tunnel by what its users really get (`userq`: the share of the probe's tests that answered, the ping against the config's own week, the speed). When the grade falls to poor or bad it looks and says where the problem is -
and when the tunnel itself is healthy (bandwidth, loss, delay, servers) it said "beyond the tunnel" and did nothing. On 2026-11-17 a config on a tunnel built that morning answered 51-75 % of its tests for a day, the tunnel had no failed check and a
steady delay, and the Doctor said so three times. Now, when the grade has been poor or bad for three hours, the Doctor's own look still says "beyond the tunnel" (not down, not slow, no loss, no busy server) and its memory of the pair knows a clearly faster type
(`bandwidth._faster_row`: at least five times what the tunnel gives and at least 20 Mb/s) that is not known to be unsteady, that type is built beside the tunnel and the users go over without a cut - the same swap as every automatic change of type (`doctor._run_retype`
with auto, `swap.beside`: speed test through the new tunnel, handover, the old tunnel removed last, `retypewatch` puts the old type back when the users leave). The rails: the modes fix and move, nothing while a failover or a mass disruption is on (`quiet_now`),
two swaps at once, the day's volume of tests, once in 24 hours per tunnel, a protected tunnel never, and nothing when more than a third of the graded tunnels suffer at once (then it is the probe or the foreign side). A tunnel is tried at most every six hours.
What stays: a type that only tested fast is not proof - the swap measures it through itself again and refuses it when it is not clearly better. Not proved on a real tunnel.

**A much faster type is taken even when no type of the pair is proven steady (1.69.300).** The look for a better type (`bandwidth._upgrade_check`) wanted the better type to be proven steady (75 % or more of its kept tests). On a pair where
every type had a failed test that can never be met, so a slow type that a repair had put on as a stopgap stayed for ever, while the Doctor's own memory held a type that carried seven times as much (the owner, 2026-11-23: of two
configs of the same kind one gave 188 Mb/s and the other 73). Now, when the running type is not proven steady either and the memory knows a type whose SLOWEST kept full test still gave twice the running type's number (and 100 Mb/s
more), with no failed full test in the last week, at most 1 % loss and a ping about the same, the Doctor builds that type beside the tunnel (the swap: measured through itself, rolled back when it is not clearly better, the users
are not cut). A type that only a latency test called poor is not left out (that test scores a type from its ping alone); one that a full test called poor is. Not for a tunnel that was cut in the last 6 hours (that is the repair's
business). The speed bar of the swap is the pair test of the running type, not the tunnel's own reading: on a tunnel that runs over a link the own reading can be the link's. Every other rail is as before: once in 24 hours per tunnel,
one change an hour for the whole panel, never a protected tunnel, the modes fix and move only. Not proved on a real tunnel.

**A move keeps the type the speed tests know to be fast (1.69.305).** When the Doctor moves or returns a tunnel it tests the types between the new Iran server and the foreign server, by delay and loss alone, and built the best
score. That score cannot tell a fast type from a slow one (on a route of 80 ms every BackPack type scores 44, a Backhaul type over a link 60): a tunnel that gave 1000 Mb/s went back to its home server as a type that gives 120
and the DNS followed (`knowledge.move_objection`, `failover._speed_objections`). Now a type is left out when the memory has speed tests of the type the tunnel runs (its slowest passed full test, on its own pair, the new pair or
the other Iran servers' pairs to the same foreign server) and the other type has none, or at best under half of it (and 100 Mb/s less); the delay score chooses among what is left, and the type stays when nothing is left. A
return that fails is not tried again for 3 hours (and not more than 3 times a day), and not at all while another tunnel of the panel holds a port the tunnel forwards on that server (it was tried every 10 minutes for hours,
nine minutes of tests each time). The old tunnel of a move whose traffic counters cannot be read (a BackPack tunnel shows none, so it was always called quiet) is removed only when at most 5 connections are open on its ports
(`ssh.port_conns`, `autopilot._wait_quiet(conns=)`), otherwise it is kept as before.

**A transport that the newest BackPack breaks stays on the older release (1.69.302).** BackPack v2.0.0 answers its multiplexed transports (`tcpmux`, `wsmux`, `wssmux`) badly under many new connections: on a test
tunnel with 250 new connections a second it served about 740 of 15 000 and logged «forwarded port: the queue is full, dropping a client» (a tunnel that is "up" while its users have a bad connection for hours), where
v1.8.5 served all but one or two on the same servers, the same config, only the binary of the unit changed (the owner, 2026-11-24: «wssmux worked before the BackPack 2 update»). `engines.PINS` names the release
(`v1.8.5`), the file beside the newest one (`/usr/local/bin/backpack-v1`) and the transports; `build_other._build` puts that file on both servers (`engines.ensure_pinned_on_node`, the panel's cache holds the
release, it is downloaded and verified when missing; no unit is restarted) and writes the units of such a transport against it. Every other transport and the Update button for the newest release are unchanged;
the two ends of a tunnel always run the same release. A tunnel built before keeps the binary it was built with.

**A type is given a speed test where other Iran servers proved it (1.69.301).** The rule above needs a speed number of the better type on THE PAIR, and a pair can hold none: the night survey asks only delay and loss, a type that
such a test calls poor is nobody's rival, and it is not tested again for a month - so after the Doctor moved Germany-2's tunnel to another Iran server, the new pair knew no BackPack type's speed at all and the rule had nothing to
act on (the owner, 2026-11-24). Now the verify survey of a live pair whose running type is not proven steady also tests (one per pair, `knowledge.scout_kinds`) a kind that has no speed test on the pair but that the pairs of
OTHER Iran servers to the same foreign server carried at twice the running type's number (and 100 Mb/s more) at their worst, in at least three full tests, none failed in a week (`knowledge.cousin_worsts`). A kind with such
outside proof needs only ONE passed full test on the pair to be taken by the rule above (its slowest test still has to clear the bar); the swap still builds it beside the tunnel and measures it through itself first. Not proved on
a real tunnel.

## The failovers of one outage do not collide (1.69.287)

When several Iran servers are cut or off in the same minute, every one of them is planned and started at once, and their tunnels go to the Iran servers that are left. Two things made some of those failovers end "not ok" (2026-11-17, four
Iran servers cut from abroad at once; two of the four failovers did not finish): (1) the target of a plan was the best ranked server with the tunnels already on their way counted, but not their PORTS - two tunnels that listen on the
same port went to the same server and the second build stopped with "port 8072 is already in use on the Iran server"; (2) two plans that built tunnels between the same two servers (the dead servers carried tunnels to the same foreign server) - the
second build was refused at once with "a tunnel between these two servers is already being built" and the tunnel it had taken off the dead server was put back dead. Now `failover.assign_target` passes over a server where a port of the plan is taken
already - by a tunnel of the panel there, or by a tunnel on its way from another plan of the same minute (`coming_ports`) - for the next server that can carry all the tunnels (`pick_free_target`), and the story says so (`ports_note`); when no server has
them free the best ranked one stays the target, as before. `autopilot._build_kind` waits for a busy pair (every 15 seconds, up to ten minutes) instead of failing. A move the operator started (`strict`) already proved its ports free; this is the same
for the automatic one, from the panel's own record (the listening ports are not read over SSH: a failover must not wait for that).

## A Servers folder is a wall (1.69.286)

A Servers folder that holds an Iran server AND a foreign server is a private folder (the owner, 2026-11-18, two servers of a friend's panel kept in a folder of their own: nothing of the fleet may be tunneled onto them, and the Doctor must watch them). The servers of a
private folder are chosen only for tunnels between servers of that folder: the smart choice of Create tunnel, the Doctor's resource, quality, capacity and return moves, the temporary test tunnel of a cut tunnel, a plan with a target the panel chose, the AI commander's move, the
relay strand, the outbound relay the panel suggests and the Bale watch list all leave them out. Their Iran servers also run none of the panel's own probes (the vantages, "filtered in Iran?", the config and TCP reach, the SSH jump, the site and SNI checks, the ping round, the loss locator);
the fleet still looks at them, so the Doctor watches them like any other server. The fleet itself (Iran servers in one folder, foreign servers in others) is not private: nothing changes for it. A choice made by hand (the Move button, Create tunnel with an Iran server picked)
stays the owner's. The rule lives in `nikatel/services/folders.py`.

## A tunnel called -mv gets its own name when the old one is gone (1.69.285)

A move builds its new tunnel beside the old one under a temporary name (`<name>-mv`, or `-mw` when the old one already carries `-mv` on the servers) and gives it the old name when the old tunnel is removed. Two things left the temporary
name on a tunnel for good: the old tunnel is kept when users still hold it half an hour after the DNS changed (the move says so and skips the rename), and the janitor can remove the plain-named tunnel later as "an extra copy" of the
`-mv` one. On 2026-11-18 three tunnels of the owner's list ended in `-mv`; nothing renamed them afterwards, because `tidy_names` only followed Iran server names. Now the tidy round (every ten minutes, never while a failover runs or waits, never
in a read-only panel) also renames a tunnel called `<name>-mv` / `-mw` when it is older than the move's own half hour, the name before the suffix is one the panel made (`<foreign>-<iran>` of any Iran server, with or without `-N`, or its first
eleven characters: a long name is cut before the suffix) and the tunnel it replaced is gone - the name is free. It takes the name the panel gives on the Iran server it runs on, unique among the tunnels. A name chosen by hand, a standby, a protected
or switched-off tunnel and a name that is not a panel name are left alone. The configs that name it, the alert mutes, the standby and the Doctor's ledger follow; what the servers know it as does not change.

## A timeout is not a verdict on the route (1.69.284)

A build step of a test that stopped with `timeout after 30s` (the panel's ssh gave up waiting for a server) was kept in the Doctor's memory of the pair as a plain FAILED kind, and the pair left that kind alone for 14 days. On 2026-11-16 ten kinds
on three pairs were blocked that way - three of them on a new server within the hour they were first tried - without anybody having judged the route. `knowledge.LOST_MARKS` now holds `timeout after`: such a kind is "not tested" (the same word as a server that went off), it is
asked again after a day (`TOOLS_RETRY`), it leaves no line in the history of the kind, and what was kept before is read again as "not tested" at once (`verdict`). What the route itself said - a link that answers and loses its packets, inner addresses that cannot ping - stays a failure.

## The volume of the Doctor's tests, cut at its two sources (1.69.282)

With the ten-day rhythm the day's volume still read 53 GB on a mean (the budget is 30): the night of 2026-11-16 filled 11 GB in its first 44 minutes. Two things made it, and neither was a count of tests the owner wanted to lower.
(1) **The pair speed test had no byte cap**: eight connections for four seconds each way, then one connection - on a pair that carries 2 Gb/s that is up to 2 GB a test, and a new server brought tests by the dozen. The speed tests the Doctor asks for by itself
(the verify survey, `tunnel_test.CAPPED_SOURCES`) now stop a stream by BYTES too (`probe_run`'s `BYTES` for the download, the new `UBYTES` for the upload): eight connections pull 24 MB and push 20 MB, the one connection 96 MB and 32 MB - 480 MB a test at the
most (1.1 GB on a line of 1 Gb/s before). A line under about 0.5 Gb/s never reaches the cap (the four seconds end first), so its numbers are what they were. Measured on two standby tunnels (1.07 and 0.6 Gb/s) before it was shipped: the eight connections read the same
as the whole four seconds; a short upload (12 MB) read 20 - 28 % low and a short single connection (48 MB) 15 % low, which is why the caps are what they are. A test the owner asks for (Compare, Test now, the Smart test, a new tunnel's first measurement) and a repair's
candidate tests are never capped.
(2) **The poor-score rule measured a far line every ten minutes for ever**: the quality score comes from the delay, so a line of 170 ms is under 40 whatever it does, and every tunnel under 40 got a speed test ten minutes after the last one (105 a day on 8
tunnels, one of them alone 33). Now the test goes after ten minutes only when the tunnel is NEWLY poor - it was not poor at its last test (the test keeps the score it had: `bw["q"]`), or its score fell 15 points since - and every six hours when it was poor at its last test too (`bandwidth.poor_after`).
And the volume is no longer one number: every count carries the NAME of what asked for the test (`testbudget.purpose`: `bandwidth`, `pair-survey`, `pair-test`, `new-tunnel`, `tunnel-test`, `tunnel-speed`) - the bytes and the number of tests of today, and the last days with their names (`days_by`) - the
tooltip of "tests today" on the Doctor's page lists them.

## The free quality signals (1.69.281)

With the speed tests asked once in ten days, the quality between them is read from what costs no byte. Every five minutes one light command per Iran server (`tcp_health`) reads, from the kernel's own counters of the tunnel's TCP sockets (`ss -tin`: bytes sent,
bytes sent AGAIN), how much of what the tunnel sent it had to send again - a clean line about 0.1 %, measured on four live tunnels; a line that loses packets several percent. And the speed the users get through the tunnel (the checks' counters) is compared with the SAME HOUR
of the last days. When the resend share of the last hour is 2 % or more in two looks in a row, or the users carry under half of their usual at this hour for two looks (their usual at least 10 Mb/s, from two different days), the signal asks the bandwidth job for a speed test of that
tunnel now - at most once in 12 hours per tunnel, only while the day's volume of the Doctor's tests allows routine tests - and writes why (the record `fl`, an event). The speed test is the confirmation and decides, by the rules it always had. A signal alone changes nothing.

## One speed test every ten days (1.69.280)

The speed tests were the volume of the Doctor's own tests (the day's use of 38 - 84 GB against a budget of 30): a kind of a live pair got three of them in a week (`VERIFY_TESTS`, one a day at most), and the bandwidth job measured every
tunnel every four hours. The owner (2026-11-15): "one speed test every 10 days - do not reduce the tests - optimize only the factor that makes the volume". Now NO test is dropped: every kind is still tested, the pings, the latency
tests of the night survey and the quality job run as before; only the SPEED part of the routine is asked once in `testbudget.speed_every()` (`speed_days` of the settings document `testbudget`, 10 by default, between 1 and 60) - per kind of a
pair in the verify survey (`knowledge.verify_kinds`: its last speed test, from any source, is 10 days old or it never had one) and per tunnel in the bandwidth job (`bandwidth.every()`). What something asks for does not wait: a tunnel never
measured, a drop, a very slow tunnel, a poor quality score, the repair's own candidate tests and the owner's own tests. The stability of a type is still known: three speed tests ten days apart fall in the month the rule looks at.

## An L2TPv3 leftover is removed by its session (1.69.278)

A link of the L2TPv3 kind cannot be removed with `ip link del`: the kernel keeps the device while its SESSION exists. The sweep of test leftovers (`purge_test_leftovers`, before every tunnel test) and the clean-up of a link probe (`link_probe_clean`) deleted the scripts and the device and only the L2TP tunnels without a session - so a cut-short L2TPv3 probe left its session, a device that was DOWN and its firewall rules on the Iran server for ever (one was found by hand on 2026-11-15 and cleaned). Now both delete the SESSION of a `lp-*` / `test-*` device first (the tunnel left empty goes next; the probe's clean-up deletes the tunnel only when no session is left in it) and remove the firewall rules whose comment is the exact tag of such a link (`nikatel-gre-lp-*`, `nikatel-gre-test-*`). A live tunnel is never named like that, so none is touched.

## A new tunnel gets its first measurement even on a day the tests filled (1.69.276)

The row of a tunnel shows a dash (and "measuring") until its first speed test. The Doctor's own tests (surveys, moves, verifications) have a daily budget (`testbudget`); the first test of a tunnel with no number was allowed until the day had used 150 % of it - and on a day at 184 % a tunnel rebuilt that afternoon kept its dash until the next Tehran day. Now, over 150 %, such a tunnel still gets up to 3 first tests a day, and all the tunnels together up to 60 (a first test moves 120 MB at the most, about 7 GB in all), so a test that fails again and again, or a loop that builds new tunnels again and again, still has an end. Tunnels that were measured before and dropped still wait for the next day when the whole budget is used. The page's test-volume card says how many first tests were made over the share (`firsts`).

## The Doctor clears ghost failed units by itself (1.69.275)

The unit file of a test tunnel can be gone while systemd keeps its `failed` state (`not-found failed`): nothing is left to remove, so the orphan sweep never saw it - and the builder refused every tunnel test and survey of that server ("has failed tunnel units") for days. The orphan sweep (every half hour, every server) now reads those ghosts in the same look and clears them with the reviewed action `ghost_reset` (`systemctl reset-failed`, only units of the tunnel engines whose LOAD is not-found and that are failed; a unit that exists is never touched, nothing is stopped or removed). One event a day per server says what was cleared; in the mode off, in a storm and in read-only nothing runs, like the rest of the sweep.

## A blip is not told (1.69.273)

About sixty «🔴 DOWN» messages a day came to Telegram, each followed by its «🟢 UP again» a minute later: a config's test from a data centre misses now and then (the monitor needs two tests in a row, about a minute), a tunnel cut for fifteen seconds is carried by its standby, the panel host cannot always reach a server that is on. Now every KIND of thing waits at least its own time before its DOWN goes out: config 5 minutes, tunnel 1 minute, server 90 seconds, node 2 minutes (`down_seconds_by_kind` in the alert settings; the base `down_seconds` stays the floor, so a longer base wins). A fault that lasts longer is told as before, with the clock counted from when the checker saw it; a blip that comes back sooner says nothing, neither DOWN nor UP.

## A port that does not answer is not a port that carries nothing (1.69.272)

The Doctor asks every forwarded port of a tunnel, on its Iran server, whether a connection to it stays open (it carries) or is closed at once (nothing at its far end). Some Iran servers carry the "SS fence" (`/etc/nk_ssfence.nft`): it DROPS connections to the Shadowsocks ports (1820-1829, 1840-1841) from every address except the known ones - and the probe's own connection from the server to itself too. The probe then waited six seconds, was killed, and was read as "closed": the Doctor told that the port "carries nothing" on tunnels that were healthy, started its repair for it, and called the move for quality with a speed of 0 Mb/s ("it gives 0 Mb/s") - and every such move was stopped at the end by the same false answer ("the new tunnel carries nothing"): five builds and removals of a whole tunnel in a day, nothing healed. Now a connection that gets no answer within six seconds is `NOANSWER`: nothing is known, so nothing is told, repaired or moved for it; a connection that is really closed at once, or refused, counts as before.

## A protected tunnel that loses packets (1.69.271)

A PROTECTED tunnel (the owner's mark: the Doctor never moves, rebuilds, replaces or removes it - the L2TP product stands on its inner addresses) used to get the whole smart repair every half hour when its link lost packets: other tunnel types were tested beside it for eight minutes, a fresh link came out clearly better, and the swap was refused because the tunnel is protected - nothing was ever healed and each run only loaded the pair. Now the ladder of a protected tunnel holds only the restart; no candidate is tested beside it, nothing is swapped, moved or rebuilt, and a degraded protected tunnel is looked at every six hours at most (a cut one is still retried at the usual pace). The look is one temporary GRE link between the same two servers (the panel's own link probe, ten pings each way, removed again): if it loses less than the tunnel's own link, the story and a warning event say that the loss belongs to THIS link (its inner network, not the route) and that a new link would cure it - the owner's call (protection off, then Relink); if it loses too, the route is poor and nothing on the tunnel would help. The tunnel itself is never touched. Found by hand on 2026-11-14: a new GRE key did not cure such a link (three keys, same loss), but a fresh link with other inner addresses - and other inner addresses on the very same link - were clean in the same minutes.

## Alerts that Telegram refuses, the mass disruption, the chronic look, the duel's evening (1.69.269)

Alerts: a message Telegram REFUSES (a wrong token, a blocked bot, a chat that is gone) is no longer dropped - it is kept (the newest 60, for three days) and goes out in ONE message, oldest first with their times, as soon as the bot answers; a red bar on every page says "Alerts are NOT reaching you" while it refuses (and how many wait). Mass disruption: it is declared by the offline servers that CARRY a tunnel, not by every offline server (two servers that were off for days and carried nothing had frozen the repair of a real cut). Chronic look: a tunnel cut eight times in 7 days, three of them in the last 24 hours, is moved to a steadier Iran server (the move for quality, never to a server with a chronic tunnel; one a day for the panel) and told; a server with two chronic tunnels says so. Duel: an upgrade needs one of its three rounds in the evening peak (20:00-24:00 Tehran) and the change itself starts only in the quiet hours (01:00-07:00).

## The duel (1.69.268)

Every tunnel has a warm standby of another type beside it, up and carrying nobody - a free laboratory. Every five minutes the Doctor takes ONE round for ONE tunnel: the tunnel and its standby are measured one after the other through their own test doors (eight connections that stop by bytes too, about 350 MB a test at the most; the order alternates). The first round of a case is taken only in the quiet hours (01:00-07:00 Tehran, 1.69.325); the rounds that follow are 40 minutes apart. A standby that is not at least 1.2 times as fast in the first round ends the case (nothing more is tested for it for ten days); after three rounds it is better only when its median gives what the upgrade rule always asked (1.5 times and 50 Mb/s more), it was clearly faster in every round, lost at most 1 % and answers about as fast. Then the Doctor starts its own change of type without a cut, with every rail of it (once in 24 hours per tunnel, one change an hour for the whole panel, never a protected tunnel, the users watched for six hours afterwards); at most two changes a day start from duels. Nothing runs while a failover is on, while the servers carry users, or while the day's volume of the Doctor's tests is used to its routine share. The capacity tip of the tunnel tells the duel ("DUEL against its standby ..."); the switch is the settings document `duel` (`on`).

## Wire meter (1.69.266)

What a tunnel costs on the wire against what its users move, measured on the real traffic and shown in the tunnel's window and in the tip of its bandwidth bar ("Wire cost: 1.12x the users' bytes, last 24 h; this type is designed for 1.08x"). Every ten minutes the panel reads each Iran server that carries a measurable tunnel three times, eight seconds apart (one light read-only command, `wire_counters`): the users' own TCP connections to the forwarded ports against the tunnel's own side - the card of a GRE-type link plus the header it adds per packet, or the tunnel's own TCP connections for a BackPack / Chisel proxy. A ring of the last 24 hours is kept (`wiremeter` settings document) and the ratio is all the wire bytes over all the users' bytes, given once the users have moved 50 MB. A tunnel that only has a UDP / KCP / raw-socket carrier has no counter on its tunnel side and keeps the model of its type. The number is a little high by design (connections that opened and closed between two reads are lost) and holds the 3 - 8 % that the acknowledgements and inner headers of the users' own TCP cost in every tunnel. It only tells: no decision of the Doctor reads it.

## The Iran server is looked at first (1.69.294)

The Doctor tells **three** things apart for an Iran server, in this order: (1) it is **off** - the pulse gets no answer from the panel's host and nobody inside Iran sees it; its tunnels move after one minute; (2) it is **on but cut
from abroad** - the panel's host cannot connect, somebody inside Iran sees it; its tunnels move after one minute when they are down; (3) it is **on and reachable but cut off in itself** - the panel can ask it, but its own pings reach neither
the internet anchors nor the foreign servers (`netwatch.is_netcut`); its tunnels move after one minute too. In all three, nothing is restarted, rebuilt or tried against it: the guard every repair step asks (`tunnels.servers_off`)
answers for the third case as it did for the first. A tunnel that is down earns its Iran server a quick look (`netwatch.quick_look`, at most one per 45 seconds per server) at the first moment, so the verdict does not wait for the round of
five minutes. When most Iran servers are cut off together it is the line of the country and nothing moves.

## BackPack 2 and the direct types it cannot run (1.69.295)

BackPack 2.0.0 removed the UDP and QUIC carriers of its direct tunnel and made its direct PCK a port forwarder without an interface. The panel therefore never offers, picks or builds `bpd:udp`, `bpd:quic` or `bpd:pck`
(`license.RETIRED_KINDS`, asked through `license.tunnel_kind_allowed` by every place that chooses a type); the Doctor's order and its readiness for a cut leave them out; a build asked for by hand is refused with the
reason. The reverse BackPack transports and BackPack Direct · xDi are as before. Running the BackPack binary by hand on a server (anything but `-v` or `-c <file>`) opens its menu, which installs its own web panel
(port 7777) and monitor services: the panel never does that, and neither should a person.

## The direct PCK of BackPack 2 (1.69.296)

BackPack Direct · PCK is built the way BackPack 2 wants it: the Iran server dials the foreign server's TCP port, KCP carries the data inside crafted TCP segments, smux shares one session between many connections, and the
token is the encryption key. It forwards ports only - no interface, no inner addresses - so it replaces nothing that routes traffic (xDi, SNI and IP spoofing keep their tunnel network). The foreign end connects only to its own
loopback. The preset is balance (1 session), turbo (2, the default) or aggressive (4, for a long lossy route); `pck_*` keys fine-tune. A tunnel of this kind is measured by a ping between the two servers.

## The users' last 24 hours of a tunnel with no counter (1.69.327)

The capacity in the row of a tunnel is the Doctor's last light test, unless the users carried more in the last 24 hours: then it is that peak ("more than the little test shows"). The peak came from the counter of the tunnel's card that the checks read every minute, and a BackPack / Chisel tunnel has no card - its row kept the little test's number (129) while its users used 240. Now the live reader's own readings (the users' connections, one every 5 to 30 seconds, the panel's own tests left out) are kept per tunnel in an hourly ring - the highest rate and the average of the last 24 hours - written to the settings document `livedayuse` every five minutes (a restart does not empty it) and given to the page as `use24` for every tunnel the checks have no counter for. A tunnel with a card keeps the checks' numbers. Only the number the page shows changes: no decision of the Doctor reads it.

## The limits of the Doctor do not hold a tunnel in trouble (1.69.347)

Asked by the owner on 2026-12-07, after a config that did not connect while the Doctor's story said "once in 24 hours" and "one a day for the whole panel": a tunnel that has a problem must have no limit at all,
and nothing may fall into an endless loop.

A tunnel is IN TROUBLE (`doctor.trouble_of`) when it is cut or degraded, when its line loses 5 % or more, when the grade of its users is poor or bad, or when its speed dropped or is slow. For such a tunnel:

- the change of type is not "once in 24 hours" (`doctor.may_retype`): the next change waits 20 minutes, twice as long after every further change of the last 24 hours, three hours at most (`doctor.trouble_wait`);
- a move is not "three a day, two hours apart" (`doctor.may_move`): the same growing wait, counted over its moves of the last 24 hours;
- a swap that did not finish is not held for three hours flat (`swap.retry_gap`): the same growing wait over its tries;
- the users' own gaps are 20 minutes (a cause in the tunnel) and an hour (a healthy-looking tunnel) instead of two and six hours; the look that builds another type for a tunnel that resets new connections may do so
  once in three hours instead of once a day;
- a chronic tunnel is moved without waiting for "one a day for the whole panel": one chronic move in ten minutes for the whole panel, one per tunnel in a day.

What keeps it from running in a loop: the wait doubles with every change (0, 20, 60, 140, 300 minutes, then once in three hours), every change still has to PROVE itself before the users are sent to it (the speed test
through the new tunnel, the longer look at the new server), a move for quality never takes a tunnel back to an Iran server it left in the last six hours (`doctor.left_lately`), and a tunnel that was moved as chronic
must become chronic again on its new server before it is moved again. A healthy tunnel keeps every old limit (an upgrade once in 24 hours, the duel's two a day, the capacity story once a day).

## The way home after an outage (1.69.350)

Asked by the owner on 2026-12-07, after seven Iran servers lost their line abroad for twelve minutes: "after the Iran servers have been stable for 10 minutes the Doctor must go back to the servers the
tunnels were on, by itself, without the users being cut".

The tunnels that a failover put on another Iran server go back to their own server once it has been on, not cut off, and without a disturbed network for `doctor.BACK_AFTER` (ten minutes; an hour before).
`doctor.returns` runs every five minutes and starts one return for each server that came back, `RETURN_BATCH` (four) at the most. A return is a move with the server on: the new tunnel is built first, the DNS
records that serve only it follow, the old tunnel goes when its users have left (half an hour at the most). It is built as the type the tunnel runs as now; the types are tested only when that does not build.

What keeps it out of a loop: `doctor.back_wait` - a server that lost its tunnels twice in 24 hours must be healthy for 20 minutes, then 40, 80, 160, three hours at the most (`doctor.outages` counts the parts
of one outage once); a return that failed waits three hours and is tried three times a day at the most (as before); a tunnel whose twin is on that server stays where it is (as before).

Three faults of that evening, fixed with it: `failover.reserve_name` (one book of the names being built, for every plan - two plans chose the same name and the second build broke the first tunnel),
`failover.alive_again` (a move that waited for its turn does not replace a tunnel that is up again on a server that came back), and the plan of a cut tunnel keeps its list of records that stay behind.
The temporary tunnels of an Iran server that went off (`failover._temp_end`: the old tunnels are kept for `temp_minutes`; back in time - the DNS goes back and the temporary ones are removed; not back - the old ones
are removed) are watched over a restart of the panel (`resume_temp`). Since 1.69.389 the watch writes down the moment it sends the records back (`dns_back` in its record). A watch that a restart of the panel cut short in the wait for the DNS goes on from there: it waits what is left,
then removes the temporary tunnels when the old ones work, or points the records at the temporary ones again when they do not - it is not judged anew against a time that is long over. And before the watch removes
an old tunnel because the time is over, every record of its that still points at the old server is pointed at the temporary tunnels first (`_temp_strays`); when that cannot be done, no old tunnel is removed.
Three more things since 1.69.390, after a look at a week of cuts. (1) The panel's own Update waits before its restart while the Doctor builds or removes a tunnel (`scripts/doctor_busy.py` asks the live database, read-only;
`scripts/deploy.sh` waits for two quiet looks in a row, five minutes at the most, and the Update box says what it waits for). The long waits of a move are not waited for - they are taken up again after the restart.
(2) The end of a move (`failover._finish_old`) removes the old tunnel only when the new one is up: a new tunnel that is degraded gets ten minutes (`_wait_new`), one that is down keeps the old one in the list.
(3) `dnsheal`: a config that rides no tunnel is judged after four minutes (it was fifteen), and a CDN record that points at an Iran server on which no tunnel forwards its origin port is said as a warning (`cdn_strays`;
never changed: several tunnels forward the same origin port).
Since 1.69.413 the name of a node that runs ON an Iran server (a host of a PasarGuard panel dials it on the very port its inbound listens on, and the node's address is an Iran server of the panel) belongs to
that server: a move of the server's tunnels, also of all of them, leaves it (`own` in the plan, said in the story), and `nodehome.look` - every five minutes - points it home when it points at another
server of the panel on which no tunnel forwards the port (the Doctor's mode "move", the rails of `dnsheal`; otherwise a warning once in six hours).
Since 1.69.391 the stop script of a link deletes only its OWN firewall rules (`grep -F -- "--comment $TAG "`, the tag and the blank after it). Before, the script of the link X matched every tag that begins with
`nikatel-gre-X` - X-sb, X-fs, X-mv, X-rp - so a stop, a restart or the removal of a tunnel took the rules of its standby, its far standby and the new tunnel of its move with it. Where the abuse rules of a foreign
server drop what goes to 10.0.0.0/8 (the inner addresses of every link), that ACCEPT is what lets the link's own traffic out: the sibling carried nothing until its own check put its rules back, up to a minute later.
The scripts already on the servers are corrected in place: `remove_tunnel_files` corrects the one of the tunnel it removes, and the orphan sweep runs `link_down_exact` on a server that still has such a script.

## A few servers carry everybody: the speed cap and the light type (1.69.352)

Asked by the owner on 2026-12-08, the night after seven of the ten Iran servers lost their line abroad: "suppose all the servers went off and only two are left - I want you to have a very light tunnel ready so
that they do not run out of resources when the users pile on them; limit the speeds if it takes that".

**The speed cap** (`services/speedcap.py`, job `speedcap`, every minute) - OFF until the owner switches it on (his word: "the limits only and only when I say"); while it is off nothing is put on any server and
he gets one message when a server is full. Switched on: an Iran server whose CPU has been at 85 % or more in two samples in a row (the samples are two minutes apart) holds every single
connection of a user to 12 Mb/s; while the CPU stays there the number goes down a step at a time - 8, 5, 3, 2. Five samples in a row at 60 % or less (ten minutes) take it one step back, and off at the end.
Between the two lines nothing moves. A sample of a server that moves less than 50 Mb/s counts as calm, whatever its CPU says: its users are not what fills it (`speedcap.felt`). A packet over the rate is dropped and the connection slows down by itself: nobody is cut, chat and the web and a video in normal quality stay under the first steps, a
download or a speed test feels them. One bucket for every address AND port of a user (`hashlimit`, mode `dstip,dstport`) - never one per address: the mobile operators put hundreds of customers behind one
address. Download only. The rules live in a chain of their own (`NKCAP`, mangle table) put in one transaction by the reviewed action `speedcap_on` and taken away by `speedcap_off`; there is no boot unit, so a
reboot leaves a server without a cap and the next look puts it again when it is still full. Every change is an event and a Telegram message to the owner. `GET /api/speedcap` shows what stands,
`PUT /api/speedcap` takes `on`, `high`, `low`, `levels` (`{"on": false}` takes every cap off within a minute). A users' port above 32767 is left out (up there the kernel takes the source ports of the server's own
connections; the carrier of a tunnel must never meet the cap).

**The light type** (`failover._crowd_kind`). When at least two Iran servers are off or cut and those that still carry are two, or 40 % of all of them, at the most (`failover.is_crowd`), a tunnel that the
failover builds on one of them - a temporary one or one that moves for good - is built at once as the lightest type for the CPU that the Doctor's own tests found good between that Iran server and the foreign
server, when that is lighter than the type the tunnel has (`failover.light_pick`). Lightness is a class by the DESIGN of the type (`failover.cpu_class`: a plain stream, a stream encrypted once more, packets a
program handles one by one); nothing of it is measured per type. A type that failed on the pair lately, that the owner told the Doctor to avoid there, or that was unsteady in its tests is not taken; when
nothing lighter is known to work on the pair the tunnel is built as before, and a light type that does not build falls back to the tests.

## A good tunnel is left alone, a bad one is changed fast (1.69.356)

A speed test of a config counts against its tunnel only when it was made after the tunnel was built and when a second test says the same; the probe is asked for the second one within minutes (35 MB, one config at a time). A healthy tunnel whose users are only slow is changed once in 24 hours at the most; when nobody gets through, or the cause is in the tunnel, only the growing wait holds it.
A tunnel that tests under 20 Mb/s twice in a row is the cause itself ("very slow"): the ready standby of another type is tried after twenty minutes of complaints, or a type of the pair's memory that is proven steady - or passed every one of its three or more full tests of the week while the worst of them gave five times what the tunnel gives. A standby of the tunnel's own type is replaced.
A tunnel that gives 200 Mb/s or more, loses nothing and whose users are fine is not moved to a faster type and gets no duel. What stays: the repairs, a steadier type for a tunnel cut three times in a day, a type that costs far less volume.
(1.69.357) The same holds for the way back to the type a tunnel had before a cut: a good tunnel is not moved back and nothing is tested; any other goes back by the no-cut change, never by removing it first.

## The exit of the Google AI sites (1.69.358)

Google decides by the address of a request whether Flow, Gemini, NotebookLM and AI Studio may be used, and takes an exit that carries customers in Iran for Iran after about a week; the WARP exits are refused too. So the AI configs send these sites, and nothing else, out through a small exit on a foreign server without customers (`nikatel-gexit`, its own Xray; the core of the nodes carries an outbound and a rule for the port of the AI inbound).
The job `googleexit` asks Google every three hours with the notebook site: 200 = accepted, sent to `location=unsupported` or 403 = refused. After the second refusal in a row the exit leaves with the other address of its server (IPv4 / IPv6; a second or two, no node is restarted) and the owner gets a message; when every address is refused he is told once a day that another server is needed. The same question goes through each AI config from the server of the probe: a config that is refused behind an accepted exit runs on a node that does not carry the rule yet.
`GET /api/google-exit` shows what Google said, `PUT /api/google-exit` takes `on` and `server_id` (0 = there is no exit, the job does nothing), `POST /api/google-exit/look` asks now. Only the foreign servers of the panel may reach the exit. Not done by the panel: installing the exit and the rule in the core.

### The watch of the AI sites (1.69.428)

The Google exit above answers one question about one address. The job `aiwatch` asks every AI site the way a customer reaches it: every three hours, from the server of the probe, through the local port the probe keeps for each AI config (`ai_ask`: ChatGPT and the OpenAI API, Claude and its API, Grok, Gemini, Antigravity, AI Studio, Copilot, Perplexity, Cursor and the others - one small request each, all at the same moment).
A site refuses a route when it says so itself (it sends the visitor to a page for an unsupported place, its answer carries such a sentence, or it says 451), and a site that answers a plain 200 to everybody also when it says 403 without a browser check. No answer is not a refusal. A refusal is believed after the second one in a row (asked again after ten minutes).
The owner then gets one message per config, at most once a day: which sites refuse it, the address the config leaves with, and what the same sites say to the server of the Google AI exit, which carries no customers - accepted there means the names can be sent through that clean exit, refused there too means it needs another address. One more message when everything answers again. The job changes nothing: no core, no node, no exit.
`GET /api/ai-watch` shows what every site said through each AI config and what is refused now, `PUT /api/ai-watch` takes `on`, `POST /api/ai-watch/look` asks now.

## Replace server: a new machine in the place of a server (1.69.355)

Asked by the owner on 2026-12-16: "an option here: I press it, give only the IP, choose the server that is to be replaced, and everything moves without trouble - from the tunnels to the rest".

*Servers → Replace server* (or *Replace this server…* in a server's menu) → the server, the new IP → *Check* → *Replace*. The work is one story of the panel (`services/replace.py`); it stands in the settings key
`replace`, so a restart of the panel does not lose it (job `replace`, every 30 s, takes it up).

**Several at the same time (1.69.427).** The owner, 2026-12-29: "let me press Replace for several servers at once - their work is done at the same time, not in a queue". Until then a second replacement
was refused while one was in hand. Now up to four (`MAX_RUNS`) run side by side, each with its own story, its own steps and its own Stop / Skip / Continue / OK (the calls take `?id=`; `GET /api/replace`
answers `runs`, and `run` stays the first of them). The store: the slot `run` as before, and `more` for the ones started beside it; a thread works on the replacement it was started for (`_as`, `_load`).
What is NOT shared: a machine is part of one replacement only (the old and the new server of each), and one Iran server at a time, because its tunnels are moved by the failover. What IS shared and
therefore taken in turns: tunnels are still built one after the other (`_BUILDING`), so no port and no name is taken twice on an Iran server two replacements meet on; the waits for open connections run at
the same time. After a restart of the panel the job takes up every one that was running. The window: with more than one in hand the button of the bar says "Replacing N servers" and opens a list, one row
each; "Replace another server" is in every window.

**Nothing waits for the DNS change (1.69.423).** The owner, 2026-12-29: "a server with no tunnel on it, only a direct config, must be replaced fast - not an hour of waiting". A replacement used to stand still
for the time a DNS change needs to reach every device (the longest TTL of the records plus five minutes, half an hour at the most): seven of the ten minutes of a server without tunnels, measured on a real
one. Now the story ends as soon as the records, the final check and the names are done: the new server carries the name at once, the old one stays in the list as `<name>-old` (settings `replace.leaving`) and
the job takes it and its node out when that time is over (`_leaving_look`). A server that is off goes at once, as before; one the owner keeps is never taken out; one that got a tunnel meanwhile stays, in
words; one that cannot be taken out is tried again for ten minutes. The node's night name waits until the old node is gone. Two smaller things: a server without tunnels is not asked for its GRE links, and
the password login is switched off at the final check - after the users were handed over - not before.

The steps of a foreign server: prepare → node → secure → ports → tunnels → dns → check → finish; of an Iran server: prepare → move (`failover.move_server`) → dns → check → finish. The phases of one tunnel:

1. `build` - a temporary tunnel `<name>-rp` between the same Iran server and the NEW server, on free ports; every users' port must really carry (`ports_carry`), except one that is dead on the old server too.
2. `switch` - one NAT redirect is put on the Iran server (`standby_on`), above that of a standby that carries the users: new connections ride the temporary tunnel, open ones stay. When the old tunnel (or its standby) was busy,
   the users have to be SEEN on the new one within two and a half minutes, or everything goes back.
3. `drain` - wait until at most three connections are open on the old tunnel and its standby together, three looks in a row, or half an hour (a quarter of an hour when the owner ticked *Wait a quarter of an hour for open connections* in the window, 1.69.365); then the standby goes, because it leads to the old server.
4. `remove` - the redirect is put once more (it has to stand), the old tunnel goes to the trash. What the Iran server did not take away is taken away before the next phase: it would keep the ports.
5. `final` - the tunnel is built again under its name on its own ports, behind the redirect: its own type first, then the one that has just carried the users, then the others.
6. `back` - the tunnel is looked at once more, then the redirect is parked (`standby_off`, PARK=1): new connections ride the tunnel itself, open ones stay on the temporary one.
7. `clean` - (1.69.365) nothing is waited for: the temporary tunnel is written into `helpers` of the settings key and the tunnel is done. The job looks at it every 30 seconds (`_helpers_look`) and takes it and its rules
   away when at most three connections are open on it three looks in a row, or half an hour after `back` (an Iran server that is off says nothing: the half hour is waited for, and the parked rule comes off when the server is back). The standby of the tunnel may be
   built at once. The DNS
   records, the check and the name do not wait for it, the window can be closed and the next replacement can start. Until 1.69.364 the replacement waited here, and on a busy tunnel always the whole half hour.

While a tunnel is in hand the Doctor restarts it but does not move it, and the job of the standbys leaves it alone (`replace.holds`). When its Iran server goes off or is cut from abroad the marks come off within 30 seconds
(`_let_go`) and the failover has it as always; the replacement halts and takes it back with *Continue*.

Up to `drain` a failure or *Stop* puts everything back - except when the old tunnel is down and the temporary one carries: then the users stay on the new server. After it the users stand on the temporary tunnel, whose redirect survives a reboot (the standby's own unit) and is put again by `standby.reconcile`; *Continue* goes on.

Open connections are counted for TCP only: UDP users are not waited for (their flow goes on as soon as the tunnel stands on its own ports again).

How long it takes (measured on real servers, 2026-12-20 .. 22): the work itself three to five minutes, then the wait for the open connections of the old tunnels (a busy tunnel never empties: 3,177 connections at the
handover, 387 after 14 minutes, 221 after half an hour), then the time a DNS change needs (the longest TTL plus five minutes). About three quarters of an hour for a busy foreign server, half an hour with the tick.

*Skip the wait* (1.69.365, in the window while a tunnel waits for open connections; `POST /api/replace/skip`): the waits that are running at that moment end within five seconds, the old tunnel goes at once - behind the
redirect and with the temporary tunnel checked, as always - and what was still open on it reconnects through the new server. A tunnel whose turn comes later waits as always.

The window minimised (1.69.365): ONE chip at the bottom of the page, whatever is done with the button of the bar meanwhile; it shows the step, the tunnel in hand and its open connections as they are now (`DOCK_LIVE.rp`
in `replace.js`, read by the dock of `app.js`), and a click opens the window fresh.

What is not moved: programs and containers the panel did not put there (the plan names them), switched-off tunnels (trash), the rent on the Finance page (type the new one).

## The detour of an Iran server that is cut from abroad (1.69.353)

Asked by the owner on 2026-12-08 ("automate that way in the Doctor too"), after the evening of 2026-12-07: seven of the ten Iran servers lost their line abroad at the same second while Iran-to-Iran lost
nothing. Every tunnel type on a cut server was dead; the only way that worked was through an Iran server that still had its line.

The Doctor already builds a temporary tunnel on a healthy Iran server after a minute and moves the DNS. But a user is back only when his resolver has the new address, and a name no plan takes never moves.
The cut server is still reachable for every user in Iran and still reaches the healthy server. So, the moment a temporary tunnel carries (`failover._detour` -> `detour.put_for`), the kernel of the cut server
sends every connection that arrives on a users' port of that tunnel on to the same port of the healthy server (`detour_on`: DNAT + MASQUERADE in chains of its own - `NKDET_PRE`, `NKDET_POST`, `NKDET_FWD`;
no program, nothing installed). Only for a server that is ON and cut (`failover.is_cut` / `is_netcut`); a server that is simply off cannot be asked and nobody reaches it. A target that does not answer from
the cut server gets no rule.

It ends by itself (job `detour`, every 30 s; `detour.decide`): a port goes back when the server has had its line for a minute and its own tunnel on that port has been up for a minute; a port is let go when
no tunnel forwards the port it led to. Ending has two steps so that nobody is cut: the rule of the port goes (`detour_off`, PARK=1 - new connections stay on the server, open ones keep running through the
healthy server), and the empty chains go forty minutes later (PARK=0). A tunnel that stayed on the healthy server keeps its detour until it is back home: a name that still points at the old server is served.
A reboot of the cut server takes the rules away; the job puts them again while it is still cut. The owner is told once per server when a detour stands and once when it is over.

`GET /api/detour` shows what stands, `PUT /api/detour` `{"on": false}` ends every detour within a minute, `POST /api/detour/{server_id}/off` ends one by hand. The cost: the bytes cross Iran twice. The
forwarding switch of the kernel (`net.ipv4.ip_forward`) is turned on when it was off and stays on.

## The far standby: a second tunnel from another Iran server (1.69.375)

Asked by the owner on 2026-12-23 ("the Doctor must always have a standby path from another Iran server that takes the place of the tunnel the moment it is cut, until the tunnel is fine again and its Iran
server is stable"), after one Iran server lost half of its packets toward abroad for ten minutes: the warm standby of its tunnel sits on the same server and was as sick as the tunnel, the repair restarted
and rebuilt the tunnel on that same server, and the users waited until the line healed.

Every tunnel of the list now gets a far standby (`services/farstandby.py`, job `farstandby`, every 15 s): a real tunnel `<name>-fs` from ANOTHER Iran server to the same foreign server, idle, hidden like a
warm standby (`record.far_of`), on shifted ports (50000 + the users' port). The server is the best one for that foreign server that is on, has its line and the room and holds no twin of it - another
provider first, then the one with the fewest far standbys. They are built one at a time, at most one every five minutes, with the light build of a standby (no speed test).

When the tunnel has been down for `after` seconds (20), its warm standby does not carry the users and the far standby is up, the tunnel's own Iran server gets the rules of the detour (`detour.put_far`):
a connection that arrives on a users' port is sent on inside Iran to the far standby's port on the other server. No DNS, no new address, about two seconds. The users go back by the detour's own job
when the tunnel has been up for `hold` seconds (ten minutes); open connections keep running until they end. The owner is told at the takeover and at the way back (events and Telegram).

Since 1.69.377 the far standby also takes over while the warm standby DOES hold the users, when that warm standby is no cure: the last look at the Iran server's own line (`extra["net"]`, at most seven
minutes old) says "bad" or "down" while the other Iran servers are still reached (`line_sick`), or a config that rides the tunnel was tested after the handover and is still down (`users_down`), or the
warm standby itself is not up. The tunnel's row need not say "down" then - the repair may have removed it and be building it again. The detour's chain is jumped to from the top of PREROUTING, above the
warm standby's redirect, so new connections go to the far standby and the open ones stay where they are. A handover made by the button or by a swap is left alone. First seen on 2026-12-23: an Iran
server lost 45 % toward the internet, the warm standby took the users of one tunnel 18 seconds after the cut - two seconds before the far standby's turn - and their config stayed down for four minutes.

It needs the tunnel's Iran server to answer (a server that is off is the DNS failover's work), and the bytes of a takeover cross Iran twice. `GET /api/farstandby` shows every tunnel with its far standby,
`PUT /api/farstandby` takes `{"on", "after", "hold_minutes"}`. No page yet.
Since 1.69.395 the far standby comes FIRST (the owner, 2026-12-24: every config that is cut must get its standby at once, and the standby must be from another Iran server). A tunnel that is down for five seconds
(`AFTER`, it was twenty; the job runs every five seconds, it was fifteen) hands its users to the far standby even when the warm standby of the same server holds them, and so does a tunnel that is only DEGRADED
because nothing passes through it (`hard_cut`: "no data comes back", "is not listening") - the checks call such a tunnel "down" only after four failed data probes. The warm standby asks `farstandby.ready` before
it takes the users and waits when the far one can; it is what is left when there is no far standby or its takeover failed. A handover by the button or of a swap is left alone. And the first sign comes sooner:
the quick read of the configs (every 15 s) puts the tunnel of a config whose newest test failed in the fast lane of the tunnel checks (`configs.suspect_tunnels`, `tunnels.suspect`). What stays: the probe tests a
Since 1.69.396 the Doctor asks `userq.users_fine` before it acts on its own idea: an automatic smart repair (`autopilot.smart_fix`, sources auto and doctor), an automatic change of type (`doctor._run_retype` with
`auto`, also after a duel) and a move for quality (`doctor.move_now`, the chronic and the slow tunnel) are not started while the users of the tunnel are fine - the tunnel is up or degraded and carries them itself,
its grade is not poor or bad, its configs are up and passed their tests of the last half hour (three hours for a move). Not held: a tunnel that is down, one whose users stand on a standby, the way back to an
old type, the moves of a crowded server, a failover, the return to the home server, and everything the owner starts by hand.
Since 1.69.397 a better type IS taken for a tunnel whose users are fine (the owner: "it must take its place, but without a cut"): the automatic change of type waits for the quiet hours (01:00-07:00 Tehran,
`duel.in_quiet_hours`) and is then the swap beside the tunnel as always. The repair and the move for quality stay held while the users are fine.
config about every 30 seconds, so a cut is still felt for roughly 20 to 40 seconds before the users are carried on.
### The stand-in of a foreign server that is off or filtered (1.69.418)

The twin (below) carries the users of the TUNNELS of a foreign server that is off. A direct config - a host of a PasarGuard panel dials a name whose record points at the foreign server itself - has no
Iran server in between, so nothing carried it: on 2026-12-28 one server was off for hours and its direct config was dead until the record was pointed at another server by hand. `services/standin.py`
(job `standin`, every 30 s) does that by itself. A foreign server needs a stand-in when it has not answered for `after` seconds (180) and its PasarGuard node is not connected either, or when the filter
check calls its address filtered / blocked (a verdict now carries the address it judged; one made for another address of the server does not count). Its names: the A records that point at its address
alone and that a host dials (`direct_names`; for a filtered address the names behind a CDN stay). The stand-in (`pick`): on, not filtered, a connected node of the same core of the same panel, with direct
names of its own - of the same location first, then the same country, then the one that carries the fewest and has the lowest CPU - and it must answer on every port a name is dialled on (a TCP connection
from the panel's host; the next best server is asked when it does not). The way back: the server is switched on, answers, is clean and its node is connected for `hold` seconds (600); the records that
still point at the stand-in go to the address the server has NOW (found by its name, so «Replace server» and an edit of the address are followed), a record changed by hand meanwhile is left. A stand-in
that fails is replaced by the next. Rails: the Doctor's mode "move", no failover of several servers, not while the server is being replaced, four stand-ins of one server in 24 hours; every change is in
the Changes box with Restore and in a story. The cards: «Stand-in → X» on the server that is away (beside «Offline» too), «Stands in: …» on the carrier, and «Change IP» beside «Filtered».
`GET /api/standin` shows what stands; `PUT /api/standin` takes `{"on", "after", "hold_minutes", "avoid"}` (`avoid`: the names of servers that never stand in for another). The users leave through the stand-in's country meanwhile.

### «Iran access»: an Iran server whose address is closed from abroad (1.69.435)

An Iran server that is on, seen from inside Iran, and not reachable by the panel's host is cut from abroad (`failover.is_cut`, the pulse's note). Its tunnels dial out, so they - and the configs inside
Iran - keep working and nothing looks wrong (2026-12-30: one server stayed so for 31 hours, with one English line in the Log on the first day). `services/abroadcut.py` (job `abroadcut`, once a minute, a
read of the rows only) keeps `extra.abroad_cut = {since, told}` on such a server; `since` of a server that was cut already is the time of the pulse's own line. The card says «Iran access 31h» (it was
«Iran only»), the Log says it once after half an hour and once when the address has answered from abroad again for fifteen minutes. No Telegram line (the owner: inside the panel), no change on any
server: whether the IP is changed is the owner's call. Since 1.69.434 the Doctor puts no new tunnel on such a server (`detect.lame`).

### The direct look: an address that is bad from an Iranian network (1.69.419)

Ping, the SSH port and the filter check call a server fine while a download through its address stalls from one Iranian network, or its TLS hello gets no answer from two others (both seen on 2026-12-27 /
28; the customers of the direct configs there had a dead config). `services/directlook.py` (job `directlook`) asks the way a direct config travels. A REALITY inbound hands a visitor it does not know to
its cover site, so each Iran server that is on runs `curl` for one file of the cover site, with the cover's name, at the address and REALITY port of the foreign server (action `direct_pull`; no
account, nothing installed). The pull is graded `none` / `stall` / `slow` / fine. The panel's own host makes the same pull first: a server that does not pass this control is not judged, and the first
REALITY port that passes is the one used. An Iran server that fails toward most servers is left out of that look; a pair that fails is asked again after ten minutes and counts when it fails twice in a
row. The Iran servers are grouped into networks by their names without the number (four servers of one provider are one voice); a network has a finding when half of its servers count. One network
makes the server `weak`, two (or half of the networks asked) `bad`: the card says «Bad from Iran n/N» with the networks and the kind of fault, a `bad` one «Change IP» too, the log
says it once, and `standin.pick` never takes such a server as a stand-in. A server that serves direct configs is looked at every six hours, any other node once a day, a new server or a new address at
the next minute; the file is 1.27 MB, about half a gigabyte a day for the fleet. `GET /api/directlook`, `PUT /api/directlook {"on", "every_hours"}`; the cover and the file are in the settings
(`directlook.sni`, `.path`, `.size`).

Since 1.69.421 a server that serves direct configs carries the tag «Direct» (`extra.direct`, written by `directlook.mark` every ten minutes: the names of switched-on hosts whose A record is the server's
own address), and «Filtered», «Bad from Iran» and «Change IP» are shown on those servers alone: a server that only tunnels use has no direct config that could feel its address.

### The twin of a foreign server that is off (1.69.392)

Nothing inside Iran cures a foreign server that is off: the warm standby, the far standby and the temporary tunnels of a failover all end at the same dead server (2026-12-20: one server off for four hours, its
configs down until the owner replaced it by hand, while the other server of the location stood beside it). Every node runs the same inbounds for the same users, so `services/twin.py` (job `twin`, every 20 s)
carries the users of such a tunnel on to a tunnel of the TWIN: a server of the same location (`detect.place`: the name without its number) whose tunnel is up on another Iran server. The conditions: the tunnel is
down for `after` seconds (120) AND its foreign server does not answer the panel, its Iran server does, the tunnel is not protected. A port goes only to a port that leads to the same port on the foreign server
(`pairs_for`: `11422:8680` to `11421:8680`); a port whose inbound the twin's tunnel does not carry stays down, and the notice names it. The rules are the far standby's (`detour.put_far`, DNAT on the tunnel's own
Iran server): the customer's address stays, nothing waits for the DNS, and the detour's job gives each port back when the tunnel has been up for `hold` seconds (600). The users leave through the address of the
twin meanwhile. A route that is cut while the server answers is not this job's business. `GET /api/twin` shows for every tunnel which twin would carry it and which ports (a preview, without an outage);
`PUT /api/twin` takes `{"on", "after", "hold_minutes"}`. No page yet.
Since 1.69.401 (the owner's yes, 2026-12-24) a location with ONE server is covered too: when no server of the same location has a tunnel that can take the users, `pick_twin` takes a tunnel of ANOTHER location
(the most ports in common, then one whose own users are fine, then the nearest by its delay from Iran). The users stay connected and leave through that country until their own server has been up for the hold; the notice says which.
`{"other": false}` on `PUT /api/twin` takes it back. And a node that is about to restart for an update is DRAINED first (`twin.drain`, called by `pg_safe`): the new connections of its tunnels ride another
server for three minutes, so a user the restart drops connects again at once (quiet: events only).
Since 1.69.402 a carry that stands is looked at again at every turn (`twin.repick`): users who left through ANOTHER location are moved to a server of their OWN location as soon as one can take them, and a
carrier that has been down for a minute is replaced by the next best tunnel. The way home needs nothing new: the detour gives a users' port back to WHATEVER tunnel forwards it on that Iran server once it
has been up for the hold - the same foreign server, or the one that replaced it (the Replace button, or a new tunnel on the same ports). A carry whose tunnel is not on its Iran server any more is taken off
after a quarter of an hour (`twin.orphan`).
**The meter of the watchdogs** (1.69.404). The watchdog of an Iran server looks through every tunnel every three seconds; since 1.69.404 it counts its looks and writes down every cut that is over, with the
seconds the users FELT of it (until their port was carried on by the watchdog or by the panel). The panel keeps the looks by the hour (`watch_hours`) and every cut once (`watch_cuts`), 35 days.
`GET /api/watch/meter?hours=24` gives for every tunnel `carried` (the share of the watched time the tunnel carried) and `served` (the share its users were served), to three decimals, its cuts, `blips` (one
or two failed looks) and the longest cuts. It measures Iran server -> foreign server; the customer's own line and what lies behind the foreign server are not in it.
**The WARP watch** acts after two minutes (it was four), and when a reconnect made for an outage has not helped after 90 s the users of that AI port ride the same inbound of another server for half an hour
(`warpwatch._ride`, only with `twin.other`).
Since 1.69.405 the watchdog installs itself: while its switch is on and `auto` is true (the default) it runs on EVERY enabled Iran server of the panel, also one that is added later or the new row a
replacement makes. `PUT /api/watch {"servers": [...]}` is a list by hand and ends that; `{"auto": true}` goes back to all.
### The watchdog on an Iran server (1.69.398)

The panel sits abroad: it tests a config about every 30 seconds, and it cannot reach an Iran server that is cut from abroad. `services/watch.py` puts a small loop ON the Iran servers the owner chooses
(`/usr/local/sbin/nikatel-watch`, unit `nikatel-watch.service`, list `/usr/local/sbin/nikatel-watch.conf`). Every three seconds it makes one request through the users' port of each tunnel of its list on
127.0.0.1 (an HTTP answer or a finished TLS handshake is "data comes back"; a port that speaks neither is not asked). Three failures in a row and a far standby that answers the same request: it puts the detour's
own rules (NKDET_*, the tag nikatel-detour), so the users are carried on in about ten seconds. A far standby that does not answer either: nothing is put. The ports go back after eleven minutes of answers, and
only the rules the watchdog put itself are taken off. The panel's job (30 s) writes the list (the tunnels of the server with a far standby that is up; "hands off" for a tunnel whose users stand on a standby by
hand, by a swap or by a replacement), reads the state and the events, and adopts a takeover (`farstandby.takeover`: the same rules again, the route in the panel's books, one notice). OFF until the owner chooses
servers: `PUT /api/watch` `{"on", "servers"}`, `GET /api/watch`. No page yet.
Since 1.69.399 the watchdog has a second way. When the far standby does not answer, it makes the same request through the port of the tunnel's WARM standby - another type, on the same server - and when that
answers it puts a redirect to it in the detour's chain (the list has a fourth field for it: users' port:port of the warm standby, `-` when there is none that is up). A cut of one protocol leaves another one
open, and the watchdog acts although the panel reaches no Iran server. While a tunnel is carried and still cut, every fifth round asks the way that carries it and moves to the other one when only that answers;
the far standby is preferred. Neither answers: nothing is put. It repairs nothing: when the panel reaches the server again its own order holds and the Doctor repairs the tunnel.
Since 1.69.400, after the first real takeover (2026-12-24: 13 seconds, not one failed config test - and then the panel gave the port back 22 seconds later, because it had never seen the tunnel down): `detour.decide`
lets a far standby's port go back only when it has STOOD for its hold as well (counted from when it was put), and the watchdog looks at its own rules in every round - when they are gone it holds nothing, and a
tunnel that is still cut is carried on again in that same round.

## What keeps the panel light (1.69.367)

Three things, found with a profiler on the live panel (see the changelog of 1.69.367 for the numbers):

- **Settings documents are parsed once.** `settings.peek(key)` is for code that only reads: the parsed document is shared and kept until the row changes. The database counts the writes of every row (`settings_rev`, kept by triggers), so a write by anybody is seen at the next look, one second later at the most; `settings.put` in the same process is seen at once. Never change what `peek` gives - hand on a copy of the slice. `settings.get` still gives a private copy and parses every time: use it to change a document, not in a loop.
- **The light channel.** `ssh.run_light` (the polls of every few seconds) uses one open `ssh ... bash -s` per server instead of a process per poll, and falls back to a process of its own whenever the channel is busy, broken or the server is behind a jump. `ssh.light_channels(False)` closes them all; they are only on inside the running panel.
- **The panel server's own CPU** in the Servers table is its average since the last sample (`facts._own_cpu`), because the sample script runs in the panel's busiest second.

## The gaming DNS (1.69.373)

**Registering an address, hardened (1.69.426).** The owner, 2026-12-29: "check the gaming DNS well, see that registering an IP has no problem and that we do not run into one later". (1) An address may
stand with SEVERAL customers: people behind one address of a provider and a line that got the old address of another customer were told "taken" for good; now a registration changes the list of its own
customer only (`Book._apply`, `Book.who`, `apply_regs`), the address opens while any holder has time left, and its use counts for the first of them. Only the panel's own address is refused. (2) The list
does not only fill up: a subscription of the shop bot leaves the document 30 days after its end (`prune`, `GONE_AFTER`; one made by hand and one without an end never), and a full list (`MAX_CUSTOMERS`)
is said in the Log instead of dropping new subscriptions silently. (3) A job that fails at every run for five minutes is said in the Log (`jobs.failing`): the job of the gaming DNS did so for hours in
1.69.422. (6) `only` on the front (`PUT /api/gamedns/front {"server_id", "who", "only": true}`): everybody goes straight abroad and a node never carries a game - no fallback through Iran; a game gets its real
address while the front does not answer. (4) The page has a spare: its name follows a node that answers (`_page_guard`: three minutes of a failing node, then the A record is pointed at another node). (5) The page opened with `#auto`
registers by itself, and so does the first open of a subscription without an address. What is saved: the hourly backup part "gdns" holds every customer with his key, his end and his registered addresses, and the nodes keep a registration on their own disk until the panel has
taken it in.

Since 1.69.393 the page is a strip and four tabs (Customers, Nodes, Games, Protection). A customer's use is kept by the day of Iran (`gdns_use.json` in the data folder, 35 days): bytes carried, DNS questions,
connections, what a limit held back and how often he changed his address; `GET /api/gamedns/customers/{id}` gives his days. `limits` of the setting (`PUT /api/gamedns {"limits": {...}}`) holds misuse back: `qps` / `qpm`
(DNS questions of one address), `reg_day` (new addresses of one customer a day), `warn_gb` / `warn_moves` (a mark and one line in the Log, nothing more) and `day_cap_gb` (0 = off: past it a customer's games go his own way
until midnight). `PUT /api/gamedns/customers/{id} {"blocked": true}` is the panel's own switch, also for a customer the shop bot sold.

A DNS service of the owner's own, for sale (menu: Gaming DNS; `services/gamedns.py`, `api/gamedns.py`, `web/gamedns.js`). A customer types two addresses as the DNS of his console, PC or phone; for the names of the games those addresses answer with themselves, the connection arrives on an Iran server and is handed by name to a foreign server over the link the two already have; every other name is answered as it is.

- The program on the servers is `nikatel/gamedns_node.py` (role `node` on an Iran server: DNS on 53, the games on 80 and 443 of its own address, the customer's page on 80; role `exit` abroad: one port on the inner address of a link). Files in `/etc/nikatel-gdns`, services `nikatel-gdns` and `nikatel-gdns-exit`.
- Who may use it: the registered source addresses only. A customer registers his own on `http://<Iran server>/k/<his key>` (`nikatel/gamedns_page.html`); the node lets him in at once, the panel reads the registration within half a minute (`gdns_look`) and writes it to every node.
- The owner's side: `POST /api/gamedns/nodes {"server_id": <Iran server>, "exit_server_id": <a foreign server it has a GRE link to>}`, `POST /api/gamedns/customers {"name", "days", "max_ips"}`, `PUT /api/gamedns {"on", "names", "direct"}`. Nothing runs until a node is added; `on: false` lets no customer in.
- Where the bot's sales are read (1.69.379): `bot_server` of the document = the server of the panel the bot really runs on (0 = the host of the Shop bot section), `bot_db` = its database there; `PUT /api/gamedns {"bot": true, "bot_server": <id>, "bot_db": "nikabot"}`, read with the fixed script `gdns_bot`.
- The customers' page under its own name over HTTPS (1.69.380): `page_host` of the document (`PUT /api/gamedns {"page_host": "dns.example.com"}`, an A record to a node, no proxy) and `POST /api/gamedns/cert` - the panel's own small ACME client (`services/acme_min.py`, http-01) asks Let's Encrypt; the proof rides in the nodes' documents (`acme`), the result is kept in `gdns_tls.json` beside the database and written to the nodes as `tls.pem`; a node ends TLS itself on 443 for that one name; renewed by the job a month before the end. The links are `https://name/k/…` once the certificate is here.
- Sold in the shop bot too (1.69.376): the bot's module keeps one row per customer in its table `gdns_subs`; with `PUT /api/gamedns {"bot": true}` the job reads it every half minute and makes those rows customers (`merge_bot`). The bot is the master of the key, the time and the number of addresses of what it sold; off by default.
- What it is not: a way to lower the ping inside a game, and not an open proxy - only listed names, only ports 80 and 443.

## The public status page of the configs (1.69.369)

For the customer who says "it keeps cutting". The panel already tests every config once a minute through the config itself, from inside Iran, and a witness on another network confirms a failure. `services/statuspage.py` turns the last 72 hours of those answers into one small document and writes it every minute, with the page that draws it, to a web server of the owner's (never the panel itself):

- `data.js`: `window.NK_STATUS = {at, hours, start, rev, configs: [{name, up, up24, up72, cells, marks, ms}], incidents: [{name, from, to, min}]}` - the NAME of a config and numbers, nothing else. `marks` is the colour of each hour by what a customer would have felt (1.69.370): 0 healthy, 1 a short disturbance (three or four minutes without one passed test, or fewer than 85 % of the hour passed), 2 a cut (five minutes and more); one or two missed tests, also several spread over an hour, leave it healthy. `ms` (1.69.371) is the delay of the route of a service: the mean round trip, over the last hour, of the tunnel it rides - not the time of the config test, which is a whole new connection and several times as much; a service that rides no tunnel of ours has none.
- `index.html`: `nikatel/statuspage.html` - a Persian page in the look of a macOS window (light and dark), one list (the countries first, then the other configs), 24 hours or 3 days, one strip of hours per config, the cuts of five minutes and more, and what to do when the page is green and the customer is still cut. It reads `data.js` again every minute and stops saying "healthy" when the document is older than 15 minutes.

Off until the owner switches it on: `PUT /api/statuspage {"on": true, "server_id": <a server abroad>, "dir": "/var/www/<site>/status", "url": "https://...", "hide": ["Nikatel-bot*"]}`; `GET /api/statuspage` says when it was last written and what failed; `GET /api/statuspage/preview` gives the document as it would be written now. The page carries its own font (the two Vazirmatn files the panel ships, written beside it) and draws the flags itself, so it loads nothing from anywhere else. The files go over SSH with the reviewed action `web_put` (a folder under /var/www and these four file names only).

