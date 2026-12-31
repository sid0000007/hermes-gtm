"""Offline tests: no network, no sheet, no Gmail. The LLM is replaced by a fake."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from daccotta.agents import dedupe, qualify, research, sender, writer
from daccotta.agents.base import Context
from daccotta.config import Settings
from daccotta.db import DB, DRAFTED, NEW, QUALIFIED, REJECTED, RESEARCHED
from daccotta.scrapers.platforms import build, canonical_url


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr("daccotta.agents.qualify.http_text", lambda *a, **k: "")
    monkeypatch.setattr("daccotta.agents.research.http_text", lambda *a, **k: "")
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


def test_company_key_merges_variants():
    assert dedupe.company_key("Acme Technologies Pvt. Ltd.") == dedupe.company_key("ACME")
    assert dedupe.domain_of("https://www.acme.ai/about") == "acme.ai"


def test_config_overrides_only_allowed_keys():
    s = Settings.load().with_overrides({"sending.enabled": "yes", "limits.daily_emails": "12",
                                        "models.default": "expensive/model", "pipeline.followup_days": "2,5"})
    assert s.get("sending.enabled") is True
    assert s.get("limits.daily_emails") == 12
    assert s.get("models.default") != "expensive/model"
    assert s.get("pipeline.followup_days") == [2, 5]


def test_send_window():
    ctx = Context(Settings.load(), DB(":memory:"))
    # Monday 2026-12-28 05:30 UTC = 11:00 IST -> open; Sunday -> closed; 13:00 UTC = 18:30 IST -> closed
    assert sender.window_open(ctx, datetime(2026, 12, 28, 5, 30, tzinfo=timezone.utc))
    assert not sender.window_open(ctx, datetime(2026, 12, 27, 5, 30, tzinfo=timezone.utc))
    assert not sender.window_open(ctx, datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc))


def test_pipeline_end_to_end_dry_run(ctx, monkeypatch):
    db = ctx.db
    for i, company in enumerate(["Acme AI", "Acme AI Pvt Ltd", "BigCorp"]):
        db.add_raw_posting(f"k{i}", "linkedin", f"https://www.linkedin.com/jobs/view/{i}",
                           {"company": company, "role_title": "AI engineer", "summary": "automate support"})
    r = dedupe.run(ctx)
    assert r.ok == 2, "second Acme posting is merged into the first company"
    assert len(db.leads_with_status(NEW)) == 2
    assert dedupe.run(ctx).processed == 0, "postings are processed once"

    fake_llm(ctx, {
        "qualify": lambda u: {"score": 85 if "Acme" in u else 20, "service_fit": "AI Automation",
                              "reason": "small team automating support"},
        "research": {"what_they_do": "x", "pain_hook": "support is manual", "case_study": "Salon", "angle": "agent"},
        "writer": {"subject": "support automation", "body": "Hi...", "linkedin_note": "Hi"},
    })
    qualify.run(ctx, 10)
    assert [l["company"] for l in db.leads_with_status(QUALIFIED)] == ["Acme AI"]
    assert [l["company"] for l in db.leads_with_status(REJECTED)] == ["BigCorp"]

    lead = db.leads_with_status(QUALIFIED)[0]
    db.update_lead(lead["lead_id"], status="ENRICHED", contact_email="founder@acme.ai", contact_name="Asha")
    research.run(ctx, 10)
    assert db.leads_with_status(RESEARCHED)
    writer.run(ctx, 10)
    assert db.leads_with_status(DRAFTED)

    monkeypatch.setattr(sender, "window_open", lambda *a, **k: True)
    sender.run(ctx, 10)
    assert db.outreach_rows() == [], "unapproved drafts are never sent"
    db.update_lead(lead["lead_id"], approve="yes")
    sender.run(ctx, 10)
    sender.run(ctx, 10)
    rows = db.outreach_rows()
    assert len(rows) == 1 and rows[0]["dry_run"] == 1, "dry run logs once and sends nothing"
    assert db.get_lead(lead["lead_id"])["status"] == DRAFTED


def test_failures_go_to_needs_human(ctx):
    ctx.db.insert_lead({"lead_id": "x", "status": NEW, "company": "Acme", "role_title": "r",
                        "posting_url": "u", "platform": "p", "location": "", "fit_reason": ""}, "acme")

    def boom(*a, **k):
        raise RuntimeError("provider down")
    ctx.llm.json = boom
    for _ in range(3):
        qualify.run(ctx, 10)
    lead = ctx.db.get_lead("x")
    assert lead["status"] == "NEEDS_HUMAN" and lead["error"].startswith("qualify:")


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


def test_live_send_then_reply_classified(ctx, monkeypatch):
    from daccotta.agents import inbox
    _drafted(ctx)
    monkeypatch.setattr(sender, "window_open", lambda *a, **k: True)
    ctx._mail = FakeMail(replies={"a@acme.ai": {"bounced": False,
                                               "reply": {"snippet": "sounds good", "text": "Sounds good, call Tue?"}}})
    sender.run(ctx, 10)
    lead = ctx.db.get_lead("L1")
    assert lead["status"] == "SENT" and lead["approve"] == "" and lead["next_action_at"]
    assert ctx._mail.sent == [("a@acme.ai", "hello")]
    fake_llm(ctx, {"inbox": {"label": "interested", "summary": "wants a call Tuesday"}})
    inbox.run(ctx, 10)
    assert ctx.db.get_lead("L1")["status"] == "INTERESTED"


def test_unconfirmed_send_is_never_retried(ctx, monkeypatch):
    _drafted(ctx)
    monkeypatch.setattr(sender, "window_open", lambda *a, **k: True)
    ctx._mail = FakeMail(fail_with="send_unconfirmed: no notice")
    sender.run(ctx, 10)
    lead = ctx.db.get_lead("L1")
    assert lead["status"] == "NEEDS_HUMAN" and "may have been sent" in lead["error"]
    ctx._mail.fail_with = None
    sender.run(ctx, 10)
    assert ctx._mail.sent == [], "a possibly-sent email is not sent again"


def test_bounce_suppresses(ctx, monkeypatch):
    from daccotta.agents import inbox
    _drafted(ctx)
    monkeypatch.setattr(sender, "window_open", lambda *a, **k: True)
    ctx._mail = FakeMail(replies={"a@acme.ai": {"bounced": True, "reply": None}})
    sender.run(ctx, 10)
    inbox.run(ctx, 10)
    assert ctx.db.get_lead("L1")["status"] == "BOUNCED" and ctx.db.is_suppressed("a@acme.ai")
