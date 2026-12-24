from __future__ import annotations

import ast
import re
import warnings
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path

from .verdict import MAX_SUMMARY, SHIP, SHIP_WITH_FIXES, Finding, Verdict, display_path, mentions_of, sanitize

MAX_RECORD_BYTES = 262144
MAX_SCANNED_BYTES = 4 * 1024 * 1024
MAX_PARSED_BYTES = 256 * 1024
MIN_QUOTE = 40
SETTLEABLE = ("Medium", "Low")
MIN_SHARED_WORDS = 3
NOTE_BUDGET = 3000
MAX_NOTE = 240
INVISIBLE_CLAIM = re.compile(
    r"(?:invalid|unexpected|stray)\s+(?:invisible|hidden|zero[- ]?width|non[- ]?printing|unprintable)\s+"
    r"(?:unicode\s+)?(?:characters?|chars?|code ?points?)\b",
    re.IGNORECASE,
)
_MARK = (
    r"(?:(?:an?|the|added|invisible|stray|hidden|literal) )*(?:U\+200B|zero[- ]width (?:space|character))"
    r"(?: (?:zero[- ]width (?:space|character)|character|\((?:U\+200B|zero[- ]width space)\)))?"
)
_MARKED_AT = r"`@(?:[A-Za-z_][A-Za-z0-9_.]*\(?)?`"
MARK_TITLE = re.compile(
    r"(?:Invalid|Unexpected|Stray) (?:(?:source|invisible|zero[- ]width|non-printable|U\+200B) )*character"
    r"(?:: (?P<label>(?:[\w-]+ ){0,3})(?:decorator|import|line|module|file))?",
    re.I,
)
MARK_SENTENCES = tuple(
    re.compile(sentence, re.I)
    for sentence in (
        rf"The (?:(?:added|new|changed|decorator|test|source) )*(?:line|decorator|module|file) (?:contains|has|starts with|"
        rf"begins with) {_MARK} (?:(?:immediately|directly) )?before {_MARKED_AT}(?:, which Python rejects(?: as an? invalid"
        rf" (?:non-printable )?character)?)?\.",
        r"(?:Python|Pytest) cannot (?:parse|collect|compile)(?: or (?:parse|collect|compile))? (?:this|the)"
        r" (?:test )?(?:module|file)(?:, so (?:runs|shards|jobs) that (?:collect|import) it fail)?\.",
        rf"(?:Remove|Delete) {_MARK}(?: so (?:that )?the (?:line|decorator) (?:starts|begins) with {_MARKED_AT})?\.",
    )
)
_LABEL = re.compile(r"(?:Problem|Impact|Fix): ")
_REJECTED_SOURCE = re.compile(r"rejects|cannot", re.I)
WHITESPACE_CLAIM = re.compile(r"\b(?:spaces?|tabs?|whitespace|trailing|leading|blank|newlines?|line endings?)\b", re.I)
ENCODABLE = re.compile(
    rb"\\|&#|%c|:c\}|\b\d{3,}\b|&[A-Za-z][A-Za-z0-9]*;|%[0-9A-Fa-f]{2}|\bU&'|\bX'|"
    rb"\b(?:N?CHAR|CHR|UNICHR|UNISTR|fromCharCode|fromCodePoint|CODE_POINTS_TO_STRING|unhex|decode|lookup|fromhex|unichr|bytes|bytearray|struct|codecs|encode|from_bytes|ord|char\w*|normalize|format|rune)\b|\b0x[0-9A-Fa-f]{2}",
    re.IGNORECASE,
)
MENTION_MARK = re.compile(rb"@[^@\s]")
PRESENCE = re.compile(
    r"\b(?:invalid|contains?|containing|has|have|found|unexpected|stray|embedded|present|includes?)\b", re.I
)
HANDLING = re.compile(r"strip|reject|handl|validat|sanitiz|filter|normaliz|remov|detect|escap|check|scrub|allow", re.I)
ESCAPE_NAMED = re.compile(r"\\[ux][0-9a-fA-F]|U\+[0-9a-fA-F]{2,}|&#x?[0-9a-fA-F]+;|\bescape")
_WHITESPACE = re.compile(r"\s+")
_SIGNIFICANT = re.compile(r"[a-z0-9_]{4,}")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]|$)")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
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


def _outline(text: str) -> list[tuple[int, str, list[str]]]:
    nodes: list[tuple[int, str, list[str]]] = [(0, "", [])]
    opened: str | None = None
    for line in text.splitlines():
        fence = _FENCE.match(line)
        if fence and opened is None:
            opened = fence.group(1)
        elif fence and fence.group(1)[0] == opened[0] and len(fence.group(1)) >= len(opened) and not line.strip(" `~"):
            opened = None
        match = None if opened else _HEADING.match(line)
        if match:
            nodes.append((len(match.group(1)), line, []))
        else:
            nodes[-1][2].append(line)
    return nodes


def _sections(text: str) -> frozenset[str]:
    nodes = _outline(text)
    sections: set[str] = set()
    for index, (level, heading, _) in enumerate(nodes):
        end = next((j for j in range(index + 1, len(nodes)) if nodes[j][0] <= level), len(nodes))
        lines = [line for _, head, body in nodes[index:end] for line in (*([head] if head else []), *body)]
        if index and lines and lines[0] == heading:
            lines = lines[1:]
        content = _TRAILING_MARKS.sub("", _words("\n".join(lines)))
        floor, alone, chain = level, True, [heading] if index else []
        for j in range(index - 1, -1, -1):
            if nodes[j][0] < floor:
                floor = nodes[j][0]
                alone = alone and not any(line.strip() for line in nodes[j][2])
                chain = [nodes[j][1], *chain] if nodes[j][1] else chain
        if content and alone:
            sections.add(_TRAILING_MARKS.sub("", _words(" ".join([*chain, content]))))
    return frozenset(sections)


def _head_text(workspace: Path, path: str) -> str | None:
    root = workspace.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root) or not target.is_file() or target.stat().st_size > MAX_RECORD_BYTES:
        return None
    try:
        return target.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return None


def _names_a_mention(cited: list[bytes], mentions: frozenset[str]) -> bool:
    return any(token in mentions for line in cited for token in mentions_of(line.decode("ascii")))


def _printable_ascii_bytes(workspace: Path, finding: Finding) -> bytes | None:
    if not _PRINTABLE_ASCII.issuperset(finding.file.encode("utf-8")):
        return None
    root = workspace.resolve()
    link = root / finding.file
    target = link.resolve()
    if (
        link.is_symlink()
        or not target.is_relative_to(root)
        or not _PRINTABLE_ASCII.issuperset(str(target.relative_to(root)).encode("utf-8"))
        or not target.is_file()
        or target.stat().st_size > MAX_SCANNED_BYTES
    ):
        return None
    data = target.read_bytes()
    return data if _PRINTABLE_ASCII.issuperset(data) else None


def _cites_only_mentions(data: bytes, finding: Finding) -> bool:
    lines = data.split(b"\n")
    cited = lines[finding.line - 1 : finding.end_line or finding.line]
    return (
        ENCODABLE.search(data) is None
        and (finding.end_line or finding.line) <= len(lines)
        and all(MENTION_MARK.search(line) for line in cited)
        and _names_a_mention(cited, finding.mentions)
    )


def _recorded_decision(workspace: Path, records: Mapping[str, str]) -> Reason:
    documents: dict[str, frozenset[str]] = {}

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
            base_text = records[path]
            documents[path] = _sections(base_text) if _head_text(workspace, path) == base_text else frozenset()
        if _TRAILING_MARKS.sub("", _words(quote)) not in documents[path]:
            return None
        headings = " > ".join(line.strip() for line in quote.splitlines() if line.lstrip().startswith("#"))
        where = f' under "{headings[:80]}"' if headings else ""
        return f"it argues against an owner decision recorded in {display_path(path)[:80]}{where} on the base branch"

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
        data = _printable_ascii_bytes(workspace, finding)
        if data is None or not _cites_only_mentions(data, finding):
            return None
        return "its cited lines carry an @ that the review brief prefixes with a zero-width space, and the file holds only printable ASCII"

    return reason


def _mark_claim_label(finding: Finding) -> list[str] | None:
    """The title's label words when the finding makes only the mark claim, else None. Unknown, cut or redacted text fails."""
    title = MARK_TITLE.fullmatch(finding.title)
    sentences = [_LABEL.sub("", part, count=1) for part in re.split(r"(?<=\.)\s+", finding.detail.strip())]
    if (
        title is None
        or finding.replacement is not None
        or len(finding.mentions) != 1
        or MARK_SENTENCES[0].fullmatch(sentences[0]) is None
        or not all(any(shape.fullmatch(sentence) for shape in MARK_SENTENCES) for sentence in sentences)
        or _REJECTED_SOURCE.search(finding.detail) is None
    ):
        return None
    return (title["label"] or "").casefold().split()


def _decorated_names(tree: ast.Module, mention: str) -> Iterator[list[str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            decorators = (item.func if isinstance(item, ast.Call) else item for item in node.decorator_list)
            if any(ast.unparse(item).casefold() == mention for item in decorators):
                yield node.name.casefold().split("_")


def _absent_brief_mark(workspace: Path) -> Reason:
    """Settles, at any severity, only the claim that the brief's own U+200B before an @ makes Python source invalid."""

    def reason(finding: Finding) -> str | None:
        label = _mark_claim_label(finding) if finding.file.endswith(".py") else None
        data = _printable_ascii_bytes(workspace, finding) if label is not None else None
        if label is None or data is None or len(data) > MAX_PARSED_BYTES:
            return None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                # Bytes, not text: a coding declaration can turn ASCII bytes into a real U+200B.
                tree = ast.parse(data)
            (mention,) = finding.mentions
            if not any(set(label) <= set(name) for name in _decorated_names(tree, mention)):
                return None
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None
        return "it reports the zero-width space that the review brief puts before an @, and the file is printable ASCII that Python parses"

    return reason


def withhold(
    verdict: Verdict,
    workspace: Path,
    records: Mapping[str, str] | None = None,
    *,
    verify_invisible: bool = False,
) -> Verdict:
    if verdict.listed > len(verdict.defects):
        return verdict
    checks = [_absent_invisible_character(workspace), _absent_brief_mark(workspace)] if verify_invisible else []
    if records:
        checks.append(_recorded_decision(workspace, records))
    kept: list[Finding] = []
    notes: list[str] = []
    used = 0
    for finding in verdict.defects:
        reasons = [reason for check in checks if (reason := check(finding)) is not None]
        label = f"Withheld, {reasons[0]}: " if reasons else ""
        tail = f"line {finding.line} {finding.title[:80]!r} in {display_path(finding.file)[-60:]}"
        note = sanitize(f"{label}{tail}.", 4 * MAX_NOTE)
        if reasons and used + len(note) + 1 <= NOTE_BUDGET:
            notes.append(note)
            used += len(note) + 1
        else:
            kept.append(finding)
    if not notes:
        return verdict
    remaining = verdict.listed - len(notes)
    decision = SHIP if verdict.decision == SHIP_WITH_FIXES and remaining <= 0 and not kept else verdict.decision
    summary = sanitize(" ".join((*notes, verdict.summary)).strip(), MAX_SUMMARY)
    return replace(verdict, defects=tuple(kept), defect_count=max(remaining, 0), decision=decision, summary=summary)
