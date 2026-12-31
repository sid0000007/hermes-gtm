"""Phase 2 acceptance: import messy CSV + XLSX with planted duplicates -> deduplicated,
scored, qualified leads with explanations, and a top list."""
from __future__ import annotations

import csv

import pytest
from sqlalchemy import func, select

from daccotta.config import Settings
from daccotta.crm import repo
from daccotta.crm.models import Company, Contact, Evidence, Lead, Signal
from daccotta.crm.session import session_scope
from daccotta.services import ingest
from daccotta.services.scoring import score_leads

CSV_ROWS = [
    ["Company Name", "Website", "Industry", "Employees", "Full Name", "Job Title", "Email", "LinkedIn", "Notes", "Funding", "Lead Owner"],
    ["Acme AI Pvt Ltd", "https://www.acme.ai", "Video Production", "11-50", "Priya Sharma", "Co-Founder & CEO",
     "Priya@Acme.ai", "https://in.linkedin.com/in/priya-s/", "manual invoicing in excel; wants whatsapp booking", "Seed", "sid"],
    ["ACME", "acme.ai/about", "", "", "Rahul", "Ops Manager", "rahul@acme.ai", "", "", "", "sid"],   # same company
    ["Beta Logistics", "beta-logistics.com", "Logistics", "51-200", "Neha Gupta", "VP Operations",
     "neha@beta-logistics.com", "", "shipment tracking lives in spreadsheets", "", ""],
    ["MegaCorp Global", "megacorp.com", "Banking", "10,000+", "John Doe", "Analyst", "john@megacorp.com", "", "", "", ""],
    ["TalentBridge Staffing", "talentbridge.io", "Staffing", "11-50", "Kim", "Recruiter", "kim@talentbridge.io", "", "", "", ""],
    ["", "", "", "", "Someone", "", "someone@gmail.com", "", "", "", ""],                       # no company: skipped
    ["N/A", "-", "", "", "", "", "founder@gamma.dev", "", "", "", ""],                         # company from email domain
]
XLSX_ROWS = [
    ["Organisation", "Domain", "Sector", "Headcount", "First Name", "Last Name", "Designation", "Work Email"],
    ["Beta Logistics Ltd", "https://beta-logistics.com", "Logistics", "120", "Neha", "Gupta", "VP Operations",
     "neha@beta-logistics.com"],                                                                     # cross-file duplicate
    ["Delta Salon", "deltasalon.in", "Beauty & Salon", "12", "Asha", "K", "Owner", "asha@deltasalon.in"],
    ["acme technologies", "acme.ai", None, None, None, None, None, None],                          # duplicate again
]


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setenv("DACCOTTA_DATA_DIR", str(tmp_path / "data"))
    c = tmp_path / "leads.csv"
    with open(c, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(CSV_ROWS)
    from openpyxl import Workbook

    wb = Workbook()
    for r in XLSX_ROWS:
        wb.active.append(r)
    x = tmp_path / "more leads.xlsx"
    wb.save(x)
    return c, x


def test_mapping_detection():
    m = ingest.detect_mapping(CSV_ROWS[0])
    assert m["company_name"] == "Company Name" and m["contact_name"] == "Full Name" and m["size"] == "Employees"
    assert m["contact_linkedin"] == "LinkedIn" and m["funding"] == "Funding"
    assert "Lead Owner" not in m.values()
    m2 = ingest.detect_mapping(XLSX_ROWS[0])
    assert (m2["company_name"], m2["website"], m2["industry"], m2["title"], m2["email"]) == \
        ("Organisation", "Domain", "Sector", "Designation", "Work Email")
    assert ingest.detect_mapping(["Name", "Website"])["company_name"] == "Name"
    assert ingest.detect_mapping(["Name", "Company"])["contact_name"] == "Name"


@pytest.mark.parametrize("raw,band,n", [("11-50", "11-50", 30), ("51 to 200 employees", "51-200", 125),
                                        ("10,000+", "5000+", 10000), ("12", "11-50", 12), ("", None, None)])
def test_parse_size(raw, band, n):
    assert ingest.parse_size(raw) == (band, n)


def test_import_dedupes_across_files_and_scores(crm, files):
    c, x = files
    r1 = ingest.import_file(c)
    assert (r1.rows, r1.leads_created, r1.duplicate_rows_merged, len(r1.skipped)) == (7, 5, 1, 1)
    assert r1.skipped[0]["row"] == 7 and "no company" in r1.skipped[0]["reason"]
    assert "Lead Owner" in r1.unmapped_columns

    pv = ingest.preview_file(x)
    assert pv["rows"] == 3 and pv["mapping_source"] == "detected"
    r2 = ingest.import_file(x, save=True)
    assert (r2.leads_created, r2.leads_existing) == (1, 2), "Beta and Acme already known"
    assert ingest.preview_file(x)["mapping_source"] == "saved profile"

    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(Company)) == 6
        assert s.scalar(select(func.count()).select_from(Lead)) == 6
        acme = repo.find_company(s, domain="acme.ai")
        assert {ct.full_name for ct in acme.contacts} == {"Priya Sharma", "Rahul"}
        assert s.scalar(select(func.count()).select_from(Contact).where(Contact.email == "neha@beta-logistics.com")) == 1
        gamma = repo.find_company(s, domain="gamma.dev")
        assert gamma.name == "Gamma"
        lead = s.scalar(select(Lead).where(Lead.company_id == acme.id))
        assert len(lead.sources) == 3, "two CSV rows + one XLSX row, all kept as sources"

        ranked = score_leads(s, Settings.load())
        by = {r["company"]: r for r in ranked}
    assert len(ranked) == 6
    acme_r = by["Acme AI Pvt Ltd"]
    assert acme_r["stage"] == "qualified" and acme_r["score"] >= 75, acme_r
    assert acme_r["service_fit"] == "AI Agents & LLM Apps"          # whatsapp booking -> assistant
    assert "Strengths" in acme_r["reason"]
    assert by["MegaCorp Global"]["stage"] == "nurture" and by["MegaCorp Global"]["score"] < 45
    assert by["TalentBridge Staffing"]["score"] <= 20 and by["TalentBridge Staffing"]["stage"] == "nurture"
    assert by["TalentBridge Staffing"]["reason"] == "recruiter or staffing agency"
    assert by["Delta Salon"]["score"] > by["Gamma"]["score"], "owner + target industry beats an empty record"
    assert ranked[0]["company"] == "Acme AI Pvt Ltd"

    with session_scope() as s:
        lead = s.scalar(select(Lead).join(Company).where(Company.domain == "acme.ai"))
        bd = lead.score_breakdown
        assert set(bd) >= {"industry_fit", "company_size", "decision_maker", "tech_need", "budget", "_gaps"}
        assert bd["budget"]["why"].startswith("funded")
        assert sum(v["points"] for k, v in bd.items() if k != "_gaps") == pytest.approx(lead.score, abs=1)


def test_reimport_is_idempotent(crm, files):
    c, _ = files
    ingest.import_file(c)
    again = ingest.import_file(c)
    assert again.leads_created == 0 and again.leads_existing == 5
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(Lead)) == 5


def test_mapping_override_and_validation(crm, files):
    c, _ = files
    with pytest.raises(ValueError):
        ingest.import_file(c, overrides={"title": "No Such Column"})
    with pytest.raises(ValueError):
        ingest.import_file(c, overrides={"favourite_colour": "Notes"})
    rep = ingest.import_file(c, overrides={"notes": ""})
    assert "notes" not in rep.mapping and "Notes" in rep.unmapped_columns


def test_suppressed_contact_scores_zero(crm, files):
    c, _ = files
    with session_scope() as s:
        repo.suppress(s, "@acme.ai", "asked us to stop", actor="test")
    ingest.import_file(c)
    with session_scope() as s:
        by = {r["company"]: r for r in score_leads(s, Settings.load())}
        lead = s.scalar(select(Lead).join(Company).where(Company.domain == "acme.ai"))
        assert lead.do_not_contact
    assert by["Acme AI Pvt Ltd"]["score"] == 0 and by["Acme AI Pvt Ltd"]["stage"] == "nurture"


def test_scout_posting_creates_signal_and_evidence_once(crm):
    post = {"company": "Zeta Studio", "company_website": "https://zeta.studio", "role_title": "n8n automation engineer",
            "summary": "automate client onboarding and invoicing", "url": "https://wellfound.com/jobs/1-n8n"}
    with session_scope() as s:
        ingest.import_posting(s, post, "wellfound")
        ingest.import_posting(s, post, "wellfound")
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(Signal)) == 1
        assert s.scalar(select(func.count()).select_from(Evidence)) == 1
        lead = s.scalar(select(Lead))
        assert len(lead.sources) == 1 and lead.sources[0].source == "wellfound"
        r = score_leads(s, Settings.load())[0]
    assert "recent signals: hiring" in str(r) or r["score"] > 0
    with session_scope() as s:
        bd = s.scalar(select(Lead)).score_breakdown
    assert bd["activity"]["value"] == 1.0 and bd["outsourcing"]["value"] == 1.0


def test_score_step_and_cli(crm, files, capsys):
    from daccotta.agents import score_step
    from daccotta.cli import main

    c, x = files
    assert main(["import", str(c), "--no-score"]) == 0
    assert "5 new leads" in capsys.readouterr().out
    assert score_step.backlog() == 5
    assert main(["import", str(x), "--preview"]) == 0
    assert '"company_name": "Organisation"' in capsys.readouterr().out
    assert main(["score"]) == 0
    assert "scored 5" in capsys.readouterr().out
    assert score_step.backlog() == 0
    assert main(["top", "-n", "3"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].lstrip().startswith("1.") and "Acme AI Pvt Ltd" in out


def test_mcp_import_and_top(crm, files):
    from daccotta import mcp_server as m

    c, x = files
    pv = m.import_preview(str(x))
    assert pv["mapping"]["title"] == "Designation"
    out = m.import_leads(str(c), mapping={"notes": "Notes"})
    assert out["leads_created"] == 5 and out["qualified"] >= 1 and out["top"][0]["company"] == "Acme AI Pvt Ltd"
    assert "error" in m.import_leads("/nope/missing.csv")
    top = m.top_leads(limit=5)
    assert top["count"] >= 1 and top["leads"][0]["reason"]
    assert m.score_leads(stage="new")["scored"] == 0
