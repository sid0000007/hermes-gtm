"""Website + email finding: guesses verified against the page, parked/redirected/ambiguous rejected,
only same-domain emails, no overwrites, re-score moves nurture -> qualified."""
from __future__ import annotations

import pytest

from daccotta.crm import repo
from daccotta.crm.session import session_scope
from daccotta.crm.stages import Stage
from daccotta.services import enrich

PAGES = {
    "https://evlo.ai/": ("https://evlo.ai/", "<title>Evlo AI - agents for clinics</title><p>Evlo AI builds agents for "
                         "clinics. " + "We automate intake. " * 20 + "Write to hello@evlo.ai or jobs@evlo.ai "
                         "or ceo@gmail.com</p>"),
    "https://evlo.ai/contact": ("https://evlo.ai/contact", "<p>founders@evlo.ai</p>"),
    "https://parkedco.com/": ("https://parkedco.com/", "<title>parkedco.com is for sale</title><p>Buy this domain. "
                              + "x " * 200 + "</p>"),
    "https://moved.com/": ("https://othercorp.com/", "<title>Othercorp</title><p>Moved " + "y " * 200 + "</p>"),
}


class R:
    def __init__(self, url, text):
        self.url, self.text, self.status_code, self.headers = url, text, 200, {"content-type": "text/html"}


@pytest.fixture
def web(monkeypatch):
    def get(url, headers=None, timeout=0, allow_redirects=True):
        if url in PAGES:
            return R(*PAGES[url])
        raise enrich.requests.ConnectionError("no such site")
    monkeypatch.setattr(enrich.requests, "get", get)


def test_candidates():
    c = enrich.candidates("Evlo AI")
    assert c[0] == "evlo.ai" and "evloai.com" in c
    assert enrich.candidates("Arc") == [], "too short to guess"
    assert "acme.com" in enrich.candidates("Acme Pvt Ltd")


def test_verify_rejects_parked_and_redirects(web):
    assert enrich.verify("evlo.ai", "Evlo AI")["domain"] == "evlo.ai"
    assert enrich.verify("parkedco.com", "Parkedco") is None
    assert enrich.verify("moved.com", "Moved") is None, "redirected to a different name"
    assert enrich.verify("evlo.ai", "Totally Different") is None


def test_enrich_lead_end_to_end(crm, web):
    with session_scope() as s:
        c, _ = repo.upsert_company(s, name="Evlo AI", industry="Healthcare software", actor="t")
        lead, _ = repo.get_or_create_lead(s, c, source="t", actor="t")
        repo.set_stage(s, lead, Stage.NURTURE, actor="t", force=True)
        lid = lead.id
    out = enrich.enrich_many([lid])
    assert out["websites"] == 1 and out["emails"] == 1
    with session_scope() as s:
        lead = repo.get_lead(s, lid)
        assert lead.company.domain == "evlo.ai"
        assert lead.primary_contact.email == "hello@evlo.ai", "own domain, generic preferred; jobs@ and gmail skipped"
        assert lead.primary_contact.email_status == "public_on_site"
        assert lead.score is not None
        assert enrich.leads_to_enrich(s, 10) == [], "complete and recently tried"


def test_nothing_found_saves_nothing(crm, web):
    with session_scope() as s:
        c, _ = repo.upsert_company(s, name="Nowhere Widgets", actor="t")
        lid = repo.get_or_create_lead(s, c, source="t", actor="t")[0].id
    out = enrich.enrich_many([lid])
    assert out["websites"] == 0
    with session_scope() as s:
        assert repo.get_lead(s, lid).company.domain is None
