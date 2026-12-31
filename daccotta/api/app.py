"""HTTP API over the CRM. Local by default (127.0.0.1); every route except /health needs
the X-API-Key header when DACCOTTA_API_KEY is set, and the server refuses to bind beyond
localhost without one."""
from __future__ import annotations

import hmac
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text

from .. import __version__
from ..config import env
from ..crm import repo
from ..crm.session import session_scope
from ..crm.stages import Stage, TransitionError


def require_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = env("DACCOTTA_API_KEY")
    if expected and not (x_api_key and hmac.compare_digest(x_api_key, expected)):
        raise HTTPException(401, "missing or wrong X-API-Key")


class CompanyIn(BaseModel):
    name: str
    domain: str | None = None
    website: str | None = None
    linkedin_url: str | None = None
    industry: str | None = None
    size_band: str | None = None
    country: str | None = None
    description: str | None = None


class ContactIn(BaseModel):
    full_name: str = ""
    email: str | None = None
    title: str | None = None
    linkedin_url: str | None = None


class LeadIn(BaseModel):
    company: CompanyIn
    contact: ContactIn | None = None
    source: str = "manual"
    source_url: str | None = None


class StageIn(BaseModel):
    stage: Stage
    reason: str = ""
    force: bool = False


class NoteIn(BaseModel):
    body: str = Field(min_length=1, max_length=10_000)
    author: str = "api"


def create_app() -> FastAPI:
    app = FastAPI(title="Daccotta GTM", version=__version__)
    auth = [Depends(require_key)]

    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            with session_scope() as s:
                s.execute(text("SELECT 1"))
            db = "ok"
        except Exception as e:  # noqa: BLE001
            db = f"error: {type(e).__name__}"
        return {"status": "ok" if db == "ok" else "degraded", "db": db, "version": __version__}

    @app.get("/leads", dependencies=auth)
    def list_leads(q: str | None = None, stage: Stage | None = None, min_score: int | None = None,
                   limit: int = Query(20, le=200), offset: int = 0) -> list[dict]:
        with session_scope() as s:
            return repo.many(repo.search_leads(s, q=q, stage=stage, min_score=min_score, limit=limit, offset=offset))

    @app.post("/leads", dependencies=auth, status_code=201)
    def create_lead(body: LeadIn) -> dict:
        with session_scope() as s:
            c = body.company
            company, _ = repo.upsert_company(s, c.name, domain=c.domain, linkedin_url=c.linkedin_url, actor="api",
                                             **c.model_dump(exclude={"name", "domain", "linkedin_url"}))
            contact = None
            if body.contact:
                contact, _ = repo.upsert_contact(s, body.contact.full_name, company=company, email=body.contact.email,
                                                 title=body.contact.title, linkedin_url=body.contact.linkedin_url,
                                                 source=body.source, actor="api")
            lead, created = repo.get_or_create_lead(s, company, contact=contact, source=body.source,
                                                    source_url=body.source_url, actor="api")
            return {"created": created, **repo.lead_dict(repo.get_lead(s, lead.id), detail=True)}

    @app.get("/leads/{lead_id}", dependencies=auth)
    def get_lead(lead_id: int) -> dict:
        with session_scope() as s:
            lead = repo.get_lead(s, lead_id)
            if not lead:
                raise HTTPException(404, "lead not found")
            return repo.lead_dict(lead, detail=True)

    @app.post("/leads/{lead_id}/stage", dependencies=auth)
    def set_stage(lead_id: int, body: StageIn) -> dict:
        with session_scope() as s:
            lead = repo.get_lead(s, lead_id)
            if not lead:
                raise HTTPException(404, "lead not found")
            try:
                repo.set_stage(s, lead, body.stage, actor="api", reason=body.reason, force=body.force)
            except TransitionError as e:
                raise HTTPException(409, str(e)) from e
            return repo.lead_dict(lead)

    @app.post("/leads/{lead_id}/notes", dependencies=auth, status_code=201)
    def add_note(lead_id: int, body: NoteIn) -> dict:
        with session_scope() as s:
            lead = repo.get_lead(s, lead_id)
            if not lead:
                raise HTTPException(404, "lead not found")
            n = repo.add_note(s, lead, body.body, author=body.author)
            return {"id": n.id, "lead_id": lead_id}

    @app.delete("/leads/{lead_id}", dependencies=auth, status_code=204)
    def delete_lead(lead_id: int) -> None:
        with session_scope() as s:
            lead = repo.get_lead(s, lead_id)
            if not lead:
                raise HTTPException(404, "lead not found")
            repo.audit(s, "api", "delete", "lead", lead.id, before=repo.lead_dict(lead))
            s.delete(lead)

    @app.get("/pipeline", dependencies=auth)
    def pipeline() -> dict[str, int]:
        with session_scope() as s:
            return repo.pipeline_counts(s)

    return app


def serve(host: str = "127.0.0.1", port: int = 8710) -> None:
    import uvicorn

    if host not in ("127.0.0.1", "localhost", "::1") and not env("DACCOTTA_API_KEY"):
        raise SystemExit("Refusing to listen beyond localhost without DACCOTTA_API_KEY set in .env")
    uvicorn.run(create_app(), host=host, port=port, log_level="warning")
