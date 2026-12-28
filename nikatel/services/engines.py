"""Tunnel cores on the servers: which version of backhaul (and xray) each server runs, against the
newest GitHub release. Cores never update by themselves; the update copies a verified binary from
the panel's cache to every server that has the core and restarts its tunnel units."""
from __future__ import annotations

import filecmp
import hashlib
import io
import os
import re
import subprocess
import tarfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from sqlalchemy import select

from ..config import get_settings
from ..db import session
from ..log import get_logger
from ..models import Server, ServerSample, Tunnel
from ..ssh import Node, SSHError, copy_file, run_action, run_script
from . import settings as cfg
from .events import emit

log = get_logger("engines")
ENGINES = {
    "backhaul": {"title": "Backhaul", "repo": "Musixal/Backhaul", "asset": r"backhaul_linux_amd64\.tar\.gz$", "member": "backhaul", "bin": "/usr/local/bin/backhaul", "units": "backhaul-*.service",
                 "arm64": {"asset": r"backhaul_linux_arm64\.tar\.gz$", "member": "backhaul"}},
    "backpack": {"title": "BackPack", "repo": "AminMGMT/BackPack", "asset": r"(?i)backpack[_-]linux[_-]amd64.*\.(tar\.gz|zip)$", "member": "backpack", "bin": "/usr/local/bin/backpack", "units": "backpack-*.service",
                 "arm64": {"asset": r"(?i)backpack[_-]linux[_-]arm64.*\.(tar\.gz|zip)$", "member": "backpack"}},
    "paqet": {"title": "Paqet", "repo": "hanselime/paqet", "asset": r"^paqet-linux-amd64.*\.tar\.gz$", "member": "paqet_linux_amd64", "bin": "/usr/local/bin/paqet", "units": "paqet-*.service",
              "arm64": {"asset": r"^paqet-linux-arm64.*\.tar\.gz$", "member": "paqet_linux_arm64"}},
    "chisel": {"title": "Chisel", "repo": "jpillora/chisel", "asset": r"^chisel_.*_linux_amd64\.gz$", "member": "chisel", "bin": "/usr/local/bin/nikatel-chisel", "units": "chisel-*.service",
               "arm64": {"asset": r"^chisel_.*_linux_arm64\.gz$", "member": "chisel"}},
    "xray": {"title": "Xray", "repo": "XTLS/Xray-core", "asset": r"^Xray-linux-64\.zip$", "member": "xray", "bin": "/opt/nikatel-xgw/xray", "units": "nikatel-xgw.service",
             "arm64": {"asset": r"^Xray-linux-arm64-v8a\.zip$", "member": "xray"}},
    "xtun": {"title": "Xray tunnel", "repo": "XTLS/Xray-core", "asset": r"^Xray-linux-64\.zip$", "member": "xray", "bin": "/usr/local/bin/nikatel-xray", "units": "xtun-*.service",          # (1.69.316) the core of the xhttps tunnel: the same release as the gateway, its own file
             "arm64": {"asset": r"^Xray-linux-arm64-v8a\.zip$", "member": "xray"}},
}
# (1.69.302, the owner, 2026-11-24: «wssmux worked before the BackPack 2 update») a transport that the newest release of a core broke stays on the release that worked. BackPack v2.0.0 serves a mux transport
# (tcpmux, wsmux, wssmux) badly under many new connections - on a test tunnel with 250 new connections a second it answered ~740 of 15 000 and logged "forwarded port: the queue is full, dropping a client",
# where v1.8.5 answered all but 1-2 (the same toml, the same two servers, only the binary of the unit changed). The panel keeps the old release beside the new one (`bin`) and writes the unit of such a transport
# against it; the newest release stays what every other transport runs.
# (1.69.363, the owner, 2026-12-21: «BackPack 2.1 is out, check it fully») The pin STAYS on v2.1.0. What 2.1.0 fixed: the same test (250 new connections a second over a path of 80 ms in two network namespaces, the
# v2.0.0 binary as the control) answered 9995 of 9996 on tcpmux and 9994 of 9994 on wssmux with v2.1.0 (v1.8.5: 9983 and 9997), against 495 and 497 with v2.0.0. What it did not fix: with the CPU of the whole test capped
# the mux engine of v2.1.0 moved 15 to 35 % fewer bytes and used ~50 % more CPU for each (tcpmux 6.7 s of engine CPU per GB against 4.4, wssmux 9.7 against 6.0), and the Iran servers have little CPU to give (the 95th
# percentile of two of them is near 80 %). A mux tunnel is built on v1.8.5 until that changes; `speed = "stripe"` (BackPack 2.1) is the one build that asks for the newest release (`stripe_on`).
PINS = {"backpack": {"version": "v1.8.5", "bin": "/usr/local/bin/backpack-v1", "transports": frozenset(('tcpmux', 'wsmux', 'wssmux'))}}


def pin_for(engine: str, transport: str) -> dict | None:
    """Pure: the pin that holds this transport of this core on an older release, or None (the transport runs the core the server has)."""
    p = PINS.get(engine)
    return p if p and str(transport) in p["transports"] else None


def cached_version(engine: str, arch: str = "amd64") -> str:
    """(1.69.363) The release of the build in the panel's cache - the file the next build puts on a server: the <engine>-<version> copy that holds the same bytes as <engine>; "" when no copy does (not known)."""
    f = cache_path(engine, arch)

    try:
        size = f.stat().st_size
    except OSError:
        return ""

    for g in sorted(f.parent.glob(f"{f.name}-v*"), reverse=True):
        try:
            if g.stat().st_size == size and filecmp.cmp(f, g, shallow=False):
                return g.name[len(f.name) + 1:]
        except OSError:
            continue

    return ""


def release_at_least(release: str, minimum: str) -> bool:
    """Pure: is the release "v2.1.0" at least "v2.1.0"? An empty or odd release is not (a build that is not known is not trusted with a feature it may lack)."""
    def key(v: str):
        m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(v or "").strip())
        return tuple(int(x) for x in m.groups()) if m else None

    a, b = key(release), key(minimum)
    return a is not None and b is not None and a >= b


ARCH_OF = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}      # (`uname -m` -> the build of a core that server runs; the panel's own cache of a core is the amd64 one, the arm64 ones are beside it)
WATCH = 24                            # seconds the units of a swapped core are watched after their restart (engine_swap): a build that starts and crashes again shows within it
TUNNEL_WAIT = 45.0                    # seconds the tunnels that carried traffic before a swap get to be "up" again
_STATE: dict = {"checked_at": 0, "result": None, "job": None, "checking": False, "wireguard": None, "wg_job": None}
_CHECK_LOCK = threading.Lock()


def parse_versions(out: str) -> dict:
    d = {}

    for ln in out.splitlines():
        if ln.startswith("ENGINE "):
            p = ln.split(" ", 2)

            if len(p) == 3:
                m = re.search(r"v?\d+\.\d+(\.\d+)?(-[0-9A-Za-z.]+)?", p[2])   # keeps a pre-release suffix: v1.0.0-alpha.21 is not v1.0.0
                d[p[1]] = (("v" + m.group(0).lstrip("v")) if m else ("none" if "NONE" in p[2] else p[2].strip()[:20]))

    return d


def arch_key(machine: str) -> str:
    """Pure: the build of a core that a server needs, from its `uname -m` - "amd64" (x86_64) or "arm64" (aarch64); "" for anything else (32-bit, RISC-V ...), which no core is built for here."""
    return ARCH_OF.get(str(machine or "").strip().lower(), "")


def parse_arch(out: str) -> str:
    """Pure: the machine a server says in the answer of `engine_sha` (`ARCH=aarch64`) or `engine_versions` (`ARCH aarch64`); "" when the answer has none."""
    m = re.search(r"^ARCH[= ](\S+)", str(out), re.MULTILINE)
    return m.group(1) if m else ""


def parse_wg(out: str) -> dict:
    """Pure: what a server says about WireGuard in the answer of `engine_versions`: {"tool": wireguard-tools is there, "module": the kernel can load WireGuard, "apt": apt-get is there (the only way the panel installs it)}."""
    kv = {}

    for line in str(out).splitlines():
        p = line.split()

        if len(p) == 2 and p[0] in ("WGTOOL", "WGMOD", "WGAPT"):
            kv[p[0]] = p[1] == "1"

    return {"tool": kv.get("WGTOOL", False), "module": kv.get("WGMOD", False), "apt": kv.get("WGAPT", False)}


def wg_state(w: dict | None) -> str:
    """Pure: one word for the WireGuard state of a server: "installed", "kernel" (the tools are there, the kernel cannot load the module), "missing" (not installed, apt can install it), "no apt" (not installed, and this server has no apt-get: by hand), "unreachable"."""
    if w is None:
        return "unreachable"

    if w["tool"]:
        return "installed" if w["module"] else "kernel"

    return "missing" if w["apt"] else "no apt"


def latest(engine: str, tag: str = "") -> dict:
    e = ENGINES[engine]
    r = httpx.get(f"https://api.github.com/repos/{e['repo']}/releases/" + (f"tags/{tag}" if tag else "latest"), timeout=25, headers={"Accept": "application/vnd.github+json", "User-Agent": "nikatel-panel"})
    r.raise_for_status()
    rel = r.json()
    tag = str(rel.get("tag_name", "")).strip()
    asset = next((a for a in rel.get("assets", []) if re.search(e["asset"], a.get("name", ""))), None)

    if not tag or not asset:
        raise RuntimeError("the release has no linux amd64 build")

    out = {"version": "v" + tag.lstrip("v"), "url": asset["browser_download_url"], "page": rel.get("html_url", ""), "digest": str(asset.get("digest", "")).replace("sha256:", "")}
    a64 = e.get("arm64")
    asset64 = next((a for a in rel.get("assets", []) if a64 and re.search(a64["asset"], a.get("name", ""))), None)

    if asset64:          # (the same release, the build for an ARM server; a release without one still serves every x86 server)
        out["arm64"] = {"url": asset64["browser_download_url"], "digest": str(asset64.get("digest", "")).replace("sha256:", "")}

    return out


def check() -> dict:
    with session() as db:
        nodes = [(s.name, s.role, Node(s.host, s.ssh_user, s.ssh_port)) for s in db.scalars(select(Server).where(Server.enabled.is_(True)))]

    result = {}

    for eng in ENGINES:
        try:
            lt = latest(eng)
            result[eng] = {"title": ENGINES[eng]["title"], "latest": lt["version"], "page": lt["page"], "nodes": []}
        except (httpx.HTTPError, RuntimeError, ValueError) as e:
            result[eng] = {"title": ENGINES[eng]["title"], "error": str(e)[:160], "nodes": []}

    def one(item):
        name, role, node = item

        try:
            raw = run_script(node, "engine_versions", timeout=25)
            return name, role, parse_versions(raw), parse_wg(raw), parse_arch(raw)
        except (SSHError, ValueError):
            return name, role, None, None, ""

    with ThreadPoolExecutor(8) as ex:
        rows5 = list(ex.map(one, nodes))

    rows = [(n, r, v) for n, r, v, _, _ in rows5]
    machines = {n: m for n, _, _, _, m in rows5}
    _STATE["wireguard"] = wg_summary([(n, r, w) for n, r, _, w, _ in rows5])

    for eng, info in result.items():
        for name, role, vers in rows:
            v = None if vers is None else vers.get(eng, "none")
            state = "unreachable" if vers is None else "not installed" if v == "none" else "current" if ("latest" in info and v == info["latest"]) else "outdated" if "latest" in info else "unknown"
            info["nodes"].append({"name": name, "role": role, "version": v, "state": state, "arch": arch_key(machines.get(name, "")) or machines.get(name, "")})

        info["outdated"] = sum(1 for n in info["nodes"] if n["state"] == "outdated")
        info["held_back"] = bool(info.get("latest")) and bad_versions().get(eng) == info.get("latest")      # (this release did not hold on a server and was put back: the automatic update leaves it)
        info["current"] = sum(1 for n in info["nodes"] if n["state"] == "current")
        info["missing"] = sum(1 for n in info["nodes"] if n["state"] == "not installed")      # (the servers that have not got it: About -> Install puts it on them)

    _STATE["result"], _STATE["checked_at"] = result, int(time.time())
    return {"engines": result, "checked_at": _STATE["checked_at"]}


def wg_summary(rows: list) -> dict:
    """Pure: the WireGuard card of the cores box - {"title", "nodes": [{"name", "role", "state", "tool", "module", "apt"}], "installed": n, "missing": n (the servers where the owner can have it installed), "stuck": n (kernel / no apt: by hand)}."""
    nodes = []

    for name, role, w in rows:
        s = wg_state(w)
        nodes.append({"name": name, "role": role, "state": s, **(w or {"tool": False, "module": False, "apt": False})})

    return {"title": "WireGuard tools", "nodes": nodes, "installed": sum(1 for n in nodes if n["state"] == "installed"), "missing": sum(1 for n in nodes if n["state"] == "missing"),
            "stuck": sum(1 for n in nodes if n["state"] in ("kernel", "no apt"))}


def check_start() -> bool:
    """Start the check in the background (it asks every server over SSH: up to half a minute). False when one is already running."""
    with _CHECK_LOCK:
        if _STATE.get("checking"):
            return False

        _STATE["checking"] = True

    def work() -> None:
        try:
            check()
        except Exception:
            log.exception("engine check failed")
        finally:
            _STATE["checking"] = False

    threading.Thread(target=work, name="engines-check", daemon=True).start()
    return True


def last() -> dict:
    return {"engines": _STATE["result"] or {}, "checked_at": _STATE["checked_at"], "job": _STATE["job"], "checking": bool(_STATE.get("checking")), "wireguard": _STATE.get("wireguard"), "wg_job": _STATE.get("wg_job"), "auto": auto_state()}


def _download(engine: str, arch: str = "amd64", tag: str = "") -> tuple[str, bytes]:
    lt = latest(engine, tag) if tag else latest(engine)          # (a tag: that release, not the newest)
    pick = lt if arch == "amd64" else lt.get(arch)

    if not pick:
        raise RuntimeError(f"the release has no linux {arch} build")

    data = httpx.get(pick["url"], timeout=300, follow_redirects=True).content

    if pick["digest"] and hashlib.sha256(data).hexdigest() != pick["digest"]:
        raise RuntimeError("the download does not match the checksum published by the release: nothing was changed")

    if not pick["digest"]:          # an older release publishes no digest: it is used (the size and the archive are still checked), but the log says it was not verified
        log.warning("engine %s %s: the release publishes no sha256 digest - the download could not be verified", engine, lt["version"])

    member = ENGINES[engine]["member"] if arch == "amd64" else ENGINES[engine][arch]["member"]

    if pick["url"].endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            binary = z.read(member)
    elif pick["url"].endswith(".gz") and not pick["url"].endswith(".tar.gz"):
        import gzip

        binary = gzip.decompress(data)
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            m = next((x for x in tf.getmembers() if x.isfile() and Path(x.name).name == member), None)

            if m is None:
                raise RuntimeError("the archive has no " + member)

            binary = tf.extractfile(m).read()

    if len(binary) < 1_000_000:
        raise RuntimeError("the binary is too small to be real")

    return lt["version"], binary


def cache_path(engine: str, arch: str = "amd64", version: str = "") -> Path:
    """Where the panel keeps a core: <data>/../engines/<engine> for x86 (as it always did), <engine>-arm64 beside it for an ARM server; with a version, the copy kept for that release (<engine>-<version>, <engine>-arm64-<version>)."""
    stem = engine if arch == "amd64" else f"{engine}-{arch}"
    return get_settings().data_dir.parent / "engines" / (f"{stem}-{version}" if version else stem)


def _atomic_write(path: Path, data: bytes) -> None:
    """(the next version) A core binary is written to a file of its own and moved into place: a kill or a power loss in the middle of a plain `write_bytes` left a truncated binary that `cache_file` accepted for ever
    (any file over 1 MB counts as cached), and the sha of it was what every install and swap then checked against."""
    part = path.with_name(path.name + ".part")

    with open(part, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())

    os.replace(part, path)


def cache_file(engine: str, arch: str = "amd64") -> Path:
    """The core binary in the panel's cache (<data>/../engines/<engine>, <engine>-arm64 for an ARM server); downloaded and verified when missing."""
    if engine not in ENGINES:
        raise ValueError("unknown engine")

    f = cache_path(engine, arch)
    f.parent.mkdir(parents=True, exist_ok=True)

    if f.exists() and f.stat().st_size > 1_000_000:
        return f

    version, binary = _download(engine) if arch == "amd64" else _download(engine, arch)          # (x86 stays the one-argument call it always was)
    _atomic_write(f, binary)
    f.chmod(0o755)
    _atomic_write(cache_path(engine, arch, version), binary)
    log.info("cached %s %s %s (%d bytes)", engine, arch, version, len(binary))
    return f


def prefetch() -> dict:
    """Put every core the panel's cache lacks into it (verified downloads), so that a server added later gets them at once - also an Iran server that has no internet (the panel copies the binary over SSH).
    A core that cannot be downloaded now (GitHub is not reachable from here) is tried again at the next round; {engine: "cached" | "downloaded" | "failed: why"}."""
    out = {}
    cache = get_settings().data_dir.parent / "engines"

    for name in ENGINES:
        had = (cache / name).exists()

        try:
            cache_file(name)
            out[name] = "cached" if had else "downloaded"
        except (httpx.HTTPError, RuntimeError, ValueError, OSError) as e:
            out[name] = "failed: " + str(e)[:120]
            log.info("engine cache: %s not downloaded now (%s)", name, str(e)[:120])

    return out


def parse_writers(probe: str) -> int:
    """Pure (1.69.263): how many processes the answer of `engine_sha` says hold the core open for writing (`WRITERS=2`); 0 when it says nothing (an older answer)."""
    m = re.search(r"WRITERS=(\d+)", probe or "")
    return int(m.group(1)) if m else 0


def _copy_to_node(node: Node, engine: str, f: Path, bin_path: str = "") -> None:
    """Copy the core `f` (the panel's cache) next to its place on the server (`<bin>.nikatel.new`) with scp: nothing runs from it yet. The Xray gateway keeps its binary in a directory of its own, made first. RuntimeError with
    the sentence when the copy fails. (The Update button used to send the binary as base64 through the `put_file` action: its path and size rules refuse a core - on 2026-10-25 an update of Xray failed on all 29 servers at once.)"""
    e = ENGINES[engine]

    if e["bin"].startswith("/opt/nikatel-xgw/"):
        run_action(node, "xgw_mkdir", timeout=30)

    try:
        run_action(node, "engine_prep", {"FILE": f"{bin_path or e['bin']}.nikatel.new"}, timeout=30)          # (1.69.263: the old temp file goes, the copy makes a NEW file - a stalled old copy that holds the old one open cannot make the core busy)
    except SSHError:
        pass                                                                  # (the copy below says so when the server cannot be reached)

    try:
        copy_file(node, f, f"{bin_path or e['bin']}.nikatel.new", timeout=300)          # (1.69.260: through a jump server when the direct copy stalls)
    except SSHError as err:
        raise RuntimeError(f"could not copy {e['title']} to {node.host}: " + str(err)[:120]) from err


def ensure_on_node(node: Node, engine: str, say=None, only_missing: bool = False, force: bool = False) -> bool:
    """The node runs the same build of the core as the panel's cache. Returns True when it was (re)installed. With `only_missing` a core that is there is left exactly as it is (another build may be what
    the tunnels of that server run - a server added to the panel often has tunnels already): it is put there only when it is not."""
    e = ENGINES[engine]
    probe = run_script(node, "engine_sha", {"BIN": e["bin"]}, timeout=30)

    if only_missing and "SHA=none" not in probe:
        return False

    machine = parse_arch(probe)
    arch = arch_key(machine) if machine else "amd64"          # (an answer without the machine is an x86 server, as before)

    if not arch:
        raise RuntimeError(f"{e['title']} cannot be put on {node.host}: architecture {machine} is not supported (x86_64 and aarch64 only)")

    f = cache_file(engine) if arch == "amd64" else cache_file(engine, arch)          # (an ARM server gets the ARM build of the same release: a binary of the wrong machine would never start)
    sha = hashlib.sha256(f.read_bytes()).hexdigest()

    held = parse_writers(probe)

    if f"SHA={sha}" in probe and not held and not force:
        return False

    if held and say:
        say(f"{e['title']} on {node.host} is the right build but {held} old copy(ies) still hold its file open for writing (it cannot start: 'Text file busy'): it is put there again as a new file")

    _copy_to_node(node, engine, f)
    out = run_action(node, "engine_swap", {"BIN": e["bin"], "SHA": sha, "UNITS": "nikatel-none.service", "WATCH": "0"}, timeout=120)

    if "SWAPPED" not in out:
        raise RuntimeError(f"{e['title']} did not install on {node.host}: {out.strip()[-120:]}")

    if say:
        say(f"{e['title']} installed on {node.host}")

    return True


def pin_file(engine: str, arch: str, version: str) -> Path:
    """(1.69.302) The release `version` of a core in the panel's cache (<engine>-<version>, <engine>-arm64-<version>); downloaded from that release and verified when it is not there yet."""
    f = cache_path(engine, arch, version)

    if f.exists() and f.stat().st_size > 1_000_000:
        return f

    got, binary = _download(engine, arch, version)

    if got != version:
        raise RuntimeError(f"the release {version} of {ENGINES[engine]['title']} was asked for, {got} came")

    f.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(f, binary)
    log.info("cached %s %s %s (%d bytes)", engine, arch, version, len(binary))
    return f


def ensure_pinned_on_node(node: Node, engine: str, pin: dict, say=None) -> bool:
    """(1.69.302) The older release of the pin is on the server next to the newest one (`pin["bin"]`; nothing runs from it yet, no unit is restarted). True when it was put there."""
    probe = run_script(node, "engine_sha", {"BIN": pin["bin"]}, timeout=60)
    machine = parse_arch(probe)
    arch = arch_key(machine) if machine else "amd64"

    if not arch:
        raise RuntimeError(f"{ENGINES[engine]['title']} cannot be put on {node.host}: architecture {machine} is not supported (x86_64 and aarch64 only)")

    f = pin_file(engine, arch, pin["version"])
    sha = hashlib.sha256(f.read_bytes()).hexdigest()

    if f"SHA={sha}" in probe and not parse_writers(probe):
        return False

    _copy_to_node(node, engine, f, pin["bin"])
    out = run_action(node, "engine_swap", {"BIN": pin["bin"], "SHA": sha, "UNITS": "nikatel-none.service", "WATCH": "0"}, timeout=120)

    if "SWAPPED" not in out:
        raise RuntimeError(f"{ENGINES[engine]['title']} {pin['version']} did not install on {node.host}: {out.strip()[-120:]}")

    if say:
        say(f"{ENGINES[engine]['title']} {pin['version']} installed on {node.host}")

    return True


def force_install(node: Node, engine: str, say=None) -> bool:
    """(1.69.263) Put the core on this server again, as a NEW file, even when it is the same build (the file that is there is held open for writing and cannot start)."""
    return ensure_on_node(node, engine, say=say, force=True)


def install_on(server_id: int, names=None, step=None) -> dict:
    """Put the tunnel cores on ONE server from the panel's cache (a core the cache lacks is downloaded and verified first): {engine: "installed" | "present" | "failed: why"}.
    Only the cores that are NOT there are put: one that is there stays as it is (Update, in Settings → About, is the way to change a build). A core that fails does not stop the next one.
    `step(title, i, n)` is told before each core (the row of the server shows it)."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only")

    with session() as db:
        s = db.get(Server, server_id)

        if s is None:
            raise ValueError("server not found")

        node = Node(s.host, s.ssh_user, s.ssh_port)

    todo = [n for n in (names or ENGINES) if n in ENGINES]
    out: dict = {}

    for i, name in enumerate(todo, 1):
        if step:
            step(ENGINES[name]["title"], i, len(todo))

        try:
            out[name] = "installed" if ensure_on_node(node, name, only_missing=True) else "present"
        except (SSHError, RuntimeError, ValueError, OSError, httpx.HTTPError, subprocess.SubprocessError) as e:
            out[name] = "failed: " + str(e)[:120]

    return out


_SWAP_LOCK = threading.Lock()


def least_used_first(rows: list) -> list:
    """rows = [(server id, name, Node)] -> the same, the quietest first: the traffic each server carries now (its newest sample, rx + tx in Mbit/s); a server with no sample goes after those that have one."""
    use: dict[int, float] = {}

    with session() as db:
        for sid, _name, _node in rows:
            r = db.execute(select(ServerSample.rx_mbps, ServerSample.tx_mbps).where(ServerSample.server_id == sid).order_by(ServerSample.ts.desc()).limit(1)).first()

            if r is not None:
                use[sid] = float(r[0] or 0) + float(r[1] or 0)

    return sorted(rows, key=lambda r: (r[0] not in use, use.get(r[0], 0.0), r[1]))


def swap_one(job: dict, engine: str, sid: int, name: str, node: Node, sha: str, version: str) -> dict:
    """Swap the core on ONE server, then look at what it did: its units must be active and stay so (WATCH seconds), and the tunnels of this core on the server that were up must be up again. When anything is
    wrong the build that was there is put back at once, the release is remembered as bad (the automatic update does not try it again), the update stops there (`job["halt"]`) and the other servers are not touched."""
    e = ENGINES[engine]
    before = tunnel_states(engine, sid)

    try:
        out = run_action(node, "engine_swap", {"BIN": e["bin"], "SHA": sha, "UNITS": e["units"], "WATCH": str(WATCH)}, timeout=120 + WATCH)
    except (SSHError, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as err:
        return {"name": name, "state": "failed", "detail": str(err)[:140]}

    if "SWAPPED" not in out:
        return {"name": name, "state": "failed", "detail": out.strip()[-120:]}

    bad = swap_unhealthy(out)
    why = ""

    if bad:
        why = f"{', '.join(bad)} on {name} " + ("kept restarting" if "UNSTABLE:" in out else "did not come back after its restart")
    else:
        lost = tunnels_after(engine, sid, before)

        if lost:
            why = f"{len(lost)} tunnel{'s' if len(lost) != 1 else ''} on {name} that {'were' if len(lost) != 1 else 'was'} up {'are' if len(lost) != 1 else 'is'} not up after the update{lost_names(lost)}"

    if not why:
        return {"name": name, "state": "ok", "detail": out.strip()[-120:]}

    _ok, said = rollback(node, engine)
    job["halt"] = f"{why}: {said}. The update stopped there, the other servers were not touched"

    if version:
        mark_bad(engine, version)

    with session() as db:
        emit(db, "warn", "engines", f"{e['title']} {version or ''}: {why} - {said}. It will not be tried again by itself.".replace("  ", " "), engine)

    return {"name": name, "state": "failed", "detail": job["halt"][:200]}


def swap_unhealthy(out: str) -> list[str]:
    """Pure: the units that did NOT come back after the restart of a swap (the line `NOT_ACTIVE: unit unit` of the `engine_swap` action), or came back and then restarted again by themselves while they were
    watched (`UNSTABLE: unit unit`); [] when all held or nothing was restarted."""
    bad: list[str] = []

    for line in str(out).splitlines():
        if line.startswith(("NOT_ACTIVE:", "UNSTABLE:")):
            bad += [u for u in line.split(":", 1)[1].split() if u not in bad]

    return bad


# ------------------------------------------------------------------ what a swap did to the tunnels, and the way back
def tunnel_states(engine: str, server_id: int) -> dict[int, str]:
    """{tunnel id: state} of the tunnels that run this core and end on this server (read from the panel's own record)."""
    with session() as db:
        return {t.id: t.state for t in db.scalars(select(Tunnel).where(Tunnel.type == engine, (Tunnel.iran_server_id == server_id) | (Tunnel.foreign_server_id == server_id)))}


def tunnels_not_back(before: dict[int, str], after: dict[int, str]) -> list[int]:
    """Pure: the tunnels that were up before the swap and are not up now."""
    return sorted(t for t, st in before.items() if st == "up" and after.get(t) != "up")


def tunnels_after(engine: str, server_id: int, before: dict[int, str], wait: float = TUNNEL_WAIT) -> list[int]:
    """Look at the tunnels of this core on this server again (the panel's own check of each) until every one that was up is up, or `wait` seconds are over: the ones that are not."""
    if not any(st == "up" for st in before.values()):
        return []

    from . import tunnels  # (late: tunnels imports a great deal)

    end, bad = time.time() + wait, list(before)

    while True:
        for tid in [t for t in before if before[t] == "up"]:
            try:
                tunnels.check_tunnel(tid, quick=True)
            except Exception:                                  # a check that fails is a tunnel that is not shown up
                log.exception("check of tunnel %s after a core swap", tid)

        bad = tunnels_not_back(before, tunnel_states(engine, server_id))

        if not bad or time.time() >= end:
            return bad

        time.sleep(5)


def lost_names(ids: list[int]) -> str:
    """(1.69.415) Which tunnels did not come back after a swap, and the state each has: " (name is degraded: its error)". The night of 2026-12-27 said only "1 tunnel on a server", and nothing kept which or why."""
    with session() as db:
        rows = [(t.name, t.state, str(t.last_error or "")[:60]) for t in db.scalars(select(Tunnel).where(Tunnel.id.in_(ids)))]

    return (" (" + ", ".join(f"{n} is {st}" + (f": {err}" if err else "") for n, st, err in rows[:3]) + ")") if rows else ""


# ------------------------------------------------------------------ after an update the Doctor tests the transports of the core (the owner, 2026-12-28: "always, after a full update, the protocols are tested by the Doctor")
AFTER_WORKERS = 4                     # Iran servers tested at once (the tunnels of one server one after the other)
AFTER_SPEED_MAX = 12                  # speed tests at the most: one tunnel of each transport (a speed test moves up to 120 MB)


def after_plan(rows: list[tuple[int, str, bool]]) -> list[int]:
    """Pure: rows = [(tunnel id, transport, it has a test door)] -> the tunnels whose SPEED is measured: the first tunnel with a door of each transport, AFTER_SPEED_MAX at the most."""
    seen: dict[str, int] = {}

    for tid, kind, door in rows:
        if door and kind not in seen:
            seen[kind] = tid

    return list(seen.values())[:AFTER_SPEED_MAX]


def after_verdict(state: str, q: dict | None, err: str) -> str:
    """Pure: "" when a tunnel passed its test after an update, or what is wrong. A tunnel that cannot be measured (no link of its own, no test door) passes when the panel's own check shows it up."""
    if state != "up":
        return f"it is {state or 'unknown'} after the update"

    if q is None:
        return "" if ("no GRE link" in err or "test door" in err) else (err[:80] or "the test gave no answer")

    loss = q.get("loss_pct")

    if q.get("latency_ms") is None or (loss is not None and loss >= 100):
        return "no packet passes through it"

    return ""


def after_text(title: str, version: str, res: dict) -> str:
    """Pure: the one line of the log."""
    kinds = ", ".join(f"{k} {v[0]}/{v[1]}" for k, v in sorted(res["kinds"].items()))
    speed = "; ".join(f"{k} ↓{v['down']:.0f} ↑{v['up']:.0f}" for k, v in sorted(res["speed"].items()) if v.get("down") is not None and v.get("up") is not None)
    head = f"{title} {version}: the Doctor tested {res['n']} tunnel{'s' if res['n'] != 1 else ''} of {len(res['kinds'])} type{'s' if len(res['kinds']) != 1 else ''} after the update"

    if res["bad"]:
        return (head + f" - {len(res['bad'])} did not pass: " + "; ".join(f"{b['name']} ({b['kind']}): {b['why']}" for b in res["bad"][:4]) + (f" and {len(res['bad']) - 4} more" if len(res["bad"]) > 4 else "")
                + f". Passed by type: {kinds}.")

    return head + f": all of them carry data ({kinds})." + (f" Speed in Mb/s: {speed}." if speed else "")


def run_tests_after(engine: str, version: str = "") -> dict | None:
    """(1.69.415) Every tunnel of this core that is switched on (a standby: only its state): the panel's own full check, then its latency, jitter and loss through the tunnel (no data is moved); then the speed of ONE tunnel of each transport
    (counted in the volume of the Doctor's tests as "after-update", and left out when the day's budget is used). Nothing is changed by it: a tunnel that did not pass is said in the log, and the Doctor's usual
    repair takes it from there. None when the core runs no tunnel."""
    from . import testbudget, tunnel_test, tunnels  # (late: they import a great deal)

    with session() as db:
        rows = [(t.id, t.name, str(t.transport or t.type or ""), bool((t.record or {}).get("test_port") and (t.secrets or {}).get("test_key")), t.iran_server_id)
                for t in db.scalars(select(Tunnel).where(Tunnel.type == engine, Tunnel.enabled.is_(True)).order_by(Tunnel.name))]

        spare = [(t.id, t.name, str(t.transport or t.type or "")) for t in db.scalars(select(Tunnel).where(Tunnel.type == engine, Tunnel.enabled.is_(False)).order_by(Tunnel.name))
                 if (t.record or {}).get("standby_of")]          # (the standbys: never measured by anything but the standby job - here only the state that job keeps is read)

    if not (rows or spare) or get_settings().read_only:
        return None

    def one(tid: int) -> tuple[dict | None, str]:
        try:
            tunnels.check_tunnel(tid)
        except Exception:                                  # a check that fails is a tunnel that is not shown up
            log.exception("check of tunnel %s after an update", tid)

        try:
            return tunnel_test.quality(tid, speed=False), ""
        except (ValueError, RuntimeError, SSHError) as err:
            return None, str(err)

    def lane(ids: list[int]) -> list[tuple[int, tuple[dict | None, str]]]:
        return [(tid, one(tid)) for tid in ids]

    got: dict[int, tuple[dict | None, str]] = {}

    with ThreadPoolExecutor(AFTER_WORKERS) as ex:
        for part in ex.map(lane, tunnel_test.lanes_by_server([(r[0], r[4]) for r in rows])):
            got.update(part)

    with session() as db:
        states = {t.id: t.state for t in db.scalars(select(Tunnel).where(Tunnel.id.in_([r[0] for r in rows] + [s[0] for s in spare])))}

    res: dict = {"engine": engine, "version": version, "at": int(time.time()), "n": len(rows), "bad": [], "kinds": {}, "speed": {}}

    for tid, name, kind, _door, _sid in rows:
        why = after_verdict(states.get(tid, ""), *got.get(tid, (None, "not tested")))
        k = res["kinds"].setdefault(kind, [0, 0])
        k[1] += 1

        if why:
            res["bad"].append({"name": name, "kind": kind, "why": why})
        else:
            k[0] += 1

    for tid, name, kind in spare:
        why = after_verdict(states.get(tid, ""), None, "no GRE link")
        k = res["kinds"].setdefault(kind, [0, 0])
        k[1] += 1
        res["n"] += 1

        if why:
            res["bad"].append({"name": name, "kind": kind, "why": "the standby: " + why})
        else:
            k[0] += 1

    failed = {b["name"] for b in res["bad"]}

    with testbudget.purpose("after-update"):
        for tid in after_plan([(r[0], r[2], r[3]) for r in rows if r[1] not in failed]):
            if not testbudget.allow("urgent"):
                break

            name, kind = next((r[1], r[2]) for r in rows if r[0] == tid)

            try:
                q = tunnel_test.quality(tid, speed=True)
                res["speed"][kind] = {"name": name, "down": q.get("down_mbps"), "up": q.get("up_mbps")}
            except (ValueError, RuntimeError, SSHError) as err:
                res["speed"][kind] = {"name": name, "error": str(err)[:80]}

    res["text"] = after_text(ENGINES[engine]["title"], version, res)[:900]
    tested = dict(cfg.get("engines").get("tested") or {})
    tested[engine] = {k: res[k] for k in ("version", "at", "n", "text")} | {"bad": len(res["bad"])}
    cfg.put("engines", {"tested": tested})

    with session() as db:
        emit(db, "warn" if res["bad"] else "ok", "engines", res["text"], engine)

    return res


def bad_versions() -> dict:
    return dict(cfg.get("engines").get("bad") or {})


def mark_bad(engine: str, version: str) -> None:
    """A version that did not hold on a server is remembered: the automatic update does not try it again (a newer release is tried; the Update button still can)."""
    bad = bad_versions()
    bad[engine] = version
    cfg.put("engines", {"bad": bad})


def rollback(node: Node, engine: str, say=None) -> tuple[bool, str]:
    """Put the build back that the swap kept, restart its units and see them active: (it worked, the sentence)."""
    e = ENGINES[engine]

    try:
        out = run_action(node, "engine_rollback", {"BIN": e["bin"], "UNITS": e["units"]}, timeout=120)
    except (SSHError, ValueError) as err:
        return False, f"the old build could not be put back: {str(err)[:100]}"

    if "NO_PREV" in out:
        return False, "no old build was kept on this server"

    if "ROLLED_BACK" not in out:
        return False, "the old build could not be put back: " + out.strip()[-100:]

    if swap_unhealthy(out):
        return False, f"the old build is back but {', '.join(swap_unhealthy(out))} is not active"

    if say:
        say(f"{e['title']}: the old build is back on {node.host}")

    return True, "the old build is back and its units are active"


def update(engine: str, only_missing: bool = False) -> dict:
    """Download, verify, copy to every server that runs this core and is outdated and restart its units - or, with `only_missing`, copy it to the servers that have not got it (nothing is restarted: no
    unit uses it yet). Synchronous; takes minutes. The copies go four at a time, the swaps (which restart the units that RUN the core) one server at a time, and the first unit that does not come back
    active after its restart stops the update there (`job["halt"]`): the other servers are not touched."""
    if engine not in ENGINES:
        raise ValueError("unknown engine")

    if get_settings().read_only:
        raise ValueError("the panel is read-only")

    if _STATE["job"] and not _STATE["job"].get("done"):
        raise RuntimeError("an update is already running")

    job: dict = {"engine": engine, "started": int(time.time()), "items": [], "done": False, "version": "", "kind": "install" if only_missing else "update"}
    _STATE["job"] = job

    try:
        if only_missing:
            cache_file(engine)                                          # (the panel's own build - downloaded and verified when it has none; the servers that have not got the core get THAT one)
            binary, sha, version = b"", "", ""
        else:
            version, binary = _download(engine)
            sha = hashlib.sha256(binary).hexdigest()
            cache = get_settings().data_dir.parent / "engines" / f"{engine}-{version}"
            cache.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(cache, binary)
            cache.chmod(0o755)
            newest = cache.parent / engine                              # (the cache of the panel follows the update: a tunnel built later must not put the older build back on a server)
            _atomic_write(newest, binary)
            newest.chmod(0o755)

        job["version"] = version
        info = (_STATE["result"] or {}).get(engine) or check()["engines"][engine]
        want = [n for n in info["nodes"] if n["state"] == ("not installed" if only_missing else "outdated")]
        targets = [n["name"] for n in want]
        arch_of = {n["name"]: ("amd64" if not n.get("arch") else arch_key(n["arch"])) for n in want}          # (a row without the machine is an x86 server, as before; "" = a machine no core is built for)
        files: dict[str, tuple[Path, str]] = {} if only_missing else {"amd64": (newest, sha)}
        files_err: dict[str, str] = {}

        others = [] if only_missing else sorted({a for a in arch_of.values() if a not in ("", "amd64")})

        for a in others:          # (the ARM build of the same release, only when a server that needs it is among the targets; when it cannot be had the x86 servers are still updated)
            try:
                v64, bin64 = _download(engine, a)
                _atomic_write(cache_path(engine, a, v64), bin64)
                newest64 = cache_path(engine, a)
                _atomic_write(newest64, bin64)
                newest64.chmod(0o755)
                files[a] = (newest64, hashlib.sha256(bin64).hexdigest())
            except (httpx.HTTPError, RuntimeError, ValueError, OSError) as err:
                files_err[a] = str(err)[:140]

        with session() as db:
            nodes = [(s.id, s.name, Node(s.host, s.ssh_user, s.ssh_port)) for s in db.scalars(select(Server).where(Server.name.in_(targets)))]

        nodes = least_used_first(nodes)                                  # (the quietest server first: the first swap is the one that costs the fewest users a restart, and it is the trial of the new build)

        def copy_one(item):
            _sid, name, node = item

            try:
                a = arch_of.get(name, "amd64")

                if only_missing:
                    ensure_on_node(node, engine, only_missing=True)
                elif a not in files:
                    raise RuntimeError(files_err.get(a) or f"architecture {a or 'unknown'} is not supported (x86_64 and aarch64 only)")
                else:
                    _copy_to_node(node, engine, files[a][0])             # (the slow part, four servers at a time: only a file next to the binary - nothing runs from it yet; the build of the machine the server is)

                return name, ""
            except (SSHError, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as e:
                return name, str(e)[:140]

        with ThreadPoolExecutor(4) as ex:
            copied = dict(ex.map(copy_one, nodes))

        items: list[dict] = []
        job["items"] = items                                             # (filled as the servers are done: the card shows it while it runs)

        for sid, name, node in nodes:
            if copied.get(name):
                items.append({"name": name, "state": "failed", "detail": copied[name]})
            elif only_missing:
                items.append({"name": name, "state": "ok", "detail": "installed"})
            elif job.get("halt"):
                items.append({"name": name, "state": "failed", "detail": "not tried: " + job["halt"]})
            else:
                with _SWAP_LOCK:                                         # (the swap restarts the units that run the core: ONE server at a time, so that what stands behind them is never all down at once)
                    items.append(swap_one(job, engine, sid, name, node, files[arch_of.get(name, "amd64")][1], version))

        done = sum(1 for i in job["items"] if i["state"] == "ok")

        with session() as db:
            emit(db, "info", "engines", f"{ENGINES[engine]['title']}: put on {done} of {len(targets)} servers." if only_missing else f"{ENGINES[engine]['title']} {version}: {done} of {len(targets)} servers updated.", engine)

        if not only_missing and done and not job.get("halt"):          # (1.69.415) an update that went through ends with the Doctor's test of every transport of the core
            job["testing"] = True

            try:
                job["tests"] = run_tests_after(engine, version)
            except Exception:                                  # the test is a look: it never turns an update that went through into a failed one
                log.exception("the test after the update of %s", engine)
            finally:
                job["testing"] = False
    except (httpx.HTTPError, RuntimeError, ValueError, OSError) as e:
        job["error"] = str(e)[:200]
    finally:
        job["done"] = True
        job["finished"] = int(time.time())

    return job

# ------------------------------------------------------------------ the Doctor keeps the cores up to date (the owner, 2026-10-31: "the Tunnel Doctor must always keep these up to date - and when it sees a problem after an update, it
# must have the old version backed up and go back to it")
# (the owner, 2026-11-04: "always safe-update by yourself, we must never need to press update - so remove the buttons": the nightly run is ALWAYS on; the only thing left is `paused`, an API-only stop for a bad release - POST /api/engines/auto)
def auto_state() -> dict:
    s = cfg.get("engines")
    return {"paused": bool(s.get("paused")), "hour": int(s.get("hour") or 0), "bad": s.get("bad") or {}, "last": s.get("last") or {}, "tested": s.get("tested") or {}}


def _local(now: float | None = None) -> time.struct_time:
    """The panel's local time for the daily hour: UTC plus the offset of the daily report (Tehran by default)."""
    off = int(cfg.get("report").get("tz_offset_minutes") or 0)
    return time.gmtime((now if now is not None else time.time()) + off * 60)


def auto_due(now: float | None = None) -> bool:
    """Pure-ish: is it time? It is not paused, it is the hour, and today's run has not been made."""
    s = cfg.get("engines")

    if s.get("paused"):
        return False

    t = _local(now)
    return t.tm_hour == int(s.get("hour") or 0) and (s.get("last") or {}).get("day") != time.strftime("%Y-%m-%d", t)


def not_updated(items: list) -> str:
    """(1.69.363) Pure: the servers of an update job that did not get the new build, with the reason each gave: "srv1 (ssh: timed out), srv2 (...)"; "" when every one did. The night of 2026-12-20 said «20 of 28 ... stopped - »
    and nothing else: eight servers had not answered, and nothing told which."""
    bad = [i for i in items if i.get("state") != "ok"]
    out = ", ".join(f"{i.get('name', '?')} ({str(i.get('detail') or i.get('state') or '')[:50]})" for i in bad[:5])
    return ("not updated: " + out + (f" and {len(bad) - 5} more" if len(bad) > 5 else "")) if bad else ""


def auto_part(r: dict) -> str:
    """(1.69.363) Pure: one core's part of the line the nightly run writes: how many servers were updated, and either which were not or why it stopped."""
    if r.get("ok") and r.get("n") is not None:
        return f"{r['n']} of {r['of']} servers"

    if r.get("n") is not None and not r.get("stopped") and r.get("text"):
        return f"{r['n']} of {r['of']} servers, " + r["text"]

    return "stopped - " + str(r.get("text") or "")


def auto_run(now: float | None = None) -> dict | None:
    """Once a day at the chosen hour, unless it is paused: look at every server, and for each core that is behind (and whose newest release has not already been put back) run the same update as the button -
    one server at a time, the quietest first, the old build put back when a new one does not hold. It stops at the first core that fails. Returns what it did (None when it was not the time)."""
    from . import autopilot

    if get_settings().read_only or autopilot.quiet_now() or not auto_due(now):          # (1.69.230: no core is updated and no service restarted while a failover runs: the night run waits for a calm minute)
        return None

    if _STATE["job"] and not _STATE["job"].get("done"):
        return None

    day = time.strftime("%Y-%m-%d", _local(now))
    cfg.put("engines", {"last": {"day": day, "at": int(time.time()), "text": "looking at the servers", "ran": []}})          # (marked first: a run cut short by a restart is not started over the same night)
    ran: list[dict] = []

    try:
        info = check()["engines"]

        for eng in ENGINES:
            e = info.get(eng) or {}

            if not e.get("outdated") or e.get("held_back") or "latest" not in e:
                continue

            try:
                job = update(eng)
            except (RuntimeError, ValueError) as err:
                ran.append({"engine": eng, "version": e["latest"], "ok": False, "text": str(err)[:140]})
                break

            ok_n = sum(1 for i in job.get("items", []) if i["state"] == "ok")
            stopped = bool(job.get("halt") or job.get("error"))
            ran.append({"engine": eng, "version": e["latest"], "ok": not stopped and ok_n == len(job.get("items", [])), "n": ok_n, "of": len(job.get("items", [])), "stopped": stopped,
                        "text": str(job.get("halt") or job.get("error") or not_updated(job.get("items", [])))[:200]})

            if job.get("halt") or job.get("error"):
                break
    except (httpx.HTTPError, RuntimeError, ValueError, OSError) as err:
        ran.append({"engine": "", "version": "", "ok": False, "text": str(err)[:140]})

    text = ", ".join(f"{ENGINES[r['engine']]['title']} {r['version']}: " + auto_part(r) for r in ran if r["engine"]) or "nothing was behind"
    result = {"day": day, "at": int(time.time()), "text": text[:400], "ran": ran}
    cfg.put("engines", {"last": result})

    with session() as db:
        emit(db, "warn" if any(not r["ok"] for r in ran) else "info", "engines", "Automatic update of the tunnel cores: " + text[:300], "auto")

    return result


# ------------------------------------------------------------------ WireGuard tools (the owner presses the button: the only way the panel puts a package on a server, apt only)
def wg_install_result(out: str) -> tuple[bool, str]:
    """Pure: (done, sentence) from the answer of the `wg_install` action: "WG_OK present" / "WG_OK installed (...)" or "WG_FAIL why" - an answer that is neither is a failure that says so."""
    text = str(out)

    if "WG_OK" in text:
        return True, "already there" if "WG_OK present" in text else "installed"

    m = text.split("WG_FAIL", 1)

    return False, (m[1].strip()[:240] if len(m) > 1 and m[1].strip() else "no answer from the server (is it on?)")


def install_wireguard_on(server_id: int) -> str:
    """Put wireguard-tools on ONE server with apt (the action `wg_install`: apt only, nothing is copied from another machine) and check that its kernel can load the module. Returns "installed" or "already there";
    RuntimeError with the sentence that says what to do when it cannot (no apt, apt fails, the kernel has no module). What the Doctor remembers as "not tested: tools missing" for this server is forgotten, so
    the next survey tests WireGuard at once."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only")

    with session() as db:
        s = db.get(Server, server_id)

        if s is None:
            raise ValueError("server not found")

        node, name = Node(s.host, s.ssh_user, s.ssh_port), s.name

    ok, why = wg_install_result(run_action(node, "wg_install", timeout=330))

    if not ok:
        raise RuntimeError(f"{name}: {why}")

    from . import knowledge

    knowledge.forget_tool_skips(server_id)
    return why


def install_wireguard(server_ids: list[int] | None = None, _started: bool = False) -> dict:
    """The owner's button: wireguard-tools on every server that lacks it (or on `server_ids`), four at a time. {"started", "items": [{"name", "state": "ok" | "failed", "detail"}], "done"}. Runs in the thread of the caller;
    refused while another install runs."""
    if not _started and _STATE["wg_job"] and not _STATE["wg_job"].get("done"):
        raise RuntimeError("an install is already running")

    job: dict = {"started": int(time.time()), "items": [], "done": False}
    _STATE["wg_job"] = job

    try:
        with session() as db:
            rows = [(s.id, s.name) for s in db.scalars(select(Server).where(Server.enabled.is_(True)))
                    if server_ids is None or s.id in server_ids]

        def one(item):
            sid, name = item

            try:
                return {"name": name, "state": "ok", "detail": install_wireguard_on(sid)}
            except (SSHError, ValueError, RuntimeError, OSError) as e:
                return {"name": name, "state": "failed", "detail": str(e)[:240]}

        with ThreadPoolExecutor(4) as ex:
            job["items"] = list(ex.map(one, rows))

        done = sum(1 for i in job["items"] if i["state"] == "ok")

        with session() as db:
            emit(db, "info" if done == len(rows) else "warn", "engines", f"WireGuard tools: ready on {done} of {len(rows)} servers.", "wireguard")
    except (ValueError, RuntimeError, OSError) as e:
        job["error"] = str(e)[:200]
    finally:
        job["done"] = True
        job["finished"] = int(time.time())

    return job


def install_wireguard_start(server_ids: list[int] | None = None) -> bool:
    """`install_wireguard` in the background (apt can take minutes); False when one is running."""
    if get_settings().read_only:
        raise ValueError("the panel is read-only")

    j = _STATE["wg_job"]

    if j and not j.get("done"):
        return False

    def work() -> None:
        try:
            install_wireguard(server_ids, _started=True)
        except Exception:
            log.exception("wireguard install failed")

    _STATE["wg_job"] = {"started": int(time.time()), "items": [], "done": False}       # (the page sees it at once)
    threading.Thread(target=work, name="wg-install", daemon=True).start()
    return True