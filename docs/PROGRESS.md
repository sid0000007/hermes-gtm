# Progress

**Current phase:** 4 done → Phase 5 next · **Overall:** ~50%
**Last updated:** 2026-12-31

## Completed
### Phase 0: Audit ✅
- Machine, Hermes 1.1.2 desktop app, `~/.hermes`, bundled skills and tools, Python/Node, browser-harness, existing repo (17/17 tests)
- Hermes backup: `~/.hermes/backups/pre-daccotta-20261231-1825.zip` (restore: `hermes import <zip>`)
- Confirmed Hermes features: `cron create --script --no-agent` (scheduled scripts without AI), `--deliver telegram`, `mcp_servers` in config, `skills.external_dirs`, `hermes send`, `hermes pause`
- Telegram uses `TELEGRAM_BOT_TOKEN` + `TELEGRAM_ALLOWED_USERS` in `~/.hermes/.env`

### Phase 1: Foundation ✅
- PostgreSQL 17.12 (Homebrew, login service, localhost only); DBs `daccotta` and `daccotta_test`
- `daccotta/crm/`: 19-table schema (models.py), 14-stage state machine (stages.py), repository with dedupe, audit and suppression (repo.py), idempotent retryable jobs (jobs.py), connection from `DATABASE_URL` (session.py)
- Alembic migrations run from code (`migrate.py`); initial revision `e150d79eb65a`; tested up → down → up
- FastAPI CRM API (`daccotta api`, 127.0.0.1:8710, X-API-Key when `DACCOTTA_API_KEY` is set; refuses non-local bind without a key)
- MCP server (`daccotta mcp`, MCP SDK 2.4): lead_search, lead_get, lead_create, stage_set, note_add, pipeline_report
- JSON logging to `data/logs/*.log` (never stdout; secrets redacted)
- `daccotta setup`: .env (mode 600), DB create + migrate, Hermes wiring (config backed up), checklist. Idempotent.
- Hermes configured: MCP server `daccotta`, skills folder `hermes/skills`, model `deepseek/deepseek-v4.1-flash` via `openrouter`. Config backup: `~/.hermes/backups/config-before-daccotta-20261231-183146.yaml`
- Skill `hermes/skills/gtm-operator/SKILL.md`

### Phase 2: Lead management ✅
- `services/ingest.py`: CSV/TSV/XLSX reader (encoding + delimiter sniffing), header-synonym column mapping, saved mapping profiles per header signature (`data/import_profiles/`), size parsing, LinkedIn URLs routed by type, company from work-email domain, skip reasons
- Cross-source dedupe through the CRM (domain → LinkedIn page → normalized name; contacts by email → LinkedIn → name); every sighting kept as a `lead_sources` row
- `services/scoring.py`: 9 weighted factors (weights + keyword lists in `config/settings.yaml` → `scoring`), per-factor value/points/why, gaps list, recruiter cap, do-not-contact → 0, service-line fit; `new` → `qualified` (≥ `icp.min_score`) or `nurture`
- Scout writes job postings into the CRM with a hiring signal and evidence; orchestrator runs `score` instead of the old LLM qualify + dedupe (D14). The legacy SQLite file was empty, so nothing to migrate
- CLI: `daccotta import FILE [--preview] [--map f=Col] [--save-mapping]`, `daccotta score`, `daccotta top [-n N]` (N defaults to the playbook)
- MCP: `import_preview`, `import_leads`, `score_leads`, `top_leads` (10 tools total)
- Skill `hermes/skills/lead-intake/SKILL.md`
- Safety fix: a test had written one fake lead into the real CRM (scout now writes to the CRM). Cleared it; an autouse fixture now forces every test onto `daccotta_test`

### Orchestrator agent ✅ (added on request, D15)
- Hermes profile `daccotta` (installed from a generated profile distribution, `data/hermes-profile/`): own persona (`hermes/profile/SOUL.md`), skills, MCP tools, memory, sessions and Telegram bot. Default Hermes profile restored (Daccotta wiring removed from it)
- Playbook (`playbook` table, `services/playbook.py`): the owner's goal, shortlist size, research per run, weekly targets, focus, exclusions, budget, autonomy per step, check-in schedule, standing instructions, each saved with the owner's words. Nothing defaults: unset values become questions. Outreach approval is fixed at "ask"
- Planner (`services/planner.py`): pipeline status vs targets and an ordered next-action list (run / ask_owner / blocked / info)
- Step registry (`services/steps.py`): score, import_file, shortlist, scout available; research/proposal/drafts/inbox registered as "not built yet (phase N)"; steps needing permission refuse without `owner_approved`
- Scoring follows the playbook (min score, focus industries, exclusions)
- Removed every hardcoded "20": shortlists use the playbook value or ask
- Skill `agency-orchestrator`; MCP now has 18 tools (+ playbook_get/set/forget, pipeline_status, next_actions, list_steps, run_step, set_check_in)
- CLI: `daccotta playbook [set K V]`, `daccotta plan`, `daccotta orchestrator on [SCHED] | off | status`
- Talk to it: `hermes -p daccotta` (desktop app: pick the daccotta profile), or Telegram once the bot token is in

- Google Sheet sync (read-only): `import_sheet` step, `sheet_preview` tool, playbook `lead_sheets` + `sheet_sync_every_hours`, planner proposes the sync; legacy sheet writes off. 63 tests pass. Live read not yet verified (needs the Hermes app restarted; see blockers).

- Phase 3 company research: `services/research.py` (crawler with robots.txt, keyword page picking, browser fallback for JS sites; rule signals from loaded assets, not mentions; DeepSeek synthesis; validator keeps only facts whose quote is on the cited page, downgrades unsupported observations, drops unchecked guesses; evidence/report/opportunities stored; report.md in `workspace/prospects/<slug>/`; stage round-trip and re-score). `research` step + `research_get` MCP tool (20 tools); planner counts only unresearched leads. Live: plausible.io, 18 checked facts, 5 opportunities, $0.002.
- Hermes context scanner: our persona had tripped Hermes' "c2_heartbeat" filter ("check-in with") and was being ignored; reworded, and a test now runs Hermes' own scanner on persona + skills.

- Phase 4 proposals: `services/proposal.py`: top opportunity → small first project (problem with its basis, solution, Mermaid flow drawn by code, pieces, integrations, 2–4 phases with week ranges, assumptions, risks, questions, free first step + Calendly). Code strips result numbers (%, money, "3x", hours saved); guesses are labelled; price only from the owner's `pricing` (else "price not set yet"); impact only from real numbers (`impact_numbers` tool). `proposal` step, `proposal_get` + `impact_numbers` MCP tools (22 tools); planner asks for prices once proposals are possible. Skipped jobs are no longer cached. Live: plausible.io proposal, 5–8 weeks, $0.0007.

## Next: Phase 5 (conversation intelligence)
1. Reddit threads read through browser-harness in Hermes (D16): how people ask for help, object, reply
2. Owner's inbound marketing email + LinkedIn messages (D20): patterns only, nothing personal in the repo
3. Style guide (`docs/research/outreach-patterns.md`) + a code validator for drafts (≤ 50 words, ≤ 2 links, banned phrases)

## Blockers / needs from user (deferred by choice until implementation is done)
- Restart the Hermes app (Cmd+Q, reopen): its MCP server process dates from 18:54 and lacks the sheet and research tools; the Telegram allowlist (1028050391, the id that messaged the bot at 19:31) also loads on restart
- First real read of the team's sheet happens in Hermes (this terminal can't read Chrome's DevToolsActivePort: macOS app-data protection)
- Pricing: proposals say "price not set yet" until the owner gives ranges (the orchestrator asks)
- OpenRouter key is capped at $2 total; fine for testing, top up before researching many companies

## Test results
| Date | Suite | Result |
|---|---|---|
| 2026-12-31 | existing `pytest -q` | 17 passed |
| 2026-12-31 | full suite after Phase 1 | 33 passed |
| 2026-12-31 | `scripts/mcp_smoke.py` (real stdio, Hermes' command) | pass |
| 2026-12-31 | live `daccotta api` /health, /pipeline | pass |
| 2026-12-31 | full suite after Phase 2 | 46 passed |
| 2026-12-31 | `scripts/mcp_smoke.py` incl. import tools over stdio | pass |
| 2026-12-31 | full suite after orchestrator | 57 passed |
| 2026-12-31 | 18 MCP tools listed + next_actions over stdio | pass |
| 2026-12-31 | live orchestrator chat (`hermes -p daccotta -z`), read-only, real CRM | pass after persona tightening (no repo talk, one question) |
| 2026-12-31 | full suite after sheet sync + Hermes scanner test | 67 passed |
| 2026-12-31 | full suite after Phase 3 | 74 passed |
| 2026-12-31 | live research via MCP `run_step` + `research_get` (test DB, real DeepSeek, plausible.io) | pass, $0.002 |
| 2026-12-31 | full suite after Phase 4 | 82 passed |
| 2026-12-31 | live research + proposal via MCP `run_step` (test DB, real DeepSeek) | pass; first try exposed a truncated answer (fixed: 15-fact cap, more room) and cached skips (fixed) |
