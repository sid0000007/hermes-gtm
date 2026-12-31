"""Phase 6: approval, send-once, guards, unclear sends, logo HTML, and reply handling."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from daccotta.config import Settings
from daccotta.crm import repo
from daccotta.crm.models import Conversation, Draft, Message
from daccotta.crm.session import session_scope
from daccotta.crm.stages import Stage
from daccotta.mail import MailError
from daccotta.services import inbox, outbox
from daccotta.services.conversation import DraftOut, draft_message, render_html
from tests.test_conversation import GOOD, SeqLLM, lead  # noqa: F401
from tests.test_research import fake_web  # noqa: F401

WED_NOON_IST = datetime(2027, 1, 6, 6, 30, tzinfo=timezone.utc)   # 12:00 in Kolkata, a Wednesday
SAT = datetime(2027, 1, 9, 6, 30, tzinfo=timezone.utc)


def settings(enabled=True):
    s = Settings.load()
    s.data["sending"] = {**s.data["sending"], "enabled": enabled, "min_seconds_between_sends": 0}
    return s


class FakeGmail:
    def __init__(self, fail=None, replies=None):
        self.sent, self.fail, self.replies = [], fail, replies or {}

    def send_html(self, to, subject, html, expect, want_img=True):
        if self.fail:
            raise MailError(self.fail)
        self.sent.append({"to": to, "subject": subject, "html": html, "expect": expect, "img": want_img})
        return {"ok": True, "verified_in_sent": True, "thread_id": "18c0ffee"}

    reply_html = send_html

    def check(self, items):
        return {i["email"]: self.replies.get(i["email"], {"reply": None, "bounced": False}) for i in items}


@pytest.fixture
def draft_id(lead):
    return draft_message(lead, "cold", llm=SeqLLM(DraftOut(subject="phone bookings", body=GOOD)))["draft_id"]


def test_html_has_logo_signature_and_optout():
    html = render_html(GOOD + "\n\nSiddharth Gupta\nhttps://www.linkedin.com/in/x", "cold", Settings.load())
    assert 'src="https://brand.daccotta.com/email-logo.png"' in html and "brand.daccotta.com</a>" in html
    assert "LinkedIn</a>" in html and "reply 'no'" in html and html.count("<a ") == 2


def test_approval_rules(draft_id):
    with pytest.raises(ValueError, match="owner's own words"):
        outbox.approve(draft_id, actor="t", owner_said="")
    assert outbox.approve(draft_id, actor="owner", owner_said="yes send it")["status"] == "approved"
    with pytest.raises(ValueError, match="only a pending draft"):
        outbox.approve(draft_id, actor="owner", owner_said="again")


def test_dry_run_window_and_cap(draft_id):
    outbox.approve(draft_id, actor="o", owner_said="yes")
    g = FakeGmail()
    assert outbox.send_approved(settings=settings(False), gmail=g, now=WED_NOON_IST)["dry_run"]
    assert "weekend" in outbox.send_approved(settings=settings(), gmail=g, now=SAT)["note"]
    capped = settings()
    capped.data["limits"] = {**capped.data["limits"], "daily_emails": 0}
    assert "cap" in outbox.send_approved(settings=capped, gmail=g, now=WED_NOON_IST)["note"]
    assert g.sent == []


def test_send_once_with_logo_and_stage(draft_id, lead):
    outbox.approve(draft_id, actor="o", owner_said="yes")
    g = FakeGmail()
    out = outbox.send_approved(settings=settings(), gmail=g, now=WED_NOON_IST)
    assert len(out["sent"]) == 1 and len(g.sent) == 1
    assert g.sent[0]["to"] == "asha@deltasalon.in" and "email-logo.png" in g.sent[0]["html"] and g.sent[0]["img"]
    assert g.sent[0]["expect"].startswith("Asha, saw Delta")
    with session_scope() as s:
        assert s.get(Draft, draft_id).status == "sent"
        assert repo.get_lead(s, lead).stage == Stage.CONTACTED
        conv = s.query(Conversation).one()
        assert conv.external_thread_id == "18c0ffee" and s.query(Message).count() == 1
    assert outbox.send_approved(settings=settings(), gmail=g, now=WED_NOON_IST)["note"] == "no approved drafts waiting"
    with session_scope() as s:  # even if someone flips it back to approved, the dedupe hash stops a resend
        s.get(Draft, draft_id).status = "approved"
    outbox.send_approved(settings=settings(), gmail=g, now=WED_NOON_IST)
    assert len(g.sent) == 1


def test_failure_before_send_is_retryable_after_is_not(draft_id):
    outbox.approve(draft_id, actor="o", owner_said="yes")
    out = outbox.send_approved(settings=settings(), gmail=FakeGmail(fail="compose_not_ready: x"), now=WED_NOON_IST)
    assert out["problems"][0]["retry"] == "safe"
    with session_scope() as s:
        assert s.get(Draft, draft_id).status == "approved"
    out = outbox.send_approved(settings=settings(), gmail=FakeGmail(fail="send_unconfirmed: no notice"), now=WED_NOON_IST)
    assert "check Sent" in out["problems"][0]["retry"]
    with session_scope() as s:
        assert s.get(Draft, draft_id).status == "check_sent"
    g = FakeGmail()
    assert outbox.send_approved(settings=settings(), gmail=g, now=WED_NOON_IST)["note"] == "no approved drafts waiting"
    assert g.sent == [], "an unclear send is never retried automatically"


def test_suppressed_at_send_time_is_cancelled(draft_id):
    outbox.approve(draft_id, actor="o", owner_said="yes")
    with session_scope() as s:
        repo.suppress(s, "asha@deltasalon.in", "asked", actor="t")
    g = FakeGmail()
    out = outbox.send_approved(settings=settings(), gmail=g, now=WED_NOON_IST)
    assert out["skipped"][0]["skipped"] == "suppressed" and g.sent == []


def _sent(draft_id):
    outbox.approve(draft_id, actor="o", owner_said="yes")
    outbox.send_approved(settings=settings(), gmail=FakeGmail(), now=WED_NOON_IST)


@pytest.mark.parametrize("text,intent,stage,suppressed,drafted", [
    ("Sounds interesting, how would this work for us?", "interested", Stage.INTERESTED, False, True),
    ("Please remove me from your list.", "unsubscribe", Stage.LOST, True, False),
    ("No thanks.", "not_interested", Stage.LOST, False, False),
    ("I'm out of office until Monday with limited access to email.", "out_of_office", Stage.CONTACTED, False, False),
])
def test_replies_are_sorted(draft_id, lead, text, intent, stage, suppressed, drafted):
    _sent(draft_id)
    g = FakeGmail(replies={"asha@deltasalon.in": {"reply": {"text": text + "\n\nOn Tue, Siddharth wrote:\n> old"},
                                                  "bounced": False}})

    class LLM:
        db = SeqLLM().db

        def json(self, *a, **k):
            return inbox.IntentOut(intent="interested", summary="wants details")
    made = []
    out = inbox.check_replies(settings=settings(), gmail=g, llm=LLM(),
                              draft=lambda lid, kind, note, actor: made.append((kind, note)) or {"draft_id": 99})
    assert out["new_replies"][0]["intent"] == intent
    with session_scope() as s:
        ld = repo.get_lead(s, lead)
        assert ld.stage == stage and repo.is_suppressed(s, "asha@deltasalon.in") == suppressed
        inbound = s.query(Message).filter_by(direction="inbound").one()
        assert "old" not in inbound.body, "quoted text stripped"
    assert bool(made) == drafted and (not made or "Their reply" in made[0][1])
    again = inbox.check_replies(settings=settings(), gmail=g, llm=LLM(), draft=lambda *a, **k: {})
    assert again["new_replies"] == [] or intent in ("unsubscribe", "not_interested"), "same reply stored once"


def test_bounce_suppresses(draft_id, lead):
    _sent(draft_id)
    g = FakeGmail(replies={"asha@deltasalon.in": {"reply": None, "bounced": True}})
    assert inbox.check_replies(settings=settings(), gmail=g)["new_replies"][0]["intent"] == "bounce"
    with session_scope() as s:
        assert repo.is_suppressed(s, "asha@deltasalon.in") and repo.get_lead(s, lead).stage == Stage.NURTURE
