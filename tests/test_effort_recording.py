"""Every run records the reasoning effort it used, or that none was set."""

from __future__ import annotations

from clin_genomic_analysis_benchmark.agent.orchestrator import _agent_provenance
from clin_genomic_analysis_benchmark.assess.backends import (
    BackendConfig,
    _base_provenance,
    request_effort,
)
from clin_genomic_analysis_benchmark.scoring.report import assess_effort_text


def test_request_effort_reads_each_request_format():
    assert request_effort({"output_config": {"effort": "medium"}}) == {
        "effort_level": "medium", "effort_source": "params.output_config.effort"}
    assert request_effort({"reasoning_effort": "high"}) == {
        "effort_level": "high", "effort_source": "params.reasoning_effort"}
    assert request_effort({"reasoning": {"effort": "low", "summary": "auto"}}) == {
        "effort_level": "low", "effort_source": "params.reasoning.effort"}
    assert request_effort({}) == {
        "effort_level": None, "effort_source": "provider_default_not_sent"}


def test_opus_and_haiku_without_effort_record_the_documented_medium():
    endpoint = "ai_gateway_model_services_prod.team_project.team_project-claude-opus-5-5"
    for model in (endpoint, "claude-haiku-5-5", "claude-haiku-5-5@20261101"):
        assert request_effort({}, model) == {
            "effort_level": "medium",
            "effort_source": "anthropic_documented_default_not_sent"}
    # An explicit effort still wins, and other models stay unknown.
    assert request_effort({"output_config": {"effort": "high"}}, endpoint)["effort_level"] == "high"
    assert request_effort({}, "meta/muse-ember-1.0")["effort_level"] is None
    # A manifest written before effort was recorded: derived from model and params.
    text = assess_effort_text({"model": endpoint, "params": {}})
    assert text.startswith("`medium` (Anthropic's documented default")


def test_assess_provenance_and_scorecard_state_the_effort():
    config = BackendConfig(provider="vertex-openai", model="google/gemini-4-neon",
                           params={"reasoning_effort": "medium"})
    provenance = _base_provenance(config)
    assert provenance["effort_level"] == "medium"
    assert assess_effort_text(provenance) == "`medium` (request `params.reasoning_effort`)"
    # A manifest from before effort was recorded separately: derived from params.
    assert assess_effort_text({"params": {}}).startswith("not set in the request")


def test_antigravity_effort_variants_include_xhigh_and_max():
    for variant in ("xhigh", "max", "medium"):
        provenance = _agent_provenance(
            "bash adapters/antigravity_gemini/run.sh",
            environ={"AGY_MODEL": f"gemini-4-neon-{variant}"},
        )
        assert provenance["effort_level"] == variant
        assert provenance["effort_source"] == "AGY_MODEL_variant"
