"""Phase 3 research: crawl (robots, keywords, same-site), signals, validation of model output,
storage, stage round-trip, re-score, report file, idempotency and planner/step wiring. No network."""
from __future__ import annotations

import pytest

from daccotta.crm import repo
from daccotta.crm.models import Evidence, Opportunity, ResearchReport, Signal
from daccotta.crm.session import session_scope
from daccotta.crm.stages import Stage
from daccotta.services import research
from daccotta.services.research import FactOut, OpportunityOut, ResearchOut, pick_links, validate

SITE = {
    "https://deltasalon.in/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /private\n"),
    "https://deltasalon.in/": (200, "text/html", """<html><head><title>Delta Salon</title></head><body>
        <h1>Delta Salon, Indiranagar</h1><p>Hair, skin and bridal services since 2015.</p>
        <p>Call us to book your slot or WhatsApp us at the number below.</p>
        <a href="/about">About</a> <a href="/careers">Careers</a> <a href="/private/admin">Admin</a>
        <a href="https://instagram.com/delta">IG</a> <a href="/brochure.pdf">Brochure</a>
        <a href="https://wa.me/919999999999">Chat</a>
        <p>""" + "Our stylists are trained in the latest techniques. " * 12 + "</p></body></html>"""),
    "https://deltasalon.in/about": (200, "text/html", "<title>About</title><p>We run three branches across "
                                    "Bengaluru with 40 stylists.</p><p>We're hiring senior stylists.</p>"),
    "https://deltasalon.in/careers": (200, "text/html", "<title>Careers</title><p>Join our team as a front "
                                      "desk executive managing appointments.</p>"),
}


class FakeResp:
    def __init__(self, url, status, ctype, text):
        self.url, self.status_code, self.headers, self.text = url, status, {"content-type": ctype}, text


@pytest.fixture
def fake_web(monkeypatch, tmp_path):
    fetched = []

    def get(url, headers=None, timeout=0):
        fetched.append(url)
        status, ctype, text = SITE.get(url, (404, "text/html", "not found"))
        return FakeResp(url, status, ctype, text)

    monkeypatch.setattr(research.requests, "get", get)
    monkeypatch.setattr(research.time, "sleep", lambda *_: None)
    monkeypatch.setattr(research, "prospects_dir", lambda: tmp_path / "prospects")
    return fetched


class FakeUsage:
    spent_this_session = 0.0


class FakeLLM:
    """Returns one good fact, one invented fact, and opportunities of each kind (one without a question)."""
    def __init__(self):
        self.db, self.calls = FakeUsage(), []

    def json(self, agent, system, user, schema, max_tokens=0):
        self.calls.append(user)
        self.db.spent_this_session += 0.002
        return ResearchOut(
            summary="Delta Salon runs three salon branches in Bengaluru.",
            facts=[FactOut(claim="Three branches", evidence_id=2, quote="We run three branches across Bengaluru"),
                   FactOut(claim="Invented revenue", evidence_id=1, quote="annual revenue of 5 crore")],
            opportunities=[
                OpportunityOut(title="WhatsApp booking assistant", description="Bookings by phone.",
                               basis="observation", evidence_ids=[1], impact=4, fit=5, service="AI agents",
                               impact_drivers=["bookings per week"]),
                OpportunityOut(title="Stylist scheduling", description="Across branches.", basis="hypothesis",
                               validation_question="How do you schedule stylists across branches today?",
                               impact=3, fit=4),
                OpportunityOut(title="Unchecked guess", description="x", basis="hypothesis"),
                OpportunityOut(title="Claimed but unsupported", description="y", basis="observation",
                               evidence_ids=[99], validation_question="Is this true?", impact=2, fit=2),
            ],
            open_questions=["How many bookings a week?"])


def _lead(name="Delta Salon", domain="deltasalon.in", stage=Stage.QUALIFIED):
    with session_scope() as s:
        company, _ = repo.upsert_company(s, name=name, domain=domain, industry="Salon", actor="test")
        lead, _ = repo.get_or_create_lead(s, company, source="test", actor="test")
        repo.set_stage(s, lead, stage, actor="test", force=True)
        return lead.id


def test_pick_links_same_site_keywords_no_files():
    html = SITE["https://deltasalon.in/"][2]
    links = pick_links(html, "https://deltasalon.in/", "https://deltasalon.in/", ["about", "careers", "admin"], 5)
    assert links == ["https://deltasalon.in/about", "https://deltasalon.in/careers",
                     "https://deltasalon.in/private/admin"]


def test_tech_comes_from_loaded_assets_not_mentions():
    from daccotta.services.research import Page, extract_signals

    mention = Page(url="https://x.io/", title="", text="Works with Shopify and Webflow",
                   html="<p>Works with Shopify and Webflow</p>")
    loaded = Page(url="https://y.io/", title="", text="", html='<script src="https://cdn.shopify.com/s.js"></script>'
                  '<meta name="generator" content="WordPress 6.5"><a href="https://calendly.com/x">Book</a>')
    assert extract_signals([mention]) == []
    got = {d for _, d, _ in extract_signals([loaded])}
    assert got == {"Site uses Shopify", "Site built with WordPress", "Site uses Calendly"}
    page_link = Page(url="https://z.io/", title="", text="", html='<link rel="alternate" href="/wordpress-plugin">')
    assert extract_signals([page_link]) == [], "a page URL that mentions a product isn't that product"


def test_validate_drops_unquoted_facts_and_unchecked_guesses():
    out = FakeLLM().json("", "", "", ResearchOut)
    pages = {1: research.html_to_text(SITE["https://deltasalon.in/"][2]),
             2: "We run three  branches across Bengaluru with 40 stylists."}
    v = validate(out, pages)
    assert [f.claim for f in v["facts"]] == ["Three branches"], "whitespace-insensitive quote match; fake dropped"
    titles = [o.title for o in v["opportunities"]]
    assert titles[0] == "WhatsApp booking assistant" and "Unchecked guess" not in titles
    downgraded = next(o for o in v["opportunities"] if o.title == "Claimed but unsupported")
    assert downgraded.basis == "hypothesis" and downgraded.evidence_ids == []
    assert len(v["dropped"]) == 2


def test_research_lead_end_to_end(crm, fake_web):
    lid = _lead()
    llm = FakeLLM()
    out = research.research_lead(lid, llm=llm)

    assert "https://deltasalon.in/private/admin" not in fake_web, "robots.txt respected"
    assert not any(u.endswith(".pdf") or "instagram" in u for u in fake_web)
    assert out["pages_read"] == 3 and out["facts_kept"] == 1 and out["claims_removed"] == 2
    assert [o["title"] for o in out["opportunities"]][0] == "WhatsApp booking assistant"
    assert out["cost_usd"] == pytest.approx(0.002)
    assert "[E1] https://deltasalon.in/" in llm.calls[0]

    with session_scope() as s:
        lead = repo.get_lead(s, lid)
        assert lead.stage == Stage.QUALIFIED and lead.score is not None
        assert lead.company.description.startswith("Delta Salon runs")
        sig = {x.detail for x in s.query(Signal).filter_by(company_id=lead.company_id)}
        assert {"They say they're hiring", "Has a careers page", "Site uses WhatsApp link",
                "Bookings or enquiries seem to go through phone or WhatsApp"} <= sig
        rep = s.query(ResearchReport).one()
        assert rep.status == "complete" and rep.version == 1
        assert s.query(Opportunity).count() == 3 and s.query(Evidence).count() == 3
    md = open(out["report_file"]).read()
    assert "seen on their site" in md and "Ask them: How do you schedule" in md and "annual revenue" not in md

    again = research.research_lead(lid, llm=FakeLLM())
    with session_scope() as s:
        assert again["version"] == 2 and s.query(Evidence).count() == 3, "same pages aren't stored twice"


def test_research_restores_stage_on_failure(crm, monkeypatch):
    lid = _lead(domain="down.example")
    monkeypatch.setattr(research, "crawl", lambda site, settings: research.Crawl(site=site, skipped=[
        {"url": site, "reason": "fetch failed: ConnectionError"}]))
    with pytest.raises(RuntimeError, match="couldn't read"):
        research.research_lead(lid, llm=FakeLLM())
    with session_scope() as s:
        assert repo.get_lead(s, lid).stage == Stage.QUALIFIED


def test_no_website_is_skipped_not_failed(crm):
    with session_scope() as s:
        company, _ = repo.upsert_company(s, name="Nameonly Co", actor="test")
        lead, _ = repo.get_or_create_lead(s, company, source="test", actor="test")
        repo.set_stage(s, lead, Stage.QUALIFIED, actor="test", force=True)
        lid = lead.id
    assert research.research_lead(lid, llm=FakeLLM())["skipped"].startswith("no website")


def test_step_picks_unresearched_best_leads_and_is_idempotent(crm, fake_web, monkeypatch):
    from daccotta.services import playbook, steps
    from daccotta.services.steps import StepError, run_step

    monkeypatch.setattr(steps.STEPS["research"], "check", lambda: None)
    calls = []
    real = research.research_lead
    monkeypatch.setattr(research, "research_lead",
                        lambda lid, actor="r": calls.append(lid) or real(lid, actor=actor, llm=FakeLLM()))
    a, b = _lead(), _lead("Other Co", "other.example")
    with session_scope() as s:
        repo.get_lead(s, a).score, repo.get_lead(s, b).score = 90, 40
    assert run_step("research", owner_approved=True)["needs_input"] == "research_per_run"
    with session_scope() as s:
        playbook.update(s, {"research_per_run": 1}, actor="test")
    with pytest.raises(StepError, match="owner's OK"):
        run_step("research")
    out = run_step("research", owner_approved=True)
    assert calls == [a] and len(out["researched"]) == 1, "best-scored first, playbook count"
    run_step("research", {"lead_ids": [a]}, owner_approved=True)
    assert calls == [a], "same lead same day: cached job, no second model call"
    with session_scope() as s:
        assert research.leads_to_research(s, 10) == [b]
