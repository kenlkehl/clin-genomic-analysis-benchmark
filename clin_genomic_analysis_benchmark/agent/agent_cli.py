"""Pin the agent CLI an analyze run uses, and record its version on every attempt.

Each adapter drives one agent CLI (Claude Code, Codex, OpenCode or Antigravity)
and finds it through an override variable such as ``CLAUDE_BIN``, falling back
to ``PATH``. The harness resolves the CLI once per run to an absolute,
symlink-free path and hands that path to every attempt through the same
variable. A reinstall that briefly removes the usual ``PATH`` entry then makes
an attempt fail instead of silently running another copy further down ``PATH``.

An in-place update can still change the build mid-run, so the harness reads
``<cli> --version`` at run start and again just before every attempt. The
version is recorded per attempt in ``runs.json`` and summarised in the
manifest's ``agent_provenance.agent_cli``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

# (adapter-name prefix, CLI name, adapter override variable, default command)
_CLIS = (
    ("claude_code", "claude_code", "CLAUDE_BIN", "claude"),
    ("codex_", "codex", "CODEX_BIN", "codex"),
    ("opencode_", "opencode", "OPENCODE_BIN", "opencode"),
    ("antigravity_", "antigravity", "AGY_BIN", "agy"),
)
# ``--version`` needs no credentials; run it with only these host variables.
_PROBE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
_NO_AUTO_UPDATE_ENV = {"AGY_CLI_DISABLE_AUTO_UPDATE": "true", "DISABLE_AUTOUPDATER": "1"}
_PROBE_TIMEOUT_SECONDS = 30
_MAX_VERSION_CHARS = 200
UNRECORDED = "unrecorded"
_START_KEYS = ("cli", "executable_source", "pinned", "version_at_start", "error")


def cli_spec(adapter: str) -> Optional[tuple[str, str, str]]:
    """(CLI name, override variable, default command) for an adapter, or None."""
    for prefix, name, bin_env, default in _CLIS:
        if adapter == prefix or adapter.startswith(prefix):
            return name, bin_env, default
    return None


@dataclass(frozen=True)
class AgentCli:
    name: str
    bin_env: str
    executable: str

    def environment(self, base: Mapping[str, str]) -> dict[str, str]:
        """``base`` with the adapter's override variable set to the pinned path."""
        return {**base, self.bin_env: self.executable}

    def probe(self) -> tuple[Optional[str], Optional[str]]:
        """(version, error) from ``<executable> --version``."""
        return probe_version(self.executable)

    def version(self) -> Optional[str]:
        return self.probe()[0]


def probe_version(executable: str) -> tuple[Optional[str], Optional[str]]:
    env = {name: os.environ[name] for name in _PROBE_ENV if os.environ.get(name)}
    # A host CLI call can update the CLI in place (an `agy` call did on
    # 2026-12-05); the probe must never be the thing that changes the build.
    env.update(_NO_AUTO_UPDATE_ENV)
    try:
        proc = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return None, f"--version timed out after {_PROBE_TIMEOUT_SECONDS}s"
    except OSError as exc:
        return None, f"--version could not run: {exc.strerror or exc.__class__.__name__}"
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if proc.returncode != 0 or not lines:
        return None, f"--version exited {proc.returncode} with no version line"
    return lines[0][:_MAX_VERSION_CHARS], None


def resolve_agent_cli(
    adapter: str, env: Optional[Mapping[str, str]] = None
) -> tuple[Optional[AgentCli], Optional[dict[str, Any]]]:
    """Pin the adapter's CLI. Returns (cli or None, start record or None).

    The record is None for adapters that drive no known CLI. When the CLI
    cannot be found the record carries the error and nothing is pinned; the
    adapter then resolves the command itself, as it would without the harness.
    """
    spec = cli_spec(adapter)
    if spec is None:
        return None, None
    name, bin_env, default = spec
    env = os.environ if env is None else env
    override = env.get(bin_env, "").strip()
    requested = override or default
    found = (requested if Path(requested).is_absolute()
             else shutil.which(requested, path=env.get("PATH")))
    record: dict[str, Any] = {
        "cli": name,
        "executable_source": bin_env if override else "PATH",
        "pinned": False,
    }
    if not found or not Path(found).is_file():
        record["version_at_start"] = None
        record["error"] = f"{requested!r} not found"
        return None, record
    cli = AgentCli(name=name, bin_env=bin_env, executable=str(Path(found).resolve()))
    version, error = cli.probe()
    record["pinned"] = True
    record["version_at_start"] = version
    if error:
        record["error"] = error
    return cli, record


def summarize_agent_cli(
    start: Optional[Mapping[str, Any]], runs: Iterable[Mapping[str, Any]]
) -> Optional[dict[str, Any]]:
    """Manifest summary: ``start`` plus the versions every attempt in ``runs`` used.

    ``runs`` are serialised question records (``runs.json`` entries). Attempts
    from runs made before versions were recorded count as ``unrecorded``.
    ``version`` is set only when the start check and every attempt agree.
    ``start`` may be an earlier summary; only its start-of-run fields are kept.
    """
    if start is None:
        return None
    counts: Counter[str] = Counter()
    for qrun in runs:
        for attempt in ((qrun.get("analyze") or {}).get("attempts") or []):
            counts[attempt.get("agent_cli_version") or UNRECORDED] += 1
    seen = set(counts)
    if start.get("pinned"):
        seen.add(start.get("version_at_start") or UNRECORDED)
    single = next(iter(seen)) if len(seen) == 1 else None
    summary = {key: start[key] for key in _START_KEYS if key in start}
    summary["attempts_by_version"] = dict(sorted(counts.items()))
    summary["consistent"] = single is not None and single != UNRECORDED
    summary["version"] = single if summary["consistent"] else None
    return summary
