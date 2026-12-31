"""CRM operations. Every caller (pipeline, API, MCP/Hermes, CLI) goes through these functions,
so dedupe rules, stage rules, suppression and the audit log are enforced in one place."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Iterable

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .models import AuditLog, Company, Contact, Lead, LeadSource, Note, Suppression
from .stages import Stage, check_transition

FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com",
             "proton.me", "protonmail.com", "aol.com", "live.com", "rediffmail.com"}
_SUFFIXES = r"\b(private|pvt|limited|ltd|llc|inc|incorporated|technologies|technology|tech|labs|solutions|corp|co|gmbh|ag|bv|sa)\b"


# ---- normalization -------------------------------------------------------------------
def name_key(name: str | None) -> str:
    key = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())
    key = re.sub(_SUFFIXES, " ", key)
    return re.sub(r"\s+", "", key)


def normalize_domain(value: str | None) -> str | None:
    """'https://www.Acme.ai/about' -> 'acme.ai'. Emails give their domain unless it's free webmail."""
    v = (value or "").strip().lower()
    if not v:
        return None
    if "@" in v and "/" not in v:
        v = v.rsplit("@", 1)[1]
        return None if v in FREE_MAIL else v
    m = re.match(r"(?:[a-z]+://)?(?:www\.)?([^/:?#\s]+)", v)
    host = m.group(1) if m else ""
    return host if "." in host else None


def normalize_linkedin(url: str | None) -> str | None:
    m = re.search(r"linkedin\.com/(in|company)/([^/?#\s]+)", (url or "").lower())
    return f"https://www.linkedin.com/{m.group(1)}/{m.group(2).rstrip('/')}" if m else None


def normalize_email(email: str | None) -> str | None:
    e = (email or "").strip().lower()
    return e if re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", e) else None


def seniority_of(title: str | None) -> str | None:
    t = (title or "").lower()
    if not t:
        return None
    rules = [("founder", r"\b(co-?founder|founder|owner|proprietor)\b"),
             ("c_level", r"\b(ceo|cto|coo|cfo|cpo|cmo|chief|president|managing director|md)\b"),
             ("vp", r"\b(vp|vice president|head of)\b"), ("director", r"\bdirector\b"),
             ("manager", r"\b(manager|lead)\b")]
    for label, pattern in rules:
        if re.search(pattern, t):
            return label
    return "ic"


# ---- audit ---------------------------------------------------------------------------
def audit(s: Session, actor: str, action: str, entity: str, entity_id: int | None,
          before: dict | None = None, after: dict | None = None) -> None:
    s.add(AuditLog(actor=actor, action=action, entity=entity, entity_id=entity_id,
                   before=before or {}, after=after or {}))


# ---- companies / contacts ------------------------------------------------------------
def find_company(s: Session, *, domain: str | None = None, linkedin_url: str | None = None,
                 name: str | None = None) -> Company | None:
    """Match order: domain, then LinkedIn company URL, then normalized name (only if unambiguous)."""
    if d := normalize_domain(domain):
        if c := s.scalar(select(Company).where(Company.domain == d)):
            return c
    if li := normalize_linkedin(linkedin_url):
        if c := s.scalar(select(Company).where(Company.linkedin_url == li)):
            return c
    if (k := name_key(name)) and len(k) >= 3:
        matches = s.scalars(select(Company).where(Company.name_key == k).limit(2)).all()
        if len(matches) == 1:
            return matches[0]
    return None


_COMPANY_FIELDS = {"website", "industry", "size_band", "business_model", "country", "hq",
                   "crunchbase_url", "description"}


def upsert_company(s: Session, name: str, *, domain: str | None = None, linkedin_url: str | None = None,
                   actor: str = "pipeline", **fields: Any) -> tuple[Company, bool]:
    """Find or create a company; fill empty fields from new data, never overwrite known values."""
    name = (name or "").strip() or (normalize_domain(domain) or "unknown")
    domain = normalize_domain(domain) or normalize_domain(fields.get("website"))
    li = normalize_linkedin(linkedin_url)
    company = find_company(s, domain=domain, linkedin_url=li, name=name)
    created = company is None
    if created:
        company = Company(name=name, name_key=name_key(name), domain=domain, linkedin_url=li, extra={})
        s.add(company)
    else:
        if domain and not company.domain:
            company.domain = domain
        if li and not company.linkedin_url:
            company.linkedin_url = li
    for k, v in fields.items():
        if k in _COMPANY_FIELDS and v not in (None, "") and not getattr(company, k):
            setattr(company, k, v)
    s.flush()
    if created:
        audit(s, actor, "create", "company", company.id, after={"name": name, "domain": domain})
    return company, created


def upsert_contact(s: Session, full_name: str, *, company: Company | None = None, email: str | None = None,
                   linkedin_url: str | None = None, title: str | None = None, source: str | None = None,
                   actor: str = "pipeline", **fields: Any) -> tuple[Contact | None, bool]:
    email, li = normalize_email(email), normalize_linkedin(linkedin_url)
    full_name = (full_name or "").strip()
    if not (full_name or email or li):
        return None, False
    contact = None
    if email:
        contact = s.scalar(select(Contact).where(Contact.email == email))
    if not contact and li:
        contact = s.scalar(select(Contact).where(Contact.linkedin_url == li))
    if not contact and company is not None and company.id and full_name:
        contact = s.scalar(select(Contact).where(Contact.company_id == company.id,
                                                 func.lower(Contact.full_name) == full_name.lower()))
    created = contact is None
    if created:
        contact = Contact(full_name=full_name or (email or "").split("@")[0], email=email, linkedin_url=li,
                          title=title, seniority=seniority_of(title), source=source, extra={},
                          company_id=company.id if company is not None else None,
                          email_status="unknown" if email else None)
        s.add(contact)
    else:
        for attr, val in (("email", email), ("linkedin_url", li), ("title", title)):
            if val and not getattr(contact, attr):
                setattr(contact, attr, val)
        if title and not contact.seniority:
            contact.seniority = seniority_of(title)
        if company is not None and not contact.company_id:
            contact.company_id = company.id
    for k in ("phone", "lawful_basis", "email_status"):
        if fields.get(k) and not getattr(contact, k):
            setattr(contact, k, fields[k])
    s.flush()
    if created:
        audit(s, actor, "create", "contact", contact.id, after={"name": contact.full_name, "email": email})
    return contact, created


# ---- leads ---------------------------------------------------------------------------
def get_or_create_lead(s: Session, company: Company, *, contact: Contact | None = None, source: str = "manual",
                       source_url: str | None = None, raw: dict | None = None, batch: str | None = None,
                       actor: str = "pipeline") -> tuple[Lead, bool]:
    """One lead per company. A second sighting adds a source row instead of a duplicate lead."""
    lead = s.scalar(select(Lead).where(Lead.company_id == company.id))
    created = lead is None
    if created:
        lead = Lead(company_id=company.id, stage=Stage.NEW, score_breakdown={},
                    primary_contact_id=contact.id if contact else None)
        s.add(lead)
        s.flush()
        audit(s, actor, "create", "lead", lead.id, after={"company": company.name, "source": source})
    elif contact and not lead.primary_contact_id:
        lead.primary_contact_id = contact.id
    known = s.scalar(select(LeadSource.id).where(LeadSource.lead_id == lead.id, LeadSource.source == source,
                                                 LeadSource.source_url == source_url)) if source_url else None
    if not known:
        s.add(LeadSource(lead_id=lead.id, source=source, source_url=source_url, raw=raw or {},
                         import_batch_id=batch))
    s.flush()
    return lead, created


def get_lead(s: Session, lead_id: int) -> Lead | None:
    return s.scalar(select(Lead).where(Lead.id == lead_id).options(
        selectinload(Lead.company), selectinload(Lead.primary_contact),
        selectinload(Lead.sources), selectinload(Lead.notes)))


def set_stage(s: Session, lead: Lead, target: Stage | str, *, actor: str, reason: str = "",
              force: bool = False) -> Lead:
    before = lead.stage
    new = check_transition(before, target, force=force)
    if new != before:
        lead.stage = new
        if new in (Stage.LOST, Stage.WON):
            lead.next_action_at, lead.next_action = None, None
        audit(s, actor, "stage", "lead", lead.id, before={"stage": str(before)},
              after={"stage": str(new), "reason": reason, "forced": force})
        s.flush()
    return lead


def set_score(s: Session, lead: Lead, score: int, breakdown: dict, reason: str, *, actor: str = "pipeline") -> None:
    audit(s, actor, "score", "lead", lead.id, before={"score": lead.score}, after={"score": score})
    lead.score, lead.score_breakdown, lead.qualification_reason = int(score), breakdown, reason
    s.flush()


def add_note(s: Session, lead: Lead, body: str, *, author: str) -> Note:
    note = Note(lead_id=lead.id, author=author, body=body.strip())
    s.add(note)
    s.flush()
    return note


def search_leads(s: Session, *, q: str | None = None, stage: Stage | str | None = None,
                 min_score: int | None = None, limit: int = 20, offset: int = 0) -> list[Lead]:
    stmt = select(Lead).join(Company).options(selectinload(Lead.company), selectinload(Lead.primary_contact))
    if q:
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(or_(func.lower(Company.name).like(like), Company.domain.like(like),
                              func.lower(Company.industry).like(like)))
    if stage:
        stmt = stmt.where(Lead.stage == Stage(stage))
    if min_score is not None:
        stmt = stmt.where(Lead.score >= min_score)
    stmt = stmt.order_by(Lead.score.desc().nulls_last(), Lead.created_at.desc()).limit(min(limit, 200)).offset(offset)
    return list(s.scalars(stmt))


def pipeline_counts(s: Session) -> dict[str, int]:
    rows = s.execute(select(Lead.stage, func.count()).group_by(Lead.stage)).all()
    return {str(stage): n for stage, n in rows}


# ---- suppression ---------------------------------------------------------------------
def suppress(s: Session, value: str, reason: str, *, actor: str) -> None:
    v = value.strip().lower()
    kind = "linkedin" if "linkedin.com" in v else ("domain" if v.startswith("@") else "email")
    if not s.scalar(select(Suppression.id).where(Suppression.value == v)):
        s.add(Suppression(value=v, kind=kind, reason=reason))
        audit(s, actor, "suppress", "suppression", None, after={"value": v, "reason": reason})
        s.flush()


def is_suppressed(s: Session, *values: str | None) -> bool:
    checks: set[str] = set()
    for v in values:
        if not v:
            continue
        v = v.strip().lower()
        checks.add(v)
        if "@" in v and "/" not in v:
            checks.add("@" + v.rsplit("@", 1)[1])
    return bool(checks) and s.scalar(select(Suppression.id).where(Suppression.value.in_(checks))) is not None


# ---- serialization -------------------------------------------------------------------
def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


def company_dict(c: Company) -> dict[str, Any]:
    return {"id": c.id, "name": c.name, "domain": c.domain, "website": c.website, "industry": c.industry,
            "size_band": c.size_band, "business_model": c.business_model, "country": c.country,
            "linkedin_url": c.linkedin_url, "description": c.description}


def contact_dict(c: Contact | None) -> dict[str, Any] | None:
    if c is None:
        return None
    return {"id": c.id, "name": c.full_name, "title": c.title, "seniority": c.seniority, "email": c.email,
            "email_status": c.email_status, "linkedin_url": c.linkedin_url, "company_id": c.company_id}


def lead_dict(lead: Lead, *, detail: bool = False) -> dict[str, Any]:
    d: dict[str, Any] = {"id": lead.id, "stage": str(lead.stage), "score": lead.score,
                         "service_fit": lead.service_fit, "company": company_dict(lead.company),
                         "contact": contact_dict(lead.primary_contact),
                         "next_action": lead.next_action, "next_action_at": _iso(lead.next_action_at),
                         "do_not_contact": lead.do_not_contact, "updated_at": _iso(lead.updated_at)}
    if detail:
        d["qualification_reason"] = lead.qualification_reason
        d["score_breakdown"] = lead.score_breakdown
        d["sources"] = [{"source": x.source, "url": x.source_url, "imported_at": _iso(x.imported_at)}
                        for x in lead.sources]
        d["notes"] = [{"author": n.author, "body": n.body, "at": _iso(n.created_at)} for n in lead.notes]
    return d


def many(items: Iterable[Lead]) -> list[dict[str, Any]]:
    return [lead_dict(x) for x in items]
