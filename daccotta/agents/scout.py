"""Scout: open each saved search in the local Chrome (Browser Harness), then have the cheap
model pull structured postings out of the page text.

New postings go into the CRM (company, lead source, hiring signal with evidence). The SQLite
`raw_postings` table is kept only as the scraper's "already seen" cache."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field

from ..browser import browser_page
from ..crm.session import session_scope
from ..services.ingest import import_posting
from ..llm import BudgetExceeded
from ..scrapers.platforms import build, canonical_url
from .base import Context, Result, prompt


class Posting(BaseModel):
    company: str
    role_title: str
    url: str = Field(description="the posting's link, copied exactly from the JOB LINKS list")
    location: str = ""
    posted: str = ""
    summary: str = Field("", description="one or two sentences: what they want built or hired for")
    company_website: str = ""


class Postings(BaseModel):
    postings: list[Posting]


def due(ctx: Context) -> bool:
    """Scrape only if under the daily run cap and enough hours have passed."""
    runs_today = int(ctx.db.kv_get(f"scrape_runs:{datetime.now(timezone.utc).date()}", "0"))
    if runs_today >= int(ctx.settings.get("limits.scrape_runs_per_day", 2)):
        return False
    last = ctx.db.kv_get("last_scrape_at")
    if last:
        gap = timedelta(hours=float(ctx.settings.get("limits.scrape_min_hours_between", 8)))
        if datetime.now(timezone.utc) - datetime.fromisoformat(last) < gap:
            return False
    return True


def run(ctx: Context, batch: int = 0) -> Result:
    res = Result()
    for search in ctx.settings.get("searches") or []:
        res.processed += 1
        label = f"{search.get('platform')}:{search.get('query') or search.get('url')}"
        try:
            url, link_re, scrolls = build(search)
            page = browser_page(url, scrolls=scrolls)
            links = []
            for link in page.get("links", []):
                if link_re.search(link["href"]):
                    canon = canonical_url(link["href"])
                    if canon not in (l["href"] for l in links):
                        links.append({"href": canon, "text": link["text"]})
            if not links:
                res.notes.append(f"{label}: no job links found (logged out, or the page layout changed)")
                res.failed += 1
                continue
            link_lines = "\n".join(f"- {l['href']} | {l['text'][:120]}" for l in links[:150])
            found = ctx.llm.json(
                "scout",
                prompt("scout_extract"),
                f"PLATFORM: {search.get('platform')}\nSEARCH: {label}\n\nJOB LINKS:\n{link_lines}\n\n"
                f"PAGE TEXT:\n{page.get('text', '')[:25000]}",
                Postings,
                max_tokens=4000,
            )
            valid = {l["href"] for l in links}
            new = 0
            platform = search.get("platform", "") or "board"
            for p in found.postings:
                canon = canonical_url(p.url)
                if canon not in valid:
                    continue  # the model invented or mangled a link: skip it
                key = hashlib.sha1(canon.encode()).hexdigest()[:16]
                if ctx.db.add_raw_posting(key, platform, canon, p.model_dump()):
                    with session_scope() as s:
                        import_posting(s, {**p.model_dump(), "url": canon}, platform)
                    ctx.db.mark_posting_processed(key)
                    new += 1
            res.ok += 1
            res.notes.append(f"{label}: {len(found.postings)} postings, {new} new")
        except BudgetExceeded as e:
            res.notes.append(str(e))
            break
        except Exception as e:  # noqa: BLE001
            res.failed += 1
            res.notes.append(f"{label}: {type(e).__name__}: {e}")

    if res.ok:  # a round where every search failed (browser down) doesn't use up a daily run
        day_key = f"scrape_runs:{datetime.now(timezone.utc).date()}"
        ctx.db.kv_set(day_key, str(int(ctx.db.kv_get(day_key, "0")) + 1))
        ctx.db.kv_set("last_scrape_at", datetime.now(timezone.utc).isoformat())
    return res
