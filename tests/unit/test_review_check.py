from __future__ import annotations

import inspect
from typing import Any

import pytest

from conftest import CONSUMER_ALPHA, CONSUMER_BETA
from theseus_reviewer import gate, review_check, status_text, verdict

pytestmark = [pytest.mark.unit, pytest.mark.fast]

POLICY_REL = ".github/review.yml"
CONFIG = gate.load_gate_config(POLICY_REL, CONSUMER_ALPHA)
BINDING = CONFIG.binding
POLICY_ARGS = ["--policy", POLICY_REL, "--root", str(CONSUMER_ALPHA)]
HEAD = "a" * 40
OLDER = "b" * 40
HEAD_DATE = "2026-10-01T12:00:00Z"
BEFORE_HEAD = "2026-10-01T11:00:00Z"
AFTER_HEAD = "2026-10-01T13:00:00Z"
SOUNDNESS_FILES = ["benchbox/core/equivalence/checker.py", "README.md"]
OTHER_FILES = ["docs/index.md", "notes.md"]
CONNECTOR = "chatgpt-codex-connector[bot]"
RETARGETED = "2026-10-01T14:00:00Z"
AFTER_RETARGET = "2026-10-01T15:00:00Z"
REVIEW = "benchbox-review[bot]"
LATER = "2026-10-01T14:00:00Z"
LATEST = "2026-10-01T15:00:00Z"
TEST_RUN_UUID = "1" * 32


def _marked_body(run_uuid: str | None = TEST_RUN_UUID, state: str = "success") -> str:
    from theseus_reviewer import protocol

    record = {
        "v": protocol.MARKER_VERSION,
        "cycle": 1,
        "round": 1,
        "kind": protocol.FIRST,
        "decision": protocol.SHIP,
        "head_sha": HEAD,
        "base_ref": "develop",
        "reviewer": "large",
        "tier": "large",
        "strikes_after": 0,
        "open_defects": [],
        "next_id": 1,
        "patch_digest": "d" * 32,
        "carried": False,
        "summary": "",
    }
    if run_uuid is not None:
        record["run_uuid"] = run_uuid
    return f"### review-verdict: {state} for `{HEAD}`\n\nDecision: **SHIP**.\n\n{protocol.encode_marker(record)}"


def _verdict(state: str = "success", created_at: str = AFTER_HEAD, **over: Any) -> dict[str, Any]:
    description = f"large: {state} [run {TEST_RUN_UUID}]" if state == "success" else f"large: {state}"
    status = {
        "id": 1,
        "context": "review-verdict",
        "state": state,
        "description": description,
        "login": REVIEW,
        "user_type": "Bot",
        "created_at": created_at,
    }
    return {**status, **over}


def _unbound_status(state: str = "success", created_at: str = AFTER_HEAD, **over: Any) -> dict[str, Any]:
    return _verdict(state=state, created_at=created_at, description=f"large: {state}", **over)


def _receipt_review(**over: Any) -> dict[str, Any]:
    review = {
        "login": REVIEW,
        "user_type": "Bot",
        "commit_id": HEAD,
        "state": "COMMENTED",
        "submitted_at": HEAD_DATE,
        "body": _marked_body(),
        "last_edited_at": None,
        "includes_created_edit": False,
    }
    return {**review, **over}


def _unmarked_receipt(**over: Any) -> dict[str, Any]:
    return _receipt_review(body=f"### review-verdict: success for `{HEAD}`\n\nDetails.", **over)


def _alpha_matcher(listed_files: int, changed_files: int) -> Any:
    classifier = CONFIG.policy.classifier
    return review_check.path_matcher(
        listed_files, changed_files, CONFIG.matchers, classifier.exempt_paths, classifier.gate_paths
    )


def _run_review(**kwargs: Any) -> tuple[int, str]:
    return review_check.decide(
        HEAD,
        kwargs.pop("files", SOUNDNESS_FILES),
        kwargs.pop("statuses", [_verdict()]),
        kwargs.pop("paths", _alpha_matcher(2, 2)),
        kwargs.pop("base_date", None),
        kwargs.pop("comments", []),
        binding=BINDING,
        reviews=kwargs.pop("reviews", [_receipt_review()]),
        **kwargs,
    )


def _decide(**kwargs: Any) -> tuple[int, str]:
    return _run_review(**{"statuses": [], **kwargs})


def test_exempt_only_change_skips() -> None:
    assert _decide(files=OTHER_FILES) == (0, status_text.GATE_PASS_EXEMPT)


def test_machine_read_doc_needs_review() -> None:
    assert _decide(files=["README.md"])[0] == review_check.OUTSTANDING


def test_code_outside_the_soundness_list_needs_review() -> None:
    assert _decide(files=["benchbox/utils/row_compare.py"])[0] == review_check.OUTSTANDING


def test_gate_template_matching_the_markdown_exemption_needs_review() -> None:
    assert _decide(files=["_project/scripts/reviewers/templates/gate.md"])[0] == review_check.OUTSTANDING


def test_soundness_manifest_beats_the_markdown_exemption() -> None:
    assert _decide(files=[".github/PULL_REQUEST_TEMPLATE.md"])[0] == review_check.OUTSTANDING


def test_exempt_docs_are_skipped() -> None:
    assert _decide(files=["docs/foo.md"]) == (0, status_text.GATE_PASS_EXEMPT)


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ({"statuses": [_verdict()], "reviews": []}, status_text.GATE_UNMATCHED_SUCCESS),
        (
            {"statuses": [_verdict()], "reviews": [_receipt_review(last_edited_at=HEAD_DATE)]},
            status_text.GATE_UNMATCHED_SUCCESS,
        ),
        (
            {"statuses": [_verdict(description="only exempt paths changed")], "reviews": []},
            status_text.GATE_EXEMPT_STALE,
        ),
    ],
)
def test_a_success_status_without_a_bound_unedited_receipt_names_the_recovery_not_a_verdict_run(
    scenario: dict[str, Any], expected: str
) -> None:
    status, message = _run_review(**scenario)
    assert status == review_check.WAITING
    assert message == expected
    assert "push a new head" in message
    assert "owner stand-in" in message
    assert "run the verdict" not in message


def test_an_exempt_success_verdict_never_satisfies_a_gate_that_requires_a_review() -> None:
    exempt = _verdict("success", description=review_check.EXEMPT_SUCCESS_DESCRIPTION)
    status, message = _run_review(statuses=[exempt])
    assert status == 1
    assert message == status_text.GATE_EXEMPT_STALE
    assert _run_review(statuses=[exempt], files=OTHER_FILES)[0] == 0


def test_a_truncated_file_list_does_not_block_a_reviewed_success_verdict() -> None:
    assert _run_review(statuses=[_verdict("success")])[0] == 0


def test_the_apps_success_verdict_on_the_head_passes() -> None:
    assert _run_review() == (0, status_text.GATE_PASS_VERDICT)


def test_no_verdict_waits_and_names_the_standin_marker() -> None:
    assert _decide() == (
        review_check.OUTSTANDING,
        status_text.gate_waiting(HEAD),
    )


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([_verdict("failure")], status_text.GATE_DO_NOT_SHIP),
        ([_verdict("pending")], status_text.GATE_NOT_REVIEWED),
        ([_verdict("success", created_at=BEFORE_HEAD), _verdict("failure")], status_text.GATE_DO_NOT_SHIP),
        (
            [_verdict("failure", created_at=BEFORE_HEAD), _verdict("success"), _verdict("pending", created_at=LATEST)],
            status_text.GATE_NOT_REVIEWED,
        ),
    ],
    ids=["failure", "pending", "latest-failure", "latest-pending"],
)
def test_the_latest_review_verdict_must_be_success(statuses: list[dict[str, Any]], expected: str) -> None:
    status, message = _run_review(statuses=statuses)
    assert status == 1
    assert message == expected


def test_latest_review_success_wins() -> None:
    statuses = [_verdict("failure", created_at=BEFORE_HEAD), _verdict("success")]
    assert _run_review(statuses=statuses)[0] == 0


def test_the_latest_verdict_is_chosen_by_time_not_by_listing_order() -> None:
    assert _run_review(statuses=[_verdict("success"), _verdict("failure", created_at=BEFORE_HEAD)])[0] == 0
    assert _run_review(statuses=[_verdict("failure"), _verdict("success", created_at=BEFORE_HEAD)])[0] == 1


def test_verdicts_posted_in_the_same_second_are_ordered_by_id() -> None:
    first = _verdict("failure", id=7)
    second = _verdict("success", id=8)
    assert _run_review(statuses=[second, first])[0] == 0
    assert _run_review(statuses=[_verdict("success", id=7), _verdict("failure", id=8)])[0] == 1


@pytest.mark.parametrize(
    "status",
    [
        _verdict(context="review-shadow"),
        _verdict(context="review-gate"),
        _verdict(context="ci/review-verdict"),
        _verdict(login="benchbox-review", user_type="User"),
        _verdict(user_type=None),
        _verdict(login=CONNECTOR, user_type="Bot"),
        _verdict(login="joeharris76", user_type="User"),
        _verdict(login=None, user_type=None),
        _verdict(created_at=None),
    ],
    ids=[
        "shadow-context",
        "gate-context",
        "other-context",
        "user-account",
        "no-type",
        "connector",
        "owner",
        "no-creator",
        "no-time",
    ],
)
def test_only_the_apps_verdict_status_counts(status: dict[str, Any]) -> None:
    assert _run_review(statuses=[status])[0] == review_check.OUTSTANDING


def test_a_forged_success_does_not_hide_the_apps_failure() -> None:
    forged = _verdict("success", created_at=LATEST, login="joeharris76", user_type="User")
    status, message = _run_review(statuses=[_verdict("failure"), forged])
    assert status == 1 and message == status_text.GATE_DO_NOT_SHIP


def test_decide_takes_no_review_thread_state() -> None:
    assert "threads" not in inspect.signature(review_check.decide).parameters
    assert not hasattr(review_check, "fetch_threads")
    assert _run_review() == (0, status_text.GATE_PASS_VERDICT)


def test_rename_with_a_non_exempt_side_needs_review() -> None:
    files = review_check.changed_paths(
        [{"filename": "docs/moved.py", "previous_filename": "benchbox/core/equivalence/checker.py"}]
    )
    assert files == ["docs/moved.py", "benchbox/core/equivalence/checker.py"]
    assert _decide(files=files)[0] == review_check.OUTSTANDING


def test_rename_within_exempt_paths_skips() -> None:
    files = review_check.changed_paths([{"filename": "docs/new.md", "previous_filename": "docs/old.md"}])
    assert _decide(files=files) == (0, status_text.GATE_PASS_EXEMPT)


def test_changed_paths_without_a_rename_keeps_only_the_filename() -> None:
    assert review_check.changed_paths([{"filename": "README.md"}]) == ["README.md"]


def test_truncated_file_list_needs_review() -> None:
    matcher = review_check.path_matcher(3000, 3001, CONFIG.matchers)
    assert matcher(OTHER_FILES) is True
    assert _decide(files=OTHER_FILES, paths=matcher)[0] == review_check.OUTSTANDING


def test_complete_file_list_uses_the_exempt_paths() -> None:
    matcher = review_check.path_matcher(2, 2, CONFIG.matchers, ("docs/*", "*.md"))
    assert matcher(OTHER_FILES) is False
    assert matcher(SOUNDNESS_FILES) is True


def test_gate_paths_beat_the_exemption() -> None:
    matcher = review_check.path_matcher(1, 1, CONFIG.matchers, ("*.md",), ("gate/*",))
    assert matcher(["gate/policy.md"]) is True
    assert matcher(["docs/notes.md"]) is False


def test_verdict_before_a_retarget_waits() -> None:
    assert _run_review(base_date=RETARGETED)[0] == review_check.OUTSTANDING


def test_verdict_after_a_retarget_passes() -> None:
    assert (
        _run_review(
            statuses=[_verdict(created_at=AFTER_RETARGET)],
            reviews=[_receipt_review(submitted_at=AFTER_RETARGET)],
            base_date=RETARGETED,
        )[0]
        == 0
    )


def test_a_success_status_needs_a_receipt_on_this_pull_request() -> None:
    assert _run_review(statuses=[_verdict()], reviews=[])[0] == 1


def test_a_receipt_from_another_head_does_not_count() -> None:
    assert _run_review(statuses=[_verdict()], reviews=[_receipt_review(commit_id=OLDER)])[0] == 1


def test_a_receipt_from_another_creator_does_not_count() -> None:
    assert _run_review(statuses=[_verdict()], reviews=[_receipt_review(login="joeharris76", user_type="User")])[0] == 1


def test_an_edited_receipt_does_not_count() -> None:
    edited = _receipt_review(last_edited_at=LATER, includes_created_edit=True)
    assert _run_review(statuses=[_verdict()], reviews=[edited])[0] == 1


def test_a_created_edit_flag_on_the_receipt_does_not_count() -> None:
    flagged = _receipt_review(last_edited_at=None, includes_created_edit=True)
    assert _run_review(statuses=[_verdict()], reviews=[flagged])[0] == 1


def test_a_receipt_that_disagrees_with_the_status_does_not_count() -> None:
    disagreeing = _receipt_review(body=f"### review-verdict: failure for `{HEAD}`\n\nDetails.")
    status, message = _run_review(statuses=[_verdict()], reviews=[disagreeing])
    assert status == 1
    assert message == status_text.GATE_UNMATCHED_SUCCESS


def test_a_bound_receipt_matching_the_status_run_passes() -> None:
    run = "a" * 32
    assert _run_review(statuses=[_uuid_status(run)], reviews=[_marked_receipt(run)])[0] == 0


def test_a_receipt_from_another_run_does_not_count() -> None:
    assert _run_review(statuses=[_uuid_status("a" * 32)], reviews=[_marked_receipt("b" * 32)])[0] == 1


def test_a_status_run_without_a_marked_receipt_does_not_count() -> None:
    assert _run_review(statuses=[_uuid_status("a" * 32)], reviews=[_unmarked_receipt()])[0] == 1


def test_a_marked_receipt_with_an_unbound_status_does_not_count() -> None:
    assert _run_review(statuses=[_unbound_status()], reviews=[_marked_receipt("a" * 32)])[0] == 1


def test_an_unmarked_receipt_with_a_bound_status_does_not_count() -> None:
    assert _run_review(statuses=[_uuid_status("a" * 32)], reviews=[_unmarked_receipt()])[0] == 1


def test_an_unbound_status_with_an_unmarked_receipt_does_not_count() -> None:
    assert _run_review(statuses=[_unbound_status()], reviews=[_unmarked_receipt()])[0] == 1


def test_an_exempt_status_keeps_its_meaning_with_a_run_suffix() -> None:
    exempt = _verdict("success", description=f"{review_check.EXEMPT_SUCCESS_DESCRIPTION} [run {'a' * 32}]")
    assert _run_review(statuses=[exempt])[0] == 1


def test_a_shadow_header_receipt_does_not_count() -> None:
    shadow = _receipt_review(body=f"### review-shadow: success for `{HEAD}`\n\nDetails.")
    assert _run_review(statuses=[_verdict()], reviews=[shadow])[0] == 1


def _marked_receipt(run_uuid: str | None, **over: Any) -> dict[str, Any]:
    from theseus_reviewer import protocol

    record = {
        "v": protocol.MARKER_VERSION,
        "cycle": 1,
        "round": 1,
        "kind": protocol.FIRST,
        "decision": protocol.SHIP,
        "head_sha": HEAD,
        "base_ref": "develop",
        "reviewer": "large",
        "tier": "large",
        "strikes_after": 0,
        "open_defects": [],
        "next_id": 1,
        "patch_digest": "d" * 32,
        "carried": False,
        "summary": "",
    }
    if run_uuid is not None:
        record["run_uuid"] = run_uuid
    body = f"### review-verdict: success for `{HEAD}`\n\nDecision: **SHIP**.\n\n{protocol.encode_marker(record)}"
    return _receipt_review(body=body, **over)


def _uuid_status(run_uuid: str | None, **over: Any) -> dict[str, Any]:
    description = "large: SHIP"
    if run_uuid is not None:
        description += f" [run {run_uuid}]"
    return _verdict("success", description=description, **over)


def test_a_receipt_without_edit_evidence_does_not_count() -> None:
    bare = {
        key: value for key, value in _receipt_review().items() if key not in ("last_edited_at", "includes_created_edit")
    }
    assert _run_review(statuses=[_verdict()], reviews=[bare])[0] == 1


def test_a_receipt_newer_than_the_status_still_counts() -> None:
    newer = _receipt_review(submitted_at=LATEST)
    assert _run_review(statuses=[_verdict()], reviews=[newer])[0] == 0


def test_a_receipt_before_a_retarget_does_not_count() -> None:
    assert _run_review(statuses=[_verdict(created_at=AFTER_RETARGET)], base_date=RETARGETED)[0] == 1


def test_latest_base_change_picks_the_newest_retarget() -> None:
    events = [
        {"event": "base_ref_changed", "created_at": "2026-10-01T10:00:00Z"},
        {"event": "commented", "created_at": "2026-10-01T16:00:00Z"},
        {"event": "base_ref_changed", "created_at": RETARGETED},
    ]
    assert review_check.latest_base_change(events) == RETARGETED
    assert review_check.latest_base_change([{"event": "commented", "created_at": RETARGETED}]) is None


def _attestation(
    sha: str = HEAD,
    login: str = "joeharris76",
    created_at: str = AFTER_HEAD,
    prefix: str = "",
    updated_at: str | None = None,
    user_type: str = "User",
    body: str | None = None,
) -> dict[str, Any]:
    text = body or f"{prefix}Stand-in review: APPROVE {sha}\n"
    return {
        "login": login,
        "user_type": user_type,
        "body": text,
        "created_at": created_at,
        "updated_at": updated_at or created_at,
    }


def test_standin_attestation_for_the_head_passes() -> None:
    status, message = _decide(comments=[_attestation()])
    assert status == review_check.PASS
    assert message == status_text.gate_pass_standin("joeharris76")


@pytest.mark.parametrize(
    "comment",
    [
        _attestation(sha=OLDER),
        _attestation(login="someone-else"),
        _attestation(prefix="> "),
        _attestation(body="Looks good to me"),
        _attestation(updated_at="2026-10-01T14:00:00Z"),
        _attestation(login="joeharris76[bot]", user_type="Bot"),
        _attestation(user_type="Bot"),
        _attestation(body=f"```\nStand-in review: APPROVE {HEAD}\n```\n"),
        _attestation(body=f"- draft:\n  ```\nStand-in review: APPROVE {HEAD}\n  ```\n"),
        _attestation(body=f"```\nStand-in review: APPROVE {HEAD}\n"),
        _attestation(body=f"~~~\nStand-in review: APPROVE {HEAD}\n~~~\n"),
        _attestation(body=f"<!--\nStand-in review: APPROVE {HEAD}\n-->\n"),
        _attestation(body=f"<PRE>\nStand-in review: APPROVE {HEAD}\n</PRE>\n"),
        _attestation(body=f"see `\nStand-in review: APPROVE {HEAD}\n`\n"),
        _attestation(body=f'[a]: /u "\nStand-in review: APPROVE {HEAD}\n"\n'),
        _attestation(body=f"<details>\nStand-in review: APPROVE {HEAD}\n</details>\n"),
        _attestation(body=f"<code>\nStand-in review: APPROVE {HEAD}\n</code>\n"),
        _attestation(body=f"No P0/P1 findings.\n\nStand-in review: APPROVE {HEAD}\n"),
        _attestation(body=f"I would write Stand-in review: APPROVE {HEAD} here"),
        _attestation(sha=HEAD.upper()),
    ],
    ids=[
        "older-commit",
        "not-an-attester",
        "quoted",
        "no-marker",
        "edited",
        "bot-suffix",
        "bot-account",
        "fenced",
        "indented-fence",
        "unclosed-fence",
        "tilde-fence",
        "html-comment",
        "pre-block",
        "inline-code",
        "link-title",
        "details-block",
        "code-block",
        "extra-text",
        "mid-line",
        "uppercase-sha",
    ],
)
def test_standin_attestation_must_be_exact_current_and_authorized(comment: dict[str, Any]) -> None:
    status, _ = _decide(comments=[comment])
    assert status == review_check.OUTSTANDING


def test_standin_attestation_before_a_retarget_waits() -> None:
    assert _decide(comments=[_attestation(created_at=AFTER_HEAD)], base_date=RETARGETED)[0] == review_check.OUTSTANDING


def test_a_later_valid_attestation_counts_after_an_earlier_invalid_one() -> None:
    assert _decide(comments=[_attestation(sha=OLDER), _attestation()])[0] == review_check.PASS


def test_the_review_verdict_message_wins_over_a_standin() -> None:
    assert _run_review(comments=[_attestation()]) == (0, status_text.GATE_PASS_VERDICT)


def test_fetch_comments_maps_author_type_and_edit_time(monkeypatch: pytest.MonkeyPatch) -> None:
    item = {
        "user": {"login": "joeharris76", "type": "User"},
        "body": "x",
        "created_at": AFTER_HEAD,
        "updated_at": AFTER_HEAD,
    }
    monkeypatch.setattr(review_check, "_paginate", lambda _token, _path: [item])
    assert review_check.fetch_comments("t", "o/r", 1) == [
        {"login": "joeharris76", "user_type": "User", "body": "x", "created_at": AFTER_HEAD, "updated_at": AFTER_HEAD}
    ]


def _standin_comment() -> dict[str, Any]:
    return {
        "login": "joeharris76",
        "user_type": "User",
        "body": f"Stand-in review: APPROVE {HEAD}",
        "created_at": AFTER_HEAD,
        "updated_at": AFTER_HEAD,
    }


def test_standin_after_a_failing_review_verdict_overrides_it() -> None:
    failing = [_verdict("failure", created_at=HEAD_DATE)]
    assert _run_review(statuses=failing, comments=[_standin_comment()]) == (
        0,
        status_text.gate_pass_standin("joeharris76"),
    )
    early = {**_standin_comment(), "created_at": BEFORE_HEAD, "updated_at": BEFORE_HEAD}
    assert _run_review(statuses=failing, comments=[early])[0] == 1
    assert _run_review(statuses=[], comments=[early])[0] == 0


def _standin_at(created_at: str) -> dict[str, Any]:
    return {**_standin_comment(), "created_at": created_at, "updated_at": created_at}


def test_pending_verdicts_do_not_void_a_standin_posted_after_the_last_decisive_verdict() -> None:
    statuses = [
        _verdict("failure", created_at=HEAD_DATE),
        _verdict("pending", created_at=LATER),
        _verdict("pending", created_at=LATEST),
    ]
    assert _run_review(statuses=statuses, comments=[_standin_at(AFTER_HEAD)])[0] == 0


def test_a_standin_before_the_last_decisive_verdict_still_waits_after_later_pending_verdicts() -> None:
    statuses = [_verdict("failure", created_at=AFTER_HEAD), _verdict("pending", created_at=LATEST)]
    assert _run_review(statuses=statuses, comments=[_standin_at(HEAD_DATE)])[0] == 1


def test_a_status_from_another_creator_does_not_advance_the_standin_window() -> None:
    forged = _verdict("failure", created_at=LATER, login="joeharris76", user_type="User")
    statuses = [_verdict("failure", created_at=HEAD_DATE), forged]
    assert _run_review(statuses=statuses, comments=[_standin_at(AFTER_HEAD)])[0] == 0


def test_another_context_does_not_advance_the_standin_window() -> None:
    other = _verdict("failure", created_at=LATER, context="review-gate")
    statuses = [_verdict("failure", created_at=HEAD_DATE), other]
    assert _run_review(statuses=statuses, comments=[_standin_at(AFTER_HEAD)])[0] == 0


def test_a_later_decisive_verdict_voids_an_earlier_standin() -> None:
    statuses = [_verdict("failure", created_at=HEAD_DATE), _verdict("failure", created_at=LATER)]
    assert _run_review(statuses=statuses, comments=[_standin_at(AFTER_HEAD)])[0] == 1


def test_the_verdict_still_comes_from_the_latest_status() -> None:
    statuses = [_verdict("failure", created_at=HEAD_DATE), _verdict("success", created_at=LATER)]
    assert _run_review(statuses=statuses)[0] == 0
    statuses.reverse()
    assert _run_review(statuses=statuses)[0] == 0
    statuses = [_verdict("success", created_at=HEAD_DATE), _verdict("failure", created_at=LATER)]
    assert _run_review(statuses=statuses)[0] == 1


def test_force_push_back_to_an_attested_head_keeps_the_attestation() -> None:
    comment = {**_standin_comment(), "created_at": BEFORE_HEAD, "updated_at": BEFORE_HEAD}
    assert _decide(comments=[comment])[0] == 0


def _stub_main(
    monkeypatch: pytest.MonkeyPatch,
    statuses: list[dict[str, Any]],
    reviews: list[dict[str, Any]] | None = None,
    edited: tuple[str | None, bool] | None = None,
    files: list[str] | None = None,
) -> list[str]:
    check = review_check
    files = files or SOUNDNESS_FILES
    requested: list[str] = []
    raw_statuses = [
        {
            "id": item["id"],
            "context": item["context"],
            "state": item["state"],
            "description": item["description"],
            "creator": {"login": item["login"], "type": item["user_type"]},
            "created_at": item["created_at"],
        }
        for item in statuses
    ]

    def paginate(_token: str, path: str) -> list[dict[str, Any]]:
        requested.append(path)
        if path == f"/repos/o/r/commits/{HEAD}/statuses":
            return raw_statuses
        if path.endswith("/reviews"):
            return [_review(SHIP_BODY)] if reviews is None else reviews
        raise AssertionError(path)

    monkeypatch.setenv("GITHUB_TOKEN", "token")
    pull = {"head": {"sha": HEAD}, "base": {"ref": "develop"}, "changed_files": 1}
    monkeypatch.setattr(gate, "fetch_pull", lambda token, repo, pr: pull)
    monkeypatch.setattr(gate, "fetch_files", lambda token, repo, pr: [{"filename": files[0]}])
    monkeypatch.setattr(check, "_paginate", paginate)
    monkeypatch.setattr(gate, "fetch_base_change_date", lambda token, repo, pr: None)
    monkeypatch.setattr(gate, "fetch_comments", lambda token, repo, pr: [])
    monkeypatch.setattr(check, "fetch_review_edit", lambda token, node_id: (None, False) if edited is None else edited)
    return requested


def _gate() -> int:
    return gate.main(["--repo", "o/r", "--pr", "7", *POLICY_ARGS, "--no-post"])


def _review(body: str, **over: Any) -> dict[str, Any]:
    return {
        "user": {"login": REVIEW, "type": "Bot"},
        "commit_id": HEAD,
        "state": "COMMENTED",
        "submitted_at": AFTER_HEAD,
        "body": body,
        "node_id": "node_1",
        **over,
    }


def test_the_gate_requires_the_review_and_prints_no_parity(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    _stub_main(monkeypatch, [_verdict()])
    assert _gate() == 0
    assert capsys.readouterr().out.splitlines() == [status_text.GATE_PASS_VERDICT]
    _stub_main(monkeypatch, [_verdict(login=CONNECTOR)])
    assert _gate() == review_check.OUTSTANDING


@pytest.mark.parametrize(
    ("statuses", "expected_status"),
    [
        ([], review_check.OUTSTANDING),
        ([_verdict("pending")], review_check.WAITING),
        ([_verdict("failure")], review_check.WAITING),
        ([_verdict("success")], review_check.PASS),
    ],
    ids=["absent", "pending", "failure", "success"],
)
def test_the_gate_requires_a_review_decision_for_verdict_workflow_only(
    monkeypatch: pytest.MonkeyPatch, statuses: list[dict[str, Any]], expected_status: int
) -> None:
    _stub_main(monkeypatch, statuses, files=[".github/workflows/review-verdict.yml"])
    assert _gate() == expected_status


SHIP_BODY = _marked_body()
EDITED_REVIEW = _review(SHIP_BODY, last_edited_at="2026-10-02T09:00:00Z", includes_created_edit=True, node_id=None)


def test_an_edited_ship_review_over_a_failure_verdict_does_not_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    requested = _stub_main(monkeypatch, [_verdict("failure")], reviews=[EDITED_REVIEW])
    assert _gate() == review_check.WAITING
    assert any(path.endswith("/reviews") for path in requested)


def test_deleting_a_later_do_not_ship_review_does_not_revive_an_earlier_ship(monkeypatch: pytest.MonkeyPatch) -> None:
    earlier_ship = _review(SHIP_BODY, submitted_at=BEFORE_HEAD)
    statuses = [_verdict("success", created_at=BEFORE_HEAD, id=1), _verdict("failure", created_at=AFTER_HEAD, id=2)]
    _stub_main(monkeypatch, statuses, reviews=[earlier_ship])
    assert _gate() == review_check.WAITING


def test_a_ship_review_with_no_app_verdict_does_not_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_main(monkeypatch, [], reviews=[_review(SHIP_BODY)])
    assert _gate() == review_check.OUTSTANDING


def test_a_ship_review_with_a_non_app_verdict_status_does_not_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    forged = _verdict("success", login="joeharris76", user_type="User")
    _stub_main(monkeypatch, [forged], reviews=[_review(SHIP_BODY)])
    assert _gate() == review_check.OUTSTANDING


def test_an_edited_receipt_over_a_success_verdict_does_not_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _review(SHIP_BODY, node_id="node_9", submitted_at=AFTER_HEAD)
    _stub_main(monkeypatch, [_verdict("success")], reviews=[raw], edited=("2026-10-02T09:00:00Z", True))
    assert _gate() == review_check.WAITING


def test_an_unreadable_receipt_check_is_an_error_not_an_edited_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_token: str, _node_id: str) -> tuple[None, bool]:
        raise review_check.CheckError("GraphQL down")

    _stub_main(monkeypatch, [_verdict("success")], reviews=[_review(SHIP_BODY, node_id="node_9")])
    monkeypatch.setattr(review_check, "fetch_review_edit", broken)
    posts: list[tuple[str, int, str]] = []
    monkeypatch.setattr(
        gate, "post_status", lambda token, repo, head, status, message: posts.append((head, status, message))
    )
    assert gate.main(["--repo", "o/r", "--pr", "7", *POLICY_ARGS]) == review_check.ERROR
    assert [(head, status) for head, status, _ in posts] == [(HEAD, review_check.ERROR)]
    assert "GraphQL down" in posts[0][2]
    assert _gate() == review_check.ERROR


def test_fetch_review_edit_reads_the_graphql_edit_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []

    def request(_token: str, url: str, body: dict[str, Any] | None = None) -> Any:
        seen.append({"url": url, "body": body})
        return {"data": {"node": {"lastEditedAt": None, "includesCreatedEdit": False}}}

    monkeypatch.setattr(review_check, "_request", request)
    assert review_check.fetch_review_edit("t", "node_9") == (None, False)
    assert seen[0]["url"].endswith("/graphql")
    assert seen[0]["body"]["variables"] == {"id": "node_9"}


def test_fetch_review_edit_fails_closed_on_graphql_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_check, "_request", lambda *a, **k: {"errors": [{"message": "down"}]})
    with pytest.raises(review_check.CheckError):
        review_check.fetch_review_edit("t", "node_9")


def test_fetch_review_edit_fails_closed_on_a_null_node(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_check, "_request", lambda *a, **k: {"data": {"node": None}})
    with pytest.raises(review_check.CheckError):
        review_check.fetch_review_edit("t", "node_9")


def test_fetch_review_edit_fails_closed_when_edit_fields_are_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_check, "_request", lambda *a, **k: {"data": {"node": {}}})
    with pytest.raises(review_check.CheckError):
        review_check.fetch_review_edit("t", "node_9")


def test_annotate_receipt_marks_a_receipt_without_a_node_id_as_edited() -> None:
    reviews = [_receipt_review()]
    assert "node_id" not in reviews[0]
    review_check.annotate_receipt("t", reviews, HEAD, BINDING.bot_login)
    assert _run_review(statuses=[_verdict()], reviews=reviews)[0] == 1


def test_annotate_checks_every_receipt_the_gate_may_decide_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _normalized(body: str, submitted_at: str, node_id: str) -> dict[str, Any]:
        return {
            "login": REVIEW,
            "user_type": "Bot",
            "commit_id": HEAD,
            "state": "COMMENTED",
            "submitted_at": submitted_at,
            "body": body,
            "node_id": node_id,
        }

    earlier = _normalized(SHIP_BODY, BEFORE_HEAD, "node_old")
    later = _normalized(SHIP_BODY, AFTER_HEAD, "node_new")
    seen: list[str] = []

    def edit(_token: str, node_id: str) -> tuple[None, bool]:
        seen.append(node_id)
        return None, False

    monkeypatch.setattr(review_check, "fetch_review_edit", edit)
    reviews = [earlier, later]
    review_check.annotate_receipt("t", reviews, HEAD, BINDING.bot_login)
    assert sorted(seen) == ["node_new", "node_old"]
    assert _run_review(statuses=[_verdict()], reviews=reviews)[0] == 0


OTHER_RUN_UUID = "2" * 32


def _other_pr_success() -> dict[str, Any]:
    return _verdict(
        created_at=LATER,
        id=2,
        description=f"large: success [run {OTHER_RUN_UUID}]",
    )


def test_a_newer_success_for_another_pull_request_does_not_strand_this_one() -> None:
    own = _verdict()
    assert _run_review(statuses=[own])[0] == review_check.PASS
    assert _run_review(statuses=[own, _other_pr_success()])[0] == review_check.PASS


def test_a_newer_success_with_no_receipt_here_does_not_hide_a_failure_after_it() -> None:
    failure = _verdict("failure", created_at=LATEST, id=3)
    assert _run_review(statuses=[_verdict(), _other_pr_success(), failure])[0] == review_check.WAITING


def test_an_earlier_success_is_not_reused_across_a_later_failure_and_new_success() -> None:
    statuses = [_verdict(), _verdict("failure", created_at=LATER, id=3), _other_pr_success()]
    assert _run_review(statuses=statuses)[0] == review_check.WAITING


def test_an_edited_receipt_for_the_newest_run_here_is_not_bypassed_by_an_older_run() -> None:
    older = _verdict(created_at=BEFORE_HEAD, id=1)
    newer_run = "3" * 32
    newest = _verdict(created_at=LATER, id=2, description=f"large: success [run {newer_run}]")
    edited = _receipt_review(
        body=_marked_body(newer_run), submitted_at=LATEST, last_edited_at=LATEST, includes_created_edit=True
    )
    reviews = [_receipt_review(submitted_at=BEFORE_HEAD), edited]
    assert _run_review(statuses=[older, newest], reviews=reviews)[0] == review_check.WAITING


def test_a_withheld_verdict_between_two_successes_blocks_the_earlier_one() -> None:
    statuses = [_verdict(), _verdict("pending", created_at=LATER, id=3), _other_pr_success() | {"created_at": LATEST}]
    assert _run_review(statuses=statuses)[0] == review_check.WAITING


def test_a_success_with_no_matching_receipt_here_still_waits() -> None:
    assert _run_review(statuses=[_other_pr_success()])[0] == review_check.WAITING


def test_annotate_receipt_raises_when_the_edit_check_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    reviews = [_receipt_review()]
    reviews[0]["node_id"] = "node_9"

    def broken(_token: str, _node_id: str) -> tuple[None, bool]:
        raise review_check.CheckError("GraphQL down")

    monkeypatch.setattr(review_check, "fetch_review_edit", broken)
    with pytest.raises(review_check.CheckError, match="GraphQL down"):
        review_check.annotate_receipt("t", reviews, HEAD, BINDING.bot_login)


def test_a_standin_still_counts_against_an_exempt_success_verdict() -> None:
    exempt = _verdict("success", description=review_check.EXEMPT_SUCCESS_DESCRIPTION)
    status, message = _run_review(statuses=[exempt], comments=[_attestation(created_at=LATER)])
    assert status == review_check.PASS
    assert message == status_text.gate_pass_standin("joeharris76")


def test_the_gate_rejects_an_exempt_success_verdict_when_a_review_is_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exempt = _verdict("success", description=review_check.EXEMPT_SUCCESS_DESCRIPTION)
    _stub_main(monkeypatch, [exempt])
    assert _gate() == review_check.WAITING
    _stub_main(monkeypatch, [_verdict("success")])
    assert _gate() == review_check.PASS


def test_a_shadow_header_review_does_not_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    shadow = _review(f"### review-shadow: success for `{HEAD}`\n\nDecision: **SHIP**.\n")
    _stub_main(monkeypatch, [], reviews=[shadow])
    assert _gate() == review_check.OUTSTANDING
    _stub_main(monkeypatch, [_verdict(context="review-shadow")], reviews=[shadow])
    assert _gate() == review_check.OUTSTANDING


def test_fetch_statuses_reads_the_head_commit_and_keeps_the_creator_type(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = {
        "id": 9,
        "context": "review-verdict",
        "state": "success",
        "description": "large: SHIP",
        "creator": {"login": REVIEW, "type": "Bot"},
        "created_at": AFTER_HEAD,
        "target_url": "https://example.invalid",
    }
    seen: list[str] = []
    monkeypatch.setattr(review_check, "_paginate", lambda token, path: seen.append(path) or [raw])
    assert review_check.fetch_statuses("t", "o/r", HEAD) == [_verdict("success", id=9, description="large: SHIP")]
    assert seen == [f"/repos/o/r/commits/{HEAD}/statuses"]


def _refusal_description() -> str:
    from theseus_reviewer import report
    from theseus_reviewer.policy import load_policy

    patches = {"aaaaaaaa": "11111111"}
    plan = {
        "status_context": load_policy(CONSUMER_ALPHA / POLICY_REL).status_context,
        "head_sha": HEAD,
        "mode": "shadow",
        "tier": "very-high",
        "tier_reasons": [],
        "findings_delivery": "review",
        "protocol": {
            "cycle": 3,
            "round": 0,
            "base_ref": "develop",
            "patch_map": patches,
            "patch_digest": "d" * 32,
            "strikes": 3,
            "max_do_not_ship": 3,
            "next_id": 1,
        },
    }
    payload = report.status_payload(plan, report.refused(plan), "https://example.invalid/run")
    assert payload["context"] == review_check.REVIEW_CONTEXT and payload["state"] == "failure"
    return payload["description"]


def test_a_refused_pull_request_is_told_to_open_a_new_one() -> None:
    status, message = _run_review(statuses=[_verdict("failure", description=_refusal_description())])
    assert status == review_check.WAITING
    assert message == status_text.GATE_REFUSED
    failure_status, failure_message = _run_review(statuses=[_verdict("failure")])
    assert failure_status == review_check.WAITING and failure_message == status_text.GATE_DO_NOT_SHIP


def test_a_standin_after_a_refusal_passes() -> None:
    statuses = [_verdict("failure", description=_refusal_description(), created_at=AFTER_HEAD)]
    later = "2026-10-08T23:59:59Z"
    status, message = _run_review(statuses=statuses, comments=[_attestation(created_at=later)])
    assert status == review_check.PASS and message == status_text.gate_pass_standin("joeharris76")
    early = _run_review(statuses=statuses, comments=[_attestation(created_at=BEFORE_HEAD)])
    assert early[0] == review_check.WAITING


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", "https://api.github.com"),
        ("https://api.github.com", "https://api.github.com"),
        ("https://attacker.example", "https://api.github.com"),
        ("http://attacker.example", "https://api.github.com"),
        ("http://127.0.0.1:8123/", "http://127.0.0.1:8123"),
        ("http://localhost:8123", "http://localhost:8123"),
        ("http://127.0.0.1:8123/elsewhere", "https://api.github.com"),
    ],
)
def test_the_api_root_is_overridden_only_by_a_loopback_server(value: str, expected: str) -> None:
    assert review_check._api_root(value) == expected


def test_a_verdict_posted_before_the_base_changed_is_not_a_verdict_for_the_new_base() -> None:
    status, message = _run_review(statuses=[_verdict("success", created_at=AFTER_HEAD)], base_date=RETARGETED)
    assert status == review_check.OUTSTANDING and message == status_text.gate_waiting(HEAD)


BETA_BINDING = gate.load_gate_config(POLICY_REL, CONSUMER_BETA).binding


def _beta(**kwargs: Any) -> tuple[int, str]:
    return review_check.decide(
        HEAD,
        kwargs.pop("files", SOUNDNESS_FILES),
        kwargs.pop("statuses", []),
        _alpha_matcher(2, 2),
        None,
        kwargs.pop("comments", []),
        binding=BETA_BINDING,
        reviews=kwargs.pop("reviews", []),
    )


def test_the_review_identity_comes_from_the_binding() -> None:
    assert _run_review()[0] == review_check.PASS
    assert _beta(statuses=[_verdict()], reviews=[_receipt_review()])[0] == review_check.OUTSTANDING
    beta_login = "beta-review[bot]"
    status, _ = _beta(statuses=[_verdict(login=beta_login)], reviews=[_receipt_review(login=beta_login)])
    assert status == review_check.PASS


def test_the_attesters_come_from_the_binding() -> None:
    comment = _attestation()
    assert _decide(comments=[comment])[0] == review_check.PASS
    assert _beta(comments=[comment])[0] == review_check.OUTSTANDING
    for attester in ("beta-owner", "beta-deputy"):
        status, message = _beta(comments=[{**comment, "login": attester}])
        assert status == review_check.PASS and attester in message


def _marker(state: str = "success", sha: str = HEAD) -> str:
    return f"<!-- review-verdict: v2 {state} {sha} -->"


def _receipt_passes(body: str) -> bool:
    return _run_review(statuses=[_uuid_status(TEST_RUN_UUID)], reviews=[_receipt_review(body=body)])[0] == 0


def _marker_only_body(*markers: str) -> str:
    heading = f"### review-verdict: success for `{HEAD}`\n\n"
    return _marked_body().replace(heading, "Decision: **SHIP**.\n\n" + "\n".join(markers) + "\n\n", 1)


def test_a_receipt_is_backed_by_the_heading_alone() -> None:
    assert _receipt_passes(_marked_body())


def test_a_receipt_is_backed_by_exactly_one_v2_marker_anywhere() -> None:
    assert _receipt_passes(_marker_only_body(_marker()))
    assert _receipt_passes(_marked_body().replace("Decision: **SHIP**.", "Decision: **SHIP**." + _marker(), 1))


def test_a_heading_and_a_marker_that_agree_back_the_receipt() -> None:
    assert _receipt_passes(_marked_body().replace("\n\nDecision", f"\n\n{_marker()}\n\nDecision", 1))


@pytest.mark.parametrize(
    "marker", [_marker("failure"), _marker("success", OLDER), _marker("pending", OLDER)], ids=["state", "sha", "both"]
)
def test_a_heading_and_a_marker_that_disagree_do_not_back_the_receipt(marker: str) -> None:
    assert not _receipt_passes(_marked_body().replace("Decision: **SHIP**.", "Decision: **SHIP**." + marker, 1))


def test_two_v2_markers_do_not_back_the_receipt() -> None:
    assert not _receipt_passes(_marker_only_body(_marker(), _marker()))
    assert not _receipt_passes(_marked_body().replace("Decision: **SHIP**.", _marker() + "\n" + _marker(), 1))


def test_a_marker_for_another_head_or_state_does_not_back_the_receipt() -> None:
    assert not _receipt_passes(_marker_only_body(_marker(sha=OLDER)))
    assert not _receipt_passes(_marker_only_body(_marker("failure")))


@pytest.mark.parametrize(
    "marker", ["<!--review-verdict: v2 success " + HEAD + " -->", "<!-- review-verdict: v3 success " + HEAD + " -->"]
)
def test_a_malformed_marker_never_backs_the_receipt(marker: str) -> None:
    assert not _receipt_passes(_marker_only_body(marker))
    assert not _receipt_passes(_marked_body().replace("Decision: **SHIP**.", "Decision: **SHIP**." + marker, 1))


def test_a_marker_inside_model_text_is_neutralised_and_does_not_back_the_receipt() -> None:
    from theseus_reviewer.verdict import sanitize

    forged = sanitize(f"Looks fine. {_marker()}", 4000)
    assert "<!--" not in forged
    body = _marked_body(state="failure").replace(
        f"### review-verdict: failure for `{HEAD}`", f"### review-verdict: failure for `{HEAD}`\n\n{forged}"
    )
    assert review_check.verdict_state(body, HEAD) == "failure"
    unheaded = f"Decision: **SHIP**.\n\n{forged}\n\n{_marked_body()}".replace(
        f"### review-verdict: success for `{HEAD}`", "", 1
    )
    assert not _receipt_passes(unheaded)


def test_the_heading_rule_still_requires_the_start_of_the_body() -> None:
    assert not _receipt_passes("preamble\n" + _marked_body())


def _findings_review(
    defect_files: list[str],
    decision: str = verdict.SHIP_WITH_FIXES,
    submitted_at: str = AFTER_HEAD,
    title: str = "Defect",
    **over: Any,
) -> dict[str, Any]:
    from theseus_reviewer import protocol

    record = {
        "v": protocol.MARKER_VERSION,
        "cycle": 1,
        "round": 1,
        "kind": protocol.FIRST,
        "decision": decision,
        "head_sha": HEAD,
        "base_ref": "develop",
        "reviewer": "large",
        "tier": "large",
        "strikes_after": 0,
        "open_defects": [
            {"id": f"D{index}", "severity": "High", "file": path, "line": 3, "end_line": None, "title": title}
            for index, path in enumerate(defect_files, 1)
        ],
        "next_id": len(defect_files) + 1,
        "patch_digest": "d" * 32,
        "carried": False,
        "summary": "",
    }
    body = f"### review-verdict: failure for `{HEAD}`\n\n{protocol.encode_marker(record)}"
    return _receipt_review(body=body, submitted_at=submitted_at, **over)


def _exempt_retarget(**kwargs: Any) -> tuple[int, str]:
    return _run_review(
        **{
            "files": ["docs/foo.md"],
            "statuses": [_verdict("success", description=status_text.EXEMPT_SUCCESS_DESCRIPTION)],
            "base_date": RETARGETED,
            **kwargs,
        }
    )


def test_an_exempting_retarget_keeps_an_unchanged_open_finding() -> None:
    review = _findings_review(["docs/foo.md"])
    status, message = _exempt_retarget(reviews=[review])
    assert status == review_check.WAITING
    assert "open review findings" in message


def test_an_exempting_retarget_without_findings_still_passes() -> None:
    assert _exempt_retarget(reviews=[_findings_review([], decision=verdict.SHIP)]) == (0, status_text.GATE_PASS_EXEMPT)
    assert _exempt_retarget(reviews=[]) == (0, status_text.GATE_PASS_EXEMPT)


def test_an_exempting_retarget_that_drops_the_flagged_file_passes() -> None:
    review = _findings_review(["docs/gone.md"])
    assert _exempt_retarget(reviews=[review]) == (0, status_text.GATE_PASS_EXEMPT)


def test_an_exempting_retarget_that_deletes_the_flagged_file_passes() -> None:
    review = _findings_review(["docs/foo.md"])
    assert _exempt_retarget(reviews=[review], removed=["docs/foo.md"]) == (0, status_text.GATE_PASS_EXEMPT)


def test_a_later_clearing_review_releases_the_exempt_pass() -> None:
    held = _findings_review(["docs/foo.md"], submitted_at=AFTER_HEAD)
    cleared = _findings_review([], decision="SHIP", submitted_at=LATEST, id=2)
    assert _exempt_retarget(reviews=[held, cleared]) == (0, status_text.GATE_PASS_EXEMPT)


def test_another_users_review_does_not_hold_an_exempt_change() -> None:
    review = _findings_review(["docs/foo.md"], login="joeharris76", user_type="User")
    assert _exempt_retarget(reviews=[review]) == (0, status_text.GATE_PASS_EXEMPT)


def test_a_shortened_marker_path_still_holds_the_file_it_names() -> None:
    import hashlib

    from theseus_reviewer import protocol

    def noise(seed: str) -> str:
        return "".join(hashlib.sha256(f"{seed}{n}".encode()).hexdigest() for n in range(2))

    paths = [f"docs/{noise(str(index))}/{noise(str(index) + 'x')}.md" for index in range(1, 25)]
    review = _findings_review(paths, title="".join(noise(f"t{n}") for n in range(4)))

    recorded = protocol.decode_marker(review["body"])
    assert recorded is not None and recorded["open_defects"][0]["file"].startswith("…")
    status, message = _exempt_retarget(files=[paths[3]], reviews=[review])
    assert status == review_check.WAITING and "open review findings" in message
    assert _exempt_retarget(files=["docs/other.md"], reviews=[review]) == (0, status_text.GATE_PASS_EXEMPT)


def test_a_renamed_flagged_file_still_holds_on_both_paths() -> None:
    review = _findings_review(["docs/old.md"])
    held = _exempt_retarget(files=["docs/new.md", "docs/old.md"], reviews=[review])
    assert held[0] == review_check.WAITING


def test_a_corrupt_or_repeated_marker_holds_an_exempt_change() -> None:
    review = _findings_review(["docs/foo.md"])
    marker = review["body"].split("\n\n", 1)[1]
    corrupt = {**review, "body": review["body"].replace(marker, "<!-- review-protocol: v1 !!! -->")}
    repeated = {**review, "body": review["body"] + marker}
    for broken in (corrupt, repeated):
        assert _exempt_retarget(files=["docs/other.md"], reviews=[broken])[0] == review_check.WAITING


def test_an_edited_findings_review_holds_an_exempt_change() -> None:
    edited = _findings_review([], decision=verdict.SHIP, last_edited_at=LATER, includes_created_edit=True)
    assert _exempt_retarget(reviews=[edited])[0] == review_check.WAITING
    unread = _findings_review(["docs/foo.md"])
    del unread["last_edited_at"]
    assert _exempt_retarget(reviews=[unread])[0] == review_check.WAITING


@pytest.mark.parametrize("decision", [verdict.DO_NOT_SHIP, "REFUSED"])
def test_a_rejected_round_holds_an_exempt_change_until_it_is_replaced(decision: str) -> None:
    rejected = _findings_review([], decision=decision)
    assert _exempt_retarget(reviews=[rejected])[0] == review_check.WAITING
    shipped = _findings_review([], decision=verdict.SHIP, submitted_at=LATEST, id=2)
    assert _exempt_retarget(reviews=[rejected, shipped]) == (0, status_text.GATE_PASS_EXEMPT)
    assert _exempt_retarget(reviews=[rejected], files=[], removed=[]) == (0, status_text.GATE_PASS_EXEMPT)
