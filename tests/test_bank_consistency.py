"""The analyze bank's questions match their twins in the shared (assess) bank.

Since the 2026-11-30 clear-question pass, every clear question of the shared bank carries the text
of its analyze-bank version (same suffix, Q prefix instead of H). Gold is outside the repo and
checked when the banks are built; this checks the agent-facing text and category.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _questions(path: Path) -> dict[str, dict]:
    data = yaml.safe_load(path.read_text())
    items = data["questions"] if isinstance(data, dict) else data
    return {q["id"]: q for q in items}


def test_analyze_bank_matches_shared_bank_twins():
    analyze_files = sorted((ROOT / "questions_analyze").glob("*.yaml"))
    assert analyze_files
    for path in analyze_files:
        harder = _questions(path)
        shared = _questions(ROOT / "questions" / path.name)
        for hid, h in harder.items():
            cohort, suffix = hid.rsplit("-H", 1)
            twin = shared.get(f"{cohort}-Q{suffix}")
            assert twin is not None, f"{hid} has no shared-bank twin"
            assert twin["text"] == h["text"], f"{hid} text differs from its shared-bank twin"
            assert str(twin["category"]) == str(h["category"]), f"{hid} category differs"
