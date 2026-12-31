"""Structured logging: JSON lines to data/logs/daccotta.log, plain text to stderr.

Never to stdout: the MCP server speaks its protocol on stdout.
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import re
from datetime import datetime, timezone

from .config import data_dir

_STD = set(vars(logging.makeLogRecord({})).keys()) | {"message", "asctime"}
_SECRET = re.compile(r"(sk-[A-Za-z0-9_-]{8,}|\d{8,10}:[A-Za-z0-9_-]{30,}|(?i:password|token|api[_-]?key)=\S+)")


def redact(text: str) -> str:
    return _SECRET.sub("<redacted>", text)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"at": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="seconds"),
               "level": record.levelname, "logger": record.name, "msg": redact(record.getMessage())}
        out.update({k: v for k, v in vars(record).items() if k not in _STD})
        if record.exc_info:
            out["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(out, default=str, ensure_ascii=False)


_configured = False


def setup_logging(level: str = "INFO", component: str = "daccotta") -> None:
    global _configured
    if _configured:
        return
    root = logging.getLogger("daccotta")
    root.setLevel(level)
    path = data_dir() / "logs"
    path.mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(path / f"{component}.log", maxBytes=5_000_000, backupCount=5)
    fh.setFormatter(JsonFormatter())
    sh = logging.StreamHandler()  # stderr
    sh.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    sh.setLevel("WARNING")
    root.addHandler(fh)
    root.addHandler(sh)
    _configured = True
