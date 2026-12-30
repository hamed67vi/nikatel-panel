import subprocess
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from ..auth import current_user
from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import (
    AlertState,
    Server,
    ServerSample,
    Setting,
    Tunnel,
    is_protected,
    is_standby,
)
from ..services import newip, profiles, uptime
from ..services import settings as st
from ..services.events import emit
from ..services.facts import sample_server
from ..services.nodes import server_conflict

log = get_logger("servers")
router = APIRouter(tags=["servers"], dependencies=[Depends(current_user)])


class ServerOut(BaseModel):
    id: int
    name: str
    host: str
    role: str
    ssh_user: str
    ssh_port: int
    enabled: bool
    provider: str
    asn: str
    country: str
    online: bool | None
    last_seen_at: int
    last_error: str
    facts: dict
    extra: dict = {}
    created_at: int = 0          # when the server was added: the list marks the ones added in the last hour as "new"

    model_config = {"from_attributes": True}


class ServerIn(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    host: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9.\-]*$")
    role: str = Field("", pattern=r"^(iran|foreign)?$")        # empty = found from the address (Iran or foreign) when the server is added; an edit keeps the role
    ssh_user: str = Field("root", min_length=1, max_length=32, pattern=r"^[a-z_][a-z0-9_-]*$")
    ssh_port: int = Field(22, ge=1, le=65535)
    enabled: bool = True
    provider: str = Field("", max_length=128)
    tag: str = Field("", max_length=40)        # a new server is listed on the Lab page under this tag ("" = Any); an edit does not change it


@router.get("/servers", response_model=list[ServerOut])
def list_servers(role: str | None = None):
    """Every server with its live facts (cpu, ram, disk, traffic) and extra (geo, network, underuse); `role` filters."""
    with session() as db:
        q = select(Server).order_by(Server.role, Server.name)

        if role:
            q = q.where(Server.role == role)

        return [ServerOut.model_validate(s) for s in db.scalars(q)]


@router.get("/servers/panel-nodes")
def server_panel_nodes():
    """For every server the nodes of the panels (Marzban and PasarGuard) that run on it, and `outside`: the nodes that run on no server of ours (with `hint`); as the health job saw them, no call to a panel."""
    from ..services import pg_nodes

    on, out = pg_nodes.placement()
    return {"ok": True, "servers": {str(k): v for k, v in on.items()}, "outside": out}


@router.get("/servers/where")
def server_where(host: str = Query(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9.\-]*$")):
    """Where a server is before it is added: its country by the geo services, and the role that follows (iran / foreign); empty when no service answers."""
    from ..services import nodes

    return {"ok": True, **nodes.where(host)}


@router.get("/servers/{server_id}", response_model=ServerOut)
def get_server(server_id: int):
    """One server in full."""
    with session() as db:
        s = db.get(Server, server_id)

        if s is None:
            raise HTTPException(404, "server not found")

        return ServerOut.model_validate(s)


@router.get("/servers/{server_id}/live-read")
def live_read(server_id: int):
    """ONE reading, now, of the main network card of a server (any role) for its Live window - what nload shows; read-only, asked once a second while the window is open."""
    from ..services import livebw
    from ..ssh import SSHError

    try:
        return {"ok": True, **livebw.server_sample(server_id)}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except (SSHError, RuntimeError) as e:
        raise HTTPException(502, str(e))

@router.get("/servers/{server_id}/uptime")
def server_uptime(server_id: int, hours: int = Query(24, ge=1, le=uptime.MAX_HOURS), buckets: int = Query(48, ge=6, le=168)):
    """One strip of cells for the server over the last hours (2 answered, 1 now and then, 0 silent, - not added yet) and the share of the time it was heard; read from the samples, nothing is asked of the server."""
    with session() as db:
        if db.get(Server, server_id) is None:
            raise HTTPException(404, "server not found")

        return {"ok": True, "hours": hours, "buckets": buckets, **uptime.strips(db, [server_id], hours, buckets)[server_id]}


@router.get("/servers/{server_id}/samples")
def samples(server_id: int, hours: int = Query(24, ge=1, le=720)):
    """The samples of a server over the last hours (cpu, ram, disk, load, traffic, connections)."""
    with session() as db:
        rows = db.scalars(select(ServerSample).where(ServerSample.server_id == server_id,
                                                     ServerSample.ts >= int(time.time()) - hours * 3600).order_by(ServerSample.ts))
        return {"ok": True, "columns": ["ts", "cpu", "ram", "disk", "load1", "rx_mbps", "tx_mbps", "conn"],
                "samples": [[r.ts, r.cpu, r.ram, r.disk, r.load1, r.rx_mbps, r.tx_mbps, r.conn] for r in rows]}


def _taken() -> HTTPException:
    return HTTPException(409, "A server with this name or address was added a moment ago: choose another name or address")


@router.post("/servers", response_model=ServerOut, status_code=201)
def add_server(body: ServerIn):
    """Add a server (name, address, role, SSH user and port); it is sampled at the next round."""
    try:
        return _add_server(body)
    except IntegrityError:          # (two adds of the same name at the same moment: the second one meets the UNIQUE of the table, not a 500)
        raise _taken() from None


def _add_server(body: ServerIn):
    with session() as db:
        why = server_conflict(db, body.name, body.host)

        if why:
            raise HTTPException(409, why[0].upper() + why[1:])

        data = body.model_dump()
        tag = data.pop("tag")

        try:
            profiles.check_tag(tag)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

        if not data["role"]:
            from ..services import nodes

            w = nodes.where(body.host)

            if not w["role"]:
                raise HTTPException(400, "could not tell where this server is (no geo service answered): choose Iran or foreign and add it again")

            data["role"] = w["role"]

            if w["country_code"]:
                data["country"] = w["country_code"]

        s = Server(**data)
        db.add(s)
        db.flush()
        profiles.ensure_server(db, s, tag)          # (every server is on the Lab page: the old Foreign / Iran lists are gone)
        emit(db, "info", "servers", f"Server {s.name} ({s.role}) added.", s.name)
        return ServerOut.model_validate(s)


@router.put("/servers/{server_id}", response_model=ServerOut)
def update_server(server_id: int, body: ServerIn):
    """Change a server; a new address rebuilds its tunnels and moves its DNS records."""
    try:
        return _update_server(server_id, body)
    except IntegrityError:
        raise _taken() from None


def _follow_name(db, old: str, new: str) -> None:
    """A renamed server keeps what the panel knows about it by NAME: its alert state (a server that is down stays "told", its UP message still comes) and its alert mute (a muted server must not start to call again).
    Written in THIS session - settings.put opens another connection that would wait for the write lock this one holds."""
    db.execute(delete(AlertState).where(AlertState.kind == "server", AlertState.ref == new))          # (what an old, gone server of that name left)
    row = db.scalar(select(AlertState).where(AlertState.kind == "server", AlertState.ref == old))

    if row is not None:
        row.ref = new

    doc = db.get(Setting, "alerts")
    muted = list(doc.value.get("muted") or []) if doc is not None and isinstance(doc.value, dict) else []

    if old in muted:
        doc.value = {**doc.value, "muted": sorted({new if m == old else m for m in muted})}


def _update_server(server_id: int, body: ServerIn, follow: bool = True):
    """`follow` False: only the row (services/newip.py starts the rest itself)."""
    with session() as db:
        s = db.get(Server, server_id)

        if s is None:
            raise HTTPException(404, "server not found")

        why = server_conflict(db, body.name, body.host, exclude_id=server_id)

        if why:
            raise HTTPException(409, why[0].upper() + why[1:])

        was_enabled, old_name, old_host = s.enabled, s.name, s.host

        data = body.model_dump()
        data.pop("tag")

        if not data["role"]:
            data["role"] = s.role                    # an edit without a role keeps the one the server has

        if data["role"] != s.role:
            used = [t.name for t in _tunnels_of(db, server_id) if not is_standby(t)]

            if used:
                raise HTTPException(409, f"the tunnel {', '.join(used)} uses this server as {'an Iran' if s.role == 'iran' else 'a foreign'} server: delete the tunnel first, then change where the server is")

        for k, v in data.items():
            setattr(s, k, v)

        if s.host != old_host:
            newip.fresh_row(s)

        profiles.follow_role(db, s)                  # (a server whose role was changed is of that kind on the Lab page)

        if s.name != old_name:                       # the tunnels that carry the name the panel made for them follow the new server name
            from ..services import builder

            db.flush()

            for line in builder.follow_server_rename(db, s, old_name):
                emit(db, "info", "servers", f"Tunnel name follows the server: {line}.", s.name)

            _follow_name(db, old_name, s.name)

        if was_enabled and not s.enabled:
            emit(db, "info", "servers", f"Server {s.name} disabled: it is no longer checked.", s.name)
        elif not was_enabled and s.enabled:
            emit(db, "info", "servers", f"Server {s.name} enabled again.", s.name)

        db.flush()
        out = ServerOut.model_validate(s)

    if follow and body.host != old_host:             # a new public address: the tunnels (their GRE links name the address) follow, and the DNS of an Iran server
        from ..services import builder

        builder.follow_server_host(server_id, old_host, body.host)

    return out


def _tunnels_of(db, server_id: int) -> list[Tunnel]:
    """The tunnels that use a server, the warm standbys (switched-off rows) after the real ones."""
    rows = list(db.scalars(select(Tunnel).where((Tunnel.iran_server_id == server_id) | (Tunnel.foreign_server_id == server_id))))
    return sorted(rows, key=lambda t: (is_standby(t), t.id))


class NewIpIn(BaseModel):
    host: str = Field(min_length=7, max_length=64)


@router.post("/servers/{server_id}/new-ip/plan")
def new_ip_plan(server_id: int, body: NewIpIn):
    """What a new address for this server would change (its tunnels, DNS records, node, hosts), `problems` (it does not start) and `warnings`. Reads only."""
    try:
        return newip.plan(server_id, body.host)
    except ValueError as e:
        raise HTTPException(404 if "not found" in str(e) else 400, str(e)) from None


@router.post("/servers/{server_id}/new-ip")
def new_ip_start(server_id: int, body: NewIpIn):
    """The server has a new address: the plan is made again and refused with its first problem; the row changes at once and the rest follows in the background (`aid`: its story in GET /actions)."""
    if get_settings().read_only:
        raise HTTPException(403, "the panel is read-only")

    try:
        return {"ok": True, **newip.start(server_id, body.host)}
    except ValueError as e:
        raise HTTPException(404 if "not found" in str(e) else 400, str(e)) from None
    except IntegrityError:
        raise _taken() from None


@router.delete("/servers/{server_id}")
def delete_server(server_id: int, tunnels: bool = False):
    """Delete a server from the inventory (nothing changes on the server; refused while tunnels use it). `tunnels=true` removes those tunnels first, the way the tunnel window does (to the trash, their warm standbys with them);
    a server that is off is not asked over SSH, so a dead server can be taken off the panel with its tunnels in one step."""
    with session() as db:
        s = db.get(Server, server_id)

        if s is None:
            raise HTTPException(404, "server not found")

        rows = _tunnels_of(db, server_id)
        used = [(t.id, t.name, is_standby(t)) for t in rows]
        kept = [t.name for t in rows if is_protected(t)]

        if kept and tunnels:          # (1.69.221: nothing is removed before this is known - a server with a protected tunnel loses its other tunnels only after the owner turned that protection off)
            raise HTTPException(409, f"the tunnel {', '.join(kept)} on this server is protected: turn the protection off (the tunnel's menu) before the server is taken off with its tunnels")

        if used and not tunnels:
            real = [name for _, name, sb in used if not sb] or [name for _, name, _ in used]
            raise HTTPException(409, f"the tunnel {', '.join(real)} uses this server; delete the tunnel with it, or disable the server instead of deleting it")

    gone: list[str] = []

    if used:
        from ..services import builder, standby

        for tid, name, sb in used:
            if not sb:
                try:
                    builder.delete_tunnel(tid, trash=True, skip_offline=True)
                except ValueError as e:
                    raise HTTPException(400 if "read-only" in str(e) else 404, str(e))

                standby.forget(name)
                gone.append(name)

        with session() as db:
            left = _tunnels_of(db, server_id)          # (a warm standby whose tunnel is gone and that is still there)
            left_ids = [t.id for t in left]

        for tid in left_ids:
            try:
                builder.delete_tunnel(tid, skip_offline=True)
            except ValueError:
                pass

    from ..services import cfgmeter

    cfgmeter.drop_server(server_id)                  # (the counting table of the config meter is taken off it when it answers, and its hours go: the one thing of ours that may be on a server we forget)

    with session() as db:
        s = db.get(Server, server_id)

        if s is None:
            return {"ok": True, "tunnels": gone}

        emit(db, "warn", "servers", f"Server {s.name} removed from the panel (nothing was changed on the server)" + (f", with its tunnel{'s' if len(gone) > 1 else ''} {', '.join(gone)}." if gone else "."), s.name)
        profiles.drop_server(db, server_id)          # (its profile on the Lab page goes with it)
        gone_name, gone_host, gone_port = s.name, s.host, s.ssh_port
        db.delete(s)

    try:          # [hostkey-forget] its pinned SSH key goes with it (a failure here never keeps the server on the list)
        drop_known_host(gone_host, gone_port)
    except (subprocess.TimeoutExpired, OSError):
        log.warning("the SSH host key of %s was not dropped with the server", gone_name)

    muted = list(st.get("alerts").get("muted") or [])

    if gone_name in muted:          # (a mute of a server that is gone must not wait for a new server of that name and keep it silent)
        st.put("alerts", {"muted": [m for m in muted if m != gone_name]})

    from ..services import knowledge

    knowledge.forget_server(server_id)               # (what the Doctor knew about its pairs goes with it)

    from ..services import costs

    costs.server_removed(server_id)                  # (Finance: its prices end today, the rent spent this month stays, the next months do not count it)
    return {"ok": True, "tunnels": gone}


@router.post("/servers/{server_id}/check", response_model=ServerOut)
def check_now(server_id: int):
    """Sample a server now (over SSH, a few seconds) and return it."""
    sample_server(server_id)
    return get_server(server_id)


class OnboardIn(BaseModel):
    steps: list[str] = Field(default_factory=lambda: ["read", "gre", "cores"], max_length=4)


# (the extra step "wg" installs wireguard-tools with apt - only when asked: the menu of a server, Install -> WireGuard tools; adding a server never runs it)
@router.post("/servers/{server_id}/onboard", status_code=202)
def onboard_server(server_id: int, body: OnboardIn):
    """Prepare a server in the background and answer at once: read it now (so its row has numbers), check its GRE links, put the tunnel cores on it from the panel's cache. `steps` picks some of read, gre, cores; each step is written on the row of the server while it runs."""
    from ..services import onboard

    bad = [s for s in body.steps if s not in onboard.ALL_STEPS]

    if bad:
        raise HTTPException(400, f"the steps are {', '.join(onboard.ALL_STEPS)} (not {bad[0]})")

    if not body.steps:
        raise HTTPException(400, f"choose at least one step: {', '.join(onboard.ALL_STEPS)}")

    with session() as db:
        if db.get(Server, server_id) is None:
            raise HTTPException(404, "server not found")

    return {"ok": True, "started": onboard.start(server_id, tuple(body.steps)), "steps": [s for s in onboard.ALL_STEPS if s in body.steps]}


def drop_known_host(host: str, port: int | None) -> None:
    """[hostkey-forget] Take the pinned SSH key of a server out of the panel's own known_hosts file (nothing on the server is touched): the next connection learns the key it has then.
    A server that is removed takes its key with it, so a new server at the same address (a reinstalled one) is not refused for the old one's key (the owner, 2026-11-04).
    Raises subprocess.TimeoutExpired when ssh-keygen hangs."""
    kh = get_settings().known_hosts

    if not kh.exists():
        return

    for target in {host, f"[{host}]:{port or 22}"}:
        subprocess.run(["ssh-keygen", "-R", target, "-f", str(kh)], capture_output=True, check=False, timeout=15)


@router.post("/servers/{server_id}/forget-hostkey")
def forget_hostkey(server_id: int):
    """After a server is reinstalled its SSH identity changes; this drops the pinned key so the next
    connection learns the new one. It touches only the panel's own known_hosts file."""
    with session() as db:
        s = db.get(Server, server_id)

        if s is None:
            raise HTTPException(404, "server not found")

        host, name, port = s.host, s.name, s.ssh_port

    try:
        drop_known_host(host, port)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="ssh-keygen did not answer in 15 s") from None
    except FileNotFoundError:
        raise HTTPException(status_code=503, detail="ssh-keygen is not installed on the machine that runs the panel (the openssh-client package)") from None

    with session() as db:
        emit(db, "info", "servers", f"Forgot the SSH host key of {name}; it is learnt again on the next check.", name)

    log.info("host key forgotten name=%s", name)
    return {"ok": True}
