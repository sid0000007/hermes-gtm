"""Orchestrator step: score every `new` CRM lead and move it to qualified or nurture. No AI."""
from __future__ import annotations

from sqlalchemy import func, select

from ..crm.models import Lead
from ..crm.session import session_scope
from ..crm.stages import Stage
from ..services.scoring import score_leads
from .base import Context, Result


def backlog() -> int:
    with session_scope() as s:
        return s.scalar(select(func.count()).select_from(Lead).where(Lead.stage == Stage.NEW)) or 0


def run(ctx: Context, batch: int = 500) -> Result:
    with session_scope() as s:
        rows = score_leads(s, ctx.settings, stage=Stage.NEW, limit=batch or 500, actor="orchestrator")
    qualified = sum(r["stage"] == "qualified" for r in rows)
    return Result(processed=len(rows), ok=len(rows),
                  notes=[f"{qualified} qualified, {len(rows) - qualified} nurture"] if rows else [])
