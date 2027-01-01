"""Job-board URL helpers, settings overrides and the scout (the rest of the old pipeline is retired)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from daccotta.agents.base import Context
from daccotta.config import Settings
from daccotta.db import DB, DRAFTED, NEW, QUALIFIED, REJECTED, RESEARCHED
from daccotta.scrapers.platforms import build, canonical_url



@pytest.fixture
def ctx(tmp_path):
    return Context(Settings.load(), DB(tmp_path / "t.sqlite3"))


def fake_llm(ctx, answers: dict):
    def json(agent, system, user, schema, max_tokens=0):
        data = answers[agent](user) if callable(answers[agent]) else answers[agent]
        return schema.model_validate(data)
    ctx.llm.json = json

def test_canonical_url_strips_tracking():
    assert canonical_url("https://www.linkedin.com/jobs/view/ai-engineer-at-acme-4012345678/?trk=abc") == \
        "https://www.linkedin.com/jobs/view/4012345678"
    assert canonical_url("https://www.linkedin.com/jobs/search/?currentJobId=99&keywords=x") == \
        "https://www.linkedin.com/jobs/view/99"
    assert canonical_url("https://WWW.Wellfound.com/jobs/123-ai?utm=1#x") == "https://wellfound.com/jobs/123-ai"


def test_build_search_urls():
    url, pattern, _ = build({"platform": "linkedin", "query": "AI engineer", "location": "India"})
    assert "keywords=AI+engineer" in url and "location=India" in url
    assert pattern.search("https://www.linkedin.com/jobs/view/123")
    with pytest.raises(ValueError):
        build({"platform": "nope", "query": "x"})




def test_config_overrides_only_allowed_keys():
    s = Settings.load().with_overrides({"sending.enabled": "yes", "limits.daily_emails": "12",
                                        "models.default": "expensive/model", "pipeline.followup_days": "2,5"})
    assert s.get("sending.enabled") is True
    assert s.get("limits.daily_emails") == 12
    assert s.get("models.default") != "expensive/model"
    assert s.get("pipeline.followup_days") == [2, 5]


def test_scout_keeps_only_real_links(ctx, crm, monkeypatch):
    from sqlalchemy import select

    from daccotta.agents import scout
    from daccotta.crm.models import Company, Signal
    from daccotta.crm.session import session_scope

    ctx.settings.data["searches"] = [{"platform": "linkedin", "query": "ai engineer"}]
    monkeypatch.setattr(scout, "browser_page", lambda url, scrolls=3: {
        "text": "Acme AI - AI engineer - Bengaluru",
        "links": [{"href": "https://www.linkedin.com/jobs/view/acme-ai-engineer-111?trk=x", "text": "AI engineer"},
                  {"href": "https://www.linkedin.com/feed/", "text": "Home"}]})
    fake_llm(ctx, {"scout": {"postings": [
        {"company": "Acme AI", "role_title": "AI engineer", "url": "https://www.linkedin.com/jobs/view/111"},
        {"company": "Ghost", "role_title": "Made up", "url": "https://www.linkedin.com/jobs/view/999"}]}})
    r = scout.run(ctx)
    assert r.ok == 1
    with session_scope() as s:
        names = list(s.scalars(select(Company.name)))
        signals = list(s.scalars(select(Signal.detail)))
    assert names == ["Acme AI"], "real posting lands in the CRM; the invented link is dropped"
    assert signals == ["Hiring: AI engineer"]
    assert ctx.db.count_unprocessed_postings() == 0, "seen-cache entry marked processed"
    assert scout.run(ctx).notes[0].endswith("0 new"), "a posting seen before isn't imported twice"
    assert not scout.due(ctx) or int(ctx.settings.get("limits.scrape_runs_per_day")) > 1


class FakeMail:
    me = "me@x.com"

    def __init__(self, fail_with=None, replies=None):
        self.sent, self.fail_with, self.replies = [], fail_with, replies or {}

    def send_new(self, to, subject, body):
        if self.fail_with:
            from daccotta.mail import MailError
            raise MailError(self.fail_with)
        self.sent.append((to, subject))
        return {"ok": True, "verified_in_sent": True}

    def reply(self, to, subject, body):
        self.sent.append((to, "Re: " + subject))
        return {"ok": True}

    def check(self, items):
        return {i["email"]: self.replies.get(i["email"], {"reply": None, "bounced": False}) for i in items}


def _drafted(ctx, live=True):
    ctx.settings = ctx.settings.with_overrides({"sending.enabled": "yes" if live else "no",
                                                "sending.min_seconds_between_sends": "0"})
    ctx.llm.settings = ctx.settings
    ctx.db.insert_lead({"lead_id": "L1", "status": DRAFTED, "company": "Acme", "contact_email": "a@acme.ai",
                        "email_subject": "hello", "email_body": "hi", "approve": "yes"}, "acme")


