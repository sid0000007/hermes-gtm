"""Command line. Hermes chat and schedules call these commands.

  daccotta doctor                  health check: database, AI key, browser, gateway, backups
  daccotta backup                  back up the CRM now (kept: last 14)
  daccotta services install        nightly backup at 03:15 (launchd)
  daccotta init-sheet              create the pipeline tabs in the Google Sheet
  daccotta orchestrate             one orchestrator round (schedule every 30 min)
  daccotta run <agent> [--batch N] run one agent now (scout, qualify, writer, ...)
  daccotta report [--days N]       funnel + spend summary (schedule daily)
  daccotta drafts                  list drafts waiting for approval
  daccotta approve <id ...|all>    approve drafts (same as typing yes in the sheet)
  daccotta pause | resume          kill switch (writes `paused` in the Config tab)

  daccotta setup [--skip-hermes]   one-time install on a machine: database, migrations, Hermes wiring
  daccotta db upgrade | current    run or show database migrations
  daccotta api [--port N]          CRM HTTP API on 127.0.0.1 (default port 8710)
  daccotta mcp                     MCP server over stdio (Hermes starts this itself)
  daccotta leads [query]           list leads from the CRM
  daccotta import FILE [--map f=Col] import a CSV/XLSX of leads (--preview to check the mapping first)
  daccotta score [--stage S]        score leads (default: all `new`) and qualify them
  daccotta top [-n N]               best qualified leads, with reasons (N defaults to the playbook)
  daccotta playbook [set KEY VALUE] show or change the owner's standing instructions
  daccotta plan                     what the orchestrator would do next, and why
  daccotta orchestrator on [SCHED] | off | status   scheduled check-ins by the orchestrator agent
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys

from .config import env


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="daccotta", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    sub.add_parser("backup")
    svc = sub.add_parser("services")
    svc.add_argument("action", choices=["install", "status", "uninstall"])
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
    st = sub.add_parser("setup")
    st.add_argument("--skip-hermes", action="store_true", help="don't touch Hermes' config")
    st.add_argument("--dry-run", action="store_true", help="show what would change")
    dbp = sub.add_parser("db")
    dbp.add_argument("action", choices=["upgrade", "current"])
    ap = sub.add_parser("api")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8710)
    sub.add_parser("mcp")
    lp = sub.add_parser("leads")
    lp.add_argument("query", nargs="?", default="")
    lp.add_argument("--stage", default="")
    lp.add_argument("--limit", type=int, default=20)
    ip = sub.add_parser("import")
    ip.add_argument("file")
    ip.add_argument("--map", action="append", default=[], metavar="FIELD=COLUMN",
                    help="correct a detected column; FIELD= (empty) unmaps it")
    ip.add_argument("--sheet", default=None)
    ip.add_argument("--source", default=None, help="source label (default: file type)")
    ip.add_argument("--preview", action="store_true", help="show the mapping and samples; import nothing")
    ip.add_argument("--save-mapping", action="store_true", help="remember this mapping for files like this")
    ip.add_argument("--no-score", action="store_true")
    sc = sub.add_parser("score")
    sc.add_argument("--stage", default="new")
    tp = sub.add_parser("top")
    tp.add_argument("-n", type=int, default=0, help="how many (default: the playbook's shortlist_size)")
    tp.add_argument("--stage", default="qualified")
    pb = sub.add_parser("playbook")
    pb.add_argument("action", nargs="?", default="show", choices=["show", "set", "unset"])
    pb.add_argument("key", nargs="?")
    pb.add_argument("value", nargs="?", help="JSON or plain text")
    sub.add_parser("plan")
    orc = sub.add_parser("orchestrator")
    orc.add_argument("action", choices=["on", "off", "status"])
    orc.add_argument("schedule", nargs="?", default="", help="e.g. 'every 2h', '0 9 * * 1-5'")
    args = p.parse_args(argv)

    if args.cmd in ("playbook", "plan", "orchestrator"):
        return _orchestrator(args)
    if args.cmd in ("import", "score", "top"):
        return _intake(args)
    if args.cmd == "setup":
        from .setup import run_setup

        return run_setup(skip_hermes=args.skip_hermes, dry_run=args.dry_run)
    if args.cmd == "db":
        from .crm import migrate

        if args.action == "upgrade":
            migrate.upgrade()
        print("database revision:", migrate.current() or "(none)")
        return 0
    if args.cmd == "api":
        from .api.app import serve

        serve(args.host, args.port)
        return 0
    if args.cmd == "mcp":
        from .mcp_server import main as mcp_main

        mcp_main()
        return 0
    if args.cmd == "leads":
        from .crm import repo
        from .crm.session import session_scope

        with session_scope() as s:
            rows = repo.search_leads(s, q=args.query or None, stage=args.stage or None, limit=args.limit)
            for l in rows:
                c = l.primary_contact
                print(f"#{l.id:<5} {str(l.stage):26} score={l.score if l.score is not None else '-':<4} "
                      f"{l.company.name} ({l.company.domain or 'no domain'})" + (f" · {c.full_name}" if c else ""))
            print(f"{len(rows)} lead(s)")
        return 0

    if args.cmd == "doctor":
        from .ops import doctor as ops_doctor

        return ops_doctor()
    if args.cmd == "backup":
        from .ops import backup

        print(json.dumps(backup(), indent=1))
        return 0
    if args.cmd == "services":
        from . import ops

        fn = {"install": ops.services_install, "status": ops.services_status, "uninstall": ops.services_uninstall}
        print(json.dumps(fn[args.action](), indent=1))
        return 0
    if args.cmd == "init-sheet":
        from .sheets import Sheet

        added = Sheet().init()
        print("Sheet ready: tabs Leads, Outreach, Suppression, Runs, Config" + (f" (created {', '.join(added)})" if added else ""))
        return 0
    if args.cmd in ("pause", "resume"):
        from .sheets import Sheet

        Sheet().set_config("paused", "yes" if args.cmd == "pause" else "no")
        print("Paused: the next rounds will do nothing." if args.cmd == "pause" else "Resumed.")
        return 0

    from .orchestrator import AGENTS, RETIRED, Locked, ctx_sheet_writes, load_context, run_round

    if args.cmd == "orchestrate":
        try:
            run_round(use_sheet=not args.no_sheet, only=[x for x in args.only.split(",") if x] or None)
        except Locked as e:
            print(f"skipped: {e}")
        return 0

    if args.cmd == "run":
        if args.agent in RETIRED:
            print(f"{args.agent!r} is retired: research, proposals, drafts, sending and replies now run as steps "
                  "(`daccotta plan`, or ask the Hermes orchestrator). Email goes out only as approved drafts.")
            return 2
        if args.agent not in AGENTS:
            print(f"unknown agent {args.agent!r}; choose from {', '.join(AGENTS)}")
            return 2
        ctx, sheet, _ = load_context(use_sheet=not args.no_sheet and ctx_sheet_writes(),
                                     dry_run=True if args.dry_run else None)
        res = AGENTS[args.agent].run(ctx, args.batch or int(ctx.settings.get("pipeline.batch_size", 10)))
        ctx.db.log_run(args.agent, res.processed, res.ok, res.failed, "; ".join(res.notes))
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
        from .db import DRAFTED, REPLY_DRAFTED

        pending = ctx.db.leads_with_status(DRAFTED) + ctx.db.leads_with_status(REPLY_DRAFTED)
        chosen = pending if args.ids == ["all"] else [l for l in pending if l["lead_id"] in set(args.ids)]
        for l in chosen:
            ctx.db.update_lead(l["lead_id"], approve="yes")
        sheet.push(ctx.db)
        print(f"approved {len(chosen)} drafts")
        return 0
    return 1


def _orchestrator(args) -> int:
    from .crm.session import session_scope
    from .services import planner, playbook

    if args.cmd == "playbook":
        with session_scope() as s:
            if args.action in ("set", "unset"):
                if not args.key:
                    print("usage: daccotta playbook set KEY VALUE")
                    return 2
                raw = None
                if args.action == "set":
                    try:
                        raw = json.loads(args.value)
                    except (TypeError, ValueError):
                        raw = args.value
                try:
                    playbook.update(s, {args.key: raw}, actor="cli")
                except playbook.PlaybookError as e:
                    print(f"not saved: {e}")
                    return 2
            for k, v in playbook.get(s).items():
                print(f"  {k:22} {json.dumps(v, ensure_ascii=False) if v is not None else '(not set)'}")
        return 0
    if args.cmd == "plan":
        with session_scope() as s:
            for a in planner.next_actions(s):
                extra = a.get("step") or a.get("key") or a.get("topic") or ""
                print(f"[{a['kind']:9}] {a['why']}" + (f"  ({extra})" if extra else ""))
        return 0
    from . import hermes_bridge as hb

    if args.action == "status":
        print(json.dumps({**hb.status(), "check_in": hb.check_in_status()}, indent=2))
        return 0
    if args.action == "on" and not args.schedule:
        with session_scope() as s:
            args.schedule = playbook.value(s, "check_in")
        if not args.schedule:
            print("How often? e.g. daccotta orchestrator on 'every 2h'  (or tell the agent in chat)")
            return 2
    result = hb.set_check_in("off" if args.action == "off" else args.schedule)
    with session_scope() as s:
        playbook.update(s, {"check_in": result["check_in"]}, actor="cli")
    print(json.dumps(result, indent=2))
    return 0


def _intake(args) -> int:
    from .config import Settings
    from .crm import repo
    from .crm.session import session_scope
    from .services import ingest
    from .services.scoring import score_leads

    if args.cmd == "import":
        if args.preview:
            print(json.dumps(ingest.preview_file(args.file, args.sheet), indent=2, ensure_ascii=False))
            return 0
        overrides = dict(m.split("=", 1) for m in args.map)
        rep = ingest.import_file(args.file, overrides=overrides, sheet=args.sheet, source=args.source,
                                 save=args.save_mapping, actor="cli")
        d = rep.as_dict()
        print(f"{d['rows']} rows -> {d['leads_created']} new leads, {d['leads_existing']} already known, "
              f"{d['duplicate_rows_merged']} duplicate rows merged, {d['skipped_count']} skipped "
              f"({d['companies_created']} new companies, {d['contacts_created']} new contacts)")
        for sk in d["skipped"][:10]:
            print(f"  skipped row {sk['row']}: {sk['reason']}")
        if d["unmapped_columns"]:
            print("  unmapped columns (kept in the raw record):", ", ".join(d["unmapped_columns"]))
        if not args.no_score and rep.lead_ids:
            with session_scope() as s:
                ranked = score_leads(s, Settings.load(), lead_ids=rep.lead_ids, stage=None, actor="cli")
            print(f"scored {len(ranked)}: {sum(r['stage'] == 'qualified' for r in ranked)} qualified")
        return 0
    if args.cmd == "score":
        with session_scope() as s:
            ranked = score_leads(s, Settings.load(), stage=args.stage, actor="cli")
        for r in ranked:
            print(f"#{r['lead_id']:<5} {r['score']:>3} {r['stage']:10} {r['company']} · {r['service_fit']}\n      {r['reason']}")
        print(f"scored {len(ranked)}")
        return 0
    from .services import playbook

    with session_scope() as s:  # top
        n = args.n or playbook.value(s, "shortlist_size")
        if not n:
            print("How many? Pass -n N, or set it once: daccotta playbook set shortlist_size N")
            return 2
        for i, l in enumerate(repo.search_leads(s, stage=args.stage or None, limit=int(n), min_score=0), 1):
            c = l.primary_contact
            print(f"{i:>2}. #{l.id} {l.score:>3}  {l.company.name} ({l.company.domain or '-'})"
                  + (f" · {c.full_name}, {c.title or '?'}" if c else "") + f" · {l.service_fit}\n      {l.qualification_reason}")
    return 0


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

    check("GOOGLE_SHEET_ID set", bool(env("GOOGLE_SHEET_ID")), "add it to .env")
    if env("GOOGLE_SHEET_ID"):
        try:
            from .sheets import Sheet

            s = Sheet()
            tabs = s.read()
            check(f"Sheet opens in Chrome: {s.title!r}", True)
            print("      tabs:", ", ".join(tabs) or "(none)")
        except Exception as e:  # noqa: BLE001
            check("Sheet opens in Chrome", False, f"{e} (sign Chrome in to an account that can edit the sheet)")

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
