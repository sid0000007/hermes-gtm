"""Find a company's website and a public contact email, without a search engine.

1. Guess likely addresses from the name (acme.com, acme.ai, acme.io, acmegroup.com ...).
2. Accept a guess only if its homepage loads, isn't a parked / for-sale page, and names the company
   (in the title or the first part of the page). Otherwise nothing is saved: a wrong website is worse
   than none.
3. On the accepted site, read the homepage, contact and about pages for e-mail addresses on the
   company's own domain (hello@, contact@, a founder's address...). Saved as a contact with
   email_status "public_on_site".
4. Re-score; a nurture lead that now clears the bar moves to qualified.
"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlparse

import requests
from sqlalchemy import select

from ..browser import UA, emails_in, html_to_text
from ..config import Settings
from ..crm import repo
from ..crm.models import Company, Contact, Lead
from ..crm.session import session_scope
from ..crm.stages import Stage

log = logging.getLogger("daccotta.enrich")
SUFFIXES = r"\b(inc|llc|ltd|limited|pvt|private|corp|corporation|co|company|gmbh|plc|sa|bv|ag|pte|llp)\b\.?"
TLDS = [".com", ".ai", ".io", ".co", ".in", ".app", ".dev", ".tech", ".so"]
PARKED = re.compile(r"domain (is )?for sale|buy this domain|parked (free|domain)|hugedomains|sedo\.com|dan\.com|"
                    r"godaddy|this domain (name )?(may be|is) for sale|domain has expired|coming soon", re.I)
BAD_EMAIL = re.compile(r"^(no-?reply|donotreply|privacy|legal|abuse|postmaster|jobs?|careers?|hr|recruit\w*|"
                       r"press|media|billing|invoices?|security|gdpr|dpo|webmaster|support)@", re.I)
GOOD_EMAIL = re.compile(r"^(hello|hi|contact|info|team|founders?|ceo|sales|partnerships?|business|bd)@", re.I)


def words_of(name: str) -> list[str]:
    n = re.sub(r"\(.*?\)", " ", name.lower())
    n = re.sub(SUFFIXES, " ", n)
    n = re.sub(r"[^a-z0-9& ]+", " ", n).replace("&", " and ")
    return [w for w in n.split() if w]


def candidates(name: str) -> list[str]:
    ws = words_of(name)
    if not ws or (len(ws) == 1 and len(ws[0]) <= 3):  # "Arc", "Box": far too ambiguous to guess
        return []
    joined, hyph = "".join(ws), "-".join(ws)
    bases = [joined, hyph] if len(ws) > 1 else [joined]
    if ws[-1] in ("ai", "labs", "technologies", "tech", "software", "group", "solutions", "systems", "digital",
                  "studio", "studios", "health", "app", "hq") and len(ws) > 1:
        bases.append("".join(ws[:-1]))
    out = []
    for b in bases:
        if len(b) < 2 or len(b) > 40:
            continue
        for t in TLDS:
            out.append(b + t)
        if ws[-1] == "ai":
            out.insert(0, "".join(ws[:-1]) + ".ai")
        out += [f"get{b}.com", f"{b}hq.com", f"try{b}.com"]
    seen, uniq = set(), []
    for d in out:
        if d not in seen:
            seen.add(d)
            uniq.append(d)
    return uniq[:24]


def _get(url: str, timeout: int = 8) -> requests.Response | None:
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=timeout, allow_redirects=True)
    except requests.RequestException:
        return None
    if r.status_code >= 400 or "html" not in r.headers.get("content-type", "html"):
        return None
    return r


def names_company(name: str, title: str, text: str, domain: str) -> bool:
    ws = [w for w in words_of(name) if len(w) > 2 or len(words_of(name)) == 1]
    if not ws:
        return False
    if len(words_of(name)) == 1:  # one-word names are common words too: the site's own title must say it
        return bool(re.search(rf"\b{re.escape(ws[0])}", title.lower()))
    hay = (title + " " + text[:3000]).lower()
    hay_nospace = re.sub(r"[^a-z0-9]", "", hay)
    joined = "".join(words_of(name))
    if len(joined) >= 4 and joined in hay_nospace:
        return True
    return all(re.search(rf"\b{re.escape(w)}\b", hay) for w in ws)


def verify(domain: str, name: str) -> dict[str, Any] | None:
    r = _get(f"https://{domain}/") or _get(f"http://{domain}/")
    if r is None:
        return None
    final = urlparse(r.url).netloc.lower().removeprefix("www.")
    if final != domain.removeprefix("www."):  # redirected elsewhere: the new address must still carry the name
        label = re.sub(r"[^a-z0-9]", "", final.split(".")[0])
        joined = "".join(words_of(name))
        if not label or (joined not in label and label not in joined):
            return None
    m = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.I | re.S)
    title = html_to_text(m.group(1)) if m else ""
    text = html_to_text(r.text)
    if PARKED.search(title + " " + text[:2000]) or len(text) < 150:
        return None
    if not names_company(name, title, text, final):
        return None
    return {"domain": final, "website": f"https://{final}", "title": title[:200], "html": r.text, "text": text}


def find_site(name: str, workers: int = 6) -> dict[str, Any] | None:
    cands = candidates(name)
    if not cands:
        return None
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(lambda d: verify(d, name), cands))
    for r in results:  # candidates are in preference order
        if r:
            return r
    return None


def find_emails(site: dict[str, Any]) -> list[str]:
    dom = site["domain"]
    pages = [site["html"]]
    for path in ("/contact", "/contact-us", "/about", "/about-us", "/team"):
        if r := _get(f"https://{dom}{path}", timeout=6):
            pages.append(r.text)
    found: list[str] = []
    for html in pages:
        for e in emails_in(html.replace("&#64;", "@").replace("[at]", "@")):
            host = e.split("@")[-1]
            if (host == dom or host.endswith("." + dom)) and not BAD_EMAIL.search(e) and e not in found:
                found.append(e)
    found.sort(key=lambda e: (not GOOD_EMAIL.search(e), len(e)))
    return found[:3]


def enrich_lead(lead_id: int, *, actor: str = "enrich", settings: Settings | None = None) -> dict[str, Any]:
    from .scoring import score_lead

    settings = settings or Settings.load()
    with session_scope() as s:
        lead = repo.get_lead(s, lead_id)
        if lead is None:
            raise ValueError(f"lead {lead_id} not found")
        name, domain = lead.company.name, lead.company.domain
        has_email = bool(lead.primary_contact and lead.primary_contact.email)
    out: dict[str, Any] = {"lead_id": lead_id, "company": name}
    site = None
    if not domain:
        site = find_site(name)
        if site is None:
            out["website"] = None
            out["note"] = "no website found that names this company"
        else:
            with session_scope() as s:
                taken = s.scalar(select(Company.id).where(Company.domain == site["domain"]))
                lead = repo.get_lead(s, lead_id)
                if taken and taken != lead.company_id:
                    out["note"] = f"{site['domain']} already belongs to another company in the CRM"
                    site = None
                else:
                    lead.company.domain, lead.company.website = site["domain"], site["website"]
                    repo.audit(s, actor, "enrich_website", "company", lead.company_id,
                               after={"domain": site["domain"], "title": site["title"]})
                    out["website"] = site["website"]
    else:
        site = verify(domain, name) or {"domain": domain, "html": "", "text": "", "title": ""}
        out["website"] = f"https://{domain}"
    if site and not has_email:
        emails = find_emails(site)
        if emails:
            with session_scope() as s:
                lead = repo.get_lead(s, lead_id)
                existing = s.scalar(select(Contact).where(Contact.email == emails[0]))
                contact = existing or repo.upsert_contact(s, "", company=lead.company, email=emails[0],
                                                          source="website", actor=actor)[0]
                if contact is not None:
                    if contact.email_status in (None, "", "unknown"):
                        contact.email_status = "public_on_site"
                    if not lead.primary_contact_id:
                        lead.primary_contact_id = contact.id
                out["email"] = emails[0]
    with session_scope() as s:
        lead = repo.get_lead(s, lead_id)
        before = lead.score
        r = score_lead(s, lead, settings)
        repo.set_score(s, lead, r.score, {**r.breakdown, "_gaps": r.gaps}, r.reason, actor=actor)
        lead.service_fit = r.service_fit
        from . import playbook

        min_score = int(playbook.value(s, "min_score") or settings.get("icp.min_score", 60))
        if lead.stage in (Stage.NURTURE, Stage.NEW) and r.score >= min_score and not r.disqualified:
            repo.set_stage(s, lead, Stage.QUALIFIED, actor=actor, reason=f"score {r.score} after enrichment")
        out.update(score_before=before, score_after=r.score, stage=str(lead.stage))
    return out


def leads_to_enrich(s, limit: int) -> list[int]:
    """Open leads missing a website or an email, best score first, not tried in the last 30 days."""
    from datetime import datetime, timedelta, timezone

    from ..crm.models import AuditLog

    recent = select(AuditLog.entity_id).where(AuditLog.action == "enrich_tried",
                                              AuditLog.at >= datetime.now(timezone.utc) - timedelta(days=30))
    q = (select(Lead.id).join(Company, Company.id == Lead.company_id)
         .outerjoin(Contact, Contact.id == Lead.primary_contact_id)
         .where(Lead.stage.in_((Stage.NEW, Stage.NURTURE, Stage.QUALIFIED)), Lead.do_not_contact.is_(False),
                (Company.domain.is_(None)) | (Contact.email.is_(None)), Lead.id.not_in(recent))
         .order_by(Lead.score.desc().nulls_last(), Lead.id).limit(limit))
    return list(s.scalars(q))


def enrich_many(lead_ids: list[int], *, actor: str = "enrich") -> dict[str, Any]:
    found_site, found_email, qualified, results = 0, 0, [], []
    for lid in lead_ids:
        try:
            r = enrich_lead(lid, actor=actor)
        except Exception as e:  # noqa: BLE001 - one bad site must not stop the batch
            r = {"lead_id": lid, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        with session_scope() as s:
            repo.audit(s, actor, "enrich_tried", "lead", lid, after={k: v for k, v in r.items() if k != "lead_id"})
        found_site += bool(r.get("website"))
        found_email += bool(r.get("email"))
        if r.get("stage") == str(Stage.QUALIFIED) and (r.get("score_before") or 0) < (r.get("score_after") or 0):
            qualified.append({"company": r["company"], "score": r["score_after"]})
        results.append(r)
    return {"tried": len(lead_ids), "websites": found_site, "emails": found_email, "now_qualified": qualified,
            "examples": [r for r in results if r.get("website")][:5]}
