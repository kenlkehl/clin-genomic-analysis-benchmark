"""Build the analyze-only "harder" question bank from its draft register.

Reads, from the gold root (outside the repo):
  analyze_bank/drafts.yaml                          one entry per drafted question
  analyze_bank/gold_standard/<cohort>/<id>.result.json   the gold script's output

Writes:
  <gold root>/analyze_bank/questions/<cohort>.yaml  the gold bank (scoring reads it)
  questions_analyze/<cohort>.yaml                   the gold-free public bank (id,
                                                    category, text), served to agents

Only entries whose status starts with "approved" are included. Keys of a
result.json that start with "_" are diagnostics and are not gold.

Usage: python scripts/build_analyze_bank.py [--check]
  --check  report what would change without writing.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from clin_genomic_analysis_benchmark.config import BANK_HARDER, gold_bank_root  # noqa: E402
from clin_genomic_analysis_benchmark.questions import io as q_io  # noqa: E402
from clin_genomic_analysis_benchmark.questions.schema import (  # noqa: E402
    AnalysisSpec,
    CohortQuestionFile,
    GoldAnswer,
    Question,
    SupportingEvidence,
)

MODEL = "harder analyze pass (drafted by claude-opus-5-5, approved by the PI one at a time)"


def _gold_answer(result_path: Path) -> dict:
    raw = json.loads(result_path.read_text())
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def build(*, check: bool = False) -> dict[str, int]:
    root = gold_bank_root(BANK_HARDER)
    drafts = yaml.safe_load((root / "drafts.yaml").read_text())["questions"]
    by_cohort: dict[str, list[Question]] = {}
    for d in drafts:
        if not str(d.get("status", "")).startswith("approved"):
            continue
        cohort = d["cohort"]
        script = root / "gold_standard" / cohort / f"{d['id']}.py"
        result = script.with_suffix(".result.json")
        if not script.is_file() or not result.is_file():
            raise FileNotFoundError(f"{d['id']}: missing gold script or result ({script})")
        q = Question(
            id=d["id"],
            category=int(d["category"]),
            text=d["text"],
            classification="unambiguous",
            analysis_spec=AnalysisSpec(
                population_unit="patient",
                tables=["see gold script"],
                statistic=d["answer_type"],
                expected_answer_type=d["answer_type"],
                notes=f"harder replacement for {d['seed']}",
            ),
            gold_answer=GoldAnswer(**_gold_answer(result)),
            gold_supporting_evidence=SupportingEvidence(
                gold_script=str(script.relative_to(root))),
            source="harder_pass_2026-11",
            review_status="reviewed",
            review_notes=str(d.get("status")),
        )
        by_cohort.setdefault(cohort, []).append(q)

    now = datetime.now(timezone.utc)
    counts: dict[str, int] = {}
    for cohort, questions in sorted(by_cohort.items()):
        questions.sort(key=lambda q: q.id)
        cqf = CohortQuestionFile(cohort=cohort, generated_at=now, model=MODEL,
                                 questions=questions)
        counts[cohort] = len(questions)
        if check:
            continue
        q_io.save_gold(cqf, BANK_HARDER)
        q_io.save_public(q_io.to_public(cqf), BANK_HARDER)
    return counts


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    counts = build(check=args.check)
    verb = "would write" if args.check else "wrote"
    for cohort, n in counts.items():
        print(f"{verb} {n} question(s) for {cohort}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
