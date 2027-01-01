"""Lead intake: CSV/XLSX files and job-board postings into the CRM.

    preview = preview_file("leads.xlsx")            # detected column mapping + sample rows
    report  = import_file("leads.xlsx", overrides={"title": "Designation"}, save_profile=True)

Column mapping is deterministic (header synonyms). A confirmed mapping is saved as a profile
keyed by the file's header signature, so the next file with the same columns imports without
questions. Deduplication happens in the CRM repository: one company per domain / LinkedIn
page / normalized name, one lead per company, every sighting kept as a source.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import data_dir
from ..crm import repo
from ..crm.models import Evidence, Signal
from ..crm.session import session_scope

# ---- column mapping ------------------------------------------------------------------
FIELDS: dict[str, list[str]] = {
    "company_name": ["company", "company name", "organization", "organisation", "org", "account", "account name",
                     "business", "business name", "employer", "startup", "brand", "client"],
    "website": ["website", "url", "company url", "domain", "company domain", "site", "web", "homepage",
                "company website", "website url", "web address"],
    "company_linkedin": ["company linkedin", "linkedin company", "company linkedin url", "company li",
                         "linkedin page", "company linkedin page"],
    "industry": ["industry", "sector", "vertical", "category", "market", "business type", "niche"],
    "size": ["employees", "employee count", "headcount", "company size", "size", "employees count",
             "number of employees", "no of employees", "team size", "staff", "employee range"],
    "country": ["country", "hq country", "company country"],
    "city": ["city", "location", "hq", "headquarters", "region", "state", "hq location", "company location"],
    "description": ["description", "about", "company description", "summary", "overview", "tagline",
                    "what they do", "bio", "short description"],
    "funding": ["funding", "funding stage", "stage", "last funding", "last funding type", "total funding",
                "round", "funding round", "investment stage"],
    "contact_name": ["full name", "contact", "contact name", "person", "founder", "founder name",
                     "decision maker", "lead name", "prospect", "owner name", "poc"],
    "first_name": ["first name", "firstname", "given name", "fname"],
    "last_name": ["last name", "lastname", "surname", "family name", "lname"],
    "title": ["title", "job title", "position", "role", "designation", "contact title", "job role"],
    "email": ["email", "email address", "work email", "e mail", "mail", "contact email", "business email"],
    "contact_linkedin": ["linkedin", "linkedin url", "profile url", "person linkedin", "linkedin profile",
                         "contact linkedin", "li profile", "linkedin profile url"],
    "phone": ["phone", "mobile", "phone number", "contact number", "cell", "whatsapp", "telephone"],
    "source_url": ["source", "source url", "link", "job url", "posting url", "job link", "listing url"],
    "tech": ["technologies", "tech stack", "tools", "stack", "technology"],
    "notes": ["notes", "comments", "remarks", "note"],
    # what the company is hiring for (job-board / freelance sheets): becomes a dated hiring signal
    "hiring_role": ["role title", "hiring for", "opening", "job opening", "vacancy", "gig", "job", "requirement",
                    "posting title", "job title posted"],
}
_EMPTY = {"", "n/a", "na", "-", "--", "null", "none", "nil", "unknown", "#n/a"}


def norm_header(h: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", str(h or "").lower())).strip()


def header_signature(headers: Iterable[str]) -> str:
    return hashlib.sha1("|".join(sorted(norm_header(h) for h in headers if h)).encode()).hexdigest()[:16]


def detect_mapping(headers: list[str]) -> dict[str, str]:
    """field -> original header. Exact synonym matches win; then 'contains' matches for the rest."""
    normed = {h: norm_header(h) for h in headers if norm_header(h)}
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for fld, syns in FIELDS.items():
        for h, n in normed.items():
            if h not in used and n in syns:
                mapping[fld], _ = h, used.add(h)
                break
    for fld, syns in FIELDS.items():
        if fld in mapping:
            continue
        for h, n in normed.items():
            if h not in used and any(len(s) > 3 and re.search(rf"\b{re.escape(s)}\b", n) for s in syns):
                mapping[fld], _ = h, used.add(h)
                break
    # A "role"/"title" column in a sheet with no person in it is the job being hired for, not a contact's title.
    person = {"contact_name", "first_name", "last_name", "email", "contact_linkedin"}
    if "title" in mapping and "hiring_role" not in mapping and not person & mapping.keys():
        mapping["hiring_role"] = mapping.pop("title")
    # A bare "Name" column: the person if there's a company column, otherwise the company.
    for h, n in normed.items():
        if h not in used and n == "name":
            mapping["contact_name" if "company_name" in mapping else "company_name"] = h
            used.add(h)
    return mapping


# ---- reading files -------------------------------------------------------------------
def read_table(path: str | Path, sheet: str | None = None) -> tuple[list[str], list[dict[str, str]]]:
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"no such file: {p}")
    if p.suffix.lower() in (".xlsx", ".xlsm"):
        return _read_xlsx(p, sheet)
    if p.suffix.lower() in (".csv", ".tsv", ".txt"):
        return _read_csv(p)
    raise ValueError(f"unsupported file type {p.suffix!r}: use .csv, .tsv or .xlsx")


def _read_csv(p: Path) -> tuple[list[str], list[dict[str, str]]]:
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    try:
        dialect = csv.Sniffer().sniff(text[:5000], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    return _rows_to_dicts(rows)


def _read_xlsx(p: Path, sheet: str | None) -> tuple[list[str], list[dict[str, str]]]:
    from openpyxl import load_workbook

    wb = load_workbook(p, read_only=True, data_only=True)
    try:
        ws = wb[sheet] if sheet else wb.worksheets[0]
        rows = [["" if v is None else str(v) for v in r] for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()
    return _rows_to_dicts([r for r in rows if any(c.strip() for c in r)])


def _rows_to_dicts(rows: list[list[str]]) -> tuple[list[str], list[dict[str, str]]]:
    if not rows:
        return [], []
    headers = [h.strip() or f"column_{i + 1}" for i, h in enumerate(rows[0])]
    out = []
    for r in rows[1:]:
        r = list(r) + [""] * (len(headers) - len(r))
        out.append({h: (v or "").strip() for h, v in zip(headers, r)})
    return headers, out


# ---- profiles ------------------------------------------------------------------------
def _profiles_dir() -> Path:
    d = data_dir() / "import_profiles"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_profile(signature: str) -> dict[str, str] | None:
    f = _profiles_dir() / f"{signature}.json"
    return json.loads(f.read_text())["mapping"] if f.exists() else None


def save_profile(signature: str, headers: list[str], mapping: dict[str, str]) -> Path:
    f = _profiles_dir() / f"{signature}.json"
    f.write_text(json.dumps({"headers": headers, "mapping": mapping,
                             "saved_at": datetime.now(timezone.utc).isoformat()}, indent=2))
    return f


# ---- value parsing -------------------------------------------------------------------
def clean(v: Any) -> str | None:
    s = re.sub(r"\s+", " ", str(v or "")).strip()
    return None if s.lower() in _EMPTY else s


BANDS = [(1, 10, "1-10"), (11, 50, "11-50"), (51, 200, "51-200"), (201, 500, "201-500"),
         (501, 1000, "501-1000"), (1001, 5000, "1001-5000"), (5001, 10**9, "5000+")]


def parse_size(v: str | None) -> tuple[str | None, int | None]:
    """'11-50' / '51 to 200 employees' / '1,000+' / '35' -> (band, representative headcount)."""
    if not v:
        return None, None
    nums = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", v)]
    if not nums:
        return None, None
    n = (nums[0] + nums[1]) // 2 if len(nums) >= 2 else nums[0]
    for lo, hi, band in BANDS:
        if lo <= n <= hi:
            return band, n
    return None, n


# ---- import --------------------------------------------------------------------------
@dataclass
class ImportReport:
    file: str
    batch_id: str
    rows: int = 0
    companies_created: int = 0
    companies_matched: int = 0
    leads_created: int = 0
    leads_existing: int = 0
    duplicate_rows_merged: int = 0
    contacts_created: int = 0
    skipped: list[dict[str, Any]] = field(default_factory=list)
    mapping: dict[str, str] = field(default_factory=dict)
    unmapped_columns: list[str] = field(default_factory=list)
    lead_ids: list[int] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["skipped_count"] = len(self.skipped)
        d["skipped"] = self.skipped[:20]
        d["lead_ids"] = self.lead_ids[:200]
        return d


def preview_file(path: str | Path, sheet: str | None = None, sample: int = 3) -> dict[str, Any]:
    headers, rows = read_table(path, sheet)
    sig = header_signature(headers)
    saved = load_profile(sig)
    mapping = saved or detect_mapping(headers)
    return {"file": str(path), "rows": len(rows), "headers": headers, "signature": sig,
            "mapping": mapping, "mapping_source": "saved profile" if saved else "detected",
            "unmapped_columns": [h for h in headers if h not in mapping.values()],
            "missing_key_fields": [f for f in ("company_name", "website") if f not in mapping],
            "sample": [{f: r.get(h) for f, h in mapping.items()} for r in rows[:sample]]}


def import_file(path: str | Path, *, overrides: dict[str, str] | None = None, sheet: str | None = None,
                source: str | None = None, save: bool = False, actor: str = "import") -> ImportReport:
    headers, rows = read_table(path, sheet)
    return import_table(headers, rows, label=str(path), source=source or Path(path).suffix.lower().lstrip(".") or "file",
                        url_prefix=f"file://{Path(path).name}", overrides=overrides, save=save, actor=actor)


def resolve_mapping(headers: list[str], overrides: dict[str, str] | None = None,
                    save: bool = False) -> dict[str, str]:
    sig = header_signature(headers)
    mapping = dict(load_profile(sig) or detect_mapping(headers))
    for fld, header in (overrides or {}).items():
        if fld not in FIELDS:
            raise ValueError(f"unknown field {fld!r}; fields: {', '.join(FIELDS)}")
        if header and header not in headers:
            raise ValueError(f"column {header!r} not in file; columns: {', '.join(headers)}")
        mapping = {f: h for f, h in mapping.items() if h != header}
        if header:
            mapping[fld] = header
        else:
            mapping.pop(fld, None)
    if save:
        save_profile(sig, headers, mapping)
    return mapping


def import_table(headers: list[str], rows: list[dict[str, str]], *, label: str, source: str, url_prefix: str,
                 overrides: dict[str, str] | None = None, save: bool = False, actor: str = "import") -> ImportReport:
    """Import rows that are already {header: value} dicts (files, Google Sheets)."""
    mapping = resolve_mapping(headers, overrides, save)
    rep = ImportReport(file=label, batch_id=uuid.uuid4().hex[:12], mapping=mapping,
                       unmapped_columns=[h for h in headers if h not in mapping.values()])
    seen_companies: set[int] = set()
    with session_scope() as s:
        for i, row in enumerate(rows, start=2):  # row 1 is the header
            rep.rows += 1
            rec = {f: clean(row.get(h)) for f, h in mapping.items()}
            rec["_extra"] = {h: v for h, v in row.items() if h not in mapping.values() and clean(v)}
            outcome = import_record(s, rec, source=source, source_url=f"{url_prefix}#row{i}",
                                    batch=rep.batch_id, actor=actor)
            if "skip" in outcome:
                rep.skipped.append({"row": i, "reason": outcome["skip"]})
                continue
            cid = outcome["company_id"]
            rep.contacts_created += outcome["contact_created"]
            if cid in seen_companies:
                rep.duplicate_rows_merged += 1
                continue
            seen_companies.add(cid)
            if outcome["company_created"]:
                rep.companies_created += 1
            else:
                rep.companies_matched += 1
            if outcome["lead_created"]:
                rep.leads_created += 1
                rep.lead_ids.append(outcome["lead_id"])
            else:
                rep.leads_existing += 1
    return rep


def import_record(s: Session, rec: dict[str, Any], *, source: str, source_url: str | None, batch: str | None,
                  actor: str) -> dict[str, Any]:
    """One normalized record -> company, contact, lead (+ source row). Used by files and postings."""
    li_company = li_person = None
    for key in ("company_linkedin", "contact_linkedin"):
        url = rec.get(key)
        if url and "/company/" in url.lower():
            li_company = li_company or url
        elif url and "/in/" in url.lower():
            li_person = li_person or url
    email = repo.normalize_email(rec.get("email"))
    domain = repo.normalize_domain(rec.get("website")) or repo.normalize_domain(email)
    name = rec.get("company_name") or (domain.split(".")[0].title() if domain else None)
    if not name:
        return {"skip": "no company name, website or work email"}

    band, headcount = parse_size(rec.get("size"))
    location = ", ".join(x for x in (rec.get("city"), rec.get("country")) if x) or None
    company, c_created = repo.upsert_company(
        s, name, domain=domain, linkedin_url=li_company, actor=actor,
        website=rec.get("website") if rec.get("website") and "." in rec["website"] else None,
        industry=rec.get("industry"), size_band=band, country=rec.get("country"), hq=location,
        description=rec.get("description"))
    extra = dict(company.extra or {})
    for k in ("funding", "tech"):
        if rec.get(k) and not extra.get(k):
            extra[k] = rec[k]
    if headcount and not extra.get("headcount"):
        extra["headcount"] = headcount
    company.extra = extra

    full = rec.get("contact_name") or " ".join(x for x in (rec.get("first_name"), rec.get("last_name")) if x)
    contact, ct_created = repo.upsert_contact(s, full, company=company, email=email, linkedin_url=li_person,
                                              title=rec.get("title"), source=source, phone=rec.get("phone"),
                                              actor=actor, lawful_basis="legitimate interest: business contact")
    raw = {k: v for k, v in rec.items() if v and not k.startswith("_")} | {"extra": rec.get("_extra") or {}}
    lead, l_created = repo.get_or_create_lead(s, company, contact=contact, source=source,
                                              source_url=rec.get("source_url") or source_url, raw=raw,
                                              batch=batch, actor=actor)
    if rec.get("notes"):
        repo.add_note(s, lead, rec["notes"], author=actor)
    if rec.get("hiring_role"):
        extra = rec.get("_extra") or {}
        summary = "; ".join(f"{k}: {v}" for k, v in extra.items() if k.lower() in ("rate", "budget", "platform",
                                                                                   "apply method", "location"))
        hiring_signal(s, company.id, rec["hiring_role"], rec.get("source_url") or source_url or "", summary)
    return {"company_id": company.id, "company_created": c_created, "contact_created": ct_created,
            "lead_id": lead.id, "lead_created": l_created}


def hiring_signal(s: Session, company_id: int, role: str, url: str, summary: str = "") -> None:
    h = hashlib.sha256(f"{role}|{summary}".encode()).hexdigest()
    ev = s.scalar(select(Evidence).where(Evidence.company_id == company_id, Evidence.url == url,
                                         Evidence.content_hash == h))
    if not ev:
        ev = Evidence(company_id=company_id, url=url, title=f"Job posting: {role}", snippet=summary, content_hash=h)
        s.add(ev)
        s.flush()
    detail = f"Hiring: {role}" + (f" ({summary[:200]})" if summary else "")
    if not s.scalar(select(Signal.id).where(Signal.company_id == company_id, Signal.type == "hiring",
                                            Signal.detail == detail)):
        s.add(Signal(company_id=company_id, type="hiring", detail=detail, evidence_id=ev.id))
    s.flush()


# ---- job-board postings (scout) ------------------------------------------------------
def import_posting(s: Session, posting: dict[str, Any], platform: str, *, batch: str | None = None) -> dict[str, Any]:
    """A job posting is a lead source plus a dated hiring signal with its evidence."""
    rec = {"company_name": clean(posting.get("company")), "website": clean(posting.get("company_website")),
           "city": clean(posting.get("location")), "source_url": posting.get("url"),
           "company_linkedin": clean(posting.get("company_linkedin"))}
    out = import_record(s, rec, source=platform, source_url=posting.get("url"), batch=batch, actor=f"scout:{platform}")
    if "skip" in out:
        return out
    hiring_signal(s, out["company_id"], clean(posting.get("role_title")) or "a role", posting.get("url") or "",
                  clean(posting.get("summary")) or "")
    return out
