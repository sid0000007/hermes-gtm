# Setup runbook for Claude on the hosting Mac

You are setting up the Daccotta GTM pipeline on the always-on Mac that already runs Hermes
and Browser Harness. Work through the phases in order. Each phase ends with a check; don't
move on until it passes. When a step needs the user (a key, a login, a password, a choice),
stop and ask, saying exactly what you need and why.

## Ground rules
- **Never turn on sending.** `sending.enabled` stays `no` in the sheet's Config tab. Going live is the user's decision, after they have read the drafts.
- Never run `daccotta approve` without the user's explicit yes on the drafts shown.
- Never commit `.env`, `secrets/` or `data/`. Never paste keys into chat, logs or commits. Ask the user to put keys in `.env` themselves (they can use `! open -e .env`).
- Don't change the user's existing Hermes jobs. Read them, but don't edit or delete them unless the user says so.
- Don't touch any tab in the Google Sheet other than Leads, Outreach, Suppression, Runs and Config.
- If you fix code (a site's URL format, a Gmail or Sheets page detail), run `uv run pytest -q`, commit on a branch called `setup-fixes`, push it, and tell the user. Don't push to `main`.

## Phase 1: Get the code
1. `git clone https://github.com/sid0000007/hermes-gtm.git ~/hermes-gtm && cd ~/hermes-gtm`. If it's already cloned, `git pull`.
2. Check the tools are present: `uv --version` (else `brew install uv`), `browser-harness --version`, and Hermes (find its command: `which hermes`, `hermes --help`).
3. `uv sync --extra dev && uv run pytest -q`.

**Check:** all tests pass.

## Phase 2: Configuration
1. `cp .env.example .env && chmod 600 .env` (skip if `.env` exists). Ask the user to fill in:
   - `OPENROUTER_API_KEY`: from https://openrouter.ai/keys, with a few dollars of credit.
   - `SENDER_EMAIL`: the Gmail account Chrome is signed in to. Set `GMAIL_ACCOUNT_INDEX` if it isn't the first Google account in Chrome.
   - Optional: `HEALTHCHECK_URL` (healthchecks.io) and `ZEROBOUNCE_API_KEY`.
2. **Searches:** find the user's existing Hermes jobs that watch LinkedIn, Wellfound, Cutshort or other boards. Look in Hermes' cron or job list, its config folder (often `~/.hermes/`), and its skills. Copy their keywords, locations and boards into `searches:` in `config/settings.yaml`. Show the user the result and ask them to confirm before saving.
3. Ask the user for a Calendly link. If they have one, it goes in the Config tab later as `company.calendly_url`.

**Check:** the user has confirmed `.env` is filled in and the searches are right.

## Phase 3: Chrome sessions
Everything runs through the logged-in Chrome: the job boards, Gmail and the Google Sheet.
1. Ask the user to make sure Chrome on this Mac is signed in to:
   - the Google account that can **edit** the sheet https://docs.google.com/spreadsheets/d/1mr-7Neb5UkFBuzhdWmriUlA8WpgR9A8iZt4r0eKicr4
   - Gmail as `SENDER_EMAIL`
   - LinkedIn, Wellfound and Cutshort
2. `uv run daccotta doctor`. If Chrome shows "Allow remote debugging?", ask the user to click Allow, or run `browser-harness mac-approve`.

**Check:** doctor prints `[ok]` for OpenRouter, the sheet (with its tab list) and browser-harness.

## Phase 4: Sheet and a dry run
1. `uv run daccotta init-sheet`, then ask the user to confirm the five tabs look right.
2. Run each stage once and report what it did:
   ```
   uv run daccotta run scout
   uv run daccotta run qualify
   uv run daccotta run enrich
   uv run daccotta run research
   uv run daccotta run writer
   uv run daccotta drafts
   uv run daccotta report
   ```
3. If the scout finds no job links on a board, open that board's search URL in Chrome (`daccotta/scrapers/platforms.py` builds it), see what the job links look like now, and fix the URL builder or the link pattern. Then run tests, commit to `setup-fixes`, and rerun.
4. Show the user 3 drafts and the AI spend from the report.

**Check:** the Leads tab in the sheet shows rows, there are drafts, and the spend is in cents.

## Phase 5: Test email (only with the user's go-ahead)
Ask the user for an email address they own to test with. Then:
1. Add a test lead to SQLite and send one email to that address. Ask the user before running each step.
   ```
   uv run python - <<'PY'
   from daccotta.db import DB
   DB().insert_lead({"lead_id":"LTEST1","status":"DRAFTED","company":"Test","contact_name":"Me",
     "contact_email":"<their address>","email_subject":"daccotta pipeline test",
     "email_body":"Test from the pipeline. Reply to this to test reply detection.","approve":"yes"}, "test")
   PY
   ```
2. Temporarily set `sending.enabled` to `yes` **only** in the Config tab, and run `uv run daccotta run sender` inside the send window (10:00–17:00 IST on weekdays). Then set it straight back to `no`.
3. Confirm the email arrived and is in Gmail's Sent folder. Have the user reply, then set sending to `yes`, run `uv run daccotta run inbox`, set it back to `no`, and check the test lead moved to INTERESTED or NOT_NOW.
4. Mark the test lead `LOST` in `human_status`.

**Check:** a send, its confirmation in Sent, and reply detection all worked. If any step failed, the error code names the step (`wrong_account`, `no_send_button`, `thread_not_found`, ...). Fix the page details at the top of `daccotta/mail.py`.

## Phase 6: Keep the Mac awake and Hermes running
1. `zsh deploy/setup_mac.sh`. It needs the user's password for `pmset`. When it asks who schedules the orchestrator, choose **hermes**. When it asks for the command that starts Hermes, use the one found in Phase 1, for example `hermes gateway`. Skip that question if Hermes is already kept alive some other way; check `launchctl list | grep -i hermes` first.
2. Ask the user to:
   - turn on automatic login for this user. This needs FileVault off: explain the trade-off and let them decide.
   - turn off automatic macOS update installs
   - keep Chrome open

**Check:** `pmset -g` shows `sleep 0`, and Hermes is running and restarts if it's killed (test with `launchctl kickstart -k gui/$(id -u)/com.daccotta.hermes` if the plist was installed).

## Phase 7: Schedule in Hermes
1. Install the skill: copy `deploy/hermes/daccotta-gtm/` into Hermes' skills folder (find it from Hermes' config, often `~/.hermes/skills/`), and replace `REPO_PATH` in `SKILL.md` with the absolute repo path.
2. Create the schedules in `deploy/hermes/jobs.md`, using Hermes' own scheduling command or chat:
   - orchestrator round every 30 minutes, which only messages the user on errors
   - morning report on weekdays at 09:30
   - approval reminder on weekdays at 11:00
   - weekly report on Mondays at 09:00
3. Use the cheap OpenRouter model for these Hermes jobs too, if Hermes lets you choose the model per job.
4. Make sure the launchd fallback scheduler `com.daccotta.orchestrator` is **not** also loaded: `launchctl list | grep daccotta`.

**Check:** wait for one scheduled round (or trigger it). Then confirm a new entry in the sheet's Runs tab, `data/orchestrator.log` or Hermes' job log shows the round, and the user gets the morning report message in Hermes chat.

## Phase 8: Hand back to the user
Tell the user, in plain words:
- what's scheduled and when, and where to watch (the sheet's Leads, Runs and Config tabs, and Hermes chat)
- that sending is still **off** and how to go live: read a week of drafts, set `company.calendly_url`, set `limits.daily_emails` to 10–15, then set `sending.enabled` to `yes` in the Config tab
- how to pause everything: set `paused` to `yes` in the Config tab, or tell Hermes "pause"
- anything you couldn't finish, and any fixes pushed to `setup-fixes`
