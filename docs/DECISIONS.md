# Decisions

Format: ID · status · decision · why · alternatives · limits

## D1 · ACCEPTED · Extend this repo (`hermes-gtm`) instead of starting `agency-gtm`
- **Why:** the pipeline, browser Gmail, approval gating, budget and 17 passing tests already exist and cover about 30% of the brief.
- **Alternative:** a fresh repo with the brief's folder layout. That means rewriting working code.
- **Limit:** the folder layout differs slightly from the brief (see IMPLEMENTATION_PLAN §3).

## D2 · ACCEPTED (2026-12-31, revised) · PostgreSQL 17 via Homebrew as source of truth (replacing SQLite)
- **User:** "do not run docker, instead go with lighter version". Installed `postgresql@17` 17.12, running as a login service (`brew services`), listening on localhost:5432 only.
- **Why:** multi-entity CRM data, concurrent access by Hermes and the orchestrator, jsonb, easy cloud move.
- **Portability (D11):** the connection comes from `DATABASE_URL` in `.env`, so any Postgres 15+ works (Homebrew, Postgres.app, Linux package or managed). `daccotta setup` creates the role and database if missing.
- **Rejected:** Docker (heavier; user declined); SQLite (weak for concurrent writers).

## D3 · ACCEPTED (2026-12-31) · Google Sheet is replaced by Telegram approvals
- **User:** "replace with telegram approvals". The sheet sync code is retired once Telegram approvals work.
- **Why:** sheet sync through the browser is the most fragile part of the current code.
- **Alternatives:** keep it as the team's approval UI (works today); replace it with Telegram approvals plus a small CRM page.

## D4 · ACCEPTED (2026-12-31) · OpenRouter only, DeepSeek V4.1 Flash for everything
- **User:** "openrouter only with deepseek 4.1 flash". Overrides stay possible in config but are unused. Hermes also runs on OpenRouter.
- **Earlier proposal (superseded):**
- **Proposed:** OpenRouter for the pipeline (cheap DeepSeek Flash for extraction, Claude Sonnet for research synthesis and proposals); Hermes itself on Anthropic (provider already listed) or the same OpenRouter key.
- **Needs:** you add keys to `.env` / Hermes yourself. Daily budget to confirm (current default $1/day; proposals will need roughly $3–5/day).

## D5 · ACCEPTED · Gmail: browser for sending, optional Gmail API for reading
- **Why:** the brief asks for browser email; the browser path is built. The API gives reliable thread ids for inbound.
- **Limit:** the API needs a Google Cloud OAuth client. Skip it unless the browser inbox scan proves flaky.

## D6 · ACCEPTED · 7 Hermes skills instead of 12
- See IMPLEMENTATION_PLAN §5. Logic lives in Python services exposed over MCP.

## D7 · ACCEPTED · No automated LinkedIn sending; no Discord user-account automation
- **Why:** platform terms and account risk. LinkedIn: data export + read-only human-paced browsing. Discord: official bot only.

## D8 · ACCEPTED · Impact numbers are computed in Python only, with labelled assumptions
- **Why:** "never fabricate metrics". The LLM proposes inputs; code computes; output says *hypothetical until validated*.

## D9 · ACCEPTED (2026-12-31) · Unverified case-study metrics are blocked from outreach
- **User:** "not sure". These stay out of all drafts until confirmed; only gudswap (verified facts) may be cited.
- "Production house ~60%", "Outdoor ad vendor ~12 hrs weekly", "Salon ~35% fewer no-shows". Confirm these are real, or they'll be removed or blocked from outreach.

## D10 · ACCEPTED (2026-12-31) · This Mac is the always-on host
- `deploy/CLAUDE_SETUP.md` refers to a separate "hosting Mac". Hermes was installed here today, so I'm assuming this Mac. Auto-login needs FileVault off; that's your call.

## D11 · ACCEPTED (2026-12-31) · Portable, plug-and-play product
- **User:** "make the pipeline such that I can plug and play it later on any machine (like a product)".
- **So:** no hardcoded paths or usernames; all config in `.env` + `config/settings.yaml`; Postgres from `DATABASE_URL` (no Docker); one `daccotta setup` command that checks prerequisites, runs migrations, installs the Hermes skills and MCP entry (backing up first), and runs `daccotta doctor`; Hermes CLI path auto-detected (PATH, desktop app bundle, `~/.hermes`).

## D12 · ACCEPTED (2026-12-31) · Legacy pipeline stays on SQLite until Phase 2
- **Why:** the existing agents and their 17 tests keep working while the CRM is built; Phase 2 moves them onto the CRM in one step, with a migration script for existing SQLite rows.
- **Limit:** until then there are two stores; nothing writes to both.

## D13 · ACCEPTED (2026-12-31) · MCP SDK 2.x, Hermes CLI auto-detected instead of a PATH symlink
- `mcp` 2.4 (`MCPServer`, the renamed FastMCP). `hermes_bridge.find_hermes()` checks HERMES_BIN, PATH, the desktop app bundle and `~/.hermes`, so no symlink into system folders is needed.

## D14 · ACCEPTED (2026-12-31) · Scoring is rules in code; scout writes to the CRM; legacy qualify/dedupe retired from the orchestrator
- **Why:** explainable, free, repeatable ("every lead gets a score and an explanation"). The LLM is better used in Phase 3 research, which fills the gaps the score names.
- **How:** 9 factors, weights in `settings.yaml`. Unknown = neutral 0.5 + listed as a gap. Hard rules: do-not-contact → 0; recruiter/staffing → max 20.
- **Legacy:** `agents/qualify.py` and `agents/dedupe.py` stay in the repo (their tests still run) but the orchestrator no longer calls them. Downstream legacy agents (enrich → writer → sender) read SQLite statuses that are no longer produced; they're replaced in Phases 3–6. The SQLite file was empty, so no data migration was needed.
- **Limit:** keyword matching can miss phrasing ("we do everything on paper"). Phase 3 research adds evidence-based signals and re-scores.

## D15 · ACCEPTED (2026-12-31) · Orchestrator = a dedicated Hermes profile driven by a playbook and a deterministic planner
- **User:** "introduce an orchestrator agent ... so that every time I don't have to say the same thing, same prompt, same numbers"; "don't hardcode best 20".
- **How:** Hermes profile `daccotta` (persona + skills + MCP), installed as a Hermes profile distribution generated per machine (portable, D11). The owner's numbers and rules live in the `playbook` table, set in conversation and saved with the owner's words. `next_actions` (code) decides what's due; the agent runs safe steps, asks one plain question when a setting or permission is missing, and reports in plain language. Scheduled check-ins are a Hermes cron job in the profile (`set_check_in`).
- **Why a profile, not the default:** isolates persona, memory, sessions and Telegram bot; the owner's own Hermes stays general purpose.
- **Safety:** steps have autonomy settings (ask/auto); outreach is locked to ask; `owner_approved` only after a yes in the conversation.
- **Alternatives:** an orchestrator inside our Python (a second agent loop, duplicating Hermes); Hermes kanban multi-profile (heavier than needed now; possible later for parallel helpers).

## D16 · ACCEPTED (2026-12-31) · Reddit style research through browser-harness, not the Reddit API
- **User:** "you can just search reddit convo using browser harness and see".
- **How:** public threads, read at a human pace in the logged-in Chrome; extract patterns (openers, questions, rejections, spam markers) into the style guide. Keep at most short quoted examples with their URL; never copy comments wholesale or impersonate users. Stop on any login wall or challenge.

## D17 · ACCEPTED (2026-12-31) · LinkedIn, Wellfound and Discord discovery by browser-harness through Hermes
- **User:** "you've to open browser and do scraping using browser harness using hermes". Supersedes the read-only "data export first" part of D7 for discovery.
- **Guardrails (fixed):** the owner's own logged-in session only; human pace (randomised delays, daily page caps in settings); read-only (no automated connection requests, messages, likes or posts: those stay drafts for the owner); stop and mark NEEDS_HUMAN on CAPTCHA, checkpoint or rate-limit pages, never solve or evade them; no stealth plugins or fingerprint spoofing.
- **Risk accepted by the owner:** LinkedIn's terms prohibit automated scraping and can restrict accounts that do it; keeping volumes low reduces but doesn't remove that risk.

## D18 · ACCEPTED (2026-12-31) · Sender account and booking link
- Sending inbox: siddharthguptaatwork@gmail.com (already `SENDER_EMAIL`, account index 0). Deliverability risk from cold email on a personal Gmail noted in README; daily caps start low.
- Booking link: https://calendly.com/siddharthguptaatwork/30min (`company.calendly_url`).

## D19 · ACCEPTED (2026-12-31) · The team's Google Sheet is an input, read-only
- The team keeps leads by hand in a Google Sheet (link saved in the playbook as `lead_sheets`). The CRM pulls new rows from it via the signed-in Chrome (read-only HTML view; the reader script has no edit code), with the same mapping, dedupe and scoring as file imports. Legacy and empty tabs are skipped.
- The legacy pipeline's sheet *writer* is switched off (`sheet.allow_writes: false`) so nothing overwrites the team's tabs.
- The orchestrator asks before the first sync, then asks how often to re-sync (`sheet_sync_every_hours`); it syncs automatically only if `autonomy_import` is auto.

## D20 · ACCEPTED (2026-12-31) · Cold email style: a person writing, under 50 words
- **Owner:** under 50 words ("people don't have much time"); reads like a real person's chat reply, not marketing; builds trust as a person, not a brand: who I am, what I built, a link to the website and the booking link.
- **Before writing the email agent (Phase 6)**, study how others reach out, through browser-harness in the owner's logged-in sessions, read-only:
  - inbound marketing / cold emails in siddharthguptaatwork@gmail.com (other founders, platforms, product launches);
  - inbound LinkedIn messages;
  - public write-ups of cold-email practice.
  Output: `docs/research/outreach-patterns.md`: structures, openers, length, how credibility and links are used, what feels spammy. Only patterns and short paraphrases go in the repo (it's public): no sender names, addresses or full messages.
- **Enforced in code, not only in the prompt:** a validator rejects drafts over 50 words (signature excluded), with more than 2 links, with attachments, or with banned marketing phrases; every draft still needs the owner's yes on Telegram.

## D21 · ACCEPTED (2026-12-31) · Job-board searches: chosen by the system
- **Owner:** "you've to see this, as part of buildup". The scout's search terms are derived from the ICP and services in settings (roles that signal a need we can fill), reviewed with the owner through the orchestrator rather than hand-written now.

## D22 · ACCEPTED (2026-12-31) · Research is checked by code, not trusted
- The model must quote the page for every fact; code verifies the quote is on the cited page and drops it otherwise. Opportunities carry a basis (seen on site / hypothesis / depends on their numbers); guesses must come with a question to ask the prospect; impact is named drivers only, never invented values (Phase 4 sizes them with real numbers).
- Crawling is HTTP first (robots.txt respected, ~2 s between pages, ≤ 8 pages), the real browser only for JavaScript-only sites. Research uses the company's own site only for now; news and LinkedIn come with Phase 7.

## D23 · ACCEPTED (2026-12-31) · Proposals never carry invented numbers
- Week ranges are the only numbers the model gives. Prices come from the owner's `pricing` list (none yet: drafts say "price not set yet" and the orchestrator asks). Impact is plain arithmetic on numbers the owner or prospect supplied (`impact_numbers`), shown with its formula; no savings claim unless the owner also gives the share automated.
- The flow diagram is generated by code from the steps, so it always renders.

## D24 · ACCEPTED (2026-12-31) · One drafting path, checked by code, never sending
- All messages go through `draft_message`; the rules (D20) are code checks, with one model retry. A draft that still fails is `needs_edit`, never ready. Drafting never sends; Phase 6 sends only approved drafts.
- Signature = the person (name, LinkedIn) plus the website; the booking link only once someone engages; opt-out line on cold and follow-up.
- Style study reads the owner's own mail and LinkedIn read-only; personal details are removed before the model and only abstract patterns are stored, outside git. Gmail may mark the threads it reads as read.

## D25 · ACCEPTED (2026-12-31) · Email goes out only as approved drafts; legacy agents retired
- Two separate yeses: the owner approves each draft (his words stored), and permits each send run. Sending is dry until `sending.enabled: true`.
- Send-once beats retry: anything that might have gone out is `check_sent` and waits for the owner.
- The logo is a hosted PNG (email apps block SVG) at brand.daccotta.com/email-logo.png; images can be blocked by the recipient, so the text signature stands on its own.
- The legacy SQLite agents (inbox, closer, sender, followup, writer, research, enrich, dedupe) are removed from the scheduled round and refused by the CLI; their code stays until Phase 9 for reference.

## D26 · ACCEPTED (2027-01-01) · The sales agent only acts through the sales system
- First live chat test: the Hermes gateway still ran the old MCP server, `study_outreach` came back "unknown step", and the agent improvised with Hermes' own blank browser (Chrome for Testing, no login), tried a Gmail connector, and said "Patterns saved" though nothing was saved.
- Fix: the daccotta profile has Hermes' browser, terminal, file, code execution, computer use, connections, image and speech toolsets switched off on cli / api_server / cron / telegram (`hermes_bridge.lock_toolsets`, enforced by `daccotta setup`); the persona says a failed step is reported as failed, never worked around, and "done" only on a result that says so.
- Note: quitting the Hermes app doesn't restart its background gateway; after code changes run `hermes gateway restart`.

## D27 · ACCEPTED (2027-01-01) · Enrichment without a search engine
- The team sheet gave 611 companies, 596 without a website, so nothing could qualify. DuckDuckGo now answers automated searches with a bot check, which we don't get around.
- `enrich`: guess addresses from the name, accept only a homepage that names the company (one-word names: in the page title), isn't parked or for sale, and doesn't redirect to another name; names of 3 letters or fewer aren't guessed. Emails only on the company's own domain, generic inboxes preferred, jobs/legal/noreply skipped; saved as `public_on_site`. Re-score; nurture → qualified when it clears the bar. Live: 30 leads → 26 websites, 9 emails, 7 qualified, one weak match undone and the rule tightened.
- A search fallback through the owner's own Chrome can come later for names guessing can't find.

## D28 · ACCEPTED (2027-01-01) · Follow-ups are drafts; booked calls come from Calendly emails
- No reply after 3, 7, 14 days (settings) → a follow-up draft the owner approves like any email; never more than one open draft per lead. A week of silence after the last one closes the thread and nurtures the lead.
- Booked calls: Calendly's notification emails in the owner's Gmail, read-only. The invitee's email must match a contact; unknown bookers are listed, not created. Each notification is handled once.

## D29 · ACCEPTED (2027-01-01) · Discovery: searches agreed with the owner; Discord only by paste
- The system proposes searches; only the owner's agreed list (playbook `searches`) is run. Per-site daily page caps, human pauses, and a hard stop reported as "NEEDS YOU" on any login, checkpoint or CAPTCHA page (D17).
- Discord is never driven by a script (automating a personal account is a self-bot, against Discord's terms). The owner pastes messages; only asks whose quote is found in the paste become leads.

## D30 · ACCEPTED (2027-01-01) · Running on any Mac
- Nightly CRM backup via a per-user launchd agent; restore stays manual because it overwrites data. The Hermes gateway uses Hermes' own service installer. `daccotta doctor` is the one health check.
- The retired SQLite agents were deleted (a local copy was kept outside the repo during the change); the SQLite file remains only as the scout's seen-links cache.

