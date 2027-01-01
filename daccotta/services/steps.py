"""Pipeline steps the orchestrator agent can run, with honest availability.

Each step says whether it can run right now and, if not, exactly why (missing key, no browser,
not built yet). Later phases register more steps here (research, proposal, drafts, inbox...),
and the orchestrator picks them up without changing its prompt.
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..config import Settings, env
from ..crm import repo
from ..crm.session import session_scope
from . import playbook


@dataclass
class Step:
    name: str
    summary: str
    autonomy_key: str | None          # playbook key deciding ask/auto; None = always safe to run
    params: dict[str, str] = field(default_factory=dict)
    run: Callable[..., dict[str, Any]] | None = None
    check: Callable[[], str | None] = lambda: None   # returns a blocking reason, or None
    phase: int = 2

    def blocked_reason(self) -> str | None:
        if self.run is None:
            return f"not built yet (planned for phase {self.phase})"
        return self.check()

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "summary": self.summary, "params": self.params,
                "available": self.blocked_reason() is None, "blocked_by": self.blocked_reason(),
                "autonomy_setting": self.autonomy_key}


# ---- checks --------------------------------------------------------------------------
def _needs_openrouter() -> str | None:
    return None if env("OPENROUTER_API_KEY") else "OPENROUTER_API_KEY isn't set in the project .env yet"


def _scout_ready() -> str | None:
    if r := _needs_openrouter():
        return r
    from .discovery import saved_searches

    if not saved_searches(Settings.load()):
        return "no searches saved yet (run plan_searches and agree them with the owner)"
    bh = shutil.which("browser-harness") or str(Path.home() / ".local/bin/browser-harness")
    if not Path(bh).exists():
        return "browser-harness isn't installed"
    return None


# ---- runners -------------------------------------------------------------------------
def _score(stage: str = "new", actor: str = "orchestrator") -> dict[str, Any]:
    from .scoring import score_leads

    with session_scope() as s:
        ranked = score_leads(s, Settings.load(), stage=stage, actor=actor)
    return {"scored": len(ranked), "qualified": sum(r["stage"] == "qualified" for r in ranked),
            "best": ranked[:5]}


def _import(path: str, mapping: dict[str, str] | None = None, actor: str = "orchestrator") -> dict[str, Any]:
    from .ingest import import_file

    rep = import_file(path, overrides=mapping, save=True, actor=actor)
    scored = _score(actor=actor) if rep.lead_ids else {"scored": 0, "qualified": 0, "best": []}
    return {**{k: v for k, v in rep.as_dict().items() if k not in ("lead_ids",)}, "scoring": scored}


def _import_sheet(url: str | None = None, tabs: list[str] | None = None,
                  mapping: dict[str, dict[str, str]] | None = None, actor: str = "orchestrator") -> dict[str, Any]:
    from .sheet_import import import_sheet

    with session_scope() as s:
        urls = [url] if url else (playbook.value(s, "lead_sheets") or [])
    if not urls:
        return {"needs_input": "lead_sheets", "question": playbook.FIELDS["lead_sheets"].question}
    results = [import_sheet(u, tabs=tabs, overrides=mapping, actor=actor) for u in urls]
    new_ids = [i for r in results for i in r.pop("lead_ids")]
    scored = _score(actor=actor) if new_ids else {"scored": 0, "qualified": 0, "best": []}
    return {"sheets": results, "leads_created": len(new_ids),
            "leads_existing": sum(r["leads_existing"] for r in results), "scoring": scored}


def _browser_ready() -> str | None:
    bh = shutil.which("browser-harness") or str(Path.home() / ".local/bin/browser-harness")
    return None if Path(bh).exists() else "browser-harness isn't installed"


def _research(lead_ids: list[int] | None = None, limit: int | None = None, refresh: bool = False,
              actor: str = "orchestrator") -> dict[str, Any]:
    from .research import leads_to_research, research_many

    if not lead_ids:
        with session_scope() as s:
            n = limit if limit is not None else playbook.value(s, "research_per_run")
            if n is None:
                return {"needs_input": "research_per_run", "question": playbook.FIELDS["research_per_run"].question}
            lead_ids = leads_to_research(s, int(n))
        if not lead_ids:
            return {"researched": [], "note": "no qualified leads are waiting for research"}
    return research_many([int(i) for i in lead_ids], refresh=refresh, actor=actor)


def _proposal(lead_ids: list[int] | None = None, lead_id: int | None = None, rank: int = 1,
              limit: int | None = None, refresh: bool = False, actor: str = "orchestrator") -> dict[str, Any]:
    from .proposal import leads_for_proposal, propose_many

    ids = list(lead_ids or ([lead_id] if lead_id else []))
    if not ids:
        with session_scope() as s:
            n = limit if limit is not None else playbook.value(s, "research_per_run")
            if n is None:
                return {"needs_input": "research_per_run", "question": playbook.FIELDS["research_per_run"].question}
            ids = leads_for_proposal(s, int(n))
        if not ids:
            return {"proposals": [], "note": "no researched leads are waiting for a proposal"}
    out = propose_many([int(i) for i in ids], rank=int(rank), refresh=refresh, actor=actor)
    if out.get("price_missing"):
        out["ask_owner"] = playbook.FIELDS["pricing"].question
    return out


def _draft_outreach(lead_id: int | None = None, lead_ids: list[int] | None = None, kind: str = "cold",
                    note: str = "", limit: int | None = None, actor: str = "orchestrator") -> dict[str, Any]:
    from .conversation import draft_message, leads_to_draft

    ids = list(lead_ids or ([lead_id] if lead_id else []))
    if not ids:
        with session_scope() as s:
            n = limit if limit is not None else playbook.value(s, "research_per_run")
            if n is None:
                return {"needs_input": "research_per_run", "question": playbook.FIELDS["research_per_run"].question}
            ids = leads_to_draft(s, int(n))
        if not ids:
            return {"drafts": [], "note": "no leads with a proposal and a contact are waiting for a first email"}
    drafts, skipped, failed = [], [], []
    for lid in ids:
        try:
            r = draft_message(int(lid), kind, note=note, actor=actor)
            (skipped if "skipped" in r else drafts).append(r)
        except Exception as e:  # noqa: BLE001
            failed.append({"lead_id": lid, "error": f"{type(e).__name__}: {str(e)[:300]}"})
            if type(e).__name__ == "BudgetExceeded":
                break
    return {"drafts": drafts, "skipped": skipped, "failed": failed,
            "note": "Nothing was sent. Each draft waits for the owner's OK."}


def _study_outreach(sources: list[str] | None = None, limit: int | None = None,
                    actor: str = "orchestrator") -> dict[str, Any]:
    from .patterns import study

    return study(sources, limit)


def _send(limit: int = 10, actor: str = "orchestrator") -> dict[str, Any]:
    from .outbox import send_approved

    return send_approved(limit=int(limit), actor=actor)


def _inbox(actor: str = "orchestrator") -> dict[str, Any]:
    from .inbox import check_replies

    return check_replies(actor=actor)


def _followups(limit: int = 10, actor: str = "orchestrator") -> dict[str, Any]:
    from .followup import run_followups

    return run_followups(limit=int(limit), actor=actor)


def _meetings(days: int = 30, actor: str = "orchestrator") -> dict[str, Any]:
    from .followup import check_meetings

    return check_meetings(days=int(days), actor=actor)


def _plan_searches(actor: str = "orchestrator") -> dict[str, Any]:
    from .discovery import suggest_searches

    return suggest_searches()


def _linkedin_sites(limit: int = 10, actor: str = "orchestrator") -> dict[str, Any]:
    from .discovery import linkedin_websites

    return linkedin_websites(int(limit), actor=actor)


def _discord_import(text: str = "", where: str = "discord", actor: str = "orchestrator") -> dict[str, Any]:
    from .discovery import discord_import

    return discord_import(text, where, actor=actor)


def _gmail_ready() -> str | None:
    if r := _browser_ready():
        return r
    return None if env("SENDER_EMAIL") else "SENDER_EMAIL isn't set in the project .env"


def _enrich(lead_ids: list[int] | None = None, limit: int = 30, actor: str = "orchestrator") -> dict[str, Any]:
    from .enrich import enrich_many, leads_to_enrich

    ids = list(lead_ids or [])
    if not ids:
        with session_scope() as s:
            ids = leads_to_enrich(s, int(limit))
    if not ids:
        return {"tried": 0, "note": "every open lead already has a website and an email, or was tried recently"}
    return enrich_many([int(i) for i in ids], actor=actor)


def _shortlist(size: int | None = None, actor: str = "orchestrator") -> dict[str, Any]:
    with session_scope() as s:
        n = size or playbook.value(s, "shortlist_size")
        if not n:
            return {"needs_input": "shortlist_size",
                    "question": playbook.FIELDS["shortlist_size"].question}
        leads = repo.search_leads(s, stage="qualified", min_score=0, limit=int(n))
        return {"size": int(n), "count": len(leads),
                "leads": [{**repo.lead_dict(l), "reason": l.qualification_reason} for l in leads]}


def _scout(actor: str = "orchestrator") -> dict[str, Any]:
    from ..agents import scout
    from ..orchestrator import load_context

    ctx, _, _ = load_context(use_sheet=False)
    res = scout.run(ctx)
    return {"searches": res.processed, "ok": res.ok, "failed": res.failed, "notes": res.notes}


STEPS: dict[str, Step] = {s.name: s for s in [
    Step("score", "Score every new lead and sort it into qualified or nurture. Free, no AI.", None,
         {"stage": "which stage to score (default new)"}, _score),
    Step("import_file", "Import a CSV/Excel lead file the owner gave, then score it.", "autonomy_import",
         {"path": "file path from the owner", "mapping": "optional column fixes"}, _import),
    Step("import_sheet", "Pull new rows from the team's Google Sheet(s) into the CRM (read-only), then score.",
         "autonomy_import", {"url": "optional; defaults to the playbook's lead_sheets", "tabs": "optional tab names",
                             "mapping": "optional per-tab column fixes"}, _import_sheet, _browser_ready),
    Step("shortlist", "List the best qualified leads (size from the playbook).", None,
         {"size": "optional; defaults to the playbook's shortlist_size"}, _shortlist),
    Step("scout", "Run the saved job-board searches (LinkedIn, Wellfound...) in the owner's Chrome, read-only, at "
         "human pace with daily page caps; stops at any login or security check.", None, {},
         _scout, _scout_ready),
    Step("enrich", "Find missing websites (verified: the site must name the company) and public contact emails "
         "on the company's own site, then re-score. No search engine, no browser.", "autonomy_research",
         {"limit": "how many leads this run (default 30; ~5-25 s each)", "lead_ids": "optional"}, _enrich, phase=3),
    Step("research", "Read a lead's company website, keep only facts quoted from it, find 3-5 opportunities, "
         "write a report and re-score.", "autonomy_research",
         {"lead_ids": "optional; default = the best qualified leads not yet researched",
          "limit": "optional; default = the playbook's research_per_run", "refresh": "true to redo a researched lead"},
         _research, _needs_openrouter, phase=3),
    Step("proposal", "Scope a small first project from a researched lead's top opportunity: problem, solution, "
         "flow diagram, phases and weeks, price from the owner's list, questions to confirm.", "autonomy_proposals",
         {"lead_id": "optional; default = best researched leads without a proposal",
          "rank": "which opportunity (1 = top)", "refresh": "true to draft a new version"},
         _proposal, _needs_openrouter, phase=4),
    Step("draft_outreach", "Write a short message in the owner's voice (cold, followup, reply, objection, "
         "pricing, not_interested, meeting, linkedin_note), checked by code. Never sends.", "autonomy_outreach",
         {"lead_id": "optional; default = leads with a proposal and a contact, no first email yet",
          "kind": "cold (default) / followup / reply / objection / pricing / not_interested / meeting / linkedin_note",
          "note": "optional instruction from the owner for this message"}, _draft_outreach, _needs_openrouter, phase=5),
    Step("study_outreach", "Read how others reach out (Reddit threads, the owner's marketing emails and LinkedIn "
         "messages), read-only in the owner's Chrome, and update the style patterns. Personal details removed.",
         "autonomy_outreach", {"sources": "reddit / gmail / linkedin (default all)", "limit": "items per source"},
         _study_outreach, _browser_ready, phase=5),
    Step("send", "Send the drafts the owner approved, once each, from the owner's Gmail in Chrome, inside the "
         "sending window and daily cap. Dry run while sending is switched off.", "autonomy_outreach",
         {"limit": "max emails this run (default 10)"}, _send, _gmail_ready, phase=6),
    Step("inbox", "Look in Gmail for replies and bounces to our emails, sort them (interested, pricing, no, "
         "unsubscribe...), move the lead and draft an answer for the owner. Sends nothing.", None, {},
         _inbox, _gmail_ready, phase=6),
    Step("followups", "Draft short follow-ups for emails that got no answer (after the configured gaps, e.g. "
         "3, 7, 14 days), for the owner's OK; close threads that stayed silent after the last one. Sends nothing.",
         "autonomy_outreach", {"limit": "max drafts this run (default 10)"}, _followups, _needs_openrouter, phase=8),
    Step("meetings", "Read Calendly booking and cancellation emails in Gmail (read-only); move the matching lead "
         "to discovery_meeting with the call time as its next action.", None,
         {"days": "how far back to look (default 30)"}, _meetings, _gmail_ready, phase=8),
    Step("plan_searches", "Suggest job-board searches (LinkedIn, Wellfound) from the ideal customer and the owner's "
         "focus. Saves nothing: show them to the owner, then save with playbook_set key=searches.", None, {},
         _plan_searches, _needs_openrouter, phase=7),
    Step("linkedin_websites", "For companies known only by their LinkedIn page, read the About page in the owner's "
         "Chrome for their website (slow, human pace; stops at any login or security check).", "autonomy_research",
         {"limit": "companies this run (default 10)"}, _linkedin_sites, _browser_ready, phase=7),
    Step("discord_import", "The owner pastes messages copied from a Discord server; find people asking to hire or "
         "get something built and add them as leads. Discord itself is never automated.", "autonomy_import",
         {"text": "the pasted messages", "where": "server / channel name"}, _discord_import, _needs_openrouter,
         phase=7),
]}


class StepError(RuntimeError):
    pass


def run_step(name: str, params: dict[str, Any] | None = None, *, actor: str = "orchestrator",
             owner_approved: bool = False) -> dict[str, Any]:
    """Run one step. Steps whose autonomy setting is 'ask' (or unset) need owner_approved=True."""
    step = STEPS.get(name)
    if not step:
        raise StepError(f"unknown step {name!r}; steps: {', '.join(STEPS)}")
    if reason := step.blocked_reason():
        raise StepError(f"{name} can't run: {reason}")
    if step.autonomy_key and not owner_approved:
        with session_scope() as s:
            level = playbook.value(s, step.autonomy_key)
        if level != "auto":
            raise StepError(f"{name} needs the owner's OK first (playbook {step.autonomy_key} = {level or 'not set'}); "
                            "ask them, then call again with owner_approved=true")
    result = step.run(**(params or {}), actor=actor)
    with session_scope() as s:
        repo.audit(s, actor, "run_step", "step", None, before={"step": name, "params": params or {}},
                   after={k: v for k, v in result.items() if k in ("scored", "qualified", "leads_created", "leads_existing", "count",
                                                                   "ok", "failed", "needs_input", "cost_usd")}
                   | ({"researched": len(result["researched"])} if isinstance(result.get("researched"), list) else {})
                   | ({"proposals": len(result["proposals"])} if isinstance(result.get("proposals"), list) else {})
                   | ({"drafts": len(result["drafts"])} if isinstance(result.get("drafts"), list) else {})
                   | ({"sent": len(result["sent"])} if isinstance(result.get("sent"), list) else {})
                   | ({k: result[k] for k in ("tried", "websites", "emails") if isinstance(result.get(k), int)})
                   | ({"booked": len(result["booked"])} if isinstance(result.get("booked"), list) else {})
                   | ({"drafted": len(result["drafted"])} if isinstance(result.get("drafted"), list) else {})
                   | ({"new_replies": len(result["new_replies"])} if isinstance(result.get("new_replies"), list) else {})
                   | ({"failed": len(result["failed"])} if isinstance(result.get("failed"), list) else {}))
    return result
