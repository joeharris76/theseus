from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from . import absence, github, protocol, providers, recovery, selection
from .selection import Attempt, SelectionInput, Step
from .verdict import COMPLETE, SHIP, Verdict, VerdictError, validate

SCHEMA_VERSION = 3
ARTIFACT_KEYS = frozenset(
    {
        "schema",
        "run_id",
        "pr",
        "head_sha",
        "slot",
        "reviewer",
        "outcome",
        "absence",
        "verdict",
        "diagnostic",
        "recovery",
    }
)
OPTIONAL_KEYS = frozenset({"resolved"})
VERDICT_OUTCOME = "verdict"
ABSENT_OUTCOME = "absent"
UNSEEN_LIMIT = 200


def _unseen_entry(item: Any) -> bool:
    return (
        isinstance(item, list)
        and len(item) == 4
        and isinstance(item[0], str)
        and isinstance(item[1], str)
        and all(isinstance(number, int) and not isinstance(number, bool) for number in item[2:])
    )


def artifact_name(slot: int) -> str:
    return f"attempt-{slot}.json"


def build_artifact(
    *,
    run_id: str,
    pr: int,
    head_sha: str,
    slot: int,
    reviewer: str,
    verdict: Mapping[str, Any] | None,
    missing: absence.Absence | None,
    diagnostic: str = "",
    recovered: recovery.Recovery | None = None,
    resolved: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    artifact = {
        "schema": SCHEMA_VERSION,
        "run_id": run_id,
        "pr": pr,
        "head_sha": head_sha,
        "slot": slot,
        "reviewer": reviewer,
        "outcome": VERDICT_OUTCOME if missing is None else ABSENT_OUTCOME,
        "absence": None
        if missing is None
        else {
            "kind": missing.kind,
            "detail": missing.detail,
            "reset_at": missing.reset_at.isoformat() if missing.reset_at else None,
            "provider": missing.provider,
            "unread": list(missing.unread),
            "unseen": [list(item) for item in missing.unseen[:UNSEEN_LIMIT]],
        },
        "verdict": dict(verdict) if missing is None and verdict is not None else None,
        "diagnostic": diagnostic,
        "recovery": recovered.to_json() if recovered is not None else None,
    }
    if resolved is not None:
        artifact["resolved"] = dict(resolved)
    return artifact


@dataclass
class LoadedAttempts:
    attempts: list[Attempt] = field(default_factory=list)
    verdicts: dict[int, Verdict] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    recorded_targets: dict[int, object] = field(default_factory=dict)


def _check(condition: bool, errors: list[str], message: str) -> bool:
    if not condition:
        errors.append(message)
    return condition


def _invalidate_quota(attempt: Attempt, detail: str) -> Attempt:
    if attempt.absence != absence.QUOTA:
        return attempt
    return replace(attempt, absence=absence.INVALID, detail=detail, effective_targets=())


def _attempt(
    data: Mapping[str, Any],
    plan: Mapping[str, Any],
    loaded: LoadedAttempts,
    workspace: Path | str | None = None,
) -> Attempt:
    attempt = _judged(data, plan, loaded, workspace)
    resolved = data.get("resolved")
    if isinstance(resolved, Mapping):
        attempt = replace(attempt, target=str(resolved.get("target") or ""), nominal=str(resolved.get("nominal") or ""))
        answer = resolved.get("answered_by")
        if answer and any(
            providers.strip_effort(candidate) == answer
            for candidate in plan.get("candidates", {}).get(attempt.reviewer, ())
        ):
            attempt = replace(attempt, answered_by=answer)
        if plan.get("selection_at"):
            selected_at = github.parse_time(resolved.get("selected_at"))
            started = github.parse_time(plan["selection_at"])
            if selected_at and selected_at.tzinfo and started and started.tzinfo and selected_at >= started:
                attempt = replace(attempt, selected_at=selected_at)
            else:
                loaded.errors.append(f"slot {attempt.slot} lacks a valid selection time")
                attempt = _invalidate_quota(attempt, "invalid selection time")
            if ("answered_by" in resolved and not attempt.answered_by) or (
                data["outcome"] == VERDICT_OUTCOME and (not attempt.answered_by or "answered_by_unplanned" in resolved)
            ):
                loaded.errors.append(f"slot {attempt.slot} lacks a valid answering model")
                attempt = _invalidate_quota(attempt, "invalid quota identity")
    raw = data["recovery"]
    if raw is None:
        return attempt
    recorded = recovery.Recovery.from_json(raw)
    if recorded is None:
        loaded.errors.append(f"{artifact_name(attempt.slot)}: unreadable recovery record")
        return attempt
    if not selection.needs_recovery(attempt):
        loaded.errors.append(
            f"{artifact_name(attempt.slot)}: a recovery is recorded on an attempt that was not invalid"
        )
        return attempt
    return replace(attempt, recovery=recorded)


def _judged(
    data: Mapping[str, Any],
    plan: Mapping[str, Any],
    loaded: LoadedAttempts,
    workspace: Path | str | None = None,
) -> Attempt:
    slot = int(data["slot"])
    reviewer = str(data["reviewer"])
    if data["outcome"] == VERDICT_OUTCOME:
        try:
            verdict = validate(data["verdict"], trusted=True)
        except VerdictError as exc:
            return Attempt(slot, reviewer, selection.ABSENT, absence.INVALID, str(exc))
        if verdict.status != COMPLETE:
            return Attempt(slot, reviewer, selection.ABSENT, absence.INCOMPLETE, verdict.incomplete_reason)
        problem = protocol.contradiction(verdict, plan, workspace=workspace)
        if problem is not None:
            return Attempt(slot, reviewer, selection.ABSENT, absence.INVALID, problem)
        loaded.verdicts[slot] = verdict
        shipped = protocol.judge_planned(verdict, plan, workspace=workspace).decision == SHIP
        return Attempt(slot, reviewer, selection.PASS if shipped else selection.FAIL)
    missing = data["absence"] or {}
    kind = missing.get("kind")
    if kind not in absence.KINDS or kind == absence.OK:
        return Attempt(slot, reviewer, selection.ABSENT, absence.INVALID, "unknown absence record")
    reset_at = missing.get("reset_at")
    unread = missing.get("unread") or []
    unseen = missing.get("unseen") or []
    if (
        not isinstance(unread, list)
        or not all(isinstance(item, str) for item in unread)
        or not isinstance(unseen, list)
        or not all(_unseen_entry(item) for item in unseen)
    ):
        return Attempt(slot, reviewer, selection.ABSENT, absence.INVALID, "unknown absence record")
    return Attempt(
        slot,
        reviewer,
        selection.ABSENT,
        kind,
        str(missing.get("detail") or ""),
        datetime.fromisoformat(reset_at) if reset_at else None,
        str(missing.get("provider") or ""),
        tuple(unread),
        unseen=tuple((item[0], item[1], item[2], item[3]) for item in unseen),
    )


def load(
    directory: Path,
    plan: Mapping[str, Any],
    run_id: str,
    workspace: Path | str | None = None,
) -> LoadedAttempts:
    ws = workspace if workspace is not None else plan.get("workspace")
    loaded = LoadedAttempts()
    chain = {item["name"] for item in plan["chain"]}
    seen: set[int] = set()
    paths = sorted(directory.glob("attempt-*.json")) if directory.is_dir() else []
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            loaded.errors.append(f"{path.name}: unreadable ({exc})")
            continue
        errors = loaded.errors
        if not _check(
            isinstance(data, dict) and ARTIFACT_KEYS <= set(data) <= ARTIFACT_KEYS | OPTIONAL_KEYS,
            errors,
            f"{path.name}: wrong keys",
        ):
            continue
        valid = all(
            (
                _check(data["schema"] == SCHEMA_VERSION, errors, f"{path.name}: unknown schema"),
                _check(str(data["run_id"]) == run_id, errors, f"{path.name}: belongs to another run"),
                _check(data["pr"] == plan["pr"], errors, f"{path.name}: names another pull request"),
                _check(data["head_sha"] == plan["head_sha"], errors, f"{path.name}: names another head"),
                _check(
                    isinstance(data["slot"], int) and 1 <= data["slot"] <= int(plan["max_attempts"]),
                    errors,
                    f"{path.name}: invalid slot",
                ),
                _check(data["reviewer"] in chain, errors, f"{path.name}: reviewer outside the bucket chain"),
                _check(data["outcome"] in (VERDICT_OUTCOME, ABSENT_OUTCOME), errors, f"{path.name}: bad outcome"),
                _check(path.name == artifact_name(data["slot"]), errors, f"{path.name}: file name and slot differ"),
            )
        )
        if not valid:
            continue
        if not _check(data["slot"] not in seen, errors, f"{path.name}: duplicate slot"):
            continue
        seen.add(data["slot"])
        loaded.attempts.append(_attempt(data, plan, loaded, workspace=ws))
        resolved = data.get("resolved")
        if isinstance(resolved, Mapping) and "effective_targets" in resolved:
            loaded.recorded_targets[data["slot"]] = resolved["effective_targets"]
        elif plan.get("selection_at"):
            loaded.recorded_targets[data["slot"]] = None
    loaded.attempts.sort(key=lambda attempt: attempt.slot)
    expected = list(range(1, len(loaded.attempts) + 1))
    _check([attempt.slot for attempt in loaded.attempts] == expected, loaded.errors, "attempt slots are not contiguous")
    return loaded


def replay(
    selection_input: SelectionInput, attempts: list[Attempt], *, recorded_targets: Mapping[int, object] | None = None
) -> list[str]:
    errors: list[str] = []
    previous_time = None
    for index, attempt in enumerate(attempts):
        historical = selection_input
        if attempt.selected_at is not None:
            if attempt.selected_at > selection_input.now or (
                previous_time is not None and attempt.selected_at < previous_time
            ):
                errors.append(f"slot {attempt.slot} has an inconsistent selection time")
                attempts[index] = _invalidate_quota(attempt, "inconsistent selection time")
                continue
            previous_time = attempt.selected_at
            historical = replace(selection_input, now=attempt.selected_at)
        step = selection.next_step(historical, attempts[:index])
        expected = step.reviewer.name if step.kind == selection.REVIEW and step.reviewer else None
        if expected != attempt.reviewer:
            errors.append(f"slot {attempt.slot} ran {attempt.reviewer}, but the policy selects {expected or step.kind}")
        elif attempt.target and step.resolution is not None and attempt.target != step.resolution.target:
            errors.append(f"slot {attempt.slot} ran {attempt.target}, but the policy selects {step.resolution.target}")
        if recorded_targets is not None and attempt.slot in recorded_targets:
            resolution = step.resolution
            if (
                expected == attempt.reviewer
                and resolution is not None
                and resolution.target is not None
                and attempt.target == resolution.target
                and attempt.nominal == resolution.nominal
                and recorded_targets[attempt.slot] == [resolution.target, *resolution.followers]
                and (
                    not attempt.answered_by
                    or any(
                        providers.strip_effort(item) == attempt.answered_by
                        for item in (resolution.target, *resolution.followers)
                    )
                )
            ):
                attempts[index] = replace(attempt, effective_targets=(resolution.target, *resolution.followers))
            else:
                errors.append(f"slot {attempt.slot} records effective targets that the policy does not select")
                attempts[index] = _invalidate_quota(attempt, "invalid effective targets receipt")
        held = attempt.recovery
        if held is not None and held.source == recovery.FALLBACK:
            number = 1 + sum(1 for earlier in attempts[:index] if earlier.reviewer == attempt.reviewer)
            if held.choice != recovery.fallback_choice(number, selection.MAX_ATTEMPTS_PER_REVIEWER):
                errors.append(f"slot {attempt.slot} records a fallback recovery that the policy does not give")
    return errors


def decide(selection_input: SelectionInput, loaded: LoadedAttempts) -> tuple[Step, list[str]]:
    errors = list(loaded.errors) + replay(selection_input, loaded.attempts, recorded_targets=loaded.recorded_targets)
    step = selection.next_step(selection_input, loaded.attempts)
    return step, errors
