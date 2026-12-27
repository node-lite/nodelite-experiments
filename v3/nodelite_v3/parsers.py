"""Test output parsers (Mocha JSON, Jest JSON, Vitest/Pytest) for NodeLite V3."""

from __future__ import annotations

import json
import re
from pathlib import Path


def parse_mocha_json(stdout: str) -> tuple[list[str], int]:
    try:
        idx = stdout.index("{")
        data = json.loads(stdout[idx:])
        fails = [t.get("fullTitle", "") for t in data.get("failures", [])]
        passes = len(data.get("passes", []))
        return fails, passes
    except Exception:
        return [], 0


def parse_jest_json(json_path: Path) -> tuple[list[str], int]:
    if not json_path.is_file():
        return [], 0
    try:
        data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
        fails: list[str] = []
        passes = 0
        for tr in data.get("testResults", []):
            for a in tr.get("assertionResults", []):
                if a.get("status") == "failed":
                    fails.append(a.get("fullName") or a.get("title") or "")
                elif a.get("status") == "passed":
                    passes += 1
        return fails, passes
    except Exception:
        return [], 0


def parse_pytest_summary(stdout: str) -> tuple[int, int]:
    passed = 0
    failed = 0
    m_p = re.search(r"(\d+)\s+passed", stdout)
    m_f = re.search(r"(\d+)\s+failed", stdout)
    if m_p:
        passed = int(m_p.group(1))
    if m_f:
        failed = int(m_f.group(1))
    return failed, passed
