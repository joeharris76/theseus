from __future__ import annotations

import contextlib
import functools
import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import omp_pin
from .brief import create_exclusive
from .credentials import GATEWAY_ENV
from .policy import OMP_THINKING_LEVELS, Reviewer

FORBIDDEN_FLAGS = ("--dangerously-skip-permissions", "--yolo", "--dangerously-bypass-approvals-and-sandbox")
OMP_READ_TOOLS = "read,grep,glob"
STRICT_TOOLS_SINCE = (19, 2, 0)
SCOPED_CONTEXT_SINCE = (19, 4, 6)
PROMPT_FILE = "omp-prompt.txt"
LOOPBACK_PROXY = re.compile(r"http://127\.0\.0\.1:\d{1,5}")
GATEWAY_NO_PROXY = "127.0.0.1,localhost,::1"
OMP_BASE_ENV = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "TZ", "USER", "LOGNAME", "SHELL")

OMP_OVERLAY_TEXT = """mcp:
  enableProjectConfig: false
advisor:
  enabled: false
contextPromotion:
  enabled: false
prewalk:
  enabled: false
  auto: "off"
compaction:
  enabled: false
  midTurnEnabled: false
read:
  summarize:
    enabled: false
fetch:
  enabled: false
disabledProviders:
  - native
  - omp-plugins
  - claude
  - agent-plugins
  - codex
  - agents
  - claude-plugins
  - gemini
  - opencode
  - cursor
  - windsurf
  - cline
  - github
  - vscode
  - agents-md
  - claude-md
  - custom-context
  - mcp-json
  - ssh-json
"""


@dataclass(frozen=True)
class Invocation:
    argv: tuple[str, ...]
    cwd: Path
    output_file: Path | None
    env: Mapping[str, str] | None = None
    stdin_path: Path | None = None


_gateway_proxy = ""


@contextlib.contextmanager
def gateway_proxy(proxy: str) -> Iterator[None]:
    global _gateway_proxy
    previous = _gateway_proxy
    _gateway_proxy = proxy if LOOPBACK_PROXY.fullmatch(proxy) else ""
    try:
        yield
    finally:
        _gateway_proxy = previous


def active_gateway_proxy() -> str:
    return _gateway_proxy


def omp_env() -> dict[str, str]:
    names = (*OMP_BASE_ENV, *GATEWAY_ENV)
    env = {name: value for name in names if (value := os.environ.get(name))}
    if _gateway_proxy:
        env.update(
            HTTPS_PROXY=_gateway_proxy,
            HTTP_PROXY=_gateway_proxy,
            PI_PROXY=_gateway_proxy,
            NO_PROXY=GATEWAY_NO_PROXY,
        )
    return env


def write_overlay(scratch: Path, text: str = OMP_OVERLAY_TEXT) -> Path:
    overlay = scratch / "omp-review-overlay.yml"
    overlay.write_text(text, encoding="utf-8")
    return overlay


def write_prompt(scratch: Path, prompt: str) -> Path:
    scratch.mkdir(parents=True, exist_ok=True)
    target = scratch / PROMPT_FILE
    target.unlink(missing_ok=True)
    create_exclusive(target, prompt.encode("utf-8"))
    return target


@functools.lru_cache(maxsize=8)
def _binary_version(binary: str) -> str:
    return omp_pin.reported_version(Path(binary))


def read_tools_args(version: str) -> tuple[str, ...]:
    strict = omp_pin.version_key(version) >= STRICT_TOOLS_SINCE
    return ("--tools", OMP_READ_TOOLS, "--no-tools") if strict else ("--tools", OMP_READ_TOOLS)


def build_omp(
    *,
    selector: str,
    effort: str,
    workspace: Path | None,
    scratch: Path,
    prompt: str,
    binary: Path | None = None,
    overlay_text: str = OMP_OVERLAY_TEXT,
    omp_version: str | None = None,
    context_view: Path | None = None,
) -> Invocation:
    if effort and effort not in OMP_THINKING_LEVELS:
        raise ValueError(f"unknown OMP thinking level {effort!r}")
    review_cwd = scratch / "omp-cwd"
    review_cwd.mkdir(parents=True, exist_ok=True)
    scoped = context_view is not None
    if scoped:
        overlay_text += (
            'dev:\n  autoqa: false\ngoal:\n  enabled: false\nmemory:\n  backend: "off"\nautolearn:\n  enabled: false\n'
        )
    overlay = write_overlay(scratch, overlay_text)
    thinking: tuple[str, ...] = ("--thinking", effort) if effort else ()
    omp = binary if binary is not None else omp_pin.required_binary()
    argv = (
        str(omp),
        "--cwd",
        str(review_cwd),
        *(("--add-dir", str(workspace)) if workspace is not None else ()),
        "--print",
        "--mode",
        "json",
        "--model",
        selector,
        *thinking,
        *(
            (
                "--tools",
                "",
                "--no-context-files",
                "--trusted-extension",
                str(Path(__file__).with_name("review-context.mjs")),
            )
            if scoped
            else (
                *(
                    read_tools_args(omp_version or _binary_version(str(omp)))
                    if workspace is not None
                    else ("--no-tools",)
                ),
                "--no-extensions",
            )
        ),
        "--no-lsp",
        "--no-skills",
        "--no-rules",
        "--approval-mode",
        "always-ask",
        "--no-title",
        "--no-session",
        "--config",
        str(overlay),
    )
    env = omp_env()
    if context_view is not None:
        env["THESEUS_REVIEW_VIEW"] = str(context_view)
    return Invocation(argv, review_cwd, None, env, write_prompt(scratch, prompt))


def build(
    reviewer: Reviewer,
    workspace: Path | None,
    prompt: str,
    scratch: Path,
    omp_version: str,
    *,
    context_view: Path | None = None,
) -> Invocation:
    if reviewer.harness == "omp":
        return build_omp(
            selector=reviewer.model,
            effort=reviewer.effort,
            workspace=workspace,
            scratch=scratch,
            prompt=prompt,
            omp_version=omp_version,
            context_view=context_view,
        )
    raise ValueError(f"unknown harness {reviewer.harness!r}")
