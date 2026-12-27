"""Shared context and helpers for agents.

Every agent is `run(ctx, batch) -> Result`. It picks rows with one status, does its job and
writes the next status, so running it twice never repeats work. Failures increment
`attempts`; after `limits.max_attempts` the row goes to NEEDS_HUMAN.
"""
from __future__ import annotations

import json
import traceback
from dataclasses import dataclass, field
from typing import Callable

from ..config import ROOT, Settings
from ..db import DB
from ..llm import LLM, BudgetExceeded


@dataclass
class Result:
    processed: int = 0
    ok: int = 0
    failed: int = 0
    notes: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        extra = f" ({'; '.join(self.notes[:3])})" if self.notes else ""
        return f"processed={self.processed} ok={self.ok} failed={self.failed}{extra}"


class Context:
    def __init__(self, settings: Settings, db: DB, dry_run_override: bool | None = None):
        self.settings = settings
        self.db = db
        self.llm = LLM(settings, db)
        self._mail = None
        self.dry_run_override = dry_run_override

    @property
    def mail(self):
        """Gmail driven through the logged-in Chrome (Browser Harness)."""
        if self._mail is None:
            from ..mail import BrowserGmail

            self._mail = BrowserGmail()
        return self._mail

    @property
    def sending_enabled(self) -> bool:
        if self.dry_run_override is True:
            return False
        return bool(self.settings.get("sending.enabled", False))

    @property
    def max_attempts(self) -> int:
        return int(self.settings.get("limits.max_attempts", 3))

    def company_brief(self) -> str:
        c = self.settings.get("company") or {}
        cases = "\n".join(f"- {x['name']}: {x['summary']} (fits: {', '.join(x.get('fits', []))})"
                          for x in c.get("case_studies", []))
        return (f"Company: {c.get('name')} ({c.get('website')})\n{c.get('pitch', '').strip()}\n"
                f"Services: {', '.join(c.get('services', []))}\nCase studies:\n{cases}")


def prompt(name: str, **values) -> str:
    """Load prompts/<name>.md and fill {{placeholders}}."""
    text = (ROOT / "prompts" / f"{name}.md").read_text()
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
    return text


def for_each_lead(ctx: Context, agent: str, leads: list[dict], work: Callable[[dict], None]) -> Result:
    """Run `work` on each lead; record failures; stop cleanly when the AI budget runs out."""
    res = Result()
    for lead in leads:
        res.processed += 1
        try:
            work(lead)
            res.ok += 1
        except BudgetExceeded as e:
            res.processed -= 1
            res.notes.append(str(e))
            break
        except Exception as e:  # noqa: BLE001 - one bad lead must not stop the batch
            res.failed += 1
            ctx.db.record_failure(lead["lead_id"], f"{agent}: {type(e).__name__}: {e}", ctx.max_attempts)
            res.notes.append(f"{lead['lead_id']}: {e}")
            if ctx.settings.get("debug"):
                traceback.print_exc()
    return res
