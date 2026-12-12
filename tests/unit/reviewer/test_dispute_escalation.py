from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer import adjudication, cli, protocol, report, status_text
from theseus_reviewer.policy import Policy
from theseus_reviewer.retry import State

from .test_attempts import _v
from .test_cli_plan import (
    CHECKER,
    DEFECT,
    HEAD,
    SOUNDNESS,
    TWO_FILE_DIFF,
    TWO_FILES,
    FakeGitHub,
    _acked_thread,
    _decided_head,
    _disputed_thread,
    _plan,
    _pull,
    _record,
    _review,
    _sweep,
    _thread_fake,
    _verdict_run,
)
from .test_rounds import _decided, _final, _forced, _plan_same_head, _prior, _protocol_plan, _with_priors

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.usefixtures("consumer_cwd")]

COMMENT_EVENT = {"action": "created", "issue": {"number": 7, "pull_request": {}}, "comment": {"body": "/review"}}
RULING = "Review adjudication: WITHDRAW D1 - the helper keeps the row, see pkg/kept.py:12"
REVIEWED_AT = "2026-10-08T10:00:00Z"
AFTER_REVIEW = "2026-10-09T10:00:00Z"


def _exhausted() -> State:
    now = datetime.now(UTC)
    return State(7, HEAD, "failure", now, tuple(now - timedelta(minutes=minute) for minute in range(1, 12)))


def _plan_with(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake: FakeGitHub, event: dict[str, Any]
) -> tuple[int, dict[str, str], dict[str, Any]]:
    return _plan(monkeypatch, tmp_path, fake, event_name="issue_comment", event=event)


def _comment_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake: FakeGitHub
) -> tuple[dict[str, str], dict[str, Any]]:
    _, values, plan = _plan_with(monkeypatch, tmp_path, fake, COMMENT_EVENT)
    return values, plan


def test_a_dispute_round_runs_although_the_manual_budget_is_used(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _thread_fake(_decided_head(), [_disputed_thread()])
    fake.state = _exhausted()
    values, plan = _comment_plan(monkeypatch, tmp_path, fake)
    assert values["decision"] == "review" and values["post"] == "true"
    assert plan["protocol"]["forced"] is True
    assert plan["manual"] is False
    assert "exempt from the retry budget" in plan["decision_reason"]


def test_a_rerun_without_a_dispute_runs_no_reviewer_even_with_the_budget_used(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _thread_fake(_decided_head(), [_acked_thread()])
    fake.state = _exhausted()
    values, plan = _comment_plan(monkeypatch, tmp_path, fake)
    assert values["decision"] == "carry"
    assert plan["chain"] == []


def test_an_untrusted_dispute_reply_gets_no_exemption(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = _thread_fake(_decided_head(), [_disputed_thread(association="NONE")])
    fake.state = _exhausted()
    values, plan = _comment_plan(monkeypatch, tmp_path, fake)
    assert values["decision"] == "carry"
    assert plan["chain"] == [] and plan["manual"] is True


def _forced_review(number: int) -> dict[str, Any]:
    record = _record(
        TWO_FILE_DIFF,
        "SHIP_WITH_FIXES",
        head_sha=HEAD,
        open_defects=[DEFECT],
        next_id=2,
        kind="follow-up",
        forced=True,
        round=number,
    )
    return _review(record, id=number, submitted_at=f"2026-10-08T1{number}:00:00Z")


def test_a_third_dispute_round_on_one_patch_is_refused_even_with_budget_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeGitHub(_pull(), TWO_FILES, threads=[_disputed_thread()], diff=TWO_FILE_DIFF)
    first = _review(_record(TWO_FILE_DIFF, "SHIP_WITH_FIXES", head_sha=HEAD, open_defects=[DEFECT], next_id=2))
    fake.reviews = [first, _forced_review(2), _forced_review(3)]
    values, plan = _comment_plan(monkeypatch, tmp_path, fake)
    assert values["decision"] == "skip" and values["post"] == "false"
    assert "already had 2 dispute re-reviews" in plan["decision_reason"]


def test_the_dispute_limit_names_the_adjudication_grammar_for_an_escalated_finding() -> None:
    last = {**_forced(HEAD, 3), "open_defects": _decided(HEAD)["open_defects"], "escalated": ["D1"]}
    history = protocol.History([_decided(HEAD), _forced(HEAD, 2), last])
    refused = _plan_same_head(history, force=True)
    assert refused.kind == protocol.SKIP
    assert "D1 escalated to the owner" in refused.reason and adjudication.GRAMMAR in refused.reason


def test_a_maintained_finding_stops_counting_as_a_live_dispute() -> None:
    latest = {**_decided(HEAD), "adjudicated": [{"id": "D1", "action": "MAINTAIN"}]}
    disputes = [{"id": "D1", "cycle": 1}]
    assert protocol.live_disputes(disputes, _decided(HEAD)) == disputes
    assert protocol.live_disputes(disputes, latest) == []


REBUTTAL = "Dispute: pkg/kept.py:12 keeps the row, so the defect is wrong."


def _dispute_of(defect_id: str) -> dict[str, Any]:
    return {
        "id": defect_id,
        "cycle": 1,
        "path": "pkg/a.py",
        "title": "t",
        "replies": [{"author": "joe", "body": REBUTTAL}],
        "claim_hashes": [protocol.claim_hash(protocol.canonical_claim(REBUTTAL))],
    }


def _disposition(defect_id: str, disputed: bool) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": defect_id, "status": "not_fixed", "evidence": f"{defect_id} evidence"}
    if disputed:
        entry.update(claim=REBUTTAL, concedes=False)
    return entry


def _escalation_final(policy: Policy, tmp_path: Path, maintained: dict[str, int]) -> report.Final:
    plan = _protocol_plan(
        policy,
        kind="follow-up",
        round=3,
        forced=True,
        prior=[_prior("D1"), _prior("D2")],
        changed=[CHECKER],
        maintained=maintained,
        next_id=3,
    )
    plan["findings_delivery"] = "review"
    plan["disputes"] = [_dispute_of("D1")]
    verdict = {**_v("s"), "prior_defects": [_disposition("D1", True), _disposition("D2", False)]}
    return _final(policy, tmp_path, plan, verdict)


def test_a_finding_disputed_and_maintained_twice_on_one_patch_is_escalated(policy: Policy, tmp_path: Path) -> None:
    final = _escalation_final(policy, tmp_path, {"D1": 1, "D2": 1})
    record = protocol.decode_marker(final.review["body"])
    assert record["escalated"] == ["D1"]
    assert record["disputed"] == ["D1"]
    assert final.description == "SHIP WITH FIXES · 2 to fix · escalated D1 · owner ruling needed"
    assert "adjudication: WITHDRAW|MAINTAIN D<n> - <reason>" in final.review["body"]


def test_a_finding_that_was_never_disputed_is_not_escalated(policy: Policy, tmp_path: Path) -> None:
    final = _escalation_final(policy, tmp_path, {"D1": 1, "D2": 1})
    assert "D2" not in protocol.decode_marker(final.review["body"])["escalated"]


def test_only_disputed_rounds_count_toward_escalation() -> None:
    open_defects = [{"id": "D1"}, {"id": "D2"}]
    base = {"patch_digest": "d", "kind": "follow-up", "forced": True, "open_defects": open_defects}
    records = [{**base, "disputed": ["D1"]}, {**base}]
    assert protocol.maintained_counts(records, "d") == {"D1": 1}


def test_a_finding_maintained_once_is_not_escalated(policy: Policy, tmp_path: Path) -> None:
    plan = _protocol_plan(
        policy,
        kind="follow-up",
        round=2,
        forced=True,
        prior=[_prior("D1")],
        changed=[CHECKER],
        maintained={},
        next_id=2,
    )
    plan["findings_delivery"] = "review"
    final = _final(policy, tmp_path, plan, _with_priors(_v("s"), D1="not_fixed"))
    assert "escalated" not in protocol.decode_marker(final.review["body"])
    assert "escalated" not in final.description


class _CommentFake(FakeGitHub):
    comment: dict[str, Any]

    def _json(self, path: str) -> dict[str, Any]:
        if "/issues/comments/" in path:
            return self.comment
        return super()._json(path)


def _owner_comment(body: str = RULING, **over: Any) -> dict[str, Any]:
    return {
        "id": 55,
        "user": {"login": "joeharris76", "type": "User"},
        "created_at": AFTER_REVIEW,
        "updated_at": AFTER_REVIEW,
        "body": body,
        **over,
    }


def _escalated_head(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "head_sha": HEAD,
        "open_defects": [DEFECT],
        "next_id": 2,
        "escalated": ["D1"],
        "kind": "follow-up",
        "forced": True,
        "round": 3,
        **over,
    }
    return _record(TWO_FILE_DIFF, "SHIP_WITH_FIXES", **fields)


def _adjudication_plan(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    comment: dict[str, Any],
    record: dict[str, Any] | None = None,
    state: State | None = None,
    earlier: tuple[dict[str, Any], ...] = (),
    pull: dict[str, Any] | None = None,
    diff: str = TWO_FILE_DIFF,
    files: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, str], dict[str, Any], _CommentFake]:
    fake = _CommentFake(pull or _pull(), TWO_FILES if files is None else files, state, threads=[], diff=diff)
    fake.reviews = [
        *(
            _review(item, id=index + 1, submitted_at=f"2026-10-0{index + 1}T10:00:00Z")
            for index, item in enumerate(earlier)
        ),
        _review(record or _escalated_head(), id=len(earlier) + 1, submitted_at=REVIEWED_AT),
    ]
    fake.comment = comment
    event = {
        "action": "created",
        "issue": {"number": 7, "pull_request": {}},
        "comment": {"id": 55, "body": comment["body"]},
    }
    _, values, plan = _plan_with(monkeypatch, tmp_path, fake, event)
    return values, plan, fake


def test_an_owner_adjudication_is_redecided_without_a_reviewer_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    values, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(), state=_exhausted())
    assert values["decision"] == "carry" and values["post"] == "true"
    assert plan["adjudication"] == {
        "action": "WITHDRAW",
        "id": "D1",
        "reason": "the helper keeps the row, see pkg/kept.py:12",
    }
    assert plan["chain"] == [] and plan["manual"] is False


@pytest.mark.parametrize(
    "change", [{"base_ref": "another-base"}, {"patch_digest": "e" * 32}, {"reviewed_base_sha": "e" * 40}]
)
def test_an_owner_ruling_cannot_be_applied_to_a_different_comparison(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: dict
) -> None:
    _, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(), record=_escalated_head(**change))
    assert plan["decision"] == "hold" and "adjudication" not in plan


def _finalized(plan: dict[str, Any]) -> tuple[report.Final, dict[str, Any]]:
    final = report.adjudicated({**plan, "findings_delivery": "review"})
    assert final.review is not None
    record = protocol.decode_marker(final.review["body"])
    assert record is not None
    return final, record


def test_publish_guard_skips_a_ruling_when_the_target_moves(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _, plan, fake = _adjudication_plan(monkeypatch, tmp_path, _owner_comment())
    fake.pull["base"] = {"ref": plan["base_ref"], "sha": "f" * 40}
    assert cli.guard_decision(plan) == (0, True)


def test_a_withdrawal_stops_the_finding_blocking(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment())
    final, record = _finalized(plan)
    assert final.state == "success"
    assert record["decision"] == "SHIP" and record["open_defects"] == []
    assert record["adjudicated"] == [{"id": "D1", "action": "WITHDRAW"}]
    assert "escalated" not in record and record["carried"] is True
    assert final.description == status_text.SEP.join(
        (status_text.SHIP_LABEL, status_text.ruling_tail("WITHDRAW", "D1"))
    )
    assert final.review["body"].startswith("### ✅ SHIP · owner ruling: WITHDRAW D1")


def test_maintaining_a_finding_closes_its_dispute_and_keeps_it_blocking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    body = "Review adjudication: MAINTAIN D1 - the row is still dropped"
    _, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(body))
    final, record = _finalized(plan)
    assert final.state == "failure"
    assert record["decision"] == "SHIP_WITH_FIXES" and [item["id"] for item in record["open_defects"]] == ["D1"]
    assert record["adjudicated"] == [{"id": "D1", "action": "MAINTAIN"}]
    assert "escalated" not in record
    assert protocol.live_disputes([{"id": "D1", "cycle": 1}], record) == []


@pytest.mark.parametrize(
    ("comment", "why"),
    [
        (_owner_comment(updated_at="2026-10-09T11:00:00Z"), "edited"),
        (_owner_comment(created_at="2026-10-08T09:00:00Z", updated_at="2026-10-08T09:00:00Z"), "late"),
        (_owner_comment(user={"login": "someone", "type": "User"}), "not an attester"),
        (_owner_comment(user={"login": "joeharris76", "type": "Bot"}), "bot account"),
        (_owner_comment("Review adjudication: WITHDRAW D1"), "no reason"),
        (_owner_comment("Review adjudication: DISMISS D1 - nope"), "unknown action"),
        (_owner_comment("Review adjudication: WITHDRAW D9 - not open"), "finding not open"),
    ],
)
def test_an_invalid_adjudication_is_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, comment: dict[str, Any], why: str
) -> None:
    values, plan, _ = _adjudication_plan(monkeypatch, tmp_path, comment)
    assert values["decision"] == "skip" and values["post"] == "false", why
    assert plan["protocol"] is None


def test_an_adjudication_for_another_head_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    values, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(), _escalated_head(head_sha="c" * 40))
    assert values["decision"] == "skip"
    assert "not for the current head" in plan["decision_reason"]


def test_a_maintain_on_an_unescalated_finding_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plain = _record(TWO_FILE_DIFF, "SHIP_WITH_FIXES", head_sha=HEAD, open_defects=[DEFECT], next_id=2)
    maintain = _owner_comment("Review adjudication: MAINTAIN D1 - the row is still dropped")
    values, plan, _ = _adjudication_plan(monkeypatch, tmp_path, maintain, plain)
    assert values["decision"] == "skip" and "not escalated" in plan["decision_reason"]


def test_a_malformed_adjudication_comment_never_plans_a_review(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    values, _, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment("Review adjudication:please rerun"))
    assert values["decision"] == "skip" and values["post"] == "false"


CLAIMED = {**DEFECT, "severity": "Medium", "title": "(claimed High) Drops a row"}


def _claimed_head(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "head_sha": HEAD,
        "open_defects": [CLAIMED],
        "next_id": 2,
        "forced": True,
        **over,
    }
    return _record(TWO_FILE_DIFF, "SHIP_WITH_FIXES", **fields)


def test_an_owner_withdrawal_clears_a_claimed_prior_without_escalation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    values, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(), _claimed_head())
    assert values["decision"] == "carry" and values["post"] == "true"
    final, record = _finalized(plan)
    assert final.state == "success"
    assert record["decision"] == "SHIP" and record["open_defects"] == []
    assert record["adjudicated"] == [{"id": "D1", "action": "WITHDRAW"}]
    assert status_text.OPEN_FINDINGS_LABEL not in final.description


def test_the_same_withdrawal_from_a_non_owner_leaves_a_claimed_prior_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stranger = _owner_comment(user={"login": "someone", "type": "User"})
    values, plan, _ = _adjudication_plan(monkeypatch, tmp_path, stranger, _claimed_head())
    assert values["decision"] == "skip" and values["post"] == "false"
    assert "not from the repository owner" in plan["decision_reason"]


def test_maintaining_a_claimed_prior_keeps_it_open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    body = "Review adjudication: MAINTAIN D1 - the row is still dropped"
    _, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(body), _claimed_head())
    final, record = _finalized(plan)
    assert final.state == "failure"
    assert record["decision"] == "SHIP_WITH_FIXES" and [item["id"] for item in record["open_defects"]] == ["D1"]
    assert record["open_defects"][0]["title"].startswith(protocol.CLAIMED_TITLE_PREFIX)
    assert record["adjudicated"] == [{"id": "D1", "action": "MAINTAIN"}]


BOT = "benchbox-review[bot]"
GATE_RUN = "7" * 32
ADJUDICATED_AT = "2026-10-09T10:05:00Z"


def _gate_review(record: dict[str, Any] | None = None, **over: Any) -> dict[str, Any]:
    base = _review(record) if record is not None else {"user_type": "Bot", "state": "COMMENTED"}
    return {**base, "commit_id": HEAD, "last_edited_at": None, "includes_created_edit": False, **over}


def _gate_status(state: str, description: str, created_at: str) -> dict[str, Any]:
    return {
        "id": 1,
        "context": "review-verdict",
        "state": state,
        "description": description,
        "login": BOT,
        "user_type": "Bot",
        "created_at": created_at,
    }


def _gate_comment(comment: dict[str, Any]) -> dict[str, Any]:
    return {
        "login": comment["user"]["login"],
        "user_type": comment["user"]["type"],
        "body": comment["body"],
        "created_at": comment["created_at"],
        "updated_at": comment["updated_at"],
    }


def _gate_evaluation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reviews: list[dict[str, Any]],
    statuses: list[dict[str, Any]],
    comments: list[dict[str, Any]],
) -> tuple[int, str]:
    from conftest import CONSUMER_ALPHA
    from theseus_reviewer import gate

    pull = {"base": {"ref": "develop", "sha": "b" * 40}, "head": {"sha": HEAD}, "changed_files": len(TWO_FILES)}
    monkeypatch.setattr(gate, "checkout_sha", lambda root: pull["base"]["sha"])
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setattr(gate, "read_pull", lambda *args: (pull, "develop", HEAD))
    monkeypatch.setattr(gate, "fetch_files", lambda *args: TWO_FILES)
    monkeypatch.setattr(gate, "fetch_statuses", lambda *args: statuses)
    monkeypatch.setattr(gate, "fetch_base_change_date", lambda *args: None)
    monkeypatch.setattr(gate, "fetch_comments", lambda *args: comments)
    monkeypatch.setattr(gate, "fetch_reviews", lambda *args: reviews)
    monkeypatch.setattr(gate, "annotate_receipt", lambda *args: None)
    monkeypatch.setattr(gate, "fetch_bump_refusals", lambda *args, **kwargs: [])
    monkeypatch.setattr(gate, "fetch_promotion_refusals", lambda *args, **kwargs: (False, []))
    monkeypatch.setattr(gate, "post_status", lambda *args: pytest.fail("the evaluation pr-arm runs must not post"))
    capsys.readouterr()
    argv = ["--repo", "o/r", "--pr", "7", "--policy", ".github/review.yml", "--root", str(CONSUMER_ALPHA)]
    code = gate.process_exit(gate.main([*argv, "--head-sha", HEAD, "--no-post"]))
    return code, capsys.readouterr().out


def _claimed_prior_state() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    open_description = f"medium: {status_text.OPEN_FINDINGS_LABEL}, 1 defect(s) to fix"
    return (
        [_gate_review(_claimed_head(), id=1, login=BOT, submitted_at=REVIEWED_AT)],
        [_gate_status("failure", open_description, REVIEWED_AT)],
    )


def test_the_gate_evaluation_pr_arm_runs_passes_after_an_owner_withdraws_a_claimed_prior(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    comment = _owner_comment()
    _, plan, _ = _adjudication_plan(monkeypatch, tmp_path, comment, _claimed_head())
    final, _ = _finalized({**plan, "run_uuid": GATE_RUN})
    assert final.review is not None
    reviews, statuses = _claimed_prior_state()
    reviews.append(_gate_review(id=2, login=BOT, submitted_at=ADJUDICATED_AT, body=final.review["body"]))
    statuses.append(_gate_status(final.state, status_text.with_run_suffix(final.description, GATE_RUN), ADJUDICATED_AT))
    code, message = _gate_evaluation(monkeypatch, capsys, reviews, statuses, [_gate_comment(comment)])
    assert code == 0, message
    assert message.strip() == status_text.GATE_PASS_VERDICT


def test_the_gate_evaluation_pr_arm_runs_fails_and_names_the_claimed_prior_for_a_non_owner_withdrawal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    comment = _owner_comment(user={"login": "someone", "type": "User"})
    values, _, _ = _adjudication_plan(monkeypatch, tmp_path, comment, _claimed_head())
    assert values["decision"] == "skip" and values["post"] == "false"
    reviews, statuses = _claimed_prior_state()
    code, message = _gate_evaluation(monkeypatch, capsys, reviews, statuses, [_gate_comment(comment)])
    assert code == 3
    assert "owner adjudication ignored" in message
    assert "it is not from the repository owner" in message and "D1" in message


@pytest.mark.parametrize(
    ("body", "record", "reason"),
    [
        ("Review adjudication: WITHDRAW D9 - nothing", _claimed_head(), "D9 is not an open finding"),
        (RULING, _claimed_head(open_defects=[], next_id=1), "D1 is not an open finding"),
        (
            "Review adjudication: MAINTAIN D1 - still dropped",
            _record(TWO_FILE_DIFF, "SHIP_WITH_FIXES", head_sha=HEAD, open_defects=[DEFECT], next_id=2),
            "not escalated",
        ),
    ],
)
def test_an_adjudication_that_cannot_apply_records_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str, record: dict[str, Any], reason: str
) -> None:
    values, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(body), record)
    assert values["decision"] == "skip" and reason in plan["decision_reason"]


def test_the_adjudication_grammar_is_exact() -> None:
    assert adjudication.parse(RULING) == adjudication.Adjudication(
        "WITHDRAW", "D1", "the helper keeps the row, see pkg/kept.py:12"
    )
    assert adjudication.parse("Review adjudication: MAINTAIN D12 - still wrong\nextra line") is None
    assert adjudication.parse("review adjudication: MAINTAIN D12 - still wrong") is None
    assert adjudication.parse("Review adjudication: MAINTAIN D0 - nope") is None


def _failed_state() -> State:
    return State(7, HEAD, "failure", datetime.now(UTC) - timedelta(hours=3))


def _answerable_thread(created_at: str) -> dict[str, Any]:
    thread = _disputed_thread()
    thread["replies"][0]["created_at"] = created_at
    return thread


def test_the_sweep_redispatches_a_head_with_an_unanswered_dispute(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reply = datetime.now(UTC) - timedelta(minutes=30)
    fake = FakeGitHub(_pull(), SOUNDNESS, _failed_state(), threads=[_answerable_thread(reply.isoformat())])
    fake.runs = [_verdict_run(7, age=timedelta(hours=2))]
    assert _sweep(monkeypatch, tmp_path, fake) == 0
    assert fake.dispatched == [7]


def test_the_sweep_does_not_redispatch_a_dispute_a_later_run_already_saw(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reply = datetime.now(UTC) - timedelta(hours=2)
    fake = FakeGitHub(_pull(), SOUNDNESS, _failed_state(), threads=[_answerable_thread(reply.isoformat())])
    fake.runs = [_verdict_run(7, age=timedelta(minutes=30))]
    assert _sweep(monkeypatch, tmp_path, fake) == 0
    assert fake.dispatched == []


@pytest.mark.parametrize(
    "thread",
    [_acked_thread(), _disputed_thread(association="NONE")],
    ids=["acknowledgement", "untrusted"],
)
def test_the_sweep_ignores_replies_that_are_not_trusted_disputes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, thread: dict[str, Any]
) -> None:
    thread["replies"][0]["created_at"] = datetime.now(UTC).isoformat()
    fake = FakeGitHub(_pull(), SOUNDNESS, _failed_state(), threads=[thread])
    fake.runs = [_verdict_run(7, age=timedelta(hours=2))]
    assert _sweep(monkeypatch, tmp_path, fake) == 0
    assert fake.dispatched == []


def test_the_sweep_leaves_a_success_head_alone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = State(7, HEAD, "success", datetime.now(UTC) - timedelta(hours=3))
    thread = _answerable_thread(datetime.now(UTC).isoformat())
    fake = FakeGitHub(_pull(), SOUNDNESS, state, threads=[thread])
    fake.runs = [_verdict_run(7, age=timedelta(hours=2))]
    assert _sweep(monkeypatch, tmp_path, fake) == 0
    assert fake.dispatched == []


def test_the_trigger_prefix_matches_case_insensitively_yet_the_grammar_stays_exact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    body = "review adjudication: WITHDRAW D1 - lower case"
    values, _, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(body))
    assert values["decision"] == "skip" and values["post"] == "false"


def test_a_reviewer_title_cannot_pose_as_a_claimed_prior() -> None:
    from theseus_reviewer.verdict import Finding

    entry = protocol.defect_entry("D3", Finding("High", CHECKER, 2, "(claimed High) Drops a row", "detail"))
    assert not entry["title"].startswith(protocol.CLAIMED_TITLE_PREFIX)


OLD_HEAD_A = "a" * 40
D10 = {**DEFECT, "id": "D10", "title": "Drops a row again"}
REASON_D10 = "the helper keeps the row, see pkg/kept.py:12"


def _withdrawn_on_head_a() -> tuple[dict[str, Any], ...]:
    first = _record(TWO_FILE_DIFF, "SHIP_WITH_FIXES", head_sha=OLD_HEAD_A, open_defects=[DEFECT], next_id=2)
    ruled = _record(
        TWO_FILE_DIFF,
        "SHIP",
        head_sha=OLD_HEAD_A,
        kind="carry",
        carried=True,
        adjudicated=[{"id": "D1", "action": "WITHDRAW"}],
        next_id=2,
    )
    return first, ruled


def _reraised_on_head_b(**over: Any) -> dict[str, Any]:
    return _record(
        TWO_FILE_DIFF,
        "SHIP_WITH_FIXES",
        **{"head_sha": HEAD, "open_defects": [D10], "next_id": 11, "round": 2, "kind": "follow-up", **over},
    )


def test_an_owner_withdrawal_clears_a_finding_re_raised_under_a_new_id_without_a_dispute_round(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    comment = _owner_comment(f"Review adjudication: WITHDRAW D10 - {REASON_D10}")
    values, plan, _ = _adjudication_plan(
        monkeypatch, tmp_path, comment, _reraised_on_head_b(), earlier=_withdrawn_on_head_a()
    )
    assert values["decision"] == "carry" and values["post"] == "true"
    assert plan["chain"] == [] and plan["protocol"]["kind"] == "carry" and plan["protocol"]["forced"] is False
    final, record = _finalized(plan)
    assert final.state == "success" and record["decision"] == "SHIP" and record["open_defects"] == []
    assert record["adjudicated"] == [{"id": "D10", "action": "WITHDRAW"}]
    assert f"**Owner ruling:** WITHDRAW D10 - {REASON_D10}" in final.review["body"]
    assert final.review["body"].startswith("### ✅ SHIP · owner ruling: WITHDRAW D10")


def test_an_owner_withdrawal_of_a_finding_in_a_forced_round_needs_no_escalation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    values, plan, _ = _adjudication_plan(
        monkeypatch,
        tmp_path,
        _owner_comment(f"Review adjudication: WITHDRAW D10 - {REASON_D10}"),
        _reraised_on_head_b(forced=True, disputed=["D10"]),
        state=_exhausted(),
    )
    assert values["decision"] == "carry" and plan["adjudication"]["id"] == "D10"


def test_a_withdrawal_after_the_owner_ruled_another_head_still_needs_the_latest_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    comment = _owner_comment(f"Review adjudication: WITHDRAW D10 - {REASON_D10}")
    values, plan, _ = _adjudication_plan(
        monkeypatch, tmp_path, comment, _reraised_on_head_b(head_sha="b" * 40), earlier=_withdrawn_on_head_a()
    )
    assert values["decision"] == "skip" and "not for the current head" in plan["decision_reason"]


def test_a_withdrawal_under_a_non_blocking_decision_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    record = _record(TWO_FILE_DIFF, "DO_NOT_SHIP", head_sha=HEAD, open_defects=[D10], next_id=11)
    comment = _owner_comment(f"Review adjudication: WITHDRAW D10 - {REASON_D10}")
    values, plan, _ = _adjudication_plan(monkeypatch, tmp_path, comment, record)
    assert values["decision"] == "skip" and "not open under a blocking decision" in plan["decision_reason"]


def test_a_withdrawal_on_a_closed_pull_request_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    comment = _owner_comment(f"Review adjudication: WITHDRAW D10 - {REASON_D10}")
    values, plan, _ = _adjudication_plan(
        monkeypatch, tmp_path, comment, _reraised_on_head_b(), pull=_pull(state="closed")
    )
    assert values["decision"] == "skip" and values["post"] == "false" and "not open" in plan["decision_reason"]


@pytest.mark.parametrize(
    "comment",
    [
        _owner_comment(f"Review adjudication: WITHDRAW D10 - {REASON_D10}", user={"login": "author", "type": "User"}),
        _owner_comment(f"Review adjudication: WITHDRAW D10 - {REASON_D10}", updated_at="2026-10-09T11:00:00Z"),
    ],
)
def test_a_withdrawal_from_the_author_or_an_edited_comment_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, comment: dict[str, Any]
) -> None:
    values, plan, _ = _adjudication_plan(monkeypatch, tmp_path, comment, _reraised_on_head_b())
    assert values["decision"] == "skip" and values["post"] == "false" and plan["protocol"] is None


@pytest.mark.parametrize("bound", [False, True])
def test_withdrawing_an_unread_retired_finding_only_clears_a_proven_comparison(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bound: bool
) -> None:
    staged = {**DEFECT, "file": ".review-promotion/new/src/theseus_reviewer/cli.py"}
    held = _escalated_head(open_defects=[staged], patch_digest=protocol.UNREAD_DIGEST + HEAD)
    if bound:
        from .test_cli_plan import MERGE_BASE

        held["unread_merge_base"] = MERGE_BASE
    _, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(), held)
    final, ruled = _finalized(plan)
    assert protocol.unsettled_retired_findings([held, ruled]) == []
    assert final.state == ("success" if bound else "failure")
    if not bound:
        step = protocol.plan_round(
            protocol.History([held, ruled]),
            head_sha=HEAD,
            base_ref=held["base_ref"],
            digest="e" * 32,
            patches={},
            paths=[],
            strike_count=0,
            max_do_not_ship=3,
        )
        assert step.kind == protocol.FIRST


def test_withdrawal_on_a_lock_change_requires_fresh_promotion_proof(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lock = cli.promotion.LOCK_PATH
    diff = TWO_FILE_DIFF.replace(CHECKER, lock)
    files = [{**item, "filename": lock if item["filename"] == CHECKER else item["filename"]} for item in TWO_FILES]
    staged = {**DEFECT, "file": ".review-promotion/new/src/theseus_reviewer/cli.py"}
    held = _record(diff, "SHIP_WITH_FIXES", head_sha=HEAD, open_defects=[staged], next_id=2)
    _, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(), held, files=files, diff=diff)
    final, ruled = _finalized(plan)
    assert final.state == "failure" and ruled["needs_full_review"] and not ruled["open_defects"]


def test_a_direct_owner_withdrawal_settles_a_review_promotion_hold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staged = {**DEFECT, "file": ".review-promotion/new/src/theseus_reviewer/cli.py"}
    held = _record(TWO_FILE_DIFF, "SHIP_WITH_FIXES", head_sha=HEAD, open_defects=[staged], next_id=2)
    assert protocol.unsettled_retired_findings([held]) == ["c1-D1"]
    values, plan, _ = _adjudication_plan(monkeypatch, tmp_path, _owner_comment(), held)
    assert values["decision"] == "carry"
    _, ruled = _finalized(plan)
    assert protocol.unsettled_retired_findings([held, ruled]) == []
