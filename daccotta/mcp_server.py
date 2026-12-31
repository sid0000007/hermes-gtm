"""MCP server: the CRM tools Hermes uses. Runs over stdio (`daccotta mcp`), started by Hermes.

Tools return plain JSON-able dicts. Errors come back as {"error": "..."} so the agent can
recover instead of crashing the turn. Nothing here sends a message to a prospect: sending
is a separate, approval-gated path (Phase 6).
"""
from __future__ import annotations

import logging
from typing import Any

from mcp.server.mcpserver import MCPServer

from .crm import repo
from .crm.session import session_scope
from .crm.stages import Stage, TransitionError, allowed_next
from .logs import setup_logging

log = logging.getLogger("daccotta.mcp")

server = MCPServer(
    name="daccotta",
    instructions=(
        "Daccotta's sales CRM (PostgreSQL). Use these tools to look up, create and update leads, "
        "companies and contacts, and to move leads through the sales stages. Lead ids are integers. "
        "Stage changes are validated; if a move is refused, the error lists the allowed stages."
    ),
)
ACTOR = "hermes"


def _err(e: Exception) -> dict[str, Any]:
    log.warning("tool error", extra={"error": f"{type(e).__name__}: {e}"})
    return {"error": f"{type(e).__name__}: {e}"}


@server.tool()
def lead_search(query: str = "", stage: str = "", min_score: int = -1, limit: int = 20) -> dict[str, Any]:
    """Find leads by company name, domain or industry. Optional: stage (e.g. 'qualified'),
    min_score (0-100), limit (max 200). Sorted by score, best first."""
    try:
        with session_scope() as s:
            leads = repo.search_leads(s, q=query or None, stage=stage or None,
                                      min_score=None if min_score < 0 else min_score, limit=limit)
            return {"count": len(leads), "leads": repo.many(leads)}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def lead_get(lead_id: int) -> dict[str, Any]:
    """Everything about one lead: company, contact, score with breakdown, sources, notes,
    and the stages it may move to next."""
    try:
        with session_scope() as s:
            lead = repo.get_lead(s, lead_id)
            if not lead:
                return {"error": f"lead {lead_id} not found"}
            return {**repo.lead_dict(lead, detail=True), "allowed_next_stages": sorted(allowed_next(lead.stage))}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def lead_create(company_name: str, website: str = "", contact_name: str = "", contact_email: str = "",
                contact_title: str = "", contact_linkedin: str = "", source: str = "manual",
                source_url: str = "") -> dict[str, Any]:
    """Add a lead (or find the existing one: one lead per company, matched by domain, LinkedIn
    URL or name). Returns the lead and whether it was newly created."""
    try:
        with session_scope() as s:
            company, _ = repo.upsert_company(s, company_name, domain=website or None, website=website or None,
                                             actor=ACTOR)
            contact = None
            if contact_name or contact_email or contact_linkedin:
                contact, _ = repo.upsert_contact(s, contact_name, company=company, email=contact_email or None,
                                                 title=contact_title or None, linkedin_url=contact_linkedin or None,
                                                 source=source, actor=ACTOR)
            lead, created = repo.get_or_create_lead(s, company, contact=contact, source=source,
                                                    source_url=source_url or None, actor=ACTOR)
            return {"created": created, "lead": repo.lead_dict(repo.get_lead(s, lead.id))}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def stage_set(lead_id: int, stage: str, reason: str = "") -> dict[str, Any]:
    """Move a lead to another sales stage. Stages: new, researching, qualified, proposal_prepared,
    outreach_pending_approval, contacted, conversation_started, interested, discovery_meeting,
    proposal_discussion, negotiation, won, lost, nurture. Always give a short reason."""
    try:
        with session_scope() as s:
            lead = repo.get_lead(s, lead_id)
            if not lead:
                return {"error": f"lead {lead_id} not found"}
            before = str(lead.stage)
            repo.set_stage(s, lead, Stage(stage), actor=ACTOR, reason=reason)
            return {"lead_id": lead_id, "from": before, "to": str(lead.stage)}
    except (TransitionError, ValueError) as e:
        return _err(e)
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def note_add(lead_id: int, text: str) -> dict[str, Any]:
    """Attach a note to a lead (context from a call, a decision, anything worth remembering)."""
    try:
        with session_scope() as s:
            lead = repo.get_lead(s, lead_id)
            if not lead:
                return {"error": f"lead {lead_id} not found"}
            n = repo.add_note(s, lead, text, author=ACTOR)
            return {"note_id": n.id, "lead_id": lead_id}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def pipeline_report() -> dict[str, Any]:
    """How many leads are in each sales stage."""
    try:
        with session_scope() as s:
            counts = repo.pipeline_counts(s)
            return {"total": sum(counts.values()), "by_stage": counts}
    except Exception as e:  # noqa: BLE001
        return _err(e)


# ---- lead intake (Phase 2) ------------------------------------------------------------
@server.tool()
def import_preview(path: str, sheet: str = "") -> dict[str, Any]:
    """Look at a CSV/XLSX lead file before importing: row count, detected column mapping
    (field -> column), unmapped columns and 3 sample rows. Show the mapping to the user and
    ask them to confirm or correct it before calling import_leads."""
    try:
        from .services.ingest import preview_file

        return preview_file(path, sheet or None)
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def import_leads(path: str, mapping: dict[str, str] | None = None, sheet: str = "", save_mapping: bool = True,
                 score: bool = True) -> dict[str, Any]:
    """Import a CSV/XLSX lead file into the CRM, deduplicating against existing companies.
    `mapping` corrects the detected columns, e.g. {"title": "Designation", "phone": ""} ("" unmaps).
    save_mapping=True remembers the mapping for files with the same columns. score=True scores the
    new leads right away and returns the best ones."""
    try:
        from .config import Settings
        from .services.ingest import import_file
        from .services.scoring import score_leads as _score

        rep = import_file(path, overrides=mapping or None, sheet=sheet or None, save=save_mapping, actor=ACTOR)
        out = rep.as_dict()
        if score and rep.lead_ids:
            with session_scope() as s:
                ranked = _score(s, Settings.load(), lead_ids=rep.lead_ids, stage=None, actor=ACTOR)
            out["qualified"] = sum(r["stage"] == "qualified" for r in ranked)
            out["top"] = ranked[:10]
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def score_leads(lead_ids: list[int] | None = None, stage: str = "new") -> dict[str, Any]:
    """Score leads (all leads in `stage`, default 'new', or the given ids). New leads move to
    qualified or nurture. Every score comes with a factor breakdown and a reason."""
    try:
        from .config import Settings
        from .services.scoring import score_leads as _score

        with session_scope() as s:
            ranked = _score(s, Settings.load(), lead_ids=lead_ids or None, stage=None if lead_ids else stage,
                            actor=ACTOR)
        return {"scored": len(ranked), "qualified": sum(r["stage"] == "qualified" for r in ranked),
                "leads": ranked[:50]}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def top_leads(limit: int = 0, stage: str = "qualified") -> dict[str, Any]:
    """The best-scored leads with why they scored that way and their weakest gaps.
    limit=0 uses the owner's shortlist size from the playbook; if that isn't set, the result says
    so and gives the question to ask. stage='' means any open stage."""
    try:
        from .services import playbook

        with session_scope() as s:
            n = limit or playbook.value(s, "shortlist_size")
            if not n:
                return {"needs_input": "shortlist_size", "question": playbook.FIELDS["shortlist_size"].question}
            leads = repo.search_leads(s, stage=stage or None, limit=int(n), min_score=0)
            rows = []
            for l in leads:
                d = repo.lead_dict(l)
                d["reason"] = l.qualification_reason
                d["gaps"] = (l.score_breakdown or {}).get("_gaps", [])
                rows.append(d)
            return {"size": int(n), "count": len(rows), "leads": rows}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def sheet_preview(url: str = "", tabs: list[str] | None = None) -> dict[str, Any]:
    """Look at a Google Sheet of leads before importing (read-only, through the owner's signed-in
    Chrome): its tabs, row counts, detected column mapping per tab and sample rows. url='' uses the
    first sheet in the playbook's lead_sheets. To import, use run_step("import_sheet")."""
    try:
        from .services import playbook
        from .services.sheet_import import preview_sheet

        if not url:
            with session_scope() as s:
                url = (playbook.value(s, "lead_sheets") or [""])[0]
        if not url:
            return {"needs_input": "lead_sheets", "question": playbook.FIELDS["lead_sheets"].question}
        return preview_sheet(url, tabs)
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def research_get(lead_id: int) -> dict[str, Any]:
    """The latest research on a lead's company: summary, checked facts with their sources, ranked
    opportunities (each labelled seen-on-site / hypothesis / depends-on-their-numbers), open questions
    and the report file. To research, use run_step("research", {"lead_ids": [...]})."""
    try:
        from sqlalchemy import select as _select

        from .crm.models import Evidence, Opportunity, ResearchReport
        from .services.research import LABEL, prospects_dir, slug

        with session_scope() as s:
            lead = repo.get_lead(s, lead_id)
            if lead is None:
                return {"error": f"lead {lead_id} not found"}
            rep = s.scalar(_select(ResearchReport).where(ResearchReport.company_id == lead.company_id)
                           .order_by(ResearchReport.version.desc()))
            if rep is None:
                return {"lead_id": lead_id, "company": lead.company.name, "researched": False}
            opps = s.scalars(_select(Opportunity).where(Opportunity.report_id == rep.id)
                             .order_by(Opportunity.priority)).all()
            urls = {e.id: e.url for e in s.scalars(_select(Evidence).where(Evidence.company_id == lead.company_id))}
            facts = [f for f in rep.facts if "claim" in f]
            meta = next((f for f in rep.facts if "open_questions" in f), {})
            return {"lead_id": lead_id, "company": lead.company.name, "researched": True, "version": rep.version,
                    "status": rep.status, "at": rep.created_at.isoformat(), "cost_usd": rep.cost_usd,
                    "summary": lead.company.description,
                    "facts": [{"claim": f["claim"], "quote": f["quote"], "source": f["url"]} for f in facts],
                    "opportunities": [{"rank": o.priority, "title": o.title, "description": o.description,
                                       "basis": LABEL.get(o.claim_class, o.claim_class),
                                       "ask_them": o.impact_inputs.get("validation_question"),
                                       "to_size_it": o.impact_inputs.get("drivers"),
                                       "impact": o.impact_inputs.get("impact"), "fit": o.impact_inputs.get("fit"),
                                       "sources": [urls.get(e) for e in o.evidence_ids]} for o in opps],
                    "open_questions": meta.get("open_questions", []),
                    "report_file": str(prospects_dir() / slug(lead.company.name) / "report.md")}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def proposal_get(lead_id: int) -> dict[str, Any]:
    """The latest proposal draft for a lead: title, problem (with its basis), solution, flow steps, phases
    and weeks, price (or 'not set'), impact (only from real numbers), questions to confirm, and the file.
    To draft one, use run_step("proposal", {"lead_id": ...})."""
    try:
        from sqlalchemy import select as _select

        from .crm.models import Proposal

        with session_scope() as s:
            lead = repo.get_lead(s, lead_id)
            if lead is None:
                return {"error": f"lead {lead_id} not found"}
            p = s.scalar(_select(Proposal).where(Proposal.lead_id == lead_id).order_by(Proposal.version.desc()))
            if p is None:
                return {"lead_id": lead_id, "company": lead.company.name, "proposal": None}
            sol = p.solution or {}
            return {"lead_id": lead_id, "company": lead.company.name, "version": p.version, "status": p.status,
                    "title": p.title, "problem": sol.get("problem"), "basis": sol.get("basis"),
                    "solution": sol.get("solution"), "how_it_works": sol.get("how_it_works"),
                    "phases": sol.get("phases"), "price": sol.get("price") or "not set",
                    "impact": sol.get("impact"), "questions": sol.get("questions"), "file": p.html_path}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def impact_numbers(lead_id: int, numbers: dict[str, float], owner_said: str = "") -> dict[str, Any]:
    """Record REAL numbers for sizing a lead's top opportunity, as the owner or the prospect gave them,
    keyed by the driver names from research_get (e.g. {"bookings per week": 120, "minutes per booking": 6};
    optional "share automated": 0.5). Returns the arithmetic. Never call this with guessed numbers.
    Re-draft the proposal afterwards (run_step "proposal" with refresh) to include them."""
    try:
        from .services.proposal import set_numbers

        return set_numbers(lead_id, numbers, actor=f"owner via {ACTOR}" + (f": {owner_said[:200]}" if owner_said else ""))
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def drafts_list(status: str = "pending", lead_id: int | None = None, limit: int = 20) -> dict[str, Any]:
    """Message drafts waiting for the owner (status pending), or needs_edit / approved / sent / rejected.
    Each has to, subject, the full text (with signature), word count and any check problems."""
    try:
        from sqlalchemy import select as _select

        from .crm.models import Draft
        from .services.conversation import words

        with session_scope() as s:
            q = _select(Draft).where(Draft.status == status)
            if lead_id:
                q = q.where(Draft.lead_id == lead_id)
            rows = s.scalars(q.order_by(Draft.id.desc()).limit(limit)).all()
            return {"drafts": [{"draft_id": d.id, "lead_id": d.lead_id,
                                "company": repo.get_lead(s, d.lead_id).company.name if d.lead_id else None,
                                "kind": d.kind, "to": d.to_address, "subject": d.subject, "text": d.body,
                                "words": words(d.body.split("\n\n")[0]), "problems": d.error, "rating": d.rating}
                               for d in rows]}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def draft_edit(draft_id: int, body: str = "", status: str = "", owner_said: str = "") -> dict[str, Any]:
    """Change a draft the owner commented on: new `body` (message only; signature is kept and the
    rules are re-checked), and/or status "rejected". Approving and sending come with the email phase."""
    try:
        from .config import Settings
        from .crm.models import Draft
        from .services.conversation import check_draft, full_text, pack_context

        settings = Settings.load()
        with session_scope() as s:
            d = s.get(Draft, draft_id)
            if d is None:
                return {"error": f"draft {draft_id} not found"}
            if d.status in ("sent", "approved"):
                return {"error": f"draft {draft_id} is already {d.status}"}
            lead_id, kind = d.lead_id, d.kind
        problems: list[str] = []
        if body:
            ctx = pack_context(lead_id, kind, owner_said)
            problems = check_draft(body, kind, ctx["context"] + " " + owner_said + " " + body, settings,
                                   previous=ctx["previous"])
        with session_scope() as s:
            d = s.get(Draft, draft_id)
            if body:
                d.body, d.error = full_text(body, kind, settings), "; ".join(problems) or None
                d.status = "needs_edit" if problems else "pending"
            if status == "rejected":
                d.status = "rejected"
            repo.audit(s, ACTOR, "draft_edit", "draft", draft_id,
                       after={"status": d.status, "owner_said": owner_said[:300]})
            return {"draft_id": draft_id, "status": d.status, "problems": problems, "text": d.body}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def draft_approve(draft_id: int, owner_said: str) -> dict[str, Any]:
    """Mark ONE draft as approved to send. Only when the owner has just seen this exact draft and clearly
    said yes to it; pass his words in `owner_said`. Never approve on your own, in bulk, or from a
    general instruction. Approved drafts go out with run_step("send")."""
    try:
        from .services.outbox import approve

        return approve(draft_id, actor=f"owner via {ACTOR}", owner_said=owner_said)
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def draft_feedback(draft_id: int, rating: int, reason: str = "") -> dict[str, Any]:
    """Store the owner's rating of a draft (1-5) and why. Drafts rated 4-5 become voice examples for
    future drafts of the same kind."""
    try:
        from .services.conversation import record_feedback

        return record_feedback(draft_id, rating, reason, actor=f"owner via {ACTOR}")
    except Exception as e:  # noqa: BLE001
        return _err(e)


# ---- orchestrator (playbook, planning, steps, schedule) -------------------------------
@server.tool()
def playbook_get() -> dict[str, Any]:
    """The owner's standing instructions and numbers (goal, shortlist size, research per run, weekly
    targets, focus, exclusions, budget, what you may do on your own, check-in schedule), plus the
    questions still unanswered. Read this at the start of every conversation and check-in."""
    try:
        from .services import playbook

        with session_scope() as s:
            return {"playbook": playbook.get(s), "unanswered": playbook.missing(s)}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def playbook_set(changes: dict[str, Any], owner_said: str) -> dict[str, Any]:
    """Save what the owner told you, so you never have to ask again. `changes` maps settings to
    values, e.g. {"shortlist_size": 15, "autonomy_research": "auto", "weekly_targets": {"qualified": 10}}.
    `owner_said` is the owner's own words (quote them). Only save what the owner actually said.
    standing_instructions adds to the list; null clears a setting."""
    try:
        from .services import playbook

        with session_scope() as s:
            return {"saved": list(changes), "playbook": playbook.update(s, changes, actor=ACTOR, said=owner_said)}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def playbook_forget_instruction(text: str) -> dict[str, Any]:
    """Remove one standing instruction (exact text, as listed in playbook_get)."""
    try:
        from .services import playbook

        with session_scope() as s:
            return {"playbook": playbook.remove_instruction(s, text, actor=ACTOR)}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def pipeline_status() -> dict[str, Any]:
    """Where everything stands: leads per stage, this week vs targets, approvals waiting, failed
    steps needing the owner, AI spend today, and which pipeline steps can run right now (and why not)."""
    try:
        from .services import planner

        with session_scope() as s:
            return planner.status(s)
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def next_actions() -> dict[str, Any]:
    """What should happen next, in order. kind=run: do it now with run_step. kind=ask_owner: ask the
    owner (one question at a time, plain words). kind=blocked: explain why it can't happen yet.
    kind=info: nothing to do."""
    try:
        from .services import planner

        with session_scope() as s:
            return {"actions": planner.next_actions(s)}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def list_steps() -> dict[str, Any]:
    """Every pipeline step, what it does, its parameters, and whether it can run now."""
    from .services.steps import STEPS

    return {"steps": [st.describe() for st in STEPS.values()]}


@server.tool()
def run_step(step: str, params: dict[str, Any] | None = None, owner_approved: bool = False) -> dict[str, Any]:
    """Run a pipeline step (see list_steps). Steps the owner hasn't allowed you to do on your own
    refuse unless owner_approved=true, which you may only pass after the owner said yes in this
    conversation. Outreach always needs that yes."""
    try:
        from .services.steps import run_step as _run

        return {"step": step, "result": _run(step, params, actor="orchestrator", owner_approved=owner_approved)}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@server.tool()
def set_check_in(schedule: str) -> dict[str, Any]:
    """Turn your own scheduled check-ins on or off. schedule: 'off', or e.g. 'every 2h', '30m',
    '0 9 * * 1-5' (weekdays 09:00). Only when the owner asked for it. Saves it in the playbook too."""
    try:
        from . import hermes_bridge
        from .services import playbook

        result = hermes_bridge.set_check_in(schedule)
        with session_scope() as s:
            playbook.update(s, {"check_in": schedule}, actor=ACTOR, said=None)
        return result
    except Exception as e:  # noqa: BLE001
        return _err(e)

def main() -> None:
    setup_logging(component="mcp")
    server.run("stdio")


if __name__ == "__main__":
    main()
