"""Enricher: find the decision maker and a usable email, using only free sources:
the company's own site and DuckDuckGo results. Optional ZeroBounce check."""
from __future__ import annotations

import re
import time

import requests
from pydantic import BaseModel, Field

from ..browser import emails_in, http_text, web_search
from ..config import env
from ..db import ENRICHED, NO_CONTACT, QUALIFIED
from .base import Context, Result, for_each_lead, prompt
from .dedupe import domain_of

SKIP_DOMAINS = ("linkedin.com", "wellfound.com", "cutshort.io", "angel.co", "glassdoor", "indeed", "naukri",
                "crunchbase.com", "facebook.com", "instagram.com", "x.com", "twitter.com", "youtube.com",
                "tracxn.com", "zoominfo.com", "apollo.io", "ycombinator.com")
GENERIC = ("hello", "hi", "contact", "info", "team", "founders", "sales", "business", "partnerships")


class Contact(BaseModel):
    company_domain: str = Field("", description="the company's own website domain, e.g. acme.ai")
    name: str = Field("", description="best decision maker: founder, CEO, CTO or head of ops/engineering")
    title: str = ""
    linkedin_url: str = ""
    email_on_site: str = Field("", description="that person's email if it appears in the text, else empty")


def run(ctx: Context, batch: int) -> Result:
    system = prompt("enrich")

    def work(lead: dict) -> None:
        company = lead["company"]
        domain = lead.get("company_domain") or ""
        results = web_search(f"{company} {lead.get('location', '')} official website", 6) if not domain else []
        if not domain:
            for r in results:
                d = domain_of(r["url"])
                if d and not any(s in d for s in SKIP_DOMAINS):
                    domain = d
                    break
        site_text, site_emails = "", []
        if domain:
            for path in ("", "/about", "/team", "/contact", "/about-us"):
                try:
                    t = http_text(f"https://{domain}{path}", max_chars=6000)
                    site_text += f"\n--- {domain}{path} ---\n{t}"
                    site_emails += [e for e in emails_in(t) if e.endswith(domain) and e not in site_emails]
                except Exception:  # noqa: BLE001
                    continue
                time.sleep(1)
        people = web_search(f"{company} founder OR CEO OR CTO site:linkedin.com/in", 6)
        snippets = "\n".join(f"- {r['title']} | {r['url']} | {r['snippet']}" for r in people + results)

        c = ctx.llm.json(
            "enrich", system,
            f"COMPANY: {company}\nKNOWN DOMAIN: {domain or 'unknown'}\nROLE THEY POSTED: {lead['role_title']}\n\n"
            f"SEARCH RESULTS:\n{snippets}\n\nEMAILS FOUND ON SITE: {', '.join(site_emails) or 'none'}\n\n"
            f"COMPANY SITE TEXT:\n{site_text[:12000]}",
            Contact, max_tokens=400,
        )
        domain = domain or domain_of(c.company_domain)
        email, confidence = pick_email(c, domain, site_emails)
        if email and env("ZEROBOUNCE_API_KEY"):
            status = verify(email)
            if status == "invalid" and confidence == "pattern":
                email, confidence = "", ""
            elif status == "valid":
                confidence = "verified"
        if not email or ctx.db.is_suppressed(email):
            ctx.db.update_lead(lead["lead_id"], status=NO_CONTACT, company_domain=domain,
                               contact_name=c.name, contact_title=c.title, contact_linkedin=c.linkedin_url,
                               error="no usable email")
            return
        ctx.db.update_lead(lead["lead_id"], status=ENRICHED, company_domain=domain, contact_name=c.name,
                           contact_title=c.title, contact_linkedin=c.linkedin_url, contact_email=email,
                           email_confidence=confidence, error="")

    return for_each_lead(ctx, "enrich", ctx.db.leads_with_status(QUALIFIED, batch), work)


def pick_email(c: Contact, domain: str, site_emails: list[str]) -> tuple[str, str]:
    if c.email_on_site and "@" in c.email_on_site:
        return c.email_on_site.lower(), "on_site"
    first = re.sub(r"[^a-z]", "", (c.name.split() or [""])[0].lower()) if c.name else ""
    if first:
        for e in site_emails:
            if e.split("@")[0].startswith(first):
                return e, "on_site"
    if first and domain:
        return f"{first}@{domain}", "pattern"   # most common pattern at small companies
    for e in site_emails:
        if e.split("@")[0] in GENERIC:
            return e, "generic"
    return (site_emails[0], "on_site") if site_emails else ("", "")


def verify(email: str) -> str:
    """ZeroBounce status: valid / invalid / catch-all / unknown ..."""
    try:
        r = requests.get("https://api.zerobounce.net/v2/validate",
                         params={"api_key": env("ZEROBOUNCE_API_KEY"), "email": email}, timeout=30)
        return (r.json().get("status") or "unknown").lower()
    except Exception:  # noqa: BLE001
        return "unknown"
