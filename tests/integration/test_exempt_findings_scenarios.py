from __future__ import annotations

import pytest

from theseus_reviewer._vendor import yaml

from .harness import POLICY, Harness, git

pytestmark = [pytest.mark.integration, pytest.mark.medium]

HELPER = "tools/helper.py"
FIRST = "def helper(a, b):\n    return a is b\n"
FIXED = "def helper(a, b):\n    return a == b\n"
DEFECT = {
    "severity": "High",
    "file": HELPER,
    "line": 2,
    "title": "Identity comparison replaces equality",
    "detail": "helper returns a is b, so equal values held in distinct objects compare unequal.",
}
FIXED_PRIOR = {"D1": {"status": "fixed", "evidence": f"{HELPER}:2 now compares by equality."}}


def _flagged_round(harness: Harness, pr: int) -> str:
    harness.branch(f"feat/helper-{pr}", {HELPER: FIRST}, "compare by identity")
    harness.github.open_pull(pr, f"feat/helper-{pr}")
    harness.script_omp(
        [{"decision": "SHIP_WITH_FIXES", "summary": "One defect.", "files_examined": [HELPER], "defects": [DEFECT]}]
    )
    run = harness.review(pr)
    head = run.plan["head_sha"]
    assert [item["state"] for item in harness.github.review_statuses(head)] == ["failure"]
    return head


def _exempt_helper_on_base(harness: Harness) -> None:
    policy = yaml.safe_load(harness.policy_file.read_text(encoding="utf-8"))
    policy["classifier"].setdefault("exempt_paths", []).append("tools/*.py")
    harness.edit_trusted(POLICY, yaml.safe_dump(policy, sort_keys=False), "exempt helper paths on the base")


def test_an_exempting_base_re_reviews_a_still_present_finding_until_it_is_fixed(harness: Harness) -> None:
    head = _flagged_round(harness, 61)
    _exempt_helper_on_base(harness)

    held = harness.gate(61, head)
    assert "open review findings" in held.stdout + held.stderr

    harness.push("feat/helper-61", {HELPER: FIXED}, "compare by equality")
    harness.script_omp(
        [{"decision": "SHIP", "summary": "D1 is fixed.", "files_examined": [HELPER], "priors": FIXED_PRIOR}]
    )
    run = harness.review(61)

    assert run.plan["decision_reason"] != "only exempt paths changed", run.plan["decision_reason"]
    assert run.plan["scope_paths"] == [HELPER]
    assert [item["state"] for item in harness.github.review_statuses(run.plan["head_sha"])] == ["success"]
    cleared = harness.gate(61, run.plan["head_sha"])
    assert cleared.code == 0, cleared.stderr


def test_an_exempting_base_does_not_re_review_when_the_flagged_file_is_deleted(harness: Harness) -> None:
    _flagged_round(harness, 62)
    _exempt_helper_on_base(harness)
    git(harness.repo, "switch", "--quiet", "feat/helper-62")
    git(harness.repo, "rm", "--quiet", HELPER)
    git(harness.repo, "commit", "--quiet", "-m", "delete the helper")
    git(harness.repo, "switch", "--quiet", "develop")

    run = harness.review(62)

    assert run.plan["decision"] == "success"
    assert run.plan["decision_reason"] == "only exempt paths changed"


def test_an_exempting_base_re_reviews_a_flagged_file_renamed_within_the_exempt_paths(harness: Harness) -> None:
    body = "".join(f"def helper_{index}(a, b):\n    return a == b\n\n" for index in range(12))
    harness.write({HELPER: body}, "add the helper")
    harness.branch("feat/helper-63", {HELPER: body.replace("a == b", "a is b", 1)}, "compare by identity")
    harness.github.open_pull(63, "feat/helper-63")
    harness.script_omp(
        [{"decision": "SHIP_WITH_FIXES", "summary": "One defect.", "files_examined": [HELPER], "defects": [DEFECT]}]
    )
    assert [item["state"] for item in harness.github.review_statuses(harness.review(63).plan["head_sha"])] == [
        "failure"
    ]
    _exempt_helper_on_base(harness)
    git(harness.repo, "switch", "--quiet", "feat/helper-63")
    git(harness.repo, "mv", HELPER, "tools/moved.py")
    git(harness.repo, "commit", "--quiet", "-m", "rename the helper")
    git(harness.repo, "switch", "--quiet", "develop")
    harness.script_omp(
        [
            {
                "decision": "SHIP",
                "summary": "D1 is gone.",
                "files_examined": ["tools/moved.py"],
                "priors": {"D1": {"status": "fixed", "evidence": "tools/moved.py:2 compares by equality."}},
            }
        ]
    )

    run = harness.review(63)

    assert run.plan["decision_reason"] != "only exempt paths changed"
    assert run.plan["scope_paths"] == [HELPER, "tools/moved.py"]
