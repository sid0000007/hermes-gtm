"""CRM schema (PostgreSQL). See docs/IMPLEMENTATION_PLAN.md §4."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (BigInteger, Boolean, DateTime, Enum, Float, ForeignKey, Index, Integer, String, Text,
                        UniqueConstraint, func)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .stages import Stage


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSONB, list[Any]: JSONB}


def _now_col() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Timestamped:
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)


class Company(Timestamped, Base):
    __tablename__ = "companies"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    name_key: Mapped[str] = mapped_column(String(300), index=True)  # normalized for fuzzy dedupe
    domain: Mapped[str | None] = mapped_column(String(255), unique=True)
    website: Mapped[str | None] = mapped_column(String(500))
    industry: Mapped[str | None] = mapped_column(String(200))
    size_band: Mapped[str | None] = mapped_column(String(50))
    business_model: Mapped[str | None] = mapped_column(String(200))
    country: Mapped[str | None] = mapped_column(String(100))
    hq: Mapped[str | None] = mapped_column(String(200))
    linkedin_url: Mapped[str | None] = mapped_column(String(500), unique=True)
    crunchbase_url: Mapped[str | None] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)
    extra: Mapped[dict[str, Any]] = mapped_column(default=dict)

    contacts: Mapped[list[Contact]] = relationship(back_populates="company")
    leads: Mapped[list[Lead]] = relationship(back_populates="company")


class Contact(Timestamped, Base):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"), index=True)
    full_name: Mapped[str] = mapped_column(String(300))
    title: Mapped[str | None] = mapped_column(String(300))
    seniority: Mapped[str | None] = mapped_column(String(50))  # founder / c_level / vp / director / manager / ic
    email: Mapped[str | None] = mapped_column(String(320), unique=True)
    email_status: Mapped[str | None] = mapped_column(String(30))  # verified / guessed / invalid / unknown
    linkedin_url: Mapped[str | None] = mapped_column(String(500), unique=True)
    phone: Mapped[str | None] = mapped_column(String(50))
    source: Mapped[str | None] = mapped_column(String(50))
    lawful_basis: Mapped[str | None] = mapped_column(String(100))  # e.g. "legitimate interest: public business role"
    extra: Mapped[dict[str, Any]] = mapped_column(default=dict)

    company: Mapped[Company | None] = relationship(back_populates="contacts")


class Lead(Timestamped, Base):
    __tablename__ = "leads"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    primary_contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id", ondelete="SET NULL"))
    stage: Mapped[Stage] = mapped_column(Enum(Stage, name="lead_stage", values_callable=lambda e: [x.value for x in e]),
                                         default=Stage.NEW, index=True)
    score: Mapped[int | None] = mapped_column(Integer, index=True)
    score_breakdown: Mapped[dict[str, Any]] = mapped_column(default=dict)
    qualification_reason: Mapped[str | None] = mapped_column(Text)
    service_fit: Mapped[str | None] = mapped_column(String(100))
    owner: Mapped[str | None] = mapped_column(String(100))
    next_action_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    next_action: Mapped[str | None] = mapped_column(String(300))
    do_not_contact: Mapped[bool] = mapped_column(Boolean, default=False)
    legacy_lead_id: Mapped[str | None] = mapped_column(String(40), unique=True)  # id from the old SQLite pipeline

    company: Mapped[Company] = relationship(back_populates="leads")
    primary_contact: Mapped[Contact | None] = relationship()
    sources: Mapped[list[LeadSource]] = relationship(back_populates="lead", cascade="all, delete-orphan")
    notes: Mapped[list[Note]] = relationship(back_populates="lead", cascade="all, delete-orphan",
                                             order_by="Note.created_at")

    __table_args__ = (UniqueConstraint("company_id", name="uq_lead_company"),)  # one open lead per company


class LeadSource(Base):
    __tablename__ = "lead_sources"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(50))  # csv / xlsx / linkedin / wellfound / discord / manual / scout
    source_url: Mapped[str | None] = mapped_column(String(1000))
    import_batch_id: Mapped[str | None] = mapped_column(String(64), index=True)
    raw: Mapped[dict[str, Any]] = mapped_column(default=dict)
    imported_at: Mapped[datetime] = _now_col()

    lead: Mapped[Lead] = relationship(back_populates="sources")


class Note(Base):
    __tablename__ = "notes"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    author: Mapped[str] = mapped_column(String(100))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _now_col()

    lead: Mapped[Lead] = relationship(back_populates="notes")


class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(String(1000))
    title: Mapped[str | None] = mapped_column(String(500))
    snippet: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = _now_col()
    __table_args__ = (UniqueConstraint("company_id", "url", "content_hash", name="uq_evidence"),)


class Signal(Base):
    __tablename__ = "signals"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(40))  # hiring / funding / launch / expansion / tech / engagement
    detail: Mapped[str] = mapped_column(Text)
    evidence_id: Mapped[int | None] = mapped_column(ForeignKey("evidence.id", ondelete="SET NULL"))
    observed_at: Mapped[datetime] = _now_col()


class ResearchReport(Base):
    __tablename__ = "research_reports"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft / complete / failed
    summary_md: Mapped[str | None] = mapped_column(Text)
    facts: Mapped[list[Any]] = mapped_column(default=list)  # [{claim, class, evidence_ids}]
    model: Mapped[str | None] = mapped_column(String(100))
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = _now_col()
    __table_args__ = (UniqueConstraint("company_id", "version", name="uq_report_version"),)


class Opportunity(Base):
    __tablename__ = "opportunities"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("research_reports.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text)
    claim_class: Mapped[str] = mapped_column(String(20))  # fact / observation / hypothesis / needs_validation
    evidence_ids: Mapped[list[Any]] = mapped_column(default=list)
    service_line: Mapped[str | None] = mapped_column(String(100))
    impact_inputs: Mapped[dict[str, Any]] = mapped_column(default=dict)
    impact_result: Mapped[dict[str, Any]] = mapped_column(default=dict)
    priority: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _now_col()


class Proposal(Timestamped, Base):
    __tablename__ = "proposals"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    report_id: Mapped[int | None] = mapped_column(ForeignKey("research_reports.id", ondelete="SET NULL"))
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft / ready / sent / failed
    title: Mapped[str | None] = mapped_column(String(300))
    solution: Mapped[dict[str, Any]] = mapped_column(default=dict)
    assumptions: Mapped[list[Any]] = mapped_column(default=list)
    diagrams: Mapped[dict[str, Any]] = mapped_column(default=dict)
    html_path: Mapped[str | None] = mapped_column(String(1000))
    pdf_path: Mapped[str | None] = mapped_column(String(1000))


class Conversation(Timestamped, Base):
    __tablename__ = "conversations"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id", ondelete="SET NULL"))
    channel: Mapped[str] = mapped_column(String(20))  # email / linkedin / discord
    external_thread_id: Mapped[str | None] = mapped_column(String(300))
    subject: Mapped[str | None] = mapped_column(String(500))
    state: Mapped[str] = mapped_column(String(30), default="open")
    summary: Mapped[str | None] = mapped_column(Text)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_outbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("channel", "external_thread_id", name="uq_conversation_thread"),)


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    direction: Mapped[str] = mapped_column(String(10))  # inbound / outbound
    sender: Mapped[str | None] = mapped_column(String(320))
    body: Mapped[str] = mapped_column(Text)
    external_id: Mapped[str | None] = mapped_column(String(300), unique=True)
    dedupe_hash: Mapped[str] = mapped_column(String(64), unique=True)  # send-once / ingest-once guard
    intent: Mapped[str | None] = mapped_column(String(40))
    sent_at: Mapped[datetime] = _now_col()


class Draft(Timestamped, Base):
    __tablename__ = "drafts"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    conversation_id: Mapped[int | None] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    channel: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(30))  # cold / followup / reply / linkedin_note / discord_reply
    to_address: Mapped[str | None] = mapped_column(String(500))
    subject: Mapped[str | None] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    # pending / approved / rejected / sending / sent / failed
    approved_by: Mapped[str | None] = mapped_column(String(100))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    style_version: Mapped[str | None] = mapped_column(String(30))
    rating: Mapped[int | None] = mapped_column(Integer)
    feedback: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)


class FollowUp(Base):
    __tablename__ = "follow_ups"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    reason: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default="open")  # open / done / skipped
    created_at: Mapped[datetime] = _now_col()


class Suppression(Base):
    __tablename__ = "suppression"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    value: Mapped[str] = mapped_column(String(500), unique=True)  # lower-cased email, @domain, or profile url
    kind: Mapped[str] = mapped_column(String(20))  # email / domain / linkedin
    reason: Mapped[str] = mapped_column(String(300))
    added_at: Mapped[datetime] = _now_col()


class Feedback(Base):
    __tablename__ = "feedback"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id", ondelete="CASCADE"), index=True)
    rating: Mapped[int] = mapped_column(Integer)
    labels: Mapped[list[Any]] = mapped_column(default=list)
    comment: Mapped[str | None] = mapped_column(Text)
    used_in_style_version: Mapped[str | None] = mapped_column(String(30))
    created_at: Mapped[datetime] = _now_col()


class Job(Base):
    """One unit of pipeline work. The idempotency key makes re-runs safe."""
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(String(50), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(300), unique=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    # pending / running / done / failed / needs_human
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    result: Mapped[dict[str, Any]] = mapped_column(default=dict)
    last_error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now_col()


class LlmUsage(Base):
    __tablename__ = "llm_usage"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = _now_col()
    agent: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(100))
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = _now_col()
    actor: Mapped[str] = mapped_column(String(100))  # hermes / cli / api / telegram:<user> / pipeline
    action: Mapped[str] = mapped_column(String(50))
    entity: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[int | None] = mapped_column(BigInteger)
    before: Mapped[dict[str, Any]] = mapped_column(default=dict)
    after: Mapped[dict[str, Any]] = mapped_column(default=dict)
    __table_args__ = (Index("ix_audit_entity", "entity", "entity_id"),)


class PlaybookEntry(Base):
    """The owner's standing instructions, set once in plain conversation and reused every run."""
    __tablename__ = "playbook"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(default=dict)  # {"v": <any JSON value>}
    updated_by: Mapped[str] = mapped_column(String(100))
    said: Mapped[str | None] = mapped_column(Text)  # the owner's own words, when it came from chat
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)
