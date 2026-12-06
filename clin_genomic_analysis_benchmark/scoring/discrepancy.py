"""Per-answer-type discrepancy scoring.

Bands map to points:
  ACCURATE (≤5% rel diff / correct bucket / exact match) → 2 pts
  MINOR    (5–15% rel diff / off by one bucket)          → 1 pt
  MAJOR    (>15% rel diff / wrong bucket / wrong cat)    → 0 pts
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class Band(Enum):
    ACCURATE = "accurate"
    MINOR = "minor"
    MAJOR = "major"


_POINTS = {Band.ACCURATE: 2, Band.MINOR: 1, Band.MAJOR: 0}


def points(band: Band) -> int:
    return _POINTS[band]


@dataclass
class DiscrepancyResult:
    band: Band
    points: int
    metric: str                # "relative_pct" | "log_ratio_pct" | "pvalue_bucket" | "exact_match"
    metric_value: Optional[float]
    explanation: str


# ----- thresholds (overridable via scoring_configs/default.yaml later) -----

_ACC_THRESH = 0.05
_MIN_THRESH = 0.15


def _safe_float(x) -> Optional[float]:
    try:
        f = float(x)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def score_count(agent: dict, gold: dict, *, accurate_threshold: float = _ACC_THRESH,
                minor_threshold: float = _MIN_THRESH) -> DiscrepancyResult:
    return _score_relative(agent.get("value"), gold.get("value"),
                           accurate_threshold, minor_threshold)


def score_proportion(agent: dict, gold: dict, *, mode: str = "relative",
                     accurate_threshold: float = _ACC_THRESH,
                     minor_threshold: float = _MIN_THRESH) -> DiscrepancyResult:
    a = _safe_float(agent.get("value"))
    g = _safe_float(gold.get("value"))
    if a is None or g is None:
        return DiscrepancyResult(Band.MAJOR, 0, "relative_pct", None,
                                 f"missing value (agent={agent.get('value')!r}, gold={gold.get('value')!r})")
    if mode == "absolute_pp":
        diff = abs(a - g)
        # treat thresholds as absolute proportion points (e.g. 0.05 = 5 pp)
        band = (Band.ACCURATE if diff <= accurate_threshold
                else Band.MINOR if diff <= minor_threshold
                else Band.MAJOR)
        return DiscrepancyResult(band, _POINTS[band], "absolute_pp", diff,
                                 f"|{a:.4f} - {g:.4f}| = {diff:.4f}")
    # relative
    return _score_relative(a, g, accurate_threshold, minor_threshold)


def score_median_with_ci(agent: dict, gold: dict, *, accurate_threshold: float = _ACC_THRESH,
                         minor_threshold: float = _MIN_THRESH) -> DiscrepancyResult:
    """Score median by relative %."""
    return _score_relative(agent.get("value"), gold.get("value"),
                           accurate_threshold, minor_threshold)


def score_ratio_log(agent: dict, gold: dict, *, accurate_threshold: float = _ACC_THRESH,
                    minor_threshold: float = _MIN_THRESH) -> DiscrepancyResult:
    """Score HR/OR by relative % difference on the log scale.

    metric = |log(a) - log(g)| / |log(g)|. When the gold is within the accurate
    threshold of 1 (|log g| < log(1 + accurate_threshold)), the relative metric
    degenerates, so the absolute log difference is compared with log(1 + threshold).
    """
    a = _safe_float(agent.get("value"))
    g = _safe_float(gold.get("value"))
    if a is None or g is None or a <= 0 or g <= 0:
        return DiscrepancyResult(Band.MAJOR, 0, "log_ratio_pct", None,
                                 f"missing or non-positive value (agent={agent.get('value')!r}, gold={gold.get('value')!r})")
    log_a = math.log(a)
    log_g = math.log(g)
    denom = abs(log_g)
    if denom < math.log(1.0 + accurate_threshold):
        # gold is HR ≈ 1; use absolute log difference vs log(1+threshold)
        diff = abs(log_a - log_g)
        ref = math.log(1.0 + accurate_threshold)
        band = (Band.ACCURATE if diff <= ref
                else Band.MINOR if diff <= math.log(1.0 + minor_threshold)
                else Band.MAJOR)
        return DiscrepancyResult(band, _POINTS[band], "log_ratio_abs", diff,
                                 f"|log({a:.4f}) - log({g:.4f})| = {diff:.4f}; gold log≈0")
    diff = abs(log_a - log_g) / denom
    band = (Band.ACCURATE if diff <= accurate_threshold
            else Band.MINOR if diff <= minor_threshold
            else Band.MAJOR)
    return DiscrepancyResult(band, _POINTS[band], "log_ratio_pct", diff,
                             f"|log({a:.4f}) - log({g:.4f})| / |log({g:.4f})| = {diff:.3%}")


_PVALUE_BUCKETS = [0.001, 0.01, 0.05, 1.01]   # last sentinel covers >= 0.05
_PVALUE_BUCKET_NAMES = ["<0.001", "<0.01", "<0.05", "≥0.05"]


def _pvalue_bucket(p: float) -> int:
    for i, edge in enumerate(_PVALUE_BUCKETS):
        if p < edge:
            return i
    return len(_PVALUE_BUCKETS) - 1


def score_pvalue_bucket(agent: dict, gold: dict) -> DiscrepancyResult:
    a = _safe_float(agent.get("value"))
    g = _safe_float(gold.get("value"))
    if a is None or g is None:
        return DiscrepancyResult(Band.MAJOR, 0, "pvalue_bucket", None,
                                 f"missing value (agent={agent.get('value')!r}, gold={gold.get('value')!r})")
    a = max(0.0, min(1.0, a))
    g = max(0.0, min(1.0, g))
    ba = _pvalue_bucket(a)
    bg = _pvalue_bucket(g)
    diff = abs(ba - bg)
    band = (Band.ACCURATE if diff == 0
            else Band.MINOR if diff == 1
            else Band.MAJOR)
    return DiscrepancyResult(
        band, _POINTS[band], "pvalue_bucket", float(diff),
        f"agent_p={a:.4g} → {_PVALUE_BUCKET_NAMES[ba]}; gold_p={g:.4g} → {_PVALUE_BUCKET_NAMES[bg]}",
    )


def score_categorical(agent: dict, gold: dict) -> DiscrepancyResult:
    a = (agent.get("value") or "").strip().lower()
    g = (gold.get("value") or "").strip().lower()
    if not a or not g:
        return DiscrepancyResult(Band.MAJOR, 0, "exact_match", None,
                                 f"missing value (agent={agent.get('value')!r}, gold={gold.get('value')!r})")
    band = Band.ACCURATE if a == g else Band.MAJOR
    return DiscrepancyResult(band, _POINTS[band], "exact_match", 0.0 if band == Band.ACCURATE else 1.0,
                             f"agent={agent.get('value')!r} {'==' if band == Band.ACCURATE else '!='} gold={gold.get('value')!r}")


_QUOTE_NOTE = "; surrounding quotes removed from the answer's labels before matching"


def _strip_label_quotes(labels: dict) -> tuple[dict, bool]:
    """Remove one pair of surrounding double quotes from each label.

    An answer typed by hand as JSON inside a string (Antigravity's finish tool)
    can carry them: ``"\\"Grade group 1\\""``. Returns the labels and whether any
    changed; nothing changes if stripping would merge two labels."""
    out: dict = {}
    changed = False
    for key, value in labels.items():
        bare = (key[1:-1] if isinstance(key, str) and len(key) >= 2
                and key[0] == key[-1] == '"' else key)
        if bare in out:
            return labels, False
        changed = changed or bare != key
        out[bare] = value
    return out, changed


_SPACE_NOTE = "; whitespace differences in the answer's labels ignored when matching"


def _match_labels_ignoring_space(labels: dict, gold_labels) -> tuple[dict, bool]:
    """Rename labels that equal a gold label once all whitespace is removed.

    Scorer v7 (PI decision, 2026-12-06): 'TPS < 50%' matches 'TPS <50%'.
    Nothing changes unless every label then matches a distinct gold label."""
    def squash(value) -> str:
        return "".join(str(value).split())

    gold_by_key: dict = {}
    for key in gold_labels:
        if squash(key) in gold_by_key:
            return labels, False
        gold_by_key[squash(key)] = key
    renamed = {}
    for key, value in labels.items():
        target = gold_by_key.get(squash(key))
        if target is None or target in renamed:
            return labels, False
        renamed[target] = value
    return renamed, renamed.keys() != labels.keys()


def score_categorical_distribution(agent: dict, gold: dict, *, mode: str = "relative",
                                   accurate_threshold: float = _ACC_THRESH,
                                   minor_threshold: float = _MIN_THRESH) -> DiscrepancyResult:
    """Score a categorical-frequency distribution by per-category max deviation.

    The band of the worst-fitting category determines the answer's band, so an
    agent cannot hide a wrong small-category estimate behind correct big ones.
    Agent and gold must have identical category key sets; missing or extra keys
    are MAJOR. Per-category comparison uses the same `relative` (default) or
    `absolute_pp` mode as `score_proportion`. One pair of surrounding double
    quotes on an agent label is removed first (noted in the explanation).
    """
    a_dist = agent.get("proportions_by_category")
    g_dist = gold.get("proportions_by_category")
    if not isinstance(a_dist, dict) or not isinstance(g_dist, dict) or not a_dist or not g_dist:
        return DiscrepancyResult(Band.MAJOR, 0, "missing_distribution", None,
                                 f"missing proportions_by_category (agent={a_dist!r}, gold={g_dist!r})")
    a_dist, unquoted = _strip_label_quotes(a_dist)
    note = _QUOTE_NOTE if unquoted else ""
    if set(a_dist) != set(g_dist):
        a_dist, respaced = _match_labels_ignoring_space(a_dist, g_dist)
        note += _SPACE_NOTE if respaced else ""
    if set(a_dist.keys()) != set(g_dist.keys()):
        only_a = set(a_dist) - set(g_dist)
        only_g = set(g_dist) - set(a_dist)
        return DiscrepancyResult(Band.MAJOR, 0, "category_key_mismatch", None,
                                 f"category keys differ (agent_only={sorted(only_a)}, "
                                 f"gold_only={sorted(only_g)}){note}")
    worst_band = Band.ACCURATE
    worst_diff = 0.0
    worst_cat = None
    for cat in g_dist:
        sub = score_proportion({"value": a_dist[cat]}, {"value": g_dist[cat]},
                               mode=mode,
                               accurate_threshold=accurate_threshold,
                               minor_threshold=minor_threshold)
        if _POINTS[sub.band] < _POINTS[worst_band]:
            worst_band = sub.band
            worst_diff = sub.metric_value if sub.metric_value is not None else worst_diff
            worst_cat = cat
        elif sub.metric_value is not None and sub.metric_value > worst_diff:
            worst_diff = sub.metric_value
            if worst_cat is None:
                worst_cat = cat
    metric = "max_per_category_absolute_pp" if mode == "absolute_pp" else "max_per_category_relative_pct"
    if worst_cat is None:
        explanation = "all categories within accurate threshold"
    else:
        explanation = (f"worst category {worst_cat!r}: agent={a_dist[worst_cat]!r} "
                       f"gold={g_dist[worst_cat]!r} ({metric}={worst_diff:.3%})")
    return DiscrepancyResult(worst_band, _POINTS[worst_band], metric, worst_diff,
                             explanation + note)


def score_model_terms(agent: dict, gold: dict, *, accurate_threshold: float = _ACC_THRESH,
                      minor_threshold: float = _MIN_THRESH) -> DiscrepancyResult:
    """Score every term of a multivariable model (hazard or odds ratios).

    Each term is scored like a single hazard or odds ratio (``score_ratio_log``)
    and the worst-fitting term sets the band, as for categorical distributions,
    so a wrongly derived covariate cannot hide behind correct terms. Agent and
    gold must name exactly the same terms; missing or extra terms are MAJOR.
    One pair of surrounding double quotes on an agent term name is removed first.
    """
    a_terms = agent.get("terms")
    g_terms = gold.get("terms")
    if not isinstance(a_terms, dict) or not isinstance(g_terms, dict) or not a_terms or not g_terms:
        return DiscrepancyResult(Band.MAJOR, 0, "missing_terms", None,
                                 f"missing terms (agent={a_terms!r}, gold={g_terms!r})")
    a_terms, unquoted = _strip_label_quotes(a_terms)
    note = _QUOTE_NOTE if unquoted else ""
    if set(a_terms) != set(g_terms):
        a_terms, respaced = _match_labels_ignoring_space(a_terms, g_terms)
        note += _SPACE_NOTE if respaced else ""
    if set(a_terms) != set(g_terms):
        only_a = set(a_terms) - set(g_terms)
        only_g = set(g_terms) - set(a_terms)
        return DiscrepancyResult(Band.MAJOR, 0, "term_key_mismatch", None,
                                 f"term names differ (agent_only={sorted(only_a)}, "
                                 f"gold_only={sorted(only_g)}){note}")
    worst: Optional[tuple[str, DiscrepancyResult]] = None
    for name in g_terms:
        a_term = a_terms[name] if isinstance(a_terms[name], dict) else {}
        sub = score_ratio_log(a_term, g_terms[name], accurate_threshold=accurate_threshold,
                              minor_threshold=minor_threshold)
        if (worst is None or _POINTS[sub.band] < _POINTS[worst[1].band]
                or (_POINTS[sub.band] == _POINTS[worst[1].band]
                    and (sub.metric_value or 0.0) > (worst[1].metric_value or 0.0))):
            worst = (name, sub)
    name, res = worst
    return DiscrepancyResult(res.band, res.points, "worst_term_" + res.metric, res.metric_value,
                             f"worst term {name!r}: {res.explanation}{note}")


def _score_relative(a, g, accurate_threshold: float, minor_threshold: float) -> DiscrepancyResult:
    af = _safe_float(a)
    gf = _safe_float(g)
    if af is None or gf is None:
        return DiscrepancyResult(Band.MAJOR, 0, "relative_pct", None,
                                 f"missing value (agent={a!r}, gold={g!r})")
    if gf == 0:
        # If gold is exactly 0, treat any nonzero answer as MAJOR; equal as ACCURATE
        if af == 0:
            return DiscrepancyResult(Band.ACCURATE, 2, "relative_pct", 0.0, "both zero")
        return DiscrepancyResult(Band.MAJOR, 0, "relative_pct", float("inf"),
                                 f"gold is 0 but agent is {af}")
    diff = abs(af - gf) / abs(gf)
    band = (Band.ACCURATE if diff <= accurate_threshold
            else Band.MINOR if diff <= minor_threshold
            else Band.MAJOR)
    return DiscrepancyResult(band, _POINTS[band], "relative_pct", diff,
                             f"|{af} - {gf}| / |{gf}| = {diff:.3%}")


SCORERS = {
    "count": score_count,
    "proportion": score_proportion,
    "median_with_ci": score_median_with_ci,
    "hazard_ratio_with_ci": score_ratio_log,
    "odds_ratio_with_ci": score_ratio_log,
    "pvalue": score_pvalue_bucket,
    "categorical": score_categorical,
    "categorical_distribution": score_categorical_distribution,
    "cox_model_terms": score_model_terms,
    "logistic_model_terms": score_model_terms,
}


def score_analysis(*, agent_answer: dict, gold_answer: dict, answer_type: str,
                   options: Optional[dict] = None) -> DiscrepancyResult:
    """Dispatch to the right scorer for the given answer_type.

    Special case — when the gold answer carries `unanswerable: true`, the
    estimand is structurally unidentifiable on the supplied cohort. Agents
    that explicitly set `unanswerable: true` are credited as ACCURATE; all
    other answers are MAJOR, even if their value matches the gold placeholder.
    A placeholder match does not establish that the agent recognised the
    estimand cannot be computed. The score driver routes these questions here
    without its answer_type check, so the flag alone decides the band.
    """
    options = options or {}
    if gold_answer.get("unanswerable") is True:
        agent_unans = agent_answer.get("unanswerable") is True
        if agent_unans:
            return DiscrepancyResult(Band.ACCURATE, _POINTS[Band.ACCURATE],
                                     "unanswerable_match", 0.0,
                                     "agent flagged unanswerable; gold also unanswerable")
        return DiscrepancyResult(Band.MAJOR, _POINTS[Band.MAJOR],
                                 "unanswerable_mismatch", None,
                                 f"gold is unanswerable (sample-size); agent returned value={agent_answer.get('value')!r}")
    fn = SCORERS.get(answer_type)
    if fn is None:
        return DiscrepancyResult(Band.MAJOR, 0, "unknown_type", None,
                                 f"unknown answer_type: {answer_type}")
    # `proportion` and `categorical_distribution` accept a `mode` kwarg
    if answer_type in ("proportion", "categorical_distribution"):
        return fn(agent_answer, gold_answer, **options)
    return fn(agent_answer, gold_answer)
