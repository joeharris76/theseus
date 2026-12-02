from __future__ import annotations

import hashlib
import json
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import github
from .derived import ValidatedEntry

RECEIPT_MAX_BYTES = 200_000
RUNS_SEEN = 30
SHA = re.compile(r"[0-9a-f]{40}")
RECEIPT_KEYS = ("repository", "pr_number", "head", "base", "producer_sha", "validator_sha", "added_sha256")
TRUSTED_EVENT = "pull_request_target"


@dataclass(frozen=True)
class Subject:
    repo: str
    pr: int
    head: str
    head_ref: str
    base_sha: str
    base_ref: str
    merge_base: str
    added: tuple[str, ...]


@dataclass(frozen=True)
class Api:
    get_json: Callable[[str], Any] = github.get_json
    on_base: Callable[[str, str, str], bool] = github.on_base
    download: Callable[[str, str, str, str], None] = github.download_state_artifact
    head_pulls: Callable[[str, dict[str, Any]], list[github.HeadPull]] = github.head_pulls


def added_digest(paths: Sequence[str]) -> str:
    listing = "".join(f"{path}\n" for path in sorted(paths, key=lambda path: path.encode("utf-8")))
    return hashlib.sha256(listing.encode("utf-8")).hexdigest()


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _run_refusal(run: Mapping[str, Any], entry: ValidatedEntry, subject: Subject) -> str | None:
    repo = subject.repo.casefold()
    if run.get("conclusion") != "success" or run.get("status") != "completed":
        return "not a successful completed run"
    if _text(run.get("path")).split("@", 1)[0] != entry.verifier.workflow:
        return "not the verifier workflow"
    if run.get("event") != TRUSTED_EVENT:
        return f"not a {TRUSTED_EVENT} run"
    if _text((run.get("repository") or {}).get("full_name")).casefold() != repo:
        return "not from this repository"
    if _text((run.get("head_repository") or {}).get("full_name")).casefold() != repo:
        return "not from a same-repository head"
    if run.get("head_branch") != subject.head_ref:
        return "not for this head branch"
    pulls = [pull for pull in run.get("pull_requests") or [] if isinstance(pull, Mapping)]
    if pulls and not any(pull.get("number") == subject.pr for pull in pulls):
        return "linked to another pull request"
    if run.get("head_sha") != subject.base_sha:
        return "ran from a commit other than the pull request's current base"
    if not isinstance(run.get("id"), int) or not SHA.fullmatch(_text(run.get("head_sha"))):
        return "without a run id or commit"
    return None


def _receipt_refusal(receipt: Any, run: Mapping[str, Any], subject: Subject) -> str | None:
    if not isinstance(receipt, dict) or any(key not in receipt for key in RECEIPT_KEYS):
        return "receipt is not an object with every required key"
    if _text(receipt["repository"]).casefold() != subject.repo.casefold():
        return "receipt repository differs"
    if receipt["pr_number"] != subject.pr or isinstance(receipt["pr_number"], bool):
        return "receipt pull request differs"
    if receipt["head"] != subject.head:
        return "receipt head differs from the current head"
    if receipt["producer_sha"] != subject.merge_base:
        return "receipt producer is not the merge base"
    for key in ("base", "validator_sha"):
        if receipt[key] != run["head_sha"]:
            return f"receipt {key} is not the commit the verifier ran from"
    if receipt["added_sha256"] != added_digest(subject.added):
        return "receipt added_sha256 does not match the added files"
    return None


def _timeline_refusal(run: Mapping[str, Any], subject: Subject, api: Api) -> str | None:
    started = github.parse_time(run.get("created_at"))
    pulls = api.head_pulls(subject.repo, dict(run))
    if started is None:
        return "run has no readable start time"
    opened = [pull for pull in pulls if pull.created_at <= started]
    if not any(pull.number == subject.pr for pull in opened):
        return "pull request was not open when the run started"
    for pull in opened:
        if pull.base_ref != subject.base_ref or (pull.base_changed_at is not None and pull.base_changed_at >= started):
            return "pull request base changed or differs since the run started"
    return None


def _read_receipt(directory: Path, name: str) -> Any:
    path = directory / name
    if not path.is_file() or path.is_symlink() or path.stat().st_size > RECEIPT_MAX_BYTES:
        raise ValueError("receipt file missing or too large")
    return json.loads(path.read_text(encoding="utf-8"))


def prove(entry: ValidatedEntry, subject: Subject, api: Api | None = None) -> dict[str, Any] | str:
    api = api or Api()
    verifier = entry.verifier
    workflow = quote(verifier.workflow.rsplit("/", 1)[-1], safe="")
    branch = quote(subject.head_ref, safe="")
    try:
        listing = api.get_json(
            f"repos/{subject.repo}/actions/workflows/{workflow}/runs"
            f"?event={TRUSTED_EVENT}&status=success&branch={branch}&per_page={RUNS_SEEN}"
        )
        if api.get_json(f"repos/{subject.repo}/pulls/{subject.pr}")["head"]["sha"] != subject.head:
            return "the head moved while the receipt was read"
        runs = [run for run in (listing.get("workflow_runs") or [])[:RUNS_SEEN] if isinstance(run, dict)]
        refusals: list[str] = []
        for run in runs:
            refusal = _run_refusal(run, entry, subject)
            if refusal is None and not api.on_base(subject.repo, run["head_sha"], subject.base_ref):
                refusal = "ran from code that is not on the base branch"
            if refusal is None:
                refusal = _timeline_refusal(run, subject, api)
            if refusal is None:
                refusal = _artifact_refusal(entry, subject, run, api)
            if isinstance(refusal, dict):
                return refusal
            if refusal is not None:
                refusals.append(f"run {run.get('id')}: {refusal}")
        if not runs:
            return f"no successful {TRUSTED_EVENT} run of {verifier.workflow} for branch {subject.head_ref}"
        return "; ".join(refusals[:3])
    except (github.GitHubError, OSError, ValueError, KeyError, TypeError) as exc:
        return f"the receipt could not be read: {exc}"


def _artifact_refusal(
    entry: ValidatedEntry, subject: Subject, run: Mapping[str, Any], api: Api
) -> str | dict[str, Any]:
    name = entry.verifier.artifact_name(subject.head)
    listing = api.get_json(
        f"repos/{subject.repo}/actions/runs/{run['id']}/artifacts?name={quote(name, safe='')}&per_page=100"
    )
    artifacts = [
        item
        for item in listing.get("artifacts") or []
        if isinstance(item, dict)
        and item.get("name") == name
        and item.get("expired") is False
        and (item.get("workflow_run") or {}).get("id") == run["id"]
    ]
    if len(artifacts) != 1:
        return "no single unexpired receipt artifact"
    with tempfile.TemporaryDirectory(prefix="validated-receipt-") as scratch:
        api.download(subject.repo, str(run["id"]), name, scratch)
        receipt = _read_receipt(Path(scratch), entry.verifier.receipt)
    refusal = _receipt_refusal(receipt, run, subject)
    if refusal is not None:
        return refusal
    return {"run": int(run["id"]), "validator_sha": receipt["validator_sha"], "producer_sha": receipt["producer_sha"]}
