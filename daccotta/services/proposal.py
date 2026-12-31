"""Phase 4: solution and proposal.

From a lead's latest research, take one opportunity (the top one by default) and scope a small first
project: problem, solution, how it works (as a flow diagram), integrations, phases with week ranges,
assumptions, risks, questions to confirm, and the free first step.

Guardrails in code:
- the model may not put result numbers in the text (%, money, hours saved, "3x"): such lines are removed;
- a hypothesis is never stated as fact: the problem is labelled with the research basis;
- price comes only from the owner's playbook (`pricing`); otherwise "price not set yet";
- impact is computed only from numbers the owner/prospect gives (`set_numbers`), never estimated.
The diagram is drawn by code (Mermaid) from the steps, so it always renders.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import Settings
from ..crm import repo
from ..crm.jobs import reset_job, run_job
from ..crm.models import Lead, Opportunity, Proposal, ResearchReport
from ..crm.session import session_scope
from ..crm.stages import Stage
from ..crm.usage import crm_llm
from . import playbook
from .research import LABEL, prospects_dir, slug

log = logging.getLogger("daccotta.proposal")


class PhaseOut(BaseModel):
    name: str
    weeks_min: int = Field(ge=1, le=12)
    weeks_max: int = Field(ge=1, le=12)
    deliverables: list[str] = Field(default_factory=list)


class ProposalOut(BaseModel):
    title: str
    problem: str
    solution: str
    how_it_works: list[str] = Field(default_factory=list)
    components: list[str] = Field(default_factory=list)
    integrations: list[str] = Field(default_factory=list)
    phases: list[PhaseOut] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    first_step: str = ""


# ---- guardrails --------------------------------------------------------------------------
RESULT_NUMBER = re.compile(
    r"\d[\d,.]*\s*%|[$€£₹]\s*\d|\b\d[\d,.]*\s*(k|lakh|crore|usd|inr|rs\.?)\b|\brs\.?\s*\d"
    r"|\b\d+(\.\d+)?\s*x\b|\b\d[\d,.]*\s*(hours?|hrs?|minutes?|mins?|days?)\s+(saved|of savings|less|faster|per)"
    r"|\b(save[sd]?|saving|cut|reduce[sd]?|boost|increase[sd]?)\b[^.]{0,30}\b\d", re.I)


def _clean_text(text: str, removed: list[str]) -> str:
    keep = []
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        if RESULT_NUMBER.search(sentence):
            removed.append(sentence)
        elif sentence:
            keep.append(sentence)
    return " ".join(keep)


def _clean_list(items: list[str], removed: list[str]) -> list[str]:
    out = []
    for x in items:
        if RESULT_NUMBER.search(x):
            removed.append(x)
        elif x.strip():
            out.append(x.strip())
    return out


def sanitize(p: ProposalOut, basis: str) -> tuple[ProposalOut, list[str]]:
    removed: list[str] = []
    phases = []
    for ph in p.phases[:4]:
        lo, hi = sorted((ph.weeks_min, ph.weeks_max))
        phases.append(ph.model_copy(update={"weeks_min": lo, "weeks_max": hi,
                                            "deliverables": _clean_list(ph.deliverables, removed)}))
    problem = _clean_text(p.problem, removed)
    if basis != "observation" and not re.search(r"\b(think|may|might|likely|probably|suspect|could)\b", problem, re.I):
        problem = f"What we think may be happening (to confirm with you): {problem}"
    steps = [re.sub(r"\s+", " ", s).strip()[:80] for s in _clean_list(p.how_it_works, removed)][:7]
    return p.model_copy(update={
        "problem": problem, "solution": _clean_text(p.solution, removed), "how_it_works": steps,
        "components": _clean_list(p.components, removed), "integrations": _clean_list(p.integrations, removed),
        "phases": phases, "assumptions": _clean_list(p.assumptions, removed),
        "risks": _clean_list(p.risks, removed), "questions": _clean_list(p.questions, removed),
        "first_step": _clean_text(p.first_step, removed)}), removed


def mermaid(steps: list[str]) -> str:
    if not steps:
        return ""
    esc = lambda t: re.sub(r'["<>{}\[\]|()]', "", t)  # noqa: E731 - mermaid-safe labels
    lines = ["flowchart LR"] + [f'  s{i}["{esc(t)}"]' for i, t in enumerate(steps)]
    lines += [f"  s{i} --> s{i + 1}" for i in range(len(steps) - 1)]
    return "\n".join(lines)


# ---- impact from real numbers only -----------------------------------------------------------
def impact(drivers: list[str], numbers: dict[str, float]) -> dict[str, Any]:
    """Only arithmetic on numbers someone gave us. Reports the time the work takes today when a volume
    and a per-item time are known; never a savings claim."""
    given = {k: float(v) for k, v in (numbers or {}).items() if v is not None}
    missing = [d for d in drivers if d not in given]
    out: dict[str, Any] = {"given": given, "missing": missing}
    vol = next(((k, v) for k, v in given.items() if re.search(r"per (month|week|day)", k, re.I)), None)
    per = next(((k, v) for k, v in given.items() if re.search(r"minute", k, re.I)), None)
    if vol and per:
        factor = 30 if re.search(r"per day", vol[0], re.I) else 4.33 if re.search(r"per week", vol[0], re.I) else 1
        hours = vol[1] * factor * per[1] / 60
        out["time_spent_today_hours_per_month"] = round(hours, 1)
        out["formula"] = f"{vol[0]} ({vol[1]:g}) x {factor:g} x {per[0]} ({per[1]:g}) / 60"
        if (share := given.get("share automated")) is not None:
            out["hours_freed_per_month_if_share_holds"] = round(hours * share, 1)
    return out


# ---- markdown --------------------------------------------------------------------------------
def render_md(company: str, p: ProposalOut, basis: str, service: str, price: str | None, diagram: str,
              imp: dict[str, Any], version: int, calendly: str) -> str:
    wk_lo = sum(ph.weeks_min for ph in p.phases)
    wk_hi = sum(ph.weeks_max for ph in p.phases)
    L = [f"# {p.title}", "", f"For {company} · draft v{version} · {datetime.now(timezone.utc):%Y-%m-%d}", "",
         "## The problem", "", p.problem, "", f"_Basis: {LABEL.get(basis, basis)}_", "",
         "## What we'd build", "", p.solution, ""]
    if diagram:
        L += ["## How it works", "", "```mermaid", diagram, "```", ""]
    if p.components:
        L += ["**Pieces:** " + "; ".join(p.components), ""]
    if p.integrations:
        L += ["**Works with:** " + "; ".join(p.integrations), ""]
    if p.phases:
        L += ["## Plan", "", "| Phase | Weeks | Deliverables |", "|---|---|---|"]
        L += [f"| {ph.name} | {ph.weeks_min}–{ph.weeks_max} | {'; '.join(ph.deliverables)} |" for ph in p.phases]
        L += ["", f"Total: about {wk_lo}–{wk_hi} weeks.", ""]
    L += ["## Investment", "", f"{service}: {price}" if price else
          f"{service}: price not set yet (the owner adds a range before this goes out).", ""]
    L += ["## Impact", ""]
    if "time_spent_today_hours_per_month" in imp:
        L.append(f"From your numbers, this work takes about {imp['time_spent_today_hours_per_month']} hours "
                 f"a month today ({imp['formula']}).")
        if "hours_freed_per_month_if_share_holds" in imp:
            L.append(f"If {imp['given']['share automated']:.0%} of it is automated, that frees about "
                     f"{imp['hours_freed_per_month_if_share_holds']} hours a month.")
    else:
        L.append("We'll size this together with your numbers: " + ("; ".join(imp["missing"]) or "volumes and time per task") + ".")
    L.append("")
    for title, items in (("Assumptions", p.assumptions), ("Risks and how we'd handle them", p.risks),
                         ("Questions to confirm", p.questions)):
        if items:
            L += [f"## {title}", ""] + [f"- {x}" for x in items] + [""]
    if p.first_step:
        L += ["## First step", "", p.first_step + (f" Book a time: {calendly}" if calendly else ""), ""]
    return "\n".join(L)


# ---- one lead ----------------------------------------------------------------------------------
def _about(settings: Settings) -> str:
    c = settings.get("company") or {}
    return f"{c.get('name')} ({c.get('website')}). {(c.get('pitch') or '').strip()}\nServices: " \
           + ", ".join(c.get("services") or [])


def _latest_report(s: Session, company_id: int) -> ResearchReport | None:
    return s.scalar(select(ResearchReport).where(ResearchReport.company_id == company_id,
                                                 ResearchReport.status == "complete")
                    .order_by(ResearchReport.version.desc()))


def build_proposal(lead_id: int, *, rank: int = 1, actor: str = "proposal", settings: Settings | None = None,
                   llm=None) -> dict[str, Any]:
    settings = settings or Settings.load()
    with session_scope() as s:
        lead = repo.get_lead(s, lead_id)
        if lead is None:
            raise ValueError(f"lead {lead_id} not found")
        name = lead.company.name
        rep = _latest_report(s, lead.company_id)
        if rep is None:
            return {"lead_id": lead_id, "company": name, "skipped": "research it first"}
        opps = s.scalars(select(Opportunity).where(Opportunity.report_id == rep.id).order_by(Opportunity.priority)).all()
        opp = next((o for o in opps if o.priority == rank), None)
        if opp is None:
            return {"lead_id": lead_id, "company": name, "skipped": f"no opportunity #{rank} in the research"}
        facts = [f for f in rep.facts if "claim" in f]
        research_txt = (f"SUMMARY: {lead.company.description or ''}\nFACTS FROM THEIR SITE:\n"
                        + "\n".join(f'- {f["claim"]} (quote: "{f["quote"]}")' for f in facts[:25]))
        opp_txt = (f"OPPORTUNITY: {opp.title}\n{opp.description}\nBASIS: {LABEL.get(opp.claim_class, opp.claim_class)}\n"
                   f"CHECK WITH THEM: {opp.impact_inputs.get('validation_question') or '-'}\n"
                   f"SIZING DRIVERS: {', '.join(opp.impact_inputs.get('drivers') or []) or '-'}\n"
                   f"CLOSEST SERVICE: {opp.service_line or lead.service_fit or settings.get('scoring.default_service')}")
        basis, service = opp.claim_class, opp.service_line or lead.service_fit or settings.get("scoring.default_service")
        drivers, opp_id, report_id = list(opp.impact_inputs.get("drivers") or []), opp.id, rep.id
        numbers = dict(opp.impact_result.get("given") or {})
        pricing = playbook.value(s, "pricing") or {}

    from ..agents.base import prompt

    llm = llm or crm_llm(settings)
    spent_before = getattr(llm.db, "spent_this_session", 0.0)
    raw = llm.json("proposal", prompt("proposal", company=str((settings.get("company") or {}).get("name")),
                                      about=_about(settings)),
                   f"PROSPECT: {name}\n\n{research_txt}\n\n{opp_txt}", ProposalOut, max_tokens=2500)
    clean, removed = sanitize(raw, basis)
    cost = getattr(llm.db, "spent_this_session", 0.0) - spent_before
    price = _price_for(pricing, service)
    imp = impact(drivers, numbers)
    diagram = mermaid(clean.how_it_works)

    with session_scope() as s:
        version = (s.scalar(select(func.max(Proposal.version)).where(Proposal.lead_id == lead_id)) or 0) + 1
        md = render_md(name, clean, basis, service, price, diagram, imp, version,
                       str((settings.get("company") or {}).get("calendly_url") or ""))
        path = prospects_dir() / slug(name)
        path.mkdir(parents=True, exist_ok=True)
        f = path / f"proposal-v{version}.md"
        f.write_text(md)
        prop = Proposal(lead_id=lead_id, report_id=report_id, version=version, status="draft", title=clean.title[:300],
                        solution={**clean.model_dump(), "opportunity_id": opp_id, "basis": basis, "service": service,
                                  "price": price, "impact": imp, "removed_lines": removed, "cost_usd": round(cost, 6)},
                        assumptions=clean.assumptions, diagrams={"flow": diagram}, html_path=str(f))
        s.add(prop)
        s.flush()
        lead = repo.get_lead(s, lead_id)
        if lead.stage == Stage.QUALIFIED:
            repo.set_stage(s, lead, Stage.PROPOSAL_PREPARED, actor=actor, reason=f"proposal v{version} drafted")
        repo.audit(s, actor, "proposal", "lead", lead_id, after={"proposal_id": prop.id, "version": version,
                                                                  "opportunity": clean.title, "cost_usd": round(cost, 4)})
        pid = prop.id
    log.info("proposal drafted", extra={"lead_id": lead_id, "version": version})
    return {"lead_id": lead_id, "company": name, "proposal_id": pid, "version": version, "title": clean.title,
            "weeks": f"{sum(p.weeks_min for p in clean.phases)}-{sum(p.weeks_max for p in clean.phases)}",
            "price": price or "not set", "basis": LABEL.get(basis, basis), "lines_removed": len(removed),
            "file": str(f), "cost_usd": round(cost, 4)}


def _price_for(pricing: dict[str, str], service: str | None) -> str | None:
    if not pricing or not service:
        return None
    low = {k.lower(): v for k, v in pricing.items()}
    return low.get(service.lower()) or next((v for k, v in low.items() if k in service.lower() or service.lower() in k),
                                            None)


def set_numbers(lead_id: int, numbers: dict[str, float], *, actor: str, rank: int = 1) -> dict[str, Any]:
    """Store real numbers (from the owner or the prospect) on the lead's opportunity and return the impact."""
    with session_scope() as s:
        lead = repo.get_lead(s, lead_id)
        rep = lead and _latest_report(s, lead.company_id)
        opp = rep and s.scalar(select(Opportunity).where(Opportunity.report_id == rep.id, Opportunity.priority == rank))
        if opp is None:
            raise ValueError("no researched opportunity for this lead")
        given = {**(opp.impact_result.get("given") or {}), **{k: float(v) for k, v in numbers.items()}}
        result = impact(list(opp.impact_inputs.get("drivers") or []), given)
        opp.impact_result = result
        repo.audit(s, actor, "impact_numbers", "lead", lead_id, after={"numbers": numbers})
        return result


# ---- batch -----------------------------------------------------------------------------------
def leads_for_proposal(s: Session, limit: int) -> list[int]:
    researched = select(ResearchReport.company_id).where(ResearchReport.status == "complete")
    has_prop = select(Proposal.lead_id)
    return list(s.scalars(select(Lead.id).where(Lead.stage == Stage.QUALIFIED, Lead.do_not_contact.is_(False),
                                                Lead.company_id.in_(researched), Lead.id.not_in(has_prop))
                          .order_by(Lead.score.desc().nulls_last(), Lead.id).limit(limit)))


def propose_many(lead_ids: list[int], *, rank: int = 1, refresh: bool = False, actor: str = "proposal") -> dict[str, Any]:
    from ..llm import BudgetExceeded

    done, failed, skipped = [], [], []
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for lid in lead_ids:
        key = f"proposal:{lid}:{rank}:{day}" + (f":{time.time():.0f}" if refresh else "")
        try:
            r = run_job("proposal", key, lambda lid=lid: build_proposal(lid, rank=rank, actor=actor), lead_id=lid)
            if "skipped" in r:
                reset_job(key)  # a skip isn't a result: try again once the reason is gone
                skipped.append(r)
            else:
                done.append(r)
        except BudgetExceeded as e:
            failed.append({"lead_id": lid, "error": str(e)})
            break
        except Exception as e:  # noqa: BLE001
            failed.append({"lead_id": lid, "error": f"{type(e).__name__}: {str(e)[:300]}"})
    return {"proposals": done, "skipped": skipped, "failed": failed,
            "cost_usd": round(sum(r.get("cost_usd", 0) for r in done), 4),
            "price_missing": any(r.get("price") == "not set" for r in done)}
