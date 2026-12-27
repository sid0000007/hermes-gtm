"""Qualifier: score each NEW lead against the ICP and pick the Daccotta service that fits."""
from __future__ import annotations

from pydantic import BaseModel, Field

from ..browser import http_text
from ..db import NEW, QUALIFIED, REJECTED
from .base import Context, Result, for_each_lead, prompt


class Verdict(BaseModel):
    score: int = Field(ge=0, le=100)
    service_fit: str = Field(description="one of the company's services, or 'none'")
    reason: str = Field(description="one sentence on why")
    company_website: str = Field("", description="the hiring company's own website if stated, else empty")
    is_recruiter_or_agency: bool = False


def run(ctx: Context, batch: int) -> Result:
    icp = ctx.settings.get("icp") or {}
    min_score = int(icp.get("min_score", 60))
    system = prompt("qualify", company=ctx.company_brief(), icp=icp)

    def work(lead: dict) -> None:
        posting_text = ""
        try:
            posting_text = http_text(lead["posting_url"], max_chars=8000)
        except Exception:  # noqa: BLE001 - many boards need a login; the summary still works
            pass
        v = ctx.llm.json(
            "qualify", system,
            f"COMPANY: {lead['company']}\nROLE: {lead['role_title']}\nLOCATION: {lead['location']}\n"
            f"PLATFORM: {lead['platform']}\nSUMMARY: {lead['fit_reason']}\n\nPOSTING PAGE:\n{posting_text}",
            Verdict, max_tokens=400,
        )
        ok = v.score >= min_score and not v.is_recruiter_or_agency and v.service_fit.lower() != "none"
        fields = {"score": v.score, "service_fit": v.service_fit, "fit_reason": v.reason,
                  "status": QUALIFIED if ok else REJECTED, "error": ""}
        if v.company_website and not lead.get("company_domain"):
            from .dedupe import domain_of
            fields["company_domain"] = domain_of(v.company_website)
        ctx.db.update_lead(lead["lead_id"], **fields)

    return for_each_lead(ctx, "qualify", ctx.db.leads_with_status(NEW, batch), work)
