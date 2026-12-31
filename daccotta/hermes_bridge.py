"""Install Daccotta into Hermes as its own profile, and manage its scheduled check-ins.

The `daccotta` Hermes profile is the orchestrator agent: its own persona (SOUL.md), skills,
MCP tools, memory, sessions and Telegram bot. The owner's default Hermes profile is untouched.

Portable: the profile is generated for this machine (paths, model) as a Hermes "profile
distribution" in data/hermes-profile/, then installed with `hermes profile install`.
Config changes go through `hermes -p daccotta config set`, which validates and locks the file.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import yaml

from .config import ROOT, data_dir, env

PROFILE = "daccotta"
MCP_NAME = "daccotta"
CHECK_IN_JOB = "daccotta-check-in"
CHECK_IN_PROMPT = ("Scheduled check-in. Follow the agency-orchestrator skill: read the playbook, work through "
                   "next_actions, run what's safe, and send me a short plain-language update only if something "
                   "happened or you need a decision from me.")
APP_BUNDLES = [
    Path("/Applications/Hermes Agent.app/Contents/Resources/agent-payload/bin/hermes"),
    Path.home() / "Applications/Hermes Agent.app/Contents/Resources/agent-payload/bin/hermes",
]


class HermesError(RuntimeError):
    pass


# ---- locating Hermes -----------------------------------------------------------------
def find_hermes() -> Path | None:
    for candidate in [env("HERMES_BIN"), shutil.which("hermes"), *APP_BUNDLES,
                      Path.home() / ".hermes/hermes-agent/venv/bin/hermes", Path.home() / ".local/bin/hermes"]:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return Path(candidate)
    return None


def hermes_home() -> Path:
    return Path(env("HERMES_HOME") or Path.home() / ".hermes").expanduser()


def profile_dir() -> Path:
    return hermes_home() / "profiles" / PROFILE


def _hermes() -> Path:
    h = find_hermes()
    if not h:
        raise HermesError("Hermes not found. Install Hermes Agent, or set HERMES_BIN in .env to its CLI path.")
    return h


def _run(*args: str, profile: str | None = PROFILE, check: bool = True, timeout: int = 180) -> str:
    cmd = [str(_hermes())] + (["-p", profile] if profile else []) + list(args)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and out.returncode != 0:
        raise HermesError(f"hermes {' '.join(args[:3])} failed: {(out.stderr or out.stdout).strip()[-500:]}")
    return out.stdout.strip()


def _get(key: str, profile: str | None = PROFILE) -> Any:
    raw = _run("config", "get", key, profile=profile, check=False).strip()
    if not raw or raw.startswith("Config key not set"):
        return None
    for parse in (json.loads, yaml.safe_load):
        try:
            return parse(raw)
        except Exception:  # noqa: BLE001
            continue
    return raw


def profile_exists() -> bool:
    return (profile_dir() / "config.yaml").exists()


# ---- generating the profile distribution --------------------------------------------
def mcp_command() -> tuple[str, list[str]]:
    """How Hermes starts our MCP server: the project's own venv if present, else uv."""
    venv_bin = ROOT / ".venv" / "bin" / "daccotta"
    if venv_bin.exists():
        return str(venv_bin), ["mcp"]
    return shutil.which("uv") or "uv", ["run", "--quiet", "--directory", str(ROOT), "daccotta", "mcp"]


def skills_dir() -> Path:
    return ROOT / "hermes" / "skills"


# The sales agent works only through the daccotta tools (and web search, memory, skills...). Hermes'
# own browser, terminal, files, computer control and connectors stay off: with them it improvised
# around our steps (a blank Chrome for Gmail) and read config files (D26).
LOCKED_TOOLSETS = ["browser", "terminal", "file", "code_execution", "computer_use", "connections", "image_gen", "tts"]
TOOL_PLATFORMS = ["cli", "api_server", "cron", "telegram"]


def lock_toolsets(dry_run: bool = False) -> list[str]:
    changed = []
    for plat in TOOL_PLATFORMS:
        enabled = _get(f"platform_toolsets.{plat}")
        if isinstance(enabled, list) and not set(enabled) & set(LOCKED_TOOLSETS):
            continue
        if not dry_run:
            _run("tools", "disable", "--platform", plat, *LOCKED_TOOLSETS)
        changed.append(f"limited tools on {plat}")
    return changed


def desired_config(model: str | None) -> dict[str, Any]:
    cmd, args = mcp_command()
    cfg: dict[str, Any] = {
        "skills": {"external_dirs": [str(skills_dir())]},
        f"mcp_servers.{MCP_NAME}": {"command": cmd, "args": args, "env": {"DACCOTTA_ROOT": str(ROOT)}},
    }
    if model:
        provider, _, model_id = model.partition(":") if ":" in model else ("openrouter", "", model)
        cfg["model.default"], cfg["model.provider"] = model_id, provider
    return cfg


def build_distribution(model: str | None) -> Path:
    from . import __version__

    out = data_dir() / "hermes-profile"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    shutil.copy(ROOT / "hermes" / "profile" / "SOUL.md", out / "SOUL.md")
    (out / "skills").mkdir()  # skills are read live from the repo via skills.external_dirs
    cmd, args = mcp_command()
    cfg: dict[str, Any] = {"skills": {"external_dirs": [str(skills_dir())]},
                           "mcp_servers": {MCP_NAME: {"command": cmd, "args": args, "env": {"DACCOTTA_ROOT": str(ROOT)}}}}
    if model:
        provider, _, model_id = model.partition(":") if ":" in model else ("openrouter", "", model)
        cfg["model"] = {"default": model_id, "provider": provider}
    (out / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    (out / ".env.template").write_text(
        "# Keys for the Daccotta orchestrator profile\n"
        "OPENROUTER_API_KEY=\n"
        "# Telegram: a bot from @BotFather, and your numeric user id (ask @userinfobot)\n"
        "TELEGRAM_BOT_TOKEN=\nTELEGRAM_ALLOWED_USERS=\n")
    manifest = {"name": PROFILE, "version": __version__,
                "description": "Daccotta's AI agency operator: runs the client-acquisition pipeline.",
                "author": "Daccotta", "license": "Proprietary",
                "env_requires": [
                    {"name": "OPENROUTER_API_KEY", "description": "OpenRouter key (DeepSeek V4.1 Flash)"},
                    {"name": "TELEGRAM_BOT_TOKEN", "description": "Telegram bot token", "required": False},
                    {"name": "TELEGRAM_ALLOWED_USERS", "description": "Your Telegram user id", "required": False}]}
    (out / "distribution.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    return out


def _fingerprint(path: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in path.rglob("*") if p.is_file()):
        h.update(f.relative_to(path).as_posix().encode() + f.read_bytes())
    return h.hexdigest()[:16]


def backup_config(profile_path: Path) -> Path | None:
    cfg = profile_path / "config.yaml"
    if not cfg.exists():
        return None
    dest = hermes_home() / "backups" / f"{profile_path.name}-config-{datetime.now():%Y%m%d-%H%M%S}.yaml"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cfg, dest)
    dest.chmod(0o600)
    return dest


def install(model: str | None = None, dry_run: bool = False, log: Callable[[str], None] = print) -> list[str]:
    """Create or update the `daccotta` profile. Idempotent."""
    changes: list[str] = []
    dist = build_distribution(model)
    stamp = data_dir() / "hermes-profile.installed"
    fp = _fingerprint(dist)
    if not profile_exists():
        if dry_run:
            return [f"would install Hermes profile '{PROFILE}' from {dist}"]
        _run("profile", "install", str(dist), "--name", PROFILE, "-y", profile=None)
        changes.append(f"installed Hermes profile '{PROFILE}'")
        log(changes[-1])
    elif not stamp.exists() or stamp.read_text().strip() != fp:
        if dry_run:
            return [f"would update Hermes profile '{PROFILE}' (persona or settings changed)"]
        if b := backup_config(profile_dir()):
            log(f"backed up {PROFILE} profile config to {b}")
        _run("profile", "install", str(dist), "--name", PROFILE, "--force", "-y", profile=None)
        changes.append(f"updated Hermes profile '{PROFILE}' (your sessions, memory and keys are kept)")
        log(changes[-1])
    # config.yaml is preserved on updates, so enforce the settings we own explicitly.
    for key, want in desired_config(model).items():
        if key == "skills":
            dirs = _get("skills.external_dirs") or []
            if str(skills_dir()) not in dirs:
                if not dry_run:
                    _run("config", "set", "skills.external_dirs", json.dumps(dirs + [str(skills_dir())]))
                changes.append(f"skills folder {skills_dir()}")
            continue
        if _get(key) != want:
            if not dry_run:
                _run("config", "set", key, json.dumps(want) if isinstance(want, (dict, list)) else str(want))
            changes.append(f"{key}")
    changes += lock_toolsets(dry_run)
    if not dry_run:
        stamp.write_text(fp)
    if not changes:
        log(f"Hermes profile '{PROFILE}' already up to date")
    return changes


def remove_from_default_profile(log: Callable[[str], None] = print) -> list[str]:
    """Undo the earlier wiring of Daccotta into the owner's default profile (it now lives in its own)."""
    done = []
    if _get(f"mcp_servers.{MCP_NAME}", profile=None) is not None:
        _run("config", "unset", f"mcp_servers.{MCP_NAME}", profile=None)
        done.append("removed the daccotta MCP server from the default profile")
    dirs = _get("skills.external_dirs", profile=None) or []
    if str(skills_dir()) in dirs:
        _run("config", "set", "skills.external_dirs", json.dumps([d for d in dirs if d != str(skills_dir())]),
             profile=None)
        done.append("removed the daccotta skills folder from the default profile")
    for d in done:
        log(d)
    return done


# ---- keys ------------------------------------------------------------------------------
def profile_env_path() -> Path:
    return profile_dir() / ".env"


def env_status() -> dict[str, bool]:
    """Which keys the orchestrator profile has (values never returned)."""
    keys = {"OPENROUTER_API_KEY": False, "TELEGRAM_BOT_TOKEN": False, "TELEGRAM_ALLOWED_USERS": False}
    for path in (profile_env_path(), hermes_home() / ".env"):
        if path.exists():
            for line in path.read_text().splitlines():
                m = re.match(r"\s*([A-Z_]+)\s*=\s*(\S.*)?$", line)
                if m and m.group(1) in keys and (m.group(2) or "").strip().strip("\"'"):
                    keys[m.group(1)] = True
    return keys


# ---- scheduled check-ins -----------------------------------------------------------------
def _check_in_jobs() -> list[dict[str, Any]]:
    store = profile_dir() / "cron" / "jobs.json"
    if not store.exists():
        return []
    try:
        data = json.loads(store.read_text())
    except ValueError:
        return []
    jobs = data.get("jobs", data) if isinstance(data, dict) else data
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    return [j for j in jobs if isinstance(j, dict) and j.get("name") == CHECK_IN_JOB]


def set_check_in(schedule: str) -> dict[str, Any]:
    """'off' removes the check-in job; anything else (re)creates it with that schedule."""
    removed = 0
    for job in _check_in_jobs():
        if job.get("id"):
            _run("cron", "remove", str(job["id"]))
            removed += 1
    if schedule.strip().lower() in ("off", "none", "stop", "disable", ""):
        return {"check_in": "off", "removed_jobs": removed}
    deliver = "telegram" if env_status()["TELEGRAM_BOT_TOKEN"] else "local"
    _run("cron", "create", schedule, CHECK_IN_PROMPT, "--name", CHECK_IN_JOB, "--skill", "agency-orchestrator",
         "--deliver", deliver, "--workdir", str(profile_dir() / "workspace"))
    return {"check_in": schedule, "deliver": deliver, "replaced_jobs": removed,
            "note": None if deliver == "telegram" else "Telegram isn't set up yet, so updates stay in Hermes"}


def check_in_status() -> dict[str, Any]:
    jobs = _check_in_jobs()
    return {"scheduled": bool(jobs), "jobs": [{"id": j.get("id"), "schedule": j.get("schedule"),
                                               "deliver": j.get("deliver")} for j in jobs]}


def status() -> dict[str, Any]:
    h = find_hermes()
    info: dict[str, Any] = {"hermes": str(h) if h else None, "home": str(hermes_home()),
                            "profile": PROFILE, "profile_installed": profile_exists()}
    if h:
        info["version"] = _run("--version", profile=None, check=False).splitlines()[0]
        info["keys"] = env_status()
    return info
