"""Local SQLite store: the pipeline's working database.

The Google Sheet is a mirror the team reads and edits. The pipeline owns most columns;
the team owns HUMAN_COLUMNS, which are pulled from the sheet at the start of every round.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import data_dir

# ---- Lead lifecycle -------------------------------------------------------------------
NEW = "NEW"
QUALIFIED = "QUALIFIED"
REJECTED = "REJECTED"
ENRICHED = "ENRICHED"
NO_CONTACT = "NO_CONTACT"
RESEARCHED = "RESEARCHED"
DRAFTED = "DRAFTED"
SENT = "SENT"                      # first email out; follow-ups tracked by followups_sent
INTERESTED = "INTERESTED"
NOT_NOW = "NOT_NOW"
NOT_INTERESTED = "NOT_INTERESTED"
BOUNCED = "BOUNCED"
REPLY_DRAFTED = "REPLY_DRAFTED"    # closer drafted a reply with the booking link
MEETING_PROPOSED = "MEETING_PROPOSED"
EXHAUSTED = "EXHAUSTED"            # whole sequence sent, no reply
WON = "WON"
LOST = "LOST"
NEEDS_HUMAN = "NEEDS_HUMAN"
SUPPRESSED = "SUPPRESSED"

TERMINAL = {REJECTED, NO_CONTACT, NOT_INTERESTED, BOUNCED, EXHAUSTED, WON, LOST, SUPPRESSED}

# Column order is the sheet's column order.
LEAD_COLUMNS = [
    "lead_id", "status", "approve", "human_status", "notes",       # team-facing first
    "score", "company", "company_domain", "role_title", "platform", "posting_url",
    "location", "posted_at", "service_fit", "fit_reason",
    "contact_name", "contact_title", "contact_email", "email_confidence", "contact_linkedin",
    "pain_hook", "case_study",
    "email_subject", "email_body", "linkedin_note",
    "followups_sent", "last_contacted_at", "next_action_at", "gmail_thread_id",
    "reply_class", "reply_snippet", "meeting_brief", "error", "attempts", "created_at", "updated_at",
]
HUMAN_COLUMNS = ["approve", "human_status", "notes"]

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS leads (
    {", ".join(f"{c} TEXT" for c in LEAD_COLUMNS)},
    company_key TEXT,
    PRIMARY KEY (lead_id)
);
CREATE INDEX IF NOT EXISTS leads_status ON leads(status);
CREATE INDEX IF NOT EXISTS leads_company ON leads(company_key);

CREATE TABLE IF NOT EXISTS raw_postings (
    posting_key TEXT PRIMARY KEY,
    platform TEXT, url TEXT, payload TEXT, scraped_at TEXT, processed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS outreach (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id TEXT, kind TEXT, to_email TEXT, subject TEXT, body TEXT,
    gmail_message_id TEXT, gmail_thread_id TEXT, dry_run INTEGER, sent_at TEXT
);
CREATE TABLE IF NOT EXISTS suppression (
    email TEXT PRIMARY KEY, reason TEXT, added_at TEXT
);
CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT, agent TEXT, model TEXT, prompt_tokens INTEGER, completion_tokens INTEGER, cost_usd REAL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT, agent TEXT, processed INTEGER, ok INTEGER, failed INTEGER, note TEXT
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class DB:
    def __init__(self, path: Path | None = None):
        self.path = path or data_dir() / "daccotta.sqlite3"
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---- leads ----------------------------------------------------------------------
    def insert_lead(self, lead: dict, company_key: str) -> None:
        row = {c: "" for c in LEAD_COLUMNS}
        row.update({k: _s(v) for k, v in lead.items() if k in row})
        row.setdefault("status", NEW)
        row["created_at"] = row["created_at"] or now_iso()
        row["updated_at"] = now_iso()
        cols = LEAD_COLUMNS + ["company_key"]
        self.conn.execute(
            f"INSERT OR IGNORE INTO leads ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [row[c] for c in LEAD_COLUMNS] + [company_key],
        )
        self.conn.commit()

    def update_lead(self, lead_id: str, **fields: Any) -> None:
        fields = {k: _s(v) for k, v in fields.items() if k in LEAD_COLUMNS}
        if not fields:
            return
        fields["updated_at"] = now_iso()
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE leads SET {sets} WHERE lead_id = ?", [*fields.values(), lead_id])
        self.conn.commit()

    def get_lead(self, lead_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM leads WHERE lead_id = ?", (lead_id,)).fetchone()
        return dict(r) if r else None

    def leads_with_status(self, status: str, limit: int | None = None) -> list[dict]:
        sql = "SELECT * FROM leads WHERE status = ? ORDER BY CAST(score AS INTEGER) DESC, created_at"
        params: list[Any] = [status]
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return [dict(r) for r in self.conn.execute(sql, params)]

    def all_leads(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM leads ORDER BY created_at")]

    def status_counts(self) -> dict[str, int]:
        return {r[0]: r[1] for r in self.conn.execute("SELECT status, COUNT(*) FROM leads GROUP BY status")}

    def company_has_recent_lead(self, company_key: str, since_iso: str) -> bool:
        r = self.conn.execute(
            "SELECT 1 FROM leads WHERE company_key = ? AND created_at >= ? LIMIT 1", (company_key, since_iso)
        ).fetchone()
        return r is not None

    def record_failure(self, lead_id: str, error: str, max_attempts: int) -> None:
        lead = self.get_lead(lead_id) or {}
        attempts = int(lead.get("attempts") or 0) + 1
        fields: dict[str, Any] = {"attempts": attempts, "error": error[:500]}
        if attempts >= max_attempts:
            fields["status"] = NEEDS_HUMAN
        self.update_lead(lead_id, **fields)

    # ---- raw postings ---------------------------------------------------------------
    def add_raw_posting(self, key: str, platform: str, url: str, payload: dict) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO raw_postings (posting_key, platform, url, payload, scraped_at) VALUES (?,?,?,?,?)",
            (key, platform, url, json.dumps(payload), now_iso()),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def unprocessed_postings(self, limit: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM raw_postings WHERE processed = 0 ORDER BY scraped_at LIMIT ?", (limit,)
        )
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def mark_posting_processed(self, key: str) -> None:
        self.conn.execute("UPDATE raw_postings SET processed = 1 WHERE posting_key = ?", (key,))
        self.conn.commit()

    def count_unprocessed_postings(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM raw_postings WHERE processed = 0").fetchone()[0]

    # ---- outreach / suppression -----------------------------------------------------
    def log_outreach(self, **row: Any) -> None:
        row.setdefault("sent_at", now_iso())
        cols = list(row)
        self.conn.execute(
            f"INSERT INTO outreach ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", list(row.values())
        )
        self.conn.commit()

    def emails_sent_today(self, include_dry_run: bool = False) -> int:
        sql = "SELECT COUNT(*) FROM outreach WHERE substr(sent_at, 1, 10) = ?"
        if not include_dry_run:
            sql += " AND dry_run = 0"
        return self.conn.execute(sql, (today_utc(),)).fetchone()[0]

    def last_send_at(self) -> str | None:
        r = self.conn.execute("SELECT MAX(sent_at) FROM outreach WHERE dry_run = 0").fetchone()
        return r[0]

    def first_contact_at(self, lead_id: str) -> str | None:
        r = self.conn.execute(
            "SELECT MIN(sent_at) FROM outreach WHERE lead_id = ? AND dry_run = 0", (lead_id,)
        ).fetchone()
        return r[0] if r else None

    def outreach_rows(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM outreach ORDER BY id")]

    def suppress(self, email: str, reason: str) -> None:
        if not email:
            return
        self.conn.execute(
            "INSERT OR REPLACE INTO suppression (email, reason, added_at) VALUES (?,?,?)",
            (email.strip().lower(), reason, now_iso()),
        )
        self.conn.commit()

    def is_suppressed(self, email: str) -> bool:
        if not email:
            return False
        r = self.conn.execute("SELECT 1 FROM suppression WHERE email = ?", (email.strip().lower(),)).fetchone()
        return r is not None

    def suppression_rows(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM suppression ORDER BY added_at")]

    # ---- usage / runs / kv ----------------------------------------------------------
    def log_llm(self, agent: str, model: str, prompt_tokens: int, completion_tokens: int, cost: float) -> None:
        self.conn.execute(
            "INSERT INTO llm_usage (at, agent, model, prompt_tokens, completion_tokens, cost_usd) VALUES (?,?,?,?,?,?)",
            (now_iso(), agent, model, prompt_tokens, completion_tokens, cost),
        )
        self.conn.commit()

    def llm_spend_today(self) -> float:
        r = self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_usage WHERE substr(at, 1, 10) = ?", (today_utc(),)
        ).fetchone()
        return float(r[0])

    def llm_usage_summary(self, since_iso: str) -> list[dict]:
        rows = self.conn.execute(
            """SELECT agent, COUNT(*) calls, SUM(prompt_tokens) prompt_tokens,
                      SUM(completion_tokens) completion_tokens, ROUND(SUM(cost_usd), 4) cost_usd
               FROM llm_usage WHERE at >= ? GROUP BY agent ORDER BY cost_usd DESC""",
            (since_iso,),
        )
        return [dict(r) for r in rows]

    def log_run(self, agent: str, processed: int, ok: int, failed: int, note: str = "") -> None:
        self.conn.execute(
            "INSERT INTO runs (at, agent, processed, ok, failed, note) VALUES (?,?,?,?,?,?)",
            (now_iso(), agent, processed, ok, failed, note[:500]),
        )
        self.conn.commit()

    def recent_runs(self, limit: int = 200) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))]

    def kv_get(self, k: str, default: str | None = None) -> str | None:
        r = self.conn.execute("SELECT v FROM kv WHERE k = ?", (k,)).fetchone()
        return r[0] if r else default

    def kv_set(self, k: str, v: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (k, v))
        self.conn.commit()


def _s(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def rows_as_table(rows: Iterable[dict], columns: list[str]) -> list[list[str]]:
    return [[_s(r.get(c, "")) for c in columns] for r in rows]
