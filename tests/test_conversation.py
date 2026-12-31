"""Phase 5: every draft is checked by code; nothing is sent; voice learns from ratings; study is
read-only and anonymised."""
from __future__ import annotations

import json

import pytest

from daccotta.config import Settings
from daccotta.crm import repo
from daccotta.crm.models import Draft
from daccotta.crm.session import session_scope
from daccotta.crm.stages import Stage
from daccotta.services import conversation, patterns, research
from daccotta.services.conversation import DraftOut, check_draft, draft_message, full_text, words
from tests.test_research import FakeLLM as ResearchLLM, fake_web  # noqa: F401

S = Settings.load()
CTX = "COMPANY: Delta Salon. They run three branches across Bengaluru with 40 stylists. Bookings by phone."
GOOD = ("Asha, saw Delta runs three branches and bookings still come in by phone. I build small AI "
        "assistants for salons that take WhatsApp bookings. Is phone booking eating your front desk's day?")


def test_good_cold_email_passes():
    assert words(GOOD) <= 50 and check_draft(GOOD, "cold", CTX, S) == []


@pytest.mark.parametrize("body,problem", [
    (GOOD + " " + "More words here. " * 12, "too long"),
    ("Hope this email finds you well. " + GOOD, "banned phrase"),
    (GOOD.replace("?", "!") + " Right?", "no exclamation"),
    ("Asha, we cut no-shows by 35% for salons. Worth a chat?", "number not in context: 35%"),
    ("Asha, see https://daccotta.com for what we do. Interested?", "no links"),
    ("Asha, quick idea:\n- WhatsApp bookings\n- reminders\nInterested?", "no bullet"),
    ("Asha, saw your three branches. I build booking assistants.", "end with one easy question"),
    ("Asha, a? b? c? d?", "one question"),
    ("Our clients see 60% less coordination. Want that?", "unconfirmed claim"),
])
def test_bad_drafts_are_caught(body, problem):
    assert any(problem in p for p in check_draft(body, "cold", CTX, S)), check_draft(body, "cold", CTX, S)


def test_repeat_of_earlier_message_caught():
    earlier = "I build small AI assistants for salons that take WhatsApp bookings."
    assert any("repeats" in p for p in check_draft(GOOD, "followup", CTX, S, previous=[earlier]))


def test_signature_is_personal_and_link_capped():
    cold = full_text("Hi.", "cold", S)
    assert "Siddharth Gupta" in cold and "linkedin.com/in/" in cold and S.get("company.website") in cold
    assert "reply 'no'" in cold and "calendly" not in cold, "cold: no booking link, has opt-out"
    reply = full_text("Sure.", "meeting", S)
    assert "calendly.com" in reply and reply.count("http") == 2, "max 2 links"


class SeqLLM:
    """Returns the drafts in order; records prompts."""
    def __init__(self, *drafts):
        self.drafts, self.calls = list(drafts), []
        self.db = ResearchLLM().db

    def json(self, agent, system, user, schema, max_tokens=0):
        self.calls.append((system, user))
        return self.drafts.pop(0)


@pytest.fixture
def lead(crm, fake_web):
    with session_scope() as s:
        company, _ = repo.upsert_company(s, name="Delta Salon", domain="deltasalon.in", actor="t")
        person, _ = repo.upsert_contact(s, "Asha K", company=company, title="Owner", email="asha@deltasalon.in",
                                        actor="t")
        ld, _ = repo.get_or_create_lead(s, company, contact=person, source="t", actor="t")
        ld.primary_contact_id = person.id
        repo.set_stage(s, ld, Stage.QUALIFIED, actor="t", force=True)
        lid = ld.id
    research.research_lead(lid, llm=ResearchLLM())
    with session_scope() as s:
        repo.set_stage(s, repo.get_lead(s, lid), Stage.PROPOSAL_PREPARED, actor="t", force=True)
    return lid


def test_draft_retries_then_passes_and_waits_for_owner(lead):
    bad = DraftOut(subject="quick idea", body="Hope you're doing well! We cut no-shows by 35%. Chat?")
    good = DraftOut(subject="phone bookings", body=GOOD.replace("Delta runs", "Delta Salon runs"), why="specific")
    llm = SeqLLM(bad, good)
    out = draft_message(lead, "cold", llm=llm)
    assert out["attempts"] == 2 and out["problems"] == [] and out["status"] == "waiting for your OK"
    assert "failed these checks" in llm.calls[1][1] and "banned phrase" in llm.calls[1][1]
    assert "FROM THEIR WEBSITE" in llm.calls[0][1] and "WhatsApp booking assistant" in llm.calls[0][1]
    with session_scope() as s:
        d = s.get(Draft, out["draft_id"])
        assert d.status == "pending" and d.to_address == "asha@deltasalon.in" and "linkedin.com/in/" in d.body
        assert repo.get_lead(s, lead).stage == Stage.OUTREACH_PENDING_APPROVAL


def test_draft_that_keeps_failing_is_needs_edit(lead):
    bad = DraftOut(subject="x", body="Hope this email finds you well! Huge savings of 35% guaranteed!!")
    out = draft_message(lead, "cold", llm=SeqLLM(bad, bad))
    assert out["status"] == "needs_edit" and out["problems"]
    with session_scope() as s:
        assert repo.get_lead(s, lead).stage == Stage.PROPOSAL_PREPARED, "stage unchanged on a failed draft"


def test_no_email_or_suppressed_is_skipped(lead):
    with session_scope() as s:
        repo.suppress(s, "asha@deltasalon.in", "asked", actor="t")
    assert draft_message(lead, "cold", llm=SeqLLM())["skipped"].startswith("do not contact")


def test_feedback_becomes_examples(lead):
    good = DraftOut(subject="phone bookings", body=GOOD)
    out = draft_message(lead, "cold", llm=SeqLLM(good))
    assert conversation.record_feedback(out["draft_id"], 5, "great tone", actor="t")["used_as_example"]
    llm = SeqLLM(good)
    draft_message(lead, "cold", llm=llm)
    assert "RATED HIGHLY" in llm.calls[0][0] and "Asha, saw Delta" in llm.calls[0][0]
    with pytest.raises(ValueError):
        conversation.record_feedback(out["draft_id"], 9, actor="t")


def test_step_never_sends_and_needs_ok(lead, monkeypatch):
    from daccotta.services import steps
    from daccotta.services.steps import StepError, run_step

    monkeypatch.setattr(steps.STEPS["draft_outreach"], "check", lambda: None)
    monkeypatch.setattr(conversation, "crm_llm", lambda settings=None: SeqLLM(DraftOut(subject="s", body=GOOD)))
    with pytest.raises(StepError, match="owner's OK"):
        run_step("draft_outreach", {"lead_id": lead})
    out = run_step("draft_outreach", {"lead_id": lead}, owner_approved=True)
    assert len(out["drafts"]) == 1 and "Nothing was sent" in out["note"]


# ---- study -------------------------------------------------------------------------------------
def test_redact_removes_personal_details():
    t = patterns.redact("Mail jane.doe@acme.io or call +91 98765 43210, see https://acme.io/x, ping @jane, u/someone")
    for leak in ("jane.doe", "98765", "acme.io/x", "@jane", "u/someone"):
        assert leak not in t


def test_study_anonymises_and_saves_patterns(monkeypatch, tmp_path):
    monkeypatch.setenv("DACCOTTA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(patterns, "ROOT", tmp_path)
    seen = []
    monkeypatch.setattr(patterns, "run_harness", lambda script, params, timeout, owner: {
        "items": [{"source": "gmail", "where": "q", "text": "Hi from bob@x.com, call 9876543210. Short and kind."}],
        "stopped": None})

    class LLM:
        db = ResearchLLM().db

        def json(self, agent, system, user, schema, max_tokens=0):
            seen.append(user)
            return patterns.PatternsOut(do=["open with their work", "Email me at bob@x.com"], avoid=["long intros"],
                                        samples=[patterns.SampleNotes(kind="cold pitch", words=42)])
    out = patterns.study(["gmail"], llm=LLM())
    assert "bob@x.com" not in seen[0] and "9876543210" not in seen[0]
    saved = json.loads((tmp_path / "data" / "style" / "patterns.json").read_text())
    assert saved["do"][0] == "open with their work" and "bob@x.com" not in json.dumps(saved)
    assert out["median_words"] == 42 and (tmp_path / "workspace" / "research" / "outreach-patterns.md").exists()
    assert "WHAT WORKS" in conversation._patterns_block()


def test_collector_scripts_are_read_only():
    for script in (patterns._REDDIT, patterns._GMAIL, patterns._LINKEDIN):
        for forbidden in ("type_text", "fill_input", "press_key", "click", "solve_captcha", "upload_file",
                          "method: 'POST'", "dispatch_key"):
            assert forbidden not in script
