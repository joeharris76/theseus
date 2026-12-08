from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from . import (
    absence,
    coverage,
    credentials,
    derived,
    evidence,
    omp_pin,
    processes,
    projection,
    protocol,
    redaction_check,
)
from .brief import create_exclusive
from .commands import SCOPED_CONTEXT_SINCE, Invocation, build
from .diff import SINCE_STAGED_NAME, STAGED_DIFF_NAME
from .policy import Reviewer
from .verdict import (
    INCOMPLETE,
    SHIP,
    SHIP_WITH_FIXES,
    VerdictError,
    extract_omp_text,
    normalize_reviewer,
    omp_stream_without_answer,
    omp_terminal_error,
    parse_output,
    shape_fingerprint,
    validate,
)

CAPTURE_SCHEMA = 2
COMPACTED_REASON = "the reviewer's context was compacted"


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool


@dataclass(frozen=True)
class ReviewOutcome:
    verdict: dict[str, Any] | None
    missing: absence.Absence | None
    diagnostic: str
    capture: dict[str, Any] | None = None


def _git(workspace: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(workspace), *args], capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def stage_pull_request_diff(source: Path, workspace: Path, name: str = STAGED_DIFF_NAME) -> Path | None:
    target = workspace / name
    exclude = _git(workspace, "rev-parse", "--git-path", "info/exclude")
    if not source.is_file() or not exclude or os.path.lexists(target):
        return None
    data = source.read_bytes()
    if not data.decode("utf-8").strip():
        return None
    exclude_path = workspace / exclude
    try:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        with exclude_path.open("a", encoding="utf-8") as handle:
            handle.write(f"/{name}\n")
        create_exclusive(target, data)
    except OSError:
        return None
    return target


def _plan_protected(plan: Mapping[str, Any]) -> Callable[[str], bool]:
    protected = plan.get("evidence_protected_files")
    if protected is None:
        return lambda path: True
    paths = frozenset(protected)
    return lambda path: path in paths


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    except OSError:
        return "unreadable"


def _stdin(invocation: Invocation) -> AbstractContextManager[IO[bytes] | int]:
    if invocation.stdin_path is None:
        return nullcontext(subprocess.DEVNULL)
    return invocation.stdin_path.open("rb")


def execute(invocation: Invocation, timeout_seconds: int) -> RunResult:
    bystanders = processes.children() if processes.OrphanWatch.active else frozenset()
    with (
        _stdin(invocation) as stdin_file,
        tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace", dir=invocation.cwd) as stdout_file,
        tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace", dir=invocation.cwd) as stderr_file,
    ):
        try:
            process = subprocess.Popen(
                list(invocation.argv),
                cwd=invocation.cwd,
                stdin=stdin_file,
                stdout=stdout_file,
                stderr=stderr_file,
                start_new_session=True,
                env=dict(invocation.env) if invocation.env is not None else None,
            )
        except OSError as exc:
            return RunResult(None, "", str(exc), False)
        timed_out = False
        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            timed_out = True
        survivors = processes.confirm_exit(process.pid, bystanders)
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout, stderr = stdout_file.read(), stderr_file.read()
    if survivors:
        raise processes.HarnessLeakError(survivors)
    return RunResult(process.returncode, stdout, stderr, timed_out)


def reset_workspace(workspace: Path) -> None:
    _git(workspace, "reset", "--hard", "--quiet", "HEAD")
    _git(workspace, "clean", "-ffdxq")


def _credentials() -> tuple[str, ...]:
    return credentials.known()


def _diagnostic(harness: str, result: RunResult) -> str:
    stdout = "" if harness == "omp" else result.stdout
    return absence.excerpt(stdout, result.stderr, _credentials())


def _unparsed(harness: str, output: str, fallback: str) -> str:
    text = extract_omp_text(output) if harness == "omp" else output
    return absence.unparsed(text, _credentials()) if text.strip() else fallback


def _event(line: str) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def _streaming(event: Any) -> bool:
    return isinstance(event, dict) and str(event.get("type", "")).endswith("_update")


def _scrubbed(value: Any) -> Any:
    if isinstance(value, str):
        return absence.scrub_long_tokens(value)
    if isinstance(value, list):
        return [_scrubbed(item) for item in value]
    if isinstance(value, dict):
        return {_scrubbed(credentials.redact(key)): _scrubbed(item) for key, item in value.items()}
    return value


def _marker(kind: str, value: Any) -> str:
    return f"[{kind} withheld: {len(json.dumps(value))} characters]"


def _withheld(value: Any) -> Any:
    if isinstance(value, list):
        return [_withheld(item) for item in value]
    if not isinstance(value, dict):
        return value
    if value.get("type") == "thinking":
        return {"type": "thinking", "thinking": _marker("thinking", value.get("thinking", ""))}
    if value.get("role") == "toolResult" or value.get("type") == "tool_execution_end":
        return {
            key: _marker("tool output", item) if key in ("content", "result", "details") else _withheld(item)
            for key, item in value.items()
        }
    return {key: _withheld(item) for key, item in value.items()}


def _terminal(stdout: str, secrets: tuple[str, ...]) -> dict[str, Any] | None:
    error = omp_terminal_error(stdout)
    if error is None:
        return None
    message = absence.redact_detail(error.message, secrets)
    return {"status": error.status, "provider": error.provider, "message": message}


def capture(reviewer: Reviewer, result: RunResult, *, scoped: evidence.Trace | None = None) -> dict[str, Any]:
    secrets = _credentials()
    stdout = result.stdout if reviewer.harness == "omp" else ""
    parsed = [event for line in stdout.split("\n") if line.strip() if (event := _event(line)) is not None]
    events = [event for event in parsed if not _streaming(event)]
    return redaction_check.redact(
        {
            "schema": CAPTURE_SCHEMA,
            "reviewer": reviewer.name,
            "harness": reviewer.harness,
            "model": reviewer.model,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "terminal_error": _terminal(stdout, secrets),
            "stderr_excerpt": absence.excerpt("", result.stderr, secrets),
            "streaming_events_dropped": len(parsed) - len(events),
            **({"scoped": True} if scoped is not None else {}),
            "reads": _ledger(scoped if scoped is not None else evidence.trace(reviewer.harness, stdout)),
            "events": _scrubbed(redaction_check.redact(_withheld(events), secrets)),
        },
        secrets,
    )


def _ledger(run: evidence.Trace) -> list[dict[str, Any]]:
    return [
        {"path": path, "lines": [list(span) for span in ranges], "truncated": truncated, "elided": elided}
        for path, ranges, truncated, elided in run.ledger
    ]


def _with_trace(diagnostic: str, harness: str, run: evidence.Trace, plan: Mapping[str, Any], workspace: Path) -> str:
    if harness not in evidence.TRACED:
        return diagnostic
    required = plan.get("evidence_files", ())
    report = None
    if plan.get("brief_mode") != evidence.INLINE:
        report = evidence.evaluate(run, coverage.targets(plan, workspace), required, workspace)
    summary = evidence.describe(run, required, workspace, report)
    return f"{diagnostic} | {summary}" if diagnostic else summary


def _captured(reviewer: Reviewer, result: RunResult, scoped: evidence.Trace | None) -> dict[str, Any] | None:
    try:
        return capture(reviewer, result, scoped=scoped)
    except Exception:
        return None


def review(
    reviewer: Reviewer,
    *,
    workspace: Path,
    head_sha: str,
    prompt: str,
    scratch: Path,
    now: datetime,
    plan: Mapping[str, Any],
    artifacts: Mapping[str, Path] | None = None,
) -> ReviewOutcome:
    if _git(workspace, "rev-parse", "HEAD") != head_sha:
        return ReviewOutcome(None, absence.Absence(absence.ERROR, "the workspace is not at the reviewed head"), "")
    if not prompt:
        return ReviewOutcome(None, absence.Absence(absence.INVALID, "the brief is empty or truncated"), "")
    omp_version = str(plan.get("omp_version") or "")
    try:
        omp_pin.verified_binary(str(plan.get("omp_sha256") or ""))
        if omp_pin.VERSION_PATTERN.fullmatch(omp_version) is None:
            raise omp_pin.PinError("the plan carries no pinned omp version")
        if derived.is_validated_plan(plan) and omp_pin.version_key(omp_version) < SCOPED_CONTEXT_SINCE:
            raise omp_pin.PinError("validated review requires omp 19.4.6 or later for its scoped reader")
    except omp_pin.PinError as exc:
        return ReviewOutcome(None, absence.Absence(absence.ERROR, str(exc)), "")
    scratch.mkdir(parents=True, exist_ok=True)
    index = None
    invocation = None
    scoped = None
    staged = workspace / STAGED_DIFF_NAME
    try:
        if derived.is_validated_plan(plan):
            for name, target in (artifacts or {}).items():
                if (
                    name not in (STAGED_DIFF_NAME, SINCE_STAGED_NAME)
                    or target.name != name
                    or target.parent.resolve() != workspace.resolve()
                ):
                    raise projection.ProjectionError("the review index must use the pinned workspace patches")
            index = projection.write_review_index(
                workspace,
                scratch / "review-context.json",
                head=head_sha,
                omitted_paths=plan["derived"]["paths"],
                artifacts=artifacts,
            )
            inventory = json.loads(index.read_text(encoding="utf-8"))
            patches = inventory["artifacts"]
            since_patch = Path(patches[SINCE_STAGED_NAME]) if SINCE_STAGED_NAME in patches else None
            since_before = _digest(since_patch) if since_patch is not None else None
        invocation = (
            build(reviewer, None, prompt, scratch, omp_version, context_view=index)
            if index is not None
            else build(reviewer, workspace, prompt, scratch, omp_version)
        )
        staged_before = _digest(staged)
        result = execute(invocation, reviewer.timeout_minutes * 60)
        if index is not None:
            scoped = evidence.scoped_trace(result.stdout, inventory["files"], patches)
            if since_patch is not None and _digest(since_patch) != since_before:
                scoped = evidence.Trace(scoped=True, scope_violation=True)
    except projection.ProjectionError as exc:
        return ReviewOutcome(None, absence.Absence(absence.ERROR, str(exc)), "")
    finally:
        if invocation is not None and invocation.stdin_path is not None:
            invocation.stdin_path.unlink(missing_ok=True)
        if index is not None:
            index.unlink(missing_ok=True)
    outcome = _judge(
        reviewer,
        invocation,
        result,
        workspace=workspace,
        staged_before=staged_before,
        now=now,
        plan=plan,
        scoped=scoped,
    )
    return replace(outcome, capture=_captured(reviewer, result, scoped))


def _judge(
    reviewer: Reviewer,
    invocation: Invocation,
    result: RunResult,
    *,
    workspace: Path,
    staged_before: str | None,
    now: datetime,
    plan: Mapping[str, Any],
    scoped: evidence.Trace | None = None,
) -> ReviewOutcome:
    output = result.stdout
    if invocation.output_file is not None:
        output = invocation.output_file.read_text(encoding="utf-8") if invocation.output_file.is_file() else ""
    diagnostic = _diagnostic(reviewer.harness, result)
    missing = absence.classify(
        reviewer.harness,
        result.exit_code,
        output,
        result.stderr,
        timed_out=result.timed_out,
        now=now,
    )
    if _git(workspace, "status", "--porcelain", "--untracked-files=all"):
        return ReviewOutcome(None, absence.Absence(absence.INVALID, "the reviewer changed the workspace"), diagnostic)
    if _digest(workspace / STAGED_DIFF_NAME) != staged_before:
        reason = "the reviewer changed the staged pull request diff"
        return ReviewOutcome(None, absence.Absence(absence.INVALID, reason), diagnostic)
    if scoped is not None and scoped.scope_violation:
        reason = "the reviewer executed a tool outside the scoped context or changed a pinned patch"
        return ReviewOutcome(None, absence.Absence(absence.INVALID, reason), diagnostic)
    if missing.absent:
        return ReviewOutcome(None, missing, diagnostic)
    run = scoped if scoped is not None else evidence.trace(reviewer.harness, result.stdout)
    if evidence.compacted(reviewer.harness, result.stdout):
        reason = absence.Absence(absence.INCOMPLETE, COMPACTED_REASON)
        return ReviewOutcome(None, reason, _with_trace(diagnostic, reviewer.harness, run, plan, workspace))
    if reviewer.harness == "omp" and omp_stream_without_answer(output):
        missing = absence.Absence(absence.EMPTY, "the reviewer ended without a final answer")
        return ReviewOutcome(None, missing, _with_trace(diagnostic, reviewer.harness, run, plan, workspace))
    payload: Any = None
    parsed = False
    rewrites: tuple[str, ...] = ()
    try:
        payload = parse_output(reviewer.harness, output)
        parsed = True
        normalized, rewrites = normalize_reviewer(payload)
        verdict = validate(normalized)
    except VerdictError as exc:
        unparsed = _with_trace(_unparsed(reviewer.harness, output, diagnostic), reviewer.harness, run, plan, workspace)
        if parsed:
            fingerprint = shape_fingerprint(payload, _credentials())
            unparsed = f"shape={fingerprint}\n{unparsed}"
        if rewrites:
            unparsed = f"rewrites={','.join(rewrites)}\n{unparsed}"
        detail = absence.redact_detail(str(exc), _credentials())
        return ReviewOutcome(None, absence.Absence(absence.INVALID, detail), unparsed)
    traced = _with_trace(diagnostic, reviewer.harness, run, plan, workspace)
    if rewrites:
        traced = f"rewrites={','.join(rewrites)}\n{traced}"
    if verdict.status == INCOMPLETE:
        reason = verdict.incomplete_reason or "the reviewer reported its review incomplete"
        return ReviewOutcome(None, absence.Absence(absence.INCOMPLETE, reason), traced)
    read = evidence.returned(run, workspace, head_only=run.scoped)
    verdict = evidence.mark_citations(verdict, workspace, protocol.disputed_claims(plan), read, exact=run.scoped)
    problem = protocol.contradiction(verdict, plan, workspace=workspace)
    if problem is not None:
        shaped = f"shape={shape_fingerprint(verdict.to_json(), _credentials())}\n{traced}"
        return ReviewOutcome(None, absence.Absence(absence.INVALID, problem), shaped)
    verdict = protocol.keep_disputes_open(verdict, plan)
    gap = evidence.check(
        verdict,
        clears=protocol.judge_planned(verdict, plan, workspace=workspace, read=read).decision
        in (SHIP, SHIP_WITH_FIXES),
        harness=reviewer.harness,
        brief_mode=plan["brief_mode"],
        workspace=workspace,
        required=tuple(plan.get("evidence_files", ())),
        run=run,
        targets=coverage.targets(plan, workspace),
        exempt_paths=tuple(plan.get("evidence_exempt_paths", ())),
        binary_files=tuple(plan.get("binary_files", ())),
        is_protected=_plan_protected(plan),
    )
    if gap is not None:
        return ReviewOutcome(
            None, absence.Absence(absence.INCOMPLETE, gap.reason, unread=gap.files, unseen=gap.unseen), traced
        )
    return ReviewOutcome(verdict.to_json(), None, traced)
