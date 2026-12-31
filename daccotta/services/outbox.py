"""Phase 6: sending. Only drafts the owner approved, once each, from the owner's Gmail in Chrome.

Order of guards for every draft:
1. status must be `approved` (the owner said yes to *this* draft); it's claimed atomically as `sending`,
   so two runs can't both send it;
2. the contact isn't suppressed / do-not-contact (checked again at send time);
3. `sending.enabled` must be true, else it's a dry run (nothing leaves, the draft stays approved);
4. inside the sending window (timezone, hours, weekdays) and under the daily cap;
5. after a send we look for it in Sent. If Gmail fails *before* Send was clicked, the draft goes
   back to `approved` (safe to retry). If it fails after, or we can't tell, it becomes `check_sent`
   and is never retried automatically: the owner checks Sent first, so nobody gets two emails.
"""
from __future__ import annotations

import hashlib
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update

from ..config import Settings
from ..crm import repo
from ..crm.models import Conversation, Draft, Message
from ..crm.session import session_scope
from ..crm.stages import Stage
from .conversation import render_html, split_body

log = logging.getLogger("daccotta.outbox")
SAFE_TO_RETRY = {"not_logged_in", "wrong_account", "compose_not_ready", "body_box_not_found", "body_not_inserted",
                 "logo_not_inserted", "thread_not_found", "no_reply_button", "reply_box_not_found"}


def approve(draft_id: int, *, actor: str, owner_said: str) -> dict[str, Any]:
    if not owner_said.strip():
        raise ValueError("approval needs the owner's own words (owner_said)")
    with session_scope() as s:
        d = s.get(Draft, draft_id)
        if d is None:
            raise ValueError(f"draft {draft_id} not found")
        if d.status != "pending":
            raise ValueError(f"draft {draft_id} is {d.status}; only a pending draft that passed the checks can be approved")
        if not d.to_address:
            raise ValueError("this draft has no recipient")
        d.status, d.approved_by, d.approved_at = "approved", actor, datetime.now(timezone.utc)
        repo.audit(s, actor, "draft_approved", "draft", draft_id, after={"owner_said": owner_said[:300]})
        return {"draft_id": draft_id, "status": "approved", "to": d.to_address, "subject": d.subject}


def window_open(settings: Settings, now: datetime | None = None) -> tuple[bool, str]:
    cfg = settings.get("sending") or {}
    tz = ZoneInfo(cfg.get("timezone") or "UTC")
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    if cfg.get("weekdays_only", True) and local.weekday() >= 5:
        return False, f"it's the weekend in {tz.key}"
    lo, hi = int(cfg.get("window_start_hour", 9)), int(cfg.get("window_end_hour", 18))
    if not lo <= local.hour < hi:
        return False, f"outside sending hours ({lo}:00-{hi}:00 {tz.key}); it's {local:%H:%M}"
    return True, ""


def sent_today(s) -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    return int(s.scalar(select(func.count()).select_from(Message)
                        .where(Message.direction == "outbound", Message.sent_at >= since)) or 0)


def _claim(draft_id: int) -> bool:
    with session_scope() as s:
        res = s.execute(update(Draft).where(Draft.id == draft_id, Draft.status == "approved")
                        .values(status="sending"))
        return res.rowcount == 1


def _release(draft_id: int, status: str, error: str | None) -> None:
    with session_scope() as s:
        d = s.get(Draft, draft_id)
        d.status, d.error = status, error


def send_approved(*, limit: int = 10, actor: str = "outbox", settings: Settings | None = None,
                  gmail=None, now: datetime | None = None) -> dict[str, Any]:
    settings = settings or Settings.load()
    cfg = settings.get("sending") or {}
    with session_scope() as s:
        queue = [d.id for d in s.scalars(select(Draft).where(Draft.status == "approved", Draft.channel == "email")
                                         .order_by(Draft.approved_at, Draft.id).limit(limit))]
        cap_left = int((settings.get("limits") or {}).get("daily_emails", 30)) - sent_today(s)
    if not queue:
        return {"sent": [], "note": "no approved drafts waiting"}
    if not cfg.get("enabled"):
        return {"sent": [], "dry_run": True, "would_send": queue,
                "note": "sending is switched off (sending.enabled: false); nothing left the outbox"}
    ok, why = window_open(settings, now)
    if not ok:
        return {"sent": [], "waiting": queue, "note": f"not sending now: {why}"}
    if cap_left <= 0:
        return {"sent": [], "waiting": queue, "note": "daily email cap reached"}

    if gmail is None:
        from ..mail import BrowserGmail

        gmail = BrowserGmail()
    sent, problems, skipped = [], [], []
    for i, did in enumerate(queue[:cap_left]):
        if i:
            time.sleep(int(cfg.get("min_seconds_between_sends", 90)))
        r = _send_one(did, gmail, settings, actor)
        (sent if r.get("sent") else skipped if r.get("skipped") else problems).append(r)
        if r.get("stop"):
            break
    return {"sent": sent, "skipped": skipped, "problems": problems,
            "waiting": [d for d in queue if d not in {x["draft_id"] for x in sent + skipped + problems}]}


def _send_one(draft_id: int, gmail, settings: Settings, actor: str) -> dict[str, Any]:
    from ..mail import MailError

    with session_scope() as s:
        d = s.get(Draft, draft_id)
        lead = repo.get_lead(s, d.lead_id) if d.lead_id else None
        if (lead and lead.do_not_contact) or repo.is_suppressed(s, d.to_address):
            d.status, d.error = "cancelled", "recipient is suppressed / do-not-contact"
            return {"draft_id": draft_id, "skipped": "suppressed"}
        h = hashlib.sha256(f"draft:{draft_id}".encode()).hexdigest()
        if s.scalar(select(Message.id).where(Message.dedupe_hash == h)):
            d.status = "sent"
            return {"draft_id": draft_id, "skipped": "already sent"}
        conv = s.get(Conversation, d.conversation_id) if d.conversation_id else None
        to, subject, kind, body = d.to_address, d.subject or "", d.kind, d.body
        thread_subject = conv.subject if conv else None
    if not _claim(draft_id):
        return {"draft_id": draft_id, "skipped": "not approved any more"}

    html = render_html(body, kind, settings)
    message = split_body(body, kind, settings)
    expect = " ".join(message.split()[:6])
    want_img = bool((settings.get("company") or {}).get("logo_url"))
    try:
        if thread_subject:
            res = gmail.reply_html(to, thread_subject, html, expect, want_img)
        else:
            res = gmail.send_html(to, subject, html, expect, want_img)
    except MailError as e:
        code = str(e).split(":")[0].strip()
        if code in SAFE_TO_RETRY:
            _release(draft_id, "approved", f"not sent: {e}")
            return {"draft_id": draft_id, "error": str(e), "retry": "safe", "stop": code in ("not_logged_in", "wrong_account")}
        _release(draft_id, "check_sent", f"unclear whether it went out: {e}")
        return {"draft_id": draft_id, "error": str(e), "retry": "check Sent before retrying", "stop": True}

    with session_scope() as s:
        d = s.get(Draft, draft_id)
        if d.conversation_id is None:
            conv = Conversation(lead_id=d.lead_id, contact_id=None, channel="email", subject=subject,
                                external_thread_id=res.get("thread_id"))
            s.add(conv)
            s.flush()
            d.conversation_id = conv.id
        conv = s.get(Conversation, d.conversation_id)
        now = datetime.now(timezone.utc)
        conv.last_outbound_at, conv.external_thread_id = now, conv.external_thread_id or res.get("thread_id")
        s.add(Message(conversation_id=conv.id, direction="outbound", sender=None, body=message,
                      dedupe_hash=hashlib.sha256(f"draft:{draft_id}".encode()).hexdigest(), sent_at=now))
        d.status, d.error = ("sent", None) if res.get("verified_in_sent") else ("sent", "not yet seen in Sent")
        lead = repo.get_lead(s, d.lead_id) if d.lead_id else None
        if lead:
            if lead.stage == Stage.OUTREACH_PENDING_APPROVAL:
                repo.set_stage(s, lead, Stage.CONTACTED, actor=actor, reason=f"{kind} email sent")
            lead.next_action, lead.next_action_at = "check for a reply / follow up", now + timedelta(days=4)
        repo.audit(s, actor, "email_sent", "draft", draft_id, after={"to": to, "kind": kind,
                                                                    "verified": bool(res.get("verified_in_sent"))})
    log.info("sent", extra={"draft_id": draft_id, "kind": kind})
    return {"draft_id": draft_id, "sent": True, "to": to, "subject": subject,
            "verified_in_sent": bool(res.get("verified_in_sent"))}
