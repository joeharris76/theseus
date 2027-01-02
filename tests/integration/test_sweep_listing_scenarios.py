from __future__ import annotations

import pytest

from theseus_reviewer import github, transient_reads

from .harness import CHECKER, Harness, ago
from .test_sweep_scenarios import VERDICT, _failed_run, _pending_review

pytestmark = [pytest.mark.integration, pytest.mark.medium]

LISTING = r"/actions/workflows/review-verdict\.yml/runs\?.*created="
ACTIVE = r"/actions/workflows/review-verdict\.yml/runs\?.*status="
LISTING_OUTAGE = github.RUN_LIST_ATTEMPTS * (len(transient_reads.RETRY_DELAYS_SECONDS) + 1)


def test_a_failing_runs_listing_still_dispatches_a_due_retry_and_fails_the_sweep(harness: Harness) -> None:
    head, run = _pending_review(harness, 65, "feat/listing")
    harness.github.age(run, 180)
    harness.github.fail("GET", LISTING, 502, LISTING_OUTAGE)

    sweep = harness.sweep()

    assert sweep.code == 1
    assert harness.github.dispatches[-1:] == [
        {"workflow": VERDICT, "ref": "develop", "inputs": {"pr": "65", "head": head}}
    ]


def test_a_failing_listing_holds_a_due_retry_whose_run_history_cannot_be_listed(harness: Harness) -> None:
    _, run = _pending_review(harness, 67, "feat/no-history")
    harness.github.age(run, 180)
    harness.github.fail("GET", LISTING, 502, 100)
    before = list(harness.github.dispatches)

    sweep = harness.sweep()

    assert sweep.code == 1
    assert harness.github.dispatches == before


def test_a_degraded_sweep_keeps_the_two_failure_stop_on_a_due_head(harness: Harness) -> None:
    head, run = _pending_review(harness, 68, "feat/degraded-hold")
    harness.github.age(run, 600)
    _failed_run(harness, 68, head, "workflow_dispatch", 90, "Run the attempt loop")
    last = _failed_run(harness, 68, head, "workflow_dispatch", 30, "Run the attempt loop")
    posted = len(harness.github.review_statuses(head))
    before = list(harness.github.dispatches)
    harness.github.fail("GET", LISTING, 502, LISTING_OUTAGE)

    sweep = harness.sweep()

    assert sweep.code == 1
    assert harness.github.dispatches == before
    surfaced = harness.github.review_statuses(head)[posted:]
    assert [item["state"] for item in surfaced] == ["pending"]
    assert surfaced[0]["target_url"].endswith(f"/actions/runs/{last['id']}")


def test_a_failing_listing_and_active_run_lookup_dispatches_nothing_and_fails_the_sweep(harness: Harness) -> None:
    _, run = _pending_review(harness, 66, "feat/blind")
    harness.github.age(run, 180)
    harness.github.fail("GET", LISTING, 502, 100)
    harness.github.fail("GET", ACTIVE, 502, 100)
    before = list(harness.github.dispatches)

    sweep = harness.sweep()

    assert sweep.code == 1
    assert harness.github.dispatches == before


def test_a_head_held_by_a_policy_change_is_retried_once_with_more_runs_than_one_search_returns(
    harness: Harness,
) -> None:
    head = harness.branch("feat/held", {CHECKER: "def checker(a, b):\n    return bool(a == b)\n"}, "wrap in bool")
    harness.github.open_pull(71, "feat/held")
    _failed_run(harness, 71, head, "pull_request_target", 40, "Stop for a policy change")
    for index in range(1100):
        run = harness.github.add_run(
            VERDICT, event="schedule", pr=None, head_sha="0" * 40, created_at=ago(5 + index * 2)
        )
        harness.github.complete_run(run, "success")

    first = harness.sweep()
    _failed_run(harness, 71, head, "workflow_dispatch", 2, "Stop for a policy change")
    second = harness.sweep()

    assert (first.code, second.code) == (0, 0), first.stderr + second.stderr
    assert harness.github.dispatches == [
        {"workflow": VERDICT, "ref": "develop", "inputs": {"pr": "71", "head": head, "reason": "stateless-retry"}}
    ]


def test_a_truncated_changed_file_listing_holds_the_head_for_owner_review(harness: Harness) -> None:
    harness.branch("feat/truncated", {"NOTES.md": "A note.\n"}, "add a note")
    harness.github.reported_changed_files[90] = 3001
    harness.github.open_pull(90, "feat/truncated")

    run = harness.review(90)

    assert run.plan["decision_reason"] == "the changed-file listing is incomplete (1 of 3001 files): owner review"
    assert [item["state"] for item in harness.github.review_statuses(run.plan["head_sha"])] == ["pending"]
    assert harness.omp_calls() == 0


def test_a_truncated_listing_with_a_soundness_path_is_held_not_reviewed_blind(harness: Harness) -> None:
    harness.branch("feat/truncated-code", {CHECKER: "def checker(a, b):\n    return a != b\n"}, "change checker")
    harness.github.reported_changed_files[91] = 3001
    harness.github.open_pull(91, "feat/truncated-code")

    run = harness.review(91)

    assert "listing is incomplete" in run.plan["decision_reason"]
    assert [item["state"] for item in harness.github.review_statuses(run.plan["head_sha"])] == ["pending"]
    assert harness.omp_calls() == 0


def _fill_active_page(harness: Harness, first: int, count: int) -> None:
    for pr in range(first, first + count):
        harness.github.add_run(
            VERDICT, event="workflow_dispatch", pr=pr, head_sha="0" * 40, title_head="0" * 40, created_at=ago(10)
        )


def test_a_degraded_sweep_finds_a_busy_pull_request_beyond_the_first_page_of_active_runs(harness: Harness) -> None:
    head, run = _pending_review(harness, 69, "feat/deep-busy")
    harness.github.age(run, 180)
    harness.github.add_run(
        VERDICT, event="workflow_dispatch", pr=69, head_sha=head, title_head=head, created_at=ago(50)
    )
    _fill_active_page(harness, 500, 100)
    harness.github.fail("GET", LISTING, 502, LISTING_OUTAGE)
    before = list(harness.github.dispatches)

    sweep = harness.sweep()

    assert sweep.code == 1
    assert harness.github.dispatches == before
    assert "retry skipped for #69: a run is still in flight" in sweep.outputs["summary"]


def test_a_degraded_sweep_with_an_incomplete_active_run_listing_dispatches_nothing(harness: Harness) -> None:
    _, run = _pending_review(harness, 70, "feat/capped-busy")
    harness.github.age(run, 180)
    _fill_active_page(harness, 500, 5)
    harness.github.run_listing_cap = 3
    harness.github.fail("GET", LISTING, 502, LISTING_OUTAGE)
    before = list(harness.github.dispatches)

    sweep = harness.sweep()

    assert sweep.code == 1
    assert harness.github.dispatches == before
    assert "dispatching nothing" in sweep.outputs["summary"]
