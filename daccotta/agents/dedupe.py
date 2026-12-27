"""Dedupe: turn new raw postings into NEW leads. No LLM.

A posting is skipped if its URL was seen before (raw_postings key) or if the same company
already has a lead within `pipeline.company_cooldown_days`.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from ..db import NEW
from .base import Context, Result

_SUFFIXES = r"\b(private|pvt|limited|ltd|llc|inc|incorporated|technologies|technology|tech|labs|solutions|corp|co|gmbh)\b"


def company_key(name: str) -> str:
    key = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())
    key = re.sub(_SUFFIXES, " ", key)
    return re.sub(r"\s+", "", key)


def domain_of(url: str) -> str:
    m = re.match(r"(?:https?://)?(?:www\.)?([^/:?#]+)", (url or "").strip().lower())
    host = m.group(1) if m else ""
    return host if "." in host else ""


def run(ctx: Context, batch: int = 500) -> Result:
    res = Result()
    cooldown = int(ctx.settings.get("pipeline.company_cooldown_days", 90))
    since = (datetime.now(timezone.utc) - timedelta(days=cooldown)).isoformat()
    for row in ctx.db.unprocessed_postings(batch or 500):
        res.processed += 1
        p = row["payload"]
        ckey = company_key(p.get("company", ""))
        if not ckey:
            res.notes.append(f"no company name: {row['url']}")
        elif ctx.db.company_has_recent_lead(ckey, since):
            pass  # same company already in the pipeline
        else:
            ctx.db.insert_lead({
                "lead_id": "L" + row["posting_key"],  # letter prefix keeps ids text in the sheet
                "status": NEW,
                "company": p.get("company", ""),
                "company_domain": domain_of(p.get("company_website", "")),
                "role_title": p.get("role_title", ""),
                "platform": row["platform"],
                "posting_url": row["url"],
                "location": p.get("location", ""),
                "posted_at": p.get("posted", ""),
                "fit_reason": p.get("summary", ""),
                "followups_sent": 0,
                "attempts": 0,
            }, ckey)
            res.ok += 1
        ctx.db.mark_posting_processed(row["posting_key"])
    return res
