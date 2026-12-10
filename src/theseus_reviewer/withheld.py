from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path

from .verdict import MAX_SUMMARY, SHIP, SHIP_WITH_FIXES, Finding, Verdict, display_path, sanitize

MAX_RECORD_BYTES = 262144
MAX_SCANNED_BYTES = 4 * 1024 * 1024
MIN_QUOTE = 40
SETTLEABLE = ("Medium", "Low")
MIN_SHARED_WORDS = 3
NOTE_BUDGET = 3000
MAX_NOTE = 240
INVISIBLE_CLAIM = re.compile(
    r"\b(?:(?:invisible|non[- ]?printing|unprintable|hidden)\s+(?:unicode\s+)?(?:characters?|chars?|joiners?|code ?points?)"
    r"|(?:bidi(?:rectional)?|non[- ]?printing|unprintable)\s+(?:unicode\s+)?controls?"
    r"|zero[- ]?width\s+(?:unicode\s+)?(?:characters?|chars?|spaces?|joiners?|code ?points?))\b",
    re.IGNORECASE,
)
WHITESPACE_CLAIM = re.compile(r"\b(?:spaces?|tabs?|whitespace|trailing|leading|blank|newlines?|line endings?)\b", re.I)
ENCODABLE = re.compile(rb"\\[uUxXN0-7]|&#|&[A-Za-z][A-Za-z0-9]*;|%[0-9A-Fa-f]{2}|U&'|CHR\s*\(|NCHAR\s*\(", re.I)
PRESENCE = re.compile(
    r"\b(?:invalid|contains?|containing|has|have|found|unexpected|stray|embedded|present|includes?)\b", re.I
)
HANDLING = re.compile(r"strip|reject|handl|validat|sanitiz|filter|normaliz|remov|detect|escap|check|scrub|allow", re.I)
ESCAPE_NAMED = re.compile(r"\\[ux][0-9a-fA-F]|U\+[0-9a-fA-F]{2,}|&#x?[0-9a-fA-F]+;|\bescape")
_WHITESPACE = re.compile(r"\s+")
_SIGNIFICANT = re.compile(r"[a-z0-9_]{4,}")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_STATEMENT_START = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s|#{1,6}\s|>)")
_LEADING_MARKS = re.compile(r"^[\s>*#+\-]*(?:\d+[.)]\s+)?")
_TRAILING_MARKS = re.compile(r"[\s.!?:;]+$")
STOPWORDS = frozenset(
    "that this these those with from have must should would could will shall when then than into onto upon over "
    "only also each every both such same more most some does done doing been being were what which where while "
    "their there they them your about after before because change changes changed file files code line lines "
    "never always about through without within against".split()
)
_PRINTABLE_ASCII = frozenset([9, 10, *range(0x20, 0x7F)])

Reason = Callable[[Finding], str | None]


def _words(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip().casefold()


def _significant(text: str) -> frozenset[str]:
    return frozenset(_SIGNIFICANT.findall(text.casefold())) - STOPWORDS


def _paragraphs(text: str) -> list[str]:
    paragraphs: list[str] = []
    current = ""
    for line in text.splitlines():
        if not line.strip() or _STATEMENT_START.match(line):
            paragraphs.append(current)
            current = line if line.strip() else ""
        else:
            current = f"{current} {line.strip()}" if current else line
    return [*paragraphs, current]


def _statements(text: str) -> str:
    parts = (
        _TRAILING_MARKS.sub("", _words(_LEADING_MARKS.sub("", sentence)))
        for paragraph in _paragraphs(text)
        for sentence in _SENTENCE_END.split(paragraph)
    )
    return "\n" + "\n".join(part for part in parts if part) + "\n"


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


def _head_text(workspace: Path, path: str) -> str | None:
    root = workspace.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root) or not target.is_file() or target.stat().st_size > MAX_RECORD_BYTES:
        return None
    try:
        return target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


def _printable_ascii_file(workspace: Path, finding: Finding) -> bool:
    root = workspace.resolve()
    target = (root / finding.file).resolve()
    if not target.is_relative_to(root) or not target.is_file() or target.stat().st_size > MAX_SCANNED_BYTES:
        return False
    data = target.read_bytes()
    return (
        _PRINTABLE_ASCII.issuperset(data)
        and ENCODABLE.search(data) is None
        and (finding.end_line or finding.line) <= data.count(b"\n") + 1
    )


def _recorded_decision(workspace: Path, base_sha: str, records: frozenset[str]) -> Reason:
    documents: dict[str, str] = {}

    def reason(finding: Finding) -> str | None:
        if finding.settled_by is None or finding.severity not in SETTLEABLE:
            return None
        path, quote = finding.settled_by
        if path not in records:
            return None
        if len(quote.strip()) < MIN_QUOTE:
            return None
        if len(_significant(quote) & _significant(f"{finding.title} {finding.detail}")) < MIN_SHARED_WORDS:
            return None
        if path not in documents:
            base_text = _base_text(workspace, base_sha, path)
            unchanged = _head_text(workspace, path) == base_text
            documents[path] = _statements(base_text) if unchanged else ""
        if _statements(quote) not in documents[path]:
            return None
        return f"it argues against an owner decision recorded in {display_path(path)} on the base branch"

    return reason


def _absent_invisible_character(workspace: Path) -> Reason:
    def reason(finding: Finding) -> str | None:
        text = f"{finding.title} {finding.detail}"
        if (
            finding.severity not in SETTLEABLE
            or INVISIBLE_CLAIM.search(finding.title) is None
            or PRESENCE.search(text) is None
            or ESCAPE_NAMED.search(text)
            or WHITESPACE_CLAIM.search(text)
            or HANDLING.search(text)
        ):
            return None
        if not _printable_ascii_file(workspace, finding):
            return None
        return "its file holds only printable ASCII with no escape that could encode one, so it contains no invisible character"

    return reason


def withhold(
    verdict: Verdict,
    workspace: Path,
    base_sha: str | None,
    records: Iterable[str] = (),
    *,
    verify_invisible: bool = False,
) -> Verdict:
    checks = [_absent_invisible_character(workspace)] if verify_invisible else []
    recorded = frozenset(records)
    if base_sha and recorded:
        checks.append(_recorded_decision(workspace, base_sha, recorded))
    kept: list[Finding] = []
    notes: list[str] = []
    used = 0
    for finding in verdict.defects:
        reasons = [reason for check in checks if (reason := check(finding)) is not None]
        note = (
            f"{display_path(finding.file)}:{finding.line} {finding.title!r} withheld: {reasons[0]}." if reasons else ""
        )
        note = sanitize(note, MAX_NOTE)
        if reasons and used + len(note) + 1 <= NOTE_BUDGET:
            notes.append(note)
            used += len(note) + 1
        else:
            kept.append(finding)
    if not notes:
        return verdict
    remaining = verdict.listed - len(notes)
    decision = SHIP if verdict.decision == SHIP_WITH_FIXES and remaining <= 0 else verdict.decision
    summary = sanitize(" ".join((*notes, verdict.summary)).strip(), MAX_SUMMARY)
    return replace(verdict, defects=tuple(kept), defect_count=max(remaining, 0), decision=decision, summary=summary)
