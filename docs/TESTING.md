# Testing

Run: `uv run --extra dev pytest -q` (CRM tests use `TEST_DATABASE_URL`, default local `daccotta_test`, and skip without Postgres).
MCP over real stdio: `uv run python scripts/mcp_smoke.py postgresql+psycopg://<you>@127.0.0.1:5432/daccotta_test`

## Phase 1 cases (tests/test_crm.py)
| Case | Expected | Actual (2026-12-31) |
|---|---|---|
| Stage machine: allowed, refused, forced, terminal | new→qualified ok; new→won refused; forced ok; won has no next | pass |
| Domain normalization (URL, bare, email, webmail, junk) | acme.ai / None for webmail and junk | pass |
| Name key, seniority, LinkedIn URL normalization | variants merge; founder/vp/ic; canonical URL | pass |
| Company dedupe by domain, LinkedIn, name; no overwrite of known fields | 2 companies from 5 inputs | pass |
| One lead per company; repeat sighting adds a source once; contact dedupe by email | 1 lead, 2 sources | pass |
| Stage changes audited; illegal move refused; lost clears next action | audit = [qualified, lost] | pass |
| Search by text, score filter, ordering; pipeline counts | as expected | pass |
| Suppression by email and @domain | blocked | pass |
| Jobs: done step never re-runs; 3 failures → needs_human; reset works | 1 call; NeedsHuman raised | pass |
| API: auth, create, dedupe on create, get, stage 409, notes, pipeline, delete | as expected | pass |
| MCP tools: listed, create/dedupe, search, stage errors, notes, report | as expected | pass |
| Migration up → down → up on test DB | clean | pass |

## Phase 2 cases (tests/test_intake.py, tests/test_pipeline.py)
| Case | Expected | Actual (2026-12-31) |
|---|---|---|
| Header mapping for two different column naming styles; bare "Name" rule | correct field per column; unknown column left unmapped | pass |
| Size parsing (ranges, words, "10,000+", single number, empty) | band + headcount | pass |
| Messy CSV (7 rows: 1 duplicate, 1 unusable) + XLSX (3 rows: 2 already known) | 6 companies, 6 leads, Acme keeps 3 sources and 2 contacts, Neha not duplicated, 1 skip with reason | pass |
| Scoring: founder + funded + target industry + stated needs | qualified, ≥ 75, service "AI Agents & LLM Apps", breakdown sums to score | pass (86) |
| Scoring: enterprise bank analyst / staffing agency / empty record | nurture < 45 / ≤ 20 "recruiter or staffing agency" / below a real salon owner | pass |
| Re-import same file | 0 new leads, 5 known | pass |
| Mapping override errors (unknown column, unknown field) and unmapping | ValueError / column moves to unmapped | pass |
| Suppressed domain | score 0, nurture, do_not_contact set | pass |
| Scout posting twice | 1 lead source, 1 hiring signal, 1 evidence; activity and outsourcing factors = 1.0 | pass |
| Legacy scout test on the CRM | real link imported, invented link dropped, seen posting not re-imported | pass |
| CLI import / preview / score / top | counts and ranked list | pass |
| MCP import_preview / import_leads / top_leads / score_leads | as expected; missing file → error dict | pass |
| No test touches the real DB | real `daccotta` has 0 leads after the suite | pass |

## Orchestrator cases (tests/test_orchestrator.py)
| Case | Expected | Actual (2026-12-31) |
|---|---|---|
| Playbook starts empty; validation; outreach locked | no defaults; errors for unknown/locked/out of range | pass |
| Standing instructions add (no duplicates), remove; owner's words in audit | as expected | pass |
| Planner: empty → ask for leads + goal; import → run score; qualified → ask research_per_run; set → research blocked (phase 3); weekly shortfall → more leads | as expected | pass |
| Status: weekly progress vs targets, step availability | as expected | pass |
| Steps: import refuses without OK, runs with OK or autonomy auto; unknown and unbuilt steps refuse | as expected | pass |
| Shortlist size from the playbook, never a constant | needs_input until set | pass |
| Scoring follows playbook min_score and exclusions | Acme 86 → nurture at min 90; excluded → 0 | pass |
| CLI `top` asks for a number until the playbook has one | exit 2, then 2 rows | pass |
| MCP orchestrator tools | as expected | pass |
| Profile distribution generated for this machine; check-in job replace/remove only touches our job | as expected | pass |

## Sheet sync cases (tests/test_sheet_import.py)
| Case | Expectation |
|---|---|
| reader script | contains no typing, clicking or pasting; bad links rejected |
| preview / import | lead tabs only (legacy + empty skipped), blank rows ignored, duplicates merged, re-sync adds nothing |
| step + planner | uses playbook links, needs the owner's OK, asks the re-sync interval only after a first sync |
| legacy writer | refuses to write while `sheet.allow_writes` is false |

## Phase 3 cases (tests/test_research.py, tests/test_hermes_context.py)
| Case | Expectation |
|---|---|
| link picking | same site only, keyword pages, no files or social links |
| tech signals | from loaded scripts / generator tag / contact links, never from text that mentions a product |
| validator | invented quote dropped; whitespace and curly quotes tolerated; unsupported observation → hypothesis; guess without a question dropped |
| end to end (fake web + fake model) | robots.txt respected; evidence, signals, report, 3 opportunities saved; stage back to qualified; re-scored; report.md has labels; second run = v2 without duplicate evidence |
| failure | site down → error, stage restored; no website → skipped |
| step | needs research_per_run and the owner's OK; best-scored first; same lead same day is a cached job |
| Hermes scanner | persona and every skill pass Hermes' own prompt-injection scanner |

## Phase 4 cases (tests/test_proposal.py)
| Case | Expectation |
|---|---|
| sanitize | "35%", "$4,000", "3x", "10 hours per week" removed; hypothesis problem labelled; week min/max ordered |
| diagram | Mermaid built by code, unsafe characters stripped, empty when no steps |
| impact | nothing without numbers; time-spent arithmetic and optional share from given numbers only |
| end to end | prompt carries opportunity + basis; price "not set" then the owner's range; numbers appear in v2; stage → proposal_prepared |
| guards | no research → skipped; price text without numbers rejected; skip not cached |
| step + planner | asks permission and prices; not proposed again once drafted |

## Phase 5 cases (tests/test_conversation.py)
| Case | Expectation |
|---|---|
| checks | good 50-word email passes; too long, banned phrase, "!", invented number, link in body, bullets, no question, several questions, blocked case-study claim, repeat of an earlier message are all caught |
| signature | name + LinkedIn + website; opt-out on cold; Calendly only on meeting/reply kinds; max 2 links |
| draft | bad first draft → retry with the problems listed → passes; context includes site facts and the idea; saved pending; stage → outreach_pending_approval |
| failures | still failing → needs_edit, stage unchanged; suppressed contact → skipped |
| feedback | rating 4–5 becomes a voice example in the next prompt; invalid rating rejected |
| step | needs the owner's OK; returns "Nothing was sent" |
| study | redaction removes emails, phones, links, handles, usernames before the model and from saved patterns; collectors contain no typing, clicking, posting or CAPTCHA solving |

## Phase 6 cases (tests/test_email.py)
| Case | Expectation |
|---|---|
| HTML | logo image, LinkedIn + site links (2), opt-out line |
| approval | needs the owner's words; only pending drafts; not twice |
| guards | dry run when switched off; weekend / outside hours wait; daily cap |
| send | one email with logo; opening words passed for the in-compose check; draft sent, lead contacted, conversation + thread id + message stored; never sent twice, even if re-approved |
| failures | before Send → back to approved; unclear → check_sent and never retried; suppressed at send time → cancelled |
| replies | interested → interested + reply drafted; unsubscribe → suppressed + lost; "no thanks" → lost, no draft; out of office → no change; quoted text stripped; stored once |
| bounce | suppressed, contact invalid, lead to nurture |

## Phase 7 cases (tests/test_discovery.py)
| Case | Expected |
|---|---|
| Login / checkpoint / "verify you are human" page | treated as a stop page |
| Scout meets a LinkedIn security check | remaining LinkedIn searches skipped this run, "NEEDS YOU" note; other sites continue |
| Searches | come from the playbook; unknown platform rejected |
| LinkedIn About redirect link | unwrapped to the real website, saved |
| Discord paste with an invented quote | that ask skipped; real asks become leads with a hiring signal |

## Phase 8 cases (tests/test_followup.py)
| Case | Expected |
|---|---|
| 2 days since the email | nothing; 3 days → follow-up due |
| Follow-up draft already waiting | no second draft |
| Cold + 3 follow-ups, 8 days silent | thread no_reply, lead nurture |
| Calendly booking for a known contact | lead → discovery_meeting, next action has the time; handled once |
| Booking from someone not in the CRM | listed, nothing created |
| Booking before any email | stage forced and audited |

## Regression
| Date | Total | Result |
|---|---|---|
| 2026-12-31 | 33 | all pass (17 legacy pipeline + 16 CRM) |
| 2026-12-31 | 46 | all pass (17 legacy + 16 CRM + 13 intake) |
| 2026-12-31 | 57 | all pass (+ 11 orchestrator) |
| 2026-12-31 | 67 | all pass (+ 6 sheet sync, + 4 Hermes scanner) |
| 2026-12-31 | 74 | all pass (+ 7 research) |
| 2026-12-31 | 82 | all pass (+ 8 proposal) |
| 2026-12-31 | 103 | all pass (+ 21 conversation, + 1 Hermes scanner for the new skill) |
| 2026-12-31 | 114 | all pass (+ 11 email, + 1 Hermes scanner) |
