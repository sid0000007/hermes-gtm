"""Phase 1 acceptance: Postgres CRM, stage machine, jobs, API and MCP tools."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from daccotta.crm import repo
from daccotta.crm.models import AuditLog, Company, Lead, LeadSource
from daccotta.crm.session import session_scope
from daccotta.crm.stages import Stage, TransitionError, allowed_next, check_transition


# ---- pure functions (no database) ----------------------------------------------------
def test_stage_machine():
    assert check_transition("new", "qualified") == Stage.QUALIFIED
    assert Stage.LOST in allowed_next(Stage.CONTACTED) and Stage.NURTURE in allowed_next(Stage.CONTACTED)
    with pytest.raises(TransitionError):
        check_transition("new", "won")
    assert check_transition("new", "won", force=True) == Stage.WON
    assert allowed_next(Stage.WON) == set()


@pytest.mark.parametrize("raw,expected", [
    ("https://www.Acme.ai/about?x=1", "acme.ai"), ("acme.ai", "acme.ai"), ("priya@acme.ai", "acme.ai"),
    ("someone@gmail.com", None), ("not a domain", None), ("", None)])
def test_normalize_domain(raw, expected):
    assert repo.normalize_domain(raw) == expected


def test_name_key_and_seniority():
    assert repo.name_key("Acme Technologies Pvt. Ltd.") == repo.name_key("ACME")
    assert repo.seniority_of("Co-Founder & CEO") == "founder"
    assert repo.seniority_of("VP Engineering") == "vp"
    assert repo.seniority_of("Software Engineer") == "ic"
    assert repo.normalize_linkedin("https://in.linkedin.com/in/Priya-S/?trk=x") == "https://www.linkedin.com/in/priya-s"


# ---- CRM -----------------------------------------------------------------------------
def test_company_dedupe_by_domain_linkedin_and_name(crm):
    with session_scope() as s:
        a, created = repo.upsert_company(s, "Acme AI", domain="https://www.acme.ai")
        assert created
        b, created = repo.upsert_company(s, "ACME Technologies Pvt Ltd", website="acme.ai/careers")
        assert not created and b.id == a.id, "same domain"
        c, created = repo.upsert_company(s, "Acme AI Labs", linkedin_url="https://linkedin.com/company/acme-ai")
        assert not created and c.id == a.id, "same normalized name"
        assert a.linkedin_url == "https://www.linkedin.com/company/acme-ai", "missing field filled in"
        d, created = repo.upsert_company(s, "Beta", domain="beta.io", industry="Logistics")
        e, _ = repo.upsert_company(s, "Beta", domain="beta.io", industry="Retail")
        assert e.industry == "Logistics", "known values are never overwritten"
        assert s.scalar(select(func.count()).select_from(Company)) == 2


def test_one_lead_per_company_and_sources(crm):
    with session_scope() as s:
        co, _ = repo.upsert_company(s, "Acme", domain="acme.ai")
        ct, _ = repo.upsert_contact(s, "Priya S", company=co, email="Priya@Acme.ai", title="CTO")
        l1, c1 = repo.get_or_create_lead(s, co, contact=ct, source="csv", source_url="file://a.csv#3")
        l2, c2 = repo.get_or_create_lead(s, co, source="wellfound", source_url="https://wellfound.com/x")
        l3, _ = repo.get_or_create_lead(s, co, source="csv", source_url="file://a.csv#3")
        assert c1 and not c2 and l1.id == l2.id == l3.id
        assert s.scalar(select(func.count()).select_from(LeadSource)) == 2, "repeat sighting not duplicated"
        assert ct.email == "priya@acme.ai" and ct.seniority == "c_level"
        same, created = repo.upsert_contact(s, "Priya Sharma", company=co, email="priya@acme.ai")
        assert not created and same.id == ct.id


def test_stage_changes_are_audited(crm):
    with session_scope() as s:
        co, _ = repo.upsert_company(s, "Acme", domain="acme.ai")
        lead, _ = repo.get_or_create_lead(s, co)
        repo.set_stage(s, lead, "qualified", actor="test", reason="fits ICP")
        with pytest.raises(TransitionError):
            repo.set_stage(s, lead, "won", actor="test")
        repo.set_stage(s, lead, "lost", actor="test", reason="hired in house")
        entries = s.scalars(select(AuditLog).where(AuditLog.action == "stage")).all()
        assert [e.after["stage"] for e in entries] == ["qualified", "lost"]
        assert lead.next_action_at is None


def test_search_and_counts(crm):
    with session_scope() as s:
        for i, (name, score) in enumerate([("Acme", 80), ("Beta Logistics", 60), ("Gamma", None)]):
            co, _ = repo.upsert_company(s, name, domain=f"c{i}.com", industry="Logistics" if i == 1 else None)
            lead, _ = repo.get_or_create_lead(s, co)
            if score is not None:
                repo.set_score(s, lead, score, {"fit": score}, "test")
        assert [l.company.name for l in repo.search_leads(s)] == ["Acme", "Beta Logistics", "Gamma"]
        assert [l.company.name for l in repo.search_leads(s, q="logistics")] == ["Beta Logistics"]
        assert len(repo.search_leads(s, min_score=70)) == 1
        assert repo.pipeline_counts(s) == {"new": 3}


def test_suppression_email_and_domain(crm):
    with session_scope() as s:
        repo.suppress(s, "No@Acme.ai", "asked to stop", actor="test")
        repo.suppress(s, "@spam.io", "domain opt-out", actor="test")
        repo.suppress(s, "no@acme.ai", "duplicate", actor="test")
        assert repo.is_suppressed(s, "no@acme.ai")
        assert repo.is_suppressed(s, "anyone@spam.io")
        assert not repo.is_suppressed(s, "yes@acme.ai", None)


# ---- jobs ----------------------------------------------------------------------------
def test_job_runs_once_and_retries_to_needs_human(crm):
    from daccotta.crm.jobs import NeedsHuman, job_status, reset_job, run_job

    calls = {"n": 0}

    def work():
        calls["n"] += 1
        return {"report_id": 7}

    assert run_job("research", "research:1:v1", work) == {"report_id": 7}
    assert run_job("research", "research:1:v1", work) == {"report_id": 7}
    assert calls["n"] == 1, "a finished step is never repeated"

    def boom():
        raise RuntimeError("site down")

    for _ in range(3):
        with pytest.raises(RuntimeError):
            run_job("proposal", "proposal:1:v1", boom, max_attempts=3)
    assert job_status("proposal:1:v1")["status"] == "needs_human"
    with pytest.raises(NeedsHuman):
        run_job("proposal", "proposal:1:v1", work)
    assert reset_job("proposal:1:v1")
    assert run_job("proposal", "proposal:1:v1", work) == {"report_id": 7}


# ---- API -----------------------------------------------------------------------------
def test_api_crud_with_key(crm, monkeypatch):
    from fastapi.testclient import TestClient

    from daccotta.api.app import create_app

    monkeypatch.setenv("DACCOTTA_API_KEY", "test-key")
    c = TestClient(create_app())
    h = {"X-API-Key": "test-key"}
    assert c.get("/health").json()["db"] == "ok"
    assert c.get("/leads").status_code == 401
    r = c.post("/leads", headers=h, json={"company": {"name": "Acme", "website": "https://acme.ai"},
                                           "contact": {"full_name": "Priya", "email": "priya@acme.ai", "title": "CTO"}})
    assert r.status_code == 201 and r.json()["created"]
    lid = r.json()["id"]
    assert c.post("/leads", headers=h, json={"company": {"name": "Acme AI", "domain": "acme.ai"}}).json()["created"] is False
    assert c.get(f"/leads/{lid}", headers=h).json()["contact"]["email"] == "priya@acme.ai"
    assert c.post(f"/leads/{lid}/stage", headers=h, json={"stage": "qualified"}).json()["stage"] == "qualified"
    assert c.post(f"/leads/{lid}/stage", headers=h, json={"stage": "won"}).status_code == 409
    assert c.post(f"/leads/{lid}/notes", headers=h, json={"body": "met at event"}).status_code == 201
    assert c.get(f"/leads/{lid}", headers=h).json()["notes"][0]["body"] == "met at event"
    assert c.get("/pipeline", headers=h).json() == {"qualified": 1}
    assert c.delete(f"/leads/{lid}", headers=h).status_code == 204
    assert c.get(f"/leads/{lid}", headers=h).status_code == 404


# ---- MCP -----------------------------------------------------------------------------
def test_mcp_tools(crm):
    from daccotta import mcp_server as m

    names = {t.name for t in asyncio.run(m.server.list_tools())}
    assert {"lead_search", "lead_get", "lead_create", "stage_set", "note_add", "pipeline_report"} <= names

    made = m.lead_create("Acme", website="acme.ai", contact_name="Priya", contact_email="priya@acme.ai")
    assert made["created"] and made["lead"]["company"]["domain"] == "acme.ai"
    lid = made["lead"]["id"]
    assert m.lead_create("ACME Pvt Ltd", website="https://www.acme.ai")["created"] is False
    assert m.lead_search("acme")["count"] == 1
    assert m.stage_set(lid, "qualified", "fits")["to"] == "qualified"
    assert "error" in m.stage_set(lid, "won")
    assert "error" in m.stage_set(lid, "not-a-stage")
    assert "error" in m.lead_get(99999)
    assert m.note_add(lid, "prefers WhatsApp")["lead_id"] == lid
    got = m.lead_get(lid)
    assert got["notes"][0]["body"] == "prefers WhatsApp" and "proposal_prepared" in got["allowed_next_stages"]
    assert m.pipeline_report() == {"total": 1, "by_stage": {"qualified": 1}}
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(Lead)) == 1
