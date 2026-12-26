from __future__ import annotations

import functools
import hashlib
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from . import github, omp_pin, omp_source, policy
from ._vendor import yaml

FIXTURE_SUFFIX = ".jsonl"
EVIDENCE_PLATFORM = "darwin-arm64"
EVIDENCE_LINE = re.compile(
    r"Omp candidate check: contract=2 version=(?P<version>\S+) platform=(?P<platform>\S+) "
    r"sha256=(?P<sha256>[0-9a-f]{64}) pin=(?P<pin>[0-9a-f]{64}) overlay=(?P<overlay>[0-9a-f]{64}) "
    r"head=(?P<head>[0-9a-f]{40}) result=releasable"
)


class BumpEvidenceError(Exception):
    pass


def parse_document(text: str) -> object:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise BumpEvidenceError("the reviewer policy is not valid YAML") from exc


def pin_section(data: object) -> Mapping[str, Any]:
    section = data.get("omp") if isinstance(data, dict) else None
    return section if isinstance(section, dict) else {}


def overlay_path(data: object, side: str = "base") -> str:
    try:
        consumer = data.get("consumer") if isinstance(data, dict) else None
        return policy.relative_path(consumer.get("omp_config") if isinstance(consumer, dict) else None, "omp_config")
    except policy.PolicyError as exc:
        raise BumpEvidenceError(f"the {side} reviewer policy names no valid consumer omp_config path: {exc}") from exc


def without_pin(data: object) -> object:
    return {key: value for key, value in data.items() if key != "omp"} if isinstance(data, dict) else data


def _declared_source(data: object) -> Mapping[str, Any]:
    consumer = data.get("consumer") if isinstance(data, dict) else None
    return {"omp_source": consumer["omp_source"]} if isinstance(consumer, dict) and "omp_source" in consumer else {}


def _effective(
    data: object,
    side: str,
    read_file: Callable[[str], str],
    read_source: Callable[[policy.OmpSource], omp_source.Resolved],
) -> tuple[str, str]:
    """The digests of the omp pin and reviewer overlay a review under this policy would use."""
    declared = _declared_source(data)
    if declared:
        if "omp" in data or "omp_config" in data["consumer"]:
            raise policy.PolicyError("omp_source is set together with a local omp section or omp_config")
        resolved = read_source(policy.parse_omp_source(declared["omp_source"]))
        pin, overlay = resolved.pin, resolved.overlay
    else:
        pin, overlay = omp_pin.parse_pin(data), read_file(overlay_path(data, side))
    return omp_pin.pin_digest(pin), hashlib.sha256(overlay.encode()).hexdigest()


def _source_refusals(
    base: object,
    head: object,
    comments: Sequence[Mapping[str, Any]],
    head_sha: str,
    attesters: frozenset[str],
    unedited: Callable[[str], bool],
    read_side: Callable[[str, str], str],
    read_source: Callable[[policy.OmpSource], omp_source.Resolved],
) -> list[str]:
    found = []
    for side, data in (("base", base), ("head", head)):
        try:
            found.append(_effective(data, side, functools.partial(read_side, side), read_source))
        except (policy.PolicyError, omp_pin.PinError) as exc:
            return [
                "this PR changes where the omp pin and reviewer overlay come from, and those in effect at its "
                f"{side} cannot be established: {exc}"
            ]
    reasons = []
    differing = [name for name, old, new in zip(("omp pin", "reviewer overlay"), *found, strict=True) if old != new]
    if differing:
        reasons.append(
            f"this PR changes omp_source so that the {' and '.join(differing)} in effect differ between its base and "
            "head; adopting, leaving or changing a source is accepted only when both are identical. Change the pin or "
            "overlay where it lives now, in its own PR"
        )
    declared = _declared_source(head)
    if declared and declared != _declared_source(base):
        source = policy.parse_omp_source(declared["omp_source"])
        line = (
            f"Omp candidate check: source={source.repository} branch={source.branch} policy={source.policy} "
            f"head={head_sha} result=approved"
        )
        if not _attested(comments, attesters, unedited, line.__eq__):
            reasons.append(
                f"this PR points the omp pin and reviewer overlay at {source.repository} without the owner's approval: "
                "an owner must post this line, and nothing else, as the entire body of an unedited comment: "
                f"{line}"
            )
    return reasons


def _attested(
    comments: Sequence[Mapping[str, Any]],
    attesters: frozenset[str],
    unedited: Callable[[str], bool],
    accepts: Callable[[str], bool],
) -> bool:
    """Whether an attester's own unedited comment has a whole body that `accepts`."""
    for comment in comments:
        if comment.get("login") not in attesters or comment.get("user_type") != "User":
            continue
        created = github.parse_time(comment.get("created_at"))
        if created is None or created.tzinfo is None or comment.get("updated_at") != comment.get("created_at"):
            continue
        if accepts(str(comment.get("body") or "").replace("\r\n", "\n").strip()):
            node_id = comment.get("node_id")
            if isinstance(node_id, str) and unedited(node_id):
                return True
    return False


def owner_evidence(
    comments: Sequence[Mapping[str, Any]],
    version: str,
    sha256: str,
    pin: str,
    overlay: str,
    head: str,
    attesters: frozenset[str],
    unedited: Callable[[str], bool],
) -> bool:
    expected = (version, EVIDENCE_PLATFORM, sha256, pin, overlay, head)

    def matches(body: str) -> bool:
        match = EVIDENCE_LINE.fullmatch(body)
        return match is not None and match.groups() == expected

    return _attested(comments, attesters, unedited, matches)


def refusals(
    files: Sequence[str],
    merge_base_text: str,
    head_text: str,
    comments: Sequence[Mapping[str, Any]],
    head_sha: str,
    *,
    policy_path: str,
    fixture_prefix: str | None,
    read_side: Callable[[str, str], str],
    read_source: Callable[[policy.OmpSource], omp_source.Resolved],
    attesters: frozenset[str],
    unedited: Callable[[str], bool],
    complete: bool = True,
) -> list[str]:
    if policy_path not in files:
        return []
    before, head = parse_document(merge_base_text), parse_document(head_text)
    before_pin, head_pin = pin_section(before), pin_section(head)
    before_source, head_source = _declared_source(before), _declared_source(head)
    if before_source or head_source:
        if before_source == head_source and before_pin == head_pin:
            return []
        base = parse_document(read_side("base", policy_path))
        return _source_refusals(base, head, comments, head_sha, attesters, unedited, read_side, read_source)
    if before_pin == head_pin:
        return []
    reasons = []
    if not complete:
        reasons.append("the pull request's file list is incomplete, so the other changed files cannot be checked")
    extra = [
        name
        for name in files
        if name != policy_path
        and not (fixture_prefix is not None and name.startswith(fixture_prefix) and name.endswith(FIXTURE_SUFFIX))
    ]
    if extra or without_pin(before) != without_pin(head):
        reasons.append(
            f"this PR also changes {', '.join(extra) if extra else 'other reviewer policy settings'}; "
            "an omp pin bump changes only the omp section of the reviewer policy and the captured fixtures"
        )
    version = head_pin.get("version")
    build = (head_pin.get("builds") or {}).get(EVIDENCE_PLATFORM)
    digest = build.get("sha256") if isinstance(build, dict) else None
    if not isinstance(version, str) or not isinstance(digest, str):
        reasons.append(f"the bumped pin names no {EVIDENCE_PLATFORM} build, so the owner's evidence cannot match it")
        return reasons
    try:
        pin_digest = omp_pin.pin_digest(omp_pin.parse_pin({"omp": head_pin}))
    except omp_pin.PinError as exc:
        reasons.append(f"the bumped omp pin is not a valid pin: {exc}")
        return reasons
    base = parse_document(read_side("base", policy_path))
    if pin_section(base) not in (before_pin, head_pin):
        reasons.append("the base branch changed the omp pin since this branch left it; rebase and requalify")
        return reasons
    omp_config = overlay_path(base)
    overlay = read_side("head", omp_config)
    if overlay != read_side("base", omp_config):
        raise BumpEvidenceError("the reviewer overlay differs from base; rebase and requalify")
    overlay_digest = hashlib.sha256(overlay.encode()).hexdigest()
    if not owner_evidence(comments, version, digest, pin_digest, overlay_digest, head_sha, attesters, unedited):
        command = shlex.join(
            ["theseus", "omp-candidate-check", "check", "--version", version, "--pin", policy_path]
            + ["--omp-config", omp_config, "--fixtures", fixture_prefix or "FIXTURES_DIRECTORY"]
        )
        reasons.append(
            f"omp pin bump to {version} has no owner evidence: run `{command}` on "
            f"the owner's {EVIDENCE_PLATFORM} Mac and post its `Omp candidate check:` line, and nothing else, as "
            f"the entire body of an unedited comment "
            f"from the owner naming version {version}, the pinned {EVIDENCE_PLATFORM} sha256, the digests of the "
            f"whole omp pin and reviewer overlay, and the pull request's current head {head_sha[:9]}"
        )
    return reasons
