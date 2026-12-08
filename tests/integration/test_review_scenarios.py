from __future__ import annotations

import json
from pathlib import Path

import pytest

from theseus_reviewer import protocol, status_text, validated

from .fake_github import ACCOUNTS, APP_TOKEN, JOB_TOKEN, now_text
from .harness import CHECKER, GATEWAY_TOKEN, POLICY, RECORDED_STREAM, Harness

pytestmark = [pytest.mark.integration, pytest.mark.medium]

FIXED_CHECKER = "def checker(a, b):\n    if a is None or b is None:\n        return False\n    return a == b\n"

REVIEW_BOT = ACCOUNTS[APP_TOKEN]


def _ship(summary: str = "The change keeps checker semantics; no defects.") -> dict:
    return {"decision": "SHIP", "summary": summary, "files_examined": [CHECKER]}


def test_first_review_ships_posts_success_and_the_gate_passes(harness: Harness) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(41, "feat/checker")
    harness.script_omp([_ship()], leak_env="OMP_GATEWAY_TOKEN")

    run = harness.review(41)

    assert run.steps["prepare"].outputs["decision"] == "review"
    assert [item["outcome"] for item in run.attempts()] == ["verdict"]
    verdicts = harness.github.review_statuses(head)
    assert [(item["state"], item["creator"]["login"]) for item in verdicts] == [("success", "benchbox-review[bot]")]
    review = harness.github.reviews[41][-1]
    assert review["commit_id"] == head and review["body"].startswith("### ✅ SHIP · no open findings")
    assert harness.github.dispatches == [
        {"workflow": "review-gate.yml", "ref": "develop", "inputs": {"pr": "41", "head_sha": head}}
    ]
    assert [(item["state"], item["description"]) for item in harness.github.gate_statuses(head)] == [
        ("success", status_text.GATE_PASS_VERDICT)
    ]
    assert harness.github.gate_statuses(head)[0]["creator"]["login"] == "benchbox-review[bot]"

    gate = harness.gate(41, head)

    assert gate.code == 0, gate.stderr
    assert [item["state"] for item in harness.github.gate_statuses(head)] == ["success", "success"]


@pytest.mark.parametrize("verified", [False, True], ids=["verifier-hold", "scoped-observation"])
def test_scoped_intake_does_not_clear_on_either_hosted_gate_route(harness: Harness, verified: bool) -> None:
    metadata = "publication/inventory.json"
    bundle = "results-data/bundles/new.json"
    policy = (
        harness.policy_file.read_text(encoding="utf-8")
        .replace(
            "  exempt_paths:\n",
            f"  exempt_paths:\n    - {metadata}\n    - {bundle}\n",
        )
        .replace(
            "evidence:\n",
            "evidence:\n"
            "  validated_additions:\n"
            "    - name: seed-corpus\n"
            "      added: ['results-data/bundles/*.json']\n"
            f"      reviewed: ['{metadata}']\n"
            "      verifier:\n"
            "        workflow: .github/workflows/ci.yml\n"
            "        artifact: 'receipt-{head}'\n"
            "        receipt: receipt.json\n",
        )
    )
    harness.policy_file.write_text(policy, encoding="utf-8")
    base = harness.write({POLICY: policy, metadata: '{"count":0}\n'}, "configure trusted verifier")
    branch = "chore/seed-intake"
    head = harness.branch(branch, {bundle: "{}\n", metadata: '{"count":1}\n'}, "add bundle")
    pull = harness.github.open_pull(44, branch)
    slug = harness.github.slug
    identity = {
        "full_name": slug,
        "id": 1234,
        "url": f"https://api.github.com/repos/{slug}",
        "owner": {"login": slug.split("/", 1)[0]},
    }
    verifier = harness.github.add_run(
        "ci.yml",
        event="pull_request_target",
        pr=44,
        head_sha=head,
        head_branch=branch,
        repository=identity,
        head_repository=identity,
        pull_requests=[
            {**pull, "head": {**pull["head"], "repo": identity}, "base": {**pull["base"], "repo": identity}}
        ],
    )
    harness.github.complete_run(verifier, "success" if verified else "failure")
    if verified:
        receipt = {
            "repository": slug,
            "pr_number": 44,
            "head": head,
            "base": base,
            "validator_sha": base,
            "producer_sha": base,
            "added_sha256": validated.added_digest([bundle]),
        }
        harness.github.upload_artifact(verifier, f"receipt-{head}", {"receipt.json": json.dumps(receipt).encode()})

    run = harness.review(44, installable=False)

    if verified:
        assert run.plan["decision"] == "review", run.plan["decision_reason"]
        assert run.plan["derived"]["proof"]["run"] == verifier["id"]
        assert run.steps["publish"].outputs["scope_observation"] == "true"
        assert not any(item["name"] == "review-verdict-state-attempt-44" for item in harness.github.artifacts)
        assert not harness.github.review_statuses(head)
        assert not harness.github.reviews[44]
    else:
        assert run.plan["decision"] == "hold", run.plan
        assert "not a successful completed run" in run.plan["decision_reason"]
        assert harness.omp_calls() == 0
        assert not any(status["state"] == "success" for status in harness.github.review_statuses(head))
    expected = ("failure", status_text.GATE_SCOPE_OBSERVATION)
    assert [(item["state"], item["description"]) for item in harness.github.gate_statuses(head)] == [expected]
    assert harness.github.dispatches[-1]["inputs"] == {"pr": "44", "head_sha": head}
    gate = harness.gate(44, head)
    assert gate.code == 3, gate.stderr
    assert [(item["state"], item["description"]) for item in harness.github.gate_statuses(head)] == [expected] * 2


def test_stale_same_head_scoped_verdict_cannot_clear_an_exempt_gate(harness: Harness) -> None:
    head = harness.branch("docs/notes", {"docs/notes.md": "New notes.\n"}, "add notes")
    harness.github.open_pull(45, "docs/notes")
    harness.github.statuses[head].append(
        {
            "id": 1,
            "context": "review-verdict",
            "state": "success",
            "description": status_text.repost(f"SHIP · {status_text.VALIDATED_NOTE}"),
            "creator": REVIEW_BOT,
            "created_at": now_text(),
        }
    )

    gate = harness.gate(45, head)

    assert gate.code == 3, gate.stderr
    assert [(item["state"], item["description"]) for item in harness.github.gate_statuses(head)] == [
        ("failure", status_text.GATE_SCOPE_OBSERVATION)
    ]


def test_every_status_is_also_posted_under_its_legacy_context_with_the_same_state_and_description(
    harness: Harness,
) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(41, "feat/checker")
    harness.script_omp([_ship()], leak_env="OMP_GATEWAY_TOKEN")

    harness.review(41)
    harness.gate(41, head)

    contexts = {item["context"] for item in harness.github.statuses[head]}
    assert contexts == {"review-verdict", "review-gate"}


def test_the_verdict_run_posts_a_failing_gate_for_a_held_head(harness: Harness) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(42, "feat/checker")
    harness.script_omp(
        [
            {
                "decision": "SHIP_WITH_FIXES",
                "summary": "One defect.",
                "files_examined": [CHECKER],
                "defects": [
                    {
                        "severity": "High",
                        "file": CHECKER,
                        "line": 2,
                        "title": "Identity comparison replaces equality",
                        "detail": "checker returns a is b, so equal values held in distinct objects compare unequal.",
                    }
                ],
            }
        ]
    )

    harness.review(42)

    assert [item["state"] for item in harness.github.review_statuses(head)] == ["failure"]
    assert [item["state"] for item in harness.github.gate_statuses(head)] == ["failure"]
    assert harness.github.gate_statuses(head)[0]["description"] == status_text.gate_open_findings(
        protocol.COMMENT_DISPUTE_GRAMMAR
    )


def test_an_open_review_thread_does_not_hold_the_gate_the_verdict_run_posts(harness: Harness) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(43, "feat/checker")
    harness.github.threads[43].append(
        {
            "id": "PRRT_open",
            "resolved": False,
            "path": CHECKER,
            "comments": [{"author": REVIEW_BOT, "association": "NONE", "body": "An earlier finding."}],
        }
    )
    harness.script_omp([_ship()])

    harness.review(43)

    assert [item["state"] for item in harness.github.gate_statuses(head)] == ["success"]


@pytest.mark.parametrize("held", [False, True], ids=["still-green", "verdict-gone"])
def test_a_head_change_marks_the_gate_pending_before_it_is_evaluated(harness: Harness, held: bool) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(44, "feat/checker")
    harness.script_omp([_ship()])
    harness.review(44)
    assert [item["state"] for item in harness.github.gate_statuses(head)] == ["success"]
    if held:
        harness.github.statuses[head] = [
            item for item in harness.github.statuses[head] if item["context"] != "review-verdict"
        ]

    gate = harness.gate(44, head, pending_first=True)

    assert gate.code in (0, 3), gate.stderr
    assert [item["state"] for item in harness.github.gate_statuses(head)] == [
        "success",
        "pending",
        "pending" if held else "success",
    ]


def test_a_fresh_head_with_no_verdict_gets_a_pending_gate_and_the_gate_exits_waiting(harness: Harness) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(46, "feat/checker")

    gate = harness.gate(46, head)

    assert gate.code == 3, gate.stderr
    posted = harness.github.gate_statuses(head)
    assert [item["state"] for item in posted] == ["pending"]
    assert posted[0]["description"] == status_text.gate_waiting(head)
    assert len(posted[0]["description"]) <= 140


def test_a_head_with_a_blocking_verdict_keeps_a_failing_gate_on_the_gate_run(harness: Harness) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(47, "feat/checker")
    harness.github.statuses[head] = [
        {
            "context": "review-verdict",
            "state": "failure",
            "description": "large: DO NOT SHIP",
            "creator": REVIEW_BOT,
            "id": next(harness.github.ids),
            "created_at": now_text(),
            "updated_at": now_text(),
        }
    ]

    gate = harness.gate(47, head)

    assert gate.code == 3, gate.stderr
    assert [item["state"] for item in harness.github.gate_statuses(head)] == ["failure"]


def test_a_failed_review_post_leaves_no_verdict_status_so_the_sweep_retries_the_head(harness: Harness) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(45, "feat/checker")
    harness.script_omp([_ship()])
    harness.github.fail("POST", r"/pulls/45/reviews", 500, 1)

    run = harness.review(45)
    harness.github.failures.clear()

    assert run.steps["publish"].code == 1
    assert harness.github.review_statuses(head) == []
    assert harness.github.gate_statuses(head) == []
    assert harness.github.reviews[45] == []
    harness.github.complete_run(run.run, "failure", ("Post the result",))
    harness.github.age(run.run, 40)

    sweep = harness.sweep()

    assert sweep.code == 0, sweep.stderr
    assert harness.github.dispatches[-1:] == [
        {
            "workflow": "review-verdict.yml",
            "ref": "develop",
            "inputs": {"pr": "45", "head": head, "reason": "stateless-retry"},
        }
    ], sweep.outputs["summary"]


def test_the_verdict_status_is_posted_after_the_review_it_is_a_receipt_for(harness: Harness) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(46, "feat/checker")
    harness.script_omp([_ship()])

    harness.review(46)

    review = harness.github.reviews[46][-1]
    status = harness.github.review_statuses(head)[-1]
    assert review["submitted_at"] <= status["created_at"]
    assert [item["state"] for item in harness.github.gate_statuses(head)] == ["success"]


def test_attempt_capture_keeps_the_redacted_event_stream(harness: Harness) -> None:
    harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(42, "feat/checker")
    harness.script_omp([_ship()], leak_env="OMP_GATEWAY_TOKEN")

    run = harness.review(42)

    assert run.steps["finalize"].code == 0, run.steps["finalize"].stderr
    [capture] = run.captures()
    text = json.dumps(capture)
    assert GATEWAY_TOKEN not in text and JOB_TOKEN not in text
    assert "[redacted]" in capture["stderr_excerpt"]
    assert capture["exit_code"] == 0 and capture["slot"] == 1 and capture["absence"] is None
    final = [event for event in capture["events"] if isinstance(event, dict) and event.get("type") == "message_end"][-1]
    answer = json.loads(final["message"]["content"][-1]["text"])
    assert answer["decision"] == "SHIP"
    recorded = [line for line in RECORDED_STREAM.read_text(encoding="utf-8").splitlines() if '"message_update"' in line]
    assert not any(isinstance(event, dict) and event["type"].endswith("_update") for event in capture["events"])
    assert 0 < capture["streaming_events_dropped"] <= len(recorded)
    tool_results = [event["result"] for event in capture["events"] if event["type"] == "tool_execution_end"]
    assert tool_results and all(item.startswith("[tool output withheld: ") for item in tool_results)
    uploaded = [item["name"] for item in harness.github.artifacts if item["workflow_run"]["id"] == run.run["id"]]
    assert "review-verdict-capture" in uploaded


@pytest.mark.parametrize("damage", [b"{}", b"[]"], ids=["empty-object", "array"])
def test_an_unreadable_attempt_artifact_finalizes_pending_for_integrity(harness: Harness, damage: bytes) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(43, "feat/checker")
    harness.script_omp([_ship()])

    def damage_artifact(attempts_dir: Path) -> None:
        for path in attempts_dir.glob("attempt-*.json"):
            path.write_bytes(damage)

    run = harness.review(43, tamper_attempts=damage_artifact)

    finalize = run.steps["finalize"]
    assert finalize.code == 0, finalize.stderr
    assert finalize.outputs["state"] == "pending"
    assert harness.github.artifact_json("review-verdict-state-43", "state.json")["pending_cause"] == "integrity"
    assert [item["state"] for item in harness.github.review_statuses(head)] == ["pending"]


def test_a_second_pull_request_at_the_same_head_does_not_strand_the_first(harness: Harness) -> None:
    head = harness.branch("feat/shared", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(61, "feat/shared")
    harness.github.open_pull(62, "feat/shared")
    harness.script_omp([_ship()])
    harness.review(61)
    assert harness.gate(61, head).code == 0
    harness.script_omp([_ship()])
    harness.review(62)

    assert len(harness.github.review_statuses(head)) == 2
    first = harness.gate(61, head)
    second = harness.gate(62, head)

    assert first.code == 0, first.stderr
    assert second.code == 0, second.stderr


def test_a_gate_dispatch_naming_an_unknown_pull_request_posts_nothing_on_another_pull_requests_head(
    harness: Harness,
) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(61, "feat/checker")

    step = harness.gate(999, head)

    assert step.code != 0
    assert harness.github.gate_statuses(head) == []


@pytest.mark.parametrize("damage", [b"{not json", b"\xff\xfe\x00 not utf-8"], ids=["corrupt-json", "non-utf8"])
def test_an_attempt_artifact_that_cannot_be_redaction_checked_fails_the_finalize_step_and_posts_nothing(
    harness: Harness, damage: bytes
) -> None:
    head = harness.branch("feat/checker", {CHECKER: FIXED_CHECKER}, "guard None operands")
    harness.github.open_pull(44, "feat/checker")
    harness.script_omp([_ship()])

    def damage_artifact(attempts_dir: Path) -> None:
        for path in attempts_dir.glob("attempt-*.json"):
            path.write_bytes(damage)

    run = harness.review(44, tamper_attempts=damage_artifact)

    assert run.steps["finalize"].code == 1
    assert "publish" not in run.steps
    assert harness.github.review_statuses(head) == []
