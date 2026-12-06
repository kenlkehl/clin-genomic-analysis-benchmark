"""Tests for the Codex + Qwen on vLLM adapter (a thin wrapper of codex_vllm_gemma4)."""

from __future__ import annotations

import importlib.util

import pytest

from clin_genomic_analysis_benchmark.agent.isolation import require_supported_adapter
from clin_genomic_analysis_benchmark.agent.orchestrator import _agent_provenance

_spec = importlib.util.spec_from_file_location("codex_vllm_qwen_adapter",
                                               "adapters/codex_vllm_qwen/adapter.py")
qwen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qwen)

COMMAND = "bash adapters/codex_vllm_qwen/run.sh"


def test_adapter_is_registered_and_overrides_the_shared_implementation(monkeypatch):
    assert require_supported_adapter(COMMAND) == "codex_vllm_qwen"
    for name in ("VLLM_MODEL", "CODEX_MODEL", "VLLM_BASE_URL", "VLLM_CONTEXT_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    assert qwen._model() == "Qwen/Qwen4-35B-A3B-FP8"
    assert qwen._base_url() == "http://camus.dfci.harvard.edu:8000/v1"
    assert qwen._context_window() == 987_904
    assert qwen._provider_override("name", qwen.PROVIDER_DISPLAY_NAME) == [
        "-c", 'model_providers.local_vllm_qwen.name="Local vLLM (Qwen)"']
    # The Gemma adapter keeps its own identity.
    from adapters.codex_vllm_gemma4 import adapter as gemma
    assert gemma.PROVIDER_NAME == "local_vllm_gemma4"
    assert gemma.REASONING_EFFORTS == ("low", "medium", "high")


def test_qwen_efforts_follow_the_server(monkeypatch):
    for effort in ("high", "xhigh", "low", "none"):
        monkeypatch.setenv("VLLM_REASONING_EFFORT", effort)
        assert qwen._reasoning_effort() == effort
    monkeypatch.setenv("VLLM_REASONING_EFFORT", "medium")
    with pytest.raises(RuntimeError, match="none, low, high, xhigh"):
        qwen._reasoning_effort()


def test_provenance_names_qwen_and_records_effort():
    provenance = _agent_provenance(COMMAND, environ={
        "VLLM_BASE_URL": "http://camus.dfci.harvard.edu:8000/v1",
        "VLLM_MODEL": "Qwen/Qwen4-35B-A3B-FP8",
        "VLLM_REASONING_EFFORT": "high",
        "VLLM_TOKEN": "must-not-appear",
    })
    assert provenance["adapter"] == "codex_vllm_qwen"
    assert provenance["provider"] == "local_vllm_qwen"
    assert provenance["tool_call_compatibility"] == "server_parsed_pass_through_bridge"
    assert provenance["context_window_tokens"] == 987_904
    assert (provenance["effort_level"], provenance["effort_source"]) == ("high", "VLLM_REASONING_EFFORT")
    assert "must-not-appear" not in str(provenance)
    gemma = _agent_provenance("bash adapters/codex_vllm_gemma4/run.sh", environ={})
    assert (gemma["provider"], gemma["model"], gemma["context_window_tokens"]) == (
        "local_vllm_gemma4", "gemma4-31b", 262_144)


def test_both_vllm_adapters_disable_web_search_and_pass_reasoning_back(monkeypatch):
    from adapters.codex_vllm_gemma4 import adapter as gemma
    assert qwen.EXTRA_CODEX_CONFIG == gemma.EXTRA_CODEX_CONFIG == ('web_search="disabled"',)
    for command in (COMMAND, "bash adapters/codex_vllm_gemma4/run.sh"):
        provenance = _agent_provenance(command, environ={})
        assert provenance["codex_web_search"] == "disabled"
        assert provenance["reasoning_history"] == "passed_to_codex"
        off = _agent_provenance(command, environ={"VLLM_PRESERVE_REASONING": "0"})
        assert off["reasoning_history"] == "dropped_by_bridge"
    monkeypatch.delenv("VLLM_PRESERVE_REASONING", raising=False)
    assert gemma._bridge_config().preserve_reasoning is True
    monkeypatch.setenv("VLLM_PRESERVE_REASONING", "0")
    assert gemma._bridge_config().preserve_reasoning is False
