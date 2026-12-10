import logging
import time
from datetime import datetime, timedelta, timezone

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from . import config, db, export_threads, lang, leads, meta_api, tg_buttons

log = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(
    jobstores={"default": SQLAlchemyJobStore(engine=db.engine)},
    job_defaults={"coalesce": True, "misfire_grace_time": 3 * 3600},
    timezone=timezone.utc,
)


def schedule_followup(user_id: str, inbound_ts: float) -> None:
    if not config.TEMPLATE_FOLLOWUP:
        return
    run_at = datetime.fromtimestamp(inbound_ts + config.FOLLOWUP_DELAY_HOURS * 3600, tz=timezone.utc)
    scheduler.add_job(
        send_followup, trigger="date", run_date=run_at,
        id=f"followup:{user_id}", args=[user_id, inbound_ts], replace_existing=True,
    )


def followup_block_reason(user_id: str, c: dict, inbound_ts: float) -> str | None:
    """Why a follow-up must not be sent now, or None. The follow-up only nudges a client who went
    silent after the bot's answer; if she is waiting for mom, or mom is talking to her, we stay quiet."""
    now = time.time()
    if c["is_paused_until"] > now:
        return "human handoff active"
    if now - inbound_ts > (config.WINDOW_HOURS - 0.5) * 3600:
        return "24h window closed"
    last = db.last_message(user_id)
    if not last or last["role"] != "assistant":
        return f"last message is from {last['role'] if last else 'nobody'}"
    if float(db.get_kv(f"handoff:{user_id}") or 0) >= inbound_ts:
        return "client is waiting for the master"
    if lang.is_refusal(" ".join(db.recent_user_texts(user_id, 1))):
        return "client declined"
    return None


async def send_followup(user_id: str, inbound_ts: float) -> None:
    if not config.TEMPLATE_FOLLOWUP:
        return  # job planned before the template follow-up was switched off
    c = db.get_client(user_id)
    if not c or c["followup_sent"]:
        return
    # Postgres returns last_inbound_at rounded to ~15 significant digits: never compare the floats exactly
    if abs(c["last_inbound_at"] - inbound_ts) > 1:
        log.info("Follow-up skipped for %s: client wrote again", user_id)
        return
    reason = followup_block_reason(user_id, c, inbound_ts)
    if reason:
        log.info("Follow-up skipped for %s: %s", user_id, reason)
        return
    text = lang.followup_text(" ".join(db.recent_user_texts(user_id)))
    try:
        out_id = db.save_outbound(user_id, text)
        mid = await meta_api.send_text(user_id, text)
        db.set_outbound_mid(out_id, mid)
        db.mark_followup_sent(user_id)
        log.info("Follow-up sent to %s: %r", user_id, text)
    except Exception:
        log.exception("Follow-up failed for %s", user_id)


def planned_send_time(inbound_at: float, now: float, window: bool = True) -> float | None:
    """When a planned follow-up may go: after some silence, not at night (Tashkent), inside the 24h window.
    None = the window is already closed (window=False for mom: she can write by hand any time)."""
    t = max(now, inbound_at + config.PLANNED_MIN_SILENCE_HOURS * 3600)
    deadline = inbound_at + (config.WINDOW_HOURS - 0.5) * 3600
    if window and t > deadline:
        return None
    off = config.LOCAL_UTC_OFFSET_HOURS * 3600
    hour = ((t + off) % 86400) / 3600
    start, end = config.QUIET_HOURS
    if hour >= start or hour < end:
        day = (t + off) // 86400 + (1 if hour >= start else 0)
        morning = day * 86400 + end * 3600 + 1800 - off  # 09:30 local
        if not window or morning <= deadline:
            return morning
    return t


def planned_block_reason(user_id: str, c: dict | None, inbound_at: float) -> str | None:
    """Why a planned follow-up must be dropped, or None. 'mom' = mom leads this chat: give her the text."""
    if not c:
        return "no such client"
    if abs(c["last_inbound_at"] - inbound_at) > 1:
        return "client wrote again"
    if lang.is_refusal(" ".join(db.recent_user_texts(user_id, 5))):
        return "client declined"
    last = db.last_message(user_id)
    if not last or last["role"] == "user":
        return "client is waiting for an answer"
    if float(db.get_kv(f"handoff:{user_id}") or 0) >= inbound_at and not db.master_replied_since(user_id, inbound_at):
        return "client is waiting for the master"
    if c["is_paused_until"] > time.time() or last["role"] in db.STUDIO_ROLES:
        return "mom"
    return None


async def send_planned_followups() -> None:
    """Follow-ups the nightly Claude review planned (table followups) -> client, or to mom if she leads."""
    try:
        plans = db.pending_followups()
    except Exception:
        log.exception("Planned follow-ups: cannot read the table")
        return
    now = time.time()
    for f in plans:
        uid, fid = f["user_id"], f["id"]
        try:
            c = db.get_client(uid)
            reason = planned_block_reason(uid, c, f["inbound_at"])
            if reason and reason != "mom":
                db.set_followup_status(fid, "skipped", reason)
                log.info("Planned follow-up %s for %s skipped: %s", fid, uid, reason)
                continue
            mom = reason == "mom"
            at = planned_send_time(f["inbound_at"], now, window=not mom)
            if at is None:
                db.set_followup_status(fid, "skipped", "24h window closed")
                continue
            if at > now:
                continue  # later (silence too short or night)
            # Claim the plan BEFORE sending: if anything fails later, it is never sent twice
            db.set_followup_status(fid, "mom" if mom else "sent")
        except Exception:
            log.exception("Planned follow-up %s for %s: cannot check or claim it", fid, uid)
            continue
        try:
            if mom:
                await meta_api.notify_mom_followup(uid, f["text"])
                continue
            out_id = db.save_outbound(uid, f["text"])
            mid = await meta_api.send_text(uid, f["text"])
            db.set_outbound_mid(out_id, mid)
            db.mark_followup_sent(uid)
            log.info("Planned follow-up sent to %s: %r", uid, f["text"])
        except Exception:
            log.exception("Planned follow-up %s for %s failed", fid, uid)
            try:
                db.set_followup_status(fid, "skipped", "send failed")
            except Exception:
                pass


def schedule_handoff_reminder(user_id: str, handoff_ts: float) -> None:
    if config.HANDOFF_REMIND_MINUTES <= 0:
        return
    run_at = datetime.fromtimestamp(handoff_ts + config.HANDOFF_REMIND_MINUTES * 60, tz=timezone.utc)
    scheduler.add_job(
        send_handoff_reminder, trigger="date", run_date=run_at,
        id=f"handoff_remind:{user_id}", args=[user_id, handoff_ts], replace_existing=True,
    )


async def send_handoff_reminder(user_id: str, handoff_ts: float) -> None:
    """Mom still hasn't written to a client the bot handed over -> one more Telegram message."""
    if db.master_replied_since(user_id, handoff_ts):
        return
    if abs(float(db.get_kv(f"handoff:{user_id}") or 0) - handoff_ts) > 1:
        return  # a newer handoff scheduled its own reminder
    if float(db.get_kv(f"handoff_closed:{user_id}") or 0) >= handoff_ts:
        return  # mom pressed «Ответила»
    try:
        await meta_api.notify_master(user_id, " ".join(db.recent_user_texts(user_id)), kind="reminder")
    except Exception:
        log.exception("Handoff reminder failed for %s", user_id)


def schedule_maintenance() -> None:
    """Daily check that keeps the Instagram token alive (first check 2 minutes after start), and the one-off
    export of Direct conversations (3 minutes after start, only until its 'done' flag is in the kv table)."""
    scheduler.add_job(
        refresh_ig_token, trigger="interval", hours=24, id="ig_token_refresh", replace_existing=True,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
    )
    scheduler.add_job(
        push_learning_proposals, trigger="interval", minutes=5, id="learning_push", replace_existing=True,
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=40),
    )
    scheduler.add_job(
        send_planned_followups, trigger="interval", minutes=5, id="planned_followups", replace_existing=True,
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=50),
    )
    if leads.enabled():
        scheduler.add_job(
            poll_leads, trigger="interval", minutes=config.LEADS_POLL_MINUTES, id="leads_poll",
            replace_existing=True, next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30),
        )
    try:
        export_done = db.get_kv(export_threads.DONE_KEY) is not None
    except Exception:
        log.exception("Threads export: cannot read the done flag, export not scheduled")
        return  # an optional one-off must never stop the bot from starting
    if not export_done:
        scheduler.add_job(
            run_threads_export, trigger="date", id="threads_export", replace_existing=True,
            run_date=datetime.now(timezone.utc) + timedelta(minutes=3),
        )


async def run_threads_export() -> None:
    """One-off job: last 180 days of Direct conversations -> ig_threads. To run it again, delete the kv row
    'export_threads:done' and restart the service."""
    try:
        await export_threads.export_threads(days=180)
    except Exception:
        log.exception("Threads export failed")


async def refresh_ig_token() -> None:
    last = float(db.get_kv("ig_token_refreshed_at") or 0)
    if time.time() - last < config.IG_TOKEN_REFRESH_DAYS * 86400:
        return
    if await meta_api.refresh_access_token() is None:
        await meta_api.notify_admin(
            "token", "не удалось продлить токен Instagram. Без продления бот перестанет отвечать, "
                     "проверь логи Render.")


async def poll_leads() -> None:
    try:
        if not db.get_kv("leads:subscribed"):
            await leads.subscribe_page()
            db.set_kv("leads:subscribed", "1")
        await leads.poll()
    except Exception:
        log.exception("Leads poll failed")


async def push_learning_proposals() -> None:
    """The nightly Claude review writes proposals into learned_facts; send new ones to Vadim with buttons."""
    try:
        n = await tg_buttons.send_pending_facts()
        if n:
            log.info("Learning: %d proposal(s) sent to Vadim", n)
    except Exception:
        log.exception("Learning proposals push failed")
