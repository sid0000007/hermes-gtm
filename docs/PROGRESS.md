# Progress

**Current phase:** all phases built (0–9); live end-to-end run in Hermes in progress · **Overall:** ~90%
**Last updated:** 2027-01-01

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

- Phase 5 conversation intelligence: `services/conversation.py`: one `draft_message` for every kind (cold, followup, reply, objection, pricing, not_interested, meeting, linkedin_note); context packer (person, site facts, idea + its basis, proposal, thread); code checks (word limits: cold 50; no links in body; banned phrases; blocked case-study claims; numbers must be in context; no "!", emojis, bullets; one question; repeats of earlier messages); one retry, else `needs_edit`; personal signature (name, LinkedIn, website; Calendly only for replies/meetings; max 2 links); feedback 1–5 with 4–5 used as voice examples. `services/patterns.py`: read-only Reddit / Gmail / LinkedIn collectors (browser-harness, human pace, stop on walls), redaction before the model, abstract patterns to `data/style/patterns.json` + `workspace/research/outreach-patterns.md`. Steps `draft_outreach` (never sends) and `study_outreach`; MCP `drafts_list`, `draft_edit`, `draft_feedback` (25 tools); `conversation-intelligence` skill. Live: cold 46 words, follow-up 36 words, both passed first try, ~$0.0002 each.

- Phase 6 email: `services/outbox.py`: owner approves one draft at a time with his words (`draft_approve`), `send` step sends approved drafts once each (atomic claim + dedupe hash), re-checks suppression, dry run while `sending.enabled` is false, sending window (Asia/Kolkata 10–17, weekdays), daily cap, gap between sends; failure before Send → retryable, after/unclear → `check_sent`, never retried. HTML body with the Daccotta logo (PNG hosted at brand.daccotta.com/email-logo.png), name, LinkedIn and site, opt-out line; Gmail compose gets the HTML inserted and checked (text + logo) before Send, then Sent is checked and the thread id saved. `services/inbox.py`: replies and bounces for our conversations, quoted text stripped, stored once, intent by rules then model (interested, meeting, question, pricing, objection, not interested, unsubscribe, out of office), stage moves, unsubscribe/bounce suppressed, answer drafted for the owner. Legacy SQLite email agents retired from the round and CLI; sheet never pushed. Website → brand.daccotta.com.

- Enrichment (D27): `enrich` step finds websites by verified guesses and public emails on the company's own site; live 30 leads → 26 websites, 9 emails, 6 qualified. Sheet imports treat a job-posting "role" as a hiring signal.

- Phase 8 follow-ups and booked calls (D28): `services/followup.py`: unanswered threads get a follow-up draft after `pipeline.followup_days` (3, 7, 14), one open draft per lead, approved like any email; silent after the last one → thread `no_reply`, lead → nurture. Calendly booking/cancel emails read in Gmail (read-only `BrowserGmail.find`), invitee matched to a contact → discovery_meeting with the call time as next action (forced and audited if no normal path), handled once each. Steps `followups`, `meetings`; planner asks / runs them.

- Phase 7 discovery (D29): `services/discovery.py`: `plan_searches` proposes job-board searches from the ICP and the owner's focus, saved only to playbook `searches` with the owner's OK (settings searches emptied). Scout: playbook searches, per-site daily page caps, 20–60 s pauses, hard stop + "NEEDS YOU" on login/checkpoint/CAPTCHA pages, company LinkedIn links kept (only ones on the page). `linkedin_websites` reads LinkedIn About pages for the website. `discord_import` takes text the owner pastes (Discord is never automated) and keeps only asks whose quote is in the paste.

- Phase 9 operations (D30): `daccotta backup` (pg_dump + style/workspace files, last 14 kept; restore tested into a scratch DB: 612 leads back), `daccotta services install|status|uninstall` (nightly 03:15 launchd backup, installed), new `daccotta doctor` (database, AI key and credit, browser, Chrome, gateway running / on login, backup service, last backup). Old SQLite agents (writer, sender, closer, followup, inbox, enrich, research, dedupe, qualify) and their tests removed.

## Next
1. Finish the live run in Hermes: research → proposal → draft → approve → send to the +test address → reply → inbox → meetings
2. Make the gateway start on login: `hermes gateway install --start-on-login --start-now`
3. First agreed job-board searches (`plan_searches`), then one scout run watched by the owner

## Blockers / needs from user (deferred by choice until implementation is done)
- First real read of the team's sheet happens in Hermes (this terminal can't read Chrome's DevToolsActivePort: macOS app-data protection)
- Sending is still switched off (`sending.enabled: false` in config/settings.yaml): flip it after the first live test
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
| 2026-12-31 | full suite after Phase 5 | 103 passed |
| 2026-12-31 | live research → proposal → cold + follow-up drafts (test DB, real DeepSeek) | pass, 46 / 36 words, no rule violations |
| 2026-12-31 | full suite after Phase 6 | 114 passed |
| 2026-12-31 | rendered email with logo signature (headless Chrome screenshot) | pass |
| 2027-01-01 | full suite after Phases 7, 8, 9 | 125 passed (legacy pipeline tests removed with the old agents) |
| 2027-01-01 | backup → restore into scratch DB | 612 leads restored |
