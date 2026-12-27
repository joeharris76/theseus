#!/usr/bin/env python3
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from typing import Any, TypeVar

from . import status_text, transient_reads
from .classifier import in_review_scope
from .matchers import Matchers
from .policy import Binding, PromotionRules
from .status_text import (
    EDITED_REASON,
    ESCALATED,
    EXEMPT_SUCCESS_DESCRIPTION,
    OPEN_FINDINGS_LABEL,
    REFUSED_DESCRIPTION_PREFIX,
    REPOSTED_MARK,
    STANDIN_APPROVAL,
    run_suffix,
    strip_run_suffix,
)

REVIEW_CONTEXT = "review-verdict"
_REVIEW_VERDICT = re.compile(
    rf"### {re.escape(REVIEW_CONTEXT)}: "
    rf"(?P<state>[a-z]+) for `(?P<sha>[0-9a-f]{{40}})`"
)
_VERDICT_MARKER = re.compile(rf"<!-- {re.escape(REVIEW_CONTEXT)}: v2 (?P<state>[a-z]+) (?P<sha>[0-9a-f]{{40}}) -->")
_VERDICT_MARKER_OPEN = re.compile(rf"<\s*!\s*-\s*-\s*{re.escape(REVIEW_CONTEXT)}")
_STANDIN_MARKER = re.compile(rf"{re.escape(STANDIN_APPROVAL)} ([0-9a-f]{{40}})")


def _attested_shas(comment: dict[str, Any]) -> list[str]:
    match = _STANDIN_MARKER.fullmatch((comment.get("body") or "").strip())
    return [match.group(1)] if match else []


def _is_standin(comment: dict[str, Any], head_sha: str, not_before: datetime | None, attesters: frozenset[str]) -> bool:
    return (
        comment.get("login") in attesters
        and comment.get("user_type") == "User"
        and comment.get("updated_at") in (None, comment.get("created_at"))
        and (not_before is None or _parse_time(comment["created_at"]) > not_before)
        and head_sha in _attested_shas(comment)
    )


def _api_root(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme == "http" and parsed.hostname in LOOPBACK_HOSTS and not parsed.path.strip("/"):
        return value.rstrip("/")
    return GITHUB_API_ROOT


LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
GITHUB_API_ROOT = "https://api.github.com"
API_ROOT = _api_root(os.environ.get("GITHUB_API_URL", ""))
PAGE_SIZE = 100
PASS = 0
WAITING = 1
ERROR = 2
OUTSTANDING = 4

_HEAD_OID_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) { headRefOid }
  }
}
"""


class CheckError(RuntimeError):
    pass


def _login(value: str | None) -> str:
    return (value or "").removesuffix("[bot]")


def _is_review(login: str | None, account_type: str | None, bot_login: str) -> bool:
    return _login(login) == bot_login and account_type == "Bot"


DECISIVE_VERDICTS = frozenset({"success", "failure"})
Moment = TypeVar("Moment", str, datetime)


def verdict_state(body: str | None, sha: str) -> str | None:
    text = body or ""
    markers = list(_VERDICT_MARKER.finditer(text))
    if len(markers) > 1 or len(_VERDICT_MARKER_OPEN.findall(text)) != len(markers):
        return None
    heading = _REVIEW_VERDICT.match(text)
    claims = {(match.group("state"), match.group("sha")) for match in (heading, *markers) if match}
    if len(claims) != 1:
        return None
    state, found = next(iter(claims))
    return state if found == sha else None


def standin_not_before(base_change: Moment | None, verdicts: Iterable[tuple[Moment, str | None]]) -> Moment | None:
    decisive = (at for at, state in verdicts if state in DECISIVE_VERDICTS)
    return max(filter(None, (base_change, *decisive)), default=None)


def _survives_base_change(moment: datetime, base_time: datetime | None) -> bool:
    from .base_change import survives

    return survives(moment, base_time)


def _receipt_candidates(
    reviews: Iterable[dict[str, Any]], head_sha: str, base_time: datetime | None, bot_login: str
) -> list[dict[str, Any]]:
    return [
        review
        for review in reviews
        if _is_review(review.get("login"), review.get("user_type"), bot_login)
        and review.get("commit_id") == head_sha
        and review.get("state") not in {"PENDING", "DISMISSED"}
        and review.get("submitted_at")
        and _survives_base_change(_parse_time(review["submitted_at"]), base_time)
    ]


def _status_run_uuid(status: dict[str, Any]) -> str | None:
    return run_suffix(status.get("description"))


def _receipt_run_uuid(receipt: dict[str, Any]) -> str | None:
    from .protocol import decode_marker

    try:
        record = decode_marker(receipt.get("body") or "")
    except Exception:
        return None
    return record.get("run_uuid") if isinstance(record, dict) else None


def _receipt_agrees(receipt: dict[str, Any], head_sha: str, status_uuid: str | None) -> bool:
    if (
        status_uuid is None
        or "last_edited_at" not in receipt
        or "includes_created_edit" not in receipt
        or receipt.get("last_edited_at") is not None
        or receipt.get("includes_created_edit")
        or verdict_state(receipt.get("body"), head_sha) != "success"
    ):
        return False
    receipt_uuid = _receipt_run_uuid(receipt)
    return receipt_uuid is not None and receipt_uuid == status_uuid


def _receipt_backed_success(
    verdicts: list[dict[str, Any]],
    reviews: Iterable[dict[str, Any]],
    head_sha: str,
    base_time: datetime | None,
    bot_login: str,
) -> bool:
    candidates = _receipt_candidates(reviews, head_sha, base_time, bot_login)
    for status in reversed(verdicts):
        if status["state"] != "success":
            return False
        if strip_run_suffix(status.get("description")) == EXEMPT_SUCCESS_DESCRIPTION:
            continue
        status_uuid = _status_run_uuid(status)
        own = [
            receipt for receipt in candidates if status_uuid is not None and _receipt_run_uuid(receipt) == status_uuid
        ]
        latest = max(own, key=lambda review: (_parse_time(review["submitted_at"]), review.get("id") or 0), default=None)
        if latest is not None:
            return _receipt_agrees(latest, head_sha, status_uuid)
    return False


def _verdict_statuses(
    statuses: Iterable[dict[str, Any]], base_time: datetime | None, bot_login: str
) -> list[dict[str, Any]]:
    return sorted(
        (
            status
            for status in statuses
            if status.get("context") == REVIEW_CONTEXT
            and _is_review(status.get("login"), status.get("user_type"), bot_login)
            and status.get("created_at")
            and _survives_base_change(_parse_time(status["created_at"]), base_time)
        ),
        key=lambda status: (_parse_time(status["created_at"]), status.get("id") or 0),
    )


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _is_repost(status: dict[str, Any]) -> bool:
    return strip_run_suffix(status.get("description")).endswith(REPOSTED_MARK)


def _latest_decisive(verdicts: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((status for status in reversed(verdicts) if status["state"] in DECISIVE_VERDICTS), None)


def _edit_hold(status: dict[str, Any]) -> bool:
    return status["state"] == "pending" and (status.get("description") or "").startswith(EDITED_REASON)


def _open_findings(verdicts: list[dict[str, Any]]) -> bool:
    decisive = _latest_decisive(verdicts)
    return (
        decisive is not None
        and not _edit_hold(verdicts[-1])
        and OPEN_FINDINGS_LABEL in (decisive.get("description") or "")
    )


def _exempt_hold(
    reviews: Iterable[dict[str, Any]], files: Iterable[str], removed: Iterable[str], bot_login: str
) -> bool:
    """Whether an exempt-only change still owes a review round to the App's latest recorded one.

    An unreadable or edited record holds, as in the planner. Otherwise the change is held while the latest round has
    an open finding on a file the diff still lists (a rename keeps both its paths), or rejected the change; a file the
    diff deletes or no longer lists holds nothing.
    """
    from . import protocol
    from .edits import EditStateError

    try:
        found = protocol.history(reviews, bot_login)
    except EditStateError:
        return True
    if found.error is not None:
        return True
    return bool(protocol.exempt_hold_paths(found.latest, set(files) - set(removed)))


def _open_findings_message(verdicts: list[dict[str, Any]]) -> str:
    from .adjudication import GRAMMAR
    from .protocol import COMMENT_DISPUTE_GRAMMAR

    decisive = _latest_decisive(verdicts)
    match = ESCALATED.search((decisive or {}).get("description") or "")
    if match:
        return status_text.gate_escalated(match.group("ids").split(","), GRAMMAR, int(match.group("more") or 0))
    return status_text.gate_open_findings(COMMENT_DISPUTE_GRAMMAR)


def _open_findings_tail(verdicts: list[dict[str, Any]]) -> str:
    decisive = _latest_decisive(verdicts)
    match = ESCALATED.search((decisive or {}).get("description") or "")
    if match:
        ruling = " need an owner ruling"
        ids = status_text.ids_text(
            match.group("ids").split(","), OWNER_RULING_IDS_LIMIT, unseen=int(match.group("more") or 0)
        )
        return f"{ids}{ruling}"
    return "open review findings"


OWNER_RULING_IDS_LIMIT = 24


def _ignored_adjudications(
    comments: Iterable[dict[str, Any]], reviews: Iterable[dict[str, Any]], head_sha: str, binding: Binding
) -> list[str]:
    from . import adjudication, protocol
    from .edits import EditStateError

    own = [review for review in reviews if review.get("commit_id") == head_sha and "last_edited_at" in review]
    try:
        found = protocol.history(own, binding.bot_login)
    except EditStateError:
        return []
    latest, after = found.latest, found.latest_at
    if found.error is not None or latest is None or after is None:
        return []
    prefix = adjudication.PREFIX.rstrip().casefold()
    ignored = []
    for comment in comments:
        body = comment.get("body") or ""
        if not body.lstrip().casefold().startswith(prefix):
            continue
        try:
            if _parse_time(comment["created_at"]) <= after:
                continue
        except (KeyError, ValueError):
            continue
        ruling, problem = adjudication.assess(comment, after, binding.attesters)
        if ruling is not None:
            problem = protocol.ruling_problem(latest, head_sha, ruling)
        if problem:
            quoted = status_text.hard_clip(" ".join(body.split()[2:]), IGNORED_QUOTE_LIMIT)
            ignored.append(f"{problem} ({comment.get('login')}: '{quoted}')")
    return ignored


IGNORED_QUOTE_LIMIT = 24


def decide(
    head_sha: str,
    files: Iterable[str],
    statuses: Iterable[dict[str, Any]],
    paths: Callable[[Iterable[str]], bool],
    base_date: str | None = None,
    comments: Iterable[dict[str, Any]] = (),
    *,
    binding: Binding,
    reviews: Iterable[dict[str, Any]] = (),
    bump_refusals: Iterable[str] = (),
    promotion_refusals: Iterable[str] = (),
    is_promotion: bool = False,
    removed: Iterable[str] = (),
) -> tuple[int, str]:
    refused = list(bump_refusals)
    if refused:
        return WAITING, status_text.gate_refusals("omp pin bump refused", refused)
    promo_refused = list(promotion_refusals)
    if promo_refused:
        return WAITING, status_text.gate_refusals("theseus promotion refused", promo_refused)
    if not is_promotion and not paths(files):
        if _exempt_hold(reviews, files, removed, binding.bot_login):
            from .protocol import COMMENT_DISPUTE_GRAMMAR

            return WAITING, status_text.gate_open_findings(COMMENT_DISPUTE_GRAMMAR)
        return PASS, status_text.GATE_PASS_EXEMPT
    base_time = _parse_time(base_date) if base_date else None
    verdicts = _verdict_statuses(statuses, base_time, binding.bot_login)
    latest = verdicts[-1] if verdicts else None
    verdict = latest["state"] if latest else None
    standin_after = standin_not_before(
        base_time,
        ((_parse_time(status["created_at"]), status["state"]) for status in verdicts if not _is_repost(status)),
    )
    findings_open = _open_findings(verdicts)
    standin = (
        None
        if findings_open or is_promotion
        else next(
            (comment for comment in comments if _is_standin(comment, head_sha, standin_after, binding.attesters)), None
        )
    )
    if latest and verdict != "success" and not standin:
        if (latest.get("description") or "").startswith(REFUSED_DESCRIPTION_PREFIX):
            return WAITING, status_text.GATE_REFUSED
        if findings_open:
            ignored = _ignored_adjudications(comments, reviews, head_sha, binding)
            if ignored:
                tail = _open_findings_tail(verdicts)
                room = status_text.DESCRIPTION_LIMIT - len(status_text.SEP) - len(tail)
                refusal = status_text.gate_refusals("owner adjudication ignored", ignored, room)
                return WAITING, f"{refusal}{status_text.SEP}{tail}"
            return WAITING, _open_findings_message(verdicts)
        if verdict == "pending":
            return WAITING, status_text.GATE_NOT_REVIEWED
        if verdict == "failure":
            return WAITING, status_text.GATE_DO_NOT_SHIP
        return WAITING, status_text.gate_state(verdict)
    if not (latest or standin):
        return OUTSTANDING, status_text.gate_waiting(head_sha)

    if verdict == "success":
        if strip_run_suffix(latest.get("description")) == EXEMPT_SUCCESS_DESCRIPTION:
            if standin is None:
                return WAITING, status_text.GATE_EXEMPT_STALE
        else:
            if _receipt_backed_success(verdicts, reviews, head_sha, base_time, binding.bot_login):
                return PASS, status_text.GATE_PASS_VERDICT
            if standin is None:
                return WAITING, status_text.GATE_UNMATCHED_SUCCESS
    assert standin is not None
    return PASS, status_text.gate_pass_standin(standin.get("login"))


def _request(token: str, url: str, body: dict[str, Any] | None = None) -> Any:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "theseus-review-check",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    read_only = body is None or not str(body.get("query", "")).lstrip().startswith("mutation")
    try:
        return json.loads(transient_reads.open_read(request, retry=read_only))
    except urllib.error.HTTPError as exc:
        raise CheckError(f"GitHub returned HTTP {exc.code} for {url}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise CheckError(f"GitHub request to {url} failed: {exc}") from exc


def _paginate(token: str, path: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = _request(token, f"{API_ROOT}{path}?per_page={PAGE_SIZE}&page={page}")
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            return items
        page += 1


def fetch_pull(token: str, repo: str, pr: int) -> dict[str, Any]:
    return _request(token, f"{API_ROOT}/repos/{repo}/pulls/{pr}")


def fetch_head_pulls(token: str, repo: str, head_sha: str) -> list[dict[str, Any]]:
    return _paginate(token, f"/repos/{repo}/commits/{head_sha}/pulls")


def changed_paths(items: Iterable[dict[str, Any]]) -> list[str]:
    paths: list[str] = []
    for item in items:
        paths.append(item["filename"])
        if item.get("previous_filename"):
            paths.append(item["previous_filename"])
    return paths


def fetch_files(token: str, repo: str, pr: int) -> list[dict[str, Any]]:
    return _paginate(token, f"/repos/{repo}/pulls/{pr}/files")


def path_matcher(
    listed_files: int,
    changed_files: int,
    matchers: Matchers,
    exempt_paths: Iterable[str] = (),
    gate_paths: Iterable[str] = (),
) -> Callable[[Iterable[str]], bool]:
    if listed_files < changed_files:
        return lambda _paths: True
    exempt = tuple(exempt_paths)
    gate = tuple(gate_paths)

    def needs_review(paths: Iterable[str]) -> bool:
        return any(in_review_scope(path, exempt, gate, matchers) for path in paths)

    return needs_review


_REVIEW_EDIT_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on Comment {
      lastEditedAt
      includesCreatedEdit
    }
  }
}
"""


def fetch_reviews(token: str, repo: str, pr: int) -> list[dict[str, Any]]:
    return [
        {
            "login": (item.get("user") or {}).get("login"),
            "user_type": (item.get("user") or {}).get("type"),
            "commit_id": item.get("commit_id"),
            "state": item.get("state"),
            "submitted_at": item.get("submitted_at"),
            "body": item.get("body"),
            "node_id": item.get("node_id"),
            "id": item.get("id"),
        }
        for item in _paginate(token, f"/repos/{repo}/pulls/{pr}/reviews")
    ]


def fetch_review_edit(token: str, node_id: str) -> tuple[str | None, bool]:
    payload = _request(token, f"{API_ROOT}/graphql", {"query": _REVIEW_EDIT_QUERY, "variables": {"id": node_id}})
    if payload.get("errors"):
        raise CheckError(f"GitHub GraphQL returned errors: {payload['errors']}")
    node = payload.get("data", {}).get("node")
    if not isinstance(node, dict) or "lastEditedAt" not in node or "includesCreatedEdit" not in node:
        raise CheckError(f"GitHub GraphQL returned no Comment node for {node_id}")
    return node.get("lastEditedAt"), bool(node.get("includesCreatedEdit"))


def annotate_reviews(token: str, reviews: list[dict[str, Any]], bot_login: str) -> None:
    for review in reviews:
        if _is_review(review.get("login"), review.get("user_type"), bot_login) and "last_edited_at" not in review:
            _annotate_one(token, review)


def annotate_receipt(
    token: str, reviews: list[dict[str, Any]], head_sha: str, bot_login: str, base_date: str | None = None
) -> None:
    base_time = _parse_time(base_date) if base_date else None
    for receipt in _receipt_candidates(reviews, head_sha, base_time, bot_login):
        _annotate_one(token, receipt)


def _annotate_one(token: str, receipt: dict[str, Any]) -> None:
    if not receipt.get("node_id"):
        receipt["last_edited_at"] = ""
        receipt["includes_created_edit"] = True
        return
    last_edited_at, includes_created_edit = fetch_review_edit(token, receipt["node_id"])
    receipt["last_edited_at"] = last_edited_at
    receipt["includes_created_edit"] = includes_created_edit


def fetch_statuses(token: str, repo: str, head_sha: str) -> list[dict[str, Any]]:
    return [
        {
            "id": item.get("id"),
            "context": item.get("context"),
            "state": item.get("state"),
            "description": item.get("description"),
            "login": (item.get("creator") or {}).get("login"),
            "user_type": (item.get("creator") or {}).get("type"),
            "created_at": item.get("created_at"),
        }
        for item in _paginate(token, f"/repos/{repo}/commits/{head_sha}/statuses")
    ]


def fetch_text(token: str, repo: str, path: str, ref: str) -> str:
    url = f"{API_ROOT}/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref, safe='')}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.raw",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "theseus-review-check",
    }
    try:
        return transient_reads.open_read(urllib.request.Request(url, headers=headers)).decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise CheckError(f"GitHub returned HTTP {exc.code} for {url}") from exc
    except (urllib.error.URLError, TimeoutError, UnicodeDecodeError) as exc:
        raise CheckError(f"GitHub request to {url} failed: {exc}") from exc


def fetch_optional_bytes(token: str, repo: str, path: str, ref: str) -> bytes | None:
    url = f"{API_ROOT}/repos/{repo}/contents/{path}?ref={urllib.parse.quote(ref, safe='')}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.raw",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "theseus-review-check",
    }
    try:
        return transient_reads.open_read(urllib.request.Request(url, headers=headers))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise CheckError(f"GitHub returned HTTP {exc.code} for {url}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise CheckError(f"GitHub request to {url} failed: {exc}") from exc


def fetch_optional_text(token: str, repo: str, path: str, ref: str) -> str | None:
    raw = fetch_optional_bytes(token, repo, path, ref)
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CheckError(f"GitHub contents for {path} at {ref} are not UTF-8: {exc}") from exc


def _fetch_branch(token: str, repo: str, branch: str) -> Any:
    return _request(token, f"{API_ROOT}/repos/{repo}/branches/{urllib.parse.quote(branch, safe='')}")


def fetch_branch_tip(token: str, repo: str, branch: str) -> str:
    from . import github

    try:
        return github.tip_of(_fetch_branch(token, repo, branch), branch)
    except github.GitHubError as exc:
        raise CheckError(str(exc)) from exc


def fetch_merge_base(token: str, repo: str, base: str, head: str) -> str:
    comparison = _request(token, f"{API_ROOT}/repos/{repo}/compare/{base}...{head}?per_page=1")
    sha = (comparison.get("merge_base_commit") or {}).get("sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise CheckError(f"GitHub names no merge base of {base} and {head}")
    return sha


def fetch_bump_refusals(
    token: str,
    repo: str,
    pull: dict[str, Any],
    files: list[str],
    listed_files: int,
    comments: list[dict[str, Any]],
    *,
    policy_path: str,
    fixture_prefix: str | None,
    attesters: frozenset[str],
) -> list[str]:
    from . import github, omp_bump_gate, omp_source

    complete = listed_files >= pull["changed_files"]
    if policy_path not in files and complete:
        return []
    head_repo = ((pull["head"].get("repo") or {}).get("full_name")) or repo

    def unedited(node_id: str) -> bool:
        try:
            last_edited_at, includes_created_edit = fetch_review_edit(token, node_id)
        except CheckError:
            return False
        return last_edited_at is None and not includes_created_edit

    @functools.cache
    def branch_info(repository: str, branch: str) -> Any:
        try:
            return _fetch_branch(token, repository, branch)
        except CheckError as exc:
            raise github.GitHubError(str(exc)) from exc

    def file_at(repository: str, commit: str, path: str) -> bytes:
        try:
            return fetch_text(token, repository, path, commit).encode("utf-8")
        except CheckError as exc:
            raise github.GitHubError(str(exc)) from exc

    try:
        base_sha = fetch_branch_tip(token, repo, pull["base"]["ref"])
        head_sha = pull["head"]["sha"]

        def read_side(side: str, path: str) -> str:
            if side == "base":
                return fetch_text(token, repo, path, base_sha)
            return fetch_text(token, head_repo, path, head_sha)

        return omp_bump_gate.refusals(
            [*files, policy_path],
            fetch_text(token, repo, policy_path, fetch_merge_base(token, repo, base_sha, head_sha)),
            read_side("head", policy_path),
            comments,
            head_sha,
            policy_path=policy_path,
            fixture_prefix=fixture_prefix,
            read_side=read_side,
            read_source=functools.partial(omp_source.resolve, branch_info=branch_info, file_at=file_at),
            attesters=attesters,
            unedited=unedited,
            complete=complete,
        )
    except omp_bump_gate.BumpEvidenceError as exc:
        return [f"omp pin bump evidence could not be verified: {exc}"]


def _token_ancestor_check(token: str) -> Callable[[str, str, str], bool]:
    from . import promotion

    def check(repo: str, ancestor: str, descendant: str) -> bool:
        if ancestor == descendant:
            return True
        try:
            if descendant == promotion.DEFAULT_BRANCH:
                descendant = _request(token, f"{API_ROOT}/repos/{repo}")["default_branch"]
            comparison = _request(
                token,
                f"{API_ROOT}/repos/{repo}/compare/{urllib.parse.quote(ancestor, safe='')}...{urllib.parse.quote(descendant, safe='')}",
            )
        except (CheckError, KeyError, TypeError) as exc:
            raise promotion.ProvenanceUnavailable(f"{repo} {ancestor[:12]}...{descendant[:12]}: {exc}") from exc
        return isinstance(comparison, dict) and comparison.get("status") in ("ahead", "identical")

    return check


def _token_gate_proof(token: str) -> Callable[[str, str, str], bool]:
    from . import github, promotion

    def read(path: str) -> Any:
        try:
            return _request(token, f"{API_ROOT}/{path}")
        except CheckError as exc:
            raise github.GitHubError(str(exc)) from exc

    return promotion.gate_proof_from(read)


def fetch_promotion_refusals(
    token: str,
    repo: str,
    pull: dict[str, Any],
    files: list[str],
    listed_files: int,
    reviews: list[dict[str, Any]],
    base_date: str | None = None,
    *,
    statuses: Iterable[dict[str, Any]] = (),
    review_login: str,
    rules: PromotionRules,
    comments: Sequence[dict[str, Any]] = (),
) -> tuple[bool, list[str]]:
    from . import promotion

    complete = listed_files >= pull["changed_files"]
    if promotion.has_planted_promotion_path(files):
        return True, [f"pull request cannot touch {promotion.STAGED_PROMOTION_DIR}"]
    if promotion.LOCK_PATH not in files and complete:
        return False, []
    head_repo = ((pull["head"].get("repo") or {}).get("full_name")) or repo
    if head_repo.casefold() != repo.casefold() and promotion.LOCK_PATH in files:
        return True, ["fork pull requests cannot promote theseus; open the promotion from a repository branch"]
    base_ref = pull["base"].get("sha") or pull["base"]["ref"]
    head_sha = pull["head"]["sha"]
    base_text = fetch_optional_text(token, repo, promotion.LOCK_PATH, base_ref)
    head_text = fetch_optional_text(token, head_repo, promotion.LOCK_PATH, head_sha)
    matcher_sha256: str | None = None
    if head_text is not None:
        try:
            parsed_head = promotion.parse_lock(head_text)
        except promotion.PromotionError as exc:
            return True, [str(exc)]
        if parsed_head.matcher is not None:
            matcher_raw = fetch_optional_bytes(token, head_repo, parsed_head.matcher.path, head_sha)
            matcher_sha256 = hashlib.sha256(matcher_raw).hexdigest() if matcher_raw is not None else None
    base_time = _parse_time(base_date) if base_date else None
    verdict_list = _verdict_statuses(statuses, base_time, review_login)
    expected_uuid = (
        _status_run_uuid(verdict_list[-1]) if verdict_list and verdict_list[-1].get("state") == "success" else None
    )
    return promotion.refusals(
        [*files, promotion.LOCK_PATH] if not complete else files,
        base_text,
        head_text,
        reviews,
        head_sha,
        repo=repo,
        complete=complete,
        base_time=base_time,
        review_login=review_login,
        rules=rules,
        comments=comments,
        is_ancestor=_token_ancestor_check(token),
        gate_proof=_token_gate_proof(token),
        base_sha=pull["base"].get("sha"),
        matcher_sha256_at_head=matcher_sha256,
        expected_run_uuid=expected_uuid,
    )


def fetch_comments(token: str, repo: str, pr: int) -> list[dict[str, Any]]:
    return [
        {
            "login": (item.get("user") or {}).get("login"),
            "user_type": (item.get("user") or {}).get("type"),
            "body": item.get("body"),
            "created_at": item["created_at"],
            "updated_at": item.get("updated_at"),
            "node_id": item.get("node_id"),
        }
        for item in _paginate(token, f"/repos/{repo}/issues/{pr}/comments")
    ]


def latest_base_change(events: Iterable[dict[str, Any]]) -> str | None:
    dates = [event["created_at"] for event in events if event.get("event") == "base_ref_changed"]
    return max(dates, key=_parse_time) if dates else None


def fetch_base_change_date(token: str, repo: str, pr: int) -> str | None:
    return latest_base_change(_paginate(token, f"/repos/{repo}/issues/{pr}/timeline"))


def fetch_head_oid(token: str, repo: str, pr: int) -> str:
    owner, name = repo.split("/", 1)
    payload = _request(
        token,
        f"{API_ROOT}/graphql",
        {"query": _HEAD_OID_QUERY, "variables": {"owner": owner, "name": name, "number": pr}},
    )
    if payload.get("errors"):
        raise CheckError(f"GitHub GraphQL returned errors: {payload['errors']}")
    return payload["data"]["repository"]["pullRequest"]["headRefOid"]
