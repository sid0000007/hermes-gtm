"""Phase 8: follow-ups and booked calls.

Follow-ups: an email thread we started that got no answer gets a short follow-up drafted after the
configured gaps (`followup_days`, e.g. 3, 7, 14 days after the previous email). Each one still waits
for the owner's OK like every other email. After the last follow-up and a further week of silence the
thread is closed as "no reply" and the lead goes to nurture. Nothing is sent here.

Booked calls: Calendly emails the owner when someone books. We read those notifications in Gmail
(read-only), match the invitee's email to a contact, and move that lead to discovery_meeting with the
call time as the next action. Cancellations move it back and say so.
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select

from ..config import Settings
from ..crm import repo
from ..crm.models import AuditLog, Contact, Conversation, Draft, Lead, Message
from ..crm.session import session_scope
from ..crm.stages import CLOSED, Stage, allowed_next

log = logging.getLogger("daccotta.followup")
OPEN_DRAFT = ("pending", "needs_edit", "approved", "sending", "check_sent")
GIVE_UP_AFTER_DAYS = 7


def _days(settings: Settings) -> list[int]:
    return [int(d) for d in (settings.get("pipeline.followup_days") or [3, 7, 14])]


def followups_due(s, settings: Settings, now: datetime | None = None) -> dict[str, list[int]]:
    """{"draft": [lead ids needing a follow-up draft], "give_up": [conversation ids gone silent]}"""
    now = now or datetime.now(timezone.utc)
    days = _days(settings)
    sent = (select(Message.conversation_id, func.count().label("n")).where(Message.direction == "outbound")
            .group_by(Message.conversation_id).subquery())
    rows = s.execute(select(Conversation, Lead, sent.c.n).join(Lead, Lead.id == Conversation.lead_id)
                     .join(sent, sent.c.conversation_id == Conversation.id)
                     .where(Conversation.channel == "email", Conversation.state == "open",
                            Conversation.last_inbound_at.is_(None), Conversation.last_outbound_at.is_not(None),
                            Lead.stage == Stage.CONTACTED, Lead.do_not_contact.is_(False))
                     .order_by(Conversation.last_outbound_at)).all()
    busy = set(s.scalars(select(Draft.lead_id).where(Draft.status.in_(OPEN_DRAFT))))
    out: dict[str, list[int]] = {"draft": [], "give_up": []}
    for conv, lead, n in rows:
        idle = now - conv.last_outbound_at
        followups_sent = n - 1
        if followups_sent < len(days):
            if idle >= timedelta(days=days[followups_sent]) and lead.id not in busy:
                out["draft"].append(lead.id)
        elif idle >= timedelta(days=GIVE_UP_AFTER_DAYS):
            out["give_up"].append(conv.id)
    return out


def run_followups(*, limit: int = 10, actor: str = "followup", settings: Settings | None = None,
                  draft=None, now: datetime | None = None) -> dict[str, Any]:
    from .conversation import draft_message

    settings = settings or Settings.load()
    with session_scope() as s:
        due = followups_due(s, settings, now)
        closed = []
        for cid in due["give_up"]:
            conv = s.get(Conversation, cid)
            lead = repo.get_lead(s, conv.lead_id)
            conv.state = "no_reply"
            if lead.stage not in CLOSED and Stage.NURTURE in allowed_next(lead.stage):
                repo.set_stage(s, lead, Stage.NURTURE, actor=actor, reason="no reply after the last follow-up")
            lead.next_action, lead.next_action_at = None, None
            closed.append(lead.company.name)
    drafts = []
    for lid in due["draft"][:limit]:
        try:
            d = (draft or draft_message)(lid, "followup", actor=actor)
        except Exception as e:  # noqa: BLE001 - one lead must not stop the rest
            d = {"lead_id": lid, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        drafts.append({k: d.get(k) for k in ("lead_id", "company", "draft_id", "status", "body", "skipped", "error")
                       if d.get(k) is not None})
    return {"drafted": drafts, "closed_no_reply": closed, "more_waiting": max(0, len(due["draft"]) - limit),
            "note": "Follow-ups are drafts waiting for your OK; nothing was sent."}


# ---- booked calls (Calendly notifications in Gmail) --------------------------------------------
EMAIL = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
WHEN = re.compile(r"(?:Event Date/Time|Date/Time|When)[:\s]*\n?\s*(.+)", re.I)
CANCELLED = re.compile(r"\bcancel(?:l)?ed\b", re.I)


def parse_calendly(text: str, me: str) -> dict[str, Any] | None:
    """Pull the invitee's email and the call time out of a Calendly notification email."""
    m = re.search(r"Invitee Email[:\s]*\n?\s*(" + EMAIL.pattern + ")", text, re.I)
    emails = [m.group(1)] if m else [e for e in EMAIL.findall(text)
                                     if e.lower() != me and not re.search(r"calendly|google|noreply|no-reply", e, re.I)]
    if not emails:
        return None
    w = WHEN.search(text)
    return {"email": emails[0].lower().rstrip("."), "when": (w.group(1).strip()[:120] if w else ""),
            "cancelled": bool(CANCELLED.search(text[:600]))}


def _walk_to(s, lead, target: Stage, actor: str, reason: str) -> None:
    """Move forward through the allowed steps (contacted -> interested -> discovery_meeting). A booked call
    is a fact, so if no normal path leads there (e.g. they booked before we emailed) the move is forced and
    audited as such."""
    path = (Stage.CONVERSATION_STARTED, Stage.INTERESTED)
    while lead.stage != target and lead.stage not in CLOSED:
        nxt = allowed_next(lead.stage)
        if target in nxt:
            repo.set_stage(s, lead, target, actor=actor, reason=reason)
            return
        step = next((p for p in path if p in nxt), None)
        if step is None:
            repo.set_stage(s, lead, target, actor=actor, reason=reason + " (no normal path; moved directly)",
                           force=True)
            return
        repo.set_stage(s, lead, step, actor=actor, reason=reason)


def check_meetings(*, actor: str = "meetings", settings: Settings | None = None, gmail=None,
                   days: int = 30) -> dict[str, Any]:
    settings = settings or Settings.load()
    if gmail is None:
        from ..mail import BrowserGmail

        gmail = BrowserGmail()
    me = getattr(gmail, "me", "") or ""
    found = gmail.find(f"from:calendly.com newer_than:{int(days)}d", limit=15)
    booked, cancelled, unknown = [], [], []
    for item in found:
        info = parse_calendly(item.get("text") or item.get("snippet") or "", me)
        if not info:
            continue
        key = hashlib.sha256(f"calendly:{item.get('thread_id')}:{info['email']}:{info['cancelled']}".encode()).hexdigest()
        with session_scope() as s:
            if s.scalar(select(AuditLog.id).where(AuditLog.action == "meeting", AuditLog.after["key"].astext == key)):
                continue
            contact = s.scalar(select(Contact).where(func.lower(Contact.email) == info["email"]))
            lead = contact and s.scalar(select(Lead).where(Lead.primary_contact_id == contact.id)
                                        .order_by(Lead.id.desc()))
            if not lead:
                unknown.append(info)
                repo.audit(s, actor, "meeting", "contact", None, after={"key": key, **info, "matched": False})
                continue
            name = lead.company.name
            if info["cancelled"]:
                lead.next_action, lead.next_action_at = "call was cancelled: offer a new time", datetime.now(timezone.utc)
                repo.add_note(s, lead, f"Calendly: call cancelled ({info['when']})", author=actor)
                cancelled.append({"company": name, **info})
            else:
                _walk_to(s, lead, Stage.DISCOVERY_MEETING, actor, f"booked a call via Calendly ({info['when']})")
                lead.next_action = f"discovery call {info['when']}: read the research and proposal first"
                repo.add_note(s, lead, f"Calendly: call booked for {info['when']}", author=actor)
                booked.append({"company": name, "lead_id": lead.id, **info})
            repo.audit(s, actor, "meeting", "lead", lead.id, after={"key": key, **info, "matched": True})
    return {"looked_at": len(found), "booked": booked, "cancelled": cancelled,
            "not_in_crm": [u["email"] for u in unknown]}
