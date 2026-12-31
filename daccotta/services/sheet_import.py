"""Read the team's Google Sheets (read-only) and import their rows into the CRM.

Runs through the logged-in Chrome (Browser Harness): the sheet stays private, no Google Cloud
setup. The browser script below only opens the sheet and fetches its read-only HTML view; it has
no code that types, clicks, pastes or edits. Rows go through the same mapping and dedupe as files.
"""
from __future__ import annotations

import re
from typing import Any

from ..browser import run_harness
from ..sheets import _READ_JS, parse_tabs
from .ingest import ImportReport, detect_mapping, header_signature, import_table, load_profile

# Tabs the legacy pipeline wrote; they aren't lead lists.
LEGACY_TABS = {"outreach", "suppression", "runs", "config"}

_READ_ONLY_SCRIPT = r"""
name_session("daccotta-sheet-reader")
try:
    new_tab("https://docs.google.com/spreadsheets/d/" + P["sheet_id"] + "/edit")
    wait_for_load(30)
    wait(3)
    url = js("location.href")
    if "accounts.google.com" in url or "ServiceLogin" in url:
        emit({"ok": False, "error": "not_signed_in", "detail": "Chrome isn't signed in to a Google account that can open this sheet"})
    else:
        title = js("document.title")
        emit({"ok": True, "title": title, "data": js(P["read_js"])})
finally:
    release_tabs()
"""


class SheetReadError(RuntimeError):
    pass


def sheet_id_from(url_or_id: str) -> str:
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]{20,})", url_or_id or "")
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{20,}", (url_or_id or "").strip()):
        return url_or_id.strip()
    raise SheetReadError(f"not a Google Sheets link: {url_or_id!r}")


def read_sheet(url_or_id: str, timeout: int = 240) -> tuple[str, dict[str, list[list[str]]]]:
    sid = sheet_id_from(url_or_id)
    res = run_harness(_READ_ONLY_SCRIPT, {"sheet_id": sid, "read_js": _READ_JS}, timeout=timeout,
                      owner="daccotta-sheet-reader")
    if not res.get("ok"):
        raise SheetReadError(f"{res.get('error')}: {res.get('detail', '')}")
    title = re.sub(r"\s*-\s*Google Sheets\s*$", "", res.get("title") or "")
    return title, parse_tabs(res.get("data") or {})


def _table(rows: list[list[str]]) -> tuple[list[str], list[dict[str, str]]]:
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return [], []
    width = max(len(r) for r in rows)
    headers = [(h.strip() or f"column_{i + 1}") for i, h in enumerate(rows[0] + [""] * (width - len(rows[0])))]
    out = []
    for r in rows[1:]:
        r = r + [""] * (width - len(r))
        out.append({h: v.strip() for h, v in zip(headers, r)})
    return headers, out


def lead_tabs(tabs: dict[str, list[list[str]]], only: list[str] | None = None) -> dict[str, list[list[str]]]:
    if only:
        wanted = {t.strip().lower() for t in only}
        return {n: r for n, r in tabs.items() if n.strip().lower() in wanted}
    return {n: r for n, r in tabs.items() if n.strip().lower() not in LEGACY_TABS and len(r) > 1}


def preview_sheet(url: str, tabs: list[str] | None = None) -> dict[str, Any]:
    title, all_tabs = read_sheet(url)
    out = {"title": title, "all_tabs": {n: max(len(r) - 1, 0) for n, r in all_tabs.items()}, "tabs": []}
    for name, rows in lead_tabs(all_tabs, tabs).items():
        headers, recs = _table(rows)
        saved = load_profile(header_signature(headers))
        mapping = saved or detect_mapping(headers)
        out["tabs"].append({"tab": name, "rows": len(recs), "headers": headers, "mapping": mapping,
                            "mapping_source": "saved profile" if saved else "detected",
                            "unmapped_columns": [h for h in headers if h not in mapping.values()],
                            "missing_key_fields": [f for f in ("company_name", "website") if f not in mapping],
                            "sample": [{f: r.get(h) for f, h in mapping.items()} for r in recs[:2]]})
    return out


def import_sheet(url: str, *, tabs: list[str] | None = None, overrides: dict[str, dict[str, str]] | None = None,
                 save: bool = True, actor: str = "sheet") -> dict[str, Any]:
    """Import every lead tab (or the named ones). `overrides` maps tab name -> {field: column}."""
    sid = sheet_id_from(url)
    title, all_tabs = read_sheet(url)
    reports: list[dict[str, Any]] = []
    lead_ids: list[int] = []
    for name, rows in lead_tabs(all_tabs, tabs).items():
        headers, recs = _table(rows)
        if not headers:
            continue
        try:
            rep: ImportReport = import_table(headers, recs, label=f"{title or sid} / {name}", source="gsheet",
                                             url_prefix=f"https://docs.google.com/spreadsheets/d/{sid}#tab={name}",
                                             overrides=(overrides or {}).get(name), save=save, actor=actor)
        except ValueError as e:
            reports.append({"tab": name, "error": str(e)})
            continue
        d = rep.as_dict()
        d["tab"] = name
        lead_ids += rep.lead_ids
        reports.append({k: v for k, v in d.items() if k not in ("lead_ids", "batch_id", "file")})
    return {"sheet": title or sid, "tabs": reports, "lead_ids": lead_ids,
            "leads_created": sum(r.get("leads_created", 0) for r in reports),
            "leads_existing": sum(r.get("leads_existing", 0) for r in reports)}
