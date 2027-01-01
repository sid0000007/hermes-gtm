"""What's the state of the pipeline and what should happen next? Deterministic.

The orchestrator agent calls `status()` and `next_actions()` at the start of every check-in,
so its picture of the business always comes from the data, never from memory.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import Settings
from ..crm import repo
from ..crm.models import AuditLog, Draft, Job, Lead, LlmUsage, Proposal
from ..crm.stages import Stage
from . import playbook
from .steps import STEPS


def _week_ago() -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=7)


def status(s: Session) -> dict[str, Any]:
    pb = playbook.get(s)
    since = _week_ago()
    added_week = s.scalar(select(func.count()).select_from(Lead).where(Lead.created_at >= since)) or 0
    qualified_week = s.scalar(select(func.count()).select_from(AuditLog).where(
        AuditLog.action == "stage", AuditLog.at >= since, AuditLog.after["stage"].astext == "qualified")) or 0
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    spend_today = float(s.scalar(select(func.coalesce(func.sum(LlmUsage.cost_usd), 0.0))
                                 .where(LlmUsage.at >= today)) or 0.0)
    targets = pb.get("weekly_targets") or {}
    progress = {}
    for key, actual in (("new_leads", added_week), ("qualified", qualified_week)):
        if key in targets:
            progress[key] = {"this_week": actual, "target": targets[key], "on_track": actual >= targets[key]}
    last_run = s.scalar(select(AuditLog.at).where(AuditLog.actor == "orchestrator").order_by(AuditLog.at.desc()))
    return {
        "by_stage": repo.pipeline_counts(s),
        "this_week": {"new_leads": added_week, "qualified": qualified_week},
        "targets": progress,
        "pending_approvals": s.scalar(select(func.count()).select_from(Draft).where(Draft.status == "pending")) or 0,
        "jobs_needing_owner": [{"key": j.idempotency_key, "error": j.last_error} for j in
                               s.scalars(select(Job).where(Job.status == "needs_human").limit(10))],
        "ai_spend_today_usd": round(spend_today, 4),
        "ai_budget_today_usd": pb.get("daily_ai_budget_usd") or Settings.load().get("limits.daily_llm_budget_usd"),
        "steps": {name: step.describe() for name, step in STEPS.items()},
        "last_orchestrator_activity": last_run.isoformat() if last_run else None,
    }


def next_actions(s: Session) -> list[dict[str, Any]]:
    """Ordered list of what to do. kinds: run (safe to do now), ask_owner (needs approval or an
    answer), blocked (can't happen yet, with the reason), info."""
    pb = playbook.get(s)
    counts = repo.pipeline_counts(s)
    st = status(s)
    out: list[dict[str, Any]] = []

    def add(kind: str, why: str, **extra: Any) -> None:
        out.append({"kind": kind, "why": why, **extra})

    for job in st["jobs_needing_owner"]:
        add("ask_owner", f"A step failed 3 times and needs you: {job['key']} ({job['error']})", topic="failed_job")
    if st["pending_approvals"]:
        add("ask_owner", f"{st['pending_approvals']} outreach draft(s) are waiting for your approval.",
            topic="approvals")

    sheets = pb.get("lead_sheets") or []
    if sheets:
        last = s.scalar(select(AuditLog.at).where(AuditLog.action == "run_step",
                                                  AuditLog.before["step"].astext == "import_sheet")
                        .order_by(AuditLog.at.desc()))
        every = pb.get("sheet_sync_every_hours")
        if every is None and last is not None:
            add("ask_owner", "I've synced your lead sheet once; how often should I keep pulling new rows?",
                topic="playbook", key="sheet_sync_every_hours",
                question=playbook.FIELDS["sheet_sync_every_hours"].question)
        due = last is None or (every and datetime.now(timezone.utc) - last >= timedelta(hours=every))
        if due:
            why = "Your lead sheet hasn't been synced yet." if last is None else \
                f"Time to pull new rows from your lead sheet (every {every}h)."
            blocked = STEPS["import_sheet"].blocked_reason()
            if blocked:
                add("blocked", f"{why} Can't right now: {blocked}.", step="import_sheet")
            elif pb.get("autonomy_import") == "auto":
                add("run", why, step="import_sheet")
            else:
                add("ask_owner", f"{why} May I pull it in? (Read-only: I never edit the sheet.)",
                    step="import_sheet", topic="permission")

    if counts.get(str(Stage.NEW), 0):
        add("run", f"{counts[str(Stage.NEW)]} new lead(s) haven't been scored yet.", step="score")

    from .research import leads_to_research

    from .enrich import leads_to_enrich

    missing = len(leads_to_enrich(s, 5000))
    if missing:
        if pb.get("autonomy_research") == "auto":
            add("run", f"{missing} lead(s) lack a website or an email; finding them (30 per run).", step="enrich",
                params={"limit": 30})
        else:
            add("ask_owner", f"{missing} lead(s) have no website or contact email, so they can't qualify. May I look "
                             "them up (about 30 per run, a few minutes)?", step="enrich", topic="permission",
                params={"limit": 30})

    qualified = len(leads_to_research(s, 1000))  # qualified and not yet researched
    research = STEPS["research"]
    if qualified and pb.get("research_per_run") is None:
        add("ask_owner", f"{qualified} qualified lead(s) are waiting for research, but you haven't said how many to research per run.",
            topic="playbook", key="research_per_run", question=playbook.FIELDS["research_per_run"].question)
    elif qualified and pb.get("research_per_run"):
        if research.blocked_reason():
            add("blocked", f"{qualified} qualified lead(s) are ready for research, but research is "
                           f"{research.blocked_reason()}.", step="research")
        elif pb.get("autonomy_research") == "auto":
            add("run", f"Research the top {pb['research_per_run']} qualified lead(s).", step="research",
                params={"limit": pb["research_per_run"]})
        else:
            add("ask_owner", f"May I research the top {pb['research_per_run']} qualified lead(s)?", step="research",
                topic="permission")

    from .proposal import leads_for_proposal

    ready = len(leads_for_proposal(s, 1000))
    if ready and pb.get("research_per_run"):
        n = min(ready, pb["research_per_run"])
        if STEPS["proposal"].blocked_reason():
            add("blocked", f"{ready} researched lead(s) could get a proposal, but {STEPS['proposal'].blocked_reason()}.",
                step="proposal")
        elif pb.get("autonomy_proposals") == "auto":
            add("run", f"Draft proposals for the top {n} researched lead(s).", step="proposal", params={"limit": n})
        else:
            add("ask_owner", f"{ready} researched lead(s) are ready. May I draft a proposal for the top {n}?",
                step="proposal", topic="permission")
    if (ready or s.scalar(select(func.count()).select_from(Proposal))) and not pb.get("pricing"):
        add("ask_owner", "Proposals need your price ranges before they can go out.", topic="playbook", key="pricing",
            question=playbook.FIELDS["pricing"].question)

    from .conversation import leads_to_draft

    to_draft = len(leads_to_draft(s, 1000))
    if to_draft and pb.get("research_per_run"):
        n = min(to_draft, pb["research_per_run"])
        blocked = STEPS["draft_outreach"].blocked_reason()
        if blocked:
            add("blocked", f"{to_draft} lead(s) have a proposal and a contact, but drafting is {blocked}.",
                step="draft_outreach")
        else:  # outreach autonomy is locked to "ask"
            add("ask_owner", f"{to_draft} lead(s) are ready for a first email. May I draft {n} for you to review? "
                             "Nothing gets sent without your OK.", step="draft_outreach", topic="permission",
                params={"limit": n})

    from ..crm.models import Conversation

    approved = s.scalar(select(func.count()).select_from(Draft).where(Draft.status == "approved")) or 0
    if approved:
        add("ask_owner", f"{approved} approved email(s) are ready to go. Send them now?", step="send",
            topic="permission")
    unclear = s.scalar(select(func.count()).select_from(Draft).where(Draft.status == "check_sent")) or 0
    if unclear:
        add("ask_owner", f"{unclear} email(s) may or may not have gone out (Gmail didn't confirm). Please check your "
                         "Sent folder; I won't resend them until you tell me.", topic="check_sent")
    open_convs = s.scalar(select(func.count()).select_from(Conversation).where(
        Conversation.channel == "email", Conversation.state == "open", Conversation.last_outbound_at.is_not(None))) or 0
    if open_convs:
        blocked = STEPS["inbox"].blocked_reason()
        add("blocked" if blocked else "run", f"Check {open_convs} email conversation(s) for replies"
            + (f", but {blocked}." if blocked else "."), step="inbox")

    from .followup import followups_due

    due = followups_due(s, Settings.load())
    if due["draft"]:
        add("ask_owner", f"{len(due['draft'])} email(s) got no answer yet. May I draft short follow-ups for you to "
                         "review? Nothing gets sent without your OK.", step="followups", topic="permission",
            params={"limit": min(10, len(due["draft"]))})
    if due["give_up"]:
        add("ask_owner", f"{len(due['give_up'])} thread(s) stayed silent after the last follow-up. May I close "
                         "them and move those leads to nurture?", step="followups", topic="permission",
            params={"limit": 0})
    from ..crm.models import Company

    li_only = s.scalar(select(func.count()).select_from(Company).where(Company.linkedin_url.is_not(None),
                                                                        Company.domain.is_(None))) or 0
    if li_only and not STEPS["linkedin_websites"].blocked_reason():
        add("ask_owner", f"{li_only} compan(ies) are known only by their LinkedIn page. May I read their LinkedIn "
                         "About pages in your Chrome for their websites (10 per run, slowly)?",
            step="linkedin_websites", topic="permission", params={"limit": 10})
    contacted = s.scalar(select(func.count()).select_from(Lead).where(Lead.stage.in_(
        (Stage.CONTACTED, Stage.CONVERSATION_STARTED, Stage.INTERESTED)))) or 0
    if contacted and not STEPS["meetings"].blocked_reason():
        add("run", "Look for calls booked through Calendly.", step="meetings")

    targets = pb.get("weekly_targets") or {}
    week = st["this_week"]
    short = "new_leads" in targets and week["new_leads"] < targets["new_leads"]
    if (short or (not counts and not targets)) and not any(a.get("step") == "import_sheet" for a in out):
        gap = f"{week['new_leads']} of {targets['new_leads']} new leads this week" if short else "the pipeline is empty"
        scout_block = STEPS["scout"].blocked_reason()
        if scout_block and "no searches saved" in scout_block and not STEPS["plan_searches"].blocked_reason():
            add("run", f"We need more leads ({gap}) and no job-board searches are agreed yet; suggest some to the "
                       "owner.", step="plan_searches")
        elif scout_block:
            add("ask_owner", f"We need more leads ({gap}). Scouting job boards isn't possible yet "
                             f"({scout_block}); a lead file (CSV/Excel) would help.", topic="more_leads")
        else:
            add("run", f"We need more leads ({gap}); scout the saved job boards.", step="scout")

    # Unanswered playbook questions the owner hasn't covered, most useful first; one at a time.
    asked = {a.get("key") for a in out}
    for m in playbook.missing(s):
        if m["key"] in asked or m["key"] in ("standing_instructions", "focus_regions", "exclude", "min_score",
                                                "sheet_sync_every_hours", "pricing"):
            continue
        add("ask_owner", f"Not set yet: {m['key']} (needed for {m['blocks']}).", topic="playbook",
            key=m["key"], question=m["question"])
        break

    if not any(a["kind"] in ("run", "ask_owner") for a in out):
        add("info", "Nothing needs doing right now.")
    return out
