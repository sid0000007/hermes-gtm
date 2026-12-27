"""Researcher: read the company's site and write one specific pain hook plus the best case study."""
from __future__ import annotations

from pydantic import BaseModel, Field

from ..browser import http_text
from ..db import ENRICHED, RESEARCHED
from .base import Context, Result, for_each_lead, prompt


class Research(BaseModel):
    what_they_do: str = Field(description="one sentence")
    pain_hook: str = Field(description="one specific sentence tying their posting to work we could take off their plate")
    case_study: str = Field(description="name of the single most relevant case study, or empty")
    angle: str = Field(description="how Daccotta helps, in one sentence, concrete to them")


def run(ctx: Context, batch: int) -> Result:
    system = prompt("research", company=ctx.company_brief())

    def work(lead: dict) -> None:
        site = ""
        if lead.get("company_domain"):
            try:
                site = http_text(f"https://{lead['company_domain']}", max_chars=8000)
            except Exception:  # noqa: BLE001
                pass
        r = ctx.llm.json(
            "research", system,
            f"COMPANY: {lead['company']} ({lead.get('company_domain') or 'no site'})\n"
            f"THEY POSTED: {lead['role_title']} on {lead['platform']}\nPOSTING SUMMARY: {lead['fit_reason']}\n"
            f"OUR SERVICE THAT FITS: {lead['service_fit']}\nCONTACT: {lead['contact_name']}, {lead['contact_title']}\n\n"
            f"THEIR WEBSITE:\n{site}",
            Research, max_tokens=500,
        )
        ctx.db.update_lead(lead["lead_id"], status=RESEARCHED, pain_hook=f"{r.pain_hook} | Angle: {r.angle}",
                           case_study=r.case_study, error="")

    return for_each_lead(ctx, "research", ctx.db.leads_with_status(ENRICHED, batch), work)
