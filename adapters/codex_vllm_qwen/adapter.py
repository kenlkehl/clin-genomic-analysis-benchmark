"""Codex CLI adapter for Qwen models on an OpenAI-compatible vLLM server.

The bridge, prompting, retries and isolation are those of the Codex + Gemma 4
vLLM adapter (``adapters/codex_vllm_gemma4``), so both behave identically. The
bridge's Gemma tool-markup repair never fires here: a vLLM server started with
a Qwen tool-call parser returns parsed ``function_call`` items, which the
bridge passes through unchanged. Only the provider identity, defaults and the
accepted reasoning efforts differ.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ADAPTER_DIR = Path(__file__).resolve().parent
REPO_ROOT = ADAPTER_DIR.parent.parent
IMPLEMENTATION_PATH = REPO_ROOT / "adapters" / "codex_vllm_gemma4" / "adapter.py"

PROVIDER_NAME = "local_vllm_qwen"
PROVIDER_DISPLAY_NAME = "Local vLLM (Qwen)"
DEFAULT_MODEL = "Qwen/Qwen4-35B-A3B-FP8"
DEFAULT_BASE_URL = "http://camus.dfci.harvard.edu:8000/v1"
DEFAULT_CONTEXT_WINDOW = 987_904
# Qwen4 on vLLM has no medium: its chat template takes low, high or xhigh, and
# the Responses API spells "off" as none.
REASONING_EFFORTS = ("none", "low", "high", "xhigh")
# vLLM's Rust frontend (0.35 on camus) accepts only function and namespace
# tools and rejects Codex's hosted web_search with HTTP 400. Benchmark agents
# get no web access anyway.
EXTRA_CODEX_CONFIG = ('web_search="disabled"',)


def _load_implementation() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "_codex_vllm_qwen_implementation", IMPLEMENTATION_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load the shared Codex vLLM adapter: {IMPLEMENTATION_PATH}")
    implementation = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = implementation
    spec.loader.exec_module(implementation)
    for name in ("PROVIDER_NAME", "PROVIDER_DISPLAY_NAME", "DEFAULT_MODEL",
                 "DEFAULT_BASE_URL", "DEFAULT_CONTEXT_WINDOW", "REASONING_EFFORTS",
                 "EXTRA_CODEX_CONFIG"):
        setattr(implementation, name, globals()[name])
    return implementation


_implementation = _load_implementation()
main = _implementation.main


def __getattr__(name: str):
    """Expose implementation helpers for diagnostics and focused tests."""
    return getattr(_implementation, name)


if __name__ == "__main__":
    raise SystemExit(main())
