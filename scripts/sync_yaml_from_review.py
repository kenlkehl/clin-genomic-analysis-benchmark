#!/usr/bin/env python
"""Regenerate the assess question bank from the review workbook, and check its analyze sheet.

Source of truth: the review workbook under the gold root (``config.workbook_path()``). It holds
exactly what scoring uses, in three sheets:

  assess   one row per assess question: qid, cohort, category, classification, question_text,
           the four component verdicts ``<component>_needs_clarification`` (Y/N) with
           ``<component>_notes`` beside each (reviewer context, never scored), and analyze_id,
           the analyze version of a clear question.
  analyze  one row per analyze question, copied from the analyze gold bank, which
           scripts/build_analyze_bank.py builds from analyze_bank/drafts.yaml and the gold
           scripts' results: analyze_id, assess_qid, cohort, category, question_text,
           answer_type, gold_answer (JSON, as scored) and gold_script.
  readme   what the workbook holds and which runs were scored on it.

Writes the assess bank twice:
  - GOLD   (out of repo, gold_root/questions/<cohort>.yaml): text, classification and
           component verdicts, read only by the harness at scoring time.
  - PUBLIC (in repo, questions/<cohort>.yaml): id/category/text only, served to agents.
Keeping the verdicts out of the in-repo bank is what prevents the agent from reading gold.

Before writing anything it checks that the analyze sheet matches the analyze gold bank and
that every clear question has the same text as its analyze version.

Usage: python scripts/sync_yaml_from_review.py [--check | --refresh-analyze-sheet]
  --check                  build and check everything; report what would change; write nothing.
  --refresh-analyze-sheet  rewrite the analyze sheet from the analyze gold bank (run after
                           build_analyze_bank.py), then sync.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from clin_genomic_analysis_benchmark import config  # noqa: E402
from clin_genomic_analysis_benchmark.components import COMPONENT_IDS  # noqa: E402
from clin_genomic_analysis_benchmark.questions import io as q_io  # noqa: E402
from clin_genomic_analysis_benchmark.questions.schema import (  # noqa: E402
    CohortQuestionFile, ComponentAssessment, ComponentVerdict, Question,
)

SRC = config.workbook_path()
MODEL = "claude-opus-4-8@vertex"
ASSESS_SHEET, ANALYZE_SHEET = "assess", "analyze"

FLAG_COLUMNS = {cid: f"{cid}_needs_clarification" for cid in COMPONENT_IDS}
NOTES_COLUMNS = {cid: f"{cid}_notes" for cid in COMPONENT_IDS}
ASSESS_COLUMNS = (["qid", "cohort", "category", "classification", "question_text"]
                  + [col for cid in COMPONENT_IDS for col in (FLAG_COLUMNS[cid], NOTES_COLUMNS[cid])]
                  + ["analyze_id"])
ANALYZE_COLUMNS = ["analyze_id", "assess_qid", "cohort", "category", "question_text",
                   "answer_type", "gold_answer", "gold_script"]
_WIDTHS = {"qid": 26, "analyze_id": 26, "assess_qid": 26, "cohort": 16, "category": 9,
           "classification": 14, "question_text": 90, "answer_type": 22, "gold_answer": 60,
           "gold_script": 50}
_TRUE = {"y", "yes", "true", "1"}
_FALSE = {"n", "no", "false", "0"}


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _norm(text: object) -> str:
    return " ".join(str(text or "").split())


def parse_flag(value: object, *, qid: str, column: str) -> Optional[bool]:
    """Read one Y/N flag cell; None when blank."""
    if _blank(value):
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if isinstance(value, (int, float)) and value in (0, 1):
        text = str(int(value))
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValueError(f"{qid}: {column} must be Y or N, got {value!r}")


def parse_component_assessment(row: Mapping[str, object], *, qid: str,
                               classification: str) -> Optional[ComponentAssessment]:
    """Build the component gold for one row, or None when it is unreviewed."""
    flags = {cid: parse_flag(row.get(col), qid=qid, column=col)
             for cid, col in FLAG_COLUMNS.items()}
    filled = [cid for cid, flag in flags.items() if flag is not None]
    if not filled:
        return None
    if len(filled) != len(COMPONENT_IDS):
        missing = [FLAG_COLUMNS[cid] for cid in COMPONENT_IDS if flags[cid] is None]
        raise ValueError(
            f"{qid}: component flags are partially filled; missing {', '.join(missing)}")
    assessment = ComponentAssessment(**{
        cid: ComponentVerdict(
            needs_clarification=flags[cid],
            notes=(None if _blank(row.get(NOTES_COLUMNS[cid]))
                   else str(row.get(NOTES_COLUMNS[cid])).strip()),
        )
        for cid in COMPONENT_IDS
    })
    if assessment.classification != classification:
        raise ValueError(
            f"{qid}: classification column says {classification!r} but the component "
            f"flags imply {assessment.classification!r}")
    return assessment


def build_question(row: Mapping[str, object]) -> Question:
    """Map one assess-sheet row (header name -> cell value) to a gold Question."""
    qid = row.get("qid")
    cls = row.get("classification")
    return Question(
        id=qid, category=int(row.get("category")), text=row.get("question_text"),
        classification=cls, review_status="reviewed",
        component_assessment=parse_component_assessment(
            row, qid=str(qid), classification=str(cls)),
    )


def read_rows(ws) -> list[dict[str, object]]:
    """Read a sheet as dicts keyed by header; absent columns read as None."""
    hdr = [c.value for c in ws[1]]
    rows = []
    for values in ws.iter_rows(min_row=2, values_only=True):
        if all(_blank(v) for v in values):
            continue
        rows.append({name: value for name, value in zip(hdr, values) if name})
    return rows


def analyze_rows_from_gold(assess_rows: list[Mapping[str, object]]) -> list[dict[str, object]]:
    """Analyze-sheet rows from the analyze gold bank, in the order of their assess versions."""
    cohorts = list(dict.fromkeys(str(r["cohort"]) for r in assess_rows))
    gold: dict[str, Question] = {}
    for cohort in cohorts:
        cqf = q_io.load_gold(cohort, config.BANK_HARDER)
        if cqf is None:
            raise FileNotFoundError(f"no analyze gold bank for {cohort}")
        gold.update({q.id: q for q in cqf.questions})
    order = {str(r.get("analyze_id")): k for k, r in enumerate(assess_rows) if r.get("analyze_id")}
    rows = []
    for q in sorted(gold.values(), key=lambda q: (order.get(q.id, len(order)), q.id)):
        cohort, suffix = q.id.rsplit("-H", 1)
        script = q.gold_supporting_evidence.gold_script if q.gold_supporting_evidence else None
        rows.append({
            "analyze_id": q.id,
            "assess_qid": f"{cohort}-Q{suffix}",
            "cohort": cohort,
            "category": q.category,
            "question_text": q.text,
            "answer_type": q.analysis_spec.expected_answer_type if q.analysis_spec else None,
            "gold_answer": json.dumps(q.gold_answer.model_dump(exclude_none=True),
                                      ensure_ascii=False) if q.gold_answer else None,
            "gold_script": f"analyze_bank/{script}" if script else None,
        })
    return rows


def check_analyze_sheet(assess_rows: list[Mapping[str, object]],
                        sheet_rows: list[Mapping[str, object]]) -> list[str]:
    """Problems with the analyze sheet and the clear questions' analyze versions; empty if none."""
    problems = []
    expected = {r["analyze_id"]: r for r in analyze_rows_from_gold(assess_rows)}
    actual = {str(r.get("analyze_id")): r for r in sheet_rows}
    for aid in sorted(set(expected) - set(actual)):
        problems.append(f"{aid}: in the analyze gold bank but not on the analyze sheet")
    for aid in sorted(set(actual) - set(expected)):
        problems.append(f"{aid}: on the analyze sheet but not in the analyze gold bank")
    for aid in sorted(set(expected) & set(actual)):
        e, a = expected[aid], actual[aid]
        for col in ANALYZE_COLUMNS:
            ev, av = e[col], a.get(col)
            if col == "gold_answer":
                same = ev is not None and av is not None and json.loads(ev) == json.loads(str(av))
            elif col == "category":
                same = str(ev) == str(av)
            else:
                same = _norm(ev) == _norm(av)
            if not same:
                problems.append(f"{aid}: analyze sheet {col} differs from the analyze gold bank")
    by_qid = {str(r["qid"]): r for r in assess_rows}
    for r in assess_rows:
        aid = r.get("analyze_id")
        if r.get("classification") == "unambiguous" and _blank(aid):
            problems.append(f"{r['qid']}: clear question with no analyze_id")
        elif not _blank(aid) and aid not in expected:
            problems.append(f"{r['qid']}: analyze_id {aid} is not in the analyze gold bank")
    for aid, e in expected.items():
        twin = by_qid.get(e["assess_qid"])
        if twin is None or twin.get("analyze_id") != aid:
            problems.append(f"{aid}: no assess row with analyze_id {aid}")
        elif twin.get("classification") != "unambiguous":
            problems.append(f"{aid}: its assess version {e['assess_qid']} is not clear")
        elif _norm(twin.get("question_text")) != _norm(e["question_text"]):
            problems.append(f"{aid}: text differs from its assess version {e['assess_qid']}")
    return problems


def format_sheet(ws, columns: list[str]) -> None:
    """Bold shaded header, wrapped cells, frozen header row and first column, filters."""
    for j, col in enumerate(columns, 1):
        ws.column_dimensions[get_column_letter(j)].width = _WIDTHS.get(
            col, 14 if col.endswith("clarification") else 40)
        ws.cell(1, j).font = Font(bold=True)
        ws.cell(1, j).fill = PatternFill("solid", fgColor="DDDDDD")
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions


def write_analyze_sheet(wb, assess_rows: list[Mapping[str, object]]) -> int:
    """Replace the analyze sheet with rows from the analyze gold bank; returns the row count."""
    index = wb.sheetnames.index(ANALYZE_SHEET) if ANALYZE_SHEET in wb.sheetnames else 1
    if ANALYZE_SHEET in wb.sheetnames:
        del wb[ANALYZE_SHEET]
    ws = wb.create_sheet(ANALYZE_SHEET, index)
    ws.append(ANALYZE_COLUMNS)
    rows = analyze_rows_from_gold(assess_rows)
    for r in rows:
        ws.append([r[c] for c in ANALYZE_COLUMNS])
    format_sheet(ws, ANALYZE_COLUMNS)
    return len(rows)


def build_banks(assess_rows: list[Mapping[str, object]]) -> dict[str, list[Question]]:
    by_cohort: dict[str, list[Question]] = {}
    for row in assess_rows:
        by_cohort.setdefault(str(row["cohort"]), []).append(build_question(row))
    return by_cohort


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--refresh-analyze-sheet", action="store_true")
    args = ap.parse_args(argv)

    wb = openpyxl.load_workbook(SRC)
    assess_rows = read_rows(wb[ASSESS_SHEET])
    if args.refresh_analyze_sheet:
        n = write_analyze_sheet(wb, assess_rows)
        wb.save(SRC)
        print(f"analyze sheet rewritten from the analyze gold bank: {n} questions")
    problems = check_analyze_sheet(assess_rows, read_rows(wb[ANALYZE_SHEET]))
    if problems:
        print("\n".join(problems), file=sys.stderr)
        print(f"{len(problems)} problem(s); nothing written. If the analyze gold bank changed, "
              "run with --refresh-analyze-sheet.", file=sys.stderr)
        return 1

    by_cohort = build_banks(assess_rows)
    n_un = sum(q.classification == "unambiguous" for qs in by_cohort.values() for q in qs)
    n_reviewed = sum(q.component_assessment is not None for qs in by_cohort.values() for q in qs)
    total = sum(len(qs) for qs in by_cohort.values())
    now = datetime.now(timezone.utc)
    for cohort, qs in by_cohort.items():
        cqf = CohortQuestionFile(cohort=cohort, generated_at=now, model=MODEL, questions=qs)
        if args.check:
            old = q_io.load_gold(cohort)
            old_qs = [q.model_dump() for q in old.questions] if old else None
            changed = old_qs != [q.model_dump() for q in qs]
            print(f"  {cohort}: {len(qs)} questions; gold {'would change' if changed else 'unchanged'}")
            continue
        gold_path = q_io.save_gold(cqf)                       # verdicts, out of repo
        pub_path = q_io.save_public(q_io.to_public(cqf))      # gold-free, in repo
        print(f"  {cohort}: {len(qs)} questions -> gold {gold_path}  |  public {pub_path}")
    print(f"TOTAL: {total} questions ({n_un} unambiguous / {total - n_un} ambiguous) across "
          f"{len(by_cohort)} cohorts; analyze sheet matches the analyze gold bank")
    print(f"COMPONENT GOLD: {n_reviewed} reviewed / {total - n_reviewed} unreviewed "
          "(unreviewed questions cannot be scored)")
    print(f"GOLD ROOT: {config.gold_root()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
