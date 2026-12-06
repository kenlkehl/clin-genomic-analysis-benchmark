# Codex + Qwen on vLLM

This adapter runs the benchmark through the OpenAI Codex CLI against a Qwen
model served by vLLM's OpenAI-compatible Responses API. It is a thin wrapper
around `adapters/codex_vllm_gemma4`, which provides the localhost bridge,
prompting, retries, bubblewrap isolation and audit logs, so both adapters
behave the same way. The server must parse Qwen tool calls into
`function_call` items, for example with `--enable-auto-tool-choice` and a Qwen
tool-call parser. The bridge then passes them through unchanged. The Gemma
tool-markup repair never fires for Qwen.

The adapter also passes `-c web_search="disabled"`. vLLM's Rust frontend (0.35 on
camus) accepts only `function` and `namespace` tools, so it rejects Codex's hosted
`web_search` tool with HTTP 400. Benchmark agents get no web access anyway.

Like the Gemma adapter, it passes Qwen's reasoning items through to Codex so that later
turns see earlier thinking (`VLLM_PRESERVE_REASONING`, on by default; see that README).

Defaults (camus, December 2026):

| setting | default |
|---|---|
| `VLLM_BASE_URL` | `http://camus.dfci.harvard.edu:8000/v1` |
| `VLLM_MODEL` | `Qwen/Qwen4-35B-A3B-FP8` |
| `VLLM_CONTEXT_WINDOW` | `987904` (the server's `max_model_len`) |
| `VLLM_REASONING_EFFORT` | unset; one of `none`, `low`, `high`, `xhigh` |

Qwen4 thinks by default, at a level the server does not report. It has no
`medium` effort: the chat template accepts `low`, `high` or `xhigh`, and the
Responses API spells "off" as `none`. Set `VLLM_REASONING_EFFORT` to pin a
level. The bridge adds it to every request and the manifest records it.

```bash
VLLM_REASONING_EFFORT=high \
uv run clingen-bench analyze \
  --agent "bash adapters/codex_vllm_qwen/run.sh" \
  --agent-name codex_vllm_qwen4_35b_a3b_fp8_high \
  --max-parallel 8
```

Camus's GPUs are shared with other work, so start with modest `--max-parallel`
and check `/metrics` (`vllm:num_requests_waiting`, `vllm:kv_cache_usage_perc`)
before raising it.
