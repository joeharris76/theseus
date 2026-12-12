from __future__ import annotations

import base64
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
from ._vendor import yaml
from .derived import ValidatedEntry

RECEIPT_MAX_BYTES = 200_000
RUNS_SEEN = 30
ATTEST_PAGES = 5
SHA = re.compile(r"[0-9a-f]{40}")
RECEIPT_KEYS = ("repository", "pr_number", "head", "base", "producer_sha", "validator_sha", "added_sha256")
TRUSTED_EVENT = "pull_request_target"
API_ROOT = "https://api.github.com"


@dataclass(frozen=True)
class PullSubject:
    repo: str
    pr: int
    head: str
    head_ref: str
    base_sha: str
    base_ref: str


@dataclass(frozen=True)
class Subject(PullSubject):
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


def _repo_identity(value: Any, repo: str, repo_id: Any) -> bool:
    if not isinstance(value, Mapping) or isinstance(repo_id, bool) or not isinstance(repo_id, int):
        return False
    url = _text(value.get("url")).casefold()
    return value.get("id") == repo_id and url == f"{API_ROOT}/repos/{repo}".casefold()


def _attached_refusal(run: Mapping[str, Any], subject: PullSubject) -> str | None:
    pulls = [pull for pull in run.get("pull_requests") or [] if isinstance(pull, Mapping)]
    if not pulls:
        return "run has no attached pull request"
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
            if refusal is None and not api.on_base(subject.repo, subject.base_sha, subject.base_ref):
                refusal = "the pull request base is not on the base branch"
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


def _paged(api: Api, path: str, key: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in range(1, ATTEST_PAGES + 1):
        listing = api.get_json(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        items.extend(item for item in listing.get(key) or [] if isinstance(item, dict))
        total = listing.get("total_count")
        if isinstance(total, int) and not isinstance(total, bool) and len(items) >= total:
            return items
        if not listing.get(key):
            break
    raise ValueError(f"more than {ATTEST_PAGES * 100} {key.replace('_', ' ')} to read")


GITHUB_ACTIONS_APP_ID = 15368


COMPARISON_STEP = "Validate ${{ github.event.pull_request.base.sha }}...${{ github.event.pull_request.head.sha }}"


def _merge_enforced(run: Mapping[str, Any], subject: PullSubject, api: Api, name: str) -> bool:
    rules = api.get_json(f"repos/{subject.repo}/rules/branches/{quote(subject.base_ref, safe='')}?per_page=100")
    strict = any(
        check.get("context") == name and check.get("integration_id") == GITHUB_ACTIONS_APP_ID
        for rule in rules
        if rule["type"] == "required_status_checks"
        and rule["parameters"].get("strict_required_status_checks_policy") is True
        for check in rule["parameters"]["required_status_checks"]
    )
    return strict and any(
        workflow.get("path") == run["path"]
        and workflow.get("repository_id") == run["repository"]["id"]
        and (
            workflow.get("sha") == subject.base_sha
            or (not workflow.get("sha") and workflow.get("ref") == f"refs/heads/{subject.base_ref}")
        )
        for rule in rules
        if rule["type"] == "workflows"
        for workflow in rule["parameters"]["workflows"]
    )


def _execution_refusal(run: Mapping[str, Any], job: Mapping[str, Any], subject: PullSubject, api: Api) -> str | None:
    name = job["name"]
    if not _merge_enforced(run, subject, api, name):
        return "the base does not strictly require the validator workflow and its Actions job at merge"
    stamp = f"Validate {subject.base_sha}...{subject.head}"
    matching = [step for step in job.get("steps") or [] if step.get("name") == stamp]
    if len(matching) != 1 or (matching[0].get("status"), matching[0].get("conclusion")) != ("completed", "success"):
        return "the named job has no successful validation step bound to this comparison"
    path = f"repos/{subject.repo}/contents/{run['path']}?ref="
    base = api.get_json(path + subject.base_sha)
    head = api.get_json(path + subject.head)
    if (
        base.get("type") != "file"
        or base.get("encoding") != "base64"
        or not SHA.fullmatch(_text(base.get("sha")))
        or base["sha"] != head.get("sha")
    ):
        return "the validator workflow differs from the trusted base workflow"
    workflow = yaml.safe_load(base64.b64decode(base["content"]))
    jobs = [job for key, job in workflow["jobs"].items() if job.get("name", key) == name]
    if len(jobs) != 1 or any(key in jobs[0] for key in ("uses", "if", "needs", "strategy", "continue-on-error")):
        return "the required workflow does not unconditionally run the named validator job"
    steps = [step for step in jobs[0]["steps"] if step.get("name") == COMPARISON_STEP]
    if len(steps) != 1 or not steps[0].get("run") or any(key in steps[0] for key in ("if", "continue-on-error")):
        return "the trusted validator does not require successful validation of this comparison"
    return None


def attest(entry: ValidatedEntry, subject: PullSubject, api: Api | None = None) -> bool | str:
    api = api or Api()
    name = entry.attested_by
    if not entry.attestation_workflow or not name:
        return "no workflow bound to the attestation"
    repo = subject.repo.casefold()
    try:
        runs = [
            run
            for run in _paged(api, f"repos/{subject.repo}/actions/runs?head_sha={subject.head}", "workflow_runs")
            if run.get("head_sha") == subject.head
            and run.get("path") == entry.attestation_workflow
            and run.get("event") == "pull_request"
            and run.get("head_branch") == subject.head_ref
            and isinstance(run.get("id"), int)
            and not isinstance(run["id"], bool)
            and _text((run.get("repository") or {}).get("full_name")).casefold() == repo
            and _text((run.get("head_repository") or {}).get("full_name")).casefold() == repo
        ]
        if not runs:
            return f"no workflow job named {name!r} for this head"
        run = max(runs, key=lambda item: item["id"])
        if len(run.get("pull_requests") or []) != 1 or _attached_refusal(run, subject):
            return "the latest validator run is not bound to this pull request and base"
        attempt = run.get("run_attempt")
        if type(attempt) is not int or attempt < 1 or run.get("status") not in ("in_progress", "completed"):
            return "the latest validator attempt has not started"
        jobs = [
            job
            for job in _paged(api, f"repos/{subject.repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs", "jobs")
            if job.get("name") == name and job.get("head_sha") == subject.head
        ]
        if not jobs:
            return f"no workflow job named {name!r} for this head"
        if bad := next(
            (job for job in jobs if job.get("status") != "completed" or job.get("conclusion") != "success"), None
        ):
            return f"job {name!r} has not succeeded for this head ({bad.get('status')}/{bad.get('conclusion')})"
        if len(jobs) != 1:
            return f"multiple workflow jobs named {name!r} for this head"
        if refusal := _execution_refusal(run, jobs[0], subject, api):
            return refusal
        current = api.get_json(f"repos/{subject.repo}/pulls/{subject.pr}")
        if (
            current.get("state") != "open"
            or current.get("number") != subject.pr
            or any(
                ref["sha"] != sha or ref["ref"] != branch or ref["repo"]["full_name"].casefold() != repo
                for ref, sha, branch in (
                    (current["head"], subject.head, subject.head_ref),
                    (current["base"], subject.base_sha, subject.base_ref),
                )
            )
        ):
            return "the pull request base or head moved while the check was read"
    except (github.GitHubError, OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as exc:
        return f"the check could not be read: {exc}"
    return True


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
    refusal = _receipt_refusal(receipt, subject)
    if refusal is not None:
        return refusal
    return {"run": int(run["id"]), "validator_sha": receipt["validator_sha"], "producer_sha": receipt["producer_sha"]}
