from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import tempfile
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import github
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
        batch, total = listing[key], listing["total_count"]
        if type(total) is not int or not isinstance(batch, list) or any(not isinstance(i, dict) for i in batch):
            raise ValueError(f"invalid {key} listing")
        items.extend(batch)
        if len(items) == total:
            return items
        if len(items) > total or not batch:
            raise ValueError(f"incomplete {key} listing")
    raise ValueError(f"more than {ATTEST_PAGES * 100} {key.replace('_', ' ')} to read")


CI_WORKFLOW = ".github/workflows/ci.yml"
RESULTS_JOB = "results-data"


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate receipt key")
    return result


def _exact_receipt(archive: bytes, artifact: Mapping[str, Any]) -> dict[str, Any]:
    if (
        len(archive) != artifact["size_in_bytes"]
        or artifact["digest"] != "sha256:" + hashlib.sha256(archive).hexdigest()
    ):
        raise ValueError("receipt archive digest or size differs")
    with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
        members = zipped.infolist()
        if (
            len(members) != 1
            or members[0].orig_filename != "receipt.json"
            or members[0].file_size > RECEIPT_MAX_BYTES
            or stat.S_IFMT(members[0].external_attr >> 16) not in (0, stat.S_IFREG)
            or members[0].external_attr & 0x10
        ):
            raise ValueError("expected exactly one bounded receipt.json")
        with zipped.open(members[0]) as member:
            receipt = json.loads(member.read(RECEIPT_MAX_BYTES + 1).decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(receipt, dict):
        raise ValueError("expected a receipt object")
    return receipt


def check_validation_receipt(
    subject: PullSubject,
    merge_sha: str,
    omitted: Sequence[str],
    *,
    api: Api | None = None,
    read_archive: Callable[[str], bytes] = github._gh_bytes,
    tree_blobs: Callable[[str, str], dict[str, tuple[str, str]] | None] = github.tree_blobs,
    read_blob: Callable[[str], bytes] = lambda path: github._gh_bytes(path, accept="application/vnd.github.raw+json"),
) -> int:
    api = api or Api()
    if (
        not all(SHA.fullmatch(value) for value in (merge_sha, subject.head, subject.base_sha))
        or not omitted
        or len(set(omitted)) != len(omitted)
        or any(not path.endswith(".json") or any(s in ("", ".", "..") for s in path.split("/")) for path in omitted)
    ):
        raise ValueError("invalid comparison or omitted paths")
    root = f"repos/{subject.repo}"
    pull = api.get_json(f"{root}/pulls/{subject.pr}")
    if (
        pull["state"] != "open"
        or pull["number"] != subject.pr
        or pull["merge_commit_sha"] != merge_sha
        or any(
            ref["repo"]["full_name"].casefold() != subject.repo.casefold() or (ref["ref"], ref["sha"]) != (branch, sha)
            for ref, branch, sha in (
                (pull["base"], subject.base_ref, subject.base_sha),
                (pull["head"], subject.head_ref, subject.head),
            )
        )
    ):
        raise ValueError("not the open same-repository comparison")
    commit = api.get_json(f"{root}/git/commits/{merge_sha}")
    if commit["sha"] != merge_sha or [p["sha"] for p in commit["parents"]] != [subject.base_sha, subject.head]:
        raise ValueError("candidate parents differ")

    runs = [
        run
        for run in _paged(api, f"{root}/actions/runs?head_sha={subject.base_sha}", "workflow_runs")
        if run.get("path") == CI_WORKFLOW
        and run.get("event") == TRUSTED_EVENT
        and run.get("head_sha") == subject.base_sha
        and (not run.get("pull_requests") or any(p.get("number") == subject.pr for p in run["pull_requests"]))
    ]
    if not runs:
        raise ValueError("no validator run")
    run = max(runs, key=lambda r: r["id"])
    run_id, attempt = run["id"], run["run_attempt"]
    if (
        type(run_id) is not int
        or run_id < 1
        or type(attempt) is not int
        or attempt != 1
        or (run["status"], run["conclusion"]) != ("completed", "success")
        or len(run["pull_requests"]) != 1
        or _attached_refusal(run, subject)
    ):
        raise ValueError("validator run is not a successful bound first attempt")
    jobs = _paged(api, f"{root}/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
    if len(jobs) != 1 or any(
        jobs[0].get(key) != value
        for key, value in (
            ("name", RESULTS_JOB),
            ("head_sha", subject.base_sha),
            ("status", "completed"),
            ("conclusion", "success"),
        )
    ):
        raise ValueError("receipt source is not uniquely the successful results-data job")
    name = f"validated-additions-{run_id}-{attempt}"
    artifacts = _paged(api, f"{root}/actions/runs/{run_id}/artifacts?name={name}", "artifacts")
    if len(artifacts) != 1:
        raise ValueError("missing or duplicate validation artifact")
    artifact = artifacts[0]
    if (
        artifact["name"] != name
        or artifact["expired"] is not False
        or type(artifact["id"]) is not int
        or artifact["id"] <= 0
        or artifact["workflow_run"]["id"] != run_id
        or not 0 < artifact["size_in_bytes"] <= 2 * RECEIPT_MAX_BYTES
    ):
        raise ValueError("artifact is not bound to this run")
    receipt = _exact_receipt(read_archive(f"{root}/actions/artifacts/{artifact['id']}/zip"), artifact)
    expected = {
        "schema_version": 1,
        "repository": subject.repo,
        "pr_number": subject.pr,
        "base_sha": subject.base_sha,
        "head_sha": subject.head,
        "merge_sha": merge_sha,
        "workflow": CI_WORKFLOW,
        "job": RESULTS_JOB,
        "run_id": run_id,
        "run_attempt": attempt,
    }
    files = receipt.pop("files", None)
    if (
        receipt != expected
        or any(type(receipt[k]) is not int for k in ("schema_version", "pr_number", "run_id", "run_attempt"))
        or not isinstance(files, dict)
        or files.keys() != set(omitted)
    ):
        raise ValueError("receipt comparison or file set differs")
    candidate, head = (tree_blobs(subject.repo, ref) for ref in (merge_sha, subject.head))
    if candidate is None or head is None:
        raise ValueError("incomplete candidate or head tree")
    for path in omitted:
        mode, oid = candidate.get(path, ("", ""))
        if mode != "100644" or head.get(path) != (mode, oid) or not SHA.fullmatch(oid):
            raise ValueError("omitted file is not a regular blob shared by the candidate and head")
        if hashlib.sha256(read_blob(f"{root}/git/blobs/{oid}")).hexdigest() != files[path]:
            raise ValueError("validated digest differs from candidate bytes")
    return artifact["id"]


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
