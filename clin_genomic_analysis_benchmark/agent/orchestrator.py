"""Run the analyze task: an agent computes each gold-unambiguous question.

The assess task is a separate, agent-free prompt (see ``assess/``). Analyze
runs only on questions whose gold says every component is clear, so the
harness reads the gold bank's classifications to choose them; the agent sees
only the public question.

Writes per-question artifacts under runs/<agent_name>/<run_id>/per_question/<cohort>/<qid>/.
Builds a per-run manifest.json with agent_cmd, run start/end, env (no secrets).
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import socket
import tomllib
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..cohorts import Cohort, resolve_cohorts
from ..config import BANK_HARDER, BANK_SHARED, RUNS_DIR, TimeoutConfig, settings
from ..instructions import rulebook_provenance
from ..questions import io as q_io
from ..questions.schema import PublicQuestion
from ..utils.jsonio import atomic_write_json
from .agent_cli import AgentCli, resolve_agent_cli, summarize_agent_cli
from .contract import CONTRACT_VERSION
from .isolation import (
    audit_agent_artifacts,
    require_supported_adapter,
    run_isolation_preflight,
    sandbox_backend_provenance,
)
from .runner import AgentInvocation, invoke

logger = logging.getLogger(__name__)

TASK = "analyze"

_ANALYZE_INSTRUCTIONS = (
    "This question has been reviewed and is fully specified. Compute its answer from the "
    "cohort data files, following the benchmark's analyze instructions and conventions. "
    "Use Python (pandas/numpy/scipy/statsmodels/lifelines as needed). Return strictly: "
    "{\"answer_type\": \"count|proportion|median_with_ci|hazard_ratio_with_ci|odds_ratio_with_ci|pvalue|categorical|categorical_distribution|cox_model_terms|logistic_model_terms\", "
    "\"answer\": {<typed fields>}, \"methods\": \"...\", \"supporting_evidence\": {...}}."
)


@dataclass
class QuestionRun:
    question_id: str
    cohort: str
    category: int
    analyze: Optional[dict] = None          # serialised AgentInvocation
    error: Optional[str] = None


@dataclass
class RunManifest:
    task: str
    agent_cmd: str
    agent_name: str
    run_id: str
    started_at: str
    ended_at: Optional[str]
    host: str
    platform: str
    cohorts: list[str]
    n_questions: int
    n_completed: int
    agent_provenance: dict
    rulebook: dict
    integrity: dict
    settings: dict


_SAFE_AGENT_ENV_VARS = (
    "CLINGEN_CLAUDE_MODEL",
    "CLINGEN_CLAUDE_EFFORT",
    "CLAUDE_CODE_EFFORT_LEVEL",
    "CLAUDE_CODE_USE_VERTEX",
    "ANTHROPIC_VERTEX_PROJECT_ID",
    "CLOUD_ML_REGION",
    "ANTHROPIC_VERTEX_REGION",
    "ANTHROPIC_MODEL",
    "CODEX_MODEL",
    "CODEX_MODEL_PROVIDER",
    "CODEX_REASONING_EFFORT",
    "CODEX_PROFILE",
    "CODEX_SANDBOX_MODE",
    "VLLM_BASE_URL",
    "VLLM_MODEL",
    "VLLM_REQUEST_TIMEOUT_SECONDS",
    "VLLM_MAX_RETRIES",
    "VLLM_RETRY_BASE_SECONDS",
    "VLLM_MAX_RETRY_SLEEP_SECONDS",
    "VLLM_MAX_REQUESTS",
    "VLLM_CONTEXT_WINDOW",
    "VLLM_REASONING_EFFORT",
    "VLLM_PRESERVE_REASONING",
    "OPENCODE_AGENT",
    "OPENCODE_MAX_OUTPUT_TOKENS",
    "OPENCODE_MAX_ATTEMPTS",
    "OPENCODE_RETRY_BASE_SECONDS",
    "OPENCODE_REASONING_FALLBACK",
    "OPENCODE_AZURE_MODEL",
    "OPENCODE_AZURE_REASONING_EFFORT",
    "OPENCODE_AZURE_CONTEXT_WINDOW",
    "OPENCODE_AZURE_REQUEST_TIMEOUT_SECONDS",
    "OPENCODE_AZURE_MAX_RETRIES",
    "OPENCODE_AZURE_RETRY_BASE_SECONDS",
    "OPENCODE_AZURE_MAX_RETRY_SLEEP_SECONDS",
    "OPENCODE_AZURE_MAX_REQUESTS",
    "UNSLOTH_STUDIO_BASE_URL",
    "UNSLOTH_MODEL",
    "UNSLOTH_REQUEST_TIMEOUT_SECONDS",
    "UNSLOTH_MAX_RETRIES",
    "UNSLOTH_RETRY_BASE_SECONDS",
    "UNSLOTH_MAX_RETRY_SLEEP_SECONDS",
    "UNSLOTH_MAX_REQUESTS",
    "VERTEX_GEMMA_PROJECT_ID",
    "VERTEX_GEMMA_LOCATION",
    "VERTEX_GEMMA_MODEL",
    "VERTEX_GEMMA_REQUEST_TIMEOUT_SECONDS",
    "VERTEX_GEMMA_MAX_RETRIES",
    "VERTEX_GEMMA_RETRY_BASE_SECONDS",
    "VERTEX_GEMMA_MAX_RETRY_SLEEP_SECONDS",
    "VERTEX_GEMMA_MAX_OUTPUT_TOKENS",
    "VERTEX_GEMMA_MAX_REQUESTS",
    "VERTEX_GEMINI_PROJECT_ID",
    "VERTEX_GEMINI_LOCATION",
    "VERTEX_GEMINI_MODEL",
    "VERTEX_GEMINI_REASONING_EFFORT",
    "VERTEX_GEMINI_REQUEST_TIMEOUT_SECONDS",
    "VERTEX_GEMINI_MAX_RETRIES",
    "VERTEX_GEMINI_RETRY_BASE_SECONDS",
    "VERTEX_GEMINI_MAX_RETRY_SLEEP_SECONDS",
    "VERTEX_GEMINI_MAX_OUTPUT_TOKENS",
    "VERTEX_GEMINI_MAX_REQUESTS",
    "DATABRICKS_CLAUDE_ENDPOINT",
    "DATABRICKS_CLAUDE_REQUEST_TIMEOUT_SECONDS",
    "DATABRICKS_CLAUDE_MAX_REQUESTS",
    "DATABRICKS_CONFIG_PROFILE",
    "VERTEX_RESPONSES_PROJECT_ID",
    "VERTEX_RESPONSES_LOCATION",
    "VERTEX_RESPONSES_MODEL",
    "VERTEX_RESPONSES_REASONING_EFFORT",
    "VERTEX_RESPONSES_REQUEST_TIMEOUT_SECONDS",
    "VERTEX_RESPONSES_MAX_RETRIES",
    "VERTEX_RESPONSES_RETRY_BASE_SECONDS",
    "VERTEX_RESPONSES_MAX_RETRY_SLEEP_SECONDS",
    "VERTEX_RESPONSES_MAX_REQUESTS",
    "VERTEX_RESPONSES_CONTEXT_WINDOW",
    "AGY_MODEL",
    "AGY_EFFORT",
    "AGY_AGENT",
    "AGY_MODE",
    "AGY_GCP_PROJECT",
    "AGY_GCP_LOCATION",
    "AGY_USE_SANDBOX",
    "AGY_SKIP_PERMISSIONS",
    "AGY_PRINT_TIMEOUT",
    "AGY_PRINT_TIMEOUT_ANALYZE",
)


_ADAPTER_TIMEOUTS = {
    # This local model can spend several minutes on one generation and may make
    # multiple tool-calling turns before returning the result contract.
    "codex_qwen_3.6_35B_A3B_GGUF_Unsloth_q4bitxl": TimeoutConfig(analyze=7_200),
    "codex_qwen_3.6_27B_GGUF_Unsloth_q4bitxl": TimeoutConfig(analyze=7_200),
}


def _timeout_config_for_adapter(adapter_name: str) -> TimeoutConfig:
    """Return the default timeout, with narrow overrides for slow adapters."""
    return _ADAPTER_TIMEOUTS.get(adapter_name, settings().timeouts)


def _read_codex_config(path: Path) -> dict:
    """Read a Codex TOML layer, returning no data when it is unavailable."""
    try:
        config = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return config if isinstance(config, dict) else {}


def _codex_config_value(
    *,
    env: Mapping[str, str],
    env_var: str,
    config_key: str,
    profile_name: str | None,
    profile_config: dict,
    base_config: dict,
    default: str | None = None,
) -> tuple[str | None, str]:
    explicit = env.get(env_var, "").strip()
    if explicit:
        return explicit, env_var
    profile_value = profile_config.get(config_key)
    if profile_value is not None and str(profile_value).strip():
        return str(profile_value).strip(), f"codex_profile:{profile_name}"
    base_value = base_config.get(config_key)
    if base_value is not None and str(base_value).strip():
        return str(base_value).strip(), "codex_user_config"
    return default, "codex_default" if default is not None else "unresolved"


def _codex_provenance(
    *, agent_cmd: str, env: Mapping[str, str], read_user_config: bool
) -> dict | None:
    """Resolve effective Codex model settings without capturing credentials."""
    adapter_match = re.search(r"adapters/(codex_[^/\s\"']+)/", agent_cmd)
    if adapter_match is None:
        return None

    explicit_profile_name = env.get("CODEX_PROFILE", "").strip() or None
    base_config: dict = {}
    profile_config: dict = {}
    if read_user_config:
        codex_home_value = env.get("CODEX_HOME", "").strip()
        codex_home = (Path(codex_home_value).expanduser() if codex_home_value
                      else Path.home() / ".codex")
        base_config = _read_codex_config(codex_home / "config.toml")
    configured_profile = str(base_config.get("profile", "")).strip() or None
    profile_name = explicit_profile_name or configured_profile
    if read_user_config:
        if (profile_name
                and Path(profile_name).name == profile_name
                and profile_name not in {".", ".."}):
            profile_config = _read_codex_config(
                codex_home / f"{profile_name}.config.toml"
            )

    model, model_source = _codex_config_value(
        env=env,
        env_var="CODEX_MODEL",
        config_key="model",
        profile_name=profile_name,
        profile_config=profile_config,
        base_config=base_config,
    )
    provider, provider_source = _codex_config_value(
        env=env,
        env_var="CODEX_MODEL_PROVIDER",
        config_key="model_provider",
        profile_name=profile_name,
        profile_config=profile_config,
        base_config=base_config,
        default="openai",
    )
    effort, effort_source = _codex_config_value(
        env=env,
        env_var="CODEX_REASONING_EFFORT",
        config_key="model_reasoning_effort",
        profile_name=profile_name,
        profile_config=profile_config,
        base_config=base_config,
    )

    provenance = {
        "adapter": adapter_match.group(1),
        "provider": provider,
        "provider_source": provider_source,
        "model": model,
        "model_source": model_source,
        "effort_level": effort,
        "effort_supported": True,
        "effort_source": effort_source,
    }
    if adapter_match.group(1) == "codex_gpt":
        provenance["codex_web_search"] = "disabled"
    if profile_name:
        provenance["profile"] = profile_name
        provenance["profile_source"] = (
            "CODEX_PROFILE" if explicit_profile_name else "codex_user_config"
        )
    return provenance


def _vertex_gemma_provenance(
    *, agent_cmd: str, env: Mapping[str, str]
) -> dict | None:
    """Resolve the fixed Codex/Vertex Gemma adapter without user Codex config."""
    if "adapters/codex_vertex_gemma4_26b/" not in agent_cmd:
        return None
    model = env.get("VERTEX_GEMMA_MODEL", "").strip()
    project = env.get("VERTEX_GEMMA_PROJECT_ID", "").strip()
    location = env.get("VERTEX_GEMMA_LOCATION", "").strip()
    return {
        "adapter": "codex_vertex_gemma4_26b",
        "provider": "google_vertex_agent_platform",
        "provider_source": "adapter",
        "model": model or "google/gemma-4-26b-a4b-it-maas",
        "model_source": "VERTEX_GEMMA_MODEL" if model else "adapter_default",
        "effort_level": None,
        "effort_supported": False,
        "effort_source": "unsupported_by_model",
        "project_id": project or None,
        "project_id_source": (
            "VERTEX_GEMMA_PROJECT_ID" if project else "unresolved_required_setting"
        ),
        "region": location or "global",
        "region_source": (
            "VERTEX_GEMMA_LOCATION" if location else "adapter_default"
        ),
        "api_translation": "openai_responses_to_chat_completions",
        "authentication_boundary": "trusted_local_bridge",
        "context_window_tokens": 262_144,
    }


# Codex adapters for a vLLM server: (provider, default model, default URL,
# default context window, how tool calls reach Codex, Codex's hosted web search).
_CODEX_VLLM_ADAPTERS = {
    "codex_vllm_gemma4": ("local_vllm_gemma4", "gemma4-31b",
                          "http://camus.dfci.harvard.edu:8002/v1", 262_144,
                          "trusted_local_gemma4_parser_bridge", "disabled"),
    "codex_vllm_qwen": ("local_vllm_qwen", "Qwen/Qwen4-35B-A3B-FP8",
                        "http://camus.dfci.harvard.edu:8000/v1", 987_904,
                        "server_parsed_pass_through_bridge", "disabled"),
}


def _vllm_gemma_provenance(
    *, agent_cmd: str, env: Mapping[str, str]
) -> dict | None:
    """Resolve a Codex local-vLLM adapter (Gemma 4 or Qwen) without user Codex config."""
    adapter = next((name for name in _CODEX_VLLM_ADAPTERS
                    if f"adapters/{name}/" in agent_cmd), None)
    if adapter is None:
        return None
    provider, default_model, default_url, default_window, tool_calls, web_search = (
        _CODEX_VLLM_ADAPTERS[adapter])
    model = (
        env.get("VLLM_MODEL", "").strip()
        or env.get("CODEX_MODEL", "").strip()
        or default_model
    )
    base_url = (
        env.get("VLLM_BASE_URL", "").strip()
        or default_url
    ).rstrip("/")
    if not base_url.endswith("/v1"):
        base_url += "/v1"
    context_window = env.get("VLLM_CONTEXT_WINDOW", "").strip()
    effort = env.get("VLLM_REASONING_EFFORT", "").strip().lower()
    return {
        "adapter": adapter,
        "provider": provider,
        "provider_source": "adapter",
        "model": model,
        "model_source": (
            "VLLM_MODEL"
            if env.get("VLLM_MODEL", "").strip()
            else "CODEX_MODEL"
            if env.get("CODEX_MODEL", "").strip()
            else "adapter_default"
        ),
        # The bridge adds VLLM_REASONING_EFFORT to every request; unset, Codex
        # sends none for these models and the server's default applies.
        "effort_level": effort or None,
        "effort_supported": bool(effort),
        "effort_source": "VLLM_REASONING_EFFORT" if effort else "adapter_unset",
        "base_url": base_url,
        "base_url_source": (
            "VLLM_BASE_URL"
            if env.get("VLLM_BASE_URL", "").strip()
            else "adapter_default"
        ),
        "wire_api": "responses",
        "tool_call_compatibility": tool_calls,
        "codex_web_search": web_search,
        # Whether the bridge passes reasoning items to Codex (which sends them
        # back), the default since 2026-12-06, or drops them as earlier runs did.
        "reasoning_history": (
            "dropped_by_bridge"
            if env.get("VLLM_PRESERVE_REASONING", "").strip().lower() in {"0", "false", "no", "off"}
            else "passed_to_codex"),
        "authentication_boundary": "trusted_local_bridge",
        "context_window_tokens": int(context_window) if context_window else default_window,
        "context_window_source": (
            "VLLM_CONTEXT_WINDOW" if context_window else "adapter_default"
        ),
    }


def _opencode_azure_gpt_provenance(
    *, agent_cmd: str, env: Mapping[str, str]
) -> dict | None:
    """Resolve the OpenCode/Azure OpenAI GPT adapter."""
    adapter = "opencode_azure_gpt"
    if f"adapters/{adapter}/" not in agent_cmd:
        return None
    model = env.get("OPENCODE_AZURE_MODEL", "").strip()
    effort = env.get("OPENCODE_AZURE_REASONING_EFFORT", "").strip().lower()
    endpoint = env.get("AZURE_OPENAI_ENDPOINT", "").strip().rstrip("/")
    if endpoint and not endpoint.endswith("/openai/v1"):
        endpoint += "/openai/v1"
    agent = env.get("OPENCODE_AGENT", "").strip()
    output_tokens = env.get("OPENCODE_MAX_OUTPUT_TOKENS", "").strip()
    context_window = env.get("OPENCODE_AZURE_CONTEXT_WINDOW", "").strip()
    return {
        "adapter": adapter,
        "client": "opencode",
        "provider": "azure",
        "provider_source": "adapter",
        "model": model or None,
        "model_source": (
            "OPENCODE_AZURE_MODEL" if model else "unresolved_required_setting"
        ),
        "effort_level": effort or None,
        "effort_supported": True,
        "effort_source": (
            "OPENCODE_AZURE_REASONING_EFFORT" if effort else "model_default"
        ),
        "base_url": endpoint or None,
        "base_url_source": (
            "AZURE_OPENAI_ENDPOINT" if endpoint else "unresolved_required_setting"
        ),
        "wire_api": "responses",
        "authentication_boundary": "trusted_local_bridge",
        "context_window_tokens": int(context_window) if context_window else 272_000,
        "context_window_source": (
            "OPENCODE_AZURE_CONTEXT_WINDOW" if context_window else "adapter_default"
        ),
        "max_output_tokens": int(output_tokens) if output_tokens else 128_000,
        "agent_profile": agent or "build",
        "agent_profile_source": "OPENCODE_AGENT" if agent else "adapter_default",
    }


def _opencode_vllm_gemma_provenance(
    *, agent_cmd: str, env: Mapping[str, str]
) -> dict | None:
    """Resolve the OpenCode/local-vLLM Gemma 4 adapter."""
    adapter = "opencode_vllm_gemma4"
    if f"adapters/{adapter}/" not in agent_cmd:
        return None
    model = env.get("VLLM_MODEL", "").strip() or "gemma4-31b"
    base_url = (
        env.get("VLLM_BASE_URL", "").strip()
        or "http://camus.dfci.harvard.edu:8002/v1"
    ).rstrip("/")
    if not base_url.endswith("/v1"):
        base_url += "/v1"
    agent = env.get("OPENCODE_AGENT", "").strip()
    output_tokens = env.get("OPENCODE_MAX_OUTPUT_TOKENS", "").strip()
    context_window = env.get("VLLM_CONTEXT_WINDOW", "").strip()
    reasoning_fallback = env.get("OPENCODE_REASONING_FALLBACK")
    return {
        "adapter": adapter,
        "client": "opencode",
        "provider": "local_vllm_gemma4",
        "provider_source": "adapter",
        "model": model,
        "model_source": (
            "VLLM_MODEL" if env.get("VLLM_MODEL", "").strip() else "adapter_default"
        ),
        "effort_level": None,
        "effort_supported": False,
        "effort_source": "unsupported_by_model",
        "base_url": base_url,
        "base_url_source": (
            "VLLM_BASE_URL"
            if env.get("VLLM_BASE_URL", "").strip()
            else "adapter_default"
        ),
        "wire_api": "responses",
        "tool_call_compatibility": "trusted_local_gemma4_parser_bridge",
        "authentication_boundary": "trusted_local_bridge",
        "context_window_tokens": int(context_window) if context_window else 262_144,
        "context_window_source": (
            "VLLM_CONTEXT_WINDOW" if context_window else "adapter_default"
        ),
        "max_output_tokens": int(output_tokens) if output_tokens else 32_768,
        "agent_profile": agent or "build",
        "agent_profile_source": "OPENCODE_AGENT" if agent else "adapter_default",
        "reasoning_fallback": (
            True
            if reasoning_fallback is None
            else reasoning_fallback.strip().lower()
            not in {"0", "false", "no", "off", ""}
        ),
        "reasoning_fallback_source": (
            "adapter_default"
            if reasoning_fallback is None
            else "OPENCODE_REASONING_FALLBACK"
        ),
    }


def _claude_vllm_gemma_provenance(
    *, agent_cmd: str, env: Mapping[str, str]
) -> dict | None:
    """Resolve the Claude Code adapter for Gemma 4 on vLLM's Anthropic API."""
    adapter = "claude_code_vllm_gemma4"
    if f"adapters/{adapter}/" not in agent_cmd:
        return None
    model = env.get("VLLM_MODEL", "").strip()
    base_url = env.get("VLLM_BASE_URL", "").strip().rstrip("/")
    if base_url and not base_url.endswith("/v1"):
        base_url += "/v1"
    return {
        "adapter": adapter,
        "client": "claude_code",
        "provider": "local_vllm_gemma4",
        "provider_source": "adapter",
        "model": model or None,
        "model_source": "VLLM_MODEL" if model else "unresolved_required_setting",
        "effort_level": None,
        "effort_supported": False,
        "effort_source": "unsupported_by_model",
        "base_url": base_url or None,
        "base_url_source": (
            "VLLM_BASE_URL" if base_url else "unresolved_required_setting"
        ),
        "wire_api": "anthropic_messages",
        "tool_call_compatibility": "vllm_native_anthropic_messages",
        "authentication_boundary": "unauthenticated_endpoint",
    }


def _claude_vertex_gemini_provenance(
    *, agent_cmd: str, env: Mapping[str, str]
) -> dict | None:
    """Resolve the Claude Code adapter for Gemini on Vertex Agent Platform."""
    adapter = "claude_code_vertex_gemini"
    if f"adapters/{adapter}/" not in agent_cmd:
        return None
    model = env.get("VERTEX_GEMINI_MODEL", "").strip()
    if model and "/" not in model:
        model = f"google/{model}"
    project = env.get("VERTEX_GEMINI_PROJECT_ID", "").strip()
    location = env.get("VERTEX_GEMINI_LOCATION", "").strip()
    effort = env.get("VERTEX_GEMINI_REASONING_EFFORT", "").strip().lower()
    return {
        "adapter": adapter,
        "client": "claude_code",
        "provider": "google_vertex_agent_platform",
        "provider_source": "adapter",
        "model": model or None,
        "model_source": (
            "VERTEX_GEMINI_MODEL" if model else "unresolved_required_setting"
        ),
        "effort_level": effort or None,
        "effort_supported": True,
        "effort_source": (
            "VERTEX_GEMINI_REASONING_EFFORT" if effort else "model_default"
        ),
        "project_id": project or None,
        "project_id_source": (
            "VERTEX_GEMINI_PROJECT_ID" if project else "unresolved_required_setting"
        ),
        "region": location or "global",
        "region_source": (
            "VERTEX_GEMINI_LOCATION" if location else "adapter_default"
        ),
        "wire_api": "anthropic_messages",
        "api_translation": "anthropic_messages_to_chat_completions",
        "authentication_boundary": "trusted_local_bridge",
    }


def databricks_canonical_model(endpoint: str) -> str | None:
    """The Claude model ID at the end of a Databricks gateway endpoint name."""
    match = re.search(r"(claude-[a-z]+-\d+(?:-\d+)?)$", endpoint.strip())
    return match.group(1) if match else None


def _claude_databricks_provenance(
    *, agent_cmd: str, env: Mapping[str, str]
) -> dict | None:
    """Resolve the Claude Code adapter for Claude on the Databricks AI Gateway."""
    adapter = "claude_code_databricks"
    if f"adapters/{adapter}/" not in agent_cmd:
        return None
    endpoint = env.get("DATABRICKS_CLAUDE_ENDPOINT", "").strip()
    explicit_model = env.get("CLINGEN_CLAUDE_MODEL", "").strip()
    model = explicit_model or (databricks_canonical_model(endpoint) if endpoint else None)
    effort = env.get("CLINGEN_CLAUDE_EFFORT", "").strip().lower()
    profile = env.get("DATABRICKS_CONFIG_PROFILE", "").strip()
    return {
        "adapter": adapter,
        "client": "claude_code",
        "provider": "databricks_ai_gateway",
        "provider_source": "adapter",
        "model": model,
        "model_source": (
            "CLINGEN_CLAUDE_MODEL" if explicit_model
            else "DATABRICKS_CLAUDE_ENDPOINT" if model else "unresolved_required_setting"
        ),
        "gateway_endpoint": endpoint or None,
        "gateway_endpoint_source": (
            "DATABRICKS_CLAUDE_ENDPOINT" if endpoint else "unresolved_required_setting"
        ),
        "effort_level": effort or None,
        "effort_supported": True,
        "effort_source": "CLINGEN_CLAUDE_EFFORT" if effort else "claude_code_default",
        "databricks_profile": profile or "unity-gateway",
        "wire_api": "anthropic_messages",
        "api_translation": "none_pass_through",
        "authentication_boundary": "trusted_local_bridge",
    }


def _codex_vertex_responses_provenance(
    *, agent_cmd: str, env: Mapping[str, str]
) -> dict | None:
    """Resolve the Codex adapter for a partner model on Vertex's Responses API."""
    adapter = "codex_vertex_responses"
    if f"adapters/{adapter}/" not in agent_cmd:
        return None
    model = env.get("VERTEX_RESPONSES_MODEL", "").strip()
    project = env.get("VERTEX_RESPONSES_PROJECT_ID", "").strip()
    location = env.get("VERTEX_RESPONSES_LOCATION", "").strip()
    effort = env.get("VERTEX_RESPONSES_REASONING_EFFORT", "").strip().lower()
    return {
        "adapter": adapter,
        "client": "codex",
        "provider": "google_vertex_responses",
        "provider_source": "adapter",
        "model": model or None,
        "model_source": (
            "VERTEX_RESPONSES_MODEL" if model else "unresolved_required_setting"
        ),
        "effort_level": effort or None,
        "effort_supported": True,
        "effort_source": (
            "VERTEX_RESPONSES_REASONING_EFFORT" if effort else "model_default"
        ),
        "project_id": project or None,
        "project_id_source": (
            "VERTEX_RESPONSES_PROJECT_ID" if project else "unresolved_required_setting"
        ),
        "region": location or "global",
        "region_source": (
            "VERTEX_RESPONSES_LOCATION" if location else "adapter_default"
        ),
        "wire_api": "responses",
        "api_translation": "none_pass_through",
        "authentication_boundary": "trusted_local_bridge",
    }


def _claude_vertex_gemma_provenance(
    *, agent_cmd: str, env: Mapping[str, str]
) -> dict | None:
    """Resolve the Claude Code adapter for Gemma 4 MaaS on Vertex Agent Platform."""
    adapter = "claude_code_vertex_gemma4"
    if f"adapters/{adapter}/" not in agent_cmd:
        return None
    model = env.get("VERTEX_GEMMA_MODEL", "").strip()
    if model and "/" not in model:
        model = f"google/{model}"
    project = env.get("VERTEX_GEMMA_PROJECT_ID", "").strip()
    location = env.get("VERTEX_GEMMA_LOCATION", "").strip()
    return {
        "adapter": adapter,
        "client": "claude_code",
        "provider": "google_vertex_agent_platform",
        "provider_source": "adapter",
        "model": model or "google/gemma-4-26b-a4b-it-maas",
        "model_source": "VERTEX_GEMMA_MODEL" if model else "adapter_default",
        "effort_level": None,
        "effort_supported": False,
        "effort_source": "unsupported_by_model",
        "project_id": project or None,
        "project_id_source": (
            "VERTEX_GEMMA_PROJECT_ID" if project else "unresolved_required_setting"
        ),
        "region": location or "global",
        "region_source": (
            "VERTEX_GEMMA_LOCATION" if location else "adapter_default"
        ),
        "wire_api": "anthropic_messages",
        "api_translation": "anthropic_messages_to_chat_completions",
        "authentication_boundary": "trusted_local_bridge",
    }


def _unsloth_qwen_provenance(
    *, agent_cmd: str, env: Mapping[str, str]
) -> dict | None:
    """Resolve the pinned Qwen/Unsloth adapter without user Codex config."""
    adapters = {
        "codex_qwen_3.6_35B_A3B_GGUF_Unsloth_q4bitxl": {
            "model": "unsloth/Qwen3.6-35B-A3B-MTP-GGUF",
            "provider": "local_unsloth_qwen3_6_35b_a3b",
        },
        "codex_qwen_3.6_27B_GGUF_Unsloth_q4bitxl": {
            "model": "unsloth/Qwen3.6-27B-MTP-GGUF",
            "provider": "local_unsloth_qwen3_6_27b",
        },
    }
    selected = next(
        (
            (adapter, config)
            for adapter, config in adapters.items()
            if f"adapters/{adapter}/" in agent_cmd
        ),
        None,
    )
    if selected is None:
        return None
    adapter, adapter_config = selected
    model = (
        env.get("UNSLOTH_MODEL", "").strip()
        or env.get("CODEX_MODEL", "").strip()
        or adapter_config["model"]
    )
    base_url = (
        env.get("UNSLOTH_STUDIO_BASE_URL", "").strip()
        or "http://127.0.0.1:8888/v1"
    ).rstrip("/")
    if not base_url.endswith("/v1"):
        base_url += "/v1"
    return {
        "adapter": adapter,
        "provider": adapter_config["provider"],
        "provider_source": "adapter",
        "model": model,
        "model_source": (
            "UNSLOTH_MODEL"
            if env.get("UNSLOTH_MODEL", "").strip()
            else "CODEX_MODEL"
            if env.get("CODEX_MODEL", "").strip()
            else "adapter_default"
        ),
        "effort_level": None,
        "effort_supported": False,
        "effort_source": "adapter_unset",
        "base_url": base_url,
        "base_url_source": (
            "UNSLOTH_STUDIO_BASE_URL"
            if env.get("UNSLOTH_STUDIO_BASE_URL", "").strip()
            else "adapter_default"
        ),
        "wire_api": "responses",
        "tool_call_compatibility": "unsloth_studio_native_responses",
        "authentication_boundary": "trusted_local_bridge",
        "context_window_tokens": 262_144,
    }


def _claude_effort_provenance(
    *, model: str, env: Mapping[str, str], read_user_settings: bool
) -> dict:
    """Resolve Claude effort metadata without recording unrelated user settings."""
    if "haiku-4-5" in model.lower():
        return {
            "effort_level": None,
            "effort_supported": False,
            "effort_source": "unsupported_by_model",
        }

    for variable in ("CLINGEN_CLAUDE_EFFORT", "CLAUDE_CODE_EFFORT_LEVEL"):
        level = env.get(variable, "").strip().lower()
        if level:
            return {
                "effort_level": level,
                "effort_supported": True,
                "effort_source": variable,
            }

    # Claude Code also accepts effortLevel in its user settings. Read only that
    # single non-secret field so the manifest records the effective configuration.
    if read_user_settings:
        config_dir_value = env.get("CLAUDE_CONFIG_DIR", "").strip()
        config_dir = (Path(config_dir_value).expanduser() if config_dir_value
                      else Path.home() / ".claude")
        settings_path = config_dir / "settings.json"
        try:
            user_settings = json.loads(settings_path.read_text())
            level = str(user_settings.get("effortLevel", "")).strip().lower()
        except (OSError, ValueError, TypeError):
            level = ""
        if level:
            return {
                "effort_level": level,
                "effort_supported": True,
                "effort_source": "claude_user_settings",
            }

    return {
        "effort_level": None,
        "effort_supported": True,
        "effort_source": "model_default_unpinned",
    }


def _antigravity_provenance(
    *, agent_cmd: str, env: Mapping[str, str], read_user_config: bool
) -> dict | None:
    """Resolve Antigravity's explicitly pinned model and safe GCP settings."""
    if "adapters/antigravity_gemini/" not in agent_cmd:
        return None

    settings: dict = {}
    if read_user_config:
        config_value = env.get("CLINGEN_AGY_CONFIG_DIR", "").strip()
        config_dir = (
            Path(config_value).expanduser()
            if config_value
            else Path.home() / ".gemini/antigravity-cli"
        )
        try:
            candidate = json.loads((config_dir / "settings.json").read_text())
            settings = candidate if isinstance(candidate, dict) else {}
        except (OSError, ValueError, TypeError):
            settings = {}

    model = env.get("AGY_MODEL", "").strip() or None
    model_effort_match = re.search(
        r"(?:\((low|medium|high|xhigh|max)\)|-(low|medium|high|xhigh|max))\s*$",
        model or "",
        re.I,
    )
    model_effort = next(
        (group.lower() for group in model_effort_match.groups() if group),
        None,
    ) if model_effort_match else None
    explicit_effort = env.get("AGY_EFFORT", "").strip().lower() or None
    effort = explicit_effort or model_effort
    sandbox_value = env.get("AGY_USE_SANDBOX", "").strip().lower()
    inner_sandbox = (
        sandbox_value not in {"0", "false", "no", "off", ""}
        if sandbox_value
        else False
    )
    gcp = settings.get("gcp") if isinstance(settings.get("gcp"), dict) else {}
    project = env.get("AGY_GCP_PROJECT", "").strip() or str(
        gcp.get("project", "")
    ).strip()
    location = env.get("AGY_GCP_LOCATION", "").strip() or str(
        gcp.get("location", "")
    ).strip()

    provenance = {
        "adapter": "antigravity_gemini",
        "provider": "google_antigravity",
        "provider_source": "adapter",
        "model": model,
        "model_source": "AGY_MODEL" if model else "unresolved",
        "effort_level": effort,
        "effort_supported": effort is not None,
        "effort_source": (
            "AGY_EFFORT"
            if explicit_effort
            else ("AGY_MODEL_variant" if model_effort else "not_exposed")
        ),
        "project_id": project or None,
        "project_id_source": (
            "AGY_GCP_PROJECT"
            if env.get("AGY_GCP_PROJECT", "").strip()
            else ("antigravity_user_settings" if project else "unresolved")
        ),
        "region": location or None,
        "region_source": (
            "AGY_GCP_LOCATION"
            if env.get("AGY_GCP_LOCATION", "").strip()
            else ("antigravity_user_settings" if location else "unresolved")
        ),
        "mode": env.get("AGY_MODE", "").strip() or "accept-edits",
        "mode_source": "AGY_MODE" if env.get("AGY_MODE", "").strip() else "adapter_default",
        "cli_auto_update": False,
        "cli_auto_update_source": "adapter_forced",
        "inner_sandbox": inner_sandbox,
        "inner_sandbox_source": (
            "AGY_USE_SANDBOX" if sandbox_value else "adapter_default"
        ),
    }
    agent = env.get("AGY_AGENT", "").strip()
    if agent:
        provenance["agent_profile"] = agent
        provenance["agent_profile_source"] = "AGY_AGENT"
    return provenance


def _agent_provenance(agent_cmd: str, environ: Optional[dict[str, str]] = None) -> dict:
    """Capture reproducibility metadata from a strict, non-secret allow-list.

    For supported Claude Code, Codex, OpenCode, and Antigravity adapters, resolve
    effective model configuration from explicit environment and non-secret
    config layers.
    """
    env = os.environ if environ is None else environ
    explicit_env = {
        name: env[name]
        for name in _SAFE_AGENT_ENV_VARS
        if env.get(name, "").strip()
    }
    provenance: dict = {"environment": explicit_env}

    opencode_azure = _opencode_azure_gpt_provenance(agent_cmd=agent_cmd, env=env)
    if opencode_azure is not None:
        provenance["environment"] = {
            name: value
            for name, value in explicit_env.items()
            if name.startswith("OPENCODE_")
        }
        provenance.update(opencode_azure)
        return provenance

    opencode_vllm = _opencode_vllm_gemma_provenance(
        agent_cmd=agent_cmd, env=env
    )
    if opencode_vllm is not None:
        provenance["environment"] = {
            name: value
            for name, value in explicit_env.items()
            if name.startswith("VLLM_") or name.startswith("OPENCODE_")
        }
        provenance.update(opencode_vllm)
        return provenance

    claude_vllm = _claude_vllm_gemma_provenance(agent_cmd=agent_cmd, env=env)
    if claude_vllm is not None:
        provenance["environment"] = {
            name: value
            for name, value in explicit_env.items()
            if name.startswith("VLLM_")
        }
        provenance.update(claude_vllm)
        return provenance

    claude_databricks = _claude_databricks_provenance(agent_cmd=agent_cmd, env=env)
    if claude_databricks is not None:
        provenance["environment"] = {
            name: value
            for name, value in explicit_env.items()
            if name.startswith("DATABRICKS_")
            or name in {"CLINGEN_CLAUDE_MODEL", "CLINGEN_CLAUDE_EFFORT"}
        }
        provenance.update(claude_databricks)
        return provenance

    vertex_responses = _codex_vertex_responses_provenance(agent_cmd=agent_cmd, env=env)
    if vertex_responses is not None:
        provenance["environment"] = {
            name: value
            for name, value in explicit_env.items()
            if name.startswith("VERTEX_RESPONSES_")
        }
        provenance.update(vertex_responses)
        return provenance

    claude_vertex_gemma = _claude_vertex_gemma_provenance(agent_cmd=agent_cmd, env=env)
    if claude_vertex_gemma is not None:
        provenance["environment"] = {
            name: value
            for name, value in explicit_env.items()
            if name.startswith("VERTEX_GEMMA_")
        }
        provenance.update(claude_vertex_gemma)
        return provenance

    claude_vertex = _claude_vertex_gemini_provenance(agent_cmd=agent_cmd, env=env)
    if claude_vertex is not None:
        provenance["environment"] = {
            name: value
            for name, value in explicit_env.items()
            if name.startswith("VERTEX_GEMINI_")
        }
        provenance.update(claude_vertex)
        return provenance

    vllm_gemma = _vllm_gemma_provenance(agent_cmd=agent_cmd, env=env)
    if vllm_gemma is not None:
        provenance["environment"] = {
            name: value
            for name, value in explicit_env.items()
            if name.startswith("VLLM_") or name == "CODEX_MODEL"
        }
        provenance.update(vllm_gemma)
        return provenance

    unsloth_qwen = _unsloth_qwen_provenance(agent_cmd=agent_cmd, env=env)
    if unsloth_qwen is not None:
        provenance["environment"] = {
            name: value
            for name, value in explicit_env.items()
            if name.startswith("UNSLOTH_") or name == "CODEX_MODEL"
        }
        provenance.update(unsloth_qwen)
        return provenance

    vertex_gemma = _vertex_gemma_provenance(agent_cmd=agent_cmd, env=env)
    if vertex_gemma is not None:
        provenance["environment"] = {
            name: value
            for name, value in explicit_env.items()
            if name.startswith("VERTEX_GEMMA_")
        }
        provenance.update(vertex_gemma)
        return provenance

    codex = _codex_provenance(
        agent_cmd=agent_cmd,
        env=env,
        read_user_config=environ is None or bool(env.get("CODEX_HOME", "").strip()),
    )
    if codex is not None:
        provenance.update(codex)
        return provenance

    antigravity = _antigravity_provenance(
        agent_cmd=agent_cmd,
        env=env,
        read_user_config=(
            environ is None or bool(env.get("CLINGEN_AGY_CONFIG_DIR", "").strip())
        ),
    )
    if antigravity is not None:
        provenance.update(antigravity)
        return provenance

    if "adapters/claude_code/" not in agent_cmd:
        return provenance

    use_vertex = env.get("CLAUDE_CODE_USE_VERTEX", "1") == "1"
    model = env.get("CLINGEN_CLAUDE_MODEL", "claude-opus-4-8")
    provenance.update({
        "adapter": "claude_code",
        "provider": "google_vertex_ai" if use_vertex else "anthropic_api",
        "model": model,
        "model_source": (
            "CLINGEN_CLAUDE_MODEL"
            if env.get("CLINGEN_CLAUDE_MODEL", "").strip()
            else "adapter_default"
        ),
    })
    provenance.update(_claude_effort_provenance(
        model=model,
        env=env,
        read_user_settings=environ is None or bool(env.get("CLAUDE_CONFIG_DIR", "").strip()),
    ))

    if use_vertex:
        # Claude Code gives the Google project variables precedence over
        # ANTHROPIC_VERTEX_PROJECT_ID. Mirror that ordering in the manifest.
        project_candidates = (
            "GOOGLE_CLOUD_PROJECT",
            "GCLOUD_PROJECT",
            "ANTHROPIC_VERTEX_PROJECT_ID",
        )
        project_source = next(
            (name for name in project_candidates if env.get(name, "").strip()),
            None,
        )
        provenance["project_id"] = (
            env[project_source] if project_source else "kehllab-caia-v2"
        )
        provenance["project_id_source"] = project_source or "adapter_default"
        region = env.get("CLOUD_ML_REGION", "").strip()
        provenance["region"] = region or None
        provenance["region_source"] = "CLOUD_ML_REGION" if region else "unknown"

    return provenance


def _serialise(inv: AgentInvocation) -> dict:
    d = asdict(inv)
    # stdout/stderr already persisted to disk; keep size-bounded copies in JSON
    d["stdout"] = (d.get("stdout") or "")[:1000]
    d["stderr"] = (d.get("stderr") or "")[:2000]
    return d


def _per_question_dir(run_dir: Path, cohort: str, qid: str) -> Path:
    return run_dir / "per_question" / cohort / qid


def _build_question_payload(*, q: PublicQuestion, cohort: Cohort, scratch_dir: Path,
                            data_dictionary_path: Path,
                            max_runtime_seconds: Optional[int] = None) -> dict:
    payload = {
        "contract_version": CONTRACT_VERSION,
        "question_id": q.id,
        "question_text": q.text,
        "cohort": cohort.name,
        "cohort_dir": str(cohort.path.resolve()),
        "data_dictionary_path": str(data_dictionary_path.resolve()),
        "scratch_dir": str(scratch_dir.resolve()),
        "instructions": _ANALYZE_INSTRUCTIONS,
    }
    if max_runtime_seconds is not None:
        payload["max_runtime_seconds"] = max_runtime_seconds
    return payload


def _run_one_question(*, agent_cmd: str, q: PublicQuestion, cohort: Cohort, run_dir: Path,
                      agent_max_attempts: int,
                      agent_retry_base_seconds: float,
                      agent_env: Optional[Mapping[str, str]] = None,
                      timeout_config: Optional[TimeoutConfig] = None,
                      agent_cli: Optional[AgentCli] = None) -> QuestionRun:
    """Run one question. ``agent_cli``, when given, is the run's pinned CLI: every
    attempt launches that executable and records its version."""
    from ..cohorts import find_data_dictionary
    qdir = _per_question_dir(run_dir, cohort.name, q.id)
    qdir.mkdir(parents=True, exist_ok=True)
    scratch = qdir / "scratch"
    scratch.mkdir(exist_ok=True)
    timeouts = timeout_config or settings().timeouts
    qrun = QuestionRun(question_id=q.id, cohort=cohort.name, category=q.category)
    try:
        payload = _build_question_payload(
            q=q, cohort=cohort, scratch_dir=scratch,
            data_dictionary_path=find_data_dictionary(cohort),
            max_runtime_seconds=timeouts.analyze,
        )
        inv = invoke(
            agent_cmd=agent_cmd,
            question_payload=payload,
            question_path=qdir / "analyze.question.json",
            result_path=qdir / "analyze.json",
            stderr_log_path=qdir / "analyze.agent.log",
            timeout_s=timeouts.analyze,
            max_attempts=agent_max_attempts,
            retry_base_seconds=agent_retry_base_seconds,
            agent_env=(agent_cli.environment(os.environ if agent_env is None else agent_env)
                       if agent_cli is not None else agent_env),
            cli_version_probe=agent_cli.version if agent_cli is not None else None,
        )
        qrun.analyze = _serialise(inv)
    except Exception as exc:
        logger.exception("Question %s blew up", q.id)
        qrun.error = repr(exc)
    return qrun


def gold_unambiguous_ids(cohort_name: str, bank_name: str = BANK_SHARED) -> set[str]:
    """IDs of the cohort's gold-unambiguous questions (read harness-side)."""
    bank = q_io.load_gold(cohort_name, bank_name)
    if bank is None:
        raise click_exception(
            f"no gold bank found for {cohort_name} in the {bank_name} bank (set CLINGEN_GOLD_ROOT / run sync); "
            "analyze needs it to choose the gold-unambiguous questions")
    return {q.id for q in bank.questions if q.classification == "unambiguous"}


def run_analyze(
    *,
    agent_cmd: str,
    agent_name: str,
    cohort_spec: str = "all",
    question_id: Optional[str] = None,
    max_parallel: int = 4,
    agent_max_attempts: int = 3,
    agent_retry_base_seconds: float = 5.0,
    run_id: Optional[str] = None,
    bank: str = BANK_HARDER,
) -> Path:
    """Run an agent on every gold-unambiguous question of ``bank``. Returns the run directory.

    Analyze runs use the harder bank (questions_analyze/); the CLI offers no other. ``bank`` stays
    a parameter so tests can point the loaders elsewhere."""
    adapter_name = require_supported_adapter(agent_cmd)
    timeout_config = _timeout_config_for_adapter(adapter_name)
    sandbox = sandbox_backend_provenance()
    preflight = run_isolation_preflight()
    agent_cli, agent_cli_start = resolve_agent_cli(adapter_name)
    if agent_cli_start and agent_cli_start.get("error"):
        logger.warning("Agent CLI: %s", agent_cli_start["error"])
    if agent_max_attempts < 1:
        raise click_exception("agent_max_attempts must be >= 1")
    if agent_retry_base_seconds < 0:
        raise click_exception("agent_retry_base_seconds must be >= 0")

    # The agent sees only the public question; which questions it gets comes
    # from the gold bank's classifications, read here and never sent.
    cohorts = resolve_cohorts(cohort_spec)
    work: list[tuple[Cohort, PublicQuestion]] = []
    run_cohorts: list[Cohort] = []
    for c in cohorts:
        pcqf = q_io.load_public(c.name, bank)
        if pcqf is None:
            logger.warning("No public %s questions YAML for %s; skipping.", bank, c.name)
            continue
        run_cohorts.append(c)
        selected = gold_unambiguous_ids(c.name, bank)
        for q in pcqf.questions:
            if question_id and q.id != question_id:
                continue
            if q.id not in selected:
                if question_id:
                    raise click_exception(
                        f"{question_id} is not gold-unambiguous; analyze runs only on "
                        "questions whose gold says every component is clear")
                continue
            work.append((c, q))

    n_total = len(work)
    if n_total == 0:
        raise click_exception("No gold-unambiguous questions matched the cohort/question filter.")

    run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:6]
    run_dir = RUNS_DIR / agent_name / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    logger.info("Run dir: %s", run_dir)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    logger.info("Analyze: %d question(s) across %d cohort(s); parallel=%d",
                n_total, len(cohorts), max_parallel)

    runs: list[QuestionRun] = []
    if max_parallel <= 1:
        for c, q in work:
            runs.append(_run_one_question(
                agent_cmd=agent_cmd, q=q, cohort=c, run_dir=run_dir,
                agent_max_attempts=agent_max_attempts,
                agent_retry_base_seconds=agent_retry_base_seconds,
                timeout_config=timeout_config,
                agent_cli=agent_cli,
            ))
    else:
        with ThreadPoolExecutor(max_workers=max_parallel) as pool:
            futures = [pool.submit(_run_one_question, agent_cmd=agent_cmd, q=q, cohort=c,
                                   run_dir=run_dir,
                                   agent_max_attempts=agent_max_attempts,
                                   agent_retry_base_seconds=agent_retry_base_seconds,
                                   timeout_config=timeout_config,
                                   agent_cli=agent_cli)
                       for c, q in work]
            for fut in as_completed(futures):
                runs.append(fut.result())
    runs.sort(key=lambda r: (r.cohort, r.question_id))

    ended = datetime.now(timezone.utc).isoformat(timespec="seconds")
    postflight_findings = audit_agent_artifacts(run_dir / "per_question")
    postflight = {
        "passed": not postflight_findings,
        "forbidden_marker_findings": postflight_findings,
    }
    agent_provenance = _agent_provenance(agent_cmd)
    cli_summary = summarize_agent_cli(agent_cli_start, [asdict(r) for r in runs])
    if cli_summary is not None:
        agent_provenance["agent_cli"] = cli_summary
        if not cli_summary["consistent"]:
            logger.warning("Agent CLI version was not the same for every attempt: %s",
                           cli_summary["attempts_by_version"])
    integrity = {
        "status": "valid" if postflight["passed"] else "quarantined",
        "adapter": adapter_name,
        "sandbox": sandbox,
        "preflight": preflight,
        "postflight": postflight,
    }
    manifest = RunManifest(
        task=TASK,
        agent_cmd=agent_cmd,
        agent_name=agent_name,
        run_id=run_id,
        started_at=started,
        ended_at=ended,
        host=socket.gethostname(),
        platform=platform.platform(),
        cohorts=[c.name for c in run_cohorts],
        n_questions=n_total,
        n_completed=sum(1 for r in runs if r.error is None),
        agent_provenance=agent_provenance,
        rulebook=rulebook_provenance(TASK),
        integrity=integrity,
        settings={
            "question_filter": question_id,
            "bank": bank,
            "selection": "gold_unambiguous",
            "max_parallel": max_parallel,
            "timeouts": asdict(timeout_config),
            "retries": {
                "max_attempts": agent_max_attempts,
                "base_delay_seconds": agent_retry_base_seconds,
                "backoff": "exponential",
            },
        },
    )
    atomic_write_json(run_dir / "manifest.json", asdict(manifest))
    atomic_write_json(run_dir / "runs.json", [asdict(r) for r in runs])
    return run_dir


def click_exception(msg: str) -> Exception:
    """Avoid importing click in the orchestrator core, but produce a useful error."""
    return RuntimeError(msg)
