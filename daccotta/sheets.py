"""Google Sheet mirror. Tabs: Leads, Outreach, Suppression, Runs, Config.

Each round: pull_human_edits() copies the team's columns (approve, human_status, notes)
and Config overrides into the pipeline, then push() rewrites the tabs from SQLite.
Whole-tab writes are one API call each, which keeps us far below Sheets quotas.
"""
from __future__ import annotations

from typing import Any

from .config import env, secret_path
from .db import DB, HUMAN_COLUMNS, LEAD_COLUMNS, rows_as_table

OUTREACH_COLUMNS = ["id", "lead_id", "kind", "to_email", "subject", "body", "dry_run", "sent_at", "gmail_thread_id"]
SUPPRESSION_COLUMNS = ["email", "reason", "added_at"]
RUN_COLUMNS = ["id", "at", "agent", "processed", "ok", "failed", "note"]
CONFIG_HELP = [
    ["key", "value", "what it does"],
    ["paused", "no", "yes = the orchestrator does nothing (kill switch)"],
    ["sending.enabled", "no", "yes = really send emails; no = dry run"],
    ["pipeline.require_approval", "yes", "yes = only send drafts with approve = yes"],
    ["limits.daily_emails", "30", "max emails per day, first touches + follow-ups"],
    ["limits.daily_llm_budget_usd", "1.00", "max AI spend per day in USD"],
    ["limits.scrape_runs_per_day", "2", "how many scraping rounds per day"],
    ["pipeline.batch_size", "10", "rows each agent handles per round"],
    ["icp.min_score", "60", "leads scoring below this are rejected"],
    ["company.calendly_url", "", "booking link the closer sends to interested leads"],
]


class Sheet:
    def __init__(self):
        import gspread  # imported lazily so offline commands work without Google deps configured

        key_file = secret_path("GOOGLE_SERVICE_ACCOUNT_FILE")
        if not key_file or not key_file.exists():
            raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_FILE is missing; see README 'Google Sheet access'")
        self.gc = gspread.service_account(filename=str(key_file))
        self.book = self.gc.open_by_key(env("GOOGLE_SHEET_ID", required=True))

    def _tab(self, title: str, cols: int = 26):
        import gspread

        try:
            return self.book.worksheet(title)
        except gspread.WorksheetNotFound:
            return self.book.add_worksheet(title=title, rows=1000, cols=cols)

    def init(self) -> None:
        """Create the pipeline's tabs with headers. Never touches tabs that already hold data,
        and never touches any other tab in the spreadsheet."""
        for title, header in (
            ("Leads", LEAD_COLUMNS),
            ("Outreach", OUTREACH_COLUMNS),
            ("Suppression", SUPPRESSION_COLUMNS),
            ("Runs", RUN_COLUMNS),
            ("Config", None),
        ):
            ws = self._tab(title, len(header) if header else 3)
            if ws.get_all_values():
                continue
            ws.update(values=[header] if header else CONFIG_HELP, range_name="A1")
        self._tab("Leads").freeze(rows=1, cols=2)

    def config_overrides(self) -> dict[str, str]:
        rows = self._tab("Config", 3).get_all_values()
        return {r[0].strip(): (r[1] if len(r) > 1 else "") for r in rows[1:] if r and r[0].strip()}

    def set_config(self, key: str, value: str) -> None:
        ws = self._tab("Config", 3)
        rows = ws.get_all_values()
        for i, r in enumerate(rows, start=1):
            if r and r[0].strip() == key:
                ws.update_cell(i, 2, value)
                return
        ws.append_row([key, value, ""])

    def pull_human_edits(self, db: DB) -> int:
        """Copy approve / human_status / notes from the sheet into SQLite. Returns rows changed."""
        values = self._tab("Leads", len(LEAD_COLUMNS)).get_all_values()
        if len(values) < 2:
            return 0
        header = values[0]
        idx = {name: i for i, name in enumerate(header)}
        if "lead_id" not in idx:
            return 0
        changed = 0
        for row in values[1:]:
            get = lambda c: row[idx[c]].strip() if c in idx and idx[c] < len(row) else ""  # noqa: E731
            lead_id = get("lead_id")
            if not lead_id:
                continue
            current = db.get_lead(lead_id)
            if not current:
                continue
            edits = {c: get(c) for c in HUMAN_COLUMNS if get(c) != (current.get(c) or "")}
            if edits:
                db.update_lead(lead_id, **edits)
                changed += 1
        return changed

    def push(self, db: DB) -> None:
        self._write("Leads", [LEAD_COLUMNS] + rows_as_table(db.all_leads(), LEAD_COLUMNS))
        self._write("Outreach", [OUTREACH_COLUMNS] + rows_as_table(db.outreach_rows(), OUTREACH_COLUMNS))
        self._write("Suppression", [SUPPRESSION_COLUMNS] + rows_as_table(db.suppression_rows(), SUPPRESSION_COLUMNS))
        self._write("Runs", [RUN_COLUMNS] + rows_as_table(db.recent_runs(300), RUN_COLUMNS))

    def _write(self, title: str, values: list[list[Any]]) -> None:
        ws = self._tab(title, max(len(values[0]), 3))
        first = ws.acell("A1").value
        if first and first != values[0][0]:
            # A tab with this name exists but isn't ours: never overwrite someone's data.
            raise RuntimeError(f"Tab {title!r} exists with other data (A1={first!r}); rename it and rerun init-sheet")
        needed_rows = max(len(values) + 50, 100)
        if ws.row_count < needed_rows or ws.col_count < len(values[0]):
            ws.resize(rows=max(ws.row_count, needed_rows), cols=max(ws.col_count, len(values[0])))
        # Sheets caps a cell at 50k characters.
        safe = [[str(v)[:49000] for v in row] for row in values]
        ws.update(values=safe, range_name="A1", value_input_option="RAW")
        if ws.row_count > len(safe):  # clear leftovers below, e.g. after rows were removed
            ws.batch_clear([f"A{len(safe) + 1}:{_col(ws.col_count)}{ws.row_count}"])


def _col(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s
