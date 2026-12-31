"""Explainable lead scoring and qualification. No AI: same inputs, same score, every time.

Each factor returns (value 0-1, why). score = sum(value * weight), weights in settings.yaml
`scoring.weights`. Unknown data is neutral (0.5) and listed as a gap, so a thin record isn't
mistaken for a bad one; research (Phase 3) fills gaps and re-scores.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..crm import repo
from ..crm.models import Lead, LeadSource, Signal
from ..crm.stages import Stage

SENIORITY_VALUE = {"founder": 1.0, "c_level": 1.0, "vp": 0.8, "director": 0.8, "manager": 0.5, "ic": 0.2}
ENGAGED_SOURCES = {"inbound", "linkedin_connection", "referral", "replied", "event", "website_form"}
RECRUITER = re.compile(r"\b(staffing|recruit(ing|ment|ers?)? (agency|firm|partners)|talent (agency|partners)|"
                       r"placement|headhunt)", re.I)
FUNDED = re.compile(r"\b(pre-?seed|seed|series [a-d]|angel|venture|vc[- ]backed|yc|y combinator|funded)\b", re.I)


@dataclass
class ScoreResult:
    score: int
    breakdown: dict[str, dict[str, Any]]
    reason: str
    service_fit: str
    gaps: list[str] = field(default_factory=list)
    disqualified: str | None = None


def _hits(text: str, words: list[str]) -> list[str]:
    t = f" {text.lower()} "
    return [w for w in words if re.search(rf"(?<![a-z]){re.escape(w.lower())}(?![a-z])", t)]


def _text_blob(lead: Lead, signals: list[Signal], sources: list[LeadSource]) -> str:
    c = lead.company
    parts = [c.name, c.industry or "", c.description or "", str((c.extra or {}).get("tech", "")),
             str((c.extra or {}).get("funding", ""))]
    parts += [x.detail for x in signals]
    for src in sources:
        raw = src.raw or {}
        parts += [str(raw.get(k, "")) for k in ("description", "notes", "title", "industry", "tech")]
        parts += [str(v) for v in (raw.get("extra") or {}).values()]
    return " ".join(p for p in parts if p)


def score_lead(s: Session, lead: Lead, settings: Settings) -> ScoreResult:
    from . import playbook

    cfg = dict(settings.get("scoring") or {})
    pb = playbook.get(s)
    if pb.get("focus_industries"):  # the owner's focus adds to the configured target list
        cfg["target_industries"] = list(dict.fromkeys([*pb["focus_industries"], *cfg.get("target_industries", [])]))
    w: dict[str, float] = cfg.get("weights") or {}
    c, contact = lead.company, lead.primary_contact
    signals = list(s.scalars(select(Signal).where(Signal.company_id == c.id)))
    sources = list(lead.sources)
    blob = _text_blob(lead, signals, sources)
    extra = c.extra or {}
    f: dict[str, tuple[float, str]] = {}
    gaps: list[str] = []

    # industry
    industry_text = f"{c.industry or ''} {c.description or ''}"
    if _hits(industry_text, cfg.get("excluded_industries", [])):
        f["industry_fit"] = (0.0, f"excluded industry ({', '.join(_hits(industry_text, cfg['excluded_industries']))})")
    elif hits := _hits(industry_text, cfg.get("target_industries", [])):
        f["industry_fit"] = (1.0, f"target industry ({', '.join(hits[:3])})")
    elif c.industry:
        f["industry_fit"] = (0.35, f"industry '{c.industry}' not in target list")
    else:
        f["industry_fit"] = (0.5, "industry unknown")
        gaps.append("industry")

    # size
    n = extra.get("headcount")
    if n is None and c.size_band:
        n = int(re.findall(r"\d+", c.size_band)[0])
    if n is None:
        f["company_size"] = (0.5, "size unknown")
        gaps.append("company size")
    elif 2 <= n <= 200:
        f["company_size"] = (1.0, f"{c.size_band or n} people: our sweet spot")
    elif n == 1 or 201 <= n <= 500:
        f["company_size"] = (0.6, f"{c.size_band or n} people")
    elif n <= 1000:
        f["company_size"] = (0.3, f"{c.size_band or n} people: large for us")
    else:
        f["company_size"] = (0.05, f"{c.size_band or n} people: enterprise")

    # decision maker
    if contact and contact.seniority:
        v = SENIORITY_VALUE.get(contact.seniority, 0.2)
        f["decision_maker"] = (v, f"{contact.full_name}, {contact.title or contact.seniority}")
    elif contact:
        f["decision_maker"] = (0.3, f"{contact.full_name}, title unknown")
        gaps.append("contact title")
    else:
        f["decision_maker"] = (0.0, "no contact yet")
        gaps.append("decision maker")

    # contactability
    if contact and contact.email and contact.email_status == "verified":
        f["contactability"] = (1.0, "verified email")
    elif contact and contact.email:
        f["contactability"] = (0.8, "email (unverified)")
    elif contact and contact.linkedin_url:
        f["contactability"] = (0.5, "LinkedIn only")
    else:
        f["contactability"] = (0.0, "no way to reach a person yet")

    # activity signals
    recent = datetime.now(timezone.utc) - timedelta(days=90)
    fresh = [x for x in signals if x.observed_at and x.observed_at >= recent]
    if fresh:
        kinds = sorted({x.type for x in fresh})
        f["activity"] = (1.0, f"recent signals: {', '.join(kinds)} ({len(fresh)})")
    elif signals:
        f["activity"] = (0.6, f"older signals ({len(signals)})")
    else:
        f["activity"] = (0.3, "no signals seen yet")
        gaps.append("business signals")

    # tech need
    need = _hits(blob, cfg.get("tech_need_keywords", []))
    if len(need) >= 3:
        f["tech_need"] = (1.0, f"needs we build for: {', '.join(need[:4])}")
    elif need:
        f["tech_need"] = (0.6, f"some need: {', '.join(need)}")
    else:
        f["tech_need"] = (0.3, "no stated tech need yet")
        gaps.append("tech need")

    # budget
    funding = str(extra.get("funding") or "")
    if FUNDED.search(funding) or FUNDED.search(blob):
        f["budget"] = (1.0, f"funded ({(FUNDED.search(funding) or FUNDED.search(blob)).group(0)})")
    elif n is not None and 11 <= n <= 1000:
        f["budget"] = (0.7, "established team, likely has budget")
    elif n == 1:
        f["budget"] = (0.3, "solo business")
    else:
        f["budget"] = (0.5, "budget unknown")

    # engagement
    engaged = sorted({src.source for src in sources if src.source in ENGAGED_SOURCES})
    f["engagement"] = (1.0, f"engaged via {', '.join(engaged)}") if engaged else (0.0, "no engagement yet")

    # outsourcing likelihood
    out_hits = _hits(blob, cfg.get("outsourcing_keywords", []))
    non_tech = bool(_hits(industry_text, [i for i in cfg.get("target_industries", [])
                                          if i not in ("saas", "startup", "fintech", "edtech")]))
    if out_hits:
        f["outsourcing"] = (1.0, f"looking for builders ({', '.join(out_hits[:3])})")
    elif non_tech:
        f["outsourcing"] = (0.9, "non-tech business: unlikely to build in house")
    else:
        f["outsourcing"] = (0.5, "unknown whether they build in house")

    total = sum(f[k][0] * float(w.get(k, 0)) for k in f)
    score = int(round(total))
    disqualified = None
    if lead.do_not_contact or repo.is_suppressed(s, contact.email if contact else None,
                                                 contact.linkedin_url if contact else None):
        score, disqualified = 0, "on the do-not-contact list"
    elif (pb.get("exclude") and (hit := _hits(f"{c.name} {c.domain or ''} {c.industry or ''}", pb["exclude"]))):
        score, disqualified = 0, f"excluded by owner ({', '.join(hit)})"
    elif RECRUITER.search(f"{c.name} {c.industry or ''} {c.description or ''}"):
        score, disqualified = min(score, 20), "recruiter or staffing agency"

    service = cfg.get("default_service", "AI Automation")
    for rule in cfg.get("service_rules", []):
        if _hits(blob, rule.get("keywords", [])):
            service = rule["service"]
            break

    breakdown = {k: {"value": round(v, 2), "weight": w.get(k, 0), "points": round(v * float(w.get(k, 0)), 1),
                     "why": why} for k, (v, why) in f.items()}
    ranked = sorted(breakdown.items(), key=lambda kv: kv[1]["points"], reverse=True)
    strengths = [x["why"] for _, x in ranked if x["value"] >= 0.8][:3]
    weak = [x["why"] for _, x in ranked[::-1] if x["value"] <= 0.3][:2]
    reason = disqualified or "; ".join(
        p for p in [("Strengths: " + ", ".join(strengths)) if strengths else "",
                    ("Gaps: " + ", ".join(weak)) if weak else ""] if p) or "average fit"
    return ScoreResult(score=score, breakdown=breakdown, reason=reason, service_fit=service, gaps=gaps,
                       disqualified=disqualified)


def qualify(s: Session, lead: Lead, settings: Settings, *, actor: str = "scoring") -> ScoreResult:
    """Score, then move a `new` lead to `qualified` or `nurture`. Other stages keep their stage."""
    r = score_lead(s, lead, settings)
    repo.set_score(s, lead, r.score, {**r.breakdown, "_gaps": r.gaps}, r.reason, actor=actor)
    lead.service_fit = r.service_fit
    if lead.stage == Stage.NEW:
        from . import playbook

        min_score = int(playbook.value(s, "min_score") or settings.get("icp.min_score", 60))
        target = Stage.QUALIFIED if r.score >= min_score and not r.disqualified else Stage.NURTURE
        repo.set_stage(s, lead, target, actor=actor, reason=f"score {r.score} (min {min_score})")
    if r.disqualified == "on the do-not-contact list":
        lead.do_not_contact = True
    s.flush()
    return r


def score_leads(s: Session, settings: Settings, *, lead_ids: list[int] | None = None,
                stage: Stage | str | None = Stage.NEW, limit: int = 1000, actor: str = "scoring") -> list[dict]:
    stmt = select(Lead)
    if lead_ids:
        stmt = stmt.where(Lead.id.in_(lead_ids))
    elif stage:
        stmt = stmt.where(Lead.stage == Stage(stage))
    out = []
    for lead in s.scalars(stmt.limit(limit)).all():
        r = qualify(s, lead, settings, actor=actor)
        out.append({"lead_id": lead.id, "company": lead.company.name, "score": r.score, "stage": str(lead.stage),
                    "service_fit": r.service_fit, "reason": r.reason})
    return sorted(out, key=lambda x: x["score"], reverse=True)
