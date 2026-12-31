"""`daccotta setup`: make this machine ready. Safe to run again at any time.

1. .env exists (copied from .env.example, mode 600); never filled in by us
2. Postgres reachable at DATABASE_URL; database created if missing; migrations applied
3. Hermes found; MCP server, skills folder and model registered (config backed up first)
4. A checklist of what still needs a human (keys, tokens, logins)
"""
from __future__ import annotations

import shutil
import stat

from .config import ROOT, Settings, env


def _line(ok: bool | None, text: str) -> None:
    mark = {True: "ok", False: "!!", None: "--"}[ok]
    print(f"[{mark}] {text}")


def run_setup(skip_hermes: bool = False, dry_run: bool = False) -> int:
    failures = 0
    todo: list[str] = []

    # 1. .env
    env_file, example = ROOT / ".env", ROOT / ".env.example"
    if not env_file.exists() and not dry_run:
        shutil.copy(example, env_file)
        env_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
        _line(True, f"created {env_file} from .env.example (mode 600)")
    else:
        _line(True if env_file.exists() else None, f".env {'present' if env_file.exists() else 'would be created'}")
    if env_file.exists() and env_file.stat().st_mode & 0o077:
        env_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
        _line(True, "tightened .env permissions to 600")

    # 2. database
    from .crm import migrate
    from .crm.session import ensure_database, safe_url

    try:
        if not dry_run and ensure_database():
            _line(True, f"created database {safe_url()}")
        if not dry_run:
            migrate.upgrade()
        _line(True, f"database {safe_url()} at revision {migrate.current() or '(none)'}")
    except Exception as e:  # noqa: BLE001
        failures += 1
        _line(False, f"database {safe_url()}: {type(e).__name__}: {str(e).splitlines()[0][:200]}")
        todo.append("Start PostgreSQL 15+ (macOS: `brew install postgresql@17 && brew services start postgresql@17`), "
                    "or set DATABASE_URL in .env, then rerun `daccotta setup`.")

    # 3. Hermes: the orchestrator lives in its own profile
    if skip_hermes:
        _line(None, "Hermes wiring skipped (--skip-hermes)")
    else:
        from . import hermes_bridge as hb

        try:
            model = Settings.load().get("models.default")
            hb.install(model=model, dry_run=dry_run, log=lambda m: _line(True, m))
            if not dry_run:
                hb.remove_from_default_profile(log=lambda m: _line(True, m))
            _line(True, f"Hermes profile '{hb.PROFILE}' at {hb.profile_dir()} (Hermes {hb.find_hermes()})")
            keys = hb.env_status()
            if not keys["OPENROUTER_API_KEY"]:
                todo.append(f"Put OPENROUTER_API_KEY in {hb.profile_env_path()} (the orchestrator agent).")
            if not (keys["TELEGRAM_BOT_TOKEN"] and keys["TELEGRAM_ALLOWED_USERS"]):
                todo.append(f"Telegram: create a bot with @BotFather; put TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USERS "
                            f"(your numeric id from @userinfobot) in {hb.profile_env_path()}; then run "
                            f"`hermes -p {hb.PROFILE} gateway start`.")
        except Exception as e:  # noqa: BLE001
            failures += 1
            _line(False, f"Hermes: {e}")

    # 4. what still needs a human
    if not env("OPENROUTER_API_KEY"):
        todo.insert(0, f"Put OPENROUTER_API_KEY in {env_file} (the pipeline's own AI calls).")

    print()
    if todo:
        print("Still needs you:")
        for i, t in enumerate(todo, 1):
            print(f"  {i}. {t}")
    else:
        print("Nothing left to do.")
    return 1 if failures else 0
