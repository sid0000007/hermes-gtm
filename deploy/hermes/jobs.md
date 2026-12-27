# Hermes schedules

Install the skill first: copy `deploy/hermes/daccotta-gtm/` into Hermes' skills folder on the
hosting Mac (usually `~/.hermes/skills/`), and replace `REPO_PATH` in its SKILL.md.

Then create these scheduled jobs in Hermes chat (or with Hermes' cron command; check
`hermes --help` for the exact syntax on that version). The pipeline itself uses no AI to
decide what to run, so these jobs only need to run a command and pass on its output.

| Job | Schedule | What to tell Hermes |
|---|---|---|
| Orchestrator round | every 30 minutes | "Run `cd REPO_PATH && uv run daccotta orchestrate`. Only message me if the output contains `failed=` with a number above 0 or the word `Error`." |
| Morning report | weekdays 09:30 | "Run `cd REPO_PATH && uv run daccotta report` and send me the output exactly." |
| Approval reminder | weekdays 11:00 | "Run `cd REPO_PATH && uv run daccotta drafts`. If any are `waiting`, send me the list and ask which to approve." |
| Weekly report | Mondays 09:00 | "Run `cd REPO_PATH && uv run daccotta report --days 7` and send me the output exactly." |

Keep the AI model Hermes itself uses for these jobs cheap too (the same OpenRouter
DeepSeek Flash model works). Each job is one short command, so it costs fractions of a cent.

If you'd rather not have Hermes run the 30-minute round, use launchd instead
(`deploy/setup_mac.sh` offers it) and keep only the report and reminder jobs in Hermes.
