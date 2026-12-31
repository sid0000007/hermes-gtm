"""Phase 5: conversation intelligence. The one place every outbound message is written.

draft_message(lead_id, kind) packs the context (who they are, what research found, the proposal,
the thread so far), asks the model for a short human message in the owner's voice, then checks it
in code (check_draft). One retry with the problems listed; a draft that still fails is saved as
`needs_edit`, never as ready. Nothing here sends anything: drafts wait for the owner (Phase 6 sends).

Learned patterns (from studying how others reach out) and the owner's best-rated drafts are fed back
into the prompt; feedback (1-5 + reason) is stored per draft.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select

from ..config import Settings, data_dir
from ..crm import repo
from ..crm.models import Conversation, Draft, Feedback, Message, Opportunity, Proposal, ResearchReport
from ..crm.session import session_scope
from ..crm.stages import Stage
from ..crm.usage import crm_llm

log = logging.getLogger("daccotta.conversation")

KIND_RULES = {
    "cold": "A first email to someone who doesn't know him. Notice one specific thing about their business, "
            "say in a few words who he is, float one idea we could build for them, and ask one easy question "
            "(e.g. whether that's a problem for them). No meeting request yet.",
    "followup": "A follow-up a few days after no reply. A new angle or a useful thought, not 'bumping'. "
                "Short. One easy question. Graceful.",
    "reply": "They replied. Answer what they actually said first. If they're interested, suggest a short call "
             "and say the booking link is below.",
    "objection": "They raised a concern. Acknowledge it honestly, answer briefly, no pressure.",
    "pricing": "They asked about price. Give the range from CONTEXT if there is one, say what it depends on, "
               "and offer the free call to scope it. If there's no range in CONTEXT, say it depends on scope "
               "and offer the call; never make up a number.",
    "not_interested": "They said no. Thank them, no pushback, one line wishing them well. He won't email again.",
    "meeting": "They want to meet. Confirm warmly and point them to the booking link below.",
    "linkedin_note": "A LinkedIn connection note: friendly, mentions one specific thing about them, no pitch.",
}
CALENDLY_KINDS = {"reply", "pricing", "meeting"}


class DraftOut(BaseModel):
    subject: str = ""
    body: str
    why: str = ""


# ---- checks ------------------------------------------------------------------------------------
URL_RE = re.compile(r"https?://\S+|www\.\S+|\b[a-z0-9-]+\.(com|io|in|ai|co|app|dev|net|org)\b", re.I)
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF]")


def words(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9][\w'’.-]*", text))


def check_draft(body: str, kind: str, context: str, settings: Settings, *, subject: str = "",
                previous: list[str] | None = None) -> list[str]:
    """Deterministic rules. Returns a list of problems (empty = passes). `body` excludes the signature."""
    style = settings.get("style") or {}
    problems = []
    limit = int((style.get("max_words") or {}).get(kind, 60))
    n = words(body)
    if n > limit:
        problems.append(f"too long: {n} words (max {limit})")
    if URL_RE.search(body):
        problems.append("no links in the body (the signature carries them)")
    low = (subject + " " + body).lower()
    for phrase in style.get("banned_phrases") or []:
        if phrase.lower() in low:
            problems.append(f'banned phrase: "{phrase}"')
    for claim in style.get("blocked_claims") or []:
        if claim.lower() in low:
            problems.append(f'unconfirmed claim: "{claim}"')
    if "!" in body:
        problems.append("no exclamation marks")
    if EMOJI_RE.search(body):
        problems.append("no emojis")
    if re.search(r"^\s*([-*•]|\d+[.)])\s", body, re.M):
        problems.append("no bullet points")
    ctx = context.lower()
    for num in set(re.findall(r"\d[\d,.]*%?", body)):
        if num.strip(".,").lower() not in ctx:
            problems.append(f"number not in context: {num}")
    if kind in ("cold", "followup", "reply", "objection", "pricing", "meeting") and body.count("?") > 2:
        problems.append("ask one question, not several")
    if kind in ("cold", "followup", "linkedin_note") and "?" not in body:
        problems.append("end with one easy question")
    if len(subject.split()) > 6:
        problems.append("subject: 6 words at most")
    for prev in previous or []:
        for sentence in re.split(r"(?<=[.?])\s+", body):
            if len(sentence) > 25 and sentence.strip().lower() in prev.lower():
                problems.append(f"repeats an earlier message: \"{sentence.strip()[:60]}\"")
    return problems


# ---- signature -------------------------------------------------------------------------------
def signature(settings: Settings, kind: str) -> str:
    snd, co = settings.get("sender") or {}, settings.get("company") or {}
    lines = [snd.get("full_name") or snd.get("name") or ""]
    links = [x for x in (snd.get("linkedin"), co.get("website")) if x]
    if kind in CALENDLY_KINDS and co.get("calendly_url"):
        links = [co["calendly_url"]] + links
    lines += links[: int((settings.get("style") or {}).get("max_links", 2))]
    return "\n".join(x for x in lines if x)


def full_text(body: str, kind: str, settings: Settings) -> str:
    out = body.strip() + "\n\n" + signature(settings, kind)
    if kind in ("cold", "followup"):
        out += "\n\n" + str((settings.get("sending") or {}).get("unsubscribe_line") or "")
    return out.strip()


def split_body(text: str, kind: str, settings: Settings) -> str:
    """The message part of a stored draft (without signature and opt-out line)."""
    sig = signature(settings, kind)
    return text.split("\n\n" + sig)[0].strip() if sig and ("\n\n" + sig) in text else text.strip()


def render_html(text: str, kind: str, settings: Settings) -> str:
    """HTML version for sending: the message, a signature with the logo, and the opt-out line."""
    from html import escape

    snd, co = settings.get("sender") or {}, settings.get("company") or {}
    msg = split_body(text, kind, settings)
    paras = "".join(f'<p style="margin:0 0 12px 0">{escape(p, quote=False).replace(chr(10), "<br>")}</p>'
                    for p in msg.split("\n\n") if p.strip())
    links = []
    if kind in CALENDLY_KINDS and co.get("calendly_url"):
        links.append(f'<a href="{escape(co["calendly_url"])}">Book a time</a>')
    if snd.get("linkedin"):
        links.append(f'<a href="{escape(snd["linkedin"])}">LinkedIn</a>')
    if co.get("website"):
        site = re.sub(r"^https?://", "", co["website"]).rstrip("/")
        links.append(f'<a href="{escape(co["website"])}">{escape(site)}</a>')
    links = links[: int((settings.get("style") or {}).get("max_links", 2))]
    logo = (f'<td style="padding-right:10px;vertical-align:middle"><img src="{escape(co["logo_url"])}" width="36" '
            f'height="36" alt="{escape(str(co.get("name") or ""))}" style="display:block;border-radius:8px"></td>'
            if co.get("logo_url") else "")
    sig = (f'<table cellpadding="0" cellspacing="0" style="margin-top:16px;font-family:Arial,sans-serif;font-size:13px;'
           f'color:#222"><tr>{logo}<td style="vertical-align:middle"><b>{escape(snd.get("full_name") or "")}</b><br>'
           f'{" · ".join(links)}</td></tr></table>')
    optout = ""
    if kind in ("cold", "followup") and (line := (settings.get("sending") or {}).get("unsubscribe_line")):
        optout = f'<p style="margin:16px 0 0 0;color:#888;font-size:12px">{escape(line, quote=False)}</p>'
    return f'<div style="font-family:Arial,sans-serif;font-size:14px;color:#111">{paras}{sig}{optout}</div>'


# ---- context ---------------------------------------------------------------------------------
def pack_context(lead_id: int, kind: str, extra: str = "") -> dict[str, Any]:
    from . import playbook

    with session_scope() as s:
        lead = repo.get_lead(s, lead_id)
        if lead is None:
            raise ValueError(f"lead {lead_id} not found")
        c, person = lead.company, lead.primary_contact
        rep = s.scalar(select(ResearchReport).where(ResearchReport.company_id == c.id)
                       .order_by(ResearchReport.version.desc()))
        opp = rep and s.scalar(select(Opportunity).where(Opportunity.report_id == rep.id).order_by(Opportunity.priority))
        prop = s.scalar(select(Proposal).where(Proposal.lead_id == lead_id).order_by(Proposal.version.desc()))
        conv = s.scalar(select(Conversation).where(Conversation.lead_id == lead_id, Conversation.channel == "email")
                        .order_by(Conversation.id.desc()))
        msgs = list(s.scalars(select(Message).where(Message.conversation_id == conv.id)
                              .order_by(Message.sent_at))) if conv else []
        sent_drafts = [d.body for d in s.scalars(select(Draft).where(Draft.lead_id == lead_id,
                                                                    Draft.status.in_(("sent", "approved"))))]
        L = [f"COMPANY: {c.name}" + (f" ({c.domain})" if c.domain else ""),
             f"WHAT THEY DO: {c.description or c.industry or 'unknown'}"]
        if person:
            L.append(f"PERSON: {person.full_name}" + (f", {person.title}" if person.title else ""))
        if rep:
            facts = [f for f in rep.facts if "claim" in f][:8]
            L.append("FROM THEIR WEBSITE:\n" + "\n".join(f'- {f["claim"]} ("{f["quote"]}")' for f in facts))
        if opp:
            label = {"observation": "seen on their site", "hypothesis": "a GUESS to check",
                     "needs_validation": "depends on their numbers"}.get(opp.claim_class, opp.claim_class)
            L.append(f"IDEA FOR THEM ({label}): {opp.title}. {opp.description}"
                     + (f"\nQUESTION TO CHECK IT: {opp.impact_inputs.get('validation_question')}"
                        if opp.impact_inputs.get("validation_question") else ""))
        if prop:
            sol = prop.solution or {}
            L.append(f"PROPOSAL DRAFT: {prop.title}; about {sum(p['weeks_min'] for p in sol.get('phases', []))}-"
                     f"{sum(p['weeks_max'] for p in sol.get('phases', []))} weeks")
            if sol.get("price"):
                L.append(f"PRICE RANGE: {sol['price']}")
        pricing = playbook.value(s, "pricing") or {}
        if kind == "pricing" and pricing and not (prop and (prop.solution or {}).get("price")):
            L.append("PRICE RANGES: " + "; ".join(f"{k}: {v}" for k, v in pricing.items()))
        if msgs:
            L.append("THREAD SO FAR (oldest first):\n" + "\n".join(
                f"[{'THEM' if m.direction == 'inbound' else 'US'}] {m.body.strip()[:1200]}" for m in msgs[-6:]))
        if extra:
            L.append(f"OWNER'S NOTE FOR THIS MESSAGE: {extra}")
        return {"lead_id": lead_id, "company": c.name, "first_name": (person.full_name.split()[0] if person else ""),
                "to": person.email if person and person.email else None, "context": "\n\n".join(L),
                "previous": [m.body for m in msgs if m.direction == "outbound"] + sent_drafts,
                "conversation_id": conv.id if conv else None, "subject": conv.subject if conv else None,
                "stage": str(lead.stage), "do_not_contact": lead.do_not_contact,
                "suppressed": bool(person and person.email and repo.is_suppressed(s, person.email))}


# ---- learned patterns and examples -------------------------------------------------------------
def patterns_path():
    return data_dir() / "style" / "patterns.json"


def learned_patterns() -> dict[str, Any]:
    p = patterns_path()
    return json.loads(p.read_text()) if p.exists() else {}


def _patterns_block() -> str:
    pat = learned_patterns()
    if not pat:
        return ""
    out = ["WHAT WORKS (from studying real outreach):"] + [f"- {x}" for x in pat.get("do", [])[:8]]
    out += ["WHAT PUTS PEOPLE OFF:"] + [f"- {x}" for x in pat.get("avoid", [])[:8]]
    return "\n".join(out)


def _examples_block(kind: str) -> str:
    with session_scope() as s:
        best = s.scalars(select(Draft).where(Draft.kind == kind, Draft.rating >= 4)
                         .order_by(Draft.rating.desc(), Draft.id.desc()).limit(3)).all()
        if not best:
            return ""
        return "MESSAGES THE OWNER RATED HIGHLY (match the voice, not the content):\n" + "\n---\n".join(
            d.body.split("\n\n")[0] for d in best)


# ---- draft ------------------------------------------------------------------------------------
def draft_message(lead_id: int, kind: str = "cold", *, note: str = "", actor: str = "conversation",
                  settings: Settings | None = None, llm=None) -> dict[str, Any]:
    if kind not in KIND_RULES:
        raise ValueError(f"unknown kind {kind!r}; use {', '.join(KIND_RULES)}")
    settings = settings or Settings.load()
    ctx = pack_context(lead_id, kind, note)
    if ctx["do_not_contact"] or ctx["suppressed"]:
        return {"lead_id": lead_id, "company": ctx["company"], "skipped": "do not contact / unsubscribed"}
    if kind in ("cold", "followup", "reply", "objection", "pricing", "not_interested", "meeting") and not ctx["to"]:
        return {"lead_id": lead_id, "company": ctx["company"], "skipped": "no email address for this lead"}
    style = settings.get("style") or {}
    limit = int((style.get("max_words") or {}).get(kind, 60))
    from ..agents.base import prompt

    system = prompt("draft_message", sender=str((settings.get("sender") or {}).get("name") or "the founder"),
                    intro=str((settings.get("sender") or {}).get("intro") or ""), kind=kind,
                    kind_rules=KIND_RULES[kind], max_words=str(limit),
                    banned=", ".join(f'"{b}"' for b in (style.get("banned_phrases") or [])[:25]),
                    patterns=_patterns_block(), examples=_examples_block(kind))
    user = f"CONTEXT\n{ctx['context']}\n\nWrite the {kind} message" + \
        (f" to {ctx['first_name']}." if ctx["first_name"] else ".")
    llm = llm or crm_llm(settings)
    spent = getattr(llm.db, "spent_this_session", 0.0)
    out = llm.json("writer", system, user, DraftOut, max_tokens=600)
    problems = check_draft(out.body, kind, ctx["context"] + " " + note, settings, subject=out.subject,
                           previous=ctx["previous"])
    attempts = 1
    if problems:
        attempts = 2
        out = llm.json("writer", system, user + "\n\nYour last draft failed these checks; fix all of them:\n- "
                       + "\n- ".join(problems) + f"\n\nLast draft:\n{out.body}", DraftOut, max_tokens=600)
        problems = check_draft(out.body, kind, ctx["context"] + " " + note, settings, subject=out.subject,
                               previous=ctx["previous"])
    cost = getattr(llm.db, "spent_this_session", 0.0) - spent
    subject = out.subject.strip() if kind in ("cold", "linkedin_note") or not ctx["subject"] else f"Re: {ctx['subject']}"
    with session_scope() as s:
        d = Draft(lead_id=lead_id, conversation_id=ctx["conversation_id"],
                  channel="linkedin" if kind == "linkedin_note" else "email", kind=kind, to_address=ctx["to"],
                  subject=subject[:500], body=full_text(out.body, kind, settings),
                  status="needs_edit" if problems else "pending", style_version=str(style.get("version") or "v1"),
                  error="; ".join(problems) or None)
        s.add(d)
        s.flush()
        lead = repo.get_lead(s, lead_id)
        if not problems and kind == "cold" and lead.stage in (Stage.QUALIFIED, Stage.PROPOSAL_PREPARED):
            repo.set_stage(s, lead, Stage.OUTREACH_PENDING_APPROVAL, actor=actor, reason=f"draft {d.id} ready")
        repo.audit(s, actor, "draft", "lead", lead_id, after={"draft_id": d.id, "kind": kind,
                                                               "status": d.status, "words": words(out.body)})
        did = d.id
    return {"lead_id": lead_id, "company": ctx["company"], "draft_id": did, "kind": kind,
            "status": "needs_edit" if problems else "waiting for your OK", "to": ctx["to"], "subject": subject,
            "body": out.body.strip(), "words": words(out.body), "why": out.why, "problems": problems,
            "attempts": attempts, "cost_usd": round(cost, 5)}


def record_feedback(draft_id: int, rating: int, reason: str = "", *, actor: str) -> dict[str, Any]:
    if not 1 <= int(rating) <= 5:
        raise ValueError("rating is 1 to 5")
    with session_scope() as s:
        d = s.get(Draft, draft_id)
        if d is None:
            raise ValueError(f"draft {draft_id} not found")
        d.rating, d.feedback = int(rating), reason or d.feedback
        s.add(Feedback(draft_id=draft_id, rating=int(rating), comment=reason or None,
                       labels=[w for w in ("too long", "too salesy", "generic", "wrong facts", "great tone")
                               if w in (reason or "").lower()]))
        repo.audit(s, actor, "draft_feedback", "draft", draft_id, after={"rating": rating, "reason": reason[:300]})
        return {"draft_id": draft_id, "rating": int(rating), "used_as_example": int(rating) >= 4}


def leads_to_draft(s, limit: int) -> list[int]:
    from ..crm.models import Lead

    has_draft = select(Draft.lead_id).where(Draft.kind == "cold")
    return list(s.scalars(select(Lead.id).where(Lead.stage == Stage.PROPOSAL_PREPARED, Lead.do_not_contact.is_(False),
                                                Lead.primary_contact_id.is_not(None), Lead.id.not_in(has_draft))
                          .order_by(Lead.score.desc().nulls_last(), Lead.id).limit(limit)))
