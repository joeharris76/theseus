from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import chain
from typing import TYPE_CHECKING, Any

from .diff import binary_notice_count, drop_files, hunk_index
from .gitmodes import ABSENT_MODE, REGULAR_MODE
from .globs import glob_match
from .limits import MAX_PATH

if TYPE_CHECKING:
    from .classifier import ChangedFile
    from .protocol import FileState

ENTRY_KEYS = frozenset({"name", "files", "summary", "attested_by"})
CODE_SUFFIXES = (".py", ".pyi", ".sh", ".js", ".ts", ".toml", ".cfg", ".ini", ".yml", ".yaml")
DERIVED_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
DERIVED_PATHS_MAX = 200
SUMMARY_SUFFIX = ".md"
ATTESTED_BY_MAX = 200
DATA_STATUS = "modified"
SUMMARY_STATUSES = ("modified", "added")
_CLASS = re.compile(r"\[[!^]?\]?[^\]]*\]")


class DerivedError(ValueError):
    pass


@dataclass(frozen=True)
class DerivedEntry:
    name: str
    files: tuple[str, ...]
    summary: str
    attested_by: str

    def digest(self) -> str:
        canonical = json.dumps(
            {
                "name": self.name,
                "files": sorted(self.files),
                "summary": self.summary,
                "attested_by": self.attested_by,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def is_data(self, path: str) -> bool:
        return any(glob_match(path, pattern) for pattern in self.files)


@dataclass(frozen=True)
class Eligible:
    entry: DerivedEntry
    paths: tuple[str, ...]
    diff: str

    @property
    def required(self) -> tuple[str, ...]:
        return (self.entry.summary,)

    @property
    def home(self) -> str:
        return self.entry.summary

    def to_plan(self) -> dict[str, Any]:
        return {
            "entry": self.entry.name,
            "digest": self.entry.digest(),
            "paths": list(self.paths),
            "summary": self.entry.summary,
            "attested_by": self.entry.attested_by,
        }


def _instance(pattern: str) -> str:
    text = _CLASS.sub(lambda match: _first_of(match.group(0)), pattern)
    return text.replace("*", "x").replace("?", "x")


def _first_of(group: str) -> str:
    body = group[1:-1].lstrip("!^")
    return body[:1] if body[:1] not in ("", "-") else "x"


def _bad_path(path: str) -> bool:
    return (
        not path
        or path.startswith("/")
        or path.endswith("/")
        or any(segment in ("", ".", "..") for segment in path.split("/"))
        or "\\" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
    )


_TOKEN = re.compile(r"\[[!^]?\]?[^\]]*\]|.", re.DOTALL)


def _code_like(segment: str) -> bool:
    tokens = _TOKEN.findall(segment)
    for suffix in CODE_SUFFIXES:
        for cut in range(len(tokens) + 1):
            if fnmatch.fnmatchcase(suffix, "".join(tokens[cut:])):
                return True
    return any(fnmatch.fnmatchcase(name, segment) for name in ("conftest", "conftest.py"))


def _check_pattern(pattern: str, label: str, gate_paths: Sequence[str]) -> None:
    if not isinstance(pattern, str) or _bad_path(pattern):
        raise DerivedError(f"{label} must be a relative path pattern")
    segments = pattern.split("/")
    if "**" in segments or any("**" in segment for segment in segments):
        raise DerivedError(f"{label} {pattern!r} must not use **")
    if "[!" in pattern or "[^" in pattern:
        raise DerivedError(f"{label} {pattern!r} must not use a negated character class")
    if fnmatch.fnmatchcase(".github", segments[0]):
        raise DerivedError(f"{label} {pattern!r} may match a .github path")
    if _code_like(segments[-1]):
        raise DerivedError(f"{label} {pattern!r} may match a code file")
    instance = _instance(pattern)
    for gate in gate_paths:
        if fnmatch.fnmatchcase(instance, gate) or glob_match(gate, pattern):
            raise DerivedError(f"{label} {pattern!r} overlaps the gate path {gate!r}")


def parse_entries(raw: Any, gate_paths: Sequence[str]) -> tuple[DerivedEntry, ...]:
    if not isinstance(raw, list):
        raise DerivedError("evidence derived_paths must be a list")
    entries: list[DerivedEntry] = []
    for index, item in enumerate(raw):
        label = f"evidence derived_paths[{index}]"
        if not isinstance(item, Mapping):
            raise DerivedError(f"{label} must be a mapping")
        unknown = sorted(str(key) for key in set(item) - ENTRY_KEYS)
        if unknown:
            raise DerivedError(f"{label} has unknown key {unknown[0]!r}; allowed keys are {sorted(ENTRY_KEYS)}")
        missing = sorted(ENTRY_KEYS - set(item))
        if missing:
            raise DerivedError(f"{label} is missing {missing[0]!r}")
        name, files, summary, attested = item["name"], item["files"], item["summary"], item["attested_by"]
        if not isinstance(name, str) or DERIVED_NAME.fullmatch(name) is None:
            raise DerivedError(f"{label} name must match [a-z0-9]+(-[a-z0-9]+)*")
        label = f"evidence derived_paths entry {name!r}"
        if not isinstance(files, list) or not files or not all(isinstance(path, str) for path in files):
            raise DerivedError(f"{label} files must be a non-empty string list")
        if len(set(files)) != len(files):
            raise DerivedError(f"{label} files must not repeat a pattern")
        for pattern in files:
            _check_pattern(pattern, f"{label} file", gate_paths)
        if not isinstance(summary, str) or not summary.endswith(SUMMARY_SUFFIX) or _bad_path(summary):
            raise DerivedError(f"{label} summary must be an exact relative .md path")
        if any(char in summary for char in "*?["):
            raise DerivedError(f"{label} summary must be an exact path, not a pattern")
        _check_pattern(summary, f"{label} summary", gate_paths)
        entry = DerivedEntry(name, tuple(files), summary, "")
        if entry.is_data(summary):
            raise DerivedError(f"{label} summary must not be matched by files")
        if (
            not isinstance(attested, str)
            or not attested.strip()
            or attested != attested.strip()
            or len(attested) > ATTESTED_BY_MAX
            or any(ord(char) < 32 or ord(char) == 127 for char in attested)
        ):
            raise DerivedError(
                f"{label} attested_by must be one line of text without surrounding space, up to {ATTESTED_BY_MAX} characters"
            )
        entries.append(DerivedEntry(name, tuple(files), summary, attested))
    names = [entry.name for entry in entries]
    if len(set(names)) != len(names):
        raise DerivedError("evidence derived_paths names must be unique")
    return tuple(entries)


VALIDATED_KEYS = frozenset({"name", "added", "reviewed", "verifier"})
_PATCH_HEADER = re.compile(r"^diff --git .+$", re.MULTILINE)
VERIFIER_KEYS = frozenset({"workflow", "artifact", "receipt"})
REVIEWED_MAX = 8
HEAD_PLACEHOLDER = "{head}"
VALIDATED_KIND = "validated"
_WORKFLOW_PATH = re.compile(r"\.github/workflows/[A-Za-z0-9][A-Za-z0-9._-]*\.ya?ml")
_ARTIFACT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\{head\}[A-Za-z0-9._-]*|[A-Za-z0-9][A-Za-z0-9._-]*")
_RECEIPT_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.json")


@dataclass(frozen=True)
class Verifier:
    workflow: str
    artifact: str
    receipt: str

    def artifact_name(self, head: str) -> str:
        return self.artifact.replace(HEAD_PLACEHOLDER, head)


@dataclass(frozen=True)
class ValidatedEntry:
    name: str
    added: tuple[str, ...]
    reviewed: tuple[str, ...]
    verifier: Verifier

    def digest(self) -> str:
        canonical = json.dumps(
            {
                "kind": VALIDATED_KIND,
                "name": self.name,
                "added": sorted(self.added),
                "reviewed": sorted(self.reviewed),
                "verifier": {
                    "workflow": self.verifier.workflow,
                    "artifact": self.verifier.artifact,
                    "receipt": self.verifier.receipt,
                },
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def is_added_data(self, path: str) -> bool:
        return path.endswith(".json") and any(glob_match(path, pattern) for pattern in self.added)


@dataclass(frozen=True)
class ValidatedEligible:
    entry: ValidatedEntry
    paths: tuple[str, ...]
    diff: str
    required: tuple[str, ...]

    @property
    def home(self) -> str:
        return self.required[0]

    def to_plan(self, proof: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "kind": VALIDATED_KIND,
            "entry": self.entry.name,
            "digest": self.entry.digest(),
            "paths": list(self.paths),
            "summary": self.home,
            "required": list(self.required),
            "attested_by": self.entry.name,
            "proof": dict(proof),
        }


def required_paths(held: Mapping[str, Any]) -> list[str]:
    return list(held["required"] if "required" in held else [held["summary"]])


def is_validated_plan(plan: Mapping[str, Any]) -> bool:
    return (plan.get("derived") or {}).get("kind") == VALIDATED_KIND


def parse_validated(raw: Any, gate_paths: Sequence[str], taken: Iterable[str]) -> tuple[ValidatedEntry, ...]:
    if not isinstance(raw, list):
        raise DerivedError("evidence validated_additions must be a list")
    entries: list[ValidatedEntry] = []
    for index, item in enumerate(raw):
        label = f"evidence validated_additions[{index}]"
        if not isinstance(item, Mapping):
            raise DerivedError(f"{label} must be a mapping")
        unknown = sorted(str(key) for key in set(item) - VALIDATED_KEYS)
        if unknown:
            raise DerivedError(f"{label} has unknown key {unknown[0]!r}; allowed keys are {sorted(VALIDATED_KEYS)}")
        missing = sorted(VALIDATED_KEYS - set(item))
        if missing:
            raise DerivedError(f"{label} is missing {missing[0]!r}")
        name, added, reviewed, verifier = item["name"], item["added"], item["reviewed"], item["verifier"]
        if not isinstance(name, str) or DERIVED_NAME.fullmatch(name) is None:
            raise DerivedError(f"{label} name must match [a-z0-9]+(-[a-z0-9]+)*")
        label = f"evidence validated_additions entry {name!r}"
        if not isinstance(added, list) or not added or not all(isinstance(path, str) for path in added):
            raise DerivedError(f"{label} added must be a non-empty string list")
        if len(set(added)) != len(added):
            raise DerivedError(f"{label} added must not repeat a pattern")
        for pattern in added:
            _check_pattern(pattern, f"{label} added", gate_paths)
            if not pattern.endswith(".json"):
                raise DerivedError(f"{label} added {pattern!r} must end in .json")
        if (
            not isinstance(reviewed, list)
            or not 0 < len(reviewed) <= REVIEWED_MAX
            or not all(isinstance(path, str) for path in reviewed)
        ):
            raise DerivedError(f"{label} reviewed must be a list of 1 to {REVIEWED_MAX} exact paths")
        if len(set(reviewed)) != len(reviewed):
            raise DerivedError(f"{label} reviewed must not repeat a path")
        for path in reviewed:
            if _bad_path(path) or any(char in path for char in "*?["):
                raise DerivedError(f"{label} reviewed {path!r} must be an exact relative path")
            if _code_path(path):
                raise DerivedError(f"{label} reviewed {path!r} may be a code file")
            if any(glob_match(path, pattern) for pattern in added):
                raise DerivedError(f"{label} reviewed {path!r} must not be matched by added")
        if not isinstance(verifier, Mapping):
            raise DerivedError(f"{label} verifier must be a mapping")
        bad = sorted(str(key) for key in set(verifier) ^ VERIFIER_KEYS)
        if bad:
            raise DerivedError(f"{label} verifier must have exactly the keys {sorted(VERIFIER_KEYS)}")
        workflow, artifact, receipt = verifier["workflow"], verifier["artifact"], verifier["receipt"]
        if not isinstance(workflow, str) or _WORKFLOW_PATH.fullmatch(workflow) is None:
            raise DerivedError(f"{label} verifier workflow must be a .github/workflows/*.yml path")
        if (
            not isinstance(artifact, str)
            or _ARTIFACT.fullmatch(artifact) is None
            or artifact.count(HEAD_PLACEHOLDER) != 1
        ):
            raise DerivedError(f"{label} verifier artifact must hold {HEAD_PLACEHOLDER} exactly once")
        if not isinstance(receipt, str) or _RECEIPT_FILE.fullmatch(receipt) is None:
            raise DerivedError(f"{label} verifier receipt must be a plain .json file name")
        entries.append(ValidatedEntry(name, tuple(added), tuple(reviewed), Verifier(workflow, artifact, receipt)))
    names = [*taken, *(entry.name for entry in entries)]
    if len(set(names)) != len(names):
        raise DerivedError("evidence derived_paths and validated_additions names must be unique")
    return tuple(entries)


def _validated_fits(
    entry: ValidatedEntry, files: Sequence[ChangedFile], states: Mapping[str, FileState]
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    reviewed = set(entry.reviewed)
    seen: set[str] = set()
    added: list[str] = []
    for item in files:
        if item.previous_path:
            return None
        state = states.get(item.path)
        if state is None or state.new_mode != REGULAR_MODE:
            return None
        if item.path in reviewed:
            if item.status != DATA_STATUS or state.old_mode != REGULAR_MODE:
                return None
            seen.add(item.path)
        elif entry.is_added_data(item.path):
            if item.status != "added" or state.old_mode != ABSENT_MODE or _code_path(item.path):
                return None
            added.append(item.path)
        else:
            return None
    if not seen or not added:
        return None
    return tuple(sorted(added)), tuple(path for path in entry.reviewed if path in seen)


def assess_validated(
    entries: Iterable[ValidatedEntry],
    files: Sequence[ChangedFile],
    states: Sequence[FileState] | None,
    full_diff: str | None,
    is_held: Callable[[str], bool],
    unchanged_regular: Callable[[str], bool],
) -> list[ValidatedEligible]:
    if states is None or full_diff is None or not files or binary_notice_count(full_diff):
        return []
    by_path = {state.new_path: state for state in states}
    if len(by_path) != len(states) or {item.path for item in files} != set(by_path):
        return []
    found: list[ValidatedEligible] = []
    for entry in entries:
        fitted = _validated_fits(entry, files, by_path)
        if fitted is None:
            continue
        paths, required = fitted
        if len(paths) > DERIVED_PATHS_MAX or any(len(path) > MAX_PATH for path in paths):
            continue
        if any(is_held(path) for path in paths):
            continue
        if any(not unchanged_regular(path) for path in entry.reviewed if path not in required):
            continue
        stripped = metadata_patch(full_diff, required)
        if set(hunk_index(stripped)) == set(required):
            found.append(ValidatedEligible(entry, paths, stripped, required))
    return found


def requested(entries: Sequence[ValidatedEntry], files: Sequence[ChangedFile]) -> tuple[ValidatedEntry, ...]:
    if not entries:
        return ()
    added = [item.path for item in files if item.status == "added"]
    return tuple(entry for entry in entries if any(entry.is_added_data(path) for path in added))


def metadata_patch(text: str, paths: Sequence[str]) -> str:
    allowed = {f"diff --git a/{path} b/{path}": f"\n--- a/{path}\n+++ b/{path}" for path in paths}
    kept: list[str] = []
    headers = _PATCH_HEADER.finditer(text)
    previous = next(headers, None)
    if previous is None:
        return ""
    for following in chain(headers, (None,)):
        expected = allowed.get(previous[0])
        if expected is not None:
            end = len(text) if following is None else following.start()
            first_hunk = text.find("\n@@ ", previous.end(), end)
            if first_hunk >= 0 and text.endswith(expected, previous.end(), first_hunk):
                kept.append(text[previous.start() : end])
        if following is None:
            break
        previous = following
    return "".join(kept)


def _state_ok(state: FileState | None, summary: bool, added: bool) -> bool:
    if state is None:
        return False
    old_ok = state.old_mode == (ABSENT_MODE if added else REGULAR_MODE)
    return old_ok and state.new_mode == REGULAR_MODE and (summary or not added)


def _code_path(path: str) -> bool:
    return path.endswith(CODE_SUFFIXES) or path.rsplit("/", 1)[-1].startswith("conftest") or path.startswith(".github/")


def _fits(entry: DerivedEntry, files: Sequence[ChangedFile], states: Mapping[str, FileState]) -> bool:
    summary_changed = False
    data = 0
    for item in files:
        if item.previous_path:
            return False
        is_summary = item.path == entry.summary
        if not is_summary and not entry.is_data(item.path):
            return False
        if is_summary:
            if item.status not in SUMMARY_STATUSES:
                return False
            summary_changed = True
        else:
            if item.status != DATA_STATUS or _code_path(item.path):
                return False
            data += 1
        if not _state_ok(states.get(item.path), is_summary, item.status == "added"):
            return False
    return summary_changed and data > 0


def assess(
    entries: Iterable[DerivedEntry],
    files: Sequence[ChangedFile],
    states: Sequence[FileState] | None,
    full_diff: str | None,
    is_held: Callable[[str], bool],
) -> Eligible | None:
    if states is None or full_diff is None or not files:
        return None
    if binary_notice_count(full_diff) or any(path for item in files for path in item.paths if is_held(path)):
        return None
    by_path = {state.new_path: state for state in states}
    if len(by_path) != len(states) or {item.path for item in files} != set(by_path):
        return None
    for entry in entries:
        if not _fits(entry, files, by_path):
            continue
        paths = tuple(sorted(item.path for item in files if item.path != entry.summary))
        if len(paths) > DERIVED_PATHS_MAX or any(len(path) > MAX_PATH for path in paths):
            return None
        stripped = drop_files(full_diff, frozenset(paths))
        if set(hunk_index(stripped)) & set(paths):
            return None
        return Eligible(entry, paths, stripped)
    return None


_LOCATION = re.compile(r"(?P<location>.*):[0-9]+\]", re.DOTALL)
ELLIPSIS = "\u2026"


def norm_path(path: str) -> str:
    return unicodedata.normalize("NFC", path).strip().casefold()


def _tail_of_data(tail: str, folded: Sequence[str]) -> bool:
    return any(path.endswith(tail) for path in folded)


def data_anchored(file: str, title: str, paths: Iterable[str], summary: str) -> bool:
    folded = [norm_path(path) for path in paths]
    held = norm_path(file)
    own_summary = norm_path(summary)
    if held in folded:
        return True
    if held.startswith(ELLIPSIS):
        tail = held[1:]
        if _tail_of_data(tail, folded):
            return True
        if not own_summary.endswith(tail):
            return False
    elif held != own_summary:
        return False
    if title.endswith(ELLIPSIS):
        return True
    for match in re.finditer(r" \[", title):
        found = _LOCATION.fullmatch(title, match.end())
        if found is None:
            continue
        location = norm_path(found["location"])
        if location.startswith(ELLIPSIS):
            if _tail_of_data(location[1:], folded):
                return True
        elif location in folded:
            return True
    return False


def record_of(plan: Mapping[str, Any]) -> dict[str, Any] | None:
    held = plan.get("derived")
    if not isinstance(held, Mapping):
        return None
    return {"entry": held["entry"], "digest": held["digest"], "paths": list(held["paths"])}


def recorded_entry(entries: Iterable[DerivedEntry], recorded: Mapping[str, Any] | None) -> DerivedEntry | None:
    if not recorded or not recorded.get("paths"):
        return None
    for entry in entries:
        if (
            entry.name == recorded["entry"]
            and entry.digest() == recorded["digest"]
            and all(entry.is_data(path) for path in recorded["paths"])
        ):
            return entry
    return None


def recorded_plan(entries: Iterable[DerivedEntry], recorded: Mapping[str, Any] | None) -> dict[str, Any] | None:
    entry = recorded_entry(entries, recorded)
    if entry is None or recorded is None:
        return None
    return {
        "entry": entry.name,
        "digest": recorded["digest"],
        "paths": list(recorded["paths"]),
        "summary": entry.summary,
        "attested_by": entry.attested_by,
    }
