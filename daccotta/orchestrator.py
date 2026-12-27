"""Orchestrator: one deterministic round, then exit. No LLM here.

Scheduled every 30 minutes by Hermes (or launchd). Each round:
  1. take a lock so two rounds never overlap
  2. pull the team's edits and Config overrides from the sheet; stop if paused
  3. apply human decisions (WON / LOST / DO_NOT_CONTACT)
  4. run agents nearest the sale first, each on a small batch, within budgets and windows
  5. push everything back to the sheet, log the round, ping the heartbeat
"""
from __future__ import annotations

import fcntl
import time
from contextlib import contextmanager
from typing import Callable

import requests

from .agents import closer, dedupe, enrich, followup, inbox, qualify, research, scout, sender, writer
from .agents.base import Context, Result
from .config import Settings, data_dir, env
from .db import (DB, DRAFTED, ENRICHED, INTERESTED, LOST, NEEDS_HUMAN, NEW, QUALIFIED, RESEARCHED, SENT,
                 SUPPRESSED, TERMINAL, WON)

# Nearest-to-revenue first. (name, module, uses_llm)
ORDER: list[tuple[str, object, bool]] = [
    ("inbox", inbox, True),
    ("closer", closer, True),
    ("sender", sender, False),
    ("followup", followup, True),
    ("writer", writer, True),
    ("research", research, True),
    ("enrich", enrich, True),
    ("qualify", qualify, True),
    ("dedupe", dedupe, False),
    ("scout", scout, True),
]
AGENTS = {name: mod for name, mod, _ in ORDER}


class Locked(RuntimeError):
    pass


@contextmanager
def round_lock():
    path = data_dir() / "orchestrator.lock"
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise Locked("another round is still running") from e
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def load_context(use_sheet: bool = True, dry_run: bool | None = None) -> tuple[Context, object | None, dict]:
    """Settings + sheet overrides + DB. Returns (ctx, sheet or None, overrides)."""
    base = Settings.load()
    db = DB()
    sheet, overrides = None, {}
    if use_sheet:
        from .sheets import Sheet

        sheet = Sheet()
        overrides = sheet.config_overrides()
    settings = base.with_overrides(overrides)
    return Context(settings, db, dry_run_override=dry_run), sheet, overrides


def apply_human_status(ctx: Context) -> int:
    changed = 0
    for lead in ctx.db.all_leads():
        hs = (lead.get("human_status") or "").strip().upper().replace(" ", "_")
        if not hs:
            continue
        target = {"WON": WON, "LOST": LOST, "DO_NOT_CONTACT": SUPPRESSED, "DNC": SUPPRESSED,
                  "RETRY": None}.get(hs, "?")
        if target == "?":
            continue
        if hs == "RETRY" and lead["status"] == NEEDS_HUMAN:
            # Send the lead back to the stage that failed: the stage is named in `error`.
            stage = (lead.get("error") or "").split(":")[0]
            back = {"qualify": NEW, "enrich": QUALIFIED, "research": ENRICHED, "writer": RESEARCHED,
                    "sender": DRAFTED, "closer": INTERESTED, "followup": SENT, "inbox": SENT}.get(stage, NEW)
            ctx.db.update_lead(lead["lead_id"], status=back, attempts=0, error="", human_status="")
            changed += 1
        elif target and lead["status"] != target:
            if target == SUPPRESSED:
                ctx.db.suppress(lead.get("contact_email", ""), "marked do-not-contact by team")
            ctx.db.update_lead(lead["lead_id"], status=target, next_action_at="")
            changed += 1
    return changed


def run_round(use_sheet: bool = True, only: list[str] | None = None, log: Callable[[str], None] = print) -> dict:
    started = time.time()
    with round_lock():
        ctx, sheet, overrides = load_context(use_sheet)
        if str(overrides.get("paused", "")).strip().lower() in ("yes", "y", "true", "1"):
            log("paused from the sheet's Config tab; nothing to do")
            _ping(ok=True)
            return {"paused": True}
        if sheet:
            n = sheet.pull_human_edits(ctx.db)
            if n:
                log(f"pulled team edits on {n} leads")
        if n := apply_human_status(ctx):
            log(f"applied {n} team decisions")

        batch = int(ctx.settings.get("pipeline.batch_size", 10))
        results: dict[str, Result] = {}
        for name, mod, uses_llm in ORDER:
            if only and name not in only:
                continue
            if uses_llm and ctx.llm.budget_left() <= 0:
                results[name] = Result(notes=["skipped: daily AI budget used up"])
                continue
            if name == "scout":
                backlog = len(ctx.db.leads_with_status(NEW)) + ctx.db.count_unprocessed_postings()
                if not only and (backlog > batch * 3 or not scout.due(ctx)):
                    continue
            try:
                res = mod.run(ctx, batch)
            except Exception as e:  # noqa: BLE001 - one agent failing must not stop the round
                res = Result(failed=1, notes=[f"{type(e).__name__}: {e}"])
            results[name] = res
            if res.processed or res.failed or res.notes:
                ctx.db.log_run(name, res.processed, res.ok, res.failed, "; ".join(res.notes))
                log(f"{name:9} {res}")
            if name == "scout" and res.ok:
                results["dedupe_after_scout"] = dedupe.run(ctx, 500)

        if sheet:
            sheet.push(ctx.db)
        failed = sum(r.failed for r in results.values())
        log(f"round done in {time.time() - started:.0f}s; AI spend today ${ctx.db.llm_spend_today():.3f}")
        _ping(ok=failed == 0 or any(r.ok for r in results.values()))
        return {name: str(r) for name, r in results.items()}


def _ping(ok: bool) -> None:
    url = env("HEALTHCHECK_URL")
    if not url:
        return
    try:
        requests.get(url if ok else url.rstrip("/") + "/fail", timeout=10)
    except requests.RequestException:
        pass


__all__ = ["run_round", "load_context", "AGENTS", "Locked", "TERMINAL"]
