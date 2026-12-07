"""Row parsing and analyze-sheet checks for scripts/sync_yaml_from_review.py (never run end to end here)."""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import openpyxl
import pytest

from clin_genomic_analysis_benchmark.components import COMPONENT_IDS
from clin_genomic_analysis_benchmark.questions.schema import (
    AnalysisSpec, CohortQuestionFile, GoldAnswer, Question, SupportingEvidence,
)

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "sync_yaml_from_review.py"
_spec = importlib.util.spec_from_file_location("sync_yaml_from_review", _SCRIPT)
sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync)


def _sheet(rows: list[dict], header: list[str] | None = None):
    wb = openpyxl.Workbook()
    ws = wb.active
    header = header or sync.ASSESS_COLUMNS
    ws.append(header)
    for row in rows:
        ws.append([row.get(name) for name in header])
    ws.append([None] * len(header))  # trailing blank row is ignored
    return ws


def _clear_row(**overrides) -> dict:
    row = {
        "qid": "crc_2.0_public-Q00000001", "cohort": "crc_2.0_public", "category": 1,
        "classification": "unambiguous", "question_text": "How many patients?",
        "denominator_needs_clarification": "N", "outcome_needs_clarification": "no",
        "covariates_needs_clarification": False, "analysis_plan_needs_clarification": 0,
        "denominator_notes": "all patients in the cohort",
        "analyze_id": "crc_2.0_public-H00000001",
    }
    row.update(overrides)
    return row


def _ambiguous_row(**overrides) -> dict:
    row = {
        "qid": "crc_2.0_public-Q00000002", "cohort": "crc_2.0_public", "category": "5",
        "classification": "ambiguous", "question_text": "What is median PFS?",
        "denominator_needs_clarification": "n", "outcome_needs_clarification": "Y",
        "covariates_needs_clarification": "N", "analysis_plan_needs_clarification": "yes",
        "outcome_notes": "PFS ascertainment and index date unstated",
    }
    row.update(overrides)
    return row


def test_rows_build_only_the_scored_gold() -> None:
    rows = sync.read_rows(_sheet([_clear_row(), _ambiguous_row()]))
    assert len(rows) == 2

    clear = sync.build_question(rows[0])
    assert clear.component_assessment.classification == "unambiguous"
    assert clear.component_assessment.denominator.notes == "all patients in the cohort"
    assert clear.component_assessment.outcome.notes is None
    assert clear.review_status == "reviewed"
    dumped = clear.model_dump(exclude_none=True)
    assert set(dumped) == {"id", "category", "text", "classification",
                           "component_assessment", "review_status"}

    unclear = sync.build_question(rows[1])
    assert unclear.category == 5
    assert unclear.component_assessment.flags() == {
        "denominator": False, "outcome": True, "covariates": False, "analysis_plan": True,
    }


def test_unreviewed_rows_have_no_component_gold() -> None:
    blank = {f"{cid}_needs_clarification": None for cid in COMPONENT_IDS}
    rows = sync.read_rows(_sheet([_ambiguous_row(**blank)]))
    question = sync.build_question(rows[0])
    assert question.component_assessment is None
    assert question.classification == "ambiguous"


def test_partially_filled_flags_are_rejected() -> None:
    rows = sync.read_rows(_sheet([_ambiguous_row(covariates_needs_clarification="")]))
    with pytest.raises(ValueError, match="partially filled.*covariates_needs_clarification"):
        sync.build_question(rows[0])


def test_flags_must_agree_with_classification_column() -> None:
    rows = sync.read_rows(_sheet([_clear_row(outcome_needs_clarification="Y")]))
    with pytest.raises(ValueError, match="crc_2.0_public-Q00000001.*'unambiguous'.*'ambiguous'"):
        sync.build_question(rows[0])


def test_flag_values_are_case_insensitive_and_strict() -> None:
    for value in ("Y", "yes", "TRUE", "1", 1, True):
        assert sync.parse_flag(value, qid="q", column="c") is True
    for value in ("n", "No", "false", "0", 0, False):
        assert sync.parse_flag(value, qid="q", column="c") is False
    assert sync.parse_flag("  ", qid="q", column="c") is None
    with pytest.raises(ValueError, match="q: c must be Y or N"):
        sync.parse_flag("maybe", qid="q", column="c")


def _analyze_gold(text: str = "How many patients?") -> CohortQuestionFile:
    q = Question(
        id="crc_2.0_public-H00000001", category=1, text=text, classification="unambiguous",
        analysis_spec=AnalysisSpec(population_unit="patient", tables=["see gold script"],
                                   statistic="count", expected_answer_type="count"),
        gold_answer=GoldAnswer(value=10, n=10),
        gold_supporting_evidence=SupportingEvidence(
            gold_script="gold_standard/crc_2.0_public/crc_2.0_public-H00000001.py"),
    )
    return CohortQuestionFile(cohort="crc_2.0_public", generated_at=datetime.now(timezone.utc),
                              model="m", questions=[q])


@pytest.fixture
def analyze_gold(monkeypatch):
    holder = {"cqf": _analyze_gold()}
    monkeypatch.setattr(sync.q_io, "load_gold", lambda cohort, bank="shared": holder["cqf"])
    return holder


def test_analyze_sheet_written_from_gold_passes_the_check(analyze_gold) -> None:
    assess = sync.read_rows(_sheet([_clear_row(), _ambiguous_row()]))
    wb = openpyxl.Workbook()
    assert sync.write_analyze_sheet(wb, assess) == 1
    sheet = sync.read_rows(wb[sync.ANALYZE_SHEET])
    assert sheet[0]["assess_qid"] == "crc_2.0_public-Q00000001"
    assert sheet[0]["answer_type"] == "count"
    assert json.loads(sheet[0]["gold_answer"]) == {"value": 10, "n": 10}
    assert sheet[0]["gold_script"] == "analyze_bank/gold_standard/crc_2.0_public/crc_2.0_public-H00000001.py"
    assert sync.check_analyze_sheet(assess, sheet) == []


def test_analyze_sheet_check_catches_drift(analyze_gold) -> None:
    assess = sync.read_rows(_sheet([_clear_row(), _ambiguous_row()]))
    wb = openpyxl.Workbook()
    sync.write_analyze_sheet(wb, assess)
    sheet = sync.read_rows(wb[sync.ANALYZE_SHEET])

    stale = [dict(sheet[0], gold_answer=json.dumps({"value": 11, "n": 11}))]
    assert sync.check_analyze_sheet(assess, stale) == [
        "crc_2.0_public-H00000001: analyze sheet gold_answer differs from the analyze gold bank"]
    assert sync.check_analyze_sheet(assess, []) == [
        "crc_2.0_public-H00000001: in the analyze gold bank but not on the analyze sheet"]

    analyze_gold["cqf"] = _analyze_gold(text="How many patients were treated?")
    problems = sync.check_analyze_sheet(assess, sheet)
    assert "crc_2.0_public-H00000001: text differs from its assess version crc_2.0_public-Q00000001" in problems

    analyze_gold["cqf"] = _analyze_gold()
    no_link = sync.read_rows(_sheet([_clear_row(analyze_id=None)]))
    assert "crc_2.0_public-Q00000001: clear question with no analyze_id" in sync.check_analyze_sheet(no_link, sheet)
