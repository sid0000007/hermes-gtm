"""Orchestrator: playbook (no hardcoded numbers), planner, permissioned steps, MCP tools, Hermes profile."""
from __future__ import annotations

import json

import pytest
import yaml
from sqlalchemy import select

from daccotta.crm.models import AuditLog
from daccotta.crm.session import session_scope
from daccotta.services import planner, playbook
from daccotta.services.steps import StepError, run_step
from tests.test_intake import CSV_ROWS, files  # noqa: F401  (fixture)


def _pb(**changes):
    with session_scope() as s:
        return playbook.update(s, changes, actor="test", said="test says so")


def _actions():
    with session_scope() as s:
        return planner.next_actions(s)


# ---- playbook ------------------------------------------------------------------------
@pytest.fixture
def future_step(monkeypatch):
    """Every real step is built now; a stand-in shows how an unbuilt one is reported and refused."""
    from daccotta.services import steps

    monkeypatch.setitem(steps.STEPS, "future", steps.Step("future", "Not built.", None, {}, None, phase=9))


def test_playbook_starts_empty_and_validates(crm):
    with session_scope() as s:
        pb = playbook.get(s)
        assert pb["shortlist_size"] is None and pb["research_per_run"] is None, "nothing is hardcoded"
        assert pb["autonomy_outreach"] == "ask", "outreach approval is fixed"
        assert {m["key"] for m in playbook.missing(s)} >= {"goal", "shortlist_size", "research_per_run"}
    with pytest.raises(playbook.PlaybookError, match="unknown setting"):
        _pb(favourite_colour="red")
    with pytest.raises(playbook.PlaybookError, match="safety rule"):
        _pb(autonomy_outreach="auto")
    with pytest.raises(playbook.PlaybookError, match="between"):
        _pb(shortlist_size=0)
    with pytest.raises(playbook.PlaybookError, match="unknown target"):
        _pb(weekly_targets={"vibes": 3})
    pb = _pb(shortlist_size="12", weekly_targets={"qualified": 10}, focus_industries="salons, production houses")
    assert pb["shortlist_size"] == 12 and pb["focus_industries"] == ["salons", "production houses"]


def test_standing_instructions_accumulate_and_owner_words_are_kept(crm):
    _pb(standing_instructions=["never contact banks"])
    pb = _pb(standing_instructions=["keep emails under 80 words", "never contact banks"])
    assert pb["standing_instructions"] == ["never contact banks", "keep emails under 80 words"]
    with session_scope() as s:
        pb = playbook.remove_instruction(s, "Never contact banks", actor="test")
        assert pb["standing_instructions"] == ["keep emails under 80 words"]
        entry = s.scalars(select(AuditLog).where(AuditLog.action == "playbook")).first()
        assert entry.after["said"] == "test says so"


# ---- planner -------------------------------------------------------------------------
def test_planner_walks_the_pipeline(crm, files, monkeypatch):  # noqa: F811
    from daccotta.services import steps

    c, _ = files
    monkeypatch.setattr(steps.STEPS["scout"], "check", lambda: None)
    assert any(a.get("step") == "scout" and a["kind"] == "run" for a in _actions()), "can scout -> scouts"
    monkeypatch.setattr(steps.STEPS["scout"], "check", lambda: "no key")
    monkeypatch.setattr(steps.STEPS["research"], "check", lambda: None)
    first = _actions()
    assert any(a.get("topic") == "more_leads" for a in first), "can't scout -> asks for a lead file"
    assert any(a.get("key") == "goal" for a in first)

    from daccotta.services.ingest import import_file

    import_file(c)
    acts = _actions()
    assert acts[0] == {"kind": "run", "why": "5 new lead(s) haven't been scored yet.", "step": "score"}

    run_step("score", actor="test")
    acts = _actions()
    ask = [a for a in acts if a.get("key") == "research_per_run"]
    assert ask and ask[0]["kind"] == "ask_owner" and "question" in ask[0], "asks instead of assuming a number"

    _pb(research_per_run=3)
    acts = _actions()
    res = [a for a in acts if a.get("step") == "research"]
    assert res[0]["kind"] == "ask_owner" and "May I research the top 3" in res[0]["why"], "asks before spending"
    _pb(autonomy_research="auto")
    res = [a for a in _actions() if a.get("step") == "research"]
    assert res[0]["kind"] == "run" and res[0]["params"] == {"limit": 3}

    _pb(weekly_targets={"new_leads": 50})
    acts = _actions()
    assert any(a.get("topic") == "more_leads" and "5 of 50" in a["why"] for a in acts)


def test_status_reports_targets_and_steps(crm, files, future_step):  # noqa: F811
    c, _ = files
    from daccotta.services.ingest import import_file

    import_file(c)
    _pb(weekly_targets={"new_leads": 3, "qualified": 10})
    run_step("score", actor="test")
    with session_scope() as s:
        st = planner.status(s)
    assert st["this_week"]["new_leads"] == 5 and st["targets"]["new_leads"]["on_track"]
    assert st["targets"]["qualified"]["this_week"] >= 1 and not st["targets"]["qualified"]["on_track"]
    assert st["steps"]["score"]["available"] and not st["steps"]["future"]["available"]
    assert "phase 9" in st["steps"]["future"]["blocked_by"], "honest about what isn't built"


# ---- steps and permissions -----------------------------------------------------------
def test_steps_respect_autonomy(crm, files, future_step):  # noqa: F811
    c, _ = files
    with pytest.raises(StepError, match="owner's OK"):
        run_step("import_file", {"path": str(c)})
    out = run_step("import_file", {"path": str(c)}, owner_approved=True)
    assert out["leads_created"] == 5 and out["scoring"]["scored"] == 5
    _pb(autonomy_import="auto")
    assert run_step("import_file", {"path": str(c)})["leads_existing"] == 5
    with pytest.raises(StepError, match="unknown step"):
        run_step("launch_rockets")
    with pytest.raises(StepError, match="not built yet"):
        run_step("future", {}, owner_approved=True)


def test_shortlist_uses_playbook_not_a_constant(crm, files):  # noqa: F811
    c, _ = files
    run_step("import_file", {"path": str(c)}, owner_approved=True)
    assert run_step("shortlist")["needs_input"] == "shortlist_size"
    assert run_step("shortlist", {"size": 1})["count"] == 1
    _pb(shortlist_size=2)
    assert run_step("shortlist")["size"] == 2


def test_scoring_follows_playbook(crm, files):  # noqa: F811
    c, _ = files
    _pb(min_score=90, exclude=["megacorp"])
    run_step("import_file", {"path": str(c)}, owner_approved=True)
    from daccotta.crm import repo

    with session_scope() as s:
        acme = repo.search_leads(s, q="acme")[0]
        mega = repo.search_leads(s, q="megacorp")[0]
        assert str(acme.stage) == "nurture", "86 is below the owner's 90"
        assert mega.score == 0 and "excluded by owner" in mega.qualification_reason


def test_cli_top_needs_a_number(crm, files, capsys):  # noqa: F811
    from daccotta.cli import main

    c, _ = files
    main(["import", str(c)])
    capsys.readouterr()
    assert main(["top"]) == 2 and "How many?" in capsys.readouterr().out
    assert main(["playbook", "set", "shortlist_size", "2"]) == 0
    capsys.readouterr()
    assert main(["top"]) == 0 and len([l for l in capsys.readouterr().out.splitlines() if l.lstrip()[:2].rstrip(".").isdigit()]) == 2
    assert main(["playbook", "set", "autonomy_outreach", "auto"]) == 2


# ---- MCP -----------------------------------------------------------------------------
def test_mcp_orchestrator_tools(crm, files, future_step):  # noqa: F811
    from daccotta import mcp_server as m

    c, _ = files
    assert "shortlist_size" in {u["key"] for u in m.playbook_get()["unanswered"]}
    assert m.top_leads()["needs_input"] == "shortlist_size"
    assert "error" in m.playbook_set({"autonomy_outreach": "auto"}, "do it all yourself")
    assert m.playbook_set({"shortlist_size": 5}, "five is plenty")["saved"] == ["shortlist_size"]
    refused = m.run_step("import_file", {"path": str(c)})
    assert "owner's OK" in refused["error"]
    assert m.run_step("import_file", {"path": str(c)}, owner_approved=True)["result"]["leads_created"] == 5
    assert m.top_leads()["size"] == 5
    names = {s["name"]: s for s in m.list_steps()["steps"]}
    assert names["score"]["available"] and names["future"]["blocked_by"].startswith("not built yet")
    assert m.next_actions()["actions"]
    assert "by_stage" in m.pipeline_status()


# ---- Hermes profile (no Hermes process needed) --------------------------------------
def test_profile_distribution_is_generated_for_this_machine(tmp_path, monkeypatch):
    monkeypatch.setenv("DACCOTTA_DATA_DIR", str(tmp_path))
    from daccotta import hermes_bridge as hb

    out = hb.build_distribution("deepseek/deepseek-v4.1-flash")
    manifest = yaml.safe_load((out / "distribution.yaml").read_text())
    cfg = yaml.safe_load((out / "config.yaml").read_text())
    assert manifest["name"] == "daccotta" and {e["name"] for e in manifest["env_requires"]} >= {"OPENROUTER_API_KEY"}
    assert cfg["model"] == {"default": "deepseek/deepseek-v4.1-flash", "provider": "openrouter"}
    assert cfg["mcp_servers"]["daccotta"]["args"][-1] == "mcp"
    assert cfg["skills"]["external_dirs"] == [str(hb.skills_dir())]
    assert "agency" in (out / "SOUL.md").read_text().lower()
    assert "OPENROUTER_API_KEY=\n" in (out / ".env.template").read_text(), "template carries no secrets"


def test_check_in_schedule_replaces_old_job(tmp_path, monkeypatch):
    from daccotta import hermes_bridge as hb

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = tmp_path / "profiles" / "daccotta" / "cron"
    store.mkdir(parents=True)
    (store / "jobs.json").write_text(json.dumps({"jobs": [{"id": "old1", "name": hb.CHECK_IN_JOB},
                                                         {"id": "keep", "name": "someone-elses-job"}]}))
    calls = []
    monkeypatch.setattr(hb, "_run", lambda *a, **k: calls.append(a) or "")
    r = hb.set_check_in("every 2h")
    assert calls[0] == ("cron", "remove", "old1"), "only our job is replaced"
    assert calls[1][:3] == ("cron", "create", "every 2h") and "--skill" in calls[1]
    assert r["deliver"] == "local", "no Telegram token yet"
    calls.clear()
    assert hb.set_check_in("off")["check_in"] == "off" and calls == [("cron", "remove", "old1")]
