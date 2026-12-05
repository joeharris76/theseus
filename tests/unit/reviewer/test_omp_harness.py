from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer import commands, omp_pin
from theseus_reviewer._vendor import yaml
from theseus_reviewer.commands import (
    FORBIDDEN_FLAGS,
    build,
    build_omp,
    write_overlay,
)
from theseus_reviewer.policy import Reviewer
from theseus_reviewer.runner import Invocation, execute

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WS = Path("/work/space")
PROMPT = "review this"
SELECTOR = "anthropic/claude-opus-5-5"


@pytest.fixture(autouse=True)
def pinned_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(omp_pin.BINARY_ENV, sys.executable)


def _reviewer(**overrides: Any) -> Reviewer:
    base: dict[str, Any] = {
        "name": "omp-probe",
        "harness": "omp",
        "family": "claude",
        "pool": "claude",
        "model": SELECTOR,
        "effort": "medium",
        "role": "review",
        "read_only": "hard",
        "reads_files": True,
        "timeout_minutes": 25,
        "enabled": True,
    }
    base.update(overrides)
    return Reviewer(**base)


def test_omp_argv_is_locked_down_reviewer(tmp_path: Path) -> None:
    invocation = build(_reviewer(), WS, PROMPT, tmp_path)
    argv = invocation.argv
    assert argv[0] == sys.executable
    assert "--print" in argv and argv[argv.index("--mode") + 1] == "json"
    assert argv[argv.index("--model") + 1] == SELECTOR
    assert argv[argv.index("--thinking") + 1] == "medium"
    assert argv[argv.index("--tools") + 1] == "read,grep,glob"
    assert "--no-extensions" in argv and "--no-lsp" in argv
    assert "--no-skills" in argv and "--no-rules" in argv
    assert argv[argv.index("--approval-mode") + 1] == "always-ask"
    assert "--no-title" in argv and "--no-session" in argv
    assert argv[argv.index("--add-dir") + 1] == str(WS)
    assert argv[argv.index("--config") + 1] == str(tmp_path / "omp-review-overlay.yml")
    assert PROMPT not in argv
    assert invocation.stdin_path == tmp_path / "omp-prompt.txt"
    assert invocation.stdin_path.read_text(encoding="utf-8") == PROMPT
    if os.name != "nt":
        assert stat.S_IMODE(invocation.stdin_path.stat().st_mode) == 0o600
    assert invocation.cwd == tmp_path / "omp-cwd"
    assert invocation.cwd != WS
    assert invocation.output_file is None
    joined = " ".join(argv)
    assert not any(flag in joined for flag in FORBIDDEN_FLAGS)


def test_omp_rejects_unknown_thinking_level(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        build_omp(selector=SELECTOR, effort="ultra", workspace=WS, scratch=tmp_path, prompt=PROMPT)


@pytest.mark.parametrize(
    ("version", "strict"),
    [("18.20.0", False), ("19.1.9", False), ("19.2.0", True), ("19.4.4", True), ("20.0.0-rc.1", True)],
)
def test_the_reviewer_allows_only_the_read_tools_on_omp_builds_that_honour_no_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, version: str, strict: bool
) -> None:
    monkeypatch.setattr(commands, "_binary_version", lambda binary: version)
    argv = build(_reviewer(), WS, PROMPT, tmp_path).argv
    assert argv[argv.index("--tools") + 1] == "read,grep,glob"
    assert ("--no-tools" in argv) is strict


def test_overlay_pins_reviewer_safety_and_keeps_omp_fallbacks(tmp_path: Path) -> None:
    overlay = yaml.safe_load(write_overlay(tmp_path).read_text(encoding="utf-8"))
    assert overlay["mcp"]["enableProjectConfig"] is False
    assert overlay["advisor"]["enabled"] is False
    assert overlay["read"]["summarize"]["enabled"] is False
    assert overlay["fetch"]["enabled"] is False
    assert set(overlay["disabledProviders"]) == {
        "native",
        "omp-plugins",
        "claude",
        "agent-plugins",
        "codex",
        "agents",
        "claude-plugins",
        "gemini",
        "opencode",
        "cursor",
        "windsurf",
        "cline",
        "github",
        "vscode",
        "agents-md",
        "claude-md",
        "custom-context",
        "mcp-json",
        "ssh-json",
    }
    assert "retry" not in overlay


def test_env_passes_the_gateway_token_and_drops_provider_and_broker_variables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OMP_GATEWAY_TOKEN", "gateway-test")
    monkeypatch.setenv("ANTHROPIC_OAUTH_TOKEN", "oauth-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OMP_AUTH_BROKER_URL", "https://broker.invalid")
    monkeypatch.setenv("OMP_AUTH_BROKER_TOKEN", "broker-test")
    monkeypatch.setenv("UNRELATED_SECRET", "shh")
    env = build_omp(selector="@smol", effort="", workspace=WS, scratch=tmp_path, prompt=PROMPT).env
    assert env["OMP_GATEWAY_TOKEN"] == "gateway-test"
    for dropped in (
        "ANTHROPIC_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "OMP_AUTH_BROKER_URL",
        "OMP_AUTH_BROKER_TOKEN",
        "UNRELATED_SECRET",
    ):
        assert dropped not in env


def test_execute_honors_invocation_env(tmp_path: Path) -> None:
    argv = (sys.executable, "-c", "import os,sys; sys.exit(0 if os.environ.get('REVIEW_PROBE')=='1' else 3)")
    base = {"PATH": os.environ["PATH"]}
    ok = execute(Invocation(argv, tmp_path, None, {**base, "REVIEW_PROBE": "1"}), 60)
    assert ok.exit_code == 0
    missing = execute(Invocation(argv, tmp_path, None, dict(base)), 60)
    assert missing.exit_code == 3
