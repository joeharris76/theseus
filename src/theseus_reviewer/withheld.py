from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from .verdict import MAX_SUMMARY, SHIP, SHIP_WITH_FIXES, Finding, Verdict, display_path, sanitize

MAX_RECORD_BYTES = 262144
MIN_QUOTE = 12
INVISIBLE_CLAIM = re.compile(
    r"invisible|zero[- ]?width|non[- ]?printing|unprintable|hidden (?:unicode|character)|bidi|control character",
    re.IGNORECASE,
)
_WHITESPACE = re.compile(r"\s+")
_PRINTABLE_ASCII = frozenset([9, *range(0x20, 0x7F)])

Reason = Callable[[Finding], str | None]


def _words(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip().casefold()


def _base_text(workspace: Path, base_sha: str, path: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(workspace), "show", f"{base_sha}:{path}"], capture_output=True, check=False
    )
    if result.returncode != 0 or len(result.stdout) > MAX_RECORD_BYTES:
        return ""
    try:
        return result.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _cited_lines(workspace: Path, finding: Finding) -> list[bytes] | None:
    root = workspace.resolve()
    target = (root / finding.file).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return None
    lines = target.read_bytes().split(b"\n")
    last = finding.end_line or finding.line
    return lines[finding.line - 1 : last] if last <= len(lines) else None


def _recorded_decision(workspace: Path, base_sha: str) -> Reason:
    documents: dict[str, str] = {}

    def reason(finding: Finding) -> str | None:
        if finding.settled_by is None:
            return None
        path, quote = finding.settled_by
        if len(_words(quote)) < MIN_QUOTE:
            return None
        if path not in documents:
            documents[path] = _words(_base_text(workspace, base_sha, path))
        if _words(quote) not in documents[path]:
            return None
        return f"it argues against an owner decision recorded in {display_path(path)} on the base branch"

    return reason


def _absent_invisible_character(workspace: Path) -> Reason:
    def reason(finding: Finding) -> str | None:
        if INVISIBLE_CLAIM.search(f"{finding.title} {finding.detail}") is None:
            return None
        lines = _cited_lines(workspace, finding)
        if not lines or any(not _PRINTABLE_ASCII.issuperset(line) for line in lines):
            return None
        return "its cited lines hold only printable ASCII, so they contain no invisible character"

    return reason


def withhold(verdict: Verdict, workspace: Path, base_sha: str | None) -> Verdict:
    checks = [_absent_invisible_character(workspace)]
    if base_sha:
        checks.append(_recorded_decision(workspace, base_sha))
    kept: list[Finding] = []
    notes: list[str] = []
    for finding in verdict.defects:
        reasons = [reason for check in checks if (reason := check(finding)) is not None]
        if reasons:
            notes.append(f"{display_path(finding.file)}:{finding.line} {finding.title!r} withheld: {reasons[0]}.")
        else:
            kept.append(finding)
    if not notes:
        return verdict
    remaining = verdict.listed - len(notes)
    decision = SHIP if verdict.decision == SHIP_WITH_FIXES and remaining <= 0 else verdict.decision
    summary = sanitize(" ".join(part for part in (verdict.summary, *notes) if part), MAX_SUMMARY)
    return replace(verdict, defects=tuple(kept), defect_count=max(remaining, 0), decision=decision, summary=summary)
