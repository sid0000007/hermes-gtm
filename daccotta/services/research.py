"""Phase 3: company research.

For one lead: read the company's own website (robots.txt respected, human pace), store every page as
Evidence, pick up simple Signals with rules, ask the model for a summary, facts and 3-5 opportunities,
then *check* the answer in code:
- a fact survives only if its quote really appears on the page it cites;
- an "observation" needs valid evidence, otherwise it's downgraded to a hypothesis;
- a hypothesis or needs-validation item needs a question to ask the prospect, otherwise it's dropped.
Results go to research_reports / opportunities, and a readable report.md under workspace/prospects/.
The lead moves qualified -> researching -> qualified and is re-scored with what was found.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..browser import UA, BrowserError, browser_page, html_to_text
from ..config import ROOT, Settings
from ..crm import repo
from ..crm.jobs import reset_job, run_job
from ..crm.models import Evidence, Lead, Opportunity, ResearchReport, Signal
from ..crm.session import session_scope
from ..crm.stages import CLOSED, Stage
from ..crm.usage import crm_llm

log = logging.getLogger("daccotta.research")
SKIP_EXT = re.compile(r"\.(pdf|jpe?g|png|gif|webp|svg|zip|mp4|mp3|docx?|xlsx?|pptx?)(\?|$)", re.I)


# ---- model answer schema -------------------------------------------------------------
class FactOut(BaseModel):
    claim: str
    evidence_id: int
    quote: str
    kind: Literal["fact", "observation"] = "fact"


class OpportunityOut(BaseModel):
    title: str
    description: str
    basis: Literal["observation", "hypothesis", "needs_validation"]
    evidence_ids: list[int] = Field(default_factory=list)
    validation_question: str = ""
    impact_drivers: list[str] = Field(default_factory=list)
    impact: int = Field(3, ge=1, le=5)
    fit: int = Field(3, ge=1, le=5)
    service: str = ""


class ResearchOut(BaseModel):
    summary: str
    facts: list[FactOut] = Field(default_factory=list)
    opportunities: list[OpportunityOut] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)


# ---- crawling ------------------------------------------------------------------------
@dataclass
class Page:
    url: str
    title: str
    text: str
    html: str = ""
    via: str = "http"


@dataclass
class Crawl:
    site: str
    pages: list[Page] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


def site_url(website: str | None, domain: str | None) -> str | None:
    raw = (website or "").strip() or (domain or "").strip()
    if not raw:
        return None
    if not re.match(r"https?://", raw, re.I):
        raw = "https://" + raw
    p = urlparse(raw)
    return f"{p.scheme}://{p.netloc}/" if p.netloc else None


def _robots(site: str, timeout: int) -> RobotFileParser | None:
    rp = RobotFileParser()
    try:
        r = requests.get(urljoin(site, "/robots.txt"), headers={"User-Agent": UA}, timeout=timeout)
    except requests.RequestException:
        return None
    if r.status_code >= 400:
        return None  # no robots.txt: everything allowed
    rp.parse(r.text.splitlines())
    return rp


def _same_site(url: str, site: str) -> bool:
    a, b = urlparse(url).netloc.lower(), urlparse(site).netloc.lower()
    strip = lambda h: h[4:] if h.startswith("www.") else h  # noqa: E731
    return strip(a) == strip(b)


def pick_links(html: str, base: str, site: str, keywords: list[str], limit: int) -> list[str]:
    scored: dict[str, int] = {}
    for href in re.findall(r"""<a\s[^>]*href=["']([^"'#]+)""", html, re.I):
        url = urljoin(base, href.strip()).split("#")[0].rstrip("/")
        if not url.startswith("http") or not _same_site(url, site) or SKIP_EXT.search(url):
            continue
        path = urlparse(url).path.lower().strip("/")
        if not path or path.count("/") > 2:
            continue
        rank = next((i for i, k in enumerate(keywords) if k in path), None)
        if rank is not None:
            scored[url] = min(scored.get(url, 99), rank)
    return [u for u, _ in sorted(scored.items(), key=lambda x: (x[1], len(x[0])))][:limit]


def _title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    return html_to_text(m.group(1))[:300] if m else ""


def crawl(site: str, settings: Settings) -> Crawl:
    cfg = settings.get("research") or {}
    max_pages, max_chars = int(cfg.get("max_pages", 8)), int(cfg.get("max_chars_per_page", 9000))
    delay, timeout = float(cfg.get("delay_seconds", 2)), int(cfg.get("timeout_seconds", 20))
    out = Crawl(site=site)
    robots = _robots(site, timeout)

    def fetch(url: str) -> Page | None:
        if robots is not None and not robots.can_fetch("*", url):
            out.skipped.append({"url": url, "reason": "disallowed by robots.txt"})
            return None
        try:
            r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=timeout)
        except requests.RequestException as e:
            out.skipped.append({"url": url, "reason": f"fetch failed: {type(e).__name__}"})
            return None
        if r.status_code >= 400 or "html" not in r.headers.get("content-type", "html"):
            out.skipped.append({"url": url, "reason": f"HTTP {r.status_code}"})
            return None
        return Page(url=r.url, title=_title(r.text), text=html_to_text(r.text)[:max_chars], html=r.text)

    home = fetch(site)
    if home and len(home.text) < 400 and cfg.get("browser_fallback", True):
        try:  # mostly-JavaScript site: let the real browser render it
            b = browser_page(site, scrolls=2, max_chars=max_chars)
            if len(b.get("text", "")) > len(home.text):
                links = "".join(f'<a href="{l["href"]}">x</a>' for l in b.get("links", []))
                home = Page(url=b.get("url") or site, title=b.get("title", ""), text=b["text"][:max_chars],
                            html=links, via="browser")
        except BrowserError as e:
            out.skipped.append({"url": site, "reason": f"browser fallback unavailable: {str(e)[:120]}"})
    if not home:
        return out
    out.pages.append(home)
    for url in pick_links(home.html, home.url, site, list(cfg.get("page_keywords") or []), max_pages - 1):
        if len(out.pages) >= max_pages:
            break
        time.sleep(delay)
        if (p := fetch(url)) and p.text and all(p.url.rstrip("/") != q.url.rstrip("/") for q in out.pages):
            out.pages.append(p)
    return out


# ---- signals (rules, no model) -------------------------------------------------------
# Detected only from what a page loads (scripts, stylesheets, iframes, generator tag) or links to
# for contact (WhatsApp, booking, forms): never from body text, which often just mentions integrations.
CONTACT_TECH = {"wa.me/", "api.whatsapp.com", "calendly.com", "google.com/forms", "typeform"}
ASSET_RE = re.compile(r"""<(?:script|link|iframe)\s[^>]*?(?:src|href)=["']([^"']+)""", re.I)
GENERATOR_RE = re.compile(r"""<meta\s[^>]*name=["']generator["'][^>]*content=["']([A-Za-z][\w .-]{1,40})""", re.I)
TECH = {"shopify": "Shopify", "wix.com": "Wix", "/wp-content/": "WordPress", "squarespace": "Squarespace",
        "webflow": "Webflow", "hubspot": "HubSpot", "zoho": "Zoho", "calendly.com": "Calendly",
        "typeform": "Typeform", "intercom": "Intercom", "tawk.to": "Tawk.to", "freshdesk": "Freshdesk",
        "razorpay": "Razorpay", "stripe.com": "Stripe", "salesforce": "Salesforce", "zendesk": "Zendesk",
        "wa.me/": "WhatsApp link", "api.whatsapp.com": "WhatsApp link", "google.com/forms": "Google Forms"}
RULES = [
    ("hiring", r"\b(we['’]re hiring|we are hiring|join our team|open positions|current openings)\b",
     "They say they're hiring"),
    ("engagement", r"\b(call us to (book|order|schedule)|book (by|over) (phone|call)|whatsapp us)\b",
     "Bookings or enquiries seem to go through phone or WhatsApp"),
    ("expansion", r"\b(new (branch|location|outlet|store)|now open in|expanding to)\b", "Mentions expansion"),
    ("launch", r"\b(just launched|now live|introducing our new)\b", "Mentions a recent launch"),
]


def extract_signals(pages: list[Page]) -> list[tuple[str, str, int]]:
    """Returns (type, detail, page index)."""
    found: dict[tuple[str, str], int] = {}
    for i, p in enumerate(pages):
        path = urlparse(p.url).path.lower()
        if re.search(r"/(careers|jobs|hiring)\b", path):
            found.setdefault(("hiring", "Has a careers page"), i)
        for typ, pat, detail in RULES:
            if re.search(pat, p.text, re.I):
                found.setdefault((typ, detail), i)
        loaded = " ".join(ASSET_RE.findall(p.html)).lower()
        if gen := GENERATOR_RE.search(p.html):
            found.setdefault(("tech", f"Site built with {gen.group(1).split()[0]}"), i)
        anchors = " ".join(re.findall(r"""<a\s[^>]*href=["']([^"']+)""", p.html, re.I)).lower()
        for needle, name in TECH.items():
            if needle in loaded or (needle in CONTACT_TECH and needle in anchors):
                found.setdefault(("tech", f"Site uses {name}"), i)
    return [(t, d, i) for (t, d), i in found.items()]


# ---- validation ----------------------------------------------------------------------
def _norm(s: str) -> str:
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip().lower()


def validate(out: ResearchOut, pages: dict[int, str], min_quote: int = 12) -> dict[str, Any]:
    """Keep only what the pages support. `pages` maps E number -> page text."""
    normed = {k: _norm(v) for k, v in pages.items()}
    facts, dropped = [], []
    for f in out.facts:
        q = _norm(f.quote)
        if f.evidence_id in normed and len(q) >= min_quote and q in normed[f.evidence_id]:
            facts.append(f)
        else:
            dropped.append({"claim": f.claim, "why": "quote not found on the cited page"})
    opps = []
    for o in out.opportunities:
        ev = [e for e in o.evidence_ids if e in normed]
        o = o.model_copy(update={"evidence_ids": ev})
        if o.basis == "observation" and not ev:
            o = o.model_copy(update={"basis": "hypothesis"})
        if o.basis != "observation" and not o.validation_question.strip():
            dropped.append({"claim": o.title, "why": f"{o.basis} without a question to check it"})
            continue
        opps.append(o)
    opps.sort(key=lambda o: (o.basis != "observation", -(o.impact * o.fit)))
    return {"facts": facts[:15], "opportunities": opps[:5], "dropped": dropped,
            "open_questions": [q for q in out.open_questions if q.strip()][:5]}


# ---- report ----------------------------------------------------------------------------
def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "company"


def prospects_dir() -> Path:
    return ROOT / "workspace" / "prospects"


LABEL = {"observation": "seen on their site", "hypothesis": "hypothesis, to check",
         "needs_validation": "depends on their numbers"}


def render_md(company: str, site: str, summary: str, facts: list[dict], opps: list[dict],
              questions: list[str], sources: list[dict], signals: list[str], dropped: int) -> str:
    L = [f"# {company}", "", f"{site} · researched {datetime.now(timezone.utc):%Y-%m-%d}", "", "## Summary", "",
         summary.strip(), ""]
    if facts:
        L += ["## What their site says", ""]
        L += [f"- {f['claim']} ([{f['ref']}]({f['url']}): \"{f['quote']}\")" for f in facts]
        L.append("")
    if signals:
        L += ["## Signals", ""] + [f"- {x}" for x in signals] + [""]
    L += ["## Opportunities", ""]
    for i, o in enumerate(opps, 1):
        L += [f"### {i}. {o['title']}", "", f"*{LABEL[o['basis']]}* · impact {o['impact']}/5 · fit {o['fit']}/5"
              + (f" · {o['service']}" if o.get("service") else ""), "", o["description"].strip()]
        if o.get("refs"):
            L.append("Evidence: " + ", ".join(o["refs"]))
        if o.get("validation_question"):
            L.append(f"Ask them: {o['validation_question']}")
        if o.get("impact_drivers"):
            L.append("To size it we'd need: " + "; ".join(o["impact_drivers"]))
        L.append("")
    if questions:
        L += ["## Open questions", ""] + [f"- {q}" for q in questions] + [""]
    L += ["## Sources", ""] + [f"- [{s['ref']}] {s['title'] or s['url']}: {s['url']}" for s in sources]
    if dropped:
        L += ["", f"_{dropped} unsupported claim(s) were removed by the checker._"]
    return "\n".join(L) + "\n"


# ---- one lead --------------------------------------------------------------------------
def _about(settings: Settings) -> str:
    c = settings.get("company") or {}
    return f"{c.get('name')} ({c.get('website')}). {(c.get('pitch') or '').strip()}\nServices: " \
           + ", ".join(c.get("services") or [])


def research_lead(lead_id: int, *, actor: str = "research", settings: Settings | None = None,
                  llm=None) -> dict[str, Any]:
    settings = settings or Settings.load()
    with session_scope() as s:
        lead = repo.get_lead(s, lead_id)
        if lead is None:
            raise ValueError(f"lead {lead_id} not found")
        c = lead.company
        company_id, name, site = c.id, c.name, site_url(c.website, c.domain)
        start_stage = lead.stage
        if lead.stage in CLOSED or lead.do_not_contact:
            return {"lead_id": lead_id, "company": name, "skipped": "closed or do-not-contact"}
        if lead.stage in (Stage.NEW, Stage.QUALIFIED, Stage.NURTURE):
            repo.set_stage(s, lead, Stage.RESEARCHING, actor=actor, reason="research started")
    if not site:
        _restore(lead_id, start_stage, actor, "no website to research")
        return {"lead_id": lead_id, "company": name, "skipped": "no website or domain on file"}

    try:
        crawl_res = crawl(site, settings)
        if not crawl_res.pages:
            raise RuntimeError(f"couldn't read {site}: " + "; ".join(x["reason"] for x in crawl_res.skipped[:3]))
        llm = llm or crm_llm(settings)
        spent_before = getattr(llm.db, "spent_this_session", 0.0)
        pages_block = "\n\n".join(f"[E{i}] {p.url}\nTITLE: {p.title}\n{p.text}"
                                  for i, p in enumerate(crawl_res.pages, 1))
        from ..agents.base import prompt

        out = llm.json("research", prompt("company_research", company=str((settings.get("company") or {}).get("name")),
                                         about=_about(settings)),
                       f"PROSPECT: {name} ({site})\n\n{pages_block}", ResearchOut, max_tokens=6000)
        checked = validate(out, {i: p.text for i, p in enumerate(crawl_res.pages, 1)},
                           int((settings.get("research") or {}).get("min_quote_chars", 12)))
        cost = getattr(llm.db, "spent_this_session", 0.0) - spent_before
        return _save(lead_id, company_id, name, site, crawl_res, out, checked, cost,
                     settings.model_for("research"), actor, settings)
    except Exception:
        _restore(lead_id, start_stage, actor, "research failed")
        raise


def _restore(lead_id: int, stage: Stage, actor: str, reason: str) -> None:
    with session_scope() as s:
        lead = repo.get_lead(s, lead_id)
        if lead and lead.stage == Stage.RESEARCHING and stage != Stage.RESEARCHING:
            repo.set_stage(s, lead, stage, actor=actor, reason=reason, force=True)


def _save(lead_id: int, company_id: int, name: str, site: str, crawl_res: Crawl, out: ResearchOut,
          checked: dict[str, Any], cost: float, model: str, actor: str, settings: Settings) -> dict[str, Any]:
    from .scoring import qualify

    with session_scope() as s:
        ev_ids: dict[int, int] = {}
        for i, p in enumerate(crawl_res.pages, 1):
            h = hashlib.sha256(p.text.encode()).hexdigest()
            ev = s.scalar(select(Evidence).where(Evidence.company_id == company_id, Evidence.url == p.url,
                                                 Evidence.content_hash == h))
            if ev is None:
                ev = Evidence(company_id=company_id, url=p.url, title=p.title, snippet=p.text, content_hash=h)
                s.add(ev)
                s.flush()
            ev_ids[i] = ev.id
        sig_lines = []
        for typ, detail, idx in extract_signals(crawl_res.pages):
            sig_lines.append(detail)
            if not s.scalar(select(Signal.id).where(Signal.company_id == company_id, Signal.type == typ,
                                                    Signal.detail == detail)):
                s.add(Signal(company_id=company_id, type=typ, detail=detail, evidence_id=ev_ids[idx + 1]))

        page_ref = {i: (f"E{i}", p.url) for i, p in enumerate(crawl_res.pages, 1)}
        facts = [{"claim": f.claim, "class": f.kind, "quote": f.quote, "evidence_ids": [ev_ids[f.evidence_id]],
                  "ref": page_ref[f.evidence_id][0], "url": page_ref[f.evidence_id][1]} for f in checked["facts"]]
        opps = [{**o.model_dump(), "refs": [page_ref[e][0] for e in o.evidence_ids]} for o in checked["opportunities"]]
        sources = [{"ref": f"E{i}", "url": p.url, "title": p.title} for i, p in enumerate(crawl_res.pages, 1)]
        md = render_md(name, site, out.summary, facts, opps, checked["open_questions"], sources, sig_lines,
                       len(checked["dropped"]))

        version = (s.scalar(select(func.max(ResearchReport.version)).where(ResearchReport.company_id == company_id))
                   or 0) + 1
        report = ResearchReport(company_id=company_id, version=version,
                                status="complete" if opps else "thin", summary_md=md,
                                facts=facts + [{"open_questions": checked["open_questions"],
                                                "dropped": checked["dropped"], "skipped_pages": crawl_res.skipped}],
                                model=model, cost_usd=round(cost, 6))
        s.add(report)
        s.flush()
        for rank, o in enumerate(checked["opportunities"], 1):
            s.add(Opportunity(report_id=report.id, title=o.title[:300], description=o.description,
                              claim_class=o.basis, evidence_ids=[ev_ids[e] for e in o.evidence_ids],
                              service_line=o.service[:100] or None, priority=rank,
                              impact_inputs={"drivers": o.impact_drivers, "impact": o.impact, "fit": o.fit,
                                             "validation_question": o.validation_question}))
        lead = repo.get_lead(s, lead_id)
        if not lead.company.description and out.summary:
            lead.company.description = out.summary.strip()[:2000]
        if lead.stage == Stage.RESEARCHING:
            repo.set_stage(s, lead, Stage.QUALIFIED, actor=actor, reason=f"research v{version} done")
        s.flush()
        before = lead.score
        r = qualify(s, lead, settings, actor=actor)
        repo.audit(s, actor, "research", "lead", lead_id, after={"report_id": report.id, "version": version,
                                                                  "opportunities": len(opps), "facts": len(facts),
                                                                  "cost_usd": round(cost, 4)})
        report_id = report.id

    path = prospects_dir() / slug(name)
    path.mkdir(parents=True, exist_ok=True)
    (path / "report.md").write_text(md)
    log.info("researched", extra={"lead_id": lead_id, "pages": len(crawl_res.pages), "opps": len(opps)})
    return {"lead_id": lead_id, "company": name, "report_id": report_id, "version": version,
            "pages_read": len(crawl_res.pages), "facts_kept": len(facts), "claims_removed": len(checked["dropped"]),
            "opportunities": [{"title": o["title"], "basis": LABEL[o["basis"]], "impact": o["impact"],
                               "fit": o["fit"]} for o in opps],
            "score_before": before, "score_after": r.score, "report_file": str(path / "report.md"),
            "cost_usd": round(cost, 4)}


# ---- batch ------------------------------------------------------------------------------
def leads_to_research(s: Session, limit: int) -> list[int]:
    has_report = select(ResearchReport.company_id).where(ResearchReport.status.in_(("complete", "thin")))
    rows = s.scalars(select(Lead.id).where(Lead.stage == Stage.QUALIFIED, Lead.do_not_contact.is_(False),
                                           Lead.company_id.not_in(has_report))
                     .order_by(Lead.score.desc().nulls_last(), Lead.id).limit(limit))
    return list(rows)


def research_many(lead_ids: list[int], *, refresh: bool = False, actor: str = "research") -> dict[str, Any]:
    from ..llm import BudgetExceeded

    done, failed, skipped = [], [], []
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for lid in lead_ids:
        key = f"research:{lid}:{day}" + (f":{time.time():.0f}" if refresh else "")
        try:
            r = run_job("research", key, lambda lid=lid: research_lead(lid, actor=actor), lead_id=lid)
            if "skipped" in r:
                reset_job(key)  # a skip isn't a result: try again once the reason is gone
                skipped.append(r)
            else:
                done.append(r)
        except BudgetExceeded as e:
            failed.append({"lead_id": lid, "error": str(e)})
            break
        except Exception as e:  # noqa: BLE001 - one bad site must not stop the batch
            failed.append({"lead_id": lid, "error": f"{type(e).__name__}: {str(e)[:300]}"})
    return {"researched": done, "skipped": skipped, "failed": failed,
            "cost_usd": round(sum(r.get("cost_usd", 0) for r in done), 4)}
