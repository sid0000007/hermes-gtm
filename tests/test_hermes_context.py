"""Hermes blocks context files that look like prompt injection (e.g. "check-in with ..." reads as a
C2 heartbeat). Run its own scanner over our persona and skills so a wording change can't silently
switch the orchestrator's persona off."""
from __future__ import annotations

import glob
import importlib.util
from pathlib import Path

import pytest

SCANNER = Path("/Applications/Hermes Agent.app/Contents/Resources/agent-payload/hermes-agent/approval/threat_patterns.py")
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not SCANNER.exists(), reason="Hermes desktop app not installed")
@pytest.mark.parametrize("path", ["hermes/profile/SOUL.md", *sorted(
    str(Path(p).relative_to(ROOT)) for p in glob.glob(str(ROOT / "hermes/skills/*/SKILL.md")))])
def test_hermes_accepts_context_file(path):
    spec = importlib.util.spec_from_file_location("hermes_threat_patterns", SCANNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    text = (ROOT / path).read_text()
    assert mod.scan_for_threats(text, "context") == [] and mod.scan_for_threats(text, "strict") == []
