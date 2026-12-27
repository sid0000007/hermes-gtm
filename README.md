# Daccotta GTM pipeline

Finds companies posting jobs or gigs that Daccotta can deliver (LinkedIn, Wellfound, Cutshort, any board),
qualifies them, finds the decision maker, writes a specific email, sends it after a human approves,
follows up, reads replies, and drafts the reply that books the $0 consultation.

The Google Sheet is the team's view. A deterministic orchestrator (no AI) runs the agents every
30 minutes. Only the agents' reading and writing steps call an AI model, by default DeepSeek V4.1 Flash
through OpenRouter, routed to the cheapest provider that doesn't retain data.

```
 Hermes schedule (every 30 min)  ─►  daccotta orchestrate  ─►  one round, then exit
                                         │
   Sheet ◄── push ── SQLite (data/) ◄────┤  pulls team edits + Config first
                                         ▼
 inbox ► closer ► sender ► followup ► writer ► research ► enrich ► qualify ► dedupe ► scout
 (nearest to revenue first; each agent takes a small batch of rows with one status)
```

| Agent | Reads status | Writes status | AI? |
|---|---|---|---|
| scout | searches in `config/settings.yaml` | raw postings | 1 call per search page |
| dedupe | raw postings | `NEW` | no |
| qualify | `NEW` | `QUALIFIED` / `REJECTED` | yes |
| enrich | `QUALIFIED` | `ENRICHED` / `NO_CONTACT` | yes |
| research | `ENRICHED` | `RESEARCHED` | yes |
| writer | `RESEARCHED` | `DRAFTED` | yes |
| sender | `DRAFTED` + approve=yes, `REPLY_DRAFTED` + approve=yes | `SENT`, `MEETING_PROPOSED` | no |
| followup | `SENT`, when `next_action_at` passes | `SENT` (+1 follow-up) / `EXHAUSTED` | yes |
| inbox | `SENT`, `MEETING_PROPOSED` | `INTERESTED` / `NOT_NOW` / `NOT_INTERESTED` / `BOUNCED` | yes |
| closer | `INTERESTED` | `REPLY_DRAFTED` | yes |
| report | everything | (prints a summary) | no |

A row that fails 3 times goes to `NEEDS_HUMAN`, with the error in the `error` column.

## How the team uses the sheet

- **Leads tab:** one row per company. The team edits only three columns, and the pipeline reads them every round:
  - `approve`: type `yes` to let the sender email this draft. It's cleared after each send, so a closer reply needs a fresh `yes`.
  - `human_status`: `WON`, `LOST`, `DO_NOT_CONTACT`, or `RETRY` (sends a `NEEDS_HUMAN` row back to the stage that failed).
  - `notes`: free text.
  
  Edits to any other column are overwritten by the next round. To change a draft, edit it and approve it in the same round, or ask for the editing feature (see Next steps).
- **Config tab:** a kill switch (`paused`), `sending.enabled`, daily caps, the AI budget, batch size, minimum score and the Calendly link.
- **Outreach, Suppression, Runs tabs:** read-only logs.

## Setup (once per machine)

```bash
brew install uv            # if missing
git clone <repo> && cd daccotta-gtm
uv sync
cp .env.example .env && chmod 600 .env
```

### 1. OpenRouter
Create a key at https://openrouter.ai/keys, add a few dollars of credit, and put the key in `.env` as `OPENROUTER_API_KEY`.
In OpenRouter's privacy settings, also turn off providers that train on your data. The code asks for `data_collection: deny` on every call too.

### 2. Google Sheet (through Chrome, no service account)
The sheet is read and written through your logged-in Chrome, using Browser Harness. Nothing to set up in Google Cloud.
- In Chrome on the hosting Mac, sign in to a Google account that can **edit** the sheet. `GOOGLE_SHEET_ID` is already in `.env.example`.
- `uv run daccotta init-sheet` adds any missing tabs (Leads, Outreach, Suppression, Runs, Config) by clicking "Add Sheet", and fills in headers only on tabs that are empty. Other tabs are never touched.
- **Reading:** inside the sheet's tab, the agent fetches the sheet's HTML view using your signed-in session and parses every tab in one request. If that view isn't available, it falls back to Google's CSV endpoint.
- **Writing:** for each pipeline tab it selects the tab, clears it, pastes the table at A1, then reads the sheet back to confirm the paste. If Sheets ignores the first paste, it retries with a real clipboard paste (Cmd+V), which replaces whatever is on that Mac's clipboard.
- A tab whose A1 isn't the expected header is never overwritten.
- Scraped text that starts with `=`, `+`, `-` or `@` gets a leading space, so it can't run as a formula.
- The team columns (`approve`, `human_status`, `notes`) are merged by comparing with the value last seen in the sheet. A stale `yes` can't approve a later draft, and an edit typed during a round isn't lost.

### 3. Gmail (through Chrome, no API)
The sender, follow-up and inbox agents use Gmail through your logged-in Chrome, using Browser Harness, the same way the scout reads job boards.
- Sign in to the sending account in Chrome on the hosting Mac and keep it signed in.
- Set `SENDER_EMAIL` in `.env` to that account. If it isn't the first Google account in Chrome, set `GMAIL_ACCOUNT_INDEX` (the `N` in `mail.google.com/mail/u/N/`).
- Before every action the agent checks the Gmail tab is signed in as `SENDER_EMAIL`, and refuses to send otherwise.
- **Sending:** opens a pre-filled compose window, clicks Send, waits for "Message sent", then confirms the email is in Sent.
- **Follow-ups and closer replies:** finds the earlier email in Sent (by recipient and subject), clicks Reply, types the text and sends.
- **Replies and bounces:** a Gmail search per lead (`from:<lead> after:<first email>`, and `from:mailer-daemon` for bounces).
- If a send can't be confirmed, the lead goes to `NEEDS_HUMAN` and is never retried automatically, so nobody gets an email twice. Check Gmail's Sent folder, then set `human_status` to `RETRY` if it really didn't go out.
- Gmail's page layout changes occasionally. All the page details the agents rely on are at the top of `daccotta/mail.py`.

> Sending cold email from your main personal Gmail risks getting it flagged or suspended. A Workspace inbox on a separate domain, warmed up for about 2 weeks, is safer. To switch, sign that account in to Chrome and change `SENDER_EMAIL`.

### 4. Searches
Put the platform filters from your current Hermes jobs into `searches:` in `config/settings.yaml`. LinkedIn, Wellfound and Cutshort have URL builders. Any other board can be added with a full `url:` and a `job_link:` regex.
Keep Chrome open and logged in on that Mac: the scout reads pages through Browser Harness, using your real browser session.

### 5. Check everything
```bash
uv run daccotta doctor
```

## First runs (dry run, nothing is emailed)

```bash
uv run daccotta run scout             # scrape, then dedupe
uv run daccotta run qualify
uv run daccotta run enrich
uv run daccotta run research
uv run daccotta run writer
uv run daccotta drafts                # read what it wrote
uv run daccotta report
```
With `sending.enabled: false` (the default), approved drafts are logged to the Outreach tab and not sent.
Read a week of drafts before going live.

## Going live checklist
- [ ] A Calendly link is set (`company.calendly_url` in the Config tab)
- [ ] The site's placeholder stats ("0+"), the "Sample" labels and the draft quotes are fixed: prospects will click through
- [ ] The sending inbox is warmed up; `limits.daily_emails` starts at 10–15 and is raised slowly
- [ ] Optional: a `ZEROBOUNCE_API_KEY` to check guessed emails before sending
- [ ] Set `sending.enabled` to `yes` in the Config tab

## Always-on Mac

```bash
zsh deploy/setup_mac.sh
```
This installs dependencies, sets the power settings (never sleep, restart after a power cut), and optionally installs launchd services:
`com.daccotta.hermes` keeps Hermes running, and `com.daccotta.orchestrator` is a fallback 30-minute scheduler.
Then:
- Copy `deploy/hermes/daccotta-gtm/` into Hermes' skills folder and create the schedules in `deploy/hermes/jobs.md`.
- Turn on automatic login for the user: Browser Harness needs a logged-in desktop session. This needs FileVault off. Chrome must stay signed in to Google, since the sheet, Gmail and the job boards all run through it.
- Turn off automatic macOS update installs, and use a wired connection.
- Optionally add a `HEALTHCHECK_URL` from healthchecks.io (free) so you get alerted when rounds stop.

Update: `git pull && uv sync && uv run daccotta doctor`.

## Cost controls
- `limits.daily_llm_budget_usd` (default $1) is a hard stop. Every call's cost is recorded in SQLite (`llm_usage`), and agents stop for the day when it's spent.
- `models.provider.max_price` refuses providers that charge more than the cap.
- To try another model for one agent, set `models.overrides` in `settings.yaml`, e.g. `writer: anthropic/claude-haiku-5.5`.
- Scraping is a fixed browser script: one AI call per search page, never AI-driven browsing.

## Development
```bash
uv sync --extra dev && uv run pytest -q
```
Offline tests cover deduplication, URL handling, Config overrides, the send window, approval gating, dry-run behaviour and retries going to `NEEDS_HUMAN`.

## Next steps
- LinkedIn connection notes are drafted (`linkedin_note`) but not sent automatically. Sending them through Browser Harness is possible, but LinkedIn restricts automated accounts, so keep that manual.
- Let the team edit a draft in the sheet and have the pipeline keep the edit (today only `approve`, `human_status` and `notes` are read back).
