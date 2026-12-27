"""Closer: for INTERESTED leads, draft a reply offering the $0 consultation with the booking
link, plus a prep brief for whoever takes the call. A human approves before it is sent."""
from __future__ import annotations

from pydantic import BaseModel, Field

from ..db import INTERESTED, REPLY_DRAFTED
from .base import Context, Result, for_each_lead, prompt


class CloserDraft(BaseModel):
    reply_body: str = Field(description="under 90 words, answers what they asked, proposes the $0 consultation")
    meeting_brief: str = Field(description="5 short bullet lines for our team: who, their pain, our angle, case study, questions to ask")


def run(ctx: Context, batch: int) -> Result:
    calendly = ctx.settings.get("company.calendly_url") or ""
    system = prompt("closer", company=ctx.company_brief(),
                    calendly=calendly or "(no booking link yet: ask them for two times that suit them)")

    def work(lead: dict) -> None:
        d = ctx.llm.json(
            "closer", system,
            f"LEAD: {lead['contact_name']} ({lead['contact_title']}) at {lead['company']}\n"
            f"OUR FIRST EMAIL:\n{lead['email_body']}\n\nTHEIR REPLY (summary): {lead['notes']}\n"
            f"THEIR REPLY (snippet): {lead['reply_snippet']}\nRESEARCH: {lead['pain_hook']}\n"
            f"SERVICE: {lead['service_fit']}; CASE STUDY: {lead['case_study']}",
            CloserDraft, max_tokens=700,
        )
        ctx.db.update_lead(lead["lead_id"], status=REPLY_DRAFTED, email_body=d.reply_body.strip(),
                           meeting_brief=d.meeting_brief.strip(), approve="", error="")

    return for_each_lead(ctx, "closer", ctx.db.leads_with_status(INTERESTED, batch), work)
