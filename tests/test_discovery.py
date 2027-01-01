"""Phase 7: guardrails (stop pages, caps), searches from the playbook, LinkedIn About websites,
Discord paste import with quote checks."""
from __future__ import annotations

import pytest

from daccotta.config import Settings
from daccotta.crm import repo
from daccotta.crm.models import Company, Signal
from daccotta.crm.session import session_scope
from daccotta.services import discovery, playbook


def test_stop_pages():
    assert discovery.blocked_page("https://www.linkedin.com/checkpoint/challenge/x")
    assert discovery.blocked_page("https://wellfound.com/jobs", "Just a moment...", "Verify you are human by completing")
    assert not discovery.blocked_page("https://www.linkedin.com/jobs/search/?keywords=ai", "Jobs", "AI engineer at Acme")


def test_li_company():
    assert discovery.li_company("https://in.linkedin.com/company/Acme-Inc/life?trk=1") == \
        "https://www.linkedin.com/company/acme-inc"
    assert discovery.li_company("https://www.linkedin.com/in/someone") == ""


def test_searches_come_from_playbook(crm):
    with session_scope() as s:
        playbook.update(s, {"searches": [{"platform": "LinkedIn", "query": "automation engineer"}]},
                        said="use these", actor="t")
    assert discovery.saved_searches(Settings.load()) == [{"platform": "linkedin", "query": "automation engineer"}]
    with session_scope() as s, pytest.raises(playbook.PlaybookError, match="platform"):
        playbook.update(s, {"searches": [{"platform": "facebook", "query": "x"}]}, said="x", actor="t")
    assert discovery.saved_searches(Settings.load())[0]["platform"] == "linkedin", "bad value not saved"


class FakeLLM:
    def __init__(self, out):
        self.out = out

    def json(self, agent, system, user, model, max_tokens=0):
        return model.model_validate(self.out)


PASTE = """[10:02] maya: anyone know a dev who can build us a WhatsApp booking bot for our clinics? budget is there
[10:05] rohan: I build bots, DM me
[10:09] lee: we at Brightpath need someone to automate our invoice entry from emails"""


def test_discord_import_checks_quotes(crm):
    llm = FakeLLM({"asks": [
        {"person": "maya", "need": "WhatsApp booking bot for clinics",
         "quote": "anyone know a dev who can build us a WhatsApp booking bot for our clinics?"},
        {"company": "Brightpath", "person": "lee", "need": "automate invoice entry",
         "quote": "we at Brightpath need someone to automate our invoice entry from emails"},
        {"company": "Ghost Co", "need": "made up", "quote": "this sentence is not in the paste"}]})
    out = discovery.discord_import(PASTE, "founders-hub #hiring", llm=llm)
    assert out["imported"] == 2 and [x["why"] for x in out["skipped"]] == ["quote not found in the pasted text"]
    with session_scope() as s:
        names = {c.name for c in s.query(Company)}
        assert {"Brightpath", "maya (founders-hub #hiring)"} <= names
        assert s.query(Signal).filter(Signal.detail.like("Hiring: automate invoice entry%")).count() == 1


def test_linkedin_websites(crm):
    with session_scope() as s:
        c, _ = repo.upsert_company(s, name="Acme", linkedin_url="https://www.linkedin.com/company/acme", actor="t")
        repo.get_or_create_lead(s, c, source="t", actor="t")

    def harness(script, params, timeout, owner):
        assert params["urls"] == ["https://www.linkedin.com/company/acme"]
        return {"ok": True, "sites": {params["urls"][0]:
                                      "https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Facme.io&urlhash=x"}}
    out = discovery.linkedin_websites(harness=harness)
    assert out["websites"] == [{"company": "Acme", "website": "https://acme.io"}]
    with session_scope() as s:
        assert s.query(Company).filter_by(name="Acme").one().domain == "acme.io"


def test_linkedin_stop_is_reported(crm):
    with session_scope() as s:
        c, _ = repo.upsert_company(s, name="Beta", linkedin_url="https://www.linkedin.com/company/beta", actor="t")
        repo.get_or_create_lead(s, c, source="t", actor="t")
    out = discovery.linkedin_websites(harness=lambda *a, **k: {"ok": True, "sites": {}, "stopped": "security check"})
    assert out["stopped"].startswith("NEEDS YOU") and out["websites"] == []


def test_scout_caps_and_stops(crm, monkeypatch):
    from daccotta.agents import scout

    with session_scope() as s:
        playbook.update(s, {"searches": [{"platform": "linkedin", "query": "a"}, {"platform": "linkedin", "query": "b"},
                                         {"platform": "wellfound", "query": "c"}]}, said="ok", actor="t")
    pages = iter([{"url": "https://www.linkedin.com/checkpoint/challenge", "title": "", "text": "", "links": []},
                  {"url": "https://wellfound.com/role/c", "title": "Jobs", "text": "none", "links": []}])
    opened = []
    monkeypatch.setattr(scout, "browser_page", lambda url, scrolls=3: opened.append(url) or next(pages))

    class KV(dict):
        def kv_get(self, k, d=None): return self.get(k, d)
        def kv_set(self, k, v): self[k] = v

    class Ctx:
        settings, db, llm = Settings.load(), KV(), None
    res = scout.run(Ctx(), sleep=lambda x: None)
    assert len(opened) == 2, "second LinkedIn search skipped after the security check"
    assert any(n.startswith("NEEDS YOU: linkedin") for n in res.notes)
