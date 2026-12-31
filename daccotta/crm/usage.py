"""AI spend recorded in the CRM (llm_usage), with the daily budget from the owner's playbook.
Drop-in for the legacy SQLite DB as the LLM client's usage store."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select

from ..config import Settings
from .models import LlmUsage
from .session import session_scope


class CrmUsage:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or Settings.load()
        self.spent_this_session = 0.0

    def log_llm(self, agent: str, model: str, prompt_tokens: int, completion_tokens: int, cost: float) -> None:
        with session_scope() as s:
            s.add(LlmUsage(agent=agent, model=model, prompt_tokens=prompt_tokens,
                           completion_tokens=completion_tokens, cost_usd=cost))
        self.spent_this_session += cost

    def llm_spend_today(self) -> float:
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        with session_scope() as s:
            return float(s.scalar(select(func.coalesce(func.sum(LlmUsage.cost_usd), 0.0))
                                  .where(LlmUsage.at >= today)) or 0.0)

    def budget_usd(self) -> float:
        from ..services import playbook

        with session_scope() as s:
            pb = playbook.value(s, "daily_ai_budget_usd")
        return float(pb if pb is not None else self.settings.get("limits.daily_llm_budget_usd", 1.0))


def crm_llm(settings: Settings | None = None):
    from ..llm import LLM

    settings = settings or Settings.load()
    return LLM(settings, CrmUsage(settings))
