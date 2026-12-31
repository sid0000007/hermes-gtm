"""Google Sheet mirror through the browser: Browser Harness drives the sheet in the logged-in
Chrome. No service account, no Google Cloud project.

Tabs: Leads, Outreach, Suppression, Runs, Config.
- Read: inside the sheet's tab, fetch the sheet's HTML view (same session, same origin) and
  parse every tab's cells. Fallback: the gviz CSV endpoint.
- Write: select the tab, clear it, paste an HTML table at A1, then read it back to verify.
  Falls back to a real clipboard paste (Cmd+V) if the synthetic paste is ignored.
- Never touches other tabs, and refuses to overwrite a tab whose A1 isn't our header.

Each round: pull() merges the team's columns (approve, human_status, notes) into SQLite and
returns the Config overrides; push() re-reads, merges again, then rewrites the tabs.
"""
from __future__ import annotations

import csv
import io
import json
from html import escape
from typing import Any

from .browser import BrowserError, run_harness
from .config import env
from .db import DB, HUMAN_COLUMNS, LEAD_COLUMNS, rows_as_table

OUTREACH_COLUMNS = ["id", "lead_id", "kind", "to_email", "subject", "body", "dry_run", "sent_at"]
SUPPRESSION_COLUMNS = ["email", "reason", "added_at"]
RUN_COLUMNS = ["id", "at", "agent", "processed", "ok", "failed", "note"]
CONFIG_HELP = [
    ["key", "value", "what it does"],
    ["paused", "no", "yes = the orchestrator does nothing (kill switch)"],
    ["sending.enabled", "no", "yes = really send emails; no = dry run"],
    ["pipeline.require_approval", "yes", "yes = only send drafts with approve = yes"],
    ["limits.daily_emails", "30", "max emails per day, first touches + follow-ups"],
    ["limits.daily_llm_budget_usd", "1.00", "max AI spend per day in USD"],
    ["limits.scrape_runs_per_day", "2", "how many scraping rounds per day"],
    ["pipeline.batch_size", "10", "rows each agent handles per round"],
    ["icp.min_score", "60", "leads scoring below this are rejected"],
    ["company.calendly_url", "", "booking link the closer sends to interested leads"],
]
TABS = {"Leads": LEAD_COLUMNS, "Outreach": OUTREACH_COLUMNS, "Suppression": SUPPRESSION_COLUMNS,
        "Runs": RUN_COLUMNS, "Config": CONFIG_HELP[0]}

# ---- script run inside Browser Harness ------------------------------------------------
_READ_JS = r"""
(async () => {
  const base = location.pathname.replace(/\/(edit|htmlview).*$/, '');
  const cellText = td => { const c = td.cloneNode(true); c.querySelectorAll('br').forEach(b => b.replaceWith('\n'));
                           return (c.textContent || '').replace(/\u00a0/g, ' '); };
  const tableRows = t => t ? [...t.querySelectorAll('tbody tr')]
      .map(tr => [...tr.querySelectorAll('td')].filter(td => !/freezebar/.test(td.className)).map(cellText)) : null;
  const out = {mode: 'htmlview', tabs: {}};
  try {
    const r = await fetch(base + '/htmlview', {credentials: 'include'});
    if (!r.ok) throw new Error('htmlview HTTP ' + r.status);
    const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
    const buttons = [...doc.querySelectorAll('[id^="sheet-button-"]')];
    if (!buttons.length) throw new Error('no sheet menu in htmlview');
    for (const b of buttons) {
      const gid = b.id.replace('sheet-button-', '');
      let rows = tableRows(doc.querySelector('div[id="' + gid + '"] table'));
      if (!rows || !rows.length) {
        const r2 = await fetch(base + '/htmlview/sheet?headers=false&gid=' + gid, {credentials: 'include'});
        if (r2.ok) rows = tableRows(new DOMParser().parseFromString(await r2.text(), 'text/html').querySelector('table'));
      }
      out.tabs[b.innerText.trim() || b.textContent.trim()] = rows || [];
    }
    return out;
  } catch (e) {
    const names = [...document.querySelectorAll('.docs-sheet-tab')].map(t => t.innerText.trim());
    const fb = {mode: 'gviz', reason: String(e), tabs: {}};
    for (const n of names) {
      const r = await fetch(base + '/gviz/tq?tqx=out:csv&headers=0&sheet=' + encodeURIComponent(n), {credentials: 'include'});
      fb.tabs[n] = r.ok ? {csv: await r.text()} : [];
    }
    return fb;
  }
})()
"""

_SCRIPT = r"""
import re, time
READ_JS = P["read_js"]

def fail(code, detail=""):
    emit({"ok": False, "error": code, "detail": detail})
    release_tabs()
    raise SystemExit(0)

def wait_until(check, timeout=20, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if check():
                return True
        except Exception:
            pass
        wait(step)
    return False

def body_text():
    return js("document.body ? document.body.innerText : ''") or ""

def tab_names():
    return js("[...document.querySelectorAll('.docs-sheet-tab')].map(t => t.innerText.trim())") or []

def click_js(expr):
    r = js("(() => { const e = " + expr + "; if (!e) return null; const b = e.getBoundingClientRect(); return [b.x + b.width/2, b.y + b.height/2]; })()")
    if not r:
        return False
    click_at_xy(r[0], r[1])
    return True

def select_tab(name):
    ok = click_js("[...document.querySelectorAll('.docs-sheet-tab')].find(t => t.innerText.trim() === %s)" % _json.dumps(name))
    wait(1.5)
    return ok

def goto_cell(ref):
    if not click_js("document.querySelector('#t-name-box')"):
        fail("no_name_box", "Sheets toolbar not found")
    js("document.querySelector('#t-name-box').select()")
    type_text(ref)
    press_key("Enter")
    wait(0.8)

def add_tab(name):
    if name in tab_names():
        return True
    btns = [n for n in cdp("Accessibility.getFullAXTree")["nodes"]
            if (n.get("role") or {}).get("value") == "button" and ((n.get("name") or {}).get("value") or "").startswith("Add Sheet")
            and n.get("backendDOMNodeId") and not n.get("ignored")]
    if not btns:
        fail("no_add_sheet_button")
    q = cdp("DOM.getBoxModel", backendNodeId=btns[0]["backendDOMNodeId"])["model"]["content"]
    click_at_xy(sum(q[0::2]) / 4, sum(q[1::2]) / 4)
    wait(2)
    r = js("(() => { const t = document.querySelector('.docs-sheet-active-tab'); if (!t) return null; const b = t.getBoundingClientRect(); return [b.x + b.width/2, b.y + b.height/2]; })()")
    if not r:
        fail("new_tab_not_found")
    click_at_xy(r[0], r[1], clicks=2)
    wait(1)
    press_key("a", modifiers=4)
    type_text(name)
    press_key("Enter")
    return wait_until(lambda: name in tab_names(), 10)

def read_all():
    return js(READ_JS)

def tab_rows(data, name):
    t = (data or {}).get("tabs", {}).get(name)
    if isinstance(t, dict):  # gviz CSV
        import csv, io
        return list(csv.reader(io.StringIO(t.get("csv", ""))))
    return t or []

def written_ok(name, first, n_rows):
    rows = [r for r in tab_rows(read_all(), name) if any(c.strip() for c in r)]
    return bool(rows) and rows[0] and rows[0][0].strip() == first and len(rows) >= n_rows

def paste_synthetic(html, tsv):
    return js('''(() => {
      const f = document.querySelector('.docs-texteventtarget-iframe');
      const t = f && f.contentDocument && (f.contentDocument.querySelector('[contenteditable=true]') || f.contentDocument.body);
      if (!t) return false;
      const dt = new DataTransfer(); dt.setData('text/html', %s); dt.setData('text/plain', %s);
      t.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
      return true; })()''' % (_json.dumps(html), _json.dumps(tsv)))

def paste_clipboard(html, tsv):
    cdp("Browser.grantPermissions", permissions=["clipboardReadWrite", "clipboardSanitizedWrite"], origin="https://docs.google.com")
    cdp("Emulation.setFocusEmulationEnabled", enabled=True)
    try:
        js("navigator.clipboard.write([new ClipboardItem({'text/html': new Blob([%s], {type: 'text/html'}), 'text/plain': new Blob([%s], {type: 'text/plain'})})]).then(() => true)" % (_json.dumps(html), _json.dumps(tsv)))
        goto_cell("A1")
        base = dict(key="v", code="KeyV", modifiers=4, windowsVirtualKeyCode=86, nativeVirtualKeyCode=86)
        cdp("Input.dispatchKeyEvent", type="keyDown", commands=["paste"], **base)
        cdp("Input.dispatchKeyEvent", type="keyUp", **base)
    finally:
        cdp("Emulation.setFocusEmulationEnabled", enabled=False)

def write_tab(op):
    name = op["tab"]
    if not select_tab(name):
        fail("tab_missing", name)
    goto_cell("A1")
    press_key("a", modifiers=4)     # select the whole tab
    press_key("Delete")             # clear values
    wait(1)
    goto_cell("A1")
    paste_synthetic(op["html"], op["tsv"])
    if wait_until(lambda: written_ok(name, op["first"], op["rows"]), 25, 3):
        return "synthetic"
    paste_clipboard(op["html"], op["tsv"])
    if wait_until(lambda: written_ok(name, op["first"], op["rows"]), 30, 3):
        return "clipboard"
    fail("write_unverified", name)

name_session("daccotta-sheet")
results = []
try:
    new_tab("https://docs.google.com/spreadsheets/d/%s/edit" % P["sheet_id"])
    wait_for_load(45)
    if "accounts.google.com" in (page_info().get("url") or ""):
        fail("not_logged_in", "Chrome is not signed in to Google")
    if not wait_until(lambda: tab_names(), 45):
        fail("sheet_not_loaded", body_text()[:300])
    writes = [op for op in P["ops"] if op["op"] in ("write", "add_tab")]
    if writes and re.search(r"\bView only\b|Request edit access", body_text()):
        fail("no_edit_access", "this Google account can only view the sheet")
    for op in P["ops"]:
        if op["op"] == "read":
            results.append(read_all())
        elif op["op"] == "add_tab":
            results.append(add_tab(op["tab"]))
        elif op["op"] == "write":
            results.append(write_tab(op))
    emit({"ok": True, "title": js("document.title"), "results": results})
finally:
    release_tabs()
"""


class SheetError(RuntimeError):
    pass


def _clean(v: Any) -> str:
    s = "" if v is None else str(v)
    s = s[:49000]  # Sheets' cell limit is 50k characters
    if s[:1] in ("=", "+", "@") or (s[:1] == "-" and not _is_number(s)):
        s = " " + s  # never let scraped text become a formula
    return s


def _is_number(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def to_html(rows: list[list[Any]]) -> str:
    body = "".join("<tr>" + "".join(f"<td>{escape(_clean(c)).replace(chr(10), '<br>')}</td>" for c in r) + "</tr>"
                   for r in rows)
    return f"<meta charset='utf-8'><table>{body}</table>"


def to_tsv(rows: list[list[Any]]) -> str:
    return "\n".join("\t".join(_clean(c).replace("\t", " ").replace("\n", " ") for c in r) for r in rows)


def parse_tabs(read_result: dict) -> dict[str, list[list[str]]]:
    """Normalize a read result to {tab: rows}, trailing empty rows and cells removed."""
    tabs = {}
    for name, t in (read_result or {}).get("tabs", {}).items():
        rows = list(csv.reader(io.StringIO(t.get("csv", "")))) if isinstance(t, dict) else (t or [])
        rows = [[c.strip() for c in r] for r in rows]
        while rows and not any(rows[-1]):
            rows.pop()
        tabs[name] = rows
    return tabs


def _writes_allowed() -> bool:
    from .config import Settings

    return bool(Settings.load().get("sheet.allow_writes", False))


class Sheet:
    """Same interface the orchestrator used with the API version."""

    def __init__(self):
        self.sheet_id = env("GOOGLE_SHEET_ID", required=True)
        self.title = ""
        self._tabs: dict[str, list[list[str]]] | None = None

    # ---- browser session ------------------------------------------------------------
    def _run(self, ops: list[dict], timeout: int = 300) -> list:
        if any(op.get("op") != "read" for op in ops) and not _writes_allowed():
            raise SheetError("writing to the Google Sheet is switched off: the team maintains it by hand. "
                             "Set sheet.allow_writes: true in config/settings.yaml to re-enable the old mirror.")
        try:
            res = run_harness(_SCRIPT, {"sheet_id": self.sheet_id, "ops": ops, "read_js": _READ_JS},
                              timeout=timeout, owner="daccotta-sheet")
        except BrowserError as e:
            raise SheetError(str(e)) from e
        if not res.get("ok"):
            raise SheetError(f"{res.get('error')}: {res.get('detail', '')}")
        self.title = res.get("title", "")
        return res["results"]

    def read(self) -> dict[str, list[list[str]]]:
        self._tabs = parse_tabs(self._run([{"op": "read"}])[0])
        return self._tabs

    # ---- public API -----------------------------------------------------------------
    def init(self) -> list[str]:
        """Create missing pipeline tabs and headers. Never touches tabs that hold data."""
        tabs = self.read()
        missing = [t for t in TABS if t not in tabs]
        if missing:
            self._run([{"op": "add_tab", "tab": t} for t in missing])
            tabs = self.read()
        writes = []
        for name, header in TABS.items():
            if tabs.get(name):
                continue
            rows = CONFIG_HELP if name == "Config" else [header]
            writes.append(self._write_op(name, rows))
        if writes:
            self._run(writes, timeout=120 + 90 * len(writes))
        return missing

    def pull(self, db: DB) -> dict[str, str]:
        """Read the sheet once: merge team edits into SQLite, return Config overrides."""
        tabs = self.read()
        self._merge_human_edits(db, tabs.get("Leads", []))
        return self._overrides(tabs.get("Config", []))

    def config_overrides(self) -> dict[str, str]:
        return self._overrides((self._tabs or self.read()).get("Config", []))

    def pull_human_edits(self, db: DB) -> int:
        return self._merge_human_edits(db, self.read().get("Leads", []))

    def push(self, db: DB) -> None:
        tabs = self.read()                       # re-read so edits made during the round survive
        self._merge_human_edits(db, tabs.get("Leads", []))
        for name in ("Leads", "Outreach", "Suppression", "Runs"):
            if name not in tabs:
                raise SheetError(f"tab {name!r} is missing; run `daccotta init-sheet`")
            first = tabs[name][0][0] if tabs[name] and tabs[name][0] else ""
            if first and first != TABS[name][0]:
                raise SheetError(f"tab {name!r} holds other data (A1={first!r}); rename it and run init-sheet")
        ops = [
            self._write_op("Leads", [LEAD_COLUMNS] + rows_as_table(db.all_leads(), LEAD_COLUMNS)),
            self._write_op("Outreach", [OUTREACH_COLUMNS] + rows_as_table(db.outreach_rows(), OUTREACH_COLUMNS)),
            self._write_op("Suppression", [SUPPRESSION_COLUMNS] + rows_as_table(db.suppression_rows(), SUPPRESSION_COLUMNS)),
            self._write_op("Runs", [RUN_COLUMNS] + rows_as_table(db.recent_runs(300), RUN_COLUMNS)),
        ]
        self._run(ops, timeout=600)
        self._remember_pushed(db)

    def set_config(self, key: str, value: str) -> None:
        rows = [list(r) for r in (self.read().get("Config") or CONFIG_HELP)]
        for r in rows[1:]:
            if r and r[0] == key:
                r[1:2] = [value]
                break
        else:
            rows.append([key, value, ""])
        self._run([self._write_op("Config", rows)], timeout=200)

    # ---- helpers --------------------------------------------------------------------
    @staticmethod
    def _write_op(name: str, rows: list[list[Any]]) -> dict:
        return {"op": "write", "tab": name, "html": to_html(rows), "tsv": to_tsv(rows),
                "first": str(rows[0][0]), "rows": len(rows)}

    @staticmethod
    def _overrides(rows: list[list[str]]) -> dict[str, str]:
        return {r[0]: (r[1] if len(r) > 1 else "") for r in rows[1:] if r and r[0]}

    @staticmethod
    def _merge_human_edits(db: DB, rows: list[list[str]]) -> int:
        """Take a team column from the sheet only if it changed since we last wrote the sheet.
        Otherwise a value the pipeline just cleared (e.g. approve after a send) would be copied
        back from the stale sheet and silently approve the next draft."""
        if len(rows) < 2 or "lead_id" not in rows[0]:
            return 0
        pushed = json.loads(db.kv_get("sheet_pushed_human", "{}") or "{}")  # lead -> last sheet values
        idx = {name: i for i, name in enumerate(rows[0])}
        changed = 0
        for row in rows[1:]:
            get = lambda c: row[idx[c]].strip() if c in idx and idx[c] < len(row) else ""  # noqa: E731
            lead_id = get("lead_id")
            current = db.get_lead(lead_id) if lead_id else None
            if not current:
                continue
            last = pushed.get(lead_id, {})
            edits = {c: get(c) for c in HUMAN_COLUMNS
                     if get(c) != (current.get(c) or "") and (lead_id not in pushed or get(c) != last.get(c, ""))}
            if edits:
                db.update_lead(lead_id, **edits)
                changed += 1
            pushed[lead_id] = {c: get(c) for c in HUMAN_COLUMNS}  # last value seen in the sheet
        db.kv_set("sheet_pushed_human", json.dumps(pushed))
        return changed

    @staticmethod
    def _remember_pushed(db: DB) -> None:
        snap = {l["lead_id"]: {c: l.get(c) or "" for c in HUMAN_COLUMNS} for l in db.all_leads()}
        db.kv_set("sheet_pushed_human", json.dumps(snap))
