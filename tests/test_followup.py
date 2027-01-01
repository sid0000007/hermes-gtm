"""Phase 8: follow-up timing, give-up, drafting hook; Calendly booking detection and matching."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from daccotta.config import Settings
from daccotta.crm import repo
from daccotta.crm.models import Conversation, Draft, Message
from daccotta.crm.session import session_scope
from daccotta.crm.stages import Stage
from daccotta.services import followup

NOW = datetime(2027, 1, 20, 6, 30, tzinfo=timezone.utc)


def _contacted(name="Acme", email="asha@acme.com", days_ago=4, outbound=1):
    with session_scope() as s:
        c, _ = repo.upsert_company(s, name=name, domain=name.lower() + ".com", actor="t")
        p, _ = repo.upsert_contact(s, "Asha K", company=c, email=email, actor="t")
        lead, _ = repo.get_or_create_lead(s, c, source="t", actor="t")
        lead.primary_contact_id = p.id
        repo.set_stage(s, lead, Stage.CONTACTED, actor="t", force=True)
        sent_at = NOW - timedelta(days=days_ago)
        conv = Conversation(lead_id=lead.id, channel="email", subject="quick question", last_outbound_at=sent_at)
        s.add(conv)
        s.flush()
        for i in range(outbound):
            s.add(Message(conversation_id=conv.id, direction="outbound", body=f"email {i}",
                          dedupe_hash=hashlib.sha256(f"{conv.id}:{i}".encode()).hexdigest(), sent_at=sent_at))
        return lead.id, conv.id


def test_followup_timing(crm):
    st = Settings.load()
    early, _ = _contacted("Early", "a@early.com", days_ago=2)
    due1, _ = _contacted("Due", "a@due.com", days_ago=3)
    due2, _ = _contacted("Second", "a@second.com", days_ago=6, outbound=2)      # 2nd follow-up waits 7 days
    done, conv = _contacted("Silent", "a@silent.com", days_ago=8, outbound=4)   # cold + 3 follow-ups
    with session_scope() as s:
        due = followups_due(s, st)
    assert due["draft"] == [due1]
    assert due["give_up"] == [conv]


def followups_due(s, st):
    return followup.followups_due(s, st, NOW)


def test_no_second_draft_while_one_waits(crm):
    lid, conv = _contacted(days_ago=5)
    with session_scope() as s:
        s.add(Draft(lead_id=lid, conversation_id=conv, channel="email", kind="followup", body="x", status="pending"))
    with session_scope() as s:
        assert followups_due(s, Settings.load())["draft"] == []


def test_run_followups_drafts_and_closes(crm):
    lid, _ = _contacted(days_ago=4)
    silent, conv = _contacted("Silent", "a@silent.com", days_ago=9, outbound=4)
    calls = []
    out = followup.run_followups(draft=lambda lead_id, kind, actor: calls.append((lead_id, kind)) or
                                 {"lead_id": lead_id, "draft_id": 7, "status": "waiting for your OK"}, now=NOW)
    assert calls == [(lid, "followup")] and out["drafted"][0]["draft_id"] == 7
    assert out["closed_no_reply"] == ["Silent"]
    with session_scope() as s:
        assert s.get(Conversation, conv).state == "no_reply"
        assert repo.get_lead(s, silent).stage == Stage.NURTURE


BOOKED = """Hi Siddharth,
A new event has been scheduled.
Event Type: 30 Minute Meeting
Invitee: Asha K
Invitee Email: asha@acme.com
Event Date/Time:
11:00am - Tuesday, January 12, 2027 (India Standard Time)
"""


class FakeGmail:
    me = "owner@example.com"

    def __init__(self, items):
        self.items = items

    def find(self, query, limit=10):
        assert query.startswith("from:calendly.com")
        return self.items


def test_parse_calendly():
    info = followup.parse_calendly(BOOKED, "owner@example.com")
    assert info == {"email": "asha@acme.com", "when": "11:00am - Tuesday, January 12, 2027 (India Standard Time)",
                    "cancelled": False}
    assert followup.parse_calendly("Canceled: 30 Minute Meeting\nInvitee Email: b@x.io", "")["cancelled"]
    assert followup.parse_calendly("no emails here", "") is None


def test_booking_moves_lead_once(crm):
    lid, _ = _contacted()
    g = FakeGmail([{"thread_id": "abc", "text": BOOKED},
                   {"thread_id": "def", "text": BOOKED.replace("asha@acme.com", "stranger@else.io")}])
    out = followup.check_meetings(gmail=g)
    assert [b["company"] for b in out["booked"]] == ["Acme"] and out["not_in_crm"] == ["stranger@else.io"]
    with session_scope() as s:
        lead = repo.get_lead(s, lid)
        assert lead.stage == Stage.DISCOVERY_MEETING and "January 12" in lead.next_action
    again = followup.check_meetings(gmail=g)
    assert again["booked"] == [] and again["not_in_crm"] == [], "each notification is handled once"


def test_booking_before_any_email_is_forced_and_audited(crm):
    with session_scope() as s:
        c, _ = repo.upsert_company(s, name="Early Bird", actor="t")
        p, _ = repo.upsert_contact(s, "Ravi", company=c, email="ravi@early.bird", actor="t")
        lead, _ = repo.get_or_create_lead(s, c, source="t", actor="t")
        lead.primary_contact_id = p.id
        repo.set_stage(s, lead, Stage.QUALIFIED, actor="t", force=True)
        lid = lead.id
    followup.check_meetings(gmail=FakeGmail([{"thread_id": "z", "text": BOOKED.replace("asha@acme.com",
                                                                                        "ravi@early.bird")}]))
    with session_scope() as s:
        assert repo.get_lead(s, lid).stage == Stage.DISCOVERY_MEETING
