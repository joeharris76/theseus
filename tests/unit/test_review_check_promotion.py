from __future__ import annotations

import hashlib
import json
import urllib.error
from typing import Any

import pytest

from conftest import CONSUMER_ALPHA
from theseus_reviewer import gate, promotion, protocol, review_check, status_text
from theseus_reviewer.policy import Binding, PromotionRules

pytestmark = [pytest.mark.unit, pytest.mark.fast]

POLICY_REL = ".github/review.yml"
CONFIG = gate.load_gate_config(POLICY_REL, CONSUMER_ALPHA)
BINDING = CONFIG.binding
PROMOTION_REPOSITORY = "joeharris76/theseus"
BASE_SHA = "1" * 40
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
BASELINE_COMMIT = "0" * 39 + "1"
OLD_SRC_COMMIT = "2" * 40
NEW_SRC_COMMIT = "3" * 40
OLD_SRC_HASH = "5" * 64
NEW_SRC_HASH = "6" * 64
OLD_ART_HASH = "7" * 64
NEW_ART_HASH = "8" * 64
DELTA_HASH = "9" * 64
RUN = "c" * 32
REVIEW = "benchbox-review[bot]"
SUBMITTED_AT = "2026-11-02T12:00:00Z"
STATUS_AT = "2026-11-02T12:01:00Z"
STANDIN_AT = "2026-11-02T12:05:00Z"


def _lock_text(
    *,
    version: str,
    source_commit: str,
    source_sha256: str,
    artifact_sha256: str,
    delta_sha256: str,
    bootstrap: dict[str, Any] | None = None,
    matcher: dict[str, str] | None = None,
    artifact_urls: list[str] | None = None,
) -> str:
    urls = artifact_urls or [
        f"https://github.com/joeharris76/theseus/releases/download/v{version}/theseus_reviewer-{version}-py3-none-any.whl",
        f"https://files.pythonhosted.org/packages/theseus/theseus_reviewer-{version}-py3-none-any.whl",
    ]
    payload: dict[str, Any] = {
        "schema": 1,
        "package": "theseus-reviewer",
        "version": version,
        "repository": "joeharris76/theseus",
        "source_commit": source_commit,
        "source_sha256": source_sha256,
        "delta_sha256": delta_sha256,
        "artifact": {
            "sha256": artifact_sha256,
            "urls": urls,
        },
        "dependencies": [
            {
                "name": "pyyaml",
                "version": "6.0.3",
                "sha256": "f" * 64,
                "urls": ["https://files.pythonhosted.org/packages/pyyaml-6.0.3.whl"],
            }
        ],
        "workflow_sha": source_commit,
    }
    if bootstrap is not None:
        payload["bootstrap"] = bootstrap
    if matcher is not None:
        payload["matcher"] = matcher
    return json.dumps(payload, indent=2) + "\n"


BASE_LOCK = _lock_text(
    version="0.1.0",
    source_commit=OLD_SRC_COMMIT,
    source_sha256=OLD_SRC_HASH,
    artifact_sha256=OLD_ART_HASH,
    delta_sha256="e" * 64,
)
HEAD_LOCK = _lock_text(
    version="0.2.0",
    source_commit=NEW_SRC_COMMIT,
    source_sha256=NEW_SRC_HASH,
    artifact_sha256=NEW_ART_HASH,
    delta_sha256=DELTA_HASH,
)
HEAD_LOCK_DIGEST = promotion.lock_digest(promotion.parse_lock(HEAD_LOCK))


def _promo_dict(lock_text: str = HEAD_LOCK, **overrides: Any) -> dict[str, Any]:
    base = {
        "v": 1,
        "head_sha": HEAD,
        "old_source_sha256": OLD_SRC_HASH,
        "new_source_sha256": NEW_SRC_HASH,
        "old_artifact_sha256": OLD_ART_HASH,
        "new_artifact_sha256": NEW_ART_HASH,
        "delta_sha256": DELTA_HASH,
        "lock_sha256": promotion.lock_digest(promotion.parse_lock(lock_text)),
        "bootstrap": False,
    }
    return {**base, **overrides}


def _review(
    *,
    head_sha: str = HEAD,
    decision: str = protocol.SHIP,
    open_defects: list[dict[str, Any]] | None = None,
    promo: dict[str, Any] | None = None,
    carried: bool = False,
    kind: str = protocol.FIRST,
    run_uuid: str = RUN,
    login: str = REVIEW,
    user_type: str = "Bot",
    last_edited_at: str | None = None,
    includes_created_edit: bool = False,
    state_header: str = "success",
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "v": protocol.MARKER_VERSION,
        "cycle": 1,
        "round": 1,
        "kind": kind,
        "decision": decision,
        "head_sha": head_sha,
        "base_ref": "develop",
        "reviewer": "large",
        "tier": "large",
        "strikes_after": 0,
        "open_defects": open_defects or [],
        "next_id": 1 + len(open_defects or []),
        "patch_digest": "d" * 32,
        "carried": carried,
        "summary": "",
        "run_uuid": run_uuid,
    }
    if promo is not None:
        record["promotion"] = promo
    body = (
        f"### review-verdict: {state_header} for `{head_sha}`\n\n"
        f"Decision: **{decision}**.\n\n"
        f"{protocol.encode_marker(record)}"
    )
    return {
        "id": 10,
        "login": login,
        "user_type": user_type,
        "commit_id": head_sha,
        "state": "COMMENTED",
        "submitted_at": SUBMITTED_AT,
        "body": body,
        "last_edited_at": last_edited_at,
        "includes_created_edit": includes_created_edit,
    }


def _status(state: str = "success", run_uuid: str = RUN, description_prefix: str = "large: SHIP") -> dict[str, Any]:
    suffix = f" [run {run_uuid}]" if run_uuid else ""
    return {
        "id": 20,
        "context": "review-verdict",
        "state": state,
        "description": f"{description_prefix}{suffix}",
        "login": REVIEW,
        "user_type": "Bot",
        "created_at": STATUS_AT,
    }


def _standin(head_sha: str = HEAD) -> dict[str, Any]:
    return {
        "login": "joeharris76",
        "user_type": "User",
        "body": f"Stand-in review: APPROVE {head_sha}",
        "created_at": STANDIN_AT,
        "updated_at": STANDIN_AT,
    }


def _pull(
    repo: str = "BenchBox-dev/BenchBox", head_repo: str = "BenchBox-dev/BenchBox", changed: int = 1
) -> dict[str, Any]:
    return {
        "changed_files": changed,
        "base": {"ref": "develop", "sha": BASE_SHA},
        "head": {"sha": HEAD, "repo": {"full_name": head_repo}},
    }


def _ancestry(ancestor: Any) -> Any:
    if callable(ancestor):
        return ancestor
    return lambda _repo, _anc, _desc: ancestor


def _evaluate_gate(
    monkeypatch: pytest.MonkeyPatch,
    *,
    base_lock: str | None = BASE_LOCK,
    head_lock: str | None = HEAD_LOCK,
    reviews: list[dict[str, Any]] | None = None,
    statuses: list[dict[str, Any]] | None = None,
    comments: list[dict[str, Any]] | None = None,
    files: list[str] | None = None,
    head_repo: str = "BenchBox-dev/BenchBox",
    ancestor: Any = True,
    gate: Any = True,
    matcher_bytes: bytes | None = None,
    bootstrap_baseline_commit: str | None = None,
    bootstrap_path_map: dict[str, str] | None = None,
    bootstrap_reviewers: tuple[str, ...] = ("joeharris76",),
    dependencies: dict[str, str] | None = None,
    force_exempt_matcher: bool = False,
    binding: Binding = BINDING,
    repository: str = PROMOTION_REPOSITORY,
) -> tuple[int, str]:
    chosen_files = [promotion.LOCK_PATH] if files is None else files

    def fake_optional_bytes(_token: str, _repo: str, path: str, ref: str) -> bytes | None:
        if path == promotion.LOCK_PATH:
            if ref in (BASE_SHA, "develop"):
                return None if base_lock is None else base_lock.encode("utf-8")
            if ref == HEAD:
                return None if head_lock is None else head_lock.encode("utf-8")
        if path == "_project/scripts/soundness_paths.py" and ref == HEAD:
            return matcher_bytes
        return None

    monkeypatch.setattr(review_check, "fetch_optional_bytes", fake_optional_bytes)
    monkeypatch.setattr(review_check, "_token_ancestor_check", lambda _tok: _ancestry(ancestor))
    monkeypatch.setattr(review_check, "_token_gate_proof", lambda _tok: _ancestry(gate))
    pull = _pull(head_repo=head_repo, changed=len(chosen_files))
    used_reviews = [] if reviews is None else reviews
    used_statuses = [_status()] if statuses is None else statuses
    is_promo, promo_refusals = review_check.fetch_promotion_refusals(
        "tok",
        "BenchBox-dev/BenchBox",
        pull,
        chosen_files,
        len(chosen_files),
        used_reviews,
        statuses=used_statuses,
        review_login=binding.bot_login,
        rules=PromotionRules(
            repository=repository,
            bootstrap_baseline_commit=bootstrap_baseline_commit,
            bootstrap_path_map=bootstrap_path_map or {},
            bootstrap_reviewers=bootstrap_reviewers,
            gate_login="theseus-review",
            dependencies={"pyyaml==6.0.3": "f" * 64} if dependencies is None else dependencies,
        ),
        comments=[] if comments is None else comments,
    )
    matcher = (
        (lambda _f: False)
        if force_exempt_matcher
        else review_check.path_matcher(
            len(chosen_files),
            len(chosen_files),
            CONFIG.matchers,
            CONFIG.policy.classifier.exempt_paths,
            CONFIG.policy.classifier.gate_paths,
        )
    )
    return review_check.decide(
        HEAD,
        chosen_files,
        used_statuses,
        matcher,
        None,
        [] if comments is None else comments,
        binding=binding,
        reviews=used_reviews,
        promotion_refusals=promo_refusals,
        is_promotion=is_promo,
    )


def test_valid_exact_head_promotion_record_with_valid_verdict_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    status, message = _evaluate_gate(monkeypatch, reviews=[_review(promo=_promo_dict())])
    assert status == review_check.PASS
    assert message == status_text.GATE_PASS_VERDICT


def test_promotion_refusal_and_is_promotion_still_hold_even_if_exempt_matcher_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused_status, refused_msg = _evaluate_gate(
        monkeypatch,
        reviews=[],
        statuses=[],
        comments=[_standin()],
        force_exempt_matcher=True,
    )
    assert refused_status == review_check.WAITING
    assert "theseus promotion refused" in refused_msg

    no_status_code, _ = _evaluate_gate(
        monkeypatch,
        reviews=[_review(promo=_promo_dict())],
        statuses=[],
        comments=[_standin()],
        force_exempt_matcher=True,
    )
    assert no_status_code == review_check.OUTSTANDING


def test_missing_promotion_record_is_refused_even_with_ship_verdict_and_standin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status, message = _evaluate_gate(
        monkeypatch,
        reviews=[_review(promo=None)],
        comments=[_standin()],
    )
    assert status == review_check.WAITING
    assert "theseus promotion refused" in message
    assert "no review promotion evidence record" in message


def test_standin_without_review_cannot_bypass_promotion(monkeypatch: pytest.MonkeyPatch) -> None:
    status, message = _evaluate_gate(
        monkeypatch,
        reviews=[],
        statuses=[],
        comments=[_standin()],
    )
    assert status == review_check.WAITING
    assert "theseus promotion refused" in message


@pytest.mark.parametrize(
    ("review_override", "expected_fragment"),
    [
        ({"head_sha": OTHER_HEAD, "promo": _promo_dict(head_sha=OTHER_HEAD)}, "no unedited review promotion review"),
        ({"promo": _promo_dict(old_source_sha256="0" * 64)}, "source hashes do not match"),
        ({"promo": _promo_dict(new_source_sha256="0" * 64)}, "source hashes do not match"),
        ({"promo": _promo_dict(old_artifact_sha256="0" * 64)}, "artifact hashes do not match"),
        ({"promo": _promo_dict(new_artifact_sha256="0" * 64)}, "artifact hashes do not match"),
        ({"promo": _promo_dict(delta_sha256="0" * 64)}, "delta digest does not match"),
        ({"promo": _promo_dict(lock_sha256="0" * 64)}, "lock_sha256 does not match"),
        ({"login": "other-app[bot]", "promo": _promo_dict()}, "no unedited review promotion review"),
        ({"login": "joeharris76", "user_type": "User", "promo": _promo_dict()}, "no unedited review promotion review"),
        ({"last_edited_at": STATUS_AT, "promo": _promo_dict()}, "edited after submission"),
    ],
)
def test_wrong_head_hashes_attester_edit_or_carry_is_refused(
    monkeypatch: pytest.MonkeyPatch, review_override: dict[str, Any], expected_fragment: str
) -> None:
    status, message = _evaluate_gate(
        monkeypatch,
        reviews=[_review(**review_override)],
        comments=[_standin()],
    )
    assert status == review_check.WAITING
    assert expected_fragment in message


def test_untrusted_artifact_host_in_lock_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    evil_lock = _lock_text(
        version="0.2.0",
        source_commit=NEW_SRC_COMMIT,
        source_sha256=NEW_SRC_HASH,
        artifact_sha256=NEW_ART_HASH,
        delta_sha256=DELTA_HASH,
        artifact_urls=[
            "https://github.com/joeharris76/theseus/releases/download/v0.2.0/theseus_reviewer-0.2.0-py3-none-any.whl",
            "https://attacker.example/evil.whl",
        ],
    )
    status, message = _evaluate_gate(
        monkeypatch,
        head_lock=evil_lock,
        reviews=[_review(promo=_promo_dict(lock_text=evil_lock))],
    )
    assert status == review_check.WAITING
    assert "allowed_artifact_hosts" in message


def test_unresolved_finding_blocks_promotion(monkeypatch: pytest.MonkeyPatch) -> None:
    defect = {
        "id": "D1",
        "severity": "Medium",
        "file": ".review-promotion/new/src/theseus_reviewer/cli.py",
        "line": 12,
        "end_line": None,
        "title": "Unchecked return code",
    }
    status, message = _evaluate_gate(
        monkeypatch,
        reviews=[
            _review(
                decision=protocol.SHIP_WITH_FIXES,
                open_defects=[defect],
                promo=None,
                state_header="failure",
            )
        ],
        statuses=[_status(state="failure", description_prefix="large: SHIP WITH FIXES, 1 defect(s) to fix")],
        comments=[_standin()],
    )
    assert status == review_check.WAITING
    assert "1 open defect(s)" in message


def test_valid_promotion_record_still_requires_valid_verdict_status_and_run_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    review = _review(promo=_promo_dict())
    failing_status, _ = _evaluate_gate(
        monkeypatch,
        reviews=[review],
        statuses=[_status(state="failure", description_prefix="large: DO NOT SHIP")],
        comments=[_standin()],
    )
    assert failing_status == review_check.WAITING

    wrong_run_status, _ = _evaluate_gate(
        monkeypatch,
        reviews=[review],
        statuses=[_status(state="success", run_uuid="f" * 32)],
        comments=[_standin()],
    )
    assert wrong_run_status == review_check.WAITING


def test_first_promotion_accepts_approved_bootstrap_baseline_and_forbids_later_bootstrap_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approved_map = {"_project/scripts/reviewers": "src/theseus_reviewer"}
    bootstrap = {
        "baseline_repo": "BenchBox-dev/BenchBox",
        "baseline_commit": BASELINE_COMMIT,
        "baseline_source_sha256": OLD_SRC_HASH,
        "path_map": approved_map,
        "reviewer": "joeharris76",
        "approved_head": NEW_SRC_COMMIT,
    }
    first_lock = _lock_text(
        version="0.1.0",
        source_commit=NEW_SRC_COMMIT,
        source_sha256=NEW_SRC_HASH,
        artifact_sha256=NEW_ART_HASH,
        delta_sha256=DELTA_HASH,
        bootstrap=bootstrap,
    )
    first_promo = _promo_dict(
        lock_text=first_lock,
        old_source_sha256=OLD_SRC_HASH,
        old_artifact_sha256=promotion.BOOTSTRAP_ARTIFACT_SHA256,
        bootstrap=True,
    )
    unconfigured_status, unconfigured_msg = _evaluate_gate(
        monkeypatch,
        base_lock=None,
        head_lock=first_lock,
        reviews=[_review(promo=first_promo)],
        bootstrap_baseline_commit=None,
    )
    assert unconfigured_status == review_check.WAITING
    assert "requires bootstrap_baseline_commit and bootstrap_path_map" in unconfigured_msg

    status, _ = _evaluate_gate(
        monkeypatch,
        base_lock=None,
        head_lock=first_lock,
        reviews=[_review(promo=first_promo)],
        comments=[
            {
                "login": "joeharris76",
                "user_type": "User",
                "created_at": SUBMITTED_AT,
                "updated_at": SUBMITTED_AT,
                "body": promotion.bootstrap_approval_line(promotion.parse_lock(first_lock)),
            }
        ],
        ancestor=True,
        bootstrap_baseline_commit=BASELINE_COMMIT,
        bootstrap_path_map=approved_map,
    )
    assert status == review_check.PASS

    wrong_baseline_status, wrong_baseline_msg = _evaluate_gate(
        monkeypatch,
        base_lock=None,
        head_lock=first_lock,
        reviews=[_review(promo=first_promo)],
        ancestor=True,
        bootstrap_baseline_commit="9" * 40,
        bootstrap_path_map=approved_map,
    )
    assert wrong_baseline_status == review_check.WAITING
    assert "configured baseline commit" in wrong_baseline_msg

    non_ancestor_status, non_ancestor_msg = _evaluate_gate(
        monkeypatch,
        base_lock=None,
        head_lock=first_lock,
        reviews=[_review(promo=first_promo)],
        ancestor=False,
        bootstrap_baseline_commit=BASELINE_COMMIT,
        bootstrap_path_map=approved_map,
    )
    assert non_ancestor_status == review_check.WAITING
    assert "not an ancestor" in non_ancestor_msg

    later_malformed = {**_review(promo=_promo_dict()), "id": 99, "body": "<!-- review-protocol: v1 broken -->"}
    malformed_status, malformed_msg = _evaluate_gate(
        monkeypatch,
        reviews=[_review(promo=_promo_dict()), later_malformed],
    )
    assert malformed_status == review_check.WAITING
    assert "invalid protocol marker" in malformed_msg

    later_bypass_status, later_bypass_msg = _evaluate_gate(
        monkeypatch,
        base_lock=BASE_LOCK,
        head_lock=first_lock,
        reviews=[_review(promo=first_promo)],
    )
    assert later_bypass_status == review_check.WAITING
    assert "only allowed on the first theseus promotion" in later_bypass_msg


def test_the_fork_check_ignores_the_case_of_the_head_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    _, message = _evaluate_gate(monkeypatch, head_repo="benchbox-dev/benchbox", reviews=[_review(promo=_promo_dict())])
    assert "fork pull requests cannot promote theseus" not in message
    for other in ("BenchBox-dev/Other", "Other-dev/BenchBox"):
        _, message = _evaluate_gate(monkeypatch, head_repo=other, reviews=[_review(promo=_promo_dict())])
        assert "fork pull requests cannot promote theseus" in message


def test_fork_promotion_and_vendored_matcher_drift_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    fork_status, fork_msg = _evaluate_gate(
        monkeypatch,
        head_repo="attacker/BenchBox",
        reviews=[_review(promo=_promo_dict())],
    )
    assert fork_status == review_check.WAITING
    assert "fork pull requests cannot promote theseus" in fork_msg

    good_bytes = b"def match_rules():\n    return True\n"
    matcher_lock = _lock_text(
        version="0.2.0",
        source_commit=NEW_SRC_COMMIT,
        source_sha256=NEW_SRC_HASH,
        artifact_sha256=NEW_ART_HASH,
        delta_sha256=DELTA_HASH,
        matcher={"path": "_project/scripts/soundness_paths.py", "sha256": hashlib.sha256(good_bytes).hexdigest()},
    )
    drift_status, drift_msg = _evaluate_gate(
        monkeypatch,
        head_lock=matcher_lock,
        reviews=[_review(promo=_promo_dict(lock_text=matcher_lock))],
        matcher_bytes=b"def match_rules():\n    return False\n",
    )
    assert drift_status == review_check.WAITING
    assert "vendored matcher" in drift_msg


@pytest.mark.parametrize("pins", [{}, {"pyyaml==6.0.3": "0" * 64}, {"pyyaml==6.0.2": "f" * 64}])
def test_ship_receipt_cannot_authorize_untrusted_dependency(
    monkeypatch: pytest.MonkeyPatch, pins: dict[str, str]
) -> None:
    status, message = _evaluate_gate(
        monkeypatch,
        dependencies=pins,
        reviews=[_review(promo=_promo_dict())],
    )
    assert status == review_check.WAITING
    assert message.startswith("Blocked · theseus promotion refused · dependency pyyaml 6.0.3")
    assert "not pinned in the base review policy" in message


@pytest.mark.parametrize(
    "override",
    [
        None,
        {"login": "attacker"},
        {"user_type": "Bot"},
        {"updated_at": STATUS_AT},
        {"updated_at": None},
        {"created_at": None},
        {"body": "Theseus bootstrap approval: source=" + OTHER_HEAD + " lock=" + "0" * 64},
        {"wrong_source": True},
        {"wrong_lock": True},
    ],
)
def test_bootstrap_ship_receipt_cannot_replace_authenticated_exact_lock_approval(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, Any] | None
) -> None:
    path_map = {"_project/scripts/reviewers": "src/theseus_reviewer"}
    payload = json.loads(HEAD_LOCK)
    payload["bootstrap"] = {
        "baseline_repo": "BenchBox-dev/BenchBox",
        "baseline_commit": BASELINE_COMMIT,
        "baseline_source_sha256": OLD_SRC_HASH,
        "path_map": path_map,
        "reviewer": "joeharris76",
        "approved_head": NEW_SRC_COMMIT,
    }
    lock_text = json.dumps(payload)
    approval = {
        "login": "joeharris76",
        "user_type": "User",
        "created_at": SUBMITTED_AT,
        "updated_at": SUBMITTED_AT,
        "body": promotion.bootstrap_approval_line(promotion.parse_lock(lock_text)),
    }
    if override is not None:
        approval.update(override)
        if override.get("wrong_source"):
            approval["body"] = approval["body"].replace(NEW_SRC_COMMIT, OTHER_HEAD)
        if override.get("wrong_lock"):
            approval["body"] = approval["body"].replace(
                promotion.lock_digest(promotion.parse_lock(lock_text)), "0" * 64
            )
    status, message = _evaluate_gate(
        monkeypatch,
        base_lock=None,
        head_lock=lock_text,
        reviews=[
            _review(
                promo=_promo_dict(
                    lock_text=lock_text,
                    old_artifact_sha256=promotion.BOOTSTRAP_ARTIFACT_SHA256,
                    bootstrap=True,
                )
            )
        ],
        comments=[] if override is None else [approval],
        bootstrap_baseline_commit=BASELINE_COMMIT,
        bootstrap_path_map=path_map,
    )
    assert status == review_check.WAITING
    assert "unedited pull request comment" in message


def test_hosted_promotion_policy_comes_from_exact_base_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    from theseus_reviewer._vendor import yaml

    raw = yaml.safe_load((CONSUMER_ALPHA / POLICY_REL).read_text(encoding="utf-8"))
    raw["promotion"] = {
        "repository": PROMOTION_REPOSITORY,
        "bootstrap_reviewers": ["joeharris76"],
        "dependencies": {"pyyaml==6.0.3": "f" * 64},
    }
    requests: list[tuple[str, str, str]] = []

    def trusted_policy(_token: str, repo: str, path: str, ref: str) -> str:
        requests.append((repo, path, ref))
        return yaml.safe_dump(raw)

    monkeypatch.setattr(gate, "fetch_text", trusted_policy)
    rules = gate.load_promotion_policy("tok", "BenchBox-dev/BenchBox", BASE_SHA, POLICY_REL)
    assert rules.dependencies == {"pyyaml==6.0.3": "f" * 64}
    assert requests == [("BenchBox-dev/BenchBox", ".github/review.yml", BASE_SHA)]


def test_the_promotion_review_must_come_from_the_bound_review(monkeypatch: pytest.MonkeyPatch) -> None:
    reviews = [_review(promo=_promo_dict())]
    assert _evaluate_gate(monkeypatch, reviews=reviews)[0] == review_check.PASS
    other = Binding("beta-review", frozenset({"beta-owner"}))
    status, message = _evaluate_gate(monkeypatch, reviews=reviews, binding=other)
    assert status == review_check.WAITING
    assert "waiting" in message or "promotion refused" in message


def test_a_lock_for_another_repository_is_refused_by_the_consumer_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    status, message = _evaluate_gate(
        monkeypatch, reviews=[_review(promo=_promo_dict())], repository="someone-else/theseus"
    )
    assert status == review_check.WAITING
    assert "repository does not match consumer policy" in message


def test_a_policy_without_promotion_rules_names_no_repository() -> None:
    rules = PromotionRules()
    assert rules.repository == "" and rules.bootstrap_reviewers == ()


def test_a_carried_decision_passes_only_with_evidence_verified_for_this_head(monkeypatch: pytest.MonkeyPatch) -> None:
    carried = {"carried": True, "kind": protocol.CARRY}
    status, _ = _evaluate_gate(monkeypatch, reviews=[_review(promo=_promo_dict(), **carried)])
    assert status == review_check.PASS
    status, message = _evaluate_gate(monkeypatch, reviews=[_review(promo=None, **carried)], comments=[_standin()])
    assert status == review_check.WAITING and "no review promotion evidence record" in message
    stale = _promo_dict(old_source_sha256="0" * 64)
    status, message = _evaluate_gate(monkeypatch, reviews=[_review(promo=stale, **carried)], comments=[_standin()])
    assert status == review_check.WAITING and "source hashes do not match" in message


def _facts(*, on_default: bool = True, at_tag: bool = True, descends: bool = True, broken: bool = False) -> Any:
    def check(_repo: str, ancestor: str, descendant: str) -> bool:
        if broken:
            raise promotion.ProvenanceUnavailable("the compare API is unreachable")
        if descendant == promotion.DEFAULT_BRANCH:
            return on_default
        if ancestor == "v0.2.0" or descendant == "v0.2.0":
            return at_tag
        if ancestor == OLD_SRC_COMMIT:
            return descends
        return True

    return check


def test_a_lock_change_on_the_default_branch_at_its_tag_descending_from_the_base_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status, _ = _evaluate_gate(monkeypatch, ancestor=_facts(), reviews=[_review(promo=_promo_dict())])
    assert status == review_check.PASS


@pytest.mark.parametrize(
    ("facts", "fragment"),
    [
        ({"on_default": False}, "is not on the default branch"),
        ({"at_tag": False}, "is not the commit tag v0.2.0 points to"),
        ({"descends": False}, "is not a descendant of the locked"),
        ({"broken": True}, "provenance could not be verified"),
    ],
    ids=["unmerged", "wrong-tag", "downgrade", "api-failure"],
)
def test_the_gate_repeats_the_provenance_checks_and_refuses_what_it_cannot_verify(
    monkeypatch: pytest.MonkeyPatch, facts: dict[str, bool], fragment: str
) -> None:
    status, message = _evaluate_gate(monkeypatch, ancestor=_facts(**facts), comments=[_standin()])
    assert status == review_check.WAITING
    assert "theseus promotion refused" in message and fragment in message


def test_provenance_that_cannot_be_checked_is_refused() -> None:
    lock = promotion.parse_lock(HEAD_LOCK)
    assert promotion.provenance_refusals(lock, None, None) == ["theseus source provenance cannot be verified"]


def test_a_lock_pinning_a_later_default_branch_commit_than_its_tag_is_refused_by_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lineage_support import lineage_check

    later = "4" * 40
    lock = _lock_text(
        version="0.2.0",
        source_commit=later,
        source_sha256=NEW_SRC_HASH,
        artifact_sha256=NEW_ART_HASH,
        delta_sha256=DELTA_HASH,
    )
    lineage = [OLD_SRC_COMMIT, NEW_SRC_COMMIT, later]
    review = _review(promo=_promo_dict(lock_text=lock))
    status, message = _evaluate_gate(
        monkeypatch,
        head_lock=lock,
        reviews=[review],
        ancestor=lineage_check(lineage, {"v0.2.0": NEW_SRC_COMMIT}),
    )
    assert status == review_check.WAITING and "is not the commit tag v0.2.0 points to" in message
    status, _ = _evaluate_gate(
        monkeypatch, head_lock=lock, reviews=[review], ancestor=lineage_check(lineage, {"v0.2.0": later})
    )
    assert status == review_check.PASS
    status, message = _evaluate_gate(
        monkeypatch, reviews=[_review(promo=_promo_dict())], ancestor=lineage_check(lineage, {"v0.2.0": later})
    )
    assert status == review_check.WAITING and "is not the commit tag v0.2.0 points to" in message


class _FakeGitHub:
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.urls: list[str] = []

    def __call__(self, request: Any, retry: bool = True) -> bytes:
        self.urls.append(request.full_url)
        outcome = self.routes[request.full_url.removeprefix(review_check.API_ROOT)]
        if isinstance(outcome, Exception):
            raise outcome
        return json.dumps(outcome).encode()


def test_the_gate_compare_resolves_the_default_branch_and_quotes_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "joeharris76/theseus"
    tag = "v0.2.0+build/1"
    fake = _FakeGitHub(
        {
            f"/repos/{repo}": {"default_branch": "trunk/main"},
            f"/repos/{repo}/compare/{OLD_SRC_COMMIT}...trunk%2Fmain": {"status": "ahead"},
            f"/repos/{repo}/compare/v0.2.0%2Bbuild%2F1...{NEW_SRC_COMMIT}": {"status": "behind"},
        }
    )
    monkeypatch.setattr(review_check.transient_reads, "open_read", fake)
    check = review_check._token_ancestor_check("tok")
    assert check(repo, OLD_SRC_COMMIT, promotion.DEFAULT_BRANCH) is True
    assert check(repo, tag, NEW_SRC_COMMIT) is False
    assert check(repo, NEW_SRC_COMMIT, NEW_SRC_COMMIT) is True
    assert len(fake.urls) == 3


COMPARE = f"/repos/joeharris76/theseus/compare/{OLD_SRC_COMMIT}...{NEW_SRC_COMMIT}"


@pytest.mark.parametrize(
    "routes",
    [
        {"/repos/joeharris76/theseus": review_check.CheckError("HTTP 500")},
        {"/repos/joeharris76/theseus": {"name": "no default branch"}},
        {COMPARE: urllib.error.HTTPError("u", 404, "nf", {}, None)},
    ],
    ids=["lookup-error", "missing-key", "http-404"],
)
def test_the_gate_compare_turns_every_failure_into_an_unverifiable_refusal(
    monkeypatch: pytest.MonkeyPatch, routes: dict[str, Any]
) -> None:
    monkeypatch.setattr(review_check.transient_reads, "open_read", _FakeGitHub(routes))
    check = review_check._token_ancestor_check("tok")
    descendant = NEW_SRC_COMMIT if COMPARE in routes else promotion.DEFAULT_BRANCH
    with pytest.raises(promotion.ProvenanceUnavailable):
        check("joeharris76/theseus", OLD_SRC_COMMIT, descendant)


def test_the_gate_compare_does_not_trust_an_unexpected_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_check.transient_reads, "open_read", _FakeGitHub({COMPARE: [1]}))
    check = review_check._token_ancestor_check("tok")
    assert check("joeharris76/theseus", OLD_SRC_COMMIT, NEW_SRC_COMMIT) is False


def test_the_gate_refuses_a_lock_whose_source_commit_has_no_gate_evidence_from_the_review_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    review = _review(promo=_promo_dict())
    assert _evaluate_gate(monkeypatch, reviews=[review], gate=True)[0] == review_check.PASS
    status, message = _evaluate_gate(monkeypatch, reviews=[review], gate=False, comments=[_standin()])
    assert status == review_check.WAITING and "no merged pull request with the same tree whose head had a" in message

    def broken(*_args: str) -> bool:
        raise promotion.ProvenanceUnavailable("the API is unreachable")

    status, message = _evaluate_gate(monkeypatch, reviews=[review], gate=broken, comments=[_standin()])
    assert status == review_check.WAITING and "provenance could not be verified" in message


def test_the_gate_reads_the_merged_pull_and_its_head_status_with_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "joeharris76/theseus"
    squash, head = "5" * 40, "6" * 40
    app = {"login": "theseus-review[bot]", "type": "Bot"}
    status = {
        "id": 1,
        "context": "review-gate",
        "state": "success",
        "creator": app,
        "created_at": "2026-12-03T09:00:00Z",
        "description": "Pass · review-verdict: SHIP",
    }
    fake = _FakeGitHub(
        {
            f"/repos/{repo}/commits/{squash}/pulls?per_page=100": [
                {
                    "merged_at": "2026-12-03T10:00:00Z",
                    "merge_commit_sha": squash,
                    "head": {"sha": head},
                    "base": {"ref": "main", "repo": {"default_branch": "main"}},
                }
            ],
            f"/repos/{repo}/commits/{head}/statuses?per_page=100&page=1": [status],
            f"/repos/{repo}/git/commits/{squash}": {"tree": {"sha": "a" * 40}},
            f"/repos/{repo}/git/commits/{head}": {"tree": {"sha": "a" * 40}},
        }
    )
    monkeypatch.setattr(review_check.transient_reads, "open_read", fake)
    proof = review_check._token_gate_proof("tok")
    assert proof(repo, squash, "theseus-review") is True
    assert proof(repo, squash, "another-app") is False
    status_route = f"/repos/{repo}/commits/{head}/statuses?per_page=100&page=1"
    fake.routes[status_route] = [{**status, "created_at": "2026-12-03T10:00:01Z"}]
    assert proof(repo, squash, "theseus-review") is False
    fake.routes[status_route] = [status, {**status, "id": 2, "state": "failure", "created_at": "2026-12-03T11:00:00Z"}]
    assert proof(repo, squash, "theseus-review") is True
    fake.routes[status_route] = [{**status, "created_at": "garbage"}]
    with pytest.raises(promotion.ProvenanceUnavailable):
        proof(repo, squash, "theseus-review")
    fake.routes[status_route] = [status]
    fake.routes[f"/repos/{repo}/git/commits/{head}"] = {"tree": {"sha": "b" * 40}}
    assert proof(repo, squash, "theseus-review") is False
    fake.routes[f"/repos/{repo}/git/commits/{head}"] = review_check.CheckError("HTTP 500")
    with pytest.raises(promotion.ProvenanceUnavailable):
        proof(repo, squash, "theseus-review")
    fake.routes[f"/repos/{repo}/git/commits/{head}"] = {"tree": {"sha": "a" * 40}}
    broken = _FakeGitHub({f"/repos/{repo}/commits/{squash}/pulls?per_page=100": review_check.CheckError("HTTP 500")})
    monkeypatch.setattr(review_check.transient_reads, "open_read", broken)
    with pytest.raises(promotion.ProvenanceUnavailable):
        proof(repo, squash, "theseus-review")


def test_the_gate_pages_through_the_statuses_to_the_pre_merge_success(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "joeharris76/theseus"
    squash, head = "5" * 40, "6" * 40
    app = {"login": "theseus-review[bot]", "type": "Bot"}
    success = {
        "id": 1,
        "context": "review-gate",
        "state": "success",
        "creator": app,
        "description": "Pass · review-verdict: SHIP",
    }
    later = [
        {**success, "id": 1000 - number, "state": "failure", "created_at": "2026-12-03T11:00:00Z"}
        for number in range(100)
    ]
    base = f"/repos/{repo}"
    fake = _FakeGitHub(
        {
            f"{base}/commits/{squash}/pulls?per_page=100": [
                {
                    "merged_at": "2026-12-03T10:00:00Z",
                    "merge_commit_sha": squash,
                    "head": {"sha": head},
                    "base": {"ref": "main", "repo": {"default_branch": "main"}},
                }
            ],
            f"{base}/git/commits/{squash}": {"tree": {"sha": "a" * 40}},
            f"{base}/git/commits/{head}": {"tree": {"sha": "a" * 40}},
            f"{base}/commits/{head}/statuses?per_page=100&page=1": later,
            f"{base}/commits/{head}/statuses?per_page=100&page=2": [{**success, "created_at": "2026-12-03T09:00:00Z"}],
        }
    )
    monkeypatch.setattr(review_check.transient_reads, "open_read", fake)
    assert review_check._token_gate_proof("tok")(repo, squash, "theseus-review") is True
    assert fake.urls[-1].endswith("page=2")
