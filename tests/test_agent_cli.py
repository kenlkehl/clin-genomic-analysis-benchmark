"""Tests for pinning the agent CLI and recording its version per attempt."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from clin_genomic_analysis_benchmark.agent import agent_cli, orchestrator, runner
from clin_genomic_analysis_benchmark.agent.agent_cli import (
    AgentCli,
    cli_spec,
    resolve_agent_cli,
    summarize_agent_cli,
)
from clin_genomic_analysis_benchmark.agent.contract import CONTRACT_VERSION
from clin_genomic_analysis_benchmark.scoring.report import agent_cli_text

_VALID_ANALYZE = {"answer_type": "count", "answer": {"value": 12, "n": 40},
                  "methods": "Counted patients."}


def _question() -> dict:
    return {
        "contract_version": CONTRACT_VERSION,
        "question_id": "bladder_1.2-Qabc12345",
        "question_text": "How many patients are there?",
        "cohort": "bladder_1.2",
        "cohort_dir": "/abs/cohort",
        "data_dictionary_path": "/abs/dictionary.xlsx",
        "scratch_dir": "/abs/scratch",
        "instructions": "Compute the answer.",
    }


def _fake_cli(directory: Path, name: str, version_line: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/sh\necho '{version_line}' \"$CLINGEN_TEST_SECRET\"\n")
    path.chmod(0o755)
    return path


def test_cli_spec_maps_adapter_families():
    assert cli_spec("claude_code")[:2] == ("claude_code", "CLAUDE_BIN")
    assert cli_spec("claude_code_databricks")[:2] == ("claude_code", "CLAUDE_BIN")
    assert cli_spec("codex_vertex_responses")[:2] == ("codex", "CODEX_BIN")
    assert cli_spec("opencode_azure_gpt")[:2] == ("opencode", "OPENCODE_BIN")
    assert cli_spec("antigravity_gemini")[:2] == ("antigravity", "AGY_BIN")
    assert cli_spec("template") is None
    assert resolve_agent_cli("template") == (None, None)


def test_resolve_pins_the_first_path_entry_through_symlinks(tmp_path, monkeypatch):
    monkeypatch.setenv("CLINGEN_TEST_SECRET", "do-not-record")
    real = _fake_cli(tmp_path / "releases" / "9.9.9" / "bin", "claude", "9.9.9 (Fake)")
    _fake_cli(tmp_path / "older", "claude", "1.0.0 (Old)")
    first = tmp_path / "bin"
    first.mkdir()
    (first / "claude").symlink_to(real)
    env = {"PATH": f"{first}:{tmp_path / 'older'}"}

    cli, record = resolve_agent_cli("claude_code_databricks", env)

    assert cli == AgentCli(name="claude_code", bin_env="CLAUDE_BIN", executable=str(real))
    # The probe passes no other host variables, so nothing secret can reach it.
    assert record == {"cli": "claude_code", "executable_source": "PATH", "pinned": True,
                      "version_at_start": "9.9.9 (Fake)"}
    assert cli.environment({"PATH": "/x"}) == {"PATH": "/x", "CLAUDE_BIN": str(real)}


def test_resolve_honours_override_and_reports_missing_cli(tmp_path):
    codex = _fake_cli(tmp_path, "codex-custom", "codex-cli 0.1.0")
    cli, record = resolve_agent_cli("codex_gpt", {"CODEX_BIN": str(codex), "PATH": ""})
    assert cli is not None and cli.executable == str(codex)
    assert record["executable_source"] == "CODEX_BIN"
    assert record["version_at_start"] == "codex-cli 0.1.0"

    cli, record = resolve_agent_cli("codex_gpt", {"PATH": str(tmp_path / "empty")})
    assert cli is None
    assert record["pinned"] is False and record["version_at_start"] is None
    assert "not found" in record["error"]


def test_failed_version_probe_is_recorded(tmp_path):
    broken = tmp_path / "claude"
    broken.write_text("#!/bin/sh\nexit 3\n")
    broken.chmod(0o755)
    cli, record = resolve_agent_cli("claude_code", {"PATH": str(tmp_path)})
    assert cli is not None and record["pinned"] is True
    assert record["version_at_start"] is None
    assert record["error"] == "--version exited 3 with no version line"


def _qrun(*versions):
    return {"analyze": {"attempts": [{"agent_cli_version": v} for v in versions]}}


def test_summary_is_consistent_only_when_every_attempt_agrees():
    start = {"cli": "claude_code", "executable_source": "PATH", "pinned": True,
             "version_at_start": "2.1.337 (Claude Code)"}
    same = summarize_agent_cli(start, [_qrun("2.1.337 (Claude Code)"),
                                       _qrun("2.1.337 (Claude Code)", "2.1.337 (Claude Code)")])
    assert same["consistent"] is True and same["version"] == "2.1.337 (Claude Code)"
    assert same["attempts_by_version"] == {"2.1.337 (Claude Code)": 3}

    mixed = summarize_agent_cli(start, [_qrun("2.1.241 (Claude Code)", "2.1.337 (Claude Code)")])
    assert mixed["consistent"] is False and mixed["version"] is None
    assert mixed["attempts_by_version"] == {"2.1.241 (Claude Code)": 1,
                                            "2.1.337 (Claude Code)": 1}

    # Attempts from before versions were recorded never count as agreement, and
    # passing an earlier summary as ``start`` keeps only its start fields.
    old = summarize_agent_cli(mixed, [_qrun(None), _qrun("2.1.337 (Claude Code)")])
    assert old["consistent"] is False
    assert old["attempts_by_version"] == {"2.1.337 (Claude Code)": 1, "unrecorded": 1}
    assert summarize_agent_cli(None, [_qrun("x")]) is None


def test_invoke_records_the_version_before_each_attempt(tmp_path, monkeypatch):
    result_path = tmp_path / "result.json"
    versions = iter(["2.1.241 (Claude Code)", "2.1.337 (Claude Code)"])
    calls = 0

    def fake_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            result_path.write_text(json.dumps(_VALID_ANALYZE))
        return subprocess.CompletedProcess(args=args[0], returncode=4 if calls == 1 else 0,
                                           stdout="", stderr="")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    invocation = runner.invoke(
        agent_cmd="fake-agent", question_payload=_question(),
        question_path=tmp_path / "question.json", result_path=result_path,
        stderr_log_path=tmp_path / "agent.log", timeout_s=10, max_attempts=3,
        retry_base_seconds=0, cli_version_probe=lambda: next(versions),
    )

    assert invocation.success is True
    assert [a.agent_cli_version for a in invocation.attempts] == [
        "2.1.241 (Claude Code)", "2.1.337 (Claude Code)"]
    log = (tmp_path / "agent.log").read_text()
    assert "Agent CLI: 2.1.241 (Claude Code)" in log
    assert "Agent CLI: 2.1.337 (Claude Code)" in log


def test_run_one_question_hands_the_pinned_path_to_the_adapter(tmp_path, monkeypatch):
    captured = {}

    def fake_invoke(**kwargs):
        captured.update(kwargs)
        return runner.AgentInvocation(
            success=True, exit_code=0, timed_out=False, duration_seconds=0.0,
            result=_VALID_ANALYZE, schema_errors=[], failure_reason=None, stdout="",
            stderr="", attempt_count=1, attempts=[])

    monkeypatch.setattr(orchestrator, "invoke", fake_invoke)
    monkeypatch.setattr("clin_genomic_analysis_benchmark.cohorts.find_data_dictionary",
                        lambda cohort: tmp_path / "dictionary.xlsx")
    monkeypatch.setattr(agent_cli, "probe_version", lambda executable: ("9.9.9", None))
    pinned = AgentCli(name="claude_code", bin_env="CLAUDE_BIN", executable="/opt/x/claude")

    class _Q:
        id, text, category = "c-Q1", "How many?", 1

    class _Cohort:
        name = "c"
        path = tmp_path

    orchestrator._run_one_question(
        agent_cmd="bash adapters/claude_code_databricks/run.sh", q=_Q(), cohort=_Cohort(),
        run_dir=tmp_path, agent_max_attempts=1, agent_retry_base_seconds=0,
        agent_env={"PATH": "/usr/bin"}, agent_cli=pinned,
    )

    assert captured["agent_env"] == {"PATH": "/usr/bin", "CLAUDE_BIN": "/opt/x/claude"}
    assert captured["cli_version_probe"]() == "9.9.9"


def test_scorecard_line_flags_mixed_builds():
    assert agent_cli_text({}).startswith("not recorded")
    assert agent_cli_text({"agent_cli": {"cli": "codex", "consistent": True,
                                         "version": "codex-cli 0.169.0"}}) == (
        "`codex` `codex-cli 0.169.0` (every attempt)")
    mixed = agent_cli_text({"agent_cli": {
        "cli": "claude_code", "pinned": True, "consistent": False,
        "version_at_start": "2.1.337 (Claude Code)",
        "attempts_by_version": {"2.1.241 (Claude Code)": 1, "2.1.337 (Claude Code)": 54}}})
    assert "NOT THE SAME BUILD THROUGHOUT" in mixed and "`2.1.241 (Claude Code)` (1 attempts)" in mixed


def test_run_manifest_summarises_the_cli_behind_every_attempt(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from clin_genomic_analysis_benchmark.agent.orchestrator import QuestionRun
    from clin_genomic_analysis_benchmark.questions.schema import PublicQuestion

    cohort = SimpleNamespace(name="c", path=tmp_path / "cohort")
    cohort.path.mkdir()
    questions = [PublicQuestion(id=f"c-Q{i}", category=1, text="Question?") for i in (1, 2)]
    monkeypatch.setattr(orchestrator, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(orchestrator, "resolve_cohorts", lambda spec: [cohort])
    monkeypatch.setattr(orchestrator.q_io, "load_public",
                        lambda name, _bank="shared": SimpleNamespace(questions=questions))
    monkeypatch.setattr(orchestrator.q_io, "load_gold", lambda name, bank="shared": SimpleNamespace(
        questions=[SimpleNamespace(id=q.id, classification="unambiguous") for q in questions]))
    monkeypatch.setattr(orchestrator, "require_supported_adapter", lambda command: "claude_code")
    monkeypatch.setattr(orchestrator, "sandbox_backend_provenance", lambda: {"backend": "bubblewrap"})
    monkeypatch.setattr(orchestrator, "run_isolation_preflight", lambda: {"passed": True})
    monkeypatch.setattr(orchestrator, "audit_agent_artifacts", lambda root: [])
    pinned = AgentCli(name="claude_code", bin_env="CLAUDE_BIN", executable="/opt/x/claude")
    monkeypatch.setattr(orchestrator, "resolve_agent_cli", lambda adapter: (pinned, {
        "cli": "claude_code", "executable_source": "PATH", "pinned": True,
        "version_at_start": "2.1.337 (Claude Code)"}))
    seen_cli = []

    def fake_run_one_question(**kwargs):
        seen_cli.append(kwargs["agent_cli"])
        versions = (["2.1.241 (Claude Code)", "2.1.337 (Claude Code)"]
                    if kwargs["q"].id == "c-Q2" else ["2.1.337 (Claude Code)"])
        qrun = QuestionRun(question_id=kwargs["q"].id, cohort="c", category=1)
        qrun.analyze = {"attempts": [{"agent_cli_version": v} for v in versions]}
        return qrun

    monkeypatch.setattr(orchestrator, "_run_one_question", fake_run_one_question)
    run_dir = orchestrator.run_analyze(agent_cmd="bash adapters/claude_code/run.sh",
                                       agent_name="claude", max_parallel=1, run_id="cli-run")

    assert seen_cli == [pinned, pinned]
    cli = json.loads((run_dir / "manifest.json").read_text())["agent_provenance"]["agent_cli"]
    assert cli == {
        "cli": "claude_code", "executable_source": "PATH", "pinned": True,
        "version_at_start": "2.1.337 (Claude Code)",
        "attempts_by_version": {"2.1.241 (Claude Code)": 1, "2.1.337 (Claude Code)": 2},
        "consistent": False, "version": None,
    }
    # The pinned path stays out of the manifest.
    assert "/opt/x/claude" not in (run_dir / "manifest.json").read_text()
