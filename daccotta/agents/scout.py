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
    company_linkedin: str = Field("", description="the company's linkedin.com/company/... link from JOB LINKS, else empty")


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


def run(ctx: Context, batch: int = 0, sleep=None) -> Result:
    from ..services.discovery import blocked_page, caps, li_company, pause, saved_searches

    res = Result()
    day = datetime.now(timezone.utc).date()
    limits, stopped = caps(ctx.settings), set()
    for i, search in enumerate(saved_searches(ctx.settings)):
        platform = (search.get("platform") or "other").lower()
        label = f"{platform}:{search.get('query') or search.get('url')}"
        if platform in stopped:
            continue
        used_key = f"discovery_pages:{platform}:{day}"
        if int(ctx.db.kv_get(used_key, "0")) >= int(limits.get(platform, limits["other"])):
            res.notes.append(f"{label}: daily page limit for {platform} reached; next run tomorrow")
            continue
        res.processed += 1
        try:
            url, link_re, scrolls = build(search)
            if i:
                pause(ctx.settings, **({"sleep": sleep} if sleep else {}))
            page = browser_page(url, scrolls=scrolls)
            ctx.db.kv_set(used_key, str(int(ctx.db.kv_get(used_key, "0")) + 1))
            if blocked_page(page.get("url", ""), page.get("title", ""), page.get("text", "")):
                stopped.add(platform)
                res.failed += 1
                res.notes.append(f"NEEDS YOU: {platform} showed a login or security check; stopped {platform} for "
                                 "this run. Open it in Chrome, sort it out, then ask me again.")
                continue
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
            companies = sorted({li_company(l["href"]) for l in page.get("links", []) if li_company(l["href"])})
            link_lines = "\n".join(f"- {l['href']} | {l['text'][:120]}" for l in links[:150])
            if companies:
                link_lines += "\n\nCOMPANY PAGES:\n" + "\n".join(f"- {c}" for c in companies[:100])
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
                    li = li_company(p.company_linkedin) if li_company(p.company_linkedin) in companies else ""
                    with session_scope() as s:
                        import_posting(s, {**p.model_dump(), "url": canon, "company_linkedin": li}, platform)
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
