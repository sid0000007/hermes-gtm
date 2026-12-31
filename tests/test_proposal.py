"""Phase 4 proposals: no invented results, hypotheses labelled, price only from the owner,
impact only from given numbers, diagram always valid, stage + planner + step wiring."""
from __future__ import annotations

import pytest

from daccotta.crm import repo
from daccotta.crm.models import Proposal
from daccotta.crm.session import session_scope
from daccotta.crm.stages import Stage
from daccotta.services import playbook, proposal, research
from daccotta.services.proposal import PhaseOut, ProposalOut, impact, mermaid, sanitize
from tests.test_research import FakeLLM as ResearchLLM, _lead, fake_web  # noqa: F401


def _draft(**kw):
    base = dict(
        title="WhatsApp booking assistant",
        problem="Bookings come in by phone. This cuts no-shows by 35%.",
        solution="An assistant answers WhatsApp and books slots. Clients save $4,000 a year.",
        how_it_works=["Customer messages on WhatsApp", "Agent checks free slots", "Booking saved [calendar]",
                      "Reminder sent", "3x faster replies"],
        components=["WhatsApp agent", "Slot checker"], integrations=["their existing calendar"],
        phases=[PhaseOut(name="Map", weeks_min=1, weeks_max=1, deliverables=["Workflow map"]),
                PhaseOut(name="Build", weeks_min=4, weeks_max=2, deliverables=["Agent live", "Saves 10 hours per week"])],
        assumptions=["They use one calendar"], risks=["Staff keep using phone; we'll train them"],
        questions=["How many bookings a week?"], first_step="Let's map the booking flow together on a free call.")
    base.update(kw)
    return ProposalOut(**base)


def test_sanitize_strips_result_numbers_and_labels_guesses():
    clean, removed = sanitize(_draft(), "hypothesis")
    text = clean.model_dump_json()
    for bad in ("35%", "$4,000", "3x", "10 hours"):
        assert bad not in text
    assert len(removed) == 4
    assert clean.problem.startswith("What we think may be happening")
    assert clean.phases[1].weeks_min == 2 and clean.phases[1].weeks_max == 4, "min/max put in order"
    obs, _ = sanitize(_draft(problem="Bookings come in by phone."), "observation")
    assert obs.problem == "Bookings come in by phone."


def test_mermaid_is_safe():
    d = mermaid(['Booking saved [calendar]', 'Reply "sent" (auto)'])
    assert d.splitlines()[0] == "flowchart LR" and "[calendar]" not in d and '"sent"' not in d
    assert "s0 --> s1" in d and mermaid([]) == ""


def test_impact_only_from_given_numbers():
    drivers = ["bookings per week", "minutes per booking"]
    assert impact(drivers, {}) == {"given": {}, "missing": drivers}
    r = impact(drivers, {"bookings per week": 100, "minutes per booking": 6, "share automated": 0.5})
    assert r["time_spent_today_hours_per_month"] == pytest.approx(43.3) and r["missing"] == []
    assert r["hours_freed_per_month_if_share_holds"] == pytest.approx(21.6, abs=0.1)


class FakeProposalLLM:
    def __init__(self):
        self.db, self.calls = ResearchLLM().db, []

    def json(self, agent, system, user, schema, max_tokens=0):
        self.calls.append(user)
        return _draft()


@pytest.fixture
def researched(crm, fake_web):
    lid = _lead()
    research.research_lead(lid, llm=ResearchLLM())
    return lid


def test_build_proposal_end_to_end(researched):
    llm = FakeProposalLLM()
    out = proposal.build_proposal(researched, llm=llm)
    assert "OPPORTUNITY: WhatsApp booking assistant" in llm.calls[0] and "BASIS: seen on their site" in llm.calls[0]
    assert out["price"] == "not set" and out["weeks"] == "3-5" and out["lines_removed"] == 4
    md = open(out["file"]).read()
    assert "price not set yet" in md and "```mermaid" in md and "calendly.com" in md
    assert "35%" not in md and "We'll size this together with your numbers: bookings per week" in md
    with session_scope() as s:
        assert repo.get_lead(s, researched).stage == Stage.PROPOSAL_PREPARED
        assert s.query(Proposal).count() == 1

    with session_scope() as s:
        playbook.update(s, {"pricing": {"AI agents": "$2,000-4,000"}}, actor="test")
    proposal.set_numbers(researched, {"bookings per week": 120, "minutes per booking": 5}, actor="test")
    v2 = proposal.build_proposal(researched, llm=FakeProposalLLM())
    md2 = open(v2["file"]).read()
    assert v2["version"] == 2 and v2["price"] == "$2,000-4,000"
    assert "about 43.3 hours a month today" in md2


def test_no_research_no_proposal(crm):
    lid = _lead()
    assert proposal.build_proposal(lid, llm=FakeProposalLLM())["skipped"] == "research it first"


def test_pricing_validation(crm):
    with session_scope() as s, pytest.raises(playbook.PlaybookError, match="numbers"):
        playbook.update(s, {"pricing": {"AI Automation": "cheap"}}, actor="test")


def test_step_and_planner(researched, monkeypatch):
    from daccotta.services import planner, steps
    from daccotta.services.steps import StepError, run_step

    monkeypatch.setattr(steps.STEPS["proposal"], "check", lambda: None)
    real = proposal.build_proposal
    monkeypatch.setattr(proposal, "build_proposal",
                        lambda lid, rank=1, actor="p": real(lid, rank=rank, actor=actor, llm=FakeProposalLLM()))
    with session_scope() as s:
        playbook.update(s, {"research_per_run": 2}, actor="test")
        acts = planner.next_actions(s)
    assert any(a.get("step") == "proposal" and a["kind"] == "ask_owner" for a in acts)
    assert any(a.get("key") == "pricing" for a in acts), "asks for prices once proposals are possible"
    with pytest.raises(StepError, match="owner's OK"):
        run_step("proposal")
    out = run_step("proposal", owner_approved=True)
    assert len(out["proposals"]) == 1 and "price ranges" in out["ask_owner"]
    with session_scope() as s:
        assert not any(a.get("step") == "proposal" for a in planner.next_actions(s)), "done: not proposed again"


def test_skip_is_not_cached(crm, fake_web, monkeypatch):
    lid = _lead()
    monkeypatch.setattr(proposal, "build_proposal",
                        lambda lid, rank=1, actor="p": real_build(lid, rank=rank, actor=actor, llm=FakeProposalLLM()))
    assert proposal.propose_many([lid])["skipped"], "no research yet"
    research.research_lead(lid, llm=ResearchLLM())
    assert len(proposal.propose_many([lid])["proposals"]) == 1, "same day, after research: runs for real"


real_build = proposal.build_proposal
