"""Scorer v6: quoted labels and one-term model answers (PI decisions, 2026-12-05)."""

from __future__ import annotations

from types import SimpleNamespace

from clin_genomic_analysis_benchmark.scoring import discrepancy as disc
from clin_genomic_analysis_benchmark.scoring import driver


def test_surrounding_quotes_on_category_labels_are_removed():
    gold = {"proportions_by_category": {"Grade group 1": 0.4, "CDKN2A": 0.6}}
    agent = {"proportions_by_category": {'"Grade group 1"': 0.4, "CDKN2A": 0.6}}
    result = disc.score_categorical_distribution(agent, gold)
    assert result.band == disc.Band.ACCURATE
    assert "surrounding quotes removed" in result.explanation
    # Clean labels carry no note; a wrong label still fails.
    assert "quotes" not in disc.score_categorical_distribution(gold, gold).explanation
    wrong = {"proportions_by_category": {'"Grade group 2"': 0.4, "CDKN2A": 0.6}}
    assert disc.score_categorical_distribution(wrong, gold).band == disc.Band.MAJOR


def test_quotes_are_kept_when_removing_them_would_merge_labels():
    labels = {'"A"': 0.5, "A": 0.5}
    assert disc._strip_label_quotes(labels) == (labels, False)
    # Only one pair comes off, and single quotes are left alone.
    assert disc._strip_label_quotes({'""A""': 1, "'B'": 2}) == ({'"A"': 1, "'B'": 2}, True)


def test_surrounding_quotes_on_term_names_are_removed():
    term = {"value": 1.5, "ci_low": 1.1, "ci_high": 2.0, "p_value": 0.01}
    result = disc.score_model_terms({"terms": {'"age_per_10y"': term}},
                                    {"terms": {"age_per_10y": term}})
    assert result.band == disc.Band.ACCURATE
    assert "surrounding quotes removed" in result.explanation


def _gold_q(answer_type, gold_answer):
    return SimpleNamespace(
        classification="unambiguous",
        gold_answer=SimpleNamespace(model_dump=lambda exclude_none=True: gold_answer),
        analysis_spec=SimpleNamespace(expected_answer_type=answer_type),
        id="c-Q1",
    )


def _qrun(answer_type, answer):
    return {"question_id": "c-Q1", "cohort": "c", "category": 1,
            "analyze": {"success": True, "result": {"answer_type": answer_type, "answer": answer}}}


def test_one_term_model_answer_is_scored_as_the_single_ratio():
    gold = _gold_q("odds_ratio_with_ci", {"value": 0.42, "ci_low": 0.27, "ci_high": 0.64,
                                          "p_value": 6e-5, "n_total": 475})
    one_term = _qrun("logistic_model_terms", {"n_total": 475, "n_events": 321, "terms": {
        "neoadjuvant": {"value": 0.42, "ci_low": 0.27, "ci_high": 0.64, "p_value": 6e-5}}})
    score = driver._score_analyze_question(one_term, gold, {})
    assert score.analysis.band == disc.Band.ACCURATE
    assert "one-term logistic_model_terms answer, scored as odds_ratio_with_ci" in score.analysis.explanation

    # Two terms, or the wrong model family, still count as a type mismatch.
    two = _qrun("logistic_model_terms", {"terms": {"a": {"value": 0.42}, "b": {"value": 1.0}}})
    assert driver._score_analyze_question(two, gold, {}).analysis.metric == "answer_type_mismatch"
    cox = _qrun("cox_model_terms", {"terms": {"a": {"value": 0.42}}})
    assert driver._score_analyze_question(cox, gold, {}).analysis.metric == "answer_type_mismatch"

    hr_gold = _gold_q("hazard_ratio_with_ci", {"value": 2.0, "ci_low": 1.5, "ci_high": 2.6,
                                               "p_value": 0.001, "n_total": 100, "n_events": 40})
    one_cox = _qrun("cox_model_terms", {"n_total": 100, "n_events": 40, "terms": {
        "x": {"value": 2.0, "ci_low": 1.5, "ci_high": 2.6, "p_value": 0.001}}})
    assert driver._score_analyze_question(one_cox, hr_gold, {}).analysis.band == disc.Band.ACCURATE


def test_v7_labels_match_ignoring_whitespace():
    gold = {"proportions_by_category": {"Ever-smoker, TPS <50%": 0.4, "Never-smoker, TPS <50%": 0.6}}
    agent = {"proportions_by_category": {"Ever-smoker, TPS < 50%": 0.4, "Never-smoker,TPS <50%": 0.6}}
    result = disc.score_categorical_distribution(agent, gold)
    assert result.band == disc.Band.ACCURATE
    assert "whitespace differences" in result.explanation
    # Labels that differ in more than spacing still fail, and two agent labels that
    # collapse onto one gold label are not merged.
    wrong = {"proportions_by_category": {"Ever-smoker, TPS < 49%": 0.4, "Never-smoker, TPS <50%": 0.6}}
    assert disc.score_categorical_distribution(wrong, gold).band == disc.Band.MAJOR
    assert disc._match_labels_ignoring_space({"a b": 1, "ab": 2}, ["ab", "c"]) == ({"a b": 1, "ab": 2}, False)
    term = {"value": 1.5, "ci_low": 1.1, "ci_high": 2.0, "p_value": 0.01}
    assert disc.score_model_terms({"terms": {"age per 10y": term}},
                                  {"terms": {"age per10y": term}}).band == disc.Band.ACCURATE
