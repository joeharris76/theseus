from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from urllib.parse import quote

from . import edits, reset, transient_reads
from .retry import State

STATE_ARTIFACT_PREFIX = "review-verdict-state-"
STATE_FILE = "state.json"
WAITING_EXIT = 3
GATE_COMMAND_ENV = "THESEUS_GATE_COMMAND"
GATE_ROOT_ENV = "THESEUS_GATE_ROOT"


class GitHubError(RuntimeError):
    def __init__(self, message: str, body: bytes = b"") -> None:
        super().__init__(message)
        self.body = body


def _run_api(argv: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(argv, capture_output=True, check=False)


def _gh_bytes(*args: str, accept: str | None = None) -> bytes:
    argv = ["gh", "api", *(("-H", f"Accept: {accept}") if accept else ()), *args]
    delays = list(transient_reads.RETRY_DELAYS_SECONDS) if transient_reads.gh_call_is_read(args) else []
    while True:
        result = _run_api(argv)
        if result.returncode == 0:
            return result.stdout
        detail = result.stderr.decode("utf-8", errors="replace").strip()[:500]
        if not delays or not transient_reads.gh_failure_is_transient(detail):
            raise GitHubError(f"gh api {' '.join(args)} failed: {detail}", result.stdout)
        transient_reads.sleep(delays.pop(0))


def _gh(*args: str, accept: str | None = None) -> str:
    return _gh_bytes(*args, accept=accept).decode("utf-8", errors="replace")


def get_json(path: str) -> Any:
    return json.loads(_gh(path))


def get_paginated(path: str) -> list[Any]:
    pages = json.loads(_gh("--paginate", "--slurp", path))
    return [item for page in pages for item in page]


def merge_base(repo: str, base: str, head: str) -> str | None:
    try:
        sha = (get_json(f"repos/{repo}/compare/{base}...{head}?per_page=1").get("merge_base_commit") or {}).get("sha")
    except (GitHubError, ValueError):
        return None
    return sha if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) else None


def branch_info(repo: str, branch: str) -> Any:
    return get_json(f"repos/{repo}/branches/{quote(branch, safe='')}")


def tip_of(info: Any, branch: str) -> str:
    sha = (info.get("commit") or {}).get("sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise GitHubError(f"branch {branch} has no readable tip")
    return sha


def branch_tip(repo: str, branch: str) -> str:
    """The commit the branch points at now, as opposed to the base a pull request last recorded."""
    return tip_of(branch_info(repo, branch), branch)


def file_at(repo: str, ref: str, path: str) -> bytes | None:
    """The bytes of `path` at `ref`, or None when the file does not exist there."""
    try:
        return _gh_bytes(f"repos/{repo}/contents/{quote(path)}?ref={ref}", accept="application/vnd.github.raw")
    except GitHubError as exc:
        if re.search(r"\(HTTP 404\)\s*$", str(exc)):
            return None
        raise


def tree_blobs(repo: str, sha: str) -> dict[str, tuple[str, str]] | None:
    try:
        data = get_json(f"repos/{repo}/git/trees/{sha}?recursive=1")
    except (GitHubError, ValueError):
        return None
    entries = data.get("tree")
    if data.get("truncated") or not isinstance(entries, list):
        return None
    return {
        entry["path"]: (entry["mode"], entry["sha"]) for entry in entries if entry.get("type") in ("blob", "commit")
    }


_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          path
          comments(first: 50) {
            pageInfo { hasNextPage endCursor }
            nodes { author { __typename login } authorAssociation body createdAt lastEditedAt includesCreatedEdit url }
          }
        }
      }
    }
  }
}
"""

_THREAD_COMMENTS_QUERY = """
query($thread: ID!, $after: String!) {
  node(id: $thread) {
    ... on PullRequestReviewThread {
      comments(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { author { __typename login } authorAssociation body createdAt }
      }
    }
  }
}
"""


def _graphql(*args: str) -> Any:
    payload = json.loads(_gh("graphql", *args))
    if payload.get("errors"):
        raise GitHubError(f"GitHub GraphQL returned errors: {payload['errors']}")
    return payload["data"]


def _thread_comments(node: Mapping[str, Any]) -> list[dict[str, Any]]:
    connection = node["comments"]
    comments = list(connection["nodes"] or [])
    while connection["pageInfo"]["hasNextPage"]:
        data = _graphql(
            "-f",
            f"query={_THREAD_COMMENTS_QUERY}",
            "-f",
            f"thread={node['id']}",
            "-f",
            f"after={connection['pageInfo']['endCursor']}",
        )
        connection = data["node"]["comments"]
        comments.extend(connection["nodes"] or [])
    return comments


def review_threads(repo: str, pr: int) -> list[dict[str, Any]]:
    owner, name = repo.split("/", 1)
    threads: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        args = ["-f", f"query={_THREADS_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}"]
        args += ["-F", f"number={pr}", *(("-f", f"after={after}") if after else ())]
        connection = _graphql(*args)["repository"]["pullRequest"]["reviewThreads"]
        for node in connection["nodes"]:
            comments = _thread_comments(node) or [{}]
            first = comments[0]
            try:
                edited = edits.node_edited(first) if node["comments"]["nodes"] else False
            except edits.EditStateError as exc:
                raise GitHubError(f"a review thread's edit state could not be read: {exc}") from exc
            threads.append(
                {
                    "resolved": node["isResolved"],
                    "path": node.get("path"),
                    "url": first.get("url"),
                    "author": (first.get("author") or {}).get("login"),
                    "author_type": (first.get("author") or {}).get("__typename"),
                    "body": first.get("body") or "",
                    "edited": edited,
                    "replies": [
                        {
                            "author": (item.get("author") or {}).get("login"),
                            "author_type": (item.get("author") or {}).get("__typename"),
                            "association": item.get("authorAssociation"),
                            "created_at": item.get("createdAt"),
                            "body": item.get("body") or "",
                        }
                        for item in comments[1:]
                    ],
                }
            )
        if not connection["pageInfo"]["hasNextPage"]:
            return threads
        after = connection["pageInfo"]["endCursor"]


def issue_comments(repo: str, pr: int) -> list[dict[str, Any]]:
    return [item for item in get_paginated(f"repos/{repo}/issues/{pr}/comments?per_page=100") if isinstance(item, dict)]


def reviews(repo: str, pr: int) -> list[dict[str, Any]]:
    return [
        {
            "id": item.get("id"),
            "node_id": item.get("node_id"),
            "login": (item.get("user") or {}).get("login"),
            "user_type": (item.get("user") or {}).get("type"),
            "state": item.get("state"),
            "body": item.get("body") or "",
            "submitted_at": item.get("submitted_at"),
            "commit_id": item.get("commit_id"),
        }
        for item in get_paginated(f"repos/{repo}/pulls/{pr}/reviews?per_page=100")
    ]


def review_edit_states(node_ids: Sequence[str]) -> dict[str, tuple[Any, bool]]:
    states: dict[str, tuple[Any, bool]] = {}
    for batch in edits.batches(list(dict.fromkeys(node_ids))):
        args = ["graphql", "-f", f"query={edits.REVIEW_EDITS_QUERY}"]
        for node_id in batch:
            args += ["-f", f"ids[]={node_id}"]
        try:
            payload = json.loads(_gh(*args))
        except GitHubError as exc:
            detail = str(exc).partition(" failed: ")[2]
            if _graphql_response(exc.body):
                raise edits.EditStateError(f"the reviews' edit state could not be read: {detail}") from exc
            raise edits.EditStateUnavailable(f"the reviews' edit state could not be read: {detail}") from exc
        except ValueError as exc:
            raise edits.EditStateError(f"the reviews' edit state could not be read: {exc}") from exc
        states.update(edits.parse_review_edits(payload, batch))
    return states


def _graphql_response(body: bytes) -> bool:
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    return isinstance(payload, Mapping) and ("data" in payload or "errors" in payload)


def state_artifact_name(pr: int) -> str:
    return f"{STATE_ARTIFACT_PREFIX}{pr}"


def attempt_state_artifact_name(pr: int) -> str:
    return f"{STATE_ARTIFACT_PREFIX}attempt-{pr}"


WORKFLOW_PATH = ".github/workflows/review-verdict.yml"
WORKFLOW_PATHS = (WORKFLOW_PATH,)
TRUSTED_EVENTS = frozenset({"pull_request_target", "issue_comment", "schedule", "workflow_dispatch"})
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def on_base(repo: str, sha: str, base: str) -> bool:
    try:
        comparison = get_json(f"repos/{repo}/compare/{sha}...{base}")
    except GitHubError:
        return False
    return comparison.get("status") in ("ahead", "identical")


def _targets_base(run: dict[str, Any], pr: int, base: str) -> bool:
    pulls = [pull for pull in run.get("pull_requests") or [] if isinstance(pull, dict)]
    return (
        bool(pulls)
        and all((pull.get("base") or {}).get("ref") == base for pull in pulls)
        and any(pull.get("number") == pr for pull in pulls)
    )


def parse_time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def base_changed_at(repo: str, pr: int) -> datetime | None:
    changes = [
        parse_time(event.get("created_at"))
        for event in get_paginated(f"repos/{repo}/issues/{pr}/timeline?per_page=100")
        if event.get("event") == "base_ref_changed"
    ]
    if any(moment is None for moment in changes):
        raise GitHubError(f"a base change on #{pr} has no readable time")
    return max(filter(None, changes), default=None)


@dataclass(frozen=True)
class HeadPull:
    number: int
    created_at: datetime
    base_ref: str
    base_changed_at: datetime | None


def head_pulls(repo: str, run: dict[str, Any]) -> list[HeadPull]:
    owner = (((run.get("head_repository") or {}).get("owner")) or {}).get("login")
    branch = run.get("head_branch")
    if not owner or not branch:
        raise GitHubError("the run does not name its head branch")
    found: list[HeadPull] = []
    for pull in get_paginated(f"repos/{repo}/pulls?state=all&head={owner}:{quote(branch, safe='/')}&per_page=100"):
        created_at = parse_time(pull.get("created_at"))
        if created_at is None or not isinstance(pull.get("number"), int):
            raise GitHubError("a pull request for the head branch has no readable creation time")
        changes = [
            parse_time(event.get("created_at"))
            for event in get_paginated(f"repos/{repo}/issues/{pull['number']}/timeline?per_page=100")
            if event.get("event") == "base_ref_changed"
        ]
        if any(moment is None for moment in changes):
            raise GitHubError(f"a base change on #{pull['number']} has no readable time")
        found.append(
            HeadPull(
                pull["number"],
                created_at,
                str((pull.get("base") or {}).get("ref", "")),
                max(filter(None, changes), default=None),
            )
        )
    return found


def _pull_request_target_trusted(run: dict[str, Any], pr: int, pulls: Sequence[HeadPull] | None, base: str) -> bool:
    started = parse_time(run.get("created_at"))
    if started is None or pulls is None or not _targets_base(run, pr, base):
        return False
    open_then = [pull for pull in pulls if pull.created_at <= started]
    return any(pull.number == pr for pull in open_then) and all(
        pull.base_ref == base and (pull.base_changed_at is None or pull.base_changed_at < started) for pull in open_then
    )


def trusted_run(
    run: dict[str, Any],
    repo: str,
    pr: int,
    base: str,
    is_on_base: Callable[[str, str, str], bool] = on_base,
    pulls: Sequence[HeadPull] | None = None,
    workflow_paths: Collection[str] = WORKFLOW_PATHS,
) -> bool:
    head_sha = str(run.get("head_sha", ""))
    event = run.get("event")
    if not (
        str(run.get("path", "")).split("@", 1)[0] in workflow_paths
        and str((run.get("repository") or {}).get("full_name") or "").casefold() == repo.casefold()
        and event in TRUSTED_EVENTS
        and re.fullmatch(r"[0-9a-f]{40}", head_sha) is not None
    ):
        return False
    if event == "pull_request_target":
        return _pull_request_target_trusted(run, pr, pulls, base)
    return is_on_base(repo, head_sha, base)


def download_state_artifact(repo: str, run_id: str, name: str, directory: str) -> None:
    result = subprocess.run(
        ["gh", "run", "download", run_id, "-n", name, "-D", directory, "-R", repo],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise GitHubError(f"could not download {name} from run {run_id}: {result.stderr.strip()[:500]}")


def latest_state(repo: str, pr: int, base: str) -> State | None:
    names = (
        state_artifact_name(pr),
        attempt_state_artifact_name(pr),
    )
    return _latest_state(repo, pr, names, WORKFLOW_PATHS, base)


def _latest_state(repo: str, pr: int, names: Sequence[str], workflow_paths: Collection[str], base: str) -> State | None:
    pairs = [
        (name, item)
        for name in names
        for item in get_json(f"repos/{repo}/actions/artifacts?name={name}&per_page=30").get("artifacts", [])
        if not item.get("expired")
    ]
    pairs.sort(key=lambda pair: pair[1].get("created_at", ""), reverse=True)
    for name, candidate in pairs:
        run_id = str(candidate["workflow_run"]["id"])
        run = get_json(f"repos/{repo}/actions/runs/{run_id}")
        pulls: list[HeadPull] | None = None
        if run.get("event") == "pull_request_target":
            try:
                pulls = head_pulls(repo, run)
            except GitHubError:
                continue
        if not trusted_run(run, repo, pr, base, pulls=pulls, workflow_paths=workflow_paths):
            continue
        with tempfile.TemporaryDirectory() as directory:
            download_state_artifact(repo, run_id, name, directory)
            return State.from_json(json.loads((Path(directory) / STATE_FILE).read_text(encoding="utf-8")))
    return None


def _reviewer_job(repo: str, run_id: int) -> dict[str, Any]:
    listing = get_json(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    jobs = listing.get("jobs")
    if not isinstance(jobs, list) or listing.get("total_count") != len(jobs):
        raise GitHubError(f"run {run_id} has no complete reviewer job evidence")
    reviewers = [job for job in jobs if str(job.get("name", "")).split(" / ")[-1] == "review"]
    if len(reviewers) != 1:
        raise GitHubError(f"run {run_id} does not identify one reviewer job")
    if reviewers[0].get("status") != "completed":
        raise GitHubError(f"run {run_id} has an unsettled reviewer job")
    return reviewers[0]


def run_reviewer_ran(repo: str, run_id: int) -> bool:
    return _reviewer_job(repo, run_id).get("conclusion") != "skipped"


def run_review_started(repo: str, run_id: int, pr: int, base: str) -> bool:
    run = get_json(f"repos/{repo}/actions/runs/{run_id}")
    pulls = head_pulls(repo, run) if run.get("event") == "pull_request_target" else None
    if not trusted_run(run, repo, pr, base, pulls=pulls):
        raise GitHubError(f"run {run_id} is not a trusted reviewer run")
    artifacts = get_json(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100")
    names = {state_artifact_name(pr), attempt_state_artifact_name(pr), "review-verdict-attempt-1"}
    if any(item.get("name") in names for item in artifacts.get("artifacts", [])):
        return True
    job = _reviewer_job(repo, run_id)
    if job.get("conclusion") == "skipped":
        return False
    expected = {"Run the attempt loop", *(f"Resume the attempt loop after attempt {n}" for n in range(1, 5))}
    steps = [step for step in job.get("steps", []) if step.get("name") in expected]
    if any(step.get("status") == "completed" and step.get("conclusion") not in (None, "skipped") for step in steps):
        return True
    if (
        len(steps) == len(expected)
        and {step.get("name") for step in steps} == expected
        and all(step.get("status") == "completed" and step.get("conclusion") == "skipped" for step in steps)
    ):
        return False
    raise GitHubError(f"run {run_id} has ambiguous reviewer attempt evidence")


RUN_LIST_ATTEMPTS = 2
RUN_LIST_PAUSE_SECONDS = 10
RUN_PAGE_SIZE = 100
RUN_SEARCH_LIMIT = 1000
RUN_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
IN_FLIGHT_STATUSES = ("pending", "waiting", "requested", "queued", "in_progress")
RUN_TITLE_PULL = re.compile(r"\bpr=(\d+)(?: head=([0-9a-f]{40}))?\)$")


class RunListingCapped(GitHubError):
    pass


def _complete_runs(query: str) -> list[dict[str, Any]]:
    pages = json.loads(_gh("--paginate", "--slurp", query))
    runs = [run for page in pages for run in page.get("workflow_runs", [])]
    total = pages[0].get("total_count") if pages else 0
    if not isinstance(total, int):
        raise RunListingCapped(f"gh api {query} did not report a total run count")
    if len(runs) < total:
        raise RunListingCapped(f"gh api {query} returned {len(runs)} of {total} runs; narrow the window")
    return runs


def _run_page(path: str) -> tuple[int, list[dict[str, Any]]]:
    error: GitHubError | json.JSONDecodeError | None = None
    for attempt in range(RUN_LIST_ATTEMPTS):
        if attempt:
            sleep(RUN_LIST_PAUSE_SECONDS)
        try:
            payload = json.loads(_gh(path))
        except (GitHubError, json.JSONDecodeError) as exc:
            error = exc
            continue
        total = payload.get("total_count")
        if not isinstance(total, int):
            raise RunListingCapped(f"gh api {path} did not report a total run count")
        return total, payload.get("workflow_runs", [])
    assert error is not None
    if isinstance(error, GitHubError):
        raise error
    raise GitHubError(f"gh api {path} returned invalid JSON: {error}") from error


def _created_runs(listing: str, start: datetime, end: datetime | None) -> list[dict[str, Any]]:
    first = start.strftime(RUN_TIME_FORMAT)
    created = f">={first}" if end is None else f"{first}..{end.strftime(RUN_TIME_FORMAT)}"
    query = f"{listing}?per_page={RUN_PAGE_SIZE}&created={quote(created, safe='')}"
    total, page = _run_page(query)
    expected, runs, number = total, list(page), 1
    while total <= RUN_SEARCH_LIMIT and len(page) == RUN_PAGE_SIZE and number * RUN_PAGE_SIZE < total:
        number += 1
        total, page = _run_page(f"{query}&page={number}")
        runs.extend(page)
    if total > RUN_SEARCH_LIMIT:
        seconds = int(((end or datetime.now(UTC)) - start).total_seconds())
        if seconds < 1:
            raise RunListingCapped(f"gh api {query} matches {total} runs in a window that cannot be split")
        middle = start + timedelta(seconds=seconds // 2)
        return _created_runs(listing, middle + timedelta(seconds=1), end) + _created_runs(listing, start, middle)
    unique = list({run["id"]: run for run in runs}.values())
    if len(unique) < expected:
        raise RunListingCapped(f"gh api {query} returned {len(unique)} of {expected} runs")
    return unique


def verdict_runs(repo: str, workflow: str, since: datetime) -> list[dict[str, Any]]:
    return _created_runs(f"repos/{repo}/actions/workflows/{workflow}/runs", since.replace(microsecond=0), None)


def in_flight_pulls(repo: str, workflow: str) -> frozenset[int]:
    running: set[int] = set()
    for status in IN_FLIGHT_STATUSES:
        path = f"repos/{repo}/actions/workflows/{workflow}/runs?status={status}&per_page=100"
        try:
            runs = _complete_runs(path)
        except json.JSONDecodeError as exc:
            raise GitHubError(f"gh api {path} returned invalid JSON: {exc}") from exc
        for run in runs:
            match = RUN_TITLE_PULL.search(run.get("display_title") or "")
            if match:
                running.add(int(match.group(1)))
    return frozenset(running)


FAILED_STEP_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled"})


def run_pull(repo: str, run_id: int) -> int | None:
    try:
        run = get_json(f"repos/{repo}/actions/runs/{run_id}")
    except (GitHubError, ValueError):
        return None
    match = RUN_TITLE_PULL.search(str(run.get("display_title") or "")) if isinstance(run, Mapping) else None
    return int(match.group(1)) if match else None


def failed_steps(repo: str, run_id: int) -> list[str]:
    listing = get_json(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    return [
        str(step["name"])
        for job in listing.get("jobs", [])
        for step in job.get("steps", [])
        if step.get("conclusion") in FAILED_STEP_CONCLUSIONS
    ]


TIMEOUT_ANNOTATION = "has exceeded the maximum execution time"


def run_timed_out(repo: str, run_id: int) -> bool:
    listing = get_json(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    for job in listing.get("jobs", []):
        if job.get("conclusion") != "cancelled":
            continue
        annotations = get_json(f"repos/{repo}/check-runs/{job['id']}/annotations?per_page=100")
        if any(TIMEOUT_ANNOTATION in str(item.get("message") or "") for item in annotations):
            return True
    return False


def commit_statuses(repo: str, sha: str) -> list[dict[str, Any]]:
    statuses = get_paginated(f"repos/{repo}/commits/{sha}/statuses?per_page=100")
    return [status for status in statuses if isinstance(status, dict)]


def is_app_status(status: Mapping[str, Any], bot_login: str) -> bool:
    creator = status.get("creator") or {}
    if not isinstance(creator, Mapping):
        return False
    return (creator.get("login") or "").removesuffix("[bot]") == bot_login and creator.get("type") == "Bot"


def post_status(repo: str, head_sha: str, payload: Mapping[str, Any], token: str) -> None:
    env = dict(os.environ)
    env["GH_TOKEN"] = token
    result = subprocess.run(
        [
            "gh",
            "api",
            "--method",
            "POST",
            f"repos/{repo}/statuses/{head_sha}",
            "-f",
            f"state={payload['state']}",
            "-f",
            f"context={payload['context']}",
            "-f",
            f"description={payload['description']}",
            "-f",
            f"target_url={payload['target_url']}",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if result.returncode != 0:
        raise GitHubError(f"could not post a status on {head_sha}: {result.stderr.strip()[:500]}")


def _token_env(token: str) -> dict[str, str]:
    env = dict(os.environ)
    env["GH_TOKEN"] = token
    return env


def post_file(path: str, payload: Path, token: str) -> None:
    result = subprocess.run(
        ["gh", "api", "--method", "POST", path, "--input", str(payload)],
        capture_output=True,
        text=True,
        check=False,
        env=_token_env(token),
    )
    if result.returncode != 0:
        raise GitHubError(f"could not post to {path}: {result.stderr.strip()[:500]}")


MINIMIZE_MUTATION = """
mutation($id: ID!) {
  minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) {
    minimizedComment { isMinimized minimizedReason }
  }
}
"""
MINIMIZED_QUERY = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on PullRequestReview {
      id
      isMinimized
    }
  }
}
"""


MINIMIZE_CALL_SECONDS = 20
MINIMIZE_TOTAL_SECONDS = 60


def run_gh(
    argv: Sequence[str], *, token: str, timeout: float, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run one ``gh`` command as the App, bounded in time. The seam the minimise and check-run requests are faked through."""
    try:
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            check=False,
            env=_token_env(token),
            timeout=timeout,
            input=stdin,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitHubError(f"{' '.join(argv[:3])} timed out after {timeout} seconds") from exc


def pull_head_sha(repo: str, pr: int, token: str) -> str:
    result = run_gh(
        ["gh", "api", f"repos/{repo}/pulls/{pr}", "--jq", ".head.sha"], token=token, timeout=MINIMIZE_CALL_SECONDS
    )
    sha = result.stdout.strip()
    if result.returncode != 0 or re.fullmatch(r"[0-9a-f]{40}", sha) is None:
        raise GitHubError(f"could not read the head of #{pr}: {result.stderr.strip()[:500]}")
    return sha


def _graphql_as(token: str, query: str, variables: Sequence[tuple[str, str]]) -> Any:
    argv = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in variables:
        argv += ["-f", f"{name}={value}"]
    result = run_gh(argv, token=token, timeout=MINIMIZE_CALL_SECONDS)
    if result.returncode != 0:
        raise GitHubError(f"GitHub GraphQL request failed: {(result.stderr.strip() or result.stdout.strip())[:500]}")
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        raise GitHubError(f"GitHub GraphQL returned a malformed response: {exc}") from exc
    if not isinstance(payload, Mapping) or payload.get("errors") or not isinstance(payload.get("data"), Mapping):
        raise GitHubError(
            f"GitHub GraphQL returned errors: {payload.get('errors') if isinstance(payload, Mapping) else payload}"
        )
    return payload["data"]


def minimize_reviews(node_ids: Sequence[str], token: str) -> list[str]:
    """Minimise reviews as outdated, skipping any already minimised; return one message per failure."""
    ids = list(dict.fromkeys(node_ids))
    if not ids:
        return []
    deadline = monotonic() + MINIMIZE_TOTAL_SECONDS
    already: set[str] = set()
    for batch in edits.batches(ids):
        nodes = _graphql_as(token, MINIMIZED_QUERY, [("ids[]", node_id) for node_id in batch]).get("nodes")
        for node in nodes if isinstance(nodes, list) else ():
            if isinstance(node, Mapping) and node.get("isMinimized") is True:
                already.add(str(node.get("id")))
    failures: list[str] = []
    for node_id in ids:
        if node_id in already:
            continue
        if monotonic() > deadline:
            failures.append(f"{node_id}: skipped, the {MINIMIZE_TOTAL_SECONDS}-second limit was reached")
            continue
        try:
            _graphql_as(token, MINIMIZE_MUTATION, [("id", node_id)])
        except GitHubError as exc:
            failures.append(f"{node_id}: {exc}")
    return failures


def post_check_run(repo: str, bodies: Sequence[Mapping[str, Any]], token: str) -> None:
    """Create the check run from the first body and append each later batch of annotations to it."""
    run_id = ""
    for index, body in enumerate(bodies):
        argv = ["gh", "api", "--method", "PATCH" if run_id else "POST", f"repos/{repo}/check-runs/{run_id}".rstrip("/")]
        result = run_gh([*argv, "--input", "-"], token=token, timeout=MINIMIZE_CALL_SECONDS, stdin=json.dumps(body))
        if result.returncode != 0:
            raise GitHubError(
                f"could not write the check run: {(result.stderr.strip() or result.stdout.strip())[:500]}"
            )
        if index == 0 and len(bodies) > 1:
            try:
                run_id = str(int(json.loads(result.stdout)["id"]))
            except (ValueError, KeyError, TypeError) as exc:
                raise GitHubError("GitHub returned no check run id") from exc


def post_issue_comment(repo: str, pr: int, body: str, token: str) -> None:
    _issue_comment_call(["--method", "POST", f"repos/{repo}/issues/{pr}/comments"], body, token)


def edit_issue_comment(repo: str, comment_id: int, body: str, token: str) -> None:
    _issue_comment_call(["--method", "PATCH", f"repos/{repo}/issues/comments/{comment_id}"], body, token)


def _issue_comment_call(target: list[str], body: str, token: str) -> None:
    _issue_call(target, {"body": body}, token)


def _issue_call(target: list[str], fields: Mapping[str, str], token: str) -> None:
    pairs = [arg for name, value in fields.items() for arg in ("-f", f"{name}={value}")]
    result = run_gh(["gh", "api", *target, *pairs], token=token, timeout=MINIMIZE_CALL_SECONDS)
    if result.returncode != 0:
        raise GitHubError(f"could not write {target[-1]}: {result.stderr.strip()[:500]}")


CLASSIFIER_ISSUE_TITLE = "Review classifier degraded"


def open_classifier_issues(repo: str, bot_login: str, token: str) -> list[int]:
    result = run_gh(
        [
            "gh",
            "api",
            "--paginate",
            f"repos/{repo}/issues?state=open&per_page=100",
            "--jq",
            ".[] | {number, title, login: .user.login, pull: (.pull_request != null)}",
        ],
        token=token,
        timeout=MINIMIZE_CALL_SECONDS,
    )
    if result.returncode != 0:
        raise GitHubError(f"could not list the open issues of {repo}: {result.stderr.strip()[:500]}")
    issues = (json.loads(line) for line in result.stdout.splitlines())
    return sorted(
        int(issue["number"])
        for issue in issues
        if not issue["pull"] and issue["title"] == CLASSIFIER_ISSUE_TITLE and issue["login"] == f"{bot_login}[bot]"
    )


def _close_issue(repo: str, number: int, token: str) -> None:
    _issue_call(["--method", "PATCH", f"repos/{repo}/issues/{number}"], {"state": "closed"}, token)


def sync_classifier_issue(repo: str, bot_login: str, note: str, where: str, token: str) -> None:
    numbers = open_classifier_issues(repo, bot_login, token)
    if note:
        body = (
            f"The review classifier fell back for {where}.\n\n{note}\n\n"
            "The review still ran from the fallback classification. "
            "This issue closes itself after the next review that is classified normally."
        )
        if numbers:
            _issue_call(["--method", "PATCH", f"repos/{repo}/issues/{numbers[0]}"], {"body": body}, token)
        else:
            _issue_call(
                ["--method", "POST", f"repos/{repo}/issues"], {"title": CLASSIFIER_ISSUE_TITLE, "body": body}, token
            )
            numbers = open_classifier_issues(repo, bot_login, token)
        for duplicate in numbers[1:]:
            _close_issue(repo, duplicate, token)
    elif numbers:
        post_issue_comment(repo, numbers[0], f"The review classifier answered normally again for {where}.", token)
        for number in numbers:
            _close_issue(repo, number, token)


def post_status_file(repo: str, head_sha: str, payload: Path, token: str) -> None:
    post_file(f"repos/{repo}/statuses/{head_sha}", payload, token)


def pull_base_ref(repo: str, pr: int, token: str) -> str:
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/pulls/{pr}", "--jq", ".base.ref"],
        capture_output=True,
        text=True,
        check=False,
        env=_token_env(token),
    )
    if result.returncode != 0:
        raise GitHubError(f"could not read the base of #{pr}: {result.stderr.strip()[:500]}")
    return result.stdout.strip()


def dispatch_gate(repo: str, pr: int, head: str, token: str, base: str) -> None:
    result = subprocess.run(
        [
            "gh",
            "workflow",
            "run",
            "review-gate.yml",
            "--repo",
            repo,
            "--ref",
            base,
            "-f",
            f"pr={pr}",
            "-f",
            f"head_sha={head}",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=_token_env(token),
    )
    if result.returncode != 0:
        raise GitHubError(f"could not dispatch the gate for #{pr}: {result.stderr.strip()[:500]}")


def gate_command() -> list[str]:
    configured = os.environ.get(GATE_COMMAND_ENV)
    if configured is None:
        raise GitHubError(
            f"{GATE_COMMAND_ENV} is not set: the trusted gate pin was not resolved, and the gate never falls back "
            "to the running interpreter"
        )
    if not configured.strip():
        raise GitHubError(f"{GATE_COMMAND_ENV} is set but empty: the trusted gate pin was not resolved")
    return shlex.split(configured)


def post_gate(repo: str, pr: int, head: str, token: str, policy: Path) -> None:
    argv = [*gate_command(), "gate", "--repo", repo, "--pr", str(pr), "--head-sha", head, "--policy", str(policy)]
    root = os.environ.get(GATE_ROOT_ENV, "").strip()
    if root:
        argv += ["--root", root]
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, check=False, env={**os.environ, "GITHUB_TOKEN": token}
        )
    except OSError as exc:
        raise GitHubError(f"could not run the gate for #{pr} at {head}: {exc}") from exc
    if result.returncode not in (0, WAITING_EXIT):
        detail = (result.stderr.strip() or result.stdout.strip())[:500]
        raise GitHubError(f"could not post review-gate for #{pr} at {head}: exit {result.returncode}: {detail}")


def backoff_reset_at(repo: str, pr: int, head_sha: str, attesters: frozenset[str]) -> datetime | None:
    return reset.reset_moment(get_paginated(f"repos/{repo}/issues/{pr}/comments?per_page=100"), head_sha, attesters)


def current_login() -> str:
    return _gh("user", "--jq", ".login").strip()


def current_repository() -> str:
    result = subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise GitHubError(f"could not resolve the repository: {result.stderr.strip()[:500]}")
    return result.stdout.strip()


def post_comment(repo: str, pr: int, body: str) -> None:
    _gh("--method", "POST", f"repos/{repo}/issues/{pr}/comments", "-f", f"body={body}")


def dispatch(repo: str, workflow: str, pr: int, head: str, base: str, reason: str | None = None) -> None:
    fields = ["-f", f"pr={pr}", "-f", f"head={head}"] + (["-f", f"reason={reason}"] if reason else [])
    result = subprocess.run(
        ["gh", "workflow", "run", workflow, "--ref", base, *fields, "-R", repo],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise GitHubError(f"could not dispatch {workflow} for #{pr}: {result.stderr.strip()[:500]}")
