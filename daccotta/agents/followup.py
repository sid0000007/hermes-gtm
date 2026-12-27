"""Follow-up: when a SENT lead's next_action_at passes with no reply, write and send the next
follow-up in the same thread; after the last one, mark the lead EXHAUSTED."""
from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, Field

from ..db import EXHAUSTED, SENT, now_iso
from .base import Context, Result, for_each_lead, prompt
from .sender import NotNow, next_followup_at, send_email, window_open


class FollowUp(BaseModel):
    body: str = Field(description="under 70 words, plain text, adds one new useful thing, no guilt-tripping")


def run(ctx: Context, batch: int) -> Result:
    if not ctx.sending_enabled:
        return Result(notes=["dry run: no follow-ups"])
    if not window_open(ctx):
        return Result(notes=["outside the send window"])
    now = datetime.now(timezone.utc)
    total = len(ctx.settings.get("pipeline.followup_days") or [3, 7, 14])
    due = [l for l in ctx.db.leads_with_status(SENT)
           if l.get("next_action_at") and datetime.fromisoformat(l["next_action_at"]) <= now][:batch]
    system = prompt("followup", company=ctx.company_brief(),
                    unsubscribe=ctx.settings.get("sending.unsubscribe_line", ""))
    stop = {"reason": ""}

    def work(lead: dict) -> None:
        if stop["reason"]:
            return
        n = int(lead.get("followups_sent") or 0)
        if n >= total:
            ctx.db.update_lead(lead["lead_id"], status=EXHAUSTED, next_action_at="")
            return
        f = ctx.llm.json(
            "followup", system,
            f"FOLLOW-UP NUMBER: {n + 1} of {total}\nTO: {lead['contact_name']} at {lead['company']}\n"
            f"FIRST EMAIL:\nSubject: {lead['email_subject']}\n{lead['email_body']}\n\nRESEARCH: {lead['pain_hook']}",
            FollowUp, max_tokens=300,
        )
        try:
            send_email(ctx, lead, f"followup_{n + 1}", lead["email_subject"], f.body.strip(), reply=True)
        except NotNow as e:
            stop["reason"] = str(e)
            return
        ctx.db.update_lead(lead["lead_id"], followups_sent=n + 1, last_contacted_at=now_iso(),
                           next_action_at=next_followup_at(ctx, n + 1) or now_iso(), error="")

    res = for_each_lead(ctx, "followup", due, work)
    if stop["reason"]:
        res.notes.append(stop["reason"])
    return res
