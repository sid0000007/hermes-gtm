"""Reporter: plain-text summary of the funnel, today's activity and AI spend. Printed to
stdout so a Hermes scheduled job can deliver it to chat as-is. No LLM."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..db import (BOUNCED, DRAFTED, ENRICHED, EXHAUSTED, INTERESTED, LOST, MEETING_PROPOSED, NEEDS_HUMAN, NEW,
                  NO_CONTACT, NOT_INTERESTED, NOT_NOW, QUALIFIED, REJECTED, REPLY_DRAFTED, RESEARCHED, SENT, WON)
from .base import Context, Result

FUNNEL = [NEW, QUALIFIED, ENRICHED, RESEARCHED, DRAFTED, SENT, INTERESTED, REPLY_DRAFTED, MEETING_PROPOSED, WON]
OTHER = [REJECTED, NO_CONTACT, NOT_NOW, NOT_INTERESTED, BOUNCED, EXHAUSTED, LOST, NEEDS_HUMAN]


def summary(ctx: Context, days: int = 1) -> str:
    counts = ctx.db.status_counts()
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    usage = ctx.db.llm_usage_summary(since)
    spend = sum(u["cost_usd"] or 0 for u in usage)
    tokens_in = sum(u["prompt_tokens"] or 0 for u in usage)
    tokens_out = sum(u["completion_tokens"] or 0 for u in usage)
    awaiting = len([l for l in ctx.db.leads_with_status(DRAFTED) if not l.get("approve")])
    awaiting_replies = len([l for l in ctx.db.leads_with_status(REPLY_DRAFTED) if not l.get("approve")])
    failed_runs = [r for r in ctx.db.recent_runs(100) if r["at"] >= since and r["failed"]]

    lines = [f"Daccotta GTM: last {days} day(s)",
             f"Mode: {'LIVE sending' if ctx.sending_enabled else 'DRY RUN (nothing is emailed)'}", "",
             "Pipeline: " + " > ".join(f"{s} {counts.get(s, 0)}" for s in FUNNEL),
             "Other: " + ", ".join(f"{s} {counts.get(s, 0)}" for s in OTHER if counts.get(s)), "",
             f"Emails sent today: {ctx.db.emails_sent_today()} / {ctx.settings.get('limits.daily_emails')}",
             f"Waiting for your approval: {awaiting} first emails, {awaiting_replies} replies to interested leads",
             f"AI: ${spend:.3f} ({tokens_in:,} tokens in / {tokens_out:,} out); "
             f"today ${ctx.db.llm_spend_today():.3f} of ${ctx.settings.get('limits.daily_llm_budget_usd')}"]
    hot = ctx.db.leads_with_status(INTERESTED) + ctx.db.leads_with_status(REPLY_DRAFTED)
    if hot:
        lines += ["", "Interested:"] + [f"- {l['company']}: {l['contact_name']} ({l['contact_email']})" for l in hot[:10]]
    stuck = ctx.db.leads_with_status(NEEDS_HUMAN)
    if stuck:
        lines += ["", f"Needs a human ({len(stuck)}):"] + [f"- {l['company']}: {l['error'][:120]}" for l in stuck[:5]]
    if failed_runs:
        lines += ["", "Agent errors:"] + [f"- {r['at'][11:16]} {r['agent']}: {r['note'][:150]}" for r in failed_runs[:5]]
    return "\n".join(lines)


def run(ctx: Context, batch: int = 0) -> Result:
    print(summary(ctx))
    return Result(processed=1, ok=1)
