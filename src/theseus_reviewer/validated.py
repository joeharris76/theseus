from __future__ import annotations

import hashlib
import json
import re
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO
from typing import Any
from urllib.parse import quote

from . import github
from .derived import ValidatedEntry, proof_identity

RECEIPT_MAX_BYTES = 200_000
RUNS_SEEN = 30
SHA = re.compile(r"[0-9a-f]{40}")
RECEIPT_KEYS = ("repository", "pr_number", "head", "base", "producer_sha", "validator_sha", "added_sha256")
TRUSTED_EVENT = "pull_request_target"
API_ROOT = "https://api.github.com"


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
    download: Callable[[str], bytes] = github._gh_bytes
    head_pulls: Callable[[str, dict[str, Any]], list[github.HeadPull]] = github.head_pulls
    merge_base: Callable[[str, str, str], str | None] = github.merge_base


def added_digest(paths: Sequence[str]) -> str:
    listing = "".join(f"{path}\n" for path in sorted(paths, key=lambda path: path.encode("utf-8")))
    return hashlib.sha256(listing.encode("utf-8")).hexdigest()


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _repo_identity(value: Any, repo: str, repo_id: Any) -> bool:
    if not isinstance(value, Mapping) or isinstance(repo_id, bool) or not isinstance(repo_id, int):
        return False
    url = _text(value.get("url")).casefold()
    return value.get("id") == repo_id and url == f"{API_ROOT}/repos/{repo}".casefold()


def _attached_refusal(run: Mapping[str, Any], subject: Subject) -> str | None:
    raw = run.get("pull_requests")
    if raw == []:
        repo_id = (run.get("repository") or {}).get("id")
        if not all(_repo_identity(run.get(key), subject.repo, repo_id) for key in ("repository", "head_repository")):
            return "unattached run repositories disagree"
        return None  # Some pull_request_target runs omit their attachment; the timeline must identify the PR.
    if not isinstance(raw, list) or not all(isinstance(pull, Mapping) for pull in raw):
        return "run has malformed pull request attachments"
    pulls = raw
    if any((pull.get("base") or {}).get("ref") != subject.base_ref for pull in pulls):
        return "attached to a pull request with another base branch"
    mine = [pull for pull in pulls if pull.get("number") == subject.pr and not isinstance(pull.get("number"), bool)]
    if len(mine) != 1:
        return "not attached to exactly this pull request"
    pull = mine[0]
    head = pull.get("head") or {}
    base = pull.get("base") or {}
    if head.get("sha") != subject.head or head.get("ref") != subject.head_ref:
        return "attached head differs from the pull request head"
    if base.get("ref") != subject.base_ref or base.get("sha") != subject.base_sha:
        return "attached base differs from the pull request's current base"
    repo_id = (run.get("repository") or {}).get("id")
    if not all(
        _repo_identity(value, subject.repo, repo_id)
        for value in (head.get("repo"), base.get("repo"), run.get("repository"), run.get("head_repository"))
    ):
        return "attached repositories differ from the run's repository"
    return None


def _run_refusal(run: Mapping[str, Any], entry: ValidatedEntry, subject: Subject) -> str | None:
    repo = subject.repo.casefold()
    if run.get("conclusion") != "success" or run.get("status") != "completed":
        return "not a successful completed run"
    # GitHub attaches artifacts to a run ID shared across attempts, not to the successful attempt.
    if type(run.get("run_attempt")) is not int or run["run_attempt"] != 1:
        return "not the first verifier attempt; start a new verifier run"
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
    if not isinstance(run.get("id"), int) or isinstance(run.get("id"), bool):
        return "without a run id"
    if run.get("head_sha") != subject.head or not SHA.fullmatch(_text(run.get("head_sha"))):
        return "run head commit is not the pull request head"
    return _attached_refusal(run, subject)


def _receipt_refusal(receipt: Any, subject: Subject) -> str | None:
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
        if receipt[key] != subject.base_sha:
            return f"receipt {key} is not the pull request's current base"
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
    if run.get("pull_requests") == [] and len(opened) != 1:
        return "unattached run does not identify a unique pull request"
    for pull in opened:
        if pull.base_ref != subject.base_ref or (pull.base_changed_at is not None and pull.base_changed_at >= started):
            return "pull request base changed or differs since the run started"
    return None


def _read_receipt(blob: bytes, name: str) -> bytes:
    with zipfile.ZipFile(BytesIO(blob)) as archive:
        entries = archive.infolist()
        if len(entries) != 1 or entries[0].filename != name or entries[0].file_size > RECEIPT_MAX_BYTES:
            raise ValueError("expected exactly one receipt file of bounded size")
        return archive.read(entries[0])


def _assert_current(subject: Subject, api: Api) -> None:
    pull = api.get_json(f"repos/{subject.repo}/pulls/{subject.pr}")
    head, base = pull["head"], pull["base"]
    if (head["sha"], head["ref"]) != (subject.head, subject.head_ref):
        raise ValueError("the head moved while the receipt was read")
    if (base["sha"], base["ref"]) != (subject.base_sha, subject.base_ref):
        raise ValueError("the base moved while the receipt was read")
    repo_id = (base.get("repo") or {}).get("id")
    if not all(_repo_identity(side.get("repo"), subject.repo, repo_id) for side in (head, base)):
        raise ValueError("the live pull request is not from this repository")


def _select_run(entry: ValidatedEntry, subject: Subject, api: Api) -> dict[str, Any] | str:
    verifier = entry.verifier
    workflow = quote(verifier.workflow.rsplit("/", 1)[-1], safe="")
    branch = quote(subject.head_ref, safe="")
    listing = api.get_json(
        f"repos/{subject.repo}/actions/workflows/{workflow}/runs"
        f"?event={TRUSTED_EVENT}&status=success&branch={branch}&per_page={RUNS_SEEN}"
    )
    runs = [run for run in (listing.get("workflow_runs") or [])[:RUNS_SEEN] if isinstance(run, dict)]
    refusals: list[str] = []
    for run in runs:
        refusal = _run_refusal(run, entry, subject)
        if refusal is None and not api.on_base(subject.repo, subject.base_sha, subject.base_ref):
            refusal = "the pull request base is not on the base branch"
        if refusal is None:
            refusal = _timeline_refusal(run, subject, api)
        if refusal is None:
            return run
        refusals.append(f"run {run.get('id')}: {refusal}")
    if not runs:
        return f"no successful {TRUSTED_EVENT} run of {verifier.workflow} for branch {subject.head_ref}"
    return "; ".join(refusals[:3])


def prove(entry: ValidatedEntry, subject: Subject, api: Api | None = None) -> dict[str, Any] | str:
    api = api or Api()
    try:
        _assert_current(subject, api)
        run = _select_run(entry, subject, api)
        if isinstance(run, str):
            return run
        proof = _artifact_refusal(entry, subject, run, api)
        if isinstance(proof, str):
            return proof
        # The receipt download can race a newer successful verifier run or an artifact replacement.
        current = _select_run(entry, subject, api)
        if isinstance(current, str) or current["id"] != run["id"]:
            return "the selected verifier run changed while the receipt was read"
        if _artifact_id(entry, subject, current, api) != proof["artifact"]:
            return "the selected verifier artifact changed while the receipt was read"
        _assert_current(subject, api)
        return proof
    except (github.GitHubError, OSError, ValueError, KeyError, TypeError, AttributeError, zipfile.BadZipFile) as exc:
        return f"the receipt could not be read: {exc}"


def _artifact_id(entry: ValidatedEntry, subject: Subject, run: Mapping[str, Any], api: Api) -> int | str:
    name = entry.verifier.artifact_name(subject.head)
    listing = api.get_json(
        f"repos/{subject.repo}/actions/runs/{run['id']}/artifacts?name={quote(name, safe='')}&per_page=100"
    )
    artifacts = [item for item in listing.get("artifacts") or [] if isinstance(item, dict) and item.get("name") == name]
    if (
        listing.get("total_count", len(artifacts)) != 1
        or len(artifacts) != 1
        or artifacts[0].get("expired") is not False
        or (artifacts[0].get("workflow_run") or {}).get("id") != run["id"]
    ):
        return "no single unexpired receipt artifact"
    artifact_id = artifacts[0].get("id")
    if type(artifact_id) is not int or artifact_id < 1:
        return "the receipt has no exact artifact identity"
    return artifact_id


def _artifact_refusal(
    entry: ValidatedEntry, subject: Subject, run: Mapping[str, Any], api: Api
) -> str | dict[str, Any]:
    artifact_id = _artifact_id(entry, subject, run, api)
    if isinstance(artifact_id, str):
        return artifact_id
    raw = _read_receipt(
        api.download(f"repos/{subject.repo}/actions/artifacts/{artifact_id}/zip"), entry.verifier.receipt
    )
    receipt = json.loads(raw)
    refusal = _receipt_refusal(receipt, subject)
    if refusal is not None:
        return refusal
    return {
        "run": run["id"],
        "attempt": run["run_attempt"],
        "artifact": artifact_id,
        "base": subject.base_sha,
        "validator_sha": receipt["validator_sha"],
        "producer_sha": receipt["producer_sha"],
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
    }


def revalidate(
    recorded: Mapping[str, Any],
    entries: Iterable[ValidatedEntry],
    repo: str,
    pr: int,
    head: str,
    base_ref: str,
    *,
    api: Api | None = None,
) -> str | None:
    expected = recorded.get("proof")
    if not expected:
        return "the review has no bound verifier proof"
    entry = next(
        (entry for entry in entries if entry.name == recorded["entry"] and entry.digest() == recorded["digest"]),
        None,
    )
    if entry is None:
        return "the validated additions policy entry changed"
    api = api or Api()
    try:
        pull = api.get_json(f"repos/{repo}/pulls/{pr}")
        if pull["head"]["sha"] != head or pull["base"]["ref"] != base_ref:
            return "the reviewed head or base branch changed"
        base = pull["base"]["sha"]
        merge_base = api.merge_base(repo, base, head)
        if merge_base is None:
            return "the current merge base could not be read"
        subject = Subject(repo, pr, head, pull["head"]["ref"], base, base_ref, merge_base, tuple(recorded["paths"]))
    except (github.GitHubError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"the current verifier subject could not be read: {exc}"
    proof = prove(entry, subject, api)
    if isinstance(proof, str):
        return proof
    return None if proof_identity(proof) == expected else "the verifier proof changed"
