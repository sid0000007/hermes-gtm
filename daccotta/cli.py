"""Command line. Hermes chat and schedules call these commands.

  daccotta doctor                  check keys, sheet, Gmail, Browser Harness
  daccotta init-sheet              create the pipeline tabs in the Google Sheet
  daccotta orchestrate             one orchestrator round (schedule every 30 min)
  daccotta run <agent> [--batch N] run one agent now (scout, qualify, writer, ...)
  daccotta report [--days N]       funnel + spend summary (schedule daily)
  daccotta drafts                  list drafts waiting for approval
  daccotta approve <id ...|all>    approve drafts (same as typing yes in the sheet)
  daccotta pause | resume          kill switch (writes `paused` in the Config tab)
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys

from .config import env, secret_path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="daccotta", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    sub.add_parser("init-sheet")
    o = sub.add_parser("orchestrate")
    o.add_argument("--no-sheet", action="store_true", help="run against SQLite only")
    o.add_argument("--only", default="", help="comma-separated agents to run")
    r = sub.add_parser("run")
    r.add_argument("agent")
    r.add_argument("--batch", type=int, default=0)
    r.add_argument("--no-sheet", action="store_true")
    r.add_argument("--dry-run", action="store_true", help="never send email, whatever the config says")
    rep = sub.add_parser("report")
    rep.add_argument("--days", type=int, default=1)
    rep.add_argument("--no-sheet", action="store_true")
    d = sub.add_parser("drafts")
    d.add_argument("--no-sheet", action="store_true")
    a = sub.add_parser("approve")
    a.add_argument("ids", nargs="+", help="lead ids, or 'all'")
    sub.add_parser("pause")
    sub.add_parser("resume")
    args = p.parse_args(argv)

    if args.cmd == "doctor":
        return doctor()
    if args.cmd == "init-sheet":
        from .sheets import Sheet

        Sheet().init()
        print("Sheet ready: tabs Leads, Outreach, Suppression, Runs, Config")
        return 0
    if args.cmd in ("pause", "resume"):
        from .sheets import Sheet

        Sheet().set_config("paused", "yes" if args.cmd == "pause" else "no")
        print("Paused: the next rounds will do nothing." if args.cmd == "pause" else "Resumed.")
        return 0

    from .orchestrator import AGENTS, Locked, load_context, run_round

    if args.cmd == "orchestrate":
        try:
            run_round(use_sheet=not args.no_sheet, only=[x for x in args.only.split(",") if x] or None)
        except Locked as e:
            print(f"skipped: {e}")
        return 0

    if args.cmd == "run":
        if args.agent not in AGENTS and args.agent != "dedupe":
            print(f"unknown agent {args.agent!r}; choose from {', '.join(AGENTS)}")
            return 2
        ctx, sheet, _ = load_context(use_sheet=not args.no_sheet, dry_run=True if args.dry_run else None)
        if sheet:
            sheet.pull_human_edits(ctx.db)
        res = AGENTS[args.agent].run(ctx, args.batch or int(ctx.settings.get("pipeline.batch_size", 10)))
        ctx.db.log_run(args.agent, res.processed, res.ok, res.failed, "; ".join(res.notes))
        if args.agent == "scout" and res.ok:
            print("dedupe", AGENTS["dedupe"].run(ctx, 500))
        if sheet:
            sheet.push(ctx.db)
        print(args.agent, res)
        return 0 if not res.failed else 1

    if args.cmd == "report":
        from .agents.report import summary

        ctx, _, _ = load_context(use_sheet=not args.no_sheet)
        print(summary(ctx, args.days))
        return 0

    if args.cmd == "drafts":
        ctx, sheet, _ = load_context(use_sheet=not args.no_sheet)
        if sheet:
            sheet.pull_human_edits(ctx.db)
        from .db import DRAFTED, REPLY_DRAFTED

        for status in (DRAFTED, REPLY_DRAFTED):
            for l in ctx.db.leads_with_status(status):
                mark = "APPROVED" if (l.get("approve") or "").lower().startswith("y") else "waiting"
                print(f"[{l['lead_id']}] {status} {mark} | {l['company']} -> {l['contact_name']} <{l['contact_email']}> "
                      f"({l['email_confidence']})\n  Subject: {l['email_subject']}\n  "
                      + l["email_body"].replace("\n", "\n  ") + "\n")
        return 0

    if args.cmd == "approve":
        ctx, sheet, _ = load_context(use_sheet=True)
        sheet.pull_human_edits(ctx.db)
        from .db import DRAFTED, REPLY_DRAFTED

        pending = ctx.db.leads_with_status(DRAFTED) + ctx.db.leads_with_status(REPLY_DRAFTED)
        chosen = pending if args.ids == ["all"] else [l for l in pending if l["lead_id"] in set(args.ids)]
        for l in chosen:
            ctx.db.update_lead(l["lead_id"], approve="yes")
        sheet.push(ctx.db)
        print(f"approved {len(chosen)} drafts")
        return 0
    return 1


def doctor() -> int:
    ok = True

    def check(label: str, passed: bool, hint: str = "") -> None:
        nonlocal ok
        ok &= passed
        print(f"[{'ok' if passed else '!!'}] {label}" + (f" - {hint}" if hint and not passed else ""))

    import requests

    key = env("OPENROUTER_API_KEY")
    check("OPENROUTER_API_KEY set", bool(key), "add it to .env")
    if key:
        try:
            r = requests.get("https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"}, timeout=15)
            check("OpenRouter key accepted", r.ok, f"HTTP {r.status_code}")
            if r.ok:
                print("     ", json.dumps(r.json().get("data", {}))[:300])
        except requests.RequestException as e:
            check("OpenRouter reachable", False, str(e))

    sa = secret_path("GOOGLE_SERVICE_ACCOUNT_FILE")
    check("Google service-account file", bool(sa and sa.exists()), "see README 'Google Sheet access'")
    if sa and sa.exists():
        try:
            from .sheets import Sheet

            s = Sheet()
            check(f"Sheet opens: {s.book.title!r}", True)
            print("      service account:", json.loads(sa.read_text()).get("client_email"))
        except Exception as e:  # noqa: BLE001
            check("Sheet opens", False, f"{type(e).__name__}: {e} (share the sheet with the service account email)")

    check("SENDER_EMAIL set", bool(env("SENDER_EMAIL")), "the Gmail account Chrome is signed in to")
    print("      Gmail is used through Chrome: keep Chrome signed in to that account on this Mac.")

    bh = shutil.which("browser-harness") or str(__import__("pathlib").Path.home() / ".local/bin/browser-harness")
    try:
        out = subprocess.run([bh, "--doctor"], capture_output=True, text=True, timeout=60)
        check("browser-harness doctor", out.returncode == 0, (out.stdout + out.stderr)[-300:])
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        check("browser-harness installed", False, str(e))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
