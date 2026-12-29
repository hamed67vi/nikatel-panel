"""Telegram, alert rules, maintenance windows, daily report, backups."""
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..auth import current_user
from ..db import session
from ..models import Maintenance
from ..services import backup, report
from ..services import settings as st
from ..services import telegram as tg_state
from ..services.telegram import send_text, valid_chat, valid_token
from ..ssh import SSHError

router = APIRouter(tags=["alerts"], dependencies=[Depends(current_user)])


# ---- telegram
class TelegramIn(BaseModel):
    enabled: bool = False
    token: str = ""          # empty keeps the stored one
    chat_id: str = ""
    quiet: bool | None = None          # (1.69.429) only what needs the owner, short and in Persian; left out = keep the stored one
    thread_id: int | None = Field(None, ge=0, le=2**31 - 1)          # the topic of the group the alerts and reports go to: 0 = the main page; left out = keep the stored one (a screen that does not know the field must not wipe it)


@router.get("/settings/telegram")
def telegram_get():
    """The Telegram bot and chat the alerts go to (the token is masked), and `state`: what Telegram answered the last time - delivered, refused (why, since when, how many times in a row) or nothing sent yet."""
    return {"ok": True, **st.public("telegram"), "state": tg_state.state()}


@router.put("/settings/telegram")
def telegram_put(body: TelegramIn):
    """Save the Telegram bot token, chat id and (optional) topic id of the group (the token's shape is checked)."""
    if body.token and not valid_token(body.token):
        raise HTTPException(400, "this does not look like a bot token (digits:letters, from @BotFather)")

    if body.chat_id and not valid_chat(body.chat_id):
        raise HTTPException(400, "the chat id is a number (negative for groups/channels) or @channelname")

    old = st.get("telegram")
    thread = int(old.get("thread_id") or 0) if body.thread_id is None else body.thread_id
    st.put("telegram", {"enabled": body.enabled, "token": body.token, "chat_id": body.chat_id, "thread_id": thread, **({} if body.quiet is None else {"quiet": bool(body.quiet)})})

    if (body.token and body.token != old.get("token")) or body.chat_id != old.get("chat_id") or thread != int(old.get("thread_id") or 0):          # (another bot, chat or topic: what the old ones were answered says nothing about these)
        tg_state.forget()

    return {"ok": True, **st.public("telegram"), "state": tg_state.state()}


@router.post("/settings/telegram/test")
def telegram_test():
    """Send a test message to the chat."""
    ok, why = send_text("✅ Nikatel panel: Telegram works.", require_enabled=False)

    if not ok:
        raise HTTPException(400 if "not configured" in why else 502, why)          # (nothing is set up yet: the operator's to do, not a failure of Telegram)

    return {"ok": True}


# ---- alert rules
class RulesIn(BaseModel):
    down_seconds: int = Field(10, ge=0, le=3600)          # bad (as its checker confirmed it) for at least this long before DOWN
    up_seconds: int = Field(15, ge=0, le=3600)            # good for at least this long before UP
    remind_hours: int = Field(0, ge=0, le=168)            # 0 = never remind
    flap_max: int = Field(3, ge=0, le=50)                 # outages per hour before FLAPPING + quiet; 0 = off
    flap_quiet_hours: int = Field(6, ge=1, le=168)


@router.get("/settings/alerts")
def alerts_get():
    """The alert rules: seconds down before DOWN, seconds good before UP, reminders, the flapping guard, mutes."""
    return {"ok": True, **st.get("alerts")}


@router.put("/settings/alerts")
def alerts_put(body: RulesIn):
    """Save the alert rules."""
    return {"ok": True, **st.put("alerts", body.model_dump())}


_MUTE_LOCK = threading.Lock()
MAX_MUTES = 500


@router.post("/settings/alerts/mute")
def mute(ref: str = Query(min_length=1, max_length=120), muted: bool = True):
    """Mute or unmute one tunnel, server or config."""
    with _MUTE_LOCK:          # (the list is read, changed and written back: two clicks at one moment - or a script - must not lose each other's name)
        conf = st.get("alerts")
        m = set(conf.get("muted") or [])

        if muted and ref not in m and len(m) >= MAX_MUTES:
            raise HTTPException(400, f"at most {MAX_MUTES} things can be muted - unmute some first")

        (m.add if muted else m.discard)(ref)
        st.put("alerts", {"muted": sorted(m)})

    return {"ok": True, "muted": sorted(m)}


# ---- maintenance windows
_MAINT_LOCK = threading.Lock()


class MaintenanceIn(BaseModel):
    start: int = Field(ge=0, le=4102444800)          # (seconds since 1970 - up to the year 2100)
    end: int = Field(ge=0, le=4102444800)
    note: str = Field("", max_length=120)


@router.get("/maintenance")
def maintenance_list():
    """The maintenance windows (no alerts inside them), with whether each is active now."""
    now = int(time.time())

    with session() as db:
        rows = db.scalars(select(Maintenance).order_by(Maintenance.start.desc()))
        return {"ok": True, "windows": [{"id": m.id, "start": m.start, "end": m.end, "note": m.note, "active": m.start <= now <= m.end} for m in rows]}


@router.post("/maintenance", status_code=201)
def maintenance_add(body: MaintenanceIn):
    """Add a maintenance window."""
    if body.end <= body.start:
        raise HTTPException(400, "the window must end after it starts")

    if body.end - body.start > 30 * 86400:
        raise HTTPException(400, "a window longer than 30 days is a mute, not maintenance")

    with _MAINT_LOCK, session() as db:          # (held until the commit, so that two clicks at one moment are one window)
        same = db.scalar(select(Maintenance).where(Maintenance.start == body.start, Maintenance.end == body.end, Maintenance.note == body.note))

        if same is not None:          # the same window sent twice (a double click, a retry) is one window
            return {"ok": True, "id": same.id}

        m = Maintenance(start=body.start, end=body.end, note=body.note)
        db.add(m)
        db.flush()
        return {"ok": True, "id": m.id}


@router.delete("/maintenance/{mid}")
def maintenance_delete(mid: int):
    """Delete a maintenance window."""
    with session() as db:
        m = db.get(Maintenance, mid)

        if m is None:
            raise HTTPException(404, "no such window")

        db.delete(m)
        return {"ok": True}


# ---- report
class ReportIn(BaseModel):
    enabled: bool = True
    hour: int = Field(9, ge=0, le=23)
    tz_offset_minutes: int = Field(210, ge=-720, le=840)


@router.get("/settings/report")
def report_get():
    """The daily report: on or off, and the hour it is sent."""
    return {"ok": True, **st.get("report")}


@router.put("/settings/report")
def report_put(body: ReportIn):
    """Save the daily report settings."""
    return {"ok": True, **st.put("report", body.model_dump())}


@router.get("/report/preview")
def report_preview():
    """The daily report as it would be sent now."""
    return {"ok": True, "text": report.build()}


@router.post("/report/send")
def report_send():
    """Send the daily report now."""
    text = report.run(force=True)
    return {"ok": True, "text": text}


# ---- backup
class BackupIn(BaseModel):
    enabled: bool = True
    hour: int = Field(3, ge=0, le=23)
    keep_days: int = Field(14, ge=1, le=365)
    send_telegram: bool = True
    every_minutes: int = Field(0, ge=0, le=1440)          # 0 = once a day at `hour`; else every N minutes
    tg_every: str = Field("all", pattern=r"^(all|daily)$")   # with a short interval: every backup to Telegram, or once a day only


class PassIn(BaseModel):
    passphrase: str = Field(min_length=12, max_length=200)


def _backup_view() -> dict:
    """The backup settings with, for every part, its switch, its Telegram topic, its latest file and whether it can be made at all."""
    from ..services import shopbot, telegram

    conf, files, pc = st.get("backup"), backup.list_backups(), backup.parts_conf()
    tg = st.get("telegram")
    parts = {}

    for k, (label, what) in backup.PARTS.items():
        if not backup.part_on(k):
            continue

        last = next((f for f in files if f["part"] == k and "-before-restore" not in f["file"]), None)          # (the copy a restore keeps of what ran before is not "the latest backup")
        ready = bool(shopbot.conf().get("host")) if k == "bot" else backup.part_ready(k)
        parts[k] = {**pc[k], "label": label, "what": what, "last": last, "ready": ready, "sched": backup.part_state(k) if pc[k]["every_minutes"] else None}

        if backup.topic_part(k) != k:          # (its files go to the topic of another part: the page says which)
            home = pc[backup.topic_part(k)]
            parts[k].update(topic_with=backup.PARTS[backup.topic_part(k)][0], topic=home["topic"], topic_name=home["topic_name"])

    shown = sorted((f for k in backup.PARTS if backup.part_on(k) for f in [x for x in files if x["part"] == k][:12]), key=lambda x: x["at"], reverse=True)          # (the newest of every part: an hourly part must not push the others out of the list)
    return {**{k: v for k, v in conf.items() if k != "parts"}, "parts": parts, "has_passphrase": backup.has_passphrase(), "backups": shown,
            "telegram_ready": bool(tg.get("enabled") and telegram.valid_token(tg.get("token", "")) and telegram.valid_chat(tg.get("chat_id", ""))),
            "telegram_state": telegram.state()}          # (1.69.252: "ready" only says a token is saved - this says what Telegram ANSWERS)


@router.get("/settings/backup")
def backup_get():
    """The backup settings and the parts (panel, bot) with their last files."""
    return {"ok": True, **_backup_view()}


@router.put("/settings/backup")
def backup_put(body: BackupIn):
    """Save the backup schedule, retention and Telegram delivery."""
    st.put("backup", body.model_dump())
    return {"ok": True, **_backup_view()}


class PartIn(BaseModel):
    enabled: bool | None = None
    every_minutes: int | None = Field(None, ge=0, le=1440)          # a part with a schedule of its own (L2TP): 0 = with the daily backup, else every N minutes (15 or more)
    send: bool | None = None                                         # that part: does each file go to Telegram
    topic: int | None = Field(None, ge=0, le=2**31 - 1)          # (1.69.429) the id of a topic that EXISTS in the group: the files of this part go there (0 = the main page); several parts may share one topic
    topic_name: str | None = Field(None, max_length=60)


def _part(part: str) -> str:
    if part not in backup.PARTS or not backup.part_on(part):
        raise HTTPException(404, "no such backup part")

    return part


@router.post("/settings/backup/part/{part}")
def backup_part(part: str, body: PartIn):
    """Switch one part on or off; for a part with a schedule of its own also how often and whether its files go to Telegram."""
    _part(part)
    cur = {**backup.parts_conf()[part]}

    if body.every_minutes is not None:
        if part not in backup.OWN:
            raise HTTPException(400, "this part follows the one daily schedule")

        if 0 < body.every_minutes < 15:
            raise HTTPException(400, "a backup every 15 minutes at most")

        cur["every_minutes"] = body.every_minutes

    if body.enabled is not None:
        cur["enabled"] = body.enabled

    if body.send is not None:
        cur["send"] = body.send

    if body.topic is not None:          # (1.69.429) the owner, 2026-12-29: the files of the panel landed in the topics of other things - every part can be pointed at ONE «backups» topic that is there already
        cur["topic"], cur["topic_name"] = body.topic, (body.topic_name or "").strip()

    parts = st.get("backup").get("parts") or {}
    parts[part] = cur
    st.put("backup", {"parts": parts})
    return {"ok": True, **_backup_view()}


@router.post("/backup/topic/{part}")
def backup_topic(part: str):
    """Make a topic (a separate page) for this part in the Telegram group; its backups go there."""
    _part(part)
    tid, why = backup.make_topic(part)

    if not tid:
        raise HTTPException(400, why or "Telegram did not create the topic")

    return {"ok": True, **_backup_view()}


@router.delete("/backup/topic/{part}")
def backup_topic_unlink(part: str):
    """Forget the topic of this part (the topic itself stays in Telegram); its backups go to the main page of the group again."""
    _part(part)
    parts = st.get("backup").get("parts") or {}
    parts[part] = {**backup.parts_conf()[part], "topic": 0, "topic_name": ""}
    st.put("backup", {"parts": parts})
    return {"ok": True, **_backup_view()}


@router.post("/settings/backup/passphrase")
def backup_pass(body: PassIn):
    """Set the passphrase the backups are encrypted with (once; never shown again)."""
    try:
        backup.set_passphrase(body.passphrase)
    except ValueError as e:
        raise HTTPException(400, str(e))

    return {"ok": True}


@router.post("/backup/now")
def backup_now(send: bool = True, part: str = ""):
    """Make a backup now (and send it to Telegram when asked); `part` limits it to the panel or the bot."""
    r = backup.run(send=send, part=part)

    if not r.get("ok"):
        raise HTTPException(400, r.get("error", "backup failed"))

    return r


class RestoreIn(BaseModel):
    file: str = Field(min_length=1, max_length=120)
    passphrase: str = Field(default="", max_length=200)
    mode: str = Field(default="", pattern=r"^(|missing|all)$")          # an L2TP or a gaming DNS backup: only what is gone (the default), or everything as the backup


def _restore(blob: bytes, passphrase: str, mode: str = "") -> dict:
    try:
        return backup.restore_blob(blob, passphrase, mode)
    except (ValueError, RuntimeError, SSHError) as e:
        raise HTTPException(400, str(e))


@router.post("/backup/restore")
def backup_restore(body: RestoreIn):
    """Restore from a backup file kept on this server (the passphrase is only needed when the file was made with another one)."""
    p = backup.get_settings().data_dir.parent / "backups" / body.file

    if "/" in body.file or not body.file.startswith("nikatel-") or not p.is_file():
        raise HTTPException(404, "no such backup")

    return _restore(p.read_bytes(), body.passphrase, body.mode)


@router.post("/backup/restore-upload")
async def backup_restore_upload(request: Request):
    """Restore from a backup file the operator chose on their computer (raw body; the passphrase, when it is another one, is the X-Backup-Passphrase header)."""
    from starlette.concurrency import run_in_threadpool

    chunks, size = [], 0

    async for part in request.stream():          # read piece by piece and stop at the limit: a body without a Content-Length (chunked) must not fill the memory either
        size += len(part)

        if size > backup.MAX_RESTORE:
            raise HTTPException(413, "the file is too big for a backup")

        chunks.append(part)

    blob = b"".join(chunks)

    if not blob:
        raise HTTPException(400, "no file received")

    mode = request.headers.get("x-backup-mode", "")

    if mode not in ("", "missing", "all"):
        raise HTTPException(400, "the way to restore is 'missing' or 'all'")

    return await run_in_threadpool(_restore, blob, request.headers.get("x-backup-passphrase", ""), mode)


@router.get("/backup/download/{name}")
def backup_download(name: str):
    """Download one backup file kept on this server."""
    from fastapi.responses import FileResponse

    p = Path(backup.get_settings().data_dir.parent / "backups" / name)

    if "/" in name or not name.startswith("nikatel-") or not p.exists():
        raise HTTPException(404, "no such backup")

    return FileResponse(p, filename=name, media_type="application/octet-stream")
