"""Sender: sends approved first emails and approved closer replies, inside the send window,
under the daily cap, spaced out. In dry run it logs what it would send and changes nothing."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..db import DRAFTED, MEETING_PROPOSED, NEEDS_HUMAN, REPLY_DRAFTED, SENT, SUPPRESSED, now_iso
from .base import Context, Result, for_each_lead


class NotNow(Exception):
    """Sending is paused for this round (window, cap); not a failure."""


def window_open(ctx: Context, at: datetime | None = None) -> bool:
    s = ctx.settings
    local = (at or datetime.now(timezone.utc)).astimezone(ZoneInfo(s.get("sending.timezone", "UTC")))
    if s.get("sending.weekdays_only", True) and local.weekday() >= 5:
        return False
    return int(s.get("sending.window_start_hour", 10)) <= local.hour < int(s.get("sending.window_end_hour", 17))


def approved(ctx: Context, lead: dict) -> bool:
    if not ctx.settings.get("pipeline.require_approval", True):
        return True
    return (lead.get("approve") or "").strip().lower() in ("yes", "y", "approved", "ok", "true", "1")


def send_email(ctx: Context, lead: dict, kind: str, subject: str, body: str, reply: bool = False) -> dict:
    """Send (or dry-run) one email with every guard applied. Returns {'dry_run', 'thread_id', ...}."""
    to = (lead.get("contact_email") or "").strip()
    if not to:
        raise ValueError("no contact_email")
    if ctx.db.is_suppressed(to):
        ctx.db.update_lead(lead["lead_id"], status=SUPPRESSED)
        raise NotNow(f"{to} is on the suppression list")
    if not window_open(ctx):
        raise NotNow("outside the send window")

    if not ctx.sending_enabled:
        already = any(r["lead_id"] == lead["lead_id"] and r["kind"] == kind and r["dry_run"]
                      for r in ctx.db.outreach_rows())
        if not already:
            ctx.db.log_outreach(lead_id=lead["lead_id"], kind=kind, to_email=to, subject=subject, body=body, dry_run=1)
        return {"dry_run": True}

    if ctx.db.emails_sent_today() >= int(ctx.settings.get("limits.daily_emails", 30)):
        raise NotNow("daily email cap reached")
    last = ctx.db.last_send_at()
    gap = float(ctx.settings.get("sending.min_seconds_between_sends", 90))
    if last:
        wait = gap - (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds()
        if wait > 0:
            time.sleep(wait)

    from ..mail import MailError

    try:
        if reply:
            out = ctx.mail.reply(to, lead["email_subject"], body)   # finds the thread by recipient + subject
        else:
            out = ctx.mail.send_new(to, subject, body)
    except MailError as e:
        if str(e).startswith(("send_unconfirmed", "browser-harness gave no result")):
            # Send may have gone out: never retry automatically, or the lead could get it twice.
            ctx.db.update_lead(lead["lead_id"], status=NEEDS_HUMAN,
                               error=f"sender: may have been sent, check Gmail Sent before RETRY ({e})")
            raise NotNow(f"unconfirmed send to {to}; paused sending for this round") from e
        raise  # failed before Send was clicked: safe to retry
    ctx.db.log_outreach(lead_id=lead["lead_id"], kind=kind, to_email=to, subject=subject, body=body, dry_run=0,
                        gmail_thread_id="browser")
    if not reply and not out.get("verified_in_sent"):
        ctx.db.update_lead(lead["lead_id"], notes=(lead.get("notes") or "") + " | sent, but not found in Sent: check")
    return {"dry_run": False, "thread_id": "browser"}


def next_followup_at(ctx: Context, followups_sent: int) -> str:
    days = ctx.settings.get("pipeline.followup_days") or [3, 7, 14]
    if followups_sent >= len(days):
        return ""
    return (datetime.now(timezone.utc) + timedelta(days=int(days[followups_sent]))).replace(microsecond=0).isoformat()


def run(ctx: Context, batch: int) -> Result:
    if not window_open(ctx):
        return Result(notes=["outside the send window"])
    first = [l for l in ctx.db.leads_with_status(DRAFTED) if approved(ctx, l)][:batch]
    replies = [l for l in ctx.db.leads_with_status(REPLY_DRAFTED) if approved(ctx, l)][:batch]
    stop = {"reason": ""}

    def send_first(lead: dict) -> None:
        if stop["reason"]:
            return
        try:
            out = send_email(ctx, lead, "first", lead["email_subject"], lead["email_body"])
        except NotNow as e:
            stop["reason"] = str(e)
            return
        if out["dry_run"]:
            return
        ctx.db.update_lead(lead["lead_id"], status=SENT, approve="", gmail_thread_id=out["thread_id"],
                           last_contacted_at=now_iso(), followups_sent=0, next_action_at=next_followup_at(ctx, 0),
                           error="")

    def send_reply(lead: dict) -> None:
        if stop["reason"]:
            return
        try:
            out = send_email(ctx, lead, "closer", lead["email_subject"], lead["email_body"], reply=True)
        except NotNow as e:
            stop["reason"] = str(e)
            return
        if not out["dry_run"]:
            ctx.db.update_lead(lead["lead_id"], status=MEETING_PROPOSED, approve="", last_contacted_at=now_iso(),
                               error="")

    res = for_each_lead(ctx, "sender", replies, send_reply)   # warm replies go first
    res2 = for_each_lead(ctx, "sender", first, send_first)
    res.processed += res2.processed
    res.ok += res2.ok
    res.failed += res2.failed
    res.notes += res2.notes
    if stop["reason"]:
        res.notes.append(stop["reason"])
    if not ctx.sending_enabled and (first or replies):
        res.notes.append(f"dry run: {len(first) + len(replies)} approved drafts logged to Outreach, not sent")
    return res
