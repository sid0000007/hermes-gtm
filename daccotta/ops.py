"""Phase 9: keeping it running on any Mac. Backups, a background service for them, and a health check.

- `daccotta backup`             dump the CRM (pg_dump, compressed) + learned style patterns; keep the last 14.
- `daccotta services install`   run the backup every night at 03:15 (launchd, this user only). Idempotent.
- `daccotta services status|uninstall`
- `daccotta doctor`             one screen that says what works and what to fix.
Restoring is deliberately manual (it overwrites data): `pg_restore --clean -d daccotta <file>`.
"""
from __future__ import annotations

import getpass
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from .config import ROOT, data_dir, env

LABEL = "com.daccotta.backup"
PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
PG_BIN_HINTS = ["/opt/homebrew/opt/postgresql@17/bin", "/opt/homebrew/bin", "/usr/local/bin",
                "/Applications/Postgres.app/Contents/Versions/latest/bin"]
HERMES = "/Applications/Hermes Agent.app/Contents/Resources/agent-payload/bin/hermes"


def backups_dir() -> Path:
    d = Path(env("DACCOTTA_BACKUP_DIR") or (Path.home() / "Library/Application Support/daccotta/backups"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def pg_tool(name: str) -> str:
    found = shutil.which(name)
    for d in ([] if found else PG_BIN_HINTS):
        if (Path(d) / name).exists():
            found = str(Path(d) / name)
            break
    if not found:
        raise RuntimeError(f"{name} not found; install Postgres client tools")
    return found


def _pg_args() -> tuple[list[str], dict[str, str]]:
    from .crm.session import database_url

    u = urlparse(database_url().replace("+psycopg", ""))
    envv = {**os.environ}
    if u.password:
        envv["PGPASSWORD"] = u.password  # passed via the environment, never on the command line
    args = ["-h", u.hostname or "127.0.0.1", "-p", str(u.port or 5432), "-U", u.username or getpass.getuser(),
            (u.path or "/daccotta").lstrip("/")]
    return args, envv


def backup(keep: int = 14) -> dict:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_dir = backups_dir()
    dump = out_dir / f"crm-{stamp}.dump"
    args, envv = _pg_args()
    proc = subprocess.run([pg_tool("pg_dump"), "-Fc", "-f", str(dump), *args], capture_output=True, text=True,
                          env=envv, timeout=600)
    if proc.returncode != 0:
        dump.unlink(missing_ok=True)
        raise RuntimeError(f"pg_dump failed: {proc.stderr.strip()[-300:]}")
    extra = out_dir / f"files-{stamp}.tar.gz"
    with tarfile.open(extra, "w:gz") as t:
        for p in (data_dir() / "style", ROOT / "workspace"):
            if p.exists():
                t.add(p, arcname=p.name)
    for pattern in ("crm-*.dump", "files-*.tar.gz"):
        for old in sorted(out_dir.glob(pattern))[:-keep]:
            old.unlink()
    return {"dump": str(dump), "bytes": dump.stat().st_size, "files": str(extra)}


def last_backup() -> tuple[Path | None, float | None]:
    dumps = sorted(backups_dir().glob("crm-*.dump"))
    if not dumps:
        return None, None
    age_h = (datetime.now().timestamp() - dumps[-1].stat().st_mtime) / 3600
    return dumps[-1], age_h


def _daccotta_bin() -> str:
    cand = Path(sys.executable).parent / "daccotta"
    return str(cand) if cand.exists() else (shutil.which("daccotta") or str(ROOT / ".venv/bin/daccotta"))


def services_install() -> dict:
    logs = data_dir() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    plist = {"Label": LABEL, "ProgramArguments": [_daccotta_bin(), "backup"], "WorkingDirectory": str(ROOT),
             "StartCalendarInterval": {"Hour": 3, "Minute": 15}, "RunAtLoad": False,
             "StandardOutPath": str(logs / "backup.log"), "StandardErrorPath": str(logs / "backup.log"),
             "EnvironmentVariables": {"PATH": ":".join(PG_BIN_HINTS + ["/usr/bin", "/bin"])}}
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    new = plistlib.dumps(plist)
    if PLIST.exists() and PLIST.read_bytes() == new:
        return {"backup_service": "already installed", "plist": str(PLIST)}
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(PLIST)], capture_output=True)
    PLIST.write_bytes(new)
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(PLIST)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"launchctl bootstrap failed: {r.stderr.strip()}")
    return {"backup_service": "installed (every night 03:15)", "plist": str(PLIST)}


def services_uninstall() -> dict:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(PLIST)], capture_output=True)
    PLIST.unlink(missing_ok=True)
    return {"backup_service": "removed"}


def gateway_status() -> dict:
    if not Path(HERMES).exists():
        return {"hermes": "not installed"}
    r = subprocess.run([HERMES, "gateway", "service-status"], capture_output=True, text=True, timeout=30)
    try:
        st = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        st = {}
    running = subprocess.run(["pgrep", "-f", "hermes_cli.main.*gateway"], capture_output=True).returncode == 0
    return {"service_installed": bool(st.get("installed")), "starts_on_login": bool(st.get("enabled")),
            "running": running}


def services_status() -> dict:
    loaded = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True).returncode == 0
    last, age = last_backup()
    return {"backup_service": "loaded" if loaded else "not installed", "last_backup": str(last) if last else None,
            "last_backup_hours_ago": round(age, 1) if age is not None else None, "gateway": gateway_status()}


def doctor() -> int:
    ok = True

    def check(label: str, passed: bool, hint: str = "") -> None:
        nonlocal ok
        ok &= passed
        print(f"[{'ok' if passed else '!!'}] {label}" + (f"  ->  {hint}" if hint and not passed else ""))

    # database
    try:
        from sqlalchemy import text

        from .crm.session import session_scope

        with session_scope() as s:
            leads = s.execute(text("select count(*) from leads")).scalar()
            head = s.execute(text("select version_num from alembic_version")).scalar()
        check(f"CRM database reachable ({leads} leads, schema {head})", True)
    except Exception as e:  # noqa: BLE001
        check("CRM database reachable", False, f"{type(e).__name__}: {str(e)[:160]} (is Postgres running?)")

    # AI
    key = env("OPENROUTER_API_KEY")
    check("OpenRouter key present", bool(key), "add OPENROUTER_API_KEY to .env")
    if key:
        import requests

        try:
            r = requests.get("https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"}, timeout=15)
            d = r.json().get("data", {}) if r.ok else {}
            left = None if d.get("limit") is None else round(float(d["limit"]) - float(d.get("usage") or 0), 2)
            check("OpenRouter key accepted" + (f" (${left} left)" if left is not None else ""), r.ok, f"HTTP {r.status_code}")
        except Exception as e:  # noqa: BLE001
            check("OpenRouter reachable", False, str(e)[:120])

    # browser + Gmail
    check("SENDER_EMAIL set", bool(env("SENDER_EMAIL")), "the Gmail account Chrome is signed in to")
    bh = shutil.which("browser-harness") or str(Path.home() / ".local/bin/browser-harness")
    check("browser-harness installed", Path(bh).exists(), "install browser-harness")
    port = Path.home() / "Library/Application Support/Google/Chrome/DevToolsActivePort"
    try:
        chrome = port.exists()
        check("Chrome allows this Mac's automation (remote debugging on)", chrome,
              "open chrome://inspect/#remote-debugging in Chrome and turn it on")
    except PermissionError:
        print("[??] Chrome check not possible from this terminal (macOS privacy); run it from the sales agent")

    # settings worth knowing
    from .config import Settings

    st = Settings.load()
    print(f"[--] sending is {'ON' if (st.get('sending') or {}).get('enabled') else 'OFF (dry run)'}; "
          f"window {(st.get('sending') or {}).get('window_start_hour')}:00-{(st.get('sending') or {}).get('window_end_hour')}:00, cap {(st.get('limits') or {}).get('daily_emails')}/day")

    # services
    sv = services_status()
    g = sv["gateway"]
    check("Hermes gateway running", bool(g.get("running")), f'"{HERMES}" gateway restart --yes --detach')
    check("Hermes gateway starts on login", bool(g.get("starts_on_login")),
          f'"{HERMES}" gateway install --start-on-login --start-now')
    check("nightly backup service", sv["backup_service"] == "loaded", "daccotta services install")
    age = sv["last_backup_hours_ago"]
    check("recent backup" + (f" ({age} h ago)" if age is not None else ""), age is not None and age < 36,
          "daccotta backup")
    return 0 if ok else 1
