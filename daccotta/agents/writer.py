"""Writer: draft the first email and a LinkedIn connection note for each RESEARCHED lead."""
from __future__ import annotations

from pydantic import BaseModel, Field

from ..db import DRAFTED, RESEARCHED
from .base import Context, Result, for_each_lead, prompt


class Draft(BaseModel):
    subject: str = Field(description="under 7 words, lowercase is fine, no clickbait")
    body: str = Field(description="under 120 words, plain text, no links except the website")
    linkedin_note: str = Field(description="under 280 characters")


def run(ctx: Context, batch: int) -> Result:
    system = prompt("writer", company=ctx.company_brief(),
                    unsubscribe=ctx.settings.get("sending.unsubscribe_line", ""))

    def work(lead: dict) -> None:
        d = ctx.llm.json(
            "writer", system,
            f"TO: {lead['contact_name'] or 'the founder'} ({lead['contact_title']}) at {lead['company']}\n"
            f"THEY POSTED: {lead['role_title']} on {lead['platform']}\nRESEARCH: {lead['pain_hook']}\n"
            f"SERVICE: {lead['service_fit']}\nCASE STUDY TO MENTION: {lead['case_study'] or 'none'}",
            Draft, max_tokens=700,
        )
        ctx.db.update_lead(lead["lead_id"], status=DRAFTED, email_subject=d.subject.strip(),
                           email_body=d.body.strip(), linkedin_note=d.linkedin_note.strip(), error="")

    return for_each_lead(ctx, "writer", ctx.db.leads_with_status(RESEARCHED, batch), work)
