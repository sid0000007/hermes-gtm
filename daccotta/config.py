"""Settings: config/settings.yaml, overridden by the sheet's Config tab, plus secrets from .env."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# Keys the team may override from the sheet. Anything else in the Config tab is ignored,
# so a typo in the sheet can't change, say, the model routing.
OVERRIDABLE_PREFIXES = ("limits.", "sending.", "pipeline.", "icp.min_score", "company.calendly_url")


def env(name: str, default: str | None = None, required: bool = False) -> str | None:
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(f"Missing {name}. Set it in {ROOT / '.env'} (see .env.example).")
    return value


def data_dir() -> Path:
    path = Path(env("DACCOTTA_DATA_DIR", "data"))
    if not path.is_absolute():
        path = ROOT / path
    path.mkdir(parents=True, exist_ok=True)
    return path


def secret_path(name: str) -> Path | None:
    value = env(name)
    if not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def _coerce(raw: str, current: Any) -> Any:
    raw = raw.strip()
    if isinstance(current, bool):
        return raw.lower() in ("1", "true", "yes", "on", "y")
    if isinstance(current, int):
        return int(float(raw))
    if isinstance(current, float):
        return float(raw)
    if isinstance(current, list):
        return [type(current[0])(x.strip()) if current else x.strip() for x in raw.split(",") if x.strip()]
    return raw


class Settings:
    def __init__(self, data: dict):
        self.data = data

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        path = path or ROOT / "config" / "settings.yaml"
        with open(path) as f:
            return cls(yaml.safe_load(f))

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def with_overrides(self, overrides: dict[str, str]) -> "Settings":
        """Apply key/value rows from the sheet's Config tab, e.g. 'sending.enabled' -> 'true'."""
        data = copy.deepcopy(self.data)
        for key, raw in overrides.items():
            key = key.strip()
            if not key or not key.startswith(OVERRIDABLE_PREFIXES) or raw is None or str(raw).strip() == "":
                continue
            parts = key.split(".")
            node = data
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            current = node.get(parts[-1], "")
            try:
                node[parts[-1]] = _coerce(str(raw), current)
            except (ValueError, TypeError):
                continue  # bad value in the sheet: keep the file's value
        return Settings(data)

    def model_for(self, agent: str) -> str:
        return (self.get("models.overrides") or {}).get(agent) or self.get("models.default")
