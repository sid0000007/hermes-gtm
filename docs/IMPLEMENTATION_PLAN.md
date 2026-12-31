# Daccotta GTM system: architecture and implementation plan

Status: **approved 2026-12-31**; Phases 0–6 built (6 awaiting a live Gmail test). Decisions in DECISIONS.md override this plan where they differ (Homebrew Postgres, Telegram approvals, DeepSeek only)
Owner: Siddharth · Built by: Claude Code, phase by phase

This plan extends the pipeline that already exists in this repo (`hermes-gtm`). It doesn't start a new project. Section 0 explains why.

---

## 0. Environment audit (Phase 0, first pass done 2026-12-31)

| Area | Found | Meaning for the build |
|---|---|---|
| Machine | Apple Silicon, 10 cores, 32 GB RAM, 777 GB free | Easily runs Postgres, FastAPI, Chrome and Hermes together |
| Hermes | **Hermes Agent 1.1.2 desktop app** (`/Applications/Hermes Agent.app`, bundled Python 3.14). CLI at `…/Contents/Resources/agent-payload/bin/hermes`, **not on PATH** | Add a PATH symlink; never edit files inside the app bundle (updates replace it) |
| Hermes home | `~/.hermes/` created today; config v61; **no model set**; provider list: Anthropic; gateway **stopped**; **no platforms**; **0 cron jobs**; plugins: google, mobile connector, qqbot, weixin | Fresh install. Nothing to migrate, nothing to break. Needs: model, Telegram gateway, skills, cron, MCP server entry |
| Hermes capabilities (from code, to verify live) | Browser tools (real-profile, CDP, sandbox, cloud sessions), MCP client (incl. OAuth), cron, skills manager + skills hub, kanban, delegate_task, memory, web tools, Discord tool, Telegram/Discord/Gmail plugin catalog entries, `hermes send`, `hermes pause` (kill switch), approvals | Most orchestration needs exist; we build services, not agent plumbing |
| Bundled skills | email (`email-inbox-triage`, `himalaya`), research (`grounded-citations`, `competitor-news-monitor`), social (`xurl`), web (`blocked-page-recovery`) | `grounded-citations` and `email-inbox-triage` are worth reusing or reading as patterns |
| Existing GTM code | `~/Desktop/daccotta-gtm` → `github.com/sid0000007/hermes-gtm`, 3 commits (Dec 28), ~2.4k lines Python, **17/17 tests pass** | Already has: scout, dedupe, qualify, enrich, research, writer, sender, followup, inbox, closer, report agents; browser Gmail send/reply/read with sent-confirmation; Google Sheet sync; approval gating; daily caps; LLM budget; retries → `NEEDS_HUMAN` |
| Existing storage | SQLite in `data/` + Google Sheet as the team view | Brief asks for PostgreSQL: migration in Phase 1 |
| Existing LLM | OpenRouter, DeepSeek V4.1 Flash by default, per-agent overrides, cost tracking | Keep the cheap tier; add Claude Sonnet for research synthesis and proposals |
| Browser | `browser-harness` 0.1.16 in `~/.local/bin` (not on default PATH); Chrome listening on `127.0.0.1:9222` | The logged-in Chrome is already reachable over CDP |
| Python / Node | System 3.9.6 (too old, don't use); uv 3.12.16 ✓; Node 26 ✓ | uv-managed 3.12 for the backend; Node for Mermaid CLI and an optional UI |
| Docker | Docker.app installed, **daemon not running** | Start Docker Desktop for Postgres (or use Homebrew Postgres; see D2) |
| Postgres | not installed | Phase 1 |
| Secrets | no `.env` in the repo yet; Hermes has an Anthropic provider entry | Keys must be added by you; I never read or print them |

Still to verify in Phase 0b, live and read-only: `hermes status --full`, `hermes doctor`, the browser tool against the real Chrome profile, MCP config format, cron syntax, the Telegram gateway setup flow, and skill folder conventions (`~/.hermes/skills/`).

---

## 1. Architecture

```
                 You (Telegram / Hermes desktop chat)
                                │
                     ┌──────────▼───────────┐
                     │   HERMES AGENT 1.1.2  │  orchestration, conversation, judgment
                     │  skills · cron · mem  │  approvals in Telegram
                     └──┬──────────┬────────┘
                MCP (stdio)        │ browser tool / browser-harness (CDP :9222)
                        │          ▼
        ┌───────────────▼──┐   logged-in Chrome: Gmail, LinkedIn (read), Wellfound, company sites
        │ daccotta MCP srv │
        │  (thin wrapper)  │
        └───────┬──────────┘
                │ Python calls (same package)
  ┌─────────────▼──────────────────────────────────────────────┐
  │ daccotta core (Python 3.12, uv)                             │
  │  services: ingest · dedupe · scoring · research · evidence  │
  │            opportunity · impact (pure math) · proposal      │
  │            conversation · followup · suppression · audit    │
  │  integrations: gmail_browser · sheets · reddit · discord_bot│
  │  orchestrator: deterministic state machine, idempotent steps│
  │  FastAPI: same services over HTTP (CRM UI, webhooks, later) │
  └───────┬──────────────────────────┬──────────────────────────┘
          │                          │
   PostgreSQL 17 (Docker)     workspace/prospects/<slug>/
   source of truth             report.md · proposal.html/pdf · diagrams/*.svg
```

**Rules that shape it**
1. **Hermes decides, services execute.** Anything that has to be correct every time (dedupe, scoring, impact maths, send-once, stage changes, suppression) is deterministic Python, never a prompt.
2. **Every step persists its output.** Research, opportunities, proposal and drafts are separate rows with status. A failed proposal re-runs from saved research.
3. **One state machine.** The 14 stages in the brief, enforced in one module with allowed transitions.
4. **Humans approve every first touch.** Cold email, LinkedIn note and Discord DM drafts all go through approval. The approval UI is Telegram (Hermes) and/or the sheet.
5. **Evidence or it didn't happen.** Every claim in research carries a source URL plus a class: `fact` / `observation` / `hypothesis` / `needs_validation`.
6. **Cheap by default.** A cheap model for extraction and classification, Claude Sonnet only for synthesis and proposal writing, with a hard daily budget (already exists).

---

## 2. What we reuse, configure, build or buy

| Capability | Status | Notes |
|---|---|---|
| Agent loop, tool calling, memory, delegation | **Supported** (Hermes) | |
| Scheduling | **Supported** (Hermes cron) + launchd fallback (already in `deploy/`) | |
| Telegram chat + notifications | **Needs configuration** | Hermes gateway + BotFather token from you |
| Browser on logged-in Chrome | **Supported**, needs configuration | Hermes browser tool or browser-harness; the existing Gmail code uses browser-harness and works |
| MCP connection Hermes → our services | **Custom development** | FastMCP stdio server exposing ~15 tools |
| Gmail read, draft, reply, send | **Mostly built**, needs hardening and tests | Browser path exists; add the Gmail API as an optional structured read path (D5) |
| Postgres CRM schema, migrations | **Custom development** | SQLAlchemy 2 + Alembic |
| CSV/Excel import, dedupe, scoring | **Partly built** | Dedupe exists for job postings; extend to companies/contacts across sources |
| Company research with evidence | **Partly built** (research agent) | Rebuild around evidence records and claim classes |
| Opportunity + solution architect + impact | **Custom development** | Impact is pure Python with explicit assumptions |
| Diagrams | **Custom development** | Mermaid → SVG via `@mermaid-js/mermaid-cli` (Node available) |
| Proposal HTML → PDF | **Custom development** | Jinja2 HTML, PDF via headless Chrome print (no new heavy deps) |
| Conversation Intelligence skill + evals | **Custom development** | Style guide, eval set, rubric scorer, feedback loop |
| LinkedIn | **Limited** (see §6) | Read-only, human-paced, your own session; connections via official CSV export; no automated sending |
| Wellfound | **Limited** | No public API; human-paced browsing of public listings with your session; existing scout already does this |
| Discord | **Third-party/bot** | Official bot only, in servers that let you add one; user-account automation is against Discord ToS → **not feasible** |
| Reddit (style research) | **Third-party** | Official Reddit API (free OAuth app) for reading; patterns only, no copying |
| Crunchbase | **Third-party, paid** | API needs a paid plan; optional, after Phase 3 |
| Email verification | **Third-party** (optional) | ZeroBounce key already supported |

---

## 3. Directory structure (evolution of this repo)

```
daccotta-gtm/
├── daccotta/                    # existing package, becomes the core library
│   ├── db/                      # NEW: SQLAlchemy models, session, repositories
│   │   └── migrations/          # Alembic
│   ├── services/                # NEW: ingest, dedupe, scoring, research, evidence,
│   │                            #      opportunity, impact, proposal, conversation,
│   │                            #      followup, suppression, stages
│   ├── agents/                  # existing pipeline agents, rewired onto services
│   ├── integrations/            # mail.py (browser Gmail), sheets.py, reddit.py, discord_bot.py
│   ├── scrapers/                # existing platform URL builders
│   ├── api/                     # NEW: FastAPI app (CRM endpoints, health)
│   ├── mcp_server.py            # NEW: MCP tools for Hermes
│   ├── orchestrator.py          # existing; becomes a stage-driven runner
│   └── cli.py                   # existing CLI (`daccotta …`)
├── hermes/skills/               # NEW: source of truth for Hermes skills, symlinked into ~/.hermes/skills
├── prompts/                     # existing prompt files, versioned
├── templates/proposal/          # NEW: HTML/CSS proposal + one-pager, Mermaid templates
├── evals/conversation/          # NEW: eval dataset, rubric, results
├── workspace/prospects/<slug>/  # generated artifacts (gitignored)
├── tests/
├── docs/  ARCHITECTURE.md · IMPLEMENTATION_PLAN.md · PROGRESS.md · DECISIONS.md · TESTING.md
├── docker-compose.yml           # NEW: postgres (+ adminer optional)
└── deploy/                      # existing launchd + setup scripts
```

I'm keeping the package name `daccotta/` and the CLI so the 17 existing tests and runbook stay valid. The brief's separate `backend/` and `workflows/` folders map onto `daccotta/services`, `daccotta/api` and `daccotta/orchestrator.py`.

---

## 4. Database (PostgreSQL 17)

| Table | Key columns | Purpose |
|---|---|---|
| `companies` | id, name, domain (unique, normalized), industry, size_band, business_model, country, hq, linkedin_url, crunchbase_url | One row per real company |
| `contacts` | id, company_id, full_name, title, seniority, email, email_status, linkedin_url, source, lawful_basis | Decision makers |
| `leads` | id, company_id, primary_contact_id, stage (enum, 14 values), score, score_breakdown (jsonb), qualification_reason, owner, next_action_at, do_not_contact | The pipeline unit |
| `lead_sources` | lead_id, source (csv/linkedin/wellfound/discord/manual/...), source_url, raw (jsonb), imported_at, import_batch_id | Provenance; dedupe keeps every source |
| `signals` | company_id, type (hiring/funding/launch/expansion/tech), detail, evidence_id, observed_at | Buying signals |
| `evidence` | id, company_id, url, title, snippet, fetched_at, content_hash | Every source used |
| `research_reports` | id, company_id, version, status, summary_md, facts (jsonb with evidence ids), model, cost_usd | Versioned research |
| `opportunities` | id, report_id, title, claim_class (fact/observation/hypothesis/needs_validation), evidence_ids, impact_inputs (jsonb), impact_result (jsonb), priority, service_line | 3–5 per company |
| `proposals` | id, lead_id, opportunity_ids, version, status, html_path, pdf_path, diagrams (jsonb), assumptions (jsonb) | Generated artifacts |
| `conversations` | id, lead_id, contact_id, channel (email/linkedin/discord), external_thread_id, state, summary, last_inbound_at, last_outbound_at | One per thread |
| `messages` | id, conversation_id, direction, body, external_id (unique), sent_at, dedupe_hash (unique), intent, sentiment | Full log; send-once guard |
| `drafts` | id, conversation_id/lead_id, channel, kind (cold/followup/reply/linkedin_note), body, status (pending/approved/rejected/sent/failed), approved_by, approved_at, rating, feedback | Approval queue |
| `follow_ups` | id, lead_id, due_at, reason, status | Scheduler |
| `suppression` | email/domain/linkedin_url, reason, added_at | Opt-outs; checked before every send |
| `feedback` | draft_id, rating 1–5, labels, comment, used_in_style_version | Conversation-skill learning |
| `jobs` | id, kind, lead_id, step, status, attempts, last_error, idempotency_key (unique), started/finished | Retry and recovery per step |
| `llm_usage` | existing | Cost tracking |
| `audit_log` | actor (hermes/cli/human), action, entity, before/after, at | Who changed what |

Data moves from SQLite with a one-off script. The Google Sheet becomes an optional view synced from Postgres (D3).

---

## 5. Hermes skills (7, not 12)

The brief's 12 skills overlap. Fewer skills mean less routing confusion and fewer tokens per turn.

| Skill | Covers (brief's names) | Calls MCP tools |
|---|---|---|
| `gtm-operator` | crm-management + router | `lead_search`, `lead_get`, `stage_set`, `pipeline_report`, `job_status` |
| `lead-intake` | lead-discovery, lead-qualification, linkedin (read), discord-research | `import_file`, `discover_from_board`, `score_leads`, `dedupe_report` |
| `company-research` | company-research | `research_company`, `get_report`, `add_evidence` |
| `solution-proposal` | solution-architect, impact-analysis, proposal-generator | `generate_opportunities`, `calc_impact`, `build_proposal`, `render_proposal` |
| `conversation-intelligence` | **shared style and behaviour skill**, loaded by every message-writing flow | `get_conversation`, `draft_message`, `record_feedback` |
| `inbox-and-email` | email-management, linkedin inbound | `inbox_scan`, `thread_get`, `queue_send` (approval required) |
| `follow-up` | follow-up-management | `due_followups`, `draft_followup`, `snooze` |

Each skill is a thin playbook: when to use it, which tools, guardrails and output format. The logic lives in Python, so skills stay short and testable.

---

## 6. Platform integration strategy

| Platform | Method | Allowed actions | Not doing |
|---|---|---|---|
| CSV / Excel | pandas + openpyxl import with column-mapping prompts | full | — |
| Company websites | HTTP fetch + readability extraction; browser fallback for JS sites; respect robots.txt | read | crawling beyond ~10 pages per company |
| LinkedIn | (a) official "Download your data" export for connections and messages; (b) your logged-in Chrome, human-paced, read-only, for profiles you'd open yourself | read, draft notes and messages | automated connection requests or messages, bulk scraping, CAPTCHA handling |
| Wellfound | existing scout: public search pages via your session, rate-limited | read | bypassing login walls, mass applies |
| Discord | official bot (discord.py) invited to servers whose rules allow it; reads channels it has access to; keyword alerts to Telegram | read, draft replies (you post) | self-bots / user tokens (ToS violation) |
| Reddit | official API (OAuth script app) for the style research corpus | read | posting, impersonation, copying comments verbatim |
| Gmail | browser path (exists) for send and reply with sent-confirmation; Gmail API optional for structured inbox reads | read, draft, send after approval | sending without approval, sending to suppressed addresses |
| Crunchbase | paid API if you buy it; otherwise public pages only | read | scraping behind the paywall |
| Telegram | Hermes gateway bot, private chat with you only (allowlist) | commands, approvals, alerts | group use |

---

## 7. Browser automation feasibility

- **Gmail through the browser: feasible, proven in code.** `daccotta/mail.py` checks the signed-in account, sends via compose, confirms "Message sent" and checks Sent. The risk is Gmail DOM changes, so selectors are centralized; I'll add a daily smoke test.
- **Session persistence:** the real Chrome profile keeps logins. The Mac has to stay logged in and awake; `deploy/setup_mac.sh` covers this.
- **Multiple tabs:** browser-harness opens a new tab per task; per-tab use worked reliably in earlier work, while reusing tabs did not.
- **Hermes browser tool vs browser-harness:** Phase 0b decides. Default: keep browser-harness for deterministic scripts (send, scan) and let Hermes' browser tool handle exploratory research.
- **Limits:** no CAPTCHA solving, no stealth, no fingerprint evasion. If a site blocks, the step goes to `NEEDS_HUMAN`.

---

## 8. Phase roadmap

Complexity: S ≈ under half a day, M ≈ 1–2 days, L ≈ 3+ days of build sessions. Each phase ends only when its acceptance test passes and `PROGRESS.md` is updated.

### Phase 0: Audit (S)
- [x] Machine, Hermes version/home, tools, skills, Python/Node/Docker, existing repo, tests
- [x] 0b live checks: `hermes status --full`, `hermes doctor`, browser tool on real Chrome, MCP config format, cron syntax, Telegram gateway flow
- [x] Back up `~/.hermes` with `hermes backup` before any config change
- **Accept:** `docs/PROGRESS.md` has the full audit; backup zip exists.

### Phase 1: Foundation (M)
- [x] ~~docker-compose~~ Postgres 17 via Homebrew, `DATABASE_URL` (D2)
- [x] SQLAlchemy models + Alembic migration for §4; stage state machine with allowed transitions
- [x] Repository layer
- [x] SQLite → Postgres: legacy DB was empty, nothing to migrate; scout/score on the CRM (D14). Remaining legacy agents are replaced in Phases 3–6
- [x] FastAPI app: `/health`, CRUD for companies, contacts, leads, notes; API key auth (localhost)
- [x] MCP server skeleton (FastMCP, stdio) with `lead_search`, `lead_get`, `stage_set`; registered in Hermes config (backed up first)
- [x] Structured logging (JSON to `data/logs`), error types, `jobs` table with retries
- [x] Hermes: model set, CLI auto-detected (D13), `gtm-operator` skill installed via `daccotta setup`
- **Accept:** `docker compose up` → migrations → CRUD tests pass against Postgres; in Hermes chat, "show me lead X" returns it through MCP; existing 17 tests still pass.

### Phase 2: Lead management (M)
- [x] CSV/XLSX import with column mapping (LLM suggests, you confirm once per file shape, saved as a profile)
- [x] Normalization (domain, name, title → seniority), cross-source dedupe (domain → LinkedIn URL → fuzzy name + country)
- [x] Scoring: weighted, explainable (`score_breakdown` per factor: industry fit, size, decision maker found, activity, tech need, budget signals, engagement, outsourcing likelihood); weights in `settings.yaml`
- [x] Qualification reason text; stage `new → qualified/nurture`
- [x] Existing scout rewired to write companies, leads and sources
- [x] `lead-intake` skill
- **Accept:** importing a messy sample CSV + XLSX (with planted duplicates) gives the right unique count, scores with explanations, and a top-20 list via Telegram/Hermes.

### Phase 3: Company research (L)
- [ ] Fetcher (site pages: home, about, product, pricing, careers, blog; job posts), extraction to evidence rows
- [ ] Signal extraction (hiring, funding, tech stack hints, launches)
- [ ] Research synthesis with claim classes; every fact must cite an evidence id, and a validator rejects uncited facts
- [ ] Opportunity generation (3–5), ranked by impact × relevance, each tagged with service line
- [ ] Markdown report in `workspace/prospects/<slug>/report.md` + DB
- [ ] `company-research` skill
- **Accept:** on 5 real company sites (you pick), reports contain no uncited facts (automated check) and you rate opportunities as plausible on at least 4 of 5.

### Phase 4: Solution architect + proposal (L)
- [ ] Solution generator: problem → proposed system → components → stack → roadmap (phases, weeks)
- [ ] Mermaid: architecture, data flow, automation workflow; rendered to SVG, syntax-checked
- [ ] `impact.py`: pure functions (hours saved, cost saved, response time, tasks removed), inputs with provenance (`prospect_stated` / `public` / `benchmark` / `assumption`), every output labelled *hypothetical until validated*; unit tests with the brief's example (5,000 × 40% × 2 min = 66.7 h)
- [ ] Proposal: one-page PDF + interactive HTML (Daccotta styling from the brand site), assumptions table always shown
- [ ] Optional UI prototype only on request, for high-value leads
- [ ] `solution-proposal` skill
- **Accept:** for one qualified lead, a single command produces report → solution → 3 diagrams → impact table → PDF + HTML; the impact maths matches unit tests; re-running after a forced failure reuses saved research.

### Phase 5: Conversation intelligence (M)
- [ ] Reddit corpus via official API (founder, SaaS, agency, sales subs) → extracted *patterns* (openers, question styles, rejection language, spam markers), never stored verbatim beyond short quoted examples for analysis
- [ ] `hermes/skills/conversation-intelligence/SKILL.md` + `style_guide.md` + banned-phrase list + per-stage playbooks (cold, reply, objection, pricing, not interested, meeting)
- [ ] Context packer: prospect, company, prior messages, what has been said, stage, their tone
- [ ] Eval set (~40 scenarios) + rubric (7 criteria from the brief) scored by an LLM judge + deterministic checks (length, repeats, banned phrases, claims without evidence)
- [ ] Feedback: rate drafts in Telegram (1–5 + reason) → `feedback` table → approved examples feed the style guide's few-shot set (versioned)
- [ ] Wire every writer (writer, followup, closer, LinkedIn note) through one `draft_message` service
- **Accept:** every outbound draft path calls `draft_message` (test asserts it); eval pass rate is above the agreed threshold; no banned phrases across 100 generated drafts.

### Phase 6: Email + browser (M; mostly hardening)
- [ ] Inbox scan → conversations/messages with thread ids; business-enquiry classification
- [ ] Thread-aware replies via conversation intelligence; send-once (dedupe hash + external id); suppression check; approval required
- [ ] Opt-out detection → suppression
- [ ] Daily Gmail selector smoke test (no send)
- [ ] `inbox-and-email` skill; Telegram approval buttons
- **Accept:** on the test inbox, read → draft → approve in Telegram → send → confirm in Sent → logged; a second approve of the same draft does not send twice.

### Phase 7: LinkedIn, Wellfound, Discord (M–L, gated by §6)
- [ ] LinkedIn data-export importer (connections, messages → contacts, conversations)
- [ ] Human-paced LinkedIn profile research on request; notes drafted, you send
- [ ] Wellfound scout on the new schema
- [ ] Discord bot (if you have servers that allow it): keyword watch → Telegram alert → drafted reply
- **Accept:** each integration has a documented permitted method and a passing test on real data; anything that only works as an untested browser script is marked *experimental*, not done.

### Phase 8: Follow-up + CRM automation (M)
- [ ] Intent classifier on inbound (interested, question, pricing, objection, not now, not interested, OOO, bounce)
- [ ] Next-action rules per intent + stage; follow-up scheduler with caps and spacing
- [ ] Meeting coordination: suggest slots, booking link (needs Cal.com/Calendly)
- [ ] Telegram: morning digest, approval queue, "who needs a reply", "who needs follow-up"
- [ ] Optional simple CRM UI (FastAPI + HTMX or Next.js) if the sheet/Telegram isn't enough
- **Accept:** given seeded conversation histories, `due_followups` returns the right people with correct context and no repeated content.

### Phase 9: End-to-end + deploy (M)
- [ ] E2E: company name + website → research → score → opportunities → solution → diagrams → impact → proposal → LinkedIn draft → email draft → CRM record
- [ ] Failure tests: kill mid-step, retry, duplicate import, duplicate send, expired login, model outage (fallback model), budget exhausted
- [ ] launchd services (Postgres via Docker autostart, Hermes gateway, orchestrator), healthcheck, backups (`pg_dump` nightly)
- **Accept:** the E2E passes twice in a row from a clean DB; all failure tests pass; you approve one real outreach.

**Recommended order:** 0 → 1 → 2 → 3 → 4 → 5 → 6 → 8 → 7 → 9. Platforms come last because they carry the most ToS risk and the least certainty; email and follow-ups are closer to revenue.

---

## 9. Risks and limitations

| Risk | Mitigation |
|---|---|
| LinkedIn restricts automated accounts; your account could be limited | Read-only, human-paced, data export first; no automated sending |
| Cold email from a personal Gmail gets flagged | Separate warmed Workspace domain, low daily caps (already in config) |
| Gmail/LinkedIn DOM changes break browser scripts | Central selectors, daily smoke test, `NEEDS_HUMAN` fallback |
| LLM invents facts or numbers | Evidence-required validator, claim classes, impact maths in code only |
| **Existing config has unverified metrics** (`settings.yaml` case studies: "~60% less coordination time", "~12 hrs saved weekly", "~35% fewer no-shows"), and the writer can quote them to prospects | Confirm or remove before any send; I'll mark them `unverified` and block them from drafts until you confirm |
| Hermes desktop updates change behaviour | Pin skills in the repo, smoke-test after updates, never edit the app bundle |
| Mac sleeps, logs out, or loses power | `setup_mac.sh` power settings, launchd, healthchecks.io |
| Data protection (GDPR for DE contacts, CAN-SPAM, India DPDP) | Store a lawful-basis field, honour opt-outs instantly, business contacts only, an unsubscribe line in cold email |
| Cost creep | Budget hard stop (exists), cheap default model, Sonnet only for synthesis |

---

## 10. Testing approach

- Unit: dedupe, scoring, impact maths, stage transitions, suppression, send-once
- Integration: Postgres via docker compose in tests (a separate `daccotta_test` DB), MCP tools called in-process
- Golden files: research report and proposal for 2 fixed fixture companies (saved HTML pages, so no network)
- Conversation evals: `evals/conversation/` with a scored report per style version
- Live smoke (manual trigger): Gmail selectors, browser session, Telegram round-trip
- `docs/TESTING.md` records each case: expected, actual, regressions

---

## 11. Decisions needed from you before Phase 1

See `docs/DECISIONS.md`, items marked **OPEN**.
