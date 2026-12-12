from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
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


def _check_attested(attested: Any, label: str) -> None:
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
        _check_attested(attested, label)
        entries.append(DerivedEntry(name, tuple(files), summary, attested))
    names = [entry.name for entry in entries]
    if len(set(names)) != len(names):
        raise DerivedError("evidence derived_paths names must be unique")
    return tuple(entries)


VALIDATED_KEYS = frozenset({"name", "added", "reviewed", "derived", "verifier", "attested_by", "attestation_workflow"})
VALIDATED_REQUIRED = frozenset({"name", "added", "reviewed"})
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
    verifier: Verifier | None = None
    attested_by: str | None = None
    derived: tuple[str, ...] = ()
    attestation_workflow: str | None = None

    def digest(self) -> str:
        body: dict[str, Any] = {
            "kind": VALIDATED_KIND,
            "name": self.name,
            "added": sorted(self.added),
            "reviewed": sorted(self.reviewed),
        }
        if self.derived:
            body["derived"] = sorted(self.derived)
        if self.verifier is not None:
            body["verifier"] = {
                "workflow": self.verifier.workflow,
                "artifact": self.verifier.artifact,
                "receipt": self.verifier.receipt,
            }
        if self.attested_by is not None:
            body["attested_by"] = self.attested_by
        if self.attestation_workflow is not None:
            body["attestation_workflow"] = self.attestation_workflow
        canonical = json.dumps(
            body,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def is_added_data(self, path: str) -> bool:
        return path.endswith(".json") and any(glob_match(path, pattern) for pattern in self.added)


def omissions(records: Iterable[Mapping[str, Any]], except_digest: str | None = None) -> set[str]:
    return {
        path
        for record in records
        if (scope := record.get("derived")) and scope["digest"] != except_digest
        for path in scope["paths"]
    }


def needs_full_read(
    path: str, entries: Sequence[ValidatedEntry], omitted: set[str] | frozenset[str] = frozenset()
) -> bool:
    return path in omitted or any(
        entry.is_added_data(path) or path in entry.derived or path in entry.reviewed for entry in entries
    )


def read_binding(base: str, head: str, paths: Iterable[str]) -> str:
    return hashlib.sha256(json.dumps([base, head, sorted(paths)], separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class ValidatedEligible:
    entry: ValidatedEntry
    paths: tuple[str, ...]
    diff: str
    proof: Mapping[str, Any] | None = None
    added: tuple[str, ...] = ()

    @property
    def required(self) -> tuple[str, ...]:
        return self.entry.reviewed

    @property
    def home(self) -> str:
        return self.entry.reviewed[0]

    def with_proof(self, proof: Mapping[str, Any]) -> ValidatedEligible:
        return ValidatedEligible(self.entry, self.paths, self.diff, dict(proof), self.added)

    def to_plan(self) -> dict[str, Any]:
        held: dict[str, Any] = {
            "kind": VALIDATED_KIND,
            "entry": self.entry.name,
            "digest": self.entry.digest(),
            "paths": list(self.paths),
            "summary": self.home,
            "required": list(self.entry.reviewed),
            "attested_by": self.entry.name,
        }
        if self.entry.attested_by is None:
            return {**held, "proof": dict(self.proof or {})}
        return {**held, "check": self.entry.attested_by}


def required_paths(held: Mapping[str, Any]) -> list[str]:
    return list(held.get("required") or [held["summary"]])


def _parse_verifier(verifier: Any, label: str) -> Verifier:
    if not isinstance(verifier, Mapping):
        raise DerivedError(f"{label} verifier must be a mapping")
    bad = sorted(str(key) for key in set(verifier) ^ VERIFIER_KEYS)
    if bad:
        raise DerivedError(f"{label} verifier must have exactly the keys {sorted(VERIFIER_KEYS)}")
    workflow, artifact, receipt = verifier["workflow"], verifier["artifact"], verifier["receipt"]
    if not isinstance(workflow, str) or _WORKFLOW_PATH.fullmatch(workflow) is None:
        raise DerivedError(f"{label} verifier workflow must be a .github/workflows/*.yml path")
    if not isinstance(artifact, str) or _ARTIFACT.fullmatch(artifact) is None or artifact.count(HEAD_PLACEHOLDER) != 1:
        raise DerivedError(f"{label} verifier artifact must hold {HEAD_PLACEHOLDER} exactly once")
    if not isinstance(receipt, str) or _RECEIPT_FILE.fullmatch(receipt) is None:
        raise DerivedError(f"{label} verifier receipt must be a plain .json file name")
    return Verifier(workflow, artifact, receipt)


def _exact_paths(
    raw: Any, key: str, label: str, added: Sequence[str], gate_paths: Sequence[str] = (), *, required: bool
) -> tuple[str, ...]:
    low = 1 if required else 0
    if (
        not isinstance(raw, list)
        or not low <= len(raw) <= REVIEWED_MAX
        or not all(isinstance(path, str) for path in raw)
    ):
        raise DerivedError(f"{label} {key} must be a list of {low} to {REVIEWED_MAX} exact paths")
    if len(set(raw)) != len(raw):
        raise DerivedError(f"{label} {key} must not repeat a path")
    for path in raw:
        if _bad_path(path) or any(char in path for char in "*?["):
            raise DerivedError(f"{label} {key} {path!r} must be an exact relative path")
        if _code_path(path):
            raise DerivedError(f"{label} {key} {path!r} may be a code file")
        if key == "derived" and not path.endswith(".json"):
            raise DerivedError(f"{label} {key} {path!r} must end in .json")
        if any(glob_match(path, pattern) for pattern in added):
            raise DerivedError(f"{label} {key} {path!r} must not be matched by added")
        if any(fnmatch.fnmatchcase(path, gate) for gate in gate_paths):
            raise DerivedError(f"{label} {key} {path!r} overlaps a gate path")
    return tuple(raw)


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
        missing = sorted(VALIDATED_REQUIRED - set(item))
        if missing:
            raise DerivedError(f"{label} is missing {missing[0]!r}")
        if ("verifier" in item) == ("attested_by" in item):
            raise DerivedError(f"{label} must have exactly one of 'verifier' and 'attested_by'")
        name, added, reviewed = item["name"], item["added"], item["reviewed"]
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
        reviewed = _exact_paths(reviewed, "reviewed", label, added, required=True)
        derived_files = _exact_paths(item.get("derived", []), "derived", label, added, gate_paths, required=False)
        if "derived" in item and "attested_by" not in item:
            raise DerivedError(f"{label} derived is allowed only with attested_by")
        if overlap := sorted(set(reviewed) & set(derived_files)):
            raise DerivedError(f"{label} derived {overlap[0]!r} must not also be reviewed")
        workflow = item.get("attestation_workflow")
        if "attestation_workflow" in item and (
            "attested_by" not in item or not isinstance(workflow, str) or not _WORKFLOW_PATH.fullmatch(workflow)
        ):
            raise DerivedError(f"{label} attestation_workflow needs attested_by and a .github/workflows/*.yml path")
        if "attested_by" in item:
            _check_attested(item["attested_by"], label)
            entries.append(
                ValidatedEntry(name, tuple(added), reviewed, None, item["attested_by"], derived_files, workflow)
            )
            continue
        entries.append(
            ValidatedEntry(name, tuple(added), reviewed, _parse_verifier(item["verifier"], label), None, derived_files)
        )
    names = [*taken, *(entry.name for entry in entries)]
    if len(set(names)) != len(names):
        raise DerivedError("evidence derived_paths and validated_additions names must be unique")
    return tuple(entries)


def _validated_fits(
    entry: ValidatedEntry, files: Sequence[ChangedFile], states: Mapping[str, FileState]
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    reviewed = set(entry.reviewed)
    regenerable = set(entry.derived)
    seen: set[str] = set()
    added: list[str] = []
    regenerated: list[str] = []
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
        elif item.path in regenerable:
            if item.status != DATA_STATUS or state.old_mode != REGULAR_MODE:
                return None
            regenerated.append(item.path)
        elif entry.is_added_data(item.path):
            if item.status != "added" or state.old_mode != ABSENT_MODE or _code_path(item.path):
                return None
            added.append(item.path)
        else:
            return None
    if seen != reviewed or not added:
        return None
    return tuple(sorted(added)), tuple(sorted(regenerated))


def assess_validated(
    entries: Iterable[ValidatedEntry],
    files: Sequence[ChangedFile],
    states: Sequence[FileState] | None,
    full_diff: str | None,
    is_held: Callable[[str], bool],
) -> list[ValidatedEligible]:
    if states is None or full_diff is None or not files or binary_notice_count(full_diff):
        return []
    by_path = {state.new_path: state for state in states}
    if len(by_path) != len(states) or {item.path for item in files} != set(by_path):
        return []
    found: list[ValidatedEligible] = []
    for entry in entries:
        fit = _validated_fits(entry, files, by_path)
        if fit is None:
            continue
        added, regenerated = fit
        paths = tuple(sorted([*added, *regenerated]))
        if len(paths) > DERIVED_PATHS_MAX or any(len(path) > MAX_PATH for path in paths):
            continue
        if any(is_held(path) for path in paths):
            continue
        stripped = drop_files(full_diff, frozenset(paths))
        if set(hunk_index(stripped)) & set(paths):
            continue
        if not set(entry.reviewed) <= set(hunk_index(stripped)):
            continue
        found.append(ValidatedEligible(entry, paths, stripped, None, added))
    return found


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
    record = {"entry": held["entry"], "digest": held["digest"], "paths": list(held["paths"])}
    if held.get("kind") == "validated":
        record["base_sha"] = plan["base_sha"]
    return record


def recorded_plan(entries: Iterable[DerivedEntry], recorded: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not recorded:
        return None
    for entry in entries:
        if entry.digest() == recorded["digest"]:
            return {
                "entry": entry.name,
                "digest": recorded["digest"],
                "paths": list(recorded["paths"]),
                "summary": entry.summary,
                "attested_by": entry.attested_by,
            }
    return None
