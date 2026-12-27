---
name: daccotta-gtm
description: Run and control Daccotta's outbound lead pipeline (scrape job boards, qualify, enrich, draft, send, follow up). Use when asked about leads, drafts, approvals, pipeline status, pausing outreach, or today's GTM report.
---

# Daccotta GTM pipeline

The pipeline lives at `REPO_PATH` (replace with the repo's absolute path on this Mac).
Always run commands from there with `uv run daccotta ...`. Never edit the code or `.env`
from chat. Print command output as-is; don't summarize away numbers.

| When the user says | Run |
|---|---|
| status / how's the pipeline / report | `uv run daccotta report` |
| weekly report | `uv run daccotta report --days 7` |
| show drafts / what's waiting | `uv run daccotta drafts` |
| approve all drafts | `uv run daccotta approve all` (confirm with the user first) |
| approve 3f2a…, 9b1c… | `uv run daccotta approve 3f2a… 9b1c…` |
| pause / stop outreach | `uv run daccotta pause` |
| resume | `uv run daccotta resume` |
| run a round now | `uv run daccotta orchestrate` |
| scrape now | `uv run daccotta run scout` |
| health check | `uv run daccotta doctor` |

Rules:
- Approving sends real email once `sending.enabled` is on. Always show the drafts and get an explicit "yes" before running `approve`.
- Don't turn on sending or change limits from chat. Those live in the Google Sheet's Config tab.
- If a command fails, show the last lines of the error and suggest `uv run daccotta doctor`.
