"""Sheet logic with the browser faked out."""
import pytest

from daccotta.db import DB, LEAD_COLUMNS
from daccotta.sheets import Sheet, SheetError, parse_tabs, to_html, to_tsv


class FakeSheet(Sheet):
    """Keeps tabs in memory; `_run` answers read/write ops like the browser script would."""

    def __init__(self, tabs):
        self.sheet_id, self.title, self._tabs = "x", "t", None
        self.store = tabs
        self.writes = []

    def _run(self, ops, timeout=0):
        out = []
        for op in ops:
            if op["op"] == "read":
                out.append({"tabs": {k: [list(r) for r in v] for k, v in self.store.items()}})
            elif op["op"] == "write":
                self.writes.append(op["tab"])
                self.store[op["tab"]] = op["_rows"]
                out.append("synthetic")
        return out

    @staticmethod
    def _write_op(name, rows):
        op = Sheet._write_op(name, rows)
        op["_rows"] = [[str(c) for c in r] for r in rows]
        return op


def leads_tab(db):
    return [LEAD_COLUMNS] + [[str(l.get(c) or "") for c in LEAD_COLUMNS] for l in db.all_leads()]


def test_formula_guard_and_newlines():
    html = to_html([["=HYPERLINK(\"x\")", "line1\nline2", "-5", "-oops"]])
    assert "<td> =HYPERLINK" in html and "line1<br>line2" in html and "<td>-5</td>" in html and "<td> -oops" in html
    assert to_tsv([["a\tb", "c\nd"]]) == "a b\tc d"


def test_parse_tabs_trims_and_reads_csv():
    tabs = parse_tabs({"tabs": {"A": [["x", " y "], ["", ""]], "B": {"csv": "k,v\npaused,yes\n"}}})
    assert tabs == {"A": [["x", "y"]], "B": [["k", "v"], ["paused", "yes"]]}


def test_stale_approve_is_not_copied_back(tmp_path):
    db = DB(tmp_path / "d.sqlite3")
    db.insert_lead({"lead_id": "L1", "status": "DRAFTED", "company": "Acme"}, "acme")
    sheet = FakeSheet({"Leads": [], "Outreach": [], "Suppression": [], "Runs": [], "Config": []})
    sheet.push(db)
    # team approves in the sheet
    rows = sheet.store["Leads"]
    rows[1][LEAD_COLUMNS.index("approve")] = "yes"
    sheet.pull(db)
    assert db.get_lead("L1")["approve"] == "yes"
    # the sender sends and clears approve; the sheet still shows the old "yes"
    db.update_lead("L1", approve="", status="SENT")
    sheet.push(db)
    assert db.get_lead("L1")["approve"] == "", "stale yes from the sheet must not re-approve"
    assert sheet.store["Leads"][1][LEAD_COLUMNS.index("approve")] == ""


def test_edit_made_during_round_survives(tmp_path):
    db = DB(tmp_path / "d.sqlite3")
    db.insert_lead({"lead_id": "L1", "status": "DRAFTED", "company": "Acme"}, "acme")
    sheet = FakeSheet({"Leads": [], "Outreach": [], "Suppression": [], "Runs": [], "Config": []})
    sheet.push(db)
    sheet.store["Leads"][1][LEAD_COLUMNS.index("notes")] = "call after 5pm"   # typed mid-round
    sheet.push(db)
    assert db.get_lead("L1")["notes"] == "call after 5pm"


def test_refuses_to_overwrite_foreign_tab(tmp_path):
    db = DB(tmp_path / "d.sqlite3")
    sheet = FakeSheet({"Leads": [["Name", "Phone"], ["Bob", "1"]], "Outreach": [], "Suppression": [], "Runs": [], "Config": []})
    with pytest.raises(SheetError):
        sheet.push(db)
    assert sheet.writes == []


def test_init_only_fills_empty_tabs(tmp_path):
    sheet = FakeSheet({"Leads": [], "Outreach": [["id"]], "Suppression": [], "Runs": [], "Config": [["key", "value"], ["paused", "yes"]]})
    sheet.init()
    assert "Config" not in sheet.writes and "Outreach" not in sheet.writes
    assert sheet.store["Leads"][0] == LEAD_COLUMNS
