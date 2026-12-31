"""Google Sheet sync: read-only, every lead tab, dedupe, playbook-driven, no browser needed here."""
from __future__ import annotations

import pytest

from daccotta.crm.session import session_scope
from daccotta.services import playbook, sheet_import
from daccotta.services.steps import StepError, run_step

URL = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEF/edit?gid=0#gid=0"
TABS = {
    "White leads": [["Company", "Website", "Industry", "Size", "Founder", "Role", "Email", "Status"],
                    ["Delta Salon", "deltasalon.in", "Salon", "12", "Asha K", "Owner", "asha@deltasalon.in", "warm"],
                    ["Zeta Films", "zetafilms.com", "Production house", "25", "Ravi", "Founder", "ravi@zetafilms.com", ""],
                    ["Delta Salon Pvt Ltd", "https://deltasalon.in", "", "", "", "", "", ""],
                    ["", "", "", "", "", "", "", ""]],
    "Config": [["key", "value"], ["paused", "no"]],          # legacy pipeline tab: ignored
    "Empty": [["Company"]],
}


@pytest.fixture
def fake_sheet(monkeypatch, tmp_path):
    monkeypatch.setenv("DACCOTTA_DATA_DIR", str(tmp_path / "data"))
    calls = []

    def fake_harness(script, params=None, timeout=0, owner=""):
        calls.append((script, params))
        return {"ok": True, "title": "Daccotta leads - Google Sheets",
                "data": {"tabs": {k: [list(r) for r in v] for k, v in TABS.items()}}}

    monkeypatch.setattr(sheet_import, "run_harness", fake_harness)
    monkeypatch.setattr("daccotta.services.steps._browser_ready", lambda: None)
    from daccotta.services import steps
    monkeypatch.setattr(steps.STEPS["import_sheet"], "check", lambda: None)
    return calls


def test_reader_script_is_read_only():
    s = sheet_import._READ_ONLY_SCRIPT
    for forbidden in ("press_key", "type_text", "click", "paste", "Cmd", "insertText", "dispatchEvent"):
        assert forbidden not in s
    assert sheet_import.sheet_id_from(URL) == "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEF"
    with pytest.raises(sheet_import.SheetReadError):
        sheet_import.sheet_id_from("https://example.com/not-a-sheet")


def test_preview_and_import(crm, fake_sheet):
    pv = sheet_import.preview_sheet(URL)
    assert pv["title"] == "Daccotta leads"
    assert [t["tab"] for t in pv["tabs"]] == ["White leads"], "legacy and empty tabs skipped"
    assert pv["tabs"][0]["mapping"]["contact_name"] == "Founder" and pv["tabs"][0]["rows"] == 3, "blank rows ignored"

    out = sheet_import.import_sheet(URL)
    tab = out["tabs"][0]
    assert (out["leads_created"], tab["duplicate_rows_merged"], tab["skipped_count"]) == (2, 1, 0)
    again = sheet_import.import_sheet(URL)
    assert again["leads_created"] == 0 and again["leads_existing"] == 2, "re-sync never duplicates"


def test_step_uses_playbook_and_permission(crm, fake_sheet):
    assert run_step("import_sheet", owner_approved=True)["needs_input"] == "lead_sheets"
    with session_scope() as s:
        playbook.update(s, {"lead_sheets": [URL]}, actor="test", said="this is our sheet")
    with pytest.raises(StepError, match="owner's OK"):
        run_step("import_sheet")
    out = run_step("import_sheet", owner_approved=True)
    assert out["leads_created"] == 2 and out["scoring"]["scored"] == 2


def test_planner_proposes_sync_then_asks_interval(crm, fake_sheet):
    from daccotta.services import planner

    with session_scope() as s:
        playbook.update(s, {"lead_sheets": [URL]}, actor="test")
        acts = planner.next_actions(s)
    assert acts[0]["step"] == "import_sheet" and acts[0]["kind"] == "ask_owner"
    assert not any(a.get("key") == "sheet_sync_every_hours" for a in acts), "interval asked only after a sync"
    run_step("import_sheet", owner_approved=True)
    with session_scope() as s:
        acts = planner.next_actions(s)
    assert any(a.get("key") == "sheet_sync_every_hours" for a in acts)
    with session_scope() as s:
        playbook.update(s, {"sheet_sync_every_hours": 6, "autonomy_import": "auto"}, actor="test")
        acts = planner.next_actions(s)
    assert not any(a.get("step") == "import_sheet" for a in acts), "just synced: not due"


def test_bad_sheet_link_rejected(crm):
    with session_scope() as s, pytest.raises(playbook.PlaybookError, match="Google Sheets"):
        playbook.update(s, {"lead_sheets": ["https://example.com/x"]}, actor="test")


def test_legacy_sheet_writes_are_off(monkeypatch):
    from daccotta import sheets

    monkeypatch.setenv("GOOGLE_SHEET_ID", "x" * 30)
    with pytest.raises(sheets.SheetError, match="switched off"):
        sheets.Sheet()._run([{"op": "write"}])
