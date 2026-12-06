# Onward ports: a chained tunnel

Some foreign servers cannot be reached from an Iran server at all, in either direction: no kernel link, no raw protocol, no tunnel type passes. The same Iran server usually reaches other foreign servers well,
and between two foreign servers nothing is filtered. A **chained tunnel** uses that: the road is made of two pieces, and only the first piece is a tunnel.

```
users ──> Iran server : users' port ══ an ordinary tunnel ══> middle foreign server : 127.0.0.1:<onward port> ──plain TCP──> far foreign server : service port
```

## What stands where

| where | what | made by |
| --- | --- | --- |
| the middle server | per port of the far server one **onward port** on 127.0.0.1 (36000-36999): `nikatel-onward-<port>.socket` + `.service`, systemd's own `systemd-socket-proxyd` | `POST /api/onward` (the reviewed action `onward_on`) |
| Iran server ⇄ middle server | an ordinary tunnel of any type whose `ports` text sends the users' ports to the onward ports, for example `1840:36000,11444:36001` | `POST /api/tunnels`, as every tunnel |
| the far server | nothing: it only sees connections that come from the middle server | - |

## Why this way

* **No overhead on the wire.** The second piece is a plain TCP connection: nothing is wrapped a second time. The only overhead is that of the one tunnel.
* **No copy through a program.** `systemd-socket-proxyd` moves the bytes inside the kernel (`splice`); it is part of systemd, so nothing is installed.
* **The tunnel stays an ordinary tunnel.** The Doctor repairs, moves and re-types it and gives it a warm standby as always; whatever is built between the same two servers with the same ports rides the same
  onward ports. The onward ports listen on 127.0.0.1 only: they are never open to the world.

## The API

* `GET /api/onward` - the routes: the middle and the far server, the onward ports, what the last look found (`look.dead`: far ports that do not answer, `look.conns`: connections that ride) and the tunnels
  that ride each route.
* `POST /api/onward` `{via_id, to_id, ports}` - make or widen a route. `ports` is `users' port:far port[, ...]` (`1840:1820,11444:8680`). The answer holds `tunnel_ports`, the `ports` text for the tunnel
  Iran server ⇄ middle server. A route never loses a port by itself.
* `POST /api/onward/remove` `{via_id, to_id, force}` - take a route away. Refused while a tunnel still rides it, unless `force`.

## The watch

The job `onward` looks at every route every five minutes (`onward_look`, read-only): a unit that is gone, or that points at an address the far server no longer has, is put again; a far server that does not
answer on two looks in a row is told once (the tunnel itself is fine then: the fault is on the far server) and told again when it answers. A unit that is healthy is never touched, so the watch cuts nobody's
connection. The tunnels that ride an onward port carry `onward: <far server>` in their record and the Tunnels page writes `→ <far server>` on their row.

## What it does not do yet

It does not choose the middle server by itself and does not change it when the middle server dies (its tunnel is then down like any tunnel of that server), and it carries TCP only.
