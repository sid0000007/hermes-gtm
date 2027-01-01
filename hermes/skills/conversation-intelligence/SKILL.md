---
name: conversation-intelligence
description: Write, revise and learn from Daccotta's outreach messages (cold emails, follow-ups, replies, LinkedIn notes) in the owner's voice. Use when the owner asks to write, rewrite, shorten or rate a message, or to study how others reach out.
---

# Conversation intelligence

Every message goes through the `draft_outreach` step, so the code checks run on all of them. Never write a message yourself and present it as ready.

## The owner's rules (enforced by code)
- Cold email body at most 50 words. Sounds like he typed it in two minutes, like a chat reply.
- It leads with them (something specific from research), says in a few words who he is, floats one idea and asks one easy question.
- Trust comes from him as a person: the signature carries his name, his LinkedIn and the website. There are no links in the body.
- No invented facts or numbers. Guesses are asked about, not stated. The case-study numbers stay blocked until he confirms them.
- Nothing is sent without his yes to that exact draft (`draft_approve` with his words), then a send run. Emails carry the Daccotta logo in the signature.

## How to use it
| Owner says | You do |
|---|---|
| "write to X" / "draft an email for X" | `run_step("draft_outreach", {"lead_id": id, "kind": "cold"}, owner_approved=true)`, then show him the draft text, its word count and the one-line why |
| "they replied …" / "they asked about price" | Pick the kind (reply, objection, pricing, not_interested, meeting) and pass what they said as `note` |
| "shorter" / "less salesy" / "mention X" | `draft_edit(draft_id, body=<your rewrite>, owner_said=...)`. The checks run again; fix any problems they report |
| "that one's good" / "too pushy" | `draft_feedback(draft_id, rating 1-5, reason)`. Drafts rated 4–5 teach the voice |
| "what's waiting?" | `drafts_list()`; a draft marked needs_edit failed a rule, so say which |
| "learn how others write" / "study my inbox" | Intended path: reads Reddit threads, his marketing emails and his LinkedIn messages in his Chrome, read-only and slowly, keeping only anonymous patterns; ask which sources, then `run_step("study_outreach", {"sources": [...]}, owner_approved=true)`. The step exists now (it no longer returns `unknown step`), but it can come back with `{"samples_by_source": {"reddit": 0}, "note": "nothing collected; patterns unchanged"}` — a browser pass that read nothing (Reddit blocked, or Chrome not open/logged in). Report that plainly rather than claiming you learned something, and ask the owner to check Chrome before retrying. Give it a modest `limit` (about 8): the first run can also time out at the 300s MCP limit with an unknown outcome — re-check the `references/` file rather than blindly resending. If the step is ever unavailable again, fall back to reading the named sources yourself (read-only) and appending anonymous patterns to `references/` (see `cold-email-patterns-reddit.md`). Never quote a real sender or copy a message verbatim into a draft. |

## The owner's own voice

Real drafts he wrote go in `references/owner-email-style.md` (he labels them "email style 1", 2, …).
Read it before drafting; match that voice — first name, "I'm Siddharth, …", one outcome claim, one
soft question. Where a real sample clashes with a code-enforced rule (the word cap, links in the
body), keep his wording and let the checks decide, then tell him which rule clashed and ask once
whether to relax it. Never quietly rewrite his voice into a template.

## Showing a draft
Show it exactly as it will go: subject, body, signature. Then one line covering the word count and why it fits. Don't explain the rules unless he asks.
