"""Inbox: search Gmail (in the browser) for replies and bounces from every contacted lead,
and classify new replies. One browser session checks the whole batch."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from ..db import BOUNCED, INTERESTED, MEETING_PROPOSED, NOT_INTERESTED, NOT_NOW, SENT
from ..mail import strip_quoted
from .base import Context, Result, for_each_lead, prompt

CLASS_TO_STATUS = {"interested": INTERESTED, "not_now": NOT_NOW, "not_interested": NOT_INTERESTED,
                   "unsubscribe": NOT_INTERESTED}


class ReplyClass(BaseModel):
    label: str = Field(description="interested | not_now | not_interested | unsubscribe | out_of_office | other")
    summary: str = Field(description="one sentence")


def run(ctx: Context, batch: int) -> Result:
    if not ctx.sending_enabled:
        return Result(notes=["dry run: nothing sent, so no inbox to check"])
    leads = [l for l in ctx.db.leads_with_status(SENT) + ctx.db.leads_with_status(MEETING_PROPOSED)
             if l.get("contact_email") and ctx.db.first_contact_at(l["lead_id"])][: max(batch * 2, 20)]
    if not leads:
        return Result()

    items = []
    for l in leads:
        first = int(datetime.fromisoformat(ctx.db.first_contact_at(l["lead_id"])).timestamp()) - 60
        items.append({"email": l["contact_email"], "after": first, "check_bounce": l["status"] == SENT})
    try:
        found = ctx.mail.check(items)
    except Exception as e:  # noqa: BLE001 - Gmail/browser down: try again next round
        return Result(failed=1, notes=[f"inbox check failed: {e}"])
    system = prompt("inbox")

    def work(lead: dict) -> None:
        r = found.get(lead["contact_email"]) or {}
        if r.get("bounced"):
            ctx.db.update_lead(lead["lead_id"], status=BOUNCED, reply_class="bounced", next_action_at="")
            ctx.db.suppress(lead["contact_email"], "bounced")
            return
        reply = r.get("reply")
        if not reply or reply["snippet"] == lead.get("reply_snippet"):
            return  # nothing new
        text = strip_quoted(reply["text"]) or reply["snippet"]
        c = ctx.llm.json("inbox", system, f"OUR EMAIL SUBJECT: {lead['email_subject']}\n\nTHEIR REPLY:\n{text[:3000]}",
                         ReplyClass, max_tokens=200)
        label = c.label.strip().lower()
        fields = {"reply_class": label, "reply_snippet": reply["snippet"],
                  "notes": (lead.get("notes") + " | " if lead.get("notes") else "") + f"Reply: {c.summary}"}
        if label in CLASS_TO_STATUS:
            fields["status"] = CLASS_TO_STATUS[label]
            fields["next_action_at"] = ""
        if label in ("not_interested", "unsubscribe"):
            ctx.db.suppress(lead["contact_email"], label)
        ctx.db.update_lead(lead["lead_id"], **fields)

    return for_each_lead(ctx, "inbox", leads, work)
