from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from conftest import ALPHA_POLICY
from theseus_reviewer import cli, coverage, protocol, report
from theseus_reviewer._vendor import yaml
from theseus_reviewer.classifier import ChangedFile
from theseus_reviewer.matchers import load_matchers
from theseus_reviewer.policy import Policy, PromotionRules, parse_policy

from .conftest import POLICY_PATH
from .test_attempt_loop import _git
from .test_attempts import _classification

pytestmark = [pytest.mark.unit, pytest.mark.fast]

LOCK = ".github/theseus-lock.json"
CODE = "benchbox/core/equivalence/checker.py"
FIRST_HEAD = "a" * 40
SECOND_HEAD = "c" * 40
OLD = ("100644", "1" * 40)
NEW = ("100644", "2" * 40)
LEGACY_PROMOTION = {
    "v": 1,
    "head_sha": FIRST_HEAD,
    "old_source_sha256": "1" * 64,
    "new_source_sha256": "2" * 64,
    "old_artifact_sha256": "3" * 64,
    "new_artifact_sha256": "4" * 64,
    "delta_sha256": "5" * 64,
    "lock_sha256": "6" * 64,
    "bootstrap": False,
}


def _diff(path: str) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"


def _plan(
    policy: Policy,
    out_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    paths: list[str],
    *,
    head: str,
    records: list[dict[str, Any]] | None = None,
    lock_record: dict[str, Any] | None = None,
    base_ref: str = "develop",
    manual: bool = False,
    event_name: str = "pull_request_target",
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("REVIEW_LOCAL_ROOT", raising=False)
    monkeypatch.setattr(cli.github, "review_threads", lambda *_args: [])
    monkeypatch.setattr(cli.github, "issue_comments", lambda *_args: [])
    monkeypatch.setattr(cli.github, "commit_statuses", lambda *_args: [])
    monkeypatch.setattr(cli.edits, "status_agrees", lambda *_args: True)
    files = [ChangedFile(path, None, 1, 1, status="modified") for path in paths]
    plan = cli._base_plan(policy, "owner/repo", 7, "1")
    plan.update({"base_sha": "b" * 40, "base_ref": base_ref, "head_sha": head})
    inputs = cli.RoundInputs(
        files=files,
        in_scope={item.path for item in files},
        full_diff="".join(_diff(path) for path in paths),
        states=[protocol.file_state(path, None, OLD, NEW) for path in paths],
        found=protocol.History(records=records or []),
        previous_strikes=0,
        pool_blocks={},
        manual=manual,
        event_name=event_name,
        base_changed_at=None,
        base_change_unreadable=False,
        lock_record=lock_record,
    )
    matchers = load_matchers(policy.consumer, POLICY_PATH.parents[1])
    assert cli.plan_decision(plan, policy, out_dir, inputs, matchers) == 0
    return plan


def _record(plan: dict[str, Any], **extra: Any) -> dict[str, Any]:
    rules = plan["protocol"]
    return {
        "v": protocol.MARKER_VERSION,
        "cycle": rules["cycle"],
        "round": rules["round"],
        "kind": protocol.FIRST,
        "decision": protocol.SHIP,
        "head_sha": plan["head_sha"],
        "base_ref": rules["base_ref"],
        "reviewer": "large",
        "tier": "large",
        "strikes_after": 0,
        "open_defects": [],
        "next_id": 1,
        "patch_digest": rules["patch_digest"],
        "patch_map": rules["patch_map"],
        "carried": False,
        "summary": "",
        "run_uuid": "9" * 32,
        "coverage": 1,
        **extra,
    }


def test_a_pull_request_that_changes_the_lock_is_planned_as_an_ordinary_one(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(policy, tmp_path / "plan", monkeypatch, [LOCK, CODE], head=FIRST_HEAD)
    assert plan["decision"] == "review" and plan["protocol"]["kind"] == protocol.FIRST
    assert "promotion" not in plan
    assert plan["evidence_files"] == [LOCK, CODE]
    assert {item["path"] for item in plan["reviewed_files"]} == {LOCK, CODE}
    assert plan["changed_paths"] == [LOCK, CODE]
    assert not (tmp_path / "plan" / "promotion").exists()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _git(workspace, "init", "--quiet")
    brief = cli._assemble_prompt(plan, tmp_path / "plan", _classification("large"), workspace)
    assert "promotion" not in brief.lower() and ".review-promotion" not in brief and "upstream" not in brief.lower()
    assert not (workspace / ".review-promotion").exists()


def test_a_later_head_with_the_same_patch_carries_the_verdict_of_a_lock_change(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _plan(policy, tmp_path / "first", monkeypatch, [LOCK, CODE], head=FIRST_HEAD)
    second = _plan(policy, tmp_path / "second", monkeypatch, [LOCK, CODE], head=SECOND_HEAD, records=[_record(first)])
    assert second["decision"] == "carry" and second["protocol"]["kind"] == protocol.CARRY
    assert second["protocol"]["reason"] == f"the patch is unchanged since head {FIRST_HEAD}"


def test_a_record_that_carries_a_promotion_still_plans_and_carries_like_any_other(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _plan(policy, tmp_path / "first", monkeypatch, [LOCK, CODE], head=FIRST_HEAD)
    legacy = _record(first, promotion=LEGACY_PROMOTION)
    assert protocol.checked_record(legacy) is not None
    assert protocol.decode_marker(protocol.encode_marker(legacy))["promotion"] == LEGACY_PROMOTION
    second = _plan(policy, tmp_path / "second", monkeypatch, [LOCK, CODE], head=SECOND_HEAD, records=[legacy])
    assert second["decision"] == "carry" and second["protocol"]["kind"] == protocol.CARRY
    changed = _plan(policy, tmp_path / "third", monkeypatch, [CODE], head=SECOND_HEAD, records=[legacy])
    assert changed["protocol"]["kind"] in (protocol.FOLLOW_UP, protocol.FIRST)
    assert "promotion" not in changed


def test_a_malformed_legacy_promotion_record_is_still_rejected(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _plan(policy, tmp_path / "first", monkeypatch, [CODE], head=FIRST_HEAD)
    assert protocol.checked_record(_record(first, promotion={**LEGACY_PROMOTION, "delta_sha256": "short"})) is None


def test_a_policy_with_the_whole_promotion_section_still_parses() -> None:
    raw = yaml.safe_load(ALPHA_POLICY.read_text(encoding="utf-8"))
    raw["promotion"] = {
        "package": "theseus-reviewer",
        "repository": "joeharris76/theseus",
        "bootstrap_baseline_commit": "c" * 40,
        "bootstrap_path_map": {"src/theseus_reviewer": "src/theseus_reviewer"},
        "bootstrap_reviewers": ["joeharris76"],
        "allowed_artifact_hosts": ["github.com", "files.pythonhosted.org"],
        "dependencies": {"pyyaml==6.0.3": "4" * 64},
    }
    rules = parse_policy(raw).promotion
    assert rules == PromotionRules(
        package="theseus-reviewer",
        repository="joeharris76/theseus",
        bootstrap_baseline_commit="c" * 40,
        bootstrap_path_map={"src/theseus_reviewer": "src/theseus_reviewer"},
        bootstrap_reviewers=("joeharris76",),
        allowed_artifact_hosts=("github.com", "files.pythonhosted.org"),
        dependencies={"pyyaml==6.0.3": "4" * 64},
    )


TWO_HUNK_DIFF = (
    f"diff --git a/{LOCK} b/{LOCK}\n--- a/{LOCK}\n+++ b/{LOCK}\n"
    "@@ -1,3 +1,3 @@\n a\n-b\n+c\n d\n"
    "@@ -40,3 +40,3 @@\n e\n-f\n+g\n h\n"
)


def _staged(tmp_path: Path) -> dict[str, Any]:
    from theseus_reviewer.diff import STAGED_DIFF_NAME

    (tmp_path / STAGED_DIFF_NAME).write_text(TWO_HUNK_DIFF, encoding="utf-8")
    return coverage.targets({"evidence_files": [LOCK]}, tmp_path)


def test_a_lock_change_review_that_leaves_a_hunk_unread_is_refused(tmp_path: Path) -> None:
    from theseus_reviewer.diff import STAGED_DIFF_NAME, hunk_index

    found = _staged(tmp_path)
    first, second = hunk_index(TWO_HUNK_DIFF)[LOCK]
    one = {STAGED_DIFF_NAME: ((first.block_start, first.block_end),)}
    both = {STAGED_DIFF_NAME: ((first.block_start, second.block_end),)}
    partial = coverage.evaluate(found, [LOCK], one, tmp_path)
    assert not partial.complete and partial.covered == 1 and partial.total == 2
    assert [item.path for item in partial.uncovered] == [LOCK]
    assert coverage.evaluate(found, [LOCK], both, tmp_path).complete
    assert not coverage.evaluate(found, [LOCK], {}, tmp_path).complete


def _evidence(head: str) -> dict[str, Any]:
    return {**LEGACY_PROMOTION, "head_sha": head}


def test_a_verified_lock_change_records_its_evidence_without_showing_upstream_to_the_reviewer(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(
        policy, tmp_path / "plan", monkeypatch, [LOCK, CODE], head=FIRST_HEAD, lock_record=_evidence(FIRST_HEAD)
    )
    assert plan["promotion"] == _evidence(FIRST_HEAD)
    assert plan["evidence_files"] == [LOCK, CODE] and not (tmp_path / "plan" / "promotion").exists()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _git(workspace, "init", "--quiet")
    brief = cli._assemble_prompt(plan, tmp_path / "plan", _classification("large"), workspace)
    assert "promotion" not in brief.lower() and ".review-promotion" not in brief and "upstream" not in brief.lower()


def test_a_carried_lock_change_records_evidence_verified_for_the_new_head(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _plan(
        policy, tmp_path / "first", monkeypatch, [LOCK, CODE], head=FIRST_HEAD, lock_record=_evidence(FIRST_HEAD)
    )
    previous = _record(first, promotion=_evidence(FIRST_HEAD))
    second = _plan(
        policy,
        tmp_path / "second",
        monkeypatch,
        [LOCK, CODE],
        head=SECOND_HEAD,
        records=[previous],
        lock_record=_evidence(SECOND_HEAD),
    )
    assert second["decision"] == "carry"
    body = report.carried(second).body
    assert protocol.decode_marker(body)["promotion"] == _evidence(SECOND_HEAD)


STAGED = ".review-promotion/new/src/theseus_reviewer/gate.py"


def _defect(file: str = STAGED, defect_id: str = "D1") -> dict[str, Any]:
    return {"id": defect_id, "severity": "High", "file": file, "line": 12, "end_line": None, "title": "Unchecked"}


def _history(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *extra: dict[str, Any], file: str = STAGED
):
    first = _plan(policy, tmp_path / "first", monkeypatch, [LOCK, CODE], head=FIRST_HEAD)
    open_record = _record(
        first, decision=protocol.SHIP_WITH_FIXES, open_defects=[_defect(file)], next_id=2, strikes_after=0
    )
    return first, [open_record, *[_record(first, **item) for item in extra]]


def _held(plan: dict[str, Any]) -> bool:
    return (
        plan["decision"] == "hold"
        and "c1-D1" in plan["decision_reason"]
        and "WITHDRAW clears any open finding" in plan["decision_reason"]
        and "SHIP WITH FIXES" in plan["decision_reason"]
        and "restore that head" in plan["decision_reason"]
        and "latest review record" in plan["decision_reason"]
        and "close this pull request" in plan["decision_reason"]
    )


DO_NOT_SHIP_ROUND = {
    "decision": protocol.DO_NOT_SHIP,
    "kind": protocol.FOLLOW_UP,
    "round": 2,
    "open_defects": [],
    "strikes_after": 1,
    "summary": "rework",
    "head_sha": "d" * 40,
}


def test_a_do_not_ship_round_does_not_drop_a_retired_upstream_finding(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, records = _history(policy, tmp_path, monkeypatch, DO_NOT_SHIP_ROUND)
    plan = _plan(policy, tmp_path / "next", monkeypatch, [CODE], head=SECOND_HEAD, records=records)
    assert _held(plan)


@pytest.mark.parametrize(
    "over",
    [
        {"base_ref": "release"},
        {"manual": True},
        {"event_name": "local"},
        {"paths": [LOCK, CODE]},
    ],
    ids=["base-change-restart", "manual-or-forced", "local-review", "same-patch"],
)
def test_every_review_round_holds_while_a_retired_upstream_finding_is_unsettled(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    _, records = _history(policy, tmp_path, monkeypatch)
    paths = over.pop("paths", [CODE])
    plan = _plan(policy, tmp_path / "next", monkeypatch, paths, head=SECOND_HEAD, records=records, **over)
    assert _held(plan)


def test_a_finding_on_an_ordinary_file_is_unaffected(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, records = _history(policy, tmp_path, monkeypatch, file=CODE)
    plan = _plan(policy, tmp_path / "next", monkeypatch, [CODE], head=SECOND_HEAD, records=records)
    assert plan["decision"] == "review" and plan["protocol"]["kind"] == protocol.FOLLOW_UP


def test_an_owner_withdrawal_settles_a_retired_upstream_finding(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ruling = {"decision": protocol.SHIP, "kind": protocol.CARRY, "open_defects": [], "carried": True}
    withdrawn = {**ruling, "adjudicated": [{"id": "D1", "action": "WITHDRAW"}]}
    _, records = _history(policy, tmp_path, monkeypatch, withdrawn)
    plan = _plan(policy, tmp_path / "next", monkeypatch, [CODE], head=SECOND_HEAD, records=records)
    assert plan["decision"] != "hold"
    maintained = {**ruling, "adjudicated": [{"id": "D1", "action": "MAINTAIN"}]}
    _, records = _history(policy, tmp_path / "m", monkeypatch, maintained)
    assert _held(_plan(policy, tmp_path / "m" / "next", monkeypatch, [CODE], head=SECOND_HEAD, records=records))


def test_a_withdrawal_in_one_cycle_does_not_settle_the_same_id_in_another() -> None:
    def record(cycle: int, **over: Any) -> dict[str, Any]:
        return {"cycle": cycle, "open_defects": [], **over}

    records = [
        record(1, open_defects=[_defect()]),
        record(1, adjudicated=[{"id": "D1", "action": "WITHDRAW"}]),
        record(2, open_defects=[_defect()]),
        record(2, open_defects=[_defect(CODE, "D2")]),
    ]
    assert protocol.unsettled_retired_findings(records) == ["c2-D1"]
    assert protocol.unsettled_retired_findings(records[:2]) == []
    assert protocol.unsettled_retired_findings([record(1, open_defects=[_defect(".review-promotion")])]) == ["c1-D1"]
    assert protocol.unsettled_retired_findings([]) == []


def test_a_finding_later_marked_fixed_by_a_blind_round_still_holds(
    policy: Policy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = {"decision": protocol.SHIP, "kind": protocol.FOLLOW_UP, "round": 2, "open_defects": []}
    _, records = _history(policy, tmp_path, monkeypatch, fixed)
    assert _held(_plan(policy, tmp_path / "next", monkeypatch, [CODE], head=SECOND_HEAD, records=records))
