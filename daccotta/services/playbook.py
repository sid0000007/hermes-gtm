"""The playbook: the owner's standing instructions and numbers.

Nothing operational is hardcoded: how many leads to shortlist, how many to research per run,
weekly targets, what the agent may do on its own. Each value is set once, usually by the
orchestrator agent asking the owner in plain words, and stored with the owner's own words.
An unset value is never guessed: the planner turns it into a question for the owner.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..crm import repo
from ..crm.models import PlaybookEntry

AUTONOMY_LEVELS = ("ask", "auto")


def _int_range(lo: int, hi: int) -> Callable[[Any], int]:
    def check(v: Any) -> int:
        n = int(v)
        if not lo <= n <= hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return n
    return check


def _float_range(lo: float, hi: float) -> Callable[[Any], float]:
    def check(v: Any) -> float:
        x = float(v)
        if not lo <= x <= hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return x
    return check


def _str_list(v: Any) -> list[str]:
    if isinstance(v, str):
        v = [x for x in v.split(",")]
    if not isinstance(v, list):
        raise ValueError("must be a list of words")
    return [str(x).strip() for x in v if str(x).strip()]


def _text(v: Any) -> str:
    s = str(v).strip()
    if not s:
        raise ValueError("can't be empty")
    return s[:1000]


def _sheet_list(v: Any) -> list[str]:
    import re as _re

    items = _str_list(v)
    for u in items:
        if not _re.search(r"docs\.google\.com/spreadsheets/d/[A-Za-z0-9_-]{20,}", u):
            raise ValueError(f"{u!r} isn't a Google Sheets link")
    return items


def _autonomy(v: Any) -> str:
    s = str(v).strip().lower()
    if s not in AUTONOMY_LEVELS:
        raise ValueError(f"must be one of {AUTONOMY_LEVELS}")
    return s


def _targets(v: Any) -> dict[str, int]:
    if not isinstance(v, dict):
        raise ValueError("must map a stage to a weekly number, e.g. {\"qualified\": 15}")
    allowed = {"new_leads", "qualified", "researched", "proposals", "outreach_drafts", "meetings"}
    out = {}
    for k, n in v.items():
        if k not in allowed:
            raise ValueError(f"unknown target {k!r}; use {sorted(allowed)}")
        out[k] = _int_range(0, 10_000)(n)
    return out


def _pricing(v: Any) -> dict[str, str]:
    if not isinstance(v, dict) or not v:
        raise ValueError('must map a service to a price range, e.g. {"AI Automation": "$1,500-3,000"}')
    out = {}
    for k, price in v.items():
        k, price = str(k).strip(), str(price).strip()
        if not k or not price or not any(ch.isdigit() for ch in price):
            raise ValueError(f"{k or '?'}: give a price range with numbers, e.g. \"$1,500-3,000\"")
        out[k] = price[:60]
    return out


def _searches(v: Any) -> list[dict[str, str]]:
    if not isinstance(v, list) or not v:
        raise ValueError('must be a list like [{"platform": "linkedin", "query": "automation engineer"}]')
    out = []
    for x in v[:20]:
        if not isinstance(x, dict) or str(x.get("platform", "")).lower() not in ("linkedin", "wellfound", "cutshort"):
            raise ValueError("each search needs a platform: linkedin, wellfound or cutshort")
        q = str(x.get("query", "")).strip()
        if not q or len(q) > 80:
            raise ValueError("each search needs a short query")
        out.append({"platform": str(x["platform"]).lower(), "query": q,
                    **({"location": str(x["location"]).strip()[:60]} if x.get("location") else {})})
    return out


@dataclass(frozen=True)
class Field:
    key: str
    question: str          # how the agent should ask the owner, in plain words
    check: Callable[[Any], Any]
    needed_for: str        # which decision is blocked while it's unset
    locked: Any = None     # a value the owner can't change (safety rules)


FIELDS: dict[str, Field] = {f.key: f for f in [
    Field("goal", "What's the main sales goal right now? For example: book a few discovery calls a month "
          "with salons and production houses.", _text, "prioritising work"),
    Field("lead_sheets", "Which Google Sheets hold your leads? Paste the links.", _sheet_list,
          "syncing leads from the team's sheets"),
    Field("sheet_sync_every_hours", "How often should I pull new rows from your lead sheet, in hours?",
          _int_range(1, 168), "keeping the CRM in step with the sheet"),
    Field("shortlist_size", "When I give you a shortlist of the best prospects, how many should it have?",
          _int_range(1, 500), "shortlists"),
    Field("research_per_run", "Each time I run, how many of the best new leads should I research in depth? "
          "Research costs a little AI budget per company.", _int_range(0, 100), "research"),
    Field("weekly_targets", "Any weekly numbers you want me to aim for? For example new leads, qualified leads, "
          "proposals, meetings.", _targets, "pacing (scouting more vs. working what we have)"),
    Field("min_score", "What's the lowest score (0 to 100) that still counts as a good lead?", _int_range(0, 100),
          "qualifying leads (falls back to settings.yaml icp.min_score)"),
    Field("focus_industries", "Which industries should I focus on?", _str_list, "scouting and scoring focus"),
    Field("searches", "Which job-board searches should I run? I can suggest some from your ideal customer.",
          _searches, "finding new leads on LinkedIn and Wellfound"),
    Field("focus_regions", "Which countries or cities should I focus on?", _str_list, "scouting focus"),
    Field("exclude", "Anyone I should never go after? Industries, companies or domains.", _str_list,
          "filtering"),
    Field("pricing", "What price ranges do you quote? For example a simple automation, an AI agent, "
          "a web app, a mobile app.", _pricing, "putting prices in proposals"),
    Field("daily_ai_budget_usd", "How much can I spend on AI per day, in dollars?", _float_range(0, 100),
          "research and writing volume"),
    Field("autonomy_import", "When you send me a lead file, may I import it straight away, or check the columns "
          "with you first?", _autonomy, "imports"),
    Field("autonomy_research", "May I research leads on my own, or ask you first each time?", _autonomy,
          "research"),
    Field("autonomy_proposals", "May I prepare proposals on my own, or ask you first?", _autonomy, "proposals"),
    Field("autonomy_outreach", "Outreach always needs your approval.", _autonomy, "sending", locked="ask"),
    Field("check_in", "How often should I check the pipeline on my own (for example every 2 hours, every "
          "morning), or only when you message me?", _text, "scheduled check-ins"),
    Field("standing_instructions", "Anything else I should always keep in mind?", _str_list, "everything"),
]}


class PlaybookError(ValueError):
    pass


def get(s: Session) -> dict[str, Any]:
    stored = {e.key: e for e in s.scalars(select(PlaybookEntry))}
    out: dict[str, Any] = {}
    for key, f in FIELDS.items():
        if f.locked is not None:
            out[key] = f.locked
        elif key in stored:
            out[key] = stored[key].value.get("v")
        else:
            out[key] = None
    return out


def value(s: Session, key: str, default: Any = None) -> Any:
    v = get(s).get(key)
    return default if v is None else v


def missing(s: Session) -> list[dict[str, str]]:
    pb = get(s)
    return [{"key": k, "question": f.question, "blocks": f.needed_for}
            for k, f in FIELDS.items() if pb.get(k) is None and f.locked is None]


def update(s: Session, changes: dict[str, Any], *, actor: str, said: str | None = None) -> dict[str, Any]:
    """Validate and save. `said` keeps the owner's words so the agent can quote them back later."""
    if not changes:
        raise PlaybookError("nothing to change")
    errors, clean = [], {}
    for key, raw in changes.items():
        f = FIELDS.get(key)
        if not f:
            errors.append(f"{key}: unknown setting; settings are {', '.join(FIELDS)}")
        elif f.locked is not None:
            errors.append(f"{key}: fixed at {f.locked!r} (safety rule)")
        elif raw is None:
            clean[key] = None
        else:
            try:
                clean[key] = f.check(raw)
            except (TypeError, ValueError) as e:
                errors.append(f"{key}: {e}")
    if errors:
        raise PlaybookError("; ".join(errors))
    before = get(s)
    for key, v in clean.items():
        row = s.get(PlaybookEntry, key)
        if v is None:
            if row:
                s.delete(row)
            continue
        if key == "standing_instructions" and before.get(key):
            v = list(dict.fromkeys([*before[key], *v]))  # add, don't replace
        if row:
            row.value, row.updated_by, row.said = {"v": v}, actor, said
        else:
            s.add(PlaybookEntry(key=key, value={"v": v}, updated_by=actor, said=said))
    s.flush()
    repo.audit(s, actor, "playbook", "playbook", None, before={k: before.get(k) for k in clean},
               after={**clean, "said": said})
    return get(s)


def remove_instruction(s: Session, text: str, *, actor: str) -> dict[str, Any]:
    current = value(s, "standing_instructions", [])
    kept = [x for x in current if x.strip().lower() != text.strip().lower()]
    if len(kept) == len(current):
        raise PlaybookError(f"no standing instruction matches {text!r}")
    row = s.get(PlaybookEntry, "standing_instructions")
    if kept:
        row.value, row.updated_by = {"v": kept}, actor
    else:
        s.delete(row)
    s.flush()
    repo.audit(s, actor, "playbook", "playbook", None, before={"standing_instructions": current},
               after={"standing_instructions": kept})
    return get(s)
